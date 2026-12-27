"""Dual-channel sync v0: immutable snapshots, explainable structural diff,
minimal intent parsing and independent no-op receipts (R0-07 first slice).

Honest scope of this slice
--------------------------
* ``capture_snapshot`` reads doc revision / blocks / image & board tokens /
  raw content / comments (when the adapter exposes a comment reader), the whole
  support sheet values + SchemaGuard capture and the scene sheet values, then
  hashes the content.  Snapshots are stored immutably by content hash.
* ``StructuralDiff`` explains support-tab cell/row changes, scene activity
  column add/remove/rename, scenario row add/remove, scenario rename and
  checkmark toggles, doc table / text / image / comment changes; protected
  configuration changes are classified by SchemaGuard first.
* ``IntentParser`` is a minimal keyword parser (增加/删除/改名/勾选/修改 ...).
  The online evidence is authoritative: a hint that is not supported by the
  online diff is a ``hint_conflict``; ambiguous / unparsed hints are
  ``NeedsReview``; changes the hint omitted are still reported in full.
* ``apply_plan`` wraps ``write_executor.execute_plan`` with snapshots,
  optimistic concurrency (``base_revision`` / ``base_snapshot_hash``), self
  write event filtering and an **independent** no-op receipt: every no-op call
  re-reads the online state (before/after snapshots) and writes a fresh
  ``noop_receipt.json``; nothing is copied from an earlier verify file.
* ``sync_check`` compares the current online state with the last saved
  snapshot (refresh check) and writes an independent receipt when nothing
  changed.

Responsibility boundaries: docx four-table writes belong to the formal entry's
``doc_writer`` (the sync executor reports them as unsupported rather than
faking them); scene column insert/delete write operations are not rewritten
here (only value/header/role writes for existing columns; structural column
add/remove is *detected* by the diff); picture regeneration and comments API
writes are likewise separate product capabilities, not sync writes.

Pure standard library + sibling modules (no mvp_flow / office / requests).
"""
from __future__ import annotations

import copy
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .projector import read_online_snapshot
from .schema_guard import (
    SchemaPolicy,
    capture_schema,
    clean_cell,
    col_letter,
    compare_schema,
    norm_text,
    normalize_merges,
    protected_fingerprint,
)
from .write_executor import (
    _normalized_readback,
    execute_plan,
    load_state,
    readback_content_hash,
    save_state,
    WritePlan,
    WriteResult,
)

__all__ = [
    "SNAPSHOT_SCHEMA",
    "CHANGESET_SCHEMA",
    "RECEIPT_SCHEMA",
    "APPLY_SCHEMA",
    "capture_snapshot",
    "save_snapshot",
    "snapshot_content_hash",
    "StructuralDiff",
    "IntentParser",
    "build_noop_receipt",
    "apply_plan",
    "sync_check",
]

SNAPSHOT_SCHEMA = "flow-expert.sync.snapshot/1.0"
CHANGESET_SCHEMA = "flow-expert.sync.changeset/1.0"
RECEIPT_SCHEMA = "flow-expert.sync.noop-receipt/1.0"
APPLY_SCHEMA = "flow-expert.sync.apply-result/1.0"

_MAX_CHANGES_PER_SCOPE = 300
_SCENE_META_HEADERS = {
    "序号", "流程场景名称", "场景编号", "场景名称", "上游触发业务", "触发业务", "触发条件",
    "审批路径", "是否跨层级", "跨层级", "场景要素", "备注",
}


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean(value: Any) -> str:
    return clean_cell(value)


def _is_mark(value: Any) -> bool:
    return str(value).replace("\ufe0f", "").strip() in {"✔", "√", "✓"}


def _policy_from(obj: Any) -> SchemaPolicy:
    if isinstance(obj, SchemaPolicy):
        return obj
    if isinstance(obj, Mapping):
        d = obj.get("policy") if isinstance(obj.get("policy"), Mapping) else obj
        return SchemaPolicy(
            data_area_tabs=tuple(d.get("data_area_tabs") or ()),
            data_start_row=int(d.get("data_start_row", 2) or 2),
            dv_max_rows=int(d.get("dv_max_rows", 1000) or 1000),
            require_column_widths=bool(d.get("require_column_widths", False)),
            compare_grid_rows=str(d.get("compare_grid_rows", "shrink_only") or "shrink_only"),
        )
    return SchemaPolicy()


def normalize_tokens(tokens: Any) -> dict[str, Any]:
    """Accept {'doc':..,'support':..,'scene':..} with strings or {'token':..} values."""
    if tokens is None:
        return {"doc": None, "support": None, "scene": None}
    if not isinstance(tokens, Mapping):
        tokens = {k: getattr(tokens, k, None) for k in ("doc", "support", "scene")}
    out: dict[str, Any] = {}
    for k in ("doc", "support", "scene"):
        v = tokens.get(k)
        if isinstance(v, Mapping):
            v = v.get("token")
        out[k] = str(v) if v else None
    return out


# ---------------------------------------------------------------------------
# Snapshot capture / immutable store
# ---------------------------------------------------------------------------


def _table_hashes(values: Mapping[str, Any]) -> dict[str, Any]:
    view = _normalized_readback(values)
    support: dict[str, str] = {}
    for tab in (view.get("support") or {}).get("tabs") or []:
        support[str(tab.get("title"))] = _sha({"values": tab.get("values"), "merges": tab.get("merges")})
    scene = view.get("scene")
    scene_hash = _sha({"values": scene.get("values"), "merges": scene.get("merges")}) if scene else None
    doc_tables = []
    for t in (view.get("doc") or {}).get("tables") or []:
        doc_tables.append({
            "block_id": t.get("block_id"), "index": t.get("index"),
            "sha256": _sha({"header": t.get("header"), "rows": t.get("rows")}),
        })
    return {"support": support, "scene": scene_hash, "doc_tables": doc_tables}


def snapshot_content_hash(snapshot: Mapping[str, Any]) -> str:
    """Hash of everything that must stay equal for a no-op receipt.

    Excludes ``captured_at`` so two independent reads of the same online state
    produce the same hash.  Includes doc revision, doc media (images / boards /
    raw content / comments), protected schema fingerprint and the full
    normalized readback values (doc tables, support tabs, scene).
    """
    values = snapshot.get("values") or {}
    view = {
        "tokens": snapshot.get("tokens"),
        "revision": snapshot.get("revision"),
        "schema_fingerprint": snapshot.get("schema_fingerprint"),
        "readback_hash": readback_content_hash(values),
        "doc_media": snapshot.get("doc_media"),
    }
    return _sha(view)


def _read_comments(adapter: Any, doc_token: str, comment_reader: Callable[..., Any] | None) -> dict[str, Any]:
    fn = comment_reader
    if fn is None:
        fn = getattr(adapter, "list_comments", None) or getattr(adapter, "get_comments", None)
    if fn is None:
        return {"status": "unreadable", "reason": "adapter_has_no_comment_reader", "count": None, "sha256": None}
    try:
        items = fn(doc_token)
        if isinstance(items, Mapping):
            items = items.get("items") if isinstance(items.get("items"), list) else []
        items = list(items or [])
        norm = sorted(items, key=lambda c: json.dumps(c, ensure_ascii=False, sort_keys=True))
        return {"status": "ok", "count": len(norm), "sha256": _sha(norm),
                "comment_ids": [str(c.get("comment_id") or c.get("id") or "") for c in norm
                                if isinstance(c, Mapping)][:50]}
    except Exception as exc:  # noqa: BLE001 - recorded, never hidden
        return {"status": "unreadable", "reason": f"comment_read_failed:{type(exc).__name__}",
                "message": str(exc)[:200], "count": None, "sha256": None}


_TEXTISH_BLOCK_TYPES = frozenset({2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19})


def project_doc_blocks(blocks: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Semantic projection of docx blocks used for block-level diffing.

    Raw blocks are not stored in snapshots (they contain volatile fields);
    the projection keeps block_id / parent_id / sibling index / block_type /
    plain text for every text-like block, plus table/table-cell identity for
    locating the digest of a cell.  It is deterministic for a given read.
    """
    from .feishu_online import block_text  # local import: pure stdlib module

    items = [b for b in (blocks or []) if isinstance(b, Mapping)]
    child_pos: dict[str, int] = {}
    for b in items:
        for i, cid in enumerate(b.get("children") or []):
            child_pos[str(cid)] = i
    out: list[dict[str, Any]] = []
    for b in items:
        bt = b.get("block_type")
        bid = str(b.get("block_id") or "")
        parent = str(b.get("parent_id") or "")
        if not bid:
            continue
        if bt in _TEXTISH_BLOCK_TYPES:
            out.append({
                "block_id": bid, "parent_id": parent, "block_type": bt,
                "index": child_pos.get(bid, -1),
                "text": block_text(b),
            })
        elif bt in (31, 32):
            out.append({
                "block_id": bid, "parent_id": parent, "block_type": bt,
                "index": child_pos.get(bid, -1), "text": "",
            })
    return out


def capture_snapshot(
    adapter: Any,
    tokens: Any,
    *,
    policy: SchemaPolicy | None = None,
    max_rows: int = 500,
    scene_max_rows: int = 200,
    comment_reader: Callable[..., Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Read the online state and return an immutable-friendly snapshot dict."""
    tok = normalize_tokens(tokens)
    if not tok["doc"] or not tok["support"]:
        raise ValueError("tokens.doc and tokens.support are required")
    pol = policy or SchemaPolicy()
    cap = capture_schema(adapter, tok["doc"], tok["support"], policy=pol)
    values = read_online_snapshot(adapter, tok["doc"], tok["support"], tok["scene"],
                                  max_rows=max_rows, scene_max_rows=scene_max_rows)
    meta = adapter.get_doc_meta(tok["doc"]) or {}
    blocks = adapter.list_doc_blocks(tok["doc"]) or []
    image_tokens = sorted(str((b.get("image") or {}).get("token") or "") for b in blocks
                          if isinstance(b, Mapping) and b.get("block_type") == 27)
    board_tokens = sorted(str((b.get("board") or {}).get("token") or b.get("block_id") or "") for b in blocks
                          if isinstance(b, Mapping) and b.get("block_type") == 43)
    try:
        raw_content = adapter.get_doc_raw_content(tok["doc"]) or ""
        raw_sha = _sha_text(raw_content)
        raw_len = len(raw_content)
    except Exception as exc:  # noqa: BLE001
        raw_sha, raw_len = None, None
        raw_error = f"{type(exc).__name__}: {str(exc)[:160]}"
    else:
        raw_error = None
    media = {
        "block_count": len(blocks),
        "image_tokens": image_tokens,
        "image_tokens_sha256": _sha(image_tokens),
        "board_tokens": board_tokens,
        "raw_content_sha256": raw_sha,
        "raw_content_length": raw_len,
        "raw_content_error": raw_error,
        "comments": _read_comments(adapter, tok["doc"], comment_reader),
    }
    snap: dict[str, Any] = {
        "schema": SNAPSHOT_SCHEMA,
        "captured_at": _now_iso(),
        "run_id": run_id,
        "tokens": tok,
        "revision": meta.get("revision_id"),
        "title": meta.get("title") or "",
        "schema_capture": cap,
        "schema_fingerprint": cap.get("fingerprint") or protected_fingerprint(cap),
        "doc_media": media,
        "values": values,
        "table_hashes": _table_hashes(values),
    }
    # Extra evidence channels (NOT part of content_hash; they enrich diff/audit):
    # * doc_blocks: semantic projection for block-level (added/modified/deleted) diff
    # * table_revisions: Feishu Sheets v3 query / v2 metainfo expose no revision
    #   field (probe recorded), so a deterministic content-derived revision is
    #   recorded per sheet and any content change flips it.
    try:
        snap["doc_blocks"] = project_doc_blocks(blocks)
    except Exception as exc:  # noqa: BLE001
        snap["doc_blocks"] = []
        snap["doc_blocks_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    try:
        _th = snap.get("table_hashes") or {}
        rev = {
            "source": "content_hash_derived (Sheets API v3 sheets/query has no revision field)",
            "support": {k: str(v)[:16] for k, v in (_th.get("support") or {}).items()},
            "scene": str(_th.get("scene") or "")[:16] or None,
            "doc_table_revisions": {str(t.get("block_id")): str(t.get("sha256") or "")[:16]
                                    for t in (_th.get("doc_tables") or [])},
        }
        snap["table_revisions"] = rev
    except Exception as exc:  # noqa: BLE001
        snap["table_revisions"] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    snap["content_hash"] = snapshot_content_hash(snap)
    snap["snapshot_hash"] = snap["content_hash"]
    return snap


def save_snapshot(snapshot: Mapping[str, Any], state_dir: str | Path, *, run_id: str | None = None) -> dict[str, Any]:
    """Write a content-hash named snapshot file once; existing files never overwritten."""
    sd = Path(state_dir)
    snapdir = sd / "snapshots"
    snapdir.mkdir(parents=True, exist_ok=True)
    h = str(snapshot.get("content_hash") or snapshot_content_hash(snapshot))
    p = snapdir / f"{h}.json"
    payload = json.dumps(dict(snapshot), ensure_ascii=False, indent=2).encode("utf-8")
    file_sha = hashlib.sha256(payload).hexdigest()
    existed = p.exists()
    if not existed:
        tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
        tmp.write_bytes(payload)
        os.replace(tmp, p)
    else:
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
            if existing.get("content_hash") != h:
                raise RuntimeError(f"immutable snapshot store hash mismatch for {p}")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"immutable snapshot store corrupted: {p}: {exc}") from None
    entry = {
        "content_hash": h, "snapshot_file_sha256": file_sha, "path": str(p),
        "at": snapshot.get("captured_at"), "run_id": run_id or snapshot.get("run_id"),
        "revision": snapshot.get("revision"),
    }
    with (snapdir / "index.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"path": str(p), "content_hash": h, "file_sha256": file_sha,
            "reused_existing": existed, "immutable": True}


# ---------------------------------------------------------------------------
# StructuralDiff v0
# ---------------------------------------------------------------------------


def _change(scope: str, ctype: str, message: str, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"scope": scope, "type": ctype, "message": message}
    d.update(kw)
    return d


def _rows_nonempty(row: Iterable[Any] | None) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for i, x in enumerate(row or []):
        v = _clean(x)
        if v.strip():
            out.append((i + 1, v))
    return out


def _trim_header(row: Iterable[Any] | None) -> list[str]:
    out = [norm_text(x) for x in (row or [])]
    while out and out[-1] == "":
        out.pop()
    return out


def _common_cols(before_header: list[str], after_header: list[str]) -> list[tuple[int, int, str]]:
    """Match columns by header name (returns [(after_idx0, before_idx0, header)])."""
    used: set[int] = set()
    out: list[tuple[int, int, str]] = []
    for j, h in enumerate(after_header):
        if h == "":
            continue
        for i, bh in enumerate(before_header):
            if i in used or bh == "":
                continue
            if bh == h:
                used.add(i)
                out.append((j, i, h))
                break
    return out


class StructuralDiff:
    """Explainable diff between two snapshots (online evidence is authoritative)."""

    def __init__(self, policy: SchemaPolicy | None = None) -> None:
        self.policy = policy or SchemaPolicy()

    # -- public ---------------------------------------------------------
    def diff(self, before: Mapping[str, Any], after: Mapping[str, Any], *,
             events: Iterable[Mapping[str, Any]] | None = None,
             hint: str | None = None) -> dict[str, Any]:
        pol = self.policy or _policy_from(before.get("schema_capture") or {})
        changes: list[dict[str, Any]] = []
        truncation: list[dict[str, Any]] = []

        def add(ch: dict[str, Any], bucket: str, scope_count: dict[str, int]) -> None:
            scope_count[bucket] = scope_count.get(bucket, 0) + 1
            if scope_count[bucket] <= _MAX_CHANGES_PER_SCOPE:
                changes.append(ch)
            elif scope_count[bucket] == _MAX_CHANGES_PER_SCOPE + 1:
                truncation.append({"bucket": bucket, "limit": _MAX_CHANGES_PER_SCOPE})

        # ---- 1) protected schema first (SchemaGuard classification) ----
        schema_cmp: dict[str, Any]
        try:
            schema_cmp = compare_schema(before.get("schema_capture") or {}, after.get("schema_capture") or {}, policy=pol)
        except Exception as exc:  # noqa: BLE001
            schema_cmp = {"decision": "needs_review", "violations": [], "pending": [
                {"type": "schema_compare_failed", "message": f"{type(exc).__name__}: {str(exc)[:200]}"}]}
        protected_changes: list[dict[str, Any]] = []
        for v in schema_cmp.get("violations") or []:
            protected_changes.append(_change("schema", "protected_config_violation",
                                             f"受保护配置违规：{v.get('type')} {v.get('message')}",
                                             violation_type=v.get("type"), sheet=v.get("sheet"), table=v.get("table"),
                                             field=v.get("field"), column=v.get("column"),
                                             expected=v.get("expected"), actual=v.get("actual")))
        for p in schema_cmp.get("pending") or []:
            protected_changes.append(_change("schema", "protected_config_pending",
                                             f"受保护配置待确认：{p.get('type')} {p.get('message')}",
                                             pending_type=p.get("type"), sheet=p.get("sheet"), field=p.get("field"),
                                             expected=p.get("expected"), actual=p.get("actual")))
        schema_violation = bool(schema_cmp.get("violations"))

        # ---- 2) content diffs ----
        bv = before.get("values") or {}
        av = after.get("values") or {}
        counts: dict[str, int] = {}
        bucket = {"all": 0}

        def add_content(ch: dict[str, Any]) -> None:
            b = str(ch.get("scope") or "all")
            counts[b] = counts.get(b, 0) + 1
            bucket["all"] += 1
            if len(changes) < 2000:
                changes.append(ch)

        # -- support tabs --
        b_tabs = {t.get("title"): t for t in ((bv.get("support") or {}).get("tabs") or [])}
        a_tabs = {t.get("title"): t for t in ((av.get("support") or {}).get("tabs") or [])}
        for title in list(a_tabs.keys()) + [t for t in b_tabs if t not in a_tabs]:
            bt = b_tabs.get(title)
            at = a_tabs.get(title)
            scope = f"support.{title}"
            if bt is None:
                add_content(_change(scope, "tab_added", f"支撑表新增页签「{title}」", sheet=title))
                continue
            if at is None:
                add_content(_change(scope, "tab_removed", f"支撑表页签「{title}」被删除", sheet=title))
                continue
            bmat = [[_clean(x) for x in (r or [])] for r in (bt.get("values") or [])]
            amat = [[_clean(x) for x in (r or [])] for r in (at.get("values") or [])]
            width = max([len(r) for r in bmat] + [len(r) for r in amat] + [0])
            rows = max(len(bmat), len(amat))
            b_header = bmat[0] if bmat else []
            a_header = amat[0] if amat else []
            for ridx in range(rows):
                brow = bmat[ridx] if ridx < len(bmat) else []
                arow = amat[ridx] if ridx < len(amat) else []
                bne = _rows_nonempty(brow)
                ane = _rows_nonempty(arow)
                if ridx == 0:
                    # header row: covered by SchemaGuard violation too; report content-level here
                    hp = _trim_header(brow)
                    ha = _trim_header(arow)
                    if hp != ha:
                        for j in range(max(len(hp), len(ha))):
                            if (hp[j] if j < len(hp) else None) != (ha[j] if j < len(ha) else None):
                                add_content(_change(scope, "header_changed",
                                                    f"支撑表「{title}」第{j + 1}列表头变化",
                                                    sheet=title, row=1, column=j + 1, letter=col_letter(j + 1),
                                                    before=hp[j] if j < len(hp) else None,
                                                    after=ha[j] if j < len(ha) else None))
                    continue
                if not bne and ane:
                    add_content(_change(scope, "data_row_added", f"支撑表「{title}」第{ridx + 1}行新增数据",
                                        sheet=title, row=ridx + 1, values=[v for _, v in ane[:12]]))
                elif bne and not ane:
                    add_content(_change(scope, "data_row_removed", f"支撑表「{title}」第{ridx + 1}行数据被清空",
                                        sheet=title, row=ridx + 1, values=[v for _, v in bne[:12]]))
                for cidx in range(width):
                    ev = brow[cidx] if cidx < len(brow) else ""
                    gv = arow[cidx] if cidx < len(arow) else ""
                    if _clean(ev) != _clean(gv):
                        header = (a_header[cidx] if cidx < len(a_header) and a_header[cidx] else
                                  (b_header[cidx] if cidx < len(b_header) else ""))
                        add_content(_change(scope, "cell_changed",
                                            f"支撑表「{title}」{col_letter(cidx + 1)}{ridx + 1}（{header}）变化",
                                            sheet=title, row=ridx + 1, column=cidx + 1, letter=col_letter(cidx + 1),
                                            header=header, before=_clean(ev), after=_clean(gv)))
            # data-area merge changes (content slot, not protected config)
            bm = normalize_merges(bt.get("merges") or [])
            am = normalize_merges(at.get("merges") or [])
            if bm != am:
                added = [m for m in am if m not in bm]
                removed = [m for m in bm if m not in am]
                if added or removed:
                    add_content(_change(scope, "merge_changed", f"支撑表「{title}」合并区域变化",
                                        sheet=title, added=added, removed=removed))

        # -- scene --
        bsc = bv.get("scene")
        asc = av.get("scene")
        if isinstance(bsc, Mapping) or isinstance(asc, Mapping):
            scope = "scene"
            if bsc is None:
                add_content(_change(scope, "scene_added", "场景清单表新增"))
            elif asc is None:
                add_content(_change(scope, "scene_removed", "场景清单表被移除"))
            else:
                bmat = [[_clean(x) for x in (r or [])] for r in (bsc.get("values") or [])]
                amat = [[_clean(x) for x in (r or [])] for r in (asc.get("values") or [])]
                b_header = _trim_header(bmat[1] if len(bmat) > 1 else [])
                a_header = _trim_header(amat[1] if len(amat) > 1 else [])
                # header row 2: activity columns added / removed / renamed
                sm = difflib.SequenceMatcher(None, b_header, a_header, autojunk=False)
                for tag, i1, i2, j1, j2 in sm.get_opcodes():
                    if tag == "equal":
                        continue
                    if tag == "replace" and (i2 - i1) == (j2 - j1):
                        for k in range(i2 - i1):
                            old, new = b_header[i1 + k], a_header[j1 + k]
                            if old != new:
                                add_content(_change(scope, "scene_column_renamed",
                                                    f"场景清单第2行第{j1 + k + 1}列列头由「{old}」改为「{new}」",
                                                    sheet=asc.get("sheet_title"), row=2, column=j1 + k + 1,
                                                    letter=col_letter(j1 + k + 1), before=old, after=new,
                                                    is_activity_col=new not in _SCENE_META_HEADERS))
                    else:
                        for k in range(i1, i2):
                            old = b_header[k]
                            add_content(_change(scope, "scene_column_removed",
                                                f"场景清单活动列「{old}」被删除（原第{k + 1}列）",
                                                sheet=asc.get("sheet_title"), row=2, column=k + 1,
                                                letter=col_letter(k + 1), header=old,
                                                is_activity_col=old not in _SCENE_META_HEADERS))
                        for k in range(j1, j2):
                            new = a_header[k]
                            add_content(_change(scope, "scene_column_added",
                                                f"场景清单新增列「{new}」（第{k + 1}列）",
                                                sheet=asc.get("sheet_title"), row=2, column=k + 1,
                                                letter=col_letter(k + 1), header=new,
                                                is_activity_col=new not in _SCENE_META_HEADERS))
                common = _common_cols(b_header, a_header)
                # role row 3
                b_role = bmat[2] if len(bmat) > 2 else []
                a_role = amat[2] if len(amat) > 2 else []
                for aj, bi_, h in common:
                    bv_ = b_role[bi_] if bi_ < len(b_role) else ""
                    av_ = a_role[aj] if aj < len(a_role) else ""
                    if norm_text(bv_) != norm_text(av_):
                        add_content(_change(scope, "scene_role_changed",
                                            f"场景清单第3行「{h}」责任角色由「{bv_}」改为「{av_}」",
                                            sheet=asc.get("sheet_title"), row=3, column=aj + 1,
                                            letter=col_letter(aj + 1), header=h, before=_clean(bv_), after=_clean(av_)))
                # find name column / activity columns from after header
                name_idx = None
                for j, h in enumerate(a_header):
                    if h in ("流程场景名称", "场景名称"):
                        name_idx = j
                        break

                def _scenario_name(row: list[str]) -> str:
                    if name_idx is not None and name_idx < len(row):
                        return row[name_idx]
                    return row[1] if len(row) > 1 else ""

                # data rows
                rows = max(len(bmat), len(amat))
                for ridx in range(3, rows):  # 0-based rows 3.. => sheet rows 4..
                    brow = bmat[ridx] if ridx < len(bmat) else []
                    arow = amat[ridx] if ridx < len(amat) else []
                    bne = _rows_nonempty(brow)
                    ane = _rows_nonempty(arow)
                    if not bne and ane:
                        add_content(_change(scope, "scene_row_added", f"场景清单第{ridx + 1}行新增场景",
                                            sheet=asc.get("sheet_title"), row=ridx + 1,
                                            scenario=_scenario_name(arow), values=[v for _, v in ane[:12]]))
                        continue
                    if bne and not ane:
                        add_content(_change(scope, "scene_row_removed", f"场景清单第{ridx + 1}行场景被删除",
                                            sheet=asc.get("sheet_title"), row=ridx + 1,
                                            scenario=_scenario_name(brow), values=[v for _, v in bne[:12]]))
                        continue
                    if not bne and not ane:
                        continue
                    scenario = _scenario_name(arow) or _scenario_name(brow)
                    for aj, bi_, h in common:
                        bv_ = brow[bi_] if bi_ < len(brow) else ""
                        av_ = arow[aj] if aj < len(arow) else ""
                        if h not in _SCENE_META_HEADERS:
                            # activity column -> checkmark toggled?
                            if _is_mark(bv_) != _is_mark(av_) or (not _is_mark(bv_) and _clean(bv_) != _clean(av_)):
                                if _is_mark(bv_) or _is_mark(av_):
                                    add_content(_change(scope, "checkmark_toggled",
                                                        f"场景「{scenario}」活动「{h}」勾选由 {bool(_is_mark(bv_))} 变为 {bool(_is_mark(av_))}",
                                                        sheet=asc.get("sheet_title"), row=ridx + 1, column=aj + 1,
                                                        letter=col_letter(aj + 1), activity=h, scenario=scenario,
                                                        before=_clean(bv_), after=_clean(av_),
                                                        turned_on=bool(_is_mark(av_) and not _is_mark(bv_))))
                                else:
                                    add_content(_change(scope, "cell_changed",
                                                        f"场景「{scenario}」单元格 {col_letter(aj + 1)}{ridx + 1} 变化",
                                                        sheet=asc.get("sheet_title"), row=ridx + 1, column=aj + 1,
                                                        letter=col_letter(aj + 1), header=h, kind="scene_activity_value",
                                                        scenario=scenario, before=_clean(bv_), after=_clean(av_)))
                        elif _clean(bv_) != _clean(av_):
                            if h in ("流程场景名称", "场景名称"):
                                add_content(_change(scope, "scenario_renamed",
                                                    f"场景第{ridx + 1}行名称由「{bv_}」改为「{av_}」",
                                                    sheet=asc.get("sheet_title"), row=ridx + 1, column=aj + 1,
                                                    letter=col_letter(aj + 1), header=h, before=_clean(bv_),
                                                    after=_clean(av_), scenario=scenario))
                            else:
                                add_content(_change(scope, "cell_changed",
                                                    f"场景「{scenario}」{h} 由「{bv_}」改为「{av_}」",
                                                    sheet=asc.get("sheet_title"), row=ridx + 1, column=aj + 1,
                                                    letter=col_letter(aj + 1), header=h, kind="scene_meta",
                                                    scenario=scenario, before=_clean(bv_), after=_clean(av_)))
                # columns removed / added: report checkmarks/values carried by them compactly
                for tag, i1, i2, j1, j2 in sm.get_opcodes():
                    if tag in ("delete", "replace") and i2 > i1:
                        removed_headers = b_header[i1:i2]
                        for ridx in range(3, len(bmat)):
                            for k in range(i1, min(i2, len(bmat[ridx]))):
                                if _clean(bmat[ridx][k]).strip():
                                    add_content(_change(scope, "scene_column_value_lost",
                                                        f"被删列「{b_header[k]}」第{ridx + 1}行原有值「{_clean(bmat[ridx][k])}」",
                                                        row=ridx + 1, column=k + 1, letter=col_letter(k + 1),
                                                        header=b_header[k], before=_clean(bmat[ridx][k])))
                    if tag in ("insert", "replace") and j2 > j1:
                        for j in range(j1, j2):
                            h = a_header[j]
                            if h in b_header:
                                continue
                            adds = sum(1 for ridx in range(3, len(amat))
                                       if j < len(amat[ridx]) and _clean(amat[ridx][j]).strip())
                            if adds:
                                add_content(_change(scope, "scene_column_values_added",
                                                    f"新增列「{h}」第4行起有 {adds} 个非空单元格",
                                                    column=j + 1, letter=col_letter(j + 1), header=h, nonempty_cells=adds))

        # -- doc tables (content) --
        b_doc = bv.get("doc") or {}
        a_doc = av.get("doc") or {}
        b_tables = {t.get("block_id"): t for t in (b_doc.get("tables") or [])}
        a_tables = {t.get("block_id"): t for t in (a_doc.get("tables") or [])}
        for bid in list(a_tables.keys()) + [b for b in b_tables if b not in a_tables]:
            bt = b_tables.get(bid)
            at = a_tables.get(bid)
            scope = f"doc.table[{at.get('index') if at else bt.get('index')}]"
            if bt is None:
                add_content(_change(scope, "doc_table_added", f"文档新增受保护表 {bid}", block_id=bid))
                continue
            if at is None:
                add_content(_change(scope, "doc_table_removed", f"文档表 {bid} 被删除", block_id=bid))
                continue
            brows = [[_clean(x) for x in (r or [])] for r in (bt.get("rows") or [])]
            arows = [[_clean(x) for x in (r or [])] for r in (at.get("rows") or [])]
            width = max([len(r) for r in brows] + [len(r) for r in arows] + [0])
            if (brows[0] if brows else []) != (arows[0] if arows else []):
                for c in range(width):
                    bv_ = (brows[0][c] if brows and c < len(brows[0]) else "")
                    av_ = (arows[0][c] if arows and c < len(arows[0]) else "")
                    if bv_ != av_:
                        add_content(_change(scope, "doc_header_changed", f"文档表第{c + 1}列表头变化",
                                            block_id=bid, row=1, column=c + 1, letter=col_letter(c + 1),
                                            before=bv_, after=av_))
            for ridx in range(1, max(len(brows), len(arows))):
                brow = brows[ridx] if ridx < len(brows) else []
                arow = arows[ridx] if ridx < len(arows) else []
                bne = _rows_nonempty(brow)
                ane = _rows_nonempty(arow)
                if not bne and ane:
                    add_content(_change(scope, "doc_row_added", f"文档表新增第{ridx + 1}表行", block_id=bid, row=ridx + 1))
                elif bne and not ane:
                    add_content(_change(scope, "doc_row_removed", f"文档表第{ridx + 1}表行被清空", block_id=bid, row=ridx + 1))
                for c in range(width):
                    bv_ = brow[c] if c < len(brow) else ""
                    av_ = arow[c] if c < len(arow) else ""
                    if _clean(bv_) != _clean(av_):
                        header = (arows[0][c] if arows and c < len(arows[0]) else
                                  (brows[0][c] if brows and c < len(brows[0]) else ""))
                        add_content(_change(scope, "doc_cell_changed",
                                            f"文档表第{ridx + 1}表行第{c + 1}列（{header}）变化",
                                            block_id=bid, row=ridx + 1, column=c + 1, letter=col_letter(c + 1),
                                            header=header, before=_clean(bv_), after=_clean(av_)))
        # -- doc revision / media --
        if before.get("revision") != after.get("revision"):
            add_content(_change("doc", "doc_revision_changed", "文档 revision 变化",
                                before=before.get("revision"), after=after.get("revision")))
        bm_ = before.get("doc_media") or {}
        am_ = after.get("doc_media") or {}
        if bm_.get("raw_content_sha256") != am_.get("raw_content_sha256"):
            add_content(_change("doc", "doc_text_changed", "文档正文文本变化",
                                before=bm_.get("raw_content_sha256"), after=am_.get("raw_content_sha256")))
        if bm_.get("image_tokens") != am_.get("image_tokens"):
            add_content(_change("doc", "image_changed", "文档图片 token 列表变化",
                                before=bm_.get("image_tokens"), after=am_.get("image_tokens")))
        if bm_.get("board_tokens") != am_.get("board_tokens"):
            add_content(_change("doc", "board_changed", "文档画板块 token 列表变化",
                                before=bm_.get("board_tokens"), after=am_.get("board_tokens")))
        bc = bm_.get("comments") or {}
        ac = am_.get("comments") or {}
        if bc.get("status") == "ok" and ac.get("status") == "ok" and bc.get("sha256") != ac.get("sha256"):
            add_content(_change("doc", "comments_changed", "文档批注变化",
                                before_count=bc.get("count"), after_count=ac.get("count")))
        if _sha(before.get("table_hashes") or {}) != _sha(after.get("table_hashes") or {}):
            pass  # table changes are already explained per cell; table_hashes kept in snapshot

        # ---- 3) self-write filtering (match own write event first) ----
        self_write_event = None
        events_list = list(events or [])
        for ev in events_list:
            after_match = (ev.get("sync_after_hash") == after.get("content_hash")
                           or ev.get("after_hash") == after.get("content_hash"))
            before_vals = [ev.get("sync_before_hash"), ev.get("before_hash")]
            before_ok = any(v == before.get("content_hash") for v in before_vals if v is not None)
            if after_match and before_ok:
                self_write_event = ev
                break
        if self_write_event is not None:
            # data-area merges are content slots written by the executor; an own-write event explains them
            protected_changes = [
                c for c in protected_changes
                if not (c["type"] == "protected_config_pending" and c.get("pending_type") in
                        ("support_merges_data_area_changed", "support_merges_data_area_mismatch"))
            ]
            schema_violation = any(c["type"] == "protected_config_violation" for c in protected_changes)
        raw_changes = protected_changes + changes
        filtered_changes: list[dict[str, Any]] = list(raw_changes) if self_write_event is not None else []
        all_changes: list[dict[str, Any]] = [] if self_write_event is not None else list(raw_changes)
        schema_pending_remaining = [c for c in protected_changes if c["type"] == "protected_config_pending"]
        schema_needs_review = bool(schema_pending_remaining)

        # ---- 4) intent (checked against the online evidence that remains) ----
        intent = IntentParser().evaluate(hint, all_changes)

        by_type: dict[str, int] = {}
        by_scope: dict[str, int] = {}
        for ch in all_changes:
            by_type[ch["type"]] = by_type.get(ch["type"], 0) + 1
            by_scope[ch["scope"]] = by_scope.get(ch["scope"], 0) + 1
        filtered_by_type: dict[str, int] = {}
        for ch in filtered_changes:
            filtered_by_type[ch["type"]] = filtered_by_type.get(ch["type"], 0) + 1

        content_changed = bool(all_changes)
        if schema_violation:
            decision = "schema_violation"
        elif intent.get("hint_conflict"):
            decision = "hint_conflict"
        elif intent.get("status") == "needs_review":
            decision = "needs_review"
        elif content_changed:
            decision = "changes"
        elif schema_needs_review:
            decision = "needs_review"
        else:
            decision = "no_op"
        needs_review: list[dict[str, Any]] = []
        if schema_violation:
            needs_review.extend(copy.deepcopy([c for c in protected_changes if c["type"] == "protected_config_violation"]))
        if schema_needs_review:
            needs_review.extend(copy.deepcopy(schema_pending_remaining))
        if intent.get("status") == "needs_review" and intent.get("reason"):
            needs_review.append({"type": "intent_" + str(intent.get("reason")), "message": intent.get("message")})
        online_noop = (not all_changes) and (not schema_violation) and (not schema_needs_review)
        return {
            "schema": CHANGESET_SCHEMA,
            "no_op": online_noop,
            "decision": decision,
            "changes": all_changes,
            "change_count": len(all_changes),
            "counts": {"by_type": by_type, "by_scope": by_scope, "total_before_cap": bucket["all"]},
            "truncated": truncation,
            "schema_check": {
                "decision": schema_cmp.get("decision"),
                "violations": copy.deepcopy(schema_cmp.get("violations") or []),
                "pending": copy.deepcopy(schema_cmp.get("pending") or []),
                "verified": copy.deepcopy(schema_cmp.get("verified") or []),
                "notes": copy.deepcopy(schema_cmp.get("notes") or []),
                "unreadable": copy.deepcopy(schema_cmp.get("unreadable") or []),
            },
            "before": {"content_hash": before.get("content_hash"), "revision": before.get("revision"),
                       "captured_at": before.get("captured_at")},
            "after": {"content_hash": after.get("content_hash"), "revision": after.get("revision"),
                      "captured_at": after.get("captured_at")},
            "content_changed": content_changed or bool(filtered_changes),
            "revision_changed": before.get("revision") != after.get("revision"),
            "intent": intent,
            "hint_conflict": bool(intent.get("hint_conflict")),
            "online_authoritative": True,
            "needs_review": needs_review,
            "self_write_filtered": self_write_event is not None,
            "self_write_event": copy.deepcopy(self_write_event) if self_write_event else None,
            "filtered_changes": filtered_changes,
            "filtered_change_count": len(filtered_changes),
            "filtered_by_type": filtered_by_type,
        }


def structural_diff(before: Mapping[str, Any], after: Mapping[str, Any], *,
                    policy: SchemaPolicy | None = None,
                    events: Iterable[Mapping[str, Any]] | None = None,
                    hint: str | None = None) -> dict[str, Any]:
    return StructuralDiff(policy).diff(before, after, events=events, hint=hint)


# ---------------------------------------------------------------------------
# Minimal IntentParser
# ---------------------------------------------------------------------------


class IntentParser:
    """Minimal Chinese keyword intent parser checked against online evidence.

    Categories: add / remove / rename / check / modify.
    The online diff is authoritative.  Hint vs online:
      * claim supported by matching change(s) -> confirmed (or partial if the
        online diff has extra changes the hint did not mention -> omitted recorded)
      * single clear claim not supported by online -> ``hint_conflict``
      * several claims with some unsupported, or no recognizable keyword ->
        ``needs_review``
      * no hint -> ``not_provided`` (pure evidence)
    """

    CATEGORY_TYPES = {
        "add": {"scene_column_added", "scene_row_added", "scene_column_values_added",
                "data_row_added", "doc_row_added", "doc_table_added", "tab_added"},
        "remove": {"scene_column_removed", "scene_row_removed", "scene_column_value_lost",
                   "data_row_removed", "doc_row_removed", "doc_table_removed", "tab_removed"},
        "rename": {"scenario_renamed", "scene_column_renamed"},
        "check": {"checkmark_toggled"},
        "modify": {"cell_changed", "doc_cell_changed", "doc_text_changed", "scene_role_changed",
                   "merge_changed", "doc_header_changed", "header_changed"},
    }
    _CHECK_PHRASES = ("取消勾选", "取消打勾", "去掉勾选", "去掉勾", "取消勾", "勾选", "打勾", "勾上", "勾掉", "勾")
    _RENAME_PHRASES = ("改名", "重命名", "更名为", "名称改为", "名字改为", "改名为", "改成")
    _ADD_PHRASES = ("增加", "新增", "添加", "加一行", "加一列", "加个")
    _REMOVE_PHRASES = ("删除", "删掉", "移除", "去掉")
    _MODIFY_PHRASES = ("修改", "调整", "更新", "变更", "改一下", "改了", "改为")

    def parse(self, hint: str | None) -> list[dict[str, Any]]:
        if not hint or not str(hint).strip():
            return []
        s = str(hint)
        claims: list[dict[str, Any]] = []
        found: list[str] = []
        for kw in self._CHECK_PHRASES:
            if kw in s:
                found.append(kw)
        if found:
            claims.append({"category": "check", "keywords": found})
            for kw in sorted(self._CHECK_PHRASES, key=len, reverse=True):
                s = s.replace(kw, " ")
        found = [kw for kw in self._RENAME_PHRASES if kw in s]
        if found:
            claims.append({"category": "rename", "keywords": found})
            # "改成/改名为" also implies modify; keep rename as the primary claim and strip
            for kw in sorted(self._RENAME_PHRASES, key=len, reverse=True):
                s = s.replace(kw, " ")
        found = [kw for kw in self._ADD_PHRASES if kw in s]
        if found:
            claims.append({"category": "add", "keywords": found})
            for kw in sorted(self._ADD_PHRASES, key=len, reverse=True):
                s = s.replace(kw, " ")
        found = [kw for kw in self._REMOVE_PHRASES if kw in s]
        if found:
            claims.append({"category": "remove", "keywords": found})
            for kw in sorted(self._REMOVE_PHRASES, key=len, reverse=True):
                s = s.replace(kw, " ")
        found = [kw for kw in self._MODIFY_PHRASES if kw in s]
        if found and "rename" not in {c["category"] for c in claims}:
            claims.append({"category": "modify", "keywords": found})
        return claims

    @staticmethod
    def extract_targets(hint: str | None) -> list[str]:
        if not hint:
            return []
        s = str(hint)
        targets: list[str] = []
        for m in re.findall(r"[「“\"'《]([^」”\"'》]{1,40})[」”\"'》]", s):
            t = m.strip()
            if t and t not in targets:
                targets.append(t)
        for m in re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-\.]{1,30}", s):
            if m not in targets and not re.fullmatch(r"\d+", m) or (m.isdigit() and len(m) >= 3):
                if m not in targets:
                    targets.append(m)
        return targets

    @staticmethod
    def _searchable(ch: Mapping[str, Any]) -> str:
        keys = ("header", "activity", "scenario", "before", "after", "sheet", "scope", "values",
                "field", "letter", "row")
        text = []
        for k in keys:
            v = ch.get(k)
            if v is not None:
                text.append(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
        return " ".join(text).lower()

    def evaluate(self, hint: str | None, changes: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        changes = list(changes or [])
        base = {"hint": hint if (hint is not None and str(hint).strip()) else None,
                "online_authoritative": True}
        if hint is None or not str(hint).strip():
            base.update({"status": "not_provided", "claims": [], "matched_categories": [],
                         "unmatched_categories": [], "hint_conflict": False,
                         "omitted_changes": [], "omitted_count": 0, "confidence": "n/a"})
            return base
        claims = self.parse(hint)
        targets = self.extract_targets(hint)
        if not claims:
            base.update({"status": "needs_review", "claims": [], "matched_categories": [],
                         "unmatched_categories": [], "hint_conflict": False,
                         "omitted_changes": [], "omitted_count": 0, "confidence": "low",
                         "targets": targets, "reason": "unparsed_or_ambiguous",
                         "message": "提示无法解析为 增加/删除/改名/勾选/修改 之一（低置信/多义）→ NeedsReview，以线上证据为准"})
            return base
        matched: list[dict[str, Any]] = []
        unmatched: list[dict[str, Any]] = []
        covered_ids: set[int] = set()
        for claim in claims:
            types = self.CATEGORY_TYPES.get(claim["category"], set())
            pool = [(i, ch) for i, ch in enumerate(changes) if ch.get("type") in types]
            if targets:
                pool = [(i, ch) for i, ch in pool
                        if any(t.lower() in self._searchable(ch) for t in targets)]
            claim["matching_changes"] = [ch.get("type") for _, ch in pool]
            claim["matching_count"] = len(pool)
            if pool:
                matched.append(claim)
                covered_ids.update(i for i, _ in pool)
            else:
                unmatched.append(claim)
        omitted = [{"type": ch.get("type"), "scope": ch.get("scope"),
                    "message": ch.get("message")} for i, ch in enumerate(changes) if i not in covered_ids]
        # Keep only content-ish changes as "omitted" (protected schema handled separately)
        omitted_content = [c for c in omitted if c.get("scope") != "schema"]
        out = dict(base)
        out.update({"claims": claims, "targets": targets,
                    "matched_categories": [c["category"] for c in matched],
                    "unmatched_categories": [c["category"] for c in unmatched],
                    "omitted_changes": omitted_content, "omitted_count": len(omitted_content)})
        if not unmatched:
            out["status"] = "confirmed" if not omitted_content else "partial"
            out["hint_conflict"] = False
            out["confidence"] = "high"
            out["note"] = ("提示与线上变更一致" if not omitted_content else
                           f"提示已确认，但线上还有 {len(omitted_content)} 条未提及变更（漏说），已全部保留在 changes 中")
        else:
            if len(claims) == 1:
                out["status"] = "conflict"
                out["hint_conflict"] = True
                out["confidence"] = "high"
                out["reason"] = "hint_claim_not_supported_by_online_evidence"
                out["message"] = "提示声称的变更在线上证据中不存在或不匹配（以线上为准）"
            else:
                out["status"] = "needs_review"
                out["hint_conflict"] = False
                out["confidence"] = "low"
                out["reason"] = "multiple_claims_some_unmatched"
                out["message"] = "提示含多条主张且部分缺乏线上证据 → NeedsReview（以线上为准）"
        return out


# ---------------------------------------------------------------------------
# Independent no-op receipt
# ---------------------------------------------------------------------------


def _media_view(snap: Mapping[str, Any]) -> dict[str, Any]:
    m = snap.get("doc_media") or {}
    return {
        "revision": snap.get("revision"),
        "image_tokens": m.get("image_tokens"),
        "image_tokens_sha256": m.get("image_tokens_sha256"),
        "board_tokens": m.get("board_tokens"),
        "raw_content_sha256": m.get("raw_content_sha256"),
        "comments": m.get("comments"),
    }


def build_noop_receipt(
    run_id: str,
    snap_before: Mapping[str, Any],
    snap_after: Mapping[str, Any],
    exec_result: Mapping[str, Any] | WriteResult | None,
    *,
    plan_sha256: str = "",
    scope: str = "executed_content_slots(support+scene); doc tables pending/unimplemented",
    timestamp: str | None = None,
    expected_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Build a fresh no-op receipt from two independently captured snapshots."""
    er: dict[str, Any] = exec_result.to_dict() if isinstance(exec_result, WriteResult) else dict(exec_result or {})
    ts = timestamp or _now_iso()
    before_media = _media_view(snap_before)
    after_media = _media_view(snap_after)
    b_hash = snap_before.get("content_hash") or snapshot_content_hash(snap_before)
    a_hash = snap_after.get("content_hash") or snapshot_content_hash(snap_after)
    b_readback = readback_content_hash(snap_before.get("values"))
    a_readback = readback_content_hash(snap_after.get("values"))
    b_th = snap_before.get("table_hashes") or {}
    a_th = snap_after.get("table_hashes") or {}
    b_com = (before_media.get("comments") or {})
    a_com = (after_media.get("comments") or {})
    comments_judge = None
    if b_com.get("status") == "ok" and a_com.get("status") == "ok":
        comments_judge = b_com.get("sha256") == a_com.get("sha256")
    unchanged = {
        "snapshot_hash": b_hash == a_hash,
        "revision": snap_before.get("revision") == snap_after.get("revision"),
        "schema_fingerprint": snap_before.get("schema_fingerprint") == snap_after.get("schema_fingerprint"),
        "doc_image_tokens": before_media.get("image_tokens") == after_media.get("image_tokens"),
        "doc_board_tokens": before_media.get("board_tokens") == after_media.get("board_tokens"),
        "doc_raw_content": before_media.get("raw_content_sha256") == after_media.get("raw_content_sha256"),
        "comments": comments_judge,
        "doc_tables": _sha((b_th.get("doc_tables") or [])) == _sha((a_th.get("doc_tables") or [])),
        "support_values": _sha(b_th.get("support") or {}) == _sha(a_th.get("support") or {}),
        "scene_values": b_th.get("scene") == a_th.get("scene"),
        "readback_content": b_readback == a_readback,
    }
    judged = [v for k, v in unchanged.items() if v is not None]
    truly_unchanged = all(judged)
    write_calls = int(er.get("write_calls", 0) or 0)
    exec_no_op = bool(er.get("no_op")) and write_calls == 0
    schema_gate = er.get("schema_gate") or {}
    pre = schema_gate.get("pre") or {}
    post = schema_gate.get("post") or {}
    receipt: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "kind": "independent_noop_receipt",
        "run_id": run_id,
        "timestamp": ts,
        "created_at": ts,
        "no_op": bool(exec_no_op and truly_unchanged),
        "reason": ("plan_matches_online_zero_write_calls" if exec_no_op else "executor_not_noop"),
        "scope": scope,
        "write_calls": write_calls,
        "plan_sha256": plan_sha256 or er.get("plan_sha256") or "",
        "tokens": {"doc": (snap_after.get("tokens") or {}).get("doc"),
                   "support": (snap_after.get("tokens") or {}).get("support"),
                   "scene": (snap_after.get("tokens") or {}).get("scene")},
        "before": {"snapshot_hash": b_hash, "readback_hash": b_readback,
                   "revision": snap_before.get("revision"), "captured_at": snap_before.get("captured_at")},
        "after": {"snapshot_hash": a_hash, "readback_hash": a_readback,
                  "revision": snap_after.get("revision"), "captured_at": snap_after.get("captured_at")},
        "revision": {"before": snap_before.get("revision"), "after": snap_after.get("revision")},
        "doc": {
            "revision": after_media.get("revision"),
            "image_tokens": after_media.get("image_tokens"),
            "image_tokens_sha256": after_media.get("image_tokens_sha256"),
            "board_tokens": after_media.get("board_tokens"),
            "raw_content_sha256": after_media.get("raw_content_sha256"),
            "comments": after_media.get("comments"),
        },
        "schema_check": {
            "fingerprint": snap_after.get("schema_fingerprint"),
            "before_fingerprint": snap_before.get("schema_fingerprint"),
            "expected_fingerprint": expected_fingerprint or pre.get("expected_fingerprint"),
            "decision": post.get("decision") or pre.get("decision"),
            "pre_write_decision": pre.get("decision"),
            "post_write_decision": post.get("decision", pre.get("decision")),
            "violations": len(pre.get("violations") or []) + len(post.get("violations") or []),
            "coverage": post.get("coverage") or pre.get("coverage"),
        },
        "table_values_sha256": {
            "support": copy.deepcopy(a_th.get("support") or {}),
            "scene": a_th.get("scene"),
            "doc_tables": copy.deepcopy(a_th.get("doc_tables") or []),
        },
        "unchanged": unchanged,
        "checks": {
            "executor_no_op": bool(er.get("no_op")),
            "zero_write_calls": write_calls == 0,
            "snapshot_before_equals_after": b_hash == a_hash,
            "readback_before_equals_after": b_readback == a_readback,
            "truly_unchanged": truly_unchanged,
            "comments_checked": comments_judge is not None,
        },
        "pending_from_plan": copy.deepcopy(er.get("pending") or []),
        "note": ("独立 no-op 回执：本次调用重新读取线上快照（before/after 两次独立 capture）并核对零写入；"
                 "不是复制上一次 verify/write_result 文件。列宽不可读、文档四表写入未实现等仍保留在 pending/risks 中。"),
    }
    receipt["receipt_sha256"] = _sha(receipt)
    return receipt


def _write_json_atomic(path: str | Path, obj: Any) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return str(p)


# ---------------------------------------------------------------------------
# apply_plan / sync_check
# ---------------------------------------------------------------------------


def _snap_brief(snap: Mapping[str, Any] | None, saved: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    if not snap:
        return None
    out = {
        "content_hash": snap.get("content_hash"),
        "snapshot_hash": snap.get("content_hash"),
        "readback_hash": readback_content_hash(snap.get("values")),
        "revision": snap.get("revision"),
        "captured_at": snap.get("captured_at"),
        "schema_fingerprint": snap.get("schema_fingerprint"),
        "image_tokens_sha256": (snap.get("doc_media") or {}).get("image_tokens_sha256"),
    }
    if saved:
        out["snapshot_path"] = saved.get("path")
        out["snapshot_file_sha256"] = saved.get("file_sha256")
    return out


def apply_plan(
    adapter: Any,
    tokens: Any,
    plan: Any,
    schema_expected: Mapping[str, Any],
    *,
    state_dir: str | Path,
    dry_run: bool = False,
    allow_content_write: bool = True,
    policy: SchemaPolicy | None = None,
    run_id: str | None = None,
    base_revision: Any = None,
    base_snapshot_hash: str | None = None,
    hint: str | None = None,
    receipt_path: str | Path | None = None,
    result_path: str | Path | None = None,
    op_delay: float = 0.0,
    sleep_fn: Callable[[float], Any] | None = None,
    comment_reader: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Apply a write plan through the executor with snapshot/diff/no-op receipt."""
    import time as _time
    sleep_fn = sleep_fn or _time.sleep
    run_id = run_id or f"sync-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    state_dir_p = Path(state_dir)
    state_dir_p.mkdir(parents=True, exist_ok=True)
    tok = normalize_tokens(tokens)
    expected_capture = schema_expected or {}
    pol = policy or _policy_from(expected_capture)

    # ---- 1) independent before snapshot (read-only) ----
    snap_before = capture_snapshot(adapter, tok, policy=pol, comment_reader=comment_reader, run_id=run_id)
    saved_before = save_snapshot(snap_before, state_dir_p, run_id=run_id)
    ledger = load_state(state_dir_p)

    def _result(status: str, ok: bool, **extra: Any) -> dict[str, Any]:
        out = {
            "schema": APPLY_SCHEMA,
            "run_id": run_id,
            "status": status,
            "ok": ok,
            "no_op": bool(extra.pop("no_op", False)),
            "dry_run": bool(dry_run),
            "write_calls": int(extra.pop("write_calls", 0)),
            "plan_sha256": extra.pop("plan_sha256", None) or str(getattr(plan, "plan_sha256", None)
                                                                   or (plan.get("plan_sha256") if isinstance(plan, Mapping) else "")),
            "tokens": tok,
            "base": {"base_revision": base_revision, "base_snapshot_hash": base_snapshot_hash},
            "before": _snap_brief(snap_before, saved_before),
            "after": extra.pop("after", None),
            "write_result": extra.pop("write_result", None),
            "changeset": extra.pop("changeset", None),
            "receipt": extra.pop("receipt", None),
            "receipt_path": extra.pop("receipt_path", None),
            "state_path": str(state_dir_p / "write_state.json"),
            "finished_at": _now_iso(),
        }
        out.update(extra)
        _write_json_atomic(result_path or (state_dir_p / "sync_result.json"), out)
        return out

    # ---- 2) optimistic concurrency checks ----
    if base_revision is not None and str(snap_before.get("revision")) != str(base_revision):
        return _result("revision_conflict", False, no_op=False, write_calls=0,
                       error={"code": "REVISION_CONFLICT", "base_revision": base_revision,
                              "current_revision": snap_before.get("revision"),
                              "message": "乐观并发检查失败：线上 doc revision 与 baseRevision 不一致，零写入"},
                       after=_snap_brief(snap_before, saved_before))
    if base_snapshot_hash is not None and snap_before.get("content_hash") != base_snapshot_hash:
        return _result("snapshot_conflict", False, no_op=False, write_calls=0,
                       error={"code": "SNAPSHOT_CONFLICT", "base_snapshot_hash": base_snapshot_hash,
                              "current_snapshot_hash": snap_before.get("content_hash"),
                              "message": "乐观并发检查失败：线上内容快照与 base_snapshot_hash 不一致，零写入"},
                       after=_snap_brief(snap_before, saved_before))

    # ---- 3) execute through the single write path ----
    exec_result = execute_plan(
        adapter, tok["doc"], tok["support"], tok["scene"], plan, expected_capture,
        dry_run=dry_run, allow_content_write=allow_content_write, state_dir=state_dir_p,
        policy=pol, run_id=run_id, op_delay=op_delay, sleep_fn=sleep_fn,
        pre_snapshot=snap_before["values"],
    )
    er = exec_result.to_dict()
    wplan = WritePlan.from_projector(plan)
    plan_sha = wplan.plan_sha256

    # dry-run / gate failures / needs_review: no post snapshot, no receipt
    if exec_result.status in ("dry_run", "write_disabled", "schema_violation", "schema_needs_review",
                              "needs_review", "failed", "not_started", "plan_value_illegal"):
        return _result(exec_result.status, exec_result.ok, no_op=False, write_calls=exec_result.write_calls,
                       write_result=er, after=_snap_brief(snap_before, saved_before),
                       error=exec_result.error)

    # ---- 4) independent after snapshot ----
    snap_after = capture_snapshot(adapter, tok, policy=pol, comment_reader=comment_reader, run_id=run_id)
    saved_after = save_snapshot(snap_after, state_dir_p, run_id=run_id)
    after_brief = _snap_brief(snap_after, saved_after)
    expected_fp = (expected_capture or {}).get("fingerprint") or protected_fingerprint(expected_capture)

    # ---- 5) ledger: sync snapshot hashes / events ----
    ledger = load_state(state_dir_p)
    if ledger is None:
        ledger = {"schema": "flow-expert.write-executor.state/1.0", "tokens": tok, "created_at": _now_iso()}
    prior_events = [e for e in (ledger.get("self_write_events") or [])
                    if e.get("run_id") != run_id]

    # changeset between the two snapshots; the current run's self-write event is filtered
    current_event = None
    for e in ledger.get("self_write_events") or []:
        if e.get("run_id") == run_id and e.get("after_hash") == exec_result.after.get("readback_hash"):
            # align the self-write event with the sync snapshot hashes (used by StructuralDiff)
            e["sync_before_hash"] = snap_before.get("content_hash")
            e["sync_after_hash"] = snap_after.get("content_hash")
            current_event = e
            break
    events_for_diff = [e for e in prior_events if e.get("run_id") != run_id]
    if current_event is not None:
        events_for_diff.append(current_event)
    changeset = StructuralDiff(pol).diff(snap_before, snap_after, events=events_for_diff, hint=hint)

    receipt: dict[str, Any] | None = None
    receipt_file: str | None = None
    if exec_result.no_op:
        # fresh independent receipt from the two separately captured snapshots
        receipt = build_noop_receipt(
            run_id, snap_before, snap_after, er, plan_sha256=plan_sha,
            scope=("executed content slots: support tabs + scene; doc tables "
                   "unsupported/pending (not verified as written)"),
            expected_fingerprint=expected_fp,
        )
        receipt_file = str(receipt_path) if receipt_path else str(state_dir_p / "noop_receipt.json")
        _write_json_atomic(receipt_file, receipt)

    ledger["tokens"] = tok
    ledger["updated_at"] = _now_iso()
    ledger["latest_snapshot_hash"] = snap_after.get("content_hash")
    ledger["latest_snapshot_path"] = saved_after.get("path")
    ledger["sync_snapshot_hash"] = snap_after.get("content_hash")
    ledger["last_sync"] = {
        "run_id": run_id, "at": _now_iso(), "status": exec_result.status, "ok": exec_result.ok,
        "no_op": bool(exec_result.no_op), "write_calls": exec_result.write_calls,
        "before_snapshot_hash": snap_before.get("content_hash"),
        "after_snapshot_hash": snap_after.get("content_hash"),
        "before_snapshot_path": saved_before.get("path"),
        "after_snapshot_path": saved_after.get("path"),
        "changeset_decision": changeset.get("decision"),
        "changeset_change_count": changeset.get("change_count"),
        "receipt_path": receipt_file,
        "hint": hint,
    }
    save_state(state_dir_p, ledger)

    status = exec_result.status
    return _result(status, exec_result.ok, no_op=bool(exec_result.no_op and (receipt or {}).get("no_op", exec_result.no_op)),
                   write_calls=exec_result.write_calls, plan_sha256=plan_sha, write_result=er,
                   changeset=changeset, after=after_brief, receipt=receipt, receipt_path=receipt_file,
                   snapshots={"before": saved_before, "after": saved_after})


def sync_check(
    adapter: Any,
    tokens: Any,
    *,
    state_dir: str | Path,
    policy: SchemaPolicy | None = None,
    run_id: str | None = None,
    base_revision: Any = None,
    receipt_path: str | Path | None = None,
    result_path: str | Path | None = None,
    hint: str | None = None,
    comment_reader: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Refresh check: compare current online state with the last saved snapshot.

    No writes at all.  When the state is unchanged (or only differs by a
    recorded self-write event) an independent ``noop_receipt.json`` is written.
    """
    run_id = run_id or f"check-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    state_dir_p = Path(state_dir)
    state_dir_p.mkdir(parents=True, exist_ok=True)
    tok = normalize_tokens(tokens)
    ledger = load_state(state_dir_p)
    pol = policy or _policy_from((ledger or {}).get("schema_expected_fingerprint") or {})
    current = capture_snapshot(adapter, tok, policy=pol, comment_reader=comment_reader, run_id=run_id)
    saved_cur = save_snapshot(current, state_dir_p, run_id=run_id)

    def _done(status: str, ok: bool, **extra: Any) -> dict[str, Any]:
        out = {
            "schema": "flow-expert.sync.check-result/1.0",
            "run_id": run_id,
            "status": status,
            "ok": ok,
            "no_op": bool(extra.pop("no_op", False)),
            "write_calls": 0,
            "tokens": tok,
            "current": _snap_brief(current, saved_cur),
            "finished_at": _now_iso(),
        }
        out.update(extra)
        _write_json_atomic(result_path or (state_dir_p / "sync_check_result.json"), out)
        return out

    if base_revision is not None and str(current.get("revision")) != str(base_revision):
        return _done("revision_conflict", False, no_op=False,
                     error={"code": "REVISION_CONFLICT", "base_revision": base_revision,
                            "current_revision": current.get("revision")})
    if ledger is None or not ledger.get("latest_snapshot_path"):
        return _done("no_baseline", False, no_op=False,
                     error={"code": "NO_BASELINE", "message": "state_dir 尚无上一份快照，无法做刷新比对"})
    prev_path = Path(ledger["latest_snapshot_path"])
    if not prev_path.is_file():
        return _done("baseline_missing", False, no_op=False,
                     error={"code": "BASELINE_MISSING", "path": str(prev_path)})
    prev = json.loads(prev_path.read_text(encoding="utf-8"))
    if ledger.get("latest_snapshot_hash") and prev.get("content_hash") != ledger.get("latest_snapshot_hash"):
        return _done("baseline_corrupted", False, no_op=False,
                     error={"code": "BASELINE_HASH_MISMATCH", "path": str(prev_path)})
    changeset = StructuralDiff(pol).diff(prev, current, events=ledger.get("self_write_events") or [], hint=hint)

    receipt = None
    receipt_file = None
    unchanged_for_receipt = changeset.get("decision") == "no_op" or changeset.get("self_write_filtered")
    if unchanged_for_receipt:
        er_like = {
            "no_op": True, "write_calls": 0, "plan_sha256": ledger.get("last_write", {}).get("plan_sha256")
            if isinstance(ledger.get("last_write"), Mapping) else "",
            "schema_gate": {"pre": {"decision": changeset["schema_check"].get("decision"),
                                    "expected_fingerprint": ledger.get("schema_expected_fingerprint"),
                                    "violations": changeset["schema_check"].get("violations"),
                                    "coverage": None},
                            "post": {"decision": changeset["schema_check"].get("decision")}},
            "pending": [],
        }
        receipt = build_noop_receipt(
            run_id, prev, current, er_like,
            plan_sha256=str(er_like.get("plan_sha256") or ""),
            scope="sync refresh check (no plan apply): doc + support + scene snapshot equality",
            expected_fingerprint=ledger.get("schema_expected_fingerprint"),
        )
        receipt["self_write_filtered"] = bool(changeset.get("self_write_filtered"))
        receipt["receipt_sha256"] = _sha({k: v for k, v in receipt.items() if k != "receipt_sha256"})
        receipt_file = str(receipt_path) if receipt_path else str(state_dir_p / "noop_receipt.json")
        _write_json_atomic(receipt_file, receipt)

    status = ("no_op" if changeset.get("decision") == "no_op" else
              "no_op_self_write_filtered" if changeset.get("self_write_filtered") else
              changeset.get("decision") or "changes")
    ledger["last_check"] = {
        "run_id": run_id, "at": _now_iso(), "status": status,
        "changeset_decision": changeset.get("decision"),
        "before_hash": prev.get("content_hash"), "after_hash": current.get("content_hash"),
        "receipt_path": receipt_file,
    }
    if changeset.get("decision") == "no_op" or changeset.get("self_write_filtered"):
        ledger["latest_snapshot_hash"] = current.get("content_hash")
        ledger["latest_snapshot_path"] = saved_cur.get("path")
        ledger["sync_snapshot_hash"] = current.get("content_hash")
    else:
        # keep latest_snapshot as the last verified baseline; record the observed snapshot separately
        ledger["last_observed_snapshot_hash"] = current.get("content_hash")
        ledger["last_observed_snapshot_path"] = saved_cur.get("path")
    ledger["updated_at"] = _now_iso()
    save_state(state_dir_p, ledger)
    return _done(status, True, no_op=bool(receipt and receipt.get("no_op")), changeset=changeset,
                 receipt=receipt, receipt_path=receipt_file, snapshot=saved_cur)
