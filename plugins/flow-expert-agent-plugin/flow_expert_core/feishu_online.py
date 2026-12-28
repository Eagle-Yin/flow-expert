"""Productized Feishu/Lark online port for flow_expert_core (R0-03 slice).

Design boundaries
-----------------
* Python standard library only (urllib / json / ...).  This module never imports
  python-docx, openpyxl, docxtpl or the legacy ``mvp_flow`` probe.
* Credentials come from explicit arguments or environment variables; a dotenv
  file is read only when an explicit path is passed.  No secret or token is
  ever printed, logged or embedded in error messages.
* Every failure is a :class:`FeishuOnlineError` carrying ``stage`` / ``reason``
  / ``hint`` (plus HTTP status / API code when known).  ``create_folder`` never
  falls back to the application root folder: missing parent or API failure is
  an explicit error.
* Read methods cover what SchemaGuard / Projector / ReadbackVerifier need:
  doc meta, doc blocks, raw content, sheets info, values, data validations,
  spreadsheet info.  Column widths have no public read API (only a PUT
  dimension_range write API exists), so ``get_column_widths`` returns an
  explicit ``unreadable`` marker instead of pretending to cover them.
* Write methods are the minimal set for online-only projection: sheet value
  batches, merge/unmerge, doc table row insert/delete, block text patch, cell
  text, image block replacement.  They are unit-tested with a fake transport
  only; this round performs no online writes.
* ``ReadOnlyAdapter`` wraps any adapter and raises on every write method, so a
  read-only verification run can be enforced mechanically.
"""
from __future__ import annotations

import json
import os
import random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

__all__ = [
    "DEFAULT_BASE_URL",
    "ENV_APP_ID",
    "ENV_APP_SECRET",
    "FeishuConfig",
    "FeishuOnlineError",
    "FeishuClient",
    "FeishuOnlineAdapter",
    "ReadOnlyAdapter",
    "config_from_env",
    "load_env_file",
    "block_text",
    "blocks_by_id",
    "TEXT_BLOCK_TYPES",
]

DEFAULT_BASE_URL = "https://open.feishu.cn/open-apis"
ENV_APP_ID = "FEISHU_APP_ID"
ENV_APP_SECRET = "FEISHU_APP_SECRET"
ENV_BASE_URL = "FEISHU_BASE_URL"
ENV_TIMEOUT = "FEISHU_TIMEOUT_SECONDS"
ENV_MAX_RETRIES = "FEISHU_MAX_RETRIES"
ENV_BACKOFF_BASE = "FEISHU_BACKOFF_BASE_SECONDS"
ENV_BACKOFF_MAX = "FEISHU_BACKOFF_MAX_SECONDS"

# Feishu API error codes observed / documented for the endpoints used here.
AUTH_EXPIRED_CODES = frozenset({99991661, 99991663, 99991664, 99991668})
RATE_LIMIT_CODES = frozenset({99991400, 1254290, 1254291, 1254607, 1255040})
# Older MVP probe observed these as transient on sheets/query; kept as retryable.
TRANSIENT_API_CODES = RATE_LIMIT_CODES | frozenset({601124041, 1061045, 90224})
RATE_LIMIT_RANGE_CODE = 90202  # dataValidation range exceeds grid limits
ALREADY_UNMERGED_CODE = 91402

_UNSET = object()


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


from .document_platforms import DocumentPlatformError


class FeishuOnlineError(DocumentPlatformError):
    """Structured online error: stage + reason + hint (+ HTTP/API details)."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        reason: str,
        hint: str = "",
        retryable: bool = False,
        http_status: int | None = None,
        api_code: int | None = None,
        method: str | None = None,
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.hint = hint
        self.retryable = bool(retryable)
        self.http_status = http_status
        self.api_code = api_code
        self.method = method
        self.path = path

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "reason": self.reason,
            "hint": self.hint,
            "message": str(self),
            "retryable": self.retryable,
            "http_status": self.http_status,
            "api_code": self.api_code,
            "method": self.method,
            "path": self.path,
        }


# ---------------------------------------------------------------------------
# Configuration / credentials
# ---------------------------------------------------------------------------


def load_env_file(path: str | Path) -> dict[str, str]:
    """Parse a KEY=VALUE dotenv file.  Only an explicit path is accepted."""
    p = Path(path)
    if not p.is_file():
        raise FeishuOnlineError(
            f"env file not found: {p}",
            stage="config",
            reason="env_file_missing",
            hint="通过显式参数/env_file 传入存在的凭据文件，或直接设置环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET",
        )
    out: dict[str, str] = {}
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise FeishuOnlineError(
            f"env file unreadable: {p}: {exc.__class__.__name__}",
            stage="config",
            reason="env_file_unreadable",
            hint="检查凭据文件读取权限与编码",
        ) from None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            out[key] = value
    return out


@dataclass
class FeishuConfig:
    """Explicit connection settings.  ``app_secret`` is never shown in repr."""

    app_id: str
    app_secret: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    timeout: float = 30.0
    max_retries: int = 3
    backoff_base: float = 0.5
    backoff_max: float = 8.0
    jitter_ratio: float = 0.1

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return (
            f"FeishuConfig(app_id={self.app_id!r}, app_secret='***', base_url={self.base_url!r}, "
            f"timeout={self.timeout}, max_retries={self.max_retries})"
        )

    def __post_init__(self) -> None:
        for name in ("app_id", "app_secret"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise FeishuOnlineError(
                    f"missing credential: {name}",
                    stage="config",
                    reason="missing_credentials",
                    hint="设置 FEISHU_APP_ID / FEISHU_APP_SECRET 或传入 FeishuConfig(app_id=..., app_secret=...)",
                )
        if self.timeout <= 0:
            raise FeishuOnlineError(
                "timeout must be > 0", stage="config", reason="invalid_timeout",
                hint="设置正的 FEISHU_TIMEOUT_SECONDS",
            )
        if self.max_retries < 0:
            raise FeishuOnlineError(
                "max_retries must be >= 0", stage="config", reason="invalid_max_retries",
                hint="设置非负整数 FEISHU_MAX_RETRIES",
            )
        self.base_url = (self.base_url or DEFAULT_BASE_URL).rstrip("/")

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        env_file: str | Path | None = None,
    ) -> "FeishuConfig":
        return config_from_env(env=env, env_file=env_file)


def _env_number(env: Mapping[str, str], key: str, cast: Callable[[str], Any], default: Any) -> Any:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return cast(str(raw).strip())
    except (TypeError, ValueError):
        raise FeishuOnlineError(
            f"invalid numeric env var: {key}",
            stage="config",
            reason="invalid_config_value",
            hint=f"{key} 需为数字；留空使用默认值",
        ) from None


def config_from_env(
    env: Mapping[str, str] | None = None,
    *,
    env_file: str | Path | None = None,
) -> FeishuConfig:
    """Build config from explicit env mapping / process env / optional dotenv file."""
    merged: dict[str, str] = {}
    if env_file is not None:
        merged.update(load_env_file(env_file))
    source = os.environ if env is None else env
    for key, value in source.items():
        if value is not None and str(value) != "":
            merged[str(key)] = str(value)
    missing = [k for k in (ENV_APP_ID, ENV_APP_SECRET) if not merged.get(k, "").strip()]
    if missing:
        raise FeishuOnlineError(
            "missing credential env vars: " + ", ".join(missing),
            stage="config",
            reason="missing_credentials",
            hint="设置 FEISHU_APP_ID / FEISHU_APP_SECRET（或通过 env_file 显式传入凭据文件）",
        )
    return FeishuConfig(
        app_id=merged[ENV_APP_ID].strip(),
        app_secret=merged[ENV_APP_SECRET].strip(),
        base_url=(merged.get(ENV_BASE_URL) or DEFAULT_BASE_URL).strip(),
        timeout=_env_number(merged, ENV_TIMEOUT, float, 30.0),
        max_retries=_env_number(merged, ENV_MAX_RETRIES, int, 3),
        backoff_base=_env_number(merged, ENV_BACKOFF_BASE, float, 0.5),
        backoff_max=_env_number(merged, ENV_BACKOFF_MAX, float, 8.0),
    )


# ---------------------------------------------------------------------------
# Transport helpers
# ---------------------------------------------------------------------------


def _urllib_transport(
    method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https base URL
            return int(resp.status), {k: v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:  # pragma: no cover - defensive
            raw = b""
        hdrs = {k: v for k, v in (exc.headers.items() if exc.headers else [])}
        return int(exc.code), hdrs, raw


def _parse_json_body(raw: bytes | str | None) -> tuple[Any, str | None]:
    if raw is None:
        return None, "empty body"
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = str(raw)
    if not text.strip():
        return None, "empty body"
    try:
        return json.loads(text), None
    except Exception as exc:  # noqa: BLE001
        return None, f"{exc.__class__.__name__}: {text[:120]}"


def _encode_multipart(
    fields: Mapping[str, str], files: list[tuple[str, str, bytes, str]]
) -> tuple[bytes, str]:
    boundary = "----flowexpert" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode(
                "utf-8"
            )
        )
    for field_name, filename, content, content_type in files:
        safe_name = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
                f'filename="{safe_name}"\r\nContent-Type: {content_type}\r\n\r\n'
            ).encode("utf-8")
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class FeishuClient:
    """Low-level HTTP client with tenant token cache, retries and error mapping.

    ``transport`` is injectable for offline unit tests:
    ``(method, url, headers, data, timeout) -> (http_status, headers, body_bytes)``.
    """

    def __init__(
        self,
        config: FeishuConfig,
        *,
        transport: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
        sleep: Callable[[float], None] | None = None,
        jitter_fn: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self._transport = transport or _urllib_transport
        self._sleep = sleep or time.sleep
        self._jitter_fn = jitter_fn or random.random
        self._clock = clock or time.monotonic
        self._tenant_token: str | None = None
        self._token_expires_at: float = 0.0

    # -- redaction ---------------------------------------------------------
    def redact(self, text: Any) -> str:
        s = "" if text is None else str(text)
        for secret in (self.config.app_secret, self._tenant_token):
            if secret:
                s = s.replace(secret, "***")
        return s[:600]

    def invalidate_token(self) -> None:
        self._tenant_token = None
        self._token_expires_at = 0.0

    # -- errors ------------------------------------------------------------
    def _transport_error(self, exc: Exception, method: str, path: str) -> FeishuOnlineError:
        reason = getattr(exc, "reason", None)
        cause = reason if isinstance(exc, urllib.error.URLError) and reason is not None else exc
        if isinstance(cause, (socket.timeout, TimeoutError)) or "timed out" in str(exc).lower():
            return FeishuOnlineError(
                f"{method} {path}: request timed out",
                stage="transport", reason="timeout", retryable=True,
                hint="请求超时：网络或飞书服务较慢，客户端已按退避重试；仍失败请检查网络/代理后重试",
                method=method, path=path,
            )
        if isinstance(exc, (urllib.error.URLError, OSError)):
            return FeishuOnlineError(
                f"{method} {path}: network error ({exc.__class__.__name__})",
                stage="transport", reason="network_error", retryable=True,
                hint="网络不可达或被代理拦截：检查 DNS/代理与出网策略后重试",
                method=method, path=path,
            )
        return FeishuOnlineError(
            f"{method} {path}: transport error ({exc.__class__.__name__})",
            stage="transport", reason="transport_error", retryable=False,
            hint="传输层异常：检查 transport 实现与请求参数",
            method=method, path=path,
        )

    def _classify_response(
        self,
        status: int,
        payload: Any,
        raw: bytes | str | None,
        *,
        method: str,
        path: str,
        what: str,
        parse_error: str | None,
    ) -> FeishuOnlineError:
        code = payload.get("code") if isinstance(payload, dict) else None
        msg_raw = payload.get("msg") if isinstance(payload, dict) and payload.get("msg") is not None else ""
        if not msg_raw and raw:
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            msg_raw = text[:200]
        msg = self.redact(msg_raw)
        lowered = msg.lower()
        stage, reason, retryable = "api", "api_error", False
        hint = "飞书接口返回业务错误：按 code/msg 修正请求参数或资源状态"
        if what == "tenant_access_token":
            stage, reason = "auth", "token_request_failed"
            hint = "核对 FEISHU_APP_ID / FEISHU_APP_SECRET、应用启用状态与租户授权后重试"
        elif code in AUTH_EXPIRED_CODES or status == 401:
            stage, reason = "auth", "unauthorized"
            hint = "访问凭证无效/过期或缺少授权：客户端会刷新 token 重试；仍失败请核对应用凭据与文档协作者权限"
        elif status == 429 or code in RATE_LIMIT_CODES:
            stage, reason, retryable = "rate_limit", "rate_limited", True
            hint = "飞书接口限流：降低并发或稍后重试（客户端已按指数退避重试）"
        elif status == 403 or "permission" in lowered or "forbidden" in lowered or "权限" in msg:
            stage, reason = "permission", "permission_denied"
            hint = "缺少资源权限：把应用/用户加入文档或表格协作者，并核对应用 scope"
        elif status == 404 or "not found" in lowered or "not_found" in lowered or "不存在" in lowered:
            stage, reason = "not_found", "not_found"
            hint = "资源或接口不存在：核对文档/表格 token、sheet_id 与 API 路径"
        elif code == RATE_LIMIT_RANGE_CODE:
            stage, reason = "api", "range_exceeds_grid"
            hint = "查询范围超出页签 grid 行列上限：按实际 column_count/row_count 构造范围（含列数上限）"
        elif status >= 500:
            stage, reason, retryable = "transport", f"http_{status}", True
            hint = "飞书服务端错误：客户端已重试；仍失败请稍后再试或检查飞书服务状态"
        elif code is not None and code != 0:
            stage, reason = "api", "api_error"
            hint = "飞书接口返回业务错误：按 code/msg 修正请求参数或资源状态"
        else:
            if not (200 <= status < 300):
                stage, reason = "transport", f"http_{status}"
                hint = "HTTP 请求失败：核对路径、权限与请求体"
            else:
                stage, reason = "protocol", "invalid_response"
                hint = "接口响应不是预期 JSON：检查网关/代理或 API 版本；parse=" + (parse_error or "")
        message = f"{what}: HTTP {status} code={code} msg={msg}"
        return FeishuOnlineError(
            self.redact(message),
            stage=stage, reason=reason, hint=hint, retryable=retryable,
            http_status=status, api_code=code if isinstance(code, int) else None,
            method=method, path=path,
        )

    # -- retry/backoff -----------------------------------------------------
    def _backoff_delay(self, retry_index: int) -> float:
        cfg = self.config
        delay = min(cfg.backoff_max, cfg.backoff_base * (2 ** retry_index))
        jitter = max(0.0, float(self._jitter_fn())) * cfg.jitter_ratio * delay
        return delay + jitter

    # -- token -------------------------------------------------------------
    def tenant_token(self, *, force_refresh: bool = False) -> str:
        cfg = self.config
        now = self._clock()
        if not force_refresh and self._tenant_token and now < self._token_expires_at:
            return self._tenant_token
        payload = self.call(
            "POST", "/auth/v3/tenant_access_token/internal",
            body={"app_id": cfg.app_id, "app_secret": cfg.app_secret},
            auth=False, what="tenant_access_token",
        )
        token = payload.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise FeishuOnlineError(
                "tenant_access_token missing in auth response",
                stage="auth", reason="token_missing",
                hint="核对 FEISHU_APP_ID / FEISHU_APP_SECRET 与租户应用状态",
            )
        try:
            expire = int(payload.get("expire") or 7200)
        except (TypeError, ValueError):
            expire = 7200
        self._tenant_token = token
        self._token_expires_at = now + max(60, expire - 120)
        return token

    # -- core call ---------------------------------------------------------
    def call(
        self,
        method: str,
        path: str,
        *,
        body: Any = _UNSET,
        raw_body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        auth: bool = True,
        timeout: float | None = None,
        allow_codes: tuple[int, ...] = (),
        what: str | None = None,
    ) -> dict[str, Any]:
        """Perform one API call, retrying transient errors and expired tokens.

        Returns the decoded JSON envelope (``code == 0`` or an allowed code).
        """
        cfg = self.config
        method = method.upper()
        label = what or f"{method} {path}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                path = path + ("&" if "?" in path else "?") + query
        url = cfg.base_url + path

        token_refresh_used = False
        retries_used = 0
        while True:
            req_headers: dict[str, str] = {"Accept": "application/json"}
            if headers:
                req_headers.update({str(k): str(v) for k, v in headers.items()})
            data: bytes | None = None
            if body is not _UNSET:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req_headers["Content-Type"] = "application/json; charset=utf-8"
            elif raw_body is not None:
                data = raw_body
            if auth:
                try:
                    token = self.tenant_token()
                except FeishuOnlineError:
                    raise
                req_headers["Authorization"] = "Bearer " + token
            try:
                status, _resp_headers, raw = self._transport(
                    method, url, req_headers, data, float(timeout or cfg.timeout)
                )
            except Exception as exc:  # noqa: BLE001 - classified below
                err = self._transport_error(exc, method, path)
                if err.retryable and retries_used < cfg.max_retries:
                    self._sleep(self._backoff_delay(retries_used))
                    retries_used += 1
                    continue
                raise err from None

            payload, parse_error = _parse_json_body(raw)
            code = payload.get("code") if isinstance(payload, dict) else None
            if 200 <= status < 300 and isinstance(payload, dict) and code in (0, None):
                if code is None and "tenant_access_token" not in payload and payload:
                    # Feishu always returns code; tolerate code-less 2xx only for auth payloads.
                    pass
                return payload
            if code in allow_codes:
                return payload  # type: ignore[return-value]
            if auth and not token_refresh_used and (code in AUTH_EXPIRED_CODES or status == 401):
                token_refresh_used = True
                self.invalidate_token()
                continue
            err = self._classify_response(
                status, payload, raw, method=method, path=path, what=label, parse_error=parse_error
            )
            if code in TRANSIENT_API_CODES:
                err.retryable = True
            if err.retryable and retries_used < cfg.max_retries:
                self._sleep(self._backoff_delay(retries_used))
                retries_used += 1
                continue
            raise err

    def post_multipart(
        self,
        path: str,
        *,
        fields: Mapping[str, str],
        files: list[tuple[str, str, bytes, str]],
        timeout: float | None = None,
        what: str | None = None,
    ) -> dict[str, Any]:
        body, content_type = _encode_multipart(fields, files)
        payload = self.call(
            "POST", path, raw_body=body, headers={"Content-Type": content_type},
            timeout=timeout, what=what or "upload media",
        )
        return payload

    def api_data(
        self,
        method: str,
        path: str,
        *,
        body: Any = _UNSET,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        allow_codes: tuple[int, ...] = (),
        what: str | None = None,
    ) -> dict[str, Any]:
        payload = self.call(
            method, path, body=body, params=params, timeout=timeout,
            allow_codes=allow_codes, what=what or f"{method} {path}",
        )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Document block helpers (product-owned; no mvp_flow import)
# ---------------------------------------------------------------------------

TEXT_BLOCK_TYPES = frozenset({2, 12, 13, 14, 15, 16, 17, 18, 19})
_TXT_KEYS = (
    "text", "heading1", "heading2", "heading3", "heading4", "heading5", "heading6",
    "heading7", "heading8", "heading9", "bullet", "ordered", "quote", "code", "callout", "todo",
)
_TEXT_BLOCK_TYPES = TEXT_BLOCK_TYPES | frozenset(range(3, 12))


def block_text(block: Mapping[str, Any] | None) -> str:
    """Extract plain text from a Feishu docx block (text-like keys only)."""
    if not isinstance(block, Mapping):
        return ""
    for key in _TXT_KEYS:
        value = block.get(key)
        if isinstance(value, Mapping) and value.get("elements"):
            return "".join(
                str((el.get("text_run") or {}).get("content", ""))
                for el in value.get("elements") or []
                if isinstance(el, Mapping)
            )
    return ""


def blocks_by_id(items: list[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    return {str(b.get("block_id")): b for b in items if isinstance(b, Mapping) and b.get("block_id")}


def _q(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


# ---------------------------------------------------------------------------
# Adapter: productized online port
# ---------------------------------------------------------------------------


class FeishuOnlineAdapter:
    """High-level Feishu adapter used by SchemaGuard / Projector / ReadbackVerifier.

    The method set is intentionally minimal and duck-type fakeable for tests.
    """

    # Documented capability flags for SchemaGuard coverage reporting.
    CAPABILITIES = {
        "column_widths_read": False,
        "doc_revision": True,
        "sheets_frozen": True,
        "sheets_merges": True,
        "sheets_dv": True,
    }

    def __init__(self, config: FeishuConfig | None = None, *, client: FeishuClient | None = None) -> None:
        if client is not None:
            self.client = client
        else:
            self.client = FeishuClient(config if config is not None else config_from_env())

    # -- doc reads ---------------------------------------------------------
    def get_doc_meta(self, doc_token: str) -> dict[str, Any]:
        data = self.client.api_data("GET", f"/docx/v1/documents/{_q(doc_token)}", what="get doc meta")
        doc = data.get("document")
        if not isinstance(doc, dict):
            raise FeishuOnlineError(
                "document metadata missing in response", stage="protocol", reason="invalid_response",
                hint="核对 docx token 与接口版本；响应缺少 data.document",
            )
        return {
            "document_id": doc.get("document_id") or doc_token,
            "title": doc.get("title") or "",
            "revision_id": doc.get("revision_id"),
        }

    def list_doc_blocks(self, doc_token: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(80):
            params: dict[str, Any] = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            data = self.client.api_data(
                "GET", f"/docx/v1/documents/{_q(doc_token)}/blocks", params=params, what="list doc blocks",
            )
            page_items = data.get("items") or []
            if not isinstance(page_items, list):
                raise FeishuOnlineError(
                    "blocks items is not a list", stage="protocol", reason="invalid_response",
                    hint="核对 docx blocks 接口响应结构",
                )
            items.extend(page_items)
            if not data.get("has_more"):
                return items
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise FeishuOnlineError(
                    "blocks pagination has_more=true without page_token", stage="protocol",
                    reason="pagination_token_missing",
                    hint="分页不完整：拒绝静默截断，请检查接口响应后重试",
                )
        raise FeishuOnlineError(
            "doc blocks pagination exceeded 80 pages", stage="protocol", reason="pagination_limit",
            hint="文档块数量异常或分页 token 未推进；核对文档/接口",
        )

    def get_doc_raw_content(self, doc_token: str) -> str:
        data = self.client.api_data(
            "GET", f"/docx/v1/documents/{_q(doc_token)}/raw_content", what="doc raw content",
        )
        content = data.get("content")
        return "" if content is None else str(content)

    # -- sheet reads -------------------------------------------------------
    def get_spreadsheet_info(self, sheet_token: str) -> dict[str, Any]:
        data = self.client.api_data(
            "GET", f"/sheets/v3/spreadsheets/{_q(sheet_token)}", what="get spreadsheet info",
        )
        info = data.get("spreadsheet")
        if not isinstance(info, dict):
            raise FeishuOnlineError(
                "spreadsheet info missing in response", stage="protocol", reason="invalid_response",
                hint="核对 spreadsheet token 与接口版本；响应缺少 data.spreadsheet",
            )
        return {
            "title": info.get("title") or "",
            "token": info.get("token") or sheet_token,
            "url": info.get("url") or "",
        }

    def get_sheets(self, sheet_token: str) -> list[dict[str, Any]]:
        data = self.client.api_data(
            "GET", f"/sheets/v3/spreadsheets/{_q(sheet_token)}/sheets/query", what="sheets query",
        )
        sheets = data.get("sheets")
        if sheets is None:
            return []
        if not isinstance(sheets, list):
            raise FeishuOnlineError(
                "sheets is not a list", stage="protocol", reason="invalid_response",
                hint="核对 sheets query 接口响应结构",
            )
        return sheets

    def get_sheet_merges(self, sheet_token: str, sheet_id: str) -> list[Any]:
        """Read merged ranges of one sheet (v3 single-sheet query returns merges)."""
        data = self.client.api_data(
            "GET", f"/sheets/v3/spreadsheets/{_q(sheet_token)}/sheets/{_q(sheet_id)}",
            what="get sheet merges",
        )
        sh = data.get("sheet") if isinstance(data, dict) else None
        if isinstance(sh, dict):
            return list(sh.get("merges") or [])
        return list((data or {}).get("merges") or []) if isinstance(data, dict) else []

    def get_values(self, sheet_token: str, sheet_id: str, rng: str) -> list[list[Any]]:
        path = f"/sheets/v2/spreadsheets/{_q(sheet_token)}/values/{_q(sheet_id + '!' + rng)}"
        data = self.client.api_data("GET", path, what="get values")
        value_range = data.get("valueRange")
        if not isinstance(value_range, dict):
            raise FeishuOnlineError(
                f"valueRange missing for {sheet_id}!{rng}", stage="protocol", reason="invalid_response",
                hint="核对 range 格式 sheetId!A1:B2 与接口版本",
            )
        values = value_range.get("values")
        if values is None:
            return []
        if not isinstance(values, list):
            raise FeishuOnlineError(
                "values is not a list", stage="protocol", reason="invalid_response",
                hint="核对 values 接口响应结构",
            )
        return values

    def get_data_validations(self, sheet_token: str, sheet_id: str, rng: str) -> list[dict[str, Any]]:
        data = self.client.api_data(
            "GET", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/dataValidation",
            params={"range": f"{sheet_id}!{rng}"}, what="dataValidation",
        )
        dvs = data.get("dataValidations") or []
        if not isinstance(dvs, list):
            raise FeishuOnlineError(
                "dataValidations is not a list", stage="protocol", reason="invalid_response",
                hint="核对 dataValidation 接口响应结构",
            )
        return dvs

    def update_data_validation(self, sheet_token: str, sheet_id: str, ranges: list[str],
                               data_validation: Mapping[str, Any], *, dv_type: str = "list") -> dict[str, Any]:
        """Create/update one list data-validation group for one sheet.

        Each call carries its own ranges + validation payload; distinct option
        groups must be sent as separate calls (Feishu PUT takes one payload per
        request).  Callers must read back ALL groups afterwards: a later call
        must never silently erase an earlier one.  Date DV is template-inherited
        read-only (the PUT endpoint rejects ``date`` with code 90204); an
        explicit date write fails closed instead of sending an invalid request.
        """
        rngs = [str(r).strip() for r in (ranges or []) if str(r).strip()]
        if not rngs:
            raise FeishuOnlineError(
                "data validation ranges must not be empty", stage="argument",
                reason="empty_ranges", hint="至少提供一个 A1 范围，如 G2:G104",
            )
        typ = str(dv_type or "list").strip().lower()
        if typ == "date":
            raise FeishuOnlineError(
                "date data validation is a read-only template inherited control; "
                "Feishu PUT dataValidation only accepts list (observed code=90204 for date)",
                stage="argument", reason="date_dv_update_unsupported",
                hint="保留模板副本已有日期DV；若缺失需由模板继承/导入副本修复，禁止用 list PUT 改写",
            )
        if typ != "list":
            raise FeishuOnlineError(
                f"unsupported dataValidationType: {dv_type!r}", stage="argument",
                reason="unsupported_data_validation_type",
                hint="仅支持 list 下拉数据验证写入；date 由模板继承保留",
            )
        payload = dict(data_validation or {})
        if typ == "list":
            cond = payload.get("conditionValues")
            if not isinstance(cond, list) or not cond or any(
                    not isinstance(v, str) or not v.strip() or "," in v for v in cond):
                raise FeishuOnlineError(
                    f"list validation requires non-empty conditionValues without commas: {cond!r}",
                    stage="argument", reason="invalid_condition_values",
                    hint="提供模板选项列表，如 ['文本','日期','数字']",
                )
            opts = payload.get("options")
            payload = {"conditionValues": list(cond), "options": dict(opts) if isinstance(opts, Mapping) else {}}
        body = {
            "ranges": [r if "!" in r else f"{sheet_id}!{r}" for r in rngs],
            "dataValidationType": typ,
            "dataValidation": payload,
        }
        return self.client.call(
            "PUT", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/dataValidation/{_q(sheet_id)}",
            body=body,
        )

    def get_column_widths(self, sheet_token: str, sheet_id: str) -> dict[str, Any]:
        """Column widths are not readable through the public Open API.

        The Sheets Open API exposes ``PUT /sheets/v2/spreadsheets/:token/dimension_range``
        (fixedSize/visible) but no GET counterpart: probes on 2026-12-18 of
        v3/v2 ``dimension_range`` and ``dimension`` GET endpoints returned HTTP 404.
        We therefore report ``unreadable`` explicitly instead of claiming coverage.
        """
        return {
            "status": "unreadable",
            "reason": "api_not_available",
            "detail": (
                "Feishu Sheets Open API has no documented GET for column widths "
                "(PUT /sheets/v2/spreadsheets/:token/dimension_range exists; GET dimension_range -> HTTP 404)"
            ),
            "hint": "若需保护列宽，请导出/截图或在模板基线中人工登记；SchemaGuard 会将其标为 unreadable",
        }

    # -- writes: drive -----------------------------------------------------
    def create_folder(self, name: str, parent_token: str) -> dict[str, Any]:
        """Create a folder under an explicit parent.  Never falls back to root."""
        if not parent_token or not str(parent_token).strip():
            raise FeishuOnlineError(
                "parent folder token is required (no implicit fallback to root folder)",
                stage="argument", reason="parent_folder_required",
                hint="显式传入父文件夹 token；产品禁止 create_folder 失败后静默回退到应用根目录",
            )
        if not name or not str(name).strip():
            raise FeishuOnlineError(
                "folder name is required", stage="argument", reason="folder_name_required",
                hint="提供非空文件夹名称",
            )
        payload = self.client.call(
            "POST", "/drive/v1/files/create_folder",
            body={"name": name, "folder_token": parent_token},
            what="create folder",
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise FeishuOnlineError(
                "create folder response returned no token", stage="protocol", reason="invalid_response",
                hint="飞书未返回新文件夹 token；不静默回退到根目录",
            )
        url = data.get("url")
        return {
            "token": token,
            "url": url if isinstance(url, str) and url else "",
            "fallback": False,
        }

    def copy_file(self, src_token: str, kind: str, name: str, folder_token: str) -> dict[str, Any]:
        """Copy a drive file into an explicit target folder.  Never falls back to root.

        Official endpoint: ``POST /drive/v1/files/:file_token/copy`` with body
        ``{"name", "folder_token", "type"}``; response carries ``data.file``
        (token/url/parent_token/...).
        """
        if not folder_token or not str(folder_token).strip():
            raise FeishuOnlineError(
                "target folder token is required (no implicit fallback to root folder)",
                stage="argument", reason="parent_folder_required",
                hint="显式传入目标文件夹 token；产品禁止 copy_file 失败后静默回退到应用根目录",
            )
        if not src_token or not str(src_token).strip():
            raise FeishuOnlineError(
                "source file token is required", stage="argument", reason="source_token_required",
                hint="提供要复制的源文件 token（只读源，不修改原件）",
            )
        if not kind or not str(kind).strip():
            raise FeishuOnlineError(
                "file type is required", stage="argument", reason="file_type_required",
                hint="提供飞书云文档类型，如 sheet / docx / bitable / file",
            )
        if not name or not str(name).strip():
            raise FeishuOnlineError(
                "copy name is required", stage="argument", reason="folder_name_required",
                hint="提供非空的新副本名称",
            )
        payload = self.client.call(
            "POST", f"/drive/v1/files/{_q(src_token)}/copy",
            body={"name": name, "folder_token": folder_token, "type": kind},
            what="copy file",
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        file_obj = data.get("file") if isinstance(data, dict) else None
        token = file_obj.get("token") if isinstance(file_obj, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise FeishuOnlineError(
                "copy file response returned no file token", stage="protocol", reason="invalid_response",
                hint="飞书未返回新副本 token；不静默回退到根目录，也不修改源文件",
            )
        url = file_obj.get("url")
        return {
            "token": token,
            "url": url if isinstance(url, str) and url else "",
            "name": file_obj.get("name") if isinstance(file_obj.get("name"), str) else name,
            "type": file_obj.get("type") if isinstance(file_obj.get("type"), str) else kind,
            "parent_token": (
                file_obj.get("parent_token")
                if isinstance(file_obj.get("parent_token"), str) and file_obj.get("parent_token")
                else folder_token
            ),
            "fallback": False,
        }

    # -- writes: sheets ----------------------------------------------------
    def batch_update_values(self, sheet_token: str, ranges: list[tuple[str, list[list[Any]]]]) -> dict[str, Any]:
        if not ranges:
            raise FeishuOnlineError(
                "ranges must not be empty", stage="argument", reason="empty_ranges",
                hint="至少提供一个 (range, values) 项",
            )
        body = {"valueRanges": [{"range": rng, "values": values} for rng, values in ranges]}
        return self.client.api_data(
            "POST", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/values_batch_update",
            body=body, timeout=60, what="values_batch_update",
        )

    def merge_cells(self, sheet_token: str, rng: str, merge_type: str = "MERGE_ALL") -> dict[str, Any]:
        return self.client.api_data(
            "POST", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/merge_cells",
            body={"range": rng, "mergeType": merge_type}, what="merge cells",
        )

    def unmerge_cells(self, sheet_token: str, rng: str) -> dict[str, Any]:
        payload = self.client.call(
            "POST", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/unmerge_cells",
            body={"range": rng}, allow_codes=(ALREADY_UNMERGED_CODE,), what="unmerge cells",
        )
        data = payload.get("data")
        if payload.get("code") == ALREADY_UNMERGED_CODE:
            return {"code": payload.get("code"), "already_unmerged": True}
        return data if isinstance(data, dict) else {}

    # -- writes: sheets layout / style (Round17 support formatting) ---------
    @staticmethod
    def _envelope(payload: Mapping[str, Any]) -> dict[str, Any]:
        """Return a compact receipt that keeps the real API ``code``/``msg``."""
        return {
            "code": payload.get("code"),
            "msg": payload.get("msg") or "",
            "data": payload.get("data") if isinstance(payload.get("data"), dict) else {},
        }

    def set_column_width(
        self, sheet_token: str, sheet_id: str, start_column: int, end_column: int, pixel_size: int,
    ) -> dict[str, Any]:
        """Set a 1-based inclusive column range width via ``dimension_range``.

        Feishu exposes no GET for column widths; the receipt (``code``/``msg``/
        ``data``) is the write acknowledgement.  ``fixedSize`` is sent together
        with ``pixelSize`` because the API returns code 0 without applying the
        width when only ``pixelSize`` is present (legacy field finding).
        """
        start, end, px = int(start_column), int(end_column), int(pixel_size)
        if start < 1 or end < start or px <= 0:
            raise FeishuOnlineError(
                f"invalid column width range: start={start} end={end} px={px}",
                stage="argument", reason="invalid_column_range",
                hint="列号从 1 开始且 end>=start；pixel_size 为正整数",
            )
        payload = self.client.call(
            "PUT", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/dimension_range",
            body={
                "dimension": {
                    "sheetId": sheet_id, "majorDimension": "COLUMNS",
                    "startIndex": start, "endIndex": end,
                },
                "dimensionProperties": {"visible": True, "pixelSize": px, "fixedSize": px},
            },
            what="set column width",
        )
        return self._envelope(payload)

    def set_row_height(self, sheet_token: str, sheet_id: str, start_row: int, end_row: int,
                       pixel_size: int) -> dict[str, Any]:
        """Set 1-based inclusive ROWS height (used for content-adaptive BI row heights)."""
        start, end, px = int(start_row), int(end_row), int(pixel_size)
        if start < 1 or end < start or px <= 0:
            raise FeishuOnlineError(
                "invalid row height range", stage="argument", reason="invalid_row_range",
                hint="行号从1开始且 end>=start；pixel_size 为正整数",
            )
        # Export readback proved Feishu ROWS fixedSize arrives in xlsx as
        # px*25/42 pt (screen px target is px*0.75pt). Scale by 1.26 so the
        # real displayed/exported row height matches the adaptive pixel height.
        api_px = max(1, int(round(px * 1.26)))
        payload = self.client.call(
            "PUT", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/dimension_range",
            body={
                "dimension": {"sheetId": sheet_id, "majorDimension": "ROWS",
                              "startIndex": start, "endIndex": end},
                # Official v2 doc: for ROWS use visible + fixedSize (px) only;
                # sending the undocumented pixelSize for rows returns code0 but
                # does not change the displayed row height.
                "dimensionProperties": {"visible": True, "fixedSize": api_px},
            },
            what="set row height",
        )
        return self._envelope(payload)

    def set_cell_style(
        self, sheet_token: str, sheet_id: str, rng: str, style: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Append cell style properties (e.g. ``{"wrap": 2}``) via ``PUT /style``.

        ``appendStyle`` keeps existing properties and only applies the provided
        ones.  The response carries ``data.updates.updatedCells``; callers must
        check it is > 0 because code 0 alone does not prove the style landed.
        """
        if not rng or not isinstance(style, Mapping) or not style:
            raise FeishuOnlineError(
                "style range and style are required", stage="argument", reason="empty_style_request",
                hint="提供 A1 范围与至少一个样式属性，如 {'wrap': 2}",
            )
        payload = self.client.call(
            "PUT", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/style",
            body={"appendStyle": {"range": f"{sheet_id}!{rng}", "style": dict(style)}},
            what="set cell style",
        )
        return self._envelope(payload)

    def _sheet_ai(self, sheet_token: str, tool: str, tool_input: Mapping[str, Any],
                  *, write: bool) -> tuple[dict[str, Any], Any]:
        """Call the official sheet_ai One-OpenAPI tool bridge.

        The legacy ``/sheets/v2/.../style`` endpoint has no ``wrap`` field and
        its alignment enums differ from the current sheet_ai vocabulary.  The
        sheet_ai tools (also used by the official lark-cli) expose true
        ``word_wrap`` / flat font / alignment / border styles plus
        ``get_cell_ranges`` style readback and ``get_sheet_structure`` size
        readback.  Fail closed on non-zero API codes or malformed output.
        """
        kind = "invoke_write" if write else "invoke_read"
        payload = self.client.call(
            "POST",
            f"/sheet_ai/v2/spreadsheets/{_q(sheet_token)}/tools/{kind}",
            body={"tool_name": tool, "input": json.dumps(dict(tool_input), ensure_ascii=False)},
            what=f"sheet_ai {tool}",
        )
        if not isinstance(payload, Mapping):
            raise FeishuOnlineError(
                f"sheet_ai {tool} returned a non-object response",
                stage="response", reason="invalid_sheet_ai_response",
                hint="核对飞书开放接口返回结构与权限",
            )
        code = payload.get("code")
        if code not in (0, None):
            raise FeishuOnlineError(
                f"sheet_ai {tool} failed: code={code} msg={payload.get('msg')}",
                stage="response", reason="sheet_ai_error",
                hint="核对应用是否开通电子表格/云文档权限、参数是否符合 sheet_ai 工具契约",
            )
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        out: Any = data.get("output")
        if isinstance(out, str):
            try:
                out = json.loads(out)
            except Exception as exc:  # noqa: BLE001
                raise FeishuOnlineError(
                    f"sheet_ai {tool} output is not valid JSON: {exc}",
                    stage="response", reason="invalid_sheet_ai_output",
                ) from exc
        if not isinstance(out, Mapping):
            raise FeishuOnlineError(
                f"sheet_ai {tool} returned no structured output",
                stage="response", reason="empty_sheet_ai_output",
            )
        return dict(payload), out

    def set_cell_range_format(
        self, sheet_token: str, sheet_id: str, rng: str,
        cells: list[list[Mapping[str, Any]]],
    ) -> dict[str, Any]:
        """Apply true flat cell styles/borders via sheet_ai set_cell_range."""
        payload, out = self._sheet_ai(
            sheet_token, "set_cell_range",
            {"excel_id": sheet_token, "sheet_id": sheet_id, "range": rng, "cells": cells},
            write=True,
        )
        return {"code": payload.get("code", 0), "msg": payload.get("msg"), "data": dict(out),
                "raw": payload}

    def get_cell_range_styles(
        self, sheet_token: str, sheet_id: str, rng: str, *,
        cell_limit: int = 20000, max_chars: int = 2_000_000,
    ) -> dict[str, Any]:
        """Read cell values + true styles/borders (word_wrap etc.) back."""
        _payload, out = self._sheet_ai(
            sheet_token, "get_cell_ranges",
            {"excel_id": sheet_token, "sheet_id": sheet_id, "ranges": [rng],
             "include_styles": True, "cell_limit": int(cell_limit),
             "max_chars": int(max_chars)},
            write=False,
        )
        return dict(out)

    def get_sheet_structure(
        self, sheet_token: str, sheet_id: str, *,
        rng: str | None = None, info_type: str = "row_heights_column_widths",
    ) -> dict[str, Any]:
        """Read row heights / column widths / freeze metadata for a sheet."""
        tool_input: dict[str, Any] = {
            "excel_id": sheet_token, "sheet_id": sheet_id, "info_type": info_type,
        }
        if rng:
            tool_input["range"] = rng
        _payload, out = self._sheet_ai(sheet_token, "get_sheet_structure", tool_input, write=False)
        return dict(out)

    def update_sheet_properties(
        self, sheet_token: str, sheet_id: str, properties: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Update sheet properties (frozen row/column counts) via sheets_batch_update."""
        body_props = {"sheetId": sheet_id}
        body_props.update(dict(properties))
        payload = self.client.call(
            "POST", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/sheets_batch_update",
            body={"requests": [{"updateSheet": {"properties": body_props}}]},
            what="update sheet properties",
        )
        return self._envelope(payload)

    def delete_dimension(
        self, sheet_token: str, sheet_id: str, major_dimension: str, start_index: int, end_index: int,
    ) -> dict[str, Any]:
        """Delete a 1-based inclusive ROWS/COLUMNS dimension range."""
        major = str(major_dimension or "").upper()
        start, end = int(start_index), int(end_index)
        if major not in ("ROWS", "COLUMNS") or start < 1 or end < start:
            raise FeishuOnlineError(
                f"invalid dimension delete: major={major!r} start={start} end={end}",
                stage="argument", reason="invalid_dimension_range",
                hint="majorDimension 取 ROWS/COLUMNS；startIndex/endIndex 为 1-based 闭区间",
            )
        payload = self.client.call(
            "DELETE", f"/sheets/v2/spreadsheets/{_q(sheet_token)}/dimension_range",
            body={"dimension": {
                "sheetId": sheet_id, "majorDimension": major,
                "startIndex": start, "endIndex": end,
            }},
            what="delete dimension range",
        )
        return self._envelope(payload)

    # -- writes: doc -------------------------------------------------------
    def _patch_block(self, doc_token: str, block_id: str, body: dict[str, Any], what: str) -> dict[str, Any]:
        return self.client.api_data(
            "PATCH", f"/docx/v1/documents/{_q(doc_token)}/blocks/{_q(block_id)}", body=body, what=what,
        )

    def patch_block_text(self, doc_token: str, block_id: str, text: str) -> dict[str, Any]:
        body = {"update_text_elements": {"elements": [{"text_run": {"content": text}}]}}
        return self._patch_block(doc_token, block_id, body, "patch block text")

    def insert_table_row(self, doc_token: str, table_block_id: str, row_index: int) -> dict[str, Any]:
        idx = int(row_index)
        # Feishu docx uses -1 for "append after the last row"; passing the row
        # count (the planner's neutral tail index) returns 404/1770002.
        # Resolve current row_size so middle inserts keep their exact index.
        if idx >= 0:
            for block in self.list_doc_blocks(doc_token):
                if str(block.get("block_id") or "") == str(table_block_id):
                    rs = ((block.get("table") or {}).get("property") or {}).get("row_size")
                    if isinstance(rs, int) and idx >= rs:
                        idx = -1
                    break
        body = {"insert_table_row": {"row_index": idx}}
        return self._patch_block(doc_token, table_block_id, body, "insert table row")

    def delete_table_rows(self, doc_token: str, table_block_id: str, start_index: int, end_index: int) -> dict[str, Any]:
        body = {"delete_table_rows": {"row_start_index": int(start_index), "row_end_index": int(end_index)}}
        return self._patch_block(doc_token, table_block_id, body, "delete table rows")

    def set_cell_text(self, doc_token: str, cell_block_id: str, text: str) -> dict[str, Any]:
        """Set a doc table cell's text: patch the first text child or append a paragraph."""
        items = self.list_doc_blocks(doc_token)
        B = blocks_by_id(items)
        cell = B.get(cell_block_id) or {}
        first = None
        for child_id in cell.get("children") or []:
            child = B.get(child_id) or {}
            if child.get("block_type") in TEXT_BLOCK_TYPES or block_text(child):
                first = child_id
                break
        if first:
            return self.patch_block_text(doc_token, str(first), text)
        paragraph = {"block_type": 2, "text": {"elements": [{"text_run": {"content": text}}]}}
        return self.client.api_data(
            "POST", f"/docx/v1/documents/{_q(doc_token)}/blocks/{_q(cell_block_id)}/children",
            body={"children": [paragraph]}, what="create cell text",
        )

    def create_root_image_block(self, doc_token: str, index: int) -> dict[str, Any]:
        data = self.client.api_data(
            "POST", f"/docx/v1/documents/{_q(doc_token)}/blocks/{_q(doc_token)}/children",
            body={"children": [{"block_type": 27, "image": {}}], "index": int(index)}, what="create image block",
        )
        children = data.get("children") or []
        if not children or not isinstance(children[0], dict) or not children[0].get("block_id"):
            raise FeishuOnlineError(
                "create image child returned no block_id", stage="protocol", reason="invalid_response",
                hint="核对 docx 创建子块接口响应；不要继续写图片",
            )
        return {"block_id": children[0]["block_id"]}

    def delete_root_children(self, doc_token: str, start_index: int, end_index: int) -> dict[str, Any]:
        return self.client.api_data(
            "DELETE", f"/docx/v1/documents/{_q(doc_token)}/blocks/{_q(doc_token)}/children/batch_delete",
            body={"start_index": int(start_index), "end_index": int(end_index)}, what="delete root children",
        )

    def upload_image(self, parent_node: str, name: str, blob: bytes, *, content_type: str = "image/png") -> str:
        payload = self.client.post_multipart(
            "/drive/v1/medias/upload_all",
            fields={
                "file_name": name, "parent_type": "docx_image", "parent_node": parent_node,
                "size": str(len(blob)),
            },
            files=[("file", name, blob, content_type)],
            timeout=180, what="upload image",
        )
        data = payload.get("data") or {}
        token = data.get("file_token")
        if not token:
            raise FeishuOnlineError(
                "upload image response returned no file_token", stage="protocol", reason="invalid_response",
                hint="核对素材上传响应；不要替换图片块",
            )
        return str(token)

    def replace_image_block(self, doc_token: str, block_id: str, image_token: str) -> dict[str, Any]:
        return self._patch_block(doc_token, block_id, {"replace_image": {"token": image_token}}, "replace image")

    def replace_doc_image(self, doc_token: str, image_block_id: str, name: str, blob: bytes) -> dict[str, Any]:
        """Replace an existing image block's media (upload then PATCH); no block add/delete."""
        media_token = self.upload_image(image_block_id, name, blob)
        self.replace_image_block(doc_token, image_block_id, media_token)
        return {"block_id": image_block_id, "file_token": media_token, "replaced": True}

    def download_media(self, file_token: str) -> bytes:
        """Download the raw bytes of a doc media resource (image block token).

        Official endpoint: ``GET /drive/v1/medias/:file_token/download``.  The
        response is binary (not JSON), so this bypasses ``client.call`` and
        uses the client's transport directly with the tenant token.  No secret
        or token is placed in error messages.
        """
        if not file_token or not str(file_token).strip():
            raise FeishuOnlineError(
                "file_token is required", stage="argument", reason="file_token_required",
                hint="传入图片块的 image.token（docs blocks 中 block_type=27 的 image.token）",
            )
        cfg = self.client.config
        url = cfg.base_url + f"/drive/v1/medias/{_q(file_token)}/download"
        token = self.client.tenant_token()
        try:
            status, _headers, raw = self.client._transport(
                "GET", url, {"Authorization": "Bearer " + token}, None, float(cfg.timeout)
            )
        except Exception as exc:  # noqa: BLE001
            raise self.client._transport_error(exc, "GET", f"/drive/v1/medias/{_q(file_token)}/download") from None
        if not (200 <= status < 300):
            raise FeishuOnlineError(
                f"media download failed: HTTP {status}",
                stage="protocol", reason="media_download_failed", http_status=status,
                hint="核对 file_token 是否为当前文档的图片媒体 token 且有读取权限",
            )
        return bytes(raw or b"")

    def doc_permission_members(self, doc_token: str, *,
                               resource_type: str = "docx") -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(80):
            params: dict[str, Any] = {"type": resource_type, "page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = self.client.api_data(
                "GET", f"/drive/v1/permissions/{_q(doc_token)}/members",
                params=params, what="list document permission members",
            )
            page_items = data.get("items") or []
            if not isinstance(page_items, list):
                raise FeishuOnlineError(
                    "permission members items is not a list", stage="protocol", reason="invalid_response",
                    hint="核对协作者列表接口响应结构",
                )
            items.extend(dict(it) for it in page_items if isinstance(it, Mapping))
            if not data.get("has_more"):
                return items
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise FeishuOnlineError(
                    "permission members pagination has_more=true without page_token", stage="protocol",
                    reason="pagination_token_missing",
                    hint="协作者列表分页不完整：拒绝静默截断，请检查接口响应后重试",
                )
        raise FeishuOnlineError(
            "permission members pagination exceeded 80 pages", stage="protocol", reason="pagination_limit",
            hint="协作者列表分页超过安全上限，拒绝不完整回读",
        )

    def add_doc_permission_member(self, doc_token: str, member_id: str, *,
                                  member_type: str = "openid", resource_type: str = "docx",
                                  perm: str = "full_access") -> dict[str, Any]:
        mid = str(member_id or "").strip()
        mt = str(member_type or "openid").strip()
        if not mid or mt not in ("openid", "userid", "unionid", "email"):
            raise FeishuOnlineError("valid member_id and member_type required",
                                    stage="argument", reason="owner_member_required")
        data = self.client.api_data(
            "POST", f"/drive/v1/permissions/{_q(doc_token)}/members",
            params={"type": resource_type, "need_notification": "false"},
            body={"member_type": mt, "member_id": mid, "perm": perm}, what="grant document collaboration",
        )
        return {"ok": True, "response_keys": sorted(data.keys())}

    def update_doc_permission_member(self, doc_token: str, member_id: str, *,
                                     member_type: str = "openid", resource_type: str = "docx",
                                     perm: str = "full_access",
                                     perm_type: str = "") -> dict[str, Any]:
        """Change an existing collaborator's permission (never adds/removes owner)."""
        mid = str(member_id or "").strip()
        mt = str(member_type or "openid").strip()
        if not mid or mt not in ("openid", "userid", "unionid", "email"):
            raise FeishuOnlineError("valid member_id and member_type required",
                                    stage="argument", reason="owner_member_required")
        body: dict[str, Any] = {"member_type": mt, "perm": perm}
        # Preserve a wiki single-page grant instead of widening it to the whole
        # container. The Drive API defaults this field to container when omitted.
        if perm_type in ("container", "single_page"):
            body["perm_type"] = perm_type
        data = self.client.api_data(
            "PUT", f"/drive/v1/permissions/{_q(doc_token)}/members/{_q(mid)}",
            params={"type": resource_type, "need_notification": "false"},
            body=body, what="upgrade document collaboration",
        )
        return {"ok": True, "response_keys": sorted(data.keys())}

    def transfer_doc_owner(self, doc_token: str, member_id: str, *,
                           member_type: str = "openid", resource_type: str = "docx") -> dict[str, Any]:
        """Transfer document ownership to the resolved human collaborator.

        Official Drive API: POST /drive/v1/permissions/{token}/members/transfer_owner
        with member_type/member_id. Never logs the raw member id. The caller must
        verify the member is already a verified collaborator before invoking.
        """
        mid = str(member_id or "").strip()
        mt = str(member_type or "openid").strip()
        if not mid or mt not in ("openid", "userid", "unionid", "email"):
            raise FeishuOnlineError("valid member_id and member_type required",
                                    stage="argument", reason="owner_member_required")
        data = self.client.api_data(
            "POST",
            f"/drive/v1/permissions/{_q(doc_token)}/members/transfer_owner",
            params={"type": resource_type, "need_notification": "true"},
            body={"member_type": mt, "member_id": mid},
            what="transfer doc owner",
        )
        return {"ok": True, "response_keys": sorted(data.keys()),
                "member_sha256": __import__("hashlib").sha256(mid.encode("utf-8")).hexdigest()[:12]}

    def doc_owner_status(self, doc_token: str, member_id: str, *,
                         member_type: str = "openid", resource_type: str = "docx") -> dict[str, Any]:
        """Read-only owner verification via Drive metas; never exposes raw ids."""
        mid = str(member_id or "").strip()
        if not mid or member_type != "openid":
            return {"verified": False, "owner_matches": False, "reason": "owner_target_required"}
        data = self.client.api_data(
            "POST", "/drive/v1/metas/batch_query",
            body={"request_docs": [{"doc_token": doc_token, "doc_type": resource_type}], "with_url": False},
            what="read doc owner metadata",
        )
        metas = data.get("metas") or []
        if not metas or not isinstance(metas[0], Mapping):
            return {"verified": False, "owner_matches": False, "reason": "owner_metadata_missing"}
        owner = str(metas[0].get("owner_id") or "")
        h = __import__("hashlib")
        return {"verified": bool(owner), "owner_matches": bool(owner and owner == mid),
                "owner_sha256": h.sha256(owner.encode("utf-8")).hexdigest()[:12] if owner else "",
                "target_sha256": h.sha256(mid.encode("utf-8")).hexdigest()[:12]}


# ---------------------------------------------------------------------------
# Read-only proxy
# ---------------------------------------------------------------------------

_READ_METHODS = (
    "get_doc_meta", "list_doc_blocks", "get_doc_raw_content", "get_spreadsheet_info",
    "get_sheets", "get_sheet_merges", "get_values", "get_data_validations", "get_column_widths", "download_media",
    "doc_owner_status", "doc_permission_members", "get_cell_range_styles", "get_sheet_structure",
)
_WRITE_METHODS = (
    "create_folder", "batch_update_values", "merge_cells", "unmerge_cells",
    "insert_table_row", "delete_table_rows", "patch_block_text", "set_cell_text",
    "create_root_image_block", "delete_root_children", "upload_image",
    "replace_image_block", "replace_doc_image", "copy_file",
    "set_column_width", "set_cell_style", "update_sheet_properties", "delete_dimension",
    "transfer_doc_owner", "add_doc_permission_member", "update_doc_permission_member",
    "set_cell_range_format",
)


class ReadOnlyAdapter:
    """Mechanical read-only wrapper: write methods always raise, reads delegate."""

    CAPABILITIES = FeishuOnlineAdapter.CAPABILITIES

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name in _WRITE_METHODS:
            def _denied(*_args: Any, **_kwargs: Any) -> Any:
                raise FeishuOnlineError(
                    f"write method blocked in read-only mode: {name}",
                    stage="policy", reason="read_only_mode",
                    hint="本轮只读核对禁止任何在线写入；写入须走独立的新建测试副本与写前门禁",
                )
            return _denied
        if name in _READ_METHODS:
            return getattr(self._inner, name)
        raise AttributeError(name)

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"ReadOnlyAdapter({self._inner!r})"

    # Explicit read delegators (keeps introspection/type tools friendly).
    def get_doc_meta(self, doc_token: str) -> dict[str, Any]:
        return self._inner.get_doc_meta(doc_token)

    def list_doc_blocks(self, doc_token: str) -> list[dict[str, Any]]:
        return self._inner.list_doc_blocks(doc_token)

    def get_doc_raw_content(self, doc_token: str) -> str:
        return self._inner.get_doc_raw_content(doc_token)

    def get_spreadsheet_info(self, sheet_token: str) -> dict[str, Any]:
        return self._inner.get_spreadsheet_info(sheet_token)

    def get_sheets(self, sheet_token: str) -> list[dict[str, Any]]:
        return self._inner.get_sheets(sheet_token)

    def get_sheet_merges(self, sheet_token: str, sheet_id: str) -> list[Any]:
        return self._inner.get_sheet_merges(sheet_token, sheet_id)

    def get_values(self, sheet_token: str, sheet_id: str, rng: str) -> list[list[Any]]:
        return self._inner.get_values(sheet_token, sheet_id, rng)

    def get_data_validations(self, sheet_token: str, sheet_id: str, rng: str) -> list[dict[str, Any]]:
        return self._inner.get_data_validations(sheet_token, sheet_id, rng)

    def get_column_widths(self, sheet_token: str, sheet_id: str) -> dict[str, Any]:
        fn = getattr(self._inner, "get_column_widths", None)
        if fn is None:
            return {"status": "unreadable", "reason": "adapter_has_no_width_reader"}
        return fn(sheet_token, sheet_id)

    def get_cell_range_styles(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._inner.get_cell_range_styles(*args, **kwargs)

    def get_sheet_structure(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._inner.get_sheet_structure(*args, **kwargs)

    def download_media(self, file_token: str) -> bytes:
        return self._inner.download_media(file_token)

    # Explicit write denials.
    def create_folder(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("create_folder")(*args, **kwargs)

    def copy_file(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("copy_file")(*args, **kwargs)

    def batch_update_values(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("batch_update_values")(*args, **kwargs)

    def merge_cells(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("merge_cells")(*args, **kwargs)

    def unmerge_cells(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("unmerge_cells")(*args, **kwargs)

    def set_column_width(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("set_column_width")(*args, **kwargs)

    def set_cell_style(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("set_cell_style")(*args, **kwargs)

    def set_cell_range_format(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("set_cell_range_format")(*args, **kwargs)

    def update_sheet_properties(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("update_sheet_properties")(*args, **kwargs)

    def delete_dimension(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("delete_dimension")(*args, **kwargs)

    def insert_table_row(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("insert_table_row")(*args, **kwargs)

    def delete_table_rows(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("delete_table_rows")(*args, **kwargs)

    def patch_block_text(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("patch_block_text")(*args, **kwargs)

    def set_cell_text(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("set_cell_text")(*args, **kwargs)

    def create_root_image_block(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("create_root_image_block")(*args, **kwargs)

    def delete_root_children(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("delete_root_children")(*args, **kwargs)

    def upload_image(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("upload_image")(*args, **kwargs)

    def replace_image_block(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("replace_image_block")(*args, **kwargs)

    def replace_doc_image(self, *args: Any, **kwargs: Any) -> Any:
        return self.__getattr__("replace_doc_image")(*args, **kwargs)
