"""Draft gate: provenance/seal gate + QualityGuard gate for FlowModel drafts.

This is a standalone, pure-function module for the Flow Expert formal product.
It sits between source snapshots and a FlowModel *draft*:

1. Accepts verified source snapshots (a manifest snapshot as returned by
   :func:`flow_expert_core.source_intake.read_source_snapshot`, a list of source
   snapshot items, or a list of such snapshots) and either a caller-injected
   ``model_builder(snapshot) -> dict`` or a directly supplied draft dict.
2. Verifies the snapshots' integrity/hashes and the draft's top-level shape,
   then reads any source references already present in the draft.  A draft may
   not reference a source that was not provided, nor a hash that does not match
   the provided snapshots.
3. Stamps a provenance marker (top level, mirrored under ``meta`` so it
   survives ``FlowModel.from_dict``/``to_dict`` round-trips) carrying the
   content/snapshot hashes of every source, the manifest hashes and the
   aggregate source-set hash.  Callers cannot forge or drop this marker: the
   gate always overwrites it from the verified inputs.  Snapshot content,
   raw tokens, URLs and titles are never copied into the marker.
4. Runs the existing :class:`flow_expert_core.quality_guard.QualityGuard` on
   the sealed draft via :func:`run_quality_guard` and returns its report plus a
   ``passed`` boolean.
5. Preserves ``assumptions_pending_confirmation`` verbatim (order and content);
   it is never cleared or auto-confirmed.  A draft that still has pending
   assumptions and also claims to be finalized/confirmed is rejected.  The
   marker always says ``status="draft"`` / ``finalized=False``.

Design boundaries
-----------------
* No network calls, no filesystem reads or writes, no clock, no git: the module
  is deterministic and works entirely in memory.  The only external hooks are
  the injected ``model_builder``, the guard factory and an optional in-memory
  ``GuardPolicy``.  The default policy is ``GuardPolicy()`` (dataclass defaults,
  no file read); callers that want the bundled policy pass
  ``GuardPolicy.load_default()`` explicitly.
* Nothing here is bound to a specific flow name, role, activity code or
  template.  Required top-level fields are derived from :class:`FlowModel`.
* Fail-closed: every structural/provenance/guard failure returns a
  :class:`DraftGateResult` with ``ok=False``, ``passed=False``, an explicit
  machine-readable ``code`` and ``draft=None`` (no usable model).  Set
  ``strict=True`` to raise :class:`DraftGateError` instead.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, fields
from typing import Any, Callable, Mapping, Sequence

from .knowledge import canonical_json, sha256_text
from .model import FlowModel
from .policy import GuardPolicy
from .quality_guard import QualityGuard
from .source_intake import compute_content_sha256, verify_source_snapshot

__all__ = [
    "DRAFT_GATE_SCHEMA",
    "DRAFT_PROVENANCE_SCHEMA",
    "REQUIRED_DRAFT_FIELDS",
    "DRAFT_NOT_OBJECT",
    "DRAFT_REQUIRED_FIELD_MISSING",
    "DRAFT_FIELD_TYPE_INVALID",
    "DRAFT_INPUT_MISSING",
    "DRAFT_INPUT_AMBIGUOUS",
    "DRAFT_BUILDER_NOT_CALLABLE",
    "DRAFT_BUILDER_FAILED",
    "DRAFT_SOURCES_EMPTY",
    "DRAFT_SOURCE_SNAPSHOT_INVALID",
    "DRAFT_SOURCE_HASH_MISMATCH",
    "DRAFT_UNKNOWN_SOURCE_REF",
    "DRAFT_SOURCE_REF_INVALID",
    "DRAFT_PENDING_ASSUMPTIONS_FINALIZED",
    "DRAFT_QUALITY_GUARD_FAILED",
    "DRAFT_QUALITY_GUARD_ERROR",
    "DRAFT_INVALID",
    "GuardFactory",
    "ModelBuilder",
    "DraftGateError",
    "DraftGateResult",
    "run_quality_guard",
    "seal_draft",
]

DRAFT_GATE_SCHEMA = "flow-expert.draft-gate/1.0"
DRAFT_PROVENANCE_SCHEMA = "flow-expert.draft-provenance/1.0"

# Explicit machine-readable error codes (never silently degrade).
DRAFT_NOT_OBJECT = "DRAFT_NOT_OBJECT"
DRAFT_REQUIRED_FIELD_MISSING = "DRAFT_REQUIRED_FIELD_MISSING"
DRAFT_FIELD_TYPE_INVALID = "DRAFT_FIELD_TYPE_INVALID"
DRAFT_INPUT_MISSING = "DRAFT_INPUT_MISSING"
DRAFT_INPUT_AMBIGUOUS = "DRAFT_INPUT_AMBIGUOUS"
DRAFT_BUILDER_NOT_CALLABLE = "DRAFT_BUILDER_NOT_CALLABLE"
DRAFT_BUILDER_FAILED = "DRAFT_BUILDER_FAILED"
DRAFT_SOURCES_EMPTY = "DRAFT_SOURCES_EMPTY"
DRAFT_SOURCE_SNAPSHOT_INVALID = "DRAFT_SOURCE_SNAPSHOT_INVALID"
DRAFT_SOURCE_HASH_MISMATCH = "DRAFT_SOURCE_HASH_MISMATCH"
DRAFT_UNKNOWN_SOURCE_REF = "DRAFT_UNKNOWN_SOURCE_REF"
DRAFT_SOURCE_REF_INVALID = "DRAFT_SOURCE_REF_INVALID"
DRAFT_PENDING_ASSUMPTIONS_FINALIZED = "DRAFT_PENDING_ASSUMPTIONS_FINALIZED"
DRAFT_QUALITY_GUARD_FAILED = "DRAFT_QUALITY_GUARD_FAILED"
DRAFT_QUALITY_GUARD_ERROR = "DRAFT_QUALITY_GUARD_ERROR"
DRAFT_INVALID = "DRAFT_INVALID"

# A FlowModel dict carries every canonical top-level field of FlowModel.  The
# tuple is derived from the dataclass so it stays process-agnostic and does not
# drift when the model evolves.  Callers may override via ``required_fields``.
REQUIRED_DRAFT_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(FlowModel))

_SCALAR_FIELDS = frozenset({"schema_version"})
_OBJECT_FIELDS = frozenset({"process", "extras", "meta"})
_SPECIAL_LIST_FIELDS = frozenset({"assumptions_pending_confirmation"})

_HASH_ISSUE_CODES = frozenset({
    "SNAPSHOT_BLOCK_HASH_MISMATCH",
    "SNAPSHOT_CONTENT_HASH_MISMATCH",
    "SNAPSHOT_ITEM_HASH_MISMATCH",
    "SNAPSHOT_MANIFEST_HASH_MISMATCH",
})

_REF_HASH_KEYS = ("content_sha256", "content_hash", "source_sha256", "snapshot_sha256", "sha256")
_PROVENANCE_CONTEXT_KEYS = frozenset({
    "provenance", "source_snapshots", "source_snapshot", "source_refs", "source_manifest",
})
_FINAL_STATUS_VALUES = frozenset({
    "final", "finalized", "final_snapshot", "finalsnapshot", "sealed", "confirmed",
    "closed", "定稿", "已定稿", "已确认", "已封板",
})

ModelBuilder = Callable[[dict[str, Any]], Any]
GuardFactory = Callable[[GuardPolicy], Any]


@dataclass
class _SourceRecord:
    """Verified in-memory source snapshot item (never leaves the gate raw)."""

    source_id: str
    kind: str
    content_sha256: str
    snapshot_sha256: str
    block_count: int
    blocks: list[dict[str, Any]]
    raw: dict[str, Any]


@dataclass(frozen=True)
class DraftGateResult:
    """Immutable-by-convention outcome of :func:`seal_draft`.

    ``draft`` is a usable sealed draft only when ``ok`` (and ``passed``) is
    True; on any failure it is None.  ``guard_report`` is the serialized
    ``GuardReport`` when QualityGuard actually ran.  ``quality_passed`` is the
    guard-only verdict (None if the guard was not reached).
    """

    ok: bool
    passed: bool
    code: str | None = None
    errors: tuple[dict[str, Any], ...] = ()
    draft: dict[str, Any] | None = None
    provenance: dict[str, Any] | None = None
    source_snapshots: tuple[dict[str, Any], ...] = ()
    assumptions_pending_confirmation: tuple[Any, ...] = ()
    guard_report: dict[str, Any] | None = None
    quality_passed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": DRAFT_GATE_SCHEMA,
            "ok": self.ok,
            "passed": self.passed,
            "code": self.code,
            "errors": [copy.deepcopy(e) for e in self.errors],
            "draft": copy.deepcopy(self.draft),
            "provenance": copy.deepcopy(self.provenance),
            "source_snapshots": [copy.deepcopy(x) for x in self.source_snapshots],
            "assumptions_pending_confirmation": [
                copy.deepcopy(x) for x in self.assumptions_pending_confirmation
            ],
            "guard_report": copy.deepcopy(self.guard_report),
            "quality_passed": self.quality_passed,
        }


class DraftGateError(Exception):
    """Raised by ``seal_draft(..., strict=True)`` when the gate rejects."""

    def __init__(self, result: DraftGateResult):
        self.result = result
        self.code = result.code
        message = result.errors[0]["message"] if result.errors else "draft gate rejected"
        super().__init__(f"{result.code}: {message}")


def _error(code: str, message: str, **detail: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message}
    if detail:
        item["detail"] = detail
    return item


def _rejected(errors: Sequence[dict[str, Any]]) -> DraftGateResult:
    items = tuple(copy.deepcopy(dict(e)) for e in errors)
    return DraftGateResult(
        ok=False,
        passed=False,
        code=items[0]["code"] if items else DRAFT_INVALID,
        errors=items,
        draft=None,
    )


# ---------------------------------------------------------------------------
# Source snapshot normalization / verification
# ---------------------------------------------------------------------------


def _verify_source_item(item: Mapping[str, Any]) -> tuple[_SourceRecord | None, dict[str, Any] | None]:
    """Verify one standalone source snapshot item (in-memory, read-only)."""
    raw_sid = item.get("source_id")
    if not isinstance(raw_sid, str) or not raw_sid.strip():
        return None, _error(DRAFT_SOURCE_SNAPSHOT_INVALID, "来源快照缺少有效的 source_id")
    sid = raw_sid
    raw_blocks = item.get("blocks")
    if not isinstance(raw_blocks, (list, tuple)) or not raw_blocks:
        return None, _error(DRAFT_SOURCE_SNAPSHOT_INVALID, f"来源 {sid} 缺少非空 blocks 列表", source_id=sid)
    blocks: list[dict[str, Any]] = []
    seen_pointers: set[str] = set()
    for idx, block in enumerate(raw_blocks, start=1):
        if not isinstance(block, Mapping):
            return None, _error(
                DRAFT_SOURCE_SNAPSHOT_INVALID, f"来源 {sid} 第 {idx} 个内容块不是对象", source_id=sid)
        pointer = block.get("pointer")
        text = block.get("text")
        if not isinstance(pointer, str) or not pointer.strip():
            return None, _error(
                DRAFT_SOURCE_SNAPSHOT_INVALID, f"来源 {sid} 第 {idx} 个内容块缺少 pointer", source_id=sid)
        if not isinstance(text, str) or not text.strip():
            return None, _error(
                DRAFT_SOURCE_SNAPSHOT_INVALID, f"来源 {sid} 第 {idx} 个内容块缺少非空 text", source_id=sid)
        if pointer in seen_pointers:
            return None, _error(
                DRAFT_SOURCE_SNAPSHOT_INVALID, f"来源 {sid} 的内容块 pointer 重复",
                source_id=sid, pointer=pointer)
        seen_pointers.add(pointer)
        declared_block_sha = block.get("sha256")
        actual_block_sha = sha256_text(text)
        if declared_block_sha is not None and declared_block_sha != actual_block_sha:
            return None, _error(
                DRAFT_SOURCE_HASH_MISMATCH, f"来源 {sid} 内容块哈希不匹配",
                source_id=sid, pointer=pointer, expected=declared_block_sha, actual=actual_block_sha)
        blocks.append(copy.deepcopy(dict(block)))

    actual_content = compute_content_sha256(blocks)
    declared_content = item.get("content_sha256")
    if declared_content is not None and declared_content != actual_content:
        return None, _error(
            DRAFT_SOURCE_HASH_MISMATCH, f"来源 {sid} content_sha256 与内容哈希不匹配",
            source_id=sid, expected=declared_content, actual=actual_content)
    snapshot_sha = ""
    declared_snapshot = item.get("snapshot_sha256")
    if declared_snapshot is not None:
        item_body = {
            "source_id": item.get("source_id"),
            "kind": item.get("kind"),
            "url": item.get("url"),
            "token_sha256": item.get("token_sha256"),
            "content_sha256": actual_content,
        }
        actual_snapshot = sha256_text(canonical_json(item_body))
        if declared_snapshot != actual_snapshot:
            return None, _error(
                DRAFT_SOURCE_HASH_MISMATCH, f"来源 {sid} snapshot_sha256 与来源摘要不匹配",
                source_id=sid, expected=declared_snapshot, actual=actual_snapshot)
        snapshot_sha = actual_snapshot
    return _SourceRecord(
        source_id=sid,
        kind=str(item.get("kind") or ""),
        content_sha256=actual_content,
        snapshot_sha256=snapshot_sha,
        block_count=len(blocks),
        blocks=blocks,
        raw=copy.deepcopy(dict(item)),
    ), None


def _normalize_snapshots(
    snapshots: Any,
) -> tuple[list[_SourceRecord], tuple[str, ...], list[dict[str, Any]]]:
    """Accept a manifest snapshot, a source-snapshot item, or a list thereof."""
    if snapshots is None:
        return [], (), [_error(DRAFT_SOURCES_EMPTY, "来源快照为空：至少需要一个已校验来源快照")]
    if isinstance(snapshots, Mapping):
        entries: list[Any] = [snapshots]
    elif isinstance(snapshots, (list, tuple)):
        entries = list(snapshots)
    else:
        return [], (), [_error(
            DRAFT_SOURCE_SNAPSHOT_INVALID,
            f"来源快照必须是快照对象或快照列表，实际为 {type(snapshots).__name__}")]
    if not entries:
        return [], (), [_error(DRAFT_SOURCES_EMPTY, "来源快照为空：至少需要一个已校验来源快照")]

    records: list[_SourceRecord] = []
    manifests: list[str] = []
    errors: list[dict[str, Any]] = []

    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, Mapping):
            errors.append(_error(
                DRAFT_SOURCE_SNAPSHOT_INVALID, f"第 {idx} 个来源快照不是对象",
                index=idx, got=type(entry).__name__))
            continue
        is_manifest = "sources" in entry and "source_id" not in entry
        if is_manifest:
            raw_sources = entry.get("sources")
            if not isinstance(raw_sources, (list, tuple)):
                errors.append(_error(
                    DRAFT_SOURCE_SNAPSHOT_INVALID, f"第 {idx} 个来源快照清单的 sources 不是列表", index=idx))
                continue
            if not raw_sources:
                errors.append(_error(
                    DRAFT_SOURCES_EMPTY, f"第 {idx} 个来源快照清单的 sources 为空", index=idx))
                continue
            verified = verify_source_snapshot(entry)
            if not verified.get("ok"):
                issues = copy.deepcopy(list(verified.get("issues") or []))
                codes = {str(it.get("code") or "") for it in issues if isinstance(it, Mapping)}
                if codes & _HASH_ISSUE_CODES:
                    code = DRAFT_SOURCE_HASH_MISMATCH
                    message = f"第 {idx} 个来源快照哈希校验失败"
                else:
                    code = DRAFT_SOURCE_SNAPSHOT_INVALID
                    message = f"第 {idx} 个来源快照完整性校验失败"
                errors.append(_error(code, message, index=idx, issues=issues))
                continue
            manifest_hash = entry.get("manifest_sha256")
            if isinstance(manifest_hash, str) and manifest_hash and manifest_hash not in manifests:
                manifests.append(manifest_hash)
            for item in raw_sources:
                # verify_source_snapshot already guarantees each item is a Mapping.
                blocks = copy.deepcopy(list(item.get("blocks") or []))
                records.append(_SourceRecord(
                    source_id=str(item.get("source_id") or ""),
                    kind=str(item.get("kind") or ""),
                    content_sha256=str(item.get("content_sha256") or ""),
                    snapshot_sha256=str(item.get("snapshot_sha256") or ""),
                    block_count=len(blocks),
                    blocks=blocks,
                    raw=copy.deepcopy(dict(item)),
                ))
        elif "source_id" in entry:
            record, err = _verify_source_item(entry)
            if err is not None:
                errors.append(err)
            elif record is not None:
                records.append(record)
        else:
            errors.append(_error(
                DRAFT_SOURCE_SNAPSHOT_INVALID,
                f"第 {idx} 个来源快照既不是清单快照也不是来源项", index=idx))

    if errors:
        return [], (), errors
    if not records:
        return [], (), [_error(DRAFT_SOURCES_EMPTY, "来源快照为空：未包含任何来源项")]

    by_id: dict[str, _SourceRecord] = {}
    ordered: list[_SourceRecord] = []
    for record in records:
        previous = by_id.get(record.source_id)
        if previous is None:
            by_id[record.source_id] = record
            ordered.append(record)
            continue
        snapshot_conflict = bool(
            previous.snapshot_sha256 and record.snapshot_sha256
            and previous.snapshot_sha256 != record.snapshot_sha256
        )
        if previous.content_sha256 != record.content_sha256 or snapshot_conflict:
            return [], (), [_error(
                DRAFT_SOURCE_HASH_MISMATCH, f"来源 {record.source_id} 重复出现但哈希不一致",
                source_id=record.source_id,
                expected=previous.content_sha256, actual=record.content_sha256)]
        if not previous.snapshot_sha256 and record.snapshot_sha256:
            previous.snapshot_sha256 = record.snapshot_sha256
    return ordered, tuple(sorted(manifests)), []


def _source_ref(record: _SourceRecord) -> dict[str, Any]:
    """Hash-only provenance reference for one source (no content/token/url)."""
    ref: dict[str, Any] = {
        "source_id": record.source_id,
        "kind": record.kind,
        "content_sha256": record.content_sha256,
        "block_count": record.block_count,
    }
    if record.snapshot_sha256:
        ref["snapshot_sha256"] = record.snapshot_sha256
    return ref


def _source_refs(records: Sequence[_SourceRecord]) -> list[dict[str, Any]]:
    refs = [_source_ref(record) for record in records]
    refs.sort(key=lambda ref: ref["source_id"])
    return refs


def _source_set_sha(refs: Sequence[Mapping[str, Any]]) -> str:
    return sha256_text(canonical_json([dict(ref) for ref in refs]))


# ---------------------------------------------------------------------------
# Draft shape / reference / pending-assumption validation
# ---------------------------------------------------------------------------


def _validate_draft_shape(draft: dict[str, Any], required_fields: Sequence[str]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    missing = [name for name in required_fields if name not in draft]
    if missing:
        errors.append(_error(
            DRAFT_REQUIRED_FIELD_MISSING,
            "草案缺少必填顶层字段: " + ", ".join(missing),
            fields=missing,
        ))
    canonical = set(REQUIRED_DRAFT_FIELDS)
    type_errors: list[dict[str, Any]] = []
    for name in required_fields:
        if name not in draft or name not in canonical:
            continue
        value = draft[name]
        if name in _SCALAR_FIELDS:
            if not isinstance(value, str):
                type_errors.append({"field": name, "expected": "str", "got": type(value).__name__})
        elif name in _OBJECT_FIELDS:
            if not isinstance(value, dict):
                type_errors.append({"field": name, "expected": "dict", "got": type(value).__name__})
        elif name in _SPECIAL_LIST_FIELDS:
            if not isinstance(value, list):
                type_errors.append({"field": name, "expected": "list", "got": type(value).__name__})
        elif not isinstance(value, list):
            type_errors.append({"field": name, "expected": "list", "got": type(value).__name__})
        else:
            bad_items = 0
            for idx, item in enumerate(value):
                if not isinstance(item, dict):
                    type_errors.append({
                        "field": f"{name}[{idx}]", "expected": "dict", "got": type(item).__name__,
                    })
                    bad_items += 1
                    if bad_items >= 3:
                        break
    if type_errors:
        errors.append(_error(
            DRAFT_FIELD_TYPE_INVALID, "草案顶层字段类型不符合 FlowModel 结构", fields=type_errors))
    return errors


def _validate_existing_refs(
    draft: Mapping[str, Any],
    records_by_id: Mapping[str, _SourceRecord],
    manifest_hashes: set[str],
) -> list[dict[str, Any]]:
    """Reject references to sources/hashes that are not in the provided set.

    Recognised references:
    * any mapping carrying ``source_id`` (top-level provenance, entity
      ``provenance``, draft-supplied ``source_snapshots``, ...);
    * ``source_ids`` (string or list);
    * hash-only references inside provenance-like mappings (``content_sha256``,
      ``snapshot_sha256``, ``sha256``, ...) and ``manifest_sha256`` /
      ``manifest_sha256s``.
    """
    errors: list[dict[str, Any]] = []
    content_hashes = {record.content_sha256 for record in records_by_id.values()}
    snapshot_hashes = {record.snapshot_sha256 for record in records_by_id.values() if record.snapshot_sha256}
    any_hashes = content_hashes | snapshot_hashes
    visiting: set[int] = set()

    def mismatch(message: str, **detail: Any) -> None:
        errors.append(_error(DRAFT_SOURCE_HASH_MISMATCH, message, **detail))

    def check_hash(field_name: str, value: str, source_id: str | None, path: str) -> None:
        if source_id is not None:
            record = records_by_id[source_id]
            if field_name in ("content_sha256", "content_hash", "source_sha256"):
                expected = record.content_sha256
            elif field_name == "snapshot_sha256":
                expected = record.snapshot_sha256
            elif field_name == "sha256":
                expected = record.content_sha256 if value == record.content_sha256 else record.snapshot_sha256
            else:
                return
            if not expected or value != expected:
                mismatch(
                    "草案引用的来源哈希与提供的来源快照不匹配",
                    path=path, field=field_name, expected=expected or "", actual=value,
                    source_id=source_id,
                )
            return
        if field_name in ("content_sha256", "content_hash", "source_sha256"):
            allowed = content_hashes
        elif field_name == "snapshot_sha256":
            allowed = snapshot_hashes | manifest_hashes
        elif field_name == "sha256":
            allowed = any_hashes | manifest_hashes
        else:
            allowed = any_hashes
        if value not in allowed:
            mismatch(
                "草案 provenance 引用的来源哈希不在提供的来源快照中",
                path=path, field=field_name, actual=value,
            )

    def walk(node: Any, path: str, in_provenance: bool) -> None:
        if isinstance(node, Mapping):
            oid = id(node)
            if oid in visiting:
                errors.append(_error(DRAFT_INVALID, "草案包含循环引用", path=path or "$"))
                return
            visiting.add(oid)
            try:
                has_source_id = "source_id" in node and node.get("source_id") not in (None, "")
                resolved_source_id: str | None = None
                skip_hash_check = False
                if has_source_id:
                    raw_sid = node.get("source_id")
                    if not isinstance(raw_sid, str) or not raw_sid.strip():
                        errors.append(_error(
                            DRAFT_SOURCE_REF_INVALID, "草案中的 source_id 引用格式无效",
                            path=f"{path}.source_id"))
                        skip_hash_check = True
                    elif raw_sid not in records_by_id:
                        errors.append(_error(
                            DRAFT_UNKNOWN_SOURCE_REF, "草案引用了未提供的来源",
                            path=f"{path}.source_id", source_id=raw_sid))
                        skip_hash_check = True
                    else:
                        resolved_source_id = raw_sid

                if not skip_hash_check and (resolved_source_id is not None or (in_provenance and not has_source_id)):
                    for hash_key in _REF_HASH_KEYS:
                        value = node.get(hash_key)
                        if value in (None, ""):
                            continue
                        hash_path = f"{path}.{hash_key}"
                        if not isinstance(value, str):
                            errors.append(_error(
                                DRAFT_SOURCE_REF_INVALID, f"草案来源哈希字段 {hash_key} 格式无效",
                                path=hash_path))
                            continue
                        check_hash(hash_key, value, resolved_source_id, hash_path)

                if "source_ids" in node:
                    raw_ids = node.get("source_ids")
                    ids = list(raw_ids) if isinstance(raw_ids, (list, tuple)) else [raw_ids]
                    for idx, sid in enumerate(ids):
                        if sid in (None, ""):
                            continue
                        ref_path = f"{path}.source_ids[{idx}]"
                        if not isinstance(sid, str) or not sid.strip():
                            errors.append(_error(
                                DRAFT_SOURCE_REF_INVALID, "草案中的 source_ids 引用格式无效", path=ref_path))
                        elif sid not in records_by_id:
                            errors.append(_error(
                                DRAFT_UNKNOWN_SOURCE_REF, "草案引用了未提供的来源",
                                path=ref_path, source_id=sid))

                if in_provenance and node.get("manifest_sha256"):
                    value = node.get("manifest_sha256")
                    if not isinstance(value, str) or value not in manifest_hashes:
                        mismatch(
                            "草案 provenance 引用的清单哈希不在提供的来源快照中",
                            path=f"{path}.manifest_sha256", actual=value)
                if in_provenance and isinstance(node.get("manifest_sha256s"), (list, tuple)):
                    for idx, value in enumerate(node.get("manifest_sha256s") or []):
                        if not isinstance(value, str) or value not in manifest_hashes:
                            mismatch(
                                "草案 provenance 引用的清单哈希不在提供的来源快照中",
                                path=f"{path}.manifest_sha256s[{idx}]", actual=value)

                for key, value in node.items():
                    if not isinstance(value, (Mapping, list, tuple)):
                        continue
                    child_path = f"{path}.{key}" if path else str(key)
                    walk(value, child_path, in_provenance or key in _PROVENANCE_CONTEXT_KEYS)
            finally:
                visiting.discard(oid)
        elif isinstance(node, (list, tuple)):
            oid = id(node)
            if oid in visiting:
                errors.append(_error(DRAFT_INVALID, "草案包含循环引用", path=path or "$"))
                return
            visiting.add(oid)
            try:
                for idx, item in enumerate(node):
                    walk(item, f"{path}[{idx}]", in_provenance)
            finally:
                visiting.discard(oid)

    walk(draft, "", False)
    return errors


def _final_claim_path(draft: Mapping[str, Any]) -> str | None:
    """Return the path of a final/confirmed claim, if the draft makes one."""
    containers: list[tuple[str, Mapping[str, Any]]] = [("", draft)]
    for name in ("meta", "provenance"):
        value = draft.get(name)
        if isinstance(value, Mapping):
            containers.append((name, value))
    for prefix, obj in containers:
        for key in ("finalized", "is_final", "confirmed", "final"):
            value = obj.get(key)
            if value is True:
                return f"{prefix}.{key}" if prefix else key
            if isinstance(value, str) and value.strip().lower() in {"true", "yes", "1", "final", "finalized", "confirmed"}:
                return f"{prefix}.{key}" if prefix else key
        for key in ("status", "draft_status", "confirmation_status"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip().lower() in _FINAL_STATUS_VALUES:
                return f"{prefix}.{key}" if prefix else key
    return None


# ---------------------------------------------------------------------------
# QualityGuard adapter
# ---------------------------------------------------------------------------


def run_quality_guard(
    draft_or_model: Mapping[str, Any] | FlowModel,
    *,
    policy: GuardPolicy | None = None,
    guard_factory: GuardFactory | None = None,
) -> dict[str, Any]:
    """Run the existing QualityGuard and return ``{"passed": bool, "report": dict}``.

    Read-only adapter: a mapping is converted with ``FlowModel.from_dict`` (the
    same path used by the formal product); unknown top-level keys are ignored
    by FlowModel just as before.  The default policy is an in-memory
    ``GuardPolicy()`` so this function performs no file I/O.  ``guard_factory``
    lets callers/tests inject a guard instance (any object with
    ``check(model) -> GuardReport``); the default constructs the real
    :class:`QualityGuard`.
    """
    if isinstance(draft_or_model, FlowModel):
        model = draft_or_model
    elif isinstance(draft_or_model, Mapping):
        schema_version = draft_or_model.get("schema_version")
        if schema_version is not None and schema_version != "flow-expert.flow-model/1.0":
            raise ValueError("DRAFT_SCHEMA_VERSION_INVALID: schema_version must be canonical")
        model = FlowModel.from_dict(copy.deepcopy(dict(draft_or_model)))
    else:
        raise TypeError("run_quality_guard expects a FlowModel or FlowModel draft mapping")
    pol = policy if policy is not None else GuardPolicy()
    if guard_factory is not None:
        if not callable(guard_factory):
            raise TypeError("guard_factory must be callable")
        guard = guard_factory(pol)
    else:
        guard = QualityGuard(pol)
    report = guard.check(model)
    if hasattr(report, "to_dict"):
        report_dict = copy.deepcopy(report.to_dict())
        if not isinstance(report_dict, dict):
            raise TypeError("QualityGuard report.to_dict() must return a dict")
        passed = bool(getattr(report, "ok", False))
    elif isinstance(report, Mapping):
        report_dict = copy.deepcopy(dict(report))
        passed = bool(report_dict.get("ok")) and not (report_dict.get("violations") or [])
    else:
        raise TypeError("QualityGuard.check must return a GuardReport-like object or mapping")
    return {"passed": passed, "report": report_dict}


# ---------------------------------------------------------------------------
# Draft gate
# ---------------------------------------------------------------------------


def _seal_draft(
    snapshots: Any,
    *,
    draft: Mapping[str, Any] | None,
    model_builder: ModelBuilder | None,
    policy: GuardPolicy | None,
    guard_factory: GuardFactory | None,
    required_fields: Sequence[str] | None,
) -> DraftGateResult:
    if draft is not None and model_builder is not None:
        return _rejected([_error(DRAFT_INPUT_AMBIGUOUS, "只能提供 draft 或 model_builder 之一")])
    if draft is None and model_builder is None:
        return _rejected([_error(DRAFT_INPUT_MISSING, "必须提供 draft 或可调用的 model_builder")])
    if model_builder is not None and not callable(model_builder):
        return _rejected([_error(DRAFT_BUILDER_NOT_CALLABLE, "model_builder 必须可调用")])

    records, manifests, source_errors = _normalize_snapshots(snapshots)
    if source_errors:
        return _rejected(source_errors)

    refs = _source_refs(records)
    source_set_sha = _source_set_sha(refs)

    candidate: Any
    if model_builder is not None:
        builder_snapshot = {
            "sources": [copy.deepcopy(record.raw) for record in records],
            "manifest_sha256": list(manifests),
            "source_set_sha256": source_set_sha,
        }
        try:
            candidate = model_builder(copy.deepcopy(builder_snapshot))
        except Exception as exc:  # noqa: BLE001 - mapped to typed failure, message never echoed
            return _rejected([_error(
                DRAFT_BUILDER_FAILED, "model_builder 调用失败，未返回可用草案",
                error_type=type(exc).__name__,
                builder_code=str(getattr(exc, "code", "") or "")[:80] or None,
                builder_detail=str(getattr(exc, "detail", "") or "")[:240] or None)])
    else:
        candidate = draft

    if not isinstance(candidate, dict):
        message = "model_builder 返回的草案必须是 dict" if model_builder is not None else "草案必须是 dict"
        return _rejected([_error(DRAFT_NOT_OBJECT, f"{message}，实际为 {type(candidate).__name__}")])

    schema_version = candidate.get("schema_version")
    if schema_version is not None and schema_version != "flow-expert.flow-model/1.0":
        return _rejected([_error(
            DRAFT_INVALID,
            "schema_version 必须是规范 FlowModel 版本 flow-expert.flow-model/1.0",
        )])

    req_fields = tuple(required_fields) if required_fields is not None else REQUIRED_DRAFT_FIELDS
    if not all(isinstance(name, str) and name for name in req_fields):
        return _rejected([_error(DRAFT_INVALID, "required_fields 必须是非空字符串序列")])
    shape_errors = _validate_draft_shape(candidate, req_fields)
    if shape_errors:
        return _rejected(shape_errors)

    records_by_id = {record.source_id: record for record in records}
    ref_errors = _validate_existing_refs(candidate, records_by_id, set(manifests))
    pending = candidate.get("assumptions_pending_confirmation")
    if not isinstance(pending, list):
        ref_errors.append(_error(
            DRAFT_FIELD_TYPE_INVALID, "assumptions_pending_confirmation 必须是 list",
            fields=[{
                "field": "assumptions_pending_confirmation", "expected": "list",
                "got": type(pending).__name__,
            }]))
    if ref_errors:
        return _rejected(ref_errors)

    pending_copy = copy.deepcopy(pending)
    if pending_copy:
        claim_path = _final_claim_path(candidate)
        if claim_path is not None:
            return _rejected([_error(
                DRAFT_PENDING_ASSUMPTIONS_FINALIZED,
                "草案仍有未确认假设，却声明为已定稿/已确认",
                claim_path=claim_path, pending_confirmation_count=len(pending_copy))])

    try:
        sealed = copy.deepcopy(candidate)
        provenance = {
            "schema": DRAFT_PROVENANCE_SCHEMA,
            "status": "draft",
            "finalized": False,
            "pending_confirmation_count": len(pending_copy),
            "assumptions_pending_confirmation_sha256": sha256_text(canonical_json(pending_copy)),
            "source_snapshots": copy.deepcopy(refs),
            "source_set_sha256": source_set_sha,
            "manifest_sha256s": list(manifests),
        }
        sealed["assumptions_pending_confirmation"] = copy.deepcopy(pending_copy)
        sealed["provenance"] = copy.deepcopy(provenance)
        sealed["source_snapshots"] = copy.deepcopy(refs)
        sealed_meta = sealed["meta"]
        sealed_meta["provenance"] = copy.deepcopy(provenance)
        sealed_meta["source_snapshots"] = copy.deepcopy(refs)
    except Exception as exc:  # noqa: BLE001
        return _rejected([_error(
            DRAFT_INVALID, "草案无法序列化/深拷贝，未返回可用草案",
            error_type=type(exc).__name__)])

    refs_tuple = tuple(copy.deepcopy(ref) for ref in refs)
    pending_tuple = tuple(copy.deepcopy(item) for item in pending_copy)
    prov_copy = copy.deepcopy(provenance)

    try:
        guard_outcome = run_quality_guard(sealed, policy=policy, guard_factory=guard_factory)
    except Exception as exc:  # noqa: BLE001
        err = _error(
            DRAFT_QUALITY_GUARD_ERROR, "QualityGuard 调用失败，未返回可用草案",
            error_type=type(exc).__name__)
        return DraftGateResult(
            ok=False, passed=False, code=err["code"], errors=(err,), draft=None,
            provenance=prov_copy, source_snapshots=refs_tuple,
            assumptions_pending_confirmation=pending_tuple,
            guard_report=None, quality_passed=False,
        )

    guard_report = guard_outcome["report"]
    quality_passed = bool(guard_outcome["passed"])
    if not quality_passed:
        violations = guard_report.get("violations") if isinstance(guard_report, Mapping) else None
        violation_count = guard_report.get("count") if isinstance(guard_report, Mapping) else None
        if not isinstance(violation_count, int):
            violation_count = len(violations) if isinstance(violations, list) else 0
        rule_ids = sorted({
            str(item.get("rule_id"))
            for item in (violations or [])
            if isinstance(item, Mapping) and item.get("rule_id")
        })
        allowed = ("rule_id", "object_type", "object_id", "code", "field", "message", "severity")
        samples = [
            {k: str(item.get(k))[:220] for k in allowed if item.get(k) is not None}
            for item in (violations or [])[:20] if isinstance(item, Mapping)
        ]
        err = _error(
            DRAFT_QUALITY_GUARD_FAILED,
            f"QualityGuard 未通过（{violation_count} 项违规），未返回可用草案",
            count=violation_count, rule_ids=rule_ids,
            sample_count=len(samples), samples=samples)
        return DraftGateResult(
            ok=False, passed=False, code=err["code"], errors=(err,), draft=None,
            provenance=prov_copy, source_snapshots=refs_tuple,
            assumptions_pending_confirmation=pending_tuple,
            guard_report=guard_report, quality_passed=False,
        )

    return DraftGateResult(
        ok=True,
        passed=True,
        code=None,
        errors=(),
        draft=sealed,
        provenance=prov_copy,
        source_snapshots=refs_tuple,
        assumptions_pending_confirmation=pending_tuple,
        guard_report=guard_report,
        quality_passed=True,
    )


def seal_draft(
    snapshots: Any,
    *,
    draft: Mapping[str, Any] | None = None,
    model_builder: ModelBuilder | None = None,
    policy: GuardPolicy | None = None,
    guard_factory: GuardFactory | None = None,
    required_fields: Sequence[str] | None = None,
    strict: bool = False,
) -> DraftGateResult:
    """Verify sources + draft, stamp provenance, run QualityGuard.

    Parameters
    ----------
    snapshots:
        Verified source snapshot data: a manifest snapshot dict (as returned by
        ``source_intake.read_source_snapshot``), a single source snapshot item,
        or a list of either.  Empty/malformed/tampered snapshots are rejected.
    draft:
        FlowModel draft dict.  Mutually exclusive with ``model_builder``.
    model_builder:
        ``callable(snapshot) -> dict`` injected by the caller.  Mutually
        exclusive with ``draft``.  It receives a defensive copy of the
        normalized snapshot bundle::

            {"sources": [<verified source snapshot items>],
             "manifest_sha256": [<manifest hashes, sorted>],
             "source_set_sha256": "<aggregate hash>"}

        It may read source blocks from ``sources``; it must return a FlowModel
        draft dict (process-agnostic shape).
    policy:
        Optional in-memory ``GuardPolicy`` passed to QualityGuard.  Defaults to
        ``GuardPolicy()`` (no file read).
    guard_factory:
        Optional ``callable(policy) -> guard`` with ``guard.check(model)``;
        defaults to the real ``QualityGuard``.
    required_fields:
        Optional override of the required top-level draft fields (defaults to
        every FlowModel dataclass field).
    strict:
        When True, raise :class:`DraftGateError` on any rejection.

    Returns
    -------
    DraftGateResult
        ``draft`` is non-None only when ``ok``/``passed`` are True.  On any
        failure ``code`` is set and ``draft`` is None.  Pending assumptions are
        preserved verbatim and the provenance marker always declares a draft.
    """
    result = _seal_draft(
        snapshots,
        draft=draft,
        model_builder=model_builder,
        policy=policy,
        guard_factory=guard_factory,
        required_fields=required_fields,
    )
    if strict and not result.ok:
        raise DraftGateError(result)
    return result
