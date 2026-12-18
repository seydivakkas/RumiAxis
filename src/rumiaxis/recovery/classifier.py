from __future__ import annotations

from enum import Enum

from rumiaxis.core.interfaces import ToolResult


class ErrorType(str, Enum):
    TRANSIENT = "transient"          # zaman aşımı, bağlantı kesintisi
    SCHEMA = "schema"                # eksik/yanlış parametre
    UNKNOWN_TOOL = "unknown_tool"
    POLICY_DENIED = "policy_denied"  # izin/politika/sandbox reddi
    TOOL_LOGIC = "tool_logic"        # araç çalıştı ama mantıksal hata (dosya yok vb.)
    PLANNING = "planning"            # döngü / aynı çağrının tekrarı
    SILENT_WRONG = "silent_wrong"    # auditor reddetti


TRANSIENT_HINTS = (
    "timeout",
    "timed out",
    "connection",
    "temporarily",
    "unavailable",
    "429",
    "503",
)

POLICY_HINTS = (
    "permissionerror",
    "politika reddi",
    "erişim reddedildi",
    "izin duvarı",
    "varsayılan olarak kapalıdır",
    "salt okunur",
    "hassas dosya",
    "tehlikeli komut engellendi",
)


def classify_tool_result(res: ToolResult) -> ErrorType:
    et = (res.error_type or "").lower()
    if et in ("permission_denied", "policy_denied"):
        return ErrorType.POLICY_DENIED
    if et == "planning_loop":
        return ErrorType.PLANNING
    if et == "silent_wrong":
        return ErrorType.SILENT_WRONG
    if et == "schema_error":
        return ErrorType.SCHEMA
    if et == "unknown_tool":
        return ErrorType.UNKNOWN_TOOL

    msg = (res.error or "").lower()
    if any(hint in msg for hint in POLICY_HINTS):
        return ErrorType.POLICY_DENIED
    if any(hint in msg for hint in TRANSIENT_HINTS):
        return ErrorType.TRANSIENT
    return ErrorType.TOOL_LOGIC
