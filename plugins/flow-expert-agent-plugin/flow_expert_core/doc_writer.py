"""DocTableWriter: FlowModel -> online Feishu docx four-table cell writer.

Scope
-----
* Locates the four template-protected docx tables (KCP / roles / L5 / KPI) by
  their **real header names** (never by table order, column index or row count).
* Builds expected per-row / per-cell text from a ``FlowModel`` (reusing the
  projector's field builders so the KCP requirement/PPI text, role duties /
  positions / authorization rules and KPI 14-column values stay bed-compatible)
  and diffs it against an actual document readback.
* Only rewrites **text inside data-row cells**.  The header row, column count,
  table count/order, header merges and table row count are never edited.  A
  target whose row count differs from the plan is reported as ``needs_review``
  (row insert/delete is intentionally not implemented).
* Write path: pre-write SchemaGuard compare (reusing ``schema_guard`` capture /
  compare; doc-scoped) -> live-state diff -> cell-level backup -> per-cell text
  writes -> post-write SchemaGuard compare + full cell readback verification.
  Re-running the same plan is a no-op (content equal cells are skipped).
* On a write or readback failure all touched cells are restored from the
  in-memory backup (``status`` honestly reports ``failed_compensated`` or
  ``failed_compensation_incomplete``); the backup is also returned in the result
  and can be applied later with :func:`restore_from_backup`.
* Non-goals (reported as unimplemented): table row insert/delete, table/merge
  changes, cell/paragraph styling (a rewritten paragraph keeps its paragraph
  block and is filled with one plain ``text_run``; appended lines use default
  paragraph style), column widths, images, body text, sheets/scene projection.

The module is standard-library only and talks to an adapter compatible with
``flow_expert_core.feishu_online.FeishuOnlineAdapter`` (read methods
``get_doc_meta`` / ``list_doc_blocks``; write methods ``patch_block_text`` plus
``append_paragraph_children`` / ``delete_block_children`` or, for the real
adapter, ``client.api_data``).  A ``ReadOnlyAdapter`` works for dry runs and
raises on apply, which is recorded as an honest failure -- never a fake pass.
"""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .feishu_online import TEXT_BLOCK_TYPES, block_text, blocks_by_id
from .projector import (
    KCP_SPECS,
    KPI_SPECS,
    L5_DOC_SPECS,
    ROLES_SPECS,
    _doc_field_rows,
    _lookups,
    _match_field,
)
from .schema_guard import (
    CAPTURE_SCHEMA,
    SchemaPolicy,
    col_letter,
    compare_schema,
    full_fingerprint,
    norm_text,
    normalize_header,
    parse_doc_tables,
    protected_fingerprint,
)

__all__ = [
    "DOC_WRITER_PLAN_SCHEMA",
    "DOC_WRITER_READBACK_SCHEMA",
    "DOC_WRITER_RESULT_SCHEMA",
    "DOC_WRITER_BACKUP_SCHEMA",
    "DOC_WRITER_READBACK_CHECK_SCHEMA",
    "DOC_KINDS",
    "DOC_LABELS",
    "DocTablePlan",
    "WriteResult",
    "DocWriterError",
    "DocWriterUnsupported",
    "capture_doc_schema",
    "doc_schema_from_blocks",
    "doc_only_capture",
    "compare_doc_schema",
    "doc_readback_from_blocks",
    "read_doc_document",
    "build_doc_table_plan",
    "verify_doc_readback",
    "find_doc_table",
    "ensure_doc_table_rows",
    "DocTableWriter",
    "execute_doc_plan",
    "restore_from_backup",
]

DOC_WRITER_PLAN_SCHEMA = "flow-expert.doc-writer.plan/1.0"
DOC_WRITER_READBACK_SCHEMA = "flow-expert.doc-writer.readback/1.0"
DOC_WRITER_RESULT_SCHEMA = "flow-expert.doc-writer.result/1.0"
DOC_WRITER_BACKUP_SCHEMA = "flow-expert.doc-writer.backup/1.0"
DOC_WRITER_READBACK_CHECK_SCHEMA = "flow-expert.doc-writer.readback-check/1.0"

DOC_KINDS = ("kcp", "roles", "l5", "kpi")
DOC_LABELS = {
    "kcp": "关键风险控制点（KCP）",
    "roles": "流程角色职责",
    "l5": "L5活动说明",
    "kpi": "流程绩效指标（KPI）",
}
DOC_SPECS = {"kcp": KCP_SPECS, "roles": ROLES_SPECS, "l5": L5_DOC_SPECS, "kpi": KPI_SPECS}
DOC_SECTIONS = {"kcp": "kcps", "roles": "roles", "l5": "activities", "kpi": "metrics"}

# FlowModel entity dataclass fields that are actually projected into the four
# doc tables; everything else on the entity is deliberately *retained in the
# model only* and recorded in the plan as ``model_fields_not_in_doc_table``.
_REPRESENTED_MODEL_FIELDS: dict[str, list[str]] = {
    "kcp": ["id", "seq", "activity_ref", "activity_name", "control_requirement", "ppi_support_text"],
    "roles": ["id", "code", "name", "duties", "positions", "authorization_rules"],
    "l5": ["id", "code", "name", "role_text", "description", "inputs", "outputs"],
    "kpi": [
        "id", "seq", "name", "definition", "purpose", "target", "responsible_role_ref",
        "responsible_role_text", "metric_type", "formula", "scope", "frequency", "dimension",
        "unit", "maturity", "data_source",
    ],
}

_TEXTISH_BLOCK_TYPES = frozenset(TEXT_BLOCK_TYPES | set(range(3, 12)))
_PARAGRAPH = 2


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _q(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def _issue(code: str, scope: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "scope": scope, "message": message}
    for key, value in extra.items():
        if value is not None:
            item[key] = value
    return item


def _exc_dict(exc: BaseException) -> dict[str, Any]:
    out: dict[str, Any] = {"type": exc.__class__.__name__, "message": str(exc)[:500]}
    for attr in ("stage", "reason", "hint", "http_status", "api_code"):
        val = getattr(exc, attr, None)
        if val is not None:
            out[attr] = val
    return out


def _canon_cols(cols: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for c in cols or []:
        out.append({
            "index": c.get("index"),
            "letter": c.get("letter"),
            "header": c.get("header"),
            "field": c.get("field"),
            "status": c.get("status"),
        })
    return out


# ---------------------------------------------------------------------------
# Doc-scoped SchemaGuard capture (reuses schema_guard.parse_doc_tables /
# compare_schema / protected_fingerprint; no support-sheet reads needed)
# ---------------------------------------------------------------------------


def _root_block(blocks: list[Mapping[str, Any]], doc_token: str) -> Mapping[str, Any]:
    B = blocks_by_id(blocks)
    root = B.get(doc_token)
    if root is None:
        root = next((b for b in blocks if isinstance(b, Mapping) and b.get("block_type") == 1), None)
    if root is None:
        raise ValueError("document root block not found in blocks list")
    return root


def doc_schema_from_blocks(
    meta: Mapping[str, Any] | None, blocks: list[Mapping[str, Any]], doc_token: str
) -> dict[str, Any]:
    """Build a SchemaGuard-v2-compatible *doc-only* capture from live blocks.

    Shape mirrors ``schema_guard.capture_schema`` for the ``doc`` section with
    an empty ``support.tabs`` list; ``compare_schema`` therefore checks exactly
    the protected doc-table config (table count/order, column count, header
    row, header merges) and nothing else.
    """
    parsed = parse_doc_tables(blocks, doc_token)
    tables = []
    for t in parsed:
        tables.append({
            "index": t["index"],
            "block_id": t["block_id"],
            "cols": t["col_size"],
            "row_count": t["row_size"],
            "header": t["header"],
            "header_merges": t["header_merges"],
        })
    B = blocks_by_id(blocks)
    root = _root_block(blocks, doc_token)
    child_ids = list(root.get("children") or [])
    root_types = [(B.get(c) or {}).get("block_type") for c in child_ids]
    headings = [
        norm_text(block_text(B.get(c))) for c in child_ids
        if (B.get(c) or {}).get("block_type") in range(3, 12)
    ]
    image_tokens = sorted(
        str((b.get("image") or {}).get("token") or "") for b in blocks
        if isinstance(b, Mapping) and b.get("block_type") == 27
    )
    text_concat = "\n".join(block_text(b) for b in blocks if isinstance(b, Mapping))
    doc = {
        "token": doc_token,
        "revision": (meta or {}).get("revision_id"),
        "title": (meta or {}).get("title") or "",
        "tables": tables,
        "structure": {
            "block_count": len(blocks),
            "root_block_types": root_types,
            "headings": headings,
            "image_block_count": len(image_tokens),
            "board_block_count": sum(1 for b in blocks if isinstance(b, Mapping) and b.get("block_type") == 43),
        },
        "content_fingerprint": {
            "text_sha256": _sha256_text(text_concat),
            "image_tokens_sha256": _sha256(image_tokens),
            "image_count": len(image_tokens),
            "note": "informational only; doc body text/image content is not part of protected schema compare",
        },
    }
    capture: dict[str, Any] = {
        "schema": CAPTURE_SCHEMA,
        "captured_at": _now_iso(),
        "doc_token": doc_token,
        "support_token": "",
        "doc": doc,
        "support": {"tabs": [], "tab_titles": []},
        "policy": SchemaPolicy().to_dict(),
    }
    capture["fingerprint"] = protected_fingerprint(capture)
    capture["full_fingerprint"] = full_fingerprint(capture)
    return capture


def capture_doc_schema(adapter: Any, doc_token: str) -> dict[str, Any]:
    """Read the live doc and return its doc-only SchemaGuard capture."""
    meta = adapter.get_doc_meta(doc_token) or {}
    blocks = adapter.list_doc_blocks(doc_token) or []
    return doc_schema_from_blocks(meta, blocks, doc_token)


def doc_only_capture(obj: Mapping[str, Any]) -> dict[str, Any]:
    """Project any capture (full or doc-only, v2 or legacy baseline) onto a
    doc-only capture with the default (empty) policy so ``compare_schema`` only
    evaluates the protected document-table configuration."""
    if not isinstance(obj, Mapping):
        raise TypeError(f"schema must be a mapping, got {type(obj).__name__}")
    if "schema_baseline" in obj and isinstance(obj.get("schema_baseline"), Mapping):
        obj = obj["schema_baseline"]  # type: ignore[assignment]
    if "doc" in obj and "tables" in (obj.get("doc") or {}):
        doc = copy.deepcopy(dict(obj["doc"]))
        tables = []
        for i, t in enumerate(doc.get("tables") or []):
            header = normalize_header(t.get("header") or [])
            tables.append({
                "index": t.get("index", i),
                "block_id": t.get("block_id"),
                "cols": int(t.get("cols") or len(header)),
                "row_count": t.get("row_count"),
                "header": header,
                "header_merges": t.get("header_merges"),
            })
        doc["tables"] = tables
        cap: dict[str, Any] = {
            "schema": CAPTURE_SCHEMA,
            "captured_at": obj.get("captured_at"),
            "legacy": bool(obj.get("legacy", False)),
            "doc_token": obj.get("doc_token") or doc.get("token"),
            "support_token": "",
            "doc": doc,
            "support": {"tabs": [], "tab_titles": []},
            "policy": SchemaPolicy().to_dict(),
        }
        if obj.get("unrecorded_fields"):
            cap["unrecorded_fields"] = [
                f for f in obj["unrecorded_fields"] if str(f).startswith("doc.") or str(f) == "doc.header_merges"
            ]
        cap["fingerprint"] = protected_fingerprint(cap)
        cap["full_fingerprint"] = full_fingerprint(cap)
        return cap
    if "doc_tables" in obj:
        # legacy baseline.schema_baseline shape: emit as legacy v2 fields (header_merges None -> pending)
        tables = []
        for i, t in enumerate(obj.get("doc_tables") or []):
            header = normalize_header(t.get("header") or [])
            tables.append({
                "index": i, "block_id": None, "cols": int(t.get("cols") or len(header)),
                "row_count": None, "header": header, "header_merges": None,
            })
        cap = {
            "schema": CAPTURE_SCHEMA, "captured_at": None, "legacy": True,
            "doc_token": None, "support_token": "",
            "doc": {"token": None, "tables": tables, "structure": {}},
            "support": {"tabs": [], "tab_titles": []},
            "policy": SchemaPolicy().to_dict(),
            "unrecorded_fields": ["doc.header_merges"],
        }
        cap["fingerprint"] = protected_fingerprint(cap)
        cap["full_fingerprint"] = full_fingerprint(cap)
        return cap
    raise ValueError("unrecognized schema object: expected a doc capture with doc.tables or legacy doc_tables")


def compare_doc_schema(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> dict[str, Any]:
    """SchemaGuard compare restricted to the protected document tables."""
    return compare_schema(doc_only_capture(expected), doc_only_capture(actual))


def _guard_summary(result: Mapping[str, Any], expected_cap: Mapping[str, Any],
                   actual_cap: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "decision": result.get("decision"),
        "ok": bool(result.get("ok")),
        "violations": copy.deepcopy(result.get("violations") or []),
        "pending": copy.deepcopy(result.get("pending") or []),
        "verified": copy.deepcopy(result.get("verified") or []),
        "expected_fingerprint": expected_cap.get("fingerprint"),
        "actual_fingerprint": actual_cap.get("fingerprint"),
        "actual_full_fingerprint": actual_cap.get("full_fingerprint"),
        "actual_revision": (actual_cap.get("doc") or {}).get("revision"),
        "doc_table_count": len((actual_cap.get("doc") or {}).get("tables") or []),
    }


# ---------------------------------------------------------------------------
# Actual document readback (tables + per-cell children detail)
# ---------------------------------------------------------------------------


def _cell_children_detail(B: Mapping[str, Mapping[str, Any]], cell_id: str) -> list[dict[str, Any]]:
    cb = B.get(cell_id) or {}
    out: list[dict[str, Any]] = []
    for kid in cb.get("children") or []:
        kb = B.get(kid) or {}
        elems: list[Any] = []
        for key, val in kb.items():
            if isinstance(val, Mapping) and isinstance(val.get("elements"), list):
                elems = val["elements"]
                break
        out.append({
            "block_id": kid,
            "block_type": kb.get("block_type"),
            "text": block_text(kb),
            "element_count": len(elems),
            "has_style": bool(isinstance(kb.get("text"), Mapping) and kb["text"].get("style")),
        })
    return out


def doc_readback_from_blocks(
    meta: Mapping[str, Any] | None, blocks: list[Mapping[str, Any]], doc_token: str
) -> dict[str, Any]:
    """Readback of the live document: tables, rows and per-cell children detail."""
    B = blocks_by_id(blocks)
    root = _root_block(blocks, doc_token)
    children = list(root.get("children") or [])
    parsed = parse_doc_tables(blocks, doc_token)
    tables: list[dict[str, Any]] = []
    for t in parsed:
        rs, cs = t["row_size"], t["col_size"]
        tb = (B.get(t["block_id"]) or {}).get("table") or {}
        cell_ids = list(tb.get("cells") or [])
        cells: list[dict[str, Any]] = []
        for r in range(rs):
            for c in range(cs):
                idx = r * cs + c
                cid = cell_ids[idx] if idx < len(cell_ids) else ""
                kids = _cell_children_detail(B, cid) if cid else []
                cells.append({
                    "row": r,
                    "col": c,
                    "block_id": cid,
                    "text": "\n".join(k["text"] for k in kids),
                    "children": kids,
                })
        tables.append({
            "index": t["index"],
            "root_pos": t["root_pos"],
            "block_id": t["block_id"],
            "row_size": rs,
            "col_size": cs,
            "header_raw": list(t["rows"][0]) if t["rows"] else [],
            "header": list(t["header"]),
            "header_merges": copy.deepcopy(t["header_merges"]),
            "rows": [list(r) for r in t["rows"]],
            "cells": cells,
        })
    structure = {
        "block_count": len(blocks),
        "root_child_count": len(children),
        "root_child_types": [(B.get(c) or {}).get("block_type") for c in children],
        "headings": [
            {"idx": i, "type": (B.get(c) or {}).get("block_type"), "text": block_text(B.get(c) or {})}
            for i, c in enumerate(children)
            if (B.get(c) or {}).get("block_type") in range(3, 12)
        ],
    }
    return {
        "schema": DOC_WRITER_READBACK_SCHEMA,
        "generated_at": _now_iso(),
        "doc_token": doc_token,
        "title": (meta or {}).get("title") or "",
        "revision_id": (meta or {}).get("revision_id"),
        "blocks": len(blocks),
        "structure": structure,
        "tables": tables,
    }


def read_doc_document(adapter: Any, doc_token: str) -> dict[str, Any]:
    """Read the live document (read-only) into a doc_writer readback dict."""
    meta = adapter.get_doc_meta(doc_token) or {}
    blocks = adapter.list_doc_blocks(doc_token) or []
    return doc_readback_from_blocks(meta, blocks, doc_token)


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


@dataclass
class DocTablePlan:
    """Deterministic plan: FlowModel expected text per data cell + live baseline."""

    schema: str = DOC_WRITER_PLAN_SCHEMA
    status: str = "needs_review"
    ok: bool = False
    executable: bool = False
    needs_review: list[dict[str, Any]] = field(default_factory=list)
    advisories: list[dict[str, Any]] = field(default_factory=list)
    model: dict[str, Any] = field(default_factory=dict)
    actual_doc_token: str = ""
    schema_check: dict[str, Any] = field(default_factory=dict)
    tables: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    plan_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(dataclasses.asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DocTablePlan":
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: copy.deepcopy(v) for k, v in dict(data).items() if k in names})


def _expected_doc_tables(schema: Any) -> list[dict[str, Any]]:
    """Extract expected protected doc tables from a capture-like object."""
    if schema is None:
        return []
    if isinstance(schema, Mapping):
        if "doc" in schema and isinstance(schema.get("doc"), Mapping):
            raw = (schema["doc"] or {}).get("tables") or []
        elif "tables" in schema:
            raw = schema.get("tables") or []
        elif "doc_tables" in schema:
            raw = schema.get("doc_tables") or []
        else:
            return []
    elif isinstance(schema, (list, tuple)):
        raw = list(schema)
    else:
        raise TypeError(f"schema must be a mapping or list, got {type(schema).__name__}")
    out = []
    for i, t in enumerate(raw):
        if not isinstance(t, Mapping):
            continue
        header = normalize_header(t.get("header") or [])
        out.append({
            "index": t.get("index", i),
            "block_id": t.get("block_id"),
            "header": header,
            "cols": int(t.get("cols") or t.get("col_size") or len(header)),
            "header_merges": copy.deepcopy(t.get("header_merges")) if t.get("header_merges") is not None else None,
        })
    return out


def _normalize_actual_readback(actual: Any) -> tuple[list[dict[str, Any]], str]:
    """Accept doc_writer readback, raw block list, or bed-style table readback."""
    if isinstance(actual, (list, tuple)):
        # raw block list: locate root token and build the full readback
        root = next((b for b in actual if isinstance(b, Mapping) and b.get("block_type") == 1), None)
        token = str((root or {}).get("block_id") or "")
        rb = doc_readback_from_blocks({}, list(actual), token)
        return list(rb["tables"]), token
    if not isinstance(actual, Mapping):
        raise TypeError(f"actual_doc_readback must be a mapping or block list, got {type(actual).__name__}")
    raw_tables = actual.get("tables")
    if isinstance(raw_tables, Mapping):
        raw_tables = list(raw_tables.values())
    out: list[dict[str, Any]] = []
    for i, t in enumerate(raw_tables or []):
        if not isinstance(t, Mapping):
            continue
        raw_rows = t.get("rows")
        rows = [list(r) for r in raw_rows] if isinstance(raw_rows, (list, tuple)) else []
        if not rows and t.get("data") is not None:
            # bed readback shape: header separately + data rows
            rows = [list(t.get("header_raw") or t.get("header") or [])] + [list(r) for r in t.get("data") or []]
        header_raw = rows[0] if rows else list(t.get("header_raw") or t.get("header") or [])
        rs = int(t.get("row_size", len(rows) or 0))
        cs = int(t.get("col_size", t.get("cols", len(header_raw) if header_raw else 0)) or 0)
        cells = t.get("cells")
        out.append({
            "index": i,
            "root_pos": t.get("root_pos"),
            "block_id": t.get("block_id"),
            "row_size": rs,
            "col_size": cs,
            "header_raw": list(header_raw),
            "header": normalize_header(header_raw),
            "header_merges": copy.deepcopy(t.get("header_merges")) if t.get("header_merges") is not None else (
                [list(x) for x in (t.get("header_merges") or [])] if "header_merges" in t else None
            ),
            "rows": rows,
            "cells": cells,
        })
    doc_token = str(actual.get("doc_token") or "")
    return out, doc_token


def _base_key(key: str) -> str:
    return re.sub(r"\([^()]*\)$", "", key)


def _classify_candidates(header: list[str]) -> list[str]:
    """All table kinds whose header signature matches (ambiguity is explicit)."""
    keys = {re.sub(r"\s+", "", str(h).strip().casefold()).replace("（", "(").replace("）", ")") for h in header}
    out: list[str] = []
    if "质量与风险控制要求" in keys and ("活动编号" in keys or "活动名称" in keys):
        out.append("kcp")
    if "角色名称" in keys or "授权规则" in keys:
        out.append("roles")
    if "活动描述" in keys and "责任角色" in keys:
        out.append("l5")
    if "指标名称" in keys or ("指标定义" in keys and "目标值" in keys):
        out.append("kpi")
    return out


def _map_doc_columns(
    header: list[str], specs: Iterable[tuple[str, list[str]]]
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Map real header cells to semantic fields by header name only.

    Returns (cols, missing_fields, issues).  Duplicate columns matching the
    same field are reported as ``ambiguous_column`` (never guessed); headers
    that match no known field are reported as ``unmapped_column``.
    """
    specs_list = list(specs)
    cols: list[dict[str, Any]] = []
    used: dict[str, int] = {}
    ambiguous: list[dict[str, Any]] = []
    for i, h in enumerate(header):
        field_name = _match_field(h, specs_list)
        status = "mapped"
        if field_name is None:
            status = "unmapped"
        elif field_name in used:
            ambiguous.append({"field": field_name, "index": i + 1, "first_index": used[field_name] + 1})
            status = "ambiguous"
            field_name = None
        else:
            used[field_name] = i
        cols.append({
            "index": i + 1,
            "letter": col_letter(i + 1),
            "header": norm_text(h),
            "field": field_name,
            "status": status,
        })
    missing = [f for f, _ in specs_list if f not in used]
    issues: list[dict[str, Any]] = []
    for a in ambiguous:
        issues.append(_issue(
            "ambiguous_column", "", (
                f"第{a['index']}列与第{a['first_index']}列都映射到字段 {a['field']}（列头重复/歧义，拒绝猜测）"
            ), column=a["index"], field=a["field"],
        ))
    for c in cols:
        if c["status"] == "unmapped":
            issues.append(_issue(
                "unmapped_column", "", (
                    f"第{c['index']}列列头 {c['header']!r} 无法映射到已知字段（未知列/改名，拒绝硬写）"
                ), column=c["index"], header=c["header"],
            ))
    alias_by_field = {f: aliases[0] for f, aliases in specs_list}
    for f in missing:
        issues.append(_issue(
            "missing_column", "", (
                f"缺少必需列：{alias_by_field[f]}（字段 {f}）"
            ), field=f, expected_header=alias_by_field[f],
        ))
    return cols, missing, issues


def _entity_fields(model: Any, kind: str) -> list[str]:
    attr = {"kcp": "kcps", "roles": "roles", "l5": "activities", "kpi": "metrics"}[kind]
    items = getattr(model, attr, None) or []
    if not items:
        return []
    first = items[0]
    if dataclasses.is_dataclass(first):
        return [f.name for f in dataclasses.fields(first)]
    return sorted(vars(first).keys()) if hasattr(first, "__dict__") else []


def build_doc_table_plan(
    model: Any,
    schema: Any = None,
    actual_doc_readback: Any = None,
    *,
    config: Mapping[str, Any] | None = None,
    targets: Iterable[str] | None = None,
    selected_fields: Mapping[str, Iterable[str]] | None = None,
) -> DocTablePlan:
    """Build the per-table / per-cell expected text plan from a FlowModel.

    ``schema``: expected protected schema (doc-only or full SchemaGuard capture,
    legacy baseline, or list of tables).  When given, the actual readback must
    match it (table count/order, cols, header, header merges) or the plan is
    ``needs_review``.  ``actual_doc_readback``: live readback of the target
    document (``read_doc_document`` output, raw block list, or bed-style table
    readback).  ``config``: optional {"doc_tables": {kind: block_id|index},
    "allow_uncaptured_model": bool}.
    """
    if actual_doc_readback is None:
        raise TypeError("actual_doc_readback is required (read the live document first)")
    cfg = dict(config or {})
    overrides = dict(cfg.get("doc_tables") or {})
    if targets is None:
        selected_kinds = list(DOC_KINDS)
    else:
        wanted = {str(k) for k in targets}
        unknown = sorted(wanted - set(DOC_KINDS))
        if unknown:
            raise ValueError(f"unknown doc table targets: {unknown}")
        selected_kinds = [k for k in DOC_KINDS if k in wanted]
    selected_map: dict[str, set[str]] = {}
    for k, fields in (selected_fields or {}).items():
        if str(k) not in selected_kinds:
            continue
        selected_map[str(k)] = {str(f) for f in (fields or [])}
    issues: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []

    expected_tables = _expected_doc_tables(schema)
    actual_tables, rb_doc_token = _normalize_actual_readback(actual_doc_readback)

    # ---- preview SchemaGuard on the real readback vs the expected schema ----
    schema_check: dict[str, Any] = {
        "provided": schema is not None,
        "expected_tables": len(expected_tables),
        "actual_tables": len(actual_tables),
        "ok": True,
        "issues": [],
    }
    if schema is not None:
        if len(expected_tables) != len(actual_tables):
            it = _issue(
                "schema_table_count_mismatch", "doc", (
                    f"目标文档表格数量 {len(actual_tables)} 与受保护期望 {len(expected_tables)} 不一致"
                ), expected=len(expected_tables), actual=len(actual_tables),
            )
            schema_check["issues"].append(it)
        for i in range(min(len(expected_tables), len(actual_tables))):
            e, a = expected_tables[i], actual_tables[i]
            label = "/".join(a["header"][:2]) or f"表#{i + 1}"
            if e["cols"] != a["col_size"]:
                schema_check["issues"].append(_issue(
                    "schema_cols_mismatch", "doc", f"表#{i + 1}（{label}）列数 {a['col_size']} 与受保护期望 {e['cols']} 不一致",
                    table_index=i, expected=e["cols"], actual=a["col_size"],
                ))
            if e["header"] != a["header"]:
                schema_check["issues"].append(_issue(
                    "schema_header_mismatch", "doc", f"表#{i + 1} 列头与受保护期望不一致",
                    table_index=i, expected=e["header"], actual=a["header"],
                ))
            if e["header_merges"] is not None and a["header_merges"] is not None and e["header_merges"] != a["header_merges"]:
                schema_check["issues"].append(_issue(
                    "schema_header_merges_mismatch", "doc", f"表#{i + 1}（{label}）表头合并配置与受保护期望不一致",
                    table_index=i, expected=e["header_merges"], actual=a["header_merges"],
                ))
        schema_check["ok"] = not schema_check["issues"]
        issues.extend(schema_check["issues"])
    else:
        schema_check["skipped_reason"] = "no expected schema supplied to build_doc_table_plan"

    # ---- locate tables by real header names -------------------------------
    detected: dict[str, list[dict[str, Any]]] = {}
    classified: dict[str, str] = {}
    unclassified: list[dict[str, Any]] = []
    for t in actual_tables:
        cands = _classify_candidates(t["header"])
        if len(cands) == 1:
            detected.setdefault(cands[0], []).append(t)
            classified[t.get("block_id") or f"#{t['index']}"] = cands[0]
        elif len(cands) > 1:
            it = _issue(
                "ambiguous_table", "doc", (
                    f"表#{t['index'] + 1}（block_id={t.get('block_id')}）同时匹配多种表签名 {cands}，无法确定目标表"
                ), block_id=t.get("block_id"), candidates=cands,
            )
            issues.append(it)
            classified[t.get("block_id") or f"#{t['index']}"] = "ambiguous"
        else:
            unclassified.append({"index": t["index"], "block_id": t.get("block_id"), "header": t["header"]})
    if unclassified:
        advisories.append({
            "code": "unclassified_tables", "scope": "doc",
            "message": f"{len(unclassified)} 张表不匹配四类受保护表签名（忽略，不写入）",
            "tables": unclassified,
        })

    look = _lookups(model)
    plan_tables: list[dict[str, Any]] = []
    for kind in selected_kinds:
        label = DOC_LABELS[kind]
        scope = "doc." + kind
        specs = DOC_SPECS[kind]
        override = overrides.get(kind)
        candidates: list[dict[str, Any]] = []
        if override is not None:
            candidates = [
                t for t in actual_tables
                if (t.get("block_id") == override) or (t.get("index") == override)
            ]
            if not candidates:
                issues.append(_issue(
                    "override_table_not_found", scope,
                    f"config.doc_tables[{kind!r}]={override!r} 在目标文档中不存在", table=label, actual=override,
                ))
        else:
            candidates = detected.get(kind, [])
        if not candidates:
            if override is None:
                issues.append(_issue(
                    "target_table_missing", scope,
                    f"目标文档中找不到受保护表「{label}」（按真实列头签名检测；不按表顺序猜测）",
                    table=label, key=kind,
                ))
            plan_tables.append({
                "key": kind, "label": label, "found": False, "block_id": None, "index": None,
                "header": [], "col_size": 0, "row_size": 0, "row_count": 0, "actual_data_rows": 0,
                "rows": [], "current_rows": [], "columns": [], "missing_fields": [],
                "changes": [], "changed_cells": 0, "checked_cells": 0,
                "model_fields_not_in_doc_table": [],
            })
            continue
        if len(candidates) > 1:
            issues.append(_issue(
                "ambiguous_table", scope,
                f"目标文档中有多张表匹配「{label}」：{[c.get('block_id') for c in candidates]}，拒绝猜测",
                table=label, candidates=[c.get("block_id") for c in candidates],
            ))
        tab = candidates[0]
        header = list(tab["header"])
        cols, missing, map_issues = _map_doc_columns(header, specs)
        for it in map_issues:
            it.update({"scope": scope, "table": label})
            issues.append(it)

        # model section capture (never treat an uncaptured section as "no rows")
        captured_ok = True
        fn = getattr(model, "captured", None)
        if callable(fn) and not cfg.get("allow_uncaptured_model", False):
            try:
                captured_ok = bool(fn(DOC_SECTIONS[kind]))
            except Exception:  # noqa: BLE001 - mirrors projector._section_captured
                captured_ok = True
        if not captured_ok:
            issues.append(_issue(
                "model_section_not_captured", scope,
                f"FlowModel 未捕获 {DOC_SECTIONS[kind]} 段（captured_sections 缺失），不能把空列表当作「无数据」生成「{label}」计划",
                table=label, field=DOC_SECTIONS[kind],
            ))

        rs = int(tab["row_size"] or len(tab["rows"]))
        cs = int(tab["col_size"] or len(header))
        data_rows = tab["rows"][1:] if len(tab["rows"]) > 1 else []
        actual_count = max(0, len(data_rows))
        field_rows = _doc_field_rows(kind, model, look, scope, label, issues)
        expected_rows: list[list[str]] = []
        from .doc_render import strip_template_note_text as _strip_template_note_text
        sel_fields = selected_map.get(kind)
        if sel_fields is not None:
            available = {str(c.get("field")) for c in cols if c.get("field")}
            missing_sel = sorted(sel_fields - available)
            for f_name in missing_sel:
                issues.append(_issue(
                    "selected_field_unavailable", scope,
                    f"表「{label}」不存在已选写入字段 {f_name!r}；拒绝部分写入",
                    table=label, key=kind, field=f_name,
                ))
        for r_idx, frow in enumerate(field_rows):
            row_out: list[str] = []
            for c_idx, col in enumerate(cols):
                field_name = col["field"]
                if sel_fields is not None and field_name not in sel_fields:
                    # Partial/selected write: preserve untouched columns exactly
                    # as they are on the live copy right now.
                    base_row = data_rows[r_idx] if r_idx < len(data_rows) else []
                    row_out.append(str(base_row[c_idx]) if c_idx < len(base_row) else "")
                else:
                    val = frow.get(field_name)
                    row_out.append("" if val is None else str(_strip_template_note_text(str(val))))
            expected_rows.append(row_out)
        cells_by_rc: dict[tuple[int, int], dict[str, Any]] = {}
        if tab.get("cells"):
            for cd in tab["cells"]:
                cells_by_rc[(int(cd.get("row", 0)), int(cd.get("col", 0)))] = cd

        tables_comparable = True
        if actual_count != len(expected_rows):
            tables_comparable = False
            issues.append(_issue(
                "data_row_count_mismatch", scope, (
                    f"表「{label}」数据行数 {actual_count} 与模型期望 {len(expected_rows)} 不一致；"
                    "doc_writer 不增删表行（行增删未实现），拒绝静默截断/补行，需人工或后续能力处理"
                ), table=label, key=kind, block_id=tab.get("block_id"),
                actual_data_rows=actual_count, expected_data_rows=len(expected_rows),
            ))
        if cs != len(header):
            tables_comparable = False
            issues.append(_issue(
                "column_count_inconsistent", scope,
                f"表「{label}」列数记录 {cs} 与列头实际长度 {len(header)} 不一致",
                table=label, key=kind, block_id=tab.get("block_id"),
            ))

        changes: list[dict[str, Any]] = []
        checked = 0
        if tables_comparable:
            for r in range(len(expected_rows)):
                for c in range(len(cols)):
                    if sel_fields is not None and cols[c]["field"] not in sel_fields:
                        continue
                    checked += 1
                    exp = expected_rows[r][c]
                    act = str(data_rows[r][c]) if c < len(data_rows[r]) else ""
                    if act != exp:
                        cd = cells_by_rc.get((r + 1, c)) or {}
                        changes.append({
                            "table": kind, "table_block_id": tab.get("block_id"),
                            "row": r + 1, "sheet_row": r + 2, "col": c + 1,
                            "header": cols[c]["header"], "field": cols[c]["field"],
                            "cell_block_id": cd.get("block_id"),
                            "old_text": act, "new_text": exp,
                            "old_len": len(act), "new_len": len(exp),
                        })
        else:
            # Cannot align rows cell-by-cell; still report checked=0 so the plan
            # never pretends the table was compared.
            checked = 0

        represented = set(_REPRESENTED_MODEL_FIELDS[kind])
        retained = [f for f in _entity_fields(model, kind) if f not in represented]
        if kind == "l5" and retained:
            advisories.append({
                "code": "l5_fields_folded_or_retained", "scope": scope,
                "message": "L5 的 trigger/actions/completion_criteria/decision_conditions/time_limit 已编入规范 description；"
                           "source_description/structured_markers 等保留在模型 extras，不单独写入文档表",
                "fields": retained,
            })
        plan_tables.append({
            "key": kind, "label": label, "found": True, "index": tab["index"],
            "root_pos": tab.get("root_pos"), "block_id": tab.get("block_id"),
            "header": header, "header_raw": list(tab.get("header_raw") or []),
            "header_merges": tab.get("header_merges"),
            "col_size": cs, "row_size": rs,
            "row_count": len(expected_rows), "actual_data_rows": actual_count,
            "target_total_rows": 1 + len(expected_rows), "actual_total_rows": rs,
            "rows": expected_rows,
            "current_rows": [[str(x) for x in row] for row in data_rows] if actual_count else [],
            "columns": _canon_cols(cols),
            "missing_fields": missing,
            "comparable": tables_comparable,
            "checked_cells": checked,
            "changes": changes,
            "changed_cells": len(changes),
            "model_fields_not_in_doc_table": retained,
            "selected_fields": sorted(sel_fields) if sel_fields is not None else None,
            "partial": sel_fields is not None,
        })

    ready = not issues
    located = sum(1 for t in plan_tables if t.get("found"))
    checked_total = sum(int(t.get("checked_cells") or 0) for t in plan_tables)
    changed_total = sum(int(t.get("changed_cells") or 0) for t in plan_tables)
    summary = {
        "tables": len(DOC_KINDS),
        "targets": list(selected_kinds),
        "located_tables": located,
        "data_rows": {t["key"]: int(t.get("row_count") or 0) for t in plan_tables if t.get("found")},
        "col_sizes": {t["key"]: int(t.get("col_size") or 0) for t in plan_tables if t.get("found")},
        "expected_cells": checked_total,
        "checked_cells": checked_total,
        "changed_cells": changed_total,
        "unchanged_cells": max(0, checked_total - changed_total),
        "changed_by_table": {t["key"]: int(t.get("changed_cells") or 0) for t in plan_tables},
        "needs_review": len(issues),
        "advisories": len(advisories),
    }
    content_hash = ""
    if hasattr(model, "content_hash"):
        try:
            content_hash = str(model.content_hash())
        except Exception:  # noqa: BLE001
            content_hash = ""
    payload: dict[str, Any] = {
        "schema": DOC_WRITER_PLAN_SCHEMA,
        "status": "ready" if ready else "needs_review",
        "ok": ready,
        "executable": ready,
        "needs_review": issues,
        "advisories": advisories,
        "model": {
            "content_hash": content_hash,
            "counts": {
                "roles": len(getattr(model, "roles", []) or []),
                "activities": len(getattr(model, "activities", []) or []),
                "kcps": len(getattr(model, "kcps", []) or []),
                "metrics": len(getattr(model, "metrics", []) or []),
            },
        },
        "actual_doc_token": rb_doc_token,
        "schema_check": schema_check,
        "tables": plan_tables,
        "summary": summary,
    }
    payload["plan_sha256"] = _sha256(payload)
    return DocTablePlan(**payload)


def _plan_dict(plan: Any) -> dict[str, Any]:
    if isinstance(plan, DocTablePlan):
        return plan.to_dict()
    if isinstance(plan, Mapping):
        return copy.deepcopy(dict(plan))
    raise TypeError(f"plan must be DocTablePlan or mapping, got {type(plan).__name__}")


# ---------------------------------------------------------------------------
# Readback verification against the plan
# ---------------------------------------------------------------------------


def verify_doc_readback(plan: Any, readback: Mapping[str, Any]) -> dict[str, Any]:
    """Compare every planned data cell against a live readback.

    Returns ok, checked_cells, mismatched_cells, diff[] and per-table / per-row
    detail (expected vs actual sha256 over data rows, header/cols/row count).
    """
    pd = _plan_dict(plan)
    live_tables = {t.get("block_id"): t for t in (readback.get("tables") or [])}
    out: dict[str, Any] = {
        "schema": DOC_WRITER_READBACK_CHECK_SCHEMA,
        "ok": True,
        "checked_cells": 0,
        "mismatched_cells": 0,
        "diff": [],
        "tables": {},
    }
    for t in pd.get("tables") or []:
        key = t.get("key")
        entry: dict[str, Any] = {
            "key": key, "label": t.get("label"), "block_id": t.get("block_id"),
            "found": False, "equal": False, "checked_cells": 0, "mismatched_cells": 0,
            "diffs": [], "row_diffs": [],
        }
        lt = live_tables.get(t.get("block_id"))
        if lt is None:
            entry["error"] = "table_not_found_in_readback"
            out["ok"] = False
            out["tables"][key] = entry
            continue
        entry["found"] = True
        exp_header = normalize_header(t.get("header") or [])
        exp_rows = [[str(x) for x in row] for row in (t.get("rows") or [])]
        live_rows = [[str(x) for x in row] for row in (lt.get("rows") or [])]
        actual_rows = live_rows[1:]
        entry["rows_total"] = lt.get("row_size")
        entry["cols"] = lt.get("col_size")
        entry["header_equal"] = list(lt.get("header") or []) == exp_header
        entry["cols_equal"] = int(lt.get("col_size") or 0) == int(t.get("col_size") or 0)
        entry["row_count_equal"] = len(actual_rows) == len(exp_rows)
        entry["header_merges_equal"] = (
            lt.get("header_merges") == t.get("header_merges")
            if t.get("header_merges") is not None and lt.get("header_merges") is not None else None
        )
        cols_meta = t.get("columns") or []
        for r, exp_row in enumerate(exp_rows):
            row_bad: list[dict[str, Any]] = []
            for c, exp in enumerate(exp_row):
                out["checked_cells"] += 1
                entry["checked_cells"] += 1
                act = actual_rows[r][c] if r < len(actual_rows) and c < len(actual_rows[r]) else ""
                if act != exp:
                    item = {
                        "table": key, "row": r + 1, "col": c + 1,
                        "header": exp_header[c] if c < len(exp_header) else "",
                        "field": cols_meta[c].get("field") if c < len(cols_meta) else None,
                        "expected": exp, "actual": act,
                    }
                    out["diff"].append(item)
                    entry["diffs"].append(item)
                    entry["mismatched_cells"] += 1
                    out["mismatched_cells"] += 1
                    row_bad.append(item)
            if row_bad:
                entry["row_diffs"].append({"row": r + 1, "cells": row_bad})
        entry["expected_sha256"] = _sha256(exp_rows)
        entry["actual_sha256"] = _sha256(actual_rows)
        entry["equal"] = bool(
            entry["header_equal"] and entry["cols_equal"] and entry["row_count_equal"]
            and entry["mismatched_cells"] == 0
        )
        out["ok"] = out["ok"] and entry["equal"]
        out["tables"][key] = entry
    return out


def find_doc_table(readback: Any, kind: str) -> dict[str, Any]:
    """Locate one protected doc table by its real header signature."""
    if kind not in DOC_KINDS:
        raise ValueError(f"unknown doc table kind: {kind!r}")
    tables, _token = _normalize_actual_readback(readback)
    matches = [t for t in tables if _classify_candidates(t.get("header") or []) == [kind]]
    if len(matches) != 1:
        raise DocWriterError(
            f"expected exactly one {kind} table, found {len(matches)}",
            stage="plan", reason="target_table_missing" if not matches else "ambiguous_table",
            hint="核对文档四表表头签名与唯一性；不按表顺序猜测",
        )
    return matches[0]


def ensure_doc_table_rows(
    adapter: Any,
    doc_token: str,
    readback: Any,
    kind: str,
    target_data_rows: int,
) -> dict[str, Any]:
    """Append/delete only the data-area tail rows of one selected doc table.

    Reuses the row semantics of the existing product resize executor
    (``insert_table_row`` appends at total-row index, ``delete_table_rows`` is a
    zero-based half-open range and never includes the header row).  Caller must
    re-read the live document afterwards; this helper does not claim readback
    verification by itself.
    """
    started = _now_iso()
    out: dict[str, Any] = {
        "schema": "flow-expert.doc-writer.row-align/1.0",
        "ok": False, "status": "not_run", "doc_token": doc_token, "kind": kind,
        "changed": False, "write_calls": 0, "operations": [],
        "started_at": started, "finished_at": None,
    }
    try:
        target = int(target_data_rows)
        if target < 0:
            raise ValueError("target_data_rows must be >= 0")
        tab = find_doc_table(readback, kind)
    except Exception as exc:  # noqa: BLE001
        out.update({"status": "needs_review", "reason": getattr(exc, "reason", "table_lookup_failed"),
                    "error": str(exc)[:300], "finished_at": _now_iso()})
        return out
    block_id = str(tab.get("block_id") or "")
    current_total = int(tab.get("row_size") or len(tab.get("rows") or []))
    current_data = max(0, current_total - 1)
    out.update({"table_block_id": block_id, "before_data_rows": current_data,
                "target_data_rows": target})
    if not block_id:
        out.update({"status": "needs_review", "reason": "table_block_id_missing",
                    "finished_at": _now_iso()})
        return out
    if target == current_data:
        out.update({"ok": True, "status": "no_op", "after_data_rows": current_data,
                    "finished_at": _now_iso()})
        return out
    if target == 0 and current_data > 0:
        out.update({"status": "needs_review", "reason": "target_zero_unsupported",
                    "finished_at": _now_iso()})
        return out
    try:
        if target > current_data:
            fn = getattr(adapter, "insert_table_row", None)
            if not callable(fn):
                raise DocWriterUnsupported("insert_table_row", "adapter has no insert_table_row")
            need = target - current_data
            idx = current_total
            for _ in range(need):
                fn(doc_token, block_id, idx)
                out["operations"].append({"op": "insert_table_row", "row_index": idx})
                out["write_calls"] += 1
                idx += 1
        else:
            fn = getattr(adapter, "delete_table_rows", None)
            if not callable(fn):
                raise DocWriterUnsupported("delete_table_rows", "adapter has no delete_table_rows")
            start_index, end_index = target + 1, current_total
            fn(doc_token, block_id, start_index, end_index)
            out["operations"].append({
                "op": "delete_table_rows", "start_index": start_index, "end_index": end_index,
            })
            out["write_calls"] += 1
        out.update({"ok": True, "changed": True, "status": "applied",
                    "after_data_rows": target, "finished_at": _now_iso()})
    except Exception as exc:  # noqa: BLE001
        out.update({
            "ok": False, "status": "failed", "reason": getattr(exc, "reason", "row_align_failed"),
            "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            "write_calls": out["write_calls"], "finished_at": _now_iso(),
        })
    return out


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


class DocWriterError(RuntimeError):
    """Structured doc-writer failure (stage / reason / hint)."""

    def __init__(self, message: str, *, stage: str, reason: str, hint: str = "") -> None:
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        return {"stage": self.stage, "reason": self.reason, "hint": self.hint, "message": str(self)}


class DocWriterUnsupported(DocWriterError):
    """The adapter cannot perform a required low-level block operation."""

    def __init__(self, what: str, message: str) -> None:
        super().__init__(
            message, stage="adapter", reason=f"unsupported_{what}",
            hint="adapter 需提供 patch_block_text + append/delete cell children（FeishuOnlineAdapter 走 client.api_data，测试 fake 提供同名方法）",
        )


def _para(text: str) -> dict[str, Any]:
    elements = [{"text_run": {"content": text}}] if text != "" else []
    return {"block_type": _PARAGRAPH, "text": {"elements": elements}}


def _append_paragraphs(adapter: Any, doc_token: str, cell_id: str, lines: list[str]) -> Any:
    """Append plain-text paragraph children to a table-cell block."""
    fn = getattr(adapter, "append_paragraph_children", None)
    if callable(fn):
        return fn(doc_token, cell_id, list(lines))
    fn = getattr(adapter, "create_block_children", None)
    if callable(fn):
        return fn(doc_token, cell_id, [_para(ln) for ln in lines])
    client = getattr(adapter, "client", None)
    if client is not None and hasattr(client, "api_data"):
        return client.api_data(
            "POST", f"/docx/v1/documents/{_q(doc_token)}/blocks/{_q(cell_id)}/children",
            body={"children": [_para(ln) for ln in lines]}, timeout=60, what="create cell paragraphs",
        )
    raise DocWriterUnsupported(
        "append_paragraphs",
        "adapter exposes none of append_paragraph_children / create_block_children / client.api_data",
    )


def _delete_block_children(adapter: Any, doc_token: str, parent_id: str, start: int, end: int) -> Any:
    """Delete children [start, end) from a table-cell block."""
    fn = getattr(adapter, "delete_block_children", None)
    if callable(fn):
        return fn(doc_token, parent_id, int(start), int(end))
    client = getattr(adapter, "client", None)
    if client is not None and hasattr(client, "api_data"):
        return client.api_data(
            "DELETE", f"/docx/v1/documents/{_q(doc_token)}/blocks/{_q(parent_id)}/children/batch_delete",
            body={"start_index": int(start), "end_index": int(end)}, timeout=60, what="delete cell children",
        )
    raise DocWriterUnsupported(
        "delete_children",
        "adapter exposes none of delete_block_children / client.api_data",
    )


def _live_tables(blocks: list[Mapping[str, Any]], doc_token: str) -> dict[str, dict[str, Any]]:
    """Index live root tables by block_id with rows / header / cell block info."""
    B = blocks_by_id(blocks)
    parsed = parse_doc_tables(blocks, doc_token)
    out: dict[str, dict[str, Any]] = {}
    for t in parsed:
        tb = (B.get(t["block_id"]) or {}).get("table") or {}
        cell_ids = list(tb.get("cells") or [])
        cells_kids: dict[str, list[dict[str, Any]]] = {}
        for cid in cell_ids:
            if cid and cid not in cells_kids:
                cells_kids[cid] = _cell_children_detail(B, cid)
        out[t["block_id"]] = {
            "block_id": t["block_id"],
            "header": list(t["header"]),
            "header_merges": copy.deepcopy(t["header_merges"]),
            "rows": [list(r) for r in t["rows"]],
            "row_size": t["row_size"],
            "col_size": t["col_size"],
            "cell_ids": cell_ids,
            "cells_kids": cells_kids,
        }
    return out


def _locate_cell(
    blocks: list[Mapping[str, Any]], doc_token: str, table_block_id: str, row: int, col: int
) -> dict[str, Any]:
    """Locate a data-row cell (1-based data row, 1-based column) in live blocks."""
    live = _live_tables(blocks, doc_token)
    lt = live.get(table_block_id)
    if lt is None:
        raise DocWriterError(
            f"table block {table_block_id} not found", stage="readback", reason="table_not_found",
            hint="文档结构已变化；请用最新文档重建计划",
        )
    idx = int(row) * lt["col_size"] + (int(col) - 1)   # row is 1-based data row -> table row = row
    if idx < 0 or idx >= len(lt["cell_ids"]):
        raise DocWriterError(
            f"cell ({row},{col}) out of range for table {table_block_id}", stage="readback", reason="cell_out_of_range",
        )
    cid = lt["cell_ids"][idx]
    kids = lt["cells_kids"].get(cid) or []
    return {
        "cell_block_id": cid,
        "kids": kids,
        "text": "\n".join(k["text"] for k in kids),
        "row_size": lt["row_size"], "col_size": lt["col_size"],
    }


def _cell_text_equal(actual: Any, expected: Any) -> bool:
    """Compare restored cell text tolerating transport trailing blanks.

    Feishu may drop a trailing empty paragraph/newline when cell text is read
    back; internal lines and real content differences remain strict.
    """
    def _norm(v: Any) -> str:
        return str(v or "").replace("\r\n", "\n").replace("\r", "\n").rstrip()
    return _norm(actual) == _norm(expected)


_TEXTISH_TYPES = _TEXTISH_BLOCK_TYPES


@dataclass
class WriteResult:
    """Outcome of one ``execute_doc_plan`` / ``DocTableWriter.execute`` run."""

    schema: str = DOC_WRITER_RESULT_SCHEMA
    ok: bool = False
    status: str = ""
    dry_run: bool = False
    no_op: bool = False
    doc_token: str = ""
    plan_sha256: str = ""
    started_at: str = ""
    finished_at: str = ""
    schema_guard: dict[str, Any] = field(default_factory=dict)
    protected_equal: bool = False
    full_fingerprint_equal: bool | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    tables: dict[str, Any] = field(default_factory=dict)
    changes: list[dict[str, Any]] = field(default_factory=list)
    applied: list[dict[str, Any]] = field(default_factory=list)
    failed: dict[str, Any] | None = None
    failure_stage: str | None = None
    write_calls: list[dict[str, Any]] = field(default_factory=list)
    backup: dict[str, Any] | None = None
    compensation: dict[str, Any] | None = None
    readback: dict[str, Any] | None = None
    issues: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(dataclasses.asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WriteResult":
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: copy.deepcopy(v) for k, v in dict(data).items() if k in names})

    def save(self, path: str | Path) -> str:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return str(p)


class DocTableWriter:
    """Cell-level writer with SchemaGuard, backup, compensation and readback."""

    def __init__(
        self,
        adapter: Any,
        doc_token: str,
        expected_schema: Mapping[str, Any] | None,
        *,
        dry_run: bool = False,
        backup_path: str | Path | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.adapter = adapter
        self.doc_token = doc_token
        self.expected_schema = expected_schema
        self.dry_run = bool(dry_run)
        self.backup_path = str(backup_path) if backup_path else None
        self._clock = clock or _now_iso
        self.read_calls = 0
        self.write_calls: list[dict[str, Any]] = []

    # -- tracked adapter access -------------------------------------------
    def _read_meta(self) -> dict[str, Any]:
        self.read_calls += 1
        return self.adapter.get_doc_meta(self.doc_token) or {}

    def _read_blocks(self) -> list[dict[str, Any]]:
        self.read_calls += 1
        return list(self.adapter.list_doc_blocks(self.doc_token) or [])

    def _fetch(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        meta = self._read_meta()
        blocks = self._read_blocks()
        return meta, blocks

    def _invoke(self, op: str, ctx: Mapping[str, Any], block_id: str | None, fn: Callable[[], Any]) -> Any:
        rec: dict[str, Any] = {
            "seq": len(self.write_calls) + 1,
            "phase": ctx.get("phase", "forward"),
            "op": op,
            "table": ctx.get("table"),
            "row": ctx.get("row"),
            "col": ctx.get("col"),
            "cell_block_id": ctx.get("cell_block_id"),
            "block_id": block_id,
            "ok": False,
        }
        self.write_calls.append(rec)
        try:
            res = fn()
            rec["ok"] = True
            return res
        except Exception as exc:  # noqa: BLE001 - recorded and re-raised for compensation
            rec["error"] = _exc_dict(exc)
            raise

    def _write_cell_lines(self, cell_id: str, kids: list[dict[str, Any]], text: str,
                          ctx: Mapping[str, Any]) -> int:
        """Make the cell's paragraph children read back exactly ``text``.

        Only text elements of existing text-like children are updated; missing
        lines are appended as plain paragraphs; surplus trailing children are
        deleted.  Children whose block type is not text-like are never modified
        or removed (preflight rejects such cells as needs_review).
        """
        lines = text.split("\n") if text != "" else [""]
        n = len(lines)
        if n == 1 and lines[0] == "" and not kids:
            return 0
        for k in kids:
            if not _kid_writable(k):
                raise DocWriterError(
                    f"cell {cell_id} contains non-text child block (block_type={k.get('block_type')})",
                    stage="preflight", reason="cell_requires_non_text_edit",
                    hint="目标单元格含非文本块（如图片/附件），不删除也不覆盖，需人工处理",
                )
        calls_before = len(self.write_calls)
        m = min(len(kids), n)
        for i in range(m):
            if kids[i]["text"] != lines[i]:
                kid = kids[i]
                self._invoke(
                    "patch_text", ctx, kid["block_id"],
                    lambda kid=kid, ln=lines[i]: self.adapter.patch_block_text(self.doc_token, kid["block_id"], ln),
                )
        if n > len(kids):
            extra = lines[len(kids):]
            self._invoke(
                "append_paragraphs", ctx, cell_id,
                lambda extra=extra: _append_paragraphs(self.adapter, self.doc_token, cell_id, extra),
            )
        if len(kids) > n:
            self._invoke(
                "delete_children", ctx, cell_id,
                lambda: _delete_block_children(self.adapter, self.doc_token, cell_id, n, len(kids)),
            )
        return len(self.write_calls) - calls_before

    # -- main entry ---------------------------------------------------------
    def execute(self, plan: Any) -> WriteResult:
        res = WriteResult(
            dry_run=self.dry_run, doc_token=self.doc_token,
            started_at=self._clock(),
        )
        try:
            pd = _plan_dict(plan)
        except Exception as exc:  # noqa: BLE001
            res.status = "invalid_plan"
            res.issues = [_issue("invalid_plan", "doc", str(exc))]
            return self._finalize(res, pd=None)

        res.plan_sha256 = pd.get("plan_sha256") or ""
        # ---- plan integrity / executability ---------------------------------
        if pd.get("schema") != DOC_WRITER_PLAN_SCHEMA:
            res.status = "invalid_plan"
            res.issues = [_issue("invalid_plan_schema", "doc", f"unexpected plan schema {pd.get('schema')!r}")]
            return self._finalize(res, pd)
        recomputed = _sha256({k: v for k, v in pd.items() if k != "plan_sha256"})
        if pd.get("plan_sha256") and recomputed != pd.get("plan_sha256"):
            res.status = "plan_integrity_failed"
            res.issues = [_issue("plan_sha256_mismatch", "doc",
                                 "计划内容与 plan_sha256 不一致（计划被改动或序列化受损），拒绝写入")]
            return self._finalize(res, pd)
        if not pd.get("executable") or pd.get("status") != "ready":
            res.status = "plan_needs_review"
            res.issues = [{
                "code": "plan_not_executable", "scope": "doc",
                "message": f"计划状态为 {pd.get('status')!r}（存在 needs_review 项），按计划拒绝任何写入",
            }] + list(pd.get("needs_review") or [])
            return self._finalize(res, pd)
        if self.expected_schema is None:
            res.status = "schema_expected_missing"
            res.issues = [_issue("schema_expected_missing", "doc",
                                 "写前 SchemaGuard 需要 expected_schema（受保护文档表基线）；缺失时拒绝写入")]
            return self._finalize(res, pd)

        # ---- pre-write capture + SchemaGuard --------------------------------
        try:
            meta_before, blocks_before = self._fetch()
            actual_before = doc_schema_from_blocks(meta_before, blocks_before, self.doc_token)
        except Exception as exc:  # noqa: BLE001
            res.status = "read_failed"
            res.issues = [_issue("read_failed", "doc", f"写前读取文档失败：{exc}")]
            return self._finalize(res, pd)
        try:
            expected_cap = doc_only_capture(self.expected_schema)
            guard_before = compare_doc_schema(expected_cap, actual_before)
        except Exception as exc:  # noqa: BLE001
            res.status = "schema_guard_failed"
            res.issues = [_issue("schema_guard_error", "doc", f"SchemaGuard 比较失败：{exc}")]
            return self._finalize(res, pd)
        res.schema_guard = {"before": _guard_summary(guard_before, expected_cap, actual_before)}
        if guard_before.get("decision") != "pass":
            res.status = "schema_guard_failed"
            res.issues = [_issue(
                "schema_guard_failed", "doc",
                f"SchemaGuard 写前校验未通过（decision={guard_before.get('decision')}，"
                f"violations={len(guard_before.get('violations') or [])}，pending={len(guard_before.get('pending') or [])}），拒绝任何写入",
                violations=copy.deepcopy(guard_before.get("violations") or []),
                pending=copy.deepcopy(guard_before.get("pending") or []),
            )]
            return self._finalize(res, pd)
        res.protected_equal = True

        # ---- live diff against plan -----------------------------------------
        try:
            live_tables = _live_tables(blocks_before, self.doc_token)
        except Exception as exc:  # noqa: BLE001
            res.status = "read_failed"
            res.issues = [_issue("read_failed", "doc", f"写前解析文档表格失败：{exc}")]
            return self._finalize(res, pd)

        issues: list[dict[str, Any]] = []
        live_changes: list[dict[str, Any]] = []
        table_stats: dict[str, Any] = {}
        for t in pd.get("tables") or []:
            key = t.get("key")
            label = t.get("label")
            scope = "doc." + str(key)
            ts: dict[str, Any] = {
                "key": key, "label": label, "block_id": t.get("block_id"), "found": False,
                "rows": int(t.get("row_count") or 0), "cols": int(t.get("col_size") or 0),
                "checked_cells": int(t.get("checked_cells") or 0),
                "changed_cells": 0, "unchanged_cells": 0, "applied_cells": 0,
            }
            table_stats[str(key)] = ts
            if not t.get("found") or not t.get("block_id"):
                issues.append(_issue("target_table_missing", scope, f"计划中表「{label}」未定位，拒绝写入"))
                continue
            lt = live_tables.get(t.get("block_id"))
            if lt is None:
                issues.append(_issue("target_table_missing", scope,
                                     f"目标文档中找不到计划指定的表 block_id={t.get('block_id')}（表「{label}」）"))
                continue
            ts["found"] = True
            exp_header = normalize_header(t.get("header") or [])
            if lt["header"] != exp_header or int(t.get("col_size") or 0) != lt["col_size"]:
                issues.append(_issue(
                    "table_structure_changed", scope,
                    f"表「{label}」实时列头/列数与计划不一致",
                    block_id=t.get("block_id"), expected_header=exp_header, actual_header=lt["header"],
                    expected_cols=t.get("col_size"), actual_cols=lt["col_size"],
                ))
                continue
            exp_rows = [[str(x) for x in row] for row in (t.get("rows") or [])]
            base_rows = t.get("current_rows") or []
            actual_rows = [[str(x) for x in row] for row in lt["rows"][1:]]
            if len(actual_rows) != len(exp_rows):
                issues.append(_issue(
                    "data_row_count_changed", scope,
                    f"表「{label}」实时数据行数 {len(actual_rows)} 与计划 {len(exp_rows)} 不一致",
                    block_id=t.get("block_id"), expected=len(exp_rows), actual=len(actual_rows),
                ))
                continue
            cols_meta = t.get("columns") or []
            for r in range(len(exp_rows)):
                for c in range(len(exp_header)):
                    exp = exp_rows[r][c] if c < len(exp_rows[r]) else ""
                    live_text = actual_rows[r][c] if c < len(actual_rows[r]) else ""
                    if live_text == exp:
                        continue
                    baseline = None
                    if base_rows and r < len(base_rows) and c < len(base_rows[r]):
                        baseline = str(base_rows[r][c])
                    if baseline is not None and live_text != baseline:
                        issues.append(_issue(
                            "concurrent_edit", scope,
                            f"表「{label}」第{r + 1}数据行第{c + 1}列（{exp_header[c]}）在计划生成后已被改动，"
                            "当前值既不是计划基线也不是期望值；拒绝覆盖，请重建计划",
                            table=key, row=r + 1, col=c + 1, header=exp_header[c],
                            field=cols_meta[c].get("field") if c < len(cols_meta) else None,
                            baseline=baseline, live=live_text, expected=exp,
                        ))
                        continue
                    cell_id = lt["cell_ids"][(r + 1) * lt["col_size"] + c] if (r + 1) * lt["col_size"] + c < len(lt["cell_ids"]) else ""
                    kids = lt["cells_kids"].get(cell_id) or []
                    # preflight: every child must be text-like (never delete non-text content)
                    bad = [k for k in kids if not _kid_writable(k)]
                    if bad or not cell_id:
                        issues.append(_issue(
                            "cell_requires_non_text_edit", scope,
                            f"表「{label}」第{r + 1}数据行第{c + 1}列的目标单元格含非文本块或无法定位，拒绝写入",
                            table=key, row=r + 1, col=c + 1, header=exp_header[c],
                            non_text_children=[{"block_id": k["block_id"], "block_type": k["block_type"]} for k in bad],
                        ))
                        continue
                    live_changes.append({
                        "table": key, "table_block_id": t.get("block_id"), "label": label,
                        "row": r + 1, "sheet_row": r + 2, "col": c + 1,
                        "header": exp_header[c],
                        "field": cols_meta[c].get("field") if c < len(cols_meta) else None,
                        "cell_block_id": cell_id,
                        "old_text": live_text, "new_text": exp,
                        "old_len": len(live_text), "new_len": len(exp),
                        "old_children": copy.deepcopy(kids),
                    })
            sup = sum(1 for ch in live_changes if ch["table"] == key)
            ts["changed_cells"] = sup
            ts["unchanged_cells"] = max(0, int(ts["checked_cells"]) - sup)

        res.tables = table_stats
        res.changes = [_public_change(c) for c in live_changes]
        total_changed = len(live_changes)
        if issues:
            res.status = "needs_review"
            res.issues = issues
            return self._finalize(res, pd, changed=total_changed)

        # ---- dry run: pure diff preview, zero writes -----------------------
        if self.dry_run:
            res.no_op = total_changed == 0
            res.status = "dry_run_no_changes" if total_changed == 0 else "dry_run"
            res.ok = True
            return self._finalize(res, pd, changed=total_changed)

        # ---- build backup BEFORE any write ----------------------------------
        backup: dict[str, Any] = {
            "schema": DOC_WRITER_BACKUP_SCHEMA,
            "doc_token": self.doc_token,
            "plan_sha256": res.plan_sha256,
            "created_at": self._clock(),
            "cells": [],
        }
        for ch in live_changes:
            backup["cells"].append({
                "table": ch["table"], "table_block_id": ch["table_block_id"],
                "row": ch["row"], "sheet_row": ch["sheet_row"], "col": ch["col"],
                "header": ch["header"], "field": ch["field"],
                "cell_block_id": ch["cell_block_id"],
                "old_text": ch["old_text"], "new_text": ch["new_text"],
                "old_children": copy.deepcopy(ch["old_children"]),
            })
        res.backup = backup
        if self.backup_path:
            try:
                bp = Path(self.backup_path)
                bp.parent.mkdir(parents=True, exist_ok=True)
                bp.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")
                backup["path"] = str(bp)
            except OSError as exc:  # backup file write failure must not be silently ignored before writes
                res.status = "backup_failed"
                res.issues = [_issue("backup_write_failed", "doc", f"写前备份落盘失败：{exc}")]
                return self._finalize(res, pd, changed=total_changed)

        if total_changed == 0:
            # nothing to write -> no_op path with independent post verification
            res.no_op = True
            return self._verify_after(res, pd, expected_cap, meta_before, blocks_before,
                                      guard_before_already=True, expect_noop=True)

        # ---- forward writes -------------------------------------------------
        failure: dict[str, Any] | None = None
        for ch in live_changes:
            ctx = {"phase": "forward", "table": ch["table"], "row": ch["row"], "col": ch["col"],
                   "cell_block_id": ch["cell_block_id"]}
            try:
                self._write_cell_lines(ch["cell_block_id"], ch["old_children"], ch["new_text"], ctx)
            except Exception as exc:  # noqa: BLE001
                failure = {"stage": "write", "change": _public_change(ch), "error": _exc_dict(exc)}
                break
            res.applied.append(_public_change(ch))
            if ch["table"] in res.tables:
                res.tables[ch["table"]]["applied_cells"] += 1

        if failure is not None:
            res.failed = failure
            res.failure_stage = "write"
            res = self._compensate_and_finish(res, pd, backup, failure)
            return res

        # ---- post-write guard + readback ------------------------------------
        return self._verify_after(res, pd, expected_cap, meta_before, blocks_before,
                                  guard_before_already=True, expect_noop=False)

    # -- post-write verification ------------------------------------------
    def _verify_after(self, res: WriteResult, pd: Mapping[str, Any], expected_cap: Mapping[str, Any],
                      meta_before: Mapping[str, Any], blocks_before: list[Mapping[str, Any]],
                      *, guard_before_already: bool, expect_noop: bool) -> WriteResult:
        failure_stage: str | None = None
        try:
            meta_after, blocks_after = self._fetch()
            actual_after = doc_schema_from_blocks(meta_after, blocks_after, self.doc_token)
            guard_after = compare_doc_schema(expected_cap, actual_after)
            res.schema_guard["after"] = _guard_summary(guard_after, expected_cap, actual_after)
            before_summary = res.schema_guard.get("before") or {}
            res.protected_equal = bool(
                guard_before_already and guard_after.get("decision") == "pass"
                and before_summary.get("expected_fingerprint") == before_summary.get("actual_fingerprint")
                and guard_after.get("ok") and before_summary.get("actual_fingerprint") == (res.schema_guard["after"] or {}).get("actual_fingerprint")
            )
            res.full_fingerprint_equal = (
                before_summary.get("actual_full_fingerprint") == res.schema_guard["after"].get("actual_full_fingerprint")
            )
            readback_doc = doc_readback_from_blocks(meta_after, blocks_after, self.doc_token)
            rb = verify_doc_readback(pd, readback_doc)
            res.readback = rb
            if guard_after.get("decision") != "pass":
                failure_stage = "post_write_schema_guard"
                res.issues = [_issue(
                    "post_write_schema_mismatch", "doc",
                    f"写后 SchemaGuard 未通过（decision={guard_after.get('decision')}）",
                    violations=copy.deepcopy(guard_after.get("violations") or []),
                    pending=copy.deepcopy(guard_after.get("pending") or []),
                )]
            elif not rb.get("ok"):
                failure_stage = "readback_verify"
                res.issues = [_issue(
                    "readback_mismatch", "doc",
                    f"写后逐格回读仍有 {rb.get('mismatched_cells')} 个单元格与计划不一致",
                    mismatched_cells=rb.get("mismatched_cells"), diff=copy.deepcopy((rb.get("diff") or [])[:20]),
                )]
        except Exception as exc:  # noqa: BLE001
            failure_stage = "post_write_read"
            res.issues = [_issue("post_write_read_failed", "doc", f"写后回读/校验异常：{exc}")]
            rb = None

        if failure_stage is None:
            res.ok = True
            res.no_op = expect_noop
            res.status = "no_op" if expect_noop else "applied"
            return self._finalize(res, pd, changed=len(res.changes))

        # post-write verification failed -> restore from backup (honest failure)
        res.failed = {"stage": failure_stage, "issues": copy.deepcopy(res.issues)}
        res.failure_stage = failure_stage
        backup = res.backup or {"cells": []}
        return self._compensate_and_finish(res, pd, backup, res.failed)

    # -- compensation -------------------------------------------------------
    def _compensate_and_finish(self, res: WriteResult, pd: Mapping[str, Any],
                               backup: Mapping[str, Any], failure: Mapping[str, Any]) -> WriteResult:
        comp = self._compensate(backup)
        res.compensation = comp
        res.ok = False
        res.no_op = False
        res.status = "failed_compensated" if comp.get("verified") else "failed_compensation_incomplete"
        if not res.issues:
            res.issues = [_issue("write_failed", "doc", f"写入失败（stage={failure.get('stage')}）")]
        return self._finalize(res, pd, changed=len(res.changes))

    def _compensate(self, backup: Mapping[str, Any]) -> dict[str, Any]:
        cells = list(backup.get("cells") or [])
        restored: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for cell in reversed(cells):
            ident = {"table": cell.get("table"), "row": cell.get("row"), "col": cell.get("col"),
                     "header": cell.get("header"), "cell_block_id": cell.get("cell_block_id")}
            try:
                blocks = self._read_blocks()
                loc = _locate_cell(blocks, self.doc_token, str(cell.get("table_block_id")), int(cell["row"]), int(cell["col"]))
                if _cell_text_equal(loc["text"], cell.get("old_text")):
                    restored.append({**ident, "already_original": True})
                    continue
                ctx = {"phase": "compensation", "table": cell.get("table"), "row": cell.get("row"),
                       "col": cell.get("col"), "cell_block_id": loc["cell_block_id"]}
                self._write_cell_lines(loc["cell_block_id"], loc["kids"], str(cell.get("old_text") or ""), ctx)
                blocks2 = self._read_blocks()
                loc2 = _locate_cell(blocks2, self.doc_token, str(cell.get("table_block_id")), int(cell["row"]), int(cell["col"]))
                if _cell_text_equal(loc2["text"], cell.get("old_text")):
                    restored.append({**ident, "already_original": False})
                else:
                    failed.append({**ident, "reason": "restored_value_mismatch", "actual": loc2["text"]})
            except Exception as exc:  # noqa: BLE001
                failed.append({**ident, "reason": "restore_call_failed", "error": _exc_dict(exc)})
        # independent final readback of every backup cell
        remaining: list[dict[str, Any]] = []
        verified = False
        verify_error: str | None = None
        try:
            blocks = self._read_blocks()
            live = _live_tables(blocks, self.doc_token)
            for cell in cells:
                lt = live.get(str(cell.get("table_block_id")))
                ok_cell = False
                actual_text: str | None = None
                if lt is not None:
                    r, c = int(cell["row"]), int(cell["col"]) - 1
                    if 1 <= r < lt["row_size"] and 0 <= c < lt["col_size"]:
                        actual_text = lt["rows"][r][c] if c < len(lt["rows"][r]) else ""
                        ok_cell = _cell_text_equal(actual_text, cell.get("old_text"))
                if not ok_cell:
                    remaining.append({
                        "table": cell.get("table"), "row": cell.get("row"), "col": cell.get("col"),
                        "header": cell.get("header"), "expected_old": cell.get("old_text"), "actual": actual_text,
                    })
            verified = len(remaining) == 0
        except Exception as exc:  # noqa: BLE001
            verify_error = str(exc)
            verified = False
        out: dict[str, Any] = {
            "ok": verified,
            "attempted": len(cells),
            "restored": restored,
            "failed": failed,
            "remaining_mismatches": remaining,
            "verified": verified,
        }
        if verify_error:
            out["verify_error"] = verify_error
        return out

    # -- finalize stats -----------------------------------------------------
    def _finalize(self, res: WriteResult, pd: Mapping[str, Any] | None, changed: int | None = None) -> WriteResult:
        res.finished_at = self._clock()
        base: dict[str, Any] = {}
        if pd:
            s = pd.get("summary") or {}
            base = {
                "tables": int(s.get("located_tables") or 0),
                "data_rows": copy.deepcopy(s.get("data_rows") or {}),
                "checked_cells": int(s.get("checked_cells") or 0),
            }
        if changed is None:
            changed = sum(int((res.tables or {}).get(k, {}).get("changed_cells") or 0) for k in (res.tables or {}))
        written = len(res.applied)
        checks = list(self.write_calls)
        base.update({
            "changed_cells": int(changed),
            "unchanged_cells": max(0, int(base.get("checked_cells", 0)) - int(changed)),
            "cells_attempted": written + (1 if res.failed and res.failure_stage == "write" else 0),
            "cells_written": written,
            "cells_skipped": max(0, int(base.get("checked_cells", 0)) - int(changed)),
            "write_calls": len(checks),
            "write_calls_forward": sum(1 for c in checks if c.get("phase") == "forward"),
            "write_calls_compensation": sum(1 for c in checks if c.get("phase") == "compensation"),
            "write_calls_ok": sum(1 for c in checks if c.get("ok")),
            "write_calls_failed": sum(1 for c in checks if not c.get("ok")),
            "read_calls": self.read_calls,
            "no_op": bool(res.no_op),
        })
        # transparent per-table applied counts
        for key, ts in (res.tables or {}).items():
            if isinstance(ts, dict) and "applied_cells" not in ts:
                ts["applied_cells"] = 0
        res.stats = base
        res.write_calls = copy.deepcopy(checks)
        return res


def _kid_writable(k: Mapping[str, Any]) -> bool:
    """A cell child is writable in place only if it is a plain paragraph or a
    text-like block that carries text; anything else (image, file, ...) makes
    the cell needs_review."""
    bt = k.get("block_type")
    if bt == _PARAGRAPH:
        return True
    return bool(bt in _TEXTISH_TYPES and k.get("text"))


def _public_change(ch: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "table": ch.get("table"), "label": ch.get("label"),
        "table_block_id": ch.get("table_block_id"),
        "row": ch.get("row"), "sheet_row": ch.get("sheet_row"), "col": ch.get("col"),
        "header": ch.get("header"), "field": ch.get("field"),
        "cell_block_id": ch.get("cell_block_id"),
        "old_text": ch.get("old_text"), "new_text": ch.get("new_text"),
        "old_len": ch.get("old_len"), "new_len": ch.get("new_len"),
    }


def execute_doc_plan(
    adapter: Any,
    doc_token: str,
    plan: Any,
    expected_schema: Mapping[str, Any] | None,
    dry_run: bool = False,
    *,
    backup_path: str | Path | None = None,
) -> WriteResult:
    """Execute (or dry-run) a doc table plan against the live document.

    ``dry_run=True`` performs SchemaGuard + live diff only and reports the real
    cell differences with zero write calls.  Apply requires ``expected_schema``
    and refuses (zero writes) unless SchemaGuard passes before the write.
    """
    return DocTableWriter(
        adapter, doc_token, expected_schema, dry_run=dry_run, backup_path=backup_path,
    ).execute(plan)


def restore_from_backup(
    adapter: Any,
    doc_token: str,
    backup: Mapping[str, Any],
    *,
    expected_schema: Mapping[str, Any] | None = None,
    backup_file: str | Path | None = None,
) -> dict[str, Any]:
    """Restore old cell texts from a backup produced by :class:`DocTableWriter`.

    ``backup`` may be the backup dict itself (``{"cells": [...]}``) or a result
    dict containing ``{"backup": {...}}``.  When ``expected_schema`` is given
    the doc SchemaGuard is checked first and restoration is refused on failure.
    """
    if not isinstance(backup, Mapping):
        raise TypeError("backup must be a mapping")
    if "backup" in backup and isinstance(backup.get("backup"), Mapping) and "cells" not in backup:
        backup = backup["backup"]
    cells = list(backup.get("cells") or [])
    started = _now_iso()
    out: dict[str, Any] = {
        "schema": "flow-expert.doc-writer.restore-result/1.0",
        "ok": False, "status": "", "doc_token": doc_token,
        "started_at": started, "finished_at": None,
        "write_calls": [], "restored": [], "failed": [], "remaining_mismatches": [],
        "schema_guard": None,
    }
    writer = DocTableWriter(adapter, doc_token, expected_schema, dry_run=False)
    if expected_schema is not None:
        try:
            meta, blocks = writer._fetch()
            actual = doc_schema_from_blocks(meta, blocks, doc_token)
            expected_cap = doc_only_capture(expected_schema)
            g = compare_doc_schema(expected_cap, actual)
            out["schema_guard"] = _guard_summary(g, expected_cap, actual)
            if g.get("decision") != "pass":
                out["status"] = "schema_guard_failed"
                out["finished_at"] = _now_iso()
                return out
        except Exception as exc:  # noqa: BLE001
            out["status"] = "schema_guard_error"
            out["error"] = _exc_dict(exc)
            out["finished_at"] = _now_iso()
            return out
    try:
        for cell in reversed(cells):
            ident = {"table": cell.get("table"), "row": cell.get("row"), "col": cell.get("col"),
                     "header": cell.get("header"), "cell_block_id": cell.get("cell_block_id")}
            try:
                blocks = writer._read_blocks()
                loc = _locate_cell(blocks, doc_token, str(cell.get("table_block_id")), int(cell["row"]), int(cell["col"]))
                if _cell_text_equal(loc["text"], cell.get("old_text")):
                    out["restored"].append({**ident, "already_original": True})
                    continue
                ctx = {"phase": "restore", "table": cell.get("table"), "row": cell.get("row"),
                       "col": cell.get("col"), "cell_block_id": loc["cell_block_id"]}
                writer._write_cell_lines(loc["cell_block_id"], loc["kids"], str(cell.get("old_text") or ""), ctx)
                out["restored"].append({**ident, "already_original": False})
            except Exception as exc:  # noqa: BLE001
                out["failed"].append({**ident, "error": _exc_dict(exc)})
        blocks = writer._read_blocks()
        live = _live_tables(blocks, doc_token)
        remaining = []
        for cell in cells:
            lt = live.get(str(cell.get("table_block_id")))
            ok_cell = False
            actual_text = None
            if lt is not None:
                r, c = int(cell["row"]), int(cell["col"]) - 1
                if 1 <= r < lt["row_size"] and 0 <= c < lt["col_size"]:
                    actual_text = lt["rows"][r][c] if c < len(lt["rows"][r]) else ""
                    ok_cell = _cell_text_equal(actual_text, cell.get("old_text"))
            if not ok_cell:
                remaining.append({"table": cell.get("table"), "row": cell.get("row"), "col": cell.get("col"),
                                  "expected_old": cell.get("old_text"), "actual": actual_text})
        out["remaining_mismatches"] = remaining
        out["ok"] = len(remaining) == 0
        out["status"] = "restored" if out["ok"] else "restore_incomplete"
    except Exception as exc:  # noqa: BLE001
        out["status"] = "restore_incomplete"
        out["error"] = _exc_dict(exc)
    out["write_calls"] = copy.deepcopy(writer.write_calls)
    out["finished_at"] = _now_iso()
    if backup_file:
        out["backup_file"] = str(backup_file)
    return out


# ---------------------------------------------------------------------------
# Round17 UAT-R01/R02/R03/R04/R09: document presentation normalization entry
# (single product implementation lives in flow_expert_core.doc_render)
# ---------------------------------------------------------------------------

def normalize_document_presentation(adapter: Any, doc_token: str, **kwargs: Any) -> dict[str, Any]:
    """Product entry: normalize visible document presentation after authoring / refresh."""
    from . import doc_render
    return doc_render.normalize_document_presentation(adapter, doc_token, **kwargs)


def patch_reference_links(adapter: Any, doc_token: str, **kwargs: Any) -> dict[str, Any]:
    """Product entry: UAT-R01 bullet hyperlink rewrite (3.1 / 7.1)."""
    from . import doc_render
    return doc_render.patch_reference_links(adapter, doc_token, **kwargs)


def audit_document_presentation(content_xml: str, **kwargs: Any) -> dict[str, Any]:
    """Product entry: audit DocxXML against UAT-R01/R02/R03/R04/R09."""
    from . import doc_render
    return doc_render.audit_doc_presentation(content_xml, **kwargs)
