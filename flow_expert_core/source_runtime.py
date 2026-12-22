"""Read-only production source reader wiring for the Flow Expert product.

FB-0007 phase 7: additive, pure wiring between a caller-injected read-only
Feishu adapter (or an existing source reader callable) and
:class:`flow_expert_core.source_authoring.SourceAuthoringPlanner`.

Design boundaries
-----------------
* No network requests, no adapter/client construction and no filesystem
  writes happen in this module.  The caller owns adapter construction and
  credentials; this module only wires an *already constructed* adapter or
  reader into the read-only source authoring path.
* ``build_feishu_source_reader(adapter)`` reuses
  :func:`flow_expert_core.source_intake.feishu_doc_reader_from_adapter` and
  :class:`flow_expert_core.source_intake.FeishuSourceAdapter`.  Only
  ``get_doc_meta(token)`` and ``list_doc_blocks(token)`` are ever called.
  Callers should still inject a read-only adapter such as
  ``feishu_online.ReadOnlyAdapter(FeishuOnlineAdapter(config))``.
* Adapters that lack the read-only methods, or objects/bound methods that are
  write methods, are rejected explicitly instead of being wrapped as readers.
* ``SourceRuntime`` is an injectable dependency container holding the resolved
  read-only reader plus a caller-supplied ``model_builder`` (and optional
  ``clock``).  It exposes the reader for direct hand-off to
  ``SourceAuthoringPlanner`` and convenience ``planner()`` / ``plan()``
  builders; ``plan_only=True`` is the safe default.
* Errors are scrubbed of request tokens, URL query/path secrets, injected
  secret values and adapter credential attributes before they leave the
  runtime.  Raw exception text is never echoed unredacted.
* Nothing here is bound to a specific flow name, template or data root.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Iterable, Mapping

from . import source_authoring as _source_authoring
from .knowledge import redact as _pattern_redact
from .source_intake import (
    FeishuSourceAdapter,
    SourceReadError,
    SourceReader,
    SourceRequest,
    feishu_doc_reader_from_adapter,
)

SOURCE_RUNTIME_SCHEMA = "flow.expert.source-runtime/1.0"

# Feishu adapter write-method surface (mirrors feishu_online._WRITE_METHODS).
# Only used to reject write-method objects passed where a read-only reader is
# required; these methods are never called from this module.
FEISHU_WRITE_METHODS: tuple[str, ...] = (
    "create_folder", "batch_update_values", "merge_cells", "unmerge_cells",
    "insert_table_row", "delete_table_rows", "patch_block_text", "set_cell_text",
    "create_root_image_block", "delete_root_children", "upload_image",
    "replace_image_block", "replace_doc_image", "copy_file",
    "set_column_width", "set_cell_style", "update_sheet_properties",
    "delete_dimension",
)

_WRITE_METHOD_PREFIXES: tuple[str, ...] = (
    "create_", "update_", "delete_", "insert_", "patch_", "set_", "upload_",
    "copy_", "merge_", "unmerge_", "replace_", "batch_", "remove_", "write_",
    "add_", "put_", "post_",
)

# Attributes inspected (read-only, via stored __dict__/guarded getattr) when
# collecting credential values to scrub from failure details.
_SECRET_ATTR_NAMES: tuple[str, ...] = (
    "app_secret", "app_id", "secret", "client_secret", "api_key", "password",
    "passwd", "access_token", "tenant_access_token", "user_access_token",
    "refresh_token", "_tenant_token", "private_key", "appSecret",
    "clientSecret", "accessToken", "tenantToken", "apiKey", "privateKey",
)
_CONTAINER_ATTR_NAMES: tuple[str, ...] = (
    "config", "_config", "client", "_client", "adapter", "_adapter", "inner",
    "_inner", "credentials", "_credentials", "settings", "_settings", "auth",
    "_auth",
)
_WHITELISTED_ATTRS: tuple[str, ...] = _SECRET_ATTR_NAMES + _CONTAINER_ATTR_NAMES

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)(\b[A-Za-z0-9_\-]*(?:token|secret|password|passwd|api[_-]?key|"
    r"credential|private[_-]?key)[A-Za-z0-9_\-]*\s*[:=]\s*[\"']?)"
    r"([^\s&\"'<>]+)")


class SourceRuntimeError(SourceReadError):
    """Typed read-only source runtime wiring error (token-safe)."""

    code = "SOURCE_RUNTIME_ERROR"


# ---------------------------------------------------------------------------
# Redaction helpers (failure path only)
# ---------------------------------------------------------------------------


def _normalize_secrets(values: Iterable[Any] | None) -> tuple[str, ...]:
    out: list[str] = []
    if values is None:
        return ()
    if isinstance(values, (str, bytes)):
        values = (values,)
    try:
        for value in values:
            if isinstance(value, bytes):
                try:
                    value = value.decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    continue
            if isinstance(value, str) and value.strip():
                out.append(value)
                if value.strip() != value:
                    out.append(value.strip())
    except TypeError:
        return ()
    return tuple(dict.fromkeys(out))


def _add_secret(secrets: set[str], value: Any) -> None:
    if not isinstance(value, str):
        return
    stripped = value.strip()
    if len(stripped) >= 2:
        secrets.add(stripped)
    if value != stripped and len(value) >= 2:
        secrets.add(value)


def _add_url_secrets(secrets: set[str], value: Any) -> None:
    """Add a URL plus its query/fragment values and long path segments."""
    if not isinstance(value, str) or not value.strip():
        return
    _add_secret(secrets, value)
    text = value.strip()
    for sep in ("?", "#"):
        if sep not in text:
            continue
        tail = text.split(sep, 1)[1]
        for part in tail.split("&"):
            if "=" in part:
                _, inner = part.split("=", 1)
                _add_secret(secrets, inner)
            else:
                _add_secret(secrets, part)
    body = text.split("://", 1)[1] if "://" in text else text
    for sep in ("?", "#"):
        body = body.split(sep, 1)[0]
    for segment in body.split("/")[1:]:
        if len(segment.strip()) >= 6:
            _add_secret(secrets, segment)


def _request_field(request: Any, key: str) -> Any:
    if isinstance(request, Mapping):
        return request.get(key)
    return getattr(request, key, None)


def _request_secrets(request: Any) -> set[str]:
    secrets: set[str] = set()
    _add_secret(secrets, _request_field(request, "token"))
    _add_url_secrets(secrets, _request_field(request, "url"))
    return secrets


def _safe_attrs(obj: Any) -> dict[str, Any]:
    """Read stored/whitelisted attributes without triggering I/O properties."""
    out: dict[str, Any] = {}
    try:
        raw = vars(obj)
    except TypeError:
        raw = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if isinstance(key, str):
                out[key] = value
    for name in _WHITELISTED_ATTRS:
        if name in out:
            continue
        try:
            value = getattr(obj, name, None)
        except Exception:  # noqa: BLE001 - defensive attribute probe
            continue
        if value is not None:
            out[name] = value
    return out


def _adapter_secrets(adapter: Any, *, max_depth: int = 5) -> set[str]:
    """Collect credential-like values stored on an injected adapter/config."""
    secrets: set[str] = set()
    if adapter is None or isinstance(adapter, (str, bytes, int, float, bool)):
        return secrets
    seen: set[int] = set()
    queue: list[tuple[Any, int]] = [(adapter, 0)]
    while queue:
        obj, depth = queue.pop(0)
        if obj is None or isinstance(obj, (str, bytes, int, float, bool)):
            continue
        oid = id(obj)
        if oid in seen:
            continue
        seen.add(oid)
        if isinstance(obj, Mapping):
            attrs = {str(k): v for k, v in obj.items()}
        else:
            attrs = _safe_attrs(obj)
        for name in _SECRET_ATTR_NAMES:
            value = attrs.get(name)
            if isinstance(value, str):
                _add_secret(secrets, value)
        if depth < max_depth:
            for name in _CONTAINER_ATTR_NAMES:
                value = attrs.get(name)
                if value is not None and not isinstance(
                        value, (str, bytes, int, float, bool)):
                    queue.append((value, depth + 1))
    return secrets


def _redact_text(value: Any, secrets: Iterable[str]) -> str:
    out = "" if value is None else str(value)
    collected = set(secrets)
    for match in _URL_IN_TEXT_RE.finditer(out):
        _add_url_secrets(collected, match.group(0))
    ordered = sorted(
        {s for s in collected if isinstance(s, str) and len(s) >= 2},
        key=len, reverse=True,
    )
    for secret in ordered:
        if secret in out:
            out = out.replace(secret, "[redacted]")
    try:
        out = _pattern_redact(out, extra_secrets=(), include_pii=False)
    except Exception:  # noqa: BLE001 - redaction must never fail open
        pass
    out = _SENSITIVE_KV_RE.sub(lambda m: m.group(1) + "[redacted]", out)
    return out


def _sanitized_copy(exc: SourceReadError, secrets: set[str]) -> SourceReadError:
    safe_code = _redact_text(getattr(exc, "code", None) or SourceReadError.code, secrets)
    source_id = getattr(exc, "source_id", None)
    safe_message = _redact_text(str(exc), secrets)
    detail = getattr(exc, "detail", None)
    safe_detail = _redact_text(detail, secrets) if detail else None
    try:
        safe = type(exc)(safe_message, code=safe_code, source_id=source_id,
                         detail=safe_detail)
    except Exception:  # noqa: BLE001 - custom subclass signature fallback
        safe = SourceReadError(safe_message, code=safe_code, source_id=source_id,
                               detail=safe_detail)
    return safe


def _source_label(request: Any) -> str:
    sid = _request_field(request, "source_id")
    return str(sid) if sid not in (None, "") else "?"


# ---------------------------------------------------------------------------
# Sanitizing reader wrappers
# ---------------------------------------------------------------------------


class _SanitizedReader:
    """Delegate to an injected reader and scrub secrets from raised errors."""

    def __init__(self, reader: Any, extra_secrets: Iterable[str] = (),
                 adapter: Any = None) -> None:
        self._reader = reader
        self._extra_secrets = _normalize_secrets(extra_secrets)
        self._adapter = adapter

    def _secrets_for(self, request: Any) -> set[str]:
        secrets = set(self._extra_secrets)
        secrets |= _adapter_secrets(self._adapter)
        secrets |= _request_secrets(request)
        return secrets

    def _failure(self, request: Any, exc: BaseException, code: str,
                 message: str, secrets: set[str]) -> SourceReadError:
        detail = _redact_text(f"{type(exc).__name__}: {str(exc)[:200]}", secrets)
        return SourceReadError(
            message, source_id=_request_field(request, "source_id"),
            code=code, detail=detail)

    def __call__(self, request: Any = None) -> Any:
        if request is None:
            # Allows callers to use a resolved reader accessor as either the
            # reader itself (``runtime.source_reader``) or a getter
            # (``runtime.source_reader()``).
            return self
        try:
            return self._reader(request)
        except SourceReadError as exc:
            raise _sanitized_copy(exc, self._secrets_for(request)) from None
        except PermissionError as exc:
            secrets = self._secrets_for(request)
            raise self._failure(
                request, exc, "SOURCE_PERMISSION_DENIED",
                f"来源 {_source_label(request)} 无读取权限，未生成快照",
                secrets) from None
        except FileNotFoundError as exc:
            secrets = self._secrets_for(request)
            raise self._failure(
                request, exc, "SOURCE_NOT_FOUND",
                f"来源 {_source_label(request)} 不存在或不可访问，未生成快照",
                secrets) from None
        except TimeoutError as exc:
            secrets = self._secrets_for(request)
            raise self._failure(
                request, exc, "SOURCE_TIMEOUT",
                f"来源 {_source_label(request)} 读取超时，未生成快照",
                secrets) from None
        except Exception as exc:  # noqa: BLE001 - mapped to a redacted failure
            secrets = self._secrets_for(request)
            raise self._failure(
                request, exc, "SOURCE_READ_FAILED",
                f"来源 {_source_label(request)} 读取失败，未生成快照",
                secrets) from None


class _RedactedFeishuSourceReader(FeishuSourceAdapter):
    """FeishuSourceAdapter with credential-scrubbing error boundaries."""

    def __init__(self, adapter: Any, extra_secrets: Iterable[str] = ()) -> None:
        # Reuses source_intake's read-only adapter wrapper; only get_doc_meta
        # and list_doc_blocks are captured and ever called.
        read_doc = feishu_doc_reader_from_adapter(adapter)
        super().__init__(read_doc)
        self._adapter = adapter
        self._extra_secrets = _normalize_secrets(extra_secrets)

    def _secrets_for(self, request: Any) -> set[str]:
        secrets = set(self._extra_secrets)
        secrets |= _adapter_secrets(self._adapter)
        secrets |= _request_secrets(request)
        return secrets

    def __call__(self, request: SourceRequest | None = None) -> Any:
        if request is None:
            return self
        try:
            return super().__call__(request)
        except SourceReadError as exc:
            raise _sanitized_copy(exc, self._secrets_for(request)) from None
        except Exception as exc:  # noqa: BLE001 - defensive redacted failure
            secrets = self._secrets_for(request)
            detail = _redact_text(f"{type(exc).__name__}: {str(exc)[:200]}", secrets)
            raise SourceReadError(
                f"来源 {_source_label(request)} 读取失败，未生成快照",
                source_id=_request_field(request, "source_id"),
                code="SOURCE_READ_FAILED", detail=detail) from None


# ---------------------------------------------------------------------------
# Adapter validation / reader factory
# ---------------------------------------------------------------------------


def _looks_like_write_method_name(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if name in FEISHU_WRITE_METHODS:
        return True
    return name.startswith(_WRITE_METHOD_PREFIXES)


def _write_method_names(obj: Any) -> list[str]:
    names: list[str] = []

    def _add(name: Any) -> None:
        if isinstance(name, str) and name and name not in names:
            names.append(name)

    own_name = getattr(obj, "__name__", None)
    if _looks_like_write_method_name(own_name):
        _add(own_name)
    if obj is None or isinstance(obj, (str, bytes)):
        return names
    for name in FEISHU_WRITE_METHODS:
        try:
            if callable(getattr(obj, name, None)):
                _add(name)
        except Exception:  # noqa: BLE001 - defensive probe
            continue
    try:
        attrs = vars(obj)
    except TypeError:
        attrs = {}
    if isinstance(attrs, Mapping):
        for name, value in attrs.items():
            if _looks_like_write_method_name(name) and callable(value):
                _add(name)
    return names


def _validate_readonly_adapter(adapter: Any) -> None:
    """Fail closed unless the object exposes callable read-only doc methods."""
    if adapter is None:
        raise SourceRuntimeError(
            "缺少飞书只读适配器：请由调用方注入已构造的只读适配器（本模块不联网、不构造客户端）",
            code="SOURCE_READER_MISSING")
    if isinstance(adapter, type):
        raise SourceRuntimeError(
            "build_feishu_source_reader 需要已构造的适配器实例，而不是类本身",
            code="SOURCE_READER_INVALID")
    own_name = getattr(adapter, "__name__", None)
    if _looks_like_write_method_name(own_name):
        raise SourceRuntimeError(
            f"拒绝将写方法 {own_name} 包装为只读来源 reader：只接受暴露 "
            "get_doc_meta / list_doc_blocks 的只读适配器",
            code="SOURCE_READER_NOT_READONLY")
    get_meta = getattr(adapter, "get_doc_meta", None)
    list_blocks = getattr(adapter, "list_doc_blocks", None)
    missing: list[str] = []
    for name, fn in (("get_doc_meta", get_meta), ("list_doc_blocks", list_blocks)):
        if not callable(fn):
            missing.append(name)
            continue
        fn_name = getattr(fn, "__name__", None)
        if _looks_like_write_method_name(fn_name):
            raise SourceRuntimeError(
                f"拒绝将写方法 {fn_name} 包装为只读来源 reader"
                f"（{name} 实际绑定的是写方法）",
                code="SOURCE_READER_NOT_READONLY")
    if missing:
        write_names = _write_method_names(adapter)
        if write_names:
            raise SourceRuntimeError(
                "拒绝将写方法对象包装为只读来源 reader：对象只暴露写方法 "
                f"{', '.join(write_names[:6])}，缺少只读方法 {', '.join(missing)}",
                code="SOURCE_READER_NOT_READONLY")
        raise SourceRuntimeError(
            "底层对象缺少只读文档读取方法 get_doc_meta / list_doc_blocks"
            f"（缺少 {', '.join(missing)}）",
            code="SOURCE_READER_MISSING")


def build_feishu_source_reader(adapter: Any, *,
                               extra_secrets: Iterable[str] = ()) -> SourceReader:
    """Build a read-only ``SourceReader`` from an injected Feishu adapter.

    Reuses :func:`source_intake.feishu_doc_reader_from_adapter` and
    :class:`source_intake.FeishuSourceAdapter`.  The adapter must be an already
    constructed object exposing callable ``get_doc_meta(token)`` and
    ``list_doc_blocks(token)`` read methods (e.g. ``feishu_online.ReadOnlyAdapter``).
    Write methods, bound write methods and objects lacking both read methods are
    rejected with a typed :class:`SourceReadError` before any read happens.
    No network request or adapter construction occurs here.
    """
    _validate_readonly_adapter(adapter)
    extra = _normalize_secrets(extra_secrets)
    try:
        return _RedactedFeishuSourceReader(adapter, extra)
    except SourceReadError:
        raise
    except SourceRuntimeError:
        raise
    except Exception:  # noqa: BLE001 - never echo raw adapter/wiring exception
        raise SourceRuntimeError(
            "无法从注入的适配器构建只读来源 reader",
            code="SOURCE_READER_INVALID") from None


# ---------------------------------------------------------------------------
# Injectable dependency container
# ---------------------------------------------------------------------------


class SourceRuntime:
    """Injectable container for read-only source authoring dependencies.

    Inject either an already constructed Feishu ``adapter`` or an existing
    ``reader`` callable, plus the caller's ``model_builder`` (and optional
    ``clock``).  Both ``adapter`` and ``reader`` cannot be supplied at once;
    that ambiguity is rejected explicitly.
    """

    def __init__(self, *, adapter: Any = None, reader: Any = None,
                 model_builder: Any = None,
                 clock: Callable[[], str] | None = None,
                 extra_secrets: Iterable[str] = ()) -> None:
        if adapter is not None and reader is not None:
            raise SourceRuntimeError(
                "SourceRuntime 只能注入 adapter 或 reader 之一，不能同时注入以避免读取来源歧义",
                code="SOURCE_RUNTIME_READER_CONFLICT")
        self._extra_secrets = _normalize_secrets(extra_secrets)
        self._adapter = adapter
        self._injected_reader = reader
        self._model_builder = model_builder
        self._clock = clock
        self._reader: Any = None
        self._reader_origin = "none"
        if adapter is not None:
            self._reader = build_feishu_source_reader(
                adapter, extra_secrets=self._extra_secrets)
            self._reader_origin = "feishu_adapter"
        elif reader is not None:
            if not callable(reader):
                raise SourceRuntimeError(
                    "注入的 reader 必须可调用（接收 SourceRequest 并返回来源内容）",
                    code="SOURCE_READER_MISSING")
            reader_name = getattr(reader, "__name__", None)
            if _looks_like_write_method_name(reader_name):
                raise SourceRuntimeError(
                    f"拒绝将写方法 {reader_name} 注入为只读来源 reader",
                    code="SOURCE_READER_NOT_READONLY")
            self._reader = _SanitizedReader(
                reader, self._extra_secrets, adapter=None)
            self._injected_reader = reader
            self._reader_origin = "injected_reader"
        if model_builder is not None and not callable(model_builder):
            raise SourceRuntimeError(
                "model_builder 必须可调用或为 None", code="SOURCE_RUNTIME_MODEL_BUILDER_INVALID")
        if clock is not None and not callable(clock):
            raise SourceRuntimeError(
                "clock 必须可调用或为 None", code="SOURCE_RUNTIME_CLOCK_INVALID")

    # -- injected dependencies ------------------------------------------------
    @property
    def adapter(self) -> Any:
        return self._adapter

    @property
    def model_builder(self) -> Any:
        return self._model_builder

    @property
    def clock(self) -> Callable[[], str] | None:
        return self._clock

    @property
    def has_reader(self) -> bool:
        return self._reader is not None

    @property
    def reader_origin(self) -> str:
        return self._reader_origin

    def get_reader(self) -> SourceReader:
        """Return the resolved read-only reader (fail closed if none injected)."""
        if self._reader is None:
            raise SourceRuntimeError(
                "SourceRuntime 未注入 adapter 或 reader，无法返回只读来源 reader；"
                "请由调用方注入已构造的只读适配器或可调用 reader",
                code="SOURCE_READER_MISSING")
        return self._reader

    def build_reader(self) -> SourceReader:
        return self.get_reader()

    def resolve_reader(self) -> SourceReader:
        return self.get_reader()

    @property
    def reader(self) -> SourceReader:
        """Resolved reader suitable for ``SourceAuthoringPlanner(reader=...)``."""
        return self.get_reader()

    @property
    def source_reader(self) -> SourceReader:
        """Alias of :attr:`reader` (usable as reader or zero-arg getter)."""
        return self.get_reader()

    # -- planner wiring -------------------------------------------------------
    def dependencies(self, **overrides: Any) -> dict[str, Any]:
        """Return keyword arguments ready for :class:`SourceAuthoringPlanner`."""
        deps: dict[str, Any] = {
            "reader": self.get_reader(),
            "model_builder": self._model_builder,
        }
        if self._clock is not None:
            deps["clock"] = self._clock
        deps.update(overrides)
        return deps

    def planner(self, **overrides: Any) -> _source_authoring.SourceAuthoringPlanner:
        """Build a :class:`SourceAuthoringPlanner` with injected dependencies."""
        return _source_authoring.SourceAuthoringPlanner(**self.dependencies(**overrides))

    def build_planner(self, **overrides: Any) -> _source_authoring.SourceAuthoringPlanner:
        return self.planner(**overrides)

    def plan(self, sources: Any, *, plan_only: bool = True,
             **overrides: Any) -> dict[str, Any]:
        """Run the read-only preview through a planner (plan_only=True default)."""
        return self.planner(**overrides).plan(sources, plan_only=plan_only)

    def __repr__(self) -> str:
        builder = "set" if callable(self._model_builder) else "unset"
        return f"SourceRuntime(reader={self._reader_origin}, model_builder={builder})"


__all__ = [
    "SOURCE_RUNTIME_SCHEMA",
    "FEISHU_WRITE_METHODS",
    "SourceRuntimeError",
    "build_feishu_source_reader",
    "SourceRuntime",
]
