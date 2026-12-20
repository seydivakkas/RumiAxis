// Sağ panel + üst bar + tetikleyiciler + dosya yükleme olay bağlayıcıları

import { apiFetch, apiUpload } from './api.js';
import { loadExperimentsSummary, renderAblationMatrix } from './renderers/ablation.js';
import { renderAttachedChips } from './renderers/feed.js';
import { loadSessionReplay, loadTriggersPanel, renderMemory, renderSessionTree } from './renderers/inspector.js';
import { renderSidebar, renderWorkspaceFilesList } from './renderers/sidebar.js';
import { openRecipeParamForm } from './recipes.js';
import { safeCreateIcons, showToast, uiState } from './state.js';

export function bindWorkspaceAndInspectorEvents(ctx) {
  const {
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
    liveRunPanel,
  } = ctx;

  document.getElementById('tab-desktop')?.addEventListener('click', () => switchView('desktop'));
  document.getElementById('tab-tui')?.addEventListener('click', () => switchView('tui'));
  document.getElementById('tab-blueprint')?.addEventListener('click', () => switchView('blueprint'));

  document.getElementById('btn-toggle-sidebar')?.addEventListener('click', () => {
    const el = document.getElementById('goose-sidebar');
    el.classList.toggle('hidden');
    document.getElementById('resizer-left')?.classList.toggle('hidden', el.classList.contains('hidden'));
  });
  document.getElementById('btn-toggle-inspector')?.addEventListener('click', () => {
    const el = document.getElementById('right-inspector');
    el.classList.toggle('hidden');
    document.getElementById('resizer-right')?.classList.toggle('hidden', el.classList.contains('hidden'));
  });
  document.getElementById('btn-open-htn-strip')?.addEventListener('click', () => {
    document.getElementById('right-inspector')?.classList.remove('hidden');
    document.getElementById('resizer-right')?.classList.remove('hidden');
    switchInspTab('htn');
  });
  document.getElementById('btn-refresh-experiments')?.addEventListener('click', () => loadExperimentsSummary());

  document.querySelectorAll('.insp-tab').forEach(b => b.addEventListener('click', () => switchInspTab(b.dataset.insp)));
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
  document.getElementById('session-search')?.addEventListener('input', renderSidebar);

  document.getElementById('sessions-list')?.addEventListener('click', async e => {
    const delBtn = e.target.closest('.sess-del-btn');
    if (delBtn) {
      e.stopPropagation();
      const sid = delBtn.dataset.delSess;
      if (delBtn.dataset.confirm !== '1') {
        delBtn.dataset.confirm = '1';
        delBtn.textContent = 'Sil?';
        delBtn.classList.add('text-rose-300', 'bg-rose-500/20', 'opacity-100');
        setTimeout(() => {
          if (delBtn.isConnected && delBtn.dataset.confirm === '1') {
            delBtn.dataset.confirm = '';
            delBtn.innerHTML = '&times;';
            delBtn.classList.remove('text-rose-300', 'bg-rose-500/20', 'opacity-100');
          }
        }, 3000);
        return;
      }
      try {
        const res = await apiFetch(`/api/sessions/${encodeURIComponent(sid)}`, { method: 'DELETE' });
        uiState.sessions = res.sessions || uiState.sessions.filter(x => x.id !== sid);
        if (uiState.activeSessionId === sid) {
          if (uiState.sessions.length) {
            await selectSession(uiState.sessions[0].id);
          } else {
            const created = await apiFetch('/api/sessions', {
              method: 'POST',
              body: JSON.stringify({
                model: document.getElementById('model-select')?.value,
                perm: document.getElementById('perm-select')?.value,
              }),
            });
            applySnapshot(created);
            openSessionWS(created.session.id);
          }
        } else {
          renderSidebar();
        }
        showToast(`Oturum silindi: ${sid}`);
      } catch (err) {
        showToast(err.message || 'Oturum silinemedi');
      }
      return;
    }
    const btn = e.target.closest('.sess-item');
    if (btn) selectSession(btn.dataset.sessId);
  });

  document.getElementById('recipes-list')?.addEventListener('click', async e => {
    const delEl = e.target.closest('.recipe-del-btn');
    if (delEl) {
      e.stopPropagation();
      const rid = delEl.dataset.delRecipe;
      if (delEl.dataset.confirm !== '1') {
        delEl.dataset.confirm = '1';
        delEl.textContent = 'Sil?';
        delEl.classList.add('text-rose-300', 'bg-rose-500/20', 'opacity-100');
        setTimeout(() => {
          if (delEl.isConnected && delEl.dataset.confirm === '1') {
            delEl.dataset.confirm = '';
            delEl.innerHTML = '&times;';
            delEl.classList.remove('text-rose-300', 'bg-rose-500/20', 'opacity-100');
          }
        }, 3000);
        return;
      }
      try {
        const res = await apiFetch(`/api/recipes/${encodeURIComponent(rid)}`, { method: 'DELETE' });
        uiState.recipes = res.recipes || uiState.recipes.filter(x => x.id !== rid);
        renderSidebar();
        document.getElementById('recipe-param-bar')?.classList.add('hidden');
        showToast(`Tarif silindi: ${rid}`);
      } catch (err) {
        showToast(err.message || 'Tarif silinemedi');
      }
      return;
    }
    const btn = e.target.closest('.recipe-item');
    if (!btn) return;
    const r = uiState.recipes.find(x => x.id === btn.dataset.recipeId);
    if (r) openRecipeParamForm(r, { applySnapshot, submitDesktopMessage });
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
  document.getElementById('btn-save-recipe-cancel')?.addEventListener('click', () => saveRecipeBar?.classList.add('hidden'));
  document.getElementById('btn-save-recipe-confirm')?.addEventListener('click', async () => {
    if (!uiState.activeSessionId || !saveRecipeNameEl) return;
    const name = saveRecipeNameEl.value.trim();
    if (!name) { showToast('Lütfen bir tarif adı girin'); return; }
    try {
      const res = await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/save-recipe`,
        { method: 'POST', body: JSON.stringify({ name }) },
      );
      uiState.recipes = res.recipes || uiState.recipes;
      renderSidebar();
      saveRecipeBar?.classList.add('hidden');
      showToast(`Tarif kaydedildi: ${res.recipe?.name || name}`);
    } catch (err) { showToast(err.message || 'Tarif kaydedilemedi'); }
  });

  document.getElementById('btn-new-session')?.addEventListener('click', async () => {
    try {
      const snap = await apiFetch('/api/sessions', {
        method: 'POST',
        body: JSON.stringify({
          model: document.getElementById('model-select')?.value,
          perm: document.getElementById('perm-select')?.value,
        }),
      });
      uiState.attachedFiles = [];
      renderAttachedChips();
      liveRunPanel?.reset(snap.session.id);
      applySnapshot(snap);
      openSessionWS(snap.session.id);
      showToast('Yeni oturum oluşturuldu');
    } catch (err) { showToast(`Oturum oluşturulamadı: ${err.message}`); }
  });

  document.getElementById('agent-feed')?.addEventListener('click', e => {
    const btn = e.target.closest('.tool-acc');
    if (!btn) return;
    const id = btn.dataset.toolId;
    uiState.expandedTools[id] = !uiState.expandedTools[id];
    ctx.renderFeed();
  });

  document.getElementById('htn-tree-list')?.addEventListener('click', async e => {
    const btn = e.target.closest('.htn-item');
    if (!btn || !uiState.activeSessionId) return;
    const taskId = Number(btn.dataset.htnId);
    if (taskId === 0) return;
    try {
      const snap = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/htn/${taskId}/toggle`, { method: 'POST' });
      applySnapshot(snap);
    } catch (err) { showToast(err.message); }
  });

  document.getElementById('extensions-list')?.addEventListener('click', async e => {
    const btn = e.target.closest('.ext-toggle');
    if (!btn || btn.disabled || !uiState.activeSessionId) return;
    const extId = btn.dataset.extId;
    const current = (uiState.snapshot?.extensions || []).find(x => x.id === extId);
    if (!current) return;
    const nextActive = !current.active;
    try {
      const snap = await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/extensions/${encodeURIComponent(extId)}/toggle`,
        { method: 'POST', body: JSON.stringify({ active: nextActive }) },
      );
      applySnapshot(snap);
      showToast(`${current.name}: ${nextActive ? 'etkinleştirildi' : 'kapatıldı'}`);
    } catch (err) { showToast(err.message); }
  });

  document.getElementById('session-tree-list')?.addEventListener('click', e => {
    const btn = e.target.closest('.node-btn');
    if (!btn) return;
    uiState.selectedNodeId = btn.dataset.nodeId;
    renderSessionTree();
  });

  document.getElementById('node-inspector')?.addEventListener('click', async e => {
    const btn = e.target.closest('#btn-node-checkout');
    if (!btn || !uiState.activeSessionId) return;
    try {
      const snap = await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/checkout`,
        { method: 'POST', body: JSON.stringify({ node_id: btn.dataset.nodeId }) },
      );
      applySnapshot(snap);
      showToast(`Dallanıldı: ${btn.dataset.nodeId}`);
    } catch (err) { showToast(err.message); }
  });

  // Workspace Picker
  const workspacePopover = document.getElementById('workspace-popover');
  const workspacePathInput = document.getElementById('workspace-path-input');
  document.getElementById('btn-workspace-picker')?.addEventListener('click', async e => {
    e.stopPropagation();
    const willOpen = workspacePopover?.classList.contains('hidden');
    if (willOpen) await loadWorkspaceInfo();
    workspacePopover?.classList.toggle('hidden');
  });
  document.getElementById('workspace-presets-list')?.addEventListener('click', e => {
    const btn = e.target.closest('.ws-preset-item');
    if (btn) selectWorkspacePath(btn.dataset.wsPath);
  });
  document.getElementById('btn-workspace-apply')?.addEventListener('click', () => selectWorkspacePath(workspacePathInput?.value || ''));
  workspacePathInput?.addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); selectWorkspacePath(workspacePathInput.value); }
  });
  document.addEventListener('click', e => {
    if (workspacePopover && !workspacePopover.classList.contains('hidden') && !e.target.closest('#workspace-picker-wrap')) {
      workspacePopover.classList.add('hidden');
    }
  });

  // Attach & Upload
  const attachPopover = document.getElementById('attach-popover');
  const attachFilesList = document.getElementById('attach-files-list');
  const fileUploadInput = document.getElementById('file-upload-input');
  document.getElementById('btn-attach-ctx')?.addEventListener('click', async e => {
    e.stopPropagation();
    if (!attachPopover.classList.contains('hidden')) { attachPopover.classList.add('hidden'); return; }
    try {
      const qs = uiState.activeSessionId ? `?session_id=${encodeURIComponent(uiState.activeSessionId)}` : '';
      const data = await apiFetch(`/api/files${qs}`);
      renderWorkspaceFilesList(data.files || []);
      attachPopover.classList.remove('hidden');
      safeCreateIcons();
    } catch (err) { showToast(`Dosyalar listelenemedi: ${err.message}`); }
  });
  document.getElementById('btn-upload-files')?.addEventListener('click', e => { e.stopPropagation(); fileUploadInput?.click(); });
  fileUploadInput?.addEventListener('change', async () => {
    const picked = Array.from(fileUploadInput.files || []);
    if (!picked.length) return;
    const form = new FormData();
    picked.forEach(file => form.append('files', file));
    try {
      const qs = uiState.activeSessionId ? `?session_id=${encodeURIComponent(uiState.activeSessionId)}` : '';
      const data = await apiUpload(`/api/files/upload${qs}`, form);
      const uploaded = data.uploaded || [];
      uploaded.forEach(name => { if (!uiState.attachedFiles.includes(name)) uiState.attachedFiles.push(name); });
      renderAttachedChips();
      renderWorkspaceFilesList(data.files || []);
      attachPopover?.classList.add('hidden');
      showToast(`${uploaded.length} dosya yüklendi ve bağlama eklendi`);
    } catch (err) {
      showToast(`Yükleme hatası: ${err.message}`);
    } finally {
      fileUploadInput.value = '';
    }
  });
  attachFilesList?.addEventListener('click', e => {
    const btn = e.target.closest('.file-pick');
    if (!btn) return;
    const file = btn.dataset.filePick;
    if (!uiState.attachedFiles.includes(file)) { uiState.attachedFiles.push(file); renderAttachedChips(); }
    attachPopover?.classList.add('hidden');
  });
  document.addEventListener('click', e => {
    if (attachPopover && !attachPopover.classList.contains('hidden') && !e.target.closest('#attach-popover') && !e.target.closest('#btn-attach-ctx')) {
      attachPopover.classList.add('hidden');
    }
  });
  document.getElementById('attached-chips')?.addEventListener('click', e => {
    const btn = e.target.closest('.rm-file');
    if (!btn) return;
    uiState.attachedFiles.splice(Number(btn.dataset.rmFile), 1);
    renderAttachedChips();
  });

  document.querySelectorAll('.composer-chip').forEach(btn => {
    btn.addEventListener('click', () => {
      const inp = document.getElementById('desktop-input');
      const cmd = btn.dataset.quick;
      if (cmd === '/audit' && !inp.value.trim()) { inp.value = '/audit'; submitDesktopMessage(); return; }
      if (!inp.value.trim().startsWith(cmd)) inp.value = `${cmd} ${inp.value}`.trimStart();
      inp.focus();
    });
  });

  document.getElementById('btn-approve-tool')?.addEventListener('click', () => resolveApproval('approve_once'));
  document.getElementById('btn-approve-always')?.addEventListener('click', () => resolveApproval('approve_session'));
  document.getElementById('btn-deny-tool')?.addEventListener('click', () => resolveApproval('deny'));
  document.getElementById('btn-esc-continue')?.addEventListener('click', () => resolveEscalation('continue'));
  document.getElementById('btn-esc-abort')?.addEventListener('click', () => resolveEscalation('abort'));

  document.getElementById('btn-reset-stream')?.addEventListener('click', async () => {
    if (!uiState.activeSessionId) return;
    try {
      const snap = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/reset`, { method: 'POST' });
      liveRunPanel?.reset(snap.session.id);
      applySnapshot(snap);
      showToast('Akış sıfırlandı');
    } catch (err) { showToast(err.message); }
  });
  document.getElementById('btn-pause-run')?.addEventListener('click', async () => {
    if (!uiState.activeSessionId) return;
    try {
      const res = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/pause`, { method: 'POST' });
      if (res.snapshot) applySnapshot(res.snapshot);
      showToast('Duraklatma isteği gönderildi');
    } catch (err) { showToast(err.message || 'Duraklatılamadı'); }
  });
  document.getElementById('btn-resume-run')?.addEventListener('click', async () => {
    if (!uiState.activeSessionId) return;
    try {
      const snap = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/resume`, {
        method: 'POST',
        body: JSON.stringify({ guidance: '' }),
      });
      applySnapshot(snap);
      showToast('Son kontrol noktasından devam ediliyor');
    } catch (err) { showToast(err.message || 'Devam ettirilemedi'); }
  });
  document.getElementById('profile-select')?.addEventListener('change', async e => {
    if (!uiState.activeSessionId) return;
    try {
      const snap = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/profile`, {
        method: 'POST',
        body: JSON.stringify({ profile: e.target.value }),
      });
      applySnapshot(snap);
      showToast(`Yetenek profili: ${e.target.value}`);
    } catch (err) { showToast(err.message || 'Profil değiştirilemedi'); }
  });
  document.getElementById('btn-toggle-subagents')?.addEventListener('click', async () => {
    if (!uiState.activeSessionId) return;
    const next = !uiState.snapshot?.session?.use_subagents;
    try {
      const snap = await apiFetch(`/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/subagents`, {
        method: 'POST',
        body: JSON.stringify({ enabled: next }),
      });
      applySnapshot(snap);
      showToast(`İzole Alt-Ajanlar: ${next ? 'AÇIK' : 'KAPALI'}`);
    } catch (err) { showToast(err.message || 'Alt-ajan ayarı değiştirilemedi'); }
  });

  document.getElementById('btn-load-replay')?.addEventListener('click', () => loadSessionReplay(null));
  document.getElementById('checkpoints-list')?.addEventListener('click', e => {
    const btn = e.target.closest('.replay-step-btn');
    if (btn) loadSessionReplay(Number(btn.dataset.replayStep));
  });

  document.getElementById('trig-kind')?.addEventListener('change', e => {
    const isFolder = e.target.value === 'folder';
    document.getElementById('trig-schedule-fields')?.classList.toggle('hidden', isFolder);
    document.getElementById('trig-folder-fields')?.classList.toggle('hidden', !isFolder);
  });
  document.getElementById('trigger-create-form')?.addEventListener('submit', async e => {
    e.preventDefault();
    const name = (document.getElementById('trig-name')?.value || '').trim();
    const kind = document.getElementById('trig-kind')?.value || 'schedule';
    const recipe_id = document.getElementById('trig-recipe')?.value || '';
    if (!name || !recipe_id) { showToast('Tetikleyici adı ve tarif seçimi zorunludur'); return; }
    const payload = {
      name, kind, recipe_id,
      interval_s: Number(document.getElementById('trig-interval')?.value || 3600),
      watch_dir: (document.getElementById('trig-watch-dir')?.value || '').trim(),
      glob_pattern: (document.getElementById('trig-glob')?.value || '*.csv').trim(),
    };
    try {
      await apiFetch('/api/triggers', { method: 'POST', body: JSON.stringify(payload) });
      if (document.getElementById('trig-name')) document.getElementById('trig-name').value = '';
      await loadTriggersPanel();
      showToast(`Tetikleyici oluşturuldu: ${name}`);
    } catch (err) { showToast(err.message || 'Tetikleyici oluşturulamadı'); }
  });
  document.getElementById('btn-poll-triggers')?.addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/triggers/poll', { method: 'POST' });
      await loadTriggersPanel();
      showToast(`Yoklama tamamlandı (${(res.fired || []).length} tetiklendi)`);
    } catch (err) { showToast(err.message || 'Yoklama hatası'); }
  });
  document.getElementById('triggers-list')?.addEventListener('click', async e => {
    const btn = e.target.closest('.trig-del-btn');
    if (!btn) return;
    try {
      await apiFetch(`/api/triggers/${encodeURIComponent(btn.dataset.delTrig)}`, { method: 'DELETE' });
      await loadTriggersPanel();
      showToast('Tetikleyici silindi');
    } catch (err) { showToast(err.message || 'Silinemedi'); }
  });
  document.getElementById('triggers-queue-list')?.addEventListener('click', async e => {
    const appBtn = e.target.closest('.q-approve-btn');
    if (appBtn) {
      try {
        await apiFetch(`/api/triggers/queue/${encodeURIComponent(appBtn.dataset.qApprove)}/approve`, { method: 'POST' });
        await loadTriggersPanel();
        showToast('Kuyruk öğesi onaylandı ve başlatıldı');
      } catch (err) { showToast(err.message || 'Onaylanamadı'); }
      return;
    }
    const rejBtn = e.target.closest('.q-reject-btn');
    if (rejBtn) {
      try {
        await apiFetch(`/api/triggers/queue/${encodeURIComponent(rejBtn.dataset.qReject)}/reject`, { method: 'POST' });
        await loadTriggersPanel();
        showToast('Kuyruk öğesi reddedildi');
      } catch (err) { showToast(err.message || 'Reddedilemedi'); }
    }
  });

  document.getElementById('btn-sim-fault')?.addEventListener('click', async () => {
    if (!uiState.activeSessionId) return;
    try {
      const snap = await apiFetch(
        `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/fault`,
        { method: 'POST', body: JSON.stringify({ profile: 'transient' }) },
      );
      applySnapshot(snap);
      showToast('transient profil aktif: sonraki read_file/write_file zaman aşımı alacak');
    } catch (err) { showToast(err.message); }
  });

  document.getElementById('desktop-composer')?.addEventListener('submit', e => { e.preventDefault(); submitDesktopMessage(); });
  document.getElementById('desktop-input')?.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submitDesktopMessage(); }
  });

  document.querySelectorAll('.tui-quick').forEach(b => b.addEventListener('click', () => runTuiCommand(b.dataset.cmd)));
  document.getElementById('tui-form')?.addEventListener('submit', e => {
    e.preventDefault();
    const inp = document.getElementById('tui-input');
    runTuiCommand(inp.value);
    inp.value = '';
  });

  document.querySelectorAll('.cond-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const cond = btn.dataset.cond;
      if (!uiState.activeSessionId) { uiState.selectedCondition = cond; renderAblationMatrix(); return; }
      try {
        const snap = await apiFetch(
          `/api/sessions/${encodeURIComponent(uiState.activeSessionId)}/condition`,
          { method: 'POST', body: JSON.stringify({ condition: cond }) },
        );
        applySnapshot(snap);
        showToast(`Ablasyon koşulu güncellendi: ${cond}`);
      } catch (err) { showToast(err.message); }
    });
  });
}
