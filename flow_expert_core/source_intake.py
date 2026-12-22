"""Read-only source intake for the Flow Expert formal product.

This module is the first, minimal stage of "create a new flow copy from
source documents".  It does exactly one thing: given a manifest of generic
source descriptors (kind / URL / token) and an *injected* reader, it captures a
read-only snapshot with block/page pointers, deterministic content hashes and
a verification helper.

Design boundaries
-----------------
* No online/network calls and no filesystem writes happen here.  The caller
  injects the reader (Feishu adapter, local file reader, fake reader in tests).
* Nothing in this module is bound to a specific flow name, template or data
  root.  ``kind``/``url``/``token`` are generic source descriptors.
* Failures (permission denied, missing source, timeout, empty content, bad
  reader response) raise :class:`SourceReadError` with an explicit error code.
  Partial or fabricated content is never returned as a snapshot.
* Content hashes cover block pointers + exact text only, so they are stable
  across reads and change whenever the source content changes.
* :class:`FeishuSourceAdapter` turns the existing read-only Feishu docx read
  result (``get_doc_meta`` + ``list_doc_blocks`` raw blocks) into the same
  snapshot shape.  The lower-level read function is injected by the caller;
  this module still performs no network requests and no filesystem writes.
  The wiki/doc token must be provided explicitly by the caller and is passed
  verbatim to the injected reader; no URL scraping or token guessing happens.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence
from pathlib import Path

from .feishu_online import FeishuOnlineError, block_text
from .knowledge import canonical_json, mask_token, now_iso, sha256_text

SOURCE_INTAKE_SCHEMA = "flow.expert.source-intake/1.0"

# Generic source kinds; intentionally not tied to any business flow.
SUPPORTED_SOURCE_KINDS: tuple[str, ...] = ("wiki", "doc", "docx", "sheet", "file", "url", "local_text")


class SourceIntakeError(Exception):
    """Base error carrying a machine-readable code and optional source id."""

    code = "SOURCE_INTAKE_ERROR"

    def __init__(self, message: str, *, code: str | None = None,
                 source_id: str | None = None, detail: str | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.source_id = source_id
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": str(self),
            "source_id": self.source_id,
        }
        if self.detail:
            out["detail"] = self.detail
        return out


class EmptySourceError(SourceIntakeError):
    """The source manifest is missing/empty; nothing to read."""

    code = "SOURCE_LIST_EMPTY"


class SourceManifestError(SourceIntakeError):
    """The source manifest is structurally invalid."""

    code = "SOURCE_MANIFEST_INVALID"


class SourceReadError(SourceIntakeError):
    """A reader failed or produced unusable content; never fabricate."""

    code = "SOURCE_READ_FAILED"


@dataclass(frozen=True)
class SourceRequest:
    """One generic read-only source descriptor (never a flow-specific id)."""

    source_id: str
    kind: str
    token: str = ""
    url: str = ""
    title: str = ""


# A reader receives the validated request and returns a mapping with either
# ``blocks`` (preferred: [{"pointer": "...", "text": "..."}, ...]) or ``text``.
# It may optionally include ``title`` and ``meta``.  It must only read.
SourceReader = Callable[[SourceRequest], Mapping[str, Any] | str]

# Feishu source kinds this adapter can read.  Tokens for these kinds are always
# supplied by the caller; the adapter never resolves them from a URL or config.
FEISHU_DOC_KINDS: tuple[str, ...] = ("wiki", "doc", "docx")
FEISHU_SHEET_KINDS: tuple[str, ...] = ("sheet", "xlsx")

# Injected lower-level read function: ``read_doc(token)`` receives the caller's
# token verbatim and returns the existing Feishu docx read result.  Accepted
# shapes: ``{"meta": {...}, "blocks": [raw blocks]}``, ``(meta, blocks)``,
# a bare raw block list, or ``{"title", "revision_id", "blocks": [...]}}``.
FeishuDocReader = Callable[[str], Any]


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _feishu_payload_parts(source_id: str, raw: Any) -> tuple[Mapping[str, Any], list[Any]]:
    """Split an injected Feishu read result into ``(meta, raw docx blocks)``."""
    if raw is None:
        raise SourceReadError(
            f"来源 {source_id} 的飞书只读读取函数未返回任何内容，拒绝生成空快照",
            source_id=source_id, code="SOURCE_EMPTY_CONTENT")
    if isinstance(raw, (str, bytes)):
        raise SourceReadError(
            f"来源 {source_id} 的飞书读取结果仅含纯文本，缺少 block_id，无法保留 pointer/块ID",
            source_id=source_id, code="SOURCE_BAD_RESPONSE")
    if isinstance(raw, Mapping):
        meta_raw = raw.get("meta")
        meta: Mapping[str, Any] = meta_raw if isinstance(meta_raw, Mapping) else {}
        if "blocks" in raw:
            raw_blocks = raw.get("blocks")
            if isinstance(raw_blocks, (list, tuple)):
                return meta, list(raw_blocks)
            if isinstance(raw_blocks, int) and not isinstance(raw_blocks, bool) and "tables" in raw:
                raise SourceReadError(
                    f"来源 {source_id} 的读取结果是 doc_writer 表格 readback（仅含标题/表格，正文段落不完整），"
                    "拒绝生成不完整快照；请注入返回 meta + 原始 list_doc_blocks 列表的只读读取函数",
                    source_id=source_id, code="SOURCE_BAD_RESPONSE",
                    detail="doc_writer.read_doc_document readback is lossy for source intake")
            raise SourceReadError(
                f"来源 {source_id} 的飞书读取结果 blocks 字段必须是原始块列表",
                source_id=source_id, code="SOURCE_BAD_RESPONSE",
                detail=f"got {type(raw_blocks).__name__}")
        items = raw.get("items")
        if isinstance(items, (list, tuple)):
            return meta, list(items)
        raise SourceReadError(
            f"来源 {source_id} 的飞书读取结果缺少 blocks 块列表",
            source_id=source_id, code="SOURCE_BAD_RESPONSE")
    if (isinstance(raw, tuple) and len(raw) == 2
            and isinstance(raw[0], Mapping) and isinstance(raw[1], (list, tuple))):
        return raw[0], list(raw[1])
    if isinstance(raw, (list, tuple)):
        return {}, list(raw)
    raise SourceReadError(
        f"来源 {source_id} 的飞书读取结果格式无效：需要对象、块列表或 (meta, blocks)",
        source_id=source_id, code="SOURCE_BAD_RESPONSE",
        detail=f"got {type(raw).__name__}")


def _feishu_result_to_payload(request: SourceRequest, raw: Any) -> dict[str, Any]:
    """Convert raw Feishu docx blocks into the generic SourceReader payload.

    Only text-bearing blocks become snapshot blocks; their original block_id is
    kept both as ``pointer`` and as ``block_id`` so pointers stay traceable to
    the source document.  Non-text blocks (root, image, table container, ...)
    carry no readable text via ``block_text`` and are counted, never invented.
    """
    meta_in, raw_blocks = _feishu_payload_parts(request.source_id, raw)
    blocks_out: list[dict[str, Any]] = []
    skipped = 0
    for idx, rb in enumerate(raw_blocks, start=1):
        if not isinstance(rb, Mapping):
            raise SourceReadError(
                f"来源 {request.source_id} 的飞书第 {idx} 个块格式无效",
                source_id=request.source_id, code="SOURCE_BAD_RESPONSE")
        text = block_text(rb)
        if not isinstance(text, str) or not text.strip():
            skipped += 1
            continue
        block_id = _text(rb.get("block_id"))
        if not block_id:
            raise SourceReadError(
                f"来源 {request.source_id} 的飞书第 {idx} 个文本块缺少 block_id，无法保留 pointer/块ID",
                source_id=request.source_id, code="SOURCE_BAD_RESPONSE")
        block_out: dict[str, Any] = {"pointer": block_id, "block_id": block_id, "text": text}
        if rb.get("block_type") is not None:
            block_out["block_type"] = rb.get("block_type")
        blocks_out.append(block_out)
    if not blocks_out:
        raise SourceReadError(
            f"来源 {request.source_id} 的飞书读取结果没有可读文本块，拒绝生成空快照",
            source_id=request.source_id, code="SOURCE_EMPTY_CONTENT")
    title = _text(meta_in.get("title"))
    if not title and isinstance(raw, Mapping):
        title = _text(raw.get("title"))
    revision_id = meta_in.get("revision_id")
    if revision_id is None and isinstance(raw, Mapping):
        revision_id = raw.get("revision_id")
    meta_out: dict[str, Any] = {
        "provider": "feishu",
        "doc_kind": request.kind,
        "raw_block_count": len(raw_blocks),
        "text_block_count": len(blocks_out),
        "skipped_non_text_blocks": skipped,
    }
    if revision_id is not None and str(revision_id).strip():
        meta_out["revision_id"] = revision_id
    # document_id is intentionally not copied: Feishu may return the raw token
    # as document_id, which must never be persisted in a snapshot.
    return {"title": title, "blocks": blocks_out, "meta": meta_out}


def _feishu_read_error(request: SourceRequest, exc: BaseException) -> SourceReadError:
    """Map a lower-level read failure to a typed SourceReadError (token-safe)."""
    token = _text(request.token)

    def _scrub(value: Any) -> str:
        text = str(value)
        if token:
            text = text.replace(token, mask_token(token))
        return text

    is_feishu = isinstance(exc, FeishuOnlineError)
    http_status = getattr(exc, "http_status", None) if is_feishu else None
    reason = str(getattr(exc, "reason", "") or "").lower() if is_feishu else ""
    stage = str(getattr(exc, "stage", "") or "") if is_feishu else ""
    api_code = getattr(exc, "api_code", None) if is_feishu else None
    if (isinstance(exc, PermissionError) or http_status == 403
            or "permission" in reason or "forbidden" in reason or stage == "permission"):
        code = "SOURCE_PERMISSION_DENIED"
        message = f"来源 {request.source_id} 无读取权限，未生成快照"
    elif (isinstance(exc, FileNotFoundError) or http_status == 404
          or "not_found" in reason or stage == "not_found"):
        code = "SOURCE_NOT_FOUND"
        message = f"来源 {request.source_id} 不存在或不可访问，未生成快照"
    elif isinstance(exc, TimeoutError) or "timeout" in reason or "timed_out" in reason:
        code = "SOURCE_TIMEOUT"
        message = f"来源 {request.source_id} 读取超时，未生成快照"
    else:
        code = "SOURCE_READ_FAILED"
        message = f"来源 {request.source_id} 读取失败，未生成快照"
    if is_feishu:
        parts: list[str] = []
        if stage:
            parts.append(f"stage={stage}")
        if reason:
            parts.append(f"reason={reason}")
        if http_status is not None:
            parts.append(f"http_status={http_status}")
        if api_code is not None:
            parts.append(f"api_code={api_code}")
        detail = _scrub("; ".join(parts) or "FeishuOnlineError")
    else:
        detail = _scrub(f"{type(exc).__name__}: {str(exc)[:200]}")
    return SourceReadError(message, source_id=request.source_id, code=code, detail=detail)


class FeishuSourceAdapter:
    """Read-only :data:`SourceReader` adapting injected Feishu docx reads.

    ``read_doc`` is the only I/O boundary: it receives the caller-provided
    token verbatim and returns the existing Feishu docx read result (raw
    ``list_doc_blocks`` blocks plus ``get_doc_meta`` metadata, or a bare block
    list / ``(meta, blocks)`` tuple).  This class itself performs no network
    requests and no file writes.  Tokens for ``wiki`` / ``doc`` / ``docx``
    sources must come from the caller; a URL-only source is rejected with
    ``SOURCE_TOKEN_MISSING`` instead of scraping/resolving tokens online.
    A ``wiki`` node token is forwarded unchanged; if it must be resolved to a
    docx token, that lookup is owned by the injected ``read_doc`` function,
    never by this module.
    """

    def __init__(self, read_doc: FeishuDocReader, read_sheet: Any = None) -> None:
        if not callable(read_doc):
            raise SourceReadError(
                "FeishuSourceAdapter 需要可调用的底层只读文档读取函数",
                code="SOURCE_READER_MISSING")
        self._read_doc = read_doc
        self._read_sheet = read_sheet

    def __call__(self, request: SourceRequest) -> dict[str, Any]:
        kind = _text(request.kind).lower()
        if kind in FEISHU_SHEET_KINDS and callable(self._read_sheet):
            token = _text(request.token)
            if not token:
                raise SourceReadError("飞书表格来源缺少token", source_id=request.source_id, code="SOURCE_TOKEN_MISSING")
            try:
                raw = self._read_sheet(token)
            except SourceReadError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise _feishu_read_error(request, exc) from exc
            return _feishu_result_to_payload(request, raw)
        if kind not in FEISHU_DOC_KINDS:
            raise SourceReadError(
                f"来源 {request.source_id} 的类型 {kind or '<空>'} 不是飞书文档类型"
                f"（仅支持 {', '.join(FEISHU_DOC_KINDS)}）",
                source_id=request.source_id, code="SOURCE_KIND_UNSUPPORTED")
        token = _text(request.token)
        if not token:
            raise SourceReadError(
                f"来源 {request.source_id}（{kind}）缺少 token：飞书 wiki/doc token 须由调用方显式提供，"
                "适配器不自动解析 URL 或线上查找",
                source_id=request.source_id, code="SOURCE_TOKEN_MISSING")
        try:
            raw = self._read_doc(token)
        except SourceReadError:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped to a typed source error
            raise _feishu_read_error(request, exc) from exc
        return _feishu_result_to_payload(request, raw)


def feishu_doc_reader_from_adapter(adapter: Any) -> FeishuDocReader:
    """Build a ``read_doc`` function from an existing read-only doc adapter.

    Compatible with objects exposing ``get_doc_meta(token)`` and
    ``list_doc_blocks(token)`` (e.g. ``feishu_online.ReadOnlyAdapter``).
    Only these two read methods are ever called; construction/credentials stay
    with the caller.
    """
    get_meta = getattr(adapter, "get_doc_meta", None)
    list_blocks = getattr(adapter, "list_doc_blocks", None)
    if not callable(get_meta) or not callable(list_blocks):
        raise SourceReadError(
            "底层对象缺少只读文档读取方法 get_doc_meta / list_doc_blocks",
            code="SOURCE_READER_MISSING")

    def _read(token: str) -> dict[str, Any]:
        meta = get_meta(token)
        blocks = list_blocks(token)
        return {"meta": meta if isinstance(meta, Mapping) else {}, "blocks": blocks}

    return _read


class LocalTextSourceReader:
    """Read an explicit local UTF-8 text file as a source, read-only.

    ``request.token`` is the absolute path. A leading JSON metadata line
    (title/token/chars cache wrapper) is removed; the remaining non-empty
    lines become pointer-addressed blocks and are hashed, never executed.
    """

    def __call__(self, request: SourceRequest) -> dict[str, Any]:
        if _text(request.kind).lower() != "local_text":
            raise SourceReadError("本地文本reader只接受local_text来源", source_id=request.source_id, code="SOURCE_KIND_UNSUPPORTED")
        path = Path(_text(request.token))
        if not path.is_absolute():
            raise SourceReadError("local_text来源必须是绝对路径", source_id=request.source_id, code="SOURCE_LOCAL_PATH_REQUIRED")
        if not path.is_file():
            raise FileNotFoundError(str(path))
        if path.stat().st_size > 5 * 1024 * 1024:
            raise SourceReadError("本地来源超过5MB上限", source_id=request.source_id, code="SOURCE_TOO_LARGE")
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        title = request.title
        body_start = 0
        if lines:
            try:
                meta = json.loads(lines[0])
                if isinstance(meta, dict) and meta.get("title") and any(k in meta for k in ("kind", "token", "obj_type")):
                    title = title or str(meta.get("title") or "")
                    body_start = 1
            except Exception:  # noqa: BLE001 - plain text source
                pass
        blocks = [{"pointer": f"line:{i}", "text": line}
                  for i, line in enumerate(lines[body_start:], start=body_start + 1) if line.strip()]
        if not blocks:
            raise SourceReadError("本地来源没有可读取正文", source_id=request.source_id, code="SOURCE_EMPTY_CONTENT")
        return {"title": title or path.stem, "blocks": blocks, "meta": {"origin": "local_text"}}


def validate_source_manifest(sources: Sequence[SourceRequest | Mapping[str, Any]] | None) -> list[SourceRequest]:
    """Validate and normalize a source manifest.

    Rejects empty manifests, unknown kinds, entries without URL/token, and
    duplicate source ids or duplicate (kind, url, token) targets.
    """
    if sources is None or isinstance(sources, (str, bytes, Mapping)):
        raise EmptySourceError("来源清单为空：至少需要一个来源") if not sources else SourceManifestError(
            "来源清单必须是来源列表，而不是单个对象/字符串")
    items = list(sources)
    if not items:
        raise EmptySourceError("来源清单为空：至少需要一个来源")

    requests: list[SourceRequest] = []
    seen_ids: set[str] = set()
    seen_targets: set[tuple[str, str, str]] = set()
    for idx, item in enumerate(items, start=1):
        if isinstance(item, SourceRequest):
            raw: Mapping[str, Any] = {
                "source_id": item.source_id, "kind": item.kind,
                "token": item.token, "url": item.url, "title": item.title,
            }
        elif isinstance(item, Mapping):
            raw = item
        else:
            raise SourceManifestError(
                f"第 {idx} 个来源格式无效：需要 SourceRequest 或对象",
                detail=f"got {type(item).__name__}")
        source_id = _text(raw.get("source_id") if raw.get("source_id") is not None else raw.get("id"))
        if not source_id:
            source_id = f"source-{idx}"
        kind = _text(raw.get("kind") or raw.get("source_type") or raw.get("type")).lower()
        token = _text(raw.get("token"))
        url = _text(raw.get("url"))
        title = _text(raw.get("title"))
        if kind not in SUPPORTED_SOURCE_KINDS:
            raise SourceManifestError(
                f"来源 {source_id} 的类型无效：{kind or '<空>'}；支持 {', '.join(SUPPORTED_SOURCE_KINDS)}",
                source_id=source_id, code="SOURCE_KIND_UNSUPPORTED")
        if not token and not url:
            raise SourceManifestError(
                f"来源 {source_id} 缺少 token 或 URL，无法读取",
                source_id=source_id, code="SOURCE_TARGET_MISSING")
        if source_id in seen_ids:
            raise SourceManifestError(f"来源 id 重复：{source_id}", source_id=source_id,
                                      code="SOURCE_ID_DUPLICATE")
        target = (kind, url, sha256_text(token) if token else "")
        if target in seen_targets:
            raise SourceManifestError(f"来源目标重复：{source_id}", source_id=source_id,
                                      code="SOURCE_TARGET_DUPLICATE")
        seen_ids.add(source_id)
        seen_targets.add(target)
        requests.append(SourceRequest(source_id=source_id, kind=kind, token=token, url=url, title=title))
    return requests


def compute_content_sha256(blocks: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic content hash over ordered block pointers + exact text."""
    body = [{"pointer": str(b.get("pointer") or ""), "text": str(b.get("text") or "")} for b in blocks]
    return sha256_text(canonical_json(body))


def _normalize_blocks(source_id: str, raw: Mapping[str, Any] | str | None) -> list[dict[str, Any]]:
    if raw is None:
        raise SourceReadError(f"来源 {source_id} 未返回任何内容，拒绝生成空快照",
                              source_id=source_id, code="SOURCE_EMPTY_CONTENT")
    if isinstance(raw, str):
        payload: Mapping[str, Any] = {"blocks": [{"text": raw}]}
    elif isinstance(raw, Mapping):
        payload = raw
    else:
        raise SourceReadError(
            f"来源 {source_id} 读取结果格式无效：需要对象或文本",
            source_id=source_id, code="SOURCE_BAD_RESPONSE",
            detail=f"got {type(raw).__name__}")
    raw_blocks: Any
    if "blocks" in payload:
        raw_blocks = payload.get("blocks")
    elif "text" in payload:
        raw_blocks = [{"text": payload.get("text")}]
    else:
        raw_blocks = None
    if not isinstance(raw_blocks, (list, tuple)) or not raw_blocks:
        raise SourceReadError(f"来源 {source_id} 未返回任何内容，拒绝生成空快照",
                              source_id=source_id, code="SOURCE_EMPTY_CONTENT")
    blocks: list[dict[str, Any]] = []
    seen_pointers: set[str] = set()
    for idx, rb in enumerate(raw_blocks, start=1):
        if isinstance(rb, str):
            rb = {"text": rb}
        if not isinstance(rb, Mapping):
            raise SourceReadError(
                f"来源 {source_id} 第 {idx} 个内容块格式无效",
                source_id=source_id, code="SOURCE_BAD_RESPONSE")
        text = rb.get("text")
        if not isinstance(text, str) or not text.strip():
            raise SourceReadError(
                f"来源 {source_id} 第 {idx} 个内容块为空，拒绝编造或填充",
                source_id=source_id, code="SOURCE_EMPTY_CONTENT")
        pointer = _text(rb.get("pointer") or rb.get("locator") or f"block:{idx}")
        if pointer in seen_pointers:
            raise SourceReadError(
                f"来源 {source_id} 的内容块 pointer 重复：{pointer}",
                source_id=source_id, code="SOURCE_DUPLICATE_POINTER")
        seen_pointers.add(pointer)
        block: dict[str, Any] = {
            "pointer": pointer,
            "text": text,
            "sha256": sha256_text(text),
        }
        block_id = _text(rb.get("block_id"))
        if block_id:
            block["block_id"] = block_id
        if rb.get("block_type") is not None:
            block["block_type"] = rb.get("block_type")
        blocks.append(block)
    return blocks


def _read_one(request: SourceRequest, reader: SourceReader, read_at: str) -> dict[str, Any]:
    if not callable(reader):
        raise SourceReadError("未提供可调用的只读来源读取器", code="SOURCE_READER_MISSING")
    try:
        raw = reader(request)
    except SourceReadError:
        raise
    except PermissionError as exc:
        raise SourceReadError(
            f"来源 {request.source_id} 无读取权限，未生成快照",
            source_id=request.source_id, code="SOURCE_PERMISSION_DENIED",
            detail=type(exc).__name__) from exc
    except FileNotFoundError as exc:
        raise SourceReadError(
            f"来源 {request.source_id} 不存在或不可访问，未生成快照",
            source_id=request.source_id, code="SOURCE_NOT_FOUND",
            detail=type(exc).__name__) from exc
    except TimeoutError as exc:
        raise SourceReadError(
            f"来源 {request.source_id} 读取超时，未生成快照",
            source_id=request.source_id, code="SOURCE_TIMEOUT",
            detail=type(exc).__name__) from exc
    except Exception as exc:  # explicit failure, never fabricate
        raise SourceReadError(
            f"来源 {request.source_id} 读取失败，未生成快照",
            source_id=request.source_id, code="SOURCE_READ_FAILED",
            detail=f"{type(exc).__name__}: {str(exc)[:200]}") from exc

    blocks = _normalize_blocks(request.source_id, raw)
    payload = raw if isinstance(raw, Mapping) else {}
    title = request.title or _text(payload.get("title"))
    meta = payload.get("meta")
    token_digest = sha256_text(request.token) if request.token else ""
    item_body = {
        "source_id": request.source_id,
        "kind": request.kind,
        "url": request.url,
        "token_sha256": token_digest,
        "content_sha256": compute_content_sha256(blocks),
    }
    return {
        "source_id": request.source_id,
        "kind": request.kind,
        "url": request.url,
        "token_masked": mask_token(request.token) if request.token else "",
        "token_sha256": token_digest,
        "title": title,
        "read_at": read_at,
        "readonly": True,
        "content_sha256": item_body["content_sha256"],
        "block_count": len(blocks),
        "blocks": blocks,
        "meta": copy.deepcopy(dict(meta)) if isinstance(meta, Mapping) else {},
        "snapshot_sha256": sha256_text(canonical_json(item_body)),
    }


def _manifest_sha256(sources: Sequence[Mapping[str, Any]]) -> str:
    descriptors = [{
        "source_id": s.get("source_id"),
        "kind": s.get("kind"),
        "url": s.get("url"),
        "token_sha256": s.get("token_sha256"),
        "content_sha256": s.get("content_sha256"),
    } for s in sources]
    return sha256_text(canonical_json(descriptors))


def read_source_snapshot(
    sources: Sequence[SourceRequest | Mapping[str, Any]] | None,
    *,
    reader: SourceReader,
    clock: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Read all sources read-only and return a verifiable snapshot.

    All-or-nothing: if any source fails, a typed :class:`SourceIntakeError` is
    raised and no partial snapshot is returned.
    """
    requests = validate_source_manifest(sources)
    if not callable(reader):
        raise SourceReadError("未提供可调用的只读来源读取器", code="SOURCE_READER_MISSING")
    now = clock or now_iso
    try:
        read_at = str(now())
    except Exception as exc:
        raise SourceIntakeError("读取时钟失败", code="SOURCE_CLOCK_FAILED",
                                detail=f"{type(exc).__name__}: {str(exc)[:200]}") from exc
    items = [_read_one(request, reader, read_at) for request in requests]
    return {
        "ok": True,
        "schema": SOURCE_INTAKE_SCHEMA,
        "readonly": True,
        "read_at": read_at,
        "source_count": len(items),
        "manifest_sha256": _manifest_sha256(items),
        "sources": items,
    }


def verify_source_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Recompute hashes/pointers and report manifest integrity issues."""
    issues: list[dict[str, Any]] = []
    if not isinstance(snapshot, Mapping):
        return {"ok": False, "issues": [{"code": "SNAPSHOT_NOT_OBJECT"}]}
    if snapshot.get("schema") != SOURCE_INTAKE_SCHEMA:
        issues.append({"code": "SNAPSHOT_SCHEMA_INVALID", "got": snapshot.get("schema")})
    sources = snapshot.get("sources")
    if not isinstance(sources, list) or not sources:
        issues.append({"code": "SNAPSHOT_SOURCES_EMPTY"})
        return {"ok": False, "issues": issues}
    seen_ids: set[str] = set()
    recomputed_sources: list[dict[str, Any]] = []
    for s in sources:
        if not isinstance(s, Mapping):
            issues.append({"code": "SNAPSHOT_SOURCE_INVALID"})
            continue
        sid = str(s.get("source_id") or "")
        if not sid:
            issues.append({"code": "SNAPSHOT_SOURCE_ID_MISSING"})
        elif sid in seen_ids:
            issues.append({"code": "SNAPSHOT_SOURCE_ID_DUPLICATE", "source_id": sid})
        seen_ids.add(sid)
        blocks = s.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            issues.append({"code": "SNAPSHOT_BLOCKS_EMPTY", "source_id": sid})
            recomputed_sources.append(dict(s))
            continue
        pointers: set[str] = set()
        for b in blocks:
            if not isinstance(b, Mapping):
                issues.append({"code": "SNAPSHOT_BLOCK_INVALID", "source_id": sid})
                continue
            p = str(b.get("pointer") or "")
            t = b.get("text")
            if not p or not isinstance(t, str):
                issues.append({"code": "SNAPSHOT_BLOCK_INVALID", "source_id": sid})
                continue
            if p in pointers:
                issues.append({"code": "SNAPSHOT_POINTER_DUPLICATE", "source_id": sid, "pointer": p})
            pointers.add(p)
            if b.get("sha256") != sha256_text(t):
                issues.append({"code": "SNAPSHOT_BLOCK_HASH_MISMATCH", "source_id": sid, "pointer": p})
        actual_content = compute_content_sha256(blocks)
        if s.get("content_sha256") != actual_content:
            issues.append({"code": "SNAPSHOT_CONTENT_HASH_MISMATCH", "source_id": sid,
                           "expected": s.get("content_sha256"), "actual": actual_content})
        item_body = {
            "source_id": s.get("source_id"),
            "kind": s.get("kind"),
            "url": s.get("url"),
            "token_sha256": s.get("token_sha256"),
            "content_sha256": actual_content,
        }
        if s.get("snapshot_sha256") != sha256_text(canonical_json(item_body)):
            issues.append({"code": "SNAPSHOT_ITEM_HASH_MISMATCH", "source_id": sid})
        recomputed_sources.append({**dict(s), "content_sha256": actual_content})
    if snapshot.get("source_count") != len(sources):
        issues.append({"code": "SNAPSHOT_COUNT_MISMATCH",
                       "expected": snapshot.get("source_count"), "actual": len(sources)})
    actual_manifest = _manifest_sha256(recomputed_sources)
    if snapshot.get("manifest_sha256") != actual_manifest:
        issues.append({"code": "SNAPSHOT_MANIFEST_HASH_MISMATCH",
                       "expected": snapshot.get("manifest_sha256"), "actual": actual_manifest})
    return {"ok": not issues, "issues": issues}


__all__ = [
    "SOURCE_INTAKE_SCHEMA",
    "SUPPORTED_SOURCE_KINDS",
    "FEISHU_DOC_KINDS",
    "SourceIntakeError",
    "EmptySourceError",
    "SourceManifestError",
    "SourceReadError",
    "SourceRequest",
    "SourceReader",
    "FeishuDocReader",
    "FeishuSourceAdapter",
    "feishu_doc_reader_from_adapter",
    "validate_source_manifest",
    "compute_content_sha256",
    "read_source_snapshot",
    "verify_source_snapshot",
]
