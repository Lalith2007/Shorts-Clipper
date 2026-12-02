"""Local-only YouTube browser consent, URL validation and non-secret diagnostics.

Never export a cookie jar or retain raw yt-dlp diagnostics. Browser cookie values
stay inside yt-dlp; only the chosen browser/profile is passed to its subprocess.
"""
import contextlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit


class YouTubeDownloadError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def validate_youtube_url(value):
    if not isinstance(value, str) or len(value) > 2048 or any(c.isspace() or ord(c) < 32 for c in value):
        raise YouTubeDownloadError('INVALID_URL', 'Paste one YouTube video URL only, without spaces, newlines or commands.')
    try:
        url = urlsplit(value)
        if url.scheme not in ('https', 'http') or url.username or url.password or url.port:
            raise ValueError()
        host = (url.hostname or '').lower()
        if host == 'youtu.be':
            video_id = url.path.removeprefix('/')
        elif host in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'):
            if url.path == '/watch':
                ids = parse_qs(url.query).get('v', [])
                video_id = ids[0] if len(ids) == 1 else ''
            else:
                match = re.fullmatch(r'/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})/?', url.path)
                video_id = match[1] if match else ''
        else:
            raise ValueError()
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
            raise ValueError()
    except ValueError:
        raise YouTubeDownloadError('INVALID_URL', 'Use a supported YouTube watch, youtu.be, Shorts or live video URL (not a playlist).') from None
    return f'https://www.youtube.com/watch?v={video_id}'


def browser_auth_enabled():
    return sys.platform == 'darwin' and os.environ.get('OPENSHORTS_LOCAL_YOUTUBE_AUTH') == '1'


def browser_cookie_source(mode='off', profile=None):
    if mode == 'off':
        return None
    if mode != 'brave':
        raise YouTubeDownloadError('INVALID_AUTH', 'YouTube Authentication must be Off or Brave (Local).')
    if not browser_auth_enabled():
        raise YouTubeDownloadError('LOCAL_ONLY', 'Brave authentication requires native macOS and OPENSHORTS_LOCAL_YOUTUBE_AUTH=1 on a loopback-only backend. It is disabled on hosted deployments.')
    if not isinstance(profile, str) or not re.fullmatch(r'Default|Profile [0-9]+', profile):
        raise YouTubeDownloadError('INVALID_PROFILE', 'Choose the exact Brave profile directory: Default or Profile N. Find it in brave://version under Profile Path; no profile is selected automatically.')
    root = Path.home() / 'Library/Application Support/BraveSoftware/Brave-Browser'
    directory = root / profile
    if directory.is_symlink() or not directory.is_dir() or directory.resolve() != directory:
        raise YouTubeDownloadError('INVALID_PROFILE', 'That Brave profile directory is missing or unsupported. Check Profile Path in brave://version; symlinked profiles are not supported.')
    databases = [directory / 'Cookies', directory / 'Network/Cookies']
    if not any(p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(directory) for p in databases):
        raise YouTubeDownloadError('COOKIES_MISSING', 'No Brave cookies database was found in that profile. Open that Brave profile, sign in to YouTube, confirm access to the video, then retry.')
    # An absolute, validated profile path prevents yt-dlp choosing the newest other profile.
    return ('brave', str(directory), None, None)


def safe_download_error(error, authenticated=False, *, public_metadata_retry=False):
    if isinstance(error, YouTubeDownloadError):
        return error
    # Inspect locally only; never include the original diagnostic in the result.
    text = str(error).lower()
    cause = getattr(error, '__cause__', None)
    if cause:
        text += ' ' + str(cause).lower()
    if any(s in text for s in ('keychain', 'find-generic-password', 'decrypt', 'permission denied', 'failed to load cookies')):
        return YouTubeDownloadError('KEYCHAIN', 'Brave cookies could not be unlocked. Unlock your macOS login Keychain, allow the Python/Brave Safe Storage request if you trust it, close Brave if its database is locked, then retry. Do not share cookies or Keychain passwords.')
    if any(s in text for s in ('cookies database', 'cookie database', 'extracted 0 cookies', 'could not copy')):
        return YouTubeDownloadError('COOKIES_MISSING', 'Brave cookies are missing or unreadable. Verify the selected profile in brave://version, sign in and open the video in that profile, close Brave if needed, then retry.')
    if public_metadata_retry and not authenticated:
        explicitly_restricted = any(s in text for s in ('private video', 'video is private', 'age-restricted',
                                   'confirm your age', 'age verification', 'members-only', 'copyright', 'removed'))
        if not explicitly_restricted and any(s in text for s in ('not a bot', 'try again later', 'http error 429',
                                                                  'too many requests', 'temporarily unavailable')):
            return YouTubeDownloadError('PUBLIC_METADATA_DEFERRED',
                                        'YouTube temporarily challenged or throttled the public metadata request.')
    if any(s in text for s in ('requested format is not available', 'requested format is unavailable')):
        return YouTubeDownloadError('FORMAT_UNAVAILABLE', 'YouTube did not offer the selected rendition to the downloader.')
    if any(s in text for s in ('private video', 'video is private', 'unavailable', 'removed', 'members-only', 'not available', 'copyright')):
        return YouTubeDownloadError('UNAVAILABLE', 'YouTube reports this video is unavailable, private or restricted for this account/region. Confirm your account has permission and can play it in the selected Brave profile. OpenShorts cannot bypass access restrictions.')
    if any(s in text for s in ('sign in', 'sign-in', 'login required', 'age-restricted', 'age verification', 'confirm your age')):
        message = ('YouTube still requires sign-in or age verification. The selected Brave session may be expired or the wrong profile. Sign in again and complete YouTube’s own verification before retrying; access is not guaranteed.' if authenticated else
                   'YouTube requires sign-in or age verification. Choose New Project, set YouTube Authentication to Brave (Local), select your signed-in profile and retry. Enable OPENSHORTS_LOCAL_YOUTUBE_AUTH=1 on the local backend first. Your account must be authorized and able to play the video; no automatic cookie access occurs.')
        return YouTubeDownloadError('AUTH_REQUIRED', message)
    return YouTubeDownloadError('DOWNLOAD_FAILED', 'YouTube download failed (network, format, rate limit or access issue). Confirm the video plays in Brave, check your connection and installed yt-dlp version, then retry. Authentication cannot guarantee access; do not disable TLS verification.')


class PrivateYtdlpLogger:
    """Discard diagnostics, retaining only a fixed actionable cookie error, if any."""
    def __init__(self):
        self.cookie_error = None

    def debug(self, message):
        if 'extracted 0 cookies' in str(message).lower():
            self.cookie_error = safe_download_error('extracted 0 cookies')

    def warning(self, message):
        error = safe_download_error(message)
        if error.code in ('KEYCHAIN', 'COOKIES_MISSING'):
            self.cookie_error = error

    def error(self, message):
        self.warning(message)


def _loopback(value):
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _local_url(value):
    try:
        url = urlsplit(value)
        return (url.scheme in ('http', 'https') and not url.username and not url.password
                and not url.path.rstrip('/') and not url.query and not url.fragment
                and (url.hostname == 'localhost' or _loopback(url.hostname or '')))
    except ValueError:
        return False


def local_browser_request(client_host, headers):
    """Do not trust Origin, Host or forwarded headers in isolation (DNS rebinding/CSRF)."""
    if not _loopback(client_host or ''):
        return False
    if not _local_url('http://' + headers.get('host', '')) or not _local_url(headers.get('origin', '')):
        return False
    if headers.get('forwarded') or headers.get('x-real-ip') or headers.get('cf-connecting-ip'):
        return False
    forwarded = headers.get('x-forwarded-for')
    if forwarded and not all(_loopback(ip.strip()) for ip in forwarded.split(',')):
        return False
    forwarded_host = headers.get('x-forwarded-host')
    if forwarded_host and not _local_url('http://' + forwarded_host):
        return False
    return True


def _extract_metadata(url, source, *, public_metadata_retry=False):
    import yt_dlp
    logger = PrivateYtdlpLogger()
    options = {'quiet': True, 'no_warnings': True, 'logger': logger,
               'noplaylist': True, 'cachedir': False, 'cookiefile': None,
               'socket_timeout': 15,
               'remote_components': ['ejs:github']}
    deno = shutil.which('deno')
    if deno:
        options['js_runtimes'] = {'deno': {'path': deno}}
    if source:
        options['cookiesfrombrowser'] = source
        options['extractor_retries'] = 1
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
        if source and logger.cookie_error:
            raise logger.cookie_error
        if not info:
            raise safe_download_error('Video unavailable')
        return info
    except Exception as error:
        raise (logger.cookie_error or safe_download_error(error, authenticated=bool(source),
                                                         public_metadata_retry=public_metadata_retry)) from None


def private_ytdlp_temp():
    """Parent-owned private temp directory for yt-dlp's internal encrypted DB copy."""
    workspace = tempfile.TemporaryDirectory(prefix='openshorts_brave_')
    env = {key: os.environ[key] for key in ('HOME', 'USER', 'PATH', 'LANG', 'SSL_CERT_FILE', 'SSL_CERT_DIR') if key in os.environ}
    env.update(TMPDIR=workspace.name, OPENSHORTS_LOCAL_YOUTUBE_AUTH='1', PYTHONDONTWRITEBYTECODE='1')
    return workspace, env


def probe_youtube_metadata(url, mode='off', profile=None, register_process=None, *, public_metadata_retry=False):
    url = validate_youtube_url(url)
    source = browser_cookie_source(mode, profile)
    if not source:
        return _extract_metadata(url, None, public_metadata_retry=True) if public_metadata_retry else _extract_metadata(url, None)
    # Isolate Keychain/browser extraction: it can wait without honoring socket_timeout.
    # Only whitelisted metadata crosses this local pipe, never a cookie jar or headers.
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--probe', url, '--profile', profile]
    workspace, env = private_ytdlp_temp()
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, shell=False, start_new_session=True, env=env)
    except OSError:
        workspace.cleanup()
        raise safe_download_error('could not start metadata probe', authenticated=True) from None
    process._openshorts_private_group = True
    if register_process:
        register_process(process)
    try:
        output, _ = process.communicate(timeout=45)
        try:
            result = json.loads(output)
        except (ValueError, TypeError):
            raise safe_download_error('metadata probe failed', authenticated=True) from None
        if not result.get('ok'):
            raise YouTubeDownloadError(result['code'], result['message'])
        return result['info']
    except subprocess.TimeoutExpired:
        raise YouTubeDownloadError('AUTH_TIMEOUT', 'Brave authentication timed out while reading cookies or checking YouTube. Dismiss pending Keychain prompts, unlock your login Keychain, verify the profile and that the video plays in Brave, then retry. Authentication has not been verified.') from None
    finally:
        # This process has its own session; never signal website servers or other jobs.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
        if register_process:
            register_process(None)
        workspace.cleanup()


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Internal local-only Brave metadata probe; no cookie export.')
    parser.add_argument('--probe', required=True)
    parser.add_argument('--profile', required=True)
    args = parser.parse_args()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            info = _extract_metadata(validate_youtube_url(args.probe), browser_cookie_source('brave', args.profile))
        keys = ('format_id', 'width', 'height', 'vcodec', 'fps', 'protocol', 'acodec', 'language',
                'language_preference', 'abr', 'tbr', 'asr', 'audio_channels', 'dynamic_range', 'has_drm')
        safe_info = {'title': info.get('title'),
                     'formats': [{k: f.get(k) for k in keys} for f in info.get('formats', [])]}
        print(json.dumps({'ok': True, 'info': safe_info}))
    except Exception as error:
        safe = safe_download_error(error, authenticated=True)
        print(json.dumps({'ok': False, 'code': safe.code, 'message': str(safe)}))
