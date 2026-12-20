// RumiAxis v2 ES Module Giriş Noktası (Modüler + Çevrimdışı)

import { apiFetch } from './js/api.js';
import { bindWorkspaceAndInspectorEvents } from './js/events.js';
import { loadExperimentsSummary, renderAblationMatrix } from './js/renderers/ablation.js';
import { renderAttachedChips, renderBanners, renderFeed, renderTUI } from './js/renderers/feed.js';
import {
  loadSessionCheckpoints,
  loadTriggersPanel,
  renderExtensions,
  renderHTN,
  renderMemory,
  renderSessionTree,
} from './js/renderers/inspector.js';
import { initPanelResizers, renderSidebar, renderWorkspaceInfo } from './js/renderers/sidebar.js';
import { esc, safeCreateIcons, showToast, uiState, updateConnectionStatus } from './js/state.js';
import { connectWS, isWSOpen, sendWS } from './js/ws.js';

const liveRunPanel = window.RumiLiveRunPanel
  ? window.RumiLiveRunPanel.createLiveRunPanel(
      document.getElementById('insp-panel-live'),
      {
        onApprovalDecision: decision => resolveApproval(decision),
        onUndoLastRun: () => undoLastRun(),
      },
    )
  : null;

function applyBadge(status) {
  const badge = document.getElementById('active-session-badge');
  if (!badge) return;
  badge.textContent = status;
  let cls = 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30';
  if (status === 'çalışıyor' || status === 'onay bekliyor' || status === 'awaiting_approval') {
    cls = status === 'awaiting_approval'
      ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
      : 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30';
  } else if (status === 'hata' || status === 'eskalasyon') {
    cls = 'bg-rose-500/15 text-rose-300 border-rose-500/30';
  } else if (status === 'adım sınırı') {
    cls = 'bg-amber-500/15 text-amber-300 border-amber-500/30';
  }
  badge.className = `text-[10px] font-mono px-2 py-0.5 rounded-full border ${cls}`;
}

function updateDockerWarningBadge(dockerImage) {
  const pill = document.getElementById('docker-off-pill');
  if (pill) pill.classList.toggle('hidden', !!dockerImage);
}

function applySnapshot(snap) {
  if (!snap || !snap.session) return;
  uiState.snapshot = snap;
  uiState.activeSessionId = snap.session.id;

  const titleEl = document.getElementById('active-session-title');
  if (titleEl) titleEl.textContent = snap.session.title;
  applyBadge(snap.session.status);

  if (snap.session.workspace_label) {
    const wsTop = document.getElementById('header-workspace-label');
    if (wsTop) {
      wsTop.textContent = snap.session.workspace_label;
      wsTop.title = snap.session.workspace_dir || snap.session.workspace_label;
    }
    const wsFoot = document.getElementById('workspace-label');
    if (wsFoot) wsFoot.textContent = `Workspace: ${snap.session.workspace_label}`;
  }

  const modelSel = document.getElementById('model-select');
  if (modelSel && snap.session.model) {
    if (![...modelSel.options].some(o => o.value === snap.session.model)) {
      const opt = document.createElement('option');
      opt.value = snap.session.model;
      opt.textContent = snap.session.model;
      modelSel.appendChild(opt);
    }
    modelSel.value = snap.session.model;
  }
  const permSel = document.getElementById('perm-select');
  if (permSel && snap.session.perm) permSel.value = snap.session.perm;

  const profSel = document.getElementById('profile-select');
  if (profSel && snap.session.profile) {
    if (![...profSel.options].some(o => o.value === snap.session.profile)) {
      const opt = document.createElement('option');
      opt.value = snap.session.profile;
      opt.textContent = snap.session.profile;
      profSel.appendChild(opt);
    }
    profSel.value = snap.session.profile;
  }

  const pauseBtn = document.getElementById('btn-pause-run');
  const resumeBtn = document.getElementById('btn-resume-run');
  if (pauseBtn) pauseBtn.classList.toggle('hidden', !snap.session.running);
  if (resumeBtn) {
    const resumable = !snap.session.running && ['duraklatıldı', 'adım sınırı', 'bütçe doldu', 'hata', 'döngü kesildi'].includes(snap.session.status);
    resumeBtn.classList.toggle('hidden', !resumable);
  }

  const subBtn = document.getElementById('btn-toggle-subagents');
  if (subBtn) {
    const on = !!snap.session.use_subagents;
    subBtn.textContent = on ? 'AÇIK' : 'KAPALI';
    subBtn.className = on
      ? 'shrink-0 px-2.5 py-1 rounded-lg text-[10px] font-mono font-semibold bg-cyan-500/20 text-cyan-300 border border-cyan-500/40 transition'
      : 'shrink-0 px-2.5 py-1 rounded-lg text-[10px] font-mono font-semibold bg-slate-800 text-slate-400 border border-slate-700 hover:text-slate-200 transition';
  }

  renderFeed();
  renderBanners();
  renderHTN();
  renderExtensions();
  renderSessionTree();
  renderMemory();
  renderTUI();
  renderAblationMatrix();
  liveRunPanel?.syncFromSnapshot(snap);
  refreshSessionsList();
}

async function refreshSessionsList() {
  try {
    const data = await apiFetch('/api/sessions');
    uiState.sessions = data.sessions || [];
    renderSidebar();
  } catch (_) {}
}

function openSessionWS(sessionId) {
  connectWS(sessionId, {
    onSnapshot: snap => applySnapshot(snap),
    onTelemetry: (rec, sid) => liveRunPanel?.ingestTelemetry(rec, sid),
    onNodeEvent: (node, sid) => liveRunPanel?.ingestNodeEvent(node, sid),
    onApprovalRequired: data => {
      if (uiState.snapshot) {
        uiState.snapshot.pending_approval = data;
        renderBanners();
      }
      liveRunPanel?.setPendingApproval(data);
    },
    onApprovalResolved: () => {
      if (uiState.snapshot) {
        uiState.snapshot.pending_approval = null;
        renderBanners();
      }
      liveRunPanel?.setPendingApproval(null);
    },
    onError: () => liveRunPanel?.markStopped('hata'),
  });
}

async function selectSession(sessionId) {
  uiState.activeSessionId = sessionId;
  uiState.selectedNodeId = null;
  liveRunPanel?.reset(sessionId);
  try {
    const snap = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
    if (uiState.activeSessionId !== sessionId) return;
    applySnapshot(snap);
    openSessionWS(sessionId);
  } catch (err) { showToast(`Oturum yüklenemedi: ${err.message}`); }
}

function switchView(view) {
  uiState.activeView = view;
  ['desktop', 'tui', 'blueprint'].forEach(v => {
    document.getElementById(`view-${v}`)?.classList.toggle('hidden', v !== view);
    const btn = document.getElementById(`tab-${v}`);
    if (btn) {
      btn.classList.toggle('tab-active', v === view);
      btn.classList.toggle('text-slate-400', v !== view);
    }
  });
  if (view === 'blueprint') loadExperimentsSummary();
}

function switchInspTab(tab) {
  uiState.activeInspTab = tab;
  ['htn', 'tree', 'mem', 'ext', 'live', 'auto'].forEach(t => {
    document.getElementById(`insp-panel-${t}`)?.classList.toggle('hidden', t !== tab);
  });
  document.querySelectorAll('.insp-tab').forEach(b => {
    b.classList.toggle('tab-active', b.dataset.insp === tab);
    b.classList.toggle('text-slate-400', b.dataset.insp !== tab);
  });
  if (tab === 'tree') loadSessionCheckpoints();
  else if (tab === 'auto') loadTriggersPanel();
}

async function loadWorkspaceInfo() {
  try {
    const qs = uiState.activeSessionId ? `?session_id=${encodeURIComponent(uiState.activeSessionId)}` : '';
    const info = await apiFetch(`/api/workspace${qs}`);
    renderWorkspaceInfo(info);
    updateDockerWarningBadge(info.docker_image);
  } catch (_) {}
}

async function selectWorkspacePath(targetPath) {
  const clean = (targetPath || '').trim();
  if (!clean) return;
  const msgEl = document.getElementById('workspace-picker-msg');
  if (msgEl) { msgEl.classList.add('hidden'); msgEl.textContent = ''; }
  try {
    const res = await apiFetch('/api/workspace/select', {
      method: 'POST',
      body: JSON.stringify({ path: clean, session_id: uiState.activeSessionId || null }),
    });
    renderWorkspaceInfo(res);
    updateDockerWarningBadge(res.docker_image);
    uiState.attachedFiles = [];
    renderAttachedChips();
    document.getElementById('recipe-param-bar')?.classList.add('hidden');
    document.getElementById('workspace-popover')?.classList.add('hidden');
    if (uiState.activeView === 'blueprint') loadExperimentsSummary();
    showToast(`Workspace değiştirildi: ${res.label} (${res.files_count ?? 0} dosya)`);
  } catch (err) {
    if (msgEl) { msgEl.textContent = err.message || 'Workspace değiştirilemedi'; msgEl.classList.remove('hidden'); }
    else showToast(err.message || 'Workspace değiştirilemedi');
  }
}

async function resolveApproval(decision) {
  const pending = uiState.snapshot?.pending_approval;
  if (!pending || !uiState.activeSessionId) return;
  try {
    if (isWSOpen()) {
      sendWS({ type: 'approval', request_id: pending.request_id, decision });
    } else {
      await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/approvals/${encodeURIComponent(pending.request_id)}`,
        { method: 'POST', body: JSON.stringify({ decision }) },
      );
    }
    if (decision === 'approve_session' || decision === 'always') showToast(`Bu oturumda ${pending.tool} onaylı`);
  } catch (err) { showToast(err.message); }
}

async function resolveEscalation(action) {
  const pending = uiState.snapshot?.pending_escalation;
  if (!pending || !uiState.activeSessionId) return;
  const inp = document.getElementById('escalation-input');
  const guidance = inp ? inp.value.trim() : '';
  try {
    if (isWSOpen()) {
      sendWS({ type: 'escalation', request_id: pending.request_id, action, guidance });
    } else {
      await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/escalations/${encodeURIComponent(pending.request_id)}`,
        { method: 'POST', body: JSON.stringify({ action, guidance }) },
      );
    }
    if (inp) inp.value = '';
  } catch (err) { showToast(err.message); }
}

async function undoLastRun() {
  if (!uiState.activeSessionId) return;
  try {
    const res = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/undo`, { method: 'POST' });
    showToast(res.message || (res.ok ? 'Son koşu geri alındı' : 'Geri alınacak kayıt yok'));
    const snap = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}`);
    applySnapshot(snap);
  } catch (err) { showToast(err.message || 'Geri alma hatası'); }
}

async function submitDesktopMessage() {
  if (!uiState.activeSessionId) return;
  const inp = document.getElementById('desktop-input');
  const val = inp ? inp.value.trim() : '';
  if (!val) return;
  try {
    const snap = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/messages`,
      {
        method: 'POST',
        body: JSON.stringify({
          text: val,
          attachments: uiState.attachedFiles,
          model: document.getElementById('model-select')?.value,
          perm: document.getElementById('perm-select')?.value,
        }),
      },
    );
    inp.value = '';
    applySnapshot(snap);
    if (val === '/plan') {
      document.getElementById('right-inspector')?.classList.remove('hidden');
      document.getElementById('resizer-right')?.classList.remove('hidden');
      switchInspTab('htn');
    }
  } catch (err) { showToast(err.message); }
}

async function runTuiCommand(cmd) {
  const c = (cmd || '').trim();
  if (!c || !uiState.activeSessionId) return;
  try {
    const snap = await apiFetch('/api/tui', {
      method: 'POST',
      body: JSON.stringify({ session_id: uiState.activeSessionId, command: c }),
    });
    applySnapshot(snap);
  } catch (err) { showToast(err.message); }
}

async function init() {
  bindWorkspaceAndInspectorEvents({
    applySnapshot,
    openSessionWS,
    selectSession,
    switchView,
    switchInspTab,
    loadWorkspaceInfo,
    selectWorkspacePath,
    resolveApproval,
    resolveEscalation,
    submitDesktopMessage,
    runTuiCommand,
    renderFeed,
    liveRunPanel,
  });
  initPanelResizers();
  renderAblationMatrix();
  renderAttachedChips();
  safeCreateIcons();

  try {
    const [health, modelsData, recipesData, sessionsData, profilesData] = await Promise.all([
      apiFetch('/api/health'),
      apiFetch('/api/models'),
      apiFetch('/api/recipes'),
      apiFetch('/api/sessions'),
      apiFetch('/api/profiles').catch(() => ({ profiles: [] })),
    ]);

    const profSel = document.getElementById('profile-select');
    const profs = profilesData?.profiles || [];
    if (profSel && profs.length) {
      profSel.innerHTML = profs
        .map(p => `<option value="${esc(p.name)}" title="${esc(p.description || '')}">${esc(p.name)}</option>`)
        .join('');
    }

    uiState.ollamaOnline = !!health.ollama;
    const dot = document.getElementById('ollama-dot');
    if (dot) dot.className = health.ollama ? 'w-2 h-2 rounded-full bg-emerald-400' : 'w-2 h-2 rounded-full bg-rose-500';
    updateConnectionStatus();
    const vramEl = document.getElementById('vram-label');
    if (vramEl) vramEl.textContent = health.vram_label || '8 GB VRAM';
    const wsEl = document.getElementById('workspace-label');
    if (wsEl) wsEl.textContent = `Workspace: ${health.workspace || './workspace'}`;
    const hdrWs = document.getElementById('header-workspace-label');
    if (hdrWs) hdrWs.textContent = health.workspace || './workspace';
    loadWorkspaceInfo();

    const modelSel = document.getElementById('model-select');
    const models = modelsData.models || [];
    if (modelSel && models.length) {
      modelSel.innerHTML = models.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
      if (modelsData.default) modelSel.value = modelsData.default;
    }

    uiState.recipes = recipesData.recipes || [];
    uiState.sessions = sessionsData.sessions || [];
    renderSidebar();

    if (!uiState.sessions.length) {
      const created = await apiFetch('/api/sessions', {
        method: 'POST',
        body: JSON.stringify({ model: modelsData.default || 'qwen3.5:4b', perm: 'smart' }),
      });
      applySnapshot(created);
      openSessionWS(created.session.id);
    } else {
      await selectSession(uiState.sessions[0].id);
    }

    document.getElementById('ws-status-pill')?.addEventListener('click', () => {
      if (uiState.authExpired) location.reload();
    });

    // WS bağlıyken gereksiz 5sn REST polling yapma; sadece WS kopuksa yedek olarak yenile
    setInterval(() => {
      if (!isWSOpen() && !uiState.authExpired) refreshSessionsList();
    }, 10000);
    setInterval(async () => {
      if (uiState.authExpired) return;
      try {
        const h = await apiFetch('/api/health');
        if (typeof h.ollama === 'boolean') {
          uiState.ollamaOnline = !!h.ollama;
          const dotEl = document.getElementById('ollama-dot');
          if (dotEl) dotEl.className = h.ollama ? 'w-2 h-2 rounded-full bg-emerald-400' : 'w-2 h-2 rounded-full bg-rose-500';
        }
        updateConnectionStatus();
      } catch (_) {
        uiState.wsConnected = false;
        updateConnectionStatus();
      }
    }, 15000);
  } catch (err) {
    showToast(`Başlatma hatası: ${err.message}`);
  }
}

init();
