// REST API istemcisi (yerel oturum tokenı + 401 otomatik yenileme UX)

import { showToast, uiState, updateConnectionStatus } from './state.js';

let _refreshPromise = null;

export function getAuthToken() {
  if (typeof document === 'undefined') return '';
  const meta = document.querySelector('meta[name="rumiaxis-token"]');
  return (meta && meta.getAttribute('content')) ? meta.getAttribute('content').trim() : '';
}

function setAuthToken(nextToken) {
  if (typeof document === 'undefined' || !nextToken) return;
  let meta = document.querySelector('meta[name="rumiaxis-token"]');
  if (!meta) {
    meta = document.createElement('meta');
    meta.setAttribute('name', 'rumiaxis-token');
    document.head?.appendChild(meta);
  }
  meta.setAttribute('content', nextToken);
}

export async function refreshAuthToken() {
  if (_refreshPromise) return _refreshPromise;
  _refreshPromise = (async () => {
    try {
      const resp = await fetch('/', { credentials: 'same-origin', cache: 'no-store' });
      if (!resp.ok) return false;
      const html = await resp.text();
      const match = html.match(/<meta\s+name="rumiaxis-token"\s+content="([^"]+)"/i);
      if (match && match[1]) {
        setAuthToken(match[1].trim());
        uiState.authExpired = false;
        updateConnectionStatus();
        return true;
      }
      return false;
    } catch (_) {
      return false;
    } finally {
      _refreshPromise = null;
    }
  })();
  return _refreshPromise;
}

function markAuthExpired() {
  uiState.authExpired = true;
  updateConnectionStatus();
  showToast('Sunucu oturum anahtarı yenilendi — sayfayı yenileyin.');
}

export async function apiFetch(url, options = {}, _retried = false) {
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
  if (resp.status === 401 && !_retried) {
    const refreshed = await refreshAuthToken();
    if (refreshed) {
      return apiFetch(url, options, true);
    }
    markAuthExpired();
  } else if (resp.status === 401) {
    markAuthExpired();
  }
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

export async function apiUpload(url, formData, _retried = false) {
  const token = getAuthToken();
  const headers = token ? { 'X-RumiAxis-Token': token } : {};
  const resp = await fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    headers,
    body: formData,
  });
  if (resp.status === 401 && !_retried) {
    const refreshed = await refreshAuthToken();
    if (refreshed) {
      return apiUpload(url, formData, true);
    }
    markAuthExpired();
  } else if (resp.status === 401) {
    markAuthExpired();
  }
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
