"""Read-only production source runtime factory for the Flow Expert product.

Pure, in-memory composition of the read-only source reading stack.  The core
is a pure-tool package: it never builds, configures or calls a model and it
accepts no model/completion callbacks.  ``ProductionSourceRuntime`` is a
:class:`SourceRuntime` subclass exposing only the resolved read-only
``reader`` (plus ``model_builder=None`` via the inherited container contract),
safe ``plan_only=True`` preview defaults and explicitly injected write-copy
callbacks via :meth:`ProductionSourceRuntime.write_dependencies`.

Design boundaries
-----------------
* No network requests, no filesystem reads/writes, no git, no module-level
  mutable state and no logging/printing.  Every I/O boundary stays behind the
  caller-injected adapter/reader callables.
* No flow name, template, role or data root is hardcoded.
* No model endpoint/model/key environment variable is read.  ``env`` is used
  only to scrub secret values from error surfaces.
* Failures raise :class:`SourceProdError` with a machine-readable ``code``,
  redacted ``message`` / ``detail`` / ``hint`` and an optional ``cause_code``.
  Credential values from the environment mapping, adapter attributes and
  ``extra_secrets`` are scrubbed before truncation; wrapped exceptions are
  converted inside ``except`` and raised outside it so no raw exception (which
  may embed secrets) is attached as ``__context__`` / ``__cause__``.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Iterable, Mapping

from . import source_authoring as _source_authoring
from . import source_runtime as _source_runtime
from .source_runtime import (
    SourceRuntime,
    SourceRuntimeError,
    _add_secret,
    _adapter_secrets,
    _normalize_secrets,
    _redact_text,
)

SOURCE_PROD_SCHEMA = "flow.expert.source-prod/1.0"

# Explicit machine-readable error codes (never silently degrade).
SOURCE_PROD_CONFIG_INVALID = "SOURCE_PROD_CONFIG_INVALID"
SOURCE_PROD_ADAPTER_MISSING = "SOURCE_PROD_ADAPTER_MISSING"
SOURCE_PROD_ADAPTER_CONFLICT = "SOURCE_PROD_ADAPTER_CONFLICT"
SOURCE_PROD_ADAPTER_INVALID = "SOURCE_PROD_ADAPTER_INVALID"
SOURCE_PROD_ADAPTER_FACTORY_FAILED = "SOURCE_PROD_ADAPTER_FACTORY_FAILED"
SOURCE_PROD_RUNTIME_INVALID = "SOURCE_PROD_RUNTIME_INVALID"

_SENSITIVE_ENV_MARKERS: tuple[str, ...] = (
    "secret", "token", "api_key", "apikey", "password", "passwd",
    "credential", "private_key", "authorization",
)
_KNOWN_ENV_SECRET_KEYS: tuple[str, ...] = (
    "FEISHU_APP_SECRET", "FEISHU_APP_ID",
)


class SourceProdError(SourceRuntimeError):
    """Typed production wiring error (redacted, with code/hint/cause_code)."""

    code = "SOURCE_PROD_ERROR"

    def __init__(self, message: str, *, code: str | None = None,
                 detail: str | None = None, hint: str | None = None,
                 cause_code: str | None = None):
        super().__init__(message, code=code or type(self).code, detail=detail)
        self.hint = hint
        self.cause_code = cause_code

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": str(self),
        }
        if self.detail:
            out["detail"] = self.detail
        if self.hint:
            out["hint"] = self.hint
        if self.cause_code:
            out["cause_code"] = self.cause_code
        return out


# ---------------------------------------------------------------------------
# Secret collection and redaction helpers (failure/log surfaces only)
# ---------------------------------------------------------------------------


def _looks_sensitive_name(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    low = name.strip().lower()
    if low.endswith(("_masked", "_sha256", "_hash", "_digest")):
        return False
    return any(marker in low for marker in _SENSITIVE_ENV_MARKERS)


def _add_object_secrets(obj: Any, secrets: set[str]) -> None:
    """Collect credential-like values stored on an injected object (no I/O)."""
    if obj is None or isinstance(obj, (str, bytes, int, float, bool)):
        return
    try:
        secrets.update(_adapter_secrets(obj))
    except Exception:  # noqa: BLE001 - redaction must never fail open
        pass
    try:
        raw = vars(obj)
    except TypeError:
        return
    if isinstance(raw, Mapping):
        for name, value in raw.items():
            if isinstance(value, str) and _looks_sensitive_name(name):
                _add_secret(secrets, value)


def _collect_env_secrets(env_map: Mapping[str, Any],
                         extra_secrets: Iterable[str] = ()) -> set[str]:
    secrets: set[str] = set(_normalize_secrets(extra_secrets))
    for key, value in env_map.items():
        key_text = str(key)
        low = key_text.lower()
        if key_text in _KNOWN_ENV_SECRET_KEYS or any(
                marker in low for marker in _SENSITIVE_ENV_MARKERS):
            _add_secret(secrets, value)
    return secrets


def _describe_exception(exc: BaseException, secrets: Iterable[str],
                        limit: int = 200) -> str:
    """Short description redacted *before* truncation."""
    full = _redact_text(str(exc), secrets)
    text = f"{type(exc).__name__}: {full}" if full else type(exc).__name__
    return _redact_text(text, secrets)[:limit]


def _make_error(message: str, *, code: str, secrets: Iterable[str],
                detail: str | None = None, hint: str | None = None,
                cause_code: str | None = None) -> SourceProdError:
    safe_cause = None
    if cause_code:
        safe_cause = _redact_text(cause_code, secrets)
    return SourceProdError(
        _redact_text(message, secrets),
        code=code,
        detail=None if detail is None else _redact_text(detail, secrets),
        hint=None if hint is None else _redact_text(hint, secrets),
        cause_code=safe_cause,
    )


# ---------------------------------------------------------------------------
# Planner / runtime wrappers with safe plan_only defaults
# ---------------------------------------------------------------------------


class ProductionSourceAuthoringPlanner(_source_authoring.SourceAuthoringPlanner):
    """``SourceAuthoringPlanner`` whose ``plan`` defaults to ``plan_only=True``."""

    def plan(self, sources: Any, *, plan_only: bool = True, **overrides: Any) -> dict[str, Any]:
        return super().plan(sources, plan_only=plan_only, **overrides)


class ProductionSourceRuntime(SourceRuntime):
    """Read-only source runtime with safe preview defaults.

    Inherits ``reader`` / ``model_builder`` (always ``None`` here) /
    ``dependencies()`` / ``planner()`` / ``plan()`` from
    :class:`SourceRuntime`; ``plan`` and the planner returned by
    :meth:`planner` both default to ``plan_only=True``.  No model or
    completion callback is accepted or built.
    """

    def __init__(self, *, adapter: Any = None, reader: Any = None,
                 clock: Callable[[], str] | None = None,
                 extra_secrets: Iterable[str] = ()) -> None:
        super().__init__(
            adapter=adapter, reader=reader, model_builder=None,
            clock=clock, extra_secrets=extra_secrets)

    @property
    def runtime(self) -> "ProductionSourceRuntime":
        return self

    @property
    def default_plan_only(self) -> bool:
        return True

    def dependencies(self, **overrides: Any) -> dict[str, Any]:
        return super().dependencies(**overrides)

    def write_dependencies(self, *, write_adapter: Any = None, memo: Any = None, source_tokens: Any = (),
                           **overrides: Any) -> dict[str, Any]:
        """Explicit write-capable dependency set; never used by preview defaults.

        Delivery remains gated by SourceAuthoringPlanner's draft gate before
        copy callbacks can run. Read-only adapters fail closed here.
        """
        adapter = write_adapter
        if adapter is None or not callable(getattr(adapter, "create_folder", None)) \
                or not callable(getattr(adapter, "copy_file", None)):
            raise SourceProdError(
                "来源写模式需要注入具备create_folder/copy_file能力的真实适配器",
                code=SOURCE_PROD_ADAPTER_MISSING,
                hint="请显式传write_adapter（具备create_folder/copy_file）并保留独立只读reader；只读预览使用dependencies()/plan_preview",
            )
        from .source_new_copy_runtime import new_copy_callbacks
        deps = self.dependencies(**overrides)
        deps.update(new_copy_callbacks(adapter, memo=memo, source_tokens=source_tokens))
        return deps

    def deps(self, **overrides: Any) -> dict[str, Any]:
        """Alias of :meth:`dependencies` for ``SourceAuthoringPlanner(**deps)``."""
        return self.dependencies(**overrides)

    def planner(self, **overrides: Any) -> ProductionSourceAuthoringPlanner:
        return ProductionSourceAuthoringPlanner(**self.dependencies(**overrides))

    def build_planner(self, **overrides: Any) -> ProductionSourceAuthoringPlanner:
        return self.planner(**overrides)

    def plan(self, sources: Any, *, plan_only: bool = True,
             **overrides: Any) -> dict[str, Any]:
        """Run the pipeline; ``plan_only=True`` is the safe default."""
        return self.planner(**overrides).plan(sources, plan_only=plan_only)

    def plan_preview(self, sources: Any, **overrides: Any) -> dict[str, Any]:
        """Always run the non-executable preview (``plan_only=True``)."""
        return self.plan(sources, plan_only=True, **overrides)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SOURCE_PROD_SCHEMA,
            "ok": True,
            "reader_origin": self.reader_origin,
            "has_reader": self.has_reader,
            "model_builder": False,
            "default_plan_only": True,
        }

    def __repr__(self) -> str:
        return (
            f"ProductionSourceRuntime(reader={self.reader_origin}, "
            f"model_builder=unset)"
        )


# ---------------------------------------------------------------------------
# Production factory
# ---------------------------------------------------------------------------


def build_production_source_runtime(
    adapter: Any = None,
    *,
    adapter_factory: Any = None,
    reader: Any = None,
    env: Mapping[str, Any] | None = None,
    clock: Callable[[], str] | None = None,
    extra_secrets: Iterable[str] = (),
) -> ProductionSourceRuntime:
    """Compose the production read-only source runtime from injected pieces.

    ``adapter`` may be an already constructed read-only adapter instance or an
    adapter class (called without arguments); ``adapter_factory`` is an
    explicit zero-argument constructor.  ``reader`` is an alternative existing
    read-only reader callable.  At most one of adapter / adapter_factory /
    reader may be supplied.  No model or completion callback is accepted: the
    core is a pure-tool package and never calls a model.  ``env`` is used only
    to scrub secrets from error surfaces, never to build a model provider.

    Returns a :class:`ProductionSourceRuntime`.  Use ``runtime.dependencies()``
    (or ``runtime.deps()``) for ``SourceAuthoringPlanner(**deps)``, or
    ``runtime.planner()`` / ``runtime.plan(sources)`` which default to
    ``plan_only=True``.
    """
    if env is None:
        env_map: Mapping[str, Any] = os.environ
    elif isinstance(env, Mapping):
        env_map = env
    else:
        raise SourceProdError(
            "env 必须是映射对象或 None",
            code=SOURCE_PROD_CONFIG_INVALID,
            hint="传入环境变量映射（如 dict）或省略以读取进程环境变量",
        )

    secrets = _collect_env_secrets(env_map, extra_secrets)

    # ---- resolve read-only adapter / reader (no network, no client) ----
    if adapter is not None and adapter_factory is not None:
        raise _make_error(
            "adapter 与 adapter_factory 只能提供一个",
            code=SOURCE_PROD_ADAPTER_CONFLICT, secrets=secrets)
    if reader is not None and (adapter is not None or adapter_factory is not None):
        raise _make_error(
            "reader 与 adapter/adapter_factory 只能提供一个",
            code=SOURCE_PROD_ADAPTER_CONFLICT, secrets=secrets)

    factory = adapter_factory
    resolved_adapter = adapter
    if resolved_adapter is not None and isinstance(resolved_adapter, type):
        factory = resolved_adapter
        resolved_adapter = None
    if factory is not None:
        if not callable(factory):
            raise _make_error(
                "adapter_factory 必须是无参可调用的只读适配器构造器",
                code=SOURCE_PROD_ADAPTER_INVALID, secrets=secrets)
        built_adapter: Any = None
        error = None
        try:
            built_adapter = factory()
        except Exception as exc:  # noqa: BLE001 - mapped to typed redacted error
            cause = str(getattr(exc, "code", "") or type(exc).__name__)
            detail = _describe_exception(exc, secrets)
            error = _make_error(
                "适配器构造器调用失败，未构造只读适配器",
                code=SOURCE_PROD_ADAPTER_FACTORY_FAILED, secrets=secrets,
                detail=detail, cause_code=cause,
                hint="请检查注入的 adapter_factory 及其凭据配置；本模块不联网、不自行构造客户端")
        if error is not None:
            raise error
        resolved_adapter = built_adapter

    if resolved_adapter is None and reader is None:
        raise _make_error(
            "缺少飞书只读适配器：请注入已构造的只读适配器、adapter_factory 构造器或 reader；"
            "本模块不联网、不构造客户端",
            code=SOURCE_PROD_ADAPTER_MISSING, secrets=secrets,
            hint="例如传入 ReadOnlyAdapter(FeishuOnlineAdapter(config)) 实例或 adapter_factory")
    if resolved_adapter is not None:
        _add_object_secrets(resolved_adapter, secrets)

    # ---- build the read-only SourceRuntime container ----
    frozen_secrets = tuple(sorted(secrets))
    runtime: ProductionSourceRuntime | None = None
    error = None
    try:
        runtime = ProductionSourceRuntime(
            adapter=resolved_adapter, reader=reader,
            clock=clock, extra_secrets=frozen_secrets)
    except Exception as exc:  # noqa: BLE001 - mapped to typed redacted error
        cause = str(getattr(exc, "code", "") or type(exc).__name__)
        detail = _describe_exception(exc, secrets)
        invalid_adapter = resolved_adapter is not None and reader is None
        if invalid_adapter:
            error = _make_error(
                "注入的适配器不是有效的只读来源适配器（仅接受暴露 get_doc_meta / "
                "list_doc_blocks 的只读适配器）",
                code=SOURCE_PROD_ADAPTER_INVALID, secrets=secrets,
                detail=detail, cause_code=cause)
        else:
            error = _make_error(
                "只读来源运行时组装失败，未生成可用运行时",
                code=SOURCE_PROD_RUNTIME_INVALID, secrets=secrets,
                detail=detail, cause_code=cause)
    if error is not None:
        raise error
    assert runtime is not None
    return runtime


__all__ = [
    "SOURCE_PROD_SCHEMA",
    "SOURCE_PROD_CONFIG_INVALID",
    "SOURCE_PROD_ADAPTER_MISSING",
    "SOURCE_PROD_ADAPTER_CONFLICT",
    "SOURCE_PROD_ADAPTER_INVALID",
    "SOURCE_PROD_ADAPTER_FACTORY_FAILED",
    "SOURCE_PROD_RUNTIME_INVALID",
    "SourceProdError",
    "ProductionSourceAuthoringPlanner",
    "ProductionSourceRuntime",
    "build_production_source_runtime",
]
