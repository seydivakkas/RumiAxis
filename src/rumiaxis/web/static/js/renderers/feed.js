// Sohbet akışı, onay/eskalasyon kartları, TUI ve ekli bağlam çipleri (güvenli DOM düğümleriyle)

import { buildFormattedAssistantFragment, esc, safeCreateIcons, uiState } from '../state.js';

export function renderAttachedChips() {
  const el = document.getElementById('attached-chips');
  if (!el) return;
  el.innerHTML = uiState.attachedFiles.map((f, i) => `
    <span class="inline-flex items-center gap-1.5 text-[11px] font-mono px-2 py-0.5 rounded-lg bg-slate-800 text-cyan-200 border border-slate-700">
      <i data-lucide="file-text" class="w-3 h-3"></i>
      ${esc(f)}
      <button type="button" data-rm-file="${i}" class="rm-file hover:text-rose-300">&times;</button>
    </span>
  `).join('');
  safeCreateIcons();
}

export function renderFeed() {
  const el = document.getElementById('agent-feed');
  if (!el) return;
  const feed = uiState.snapshot?.feed || [];
  el.textContent = '';

  if (!feed.length) {
    const wrap = document.createElement('div');
    wrap.className = 'flex items-start gap-2.5';
    const img = document.createElement('img');
    img.src = '/static/rumiaxis-logo.svg';
    img.alt = 'RumiAxis';
    img.className = 'w-7 h-7 rounded-lg shrink-0 mt-0.5 shadow-sm';
    const body = document.createElement('div');
    body.className = 'flex-1 text-xs sm:text-sm text-slate-200 leading-relaxed pt-1';
    body.textContent = 'Yeni oturum hazır. Sol menüden bir tarif seçebilir veya aşağıdan doğrudan görev yazabilirsiniz.';
    wrap.append(img, body);
    el.appendChild(wrap);
    safeCreateIcons();
    return;
  }

  const frag = document.createDocumentFragment();
  for (const item of feed) {
    if (item.type === 'user') {
      const row = document.createElement('div');
      row.className = 'flex justify-end';
      const bubble = document.createElement('div');
      bubble.className = 'max-w-[85%] rounded-2xl rounded-tr-sm bg-cyan-500/15 border border-cyan-500/35 px-4 py-2.5 text-xs sm:text-sm text-slate-100 leading-relaxed whitespace-pre-wrap';
      bubble.textContent = String(item.text ?? '');
      row.appendChild(bubble);
      frag.appendChild(row);
      continue;
    }

    if (item.type === 'assistant') {
      const row = document.createElement('div');
      row.className = 'flex items-start gap-2.5';
      const img = document.createElement('img');
      img.src = '/static/rumiaxis-logo.svg';
      img.alt = 'RumiAxis';
      img.className = 'w-7 h-7 rounded-lg shrink-0 mt-0.5 shadow-sm';
      const body = document.createElement('div');
      body.className = 'flex-1 text-xs sm:text-sm text-slate-200 leading-relaxed pt-1';
      body.appendChild(buildFormattedAssistantFragment(item.text));
      row.append(img, body);
      frag.appendChild(row);
      continue;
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

    const card = document.createElement('div');
    card.className = `ml-9 rounded-xl border ${tone} overflow-hidden`;

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.dataset.toolId = String(item.id ?? '');
    btn.className = 'tool-acc w-full px-3 py-2 flex items-center justify-between gap-2 text-left hover:bg-white/5 transition';

    const left = document.createElement('div');
    left.className = 'flex items-center gap-2 min-w-0';
    const iconEl = document.createElement('i');
    iconEl.setAttribute('data-lucide', badgeIcon);
    iconEl.className = 'w-3.5 h-3.5 shrink-0';
    const nameEl = document.createElement('span');
    nameEl.className = 'text-xs font-mono font-semibold';
    nameEl.textContent = String(item.name ?? 'tool');
    const sumEl = document.createElement('span');
    sumEl.className = 'text-[11px] text-slate-400 truncate';
    sumEl.textContent = String(item.summary ?? '');
    left.append(iconEl, nameEl, sumEl);

    const right = document.createElement('div');
    right.className = 'flex items-center gap-2 shrink-0 text-[10px] font-mono text-slate-400';
    const durEl = document.createElement('span');
    durEl.textContent = String(item.duration ?? '');
    const chevEl = document.createElement('i');
    chevEl.setAttribute('data-lucide', isOpen ? 'chevron-up' : 'chevron-down');
    chevEl.className = 'w-3.5 h-3.5';
    right.append(durEl, chevEl);

    btn.append(left, right);
    card.appendChild(btn);

    if (isOpen) {
      const details = document.createElement('div');
      details.className = 'px-3 py-2.5 border-t border-slate-800/80 bg-slate-950/80 font-mono text-[11px] space-y-1.5';

      const argsRow = document.createElement('div');
      argsRow.className = 'text-slate-400 break-all';
      argsRow.append('args: ');
      const argsVal = document.createElement('span');
      argsVal.className = 'text-slate-200';
      argsVal.textContent = String(item.args ?? '');
      argsRow.appendChild(argsVal);

      const outRow = document.createElement('div');
      outRow.className = 'text-slate-400 whitespace-pre-wrap break-words';
      outRow.append('out: ');
      const outVal = document.createElement('span');
      outVal.className = 'text-slate-200';
      outVal.textContent = String(item.output ?? '');
      outRow.appendChild(outVal);

      details.append(argsRow, outRow);
      card.appendChild(details);
    }

    frag.appendChild(card);
  }
  el.appendChild(frag);
  safeCreateIcons();
}

export function renderBanners() {
  const approval = uiState.snapshot?.pending_approval;
  const appEl = document.getElementById('approval-banner');
  if (appEl) {
    if (approval) {
      document.getElementById('approval-risk').textContent = approval.risk || 'exec_or_external';
      document.getElementById('approval-text').textContent = approval.text || '';
      document.getElementById('approval-subtitle').textContent = approval.subtitle || '';
      const filesEl = document.getElementById('approval-files');
      if (filesEl) {
        const files = Array.isArray(approval.affected_files) ? approval.affected_files : [];
        filesEl.textContent = '';
        if (files.length) {
          files.forEach(f => {
            const chip = document.createElement('span');
            chip.className = 'text-[10px] font-mono px-1.5 py-0.5 rounded bg-slate-900 border border-slate-700 text-amber-200';
            chip.textContent = String(f);
            filesEl.appendChild(chip);
          });
          filesEl.classList.remove('hidden');
        } else {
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
  }

  const escData = uiState.snapshot?.pending_escalation;
  const escEl = document.getElementById('escalation-banner');
  if (escEl) {
    if (escData) {
      document.getElementById('escalation-text').textContent = escData.summary || '';
      escEl.classList.remove('hidden');
    } else {
      escEl.classList.add('hidden');
    }
  }
}

export function renderTUI() {
  const borderMap = {
    cyan: 'border-cyan-500/40 text-cyan-300',
    blue: 'border-blue-500/40 text-blue-300',
    rose: 'border-rose-500/40 text-rose-300',
    emerald: 'border-emerald-500/40 text-emerald-300',
    amber: 'border-amber-500/40 text-amber-300',
    violet: 'border-violet-500/40 text-violet-300',
  };
  const el = document.getElementById('tui-output');
  if (!el) return;
  const logs = uiState.snapshot?.tui || [];
  el.textContent = '';
  const frag = document.createDocumentFragment();
  for (const log of logs) {
    const box = document.createElement('div');
    box.className = `rounded-lg border p-3 bg-slate-950/80 ${borderMap[log.color] || borderMap.cyan}`;
    const title = document.createElement('div');
    title.className = 'text-[11px] font-semibold mb-1';
    title.textContent = `╭─ ${String(log.title ?? '')}`;
    const body = document.createElement('div');
    body.className = 'text-slate-200 whitespace-pre-wrap leading-relaxed pl-2';
    body.textContent = String(log.body ?? '');
    box.append(title, body);
    frag.appendChild(box);
  }
  el.appendChild(frag);
  el.scrollTop = el.scrollHeight;
}
