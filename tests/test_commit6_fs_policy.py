from __future__ import annotations

import json
import os
from pathlib import Path

from rumiaxis.core.fs_policy import FilesystemPolicy, MountSpec
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.tracer import TracerHook


class _SeqLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        return self._responses.pop(0)


def test_scoped_mounts_allow_ro_reads_and_block_ro_writes_and_outside(tmp_path: Path):
    ws = tmp_path / "workspace"
    desktop = tmp_path / "Desktop"
    outside = tmp_path / "Vault"
    ws.mkdir()
    desktop.mkdir()
    outside.mkdir()

    (ws / "notes.txt").write_text("workspace-notu", encoding="utf-8")
    (desktop / "todo.txt").write_text("masaüstü-görevi", encoding="utf-8")
    (outside / "bank.txt").write_text("gizli-kasa", encoding="utf-8")

    policy = FilesystemPolicy(
        workspace=ws,
        mounts=[MountSpec.create("desktop", desktop, mode="ro")],
    )
    ctx = RunContext(run_id="c6_mounts", goal="mount testi", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension(policy=policy).tools(ctx):
        reg.add(spec)

    # Workspace rw: okuma + yazma izinli
    assert reg.call("read_file", {"path": "notes.txt"}).output == "workspace-notu"
    w_ok = reg.call("write_file", {"path": "out.txt", "content": "yazıldı"})
    assert w_ok.ok
    assert (ws / "out.txt").read_text(encoding="utf-8") == "yazıldı"

    # Desktop ro: @desktop, desktop: ve mutlak yol ile okuma/listeleme izinli
    assert reg.call("read_file", {"path": "@desktop/todo.txt"}).output == "masaüstü-görevi"
    assert reg.call("read_file", {"path": "desktop:todo.txt"}).output == "masaüstü-görevi"
    assert reg.call("read_file", {"path": str(desktop / "todo.txt")}).output == "masaüstü-görevi"

    ls_desk = reg.call("list_files", {"path": "@desktop"})
    assert ls_desk.ok
    assert "@desktop/todo.txt" in ls_desk.output

    # Desktop ro: yazma kesinlikle reddedilmeli
    w_ro = reg.call("write_file", {"path": "@desktop/todo.txt", "content": "değiştir"})
    assert not w_ro.ok
    assert "salt okunur" in w_ro.error.lower()
    assert (desktop / "todo.txt").read_text(encoding="utf-8") == "masaüstü-görevi"

    # İzinli kök dışındaki klasör (Vault) reddedilmeli
    out_read = reg.call("read_file", {"path": str(outside / "bank.txt")})
    assert not out_read.ok
    assert "yasak" in out_read.error.lower()


def test_path_traversal_and_symlink_escape_are_blocked(tmp_path: Path):
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()

    (ws / "safe.txt").write_text("guvenli", encoding="utf-8")
    (outside / "secret.txt").write_text("DISARI_GIZLI_VERI", encoding="utf-8")

    # 1) Path traversal (../)
    policy = FilesystemPolicy.for_workspace(ws)
    for bad in ("../outside/secret.txt", "sub/../../outside/secret.txt", "..\\outside\\secret.txt"):
        d = policy.evaluate(bad, action="read")
        assert not d.allowed
        assert d.reason == "path_traversal"

    # 2) Gerçek OS symlink kaçışı (dosya ve dizin symlink'i)
    link_file = ws / "escape_file.txt"
    os.symlink(outside / "secret.txt", link_file)
    d_link = policy.evaluate("escape_file.txt", action="read")
    assert not d_link.allowed
    assert d_link.reason == "symlink_escape"

    link_dir = ws / "escape_dir"
    os.symlink(outside, link_dir, target_is_directory=True)
    d_dir_link = policy.evaluate("escape_dir/secret.txt", action="read")
    assert not d_dir_link.allowed
    assert d_dir_link.reason == "symlink_escape"

    # 3) Workspace içi güvenli symlink izinli olmalı
    internal_link = ws / "alias_safe.txt"
    os.symlink(ws / "safe.txt", internal_link)
    d_ok = policy.evaluate("alias_safe.txt", action="read")
    assert d_ok.allowed
    assert d_ok.reason == "ok"

    # 4) list_files kaçan symlink'i listelememeli
    ctx = RunContext(run_id="c6_sym", goal="symlink", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension(policy=policy).tools(ctx):
        reg.add(spec)
    listed = reg.call("list_files", {})
    assert listed.ok
    assert "safe.txt" in listed.output
    assert "escape_file.txt" not in listed.output


def test_sensitive_files_and_profiles_are_blocked_and_hidden(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "ok.txt").write_text("normal", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=SUPER_SECRET", encoding="utf-8")
    (ws / ".env.production").write_text("DB_PASS=123", encoding="utf-8")
    (ws / "server.pem").write_text("PRIVATE KEY", encoding="utf-8")
    (ws / ".ssh").mkdir()
    (ws / ".ssh" / "id_rsa").write_text("SSH_PRIVATE", encoding="utf-8")
    chrome_dir = ws / "Google" / "Chrome" / "User Data" / "Default"
    chrome_dir.mkdir(parents=True)
    (chrome_dir / "Login Data").write_text("browser-creds", encoding="utf-8")
    kc_dir = ws / "Library" / "Keychains"
    kc_dir.mkdir(parents=True)
    (kc_dir / "login.keychain-db").write_text("keychain", encoding="utf-8")

    policy = FilesystemPolicy.for_workspace(ws)
    sensitive_cases = [
        ".env",
        ".env.production",
        "server.pem",
        ".ssh/id_rsa",
        "Google/Chrome/User Data/Default/Login Data",
        "Library/Keychains/login.keychain-db",
    ]
    for path in sensitive_cases:
        dec = policy.evaluate(path, action="read")
        assert not dec.allowed, f"Hassas yol engellenmeliydi: {path}"
        assert dec.reason == "sensitive_path"

    # list_files hassas dosyaları gizlemeli
    ctx = RunContext(run_id="c6_sens", goal="sensitive", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension(policy=policy).tools(ctx):
        reg.add(spec)
    res = reg.call("list_files", {})
    assert res.ok
    assert "ok.txt" in res.output
    assert ".env" not in res.output
    assert "id_rsa" not in res.output
    assert "Login Data" not in res.output


def test_path_policy_decision_telemetry_emitted_without_leaking_content(tmp_path: Path):
    ws = tmp_path / "workspace"
    desk = tmp_path / "Desktop"
    ws.mkdir()
    desk.mkdir()

    secret_payload = "TOP_SECRET_PAYLOAD_999"
    (ws / "readme.txt").write_text("okunabilir icerik", encoding="utf-8")
    (ws / ".env").write_text(f"TOKEN={secret_payload}", encoding="utf-8")
    (desk / "invoice.txt").write_text("fatura-1", encoding="utf-8")

    emitted: list[dict] = []
    tracer = TracerHook(
        out_dir=tmp_path / "traces",
        run_id="c6_trace",
        on_emit=emitted.append,
    )
    policy = FilesystemPolicy(
        workspace=ws,
        mounts=[MountSpec.create("desktop", desk, mode="ro")],
    )
    ctx = RunContext(run_id="c6_trace", goal="politika telemetri", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension(policy=policy).tools(ctx):
        reg.add(spec)

    llm = _SeqLLM(
        [
            LLMResponse("", [ToolCall("read_file", {"path": "readme.txt"})], 20, 10, 0.01),
            LLMResponse("", [ToolCall("read_file", {"path": ".env"})], 20, 10, 0.01),
            LLMResponse(
                "",
                [ToolCall("write_file", {"path": "@desktop/invoice.txt", "content": "hack"})],
                20,
                10,
                0.01,
            ),
            LLMResponse("Politika kararları tamamlandı.", [], 25, 10, 0.01),
        ]
    )
    loop = AgentLoop(
        llm=llm,
        registry=reg,
        session=SessionTree(tmp_path / "session.jsonl"),
        ui=HeadlessBridge(),
        hooks=[tracer],
    )
    res = loop.run(ctx, max_steps=6)
    assert res.stopped_by == "done"

    # Hem on_emit hem JSONL içinde path_policy_decision kayıtları birebir olmalı
    raw_trace = tracer.path.read_text(encoding="utf-8")
    trace_recs = [json.loads(ln) for ln in raw_trace.splitlines() if ln.strip()]
    policy_recs = [r for r in trace_recs if r.get("event") == "path_policy_decision"]
    assert len(policy_recs) == 3

    assert policy_recs[0]["decision"] == "allow"
    assert policy_recs[0]["tool"] == "read_file"
    assert policy_recs[0]["mount"] == "workspace"
    assert policy_recs[0]["reason"] == "ok"
    assert len(policy_recs[0]["path_hash"]) == 12

    assert policy_recs[1]["decision"] == "deny"
    assert policy_recs[1]["reason"] == "sensitive_path"

    assert policy_recs[2]["decision"] == "deny"
    assert policy_recs[2]["mount"] == "desktop"
    assert policy_recs[2]["reason"] == "read_only_mount"

    # Telemetri kayıtlarında ham dosya içeriği, gizli anahtar veya ham yol sızıntısı olmamalı
    assert secret_payload not in raw_trace
    assert "okunabilir icerik" not in raw_trace
    assert "invoice.txt" not in raw_trace
    assert ".env" not in raw_trace

    # on_emit ile JSONL birebir aynı seq'leri taşımalı
    assert [r["seq"] for r in emitted if r["event"] == "path_policy_decision"] == [
        r["seq"] for r in policy_recs
    ]
