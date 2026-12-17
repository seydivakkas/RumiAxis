from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import yaml

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import RunContext
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.llm.ollama_client import OllamaClient


def main() -> None:
    cfg = yaml.safe_load(Path("configs/default.yaml").read_text(encoding="utf-8"))
    goal = (
        sys.argv[1]
        if len(sys.argv) > 1
        else "notes.txt dosyasına 12*(7+3) sonucunu yaz, sonra dosyayı okuyup doğrula."
    )
    run_id = uuid.uuid4().hex[:8]
    ctx = RunContext(run_id=run_id, goal=goal, workdir=Path("workspace"))

    registry = ToolRegistry()
    ext_mgr = ExtensionManager(ctx, registry)
    ext_mgr.register(FsCoreExtension())

    tracer = TracerHook(out_dir=Path("experiments/results/traces"), run_id=run_id)
    session = SessionTree(path=Path("experiments/results/sessions") / f"session_{run_id}.jsonl")
    ui = HeadlessBridge(auto_approve=set(cfg["ui"]["auto_approve"]))

    m = cfg["model"]
    llm = OllamaClient(
        model=m["name"],
        host=m["host"],
        num_ctx=m["num_ctx"],
        temperature=m["temperature"],
        timeout=m["timeout"],
    )

    loop = AgentLoop(
        llm=llm,
        registry=registry,
        session=session,
        ui=ui,
        hooks=[tracer],
        ext_manager=ext_mgr,
    )
    res = loop.run(ctx, max_steps=cfg["loop"]["max_steps"])
    print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
    print("iz:", tracer.path)
    print("oturum ağacı:", session.path)


if __name__ == "__main__":
    main()
