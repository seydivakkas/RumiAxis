from __future__ import annotations

import json
import re

from rumiaxis.core.interfaces import ToolCall

_ACTION_RE = re.compile(
    r'Action\s*:\s*([A-Za-z0-9_\-]+)\s*\n\s*Action Input\s*:\s*(\{.*?\}|\[.*?\]|".*?"|[^\n]+)',
    re.DOTALL | re.IGNORECASE,
)


def parse_react_tool_calls(text: str) -> list[ToolCall]:
    """Native tool_calls üretmeyen küçük modeller için ReAct metin ayrıştırıcısı.

    Desteklenen biçim:
        Action: calculator
        Action Input: {"expression": "6*7"}
    """
    calls: list[ToolCall] = []
    for match in _ACTION_RE.finditer(text or ""):
        name = match.group(1).strip()
        raw_input = match.group(2).strip()
        if raw_input.startswith("```"):
            raw_input = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_input, flags=re.DOTALL).strip()
        try:
            parsed = json.loads(raw_input)
            args = parsed if isinstance(parsed, dict) else {"input": parsed}
        except json.JSONDecodeError:
            args = {"input": raw_input}
        calls.append(ToolCall(name=name, arguments=args))
    return calls
