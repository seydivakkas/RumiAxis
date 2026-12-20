// Merkezi UI durumu, güvenli HTML kaçış ve yardımcı işlevler

export const uiState = {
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
  authExpired: false,
  memoryQuery: '',
};

export function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function safeCreateIcons() {
  if (typeof window !== 'undefined' && window.lucide && typeof window.lucide.createIcons === 'function') {
    window.lucide.createIcons();
  }
}

export function buildFormattedAssistantFragment(raw) {
  const frag = document.createDocumentFragment();
  const lines = String(raw ?? '').split('\n');
  lines.forEach((line, idx) => {
    if (idx > 0) frag.appendChild(document.createElement('br'));
    const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`)/g;
    let lastIndex = 0;
    let match;
    while ((match = tokenRe.exec(line)) !== null) {
      if (match.index > lastIndex) {
        frag.appendChild(document.createTextNode(line.slice(lastIndex, match.index)));
      }
      const tok = match[0];
      if (tok.startsWith('**') && tok.endsWith('**')) {
        const strong = document.createElement('strong');
        strong.textContent = tok.slice(2, -2);
        frag.appendChild(strong);
      } else if (tok.startsWith('`') && tok.endsWith('`')) {
        const code = document.createElement('code');
        code.className = 'font-mono text-cyan-300';
        code.textContent = tok.slice(1, -1);
        frag.appendChild(code);
      }
      lastIndex = match.index + tok.length;
    }
    if (lastIndex < line.length) {
      frag.appendChild(document.createTextNode(line.slice(lastIndex)));
    }
  });
  return frag;
}

export function showToast(msg) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = String(msg ?? '');
  el.classList.remove('hidden');
  clearTimeout(window._rumiToast);
  window._rumiToast = setTimeout(() => el.classList.add('hidden'), 2600);
}

export function updateConnectionStatus() {
  const pill = document.getElementById('ws-status-pill');
  const dot = document.getElementById('ws-status-dot');
  const text = document.getElementById('ws-status-text');
  if (!pill || !dot || !text) return;

  if (uiState.authExpired) {
    pill.className = 'hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded-xl border border-rose-500/45 bg-rose-500/15 text-[11px] font-medium text-rose-200 cursor-pointer';
    dot.className = 'w-2 h-2 rounded-full bg-rose-500';
    text.textContent = 'Oturum yenilendi · Sayfayı yenile';
    pill.title = 'Sunucu yeniden başlatıldığı için oturum anahtarı değişti; yenilemek için tıklayın';
  } else if (!uiState.ollamaOnline) {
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

export function updateTokenBudget() {
  const snap = uiState.snapshot;
  if (!snap) return;
  const used = snap.budget?.used ?? 0;
  const limit = snap.budget?.limit ?? 8192;
  const pct = Math.min(100, Math.round((used / Math.max(1, limit)) * 100));
  const readout = document.getElementById('token-readout');
  if (readout) {
    readout.textContent = `${used.toLocaleString('tr-TR')} / ${limit.toLocaleString('tr-TR')}`;
  }
  const bar = document.getElementById('token-bar');
  if (bar) {
    bar.style.width = `${pct}%`;
    bar.className = pct > 70
      ? 'h-full bg-gradient-to-r from-amber-400 to-rose-400 transition-all duration-300'
      : 'h-full bg-gradient-to-r from-emerald-400 to-cyan-400 transition-all duration-300';
  }
  const exts = snap.extensions || [];
  const activeCount = exts.filter(e => e.active).length;
  const extCountEl = document.getElementById('sidebar-ext-count');
  if (extCountEl) {
    extCountEl.textContent = `${activeCount}/${exts.length} eklenti`;
  }
}
