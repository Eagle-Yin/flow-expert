"""Injectable new-copy write runtime for the Flow Expert formal product.

FB-0007 parallel task A: an additive runtime factory that adapts an
already-constructed Feishu adapter (``feishu_online.FeishuOnlineAdapter`` or a
memory stub with the same two write methods) into the two callbacks expected
by :mod:`flow_expert_core.new_copy_plan` and
:mod:`flow_expert_core.source_authoring`::

    create_folder(name, parent_token) -> mapping with a non-empty "token"
    copy_file(src_token, kind, name, folder_token) -> mapping with "token"

Design boundaries
-----------------
* No network requests, no adapter/client construction, no filesystem I/O and
  no ``print`` happen here.  The caller owns adapter construction and
  credentials; tests inject memory-only adapter stubs.
* Only the real adapter method surface is wrapped: ``adapter.create_folder``
  and ``adapter.copy_file`` are called positionally with the exact signatures
  above and exactly once per operation.  There is no automatic retry for these
  side-effecting calls, and adapter exceptions are never re-raised raw.
* Fail closed on arguments and permissions: ``parent_token`` / ``folder_token``
  are mandatory (no implicit root fallback), source/kind/name must be non-empty
  strings, read-only adapters (including the real
  ``feishu_online.ReadOnlyAdapter`` wrapper), adapters that declare writes
  disabled and adapters missing either write method are rejected before any
  call.
* Returned tokens are extracted and verified: they must be non-empty strings;
  a new folder token must differ from the parent (and from configured source
  tokens); a copied file token must differ from its source, from the target
  folder token and from configured source tokens.  Adapter responses that
  report failure or a root fallback are rejected, never treated as success.
* These checks are defense in depth only: ``new_copy_plan.plan_new_copy`` keeps
  its own new/old token proofs unchanged and still validates the full response
  mappings returned by these callbacks.
* Every failure raises :class:`NewCopyRuntimeError` with machine-readable
  ``code`` / ``stage`` / ``reason`` / ``hint`` / ``operation`` fields.  Error
  messages, hints and details are scrubbed of request tokens, configured source
  tokens, injected extra secrets, Feishu-like credential attributes and any
  token embedded in URLs or ``key=value`` / ``Bearer`` patterns before they
  are stored.  The adapter exception is mapped outside the ``except`` block so
  ``__context__`` never carries the raw exception.
* Idempotency is keyed exactly by ``(operation, source, name, parent)``:

      create_folder: ("create_folder", "", folder_name, parent_token)
      copy_file:     ("copy_file", src_token, copy_name, folder_token)

  Completed results are memoized in a caller-owned mapping (or an internal
  one) and returned as independent copies.  Failed or invalid responses are
  never memoized.  A per-key lock serializes duplicate concurrent calls in the
  same runtime so a successful write is not repeated.
* Injectable into ``SourceAuthoringPlanner`` through ``authoring_dependencies``
  / ``planner`` / ``dependencies`` / ``callbacks``; generic and not bound to a
  specific flow name, template token or data root.
"""
from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from typing import Any

from . import feishu_online as _feishu_online
from . import new_copy_plan as _new_copy_plan
from . import source_authoring as _source_authoring

SOURCE_NEW_COPY_RUNTIME_SCHEMA = "flow.expert.source-new-copy-runtime/1.0"

_MISSING = object()

# Attributes inspected (read-only, guarded getattr) when collecting credential
# values to scrub from failure details.
_SECRET_ATTR_NAMES: tuple[str, ...] = (
    "app_secret", "app_id", "secret", "client_secret", "api_key", "password",
    "passwd", "access_token", "tenant_access_token", "user_access_token",
    "refresh_token", "_tenant_token", "private_key", "appSecret",
    "clientSecret", "accessToken", "tenantToken", "apiKey", "privateKey",
)
_CONTAINER_ATTR_NAMES: tuple[str, ...] = (
    "config", "_config", "client", "_client", "adapter", "_adapter", "inner",
    "_inner", "transport", "_transport", "session", "_session", "auth",
    "_auth", "credentials", "_credentials", "settings", "_settings",
)
_SECRET_NAME_FRAGMENTS: tuple[str, ...] = (
    "secret", "token", "password", "passwd", "api_key", "apikey", "api-key",
    "credential", "private_key", "privatekey", "authorization", "app_id",
    "appid",
)
_NON_SECRET_NAME_SUFFIXES: tuple[str, ...] = (
    "_type", "_count", "_len", "_length", "_masked", "_sha256", "_hash",
    "_expires", "_ttl",
)
_READONLY_MODES = frozenset({
    "read", "read_only", "readonly", "read-only", "ro", "read_only_mode",
})
_DENIED_VALUES = frozenset({
    "denied", "none", "disabled", "false", "read", "read_only", "readonly",
})
_WRITE_CAPABILITY_KEYS: tuple[str, ...] = (
    "write", "writes", "write_enabled", "write_access", "can_write",
    "create_folder", "copy_file", "files:write", "drive:write",
)
_READONLY_FLAG_NAMES: tuple[str, ...] = (
    "read_only", "readonly", "is_readonly", "isReadOnly", "_read_only",
    "_readonly",
)
_WRITE_DISABLED_FLAG_NAMES: tuple[str, ...] = (
    "can_write", "writable", "write_enabled", "writes_enabled",
    "can_write_files", "can_create_folder", "can_copy_file",
)
_PERMISSION_REASONS = frozenset({
    "permission_denied", "forbidden", "no_permission", "access_denied",
    "unauthorized", "write_forbidden", "lacks_permission",
})
_PERMISSION_API_CODES = frozenset({1770032, 1061004, 91403})
_SUCCESS_CODES = (None, 0, "0", 200, "200", "ok", "OK", "success")

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)(\b[A-Za-z0-9_\-]*(?:token|secret|password|passwd|api[_-]?key|"
    r"credential|private[_-]?key|authorization)[A-Za-z0-9_\-]*\s*[:=]\s*"
    r"[\"']?)([^\s&\"'<>,;}\]]+)"
)


# ---------------------------------------------------------------------------
# Structured error
# ---------------------------------------------------------------------------


class NewCopyRuntimeError(Exception):
    """Structured, redacted, non-retryable new-copy runtime failure."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        stage: str = "runtime",
        reason: str = "",
        hint: str = "",
        operation: str = "",
        target: str = "",
        detail: str = "",
        http_status: int | None = None,
        api_code: int | None = None,
    ) -> None:
        super().__init__(str(message))
        self.code = str(code)
        self.message = str(message)
        self.stage = str(stage)
        self.reason = str(reason)
        self.hint = str(hint)
        self.operation = str(operation)
        self.target = str(target)
        self.detail = str(detail)
        self.http_status = http_status
        self.api_code = api_code
        # Side-effecting writes are never retried automatically.
        self.retryable = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": self.message,
            "stage": self.stage,
            "reason": self.reason,
            "hint": self.hint,
            "operation": self.operation,
            "retryable": False,
        }
        if self.target:
            out["target"] = self.target
        if self.detail:
            out["detail"] = self.detail
        if self.http_status is not None:
            out["http_status"] = self.http_status
        if self.api_code is not None:
            out["api_code"] = self.api_code
        return out

    def __repr__(self) -> str:
        return (
            f"NewCopyRuntimeError(code={self.code!r}, operation={self.operation!r}, "
            f"stage={self.stage!r}, reason={self.reason!r}, message={self.message!r})"
        )


# ---------------------------------------------------------------------------
# Redaction helpers (failure path only)
# ---------------------------------------------------------------------------


def _safe_attr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name)
    except Exception:  # noqa: BLE001 - defensive attribute probe
        return None


def _add_secret(secrets: set[str], value: Any, *, min_len: int = 1) -> None:
    if not isinstance(value, str):
        return
    if len(value) >= min_len and value:
        secrets.add(value)
    stripped = value.strip()
    if stripped and stripped != value and len(stripped) >= min_len:
        secrets.add(stripped)


def _add_url_secrets(secrets: set[str], value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    _add_secret(secrets, value, min_len=2)
    text = value.strip()
    for sep in ("?", "#"):
        if sep not in text:
            continue
        tail = text.split(sep, 1)[1]
        for part in tail.split("&"):
            if "=" in part:
                _, inner = part.split("=", 1)
                if len(inner.strip()) >= 4:
                    _add_secret(secrets, inner, min_len=2)
            elif len(part.strip()) >= 4:
                _add_secret(secrets, part, min_len=2)
    body = text.split("://", 1)[1] if "://" in text else text
    for sep in ("?", "#"):
        body = body.split(sep, 1)[0]
    if "/" in body:
        for segment in body.split("/")[1:]:
            if len(segment.strip()) >= 6:
                _add_secret(secrets, segment, min_len=2)


def _normalize_secrets(values: Any) -> tuple[str, ...]:
    out: list[str] = []
    if values is None:
        return ()
    if isinstance(values, (str, bytes)):
        values = (values,)
    try:
        iterator = iter(values)
    except TypeError:
        return ()
    for value in iterator:
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                continue
        if isinstance(value, str) and len(value.strip()) >= 2:
            out.append(value)
            if value.strip() != value:
                out.append(value.strip())
    return tuple(dict.fromkeys(out))


def _is_secret_attr_name(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    lower = name.lower()
    if lower.endswith(_NON_SECRET_NAME_SUFFIXES) or lower in ("max_tokens", "token_limit"):
        return False
    return any(fragment in lower for fragment in _SECRET_NAME_FRAGMENTS)


def _adapter_secrets(adapter: Any, *, max_depth: int = 4, max_nodes: int = 200) -> set[str]:
    """Collect credential-like values stored on an injected adapter/config."""
    secrets: set[str] = set()
    if adapter is None or isinstance(adapter, (str, bytes, int, float, bool, type)):
        return secrets
    seen: set[int] = set()
    queue: list[tuple[Any, int]] = [(adapter, 0)]
    visited = 0
    while queue and visited < max_nodes:
        obj, depth = queue.pop(0)
        visited += 1
        if obj is None or isinstance(obj, (str, bytes, int, float, bool)):
            continue
        oid = id(obj)
        if oid in seen:
            continue
        seen.add(oid)
        if isinstance(obj, Mapping):
            attrs: dict[str, Any] = {str(k): v for k, v in obj.items()}
        else:
            try:
                raw = vars(obj)
            except TypeError:
                raw = {}
            attrs = {}
            if isinstance(raw, Mapping):
                for key, value in raw.items():
                    if isinstance(key, str):
                        attrs[key] = value
            for name in _SECRET_ATTR_NAMES + _CONTAINER_ATTR_NAMES:
                if name in attrs:
                    continue
                value = _safe_attr(obj, name)
                if value is not None:
                    attrs[name] = value
        for name, value in attrs.items():
            if isinstance(value, str) and _is_secret_attr_name(name):
                _add_secret(secrets, value, min_len=2)
        if depth < max_depth:
            for name in _CONTAINER_ATTR_NAMES:
                value = attrs.get(name)
                if value is not None and not isinstance(
                        value, (str, bytes, int, float, bool)):
                    queue.append((value, depth + 1))
    return secrets


def _redact_text(value: Any, secrets: Iterable[str]) -> str:
    try:
        out = "" if value is None else str(value)
    except Exception:  # noqa: BLE001 - redaction must never fail open
        return "[unprintable]"
    collected = {s for s in secrets if isinstance(s, str) and s}
    for match in _URL_IN_TEXT_RE.finditer(out):
        _add_url_secrets(collected, match.group(0))
    for secret in sorted(collected, key=len, reverse=True):
        if secret and secret in out:
            out = out.replace(secret, "[redacted]")
    out = _BEARER_RE.sub("Bearer [redacted]", out)
    out = _SENSITIVE_KV_RE.sub(lambda m: m.group(1) + "[redacted]", out)
    return out


def _safe_text(value: Any, secrets: Iterable[str], *, limit: int | None = None) -> str:
    text = _redact_text(value, secrets)
    if limit is not None and len(text) > limit:
        text = text[:limit]
    return text


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _error(
    code: str,
    message: str,
    *,
    stage: str,
    reason: str,
    hint: str = "",
    operation: str = "",
    target: str = "",
    detail: str = "",
    http_status: Any = None,
    api_code: Any = None,
    secrets: Iterable[str] = (),
) -> NewCopyRuntimeError:
    return NewCopyRuntimeError(
        code,
        _safe_text(message, secrets, limit=300) or "新副本运行时错误",
        stage=stage,
        reason=reason,
        hint=_safe_text(hint, secrets, limit=240),
        operation=operation,
        target=target,
        detail=_safe_text(detail, secrets, limit=240) if detail else "",
        http_status=_int_or_none(http_status),
        api_code=_int_or_none(api_code),
    )


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _clone_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return copy.deepcopy(dict(value))
    except Exception:  # noqa: BLE001 - exotic values must not break a receipt
        out: dict[str, Any] = {}
        for key, item in value.items():
            try:
                out[str(key)] = copy.deepcopy(item)
            except Exception:  # noqa: BLE001
                out[str(key)] = item
        return out


def _normalize_source_tokens(value: Any) -> frozenset[str]:
    out: set[str] = set()

    def _add(node: Any) -> None:
        if isinstance(node, str):
            token = node.strip()
            if token:
                out.add(token)
            return
        if isinstance(node, bytes):
            return
        if isinstance(node, Mapping):
            if "token" in node or "source_token" in node:
                _add(node.get("token"))
                _add(node.get("source_token"))
            else:
                for item in node.values():
                    _add(item)
            return
        if isinstance(node, Iterable):
            for item in node:
                _add(item)

    if value is not None:
        _add(value)
    return frozenset(out)


def _reported_failure(resp: Mapping[str, Any]) -> str:
    """Return a non-empty failure description when a response reports failure."""
    if resp.get("ok") is False:
        return str(resp.get("message") or resp.get("error") or "ok=false")
    if resp.get("success") is False:
        return str(resp.get("message") or resp.get("error") or "success=false")
    err = resp.get("error")
    if err not in (None, "", False, {}, []):
        if isinstance(err, Mapping):
            try:
                return json.dumps(dict(err), ensure_ascii=False, sort_keys=True, default=str)
            except Exception:  # noqa: BLE001
                return "error"
        return str(err)
    status = resp.get("status")
    if isinstance(status, str) and status.strip().lower() in ("error", "failed", "fail"):
        msg = resp.get("message") or resp.get("msg") or ""
        return f"status={status}" + (f" message={msg}" if msg else "")
    if "code" in resp and resp.get("code") not in _SUCCESS_CODES:
        msg = resp.get("msg") or resp.get("message") or ""
        return f"code={resp.get('code')}" + (f" msg={msg}" if msg else "")
    return ""


def _write_block_reason(adapter: Any) -> tuple[str, str] | None:
    """Return (code, reason) when the adapter is read-only / write-disabled."""
    try:
        if isinstance(adapter, _feishu_online.ReadOnlyAdapter):
            return ("NEW_COPY_ADAPTER_READONLY", "read_only_adapter")
    except Exception:  # noqa: BLE001
        pass
    for cls in type(adapter).__mro__:
        norm = str(getattr(cls, "__name__", "")).lower().replace("_", "").replace("-", "")
        if "readonly" in norm:
            return ("NEW_COPY_ADAPTER_READONLY", "read_only_adapter_class")
    for name in _READONLY_FLAG_NAMES:
        if _safe_attr(adapter, name) is True:
            return ("NEW_COPY_ADAPTER_READONLY", f"read_only_flag:{name}")
    for name in ("mode", "access_mode", "permission_mode", "permission", "access"):
        val = _safe_attr(adapter, name)
        if isinstance(val, str) and val.strip().lower() in _READONLY_MODES:
            return ("NEW_COPY_ADAPTER_READONLY", f"read_only_mode:{name}")
    for name in _WRITE_DISABLED_FLAG_NAMES:
        if _safe_attr(adapter, name) is False:
            return ("NEW_COPY_WRITE_PERMISSION_DENIED", f"write_permission_flag:{name}")
    for name in ("CAPABILITIES", "capabilities", "permissions", "_permissions", "permission_map"):
        mapping = _safe_attr(adapter, name)
        if not isinstance(mapping, Mapping):
            continue
        for key in _WRITE_CAPABILITY_KEYS:
            if key not in mapping:
                continue
            val = mapping[key]
            if val is False or (
                    isinstance(val, str) and val.strip().lower() in _DENIED_VALUES):
                return (
                    "NEW_COPY_WRITE_PERMISSION_DENIED",
                    f"write_capability_disabled:{name}.{key}",
                )
    scopes = _safe_attr(adapter, "scopes")
    if isinstance(scopes, (list, tuple, set, frozenset)) and scopes:
        texts = [str(item).strip().lower() for item in scopes if str(item).strip()]
        has_read = any("read" in item for item in texts)
        has_write = any(
            ("write" in item or "create" in item or "copy" in item)
            for item in texts
        )
        if has_read and not has_write:
            return ("NEW_COPY_WRITE_PERMISSION_DENIED", "write_permission_scopes_read_only")
    return None


def _exception_text(exc: BaseException) -> str:
    try:
        return str(exc)
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------


class NewCopyRuntime:
    """Injectable factory of ``create_folder`` / ``copy_file`` callbacks.

    ``adapter`` is an already-constructed object exposing callable
    ``create_folder(name, parent_token)`` and
    ``copy_file(src_token, kind, name, folder_token)`` methods with the
    ``FeishuOnlineAdapter`` return shapes.  No adapter is constructed here.

    ``memo`` is an optional caller-owned mutable mapping used for completed
    write results keyed by ``(operation, source, name, parent)``; when omitted
    an internal mapping is used.  ``source_tokens`` may list template source
    tokens (or a ``new_copy_plan`` sources mapping) for extra conflict checks.
    ``extra_secrets`` are additional values scrubbed from failure details.
    """

    def __init__(
        self,
        adapter: Any = None,
        *,
        memo: MutableMapping[Any, Any] | None = None,
        source_tokens: Any = (),
        extra_secrets: Any = (),
    ) -> None:
        extra = _normalize_secrets(extra_secrets)
        src_tokens = _normalize_source_tokens(source_tokens)
        if memo is not None and not isinstance(memo, MutableMapping):
            raise _error(
                "NEW_COPY_MEMO_INVALID",
                "memo 必须是调用方持有的可变映射（如 dict）或 None",
                stage="argument", reason="memo_invalid", hint="传入 dict 或省略以使用内部 memo",
                operation="init", target="memo", secrets=set(extra) | set(src_tokens),
            )
        if adapter is None:
            raise _error(
                "NEW_COPY_ADAPTER_MISSING",
                "缺少飞书适配器：请由调用方注入已构造的适配器（本模块不联网、不构造客户端）",
                stage="adapter", reason="adapter_missing",
                hint="注入已构造的 FeishuOnlineAdapter（或同签名内存桩），需提供 create_folder 与 copy_file",
                operation="init", target="adapter", secrets=set(extra) | set(src_tokens),
            )
        if isinstance(adapter, type):
            raise _error(
                "NEW_COPY_ADAPTER_INVALID",
                "需要已构造的适配器实例，而不是类本身",
                stage="adapter", reason="adapter_is_class",
                hint="由调用方构造适配器后注入实例",
                operation="init", target="adapter", secrets=set(extra) | set(src_tokens),
            )
        adapter_secrets = _adapter_secrets(adapter)
        base_secrets = set(extra) | set(src_tokens) | set(adapter_secrets)
        block = _write_block_reason(adapter)
        if block is not None:
            code, reason = block
            message = (
                "注入的适配器声明了只读模式，拒绝执行新副本写入"
                if code == "NEW_COPY_ADAPTER_READONLY"
                else "注入的适配器未授予写入权限，拒绝执行新副本写入"
            )
            raise _error(
                code, message, stage="policy", reason=reason,
                hint="新副本写入需要可写适配器；只读核对请使用 plan_only 预览，不得执行写入回调",
                operation="init", target="adapter", secrets=base_secrets,
            )
        create_fn = _safe_attr(adapter, "create_folder")
        copy_fn = _safe_attr(adapter, "copy_file")
        missing: list[str] = []
        if not callable(create_fn):
            missing.append("create_folder")
        if not callable(copy_fn):
            missing.append("copy_file")
        if missing:
            raise _error(
                "NEW_COPY_ADAPTER_INVALID",
                "注入的适配器缺少可调用的写方法：" + ", ".join(missing),
                stage="adapter", reason="adapter_methods_missing",
                hint="适配器需提供与 FeishuOnlineAdapter 一致签名的 create_folder 与 copy_file",
                operation="init", target="adapter", secrets=base_secrets,
            )
        for fn in (create_fn, copy_fn):
            if getattr(fn, "__name__", None) == "_denied":
                raise _error(
                    "NEW_COPY_ADAPTER_READONLY",
                    "注入的适配器写方法为只读拒绝占位，拒绝执行新副本写入",
                    stage="policy", reason="read_only_adapter",
                    hint="注入可写适配器；只读模式不得执行写入回调",
                    operation="init", target="adapter", secrets=base_secrets,
                )

        self._adapter = adapter
        self._create_folder_fn = create_fn
        self._copy_file_fn = copy_fn
        self._extra_secrets = extra
        self._source_tokens = src_tokens
        self._adapter_secrets = adapter_secrets
        self._memo: MutableMapping[Any, Any] = memo if memo is not None else {}
        self._locks_guard = threading.Lock()
        self._key_locks: dict[tuple[str, str, str, str], threading.RLock] = {}

    # -- read-only properties -------------------------------------------------
    @property
    def adapter(self) -> Any:
        return self._adapter

    @property
    def memo(self) -> MutableMapping[Any, Any]:
        return self._memo

    @property
    def source_tokens(self) -> frozenset[str]:
        return self._source_tokens

    def clear_memo(self) -> None:
        self._memo.clear()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SOURCE_NEW_COPY_RUNTIME_SCHEMA,
            "adapter_type": type(self._adapter).__name__,
            "callbacks": ["create_folder", "copy_file"],
            "parent_required": True,
            "auto_retry": False,
            "memo_entries": len(self._memo),
            "source_token_count": len(self._source_tokens),
        }

    def __repr__(self) -> str:
        return (
            f"NewCopyRuntime(adapter={type(self._adapter).__name__}, "
            f"memo_entries={len(self._memo)}, auto_retry=False)"
        )

    # -- internals ------------------------------------------------------------
    def _base_secrets(self, *values: Any) -> set[str]:
        secrets = set(self._adapter_secrets) | set(self._extra_secrets) | set(self._source_tokens)
        for value in values:
            _add_secret(secrets, value, min_len=1)
        return secrets

    def _lock_for(self, key: tuple[str, str, str, str]) -> threading.RLock:
        with self._locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._key_locks[key] = lock
            return lock

    def _call_adapter(
        self,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        *,
        operation: str,
        target: str,
        secrets: set[str],
    ) -> Any:
        failure: NewCopyRuntimeError | None = None
        result: Any = None
        try:
            result = fn(*args)
        except Exception as exc:  # noqa: BLE001 - mapped to a typed redacted error
            failure = self._exception_error(
                exc, operation=operation, target=target, secrets=secrets)
        if failure is not None:
            # Raised outside the except block so __context__ stays empty and
            # the raw adapter exception (which may embed secrets) is not kept.
            raise failure
        return result

    def _exception_error(
        self,
        exc: BaseException,
        *,
        operation: str,
        target: str,
        secrets: set[str],
    ) -> NewCopyRuntimeError:
        adapter_stage = _safe_attr(exc, "stage")
        adapter_stage_s = adapter_stage if isinstance(adapter_stage, str) else ""
        adapter_reason = _safe_attr(exc, "reason")
        adapter_reason_s = adapter_reason if isinstance(adapter_reason, str) else ""
        adapter_hint = _safe_attr(exc, "hint")
        http_status = _safe_attr(exc, "http_status")
        api_code = _safe_attr(exc, "api_code")
        exc_text = _exception_text(exc)
        msg_l = exc_text.lower()
        reason_l = adapter_reason_s.strip().lower()
        detail = f"{type(exc).__name__}: {exc_text}"
        if isinstance(adapter_hint, str) and adapter_hint.strip():
            hint = adapter_hint
        else:
            hint = ""

        is_readonly = (
            (adapter_stage_s == "policy" and (
                "read_only" in reason_l or "readonly" in reason_l
                or "read-only" in msg_l or "read only" in msg_l))
            or reason_l in ("read_only_mode", "read_only", "readonly")
        )
        is_permission = (
            isinstance(exc, PermissionError)
            or reason_l in _PERMISSION_REASONS
            or _int_or_none(http_status) in (401, 403)
            or _int_or_none(api_code) in _PERMISSION_API_CODES
            or "permission denied" in msg_l
            or "forbidden" in msg_l
            or "access denied" in msg_l
        )
        is_timeout = (
            isinstance(exc, TimeoutError)
            or "timeout" in reason_l
            or "timed out" in msg_l
        )
        if is_readonly:
            return _error(
                "NEW_COPY_ADAPTER_READONLY",
                f"{operation} 被只读适配器拒绝；未执行写入且不自动重试",
                stage="policy", reason="read_only_adapter",
                hint=hint or "适配器为只读模式；写入须注入可写适配器",
                operation=operation, target=target, detail=detail,
                http_status=http_status, api_code=api_code, secrets=secrets,
            )
        if is_permission:
            return _error(
                "NEW_COPY_PERMISSION_DENIED",
                f"{operation} 缺少写入权限；未创建可用新副本结果且不自动重试",
                stage="policy", reason="permission_denied",
                hint=hint or "检查应用/文件夹写权限与目标父文件夹授权后再由调用方显式重试",
                operation=operation, target=target, detail=detail,
                http_status=http_status, api_code=api_code, secrets=secrets,
            )
        if is_timeout:
            return _error(
                "NEW_COPY_TIMEOUT",
                f"{operation} 调用适配器超时；结果未确认且不自动重试",
                stage="transport", reason="timeout",
                hint=hint or "写入结果未确认；先核对目标目录现状，再由调用方决定是否显式重试",
                operation=operation, target=target, detail=detail,
                http_status=http_status, api_code=api_code, secrets=secrets,
            )
        if adapter_stage_s == "argument" or reason_l.endswith(("_required", "_invalid")):
            return _error(
                "NEW_COPY_ARGUMENT_INVALID",
                f"{operation} 参数被适配器拒绝；未执行写入且不自动重试",
                stage="argument", reason=reason_l or "adapter_argument_invalid",
                hint=hint or "核对父文件夹 token、来源 token、类型与名称",
                operation=operation, target=target, detail=detail,
                http_status=http_status, api_code=api_code, secrets=secrets,
            )
        return _error(
            "NEW_COPY_CALL_FAILED",
            f"{operation} 调用适配器失败；未创建可用新副本结果且不自动重试",
            stage="adapter", reason=reason_l or "adapter_error",
            hint=hint or "检查适配器返回的错误；确认目标目录现状后再由调用方显式重试",
            operation=operation, target=target, detail=detail,
            http_status=http_status, api_code=api_code, secrets=secrets,
        )

    def _extract_token(
        self,
        result: Mapping[str, Any],
        *,
        operation: str,
        target: str,
        secrets: set[str],
    ) -> str:
        raw = result.get("token")
        if raw is None:
            raise _error(
                "NEW_COPY_TOKEN_MISSING",
                f"{operation} 适配器返回缺少 token；拒绝把无 token 响应当作成功",
                stage="response", reason="token_missing",
                hint="适配器必须返回含非空新 token 的映射，与 FeishuOnlineAdapter 返回结构一致",
                operation=operation, target=target, secrets=secrets,
            )
        if not isinstance(raw, str):
            raise _error(
                "NEW_COPY_TOKEN_INVALID",
                f"{operation} 适配器返回的 token 不是字符串；拒绝接受",
                stage="response", reason="token_not_string",
                hint="适配器返回的 token 必须是非空字符串",
                operation=operation, target=target,
                detail=f"got {type(raw).__name__}", secrets=secrets,
            )
        token = raw.strip()
        if not token:
            raise _error(
                "NEW_COPY_TOKEN_EMPTY",
                f"{operation} 适配器返回的 token 为空；拒绝把空 token 当作成功",
                stage="response", reason="token_empty",
                hint="适配器必须返回非空的新 token",
                operation=operation, target=target, secrets=secrets,
            )
        return token

    def _validate_response(
        self,
        raw: Any,
        *,
        operation: str,
        target: str,
        source_token: str | None,
        parent_token: str,
        secrets: set[str],
    ) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            raise _error(
                "NEW_COPY_RESPONSE_INVALID",
                f"{operation} 适配器返回格式无效：需要包含 token 的对象",
                stage="response", reason="response_not_mapping",
                hint="适配器应返回含 token 的映射（与 FeishuOnlineAdapter 返回结构一致）",
                operation=operation, target=target,
                detail=f"got {type(raw).__name__}", secrets=secrets,
            )
        result = _clone_mapping(raw)
        raw_token = result.get("token")
        if isinstance(raw_token, str) and raw_token:
            _add_secret(secrets, raw_token, min_len=1)
        reported = _reported_failure(result)
        if reported:
            raise _error(
                "NEW_COPY_CALLBACK_FAILED",
                f"{operation} 适配器报告失败；未创建可用新副本结果且不自动重试",
                stage="adapter", reason="adapter_reported_failure",
                hint="检查适配器返回的错误；确认后再由调用方显式重试",
                operation=operation, target=target, detail=reported, secrets=secrets,
            )
        if result.get("fallback") is True:
            raise _error(
                "NEW_COPY_FALLBACK_FORBIDDEN",
                f"{operation} 适配器报告回退到根目录；拒绝把未隔离目录作为新副本目标",
                stage="response", reason="fallback_forbidden",
                hint="禁止静默回退到根目录；必须返回隔离的新文件夹/新副本 token",
                operation=operation, target=target, secrets=secrets,
            )
        token = self._extract_token(result, operation=operation, target=target, secrets=secrets)
        _add_secret(secrets, token, min_len=1)
        if operation == "create_folder":
            if token == parent_token:
                raise _error(
                    "NEW_COPY_TOKEN_CONFLICTS_WITH_PARENT",
                    "create_folder 返回的新文件夹 token 与目标父文件夹 token 相同；拒绝把既有目录当作新副本",
                    stage="response", reason="token_conflicts_with_parent",
                    hint="适配器必须返回真正新建的文件夹 token；不得回退或复用父目录",
                    operation=operation, target=target, secrets=secrets,
                )
            if token in self._source_tokens:
                raise _error(
                    "NEW_COPY_TOKEN_CONFLICTS_WITH_SOURCE",
                    "create_folder 返回的新文件夹 token 与模板来源 token 相同；拒绝把源当作新副本",
                    stage="response", reason="token_conflicts_with_source",
                    hint="新副本必须使用与模板来源不同的全新 token",
                    operation=operation, target=target, secrets=secrets,
                )
        else:
            if token == source_token:
                raise _error(
                    "NEW_COPY_TOKEN_SAME_AS_SOURCE",
                    "copy_file 返回的新副本 token 与模板来源 token 相同；拒绝把源当作副本",
                    stage="response", reason="token_same_as_source",
                    hint="适配器必须返回复制后的新文件 token；不得返回源 token",
                    operation=operation, target=target, secrets=secrets,
                )
            if token == parent_token:
                raise _error(
                    "NEW_COPY_TOKEN_CONFLICTS_WITH_PARENT",
                    "copy_file 返回的新副本 token 与目标文件夹 token 相同；拒绝把目录当作副本",
                    stage="response", reason="token_conflicts_with_parent",
                    hint="适配器必须返回新文件 token，而不是目标文件夹 token",
                    operation=operation, target=target, secrets=secrets,
                )
            if token in self._source_tokens:
                raise _error(
                    "NEW_COPY_TOKEN_CONFLICTS_WITH_SOURCE",
                    "copy_file 返回的新副本 token 与模板来源 token 冲突；新副本必须使用全新 token",
                    stage="response", reason="token_conflicts_with_source",
                    hint="各新副本 token 必须与所有模板来源 token 不同",
                    operation=operation, target=target, secrets=secrets,
                )
        result["token"] = token
        return result

    def _cached(self, key: tuple[str, str, str, str], *, operation: str, secrets: set[str]) -> Any:
        cached = self._memo.get(key, _MISSING)
        if cached is _MISSING:
            return _MISSING
        if not isinstance(cached, Mapping):
            raise _error(
                "NEW_COPY_MEMO_INVALID",
                "memo 中对应键的已缓存结果不是映射；拒绝返回不可信缓存",
                stage="policy", reason="memo_entry_invalid",
                hint="检查调用方持有的 memo 是否被外部修改",
                operation=operation, target="memo", secrets=secrets,
            )
        return _clone_mapping(cached)

    # -- callback: create_folder(name, parent_token) --------------------------
    def create_folder(self, name: str, parent_token: str) -> dict[str, Any]:
        """Create the isolated destination folder under an explicit parent.

        Mirrors the ``new_copy_plan`` callback contract and the real
        ``FeishuOnlineAdapter.create_folder(name, parent_token)`` method.
        """
        operation = "create_folder"
        target = "folder"
        secrets = self._base_secrets()
        folder_name = _require_text(
            name, field="name", target="name", operation=operation,
            missing_code="NEW_COPY_NAME_REQUIRED", invalid_code="NEW_COPY_NAME_INVALID",
            secrets=secrets,
        )
        parent = _require_text(
            parent_token, field="parent_token", target="parent_token", operation=operation,
            missing_code="NEW_COPY_PARENT_REQUIRED", invalid_code="NEW_COPY_PARENT_INVALID",
            secrets=secrets, hint="必须显式提供父文件夹 token，禁止静默回退到根目录",
        )
        _add_secret(secrets, parent, min_len=1)
        if parent in self._source_tokens:
            raise _error(
                "NEW_COPY_PARENT_CONFLICTS_WITH_SOURCE",
                "父文件夹 token 与模板来源 token 相同；禁止在只读来源上创建新副本",
                stage="argument", reason="parent_conflicts_with_source",
                hint="显式提供独立的可写父文件夹 token，不得指向模板来源",
                operation=operation, target="parent_token", secrets=secrets,
            )
        key = ("create_folder", "", folder_name, parent)
        with self._lock_for(key):
            cached = self._cached(key, operation=operation, secrets=secrets)
            if cached is not _MISSING:
                return cached
            raw = self._call_adapter(
                self._create_folder_fn, (folder_name, parent),
                operation=operation, target=target, secrets=secrets,
            )
            out = self._validate_response(
                raw, operation=operation, target=target,
                source_token=None, parent_token=parent, secrets=secrets,
            )
            snapshot = _clone_mapping(out)
            self._memo[key] = snapshot
            return _clone_mapping(snapshot)

    # -- callback: copy_file(src_token, kind, name, folder_token) -------------
    def copy_file(self, src_token: str, kind: str, name: str,
                  folder_token: str) -> dict[str, Any]:
        """Copy one read-only template source into the isolated new folder.

        Mirrors the ``new_copy_plan`` callback contract and the real
        ``FeishuOnlineAdapter.copy_file(src_token, kind, name, folder_token)``.
        """
        operation = "copy_file"
        target = "copy"
        secrets = self._base_secrets()
        src = _require_text(
            src_token, field="src_token", target="source_token", operation=operation,
            missing_code="NEW_COPY_SOURCE_REQUIRED", invalid_code="NEW_COPY_SOURCE_INVALID",
            secrets=secrets,
        )
        file_kind = _require_text(
            kind, field="kind", target="kind", operation=operation,
            missing_code="NEW_COPY_KIND_REQUIRED", invalid_code="NEW_COPY_KIND_INVALID",
            secrets=secrets,
        )
        copy_name = _require_text(
            name, field="name", target="name", operation=operation,
            missing_code="NEW_COPY_NAME_REQUIRED", invalid_code="NEW_COPY_NAME_INVALID",
            secrets=secrets,
        )
        folder = _require_text(
            folder_token, field="folder_token", target="folder_token", operation=operation,
            missing_code="NEW_COPY_PARENT_REQUIRED", invalid_code="NEW_COPY_PARENT_INVALID",
            secrets=secrets, hint="必须显式提供目标文件夹 token，禁止静默回退到根目录",
        )
        _add_secret(secrets, src, min_len=1)
        _add_secret(secrets, folder, min_len=1)
        if folder == src:
            raise _error(
                "NEW_COPY_PARENT_CONFLICTS_WITH_SOURCE",
                "目标文件夹 token 与来源 token 相同；拒绝对来源自身执行复制",
                stage="argument", reason="parent_conflicts_with_source",
                hint="显式提供独立新文件夹的 token 作为目标",
                operation=operation, target="folder_token", secrets=secrets,
            )
        # Include the copy kind in the idempotency key: the same source token
        # can be copied with different representations (for example a native
        # file type versus an exported document), and those must not alias.
        key = ("copy_file", src, file_kind, copy_name, folder)
        with self._lock_for(key):
            cached = self._cached(key, operation=operation, secrets=secrets)
            if cached is not _MISSING:
                return cached
            raw = self._call_adapter(
                self._copy_file_fn, (src, file_kind, copy_name, folder),
                operation=operation, target=target, secrets=secrets,
            )
            out = self._validate_response(
                raw, operation=operation, target=target,
                source_token=src, parent_token=folder, secrets=secrets,
            )
            snapshot = _clone_mapping(out)
            self._memo[key] = snapshot
            return _clone_mapping(snapshot)

    # -- integration helpers --------------------------------------------------
    def callbacks(self) -> dict[str, Callable[..., dict[str, Any]]]:
        """Return ``{"create_folder": ..., "copy_file": ...}`` bound callbacks."""
        return {"create_folder": self.create_folder, "copy_file": self.copy_file}

    def plan_new_copy(
        self,
        sources: Any,
        *,
        parent_token: str,
        folder_name: str = "",
        run_name: str = "",
        target_names: Mapping[str, Any] | None = None,
        request_id: str = "",
        memo: MutableMapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run ``new_copy_plan.plan_new_copy`` through this runtime's callbacks.

        ``memo`` here is the plan-level memo owned by ``new_copy_plan``; it is
        separate from this runtime's write-result memo.  ``plan_new_copy``'s own
        new/old token proofs stay fully in force.
        """
        return _new_copy_plan.plan_new_copy(
            sources,
            create_folder=self.create_folder,
            copy_file=self.copy_file,
            parent_token=parent_token,
            folder_name=folder_name,
            run_name=run_name,
            target_names=target_names,
            request_id=request_id,
            memo=memo,
        )

    def authoring_dependencies(
        self,
        *,
        parent_token: str,
        folder_name: str = "",
        run_name: str = "",
        target_names: Mapping[str, Any] | None = None,
        request_id: str = "",
        memo: MutableMapping[str, Any] | None = None,
        **planner_overrides: Any,
    ) -> dict[str, Any]:
        """Return keyword arguments ready for ``SourceAuthoringPlanner``."""
        deps: dict[str, Any] = {
            "create_folder": self.create_folder,
            "copy_file": self.copy_file,
            "parent_token": parent_token,
            "folder_name": folder_name,
            "run_name": run_name,
            "target_names": target_names,
            "request_id": request_id,
        }
        if memo is not None:
            deps["memo"] = memo
        deps.update(planner_overrides)
        return deps

    # Alias usable by callers that expect a generic dependency container.
    dependencies = authoring_dependencies

    def planner(
        self,
        *,
        parent_token: str,
        folder_name: str = "",
        run_name: str = "",
        target_names: Mapping[str, Any] | None = None,
        request_id: str = "",
        memo: MutableMapping[str, Any] | None = None,
        **planner_overrides: Any,
    ) -> _source_authoring.SourceAuthoringPlanner:
        """Build a ``SourceAuthoringPlanner`` with this runtime injected."""
        return _source_authoring.SourceAuthoringPlanner(**self.authoring_dependencies(
            parent_token=parent_token,
            folder_name=folder_name,
            run_name=run_name,
            target_names=target_names,
            request_id=request_id,
            memo=memo,
            **planner_overrides,
        ))

    def plan(
        self,
        sources: Any,
        *,
        parent_token: str,
        plan_only: bool = False,
        **planner_overrides: Any,
    ) -> dict[str, Any]:
        """Run source authoring through an injected planner.

        ``plan_only=True`` stops before any copy callback, so this runtime's
        adapter write methods are never called in preview mode.
        """
        return self.planner(parent_token=parent_token, **planner_overrides).plan(
            sources, plan_only=plan_only)


def _require_text(
    value: Any,
    *,
    field: str,
    target: str,
    operation: str,
    missing_code: str,
    invalid_code: str,
    secrets: Iterable[str],
    hint: str = "",
) -> str:
    if value is None:
        raise _error(
            missing_code, f"{field} 必填且不能为空；拒绝执行写入",
            stage="argument", reason=missing_code.lower().removeprefix("new_copy_"),
            hint=hint or f"显式提供非空字符串 {field}",
            operation=operation, target=target, secrets=secrets,
        )
    if not isinstance(value, str):
        raise _error(
            invalid_code, f"{field} 必须是字符串；拒绝执行写入",
            stage="argument", reason=invalid_code.lower().removeprefix("new_copy_"),
            hint=hint or f"显式提供非空字符串 {field}",
            operation=operation, target=target,
            detail=f"got {type(value).__name__}", secrets=secrets,
        )
    text = value.strip()
    if not text:
        raise _error(
            missing_code, f"{field} 不能为空或纯空白；拒绝执行写入",
            stage="argument", reason=missing_code.lower().removeprefix("new_copy_"),
            hint=hint or f"显式提供非空字符串 {field}",
            operation=operation, target=target, secrets=secrets,
        )
    return text


# ---------------------------------------------------------------------------
# Module-level factories
# ---------------------------------------------------------------------------


def build_new_copy_runtime(
    adapter: Any = None,
    *,
    memo: MutableMapping[Any, Any] | None = None,
    source_tokens: Any = (),
    extra_secrets: Any = (),
) -> NewCopyRuntime:
    """Build an injectable :class:`NewCopyRuntime` around an existing adapter."""
    return NewCopyRuntime(
        adapter, memo=memo, source_tokens=source_tokens, extra_secrets=extra_secrets)


def new_copy_callbacks(
    adapter: Any = None,
    *,
    memo: MutableMapping[Any, Any] | None = None,
    source_tokens: Any = (),
    extra_secrets: Any = (),
) -> dict[str, Callable[..., dict[str, Any]]]:
    """Build a runtime and return its ``create_folder`` / ``copy_file`` callbacks."""
    return build_new_copy_runtime(
        adapter, memo=memo, source_tokens=source_tokens, extra_secrets=extra_secrets,
    ).callbacks()


__all__ = [
    "SOURCE_NEW_COPY_RUNTIME_SCHEMA",
    "NewCopyRuntimeError",
    "NewCopyRuntime",
    "build_new_copy_runtime",
    "new_copy_callbacks",
]
