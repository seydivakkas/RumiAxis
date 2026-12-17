from __future__ import annotations

__all__ = ["create_app", "main"]


def __getattr__(name: str):
    if name in ("create_app", "main"):
        from rumiaxis.frontends import server

        return getattr(server, name)
    raise AttributeError(f"module 'rumiaxis.web' has no attribute {name!r}")
