"""SchemaGuard v2: protected online schema capture / compare / gate (R0-04 slice).

Protected schema configuration (must not change through content projection):
  * document: protected table count/order, column count, header row, header merges;
  * support sheet: tab names/order/index/hidden, grid column count, header row
    (trailing empty trimmed), data-validation (DV) type/ranges/options, frozen
    rows/columns, fixed-region merges, column widths *when readable*.

Schema vs content rules
-----------------------
* Row counts / cell values / doc-table data rows are content, not schema.
* Grid rows may grow with content; only shrinking below the baseline is a
  violation (``compare_grid_rows="shrink_only"`` default).
* Merges: on tabs listed in ``SchemaPolicy.data_area_tabs`` merges starting at or
  below ``data_start_row`` are *data-area merges*.  They depend on the projected
  rows and are recorded separately.  They are NOT accepted as a config change
  and NOT silently ignored: if they differ from the baseline they raise a
  ``needs_review`` pending item, unless the caller supplies the Projector's
  expected data merges (``projection={tab_title: [[r1,c1,r2,c2], ...]})`` and
  they match.  All other merges (header region, fixed tabs such as 「文件说明」)
  are protected config.
* Column widths: the public Feishu Open API exposes no GET for column widths
  (probed 2026-12-18: HTTP 404).  Capture stores
  ``column_widths={"status": "unreadable", ...}``; comparison reports them under
  ``unreadable`` and only blocks when the policy requires readable widths or when
  an expected baseline recorded readable widths.  Fake/injected adapters can
  return ``{"status": "ok", "widths": [...]}`` and width changes are then
  compared and reported as violations.
* Old baseline snapshots (``schema_baseline`` in employee baseline.json) lack
  frozen/merges/hidden/header-merge records; ``schema_from_legacy_baseline``
  marks them ``unrecorded`` and compare emits ``needs_review`` pending items —
  never a silent pass.

This module performs no writes.  It only calls read methods of the adapter.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .feishu_online import FeishuOnlineError, block_text, blocks_by_id

__all__ = [
    "CAPTURE_SCHEMA",
    "RESULT_SCHEMA",
    "SchemaPolicy",
    "SchemaGuardError",
    "clean_cell",
    "norm_text",
    "col_letter",
    "col_index",
    "parse_a1_range",
    "normalize_range_str",
    "normalize_merges",
    "normalize_dv",
    "normalize_header",
    "dv_lookup",
    "parse_doc_tables",
    "capture_schema",
    "schema_from_legacy_baseline",
    "protected_view",
    "protected_fingerprint",
    "full_fingerprint",
    "compare_schema",
    "guard_or_raise",
]

CAPTURE_SCHEMA = "flow-expert.schema-guard.capture/2.0"
RESULT_SCHEMA = "flow-expert.schema-guard.result/2.0"


# ---------------------------------------------------------------------------
# Basic normalization helpers
# ---------------------------------------------------------------------------


def clean_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", clean_cell(value)).strip()


def col_letter(n: int) -> str:
    if n < 1:
        raise ValueError(f"column index must be >= 1, got {n}")
    s = ""
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def col_index(letters: str) -> int:
    n = 0
    for ch in str(letters).upper():
        if not ("A" <= ch <= "Z"):
            raise ValueError(f"invalid column letters: {letters!r}")
        n = n * 26 + (ord(ch) - 64)
    if n < 1:
        raise ValueError(f"invalid column letters: {letters!r}")
    return n


_RANGE_RE = re.compile(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$")


def parse_a1_range(rng: str) -> dict[str, Any]:
    """Parse A1 range (optional sheet prefix / $) into canonical 1-based bounds."""
    if not isinstance(rng, str):
        raise ValueError(f"range must be str, got {type(rng).__name__}")
    s = rng.strip().strip("'")
    if "!" in s:
        s = s.rsplit("!", 1)[1]
    s = s.replace("$", "").strip().upper()
    m = _RANGE_RE.fullmatch(s)
    if not m:
        raise ValueError(f"invalid A1 range: {rng!r}")
    c1, r1 = col_index(m.group(1)), int(m.group(2))
    if m.group(3):
        c2, r2 = col_index(m.group(3)), int(m.group(4))
    else:
        c2, r2 = c1, r1
    if c1 > c2:
        c1, c2 = c2, c1
    if r1 > r2:
        r1, r2 = r2, r1
    return {"r1": r1, "c1": c1, "r2": r2, "c2": c2, "a1": f"{col_letter(c1)}{r1}:{col_letter(c2)}{r2}"}


def normalize_range_str(rng: str) -> str:
    try:
        return parse_a1_range(rng)["a1"]
    except ValueError:
        return str(rng).strip().upper()


def normalize_merges(merges: Iterable[Any] | None) -> list[list[int]]:
    """Normalize merged regions to sorted 0-based inclusive [r1,c1,r2,c2] lists."""
    out: set[tuple[int, int, int, int]] = set()
    for m in merges or []:
        try:
            if isinstance(m, Mapping):
                r1 = int(m.get("start_row_index"))
                c1 = int(m.get("start_column_index"))
                r2 = int(m.get("end_row_index"))
                c2 = int(m.get("end_column_index"))
            else:
                vals = list(m)
                if len(vals) != 4:
                    continue
                r1, c1, r2, c2 = (int(x) for x in vals)
        except (TypeError, ValueError):
            continue
        if r1 > r2:
            r1, r2 = r2, r1
        if c1 > c2:
            c1, c2 = c2, c1
        out.add((r1, c1, r2, c2))
    return [list(x) for x in sorted(out)]


def normalize_header(values: Iterable[Any] | None) -> list[str]:
    out = [norm_text(v) for v in (values or [])]
    while out and out[-1] == "":
        out.pop()
    return out


def normalize_dv(raw: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize DV entries to [{type, ranges (canonical sorted), options (sorted)}].

    Only semantic validation config is kept: API styling options such as
    colour maps / highlight flags are not schema.  For list DVs ``options`` is
    the sorted set of ``conditionValues``; other DV types have ``options=[]``.
    """
    out: list[dict[str, Any]] = []
    for d in raw or []:
        if not isinstance(d, Mapping):
            continue
        dtype = str(d.get("dataValidationType") or d.get("type") or "")
        if not dtype and ("ERROR" in d or "error" in d):
            continue
        if "conditionValues" in d:
            vals = d.get("conditionValues")
        else:
            vals = d.get("options")
        if isinstance(vals, list):
            options = sorted(str(v) for v in vals if v is not None)
        else:
            options = []
        ranges = sorted({normalize_range_str(str(rng)) for rng in (d.get("ranges") or [])})
        out.append({"type": dtype, "ranges": ranges, "options": options})
    out.sort(key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
    return out


def dv_lookup(dvs: Iterable[Mapping[str, Any]] | None, col: int, row: int) -> dict[str, Any] | None:
    """Return the list-DV covering a 1-based (col,row) cell, or None."""
    for d in dvs or []:
        if str(d.get("type", "")).lower() != "list":
            continue
        for rng in d.get("ranges") or []:
            try:
                p = parse_a1_range(str(rng))
            except ValueError:
                continue
            if p["c1"] <= col <= p["c2"] and p["r1"] <= row <= p["r2"]:
                return {"type": "list", "options": list(d.get("options") or []), "range": str(rng)}
    return None


def _dv_columns(d: Mapping[str, Any]) -> list[str]:
    letters: set[str] = set()
    for rng in d.get("ranges") or []:
        try:
            p = parse_a1_range(str(rng))
        except ValueError:
            continue
        for c in range(p["c1"], p["c2"] + 1):
            letters.add(col_letter(c))
    return sorted(letters, key=lambda x: (len(x), x))


def _num_eq(a: Any, b: Any) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return a == b


def _sha(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Policy / result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SchemaPolicy:
    """Capture/compare policy.

    data_area_tabs: tab titles whose merges starting at/after data_start_row are
    content-dependent (must be confirmed by projection).  Empty = strictest
    (all merges protected).  Template-specific names come from configuration,
    never hardcoded here.
    """

    data_area_tabs: tuple[str, ...] = ()
    data_start_row: int = 2
    dv_max_rows: int = 1000
    require_column_widths: bool = False
    compare_grid_rows: str = "shrink_only"  # ignore | shrink_only | strict

    def to_dict(self) -> dict[str, Any]:
        return {
            "data_area_tabs": list(self.data_area_tabs),
            "data_start_row": self.data_start_row,
            "dv_max_rows": self.dv_max_rows,
            "require_column_widths": self.require_column_widths,
            "compare_grid_rows": self.compare_grid_rows,
        }


class SchemaGuardError(RuntimeError):
    """Raised by guard_or_raise when decision is reject or needs_review."""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        parts: list[str] = []
        for v in result.get("violations", [])[:3]:
            parts.append("VIOLATION " + str(v.get("type")) + ": " + str(v.get("message")))
        for p in result.get("pending", [])[:3]:
            parts.append("PENDING " + str(p.get("type")) + ": " + str(p.get("message")))
        super().__init__(
            f"SchemaGuard {result.get('decision')}: {len(result.get('violations', []))} violation(s), "
            f"{len(result.get('pending', []))} pending; " + " | ".join(parts)
        )

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.result)


# ---------------------------------------------------------------------------
# Doc block table parsing
# ---------------------------------------------------------------------------


def _root_block(blocks: list[Mapping[str, Any]], doc_token: str) -> Mapping[str, Any]:
    B = blocks_by_id(blocks)
    root = B.get(doc_token)
    if root is None:
        root = next((b for b in blocks if isinstance(b, Mapping) and b.get("block_type") == 1), None)
    if root is None:
        raise FeishuOnlineError(
            "document root block not found in blocks list",
            stage="protocol", reason="doc_root_missing",
            hint="核对 docx blocks 分页是否完整、doc_token 与根 block_id 是否一致",
        )
    return root


def parse_doc_tables(blocks: list[Mapping[str, Any]], doc_token: str) -> list[dict[str, Any]]:
    """Parse root-level docx tables in document order with full row values.

    Returns [{index, root_pos, block_id, row_size, col_size, header,
              header_merges, rows}].  Content lives in ``rows``; schema capture
    drops rows and keeps header/cols/header_merges only.
    """
    B = blocks_by_id(blocks)
    root = _root_block(blocks, doc_token)
    tables: list[dict[str, Any]] = []
    for root_pos, child_id in enumerate(root.get("children") or []):
        b = B.get(child_id) or {}
        if b.get("block_type") != 31:
            continue
        tb = b.get("table") or {}
        pr = tb.get("property") or {}
        rs = int(pr.get("row_size") or 0)
        cs = int(pr.get("column_size") or 0)
        cells = tb.get("cells") or []

        def cell_text(ci: int) -> str:
            cb = B.get(cells[ci]) or {}
            return "\n".join(block_text(B.get(k) or {}) for k in (cb.get("children") or []))

        rows: list[list[str]] = []
        for r in range(rs):
            row: list[str] = []
            for c in range(cs):
                idx = r * cs + c
                row.append(clean_cell(cell_text(idx)) if idx < len(cells) else "")
            rows.append(row)
        mi = pr.get("merge_info") or []
        header_merges: set[tuple[int, int, int, int]] = set()
        for c in range(cs):
            if c >= len(mi) or not isinstance(mi[c], Mapping):
                continue
            row_span = int(mi[c].get("row_span") or 1)
            col_span = int(mi[c].get("col_span") or 1)
            if row_span > 1 or col_span > 1:
                header_merges.add((0, c, min(rs - 1, row_span - 1) if rs else 0, min(cs - 1, c + col_span - 1)))
        tables.append({
            "index": len(tables),
            "root_pos": root_pos,
            "block_id": child_id,
            "row_size": rs,
            "col_size": cs,
            "header": normalize_header(rows[0] if rows else []),
            "header_merges": [list(x) for x in sorted(header_merges)],
            "rows": rows,
        })
    return tables


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def _normalize_width_result(res: Any, grid_cols: int) -> dict[str, Any]:
    if not isinstance(res, Mapping):
        return {"status": "unreadable", "reason": "invalid_widths_payload"}
    status = res.get("status")
    if status == "unreadable":
        out = {"status": "unreadable", "reason": str(res.get("reason") or "unreadable")}
        for key in ("detail", "hint"):
            if res.get(key):
                out[key] = str(res.get(key))[:300]
        return out
    if status != "ok":
        return {"status": "unreadable", "reason": f"unknown_width_status:{status}"}
    widths = res.get("widths")
    vals: list[Any]
    if isinstance(widths, Mapping):
        vals = []
        for i in range(1, grid_cols + 1):
            if str(i) in widths:
                vals.append(widths[str(i)])
            elif col_letter(i) in widths:
                vals.append(widths[col_letter(i)])
            elif i in widths:  # type: ignore[operator]
                vals.append(widths[i])  # type: ignore[index]
            else:
                return {"status": "unreadable", "reason": "widths_incomplete", "hint": f"缺少第{i}列列宽"}
    elif isinstance(widths, list):
        vals = list(widths)
    else:
        return {"status": "unreadable", "reason": "invalid_widths_payload"}
    if grid_cols and len(vals) != grid_cols:
        return {"status": "unreadable", "reason": "widths_length_mismatch", "hint": f"列宽数 {len(vals)} != grid 列数 {grid_cols}"}
    norm: list[Any] = []
    for w in vals:
        if isinstance(w, bool) or not isinstance(w, (int, float)):
            return {"status": "unreadable", "reason": "invalid_width_value"}
        norm.append(int(w) if float(w).is_integer() else float(w))
    return {"status": "ok", "widths": norm}


def capture_schema(
    adapter: Any,
    doc_token: str,
    support_token: str,
    *,
    policy: SchemaPolicy | None = None,
) -> dict[str, Any]:
    """Capture protected schema configuration (no content values stored)."""
    if not doc_token or not support_token:
        raise FeishuOnlineError(
            "doc_token and support_token are required", stage="argument", reason="missing_token",
            hint="传入文档与支撑表 token",
        )
    pol = policy or SchemaPolicy()
    data_tabs = set(pol.data_area_tabs)
    data_start0 = max(0, int(pol.data_start_row) - 1)

    # ---- document --------------------------------------------------------
    meta = adapter.get_doc_meta(doc_token) or {}
    blocks = adapter.list_doc_blocks(doc_token)
    parsed_tables = parse_doc_tables(blocks, doc_token)
    doc_tables = []
    for t in parsed_tables:
        doc_tables.append({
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
    headings = [norm_text(block_text(B.get(c))) for c in child_ids if (B.get(c) or {}).get("block_type") in range(3, 12)]
    image_tokens = sorted(
        str((b.get("image") or {}).get("token") or "") for b in blocks
        if isinstance(b, Mapping) and b.get("block_type") == 27
    )
    text_concat = "\n".join(block_text(b) for b in blocks if isinstance(b, Mapping))
    doc = {
        "token": doc_token,
        "revision": meta.get("revision_id"),
        "title": meta.get("title") or "",
        "tables": doc_tables,
        "structure": {
            "block_count": len(blocks),
            "root_block_types": root_types,
            "headings": headings,
            "image_block_count": len(image_tokens),
            "board_block_count": sum(1 for b in blocks if b.get("block_type") == 43),
        },
        # Body/image fingerprints are informational only: document text/image
        # slots are content projection targets, not protected schema config.
        "content_fingerprint": {
            "text_sha256": _sha(text_concat),
            "image_tokens_sha256": _sha(image_tokens),
            "image_count": len(image_tokens),
            "note": "informational only; doc body text/image content is not part of protected schema compare",
        },
    }

    # ---- support sheet ---------------------------------------------------
    sheets_raw = adapter.get_sheets(support_token) or []
    indexed = list(enumerate(sheets_raw))
    indexed.sort(key=lambda pair: (pair[1].get("index") if isinstance(pair[1].get("index"), int) else 10**6, pair[0]))
    tabs: list[dict[str, Any]] = []
    for _pos, s in indexed:
        sid = str(s.get("sheet_id") or "")
        title = str(s.get("title") or "")
        gp = s.get("grid_properties") or {}
        grid_cols = int(gp.get("column_count") or 0)
        grid_rows = int(gp.get("row_count") or 0)
        frozen_rows = gp.get("frozen_row_count")
        frozen_cols = gp.get("frozen_column_count")
        frozen_rows = int(frozen_rows) if frozen_rows is not None else None
        frozen_cols = int(frozen_cols) if frozen_cols is not None else None

        header: list[str] = []
        if grid_cols > 0 and sid:
            vals = adapter.get_values(support_token, sid, f"A1:{col_letter(grid_cols)}1") or []
            raw_hdr = list(vals[0]) if vals else []
            padded = (raw_hdr + [""] * grid_cols)[:grid_cols]
            header = normalize_header(padded)

        dv_cap = max(1, int(pol.dv_max_rows))
        dv_range = f"A1:{col_letter(max(grid_cols, 1))}{min(max(grid_rows, 1), dv_cap)}"
        dv: list[dict[str, Any]] = []
        if not sid:
            dv_status: dict[str, Any] = {"status": "unreadable", "reason": "missing_sheet_id"}
        else:
            try:
                raw_dv = adapter.get_data_validations(support_token, sid, dv_range)
                dv = normalize_dv(raw_dv)
                dv_status = {"status": "ok", "range": dv_range, "capped": bool(grid_rows > dv_cap)}
            except FeishuOnlineError as exc:
                dv_status = {
                    "status": "unreadable", "reason": exc.reason, "stage": exc.stage,
                    "message": str(exc)[:300], "hint": exc.hint,
                }
            except Exception as exc:  # noqa: BLE001 - captured as unreadable, never hidden
                dv_status = {"status": "unreadable", "reason": "exception", "message": str(exc)[:200]}

        _merges_raw = s.get("merges")
        if not _merges_raw and sid:
            _gm = getattr(adapter, "get_sheet_merges", None)
            if _gm is not None:
                try:
                    _merges_raw = _gm(support_token, sid)
                except Exception:
                    _merges_raw = s.get("merges") or []
        all_merges = normalize_merges(_merges_raw or [])
        if title in data_tabs:
            config_merges = [m for m in all_merges if m[0] < data_start0]
            data_merges: list[list[int]] | None = [m for m in all_merges if m[0] >= data_start0]
        else:
            config_merges = all_merges
            data_merges = []

        widths: dict[str, Any]
        fn = getattr(adapter, "get_column_widths", None)
        if fn is None:
            widths = {"status": "unreadable", "reason": "adapter_has_no_width_reader"}
        else:
            try:
                widths = _normalize_width_result(fn(support_token, sid), grid_cols)
            except FeishuOnlineError as exc:
                widths = {"status": "unreadable", "reason": exc.reason, "stage": exc.stage, "hint": exc.hint}
            except Exception as exc:  # noqa: BLE001
                widths = {"status": "unreadable", "reason": "exception", "message": str(exc)[:200]}

        tabs.append({
            "title": title,
            "index": s.get("index"),
            "sheet_id": sid,
            "hidden": bool(s.get("hidden", False)),
            "grid_rows": grid_rows,
            "grid_cols": grid_cols,
            "frozen_rows": frozen_rows,
            "frozen_cols": frozen_cols,
            "header": header,
            "dv": dv,
            "dv_status": dv_status,
            "merges": {"config": config_merges, "data_area": data_merges},
            "column_widths": widths,
            "data_area": title in data_tabs,
        })

    capture: dict[str, Any] = {
        "schema": CAPTURE_SCHEMA,
        "captured_at": _now_iso(),
        "doc_token": doc_token,
        "support_token": support_token,
        "doc": doc,
        "support": {"tabs": tabs, "tab_titles": [t["title"] for t in tabs]},
        "policy": pol.to_dict(),
    }
    capture["fingerprint"] = protected_fingerprint(capture)
    capture["full_fingerprint"] = full_fingerprint(capture)
    return capture


def schema_from_legacy_baseline(
    schema_baseline: Mapping[str, Any],
    *,
    policy: SchemaPolicy | None = None,
) -> dict[str, Any]:
    """Convert legacy baseline.schema_baseline into a capture-shaped expectation.

    New v2 fields that the legacy snapshot never recorded are marked
    ``unrecorded`` so compare_schema emits needs_review instead of passing them.
    """
    pol = policy or SchemaPolicy()
    data_tabs = set(pol.data_area_tabs)
    sb = schema_baseline or {}
    doc_tables = []
    for i, t in enumerate(sb.get("doc_tables") or []):
        header = normalize_header(t.get("header") or [])
        doc_tables.append({
            "index": i,
            "block_id": None,
            "cols": int(t.get("cols") or len(header)),
            "row_count": None,
            "header": header,
            "header_merges": None,
        })
    tabs = []
    for i, t in enumerate((sb.get("support") or {}).get("tabs") or []):
        header = normalize_header(t.get("header") or [])
        raw_dv = t.get("dv") or []
        legacy_dv_error = any(isinstance(d, Mapping) and ("ERROR" in d or "error" in d) and not d.get("type") for d in raw_dv)
        tabs.append({
            "title": str(t.get("title") or ""),
            "index": t.get("index", i),
            "sheet_id": None,
            "hidden": None,
            "grid_rows": None,
            "grid_cols": int(t.get("grid_cols") or len(header)),
            "frozen_rows": None,
            "frozen_cols": None,
            "header": header,
            "dv": [] if legacy_dv_error else normalize_dv(raw_dv),
            "dv_status": {"status": "unreadable", "reason": "legacy_dv_error"} if legacy_dv_error else {"status": "ok"},
            "merges": {"config": None, "data_area": None},
            "column_widths": {"status": "unrecorded"},
            "data_area": str(t.get("title") or "") in data_tabs,
        })
    return {
        "schema": CAPTURE_SCHEMA,
        "captured_at": None,
        "legacy": True,
        "unrecorded_fields": [
            "doc.header_merges", "support.hidden", "support.grid_rows", "support.frozen",
            "support.merges", "support.column_widths",
        ],
        "doc": {"token": None, "revision": None, "title": "", "tables": doc_tables,
                "structure": {"block_count": None, "root_block_types": None, "headings": None,
                              "image_block_count": None, "board_block_count": None}},
        "support": {"tabs": tabs, "tab_titles": [t["title"] for t in tabs]},
        "policy": pol.to_dict(),
        "fingerprint": None,
    }


# ---------------------------------------------------------------------------
# Fingerprints
# ---------------------------------------------------------------------------


def protected_view(capture: Mapping[str, Any]) -> dict[str, Any]:
    """Protected config subset used for the schema fingerprint (v2 captures)."""
    doc = capture.get("doc") or {}
    tabs = (capture.get("support") or {}).get("tabs") or []
    return {
        "doc": {
            "tables": [
                {"cols": t.get("cols"), "header": t.get("header"), "header_merges": t.get("header_merges")}
                for t in doc.get("tables") or []
            ]
        },
        "support": {
            "tabs": [
                {
                    "title": t.get("title"),
                    "index": t.get("index"),
                    "hidden": t.get("hidden"),
                    "grid_cols": t.get("grid_cols"),
                    "header": t.get("header"),
                    "dv": t.get("dv"),
                    "dv_status": {k: v for k, v in (t.get("dv_status") or {}).items() if k in ("status", "reason")},
                    "frozen_rows": t.get("frozen_rows"),
                    "frozen_cols": t.get("frozen_cols"),
                    "merges_config": (t.get("merges") or {}).get("config"),
                    "column_widths": t.get("column_widths"),
                }
                for t in tabs
            ]
        },
    }


def protected_fingerprint(capture: Mapping[str, Any]) -> str:
    return _sha(protected_view(capture))


def full_fingerprint(capture: Mapping[str, Any]) -> str:
    doc = capture.get("doc") or {}
    tabs = (capture.get("support") or {}).get("tabs") or []
    view = protected_view(capture)
    view["doc"]["row_counts"] = [t.get("row_count") for t in doc.get("tables") or []]
    view["support"]["tabs"] = [
        {**tab, "grid_rows": t.get("grid_rows"),
         "merges_data_area": (t.get("merges") or {}).get("data_area")}
        for tab, t in zip(view["support"]["tabs"], tabs)
    ]
    return _sha(view)


# ---------------------------------------------------------------------------
# Compare
# ---------------------------------------------------------------------------


def _ensure_capture(obj: Mapping[str, Any], policy: SchemaPolicy | None = None) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise TypeError(f"schema must be a mapping, got {type(obj).__name__}")
    if "doc" in obj and "support" in obj:
        return obj
    if "schema_baseline" in obj and isinstance(obj["schema_baseline"], Mapping):
        obj = obj["schema_baseline"]
    if "doc_tables" in obj or "tabs" in (obj.get("support") or {}):
        return schema_from_legacy_baseline(obj, policy=policy)
    raise ValueError("unrecognized schema object: expected capture v2 or legacy schema_baseline")


def _norm_capture(obj: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-normalized view so foreign/fake captures compare consistently."""
    out = copy.deepcopy(dict(obj))
    out["doc"] = out.get("doc") or {}
    dtables = []
    for i, t in enumerate(out["doc"].get("tables") or []):
        dt = dict(t)
        dt["header"] = normalize_header(dt.get("header") or [])
        dt["cols"] = int(dt.get("cols") or len(dt["header"]))
        if dt.get("header_merges") is not None:
            dt["header_merges"] = normalize_merges(dt["header_merges"])
        dtables.append(dt)
    out["doc"]["tables"] = dtables
    tabs = []
    for t in (out.get("support") or {}).get("tabs") or []:
        tab = dict(t)
        tab["header"] = normalize_header(tab.get("header") or [])
        if tab.get("dv_status") is None:
            tab["dv_status"] = {"status": "ok"}
        if tab.get("dv_status", {}).get("status") == "ok":
            tab["dv"] = normalize_dv(tab.get("dv") or [])
        merges = tab.get("merges") or {}
        tab["merges"] = {
            "config": normalize_merges(merges.get("config")) if merges.get("config") is not None else None,
            "data_area": normalize_merges(merges.get("data_area")) if merges.get("data_area") is not None else None,
        }
        tab.setdefault("column_widths", {"status": "unrecorded"})
        tab.setdefault("hidden", None)
        tab.setdefault("grid_rows", None)
        tab.setdefault("index", None)
        tab.setdefault("frozen_rows", None)
        tab.setdefault("frozen_cols", None)
        tabs.append(tab)
    out["support"] = {"tabs": tabs, "tab_titles": [t.get("title") for t in tabs]}
    return out


def compare_schema(
    expected: Mapping[str, Any],
    actual: Mapping[str, Any],
    *,
    policy: SchemaPolicy | None = None,
    projection: Mapping[str, Iterable[Any]] | None = None,
) -> dict[str, Any]:
    """Compare expected protected schema with actual capture.

    Returns a structured result: ok (only when decision=="pass"), decision
    (pass|needs_review|reject), violations (hard red), pending (needs review),
    unreadable, verified, coverage.
    """
    pol = policy or SchemaPolicy()
    exp_raw = _ensure_capture(expected, policy=pol)
    act_raw = _ensure_capture(actual, policy=pol)
    exp = _norm_capture(exp_raw)
    act = _norm_capture(act_raw)

    violations: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    unreadable: list[dict[str, Any]] = []
    verified: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []

    def add_violation(vtype: str, message: str, *, sheet: str | None = None, table: Any = None,
                      column: Any = None, expected: Any = None, actual: Any = None, **extra: Any) -> None:
        item = {"type": vtype, "message": message, "sheet": sheet, "table": table,
                "column": column, "expected": expected, "actual": actual}
        item.update(extra)
        violations.append(item)

    def add_pending(ptype: str, message: str, **extra: Any) -> None:
        item = {"type": ptype, "message": message}
        item.update(extra)
        pending.append(item)

    # ---- expected snapshot did not record v2 fields ----------------------
    for field in exp_raw.get("unrecorded_fields") or []:
        add_pending(
            "expected_unrecorded",
            f"期望基线（旧快照）未记录 {field}，无法据此确认该项未变；不计为违规但需复核/补基线",
            field=field,
        )
    # capture policies must agree on which tabs treat merges as data-area
    epol = exp_raw.get("policy") if isinstance(exp_raw.get("policy"), Mapping) else {}
    apol = act_raw.get("policy") if isinstance(act_raw.get("policy"), Mapping) else {}
    if sorted(epol.get("data_area_tabs") or []) != sorted(apol.get("data_area_tabs") or []):
        add_pending(
            "policy_mismatch",
            "期望与实际 capture 的 data_area_tabs 策略不一致，数据区合并分类可能不可比；请用同一 SchemaPolicy 重新捕获",
            expected=sorted(epol.get("data_area_tabs") or []), actual=sorted(apol.get("data_area_tabs") or []),
        )

    # ---- doc tables ------------------------------------------------------
    edoc = exp.get("doc") or {}
    adoc = act.get("doc") or {}
    etables = edoc.get("tables") or []
    atables = adoc.get("tables") or []
    if len(etables) != len(atables):
        add_violation(
            "doc_table_count",
            f"受保护文档表格数量变化: {len(etables)} -> {len(atables)}（受保护结构禁止修改）",
            expected=len(etables), actual=len(atables), field="doc.tables",
        )
    for i in range(min(len(etables), len(atables))):
        e, a = etables[i], atables[i]
        label = "/".join((e.get("header") or [])[:2]) or f"表#{i + 1}"
        table_ref = {"index": i + 1, "block_id": e.get("block_id") or a.get("block_id"), "label": label}
        if int(e.get("cols") or 0) != int(a.get("cols") or 0):
            add_violation(
                "doc_table_cols",
                f"受保护文档表#{i + 1}（{label}）列数变化: {e.get('cols')} -> {a.get('cols')}",
                table=table_ref, expected=e.get("cols"), actual=a.get("cols"), field="cols",
            )
        eh, ah = e["header"], a["header"]
        if eh != ah:
            for j in range(max(len(eh), len(ah))):
                ev = eh[j] if j < len(eh) else None
                av = ah[j] if j < len(ah) else None
                if ev != av:
                    add_violation(
                        "doc_table_header",
                        f"受保护文档表#{i + 1}（{label}）第{j + 1}列列头变化: {ev!r} -> {av!r}",
                        table=table_ref,
                        column={"index": j + 1, "letter": col_letter(j + 1), "name": ev},
                        expected=ev, actual=av, field="header",
                    )
        em, am = e.get("header_merges"), a.get("header_merges")
        if em is None:
            pass  # legacy expected: pending expected_unrecorded already recorded
        elif am is None:
            add_pending("actual_unrecorded", "实际 capture 未记录表头合并，无法确认表头合并未变", table=table_ref, field="header_merges")
        elif em != am:
            add_violation(
                "doc_table_header_merges",
                f"受保护文档表#{i + 1}（{label}）表头合并配置变化: {em} -> {am}",
                table=table_ref, expected=em, actual=am, field="header_merges",
            )

    # ---- support tabs ----------------------------------------------------
    etabs = (exp.get("support") or {}).get("tabs") or []
    atabs = (act.get("support") or {}).get("tabs") or []
    etitles = [t.get("title") for t in etabs]
    atitles = [t.get("title") for t in atabs]
    if etitles != atitles:
        add_violation(
            "support_tab_order",
            f"支撑表页签名称/顺序变化: {etitles} -> {atitles}",
            expected=etitles, actual=atitles, field="tabs",
        )
        for title in etitles:
            if title not in atitles:
                add_violation("support_tab_missing", f"支撑表缺少受保护页签: {title}", sheet=title, expected=title, actual=None)
        for title in atitles:
            if title not in etitles:
                add_violation("support_tab_extra", f"支撑表出现未受控页签: {title}", sheet=title, expected=None, actual=title)
    amap = {t.get("title"): t for t in atabs}
    projection = projection or {}

    for e in etabs:
        title = e.get("title")
        a = amap.get(title)
        if a is None:
            continue
        # index / hidden
        if e.get("index") is not None and a.get("index") is not None and int(e["index"]) != int(a["index"]):
            add_violation("support_tab_index", f"支撑表「{title}」页签索引变化: {e['index']} -> {a['index']}",
                          sheet=title, expected=e["index"], actual=a["index"], field="index")
        if e.get("hidden") is not None and a.get("hidden") is not None and bool(e["hidden"]) != bool(a["hidden"]):
            add_violation("support_tab_hidden", f"支撑表「{title}」隐藏状态变化: {e['hidden']} -> {a['hidden']}",
                          sheet=title, expected=e["hidden"], actual=a["hidden"], field="hidden")
        # grid cols / rows
        if int(e.get("grid_cols") or 0) != int(a.get("grid_cols") or 0):
            add_violation(
                "support_grid_cols", f"支撑表「{title}」grid 列数配置变化: {e.get('grid_cols')} -> {a.get('grid_cols')}",
                sheet=title, expected=e.get("grid_cols"), actual=a.get("grid_cols"), field="grid_cols",
            )
        if e.get("grid_rows") is not None and a.get("grid_rows") is not None:
            eg, ag = int(e["grid_rows"]), int(a["grid_rows"])
            if pol.compare_grid_rows == "strict" and eg != ag:
                add_violation("support_grid_rows", f"支撑表「{title}」grid 行数变化: {eg} -> {ag}",
                              sheet=title, expected=eg, actual=ag, field="grid_rows")
            elif pol.compare_grid_rows == "shrink_only" and ag < eg:
                add_violation("support_grid_rows_shrunk", f"支撑表「{title}」grid 行数收缩: {eg} -> {ag}（可能丢失数据行）",
                              sheet=title, expected=eg, actual=ag, field="grid_rows")
            elif ag > eg:
                notes.append({"type": "support_grid_rows_grown", "sheet": title, "expected": eg, "actual": ag,
                              "message": "grid 行数增长（内容扩展，不计为配置变化）"})
        # header
        eh, ah = e["header"], a["header"]
        if eh != ah:
            for j in range(max(len(eh), len(ah))):
                ev = eh[j] if j < len(eh) else None
                av = ah[j] if j < len(ah) else None
                if ev != av:
                    add_violation(
                        "support_header_changed",
                        f"支撑表「{title}」第{j + 1}列列头/列名变化: {ev!r} -> {av!r}",
                        sheet=title,
                        column={"index": j + 1, "letter": col_letter(j + 1), "name": ev},
                        expected=ev, actual=av, field="header",
                    )
        # DV
        eds = e.get("dv_status") or {"status": "ok"}
        ads = a.get("dv_status") or {"status": "ok"}
        if eds.get("status") != "ok" or ads.get("status") != "ok":
            unreadable.append({"kind": "dv", "sheet": title, "reason": ads.get("reason") or eds.get("reason") or "unreadable"})
            add_pending("dv_unreadable", f"支撑表「{title}」数据验证（DV）不可读，无法确认下拉配置未变",
                        sheet=title, expected=eds, actual=ads)
        elif eds.get("capped") or ads.get("capped"):
            add_pending("dv_range_capped", f"支撑表「{title}」DV 查询行范围被截断，超出部分未覆盖",
                        sheet=title, expected=eds, actual=ads)
        else:
            edv, adv = e.get("dv") or [], a.get("dv") or []
            missing = [d for d in edv if d not in adv]
            extra = [d for d in adv if d not in edv]
            for d in missing:
                other = extra.pop(0) if extra else None
                letters = _dv_columns(d)
                col = {"index": col_index(letters[0]) if letters else None, "letter": letters[0] if letters else None,
                       "name": None, "letters": letters}
                add_violation(
                    "support_dv_changed",
                    f"支撑表「{title}」DV 配置变化: 期望 {d.get('type')} 范围{d.get('ranges')} 选项{d.get('options')}；"
                    f"实际 {other if other else '无对应 DV'}",
                    sheet=title, column=col, expected=d, actual=other, field="dv",
                )
            for d in extra:
                letters = _dv_columns(d)
                col = {"index": col_index(letters[0]) if letters else None, "letter": letters[0] if letters else None,
                       "name": None, "letters": letters}
                add_violation(
                    "support_dv_changed",
                    f"支撑表「{title}」出现未登记的 DV 配置: {d.get('type')} 范围{d.get('ranges')} 选项{d.get('options')}",
                    sheet=title, column=col, expected=None, actual=d, field="dv",
                )
        # config merges (header / fixed region)
        emc = (e.get("merges") or {}).get("config")
        amc = (a.get("merges") or {}).get("config")
        if emc is None:
            pass  # legacy expected
        elif amc is None:
            add_pending("actual_unrecorded", "实际 capture 未记录固定区合并，无法确认合并配置未变", sheet=title, field="merges.config")
        elif emc != amc:
            added = [m for m in amc if m not in emc]
            removed = [m for m in emc if m not in amc]
            add_violation(
                "support_merges_config",
                f"支撑表「{title}」固定区合并配置变化（新增 {len(added)} 处、删除 {len(removed)} 处）",
                sheet=title, expected=emc, actual=amc, field="merges.config", added=added, removed=removed,
            )
        # data-area merges: dynamic, verified only via projection expectation or explicit pending
        eda = (e.get("merges") or {}).get("data_area")
        ada = (a.get("merges") or {}).get("data_area")
        if ada is None:
            ada = []
        if title in projection:
            exp_merges = normalize_merges(projection[title])
            if exp_merges == ada:
                verified.append({"type": "support_merges_data_area_verified", "sheet": title,
                                 "detail": f"数据区合并 {len(ada)} 处与投影预期一致"})
            else:
                add_pending(
                    "support_merges_data_area_mismatch",
                    f"支撑表「{title}」数据区合并与投影预期不一致（预期 {len(exp_merges)} 处、实际 {len(ada)} 处）",
                    sheet=title, expected=exp_merges, actual=ada, field="merges.data_area",
                )
        elif eda is not None and eda != ada:
            add_pending(
                "support_merges_data_area_changed",
                f"支撑表「{title}」数据区合并随内容变化（基线 {len(eda)} 处、实际 {len(ada)} 处）："
                "需由 Projector 写计划/回读确认，不视为配置违规也不自动放行",
                sheet=title, expected=eda, actual=ada, field="merges.data_area",
            )
        elif eda is not None:
            verified.append({"type": "support_merges_data_area_equal", "sheet": title})
        # frozen
        for fld in ("frozen_rows", "frozen_cols"):
            ev, av = e.get(fld), a.get(fld)
            if ev is None:
                continue
            if av is None:
                add_pending("actual_unrecorded", f"实际 capture 未记录 {fld}，无法确认冻结设置未变", sheet=title, field=fld)
            elif int(ev) != int(av):
                add_violation(
                    "support_frozen_changed", f"支撑表「{title}」冻结设置变化 {fld}: {ev} -> {av}",
                    sheet=title, expected=int(ev), actual=int(av), field=fld,
                )
        # column widths
        ew = e.get("column_widths") or {"status": "unrecorded"}
        aw = a.get("column_widths") or {"status": "unreadable", "reason": "missing"}
        e_status, a_status = ew.get("status"), aw.get("status")
        if e_status == "ok" and a_status == "ok":
            ews, aws = list(ew.get("widths") or []), list(aw.get("widths") or [])
            if len(ews) != len(aws):
                add_violation(
                    "support_column_width_count", f"支撑表「{title}」列宽记录数变化: {len(ews)} -> {len(aws)}",
                    sheet=title, expected=len(ews), actual=len(aws), field="column_widths",
                )
            for j in range(min(len(ews), len(aws))):
                if not _num_eq(ews[j], aws[j]):
                    add_violation(
                        "support_column_width_changed",
                        f"支撑表「{title}」第{j + 1}列列宽变化: {ews[j]} -> {aws[j]}",
                        sheet=title, column={"index": j + 1, "letter": col_letter(j + 1), "name": None},
                        expected=ews[j], actual=aws[j], field="column_widths",
                    )
            if len(ews) == len(aws) and all(_num_eq(x, y) for x, y in zip(ews, aws)):
                verified.append({"type": "support_column_widths_verified", "sheet": title})
        elif e_status == "ok" and a_status != "ok":
            unreadable.append({"kind": "column_widths", "sheet": title, "reason": aw.get("reason") or "unreadable"})
            add_pending(
                "column_widths_unverified",
                f"支撑表「{title}」列宽不可读（{aw.get('reason')}），期望基线已记录列宽，无法确认未变",
                sheet=title, expected="ok", actual=aw, field="column_widths",
            )
        elif a_status != "ok":
            unreadable.append({"kind": "column_widths", "sheet": title, "reason": aw.get("reason") or "unreadable"})
            if pol.require_column_widths:
                add_pending(
                    "column_widths_unverified",
                    f"支撑表「{title}」列宽不可读（{aw.get('reason')}），策略 require_column_widths=True 要求必须可读",
                    sheet=title, actual=aw, field="column_widths",
                )

    decision = "reject" if violations else ("needs_review" if pending else "pass")
    # dedupe unreadable entries
    seen_u: set[str] = set()
    uniq_unreadable = []
    for u in unreadable:
        key = json.dumps(u, ensure_ascii=False, sort_keys=True)
        if key not in seen_u:
            seen_u.add(key)
            uniq_unreadable.append(u)

    all_have_frozen = bool(etabs) and all(
        ("frozen_rows" in (t.get("merges") or {}) or t.get("frozen_rows") is not None) and t.get("frozen_rows") is not None
        and t.get("frozen_cols") is not None for t in etabs
    )
    coverage = {
        "doc_tables": {"covered": True, "tables": len(etables)},
        "support_tabs": {"covered": True, "tabs": len(etabs)},
        "support_header": {"covered": True},
        "support_dv": {"covered": not any(u["kind"] == "dv" for u in uniq_unreadable)},
        "support_merges_config": {"covered": all((t.get("merges") or {}).get("config") is not None for t in etabs)},
        "support_merges_data_area": {
            "covered": "projection" if any(t.get("data_area") for t in etabs) else "not_applicable",
            "verified_tabs": [v["sheet"] for v in verified if v["type"] == "support_merges_data_area_verified"],
        },
        "frozen": {"covered": all_have_frozen},
        "column_widths": {
            "covered": all((t.get("column_widths") or {}).get("status") == "ok" for t in atabs),
            "unreadable_tabs": [u["sheet"] for u in uniq_unreadable if u["kind"] == "column_widths"],
            "reason": "Feishu Open API exposes no GET for column widths (PUT dimension_range only)",
        },
        "hidden": {"covered": all(t.get("hidden") is not None for t in etabs)},
    }
    return {
        "schema": RESULT_SCHEMA,
        "ok": decision == "pass",
        "decision": decision,
        "violations": violations,
        "pending": pending,
        "unreadable": uniq_unreadable,
        "verified": verified,
        "notes": notes,
        "coverage": coverage,
        "expected_legacy": bool(exp_raw.get("legacy")),
        "expected_fingerprint": exp_raw.get("fingerprint"),
        "actual_fingerprint": act_raw.get("fingerprint"),
    }


def guard_or_raise(
    expected: Mapping[str, Any],
    actual: Mapping[str, Any],
    *,
    policy: SchemaPolicy | None = None,
    projection: Mapping[str, Iterable[Any]] | None = None,
) -> dict[str, Any]:
    """Run compare_schema; return result only on decision=='pass', else raise."""
    result = compare_schema(expected, actual, policy=policy, projection=projection)
    if result["decision"] != "pass":
        raise SchemaGuardError(result)
    return result
