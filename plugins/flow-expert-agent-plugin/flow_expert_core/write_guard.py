"""Generic write-protection primitives (no process- or platform-specific logic)."""
from __future__ import annotations
import hashlib
from typing import Any, Iterable


def _token_sha(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:16]


class ProtectedTargetError(RuntimeError):
    def __init__(self, message: str, *, stage: str = "write_guard", reason: str = "PROTECTED_ORIGINAL_WRITE_FORBIDDEN",
                 hint: str = "", detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.stage, self.reason, self.hint, self.detail = stage, reason, hint, detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "stage": self.stage, "reason": self.reason, "error_code": self.reason,
                "message": str(self), "hint": self.hint, "detail": self.detail, "write_calls": 0}


class ProtectedWriteGuard:
    """Refuses writes to protected production/template originals before dispatch."""

    def __init__(self, protected_tokens: Iterable[str] = (), adapter: Any = None):
        self.protected_tokens = {str(t) for t in protected_tokens if t}
        self.adapter = adapter
        self.refused: list[dict[str, Any]] = []
        self.allowed: list[dict[str, Any]] = []
        self.dispatched = 0

    def assert_writable(self, token: str, op: str = "write") -> None:
        if str(token) in self.protected_tokens:
            rec = {"op": op, "token_prefix": str(token)[:4] + "…", "token_sha256": _token_sha(str(token)),
                   "reason": "PROTECTED_ORIGINAL_WRITE_FORBIDDEN", "stage": "write_guard"}
            self.refused.append(rec)
            raise ProtectedTargetError(
                f"写入被拒：目标 {rec['token_prefix']} 为受保护原件（生产/模板），禁止写操作 {op}",
                hint="模板/生产原件只读；只能写入 DeliverableSet 中的新副本 token",
                detail=rec,
            )

    def call(self, token: str, op: str, *args: Any, **kwargs: Any) -> Any:
        self.assert_writable(token, op)
        self.dispatched += 1
        self.allowed.append({"op": op, "token_prefix": str(token)[:4] + "…"})
        if self.adapter is None:
            raise RuntimeError("ProtectedWriteGuard has no adapter")
        fn = getattr(self.adapter, op)
        return fn(*args, **kwargs)
