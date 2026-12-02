import {getApiUrl} from '../config';

export async function writeChannelManager(path, body) {
  // CSRF tokens are process-local; an open dashboard can outlive the backend.
  const config = await fetch(getApiUrl('/api/config'), {cache: 'no-store'});
  const token = config.ok ? (await config.json()).csrf_token : null;
  if (!token) throw new Error('Could not start a local session. Check that the OpenShorts backend is running, then try again.');
  const response = await fetch(getApiUrl('/api/youtube-publisher/manager/' + path), {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
    body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Channel Manager request failed.');
  return data;
}
