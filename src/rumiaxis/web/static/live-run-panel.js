(function (globalScope) {
  'use strict';

  function escHtml(value) {
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatStatusLabel(status) {
    const map = {
      running: 'çalışıyor',
      paused: 'duraklatıldı',
      awaiting_approval: 'onay bekliyor',
      done: 'tamam',
      max_steps: 'adım sınırı',
      budget_exhausted: 'bütçe doldu',
      loop_escalated: 'döngü kesildi',
      escalated: 'eskalasyon',
      error: 'hata',
      cancelled: 'iptal',
      idle: 'hazır',
    };
    return map[status] || String(status || 'hazır');
  }

  class LiveRunPanelStore {
    constructor(sessionId = null) {
      this.reset(sessionId);
    }

    reset(sessionId = null) {
      this.sessionId = sessionId;
      this.running = false;
      this.status = 'hazır';
      this.activeStep = 0;
      this.startedAtMs = null;
      this.finishedAtMs = null;
      this.wallMs = 0;
      this.stoppedBy = null;
      this.lastCall = null;
      this.totals = {
        prompt_tokens: 0,
        completion_tokens: 0,
        llm_calls: 0,
        agent_calls: 0,
        auditor_calls: 0,
        tool_calls: 0,
        faults: 0,
        recoveries: 0,
      };
      this.verdicts = [];
      this.recoveryChains = [];
      this._openChain = null;
      this.pendingApproval = null;
      this.undoableRuns = [];
      this.lastSandbox = null;
      this.items = [];
      this._seenKeys = new Set();
    }

    setPendingApproval(approval) {
      this.pendingApproval = approval ? Object.assign({}, approval) : null;
      if (this.pendingApproval) {
        this.status = 'awaiting_approval';
      } else if (this.running && this.status === 'awaiting_approval') {
        this.status = 'çalışıyor';
      }
    }

    _eventKey(rec) {
      if (rec && rec.seq != null) {
        return `seq:${rec.run_id || ''}:${rec.seq}`;
      }
      if (rec && rec.node_id) {
        return `node:${rec.node_id}`;
      }
      return null;
    }

    getElapsedSeconds(nowMs = Date.now()) {
      if (this.running && this.startedAtMs != null) {
        return Math.max(0, (nowMs - this.startedAtMs) / 1000);
      }
      if (this.wallMs > 0) {
        return this.wallMs / 1000;
      }
      if (this.startedAtMs != null && this.finishedAtMs != null) {
        return Math.max(0, (this.finishedAtMs - this.startedAtMs) / 1000);
      }
      return 0;
    }

    ingestTelemetry(rec, expectedSessionId = null) {
      if (!rec || typeof rec !== 'object') return false;
      if (expectedSessionId && this.sessionId && expectedSessionId !== this.sessionId) {
        return false;
      }
      const key = this._eventKey(rec);
      if (key && this._seenKeys.has(key)) {
        return false;
      }
      if (key) {
        this._seenKeys.add(key);
      }

      const ev = String(rec.event || '');
      const step = Number(rec.step || 0);
      if (step > this.activeStep) {
        this.activeStep = step;
      }
      const tsMs = rec.ts ? Math.round(Number(rec.ts) * 1000) : Date.now();

      if (ev === 'run.started') {
        this.running = true;
        this.status = 'çalışıyor';
        this.startedAtMs = tsMs;
        this.finishedAtMs = null;
        this.wallMs = 0;
        this.stoppedBy = null;
        this.activeStep = 0;
        this.lastCall = null;
        this.totals = {
          prompt_tokens: 0,
          completion_tokens: 0,
          llm_calls: 0,
          agent_calls: 0,
          auditor_calls: 0,
          tool_calls: 0,
          faults: 0,
          recoveries: 0,
        };
        this.verdicts = [];
        this.recoveryChains = [];
        this._openChain = null;
        this.items.push({
          key,
          seq: rec.seq,
          step: 0,
          kind: 'run',
          tone: 'cyan',
          summary: `Koşu başladı (maks ${rec.max_steps || 0} adım)`,
          details: rec,
        });
        return true;
      }

      if (ev === 'llm.completed') {
        const role = rec.role === 'auditor' ? 'auditor' : 'agent';
        const pt = Number(rec.prompt_tokens || 0);
        const ct = Number(rec.completion_tokens || 0);
        const latMs = Number(rec.latency_ms || 0);
        const tps = Number(rec.generation_tps || 0);
        this.lastCall = {
          role,
          step,
          latency_ms: latMs,
          prompt_tokens: pt,
          completion_tokens: ct,
          generation_tps: tps,
          load_duration_ms: Number(rec.load_duration_ms || 0),
          prompt_eval_duration_ms: Number(rec.prompt_eval_duration_ms || 0),
          eval_duration_ms: Number(rec.eval_duration_ms || 0),
        };
        this.totals.prompt_tokens += pt;
        this.totals.completion_tokens += ct;
        this.totals.llm_calls += 1;
        if (role === 'auditor') {
          this.totals.auditor_calls += 1;
        } else {
          this.totals.agent_calls += 1;
        }
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'llm',
          tone: role === 'auditor' ? 'indigo' : 'cyan',
          summary: `${role} LLM · ${latMs} ms · ${pt}→${ct} tok · ${tps.toFixed(1)} tok/s`,
          details: rec,
        });
        return true;
      }

      if (ev === 'tool.started') {
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'tool_start',
          tone: 'slate',
          summary: `${rec.tool || 'tool'} · başladı`,
          details: rec,
        });
        return true;
      }

      if (ev === 'tool.completed') {
        this.totals.tool_calls += 1;
        const ok = !!rec.ok;
        const latMs = Number(rec.latency_ms || 0);
        const toolName = String(rec.tool || 'tool');
        const statusText = ok ? 'başarılı' : (rec.error_type || 'hata');
        const retryTag = rec.retry ? ' (yeniden deneme)' : '';

        if (rec.retry && this._openChain) {
          this._openChain.stages.push(ok ? 'başarılı' : `hata (${statusText})`);
          this._openChain.ok = ok;
          this._openChain = null;
        }

        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'tool',
          tone: ok ? 'emerald' : 'rose',
          summary: `${toolName}${retryTag} · ${latMs} ms · ${statusText}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'path_policy_decision') {
        const allowed = rec.decision === 'allow';
        const reason = String(rec.reason || (allowed ? 'ok' : 'denied'));
        const mount = String(rec.mount || 'outside');
        const toolName = String(rec.tool || 'fs');
        const action = String(rec.action || 'read');
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'policy',
          tone: allowed ? 'slate' : 'rose',
          summary: `${toolName} [${action}] · ${mount} · ${allowed ? 'izin verildi' : `reddedildi (${reason})`}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'mcp.tool_called') {
        const ok = !!rec.ok;
        const latMs = Number(rec.latency_ms || 0);
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'mcp',
          tone: ok ? 'indigo' : 'rose',
          summary: `MCP (${rec.server || 'ext'}/${rec.tool || 'tool'}) [${rec.risk || 'exec'}] · ${latMs} ms · ${ok ? 'ok' : 'hata'}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'subagent.completed') {
        const ok = !!rec.passed;
        const arts = Array.isArray(rec.artifact_ids) && rec.artifact_ids.length
          ? ` · ${rec.artifact_ids.join(', ')}`
          : '';
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'subagent',
          tone: ok ? 'cyan' : 'rose',
          summary: `Alt ajan #${rec.subtask_id || '?'} [${rec.profile || 'full'}] · ${ok ? 'geçti' : 'başarısız'}${arts}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'context.compacted') {
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'compaction',
          tone: 'indigo',
          summary: `Bağlam sıkıştırıldı · ${rec.before_tokens || 0}→${rec.after_tokens || 0} tok (${rec.artifact_count || 0} artifact korundu)`,
          details: rec,
        });
        return true;
      }

      if (ev === 'run.paused') {
        this.running = false;
        this.stoppedBy = 'paused';
        this.status = formatStatusLabel('paused');
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'checkpoint',
          tone: 'amber',
          summary: `Duraklatıldı · adım ${step} (kalan HTN: ${rec.open_subtasks || 0})`,
          details: rec,
        });
        return true;
      }

      if (ev === 'run.resumed') {
        this.running = true;
        this.stoppedBy = null;
        this.status = 'çalışıyor';
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'checkpoint',
          tone: 'cyan',
          summary: `Kaldığı yerden devam (adım ${rec.from_step || step})`,
          details: rec,
        });
        return true;
      }

      if (ev === 'budget.exhausted') {
        this.running = false;
        this.stoppedBy = 'budget_exhausted';
        this.status = formatStatusLabel('budget_exhausted');
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'budget',
          tone: 'amber',
          summary: `Bütçe doldu (${rec.limit_type || 'limit'}) · ${rec.used_tokens || 0} tok`,
          details: rec,
        });
        return true;
      }

      if (ev === 'loop.circuit_break') {
        this.running = false;
        this.stoppedBy = 'loop_escalated';
        this.status = formatStatusLabel('loop_escalated');
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'circuit',
          tone: 'rose',
          summary: `Devre kesici · ${rec.tool || 'tool'} (${rec.reason || 'loop'})`,
          details: rec,
        });
        return true;
      }

      if (ev === 'recipe.verified') {
        const ok = !!rec.passed;
        const pCount = Number(rec.passed_count || 0);
        const tCount = Number(rec.total_count || 0);
        this.verdicts.push({
          source: 'recipe.verify',
          passed: ok,
          reason: `${pCount}/${tCount} kontrol`,
        });
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'verdict',
          tone: ok ? 'emerald' : 'rose',
          summary: `Tarif doğrulama · ${ok ? 'geçti' : 'başarısız'} (${pCount}/${tCount})`,
          details: rec,
        });
        return true;
      }

      if (ev === 'sandbox.completed') {
        const exitCode = Number(rec.exit_code ?? -1);
        const durMs = Number(rec.duration_ms || 0);
        const timedOut = !!rec.timed_out;
        const ok = !timedOut && exitCode === 0;
        this.lastSandbox = {
          mode: String(rec.mode || 'docker_sandbox'),
          docker_image: String(rec.docker_image || ''),
          exit_code: exitCode,
          duration_ms: durMs,
          timed_out: timedOut,
          cpu_limit: String(rec.cpu_limit || '—'),
          memory_limit: String(rec.memory_limit || '—'),
          pids_limit: Number(rec.pids_limit || 0),
          network: String(rec.network || '—'),
          read_only_rootfs: !!rec.read_only_rootfs,
          ro_mounts_count: Number(rec.ro_mounts_count || 0),
          stdout_bytes: Number(rec.stdout_bytes || 0),
          stderr_bytes: Number(rec.stderr_bytes || 0),
          redacted_secrets: Number(rec.redacted_secrets || 0),
        };
        const statusTxt = timedOut ? 'zaman aşımı' : `exit=${exitCode}`;
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'sandbox',
          tone: ok ? 'emerald' : 'rose',
          summary: `Sandbox (${this.lastSandbox.mode}) · ${statusTxt} · ${durMs} ms`,
          details: rec,
        });
        return true;
      }

      if (ev === 'approval.requested') {
        this.status = 'awaiting_approval';
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'approval',
          tone: 'amber',
          summary: `Onay bekleniyor · ${rec.tool || 'tool'} (${rec.risk || 'risk'})`,
          details: rec,
        });
        return true;
      }

      if (ev === 'approval.resolved') {
        if (this.running && this.status === 'awaiting_approval') {
          this.status = 'çalışıyor';
        }
        const ok = !!rec.allowed;
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'approval',
          tone: ok ? 'emerald' : 'rose',
          summary: `Onay ${ok ? 'verildi' : 'reddedildi'} · ${rec.tool || 'tool'}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'fault.injected') {
        this.totals.faults += 1;
        const kindLabel = rec.kind === 'timeout' ? 'Geçici hata' : `Enjekte hata (${rec.kind || 'fault'})`;
        this._openChain = {
          tool: String(rec.tool || 'tool'),
          seq: rec.seq,
          stages: [kindLabel],
          ok: null,
        };
        this.recoveryChains.push(this._openChain);
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'fault',
          tone: 'amber',
          summary: `${kindLabel} · ${rec.tool || 'tool'}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'recovery') {
        this.totals.recoveries += 1;
        const action = String(rec.action || '').toLowerCase();
        const actionLabel =
          action === 'retry_same'
            ? 'yeniden deneme'
            : action === 'retry_with_hint'
              ? 'ipucuyla tekrar'
              : action === 'replan'
                ? 'yeniden planlama'
                : action === 'escalate'
                  ? 'eskalasyon'
                  : action || 'kurtarma';
        if (!this._openChain) {
          this._openChain = {
            tool: String(rec.tool || 'tool'),
            seq: rec.seq,
            stages: [String(rec.error_type || 'Hata')],
            ok: null,
          };
          this.recoveryChains.push(this._openChain);
        }
        this._openChain.stages.push(actionLabel);
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'recovery',
          tone: 'amber',
          summary: `Kurtarma (${rec.tool || 'tool'}): ${actionLabel}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'audit' || ev === 'code_audit') {
        const passed = !!rec.passed;
        const label = ev === 'code_audit' ? 'CodeVerifier' : 'Auditor';
        this.verdicts.push({
          source: label,
          passed,
          reason: String(rec.reason || (passed ? 'doğrulandı' : 'başarısız')),
          step,
          seq: rec.seq,
        });
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'audit',
          tone: passed ? 'emerald' : 'rose',
          summary: `${label} · ${passed ? 'geçti' : 'reddedildi'}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'branch_recovery') {
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'branch',
          tone: 'amber',
          summary: `SessionTree dallanma → ${rec.checkout_node_id || ''}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'escalation') {
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'escalation',
          tone: 'rose',
          summary: `Eskalasyon · ${rec.decision || ''}`,
          details: rec,
        });
        return true;
      }

      if (ev === 'run.completed') {
        this.running = false;
        this.finishedAtMs = tsMs;
        this.wallMs = Number(rec.wall_ms || 0);
        this.stoppedBy = String(rec.stopped_by || 'done');
        this.status = formatStatusLabel(this.stoppedBy);
        this.items.push({
          key,
          seq: rec.seq,
          step,
          kind: 'run_end',
          tone: this.stoppedBy === 'done' ? 'emerald' : 'rose',
          summary: `Koşu bitti · ${this.status} (${(this.wallMs / 1000).toFixed(2)} sn)`,
          details: rec,
        });
        return true;
      }

      return false;
    }

    ingestNodeEvent(node, expectedSessionId = null) {
      if (!node || !node.node_id) return false;
      if (expectedSessionId && this.sessionId && expectedSessionId !== this.sessionId) {
        return false;
      }
      const key = `node:${node.node_id}`;
      if (this._seenKeys.has(key)) {
        return false;
      }
      this._seenKeys.add(key);

      const meta = node.meta || {};
      let summary = `Düğüm · ${node.kind}`;
      let tone = 'slate';
      if (node.kind === 'tool') {
        const latMs = Math.round(Number(meta.latency_s || 0) * 1000);
        const ok = meta.ok !== false;
        summary = `Düğüm: ${meta.tool_name || 'tool'} · ${latMs} ms · ${ok ? 'başarılı' : (meta.error_type || 'hata')}`;
        tone = ok ? 'emerald' : 'rose';
      } else if (node.kind === 'assistant') {
        const pt = Number(meta.prompt_tokens || 0);
        const ct = Number(meta.completion_tokens || 0);
        summary = `Düğüm: asistan · ${pt}→${ct} tok`;
        tone = 'cyan';
      } else if (node.kind === 'branch_summary') {
        summary = 'Düğüm: dal özeti (checkout)';
        tone = 'amber';
      }

      const safeMeta = {
        node_id: node.node_id,
        parent_id: node.parent_id || null,
        kind: node.kind,
        ts: node.ts,
        tool_name: meta.tool_name,
        ok: meta.ok,
        error_type: meta.error_type,
        latency_s: meta.latency_s,
        prompt_tokens: meta.prompt_tokens,
        completion_tokens: meta.completion_tokens,
      };
      this.items.push({
        key,
        seq: null,
        step: this.activeStep,
        kind: 'node',
        tone,
        summary,
        details: safeMeta,
      });
      return true;
    }

    markStopped(reason = 'hata') {
      this.running = false;
      if (this.finishedAtMs == null) {
        this.finishedAtMs = Date.now();
      }
      this.stoppedBy = reason;
      this.status = formatStatusLabel(reason);
    }

    syncFromSnapshot(snap) {
      if (!snap || !snap.session) return;
      const sid = snap.session.id;
      if (this.sessionId && sid !== this.sessionId) {
        return;
      }
      if (!this.sessionId) {
        this.sessionId = sid;
      }

      const tele = Array.isArray(snap.telemetry) ? snap.telemetry : [];
      for (const rec of tele) {
        this.ingestTelemetry(rec, sid);
      }

      const sessRunning = !!snap.session.running;
      const sessStatus = String(snap.session.status || 'hazır');
      if (sessRunning) {
        this.running = true;
        if (this.startedAtMs == null) {
          this.startedAtMs = Date.now();
        }
        this.status = sessStatus;
      } else {
        // Koşu hata, iptal, eskalasyon veya tamamlama ile bittiyse "çalışıyor" durumunda kalma
        this.running = false;
        if (this.startedAtMs != null && this.finishedAtMs == null) {
          this.finishedAtMs = Date.now();
        }
        this.status = sessStatus;
        if (!this.stoppedBy && sessStatus !== 'hazır') {
          this.stoppedBy = sessStatus;
        }
      }
      if (typeof snap.session.steps === 'number' && snap.session.steps > this.activeStep) {
        this.activeStep = snap.session.steps;
      }
      this.pendingApproval = snap.pending_approval ? Object.assign({}, snap.pending_approval) : null;
      if (this.pendingApproval) {
        this.status = 'awaiting_approval';
      }
      this.undoableRuns = Array.isArray(snap.trash?.undoable_runs) ? snap.trash.undoable_runs.slice() : [];
    }
  }

  function createLiveRunPanel(container, callbacks = {}) {
    const store = new LiveRunPanelStore(null);
    let tickTimer = null;
    const onApprovalDecision = typeof callbacks.onApprovalDecision === 'function' ? callbacks.onApprovalDecision : null;
    const onUndoLastRun = typeof callbacks.onUndoLastRun === 'function' ? callbacks.onUndoLastRun : null;

    function toneClasses(tone) {
      const map = {
        cyan: 'border-cyan-500/35 text-cyan-300 bg-cyan-500/5',
        indigo: 'border-indigo-500/35 text-indigo-300 bg-indigo-500/5',
        emerald: 'border-emerald-500/35 text-emerald-300 bg-emerald-500/5',
        amber: 'border-amber-500/35 text-amber-300 bg-amber-500/5',
        rose: 'border-rose-500/35 text-rose-300 bg-rose-500/5',
        slate: 'border-slate-800 text-slate-300 bg-slate-900/60',
      };
      return map[tone] || map.slate;
    }

    function ensureTimer() {
      if (store.running && !tickTimer) {
        tickTimer = setInterval(() => {
          const el = container && container.querySelector('#live-elapsed');
          if (el) {
            el.textContent = `${store.getElapsedSeconds().toFixed(1)} sn`;
          }
          if (!store.running) {
            clearInterval(tickTimer);
            tickTimer = null;
          }
        }, 250);
      } else if (!store.running && tickTimer) {
        clearInterval(tickTimer);
        tickTimer = null;
      }
    }

    function render() {
      if (!container) return;
      ensureTimer();

      const badgeCls = store.status === 'awaiting_approval'
        ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
        : store.running
          ? 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30'
          : store.status === 'hata' || store.status === 'eskalasyon' || store.status === 'iptal'
            ? 'bg-rose-500/15 text-rose-300 border-rose-500/30'
            : 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30';

      const last = store.lastCall;
      const lastVerdict = store.verdicts.length ? store.verdicts[store.verdicts.length - 1] : null;
      const chainsHtml = store.recoveryChains.length
        ? store.recoveryChains
            .map(ch => {
              const cls = ch.ok === true
                ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-200'
                : ch.ok === false
                  ? 'border-rose-500/35 bg-rose-500/10 text-rose-200'
                  : 'border-amber-500/35 bg-amber-500/10 text-amber-200';
              return `
                <div class="px-2.5 py-1.5 rounded-lg border text-[11px] font-mono ${cls}">
                  <span class="text-slate-400">${escHtml(ch.tool)}:</span> ${escHtml(ch.stages.join(' → '))}
                </div>
              `;
            })
            .join('')
        : '<div class="text-[11px] text-slate-500">Hata veya kurtarma olayı yok.</div>';

      const timelineHtml = store.items.length
        ? store.items
            .slice(-80)
            .reverse()
            .map(item => `
              <details class="rounded-lg border px-2.5 py-1.5 ${toneClasses(item.tone)}">
                <summary class="cursor-pointer list-none flex items-center justify-between gap-2 text-[11px] font-mono">
                  <span class="truncate">${escHtml(item.summary)}</span>
                  <span class="text-[10px] text-slate-500 shrink-0">${item.seq != null ? `#${escHtml(item.seq)}` : 'node'}</span>
                </summary>
                <pre class="mt-2 pt-2 border-t border-slate-800/80 text-[10px] text-slate-300 whitespace-pre-wrap break-all font-mono">${escHtml(JSON.stringify(item.details, null, 2))}</pre>
              </details>
            `)
            .join('')
        : '<div class="text-[11px] text-slate-500">Görev çalıştırıldığında olaylar burada görünür.</div>';

      const approval = store.pendingApproval;
      const approvalCardHtml = approval
        ? `
          <div id="live-approval-card" class="rounded-xl border border-amber-500/45 bg-amber-500/10 p-2.5 space-y-2">
            <div class="flex items-center justify-between gap-2">
              <span class="text-[10px] font-semibold uppercase tracking-wider text-amber-300">Onay Kapısı · awaiting_approval</span>
              <span class="text-[10px] font-mono px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-200">${escHtml(approval.risk || 'risk')}</span>
            </div>
            <div class="text-[11px] font-mono text-slate-100 bg-slate-950/80 px-2 py-1 rounded border border-slate-800 break-all">${escHtml(approval.text || approval.tool || '')}</div>
            ${Array.isArray(approval.affected_files) && approval.affected_files.length ? `
              <div class="flex flex-wrap gap-1">
                ${approval.affected_files.map(f => `<span class="text-[10px] font-mono px-1.5 py-0.5 rounded bg-slate-900 border border-slate-700 text-amber-200">${escHtml(f)}</span>`).join('')}
              </div>
            ` : ''}
            ${approval.diff ? `<pre class="max-h-36 overflow-auto text-[10px] font-mono text-slate-200 bg-slate-950/90 p-2 rounded border border-slate-800 whitespace-pre-wrap">${escHtml(approval.diff)}</pre>` : ''}
            <div class="text-[10px] text-slate-400">${escHtml(approval.subtitle || '')}</div>
            <div class="flex items-center gap-1.5 pt-0.5">
              <button type="button" data-live-approval="approve_once" class="flex-1 px-2 py-1 rounded-lg bg-emerald-500 hover:bg-emerald-400 text-slate-950 text-[11px] font-semibold">Onayla</button>
              <button type="button" data-live-approval="deny" class="flex-1 px-2 py-1 rounded-lg bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 border border-rose-500/40 text-[11px] font-semibold">Reddet</button>
            </div>
          </div>
        `
        : '';

      const undoBtnHtml = store.undoableRuns.length
        ? `<button type="button" id="btn-live-undo" class="w-full px-2.5 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700 text-[11px] font-mono text-amber-300 flex items-center justify-between">
             <span>Son Koşuyu Geri Al (.agent_trash)</span>
             <span class="text-[10px] text-slate-400">${store.undoableRuns.length} koşu</span>
           </button>`
        : '';

      const sbx = store.lastSandbox;
      const sandboxCardHtml = sbx
        ? `
          <div id="live-sandbox-card" class="rounded-xl bg-slate-900/70 border border-slate-800 p-2.5 space-y-1.5 text-[11px] font-mono">
            <div class="flex items-center justify-between">
              <span class="text-[10px] uppercase tracking-wider text-slate-400 font-semibold font-sans">Sandbox Yürütme</span>
              <span class="text-[10px] ${sbx.timed_out || sbx.exit_code !== 0 ? 'text-rose-300' : 'text-emerald-300'}">${sbx.timed_out ? 'zaman aşımı' : `exit=${escHtml(sbx.exit_code)}`}</span>
            </div>
            <div class="grid grid-cols-2 gap-1 text-slate-400">
              <div>Mod: <span class="text-slate-100">${escHtml(sbx.mode)}</span></div>
              <div>Süre: <span class="text-cyan-300">${escHtml(sbx.duration_ms)} ms</span></div>
              <div>Kota: <span class="text-slate-100">${escHtml(sbx.cpu_limit)} CPU / ${escHtml(sbx.memory_limit)}</span></div>
              <div>İzolasyon: <span class="text-slate-100">net=${escHtml(sbx.network)}${sbx.read_only_rootfs ? ' · ro' : ''}</span></div>
              <div>Çıktı: <span class="text-slate-200">${escHtml(sbx.stdout_bytes)}B / ${escHtml(sbx.stderr_bytes)}B</span></div>
              <div>Maskelenen: <span class="${sbx.redacted_secrets > 0 ? 'text-amber-300' : 'text-slate-400'}">${escHtml(sbx.redacted_secrets)} sır</span></div>
            </div>
          </div>
        `
        : '';

      container.innerHTML = `
        <div class="flex items-center justify-between">
          <h2 class="text-xs font-semibold text-slate-200">Canlı Koşu &amp; Performans</h2>
          <span id="live-status-badge" class="text-[10px] font-mono px-2 py-0.5 rounded-full border ${badgeCls}">${escHtml(formatStatusLabel(store.status))}</span>
        </div>

        ${approvalCardHtml}
        ${undoBtnHtml}
        ${sandboxCardHtml}

        <div class="grid grid-cols-2 gap-2 text-[11px] font-mono">
          <div class="rounded-xl bg-slate-900/80 border border-slate-800 p-2">
            <div class="text-[9px] uppercase text-slate-500">Görev Süresi</div>
            <div id="live-elapsed" class="text-cyan-300 font-semibold mt-0.5">${store.getElapsedSeconds().toFixed(1)} sn</div>
          </div>
          <div class="rounded-xl bg-slate-900/80 border border-slate-800 p-2">
            <div class="text-[9px] uppercase text-slate-500">Aktif Adım</div>
            <div id="live-step" class="text-slate-100 font-semibold mt-0.5">${escHtml(store.activeStep)}</div>
          </div>
        </div>

        <div class="rounded-xl bg-slate-900/70 border border-slate-800 p-2.5 space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">Son Çağrı (Çağrı Bitiminde)</span>
            <span class="text-[10px] font-mono text-indigo-300">${last ? escHtml(last.role) : '—'}</span>
          </div>
          ${last ? `
            <div class="grid grid-cols-2 gap-1.5 text-[11px] font-mono">
              <div class="text-slate-400">Gecikme: <span class="text-slate-100">${escHtml(last.latency_ms)} ms</span></div>
              <div class="text-slate-400">Üretim: <span class="text-emerald-300">${last.generation_tps.toFixed(1)} tok/s</span></div>
              <div class="text-slate-400">Giriş: <span class="text-cyan-300">${last.prompt_tokens.toLocaleString('tr-TR')}</span></div>
              <div class="text-slate-400">Çıkış: <span class="text-cyan-300">${last.completion_tokens.toLocaleString('tr-TR')}</span></div>
            </div>
          ` : '<div class="text-[11px] text-slate-500">Henüz tamamlanmış model çağrısı yok.</div>'}
        </div>

        <div class="rounded-xl bg-slate-900/70 border border-slate-800 p-2.5 space-y-1.5">
          <div class="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">Koşu Toplamları</div>
          <div class="grid grid-cols-2 gap-1.5 text-[11px] font-mono">
            <div class="text-slate-400">Toplam Giriş: <span class="text-slate-100">${store.totals.prompt_tokens.toLocaleString('tr-TR')}</span></div>
            <div class="text-slate-400">Toplam Çıkış: <span class="text-slate-100">${store.totals.completion_tokens.toLocaleString('tr-TR')}</span></div>
            <div class="text-slate-400">LLM (A/D): <span class="text-slate-100">${store.totals.agent_calls}/${store.totals.auditor_calls}</span></div>
            <div class="text-slate-400">Araç / Hata: <span class="text-slate-100">${store.totals.tool_calls} / ${store.totals.faults}</span></div>
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">Hata &amp; Kurtarma Sırası</div>
          <div class="space-y-1">${chainsHtml}</div>
        </div>

        <div class="rounded-xl bg-slate-950/80 border border-slate-800 p-2.5 text-[11px] font-mono space-y-1">
          <div class="text-[10px] uppercase tracking-wider text-slate-400 font-semibold font-sans">Koşu Özeti</div>
          <div class="text-slate-300">Durma nedeni: <span class="text-cyan-300">${escHtml(store.stoppedBy || (store.running ? 'devam ediyor' : '—'))}</span></div>
          <div class="text-slate-300">Doğrulayıcı: <span class="${lastVerdict ? (lastVerdict.passed ? 'text-emerald-300' : 'text-rose-300') : 'text-slate-500'}">${lastVerdict ? `${escHtml(lastVerdict.source)} (${lastVerdict.passed ? 'geçti' : 'reddedildi'})` : '—'}</span></div>
        </div>

        <div class="space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">Telemetri &amp; Araç Akışı</span>
            <span class="text-[10px] font-mono text-slate-500">${store.items.length} olay</span>
          </div>
          <div id="live-events-list" class="space-y-1">${timelineHtml}</div>
        </div>
      `;

      if (onApprovalDecision) {
        container.querySelectorAll('[data-live-approval]').forEach(btn => {
          btn.addEventListener('click', () => onApprovalDecision(btn.dataset.liveApproval));
        });
      }
      if (onUndoLastRun) {
        const undoBtn = container.querySelector('#btn-live-undo');
        if (undoBtn) {
          undoBtn.addEventListener('click', () => onUndoLastRun());
        }
      }
    }

    return {
      store,
      reset(sessionId) {
        store.reset(sessionId);
        render();
      },
      setPendingApproval(approval) {
        store.setPendingApproval(approval);
        render();
      },
      ingestTelemetry(rec, expectedSessionId) {
        if (store.ingestTelemetry(rec, expectedSessionId)) {
          render();
        }
      },
      ingestNodeEvent(node, expectedSessionId) {
        if (store.ingestNodeEvent(node, expectedSessionId)) {
          render();
        }
      },
      syncFromSnapshot(snap) {
        store.syncFromSnapshot(snap);
        render();
      },
      markStopped(reason) {
        store.markStopped(reason);
        render();
      },
      render,
    };
  }

  const exported = { LiveRunPanelStore, createLiveRunPanel };
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = exported;
  }
  if (globalScope) {
    globalScope.RumiLiveRunPanel = exported;
  }
})(typeof window !== 'undefined' ? window : globalThis);
