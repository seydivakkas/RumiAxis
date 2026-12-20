from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from typing import Any

from rumiaxis.core.fs_policy import FilesystemPolicy, FsAction
from rumiaxis.core.interfaces import Hook, RiskLevel, RunContext, ToolSpec
from rumiaxis.extensions.shell_sandbox import redact_sensitive_output

_RISK_ALIASES: dict[str, RiskLevel] = {
    "read": "read_only",
    "read_only": "read_only",
    "readonly": "read_only",
    "write": "workspace_write",
    "workspace_write": "workspace_write",
    "exec": "exec_or_external",
    "external": "exec_or_external",
    "exec_or_external": "exec_or_external",
    "destructive": "destructive",
    "delete": "destructive",
}

_DESTRUCTIVE_RE = re.compile(
    r"(?:^|[_\-\s])(delete|remove|drop|truncate|purge|wipe|destroy|unlink|rm|force_push|reset_hard)(?:$|[_\-\s])",
    re.IGNORECASE,
)
_WRITE_NAME_RE = re.compile(
    r"(?:^|[_\-\s])(write|save|create|update|insert|patch|edit|append|commit|export|move|rename|copy)(?:$|[_\-\s])",
    re.IGNORECASE,
)
_PATH_ARG_EXACT = frozenset(
    {"path", "file", "filepath", "filename", "directory", "dir", "folder", "repo", "target", "source", "dest"}
)


def _is_path_arg_key(key: str) -> bool:
    low = key.strip().lower()
    if low in _PATH_ARG_EXACT:
        return True
    return low.endswith(("_path", "_file", "_dir", "_folder"))


def infer_mcp_tool_risk(
    tool_meta: dict[str, Any],
    *,
    tool_risk_overrides: dict[str, str] | None = None,
    default_risk: RiskLevel = "exec_or_external",
) -> RiskLevel:
    """Harici MCP aracı için 4 katmanlı otomatik risk sınıfı belirler (fail-closed).

    1) İsimde veya MCP `annotations.destructiveHint` alanında yıkıcı sinyal varsa
       her zaman `destructive` (düşürülemez).
    2) Sunucu konfigürasyonundaki açık `tool_risk_overrides` beyanı.
    3) MCP `annotations` (`readOnlyHint`, `openWorldHint`) veya araç `risk` beyanı.
    4) Beyan yoksa fail-closed varsayılan: `exec_or_external` (asla sessizce `read_only` sayılmaz).
    """
    tname = str(tool_meta.get("name") or "")
    annotations = tool_meta.get("annotations") or {}
    if not isinstance(annotations, dict):
        annotations = {}

    # 1) Yıkıcı güvenlik yükseltmesi (güvenilmeyen MCP meta verisi bunu düşüremez)
    if bool(annotations.get("destructiveHint")) or _DESTRUCTIVE_RE.search(tname):
        return "destructive"

    # 2) Açık yapılandırma geçersiz kılması
    if tool_risk_overrides and tname in tool_risk_overrides:
        mapped = _RISK_ALIASES.get(str(tool_risk_overrides[tname]).strip().lower())
        if mapped:
            return mapped

    # 3) Araç düzeyinde açık risk beyanı
    raw_risk = tool_meta.get("risk")
    if raw_risk is not None:
        mapped = _RISK_ALIASES.get(str(raw_risk).strip().lower())
        if mapped:
            return mapped

    # 4) Standart MCP annotations
    if bool(annotations.get("openWorldHint")):
        return "exec_or_external"
    if bool(annotations.get("readOnlyHint")):
        return "read_only"

    # 5) Fail-closed varsayılan
    return default_risk


def _action_for_mcp_tool(tool_name: str, risk: RiskLevel) -> FsAction:
    if risk == "destructive":
        return "delete"
    if risk == "workspace_write":
        return "write"
    if risk == "read_only":
        return "read"
    if _WRITE_NAME_RE.search(tool_name):
        return "write"
    return "read"


class StdioMcpClient:
    """Ek bağımlılık gerektirmeyen yalın MCP JSON-RPC 2.0 (stdio) istemcisi."""

    def __init__(self, command: list[str], cwd: str | None = None) -> None:
        self.command = command
        self.cwd = cwd
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        cmd = list(self.command)
        if cmd:
            resolved = shutil.which(cmd[0])
            if resolved:
                cmd[0] = resolved
        self._proc = subprocess.Popen(
            cmd,
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        init_res = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "rumiaxis", "version": "0.1.0"},
            },
        )
        if isinstance(init_res, dict) and init_res.get("serverInfo") and self._proc.stdin is not None:
            self._proc.stdin.write(
                json.dumps(
                    {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                    ensure_ascii=False,
                )
                + "\n"
            )
            self._proc.stdin.flush()

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError("MCP sunucusu başlatılmadı")
        self._req_id += 1
        req = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": method,
            "params": params or {},
        }
        self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"MCP sunucusu yanıt vermedi: {err.strip()}")
        resp = json.loads(line)
        if "error" in resp and resp["error"] is not None:
            raise RuntimeError(f"MCP hatası: {resp['error']}")
        return resp.get("result", {})

    def list_tools(self) -> list[dict[str, Any]]:
        self.start()
        return list(self._rpc("tools/list").get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        self.start()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        content = result.get("content", [])
        if isinstance(content, list):
            parts = [
                str(item.get("text", item)) if isinstance(item, dict) else str(item)
                for item in content
            ]
            return "\n".join(parts)
        return json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                self._proc.kill()
            self._proc = None


class McpBridgeExtension:
    """Politika korumalı ve otomatik risk sınıflandırmalı MCP köprüsü.

    - Harici her MCP aracı otomatik 4 katmanlı risk sınıfına (`read_only`,
      `workspace_write`, `exec_or_external`, `destructive`) atanır; risk beyanı
      olmayan araçlar fail-closed olarak `exec_or_external` kabul edilir.
    - Dosya yolu argümanları MCP sunucusuna gönderilmeden önce `FilesystemPolicy`
      duvarından geçirilir.
    - Çıktılar `redact_sensitive_output()` ile gizlilik filtresinden geçer ve
      `mcp.tool_called` telemetrisi ham argüman/çıktı sızdırmadan yayınlanır.
    """

    always_active = False

    def __init__(
        self,
        name: str,
        command: list[str],
        summary: str = "Harici MCP sunucusu araçlarını politika ve risk denetimiyle bağlar.",
        always_active: bool = False,
        *,
        policy: FilesystemPolicy | None = None,
        tool_risk_overrides: dict[str, str] | None = None,
        default_risk: RiskLevel = "exec_or_external",
        enforce_fs_policy: bool = True,
    ) -> None:
        self.name = name
        self.summary = summary
        self.always_active = always_active
        self.policy = policy
        self.tool_risk_overrides = dict(tool_risk_overrides or {})
        self.default_risk: RiskLevel = default_risk
        self.enforce_fs_policy = enforce_fs_policy
        self.client = StdioMcpClient(command)

    def _effective_policy(self, ctx: RunContext) -> FilesystemPolicy:
        if self.policy is not None:
            return self.policy
        pol = ctx.metadata.get("fs_policy")
        if isinstance(pol, FilesystemPolicy):
            return pol
        return FilesystemPolicy.for_workspace(ctx.workdir)

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        specs: list[ToolSpec] = []
        for item in self.client.list_tools():
            tname = item["name"]
            full_name = f"{self.name}__{tname}"
            desc = item.get("description", f"MCP aracı: {tname}")
            schema = item.get("inputSchema") or {"properties": {}, "required": []}
            params = {
                "properties": schema.get("properties", {}),
                "required": schema.get("required", []),
            }
            risk = infer_mcp_tool_risk(
                item,
                tool_risk_overrides=self.tool_risk_overrides,
                default_risk=self.default_risk,
            )

            def _make_fn(tool_name: str, qualified_name: str, tool_risk: RiskLevel):
                def _call(**kwargs: Any) -> str:
                    t0 = time.perf_counter()
                    policy_checked = 0
                    safe_kwargs = dict(kwargs)
                    if self.enforce_fs_policy:
                        pol = self._effective_policy(ctx)
                        fs_action = _action_for_mcp_tool(tool_name, tool_risk)
                        for k, v in list(safe_kwargs.items()):
                            if _is_path_arg_key(k) and isinstance(v, str) and v.strip():
                                resolved = pol.authorize(
                                    v,
                                    action=fs_action,
                                    tool=qualified_name,
                                    ctx=ctx,
                                )
                                safe_kwargs[k] = str(resolved)
                                policy_checked += 1

                    ok = False
                    redacted_count = 0
                    try:
                        raw_out = self.client.call_tool(tool_name, safe_kwargs)
                        safe_out, redacted_count = redact_sensitive_output(raw_out)
                        ok = True
                        return safe_out
                    finally:
                        dur_ms = int(round((time.perf_counter() - t0) * 1000))
                        tracer = ctx.metadata.get("tracer")
                        if tracer is not None:
                            log_fn = getattr(tracer, "log", None)
                            if callable(log_fn):
                                log_fn(
                                    "mcp.tool_called",
                                    step=int(getattr(ctx, "step", 0) or 0),
                                    server=self.name,
                                    tool=tool_name,
                                    qualified_tool=qualified_name,
                                    risk=tool_risk,
                                    ok=ok,
                                    latency_ms=dur_ms,
                                    policy_checked_paths=policy_checked,
                                    redacted_secrets=redacted_count,
                                )

                return _call

            specs.append(
                ToolSpec(
                    name=full_name,
                    description=f"[{risk}] {desc}",
                    parameters=params,
                    fn=_make_fn(tname, full_name, risk),
                    risk=risk,
                )
            )
        return specs

    def hooks(self, ctx: RunContext) -> list[Hook]:
        return []

    def prompt_fragment(self) -> str:
        return (
            f"'{self.name}' MCP sunucusu politika ve risk denetimiyle bağlı; "
            f"araçlar '{self.name}__<araç>' ön ekiyle çağrılır."
        )

    def close(self) -> None:
        self.client.close()
