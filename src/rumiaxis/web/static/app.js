const uiState = {
  activeView: 'desktop',
  activeInspTab: 'htn',
  activeMemTab: 'working',
  activeSessionId: null,
  selectedNodeId: null,
  selectedCondition: 'full',
  attachedFiles: [],
  expandedTools: {},
  sessions: [],
  recipes: [],
  snapshot: null,
  ollamaOnline: true,
  wsConnected: false,
  memoryQuery: '',
};

let ws = null;
let wsReconnectTimer = null;
let wsReconnectAttempts = 0;
let sessionsRefreshTimer = null;
let healthRefreshTimer = null;

const liveRunPanel = window.RumiLiveRunPanel
  ? window.RumiLiveRunPanel.createLiveRunPanel(
      document.getElementById('insp-panel-live'),
      {
        onApprovalDecision: decision => resolveApproval(decision),
        onUndoLastRun: () => undoLastRun(),
      },
    )
  : null;

function updateConnectionStatus() {
  const pill = document.getElementById('ws-status-pill');
  const dot = document.getElementById('ws-status-dot');
  const text = document.getElementById('ws-status-text');
  if (!pill || !dot || !text) return;

  if (!uiState.ollamaOnline) {
    pill.className = 'hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded-xl border border-rose-500/35 bg-rose-500/10 text-[11px] font-medium text-rose-300';
    dot.className = 'w-2 h-2 rounded-full bg-rose-500';
    text.textContent = 'Ollama kapalı';
  } else if (!uiState.wsConnected) {
    pill.className = 'hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded-xl border border-amber-500/35 bg-amber-500/10 text-[11px] font-medium text-amber-300';
    dot.className = 'w-2 h-2 rounded-full bg-amber-400 animate-pulse';
    text.textContent = 'Yeniden bağlanıyor';
  } else {
    pill.className = 'hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded-xl border border-emerald-500/30 bg-emerald-500/10 text-[11px] font-medium text-emerald-300';
    dot.className = 'w-2 h-2 rounded-full bg-emerald-400';
    text.textContent = 'Bağlı';
  }
}

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatAssistantText(raw) {
  let s = esc(raw);
  s = s.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/`([^`]+)`/g, '<code class="font-mono text-cyan-300">$1</code>');
  s = s.replace(/\n/g, '<br>');
  return s;
}

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(window._rumiToast);
  window._rumiToast = setTimeout(() => el.classList.add('hidden'), 2600);
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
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

function updateTokenBudget() {
  const snap = uiState.snapshot;
  if (!snap) return;
  const used = snap.budget?.used ?? 0;
  const limit = snap.budget?.limit ?? 8192;
  const pct = Math.min(100, Math.round((used / Math.max(1, limit)) * 100));
  document.getElementById('token-readout').textContent =
    `${used.toLocaleString('tr-TR')} / ${limit.toLocaleString('tr-TR')}`;
  const bar = document.getElementById('token-bar');
  bar.style.width = `${pct}%`;
  bar.className = pct > 70
    ? 'h-full bg-gradient-to-r from-amber-400 to-rose-400 transition-all duration-300'
    : 'h-full bg-gradient-to-r from-emerald-400 to-cyan-400 transition-all duration-300';

  const exts = snap.extensions || [];
  const activeCount = exts.filter(e => e.active).length;
  document.getElementById('sidebar-ext-count').textContent = `${activeCount}/${exts.length} eklenti`;
}

function renderSidebar() {
  const q = (document.getElementById('session-search').value || '').toLowerCase();
  const sList = document.getElementById('sessions-list');
  sList.innerHTML = uiState.sessions
    .filter(s => (s.title || '').toLowerCase().includes(q))
    .map(s => {
      const statusCls = s.status === 'çalışıyor' || s.status === 'onay bekliyor'
        ? 'text-cyan-400'
        : (s.status === 'hata' || s.status === 'eskalasyon' ? 'text-rose-400' : 'text-emerald-400');
      return `
        <button type="button" data-sess-id="${esc(s.id)}" class="sess-item w-full text-left px-2.5 py-2 rounded-xl border transition ${
          s.id === uiState.activeSessionId ? 'nav-item-active' : 'border-transparent hover:bg-slate-900/80 text-slate-400'
        }">
          <div class="text-xs font-medium truncate">${esc(s.title)}</div>
          <div class="flex items-center justify-between text-[10px] font-mono text-slate-500 mt-0.5">
            <span>${esc(s.model)}</span>
            <span class="${statusCls}">${esc(s.status)}</span>
          </div>
        </button>
      `;
    }).join('');

  function recipeRiskMeta(risk) {
    const map = {
      read_only: { label: 'salt-okunur', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' },
      workspace_write: { label: 'düzenleme', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' },
      exec_or_external: { label: 'sandbox', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' },
      destructive: { label: 'yıkıcı', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' },
    };
    return map[risk] || map.workspace_write;
  }

  document.getElementById('recipes-list').innerHTML = uiState.recipes.map(r => {
    const rm = recipeRiskMeta(r.risk);
    const tokLabel = r.estimated_tokens ? `~${r.estimated_tokens}t` : '';
    const hasParams = Array.isArray(r.parameters) && r.parameters.length > 0;
    const delBtn = r.user_created
      ? `<span data-del-recipe="${esc(r.id)}" title="Tarifi sil" class="recipe-del-btn text-slate-500 hover:text-rose-400 px-1 text-xs leading-none">&times;</span>`
      : '';
    return `
    <div class="recipe-row relative group">
      <button type="button" data-recipe-id="${esc(r.id)}" class="recipe-item w-full text-left px-2.5 py-2 rounded-xl border border-slate-800/70 bg-slate-900/40 hover:border-indigo-500/40 hover:bg-indigo-500/10 transition space-y-1">
        <div class="flex items-center gap-2">
          <i data-lucide="${esc(r.icon || 'sparkles')}" class="w-3.5 h-3.5 text-indigo-300 shrink-0"></i>
          <span class="text-xs font-medium text-slate-200 truncate flex-1">${esc(r.name)}</span>
          ${hasParams ? '<span class="text-[9px] font-mono text-indigo-300/90 shrink-0">⚙</span>' : ''}
          ${delBtn}
        </div>
        <div class="flex items-center justify-between gap-1 text-[9px] font-mono">
          <span class="px-1.5 py-0.5 rounded border ${rm.cls}">${esc(rm.label)}</span>
          <span class="text-slate-400 truncate">${esc(r.profile || 'full')}${tokLabel ? ` · ${tokLabel}` : ''}</span>
        </div>
      </button>
    </div>
  `;
  }).join('');
  lucide.createIcons();
}

function renderAttachedChips() {
  const el = document.getElementById('attached-chips');
  el.innerHTML = uiState.attachedFiles.map((f, i) => `
    <span class="inline-flex items-center gap-1.5 text-[11px] font-mono px-2 py-0.5 rounded-lg bg-slate-800 text-cyan-200 border border-slate-700">
      <i data-lucide="file-text" class="w-3 h-3"></i>
      ${esc(f)}
      <button type="button" data-rm-file="${i}" class="rm-file hover:text-rose-300">&times;</button>
    </span>
  `).join('');
  lucide.createIcons();
}

function renderFeed() {
  const el = document.getElementById('agent-feed');
  const feed = uiState.snapshot?.feed || [];
  if (!feed.length) {
    el.innerHTML = `
      <div class="flex items-start gap-2.5">
        <div class="w-7 h-7 rounded-lg bg-gradient-to-br from-cyan-400/20 to-indigo-500/20 border border-cyan-500/30 flex items-center justify-center shrink-0 mt-0.5">
          <i data-lucide="cpu" class="w-3.5 h-3.5 text-cyan-300"></i>
        </div>
        <div class="flex-1 text-xs sm:text-sm text-slate-200 leading-relaxed pt-1">
          Yeni oturum hazır. Sol menüden bir tarif seçebilir veya aşağıdan doğrudan görev yazabilirsiniz.
        </div>
      </div>
    `;
    lucide.createIcons();
    return;
  }

  el.innerHTML = feed.map(item => {
    if (item.type === 'user') {
      return `
        <div class="flex justify-end">
          <div class="max-w-[85%] rounded-2xl rounded-tr-sm bg-cyan-500/15 border border-cyan-500/35 px-4 py-2.5 text-xs sm:text-sm text-slate-100 leading-relaxed whitespace-pre-wrap">${esc(item.text)}</div>
        </div>
      `;
    }
    if (item.type === 'assistant') {
      return `
        <div class="flex items-start gap-2.5">
          <div class="w-7 h-7 rounded-lg bg-gradient-to-br from-cyan-400/20 to-indigo-500/20 border border-cyan-500/30 flex items-center justify-center shrink-0 mt-0.5">
            <i data-lucide="cpu" class="w-3.5 h-3.5 text-cyan-300"></i>
          </div>
          <div class="flex-1 text-xs sm:text-sm text-slate-200 leading-relaxed pt-1">${formatAssistantText(item.text)}</div>
        </div>
      `;
    }
    const isOpen = !!uiState.expandedTools[item.id];
    const isOk = item.status === 'ok';
    const isWarn = item.status === 'warn';
    const tone = isOk
      ? 'border-emerald-500/30 bg-emerald-500/5 text-emerald-300'
      : isWarn
        ? 'border-amber-500/30 bg-amber-500/5 text-amber-300'
        : 'border-rose-500/30 bg-rose-500/5 text-rose-300';
    const badgeIcon = isOk ? 'check-circle-2' : isWarn ? 'alert-triangle' : 'x-circle';
    return `
      <div class="ml-9 rounded-xl border ${tone} overflow-hidden">
        <button type="button" data-tool-id="${esc(item.id)}" class="tool-acc w-full px-3 py-2 flex items-center justify-between gap-2 text-left hover:bg-white/5 transition">
          <div class="flex items-center gap-2 min-w-0">
            <i data-lucide="${badgeIcon}" class="w-3.5 h-3.5 shrink-0"></i>
            <span class="text-xs font-mono font-semibold">${esc(item.name)}</span>
            <span class="text-[11px] text-slate-400 truncate">${esc(item.summary)}</span>
          </div>
          <div class="flex items-center gap-2 shrink-0 text-[10px] font-mono text-slate-400">
            <span>${esc(item.duration)}</span>
            <i data-lucide="${isOpen ? 'chevron-up' : 'chevron-down'}" class="w-3.5 h-3.5"></i>
          </div>
        </button>
        ${isOpen ? `
          <div class="px-3 py-2.5 border-t border-slate-800/80 bg-slate-950/80 font-mono text-[11px] space-y-1.5">
            <div class="text-slate-400 break-all">args: <span class="text-slate-200">${esc(item.args)}</span></div>
            <div class="text-slate-400 whitespace-pre-wrap break-words">out: <span class="text-slate-200">${esc(item.output)}</span></div>
          </div>
        ` : ''}
      </div>
    `;
  }).join('');
  lucide.createIcons();
}

function renderHTN() {
  const el = document.getElementById('htn-tree-list');
  const htn = uiState.snapshot?.htn || [];
  if (!htn.length) {
    document.getElementById('htn-progress-label').textContent = '0/0 tamam';
    document.getElementById('htn-progress-bar').style.width = '0%';
    document.getElementById('htn-strip-label').textContent = 'HTN 0/0';
    document.getElementById('htn-strip-bar').style.width = '0%';
    el.innerHTML = '<div class="text-[11px] text-slate-500 px-2 py-2">(HTN planı boş)</div>';
    return;
  }

  const leaves = htn.filter(t => t.parent !== null);
  const targets = leaves.length ? leaves : htn;
  const doneCount = targets.filter(t => t.status === 'done').length;
  const pct = targets.length ? Math.round((doneCount / targets.length) * 100) : 0;

  document.getElementById('htn-progress-label').textContent = `${doneCount}/${targets.length} tamam`;
  document.getElementById('htn-progress-bar').style.width = `${pct}%`;
  document.getElementById('htn-strip-label').textContent = `HTN ${doneCount}/${targets.length}`;
  document.getElementById('htn-strip-bar').style.width = `${pct}%`;

  el.innerHTML = htn.map(t => {
    const isDone = t.status === 'done';
    const indent = t.parent !== null ? 'ml-3' : '';
    return `
      <button type="button" data-htn-id="${esc(t.id)}" class="htn-item ${indent} text-left px-2.5 py-2 rounded-xl border border-slate-800/80 hover:border-cyan-500/40 bg-slate-900/60 transition flex items-start gap-2">
        <i data-lucide="${isDone ? 'check-circle-2' : 'circle'}" class="w-3.5 h-3.5 mt-0.5 shrink-0 ${isDone ? 'text-emerald-400' : 'text-slate-500'}"></i>
        <span class="${isDone ? 'line-through text-slate-400' : 'text-slate-200'} leading-snug">#${esc(t.id)} ${esc(t.title)}</span>
      </button>
    `;
  }).join('');
  lucide.createIcons();
}

function renderExtensions() {
  const exts = uiState.snapshot?.extensions || [];
  document.getElementById('extensions-list').innerHTML = exts.map(ext => `
    <div class="flex items-center justify-between gap-2 px-2.5 py-2 rounded-xl bg-slate-900/70 border border-slate-800/80">
      <div class="min-w-0">
        <div class="flex items-center gap-1.5">
          <span class="text-xs font-mono font-medium text-slate-200 truncate">${esc(ext.name)}</span>
          <span class="text-[10px] font-mono text-slate-500">+${esc(ext.tokens)}t</span>
        </div>
        <div class="text-[11px] text-slate-400 truncate">${esc(ext.desc)}</div>
      </div>
      <button type="button" data-ext-id="${esc(ext.id)}" ${ext.locked ? 'disabled' : ''} class="ext-toggle shrink-0 px-2.5 py-1 rounded-lg text-[11px] font-semibold transition ${
        ext.active
          ? 'bg-cyan-500/20 text-cyan-300 border border-cyan-500/40'
          : 'bg-slate-800 text-slate-400 border border-slate-700 hover:text-slate-200'
      } ${ext.locked ? 'opacity-60 cursor-not-allowed' : ''}">
        ${ext.active ? 'Aktif' : 'Yükle'}
      </button>
    </div>
  `).join('');
  updateTokenBudget();
}

function renderSessionTree() {
  const nodes = uiState.snapshot?.nodes || [];
  const listEl = document.getElementById('session-tree-list');
  const inspEl = document.getElementById('node-inspector');

  if (!nodes.length) {
    listEl.innerHTML = '<div class="text-[11px] text-slate-500 px-2 py-2">(henüz düğüm yok)</div>';
    inspEl.innerHTML = '<div class="text-slate-500">Bir görev gönderildiğinde SessionTree düğümleri burada görünür.</div>';
    return;
  }

  if (!nodes.some(n => n.id === uiState.selectedNodeId)) {
    uiState.selectedNodeId = uiState.snapshot?.head_id || nodes[nodes.length - 1].id;
  }

  listEl.innerHTML = nodes.map(n => {
    const isSel = n.id === uiState.selectedNodeId;
    const isFailed = n.branch === 'failed';
    const indent = n.parent ? (isFailed ? 'ml-3' : 'ml-2') : '';
    return `
      <button type="button" data-node-id="${esc(n.id)}" class="node-btn ${indent} text-left px-2.5 py-1.5 rounded-lg border transition flex items-center justify-between ${
        isSel ? 'node-active' : 'border-slate-800/80 bg-slate-900/50 hover:border-slate-700'
      }">
        <span class="font-mono text-[11px] truncate ${isFailed ? 'text-rose-400 line-through' : 'text-slate-200'}">${esc(n.label)}</span>
        <span class="text-[10px] font-mono text-slate-500 ml-2">${esc(n.tokens)}t</span>
      </button>
    `;
  }).join('');

  const active = nodes.find(n => n.id === uiState.selectedNodeId) || nodes[0];
  const running = !!uiState.snapshot?.session?.running;
  inspEl.innerHTML = `
    <div class="text-cyan-300 mb-1">${esc(active.id)} · parent=${esc(active.parent || 'root')} · ${esc(active.latency)}</div>
    <div class="text-slate-300 leading-relaxed whitespace-pre-wrap break-words">${esc(active.detail || '(içerik yok)')}</div>
    ${!running ? `
      <button id="btn-node-checkout" type="button" data-node-id="${esc(active.id)}" class="mt-2.5 w-full px-2.5 py-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-300 border border-cyan-500/40 text-[11px] font-semibold transition">
        Bu düğümden dallan
      </button>
    ` : ''}
  `;
}

function renderMemoryItems(tier, items) {
  const el = document.getElementById('memory-content');
  if (tier === 'working') {
    const lines = (items || []).filter(Boolean);
    if (!lines.length) {
      el.innerHTML = '<div class="text-[11px] text-slate-500">(kayıt yok)</div>';
      return;
    }
    el.innerHTML = lines.map(line =>
      `<div class="p-2 rounded-lg bg-slate-900/80 border border-slate-800 whitespace-pre-wrap break-words">${esc(line)}</div>`
    ).join('');
  } else if (tier === 'fts') {
    const rules = uiState.snapshot?.memory?.rules || [];
    const rows = (items || []).filter(r => r.kind !== 'user_rule');
    const rulesHtml = `
      <div class="rounded-xl border border-indigo-500/35 bg-indigo-950/20 p-2 space-y-2">
        <div class="flex items-center justify-between">
          <span class="text-[10px] font-semibold uppercase tracking-wider text-indigo-300">Kullanıcı Kuralları (Sabit)</span>
          <span class="text-[10px] font-mono text-slate-400">${rules.length} kural</span>
        </div>
        <div class="flex gap-1.5">
          <input id="mem-rule-input" type="text" placeholder="Yeni tercih kuralı (örn. Yanıtları Türkçe kısa tut)" class="flex-1 bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 text-[11px] text-slate-100 focus:outline-none focus:border-indigo-400" />
          <button type="button" id="btn-add-mem-rule" class="px-2 py-1 rounded-lg bg-indigo-500 hover:bg-indigo-400 text-slate-950 text-[11px] font-semibold">Ekle</button>
        </div>
        <div class="space-y-1.5">
          ${rules.length ? rules.map(rule => `
            <div class="flex items-center gap-1.5 bg-slate-900/90 border border-slate-800 rounded-lg px-2 py-1">
              <input type="text" data-edit-rule-input="${esc(rule.id)}" value="${esc(rule.text)}" class="flex-1 bg-transparent text-[11px] text-slate-200 focus:outline-none" />
              <button type="button" data-save-rule="${esc(rule.id)}" class="text-[10px] text-emerald-300 hover:text-emerald-200 font-semibold px-1">Kaydet</button>
              <button type="button" data-del-rule="${esc(rule.id)}" class="text-xs text-slate-500 hover:text-rose-400 px-1">&times;</button>
            </div>
          `).join('') : '<div class="text-[10px] text-slate-500">Henüz kayıtlı kullanıcı kuralı yok.</div>'}
        </div>
      </div>
    `;
    const ftsHtml = rows.length
      ? rows.map(r =>
          `<div class="p-2 rounded-lg bg-slate-900/80 border border-slate-800 font-mono text-[11px] break-words">[${esc(r.kind)}] ${esc(r.text)}</div>`
        ).join('')
      : '<div class="text-[11px] text-slate-500">(FTS5 bellek kaydı yok)</div>';
    el.innerHTML = rulesHtml + ftsHtml;

    const addBtn = el.querySelector('#btn-add-mem-rule');
    const ruleInput = el.querySelector('#mem-rule-input');
    if (addBtn && ruleInput) {
      addBtn.addEventListener('click', async () => {
        const text = ruleInput.value.trim();
        if (!text) return;
        try {
          const res = await apiFetch('/api/memory/rules', {
            method: 'POST',
            body: JSON.stringify({ text }),
          });
          if (uiState.snapshot?.memory) uiState.snapshot.memory.rules = res.rules || [];
          renderMemory();
          showToast('Kullanıcı kuralı eklendi');
        } catch (err) {
          showToast(err.message || 'Kural eklenemedi');
        }
      });
    }
    el.querySelectorAll('[data-save-rule]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const id = btn.dataset.saveRule;
        const inp = el.querySelector(`[data-edit-rule-input="${id}"]`);
        if (!inp) return;
        try {
          const res = await apiFetch(`/api/memory/rules/${encodeURIComponent(id)}`, {
            method: 'PUT',
            body: JSON.stringify({ text: inp.value }),
          });
          if (uiState.snapshot?.memory) uiState.snapshot.memory.rules = res.rules || [];
          renderMemory();
          showToast('Kural güncellendi');
        } catch (err) {
          showToast(err.message || 'Kural güncellenemedi');
        }
      });
    });
    el.querySelectorAll('[data-del-rule]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const id = btn.dataset.delRule;
        try {
          const res = await apiFetch(`/api/memory/rules/${encodeURIComponent(id)}`, {
            method: 'DELETE',
          });
          if (uiState.snapshot?.memory) uiState.snapshot.memory.rules = res.rules || [];
          renderMemory();
          showToast('Kural silindi');
        } catch (err) {
          showToast(err.message || 'Kural silinemedi');
        }
      });
    });
  } else {
    const eps = items || [];
    if (!eps.length) {
      el.innerHTML = '<div class="text-[11px] text-slate-500">(kayıt yok)</div>';
      return;
    }
    el.innerHTML = eps.map(ep => {
      const ok = ep.outcome === 'done';
      const tone = ok
        ? 'bg-emerald-500/10 border-emerald-500/30'
        : 'bg-rose-500/10 border-rose-500/30';
      return `<div class="p-2 rounded-lg border ${tone} text-[11px] break-words">[${esc(ep.outcome)} · ${esc(ep.steps)} adım] ${esc(ep.goal)} -> ${esc(ep.lesson)}</div>`;
    }).join('');
  }
}

async function queryMemoryLive() {
  const tier = uiState.activeMemTab;
  const q = uiState.memoryQuery.trim();
  if (!q) {
    const mem = uiState.snapshot?.memory || { working: [], fts: [], episodic: [] };
    renderMemoryItems(tier, mem[tier] || []);
    return;
  }
  try {
    const sid = uiState.activeSessionId ? `&session_id=${encodeURIComponent(uiState.activeSessionId)}` : '';
    const data = await apiFetch(`/api/memory/${encodeURIComponent(tier)}?q=${encodeURIComponent(q)}${sid}`);
    renderMemoryItems(tier, data.items || []);
  } catch (err) {
    showToast(`Bellek sorgu hatası: ${err.message}`);
  }
}

function renderMemory() {
  if (uiState.memoryQuery.trim()) {
    queryMemoryLive();
    return;
  }
  const mem = uiState.snapshot?.memory || { working: [], fts: [], episodic: [] };
  renderMemoryItems(uiState.activeMemTab, mem[uiState.activeMemTab] || []);
}

function renderTUI() {
  const borderMap = {
    cyan: 'border-cyan-500/40 text-cyan-300',
    blue: 'border-blue-500/40 text-blue-300',
    rose: 'border-rose-500/40 text-rose-300',
    emerald: 'border-emerald-500/40 text-emerald-300',
    amber: 'border-amber-500/40 text-amber-300',
    violet: 'border-violet-500/40 text-violet-300',
  };
  const el = document.getElementById('tui-output');
  const logs = uiState.snapshot?.tui || [];
  el.innerHTML = logs.map(log => `
    <div class="rounded-lg border p-3 bg-slate-950/80 ${borderMap[log.color] || borderMap.cyan}">
      <div class="text-[11px] font-semibold mb-1">╭─ ${esc(log.title)}</div>
      <div class="text-slate-200 whitespace-pre-wrap leading-relaxed pl-2">${esc(log.body)}</div>
    </div>
  `).join('');
  el.scrollTop = el.scrollHeight;
}

function renderAblationMatrix() {
  const liveComps = uiState.snapshot?.ablation?.components;
  const liveCond = uiState.snapshot?.ablation?.condition || uiState.selectedCondition;
  uiState.selectedCondition = liveCond;

  document.querySelectorAll('.cond-btn').forEach(b =>
    b.classList.toggle('tab-active', b.dataset.cond === uiState.selectedCondition)
  );

  const fallbackSpecs = [
    { name: 'AgentLoop + fs_core', desc: 'Yalın çekirdek ve izole dosya araçları', in: ['baseline', 'stateful', 'no_audit', 'full'] },
    { name: 'WorkingMemory + SQLite', desc: 'Tur sınırından budama ve kontrol noktası', in: ['stateful', 'no_audit', 'full'] },
    { name: 'LoopGuard + RecoveryHook', desc: 'RETRY_SAME, ipucu ve SessionTree dallanma', in: ['no_audit', 'full'] },
    { name: 'AuditorHook + CodeVerifier', desc: 'Salt okunur doğrulama + py_compile/pytest', in: ['full'] },
    { name: 'HTNPlanner + Manager–Executor', desc: 'Taze bağlamlı alt görev yürütme', in: ['full'] },
    { name: 'EpisodicMemory (FTS5)', desc: 'Geçmiş görev deneyimlerini geri çağırma', in: ['full'] },
    { name: 'Progressive Disclosure', desc: 'shell_sandbox ve mcp_bridge talep üzerine', in: ['stateful', 'no_audit', 'full'] },
    { name: 'TracerHook + Failure Taxonomy', desc: 'trace_{run_id}.jsonl ve Wilson %95 GA', in: ['baseline', 'stateful', 'no_audit', 'full'] },
  ];

  const items = Array.isArray(liveComps) && liveComps.length
    ? liveComps
    : fallbackSpecs.map(s => ({ name: s.name, desc: s.desc, active: s.in.includes(uiState.selectedCondition) }));

  document.getElementById('ablation-grid').innerHTML = items.map(s => {
    const on = !!s.active;
    return `
      <div class="rounded-xl p-3.5 border transition ${on ? 'border-cyan-500/40 bg-cyan-500/10' : 'border-slate-800 bg-slate-900/40 opacity-50'}">
        <div class="flex items-center justify-between gap-2 mb-1">
          <span class="text-xs font-semibold ${on ? 'text-white' : 'text-slate-400'}">${esc(s.name)}</span>
          <span class="text-[10px] font-mono px-1.5 py-0.5 rounded ${on ? 'bg-emerald-500/20 text-emerald-300' : 'bg-slate-800 text-slate-500'}">${on ? 'AÇIK' : 'KAPALI'}</span>
        </div>
        <p class="text-[11px] text-slate-400 leading-snug">${esc(s.desc)}</p>
      </div>
    `;
  }).join('');
}

function renderBanners() {
  const approval = uiState.snapshot?.pending_approval;
  const appEl = document.getElementById('approval-banner');
  if (approval) {
    document.getElementById('approval-risk').textContent = approval.risk || 'exec_or_external';
    document.getElementById('approval-text').textContent = approval.text || '';
    document.getElementById('approval-subtitle').textContent = approval.subtitle || '';
    const filesEl = document.getElementById('approval-files');
    if (filesEl) {
      const files = Array.isArray(approval.affected_files) ? approval.affected_files : [];
      if (files.length) {
        filesEl.innerHTML = files
          .map(f => `<span class="text-[10px] font-mono px-1.5 py-0.5 rounded bg-slate-900 border border-slate-700 text-amber-200">${esc(f)}</span>`)
          .join('');
        filesEl.classList.remove('hidden');
      } else {
        filesEl.innerHTML = '';
        filesEl.classList.add('hidden');
      }
    }
    const diffEl = document.getElementById('approval-diff');
    if (diffEl) {
      if (approval.diff) {
        diffEl.textContent = approval.diff;
        diffEl.classList.remove('hidden');
      } else {
        diffEl.textContent = '';
        diffEl.classList.add('hidden');
      }
    }
    const alwaysBtn = document.getElementById('btn-approve-always');
    if (alwaysBtn) {
      alwaysBtn.classList.toggle('hidden', approval.allow_session_bypass === false);
    }
    appEl.classList.remove('hidden');
  } else {
    appEl.classList.add('hidden');
  }

  const escData = uiState.snapshot?.pending_escalation;
  const escEl = document.getElementById('escalation-banner');
  if (escData) {
    document.getElementById('escalation-text').textContent = escData.summary || '';
    escEl.classList.remove('hidden');
  } else {
    escEl.classList.add('hidden');
  }
}

function applyBadge(status) {
  const badge = document.getElementById('active-session-badge');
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

function applySnapshot(snap) {
  if (!snap || !snap.session) return;
  uiState.snapshot = snap;
  uiState.activeSessionId = snap.session.id;

  document.getElementById('active-session-title').textContent = snap.session.title;
  applyBadge(snap.session.status);

  const modelSel = document.getElementById('model-select');
  if (snap.session.model) {
    if (![...modelSel.options].some(o => o.value === snap.session.model)) {
      const opt = document.createElement('option');
      opt.value = snap.session.model;
      opt.textContent = snap.session.model;
      modelSel.appendChild(opt);
    }
    modelSel.value = snap.session.model;
  }
  const permSel = document.getElementById('perm-select');
  if (snap.session.perm) {
    permSel.value = snap.session.perm;
  }

  renderFeed();
  renderBanners();
  renderHTN();
  renderExtensions();
  renderSessionTree();
  renderMemory();
  renderTUI();
  renderAblationMatrix();
  if (liveRunPanel) {
    liveRunPanel.syncFromSnapshot(snap);
  }
  refreshSessionsList();
}

async function refreshSessionsList() {
  try {
    const data = await apiFetch('/api/sessions');
    uiState.sessions = data.sessions || [];
    renderSidebar();
  } catch (_) {
    // sessiz geç
  }
}

function connectWS(sessionId) {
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
  const socket = new WebSocket(`${proto}//${location.host}/ws/${encodeURIComponent(socketSessionId)}`);
  ws = socket;

  socket.onopen = () => {
    if (socket !== ws || uiState.activeSessionId !== socketSessionId) return;
    wsReconnectAttempts = 0;
    uiState.wsConnected = true;
    updateConnectionStatus();
  };

  socket.onmessage = ev => {
    // Eski soketten geç gelen mesaj yeni oturumun paneline düşmesin
    if (socket !== ws || uiState.activeSessionId !== socketSessionId) return;
    try {
      const msg = JSON.parse(ev.data);
      if (msg.session_id && msg.session_id !== socketSessionId) return;
      if (msg.type === 'snapshot' && msg.data) {
        if (msg.data.session && msg.data.session.id !== socketSessionId) return;
        applySnapshot(msg.data);
      } else if (msg.type === 'telemetry' && msg.data) {
        if (liveRunPanel) {
          liveRunPanel.ingestTelemetry(msg.data, socketSessionId);
        }
      } else if (msg.type === 'event' && msg.node) {
        if (liveRunPanel) {
          liveRunPanel.ingestNodeEvent(msg.node, socketSessionId);
        }
      } else if (msg.type === 'approval_required' && msg.data) {
        if (uiState.snapshot) {
          uiState.snapshot.pending_approval = msg.data;
          renderBanners();
        }
        if (liveRunPanel) {
          liveRunPanel.setPendingApproval(msg.data);
        }
      } else if (msg.type === 'approval_resolved') {
        if (uiState.snapshot) {
          uiState.snapshot.pending_approval = null;
          renderBanners();
        }
        if (liveRunPanel) {
          liveRunPanel.setPendingApproval(null);
        }
      } else if (msg.type === 'error' && msg.detail) {
        showToast(msg.detail);
        if (liveRunPanel) {
          liveRunPanel.markStopped('hata');
        }
      }
    } catch (_) {
      // geçersiz çerçeve
    }
  };

  socket.onclose = () => {
    if (socket !== ws) return;
    uiState.wsConnected = false;
    updateConnectionStatus();
    if (uiState.activeSessionId === socketSessionId) {
      const delay = Math.min(15000, 1000 * Math.pow(2, wsReconnectAttempts));
      wsReconnectAttempts += 1;
      wsReconnectTimer = setTimeout(() => connectWS(socketSessionId), delay);
    }
  };
}

async function selectSession(sessionId) {
  uiState.activeSessionId = sessionId;
  uiState.selectedNodeId = null;
  if (liveRunPanel) {
    liveRunPanel.reset(sessionId);
  }
  try {
    const snap = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
    if (uiState.activeSessionId !== sessionId) return;
    applySnapshot(snap);
    connectWS(sessionId);
  } catch (err) {
    showToast(`Oturum yüklenemedi: ${err.message}`);
  }
}

function switchView(view) {
  uiState.activeView = view;
  ['desktop', 'tui', 'blueprint'].forEach(v => {
    document.getElementById(`view-${v}`).classList.toggle('hidden', v !== view);
    const btn = document.getElementById(`tab-${v}`);
    btn.classList.toggle('tab-active', v === view);
    btn.classList.toggle('text-slate-400', v !== view);
  });
}

function switchInspTab(tab) {
  uiState.activeInspTab = tab;
  ['htn', 'tree', 'mem', 'ext', 'live'].forEach(t => {
    document.getElementById(`insp-panel-${t}`).classList.toggle('hidden', t !== tab);
  });
  document.querySelectorAll('.insp-tab').forEach(b => {
    b.classList.toggle('tab-active', b.dataset.insp === tab);
    b.classList.toggle('text-slate-400', b.dataset.insp !== tab);
  });
}

// Event Bindings
document.getElementById('tab-desktop').addEventListener('click', () => switchView('desktop'));
document.getElementById('tab-tui').addEventListener('click', () => switchView('tui'));
document.getElementById('tab-blueprint').addEventListener('click', () => switchView('blueprint'));

document.getElementById('btn-toggle-sidebar').addEventListener('click', () => {
  document.getElementById('goose-sidebar').classList.toggle('hidden');
});
document.getElementById('btn-toggle-inspector').addEventListener('click', () => {
  document.getElementById('right-inspector').classList.toggle('hidden');
});
document.getElementById('btn-open-htn-strip').addEventListener('click', () => {
  document.getElementById('right-inspector').classList.remove('hidden');
  switchInspTab('htn');
});

document.querySelectorAll('.insp-tab').forEach(b =>
  b.addEventListener('click', () => switchInspTab(b.dataset.insp))
);

document.querySelectorAll('.mem-tab').forEach(btn => {
  btn.addEventListener('click', () => {
    uiState.activeMemTab = btn.dataset.mem;
    document.querySelectorAll('.mem-tab').forEach(b => {
      b.classList.toggle('tab-active', b.dataset.mem === uiState.activeMemTab);
      b.classList.toggle('text-slate-400', b.dataset.mem !== uiState.activeMemTab);
    });
    renderMemory();
  });
});

document.getElementById('memory-search')?.addEventListener('input', e => {
  uiState.memoryQuery = e.target.value || '';
  renderMemory();
});

document.getElementById('session-search').addEventListener('input', renderSidebar);

document.getElementById('sessions-list').addEventListener('click', e => {
  const btn = e.target.closest('.sess-item');
  if (!btn) return;
  selectSession(btn.dataset.sessId);
});

async function applyRecipeToActiveSession(recipe, params = {}) {
  const input = document.getElementById('desktop-input');
  if (!uiState.activeSessionId) {
    input.value = recipe.prompt || '';
    input.focus();
    return;
  }
  try {
    const res = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/apply-recipe`,
      {
        method: 'POST',
        body: JSON.stringify({ recipe_id: recipe.id, params }),
      },
    );
    if (res.snapshot) {
      applySnapshot(res.snapshot);
    }
    input.value = res.prompt || recipe.prompt || '';
    input.focus();
    const bar = document.getElementById('recipe-param-bar');
    if (bar) bar.classList.add('hidden');
    showToast(`Tarif uygulandı: ${recipe.name} (${res.profile} · ~${res.estimated_tokens}t)`);
  } catch (err) {
    showToast(err.message || 'Tarif uygulanamadı');
  }
}

async function openRecipeParamForm(recipe) {
  const bar = document.getElementById('recipe-param-bar');
  if (!bar) return applyRecipeToActiveSession(recipe, {});
  const params = Array.isArray(recipe.parameters) ? recipe.parameters : [];
  if (!params.length) {
    bar.classList.add('hidden');
    return applyRecipeToActiveSession(recipe, {});
  }

  let wsFiles = [];
  if (params.some(p => p.type === 'workspace_file')) {
    try {
      const fdata = await apiFetch('/api/files');
      wsFiles = Array.isArray(fdata.files) ? fdata.files : [];
    } catch (_) {
      wsFiles = [];
    }
  }

  const fieldsHtml = params.map(p => {
    const defVal = p.default || '';
    if (p.type === 'workspace_file') {
      const opts = Array.from(new Set([...(defVal ? [defVal] : []), ...wsFiles]));
      return `
        <label class="flex flex-col gap-0.5 text-[11px]">
          <span class="text-slate-400 font-medium">${esc(p.label || p.name)}</span>
          <select data-rparam="${esc(p.name)}" class="bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 text-xs font-mono text-cyan-200 focus:outline-none focus:border-indigo-400">
            ${opts.map(f => `<option value="${esc(f)}" ${f === defVal ? 'selected' : ''}>${esc(f)}</option>`).join('')}
          </select>
        </label>
      `;
    }
    if (p.type === 'select' && Array.isArray(p.options) && p.options.length) {
      return `
        <label class="flex flex-col gap-0.5 text-[11px]">
          <span class="text-slate-400 font-medium">${esc(p.label || p.name)}</span>
          <select data-rparam="${esc(p.name)}" class="bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 text-xs font-mono text-slate-100 focus:outline-none focus:border-indigo-400">
            ${p.options.map(o => `<option value="${esc(o)}" ${o === defVal ? 'selected' : ''}>${esc(o)}</option>`).join('')}
          </select>
        </label>
      `;
    }
    return `
      <label class="flex flex-col gap-0.5 text-[11px]">
        <span class="text-slate-400 font-medium">${esc(p.label || p.name)}</span>
        <input type="text" data-rparam="${esc(p.name)}" value="${esc(defVal)}" class="bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 text-xs font-mono text-slate-100 focus:outline-none focus:border-indigo-400" />
      </label>
    `;
  }).join('');

  bar.innerHTML = `
    <div class="flex items-center justify-between gap-2">
      <div class="flex items-center gap-2 min-w-0">
        <span class="text-xs font-semibold text-indigo-300 truncate">${esc(recipe.name)}</span>
        <span class="text-[10px] font-mono px-1.5 py-0.5 rounded bg-indigo-500/15 text-indigo-200 border border-indigo-500/30">${esc(recipe.profile || 'full')} · ~${esc(recipe.estimated_tokens || 0)}t</span>
      </div>
      <button type="button" id="btn-recipe-cancel" class="text-slate-400 hover:text-slate-200 text-xs px-1.5">&times;</button>
    </div>
    ${recipe.description ? `<p class="text-[11px] text-slate-400">${esc(recipe.description)}</p>` : ''}
    <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">${fieldsHtml}</div>
    <div id="recipe-preflight-box" class="text-[11px] font-mono text-slate-400">Ön kontrol yapılıyor...</div>
    <div class="flex items-center justify-end gap-2 pt-1">
      <button type="button" id="btn-recipe-apply" class="px-3 py-1 rounded-lg bg-indigo-500 hover:bg-indigo-400 text-slate-950 text-xs font-semibold transition">
        Tarifi Uygula (Profil + HTN)
      </button>
    </div>
  `;
  bar.classList.remove('hidden');

  async function refreshPreflight() {
    const pfBox = bar.querySelector('#recipe-preflight-box');
    if (!pfBox) return;
    const collected = {};
    bar.querySelectorAll('[data-rparam]').forEach(el => {
      collected[el.dataset.rparam] = el.value;
    });
    try {
      const pf = await apiFetch(`/api/recipes/${encodeURIComponent(recipe.id)}/preflight`, {
        method: 'POST',
        body: JSON.stringify({ params: collected, perm: document.getElementById('perm-select')?.value || null }),
      });
      if (pf.ok && (!pf.warnings || !pf.warnings.length)) {
        pfBox.className = 'text-[11px] font-mono text-emerald-300';
        pfBox.textContent = '✓ Ön kontrol hazır';
      } else if (pf.ok) {
        pfBox.className = 'text-[11px] font-mono text-amber-300';
        pfBox.textContent = `⚠ ${pf.warnings.join(' · ')}`;
      } else {
        pfBox.className = 'text-[11px] font-mono text-rose-300';
        pfBox.textContent = `✗ Engel: ${pf.blockers.join(' · ')}`;
      }
    } catch (_) {
      pfBox.textContent = '';
    }
  }
  bar.querySelectorAll('[data-rparam]').forEach(el => {
    el.addEventListener('change', refreshPreflight);
  });
  refreshPreflight();

  bar.querySelector('#btn-recipe-cancel').addEventListener('click', () => {
    bar.classList.add('hidden');
  });
  bar.querySelector('#btn-recipe-apply').addEventListener('click', () => {
    const collected = {};
    bar.querySelectorAll('[data-rparam]').forEach(el => {
      collected[el.dataset.rparam] = el.value;
    });
    applyRecipeToActiveSession(recipe, collected);
  });
}

document.getElementById('recipes-list').addEventListener('click', async e => {
  const delEl = e.target.closest('.recipe-del-btn');
  if (delEl) {
    e.stopPropagation();
    const rid = delEl.dataset.delRecipe;
    try {
      const res = await apiFetch(`/api/recipes/${encodeURIComponent(rid)}`, { method: 'DELETE' });
      uiState.recipes = res.recipes || uiState.recipes.filter(x => x.id !== rid);
      renderSidebar();
      showToast(`Tarif silindi: ${rid}`);
    } catch (err) {
      showToast(err.message || 'Tarif silinemedi');
    }
    return;
  }
  const btn = e.target.closest('.recipe-item');
  if (!btn) return;
  const r = uiState.recipes.find(x => x.id === btn.dataset.recipeId);
  if (r) {
    openRecipeParamForm(r);
  }
});

const saveRecipeBar = document.getElementById('save-recipe-bar');
const saveRecipeNameEl = document.getElementById('save-recipe-name');
document.getElementById('btn-save-recipe-open')?.addEventListener('click', () => {
  if (!saveRecipeBar) return;
  saveRecipeBar.classList.toggle('hidden');
  if (!saveRecipeBar.classList.contains('hidden') && saveRecipeNameEl) {
    saveRecipeNameEl.value = uiState.snapshot?.session?.title || '';
    saveRecipeNameEl.focus();
  }
});
document.getElementById('btn-save-recipe-cancel')?.addEventListener('click', () => {
  saveRecipeBar?.classList.add('hidden');
});
document.getElementById('btn-save-recipe-confirm')?.addEventListener('click', async () => {
  if (!uiState.activeSessionId || !saveRecipeNameEl) return;
  const name = saveRecipeNameEl.value.trim();
  if (!name) {
    showToast('Lütfen bir tarif adı girin');
    return;
  }
  try {
    const res = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/save-recipe`,
      { method: 'POST', body: JSON.stringify({ name }) },
    );
    uiState.recipes = res.recipes || uiState.recipes;
    renderSidebar();
    saveRecipeBar?.classList.add('hidden');
    showToast(`Tarif kaydedildi: ${res.recipe?.name || name}`);
  } catch (err) {
    showToast(err.message || 'Tarif kaydedilemedi');
  }
});

document.getElementById('btn-new-session').addEventListener('click', async () => {
  try {
    const snap = await apiFetch('/api/sessions', {
      method: 'POST',
      body: JSON.stringify({
        model: document.getElementById('model-select').value,
        perm: document.getElementById('perm-select').value,
      }),
    });
    uiState.attachedFiles = [];
    renderAttachedChips();
    if (liveRunPanel) {
      liveRunPanel.reset(snap.session.id);
    }
    applySnapshot(snap);
    connectWS(snap.session.id);
    showToast('Yeni oturum oluşturuldu');
  } catch (err) {
    showToast(`Oturum oluşturulamadı: ${err.message}`);
  }
});

document.getElementById('agent-feed').addEventListener('click', e => {
  const btn = e.target.closest('.tool-acc');
  if (!btn) return;
  const id = btn.dataset.toolId;
  uiState.expandedTools[id] = !uiState.expandedTools[id];
  renderFeed();
});

document.getElementById('htn-tree-list').addEventListener('click', async e => {
  const btn = e.target.closest('.htn-item');
  if (!btn || !uiState.activeSessionId) return;
  const taskId = Number(btn.dataset.htnId);
  if (taskId === 0) return;
  try {
    const snap = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/htn/${taskId}/toggle`,
      { method: 'POST' }
    );
    applySnapshot(snap);
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('extensions-list').addEventListener('click', async e => {
  const btn = e.target.closest('.ext-toggle');
  if (!btn || btn.disabled || !uiState.activeSessionId) return;
  const extId = btn.dataset.extId;
  const current = (uiState.snapshot?.extensions || []).find(x => x.id === extId);
  if (!current) return;
  const nextActive = !current.active;
  try {
    const snap = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/extensions/${encodeURIComponent(extId)}/toggle`,
      { method: 'POST', body: JSON.stringify({ active: nextActive }) }
    );
    applySnapshot(snap);
    showToast(`${current.name}: ${nextActive ? 'etkinleştirildi' : 'kapatıldı'}`);
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('session-tree-list').addEventListener('click', e => {
  const btn = e.target.closest('.node-btn');
  if (!btn) return;
  uiState.selectedNodeId = btn.dataset.nodeId;
  renderSessionTree();
});

document.getElementById('node-inspector').addEventListener('click', async e => {
  const btn = e.target.closest('#btn-node-checkout');
  if (!btn || !uiState.activeSessionId) return;
  try {
    const snap = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/checkout`,
      { method: 'POST', body: JSON.stringify({ node_id: btn.dataset.nodeId }) }
    );
    applySnapshot(snap);
    showToast(`Dallanıldı: ${btn.dataset.nodeId}`);
  } catch (err) {
    showToast(err.message);
  }
});

// Workspace File Popover & Upload
const attachPopover = document.getElementById('attach-popover');
const attachFilesList = document.getElementById('attach-files-list');
const fileUploadInput = document.getElementById('file-upload-input');

function renderWorkspaceFilesList(files) {
  if (!files.length) {
    attachFilesList.innerHTML = '<div class="px-2.5 py-2 text-[11px] text-slate-500">Workspace içinde dosya yok</div>';
    return;
  }
  attachFilesList.innerHTML = files.map(f => `
    <button type="button" data-file-pick="${esc(f)}" class="file-pick w-full text-left px-2.5 py-1.5 rounded-lg text-[11px] font-mono text-slate-200 hover:bg-cyan-500/15 hover:text-cyan-200 truncate transition">
      ${esc(f)}
    </button>
  `).join('');
}

document.getElementById('btn-attach-ctx').addEventListener('click', async e => {
  e.stopPropagation();
  if (!attachPopover.classList.contains('hidden')) {
    attachPopover.classList.add('hidden');
    return;
  }
  try {
    const data = await apiFetch('/api/files');
    renderWorkspaceFilesList(data.files || []);
    attachPopover.classList.remove('hidden');
    lucide.createIcons();
  } catch (err) {
    showToast(`Dosyalar listelenemedi: ${err.message}`);
  }
});

document.getElementById('btn-upload-files').addEventListener('click', e => {
  e.stopPropagation();
  fileUploadInput.click();
});

fileUploadInput.addEventListener('change', async () => {
  const picked = Array.from(fileUploadInput.files || []);
  if (!picked.length) return;
  const form = new FormData();
  picked.forEach(file => form.append('files', file));
  try {
    const resp = await fetch('/api/files/upload', { method: 'POST', body: form });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error((data && data.detail) || `HTTP ${resp.status}`);
    }
    const uploaded = data.uploaded || [];
    uploaded.forEach(name => {
      if (!uiState.attachedFiles.includes(name)) {
        uiState.attachedFiles.push(name);
      }
    });
    renderAttachedChips();
    renderWorkspaceFilesList(data.files || []);
    attachPopover.classList.add('hidden');
    showToast(`${uploaded.length} dosya yüklendi ve bağlama eklendi`);
  } catch (err) {
    showToast(`Yükleme hatası: ${err.message}`);
  } finally {
    fileUploadInput.value = '';
  }
});

attachFilesList.addEventListener('click', e => {
  const btn = e.target.closest('.file-pick');
  if (!btn) return;
  const file = btn.dataset.filePick;
  if (!uiState.attachedFiles.includes(file)) {
    uiState.attachedFiles.push(file);
    renderAttachedChips();
  }
  attachPopover.classList.add('hidden');
});

document.addEventListener('click', e => {
  if (!attachPopover.classList.contains('hidden') && !e.target.closest('#attach-popover') && !e.target.closest('#btn-attach-ctx')) {
    attachPopover.classList.add('hidden');
  }
});

document.getElementById('attached-chips').addEventListener('click', e => {
  const btn = e.target.closest('.rm-file');
  if (!btn) return;
  uiState.attachedFiles.splice(Number(btn.dataset.rmFile), 1);
  renderAttachedChips();
});

document.querySelectorAll('.composer-chip').forEach(btn => {
  btn.addEventListener('click', () => {
    const inp = document.getElementById('desktop-input');
    inp.value = `${btn.dataset.quick} ${inp.value}`.trim();
    inp.focus();
  });
});

async function resolveApproval(decision) {
  const pending = uiState.snapshot?.pending_approval;
  if (!pending || !uiState.activeSessionId) return;
  try {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({
        type: 'approval',
        request_id: pending.request_id,
        decision,
      }));
    } else {
      await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/approvals/${encodeURIComponent(pending.request_id)}`,
        { method: 'POST', body: JSON.stringify({ decision }) }
      );
    }
    if (decision === 'approve_session' || decision === 'always') {
      showToast(`Bu oturumda ${pending.tool} onaylı`);
    }
  } catch (err) {
    showToast(err.message);
  }
}

async function undoLastRun() {
  if (!uiState.activeSessionId) return;
  try {
    const res = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/undo`, {
      method: 'POST',
    });
    showToast(res.message || (res.ok ? 'Son koşu geri alındı' : 'Geri alınacak kayıt yok'));
    const snap = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}`);
    applySnapshot(snap);
  } catch (err) {
    showToast(err.message || 'Geri alma hatası');
  }
}

document.getElementById('btn-approve-tool').addEventListener('click', () => resolveApproval('approve_once'));
document.getElementById('btn-approve-always').addEventListener('click', () => resolveApproval('approve_session'));
document.getElementById('btn-deny-tool').addEventListener('click', () => resolveApproval('deny'));

async function resolveEscalation(action) {
  const pending = uiState.snapshot?.pending_escalation;
  if (!pending || !uiState.activeSessionId) return;
  const inp = document.getElementById('escalation-input');
  const guidance = inp.value.trim();
  try {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({
        type: 'escalation',
        request_id: pending.request_id,
        action,
        guidance,
      }));
    } else {
      await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/escalations/${encodeURIComponent(pending.request_id)}`,
        { method: 'POST', body: JSON.stringify({ action, guidance }) }
      );
    }
    inp.value = '';
  } catch (err) {
    showToast(err.message);
  }
}

document.getElementById('btn-esc-continue').addEventListener('click', () => resolveEscalation('continue'));
document.getElementById('btn-esc-abort').addEventListener('click', () => resolveEscalation('abort'));

document.getElementById('btn-reset-stream').addEventListener('click', async () => {
  if (!uiState.activeSessionId) return;
  try {
    const snap = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/reset`,
      { method: 'POST' }
    );
    if (liveRunPanel) {
      liveRunPanel.reset(snap.session.id);
    }
    applySnapshot(snap);
    showToast('Akış sıfırlandı');
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('btn-sim-fault').addEventListener('click', async () => {
  if (!uiState.activeSessionId) return;
  try {
    const snap = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/fault`,
      { method: 'POST', body: JSON.stringify({ profile: 'transient' }) }
    );
    applySnapshot(snap);
    showToast('transient profil aktif: sonraki read_file/write_file zaman aşımı alacak');
  } catch (err) {
    showToast(err.message);
  }
});

async function submitDesktopMessage() {
  if (!uiState.activeSessionId) return;
  const inp = document.getElementById('desktop-input');
  const val = inp.value.trim();
  if (!val) return;
  try {
    const snap = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/messages`,
      {
        method: 'POST',
        body: JSON.stringify({
          text: val,
          attachments: uiState.attachedFiles,
          model: document.getElementById('model-select').value,
          perm: document.getElementById('perm-select').value,
        }),
      }
    );
    inp.value = '';
    applySnapshot(snap);
  } catch (err) {
    showToast(err.message);
  }
}

document.getElementById('desktop-composer').addEventListener('submit', e => {
  e.preventDefault();
  submitDesktopMessage();
});

document.getElementById('desktop-input').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    submitDesktopMessage();
  }
});

async function runTuiCommand(cmd) {
  const c = (cmd || '').trim();
  if (!c || !uiState.activeSessionId) return;
  try {
    const snap = await apiFetch('/api/tui', {
      method: 'POST',
      body: JSON.stringify({ session_id: uiState.activeSessionId, command: c }),
    });
    applySnapshot(snap);
  } catch (err) {
    showToast(err.message);
  }
}

document.querySelectorAll('.tui-quick').forEach(b =>
  b.addEventListener('click', () => runTuiCommand(b.dataset.cmd))
);
document.getElementById('tui-form').addEventListener('submit', e => {
  e.preventDefault();
  const inp = document.getElementById('tui-input');
  runTuiCommand(inp.value);
  inp.value = '';
});

document.querySelectorAll('.cond-btn').forEach(btn => {
  btn.addEventListener('click', async () => {
    const cond = btn.dataset.cond;
    if (!uiState.activeSessionId) {
      uiState.selectedCondition = cond;
      renderAblationMatrix();
      return;
    }
    try {
      const snap = await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/condition`,
        { method: 'POST', body: JSON.stringify({ condition: cond }) }
      );
      applySnapshot(snap);
      showToast(`Ablasyon koşulu güncellendi: ${cond}`);
    } catch (err) {
      showToast(err.message);
    }
  });
});

async function init() {
  renderAblationMatrix();
  renderAttachedChips();
  lucide.createIcons();

  try {
    const [health, modelsData, recipesData, sessionsData] = await Promise.all([
      apiFetch('/api/health'),
      apiFetch('/api/models'),
      apiFetch('/api/recipes'),
      apiFetch('/api/sessions'),
    ]);

    uiState.ollamaOnline = !!health.ollama;
    const dot = document.getElementById('ollama-dot');
    dot.className = health.ollama
      ? 'w-2 h-2 rounded-full bg-emerald-400'
      : 'w-2 h-2 rounded-full bg-rose-500';
    updateConnectionStatus();
    document.getElementById('vram-label').textContent = health.vram_label || '8 GB VRAM';
    document.getElementById('workspace-label').textContent = `Workspace: ${health.workspace || './workspace'}`;

    const modelSel = document.getElementById('model-select');
    const models = modelsData.models || [];
    if (models.length) {
      modelSel.innerHTML = models
        .map(m => `<option value="${esc(m)}">${esc(m)}</option>`)
        .join('');
      if (modelsData.default) {
        modelSel.value = modelsData.default;
      }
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
      connectWS(created.session.id);
    } else {
      await selectSession(uiState.sessions[0].id);
    }

    sessionsRefreshTimer = setInterval(refreshSessionsList, 5000);
    healthRefreshTimer = setInterval(async () => {
      try {
        const h = await apiFetch('/api/health');
        uiState.ollamaOnline = !!h.ollama;
        const dotEl = document.getElementById('ollama-dot');
        if (dotEl) {
          dotEl.className = h.ollama
            ? 'w-2 h-2 rounded-full bg-emerald-400'
            : 'w-2 h-2 rounded-full bg-rose-500';
        }
        updateConnectionStatus();
      } catch (_) {
        uiState.wsConnected = false;
        updateConnectionStatus();
      }
    }, 10000);
  } catch (err) {
    showToast(`Başlatma hatası: ${err.message}`);
  }
}

init();
