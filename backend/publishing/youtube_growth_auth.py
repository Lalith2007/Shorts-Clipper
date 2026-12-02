"""Read-only desktop OAuth. Credentials stay in the native OS keyring, never JSON files."""
from __future__ import annotations
import hmac
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from backend.publishing.publishing_pack import atomic_json

SCOPES = ('https://www.googleapis.com/auth/youtube.readonly',
          'https://www.googleapis.com/auth/yt-analytics.readonly')
TOKEN_URL = 'https://oauth2.googleapis.com/token'
CHANNEL_ID = re.compile(r'UC[A-Za-z0-9_-]{22}\Z')

class GrowthAuthError(ValueError): pass


def private_root(root):
    root = Path(root).absolute()
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise GrowthAuthError('Unsafe YouTube Growth storage directory.')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def read_private(path, default):
    if path.is_symlink() or (path.exists() and path.stat().st_size > 5_000_000):
        raise GrowthAuthError('Unsafe or oversized YouTube Growth state.')
    return json.loads(path.read_text()) if path.exists() else default


def validate_client(config):
    try:
        value = config['installed']
        if set(config) != {'installed'} or not isinstance(value, dict): raise ValueError()
        if value['token_uri'] != TOKEN_URL or value['auth_uri'] not in (
            'https://accounts.google.com/o/oauth2/auth', 'https://accounts.google.com/o/oauth2/v2/auth'): raise ValueError()
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,200}\.apps\.googleusercontent\.com', value['client_id']): raise ValueError()
        if not isinstance(value['client_secret'], str) or not 1 <= len(value['client_secret']) <= 512: raise ValueError()
        return {'installed': {k: value[k] for k in ('client_id', 'client_secret', 'auth_uri', 'token_uri')}}
    except (TypeError, KeyError, ValueError):
        raise GrowthAuthError('Choose the Google Desktop-app OAuth client JSON, not an API key or Web/Service Account client.') from None


class NativeVault:
    service = 'OpenShorts.YouTubeGrowth.ReadOnly'
    account = 'selected-channel'
    def _backend(self):
        import keyring
        backend = keyring.get_keyring()
        if type(backend).__module__ not in ('keyring.backends.macOS', 'keyring.backends.Windows', 'keyring.backends.SecretService'):
            raise GrowthAuthError('A native OS keyring is required. Plaintext credential storage is disabled.')
        return backend
    def available(self): self._backend(); return True
    def load(self):
        try: return self._backend().get_password(self.service, self.account)
        except GrowthAuthError: raise
        except Exception: raise GrowthAuthError('Unable to unlock the OS keyring. Unlock it and reconnect.') from None
    def save(self, value):
        try: self._backend().set_password(self.service, self.account, value)
        except GrowthAuthError: raise
        except Exception: raise GrowthAuthError('Unable to save credentials in the OS keyring. No plaintext fallback was used.') from None
    def delete(self):
        import keyring.errors
        try: self._backend().delete_password(self.service, self.account)
        except keyring.errors.PasswordDeleteError: pass
        except GrowthAuthError: raise
        except Exception: raise GrowthAuthError('Unable to remove credentials from the OS keyring. Unlock it and disconnect again.') from None


def google_json(url, token, params):
    try:
        with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
            with client.stream('GET', url, params=params, headers={'Authorization': 'Bearer ' + token}) as r:
                if r.status_code != 200: raise GrowthAuthError('Google refused channel access. Check consent, API enablement and channel permissions.')
                raw = bytearray()
                for block in r.iter_bytes(16384):
                    raw.extend(block)
                    if len(raw) > 2_000_000: raise GrowthAuthError('Google response exceeded the safe size limit.')
                result = json.loads(raw)
                if not isinstance(result, dict): raise ValueError()
                return result
    except GrowthAuthError: raise
    except Exception: raise GrowthAuthError('Google channel request failed. Credentials were not logged.') from None


def discover_channels(credentials):
    result = google_json('https://www.googleapis.com/youtube/v3/channels', credentials.token,
                         {'part': 'snippet', 'mine': 'true', 'maxResults': 50})
    rows = [{'id': row.get('id'), 'title': str(row.get('snippet', {}).get('title', 'YouTube channel'))[:200]}
            for row in result.get('items', [])[:50] if CHANNEL_ID.fullmatch(str(row.get('id', '')))]
    if not rows: raise GrowthAuthError('No owned YouTube channel was returned. Choose the correct channel/account and reconnect.')
    return rows


def revoke_token(token):
    try:
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
            return client.post('https://oauth2.googleapis.com/revoke', data={'token': token}).status_code == 200
    except Exception: return False


class YouTubeConnection:
    def __init__(self, root, *, vault=None, flow_factory=None, discover=None, purpose='growth'):
        if purpose not in ('growth', 'publisher'):
            raise GrowthAuthError('Unknown internal YouTube authorization policy.')
        self.scopes = SCOPES if purpose == 'growth' else (
            'https://www.googleapis.com/auth/youtube.upload', 'https://www.googleapis.com/auth/youtube.readonly')
        self.root = private_root(root); self.path = self.root / 'connection.json'
        self.lock = threading.RLock(); self.vault = vault or NativeVault()
        if vault is None and purpose == 'publisher':
            self.vault.service = 'OpenShorts.YouTubePublisher.Upload'
        self.flow_factory = flow_factory or (lambda config: Flow.from_client_config(config, scopes=list(self.scopes), autogenerate_code_verifier=True))
        self.discover = discover or discover_channels
        self.on_request = lambda: None
        saved=read_private(self.path,{})
        self.channel=saved.get('channel')
        self.metadata_checked_at=saved.get('metadata_checked_at',self.path.stat().st_mtime if self.path.exists() else 0)
        if self.channel and (not isinstance(self.channel, dict) or not CHANNEL_ID.fullmatch(str(self.channel.get('id', '')))):
            raise GrowthAuthError('Invalid saved channel identity. Disconnect and reconnect.')
        self.state = 'connected' if self.channel else 'disconnected'
        self.notice = ''; self.pending = None; self.credentials = None; self.generation = 0
        self.refresh_lock = threading.Lock()

    def status(self):
        from backend.publishing.youtube_data_policy import fresh
        with self.lock:
            if self.channel and not fresh(self.metadata_checked_at,time.time()) and self.channel.get('title')!='Confirmed YouTube channel (cached name expired)':
                self.channel={**self.channel,'title':'Confirmed YouTube channel (cached name expired)'}
                atomic_json(self.path,{'channel':self.channel,'metadata_checked_at':self.metadata_checked_at})
            if self.pending and time.monotonic() >= self.pending['deadline']:
                self.pending['stop'].set(); self.pending['server'].server_close()
                self.pending = None; self.generation += 1; self.state = 'error'
                self.notice = 'Google sign-in or channel confirmation expired. Connect again.'
            return {'state': self.state, 'channel': self.channel, 'notice': self.notice,
                    'channels': self.pending.get('channels', []) if self.pending and self.state == 'confirm_channel' else [],
                    'scopes': list(self.scopes)}

    def begin(self, config):
        config = validate_client(config); self.vault.available()
        with self.lock:
            if self.channel: raise GrowthAuthError('Disconnect the selected channel before connecting another account.')
            if self.pending: raise GrowthAuthError('A connection is already pending. Cancel it before retrying.')
            flow = self.flow_factory(config)
            # Never use browser-supplied hosts, callbacks or OAuth endpoints.
            if hasattr(flow, 'oauth2session'): flow.oauth2session.trust_env = False
            pending = {'flow': flow, 'state': secrets.token_urlsafe(32), 'stop': threading.Event(),
                       'deadline': time.monotonic() + 300, 'channels': [], 'generation': self.generation}
            connection = self
            class Callback(BaseHTTPRequestHandler):
                def log_message(self, *_): pass  # Authorization codes/state must not enter access logs.
                def setup(self): super().setup(); self.connection.settimeout(5)
                def do_GET(self):
                    good = False
                    try:
                        parsed = urlsplit(self.path)
                        if len(self.path) > 4096 or parsed.path != '/callback' or self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}': raise ValueError()
                        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=12)
                        state = query.get('state', [])
                        if len(state) != 1 or not hmac.compare_digest(state[0].encode(), pending['state'].encode()): raise ValueError()
                        if time.monotonic() >= pending['deadline'] or pending['stop'].is_set(): raise ValueError()
                        code = query.get('code', []); error = query.get('error', [])
                        if not ((len(code) == 1 and 0 < len(code[0]) < 2048 and not error) or (len(error) == 1 and not code)): raise ValueError()
                        pending['result'] = {'code': code[0]} if code else {'denied': True}
                        good = True
                    except (ValueError, TypeError): pass
                    message = b'Authorization response received. Return to OpenShorts; you may close this tab.' if good else b'Invalid or expired authorization response.'
                    self.send_response(200 if good else 400)
                    self.send_header('Content-Type', 'text/plain; charset=utf-8'); self.send_header('Content-Length', str(len(message)))
                    self.send_header('Cache-Control', 'no-store'); self.send_header('Referrer-Policy', 'no-referrer')
                    self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
                    self.end_headers()
                    try: self.wfile.write(message)
                    except OSError: pass
            server = HTTPServer(('127.0.0.1', 0), Callback); server.timeout = .3
            pending['server'] = server; flow.redirect_uri = f'http://127.0.0.1:{server.server_port}/callback'
            try:
                url, returned = flow.authorization_url(state=pending['state'], access_type='offline', prompt='consent', include_granted_scopes='false')
                if returned != pending['state'] or urlsplit(url).hostname != 'accounts.google.com': raise ValueError()
            except Exception:
                server.server_close(); raise GrowthAuthError('Unable to prepare Google consent. Check the Desktop client configuration.') from None
            self.pending = pending; self.state = 'authorizing'; self.notice = 'Finish Google consent, then confirm your channel here.'
            thread = threading.Thread(target=connection._finish, args=(pending,), name='openshorts-youtube-oauth', daemon=True)
            pending['thread'] = thread; thread.start()
            return {'authorization_url': url, 'expires_in': 300}

    def _finish(self, pending):
        try:
            while not pending['stop'].is_set() and time.monotonic() < pending['deadline'] and 'result' not in pending:
                pending['server'].handle_request()
            pending['server'].server_close()
            if pending['stop'].is_set(): return
            if 'result' not in pending: raise GrowthAuthError('Google sign-in timed out. Start Connect again.')
            if pending['result'].get('denied'): raise GrowthAuthError('Google consent was declined. Nothing was connected.')
            self.on_request()
            token = pending['flow'].fetch_token(code=pending['result']['code'], timeout=20, allow_redirects=False)
            scopes = token.get('scope')
            if isinstance(scopes, str): scopes = scopes.split()
            # oauthlib parses Google's space-separated scope field into a list.
            granted = set(scopes) if isinstance(scopes, (list, tuple)) and all(isinstance(s, str) for s in scopes) else set()
            if granted != set(self.scopes):
                raise GrowthAuthError('Google did not grant exactly the two read-only permissions. Use a dedicated OAuth client and reconnect.' if self.scopes == SCOPES else 'Google did not grant exactly upload and read-only YouTube permissions. Use a dedicated publisher Desktop client and reconnect.')
            credentials = pending['flow'].credentials
            if not credentials.refresh_token: raise GrowthAuthError('Google did not return offline access. Reconnect and grant the requested permissions.')
            self.on_request(); channels = self.discover(credentials)
            with self.lock:
                if self.pending is not pending or pending['stop'].is_set() or pending['generation'] != self.generation: return
                pending.update(credentials=credentials, channels=channels)
                self.state = 'confirm_channel'; self.notice = 'Confirm the channel to keep this read-only connection.' if self.scopes == SCOPES else 'Confirm this channel for explicitly approved private uploads and schedules.'
        except Exception as error:
            with self.lock:
                if self.pending is pending and not pending['stop'].is_set():
                    self.state = 'error'; self.notice = str(error) if isinstance(error, GrowthAuthError) else 'Google authorization failed. No credentials were logged or saved.'
                    self.pending = None
        finally:
            pending['server'].server_close()
            pending.pop('result', None)

    def confirm(self, channel_id):
        with self.lock:
            p = self.pending
            if not p or self.state != 'confirm_channel' or time.monotonic() >= p['deadline']:
                raise GrowthAuthError('Channel confirmation expired. Connect again.')
            channel = next((c for c in p['channels'] if c['id'] == channel_id), None)
            if not channel: raise GrowthAuthError('Choose a channel returned by your Google authorization.')
            self.vault.save(p['credentials'].to_json())
            self.metadata_checked_at=time.time()
            atomic_json(self.path, {'channel': channel,'metadata_checked_at':self.metadata_checked_at})
            self.credentials = p['credentials']; self.channel = channel; self.state = 'connected'; self.pending = None; self.notice = ''
            return self.status()

    def cancel(self):
        with self.lock:
            p = self.pending; self.generation += 1; self.pending = None
            if p: p['stop'].set(); p['server'].server_close()
            if not self.channel: self.state = 'disconnected'
            self.notice = ''
        if p and p.get('thread') is not threading.current_thread(): p['thread'].join(timeout=1)

    def access_token(self):
        from google.auth.transport.requests import Request
        from google.auth.exceptions import RefreshError
        import requests
        with self.refresh_lock:
            with self.lock:
                if not self.channel or self.state != 'connected': raise GrowthAuthError('Connect and confirm your YouTube channel first.')
                generation = self.generation; credentials = self.credentials
                if credentials is None:
                    raw = self.vault.load()
                    if not raw: raise GrowthAuthError('YouTube credentials are missing. Reconnect this connection.')
                    try:
                        data = json.loads(raw)
                        if set(data.get('scopes', [])) != set(self.scopes) or data.get('token_uri', TOKEN_URL) != TOKEN_URL: raise ValueError()
                        credentials = Credentials.from_authorized_user_info(data, scopes=self.scopes)
                    except Exception: raise GrowthAuthError('Stored credentials are invalid. Disconnect and reconnect.') from None
            if not credentials.valid:
                try:
                    with requests.Session() as session:
                        session.trust_env = False
                        transport = Request(session=session)
                        def counted_request(*args, **kwargs):
                            self.on_request()  # Includes each SDK retry, not just the refresh operation.
                            return transport(*args, **{**kwargs, 'timeout': 20, 'allow_redirects': False})
                        credentials.refresh(counted_request)
                except RefreshError as error:
                    if not error.retryable: self._reconnect_required(generation)
                    raise GrowthAuthError('Google token refresh is temporarily unavailable. Cached reports remain unchanged; try again after the cooldown.') from None
                except Exception:
                    raise GrowthAuthError('Unable to refresh read-only access. Check network, keyring and the request safeguard; no credentials were logged.') from None
                with self.lock:
                    if generation != self.generation or not self.channel: raise GrowthAuthError('YouTube was disconnected during refresh.')
                    self.vault.save(credentials.to_json())
            with self.lock:
                if generation != self.generation or not self.channel: raise GrowthAuthError('YouTube was disconnected during refresh.')
                self.credentials = credentials
                return credentials.token

    def invalidate_token(self):
        from datetime import datetime, timedelta
        with self.lock:
            if self.credentials is not None:
                self.credentials.expiry = datetime.utcnow() - timedelta(seconds=60)

    def require_reconnect(self):
        with self.lock:
            self.state = 'reconnect_required'
            self.notice = 'Google access was refused after refresh. Disconnect and reconnect.'
        callback=getattr(self,'on_revoke',None)
        if callback:callback()

    def _reconnect_required(self, generation):
        changed=False
        with self.lock:
            if generation == self.generation:
                self.state = 'reconnect_required'; self.notice = 'Google access expired or was revoked. Reconnect your channel.';changed=True
        callback=getattr(self,'on_revoke',None)
        if changed and callback:callback()
        raise GrowthAuthError('Google access expired or was revoked. Disconnect and reconnect.') from None

    def disconnect(self):
        self.cancel()
        callback=getattr(self,'on_revoke',None)
        if callback:callback()
        with self.lock:
            raw = self.vault.load(); self.vault.delete()
            self.credentials = None; self.channel = None; self.state = 'disconnected'
            atomic_json(self.path, {})
        token = None
        if raw:
            try: token = json.loads(raw).get('refresh_token')
            except (ValueError, TypeError): pass
        revoked = revoke_token(token) if token else True
        with self.lock: self.notice = '' if revoked else 'Disconnected locally. Google revocation could not be confirmed; remove access in your Google Account if needed.'
        return self.status()

    def close(self): self.cancel()
