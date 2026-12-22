"""Write executor (R0-06 first product slice): SchemaGuard gate -> content-slot writes -> readback.

This module is the *only* place that turns a ``projector.build_write_plan`` plan into
online write calls.  Scope of this slice (honest):

  * support sheet tabs (BI / L6 / BR): data-row values batch update, data-area
    merge sync (unmerge/merge only inside the data area), stale tail-row clear
    (backed up first);
  * scene sheet (flexible table): row 2 header / row 3 roles / scenario rows
    values batch update when the plan differs from online;
  * document tables: responsibility boundary -- this executor does not own docx
    table writes. The formal entry's ``doc_writer`` performs them separately and
    verifies cell readback; here they are reported as ``unsupported`` /
    ``pending`` and never faked as written by this module.
  * pictures / doc body / comments / column widths: not touched, not readable
    (column width unreadable is carried in SchemaGuard coverage).

Contract:
  * capture actual schema and compare with ``schema_expected`` BEFORE any write;
    a violation (or non-remediable pending) -> zero writes, ``SCHEMA_VIOLATION``
    evidence, state not updated, user configuration never silently repaired;
  * only content slots explicitly planned are written; header row 1 / columns /
    DV / tabs / frozen / grid are never written by this module;
  * after writing: re-capture schema (protected config must stay unchanged),
    read content back with ``ReadbackVerifier``; a no-op plan is detected by
    comparing planned values with the online readback BEFORE writing anything;
  * all writes are backed up first; a mid-way failure restores the old values /
    merges of AI-written cells only (never user content outside the plan) and
    reports what was restored;
  * state file ``<state_dir>/write_state.json`` is the second source of truth
    (delivered_set / revision / content hashes / schema fingerprint /
    last_write).  It is derived from readback only -- a model or plan argument
    can never overwrite it.

Pure standard library + sibling modules (no mvp_flow / office / requests).
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .feishu_online import FeishuOnlineError
from .projector import READBACK_SCHEMA, ReadbackVerifier, projection_expectation, read_online_snapshot
from .schema_guard import (
    SchemaPolicy,
    capture_schema,
    clean_cell,
    col_letter,
    compare_schema,
    dv_lookup,
    norm_text,
    normalize_merges,
    protected_fingerprint,
)

__all__ = [
    "RESULT_SCHEMA",
    "PLAN_SCHEMA",
    "STATE_SCHEMA",
    "WritePlan",
    "WriteResult",
    "execute_plan",
    "readback_content_hash",
    "load_state",
    "save_state",
]

RESULT_SCHEMA = "flow-expert.write-executor.result/1.0"
PLAN_SCHEMA = "flow-expert.write-executor.plan/1.0"
STATE_SCHEMA = "flow-expert.write-executor.state/1.0"

_MARK_VARIANTS = ("✔️", "✔", "√", "✓")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def _clean(value: Any) -> str:
    return clean_cell(value)


def _is_mark(value: Any) -> bool:
    return str(value).replace("\ufe0f", "").strip() in {m.replace("\ufe0f", "") for m in _MARK_VARIANTS}


def _mark_eq(expected: Any, actual: Any) -> bool:
    e = _clean(expected)
    a = _clean(actual) if actual is not None else ""
    if _is_mark(e):
        return _is_mark(a)
    return e.strip() == a.strip()


def _policy_from(obj: Any) -> SchemaPolicy:
    """Accept a SchemaPolicy, a capture (``policy`` key) or a policy dict."""
    if isinstance(obj, SchemaPolicy):
        return obj
    if isinstance(obj, Mapping):
        if "policy" in obj and isinstance(obj["policy"], Mapping):
            d = obj["policy"]
        else:
            d = obj
        return SchemaPolicy(
            data_area_tabs=tuple(d.get("data_area_tabs") or ()),
            data_start_row=int(d.get("data_start_row", 2) or 2),
            dv_max_rows=int(d.get("dv_max_rows", 1000) or 1000),
            require_column_widths=bool(d.get("require_column_widths", False)),
            compare_grid_rows=str(d.get("compare_grid_rows", "shrink_only") or "shrink_only"),
        )
    return SchemaPolicy()


def _merge_a1(m: Iterable[int]) -> str:
    r1, c1, r2, c2 = (int(x) for x in m)
    return f"{col_letter(c1 + 1)}{r1 + 1}:{col_letter(c2 + 1)}{r2 + 1}"


def _expand_merges(matrix: list[list[str]], merges: Iterable[Any] | None) -> list[list[str]]:
    regs = normalize_merges(merges or [])
    rows = [list(r) for r in matrix]
    for r1, c1, r2, c2 in regs:
        if r1 >= len(rows):
            continue
        top = rows[r1][c1] if c1 < len(rows[r1]) else ""
        for r in range(r1, min(r2 + 1, len(rows))):
            need = max(len(rows[r]), c2 + 1)
            if len(rows[r]) < need:
                rows[r].extend([""] * (need - len(rows[r])))
            for c in range(c1, c2 + 1):
                rows[r][c] = top
    return rows


def _pad_matrix(matrix: Iterable[Iterable[Any]] | None, width: int, height: int | None = None) -> list[list[str]]:
    out: list[list[str]] = []
    for row in matrix or []:
        vals = [_clean(x) for x in (row or [])]
        if len(vals) < width:
            vals.extend([""] * (width - len(vals)))
        out.append(vals[:width])
    if height is not None:
        while len(out) < height:
            out.append([""] * width)
    return out


def _nonempty_row(row: Iterable[Any] | None, width: int | None = None) -> list[tuple[int, str]]:
    cells = list(row or [])
    n = len(cells) if width is None else width
    out: list[tuple[int, str]] = []
    for i in range(min(n, len(cells))):
        v = _clean(cells[i])
        if v.strip():
            out.append((i + 1, v))
    return out


def _max_nonempty_col(matrix: Iterable[Iterable[Any]] | None) -> int:
    best = 0
    for row in matrix or []:
        for i, x in enumerate(row or []):
            if _clean(x).strip():
                best = max(best, i + 1)
    return best


# ---------------------------------------------------------------------------
# Serializable WritePlan / WriteResult
# ---------------------------------------------------------------------------


@dataclass
class WritePlan:
    """Normalized, serializable view of a projector write plan.

    ``operations`` are the content-slot operations this executor understands:
    ``values_batch_update`` (support/scene), ``sync_data_merges`` (support
    data-area merges only).  Anything else in the source plan is listed in
    ``unsupported`` and never executed.
    """

    schema: str = PLAN_SCHEMA
    source_schema: str = ""
    ready: bool = False
    status: str = "needs_review"
    plan_sha256: str = ""
    operations: list[dict[str, Any]] = field(default_factory=list)
    unsupported: list[dict[str, Any]] = field(default_factory=list)
    needs_review: list[dict[str, Any]] = field(default_factory=list)
    advisories: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    plan: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "source_schema": self.source_schema,
            "ready": self.ready,
            "status": self.status,
            "plan_sha256": self.plan_sha256,
            "operations": copy.deepcopy(self.operations),
            "unsupported": copy.deepcopy(self.unsupported),
            "needs_review": copy.deepcopy(self.needs_review),
            "advisories": copy.deepcopy(self.advisories),
            "summary": copy.deepcopy(self.summary),
            "plan": copy.deepcopy(self.plan),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WritePlan":
        d = dict(data or {})
        return cls(
            schema=str(d.get("schema") or PLAN_SCHEMA),
            source_schema=str(d.get("source_schema") or ""),
            ready=bool(d.get("ready")),
            status=str(d.get("status") or "needs_review"),
            plan_sha256=str(d.get("plan_sha256") or ""),
            operations=copy.deepcopy(list(d.get("operations") or [])),
            unsupported=copy.deepcopy(list(d.get("unsupported") or [])),
            needs_review=copy.deepcopy(list(d.get("needs_review") or [])),
            advisories=copy.deepcopy(list(d.get("advisories") or [])),
            summary=copy.deepcopy(dict(d.get("summary") or {})),
            plan=copy.deepcopy(dict(d.get("plan") or {})),
        )

    @classmethod
    def from_projector(cls, plan: Any, *, external_doc_tables: bool = False) -> "WritePlan":
        """Accept a WritePlan, its serialized dict, or a projector plan dict."""
        if isinstance(plan, WritePlan):
            return plan
        if not isinstance(plan, Mapping):
            raise TypeError(f"plan must be a mapping or WritePlan, got {type(plan).__name__}")
        if plan.get("schema") == PLAN_SCHEMA and "operations" in plan:
            return cls.from_dict(plan)
        raw = copy.deepcopy(dict(plan))
        needs_review = list(raw.get("needs_review") or [])
        advisories = list(raw.get("advisories") or [])
        ready = raw.get("status") == "ready" and bool(raw.get("executable", raw.get("ok", False)))
        operations: list[dict[str, Any]] = []
        unsupported: list[dict[str, Any]] = []

        # ---- support tabs ----
        for tab in (raw.get("support") or {}).get("tabs") or []:
            key = tab.get("key")
            scope = f"support.{key}"
            if not tab.get("found", True) or not tab.get("rows"):
                continue
            title = tab.get("title")
            sid = tab.get("sheet_id")
            cols = [copy.deepcopy(c) for c in (tab.get("columns") or []) if c.get("field")]
            expected_merges = normalize_merges(tab.get("expected_data_merges") or [])
            writes = list(tab.get("writes") or [])
            if writes:
                for w in writes:
                    if w.get("op") != "values_batch_update":
                        unsupported.append({
                            "scope": scope, "sheet": title, "op": w.get("op"),
                            "reason": "unsupported_operation", "planned": True,
                        })
                        continue
                    operations.append({
                        "op": "values_batch_update",
                        "scope": scope,
                        "target": "support",
                        "key": key,
                        "sheet": title,
                        "sheet_id": w.get("sheet_id") or sid,
                        "range": w.get("range"),
                        "row_start": int(w.get("row_start", 2)),
                        "row_end": int(w.get("row_end", 0) or 0),
                        "values": copy.deepcopy(w.get("values") or []),
                        "expected_data_merges": normalize_merges(
                            w.get("expected_data_merges") if w.get("expected_data_merges") is not None else expected_merges),
                        "preserve_merges": bool(tab.get("preserve_merges")),
                        "value_columns": cols,
                    })
            else:
                rows = tab.get("rows") or []
                last_row = int(rows[-1]["sheet_row"])
                operations.append({
                    "op": "values_batch_update",
                    "scope": scope,
                    "target": "support",
                    "key": key,
                    "sheet": title,
                    "sheet_id": sid,
                    "range": f"A2:{col_letter(len(cols))}{last_row}",
                    "row_start": 2,
                    "row_end": last_row,
                    "values": [list(r.get("values") or []) for r in rows],
                    "expected_data_merges": expected_merges,
                    "preserve_merges": bool(tab.get("preserve_merges")),
                    "value_columns": cols,
                })
            operations.append({
                "op": "sync_data_merges",
                "scope": scope,
                "target": "support",
                "key": key,
                "sheet": title,
                "sheet_id": sid,
                "expected": expected_merges,
                "data_start_row": None,  # filled from policy at execution time
            })

        # ---- scene ----
        scene = raw.get("scene") or {}
        if scene.get("row_count") is not None:
            swrites = list(scene.get("writes") or [])
            scene_cols = copy.deepcopy(list(scene.get("columns") or []))
            for w in swrites:
                if w.get("op") != "values_batch_update":
                    unsupported.append({
                        "scope": "scene", "sheet": scene.get("sheet_title"), "op": w.get("op"),
                        "reason": "unsupported_operation", "planned": True,
                    })
                    continue
                operations.append({
                    "op": "values_batch_update",
                    "scope": "scene",
                    "target": "scene",
                    "sheet": scene.get("sheet_title"),
                    "sheet_id": w.get("sheet_id") or scene.get("sheet_id"),
                    "range": w.get("range"),
                    "row_start": int(w.get("row_start", 2)),
                    "row_end": int(w.get("row_end", 0) or 0),
                    "values": copy.deepcopy(w.get("values") or []),
                    "columns": scene_cols,
                    "header_row": int(scene.get("header_row", 2) or 2),
                    "role_row": int(scene.get("role_row", 3) or 3),
                    "first_data_row": int(scene.get("first_data_row", 4) or 4),
                })
            if any(c.get("kind") == "activity" for c in scene_cols):
                unsupported.append({
                    "scope": "scene", "sheet": scene.get("sheet_title"), "op": "scene_header_row1_and_merges",
                    "reason": "scene_row1_group_header_and_merges_not_managed",
                    "note": "场景表第1行分组表头与合并未由本执行器改写（只写第2行表头/第3行角色/第4行起场景数据）",
                    "planned": False,
                })

        # ---- doc tables ----
        # This executor only writes support/scene tabs. Formal author_or_update
        # hands document tables to doc_writer.execute_doc_plan and passes
        # external_doc_tables=True so they are not misreported as unsupported.
        # Standalone/legacy callers keep the default and must still fail closed.
        if not external_doc_tables:
            for t in (raw.get("doc") or {}).get("tables") or []:
                key = t.get("key")
                unsupported.append({
                    "scope": f"doc.{key}",
                    "op": "doc_table_write",
                    "reason": "doc_table_write_not_implemented",
                    "planned": bool(t.get("rows")),
                    "row_count": t.get("row_count"),
                    "target_total_rows": t.get("target_total_rows"),
                    "row_ops": copy.deepcopy(t.get("row_ops")),
                    "planned_writes": copy.deepcopy(list(t.get("writes") or [])),
                    "note": "文档四表写入（行增删/单元格文本）本轮未实现；不发送任何 doc 写请求，不计为已写/已核对通过",
                })
        if not external_doc_tables and (raw.get("doc") or {}).get("writes"):
            unsupported.append({
                "scope": "doc", "op": "doc_write", "reason": "unsupported_operation",
                "planned": True, "count": len((raw.get("doc") or {}).get("writes") or []),
            })

        if not ready and not needs_review:
            needs_review = [{"code": "plan_not_ready", "message": "写计划状态不是 ready/executable"}]

        return cls(
            schema=PLAN_SCHEMA,
            source_schema=str(raw.get("schema") or ""),
            ready=ready,
            status="ready" if ready else "needs_review",
            plan_sha256=str(raw.get("plan_sha256") or _sha(raw)),
            operations=operations,
            unsupported=unsupported,
            needs_review=needs_review,
            advisories=advisories,
            summary=copy.deepcopy(dict(raw.get("summary") or {})),
            plan=raw,
        )


@dataclass
class WriteResult:
    """Serializable result of one ``execute_plan`` call."""

    schema: str = RESULT_SCHEMA
    status: str = "not_started"
    ok: bool = False
    complete: bool = False
    no_op: bool = False
    dry_run: bool = False
    run_id: str = ""
    plan_sha256: str = ""
    started_at: str = ""
    finished_at: str = ""
    tokens: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None
    schema_gate: dict[str, Any] = field(default_factory=dict)
    unsupported: list[dict[str, Any]] = field(default_factory=list)
    pending: list[dict[str, Any]] = field(default_factory=list)
    advisories: list[dict[str, Any]] = field(default_factory=list)
    risk_list: list[dict[str, Any]] = field(default_factory=list)
    ops: list[dict[str, Any]] = field(default_factory=list)
    write_calls: int = 0
    write_log: list[dict[str, Any]] = field(default_factory=list)
    readback: dict[str, Any] = field(default_factory=dict)
    full_plan_readback: dict[str, Any] = field(default_factory=dict)
    compensation: dict[str, Any] = field(default_factory=dict)
    backup: dict[str, Any] = field(default_factory=dict)
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.__dict__)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WriteResult":
        known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
        return cls(**{k: copy.deepcopy(v) for k, v in dict(data or {}).items() if k in known})

    def save(self, path: str | Path) -> str:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return str(p)


# ---------------------------------------------------------------------------
# Readback content hash / state helpers
# ---------------------------------------------------------------------------


def _normalized_readback(snap: Mapping[str, Any] | None) -> dict[str, Any]:
    snap = snap or {}
    doc = snap.get("doc") or {}
    tables = []
    for t in doc.get("tables") or []:
        cols = int(t.get("cols") or 0)
        rows = t.get("rows") or []
        width = max([cols] + [len(r or []) for r in rows])
        tables.append({
            "block_id": t.get("block_id"),
            "index": t.get("index"),
            "header": [_clean(x) for x in (t.get("header") or [])],
            "cols": cols,
            "rows": _pad_matrix(rows, width),
        })
    tabs = []
    for t in (snap.get("support") or {}).get("tabs") or []:
        vals = t.get("values") or []
        grid_cols = int(t.get("grid_cols") or 0)
        width = max([grid_cols] + [len(r or []) for r in vals])
        grid_rows = int(t.get("grid_rows") or 0)
        height = max(grid_rows, len(vals))
        tabs.append({
            "title": t.get("title"),
            "sheet_id": t.get("sheet_id"),
            "index": t.get("index"),
            "grid_rows": t.get("grid_rows"),
            "grid_cols": t.get("grid_cols"),
            "header": [_clean(x) for x in (t.get("header") or [])],
            "values": _pad_matrix(vals, width, height),
            "merges": normalize_merges(t.get("merges") or []),
        })
    scene = snap.get("scene")
    scene_norm = None
    if isinstance(scene, Mapping):
        vals = scene.get("values") or []
        grid_cols = int(scene.get("grid_cols") or 0)
        width = max([grid_cols] + [len(r or []) for r in vals])
        grid_rows = int(scene.get("grid_rows") or 0)
        height = max(grid_rows, len(vals))
        scene_norm = {
            "sheet_id": scene.get("sheet_id"),
            "sheet_title": scene.get("sheet_title"),
            "grid_rows": scene.get("grid_rows"),
            "grid_cols": scene.get("grid_cols"),
            "header": [_clean(x) for x in (scene.get("header") or [])],
            "role_row": [_clean(x) for x in (scene.get("role_row") or [])],
            "values": _pad_matrix(vals, width, height),
            "merges": normalize_merges(scene.get("merges") or []),
        }
    return {
        "doc": {
            "token": doc.get("token"),
            "revision": doc.get("revision"),
            "title": doc.get("title"),
            "tables": tables,
        },
        "support": {"tabs": tabs},
        "scene": scene_norm,
    }


def readback_content_hash(snap: Mapping[str, Any] | None) -> str:
    """Deterministic content hash of a ``read_online_snapshot`` result."""
    return _sha(_normalized_readback(snap))


def _state_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / "write_state.json"


def load_state(state_dir: str | Path) -> dict[str, Any] | None:
    p = _state_path(state_dir)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(state_dir: str | Path, state: Mapping[str, Any]) -> str:
    p = _state_path(state_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(dict(state), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return str(p)


def _new_state(tokens: Mapping[str, Any], plan_sha256: str, expected_fp: str) -> dict[str, Any]:
    return {
        "schema": STATE_SCHEMA,
        "tokens": {"doc": tokens.get("doc"), "support": tokens.get("support"), "scene": tokens.get("scene")},
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "revision": None,
        "schema_fingerprint": None,
        "schema_expected_fingerprint": expected_fp,
        "content_hash": None,
        "delivered_set": [],
        "delivered_plan_sha256": [],
        "last_write": None,
        "last_check": None,
        "pending_write": None,
        "write_history": [],
        "self_write_events": [],
    }


# ---------------------------------------------------------------------------
# Plan vs online assessment (no writes)
# ---------------------------------------------------------------------------


def _empty_assessment(op: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "op": "values_batch_update" if op.get("op") == "values_batch_update" else op.get("op"),
        "scope": op.get("scope"),
        "target": op.get("target"),
        "sheet": op.get("sheet"),
        "sheet_id": op.get("sheet_id"),
        "action": "noop",
        "write_calls": 0,
    }


def _assess_support(values_op: Mapping[str, Any], merges_op: Mapping[str, Any] | None,
                    snap_tab: Mapping[str, Any] | None, data_start_row: int) -> dict[str, Any]:
    a = _empty_assessment(values_op)
    a["row_start"] = int(values_op.get("row_start", 2))
    a["row_end"] = int(values_op.get("row_end", 0) or 0)
    a["row_count"] = len(values_op.get("values") or [])
    if snap_tab is None:
        a["action"] = "update"
        a["missing_tab"] = True
        a["needs_value_write"] = True
        a["changed_cell_count"] = 0
        a["changed_cells"] = []
        a["tail_rows_to_clear"] = []
        a["tail_clear_range"] = None
        a["actual_data_merges"] = []
        a["expected_data_merges"] = normalize_merges(values_op.get("expected_data_merges") or [])
        a["unmerge_ranges"] = []
        a["merge_ranges"] = []
        return a
    matrix = [[_clean(x) for x in (r or [])] for r in (snap_tab.get("values") or [])]
    merges = normalize_merges(snap_tab.get("merges") or [])
    expanded = _expand_merges(matrix, merges)
    planned = values_op.get("values") or []
    cols = values_op.get("value_columns") or []
    row_start = int(values_op.get("row_start", 2))
    changed: list[dict[str, Any]] = []
    changed_count = 0
    for i, exp_vals in enumerate(planned):
        sheet_row = row_start + i
        ridx = sheet_row - 1
        actual_row = expanded[ridx] if 0 <= ridx < len(expanded) else []
        for c in cols:
            ci = int(c.get("index", 0)) - 1
            if ci < 0:
                continue
            ev = exp_vals[ci] if ci < len(exp_vals) else None
            if ev is None:
                continue
            av = actual_row[ci] if ci < len(actual_row) else ""
            if _clean(ev) != _clean(av):
                changed_count += 1
                if len(changed) < 50:
                    changed.append({
                        "row": sheet_row, "column": ci + 1, "letter": col_letter(ci + 1),
                        "field": c.get("field"), "header": c.get("header"),
                        "expected": _clean(ev), "actual": _clean(av),
                    })
    last_planned = row_start + len(planned) - 1
    tail_rows: list[dict[str, Any]] = []
    tail_max_row = last_planned
    tail_cols = 0
    for ridx in range(last_planned, len(matrix)):
        ne = _nonempty_row(matrix[ridx])
        if ne:
            tail_max_row = ridx + 1
            tail_cols = max(tail_cols, max(c for c, _ in ne))
            if len(tail_rows) < 100:
                tail_rows.append({"row": ridx + 1, "cells": [[col_letter(c), v] for c, v in ne[:12]]})
    tail_clear_range = None
    if tail_rows:
        width = max(tail_cols, len(cols))
        tail_clear_range = f"A{last_planned + 1}:{col_letter(width)}{tail_max_row}"
    actual_data = [m for m in merges if m[0] >= data_start_row - 1]
    if merges_op is not None and "expected" in merges_op:
        raw_expected = merges_op.get("expected")
    elif "expected_data_merges" in values_op:
        raw_expected = values_op.get("expected_data_merges")
    else:
        raw_expected = None
    if raw_expected is None:
        # Only an unspecified expectation falls back to preserving current
        # merges. An explicit empty list from the projector means "no data
        # merges for this model" and must remove stale template data merges,
        # otherwise rewritten values are swallowed by old merged ranges.
        expected = list(actual_data) if values_op.get("preserve_merges") else []
    else:
        expected = normalize_merges(raw_expected)
    merges_ok = actual_data == expected
    needs_write = changed_count > 0 or bool(tail_rows)
    needs_value_write = changed_count > 0 or bool(tail_rows) or (snap_tab is None)
    if needs_write:
        unmerge = sorted(actual_data)
        merge = sorted(expected)
    else:
        unmerge = [m for m in actual_data if m not in expected]
        merge = [m for m in expected if m not in actual_data]
    a.update({
        "action": "update" if needs_value_write or not merges_ok else "noop",
        "needs_value_write": needs_value_write,
        "changed_cell_count": changed_count,
        "changed_cells": changed,
        "tail_rows_to_clear": tail_rows,
        "tail_clear_range": tail_clear_range,
        "tail_max_row": tail_max_row,
        "tail_cols": max(tail_cols, len(cols)),
        "actual_data_merges": actual_data,
        "expected_data_merges": expected,
        "merges_ok": merges_ok,
        "unmerge_ranges": [_merge_a1(m) for m in unmerge],
        "merge_ranges": [_merge_a1(m) for m in merge],
        "data_range": values_op.get("range") or f"A{row_start}:{col_letter(len(cols))}{last_planned}",
        "value_columns_count": len(cols),
        "tab_values_width": _max_nonempty_col(matrix) if matrix else 0,
    })
    return a


def _assess_scene(op: Mapping[str, Any], snap_scene: Mapping[str, Any] | None) -> dict[str, Any]:
    a = _empty_assessment(op)
    # The projector's scene operation is authored before any online read; the
    # target sheet id/title comes from the live snapshot for author/refresh paths.
    if not a.get("sheet_id") and isinstance(snap_scene, Mapping):
        a["sheet_id"] = snap_scene.get("sheet_id") or (snap_scene.get("sheet") or {}).get("sheet_id")
    if not a.get("sheet") and isinstance(snap_scene, Mapping):
        a["sheet"] = snap_scene.get("title") or snap_scene.get("sheet_title") or (snap_scene.get("sheet") or {}).get("title")
    a["range"] = op.get("range")
    a["row_start"] = int(op.get("row_start", 2))
    a["row_end"] = int(op.get("row_end", 0) or 0)
    cols = op.get("columns") or []
    width = len(cols)
    values = op.get("values") or []
    a["value_columns_count"] = width
    if snap_scene is None:
        a.update({"action": "update" if values else "noop", "needs_write": bool(values),
                  "header_mismatches": [], "role_mismatches": [], "changed_cell_count": 0,
                  "changed_cells": [], "extra_rows": [], "missing_tab": True})
        return a
    matrix = [[_clean(x) for x in (r or [])] for r in (snap_scene.get("values") or [])]
    changed: list[dict[str, Any]] = []
    changed_count = 0
    header_mismatches: list[dict[str, Any]] = []
    role_mismatches: list[dict[str, Any]] = []
    # row 2 header
    if len(values) >= 1:
        exp_header = [_clean(v) for v in (values[0] or [])]
        act_row = matrix[1] if len(matrix) > 1 else []
        for i in range(max(width, len(act_row))):
            ev = exp_header[i] if i < len(exp_header) else ""
            av = norm_text(act_row[i]) if i < len(act_row) else ""
            if norm_text(ev) != av:
                header_mismatches.append({"row": 2, "column": i + 1, "letter": col_letter(i + 1),
                                          "expected": ev, "actual": av})
                changed_count += 1
                if len(changed) < 100:
                    changed.append({"row": 2, "column": i + 1, "letter": col_letter(i + 1),
                                    "kind": "header", "expected": ev, "actual": av})
    # row 3 roles
    if len(values) >= 2:
        exp_role = [_clean(v) for v in (values[1] or [])]
        act_role = matrix[2] if len(matrix) > 2 else []
        for i, c in enumerate(cols):
            ev = exp_role[i] if i < len(exp_role) else ""
            av = act_role[i] if i < len(act_role) else ""
            if norm_text(ev) != norm_text(av):
                role_mismatches.append({"row": 3, "column": i + 1, "letter": col_letter(i + 1),
                                        "expected": ev, "actual": _clean(av)})
                changed_count += 1
                if len(changed) < 100:
                    changed.append({"row": 3, "column": i + 1, "letter": col_letter(i + 1),
                                    "kind": "role", "expected": ev, "actual": _clean(av)})
    # data rows (sheet row 4..)
    data_values = values[2:]
    for i, exp_vals in enumerate(data_values):
        sheet_row = 4 + i
        ridx = sheet_row - 1
        actual_row = matrix[ridx] if ridx < len(matrix) else []
        for ci, c in enumerate(cols):
            ev = exp_vals[ci] if ci < len(exp_vals) else None
            if ev is None:
                continue
            av = actual_row[ci] if ci < len(actual_row) else ""
            if c.get("kind") == "activity":
                ok = _mark_eq(ev, av)
            else:
                ok = _clean(ev) == _clean(av)
            if not ok:
                changed_count += 1
                if len(changed) < 100:
                    changed.append({
                        "row": sheet_row, "column": ci + 1, "letter": col_letter(ci + 1),
                        "kind": "checkmark" if c.get("kind") == "activity" else "cell",
                        "header": c.get("header") or c.get("field"),
                        "field": c.get("field") or c.get("activity_code"),
                        "expected": _clean(ev), "actual": _clean(av),
                    })
    # rows beyond planned data: never auto-cleared here (user content risk)
    last_planned = 3 + len(data_values)
    extra_rows: list[dict[str, Any]] = []
    for ridx in range(last_planned, len(matrix)):
        ne = _nonempty_row(matrix[ridx])
        if ne:
            extra_rows.append({"row": ridx + 1, "cells": [[col_letter(c), v] for c, v in ne[:12]]})
    a.update({
        "action": "update" if changed_count > 0 else "noop",
        "needs_write": changed_count > 0,
        "header_mismatches": header_mismatches,
        "role_mismatches": role_mismatches,
        "changed_cell_count": changed_count,
        "changed_cells": changed,
        "extra_rows": extra_rows,
    })
    return a


def _assess_plan(wplan: WritePlan, snap_before: Mapping[str, Any], policy: SchemaPolicy) -> list[dict[str, Any]]:
    """Compare the normalized plan against the online readback (no writes)."""
    snap_tabs = {t.get("title"): t for t in ((snap_before.get("support") or {}).get("tabs") or [])}
    support_vals: dict[str, dict[str, Any]] = {}
    support_merges: dict[str, dict[str, Any]] = {}
    scene_op: dict[str, Any] | None = None
    for op in wplan.operations:
        if op["op"] == "values_batch_update" and op["target"] == "support":
            support_vals[op["scope"]] = op
        elif op["op"] == "sync_data_merges" and op["target"] == "support":
            support_merges[op["scope"]] = op
        elif op["op"] == "values_batch_update" and op["target"] == "scene":
            scene_op = op
    out: list[dict[str, Any]] = []
    for scope, vop in support_vals.items():
        title = vop.get("sheet")
        a = _assess_support(vop, support_merges.get(scope), snap_tabs.get(title), policy.data_start_row)
        out.append(a)
    if scene_op is not None:
        out.append(_assess_scene(scene_op, snap_before.get("scene")))
    return out


def _check_plan_values(wplan: WritePlan, cap_before: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Check planned support values against the template DV (list) config read before write.

    A value outside a covering list DV is rejected before any write (zero writes).
    Rows outside DV coverage are allowed (projector emits an advisory for them).
    """
    tabs = {t.get("title"): t for t in ((cap_before.get("support") or {}).get("tabs") or [])}
    illegal: list[dict[str, Any]] = []
    for op in wplan.operations:
        if op.get("op") != "values_batch_update" or op.get("target") != "support":
            continue
        tab = tabs.get(op.get("sheet"))
        if not tab:
            continue
        if (tab.get("dv_status") or {}).get("status") != "ok":
            continue
        dvs = tab.get("dv") or []
        cols = {int(c["index"]) - 1: c for c in (op.get("value_columns") or []) if c.get("index")}
        for i, vals in enumerate(op.get("values") or []):
            sheet_row = int(op.get("row_start", 2)) + i
            for ci, c in cols.items():
                if ci >= len(vals):
                    continue
                v = vals[ci]
                if v is None:
                    continue
                dv = dv_lookup(dvs, ci + 1, sheet_row)
                if dv is None:
                    continue
                options = [str(o) for o in (dv.get("options") or [])]
                if _clean(v) not in options:
                    if len(illegal) < 100:
                        illegal.append({
                            "scope": op.get("scope"), "sheet": op.get("sheet"), "row": sheet_row,
                            "column": ci + 1, "letter": col_letter(ci + 1),
                            "header": c.get("header"), "field": c.get("field"),
                            "value": _clean(v), "allowed": options, "range": dv.get("range"),
                        })
                    else:
                        illegal.append({"scope": op.get("scope"), "row": sheet_row, "column": ci + 1})
    return illegal


def _risk_list(wplan: WritePlan, assessments: list[dict[str, Any]], snap_before: Mapping[str, Any],
               schema_expected: Mapping[str, Any]) -> list[dict[str, Any]]:
    risks: list[dict[str, Any]] = []
    for a in assessments:
        if a["action"] != "update":
            continue
        if a["target"] == "support":
            if a.get("changed_cell_count"):
                risks.append({"code": "support_value_overwrite", "scope": a["scope"], "sheet": a["sheet"],
                              "changed_cells": a["changed_cell_count"],
                              "message": f"支撑表「{a['sheet']}」将覆盖 {a['changed_cell_count']} 个数据单元格（写前已备份）"})
            if a.get("tail_rows_to_clear"):
                risks.append({"code": "stale_tail_cleared", "scope": a["scope"], "sheet": a["sheet"],
                              "rows": [r["row"] for r in a["tail_rows_to_clear"]],
                              "range": a.get("tail_clear_range"),
                              "message": f"支撑表「{a['sheet']}」计划数据行之后仍有旧内容（{len(a['tail_rows_to_clear'])} 行），写入时将清空并先备份"})
            if a.get("unmerge_ranges") or a.get("merge_ranges"):
                risks.append({"code": "data_area_merge_ops", "scope": a["scope"], "sheet": a["sheet"],
                              "unmerge": a.get("unmerge_ranges"), "merge": a.get("merge_ranges"),
                              "message": f"支撑表「{a['sheet']}」数据区合并将调整：解合并 {len(a.get('unmerge_ranges') or [])} 处、合并 {len(a.get('merge_ranges') or [])} 处（仅数据区，不动固定区合并）"})
        elif a["target"] == "scene":
            if a.get("header_mismatches"):
                risks.append({"code": "scene_header_rewrite", "scope": "scene", "sheet": a["sheet"],
                              "columns": [m["column"] for m in a["header_mismatches"]],
                              "message": "场景表（灵活表）第2行活动/元信息表头将与写计划对齐"})
            if a.get("role_mismatches"):
                risks.append({"code": "scene_role_rewrite", "scope": "scene", "sheet": a["sheet"],
                              "columns": [m["column"] for m in a["role_mismatches"]]})
            if a.get("changed_cell_count"):
                risks.append({"code": "scene_value_overwrite", "scope": "scene", "sheet": a["sheet"],
                              "changed_cells": a["changed_cell_count"],
                              "message": f"场景表将覆盖 {a['changed_cell_count']} 个单元格（含勾选/元信息/角色，写前已备份）"})
            if a.get("extra_rows"):
                risks.append({"code": "scene_extra_rows_not_cleared", "scope": "scene",
                              "rows": [r["row"] for r in a["extra_rows"]],
                              "message": "场景表写计划之外存在非空行：本执行器不删除用户内容，将如实标记 NeedsReview/回读差异"})
    for u in wplan.unsupported:
        risks.append({"code": "unsupported_operation", "scope": u.get("scope"), "op": u.get("op"),
                      "reason": u.get("reason"),
                      "message": f"未实现的操作类型（不会写入，不计为已写）：{u.get('scope')} / {u.get('op')} / {u.get('reason')}"})
    for adv in wplan.advisories:
        risks.append({"code": "plan_advisory", "scope": adv.get("scope"), "type": adv.get("type"),
                      "message": adv.get("message")})
    for u in ((schema_expected or {}).get("support") or {}).get("tabs") or []:
        widths = u.get("column_widths") or {}
        if widths.get("status") != "ok":
            risks.append({"code": "column_widths_unreadable", "scope": f"support.{u.get('title')}",
                          "reason": widths.get("reason"),
                          "message": f"支撑表「{u.get('title')}」列宽不可读（{widths.get('reason')}），受保护配置覆盖不含列宽"})
    return risks


# ---------------------------------------------------------------------------
# Backup / restore
# ---------------------------------------------------------------------------


def _backup_targets(adapter: Any, assessments: list[dict[str, Any]], snap_before: Mapping[str, Any],
                    support_token: str, scene_token: str | None) -> dict[str, Any]:
    """Read raw pre-write values for every slot we are about to modify."""
    snap_tabs = {t.get("title"): t for t in ((snap_before.get("support") or {}).get("tabs") or [])}
    out: dict[str, Any] = {}
    for a in assessments:
        if a["action"] != "update":
            continue
        scope = a["scope"]
        if a["target"] == "support" and a.get("sheet_id"):
            tab = snap_tabs.get(a["sheet"]) or {}
            matrix = [[_clean(x) for x in (r or [])] for r in (tab.get("values") or [])]
            old_last = 1
            for ridx in range(len(matrix) - 1, 0, -1):
                if _nonempty_row(matrix[ridx]):
                    old_last = ridx + 1
                    break
            end_row = max(old_last, int(a["row_end"]), int(a.get("tail_max_row") or 0), 2)
            width = max(int(a.get("value_columns_count") or 0), int(a.get("tail_cols") or 0),
                        _max_nonempty_col(matrix[1:end_row]))
            raw = adapter.get_values(support_token, a["sheet_id"], f"A2:{col_letter(width)}{end_row}")
            out[scope] = {
                "kind": "support",
                "scope": scope,
                "token": support_token,
                "sheet_id": a["sheet_id"],
                "title": a["sheet"],
                "width": width,
                "end_row": end_row,
                "values": _pad_matrix(raw, width, max(0, end_row - 1)),
                "data_merges": [list(m) for m in a.get("actual_data_merges") or []],
            }
        elif a["target"] == "scene" and scene_token and a.get("sheet_id"):
            end_row = int(a["row_end"])
            width = int(a.get("value_columns_count") or 0)
            raw = adapter.get_values(scene_token, a["sheet_id"], f"A2:{col_letter(width)}{end_row}")
            out[scope] = {
                "kind": "scene",
                "scope": scope,
                "token": scene_token,
                "sheet_id": a["sheet_id"],
                "title": a["sheet"],
                "width": width,
                "end_row": end_row,
                "values": _pad_matrix(raw, width, max(0, end_row - 1)),
                "data_merges": [],
            }
    return out


def _raw_equal(current_rows: Any, backup_rows: list[list[str]], width: int, rows: int) -> bool:
    cur = _pad_matrix(current_rows, width, rows)
    bak = _pad_matrix(backup_rows, width, rows)
    return cur == bak


def _restore_target(adapter: Any, b: Mapping[str, Any], log: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Restore one backed-up target (values + data-area merges where applicable)."""
    scope = b["scope"]
    token = b["token"]
    sid = b["sheet_id"]
    width = int(b["width"])
    end_row = int(b["end_row"])
    rows_count = max(0, end_row - 1)
    a1 = f"{sid}!A2:{col_letter(width)}{end_row}"
    try:
        if b["kind"] == "support":
            sheets = adapter.get_sheets(token) or []
            info = next((s for s in sheets if s.get("sheet_id") == sid), None)
            if info is None:
                return {"scope": scope, "status": "restore_failed", "reason": "sheet_missing"}
            cur_merges = normalize_merges(info.get("merges") or [])
            cur_data = [m for m in cur_merges if m[0] >= 1]
            cur_vals = adapter.get_values(token, sid, f"A2:{col_letter(width)}{end_row}")
            same_vals = _raw_equal(cur_vals, b["values"], width, rows_count)
            same_merges = cur_data == [list(m) for m in b["data_merges"]]
            if same_vals and same_merges:
                return {"scope": scope, "status": "already_restored"}
            for m in cur_data:
                rng = f"{sid}!{_merge_a1(m)}"
                adapter.unmerge_cells(token, rng)
                log({"phase": "compensate", "op": "unmerge_cells", "sheet": b["title"], "range": rng})
            if not same_vals:
                adapter.batch_update_values(token, [(a1, b["values"])])
                log({"phase": "compensate", "op": "batch_update_values", "sheet": b["title"],
                     "range": a1, "rows": rows_count})
            for m in b["data_merges"]:
                rng = f"{sid}!{_merge_a1(m)}"
                adapter.merge_cells(token, rng)
                log({"phase": "compensate", "op": "merge_cells", "sheet": b["title"], "range": rng})
            return {"scope": scope, "status": "restored", "values_restored": not same_vals,
                    "merges_restored": not same_merges}
        # scene
        cur_vals = adapter.get_values(token, sid, f"A2:{col_letter(width)}{end_row}")
        if _raw_equal(cur_vals, b["values"], width, rows_count):
            return {"scope": scope, "status": "already_restored"}
        adapter.batch_update_values(token, [(a1, b["values"])])
        log({"phase": "compensate", "op": "batch_update_values", "sheet": b["title"], "range": a1,
             "rows": rows_count})
        return {"scope": scope, "status": "restored", "values_restored": True, "merges_restored": False}
    except Exception as exc:  # noqa: BLE001 - compensation failures are reported, never hidden
        return {"scope": scope, "status": "restore_failed", "error": {
            "type": type(exc).__name__, "message": str(exc)[:400]}}


def _compensate(adapter: Any, tokens: Mapping[str, Any], backups: Mapping[str, Any],
                applied_scopes: list[str], failed_scope: str | None, write_log: list[dict[str, Any]],
                sleep_fn: Callable[[float], Any], op_delay: float) -> dict[str, Any]:
    """Restore scopes touched by this run (reverse order), incl. the failed one."""
    results: list[dict[str, Any]] = []
    targets: list[str] = []
    if failed_scope:
        targets.append(failed_scope)
    for s in reversed(applied_scopes):
        if s not in targets:
            targets.append(s)
    ok = True
    for scope in targets:
        b = backups.get(scope)
        if not b:
            continue
        before_n = len(write_log)
        res = _restore_target(adapter, b, write_log.append)
        res["write_calls"] = len(write_log) - before_n
        results.append(res)
        if res.get("status") == "restore_failed":
            ok = False
        if op_delay:
            sleep_fn(op_delay)
    return {
        "attempted": bool(targets),
        "ok": ok,
        "restored": results,
        "scopes": targets,
        "write_calls": sum(int(r.get("write_calls") or 0) for r in results),
    }


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------


def execute_plan(
    adapter: Any,
    doc_token: str,
    support_token: str,
    scene_token: str | None,
    plan: Any,
    schema_expected: Mapping[str, Any],
    *,
    dry_run: bool = False,
    allow_content_write: bool = True,
    state_dir: str | Path | None = None,
    policy: SchemaPolicy | None = None,
    run_id: str | None = None,
    op_delay: float = 0.0,
    sleep_fn: Callable[[float], Any] = time.sleep,
    pre_snapshot: Mapping[str, Any] | None = None,
    schema_expected_override: Mapping[str, Any] | None = None,
    external_doc_tables: bool = False,
    first_run_owned_pre: bool = False,
) -> WriteResult:
    """Execute a projector write plan on the online copy (see module docstring).

    ``dry_run=True`` or ``allow_content_write=False`` never sends a write
    request and never updates state.  Returns a :class:`WriteResult`.
    """
    started = _now_iso()
    run_id = run_id or f"wr-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    expected_capture = schema_expected_override or schema_expected
    pol = policy or _policy_from(expected_capture)
    tokens = {"doc": doc_token, "support": support_token, "scene": scene_token}
    result = WriteResult(run_id=run_id, started_at=started, tokens=tokens, dry_run=bool(dry_run))
    state_dir_path = Path(state_dir) if state_dir else None

    def log(rec: dict[str, Any]) -> None:
        rec = dict(rec)
        rec.setdefault("at", _now_iso())
        result.write_log.append(rec)

    # ---- normalize plan ----
    try:
        wplan = WritePlan.from_projector(plan, external_doc_tables=external_doc_tables)
    except Exception as exc:  # noqa: BLE001
        result.status = "needs_review"
        result.error = {"code": "PLAN_INVALID", "message": str(exc)[:400]}
        result.finished_at = _now_iso()
        return result
    result.plan_sha256 = wplan.plan_sha256
    result.unsupported = copy.deepcopy(wplan.unsupported)
    result.advisories = copy.deepcopy(wplan.advisories)
    for u in wplan.unsupported:
        result.pending.append({
            "scope": u.get("scope"), "code": "unsupported_operation", "reason": u.get("reason"),
            "op": u.get("op"), "message": u.get("note") or "计划中的操作类型本轮未实现，未写入",
        })
    if not wplan.ready:
        result.status = "needs_review"
        result.error = {"code": "PLAN_NEEDS_REVIEW",
                        "message": "写计划状态不是 ready/executable；零写入",
                        "needs_review": copy.deepcopy(wplan.needs_review)}
        result.finished_at = _now_iso()
        if state_dir_path:
            ledger = load_state(state_dir_path)
            if ledger is not None:
                ledger["last_check"] = {"run_id": run_id, "at": _now_iso(), "status": "needs_review",
                                        "plan_sha256": wplan.plan_sha256, "write_calls": 0}
                save_state(state_dir_path, ledger)
            result.save(state_dir_path / "write_result.json")
        return result

    # ---- 1) SchemaGuard gate (pre-write capture + compare) ----
    try:
        cap_before = capture_schema(adapter, doc_token, support_token, policy=pol)
    except Exception as exc:  # noqa: BLE001
        result.status = "failed"
        result.error = {"code": "SCHEMA_CAPTURE_FAILED", "type": type(exc).__name__,
                        "message": str(exc)[:400], "stage": getattr(exc, "stage", None),
                        "reason": getattr(exc, "reason", None)}
        result.finished_at = _now_iso()
        if state_dir_path:
            result.save(state_dir_path / "write_result.json")
        return result
    cmp_pre = compare_schema(expected_capture, cap_before, policy=pol)
    pre_summary = {
        "decision": cmp_pre.get("decision"),
        "violations": copy.deepcopy(cmp_pre.get("violations") or []),
        "pending": copy.deepcopy(cmp_pre.get("pending") or []),
        "verified": copy.deepcopy(cmp_pre.get("verified") or []),
        "notes": copy.deepcopy(cmp_pre.get("notes") or []),
        "unreadable": copy.deepcopy(cmp_pre.get("unreadable") or []),
        "coverage": copy.deepcopy(cmp_pre.get("coverage") or {}),
        "expected_fingerprint": cmp_pre.get("expected_fingerprint"),
        "actual_fingerprint": cmp_pre.get("actual_fingerprint"),
    }
    _unreadable = cmp_pre.get("unreadable") or []
    _only_width_api_limit = all(
        isinstance(u, Mapping) and u.get("kind") == "column_widths"
        and u.get("reason") == "api_not_available" for u in _unreadable)
    if (first_run_owned_pre and cmp_pre.get("decision") == "reject"
            and (cmp_pre.get("violations") or []) and _only_width_api_limit):
        owned_types = {"support_grid_rows_shrunk", "support_merges_config",
                       "support_dv_changed", "support_frozen_changed"}
        pre_viols = cmp_pre.get("violations") or []
        if all(isinstance(v, Mapping) and v.get("type") in owned_types for v in pre_viols):
            pre_summary["owned_pre_original_decision"] = "reject"
            pre_summary["owned_pre_waived_for_first_run_projection"] = copy.deepcopy(pre_viols)
            cmp_pre = dict(cmp_pre)
            cmp_pre["decision"] = "allow"
            pre_summary["decision"] = "allow"
    result.schema_gate = {"pre": pre_summary, "post": None}
    result.before["schema_fingerprint"] = protected_fingerprint(cap_before)
    result.before["schema_decision"] = cmp_pre.get("decision")

    def _write_gate_records(status: str, error_code: str | None, message: str | None) -> None:
        # Gate rejection evidence is written as write_result.json only; the state
        # ledger (delivered_set/revision/content_hash/last_write) is NOT updated.
        if state_dir_path:
            result.save(state_dir_path / "write_result.json")

    if cmp_pre.get("decision") == "reject":
        result.status = "schema_violation"
        result.ok = False
        result.error = {
            "code": "SCHEMA_VIOLATION",
            "message": "写前 SchemaGuard 发现受保护配置违规：拒绝写入（零写入，不修复用户配置，不更新状态）",
            "writes_attempted": 0,
            "violations": copy.deepcopy(cmp_pre.get("violations") or []),
            "actual_fingerprint": protected_fingerprint(cap_before),
        }
        result.finished_at = _now_iso()
        _write_gate_records("schema_violation", "SCHEMA_VIOLATION", None)
        return result

    if cmp_pre.get("decision") == "needs_review":
        # Only data-area merge pending items on tabs this plan explicitly rewrites
        # are remediable (they are content slots rewritten below); anything else blocks.
        rewritten_tabs = {op.get("sheet") for op in wplan.operations
                          if op.get("op") == "values_batch_update" and op.get("target") == "support"}
        pending_items = list(cmp_pre.get("pending") or [])
        remediable = bool(pending_items) and all(
            p.get("type") in ("support_merges_data_area_changed", "support_merges_data_area_mismatch")
            and p.get("sheet") in rewritten_tabs for p in pending_items)
        if not remediable:
            result.status = "schema_needs_review"
            result.ok = False
            result.error = {
                "code": "SCHEMA_NEEDS_REVIEW",
                "message": "写前 SchemaGuard 结论为 needs_review（存在非数据区合并类待确认项）：拒绝写入（零写入）",
                "writes_attempted": 0,
                "pending": copy.deepcopy(pending_items),
                "actual_fingerprint": protected_fingerprint(cap_before),
            }
            result.finished_at = _now_iso()
            _write_gate_records("schema_needs_review", "SCHEMA_NEEDS_REVIEW", None)
            return result
        result.schema_gate["pre"]["remediable_data_area_pending"] = copy.deepcopy(pending_items)

    # ---- 2) read online snapshot before (values) ----
    try:
        snap_before = copy.deepcopy(dict(pre_snapshot)) if pre_snapshot is not None else read_online_snapshot(
            adapter, doc_token, support_token, scene_token)
    except Exception as exc:  # noqa: BLE001
        result.status = "failed"
        result.error = {"code": "SNAPSHOT_FAILED", "type": type(exc).__name__, "message": str(exc)[:400]}
        result.finished_at = _now_iso()
        if state_dir_path:
            result.save(state_dir_path / "write_result.json")
        return result

    result.before.update({
        "readback_hash": readback_content_hash(snap_before),
        "doc_revision": (snap_before.get("doc") or {}).get("revision"),
        "captured_at": _now_iso(),
    })
    assessments = _assess_plan(wplan, snap_before, pol)
    result.risk_list = _risk_list(wplan, assessments, snap_before, expected_capture)
    result.ops = [copy.deepcopy(a) for a in assessments]

    for a in assessments:
        if a.get("missing_tab"):
            result.pending.append({"scope": a["scope"], "code": "target_tab_missing",
                                   "message": f"目标页签不存在：{a.get('sheet')}"})
        if a.get("extra_rows"):
            result.pending.append({
                "scope": a["scope"], "code": "extra_rows_not_cleared", "rows": [r["row"] for r in a["extra_rows"]],
                "message": "场景表写计划之外仍存在非空行：不删除用户内容；回读将如实报差异",
            })

    needs_change = any(a["action"] == "update" for a in assessments)

    # ---- 2b) plan value legality vs DV (bad value -> zero writes, red) ----
    illegal_cells = _check_plan_values(wplan, cap_before)
    if illegal_cells:
        result.status = "plan_value_illegal"
        result.ok = False
        result.risk_list.append({"code": "plan_value_illegal", "count": len(illegal_cells),
                                 "message": f"写计划含 {len(illegal_cells)} 个不符合模板 DV 的值：拒绝写入（零写入）"})
        result.error = {
            "code": "PLAN_VALUE_ILLEGAL",
            "message": "写计划含不符合模板 DV 的值：拒绝写入（零写入，不改模板/不绕过 DV）",
            "count": len(illegal_cells), "cells": illegal_cells[:50],
        }
        result.pending.append({"scope": "plan", "code": "plan_value_illegal",
                               "message": f"{len(illegal_cells)} planned value(s) violate template DV"})
        log({"phase": "plan_value_illegal", "count": len(illegal_cells), "write_calls": 0,
             "sample": illegal_cells[:5]})
        result.finished_at = _now_iso()
        if state_dir_path:
            result.save(state_dir_path / "write_result.json")
        return result

    # ---- 3) dry-run / write-disabled: never send a write request ----
    if dry_run or not allow_content_write:
        result.status = "dry_run" if dry_run else "write_disabled"
        result.ok = True
        result.dry_run = True
        result.before["schema_decision"] = cmp_pre.get("decision")
        result.finished_at = _now_iso()
        log({"phase": "dry_run", "would_change": [a["scope"] for a in assessments if a["action"] == "update"],
             "no_op_scopes": [a["scope"] for a in assessments if a["action"] == "noop"], "write_calls": 0})
        if state_dir_path:
            ledger = load_state(state_dir_path)
            if ledger is not None:
                ledger["last_check"] = {"run_id": run_id, "at": _now_iso(), "status": result.status,
                                        "plan_sha256": wplan.plan_sha256, "write_calls": 0,
                                        "would_change": [a["scope"] for a in assessments if a["action"] == "update"]}
                save_state(state_dir_path, ledger)
            result.save(state_dir_path / "write_result.json")
        return result

    # ---- 4) nothing to change: no-op (zero writes) ----
    if not needs_change:
        rb = ReadbackVerifier(wplan.plan).verify(snap_before)
        rb_exec = _verify_executed_scopes(wplan.plan, snap_before)
        # re-verify protected schema on the current capture, data-area merges against the plan projection
        cmp_noop = compare_schema(expected_capture, cap_before, policy=pol,
                                  projection=projection_expectation(wplan.plan))
        result.schema_gate["post"] = {
            "mode": "noop_verify_with_projection",
            "decision": cmp_noop.get("decision"),
            "violations": copy.deepcopy(cmp_noop.get("violations") or []),
            "pending": copy.deepcopy(cmp_noop.get("pending") or []),
            "verified": copy.deepcopy(cmp_noop.get("verified") or []),
            "notes": copy.deepcopy(cmp_noop.get("notes") or []),
            "unreadable": copy.deepcopy(cmp_noop.get("unreadable") or []),
            "coverage": copy.deepcopy(cmp_noop.get("coverage") or {}),
            "expected_fingerprint": cmp_noop.get("expected_fingerprint"),
            "actual_fingerprint": cmp_noop.get("actual_fingerprint"),
            "actual_protected_fingerprint": protected_fingerprint(cap_before),
        }
        result.after = dict(result.before)
        result.after["schema_fingerprint"] = protected_fingerprint(cap_before)
        result.after["schema_decision"] = cmp_noop.get("decision")
        result.after["schema_before_equals_after"] = True
        # also verify against the plan restricted to executed scopes for the result
        result.readback = rb_exec
        result.full_plan_readback = {k: rb.get(k) for k in ("schema", "ok", "diff_count", "checked_cells", "checked_rows", "summary")}
        result.full_plan_readback["diffs"] = (rb.get("diffs") or [])[:50]
        result.no_op = True
        result.after["captured_at"] = _now_iso()
        result.write_calls = 0
        post_ok_noop = cmp_noop.get("decision") == "pass"
        if rb_exec.get("ok") and post_ok_noop:
            result.ok = True
            result.complete = not result.pending
            result.status = "no_op"
        else:
            result.ok = False
            result.complete = False
            result.status = "no_op_unverified"
            result.error = {"code": "NOOP_READBACK_MISMATCH" if not rb_exec.get("ok") else "NOOP_SCHEMA_UNVERIFIED",
                            "message": "计划与线上内容一致但独立回读/投影 schema 核对未通过",
                            "diff_count": rb_exec.get("diff_count"), "diffs": (rb_exec.get("diffs") or [])[:20],
                            "schema_decision": cmp_noop.get("decision"),
                            "schema_pending": copy.deepcopy(cmp_noop.get("pending") or [])}
        log({"phase": "no_op", "write_calls": 0, "scopes": [a["scope"] for a in assessments]})
        result.finished_at = _now_iso()
        if state_dir_path:
            ledger = load_state(state_dir_path)
            if ledger is not None:
                ledger["last_check"] = {"run_id": run_id, "at": _now_iso(), "status": result.status,
                                        "plan_sha256": wplan.plan_sha256, "write_calls": 0,
                                        "no_op": bool(result.no_op), "after_hash": result.after.get("readback_hash"),
                                        "revision": result.after.get("doc_revision")}
                save_state(state_dir_path, ledger)
            result.save(state_dir_path / "write_result.json")
        return result

    # ---- 5) backup + pre-write state ----
    try:
        backups = _backup_targets(adapter, assessments, snap_before, support_token, scene_token)
    except Exception as exc:  # noqa: BLE001
        result.status = "failed"
        result.error = {"code": "BACKUP_FAILED", "type": type(exc).__name__, "message": str(exc)[:400],
                        "note": "写前备份读取失败：零写入"}
        result.finished_at = _now_iso()
        if state_dir_path:
            result.save(state_dir_path / "write_result.json")
        return result
    result.backup = {
        "scopes": list(backups.keys()),
        "backup_path": None,
        "note": "写前备份：将被改写的目标数据区原始值+数据区合并（回滚用）；不备份/不触碰表头、列、DV、页签、固定区合并",
    }
    if state_dir_path:
        bdir = state_dir_path / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        bp = bdir / f"{run_id}.json"
        tmp = bp.with_name(bp.name + ".tmp")
        tmp.write_text(json.dumps({"taken_at": _now_iso(), "run_id": run_id, "tokens": tokens,
                                   "backups": backups}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, bp)
        result.backup["backup_path"] = str(bp)
    expected_fp = (expected_capture or {}).get("fingerprint") or protected_fingerprint(expected_capture)
    ledger = load_state(state_dir_path) if state_dir_path else None
    if state_dir_path and ledger is None:
        ledger = _new_state(tokens, wplan.plan_sha256, expected_fp)
    if ledger is not None:
        ledger["pending_write"] = {
            "run_id": run_id, "started_at": started, "plan_sha256": wplan.plan_sha256,
            "before_hash": result.before.get("readback_hash"), "revision": result.before.get("doc_revision"),
            "intended_scopes": [a["scope"] for a in assessments if a["action"] == "update"],
            "backup_path": result.backup.get("backup_path"),
        }
        ledger["updated_at"] = _now_iso()
        if state_dir_path:
            save_state(state_dir_path, ledger)

    # ---- 6) execute writes ----
    write_calls = 0
    applied_scopes: list[str] = []
    failed_scope: str | None = None
    failure: dict[str, Any] | None = None

    def do_call(rec: dict[str, Any], fn: Callable[..., Any], *args: Any) -> Any:
        nonlocal write_calls
        write_calls += 1
        rec["calls"] = int(rec.get("calls") or 0) + 1
        log(dict(rec))
        try:
            return fn(*args)
        except Exception as exc:
            log({**rec, "error": {"type": type(exc).__name__, "message": str(exc)[:400],
                                  "stage": getattr(exc, "stage", None), "reason": getattr(exc, "reason", None)}})
            raise

    for a in assessments:
        scope = a["scope"]
        op_rec = next((o for o in result.ops if o["scope"] == scope), None)
        if a["action"] == "noop":
            continue
        if a.get("missing_tab"):
            failed_scope = scope
            failure = {"code": "TARGET_TAB_MISSING", "message": f"目标页签不存在：{a.get('sheet')}"}
            break
        try:
            if a["target"] == "support":
                sid = a["sheet_id"]
                for rg in a.get("unmerge_ranges") or []:
                    do_call({"phase": "write", "op": "unmerge_cells", "scope": scope, "sheet": a["sheet"], "range": rg},
                            adapter.unmerge_cells, support_token, f"{sid}!{rg}")
                    if op_delay:
                        sleep_fn(op_delay)
                if a.get("needs_value_write"):
                    ranges: list[tuple[str, list[list[Any]]]] = []
                    vop = next(o for o in wplan.operations if o.get("op") == "values_batch_update" and o.get("scope") == scope)
                    ranges.append((f"{sid}!{vop['range']}", vop["values"]))
                    do_call({"phase": "write", "op": "batch_update_values", "scope": scope, "sheet": a["sheet"],
                             "ranges": [r for r, _ in ranges], "rows": len(vop["values"])},
                            adapter.batch_update_values, support_token, ranges)
                    if op_delay:
                        sleep_fn(op_delay * 2)
                    # Feishu may ACK a multi-range call while skipping the main
                    # range when a second trailing-clear range is combined with
                    # it. Clear stale tail rows in a separate call; never let
                    # cleanup silently defeat the primary value write.
                    if a.get("tail_clear_range"):
                        tail_rows = int(a.get("tail_max_row") or 0) - (int(a["row_end"]) + 1) + 1
                        width = int(a.get("tail_cols") or 0)
                        if tail_rows > 0 and width > 0:
                            tail_ranges = [(f"{sid}!{a['tail_clear_range']}", [[""] * width for _ in range(tail_rows)])]
                            do_call({"phase": "write", "op": "batch_update_values", "scope": scope, "sheet": a["sheet"],
                                     "ranges": [r for r, _ in tail_ranges], "rows": tail_rows},
                                    adapter.batch_update_values, support_token, tail_ranges)
                            if op_delay:
                                sleep_fn(op_delay * 2)
                for rg in a.get("merge_ranges") or []:
                    do_call({"phase": "write", "op": "merge_cells", "scope": scope, "sheet": a["sheet"], "range": rg},
                            adapter.merge_cells, support_token, f"{sid}!{rg}")
                    if op_delay:
                        sleep_fn(op_delay)
                # After merge recreation, Feishu may retain an old cached value
                # in the master cell when the old template merged different
                # ranges (observed L6 A5:A6 expected 004, actual stale 2).
                # Re-assert planned master values post-merge; slave cells stay
                # untouched and the final readback remains authoritative.
                master_writes: list[tuple[str, list[list[Any]]]] = []
                planned_rows = ((next(o for o in wplan.operations
                                      if o.get("op") == "values_batch_update" and o.get("scope") == scope)
                                 .get("values") or []))
                # Verify after merge before any repair write. Adapters without
                # live read capability (unit fakes) incur no extra write.
                live_master_matrix = None
                if master_writes is not None and planned_rows and hasattr(adapter, "get_values"):
                    try:
                        vop_r = next(o for o in wplan.operations
                                     if o.get("op") == "values_batch_update" and o.get("scope") == scope)
                        live_master_matrix = adapter.get_values(support_token, sid, vop_r["range"])
                    except Exception:
                        live_master_matrix = None
                for rg in a.get("merge_ranges") or []:
                    import re as _re
                    mm = _re.match(r"^([A-Z]+)(\d+):", str(rg))
                    if not mm or not planned_rows or live_master_matrix is None:
                        continue
                    ci = 0
                    for ch in mm.group(1):
                        ci = ci * 26 + (ord(ch) - ord("A") + 1)
                    ci -= 1
                    ri = int(mm.group(2)) - int(a["row_start"])
                    if 0 <= ri < len(planned_rows) and ci < len(planned_rows[ri]):
                        val = planned_rows[ri][ci]
                        actual = None
                        if ri < len(live_master_matrix) and ci < len(live_master_matrix[ri]):
                            actual = live_master_matrix[ri][ci]
                        if _clean(val) and _clean(actual) != _clean(val):
                            cell = f"{mm.group(1)}{mm.group(2)}"
                            master_writes.append((f"{sid}!{cell}:{cell}", [[val]]))
                if master_writes:
                    do_call({"phase": "write_repair", "op": "batch_update_values", "scope": scope, "sheet": a["sheet"],
                             "ranges": [r for r, _ in master_writes], "rows": len(master_writes)},
                            adapter.batch_update_values, support_token, master_writes)
                    if op_delay:
                        sleep_fn(op_delay)
            else:  # scene
                sid = a["sheet_id"]
                vop = next(o for o in wplan.operations if o.get("op") == "values_batch_update" and o.get("scope") == "scene")
                do_call({"phase": "write", "op": "batch_update_values", "scope": scope, "sheet": a["sheet"],
                         "ranges": [f"{sid}!{vop['range']}"], "rows": len(vop["values"])},
                        adapter.batch_update_values, scene_token, [(f"{sid}!{vop['range']}", vop["values"])])
                if op_delay:
                    sleep_fn(op_delay * 2)
            applied_scopes.append(scope)
            if op_rec is not None:
                op_rec["executed"] = True
                op_rec["write_calls"] = sum(1 for r in result.write_log
                                            if r.get("phase") == "write" and r.get("scope") == scope)
        except Exception as exc:  # noqa: BLE001
            failed_scope = scope
            failure = {"code": "WRITE_FAILED", "type": type(exc).__name__, "message": str(exc)[:400],
                       "scope": scope, "op": (result.write_log[-1].get("op") if result.write_log else None),
                       "stage": getattr(exc, "stage", None), "reason": getattr(exc, "reason", None),
                       "at": _now_iso()}
            break

    if failure is not None:
        result.error = failure
        comp = _compensate(adapter, tokens, backups, applied_scopes, failed_scope, result.write_log,
                           sleep_fn, op_delay)
        result.compensation = comp
        # read back what remains after compensation
        try:
            snap_after = read_online_snapshot(adapter, doc_token, support_token, scene_token)
            result.after.update({
                "readback_hash": readback_content_hash(snap_after),
                "doc_revision": (snap_after.get("doc") or {}).get("revision"),
                "captured_at": _now_iso(),
            })
            remaining = []
            for sc in [a["scope"] for a in assessments if a["action"] == "update"]:
                b = backups.get(sc)
                if not b:
                    continue
                cur_tab = ({t.get("title"): t for t in ((snap_after.get("support") or {}).get("tabs") or [])}
                           .get(b["title"]) if b["kind"] == "support" else None)
                if b["kind"] == "support":
                    mat = [[_clean(x) for x in r] for r in ((cur_tab or {}).get("values") or [])]
                    rows_count = max(0, b["end_row"] - 1)
                    same_vals = _pad_matrix(mat[1:1 + rows_count], b["width"], rows_count) == _pad_matrix(b["values"], b["width"], rows_count)
                    cur_merges = normalize_merges((cur_tab or {}).get("merges") or [])
                    cur_data = [m for m in cur_merges if m[0] >= 1]
                    same_merges = cur_data == [list(m) for m in b["data_merges"]]
                    if not (same_vals and same_merges):
                        remaining.append(sc)
                else:
                    scen = snap_after.get("scene") or {}
                    mat = [[_clean(x) for x in r] for r in (scen.get("values") or [])]
                    rows_count = max(0, b["end_row"] - 1)
                    same_vals = _pad_matrix(mat[1:1 + rows_count], b["width"], rows_count) == _pad_matrix(b["values"], b["width"], rows_count)
                    if not same_vals:
                        remaining.append(sc)
            comp["remaining_mismatch_scopes"] = remaining
            comp["all_restored"] = not remaining
            if comp.get("ok") and not remaining:
                result.status = "failed_compensated"
                result.ok = False
                result.complete = False
            else:
                comp["ok"] = False
                result.status = "failed_compensation_incomplete"
                result.ok = False
        except Exception as exc:  # noqa: BLE001
            result.compensation["post_check_error"] = {"type": type(exc).__name__, "message": str(exc)[:300]}
            result.compensation["ok"] = False
            result.status = "failed_compensation_incomplete"
            result.ok = False
        result.write_calls = write_calls
        result.finished_at = _now_iso()
        log({"phase": "done", "status": result.status, "write_calls": write_calls,
             "compensation_write_calls": comp.get("write_calls", 0)})
        if state_dir_path and ledger is not None:
            ledger = load_state(state_dir_path) or ledger
            ledger["pending_write"] = None
            ledger["last_write"] = {
                "run_id": run_id, "at": _now_iso(), "plan_sha256": wplan.plan_sha256,
                "status": result.status, "ok": False, "write_calls": write_calls,
                "compensation": {"attempted": comp.get("attempted"), "ok": comp.get("ok"),
                                 "all_restored": comp.get("all_restored")},
                "backup_path": result.backup.get("backup_path"),
            }
            ledger["write_history"] = (ledger.get("write_history") or []) + [{
                "run_id": run_id, "at": _now_iso(), "status": result.status, "ok": False,
                "plan_sha256": wplan.plan_sha256, "write_calls": write_calls, "error": failure,
                "compensation_ok": comp.get("ok"), "remaining_scopes": comp.get("remaining_mismatch_scopes"),
            }]
            ledger["updated_at"] = _now_iso()
            save_state(state_dir_path, ledger)
            result.save(state_dir_path / "write_result.json")
        return result

    # ---- 7) post-write: schema re-capture + compare, content readback ----
    result.write_calls = write_calls
    post_error: dict[str, Any] | None = None
    try:
        cap_after = capture_schema(adapter, doc_token, support_token, policy=pol)
        cmp_post = compare_schema(expected_capture, cap_after, policy=pol, projection=projection_expectation(wplan.plan))
        result.schema_gate["post"] = {
            "decision": cmp_post.get("decision"),
            "violations": copy.deepcopy(cmp_post.get("violations") or []),
            "pending": copy.deepcopy(cmp_post.get("pending") or []),
            "verified": copy.deepcopy(cmp_post.get("verified") or []),
            "notes": copy.deepcopy(cmp_post.get("notes") or []),
            "unreadable": copy.deepcopy(cmp_post.get("unreadable") or []),
            "coverage": copy.deepcopy(cmp_post.get("coverage") or {}),
            "expected_fingerprint": cmp_post.get("expected_fingerprint"),
            "actual_fingerprint": cmp_post.get("actual_fingerprint"),
            "actual_protected_fingerprint": protected_fingerprint(cap_after),
        }
        result.after["schema_fingerprint"] = protected_fingerprint(cap_after)
        result.after["schema_decision"] = cmp_post.get("decision")
        result.after["schema_before_equals_after"] = (
            result.before.get("schema_fingerprint") == result.after.get("schema_fingerprint"))
        snap_after = read_online_snapshot(adapter, doc_token, support_token, scene_token)
        result.after.update({
            "readback_hash": readback_content_hash(snap_after),
            "doc_revision": (snap_after.get("doc") or {}).get("revision"),
            "captured_at": _now_iso(),
        })
    except Exception as exc:  # noqa: BLE001
        result.status = "failed_post_verify"
        result.ok = False
        result.error = {"code": "POST_VERIFY_FAILED", "type": type(exc).__name__, "message": str(exc)[:400]}
        result.finished_at = _now_iso()
        if state_dir_path and ledger is not None:
            ledger = load_state(state_dir_path) or ledger
            ledger["pending_write"] = None
            ledger["last_write"] = {"run_id": run_id, "at": _now_iso(), "plan_sha256": wplan.plan_sha256,
                                     "status": result.status, "ok": False, "write_calls": write_calls}
            ledger["write_history"] = (ledger.get("write_history") or []) + [{
                "run_id": run_id, "at": _now_iso(), "status": result.status, "ok": False,
                "plan_sha256": wplan.plan_sha256, "write_calls": write_calls, "error": result.error}]
            ledger["updated_at"] = _now_iso()
            save_state(state_dir_path, ledger)
            result.save(state_dir_path / "write_result.json")
        return result

    rb_exec = _verify_executed_scopes(wplan.plan, snap_after)
    rb_full = ReadbackVerifier(wplan.plan).verify(snap_after)
    result.readback = rb_exec
    result.full_plan_readback = {k: rb_full.get(k) for k in ("schema", "ok", "diff_count", "checked_cells", "checked_rows", "summary")}
    result.full_plan_readback["diffs"] = (rb_full.get("diffs") or [])[:60]
    if not rb_exec.get("ok"):
        for d in (rb_exec.get("diffs") or [])[:10]:
            result.pending.append({"scope": d.get("scope"), "code": "readback_diff", "type": d.get("type"),
                                   "message": d.get("message")})

    post_ok = cmp_post.get("decision") == "pass"
    rb_ok = bool(rb_exec.get("ok"))
    result.ok = bool(post_ok and rb_ok)
    result.complete = bool(result.ok and not result.pending)
    if not post_ok:
        result.status = "schema_violation_after_write" if cmp_post.get("decision") == "reject" else "schema_needs_review_after_write"
        result.error = {"code": "SCHEMA_POST_CHECK_FAILED", "decision": cmp_post.get("decision"),
                        "violations": copy.deepcopy(cmp_post.get("violations") or []),
                        "pending": copy.deepcopy(cmp_post.get("pending") or [])}
    elif not rb_ok:
        result.status = "readback_mismatch"
        result.error = {"code": "READBACK_MISMATCH", "diff_count": rb_exec.get("diff_count"),
                        "diffs": (rb_exec.get("diffs") or [])[:20]}
    else:
        result.status = "applied" if result.complete else "applied_with_pending"
    result.finished_at = _now_iso()
    log({"phase": "done", "status": result.status, "write_calls": write_calls,
         "compensation_write_calls": 0})

    # ---- 8) state update (only from verified readback) ----
    if state_dir_path:
        ledger = load_state(state_dir_path) or ledger or _new_state(tokens, wplan.plan_sha256, expected_fp)
        ledger["tokens"] = dict(tokens)
        ledger["pending_write"] = None
        ledger["updated_at"] = _now_iso()
        last_write = {
            "run_id": run_id, "at": _now_iso(), "plan_sha256": wplan.plan_sha256,
            "status": result.status, "ok": result.ok, "write_calls": write_calls,
            "applied_scopes": applied_scopes,
            "before_hash": result.before.get("readback_hash"), "after_hash": result.after.get("readback_hash"),
            "schema_fingerprint": result.after.get("schema_fingerprint"),
            "backup_path": result.backup.get("backup_path"),
        }
        ledger["last_write"] = last_write
        ledger["write_history"] = (ledger.get("write_history") or []) + [{
            "run_id": run_id, "at": _now_iso(), "status": result.status, "ok": result.ok,
            "plan_sha256": wplan.plan_sha256, "write_calls": write_calls,
            "applied_scopes": applied_scopes,
            "after_hash": result.after.get("readback_hash"),
        }]
        if result.ok and rb_ok and post_ok:
            # second source of truth: derived from readback snapshot only
            ledger["revision"] = result.after.get("doc_revision")
            ledger["schema_fingerprint"] = result.after.get("schema_fingerprint")
            ledger["content_hash"] = result.after.get("readback_hash")
            delivered = []
            for title, h in _scope_hashes(snap_after).items():
                delivered.append({"scope": title, "content_sha256": h, "plan_sha256": wplan.plan_sha256,
                                  "verified_at": _now_iso(), "run_id": run_id})
            existing = [d for d in (ledger.get("delivered_set") or [])
                        if d.get("scope") not in {x["scope"] for x in delivered}]
            ledger["delivered_set"] = existing + delivered
            plans = list(ledger.get("delivered_plan_sha256") or [])
            if wplan.plan_sha256 not in plans:
                plans.append(wplan.plan_sha256)
            ledger["delivered_plan_sha256"] = plans
            ledger["self_write_events"] = (ledger.get("self_write_events") or []) + [{
                "event_id": f"sw-{run_id}", "run_id": run_id, "at": _now_iso(),
                "plan_sha256": wplan.plan_sha256,
                "before_hash": result.before.get("readback_hash"),
                "after_hash": result.after.get("readback_hash"),
                "revision_before": result.before.get("doc_revision"),
                "revision_after": result.after.get("doc_revision"),
                "scopes": applied_scopes,
            }]
        save_state(state_dir_path, ledger)
        result.state = {"path": str(_state_path(state_dir_path)), "updated": bool(result.ok and rb_ok and post_ok),
                        "content_hash": ledger.get("content_hash"), "revision": ledger.get("revision"),
                        "delivered_scopes": [d.get("scope") for d in (ledger.get("delivered_set") or [])]}
        result.save(state_dir_path / "write_result.json")
    return result


# ---------------------------------------------------------------------------
# Readback helpers
# ---------------------------------------------------------------------------


def _verified_plan_for_executed_scopes(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Copy of the plan with doc tables removed (doc writes are not implemented)."""
    p = copy.deepcopy(dict(plan))
    doc = dict(p.get("doc") or {})
    doc["tables"] = []
    p["doc"] = doc
    return p


def _verify_executed_scopes(plan: Mapping[str, Any], snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return ReadbackVerifier(_verified_plan_for_executed_scopes(plan)).verify(snapshot)


def _scope_hashes(snap_after: Mapping[str, Any]) -> dict[str, str]:
    """Per-scope content hashes computed from the after snapshot (readback truth)."""
    view = _normalized_readback(snap_after)
    out: dict[str, str] = {}
    for tab in (view.get("support") or {}).get("tabs") or []:
        title = tab.get("title")
        out[f"support.{title}"] = _sha({"values": tab.get("values"), "merges": tab.get("merges")})
    sc = view.get("scene")
    if sc:
        out["scene"] = _sha({"values": sc.get("values"), "merges": sc.get("merges")})
    return out
