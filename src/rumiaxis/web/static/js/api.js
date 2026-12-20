// REST API istemcisi (yerel oturum tokenı otomatik eklenir)

export function getAuthToken() {
  if (typeof document === 'undefined') return '';
  const meta = document.querySelector('meta[name="rumiaxis-token"]');
  return (meta && meta.getAttribute('content')) ? meta.getAttribute('content').trim() : '';
}

export async function apiFetch(url, options = {}) {
  const token = getAuthToken();
  const headers = {
    'Content-Type': 'application/json',
    ...(token ? { 'X-RumiAxis-Token': token } : {}),
    ...(options.headers || {}),
  };
  const resp = await fetch(url, {
    credentials: 'same-origin',
    ...options,
    headers,
  });
  let data = null;
  try {
    data = await resp.json();
  } catch (_) {
    data = null;
  }
  if (!resp.ok) {
    const detail = (data && data.detail) || `HTTP ${resp.status}`;
    const err = new Error(detail);
    err.status = resp.status;
    throw err;
  }
  return data;
}

export async function apiUpload(url, formData) {
  const token = getAuthToken();
  const headers = token ? { 'X-RumiAxis-Token': token } : {};
  const resp = await fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    headers,
    body: formData,
  });
  let data = null;
  try {
    data = await resp.json();
  } catch (_) {
    data = null;
  }
  if (!resp.ok) {
    const detail = (data && data.detail) || `HTTP ${resp.status}`;
    const err = new Error(detail);
    err.status = resp.status;
    throw err;
  }
  return data;
}
