from __future__ import annotations

from typing import Callable, Literal

from rumiaxis.core.interfaces import RiskLevel, SessionNode, ToolCall

try:
    from rich.console import Console
    from rich.panel import Panel
    _HAS_RICH = True
except ImportError:  # pragma: no cover - minimal ortam fallback'ı
    Console = None
    Panel = None
    _HAS_RICH = False


class RichTuiBridge:
    """Goose + Pi esinli etkileşimli terminal (TUI) arayüz köprüsü.

    Rich kuruluysa renkli paneller kullanır; kurulu değilse temiz düz metne düşer.
    """

    def __init__(
        self,
        auto_approve: set[RiskLevel] | None = None,
        input_fn: Callable[[str], str] = input,
        print_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.auto_approve: set[RiskLevel] = auto_approve or {"read_only", "workspace_write"}
        self.input_fn = input_fn
        self.print_fn = print_fn
        self.console = Console() if (_HAS_RICH and print_fn is None) else None

    def _emit(self, title: str, body: str, style: str = "cyan") -> None:
        if self.console is not None and Panel is not None:
            self.console.print(Panel(body, title=title, border_style=style))
        else:
            out = f"[{title}] {body}"
            if self.print_fn is not None:
                self.print_fn(out)
            else:
                print(out)

    def on_event(self, node: SessionNode) -> None:
        if node.kind == "user":
            self._emit("Kullanıcı", str(node.payload.get("content", "")), style="blue")
        elif node.kind == "assistant":
            calls = node.payload.get("tool_calls") or []
            content = str(node.payload.get("content", "")).strip()
            if calls:
                names = ", ".join(c["function"]["name"] for c in calls)
                body = f"{content}\nAraç çağrıları: {names}".strip()
                self._emit("Ajan", body, style="magenta")
            else:
                self._emit("Nihai Yanıt", content, style="green")
        elif node.kind == "tool":
            ok = node.meta.get("ok", True)
            name = node.meta.get("tool_name", "tool")
            body = str(node.payload.get("content", ""))[:500]
            self._emit(f"Araç: {name}", body, style="green" if ok else "red")
        elif node.kind == "branch_summary":
            self._emit("Dal Özeti", str(node.payload.get("content", "")), style="yellow")

    def confirm_action(self, call: ToolCall, risk: RiskLevel) -> bool:
        if risk in self.auto_approve:
            return True
        self._emit(
            "Onay Gerekiyor",
            f"Araç: {call.name} (risk: {risk})\nArgümanlar: {call.arguments}",
            style="yellow",
        )
        ans = self.input_fn("İzin verilsin mi? [e/H]: ").strip().lower()
        return ans in ("e", "evet", "y", "yes")

    def escalate(self, summary: str) -> tuple[Literal["continue", "abort"], str]:
        self._emit("ESKALASYON", summary, style="red")
        ans = self.input_fn("Yönerge yaz (boş bırak = görevi durdur): ").strip()
        return ("continue", ans) if ans else ("abort", "")
