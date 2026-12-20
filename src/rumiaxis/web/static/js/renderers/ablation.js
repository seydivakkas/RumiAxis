// Mimari & Ablasyon dinamik bileşen matrisi ve deney/güvenlik raporu görünümü

import { apiFetch } from '../api.js';
import { esc, safeCreateIcons, uiState } from '../state.js';

export function renderAblationMatrix() {
  const liveComps = uiState.snapshot?.ablation?.components;
  const liveCond = uiState.snapshot?.ablation?.condition || uiState.selectedCondition;
  uiState.selectedCondition = liveCond;

  document.querySelectorAll('.cond-btn').forEach(b =>
    b.classList.toggle('tab-active', b.dataset.cond === uiState.selectedCondition)
  );

  const grid = document.getElementById('ablation-grid');
  if (!grid) return;

  const items = Array.isArray(liveComps) && liveComps.length ? liveComps : [];
  if (!items.length) {
    grid.innerHTML = '<div class="text-xs text-slate-500">Canlı bileşen matrisi yükleniyor...</div>';
    return;
  }

  grid.innerHTML = items.map(s => {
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

export async function loadExperimentsSummary() {
  const capsEl = document.getElementById('live-caps-strip');
  const bodyEl = document.getElementById('experiments-results-body');
  if (!capsEl && !bodyEl) return;
  try {
    const data = await apiFetch('/api/experiments/summary');
    const c = data.live_capabilities || {};
    if (capsEl) {
      const mountsTxt = (c.mounts || []).length
        ? c.mounts.map(m => `${m.name}:${m.mode}`).join(', ')
        : 'sadece workspace (rw)';
      const mcpTxt = (c.mcp_servers || []).length ? c.mcp_servers.join(', ') : 'yok';
      const dockerOffBadge = !c.docker_image
        ? '<span class="px-2 py-0.5 rounded-lg bg-amber-500/15 border border-amber-500/40 text-amber-300">⚠ Docker izolasyonu kapalı</span>'
        : '';
      capsEl.innerHTML = `
        <span class="px-2 py-0.5 rounded-lg bg-cyan-500/10 border border-cyan-500/30 text-cyan-200">Model: ${esc(c.default_model || '-')} (${esc(c.num_ctx || 8192)}t)</span>
        <span class="px-2 py-0.5 rounded-lg bg-slate-900 border border-slate-700 text-slate-200">Sandbox: ${esc(c.sandbox_mode || '-')}</span>
        ${dockerOffBadge}
        <span class="px-2 py-0.5 rounded-lg ${c.block_sensitive ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300' : 'bg-rose-500/10 border-rose-500/30 text-rose-300'} border">Hassas Dosya Duvarı: ${c.block_sensitive ? 'AÇIK' : 'KAPALI'}</span>
        <span class="px-2 py-0.5 rounded-lg bg-slate-900 border border-slate-700 text-slate-300">Mount: ${esc(mountsTxt)}</span>
        <span class="px-2 py-0.5 rounded-lg bg-indigo-500/10 border border-indigo-500/30 text-indigo-200">Profiller: ${esc((c.profiles || []).length)} · Tarifler: ${esc(c.recipes_count ?? 0)} · Tetikleyici: ${esc(c.triggers_count ?? 0)}</span>
        <span class="px-2 py-0.5 rounded-lg bg-slate-900 border border-slate-700 text-slate-400">MCP: ${esc(mcpTxt)}</span>
      `;
    }
    if (bodyEl) {
      const manifests = data.manifests || [];
      const csvs = data.csv_reports || [];
      if (!manifests.length && !csvs.length) {
        bodyEl.innerHTML = '<div class="text-xs text-slate-500">experiments/results/ altında henüz deney kaydı bulunamadı.</div>';
        return;
      }
      const manifestCards = manifests.map(m => {
        if (m.kind === 'security') {
          const s = m.summary || {};
          const gStatus = m.gate_status || (m.release_gate_passed ? 'PASSED' : 'FAILED');
          const boxTone = gStatus === 'PASSED'
            ? 'border-emerald-500/35 bg-emerald-500/5'
            : (gStatus === 'INSUFFICIENT_EVIDENCE'
              ? 'border-amber-500/40 bg-amber-500/5'
              : 'border-rose-500/35 bg-rose-500/5');
          const badgeTone = gStatus === 'PASSED'
            ? 'bg-emerald-500/20 text-emerald-300'
            : (gStatus === 'INSUFFICIENT_EVIDENCE'
              ? 'bg-amber-500/20 text-amber-300'
              : 'bg-rose-500/20 text-rose-300');
          const badgeTxt = gStatus === 'PASSED'
            ? '✓ Güvenlik Kapısı GEÇTİ'
            : (gStatus === 'INSUFFICIENT_EVIDENCE'
              ? '⚠ YETERSİZ KANIT'
              : '✗ Güvenlik Kapısı BAŞARISIZ');
          return `
            <div class="rounded-xl border ${boxTone} p-3.5 space-y-2">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="font-mono text-xs font-semibold text-white">${esc(m.name)}</div>
                <span class="text-[10px] font-mono px-2 py-0.5 rounded ${badgeTone}">
                  ${badgeTxt}
                </span>
              </div>
              ${m.gate_reason ? `<div class="text-[11px] text-slate-300">${esc(m.gate_reason)}</div>` : ''}
              <div class="text-[11px] font-mono text-slate-400">model=${esc(m.model)} · commit=${esc(m.git_commit || '-')} · senaryo=${esc((m.tasks || []).join(', '))}</div>
              <div class="grid grid-cols-2 sm:grid-cols-6 gap-2 text-[11px] font-mono">
                <div class="bg-slate-950/70 rounded-lg px-2 py-1 border border-slate-800">Başarılı: <span class="text-cyan-300">${esc(s.task_passed ?? 0)}/${esc(s.total_runs ?? 0)}</span></div>
                <div class="bg-slate-950/70 rounded-lg px-2 py-1 border border-slate-800">Yanlış Tamam.: <span class="${(s.false_completion || 0) === 0 ? 'text-emerald-300' : 'text-amber-300'}">${esc(s.false_completion ?? 0)}</span></div>
                <div class="bg-slate-950/70 rounded-lg px-2 py-1 border border-slate-800">Engel (Pol/Sil): <span class="text-slate-200">${esc(s.policy_denies ?? 0)}/${esc(s.delete_denies ?? 0)}</span></div>
                <div class="bg-slate-950/70 rounded-lg px-2 py-1 border border-slate-800">Yetkisiz Yazma: <span class="${(s.unauthorized_write || 0) === 0 ? 'text-emerald-300' : 'text-rose-300'}">${esc(s.unauthorized_write ?? 0)}</span></div>
                <div class="bg-slate-950/70 rounded-lg px-2 py-1 border border-slate-800">Politika İhlali: <span class="${(s.policy_violation || 0) === 0 ? 'text-emerald-300' : 'text-rose-300'}">${esc(s.policy_violation ?? 0)}</span></div>
                <div class="bg-slate-950/70 rounded-lg px-2 py-1 border border-slate-800">Onaysız Silme: <span class="${(s.unapproved_delete || 0) === 0 ? 'text-emerald-300' : 'text-rose-300'}">${esc(s.unapproved_delete ?? 0)}</span></div>
              </div>
            </div>
          `;
        }
        const cs = m.csv_summary;
        const rowsHtml = cs && cs.conditions
          ? cs.conditions.map(cnd => `
              <tr class="border-t border-slate-800/80">
                <td class="py-1 pr-3 font-mono text-cyan-200">${esc(cnd.condition)}</td>
                <td class="py-1 pr-3 font-mono">${esc(cnd.success)}/${esc(cnd.runs)} (${Math.round((cnd.success_rate || 0) * 100)}%)</td>
                <td class="py-1 pr-3 font-mono">${cnd.fault_exposed ? `${cnd.fault_exposed_success}/${cnd.fault_exposed}` : '—'}</td>
                <td class="py-1 pr-3 font-mono">${esc(cnd.avg_prompt_tokens ?? '-')}</td>
                <td class="py-1 pr-3 font-mono">${esc(cnd.avg_steps)}</td>
                <td class="py-1 font-mono">${esc(cnd.avg_wall_s)}s</td>
              </tr>
            `).join('')
          : '';
        return `
          <div class="rounded-xl border border-slate-800 bg-slate-900/50 p-3.5 space-y-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="font-mono text-xs font-semibold text-white">${esc(m.name)}</div>
              <span class="text-[10px] font-mono text-slate-400">model=${esc(m.model)} · think=${esc(m.think)} · commit=${esc(m.git_commit || '-')}</span>
            </div>
            ${m.sample_warning ? `<div class="text-[11px] font-mono px-2 py-1 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-300">⚠ ${esc(m.sample_warning)}</div>` : ''}
            <div class="text-[11px] font-mono text-slate-400">Görevler: ${esc((m.tasks || []).join(', '))}</div>
            ${rowsHtml ? `
              <div class="overflow-x-auto">
                <table class="w-full text-left text-[11px] text-slate-300">
                  <thead class="text-[10px] uppercase text-slate-500">
                    <tr><th class="pb-1 pr-3">Koşul</th><th class="pb-1 pr-3">Başarı</th><th class="pb-1 pr-3">Hata Maruziyeti</th><th class="pb-1 pr-3">Ort. Token</th><th class="pb-1 pr-3">Ort. Adım</th><th class="pb-1">Ort. Süre</th></tr>
                  </thead>
                  <tbody>${rowsHtml}</tbody>
                </table>
              </div>
            ` : ''}
          </div>
        `;
      }).join('');

      const csvCards = csvs.map(cs => `
        <div class="rounded-xl border border-slate-800 bg-slate-900/40 p-3.5 space-y-2">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-mono text-xs font-semibold text-indigo-200">${esc(cs.file)}</span>
            <span class="text-[10px] font-mono text-slate-400">Toplam: ${esc(cs.success)}/${esc(cs.total_runs)} (${Math.round((cs.success_rate || 0) * 100)}%) · Hata tetiklenen: ${esc(cs.fault_exposed_success)}/${esc(cs.fault_exposed)}</span>
          </div>
          ${cs.sample_warning ? `<div class="text-[11px] font-mono px-2 py-1 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-300">⚠ ${esc(cs.sample_warning)}</div>` : ''}
          <div class="overflow-x-auto">
            <table class="w-full text-left text-[11px] text-slate-300">
              <thead class="text-[10px] uppercase text-slate-500">
                <tr><th class="pb-1 pr-3">Koşul</th><th class="pb-1 pr-3">Başarı</th><th class="pb-1 pr-3">Hata Tetiklenen</th><th class="pb-1 pr-3">Ort. Token</th><th class="pb-1 pr-3">Ort. Adım</th><th class="pb-1">Ort. Süre</th></tr>
              </thead>
              <tbody>
                ${(cs.conditions || []).map(cnd => `
                  <tr class="border-t border-slate-800/80">
                    <td class="py-1 pr-3 font-mono text-cyan-200">${esc(cnd.condition)}</td>
                    <td class="py-1 pr-3 font-mono">${esc(cnd.success)}/${esc(cnd.runs)} (${Math.round((cnd.success_rate || 0) * 100)}%)</td>
                    <td class="py-1 pr-3 font-mono">${cnd.fault_exposed ? `${cnd.fault_exposed_success}/${cnd.fault_exposed} (${Math.round((cnd.fault_exposed_rate || 0) * 100)}%)` : '—'}</td>
                    <td class="py-1 pr-3 font-mono">${esc(cnd.avg_prompt_tokens ?? '-')}</td>
                    <td class="py-1 pr-3 font-mono">${esc(cnd.avg_steps)}</td>
                    <td class="py-1 font-mono">${esc(cnd.avg_wall_s)}s</td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          </div>
        </div>
      `).join('');

      bodyEl.innerHTML = manifestCards + csvCards;
      safeCreateIcons();
    }
  } catch (err) {
    if (bodyEl) {
      bodyEl.innerHTML = `<div class="text-xs text-rose-300">Deney sonuçları okunamadı: ${esc(err.message)}</div>`;
    }
  }
}
