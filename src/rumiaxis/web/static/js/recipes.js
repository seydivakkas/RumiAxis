// Tarif parametre formu, ön kontrol (preflight) ve oturuma bağlama modülü

import { apiFetch } from './api.js';
import { esc, showToast, uiState } from './state.js';

export async function applyRecipeToActiveSession(recipe, params, autoRun, { applySnapshot, submitDesktopMessage }) {
  const input = document.getElementById('desktop-input');
  if (!uiState.activeSessionId) {
    if (input) {
      input.value = recipe.prompt || '';
      input.focus();
    }
    return;
  }
  try {
    const res = await apiFetch(
      `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/apply-recipe`,
      { method: 'POST', body: JSON.stringify({ recipe_id: recipe.id, params }) },
    );
    if (res.snapshot) applySnapshot(res.snapshot);
    if (input) input.value = res.prompt || recipe.prompt || '';
    document.getElementById('recipe-param-bar')?.classList.add('hidden');
    if (autoRun) {
      showToast(`Tarif başlatılıyor: ${recipe.name} (${res.profile})`);
      await submitDesktopMessage();
    } else {
      input?.focus();
      showToast(`Tarif yüklendi: ${recipe.name} (${res.profile} · ~${res.estimated_tokens}t) — Gönder ile başlatın`);
    }
  } catch (err) {
    showToast(err.message || 'Tarif uygulanamadı');
  }
}

export async function openRecipeParamForm(recipe, callbacks) {
  const bar = document.getElementById('recipe-param-bar');
  if (!bar) return applyRecipeToActiveSession(recipe, {}, false, callbacks);
  const params = Array.isArray(recipe.parameters) ? recipe.parameters : [];

  let wsFiles = [];
  if (params.some(p => p.type === 'workspace_file')) {
    try {
      const qs = uiState.activeSessionId ? `?session_id=${encodeURIComponent(uiState.activeSessionId)}` : '';
      const fdata = await apiFetch(`/api/files${qs}`);
      wsFiles = Array.isArray(fdata.files) ? fdata.files : [];
    } catch (_) {
      wsFiles = [];
    }
  }

  const fieldsHtml = params.map(p => {
    const defVal = p.default || '';
    if (p.type === 'workspace_file') {
      const defExists = defVal && wsFiles.includes(defVal);
      let selectedVal = defVal;
      if (!defExists && wsFiles.length) {
        const ext = defVal.includes('.') ? defVal.slice(defVal.lastIndexOf('.')).toLowerCase() : '';
        const sameExt = ext ? wsFiles.find(f => f.toLowerCase().endsWith(ext)) : null;
        selectedVal = sameExt || wsFiles[0];
      }
      const opts = Array.from(new Set([...wsFiles, ...(defVal && !defExists ? [defVal] : [])]));
      return `
        <label class="flex flex-col gap-0.5 text-[11px]">
          <span class="text-slate-400 font-medium">${esc(p.label || p.name)}</span>
          <select data-rparam="${esc(p.name)}" class="bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 text-xs font-mono text-cyan-200 focus:outline-none focus:border-indigo-400">
            ${opts.map(f => {
              const missingTag = !wsFiles.includes(f) ? ' (mevcut değil)' : '';
              return `<option value="${esc(f)}" ${f === selectedVal ? 'selected' : ''}>${esc(f)}${missingTag}</option>`;
            }).join('')}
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
    ${fieldsHtml ? `<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">${fieldsHtml}</div>` : ''}
    <div id="recipe-preflight-box" class="text-[11px] font-mono text-slate-400">Ön kontrol yapılıyor...</div>
    <div class="flex flex-wrap items-center justify-end gap-2 pt-1">
      <button type="button" id="btn-recipe-fill" class="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 text-xs font-medium transition">Promptu Doldur</button>
      <button type="button" id="btn-recipe-apply" class="px-3 py-1 rounded-lg bg-indigo-500 hover:bg-indigo-400 text-slate-950 text-xs font-semibold transition">Uygula ve Çalıştır</button>
    </div>
  `;
  bar.classList.remove('hidden');

  const collectParams = () => {
    const collected = {};
    bar.querySelectorAll('[data-rparam]').forEach(el => { collected[el.dataset.rparam] = el.value; });
    return collected;
  };

  async function refreshPreflight() {
    const pfBox = bar.querySelector('#recipe-preflight-box');
    if (!pfBox) return;
    try {
      const pf = await apiFetch(`/api/recipes/${encodeURIComponent(recipe.id)}/preflight`, {
        method: 'POST',
        body: JSON.stringify({
          params: collectParams(),
          perm: document.getElementById('perm-select')?.value || null,
          session_id: uiState.activeSessionId || null,
        }),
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
  bar.querySelectorAll('[data-rparam]').forEach(el => el.addEventListener('change', refreshPreflight));
  refreshPreflight();
  bar.querySelector('#btn-recipe-cancel').addEventListener('click', () => bar.classList.add('hidden'));
  bar.querySelector('#btn-recipe-fill').addEventListener('click', () => applyRecipeToActiveSession(recipe, collectParams(), false, callbacks));
  bar.querySelector('#btn-recipe-apply').addEventListener('click', () => applyRecipeToActiveSession(recipe, collectParams(), true, callbacks));
}
