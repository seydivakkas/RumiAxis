// Sağ denetçi paneli: HTN, SessionTree, Checkpoints/Replay, 3 Katmanlı Bellek, Eklentiler, Otomasyon

import { apiFetch } from '../api.js';
import { esc, safeCreateIcons, showToast, uiState, updateTokenBudget } from '../state.js';

export function renderHTN() {
  const el = document.getElementById('htn-tree-list');
  if (!el) return;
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
  safeCreateIcons();
}

export function renderExtensions() {
  const el = document.getElementById('extensions-list');
  if (!el) return;
  const exts = uiState.snapshot?.extensions || [];
  el.innerHTML = exts.map(ext => `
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

export function renderSessionTree() {
  const nodes = uiState.snapshot?.nodes || [];
  const listEl = document.getElementById('session-tree-list');
  const inspEl = document.getElementById('node-inspector');
  if (!listEl || !inspEl) return;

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

export function renderMemoryItems(tier, items) {
  const el = document.getElementById('memory-content');
  if (!el) return;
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

export async function queryMemoryLive() {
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

export function renderMemory() {
  if (uiState.memoryQuery.trim()) {
    queryMemoryLive();
    return;
  }
  const mem = uiState.snapshot?.memory || { working: [], fts: [], episodic: [] };
  renderMemoryItems(uiState.activeMemTab, mem[uiState.activeMemTab] || []);
}

export async function loadSessionCheckpoints() {
  const listEl = document.getElementById('checkpoints-list');
  if (!listEl || !uiState.activeSessionId) return;
  try {
    const data = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/checkpoints`);
    const steps = data.steps || [];
    if (!steps.length) {
      listEl.innerHTML = '<span class="text-slate-500">Henüz kayıt noktası yok.</span>';
      return;
    }
    listEl.innerHTML = steps.map(st => `
      <button type="button" data-replay-step="${esc(st)}" class="replay-step-btn px-2 py-0.5 rounded bg-slate-900 hover:bg-cyan-500/20 border border-slate-700 hover:border-cyan-500/40 text-cyan-200 transition">
        adım #${esc(st)}
      </button>
    `).join('');
  } catch (_) {
    listEl.innerHTML = '<span class="text-slate-500">Kayıt noktaları okunamadı.</span>';
  }
}

export async function loadSessionReplay(upToStep = null) {
  const outEl = document.getElementById('replay-output');
  if (!outEl || !uiState.activeSessionId) return;
  try {
    const qs = upToStep !== null ? `?up_to_step=${encodeURIComponent(upToStep)}` : '';
    const data = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/replay${qs}`);
    const tl = data.timeline || [];
    outEl.classList.remove('hidden');
    if (!tl.length) {
      outEl.innerHTML = '<div class="text-slate-500">Replay için iz kaydı bulunamadı.</div>';
      return;
    }
    outEl.innerHTML = `
      <div class="text-cyan-300 pb-1 border-b border-slate-800">
        Replay (${tl.length} olay · 0 LLM) · durum=${esc(data.stopped_by || '-')} · adım=${esc(data.final_step ?? 0)}
      </div>
      ${tl.slice(-25).map(ev => `
        <div class="flex items-center justify-between gap-2 text-slate-300">
          <span class="truncate">#${esc(ev.seq ?? '')} [s${esc(ev.step ?? 0)}] ${esc(ev.event)} ${ev.tool ? `· ${esc(ev.tool)}` : ''}</span>
          <span class="text-slate-500 shrink-0">${esc(ev.status || '')}</span>
        </div>
      `).join('')}
    `;
  } catch (err) {
    outEl.classList.remove('hidden');
    outEl.innerHTML = `<div class="text-rose-300">Replay hatası: ${esc(err.message)}</div>`;
  }
}

export async function loadTriggersPanel() {
  const statusEl = document.getElementById('trigger-scheduler-status');
  const listEl = document.getElementById('triggers-list');
  const queueEl = document.getElementById('triggers-queue-list');
  const recipeSel = document.getElementById('trig-recipe');
  if (recipeSel && uiState.recipes.length) {
    const prev = recipeSel.value;
    recipeSel.innerHTML = uiState.recipes
      .map(r => `<option value="${esc(r.id)}">${esc(r.name)}</option>`)
      .join('');
    if (prev && uiState.recipes.some(r => r.id === prev)) recipeSel.value = prev;
  }
  try {
    const data = await apiFetch('/api/triggers');
    if (statusEl) {
      const running = !!data.scheduler_running;
      statusEl.className = running
        ? 'text-[10px] font-mono px-2 py-1 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-emerald-300'
        : 'text-[10px] font-mono px-2 py-1 rounded-lg bg-slate-900 border border-slate-800 text-slate-400';
      statusEl.textContent = running
        ? `✓ Arka plan zamanlayıcı aktif (her ${data.poll_interval_s ?? 15}s yoklar)`
        : 'Arka plan zamanlayıcı kapalı (manuel yoklama kullanılabilir)';
    }
    const triggers = data.triggers || [];
    if (listEl) {
      listEl.innerHTML = triggers.length
        ? triggers.map(t => `
            <div class="rounded-xl bg-slate-900/70 border border-slate-800 p-2 flex items-center justify-between gap-2">
              <div class="min-w-0">
                <div class="font-medium text-slate-200 truncate">${esc(t.name)}</div>
                <div class="text-[10px] font-mono text-slate-400 truncate">${esc(t.kind)} · tarif=${esc(t.recipe_id)} ${t.kind === 'folder' ? `· ${esc(t.watch_dir || '.')}/${esc(t.glob_pattern || '*')}` : `· ${esc(t.interval_s)}s`}</div>
              </div>
              <button type="button" data-del-trig="${esc(t.id)}" class="trig-del-btn px-1.5 py-0.5 rounded text-slate-400 hover:text-rose-300 hover:bg-rose-500/15 font-mono">&times;</button>
            </div>
          `).join('')
        : '<div class="text-slate-500 text-[11px]">Henüz kayıtlı tetikleyici yok.</div>';
    }
    const queue = data.queue || [];
    if (queueEl) {
      queueEl.innerHTML = queue.length
        ? queue.slice(-10).reverse().map(q => {
            const awaiting = q.status === 'awaiting_approval';
            return `
              <div class="rounded-xl border ${awaiting ? 'border-amber-500/40 bg-amber-500/5' : 'border-slate-800 bg-slate-900/60'} p-2 space-y-1.5">
                <div class="flex items-center justify-between gap-2">
                  <span class="font-mono text-[10px] text-slate-200 truncate">${esc(q.trigger_name || q.recipe_id)}</span>
                  <span class="text-[9px] font-mono px-1.5 py-0.5 rounded ${awaiting ? 'bg-amber-500/20 text-amber-300' : 'bg-slate-800 text-slate-400'}">${esc(q.status)}</span>
                </div>
                <div class="text-[10px] text-slate-400 truncate">${esc(q.reason || q.prompt || '')}</div>
                ${awaiting ? `
                  <div class="flex items-center gap-1.5 pt-0.5">
                    <button type="button" data-q-approve="${esc(q.id)}" class="q-approve-btn px-2 py-0.5 rounded bg-emerald-500 hover:bg-emerald-400 text-slate-950 text-[10px] font-semibold">Onayla</button>
                    <button type="button" data-q-reject="${esc(q.id)}" class="q-reject-btn px-2 py-0.5 rounded bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 border border-rose-500/40 text-[10px] font-semibold">Reddet</button>
                  </div>
                ` : ''}
              </div>
            `;
          }).join('')
        : '<div class="text-slate-500 text-[11px]">Onay kuyruğu boş.</div>';
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `Tetikleyiciler yüklenemedi: ${err.message}`;
  }
}
