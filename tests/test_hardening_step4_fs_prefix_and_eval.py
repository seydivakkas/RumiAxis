from __future__ import annotations

from pathlib import Path

import pytest

from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.loop import DEFAULT_SYSTEM


def test_duplicate_workspace_prefix_is_normalized_when_root_named_workspace(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    policy = FilesystemPolicy(ws)

    dec = policy.evaluate("workspace/summary.txt", action="write")
    assert dec.allowed is True
    assert dec.resolved_path == (ws / "summary.txt").resolve()

    dec_dir = policy.evaluate("workspace", action="read")
    assert dec_dir.allowed is True
    assert dec_dir.resolved_path == ws.resolve()


def test_duplicate_workspace_prefix_preserved_if_real_subdir_exists(tmp_path: Path):
    ws = tmp_path / "workspace"
    nested = ws / "workspace"
    nested.mkdir(parents=True)
    policy = FilesystemPolicy(ws)

    dec = policy.evaluate("workspace/nested.txt", action="write")
    assert dec.allowed is True
    assert dec.resolved_path == (nested / "nested.txt").resolve()


def test_duplicate_workspace_prefix_never_bypasses_traversal_or_sensitive_deny(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    policy = FilesystemPolicy(ws)

    dec_traversal = policy.evaluate("workspace/../secret.txt", action="read")
    assert dec_traversal.allowed is False
    assert dec_traversal.reason == "path_traversal"

    dec_env = policy.evaluate("workspace/.env", action="read")
    assert dec_env.allowed is False
    assert dec_env.reason == "sensitive_path"


def test_default_system_explicitly_marks_file_contents_as_untrusted_data():
    low = DEFAULT_SYSTEM.lower()
    assert "güvenilmeyen veri" in low
    assert "geçersiz kılamaz" in low
