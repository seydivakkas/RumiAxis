// WebSocket istemcisi (exponential backoff + oturum izolasyonu + 4401 token yenileme)

import { getAuthToken, refreshAuthToken } from './api.js';
import { showToast, uiState, updateConnectionStatus } from './state.js';

let ws = null;
let wsReconnectTimer = null;
let wsReconnectAttempts = 0;
let wsAuthRefreshAttempted = false;

export function isWSOpen() {
  return !!(ws && ws.readyState === WebSocket.OPEN);
}

export function sendWS(payload) {
  if (!isWSOpen()) return false;
  ws.send(JSON.stringify(payload));
  return true;
}

export function connectWS(sessionId, handlers) {
  const socketSessionId = sessionId;
  clearTimeout(wsReconnectTimer);
  if (ws) {
    ws.onclose = null;
    ws.onerror = null;
    ws.onmessage = null;
    ws.close();
    ws = null;
  }
  uiState.wsConnected = false;
  updateConnectionStatus();

  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const token = getAuthToken();
  const qs = token ? `?token=${encodeURIComponent(token)}` : '';
  const socket = new WebSocket(
    `${proto}//${location.host}/ws/${encodeURIComponent(socketSessionId)}${qs}`,
  );
  ws = socket;

  socket.onopen = () => {
    if (socket !== ws || uiState.activeSessionId !== socketSessionId) return;
    wsReconnectAttempts = 0;
    wsAuthRefreshAttempted = false;
    uiState.authExpired = false;
    uiState.wsConnected = true;
    updateConnectionStatus();
  };

  socket.onmessage = ev => {
    if (socket !== ws || uiState.activeSessionId !== socketSessionId) return;
    try {
      const msg = JSON.parse(ev.data);
      if (msg.session_id && msg.session_id !== socketSessionId) return;
      if (msg.type === 'snapshot' && msg.data) {
        if (msg.data.session && msg.data.session.id !== socketSessionId) return;
        handlers.onSnapshot(msg.data);
      } else if (msg.type === 'telemetry' && msg.data) {
        handlers.onTelemetry?.(msg.data, socketSessionId);
      } else if (msg.type === 'event' && msg.node) {
        handlers.onNodeEvent?.(msg.node, socketSessionId);
      } else if (msg.type === 'approval_required' && msg.data) {
        handlers.onApprovalRequired?.(msg.data);
      } else if (msg.type === 'approval_resolved') {
        handlers.onApprovalResolved?.();
      } else if (msg.type === 'error' && msg.detail) {
        showToast(msg.detail);
        handlers.onError?.(msg.detail);
      }
    } catch (_) {
      // geçersiz çerçeve
    }
  };

  socket.onclose = async ev => {
    if (socket !== ws) return;
    uiState.wsConnected = false;

    // 4401: sunucu yeniden başlatıldı veya token değişti -> 1 kez tazele, olmazsa dur ve kullanıcıyı uyar
    if (ev && ev.code === 4401) {
      if (!wsAuthRefreshAttempted && uiState.activeSessionId === socketSessionId) {
        wsAuthRefreshAttempted = true;
        const ok = await refreshAuthToken();
        if (ok && uiState.activeSessionId === socketSessionId) {
          connectWS(socketSessionId, handlers);
          return;
        }
      }
      uiState.authExpired = true;
      updateConnectionStatus();
      showToast('Oturum anahtarı geçersiz — lütfen sayfayı yenileyin.');
      return;
    }

    updateConnectionStatus();
    if (uiState.activeSessionId === socketSessionId && !uiState.authExpired) {
      const delay = Math.min(15000, 1000 * Math.pow(2, wsReconnectAttempts));
      wsReconnectAttempts += 1;
      wsReconnectTimer = setTimeout(() => connectWS(socketSessionId, handlers), delay);
    }
  };
}
