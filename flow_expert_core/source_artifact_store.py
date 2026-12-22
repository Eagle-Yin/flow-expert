"""Persistent, redacted candidate artifact store for source authoring.

Pure Python standard library.  One run is stored as an isolated directory::

    <root_dir>/runs/<run_id>/run.json          # run index: stage records, checkpoints, digests
    <root_dir>/runs/<run_id>/stages/<stage>.json

Stages (fixed, ordered): ``snapshots`` -> ``raw`` -> ``parsed`` ->
``normalized`` -> ``guard`` -> ``patched`` -> ``final``.  Every ``save``
writes a versioned, self-describing artifact envelope carrying:

* ``run_id`` / ``stage`` / ``version`` / ``checkpoint`` / ``saved_at``
* the sanitized ``payload`` and its canonical ``payload_sha256`` digest
* scrubbed caller ``meta``

Design boundaries
-----------------
* No network calls, no flow-specific names, no template/process literals.
* No secret is ever persisted.  Every payload (source snapshots, raw/parsed/
  normalized candidates, guard reports, patched candidates, final state, meta
  and ``mark_stage`` detail) goes through a redaction pass before writing:
  - sensitive keys (raw tokens, parent* pointers, document ids, secrets,
    passwords, credentials, authorization, cookies, ...) are dropped; hash
    fields such as ``token_sha256`` / ``content_sha256`` and numeric token
    counters are kept;
  - URL query strings, fragments and userinfo are stripped from every URL
    string (scheme/host/path are kept);
  - known secret values discovered in the payload (sensitive key values and
    URL query/fragment values), caller supplied ``secrets`` (>= 6 chars) and
    credential patterns (``Bearer``, ``app_secret=``, ``access_token=``,
    private keys, provider keys, ...) are replaced with ``***REDACTED***``.
  Calls that accept ``secrets`` are scrubbed with the same pattern pass.
* Writes are atomic: JSON is written as UTF-8 to a temp file in the target
  directory, flushed + fsynced, then swapped in via ``os.replace``.  A failure
  never leaves a half-written artifact or overwrites the previous version; if
  the run index update fails after a stage swap, the previous stage bytes are
  restored.
* Reads verify structure and the canonical payload digest.  Corrupt /
  truncated / tampered artifacts raise :class:`ArtifactCorruptError`; missing
  artifacts raise :class:`ArtifactNotFoundError`.  A half-baked payload is
  never returned.
* ``run_id`` is restricted to ``[A-Za-z0-9][A-Za-z0-9._-]{0,63}`` (no ``..``,
  no trailing dot, no Windows reserved device names) and the resolved run
  directory must stay directly under ``<root_dir>/runs``.  Anything else
  raises :class:`ArtifactPathError`.
* ``resume`` returns the latest *usable* candidate checkpoint (by canonical
  stage order) so callers can skip repeating online LLM calls.  Newer corrupt
  or failed stages are skipped and reported in ``skipped``; the earlier valid
  checkpoint is still returned.

Limitations (documented, not hidden)
------------------------------------
* Verification of a sanitized snapshot with
  :func:`flow_expert_core.source_intake.verify_source_snapshot` succeeds only
  when the original URL had no query/fragment and no text was redacted.  The
  original ``content_sha256`` / ``snapshot_sha256`` / ``manifest_sha256``
  fields are retained verbatim for provenance, and the envelope digest
  verifies the stored (redacted) artifact.
* Redaction is pattern/value based, not a DLP engine; unknown secrets that
  never appear in a sensitive key, URL query/fragment or ``secrets`` argument
  cannot be recognised.  Values shorter than 6 characters are not used for
  literal replacement (to avoid corrupting document text).
* There is no cross-process lock; concurrent writers to the same stage are
  last-writer-wins (each write is still atomic and self-consistent).
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit

from .knowledge import canonical_json, now_iso, redact as _pattern_redact, sha256_text

__all__ = [
    "SOURCE_ARTIFACT_STORE_SCHEMA",
    "SOURCE_ARTIFACT_SCHEMA",
    "STAGES",
    "CANDIDATE_STAGES",
    "STAGE_STATUSES",
    "REDACTED",
    "ArtifactStoreError",
    "ArtifactPathError",
    "ArtifactNotFoundError",
    "ArtifactCorruptError",
    "ArtifactWriteError",
    "ArtifactValidationError",
    "validate_run_id",
    "sanitize_source_snapshot",
    "sanitize_artifact_payload",
    "sanitize_text",
    "SourceArtifactStore",
]

SOURCE_ARTIFACT_STORE_SCHEMA = "flow.expert.source-artifact-store/1.0"
SOURCE_ARTIFACT_SCHEMA = "flow.expert.source-artifact/1.0"

STAGES: tuple[str, ...] = (
    "snapshots", "raw", "parsed", "normalized", "guard", "patched", "final",
)
CANDIDATE_STAGES: tuple[str, ...] = ("raw", "parsed", "normalized", "patched", "final")
STAGE_STATUSES: tuple[str, ...] = (
    "pending", "in_progress", "saved", "passed", "failed", "skipped",
)

REDACTED = "***REDACTED***"

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_HASH_SUFFIXES = ("_sha256", "_hash", "_digest", "_checksum")
_COUNT_KEYS = frozenset({
    "tokens", "prompt_tokens", "completion_tokens", "total_tokens",
    "max_tokens", "input_tokens", "output_tokens", "cached_tokens",
    "reasoning_tokens", "token_count", "token_budget",
})
_SENSITIVE_EXACT_KEYS = frozenset({
    "token", "raw_token", "token_value", "token_masked", "access_token",
    "refresh_token", "tenant_access_token", "user_access_token",
    "app_access_token", "wiki_token", "node_token", "obj_token",
    "document_token", "document_id", "parent", "parents", "parent_token",
    "app_secret", "client_secret", "app_id", "secret", "api_key", "apikey",
    "password", "passwd", "pwd", "credential", "credentials",
    "authorization", "cookie", "cookies", "set_cookie", "session",
    "session_id", "private_key", "bearer", "auth",
})
_SENSITIVE_MARKERS = (
    "secret", "password", "passwd", "credential", "api_key", "apikey",
    "private_key", "access_key", "authorization", "cookie",
)
_URL_KEYS = frozenset({"url", "uri", "link", "href", "src", "source_url", "doc_url", "web_url"})
_URL_KEY_SUFFIXES = ("_url", "_uri", "_href", "_link")
# Business fields that merely contain a sensitive-looking word and must survive.
_PRESERVED_KEYS = frozenset({"authorization_rules"})

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_URL_TRAILING = ".,;:!?)]}，。；：！？）】》"
_KV_RE = re.compile(
    r"(?i)(?P<prefix>(?:[\"']?)[A-Za-z0-9_\-]*(?:"
    r"token(?!s|_sha256|_hash)|secret|password|passwd|api[_-]?key|credential|"
    r"authorization(?!_rules))[A-Za-z0-9_\-]*(?:[\"']?)\s*[:=]\s*(?:[\"']?))"
    r"(?P<value>[A-Za-z0-9_\-\.+/=]{6,})"
)
_PROVIDER_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    # Opaque tenant/user tokens such as "t-..." / "u-..." and doc-family ids.
    re.compile(r"\b(?:t|u)-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\b(?:doxcn|doccn|wikcn|bascn|objcn|boxcn|fldcn|shtcn)[A-Za-z0-9]{12,}\b"),
    # "token <value>" phrasing inside reports/text (value must look tokenish).
    re.compile(r"(?i)\b(?:token|secret|password|passwd)\s+(?=[A-Za-z0-9_\-\.]*\d)[A-Za-z0-9_\-\.]{12,}"),
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ArtifactStoreError(Exception):
    """Base error with a machine-readable code and optional coordinates."""

    code = "ARTIFACT_STORE_ERROR"

    def __init__(self, message: str, *, code: str | None = None,
                 run_id: str | None = None, stage: str | None = None,
                 detail: str | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.run_id = run_id
        self.stage = stage
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "code": self.code, "message": str(self)}
        if self.run_id is not None:
            out["run_id"] = self.run_id
        if self.stage is not None:
            out["stage"] = self.stage
        if self.detail:
            out["detail"] = self.detail
        return out


class ArtifactPathError(ArtifactStoreError, ValueError):
    code = "ARTIFACT_PATH_INVALID"


class ArtifactNotFoundError(ArtifactStoreError):
    code = "ARTIFACT_NOT_FOUND"


class ArtifactCorruptError(ArtifactStoreError):
    code = "ARTIFACT_CORRUPT"


class ArtifactWriteError(ArtifactStoreError):
    code = "ARTIFACT_WRITE_FAILED"


class ArtifactValidationError(ArtifactStoreError, ValueError):
    code = "ARTIFACT_VALIDATION_FAILED"


# ---------------------------------------------------------------------------
# Sanitization / redaction
# ---------------------------------------------------------------------------

def _norm_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_")


def _is_sensitive_key(key: Any, value: Any = None) -> bool:
    k = _norm_key(key)
    if not k or k in _PRESERVED_KEYS:
        return False
    if k in ("sha256", "hash", "digest", "checksum") or k.endswith(_HASH_SUFFIXES):
        return False
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if is_number and k in _COUNT_KEYS:
        return False
    if k in _SENSITIVE_EXACT_KEYS:
        return True
    if k.startswith("parent"):
        return True
    if "token" in k:
        return True
    return any(marker in k for marker in _SENSITIVE_MARKERS)


def _is_url_key(key: Any) -> bool:
    k = _norm_key(key)
    return k in _URL_KEYS or k.endswith(_URL_KEY_SUFFIXES)


def _sanitize_url(value: str) -> str:
    """Strip query, fragment and userinfo; keep scheme/host/port/path."""
    text = str(value)
    try:
        parts = urlsplit(text)
    except ValueError:
        return text.split("?", 1)[0].split("#", 1)[0]
    if not parts.scheme or not parts.netloc:
        return text.split("?", 1)[0].split("#", 1)[0]
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host + (f":{port}" if port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def collect_secret_values(value: Any, *, extra_secrets: Iterable[str] = ()) -> tuple[str, ...]:
    """Collect literal secret candidates (>= 6 chars) worth scrubbing.

    Sources: explicit ``extra_secrets``, values under sensitive keys, and
    query/fragment values inside any http(s) URL found in the payload.
    """
    secrets: set[str] = set()

    def _add(raw: Any) -> None:
        if not isinstance(raw, str):
            return
        for candidate in (raw, raw.strip()):
            if len(candidate) >= 6:
                secrets.add(candidate)

    def _add_url(url: str) -> None:
        if not isinstance(url, str) or not url.strip():
            return
        match = _URL_IN_TEXT_RE.search(url)
        text = match.group(0) if match else url.strip()
        try:
            parts = urlsplit(text)
        except ValueError:
            return
        if parts.query:
            for part in parts.query.split("&"):
                inner = part.split("=", 1)[1] if "=" in part else part
                try:
                    inner = unquote_plus(inner)
                except Exception:  # noqa: BLE001 - defensive
                    pass
                _add(inner)
        if parts.fragment:
            _add(parts.fragment)
            for part in re.split(r"[&=]", parts.fragment):
                try:
                    part = unquote(part)
                except Exception:  # noqa: BLE001
                    pass
                _add(part)

    for item in extra_secrets or ():
        if isinstance(item, (str, int, float)):
            _add(str(item))

    def _walk(obj: Any, depth: int) -> None:
        if depth > 48:
            return
        if isinstance(obj, Mapping):
            for key, val in obj.items():
                key_str = str(key)
                if _is_url_key(key_str) and isinstance(val, str):
                    _add_url(val)
                if _is_sensitive_key(key_str, val) and not _norm_key(key_str).endswith(
                        ("_masked", "_redacted", "_sha256", "_hash")):
                    if isinstance(val, str):
                        _add(val)
                    elif isinstance(val, (list, tuple)):
                        for item in val:
                            if isinstance(item, str):
                                _add(item)
                _walk(val, depth + 1)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item, depth + 1)
        elif isinstance(obj, str):
            for match in _URL_IN_TEXT_RE.finditer(obj):
                _add_url(match.group(0))
        elif not isinstance(obj, (str, bytes, bytearray, int, float, bool)) and obj is not None:
            to_dict = getattr(obj, "to_dict", None)
            if callable(to_dict):
                try:
                    _walk(to_dict(), depth + 1)
                except Exception:  # noqa: BLE001 - defensive
                    return

    _walk(value, 0)
    return tuple(sorted(secrets, key=len, reverse=True))


def _scrub_text_with_secrets(text: str, secrets: Sequence[str]) -> str:
    out = text
    for secret in secrets:
        if secret and secret in out:
            out = out.replace(secret, REDACTED)

    def _url_sub(match: re.Match[str]) -> str:
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in _URL_TRAILING:
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        return _sanitize_url(raw) + trailing

    out = _URL_IN_TEXT_RE.sub(_url_sub, out)
    for pattern in _PROVIDER_KEY_PATTERNS:
        out = pattern.sub(REDACTED, out)
    try:
        out = _pattern_redact(out, extra_secrets=(), include_pii=False)
    except Exception:  # noqa: BLE001 - redaction must never fail open
        pass
    out = _KV_RE.sub(lambda m: m.group("prefix") + REDACTED, out)
    return out


def sanitize_text(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub one string (URLs stripped of query/fragment, secrets masked)."""
    if not isinstance(text, str):
        text = str(text)
    secrets = collect_secret_values(text, extra_secrets=extra_secrets)
    return _scrub_text_with_secrets(text, secrets)


def _sanitize_value(value: Any, secrets: Sequence[str], depth: int = 0) -> Any:
    if depth > 64:
        raise ArtifactValidationError("工件嵌套层级过深，拒绝保存")
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if _is_sensitive_key(key, val):
                continue
            out[str(key)] = _sanitize_value(val, secrets, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, secrets, depth + 1) for item in value]
    if isinstance(value, str):
        return _scrub_text_with_secrets(value, secrets)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return _scrub_text_with_secrets(bytes(value).decode("utf-8", "replace"), secrets)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _sanitize_value(to_dict(), secrets, depth + 1)
    return _scrub_text_with_secrets(str(value), secrets)


def sanitize_artifact_payload(value: Any, *, extra_secrets: Iterable[str] = ()) -> Any:
    """Return a redacted deep-copy-safe JSON-like value (keys/string scrubbed)."""
    secrets = collect_secret_values(value, extra_secrets=extra_secrets)
    return _sanitize_value(value, secrets)


def sanitize_source_snapshot(snapshot: Any, *, extra_secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Redact source snapshots while keeping source_id/kind/title/hash fields.

    Accepts a manifest snapshot mapping (``{"sources": [...]}``), a single
    source item mapping, or a list/tuple of source items.  Raw tokens,
    parent pointers, document ids, URL query/fragment/userinfo and credential
    values are never kept; ``token_sha256`` / ``content_sha256`` /
    ``snapshot_sha256`` / ``manifest_sha256`` and block pointers/text are kept.
    """
    if isinstance(snapshot, (list, tuple)):
        payload: Any = {"sources": list(snapshot)}
    elif isinstance(snapshot, Mapping):
        payload = snapshot
    else:
        raise ArtifactValidationError("来源快照必须是对象或来源列表",
                                      code="ARTIFACT_SNAPSHOT_INVALID")
    result = sanitize_artifact_payload(payload, extra_secrets=extra_secrets)
    if not isinstance(result, dict):  # pragma: no cover - defensive
        raise ArtifactValidationError("来源快照脱敏失败", code="ARTIFACT_SNAPSHOT_INVALID")
    return result


# ---------------------------------------------------------------------------
# JSON / file helpers
# ---------------------------------------------------------------------------

def validate_run_id(run_id: Any) -> str:
    """Validate a run id: safe chars only, no traversal, no reserved names."""
    if not isinstance(run_id, str) or not run_id:
        raise ArtifactPathError("run_id 不能为空且必须是字符串", code="ARTIFACT_PATH_INVALID")
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ArtifactPathError(
            f"run_id 含非法字符或长度越界：{run_id!r}；仅允许 [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}",
            code="ARTIFACT_PATH_INVALID")
    if ".." in run_id or run_id.endswith("."):
        raise ArtifactPathError(
            f"run_id 不允许包含 '..' 或以 '.' 结尾：{run_id!r}", code="ARTIFACT_PATH_INVALID")
    stem = run_id.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        raise ArtifactPathError(
            f"run_id 为系统保留名：{run_id!r}", code="ARTIFACT_PATH_INVALID")
    return run_id


def _validate_stage(stage: Any) -> str:
    if not isinstance(stage, str) or stage not in STAGES:
        raise ArtifactValidationError(
            f"未知阶段：{stage!r}；支持 {', '.join(STAGES)}",
            code="ARTIFACT_STAGE_INVALID", stage=str(stage) if stage is not None else None)
    return stage


def _json_normalize(value: Any, *, what: str, run_id: str | None = None,
                    stage: str | None = None) -> Any:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ArtifactValidationError(
            f"{what} 必须是可序列化为标准 JSON 的数据", code="ARTIFACT_NOT_JSON",
            run_id=run_id, stage=stage, detail=f"{type(exc).__name__}: {str(exc)[:160]}") from exc
    return json.loads(text)


def _encode_json(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` atomically: temp file in same dir + fsync + os.replace."""
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception as exc:  # noqa: BLE001 - mapped to typed write error
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if isinstance(exc, ArtifactWriteError):
            raise
        raise ArtifactWriteError(
            f"写入工件失败（旧文件未被半写覆盖）：{path.name}",
            code="ARTIFACT_WRITE_FAILED",
            detail=f"{path.name}: {type(exc).__name__}: {str(exc)[:200]}") from exc


def _read_json_object(path: Path, *, missing_message: str, run_id: str | None = None,
                      stage: str | None = None) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise ArtifactNotFoundError(missing_message, code="ARTIFACT_NOT_FOUND",
                                    run_id=run_id, stage=stage) from exc
    except OSError as exc:
        raise ArtifactStoreError(
            f"读取工件失败：{path.name}", code="ARTIFACT_READ_FAILED",
            run_id=run_id, stage=stage,
            detail=f"{type(exc).__name__}: {str(exc)[:160]}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArtifactCorruptError(
            f"工件不是有效 UTF-8：{path.name}", code="ARTIFACT_CORRUPT",
            run_id=run_id, stage=stage,
            detail=f"UnicodeDecodeError at byte {exc.start}") from exc
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ArtifactCorruptError(
            f"工件 JSON 损坏：{path.name}", code="ARTIFACT_CORRUPT",
            run_id=run_id, stage=stage,
            detail=f"{exc.msg} (line {exc.lineno}, col {exc.colno})") from exc
    if not isinstance(obj, dict):
        raise ArtifactCorruptError(
            f"工件顶层必须是 JSON 对象：{path.name}", code="ARTIFACT_CORRUPT",
            run_id=run_id, stage=stage, detail=f"got {type(obj).__name__}")
    return obj


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class SourceArtifactStore:
    """File-backed, redacted candidate artifact store (one dir per run)."""

    def __init__(self, root_dir: str | os.PathLike[str], *,
                 clock: Callable[[], str] | None = None):
        self.root_dir = Path(root_dir)
        self.runs_dir = self.root_dir / "runs"
        self._clock = clock or now_iso

    # -- time / paths -----------------------------------------------------
    def _now(self) -> str:
        try:
            return str(self._clock())
        except Exception as exc:  # noqa: BLE001
            raise ArtifactStoreError("工件时钟失败", code="ARTIFACT_CLOCK_FAILED",
                                     detail=f"{type(exc).__name__}: {str(exc)[:160]}") from exc

    def _run_paths(self, run_id: Any) -> tuple[str, Path, Path]:
        rid = validate_run_id(run_id)
        runs_root = self.runs_dir.resolve()
        run_dir = (self.runs_dir / rid).resolve()
        try:
            inside = (os.path.commonpath([str(run_dir), str(runs_root)]) == str(runs_root)
                      and run_dir != runs_root)
        except ValueError:
            inside = False
        if not inside or run_dir.parent != runs_root:
            raise ArtifactPathError(
                f"run_id 解析后越出 runs 目录：{run_id!r}", code="ARTIFACT_PATH_INVALID",
                run_id=rid)
        return rid, run_dir, run_dir / "stages"

    def _new_run(self, run_id: str, now: str) -> dict[str, Any]:
        return {
            "schema": SOURCE_ARTIFACT_STORE_SCHEMA,
            "run_id": run_id,
            "created_at": now,
            "updated_at": now,
            "status": "active",
            "latest_stage": None,
            "latest_completed_stage": None,
            "latest_candidate_stage": None,
            "checkpoint_seq": 0,
            "latest_checkpoint": None,
            "checkpoints": [],
            "stages": {},
        }

    def _read_run(self, run_id: Any) -> dict[str, Any]:
        rid, run_dir, _ = self._run_paths(run_id)
        run_path = run_dir / "run.json"
        run = _read_json_object(
            run_path,
            missing_message=f"运行记录不存在：{rid}",
            run_id=rid)
        if run.get("schema") != SOURCE_ARTIFACT_STORE_SCHEMA:
            raise ArtifactCorruptError(
                f"运行记录 schema 不匹配：{rid}", code="ARTIFACT_CORRUPT", run_id=rid,
                detail=f"got {run.get('schema')!r}")
        if run.get("run_id") != rid:
            raise ArtifactCorruptError(
                f"运行记录 run_id 不匹配：{rid}", code="ARTIFACT_CORRUPT", run_id=rid,
                detail=f"got {run.get('run_id')!r}")
        if not isinstance(run.get("stages"), dict):
            raise ArtifactCorruptError(
                f"运行记录 stages 字段损坏：{rid}", code="ARTIFACT_CORRUPT", run_id=rid)
        seq = run.get("checkpoint_seq", 0)
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise ArtifactCorruptError(
                f"运行记录 checkpoint_seq 损坏：{rid}", code="ARTIFACT_CORRUPT", run_id=rid)
        return run

    # -- public API: save -------------------------------------------------
    def save(self, run_id: Any, stage: Any, payload: Any, *,
             meta: Mapping[str, Any] | None = None,
             secrets: Iterable[str] = ()) -> dict[str, Any]:
        """Redact + persist one stage payload as a new versioned checkpoint.

        Returns the stage record summary (no payload).  Atomic: either the
        stage artifact and run index both reflect the new version, or the
        previous state is preserved.
        """
        rid, run_dir, stages_dir = self._run_paths(run_id)
        stg = _validate_stage(stage)
        now = self._now()
        secrets_tuple = tuple(str(s) for s in (secrets or ()) if s is not None)

        if stg == "snapshots":
            sanitized = sanitize_source_snapshot(payload, extra_secrets=secrets_tuple)
        else:
            sanitized = sanitize_artifact_payload(payload, extra_secrets=secrets_tuple)
        normalized = _json_normalize(sanitized, what=f"{stg} 工件", run_id=rid, stage=stg)
        payload_sha = sha256_text(canonical_json(normalized))

        meta_clean = sanitize_artifact_payload(
            dict(meta) if isinstance(meta, Mapping) else {},
            extra_secrets=secrets_tuple)
        meta_norm = _json_normalize(meta_clean, what="meta", run_id=rid, stage=stg)
        if not isinstance(meta_norm, dict):
            meta_norm = {}

        run_path = run_dir / "run.json"
        stage_path = stages_dir / f"{stg}.json"
        had_run = run_path.exists()
        run = self._read_run(rid) if had_run else self._new_run(rid, now)
        prev = run["stages"].get(stg)
        prev_version = 0
        prev_meta: dict[str, Any] = {}
        if isinstance(prev, dict):
            try:
                prev_version = int(prev.get("version") or 0)
            except (TypeError, ValueError):
                prev_version = 0
            if isinstance(prev.get("meta"), dict):
                prev_meta = dict(prev["meta"])
        version = prev_version + 1
        seq = int(run.get("checkpoint_seq") or 0) + 1

        merged_meta = dict(prev_meta)
        merged_meta.update(meta_norm)

        envelope = {
            "schema": SOURCE_ARTIFACT_SCHEMA,
            "store_schema": SOURCE_ARTIFACT_STORE_SCHEMA,
            "run_id": rid,
            "stage": stg,
            "version": version,
            "checkpoint": seq,
            "saved_at": now,
            "status": "saved",
            "payload_sha256": payload_sha,
            "payload": normalized,
            "meta": merged_meta,
        }
        stage_bytes = _encode_json(envelope)

        old_stage_bytes: bytes | None = None
        if stage_path.exists():
            try:
                old_stage_bytes = stage_path.read_bytes()
            except OSError as exc:
                raise ArtifactStoreError(
                    f"读取旧工件失败，拒绝覆盖：{stg}", code="ARTIFACT_READ_FAILED",
                    run_id=rid, stage=stg, detail=type(exc).__name__) from exc

        record: dict[str, Any] = {
            "stage": stg,
            "status": "saved",
            "version": version,
            "saved_at": now,
            "updated_at": now,
            "status_updated_at": now,
            "checkpoint": seq,
            "payload_sha256": payload_sha,
            "bytes": len(stage_bytes),
            "meta": merged_meta,
            "detail": None,
        }
        run["stages"][stg] = record
        run["updated_at"] = now
        run["checkpoint_seq"] = seq
        run["latest_stage"] = stg
        if stg == "final":
            run["status"] = "finalized"
        saved_stages = [
            s for s in STAGES
            if isinstance(run["stages"].get(s), dict)
            and run["stages"][s].get("status") in ("saved", "passed")
            and run["stages"][s].get("payload_sha256")
        ]
        run["latest_completed_stage"] = saved_stages[-1] if saved_stages else None
        saved_candidates = [s for s in saved_stages if s in CANDIDATE_STAGES]
        run["latest_candidate_stage"] = saved_candidates[-1] if saved_candidates else None
        chk = {
            "seq": seq,
            "stage": stg,
            "version": version,
            "payload_sha256": payload_sha,
            "saved_at": now,
            "status": "saved",
        }
        run["latest_checkpoint"] = dict(chk)
        if not isinstance(run.get("checkpoints"), list):
            run["checkpoints"] = []
        run["checkpoints"].append(chk)

        # 1) stage artifact atomically.  Failure leaves old stage + run.json intact.
        _atomic_write_bytes(stage_path, stage_bytes)
        # 2) run index atomically.  Failure rolls the stage artifact back.
        try:
            _atomic_write_bytes(run_path, _encode_json(run))
        except Exception:
            try:
                if old_stage_bytes is None:
                    if stage_path.exists():
                        stage_path.unlink()
                else:
                    _atomic_write_bytes(stage_path, old_stage_bytes)
            except Exception:  # noqa: BLE001 - best-effort rollback, re-raise original
                pass
            if not had_run:
                for directory in (stages_dir, run_dir):
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
            raise
        return copy.deepcopy(record)

    def save_snapshots(self, run_id: Any, snapshot: Any, *,
                       meta: Mapping[str, Any] | None = None,
                       secrets: Iterable[str] = ()) -> dict[str, Any]:
        """Convenience: redact + save source snapshots (stage ``snapshots``)."""
        return self.save(run_id, "snapshots", snapshot, meta=meta, secrets=secrets)

    def save_candidate(self, run_id: Any, stage: Any, candidate: Any, *,
                       meta: Mapping[str, Any] | None = None,
                       secrets: Iterable[str] = ()) -> dict[str, Any]:
        """Convenience: save a candidate stage (raw/parsed/normalized/patched/final)."""
        stg = _validate_stage(stage)
        if stg not in CANDIDATE_STAGES:
            raise ArtifactValidationError(
                f"阶段 {stg!r} 不是候选阶段；候选阶段为 {', '.join(CANDIDATE_STAGES)}",
                code="ARTIFACT_STAGE_INVALID", run_id=str(run_id), stage=stg)
        return self.save(run_id, stg, candidate, meta=meta, secrets=secrets)

    # -- public API: load -------------------------------------------------
    def _load_envelope(self, run_id: Any, stage: Any) -> dict[str, Any]:
        rid, _, stages_dir = self._run_paths(run_id)
        stg = _validate_stage(stage)
        stage_path = stages_dir / f"{stg}.json"
        env = _read_json_object(
            stage_path,
            missing_message=f"阶段工件不存在：{rid}/{stg}",
            run_id=rid, stage=stg)
        if env.get("schema") != SOURCE_ARTIFACT_SCHEMA:
            raise ArtifactCorruptError(
                f"工件 schema 不匹配：{rid}/{stg}", code="ARTIFACT_CORRUPT",
                run_id=rid, stage=stg, detail=f"got {env.get('schema')!r}")
        if env.get("run_id") != rid or env.get("stage") != stg:
            raise ArtifactCorruptError(
                f"工件归属不匹配：{rid}/{stg}", code="ARTIFACT_CORRUPT",
                run_id=rid, stage=stg,
                detail=f"got run_id={env.get('run_id')!r} stage={env.get('stage')!r}")
        if "payload" not in env:
            raise ArtifactCorruptError(
                f"工件缺少 payload：{rid}/{stg}", code="ARTIFACT_CORRUPT",
                run_id=rid, stage=stg)
        digest = env.get("payload_sha256")
        if not isinstance(digest, str) or not digest:
            raise ArtifactCorruptError(
                f"工件缺少摘要：{rid}/{stg}", code="ARTIFACT_CORRUPT",
                run_id=rid, stage=stg)
        try:
            actual = sha256_text(canonical_json(env["payload"]))
        except (TypeError, ValueError) as exc:
            raise ArtifactCorruptError(
                f"工件 payload 不可规范化：{rid}/{stg}", code="ARTIFACT_CORRUPT",
                run_id=rid, stage=stg, detail=type(exc).__name__) from exc
        if actual != digest:
            raise ArtifactCorruptError(
                f"工件摘要不匹配（内容被篡改或写坏）：{rid}/{stg}",
                code="ARTIFACT_DIGEST_MISMATCH", run_id=rid, stage=stg,
                detail=f"expected={digest[:16]}… actual={actual[:16]}…")
        version = env.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ArtifactCorruptError(
                f"工件版本号无效：{rid}/{stg}", code="ARTIFACT_CORRUPT",
                run_id=rid, stage=stg)
        if not isinstance(env.get("saved_at"), str):
            raise ArtifactCorruptError(
                f"工件缺少保存时间：{rid}/{stg}", code="ARTIFACT_CORRUPT",
                run_id=rid, stage=stg)
        return env

    def load_record(self, run_id: Any, stage: Any) -> dict[str, Any]:
        """Return the verified envelope record for one stage (deep copy)."""
        return copy.deepcopy(self._load_envelope(run_id, stage))

    def load(self, run_id: Any, stage: Any) -> Any:
        """Return the verified payload for one stage (deep copy)."""
        return copy.deepcopy(self._load_envelope(run_id, stage)["payload"])

    # -- public API: governance ------------------------------------------
    def mark_stage(self, run_id: Any, stage: Any, status: Any, *,
                   detail: Any = None,
                   meta: Mapping[str, Any] | None = None,
                   secrets: Iterable[str] = ()) -> dict[str, Any]:
        """Update a stage's lifecycle status without touching its payload."""
        rid, run_dir, _ = self._run_paths(run_id)
        stg = _validate_stage(stage)
        if not isinstance(status, str) or status not in STAGE_STATUSES:
            raise ArtifactValidationError(
                f"未知阶段状态：{status!r}；支持 {', '.join(STAGE_STATUSES)}",
                code="ARTIFACT_STATUS_INVALID", run_id=rid, stage=stg)
        run = self._read_run(rid)
        now = self._now()
        secrets_tuple = tuple(str(s) for s in (secrets or ()) if s is not None)
        record = run["stages"].get(stg)
        if not isinstance(record, dict):
            record = {
                "stage": stg,
                "status": status,
                "version": 0,
                "saved_at": None,
                "updated_at": now,
                "status_updated_at": now,
                "checkpoint": None,
                "payload_sha256": None,
                "bytes": 0,
                "meta": {},
                "detail": None,
            }
        record = copy.deepcopy(record)
        record["status"] = status
        record["status_updated_at"] = now
        record["updated_at"] = now
        if detail is not None:
            clean_detail = sanitize_artifact_payload(detail, extra_secrets=secrets_tuple)
            record["detail"] = _json_normalize(clean_detail, what="detail", run_id=rid, stage=stg)
        if meta is not None:
            clean_meta = sanitize_artifact_payload(dict(meta), extra_secrets=secrets_tuple)
            clean_meta = _json_normalize(clean_meta, what="meta", run_id=rid, stage=stg)
            merged = dict(record.get("meta") or {})
            if isinstance(clean_meta, dict):
                merged.update(clean_meta)
            record["meta"] = merged
        run["stages"][stg] = record
        run["updated_at"] = now
        saved_stages = [
            s for s in STAGES
            if isinstance(run["stages"].get(s), dict)
            and run["stages"][s].get("status") in ("saved", "passed")
            and run["stages"][s].get("payload_sha256")
        ]
        run["latest_completed_stage"] = saved_stages[-1] if saved_stages else None
        saved_candidates = [s for s in saved_stages if s in CANDIDATE_STAGES]
        run["latest_candidate_stage"] = saved_candidates[-1] if saved_candidates else None
        _atomic_write_bytes(run_dir / "run.json", _encode_json(run))
        return copy.deepcopy(record)

    # -- public API: listing / runs --------------------------------------
    def _summary(self, run: Mapping[str, Any], mtime_ns: int = 0) -> dict[str, Any]:
        stages_out: dict[str, Any] = {}
        digests: dict[str, str] = {}
        raw_stages = run.get("stages") if isinstance(run.get("stages"), dict) else {}
        for stg in STAGES:
            rec = raw_stages.get(stg)
            if isinstance(rec, dict):
                stages_out[stg] = copy.deepcopy(rec)
                if rec.get("payload_sha256"):
                    digests[stg] = rec["payload_sha256"]
        return {
            "ok": True,
            "schema": SOURCE_ARTIFACT_STORE_SCHEMA,
            "run_id": run.get("run_id"),
            "created_at": run.get("created_at"),
            "updated_at": run.get("updated_at"),
            "status": run.get("status"),
            "latest_stage": run.get("latest_stage"),
            "latest_completed_stage": run.get("latest_completed_stage"),
            "latest_candidate_stage": run.get("latest_candidate_stage"),
            "latest_checkpoint": copy.deepcopy(run.get("latest_checkpoint")),
            "checkpoint_seq": run.get("checkpoint_seq", 0),
            "stage_count": len(digests),
            "digests": digests,
            "stages": stages_out,
            "_mtime_ns": mtime_ns,
        }

    def list(self, run_id: Any = None) -> list[dict[str, Any]]:
        """List stage records of a run, or all runs when ``run_id`` is None."""
        if run_id is None:
            return self.runs()
        rid = validate_run_id(run_id)
        run = self._read_run(rid)
        out: list[dict[str, Any]] = []
        for stg in STAGES:
            rec = run["stages"].get(stg)
            if isinstance(rec, dict):
                item = copy.deepcopy(rec)
                item.setdefault("stage", stg)
                out.append(item)
        return out

    def runs(self, *, include_corrupt: bool = False) -> list[dict[str, Any]]:
        """Return run summaries sorted most-recently-updated first."""
        summaries: list[dict[str, Any]] = []
        if not self.runs_dir.is_dir():
            return summaries
        try:
            entries = sorted(self.runs_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return summaries
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                rid = validate_run_id(entry.name)
            except ArtifactPathError:
                continue
            run_file = entry / "run.json"
            if not run_file.is_file():
                continue
            try:
                run = self._read_run(rid)
                mtime_ns = run_file.stat().st_mtime_ns
            except ArtifactStoreError as exc:
                if include_corrupt:
                    summaries.append({
                        "ok": False, "run_id": rid, "error": exc.code,
                        "message": str(exc), "updated_at": "", "stages": {},
                        "digests": {}, "_mtime_ns": 0,
                    })
                continue
            except OSError:
                continue
            summaries.append(self._summary(run, mtime_ns))
        summaries.sort(
            key=lambda s: (str(s.get("updated_at") or ""),
                           int(s.get("_mtime_ns") or 0), str(s.get("run_id") or "")),
            reverse=True)
        for item in summaries:
            item.pop("_mtime_ns", None)
        return summaries

    def latest_run(self) -> dict[str, Any] | None:
        """Return the most recently updated valid run summary, or None."""
        runs = self.runs()
        return runs[0] if runs else None

    def checkpoints(self, run_id: Any) -> list[dict[str, Any]]:
        """Return the checkpoint history recorded in the run index."""
        rid = validate_run_id(run_id)
        run = self._read_run(rid)
        history = run.get("checkpoints")
        return copy.deepcopy(history) if isinstance(history, list) else []

    # -- public API: resume / verify -------------------------------------
    def resume(self, run_id: Any, *,
               stages: Sequence[str] | None = None,
               include_failed: bool = False) -> dict[str, Any]:
        """Return the latest usable checkpoint (default: candidate stages).

        Stages are checked in canonical order; corrupt, missing or failed
        artifacts are skipped (reported in ``skipped``) so an earlier valid
        candidate can still be reused without repeating online LLM calls.
        """
        rid = validate_run_id(run_id)
        if stages is None:
            order = CANDIDATE_STAGES
        else:
            order = tuple(_validate_stage(s) for s in stages)
        run = self._read_run(rid)
        usable: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        latest_env: dict[str, Any] | None = None
        for stg in order:
            rec = run["stages"].get(stg)
            _, _, stages_dir = self._run_paths(rid)
            stage_path = stages_dir / f"{stg}.json"
            if not isinstance(rec, dict) and not stage_path.exists():
                continue
            status = rec.get("status") if isinstance(rec, dict) else None
            if status in ("failed", "skipped") and not include_failed:
                skipped.append({"stage": stg, "reason": "STATUS_" + str(status).upper()})
                continue
            try:
                env = self._load_envelope(rid, stg)
            except ArtifactNotFoundError:
                skipped.append({"stage": stg, "reason": "MISSING_ARTIFACT"})
                continue
            except ArtifactCorruptError as exc:
                skipped.append({"stage": stg, "reason": exc.code, "detail": str(exc)})
                continue
            usable.append({
                "stage": stg,
                "version": env["version"],
                "checkpoint": env.get("checkpoint"),
                "saved_at": env["saved_at"],
                "payload_sha256": env["payload_sha256"],
            })
            latest_env = env
        base: dict[str, Any] = {
            "ok": True,
            "run_id": rid,
            "usable_stages": usable,
            "skipped": skipped,
        }
        if latest_env is None:
            base.update({
                "found": False, "stage": None, "version": None,
                "checkpoint": None, "saved_at": None,
                "payload_sha256": None, "payload": None,
            })
            return base
        base.update({
            "found": True,
            "stage": latest_env["stage"],
            "version": latest_env["version"],
            "checkpoint": latest_env.get("checkpoint"),
            "saved_at": latest_env["saved_at"],
            "payload_sha256": latest_env["payload_sha256"],
            "payload": copy.deepcopy(latest_env["payload"]),
        })
        return base

    def checkpoint(self, run_id: Any, **kwargs: Any) -> dict[str, Any]:
        """Alias of :meth:`resume` (latest usable checkpoint with payload)."""
        return self.resume(run_id, **kwargs)

    def verify(self, run_id: Any) -> dict[str, Any]:
        """Verify every recorded stage artifact against the run index digests."""
        rid = validate_run_id(run_id)
        run = self._read_run(rid)
        issues: list[dict[str, Any]] = []
        checked = 0
        for stg in STAGES:
            rec = run["stages"].get(stg)
            if not isinstance(rec, dict) or not rec.get("payload_sha256"):
                continue
            try:
                env = self._load_envelope(rid, stg)
            except ArtifactStoreError as exc:
                issues.append({"stage": stg, "code": exc.code, "message": str(exc)})
                continue
            checked += 1
            if env.get("payload_sha256") != rec.get("payload_sha256"):
                issues.append({
                    "stage": stg, "code": "ARTIFACT_RUN_RECORD_MISMATCH",
                    "message": "工件摘要与运行索引不一致",
                })
            if env.get("version") != rec.get("version"):
                issues.append({
                    "stage": stg, "code": "ARTIFACT_VERSION_MISMATCH",
                    "message": "工件版本与运行索引不一致",
                })
        return {"ok": not issues, "run_id": rid, "checked": checked, "issues": issues}
