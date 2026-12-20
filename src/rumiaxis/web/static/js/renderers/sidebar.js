// Sol kenar çubuğu (Oturumlar, Tarifler), Workspace seçici ve sürüklenebilir panel tutamakları

import { esc, safeCreateIcons, uiState } from '../state.js';

function recipeRiskMeta(risk) {
  const map = {
    read_only: { label: 'salt-okunur', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' },
    workspace_write: { label: 'düzenleme', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' },
    exec_or_external: { label: 'sandbox', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' },
    destructive: { label: 'yıkıcı', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' },
  };
  return map[risk] || map.workspace_write;
}

export function renderSidebar() {
  const q = (document.getElementById('session-search')?.value || '').toLowerCase();
  const sList = document.getElementById('sessions-list');
  if (sList) {
    sList.innerHTML = uiState.sessions
      .filter(s => (s.title || '').toLowerCase().includes(q))
      .map(s => {
        const statusCls = s.status === 'çalışıyor' || s.status === 'onay bekliyor'
          ? 'text-cyan-400'
          : (s.status === 'hata' || s.status === 'eskalasyon' ? 'text-rose-400' : 'text-emerald-400');
        const isActive = s.id === uiState.activeSessionId;
        const isBusy = s.status === 'çalışıyor' || s.status === 'onay bekliyor';
        return `
          <div class="sess-row group flex items-center gap-1">
            <button type="button" data-sess-id="${esc(s.id)}" class="sess-item flex-1 min-w-0 text-left px-2.5 py-2 rounded-xl border transition ${
              isActive ? 'nav-item-active' : 'border-transparent hover:bg-slate-900/80 text-slate-400'
            }">
              <div class="text-xs font-medium truncate">${esc(s.title)}</div>
              <div class="flex items-center justify-between text-[10px] font-mono text-slate-500 mt-0.5">
                <span class="truncate">${esc(s.model)}</span>
                <span class="${statusCls} shrink-0">${esc(s.status)}</span>
              </div>
            </button>
            ${!isBusy ? `
              <button type="button" data-del-sess="${esc(s.id)}" title="Oturumu sil" class="sess-del-btn shrink-0 px-1.5 py-1 rounded-lg text-[11px] font-mono text-slate-500 opacity-50 group-hover:opacity-100 hover:text-rose-300 hover:bg-rose-500/15 transition">
                &times;
              </button>
            ` : ''}
          </div>
        `;
      }).join('');
  }

  const rList = document.getElementById('recipes-list');
  if (rList) {
    rList.innerHTML = uiState.recipes.map(r => {
      const rm = recipeRiskMeta(r.risk);
      const tokLabel = r.estimated_tokens ? `~${r.estimated_tokens}t` : '';
      const hasParams = Array.isArray(r.parameters) && r.parameters.length > 0;
      const customBadge = r.user_created
        ? '<span class="text-[8px] font-mono px-1 rounded bg-indigo-500/25 text-indigo-200 border border-indigo-400/30 shrink-0">özel</span>'
        : '';
      return `
      <div class="recipe-row relative group flex items-stretch gap-1">
        <button type="button" data-recipe-id="${esc(r.id)}" class="recipe-item flex-1 min-w-0 text-left px-2.5 py-2 rounded-xl border border-slate-800/70 bg-slate-900/40 hover:border-indigo-500/40 hover:bg-indigo-500/10 transition space-y-1">
          <div class="flex items-center gap-1.5">
            <i data-lucide="${esc(r.icon || 'sparkles')}" class="w-3.5 h-3.5 text-indigo-300 shrink-0"></i>
            <span class="text-xs font-medium text-slate-200 truncate flex-1">${esc(r.name)}</span>
            ${customBadge}
            ${hasParams ? '<span class="text-[9px] font-mono text-indigo-300/90 shrink-0">⚙</span>' : ''}
          </div>
          <div class="flex items-center justify-between gap-1 text-[9px] font-mono">
            <span class="px-1.5 py-0.5 rounded border ${rm.cls}">${esc(rm.label)}</span>
            <span class="text-slate-400 truncate">${esc(r.profile || 'full')}${tokLabel ? ` · ${tokLabel}` : ''}</span>
          </div>
        </button>
        <button type="button" data-del-recipe="${esc(r.id)}" title="Tarifi sil" class="recipe-del-btn shrink-0 self-center px-1.5 py-1 rounded-lg text-[11px] font-mono text-slate-500 opacity-50 group-hover:opacity-100 hover:text-rose-300 hover:bg-rose-500/15 transition">
          &times;
        </button>
      </div>
    `;
    }).join('');
  }
  safeCreateIcons();
}

export function renderWorkspaceInfo(info) {
  if (!info) return;
  const label = info.label || './workspace';
  const hdr = document.getElementById('header-workspace-label');
  if (hdr) hdr.textContent = label;
  const side = document.getElementById('workspace-label');
  if (side) side.textContent = `Workspace: ${label}`;
  const fullEl = document.getElementById('workspace-full-path');
  if (fullEl) fullEl.textContent = info.path || label;
  const badge = document.getElementById('workspace-files-badge');
  if (badge) badge.textContent = `${info.files_count ?? 0} dosya`;
  const pathInput = document.getElementById('workspace-path-input');
  if (pathInput) pathInput.value = label;

  const presetsList = document.getElementById('workspace-presets-list');
  if (presetsList) {
    const presets = info.presets || [];
    presetsList.innerHTML = presets.map(p => {
      const isCurrent = (info.path || '').toLowerCase() === (p.path || '').toLowerCase();
      return `
        <button type="button" data-ws-path="${esc(p.path)}" class="ws-preset-item w-full text-left px-2 py-1.5 rounded-lg border text-[11px] font-mono flex items-center justify-between gap-2 transition ${
          isCurrent
            ? 'border-cyan-500/50 bg-cyan-500/15 text-cyan-200'
            : 'border-slate-800/80 bg-slate-900/60 text-slate-300 hover:border-cyan-500/35 hover:text-white'
        }">
          <span class="truncate">${esc(p.label)}</span>
          <span class="text-[9px] uppercase text-slate-500 shrink-0">${esc(p.kind || '')}</span>
        </button>
      `;
    }).join('');
  }
}

export function renderWorkspaceFilesList(files) {
  const attachFilesList = document.getElementById('attach-files-list');
  if (!attachFilesList) return;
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

export function initPanelResizers() {
  const leftAside = document.getElementById('goose-sidebar');
  const rightAside = document.getElementById('right-inspector');
  const leftResizer = document.getElementById('resizer-left');
  const rightResizer = document.getElementById('resizer-right');

  const savedLeft = Number(localStorage.getItem('rumi_left_panel_w') || 0);
  if (leftAside && savedLeft >= 200 && savedLeft <= 440) {
    leftAside.style.width = `${savedLeft}px`;
  }
  const savedRight = Number(localStorage.getItem('rumi_right_panel_w') || 0);
  if (rightAside && savedRight >= 260 && savedRight <= 600) {
    rightAside.style.width = `${savedRight}px`;
  }

  function attachDrag(resizer, target, side, minW, maxW, storageKey) {
    if (!resizer || !target) return;
    resizer.addEventListener('pointerdown', e => {
      if (target.classList.contains('hidden')) return;
      e.preventDefault();
      const startX = e.clientX;
      const startW = target.getBoundingClientRect().width;
      resizer.classList.add('dragging');
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';

      function onMove(ev) {
        const dx = ev.clientX - startX;
        const nextW = side === 'left' ? startW + dx : startW - dx;
        const clamped = Math.max(minW, Math.min(maxW, Math.round(nextW)));
        target.style.width = `${clamped}px`;
      }
      function onUp() {
        resizer.classList.remove('dragging');
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        const finalW = Math.round(target.getBoundingClientRect().width);
        try {
          localStorage.setItem(storageKey, String(finalW));
        } catch (_) {}
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
      }
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    });
  }

  attachDrag(leftResizer, leftAside, 'left', 200, 440, 'rumi_left_panel_w');
  attachDrag(rightResizer, rightAside, 'right', 260, 600, 'rumi_right_panel_w');
}
