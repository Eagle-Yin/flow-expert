"""Pluggable online document platforms.

Flow Expert core depends only on this protocol/registry. Feishu is the first
provider; future providers (for example Tencent Docs) implement the same
contract without changing workflow authoring, tables or quality rules.
"""
from __future__ import annotations
import os
from typing import Any, Callable, Protocol


class DocumentPlatformError(RuntimeError):
    """Base structured error raised by online document-platform adapters."""

    def __init__(self, message: str, *, stage: str = "online:api",
                 reason: str = "ONLINE_ERROR", hint: str = "", **attrs: Any) -> None:
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.hint = hint
        for key, value in attrs.items():
            setattr(self, key, value)


class DocumentPlatform(Protocol):
    name: str
    def authorization_status(self) -> dict[str, Any]: ...
    def authorize_interactive(self, *, timeout: int = 180) -> dict[str, Any]: ...
    def current_user_open_id(self) -> str: ...
    def ensure_document_owner(self, adapter: Any, resource_type: str, token: str,
                              user_open_id: str) -> dict[str, Any]: ...


_PLATFORM_FACTORIES: dict[str, Callable[..., DocumentPlatform]] = {}


def default_platform_name() -> str:
    """Active provider name from explicit config; defaults to the built-in provider."""
    return (os.environ.get("FLOW_EXPERT_DOCUMENT_PLATFORM", "").strip().lower() or "feishu")


def register_document_platform(name: str, factory: Callable[..., DocumentPlatform]) -> None:
    """Register a provider factory so new document platforms need no core change."""
    key = str(name or "").strip().lower()
    if not key or not callable(factory):
        raise ValueError("document platform name and callable factory are required")
    _PLATFORM_FACTORIES[key] = factory


def get_document_platform(name: str | None = None, **kwargs: Any) -> DocumentPlatform:
    key = str(name or default_platform_name()).strip().lower()
    if key in _PLATFORM_FACTORIES:
        return _PLATFORM_FACTORIES[key](**kwargs)
    if key in ("feishu", "lark"):
        from .feishu import FeishuDocumentPlatform
        return FeishuDocumentPlatform(**kwargs)
    raise ValueError(f"unsupported document platform: {name!r}")


def active_document_platform(**kwargs: Any) -> DocumentPlatform:
    return get_document_platform(default_platform_name(), **kwargs)


def credentials_configured(*, env: Any = None, env_file: Any = None) -> bool:
    """Whether the active platform has explicit credentials (never probes network)."""
    key = default_platform_name()
    if key in ("feishu", "lark"):
        from .feishu import credentials_present
        return credentials_present(env=env, env_file=env_file)
    factory = _PLATFORM_FACTORIES.get(key)
    checker = getattr(factory, "credentials_configured", None)
    return bool(checker(env=env, env_file=env_file)) if callable(checker) else False


def create_online_adapter(*, env: Any = None, env_file: Any = None) -> tuple[Any, Any]:
    """Build the active provider's online adapter + config from explicit config/env."""
    key = default_platform_name()
    if key in ("feishu", "lark"):
        from .feishu import create_adapter
        return create_adapter(env=env, env_file=env_file)
    factory = _PLATFORM_FACTORIES.get(key)
    builder = getattr(factory, "create_adapter", None)
    if callable(builder):
        return builder(env=env, env_file=env_file)
    raise DocumentPlatformError(
        f"online adapter factory not available for document platform: {key}",
        stage="config", reason="unsupported_platform",
        hint="配置 FLOW_EXPERT_DOCUMENT_PLATFORM 并注册对应平台适配器工厂",
    )


def create_comment_gateway(adapter: Any) -> Any:
    """Build the active provider's comment gateway around an adapter/client."""
    key = default_platform_name()
    if key in ("feishu", "lark"):
        from .feishu import create_comment_gateway as _factory
        return _factory(adapter)
    factory = _PLATFORM_FACTORIES.get(key)
    builder = getattr(factory, "create_comment_gateway", None)
    if callable(builder):
        return builder(adapter)
    raise DocumentPlatformError(
        f"comment gateway not available for document platform: {key}",
        stage="online:comments", reason="unsupported_platform",
        hint="当前文档平台适配器未提供评论能力",
    )


def oauth_store_path() -> str | None:
    raw = os.environ.get("FLOW_EXPERT_OAUTH_STORE") or os.environ.get("FLOW_EXPERT_FEISHU_OAUTH_STORE")
    return str(raw).strip() or None if raw else None


def is_formal_writable_adapter(adapter: Any) -> bool:
    """True for the real provider adapter (not a read-only wrapper or test double)."""
    key = default_platform_name()
    if key in ("feishu", "lark"):
        from .feishu import is_formal_writable_adapter as _check
        return _check(adapter)
    factory = _PLATFORM_FACTORIES.get(key)
    checker = getattr(factory, "is_formal_writable_adapter", None)
    return bool(checker(adapter)) if callable(checker) else False


def is_read_only_adapter(adapter: Any) -> bool:
    from ..feishu_online import ReadOnlyAdapter
    return isinstance(adapter, ReadOnlyAdapter)


def default_credentials_file(*, env_file: Any = None, env: Any = None) -> Any:
    """Generic explicit credential file resolution; never a host/tenant path."""
    from pathlib import Path
    if env_file is not None:
        return Path(str(env_file)).expanduser()
    src = os.environ if env is None else env
    override = str(src.get("FLOW_EXPERT_ENV_FILE") or "").strip()
    home = str(src.get("FLOW_EXPERT_HOME") or "").strip()
    if override:
        return Path(override).expanduser()
    if home:
        return Path(home).expanduser() / ".env"
    candidate = Path.home() / ".flow-expert" / ".env"
    return candidate if candidate.is_file() else None


__all__ = [
    "DocumentPlatform", "DocumentPlatformError", "default_platform_name",
    "register_document_platform", "get_document_platform", "active_document_platform",
    "credentials_configured", "create_online_adapter", "create_comment_gateway",
    "oauth_store_path", "is_formal_writable_adapter", "is_read_only_adapter",
    "default_credentials_file",
]
