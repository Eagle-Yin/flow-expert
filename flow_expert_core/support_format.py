"""Round17 support-sheet formatting (UAT-R05..R08), productized.

A data-driven, idempotent formatter for the four support tabs:

* 文件说明 (UAT-R05): double the E column width (template xlsx baseline x2) and
  enable wrap text on E.
* 1、BI清单 (UAT-R06): stable-sort BI rows by the FlowModel activity order
  (dynamic, never hard-coded codes), renumber 序号 1..N, rebuild the vertical
  merge groups that already exist on the tab (employee-style merged groups;
  expense-style repeated values stay unmerged), delete blank rows and trim the
  trailing template blank rows.
* 2、L6清单 (UAT-R07): (re)build vertical merges for A/B per consecutive L5
  group and C per L5 group whose business scenario is identical; delete blank
  rows / trailing blank rows.  Merged slave cells (returned as None) are filled
  down from the master before any blank-row decision.
* 3、业务规则 (UAT-R08): freeze the first row (frozen_row_count=1), set C width
  equal to B, double E width, delete blank rows / trailing blank rows.

Feishu's public Open API has no GET for column widths or cell styles; the
formatter therefore records the real write acknowledgements (code/msg/data,
style updatedCells) alongside the measured template baseline.  Everything that
*is* readable (values, merges, frozen row/column counts, grid row_count, DV) is
read back and verified.
"""
from __future__ import annotations

import copy
import re
import math
from pathlib import Path
from typing import Any, Iterable, Mapping

__all__ = [
    "SUPPORT_TABS",
    "DEFAULT_TEMPLATE_BASELINE",
    "xlsx_width_to_px",
    "load_template_baseline",
    "default_template_xlsx_path",
    "activity_sequence",
    "plan_support_format",
    "read_support_snapshot",
    "format_support_sheet",
    "format_support_after_write",
    "check_support_state",
]

TAB_FILE_INFO = "文件说明"
TAB_BI = "1、BI清单"
TAB_L6 = "2、L6清单"
TAB_BR = "3、业务规则"
SUPPORT_TABS = (TAB_FILE_INFO, TAB_BI, TAB_L6, TAB_BR)

# Excel column widths (character units) measured from the real template asset
# ``流程支撑文件.xlsx`` (assets/流程支撑文件.xlsx).  Used when no template path is
# provided; ``load_template_baseline`` re-measures the xlsx when available.
DEFAULT_TEMPLATE_BASELINE: dict[str, Any] = {
    "source": "template_default_constants",
    "source_path": None,
    "source_sha256": None,
    "widths": {
        TAB_FILE_INFO: {"A": 22.0, "B": 26.0, "C": 20.0, "D": 16.0, "E": 60.0},
        TAB_BI: {"A": 3.66, "B": 8.73, "C": 4.56, "D": 5.24, "E": 23.04, "F": 24.96,
                 "G": 6.48, "H": 6.4, "I": 9.18, "J": 5.8, "K": 6.59, "L": 13.8},
        TAB_L6: {"A": 5.35, "B": 7.94, "C": 13.35, "D": 6.03, "E": 17.97, "F": 44.11,
                 "G": 12.56, "H": 17.52, "I": 12.45, "J": 7.49, "K": 7.23, "L": 9.86},
        TAB_BR: {"A": 4.0, "B": 15.49, "C": 7.15, "D": 15.49, "E": 51.77, "F": 10.31},
    },
}

# Excel width (characters) -> Feishu pixel size.  The legacy sheet formatter
# used ``round(width * 7.5)`` and the template copy widths follow the same unit.
PX_PER_XLSX_WIDTH = 7.5
WRAP_ENABLED = 2  # Feishu Sheets style: 0/1 no wrap, 2 wrap


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def xlsx_width_to_px(width: float) -> int:
    return int(round(float(width) * PX_PER_XLSX_WIDTH))


def col_letter(n: int) -> str:
    """1-based column number -> Excel letters."""
    if n < 1:
        raise ValueError("column number must be >= 1")
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def col_index(letter: str) -> int:
    n = 0
    for ch in str(letter).upper():
        if "A" <= ch <= "Z":
            n = n * 26 + (ord(ch) - 64)
    return n


def mask_token(token: str | None) -> str:
    s = str(token or "")
    return (s[:4] + "…" + s[-2:]) if len(s) > 8 else "…"


def _cell_str(value: Any) -> str:
    return "" if value is None else str(value)


def _is_blank_cell(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def _row_nonempty(row: Iterable[Any] | None) -> bool:
    return any(not _is_blank_cell(c) for c in (row or []))


def _matrix(values: Iterable[Iterable[Any]] | None, width: int, min_rows: int = 0) -> list[list[str]]:
    rows: list[list[str]] = []
    for r in values or []:
        rr = [_cell_str(c) for c in list(r or [])[:width]]
        if len(rr) < width:
            rr += [""] * (width - len(rr))
        rows.append(rr)
    while len(rows) < int(min_rows or 0):
        rows.append([""] * width)
    return rows


def _meaningful_width(values: list[list[Any]] | None, grid_cols: int = 0) -> int:
    width = 1
    cap = grid_cols if grid_cols and grid_cols > 0 else 64
    for r in values or []:
        for ci, c in enumerate(r or [], 1):
            if ci <= cap and not _is_blank_cell(c):
                width = max(width, ci)
    return width


def _norm_merge(m: Any) -> list[int] | None:
    if isinstance(m, Mapping):
        try:
            r1, r2 = int(m["start_row_index"]), int(m["end_row_index"])
            c1, c2 = int(m["start_column_index"]), int(m["end_column_index"])
        except (KeyError, TypeError, ValueError):
            return None
        return [min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)]
    if isinstance(m, (list, tuple)) and len(m) >= 4:
        try:
            r1, c1, r2, c2 = (int(x) for x in m[:4])
        except (TypeError, ValueError):
            return None
        return [min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)]
    return None


def _norm_merges(merges: Iterable[Any] | None) -> list[list[int]]:
    out = []
    for m in merges or []:
        nm = _norm_merge(m)
        if nm is not None:
            out.append(nm)
    return sorted(out)


def _vertical_data_merges(merges: Iterable[Any] | None, *, cols: Iterable[int] | None = None,
                          max_col: int | None = None) -> list[list[int]]:
    """Vertical single-column merges inside the data area (0-based row >= 1)."""
    allowed = set(cols) if cols is not None else None
    out = []
    for m in _norm_merges(merges):
        r1, c1, r2, c2 = m
        if c1 != c2 or r1 < 1 or r2 <= r1:
            continue
        if allowed is not None and c1 not in allowed:
            continue
        if max_col is not None and c1 >= max_col:
            continue
        out.append(m)
    return sorted(out)


def _effective_rows(raw: list[list[str]], merges: Iterable[Any] | None) -> list[list[str]]:
    """Fill merged slave cells with their master value (vertical merges only)."""
    rows = [list(r) for r in raw]
    if not rows:
        return rows
    width = max((len(r) for r in rows), default=0)
    for r in rows:
        if len(r) < width:
            r += [""] * (width - len(r))
    for m in _norm_merges(merges):
        r1, c1, r2, c2 = m
        if c1 != c2 or r1 < 1 or r1 >= len(rows) or c1 >= width:
            continue
        master = rows[r1][c1]
        for rr in range(r1, min(r2, len(rows) - 1) + 1):
            if rr == r1:
                continue
            if _is_blank_cell(rows[rr][c1]):
                rows[rr][c1] = master
    return rows


def _a1_range(r1: int, c1: int, r2: int, c2: int) -> str:
    """0-based inclusive rectangle -> A1 range (no sheet prefix)."""
    return f"{col_letter(c1 + 1)}{r1 + 1}:{col_letter(c2 + 1)}{r2 + 1}"


def _a1_range_str(rng: list[int] | tuple[int, ...]) -> str:
    r1, c1, r2, c2 = rng[:4]
    return _a1_range(int(r1), int(c1), int(r2), int(c2))


def _extract_l5_code(text: Any, known_codes: Iterable[str] | None = None) -> str:
    """Extract an activity code prefix without assuming a numeric-only format.

    ``known_codes`` (the current FlowModel activity sequence) is authoritative:
    codes such as ``A01``, ``T-A01`` or legacy ``001`` all match when followed
    by whitespace/end. Without a match, legacy three-digit prefixes and simple
    alphanumeric codes are still recognized for compatibility.
    """
    s = _cell_str(text).strip()
    if not s:
        return ""
    known = [str(c).strip() for c in (known_codes or []) if str(c).strip()]
    if s in known:
        return s
    for code in sorted(set(known), key=len, reverse=True):
        if s.startswith(code):
            nxt = s[len(code):len(code) + 1]
            if not nxt or nxt.isspace() or nxt in "：:、，,;；":
                return code
    m = re.match(r"^\s*(\d{3})(?=\s|$|[^\d])", s)
    if m:
        return m.group(1)
    token = re.split(r"[\s：:]+", s, maxsplit=1)[0]
    if re.match(r"^[A-Za-z][A-Za-z0-9_.-]*\d+$", token):
        return token
    return ""


def _planned_effective_rows(header: list[str], rep_rows: list[list[str]],
                            expected_merges: list[list[int]], width: int) -> list[list[str]]:
    """Effective rows (merge slaves filled from masters) after the planned merges."""
    full = _matrix([list(header)] + [list(r) for r in rep_rows], width)
    eff = _effective_rows(full, expected_merges)
    return [list(r) for r in eff[1:]]


def _bi_run_key(row: list[str], c: int) -> tuple[str, ...]:
    """Grouping scope for a merged BI column.

    B (L5) groups by activity text, C (BI page) merges across adjacent
    activities that share the same page, and D (field category) is only merged
    inside the same page (so equal category labels on different pages, e.g.
    per-activity closure rows, are never merged together).
    """
    if c <= 1:
        return (row[c],)
    if c == 2:
        return (row[2],)
    return (row[2], row[c])


def _bi_runs(rows: list[list[str]], c: int):
    """Yield (start, end_exclusive) consecutive merge runs for BI column ``c``."""
    n = len(rows)
    i = 0
    while i < n:
        j = i + 1
        if rows[i][c] != "":
            while (j < n and rows[j][c] == rows[i][c] and rows[j][c] != ""
                   and _bi_run_key(rows[j], c) == _bi_run_key(rows[i], c)):
                j += 1
        yield i, j
        i = j


# ---------------------------------------------------------------------------
# Baseline / model adapters
# ---------------------------------------------------------------------------

def load_template_baseline(xlsx_path: str | Path | None = None) -> dict[str, Any]:
    """Measure the support template xlsx (read-only) or fall back to constants."""
    if xlsx_path is not None:
        p = Path(xlsx_path)
        if p.is_file():
            import hashlib
            import xml.etree.ElementTree as ET
            import zipfile

            ns_m = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
            ns_r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
            widths: dict[str, dict[str, float]] = {}
            with zipfile.ZipFile(p) as z:
                wb = ET.fromstring(z.read("xl/workbook.xml"))
                rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
                rid2target = {r.get("Id"): (r.get("Target") or "").lstrip("/") for r in rels}
                for sh in wb.find(f"{{{ns_m}}}sheets") or []:
                    title = sh.get("name") or ""
                    target = rid2target.get(sh.get(f"{{{ns_r}}}id"), "")
                    if not target.startswith("xl/"):
                        target = "xl/" + target
                    if target not in z.namelist():
                        continue
                    root = ET.fromstring(z.read(target))
                    cols = root.find(f"{{{ns_m}}}cols")
                    if cols is None:
                        widths[title] = {}
                        continue
                    wmap: dict[str, float] = {}
                    for col in cols:
                        try:
                            mn, mx = int(col.get("min") or 0), int(col.get("max") or 0)
                            w = col.get("width")
                        except (TypeError, ValueError):
                            continue
                        if w is None or mn <= 0:
                            continue
                        for ci in range(mn, min(max(mn, mx), 512) + 1):
                            wmap[col_letter(ci)] = round(float(w), 4)
                    widths[title] = wmap
            return {
                "source": "template_xlsx_measured",
                "source_path": str(p),
                "source_sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "widths": widths,
            }
    return copy.deepcopy(DEFAULT_TEMPLATE_BASELINE)


def default_template_xlsx_path() -> str | None:
    """Locate the real support template asset (read-only baseline) if present."""
    import os

    candidates = []
    env = os.environ.get("FLOW_EXPERT_TEMPLATE_XLSX")
    if env:
        candidates.append(Path(env))
    for p in candidates:
        try:
            if p.is_file():
                return str(p)
        except OSError:
            continue
    return None


def activity_sequence(model: Any) -> list[str]:
    """Activity codes in the FlowModel's current activity order (dynamic)."""
    acts = None
    if isinstance(model, Mapping):
        acts = model.get("activities")
    else:
        acts = getattr(model, "activities", None)
    out: list[str] = []
    for a in acts or []:
        if isinstance(a, Mapping):
            code = a.get("code")
        else:
            code = getattr(a, "code", None)
        if code is not None and str(code).strip():
            out.append(str(code).strip())
    return out


def _model_bi_expected(model: Any, activities: list[str]) -> dict[str, list[str]]:
    """activity code -> ordered field names from the model's bi_items (dynamic)."""
    items = list(getattr(model, "bi_items", None) or [])
    act_by_id = {}
    for a in getattr(model, "activities", None) or []:
        act_by_id[getattr(a, "id", None)] = str(getattr(a, "code", "") or "")
    code_by_id = {str(getattr(a, "id", "")): str(getattr(a, "code", "")) for a in getattr(model, "activities", None) or []}
    out: dict[str, list[str]] = {c: [] for c in activities}
    for b in items:
        code = ""
        ref = getattr(b, "l5_ref", None) or getattr(b, "l5_code", None)
        if ref in code_by_id:
            code = code_by_id[ref]
        elif ref is not None and str(ref) in code_by_id:
            code = code_by_id[str(ref)]
        elif ref is not None:
            code = _extract_l5_code(ref, activities)
        if not code:
            code = _extract_l5_code(getattr(b, "l5_name", "") or "", activities)
        fname = str(getattr(b, "field_name", "") or "")
        if code:
            out.setdefault(code, []).append(fname)
    return out


def _model_l6_codes(model: Any) -> list[str]:
    return [str(getattr(t, "code", "") or "") for t in (getattr(model, "l6_tasks", None) or [])]


def _model_br_codes(model: Any) -> list[str]:
    return [str(getattr(t, "code", "") or "") for t in (getattr(model, "business_rules", None) or [])]


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------

def _width_specs(tab_plan: dict[str, Any], baseline: Mapping[str, Any]) -> None:
    title = tab_plan["title"]
    widths = (baseline.get("widths") or {}).get(title) or {}
    specs: list[dict[str, Any]] = []
    if title == TAB_FILE_INFO:
        base_e = widths.get("E", 60.0)
        target_e = round(float(base_e) * 2.0, 4)
        specs.append({
            "column": "E", "start_column": 5, "end_column": 5,
            "xlsx_baseline": float(base_e), "target_xlsx_width": target_e,
            "factor": 2.0, "pixel_size": xlsx_width_to_px(target_e),
        })
    elif title == TAB_BR:
        base_b = float(widths.get("B", 15.49))
        base_e = float(widths.get("E", 51.77))
        target_e = round(base_e * 2.0, 4)
        specs.append({
            "column": "C", "start_column": 3, "end_column": 3,
            "xlsx_baseline": float(widths.get("C", 7.15)),
            "target_xlsx_width": round(base_b, 4),
            "factor": round(base_b / float(widths.get("C", 7.15) or 1.0), 4),
            "pixel_size": xlsx_width_to_px(base_b),
            "rule": "C width = B width",
            "reference_column": "B", "reference_xlsx_width": round(base_b, 4),
            "note": "B 列不重写，仅以其模板基线宽度作为 C 的目标宽度（C=B）",
        })
        specs.append({
            "column": "E", "start_column": 5, "end_column": 5,
            "xlsx_baseline": base_e, "target_xlsx_width": target_e,
            "factor": 2.0, "pixel_size": xlsx_width_to_px(target_e),
        })
    tab_plan["widths"] = specs


def _common(tab_plan: dict[str, Any], tab: Mapping[str, Any]) -> dict[str, Any]:
    meta = dict(tab.get("meta") or {})
    gp = dict(meta.get("grid_properties") or {})
    raw = [list(r or []) for r in (tab.get("values") or [])]
    grid_rows = int(gp.get("row_count") or len(raw) or 0)
    grid_cols = int(gp.get("column_count") or 0)
    width = _meaningful_width(raw, grid_cols)
    raw_mat = _matrix(raw, width, grid_rows)
    merges = _norm_merges(meta.get("merges") or [])
    return {
        "sid": str(tab.get("sheet_id") or meta.get("sheet_id") or ""),
        "meta": meta, "gp": gp, "grid_rows": grid_rows, "grid_cols": grid_cols,
        "width": width, "raw_mat": raw_mat, "merges": merges,
        "frozen_rows": int(gp.get("frozen_row_count") or 0),
        "frozen_cols": int(gp.get("frozen_column_count") or 0),
    }


def _finish_tab(tab_plan: dict[str, Any], *, actual_merges: list[list[int]],
                expected_merges: list[list[int]], row_write_needed: bool,
                data_count: int, grid_rows: int, manage_all_merges: bool) -> None:
    """Fill write ops (merge/unmerge/delete) for a table tab."""
    n = int(data_count)
    tab_plan["data_count"] = n
    tab_plan["actual_merges"] = sorted(actual_merges)
    tab_plan["expected_merges"] = sorted(expected_merges)
    if row_write_needed or sorted(actual_merges) != sorted(expected_merges):
        tab_plan["unmerge"] = [_a1_range_str(m) for m in sorted(actual_merges)]
        tab_plan["merge"] = [_a1_range_str(m) for m in sorted(expected_merges)]
    else:
        tab_plan["unmerge"] = []
        tab_plan["merge"] = []
    if grid_rows > n + 1:
        tab_plan["tail_delete"] = {"start": n + 2, "end": grid_rows}
    else:
        tab_plan["tail_delete"] = None
    tab_plan["_actual_merges"] = sorted(actual_merges)


def _plan_file_info(tab_plan: dict[str, Any], ctx: dict[str, Any], baseline: Mapping[str, Any],
                    *, model: Any = None, personalize: bool = False,
                    revision_date: str | None = None, owner_name: str | None = None) -> None:
    raw_mat, width, merges = ctx["raw_mat"], ctx["width"], ctx["merges"]
    tab_plan["header"] = list(raw_mat[0]) if raw_mat else [""] * width
    eff = _effective_rows(raw_mat, merges)
    nonempty = [i for i in range(len(raw_mat)) if _row_nonempty(raw_mat[i])]
    last_row = (max(nonempty) + 1) if nonempty else 1
    tab_plan["data_count"] = max(0, len(nonempty) - 1)
    tab_plan["cell_write"] = None
    tab_plan["tail_delete"] = None
    tab_plan["unmerge"] = []
    tab_plan["merge"] = []
    tab_plan["actual_merges"] = []
    tab_plan["expected_merges"] = []
    tab_plan["expected_effective_rows"] = [list(eff[i]) for i in nonempty if i >= 1]
    if personalize and model is not None:
        proc = getattr(model, "process", None)
        proc_name = str(getattr(proc, "name", "") or getattr(proc, "code", "") or "").strip()
        meta = getattr(model, "meta", None) or {}
        doc_date = str(meta.get("date") or "").strip() if isinstance(meta, Mapping) else ""
        if revision_date:
            doc_date = str(revision_date).strip()
        # Flow Expert drafts on behalf of the current user; never present the
        # product label as the responsible person.
        owner = str(owner_name or "").strip() or "用户"
        note = "依据来源文件与质量意见报告拟制，含已明确事项；最终以业务定稿为准。"
        rows = []
        for i, file_name in enumerate((TAB_BI, TAB_L6, TAB_BR)):
            rows.append([
                proc_name if i == 0 else "",
                file_name, owner, doc_date, note,
            ])
        if proc_name:
            tab_plan["cell_write"] = {"range": "A2:E4", "values": rows}
            # The template keeps a vertical merge on column A (rows 2..4).
            # After writing, readback expands merged slave cells from their
            # master, so the expected effective rows must apply the same
            # existing merges; otherwise verification compares "" with the
            # master's process name and falsely reports a mismatch.
            merged_rows = _planned_effective_rows(
                list(tab_plan.get("header") or []), rows,
                list(ctx.get("merges") or []),
                int(tab_plan.get("width") or len(rows[0] if rows else [])),
            )
            tab_plan["expected_effective_rows"] = merged_rows
            tab_plan["file_info_personalized"] = True
    _width_specs(tab_plan, baseline)
    # E column wrap on every data row (header style preserved).
    if last_row >= 2:
        tab_plan["styles"] = [{"range": f"E2:E{last_row}", "style": {"wrap": WRAP_ENABLED},
                               "column": "E", "reason": "UAT-R05 E 列自动折行"}]
    else:
        tab_plan["styles"] = []


def _plan_bi(tab_plan: dict[str, Any], tab: Mapping[str, Any], ctx: dict[str, Any],
             model: Any, baseline: Mapping[str, Any], issues: list[str]) -> None:
    raw_mat, width, merges, grid_rows = ctx["raw_mat"], ctx["width"], ctx["merges"], ctx["grid_rows"]
    header = list(raw_mat[0]) if raw_mat else [""] * width
    eff = _effective_rows(raw_mat, merges)
    idxs = [i for i in range(1, len(raw_mat)) if _row_nonempty(raw_mat[i])]
    data_merges = _vertical_data_merges(merges, max_col=width)
    # B (L5) / C (BI page) are always part of the merged grouping whenever the
    # tab uses merged groups at all; additional merged columns (e.g. D) follow
    # the tab's existing merge configuration.  A tab with no merges (expense)
    # keeps repeated values.
    merged_cols = sorted({m[1] for m in data_merges} | ({1, 2} if data_merges else set()))
    merged_cols = [c for c in merged_cols if c < width]
    seq = activity_sequence(model)
    rank = {code: i for i, code in enumerate(seq)}
    unknown: list[str] = []
    def sort_key(i: int) -> tuple[int, int]:
        code = _extract_l5_code(eff[i][1], seq) if width > 1 else ""
        if code in rank:
            return (rank[code], i)
        unknown.append(code or "<empty>")
        return (len(seq) + 1, i)

    order = sorted(idxs, key=sort_key)
    sorted_eff = [eff[i] for i in order]
    # representation: on originally merged columns, keep master value only at run start
    rep_rows: list[list[str]] = []
    for pos, row in enumerate(sorted_eff):
        out_row = list(row)
        for c in merged_cols:
            if (pos > 0 and row[c] != "" and row[c] == sorted_eff[pos - 1][c]
                    and _bi_run_key(row, c) == _bi_run_key(sorted_eff[pos - 1], c)):
                out_row[c] = ""
        rep_rows.append(out_row)
    for pos, row in enumerate(rep_rows):
        if width >= 1:
            row[0] = str(pos + 1)
    # expected merges = consecutive equal non-empty values on originally merged columns
    expected_merges: list[list[int]] = []
    for c in merged_cols:
        for i, j in _bi_runs(sorted_eff, c):
            if j - i > 1:
                expected_merges.append([i + 1, c, j, c])  # data starts at 0-based row 1
    n = len(rep_rows)
    data_rows_consecutive = idxs == list(range(1, 1 + n))
    current_rows = [raw_mat[i] for i in idxs]
    rows_equal = (
        data_rows_consecutive and len(current_rows) == n
        and all([_cell_str(x).strip() for x in current_rows[k]] == [_cell_str(x).strip() for x in rep_rows[k]]
                for k in range(n))
    )
    if not rows_equal and n:
        tab_plan["cell_write"] = {"range": f"A2:{col_letter(width)}{1 + n}", "values": rep_rows}
    else:
        tab_plan["cell_write"] = None
    # R35 (Round40): BI 全内容行(row2..last)必须统一为第一内容行格式：自动折行 + 全边框。
    # 样式是幂等布局操作，必须独立于“值是否变化”始终下发；否则值已等于模型时(如员工
    # 副本二次 apply)样式会被跳过，边框仍缺失。
    if n:
        tab_plan["styles"] = [{"range": f"A2:{col_letter(width)}{1 + n}",
                               "style": {"wrap": WRAP_ENABLED,
                                         "borderType": "FULL_BORDER",
                                         "borderColor": "#8F959E"}}]
        # R35 (user): BI content columns E/F default LEFT aligned (data rows only,
        # never the header row).
        # Feishu v2 style write replaces the range style; keep border+wrap so
        # left-aligning E/F does not erase their borders (R35 user rejection).
        tab_plan["styles"].append({"range": f"E2:F{1 + n}",
                                   "style": {"wrap": WRAP_ENABLED,
                                             "borderType": "FULL_BORDER",
                                             "borderColor": "#8F959E", "hAlign": 0}})
    else:
        tab_plan["styles"] = []
    # R35 (Round53): dropdown/data-validation ranges from the template stop at the
    # old last row (e.g. G2:G76) while BI content grows (row 87). Extend every
    # list-validation to the full content range (row2..last content row) so all
    # cells have the same dropdown integration; values are then checked against
    # the allowed options (all BI rows must use legal dropdown values).
    _dv_writes: list[dict[str, Any]] = []
    for _dv in (tab.get("dv") if isinstance(tab.get("dv"), list) else []) or []:
        if not isinstance(_dv, Mapping) or _dv.get("dataValidationType") != "list":
            continue
        _cond = list(_dv.get("conditionValues") or [])
        if not _cond:
            continue
        _os = _dv.get("options") or {}
        _opts: dict[str, Any] = {
            "multipleValues": bool(_os.get("multipleValues", False)),
            "highlightValidData": bool(_os.get("highlightValidData", False)),
        }
        if _opts["highlightValidData"]:
            _cmap = _os.get("colorValueMap") or {}
            _colors = _os.get("colors") or [_cmap.get(str(v), "#ffffff") for v in _cond]
            if _colors:
                _opts["colors"] = _colors
        _new_ranges: list[str] = []
        for _rr in _dv.get("ranges") or []:
            _a = str(_rr).split("!")[-1]
            _m = re.match(r"^([A-Z]+)(\d+):([A-Z]+)(\d+)$", _a)
            if _m and _m.group(1) == _m.group(3) and int(_m.group(2)) == 2:
                _want = f"{_m.group(1)}2:{_m.group(1)}{1 + n}"
                if _want != _a:
                    _new_ranges.append(_want)
        if _new_ranges:
            _dv_writes.append({"ranges": _new_ranges,
                               "dataValidation": {"conditionValues": _cond, "options": _opts}})
    tab_plan["dv_writes"] = _dv_writes
    # R35: content-adaptive heights for EVERY BI content row (including rows 2..8).
    tab_plan["row_heights"] = _adaptive_row_heights(rep_rows, baseline, TAB_BI)
    expected_effective = _planned_effective_rows(header, rep_rows, expected_merges, width)
    tab_plan["expected_effective_rows"] = expected_effective
    tab_plan["header"] = header
    tab_plan["activity_order"] = seq
    tab_plan["activity_codes_after"] = [_extract_l5_code(r[1], seq) if width > 1 else "" for r in sorted_eff]
    tab_plan["seq_after"] = [str(i + 1) for i in range(n)]
    tab_plan["merged_columns"] = [col_letter(c + 1) for c in merged_cols]
    tab_plan["blank_rows_before"] = [i + 1 for i in range(1, max(idxs + [1])) if i not in idxs]
    if unknown:
        max_shown = len("12345678")
        issues.append(f"{TAB_BI}: {len(unknown)} 行 L5 无法匹配模型活动顺序，已稳定排在末尾: {sorted(set(unknown))[:max_shown]}")
    _finish_tab(tab_plan, actual_merges=data_merges, expected_merges=expected_merges,
                row_write_needed=not rows_equal, data_count=n, grid_rows=grid_rows,
                manage_all_merges=True)


def _plan_l6(tab_plan: dict[str, Any], tab: Mapping[str, Any], ctx: dict[str, Any],
             baseline: Mapping[str, Any], issues: list[str]) -> None:
    raw_mat, width, merges, grid_rows = ctx["raw_mat"], ctx["width"], ctx["merges"], ctx["grid_rows"]
    header = list(raw_mat[0]) if raw_mat else [""] * width
    eff = _effective_rows(raw_mat, merges)
    idxs = [i for i in range(1, len(raw_mat)) if _row_nonempty(raw_mat[i])]
    eff_rows = [eff[i] for i in idxs]
    managed_cols = {0, 1, 2}
    actual_merges = _vertical_data_merges(merges, cols=managed_cols, max_col=width)
    rep_rows: list[list[str]] = []
    expected_merges: list[list[int]] = []
    n = len(eff_rows)

    def _l6_group_key(row: list[str]) -> str:
        """L5 group key: merged/effective A, or L6 code prefix (001-01 -> 001)."""
        if width > 0 and row[0] != "":
            return row[0]
        if width > 3:
            m = re.match(r"^\s*(\d{3})-", row[3])
            if m:
                return m.group(1)
        return ""

    i = 0
    while i < n:
        j = i + 1
        key_i = _l6_group_key(eff_rows[i])
        while j < n and key_i != "" and _l6_group_key(eff_rows[j]) == key_i:
            j += 1
        g_len = j - i
        nonempty_c = [r[2] for r in eff_rows[i:j] if width > 2 and r[2] != ""]
        same_c = bool(nonempty_c) and len(set(nonempty_c)) == 1
        c_master = nonempty_c[0] if same_c else ""
        for k in range(i, j):
            row = list(eff_rows[k])
            if g_len > 1:
                if k > i:
                    if width > 0:
                        row[0] = ""
                    if width > 1:
                        row[1] = ""
                if same_c and width > 2:
                    row[2] = c_master if k == i else ""
            rep_rows.append(row)
        if g_len > 1 and key_i != "":
            expected_merges.append([i + 1, 0, j, 0])
            if width > 1:
                expected_merges.append([i + 1, 1, j, 1])
            if same_c and width > 2:
                expected_merges.append([i + 1, 2, j, 2])
        i = j
    data_rows_consecutive = idxs == list(range(1, 1 + n))
    current_rows = [raw_mat[r] for r in idxs]
    rows_equal = (
        data_rows_consecutive and len(current_rows) == n
        and all([_cell_str(x).strip() for x in current_rows[k]] == [_cell_str(x).strip() for x in rep_rows[k]]
                for k in range(n))
    )
    if not rows_equal and n:
        tab_plan["cell_write"] = {"range": f"A2:{col_letter(width)}{1 + n}", "values": rep_rows}
    else:
        tab_plan["cell_write"] = None
    tab_plan["expected_effective_rows"] = _planned_effective_rows(header, rep_rows, expected_merges, width)
    tab_plan["header"] = header
    tab_plan["l6_groups"] = []
    tab_plan["c_merges_expected"] = [m for m in expected_merges if m[1] == 2]
    tab_plan["blank_rows_before"] = [r + 1 for r in range(1, max(idxs + [1])) if r not in idxs]
    _finish_tab(tab_plan, actual_merges=actual_merges, expected_merges=expected_merges,
                row_write_needed=not rows_equal, data_count=n, grid_rows=grid_rows,
                manage_all_merges=False)


def _plan_br(tab_plan: dict[str, Any], tab: Mapping[str, Any], ctx: dict[str, Any],
             model: Any, baseline: Mapping[str, Any], issues: list[str]) -> None:
    raw_mat, width, merges, grid_rows = ctx["raw_mat"], ctx["width"], ctx["merges"], ctx["grid_rows"]
    header = list(raw_mat[0]) if raw_mat else [""] * width
    idxs = [i for i in range(1, len(raw_mat)) if _row_nonempty(raw_mat[i])]
    rows = [list(raw_mat[i]) for i in idxs]
    n = len(rows)
    data_rows_consecutive = idxs == list(range(1, 1 + n)) if n else True
    current_rows = [raw_mat[r] for r in idxs]
    rows_equal = (
        data_rows_consecutive
        and all([_cell_str(x).strip() for x in current_rows[k]] == [_cell_str(x).strip() for x in rows[k]]
                for k in range(n))
    )
    if not rows_equal and n:
        tab_plan["cell_write"] = {"range": f"A2:{col_letter(width)}{1 + n}", "values": rows}
    else:
        tab_plan["cell_write"] = None
    tab_plan["expected_effective_rows"] = rows
    tab_plan["header"] = header
    tab_plan["expected_rule_codes"] = _model_br_codes(model)
    tab_plan["blank_rows_before"] = [r + 1 for r in range(1, max(idxs + [1])) if r not in idxs]
    # BR merges are not part of the template; keep whatever exists untouched.
    tab_plan["actual_merges"] = []
    tab_plan["expected_merges"] = []
    tab_plan["unmerge"] = []
    tab_plan["merge"] = []
    tab_plan["data_count"] = n
    if grid_rows > n + 1:
        tab_plan["tail_delete"] = {"start": n + 2, "end": grid_rows}
    else:
        tab_plan["tail_delete"] = None
    tab_plan["frozen_rows_target"] = 1
    tab_plan["frozen_rows_before"] = ctx["frozen_rows"]
    tab_plan["frozen_cols"] = ctx["frozen_cols"]
    _width_specs(tab_plan, baseline)
    # R306: size BR rows with the EFFECTIVE widened target widths (C=B, E×2),
    # not the old narrow baseline widths; otherwise wrapped-line count is
    # over-estimated and rows show huge blank areas (L6 keeps compact rows).
    _eff_base = copy.deepcopy(dict(baseline))
    _ew = dict((_eff_base.get("widths") or {}).get(TAB_BR) or {})
    for _wd in tab_plan.get("widths") or []:
        if _wd.get("column") and _wd.get("target_xlsx_width"):
            _ew[_wd["column"]] = _wd["target_xlsx_width"]
    _eff_base.setdefault("widths", {})[TAB_BR] = _ew
    tab_plan["row_heights"] = _adaptive_row_heights(rows, _eff_base, TAB_BR)


def _adaptive_row_heights(rows: list[list[Any]], baseline: Mapping[str, Any], title: str) -> list[dict[str, Any]]:
    """R35: estimate wrapped lines from real column pixel widths and character widths.

    CJK chars ~12px, ASCII ~6.5px; line height 18px + 8px padding, min 32, max 408.
    Covers every content row (no fixed 80/32 template pattern) for BI and BR.
    """
    widths = (baseline.get("widths") or {}).get(title) or {}
    out: list[dict[str, Any]] = []
    for ri, r in enumerate(rows):
        max_lines = 1
        for ci, v in enumerate(r):
            # BI B/C/D are vertically merged group labels (L5 / BI page /
            # field category); their text spans the merged block.  Counting
            # those narrow cells on the master row alone made row2 huge while
            # following rows stayed cramped.  Size each row by the row-level
            # field columns (E..M); the merged group gets the sum of rows.
            if title == TAB_BI and ci in (1, 2, 3):
                continue
            txt = _cell_str(v)
            if not txt:
                continue
            col = col_letter(ci + 1)
            try:
                px = float(xlsx_width_to_px(float(widths.get(col, 9.0))))
            except Exception:  # noqa: BLE001
                px = 90.0
            # R304: be conservative about Feishu's real font metrics so no
            # wrapped CJK/ASCII line is clipped; slightly darker borders below
            # make the full grid visible in Feishu UI too.
            # R306 compact readable sizing close to L6's natural rows
            usable = max(24.0, px - 10.0)
            lines = 0
            for seg in txt.split("\n"):
                wpx = sum(12.5 if ord(ch) > 127 else 6.5 for ch in seg)
                lines += max(1, int(math.ceil(wpx / usable)))
            max_lines = max(max_lines, lines)
        out.append({"row": ri + 2, "height": max(30, min(300, max_lines * 18 + 6))})
    return out


def plan_support_format(model: Any, snapshot: Mapping[str, Any], *,
                         baseline: Mapping[str, Any] | None = None,
                         baseline_xlsx: str | Path | None = None,
                         personalize_file_info: bool = False,
                         revision_date: str | None = None,
                         owner_name: str | None = None) -> dict[str, Any]:
    """Pure planning: no network.  ``snapshot`` = {"tabs": {title: {sheet_id, meta, values}}}."""
    base = copy.deepcopy(baseline) if baseline is not None else load_template_baseline(baseline_xlsx)
    raw_tabs = snapshot.get("tabs") or {}
    if isinstance(raw_tabs, Mapping):
        tabs_in = {}
        for key, t in raw_tabs.items():
            t2 = dict(t)
            t2.setdefault("title", str(key))
            tabs_in[str(t2.get("title") or key)] = t2
    else:
        tabs_in = {str(t.get("title") or ""): t for t in raw_tabs}
    plans: dict[str, Any] = {}
    issues: list[str] = []
    for title in SUPPORT_TABS:
        tab = tabs_in.get(title)
        if tab is None:
            issues.append(f"缺少页签: {title}")
            plans[title] = {"title": title, "found": False, "issues": ["missing_tab"]}
            continue
        ctx = _common({"title": title}, tab)
        plan: dict[str, Any] = {
            "title": title, "found": True, "sheet_id": ctx["sid"],
            "grid_rows": ctx["grid_rows"], "grid_cols": ctx["grid_cols"],
            "width": ctx["width"], "issues": [],
            "before_nonempty_rows": [i + 1 for i in range(len(ctx["raw_mat"])) if _row_nonempty(ctx["raw_mat"][i])],
            "tail_col": col_letter(ctx["width"]),
        }
        if title == TAB_FILE_INFO:
            _plan_file_info(plan, ctx, base, model=model,
                            personalize=personalize_file_info,
                            revision_date=revision_date, owner_name=owner_name)
        elif title == TAB_BI:
            _plan_bi(plan, tab, ctx, model, base, issues)
        elif title == TAB_L6:
            _plan_l6(plan, tab, ctx, base, issues)
        elif title == TAB_BR:
            _plan_br(plan, tab, ctx, model, base, issues)
        # keep small summary fields; drop internal raw matrices
        plan["_ctx"] = None
        plan.pop("_ctx", None)
        plans[title] = plan
    return {"tabs": plans, "issues": issues, "baseline": base}


# ---------------------------------------------------------------------------
# Snapshot reading
# ---------------------------------------------------------------------------

def read_support_snapshot(adapter: Any, support_token: str, *, with_dv: bool = True) -> dict[str, Any]:
    """Read sheets metadata + values (+ DV) for the four support tabs."""
    sheets = adapter.get_sheets(support_token) or []
    tabs: dict[str, Any] = {}
    for sh in sheets:
        title = str(sh.get("title") or "")
        if title not in SUPPORT_TABS:
            continue
        sid = str(sh.get("sheet_id") or "")
        gp = sh.get("grid_properties") or {}
        rows = int(gp.get("row_count") or 200)
        cols = int(gp.get("column_count") or 0) or 26
        rng = f"A1:{col_letter(min(cols, 26))}{rows}"
        values = adapter.get_values(support_token, sid, rng)
        tab: dict[str, Any] = {"title": title, "sheet_id": sid, "meta": sh, "values": values}
        if with_dv:
            try:
                tab["dv"] = adapter.get_data_validations(support_token, sid, rng)
            except Exception as exc:  # noqa: BLE001
                tab["dv"] = {"error": f"{type(exc).__name__}: {exc}"}
        tabs[title] = tab
    return {"tabs": tabs}


# ---------------------------------------------------------------------------
# Receipts / verification
# ---------------------------------------------------------------------------

def _find_key(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        if key in obj:
            return obj[key]
        for v in obj.values():
            got = _find_key(v, key)
            if got is not None:
                return got
    elif isinstance(obj, list):
        for v in obj:
            got = _find_key(v, key)
            if got is not None:
                return got
    return None


def _dv_signature(dvs: Any) -> list[dict[str, Any]]:
    """DV condition/options signature ignoring row ranges (ranges may be clipped by row deletion)."""
    out = []
    if not isinstance(dvs, list):
        return out
    for d in dvs:
        if not isinstance(d, Mapping):
            continue
        out.append({
            "type": d.get("dataValidationType"),
            "conditionValues": copy.deepcopy(d.get("conditionValues")),
            "options": copy.deepcopy(d.get("options")),
        })
    return sorted(out, key=lambda x: (str(x.get("type")), str(x.get("conditionValues"))))


def _dv_ranges(dvs: Any) -> list[str]:
    out: list[str] = []
    if isinstance(dvs, list):
        for d in dvs:
            if isinstance(d, Mapping):
                out.extend(str(x) for x in (d.get("ranges") or []))
    return sorted(out)


def _receipts(out: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return list((out or {}).get("journal") or [])


def check_support_state(model: Any, snapshot: Mapping[str, Any], *, receipts: Iterable[Mapping[str, Any]] | None = None,
                        baseline: Mapping[str, Any] | None = None,
                        baseline_xlsx: str | Path | None = None,
                        require_receipts: bool = False) -> dict[str, Any]:
    """Verify UAT-R05..R08 against a read-only snapshot (+ optional write receipts)."""
    base = copy.deepcopy(baseline) if baseline is not None else load_template_baseline(baseline_xlsx)
    recs = list(receipts or [])
    tabs = snapshot.get("tabs") or {}
    seq_model = activity_sequence(model)
    rank = {c: i for i, c in enumerate(seq_model)}
    bi_expected = _model_bi_expected(model, seq_model)
    l6_expected_codes = _model_l6_codes(model)
    br_expected_codes = _model_br_codes(model)
    rules: dict[str, Any] = {}

    def _styles_state(title: str) -> dict[str, Any]:
        issues: list[str] = []
        details: dict[str, Any] = {}
        specs: list[tuple[str, int]] = []
        if title == TAB_FILE_INFO:
            base_e = float(((base.get("widths") or {}).get(title) or {}).get("E", 60.0))
            specs.append(("E", xlsx_width_to_px(round(base_e * 2.0, 4))))
        elif title == TAB_BR:
            w = (base.get("widths") or {}).get(title) or {}
            base_b = float(w.get("B", 15.49))
            base_e = float(w.get("E", 51.77))
            specs.append(("C", xlsx_width_to_px(base_b)))
            specs.append(("E", xlsx_width_to_px(round(base_e * 2.0, 4))))
        width_recs = [r for r in recs if r.get("title") == title and r.get("op") == "set_column_width"]
        details["width_receipts"] = [
            {"column": r.get("column"), "pixel_size": r.get("pixel_size"), "code": (r.get("response") or {}).get("code"),
             "target_xlsx_width": r.get("target_xlsx_width")}
            for r in width_recs
        ]
        for col, px in specs:
            hit = [r for r in width_recs if str(r.get("column")) == col and int(r.get("pixel_size") or 0) == px
                   and (r.get("response") or {}).get("code") == 0]
            if not hit:
                if require_receipts or recs:
                    issues.append(f"{title}: 缺少列宽写入回执 column={col} pixel_size={px} code=0")
                else:
                    details.setdefault("unverified_without_receipts", []).append(f"{col}={px}px")
        details["width_readback"] = "unavailable (Feishu Open API has no GET for column widths); evidence = template xlsx baseline x2 + real PUT receipts"
        if title == TAB_FILE_INFO:
            wrap_recs = [r for r in recs if r.get("title") == title and r.get("op") == "set_cell_style"
                         and str(r.get("range") or "").startswith("E")]
            details["wrap_receipts"] = [
                {"range": r.get("range"), "style": r.get("style"), "code": (r.get("response") or {}).get("code"),
                 "updatedCells": _find_key(r.get("response"), "updatedCells")}
                for r in wrap_recs
            ]
            ok_wrap = any((r.get("response") or {}).get("code") == 0
                          and int(_find_key(r.get("response"), "updatedCells") or 0) > 0 for r in wrap_recs)
            if not ok_wrap:
                if require_receipts or recs:
                    issues.append(f"{title}: 缺少 wrap 样式写入回执 code=0 且 updatedCells>0")
                else:
                    details.setdefault("unverified_without_receipts", []).append("wrap E")
        details["width_and_style_issues"] = issues
        return details

    # ---------------- R05 文件说明 ----------------
    tab = tabs.get(TAB_FILE_INFO)
    issues: list[str] = []
    details: dict[str, Any] = {}
    if tab is None:
        issues.append("缺少页签 文件说明")
    else:
        ctx = _common({"title": TAB_FILE_INFO}, tab)
        nonempty = [i for i in range(len(ctx["raw_mat"])) if _row_nonempty(ctx["raw_mat"][i])]
        details["nonempty_rows"] = [i + 1 for i in nonempty]
        if not nonempty:
            issues.append("文件说明 为空")
        st = _styles_state(TAB_FILE_INFO)
        details.update(st)
        issues.extend(st["width_and_style_issues"])
        if len(nonempty) > 4:
            issues.append("文件说明 存在异常多行/空白行")
    rules["R05"] = {"ok": not issues, "issues": issues, "details": details}

    # ---------------- R06 BI清单 ----------------
    tab = tabs.get(TAB_BI)
    issues = []
    details = {}
    if tab is None:
        issues.append("缺少页签 1、BI清单")
    else:
        ctx = _common({"title": TAB_BI}, tab)
        raw_mat, width, merges = ctx["raw_mat"], ctx["width"], ctx["merges"]
        eff = _effective_rows(raw_mat, merges)
        n = len([i for i in range(1, len(raw_mat)) if _row_nonempty(raw_mat[i])])
        data_idx = [i for i in range(1, len(raw_mat)) if _row_nonempty(raw_mat[i])]
        details["data_rows"] = n
        details["grid_rows"] = ctx["grid_rows"]
        details["expected_rows"] = sum(len(v) for v in bi_expected.values())
        if data_idx != list(range(1, 1 + n)):
            issues.append(f"BI 存在空白行/非连续数据行: {data_idx[:10]}")
        if ctx["grid_rows"] != 1 + n:
            issues.append(f"BI grid row_count={ctx['grid_rows']} != 数据行+表头 {1 + n}（尾部空行未删除）")
        seq_vals = [raw_mat[i][0] for i in range(1, 1 + n)] if width >= 1 else []
        expected_seq = [str(k) for k in range(1, n + 1)]
        if seq_vals != expected_seq:
            issues.append("BI 序号列不是 1..N 连续重编号")
        codes = [_extract_l5_code(eff[i][1], seq_model) if width > 1 else "" for i in range(1, 1 + n)]
        details["activity_codes"] = codes
        ranks = [rank.get(c) for c in codes]
        if any(r is None for r in ranks):
            issues.append(f"BI 存在不在模型活动序列中的 L5: {sorted({c for c, r in zip(codes, ranks) if r is None})}")
        else:
            if ranks != sorted(ranks):
                issues.append("BI L5 活动未按模型活动顺序排列")
        # per-activity counts and field names from model
        counts: dict[str, int] = {}
        fields: dict[str, list[str]] = {}
        for i, c in zip(range(1, 1 + n), codes):
            counts[c] = counts.get(c, 0) + 1
            fields.setdefault(c, []).append(_cell_str(raw_mat[i][4]).strip() if width > 4 else "")
        exp_counts = {c: len(v) for c, v in bi_expected.items() if v}
        if exp_counts and counts != exp_counts:
            issues.append(f"BI 每活动字段数不符模型: expected={exp_counts} actual={counts}")
        for c, names in bi_expected.items():
            if names and sorted(fields.get(c, [])) != sorted(names):
                issues.append(f"BI 活动 {c} 字段与模型不一致（缺/多/改名字段）")
        # merges consistent with grouping: every vertical data merge must lie inside a run of equal values
        # and adjacent equal runs on originally merged columns must be merged (beyond single rows).
        data_m = _vertical_data_merges(merges, max_col=width)
        details["merges"] = [_a1_range_str(m) for m in data_m]
        # build expected merges from current effective values on merged columns
        merged_cols = sorted({m[1] for m in data_m} | ({1, 2} if data_m else set()))
        merged_cols = [c for c in merged_cols if c < width]
        # If a vertical merge was lost, its slave cells read back blank even
        # though every BI data row must carry an effective L5/page/category.
        blank_group_cells = []
        for i in range(1, 1 + n):
            for c in merged_cols:
                if eff[i][c].strip() == "":
                    blank_group_cells.append(f"{col_letter(c + 1)}{i + 1}")
        details["blank_group_cells"] = blank_group_cells[:20]
        if blank_group_cells:
            issues.append(f"BI 有效 L5/页面/分类为空（竖向合并缺失导致从属格为空）: {blank_group_cells[:8]}")
        exp_merges: list[list[int]] = []
        data_rows_eff = eff[1:1 + n]
        for c in merged_cols:
            for i, j in _bi_runs(data_rows_eff, c):
                if j - i > 1:
                    exp_merges.append([i + 1, c, j, c])
        if sorted(exp_merges) != sorted(data_m):
            issues.append(f"BI 竖向合并与分组不一致: expected={[_a1_range_str(m) for m in sorted(exp_merges)]} actual={[_a1_range_str(m) for m in sorted(data_m)]}")
        # DV condition/options preserved
        dv_before = (tab.get("dv") or [])
        details["dv_count"] = len(dv_before) if isinstance(dv_before, list) else dv_before
        details["dv_ranges"] = _dv_ranges(dv_before)
    rules["R06"] = {"ok": not issues, "issues": issues, "details": details}

    # ---------------- R07 L6清单 ----------------
    tab = tabs.get(TAB_L6)
    issues = []
    details = {}
    if tab is None:
        issues.append("缺少页签 2、L6清单")
    else:
        ctx = _common({"title": TAB_L6}, tab)
        raw_mat, width, merges = ctx["raw_mat"], ctx["width"], ctx["merges"]
        eff = _effective_rows(raw_mat, merges)
        data_idx = [i for i in range(1, len(raw_mat)) if _row_nonempty(raw_mat[i])]
        n = len(data_idx)
        details["data_rows"] = n
        details["grid_rows"] = ctx["grid_rows"]
        if data_idx != list(range(1, 1 + n)):
            issues.append(f"L6 存在空白行/非连续数据行: {data_idx[:10]}")
        if ctx["grid_rows"] != 1 + n:
            issues.append(f"L6 grid row_count={ctx['grid_rows']} != 数据行+表头 {1 + n}（尾部空行未删除）")
        actual_codes = [raw_mat[i][3] if width > 3 else "" for i in range(1, 1 + n)]
        details["l6_codes"] = actual_codes
        if l6_expected_codes and actual_codes != l6_expected_codes:
            issues.append("L6 任务编号/顺序与模型 l6_tasks 不一致")
        managed_cols = {0, 1, 2}
        actual_m = _vertical_data_merges(merges, cols=managed_cols, max_col=width)
        # expected merges from effective groups; fall back to L6 code prefix when
        # an A/B merge is missing (so a missing merge is detected, not excused).
        exp_merges = []
        l5_keys = []
        for i in range(1, 1 + n):
            a = eff[i][0] if width > 0 else ""
            if not a and width > 3:
                m = re.match(r"^\s*(\d{3})-", eff[i][3])
                a = m.group(1) if m else ""
            l5_keys.append(a)
        i = 1
        while i <= n:
            j = i + 1
            a_val = l5_keys[i - 1]
            while j <= n and a_val != "" and l5_keys[j - 1] == a_val:
                j += 1
            nonempty_c = [eff[k][2] for k in range(i, j) if width > 2 and eff[k][2] != ""]
            same_c = bool(nonempty_c) and len(set(nonempty_c)) == 1
            if j - i > 1 and a_val != "":
                exp_merges.append([i, 0, j - 1, 0])
                if width > 1:
                    exp_merges.append([i, 1, j - 1, 1])
                if same_c and width > 2:
                    exp_merges.append([i, 2, j - 1, 2])
            i = j
        details["merges"] = [_a1_range_str(m) for m in actual_m]
        details["c_merges"] = [_a1_range_str(m) for m in actual_m if m[1] == 2]
        details["c_merges_expected"] = [_a1_range_str(m) for m in sorted(exp_merges) if m[1] == 2]
        if sorted(actual_m) != sorted(exp_merges):
            missing = [ _a1_range_str(m) for m in sorted(exp_merges) if m not in actual_m]
            extra = [_a1_range_str(m) for m in sorted(actual_m) if m not in exp_merges]
            issues.append(f"L6 A/B/C 合并与分组不一致: missing={missing} extra={extra}")
        # C 列合并（业务场景）必须存在（当有多行同组且场景相同）
        expected_c = [m for m in exp_merges if m[1] == 2]
        actual_c = [m for m in actual_m if m[1] == 2]
        details["c_merges_missing"] = [_a1_range_str(m) for m in expected_c if m not in actual_c]
        if any(m not in actual_c for m in expected_c):
            issues.append("L6 C 列（业务场景）缺少应合并单元格")
        details["scenario_values"] = [eff[i][2] if width > 2 else "" for i in range(1, 1 + n)]
    rules["R07"] = {"ok": not issues, "issues": issues, "details": details}

    # ---------------- R08 业务规则 ----------------
    tab = tabs.get(TAB_BR)
    issues = []
    details = {}
    if tab is None:
        issues.append("缺少页签 3、业务规则")
    else:
        ctx = _common({"title": TAB_BR}, tab)
        raw_mat, width = ctx["raw_mat"], ctx["width"]
        data_idx = [i for i in range(1, len(raw_mat)) if _row_nonempty(raw_mat[i])]
        n = len(data_idx)
        details["data_rows"] = n
        details["grid_rows"] = ctx["grid_rows"]
        if data_idx != list(range(1, 1 + n)):
            issues.append(f"业务规则 存在空白行/非连续数据行: {data_idx[:10]}")
        if ctx["grid_rows"] != 1 + n:
            issues.append(f"业务规则 grid row_count={ctx['grid_rows']} != 数据行+表头 {1 + n}（尾部空行未删除）")
        rule_codes = [raw_mat[i][0] for i in range(1, 1 + n)]
        details["rule_codes"] = rule_codes
        if br_expected_codes and rule_codes != br_expected_codes:
            issues.append("业务规则编号/顺序与模型 business_rules 不一致")
        frozen_rows = ctx["frozen_rows"]
        details["frozen_row_count"] = frozen_rows
        details["frozen_column_count"] = ctx["frozen_cols"]
        if frozen_rows != 1:
            issues.append(f"业务规则 未冻结首行: frozen_row_count={frozen_rows} (expected 1)")
        st = _styles_state(TAB_BR)
        details.update(st)
        issues.extend(st["width_and_style_issues"])
        details["dv_count"] = len(tab.get("dv") or []) if isinstance(tab.get("dv"), list) else tab.get("dv")
    rules["R08"] = {"ok": not issues, "issues": issues, "details": details}

    return {"ok": all(r["ok"] for r in rules.values()), "rules": rules}


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _response_ok(resp: Any) -> bool:
    if not isinstance(resp, Mapping):
        return True  # fake adapters may return None/True
    code = resp.get("code")
    return code in (0, None)


def _run_call(journal: list[dict[str, Any]], rec_base: dict[str, Any], fn: Any, *args: Any) -> tuple[bool, Any]:
    rec = dict(rec_base)
    try:
        resp = fn(*args)
        rec["response"] = resp if isinstance(resp, (dict, list, str, int, float, bool)) or resp is None else str(resp)
        ok = _response_ok(resp)
        rec["ok"] = ok
        if rec["op"] == "set_cell_style":
            upd = _find_key(resp, "updatedCells")
            rec["updatedCells"] = upd
            rec["style_effect_ok"] = bool(ok and (upd is not None and int(upd) > 0))
            ok = ok and bool(rec["style_effect_ok"])
            rec["ok"] = ok
        journal.append(rec)
        return ok, resp
    except Exception as exc:  # noqa: BLE001
        rec["ok"] = False
        rec["error"] = {"type": type(exc).__name__, "message": str(exc)[:400],
                        "stage": getattr(exc, "stage", None), "reason": getattr(exc, "reason", None)}
        journal.append(rec)
        return False, rec["error"]


def format_support_sheet(adapter: Any, support_token: str, model: Any, *,
                         allow_write: bool = False,
                         baseline: Mapping[str, Any] | None = None,
                         baseline_xlsx: str | Path | None = None,
                         protected_tokens: Iterable[str] = (),
                         personalize_file_info: bool = False,
                         revision_date: str | None = None,
                         owner_name: str | None = None) -> dict[str, Any]:
    """Normalize the four support tabs of an online spreadsheet (idempotent).

    Defaults to a pure plan (no write).  With ``allow_write=True`` it executes
    the plan through the product adapter and reads the sheet back, verifying
    values/merges/frozen/grid and recording real write receipts.
    """
    if allow_write and protected_tokens:
        from .write_guard import ProtectedWriteGuard

        ProtectedWriteGuard(protected_tokens).assert_writable(support_token, "format_support_sheet")
    before = read_support_snapshot(adapter, support_token, with_dv=True)
    plan = plan_support_format(model, before, baseline=baseline,
                               baseline_xlsx=baseline_xlsx,
                               personalize_file_info=personalize_file_info,
                               revision_date=revision_date, owner_name=owner_name)
    out: dict[str, Any] = {
        "ok": True, "dry_run": not allow_write, "token": mask_token(support_token),
        "plan": plan, "journal": [], "write_calls": 0, "content_write_calls": 0,
        "tab_ops": {}, "verify": None, "error": None,
    }
    if plan.get("issues"):
        out["ok"] = False
        out["issues"] = list(plan["issues"])
    summary: dict[str, Any] = {}
    for title in SUPPORT_TABS:
        tp = (plan.get("tabs") or {}).get(title) or {}
        if not tp.get("found"):
            continue
        s = {
            "sheet_id": tp.get("sheet_id"), "grid_rows": tp.get("grid_rows"), "data_count": tp.get("data_count"),
            "cell_write_range": (tp.get("cell_write") or {}).get("range"),
            "tail_delete": tp.get("tail_delete"),
            "unmerge": tp.get("unmerge") or [], "merge": tp.get("merge") or [],
            "widths": tp.get("widths") or [], "styles": tp.get("styles") or [],
            "frozen_rows_target": tp.get("frozen_rows_target"),
            "actual_merges": tp.get("actual_merges"), "expected_merges": tp.get("expected_merges"),
        }
        summary[title] = s
    out["tab_ops"] = summary
    if not allow_write:
        out["would_change"] = {
            title: {
                "cell_write": bool((tp.get("cell_write") or {}).get("values")),
                "merge": bool(tp.get("merge")), "unmerge": bool(tp.get("unmerge")),
                "tail_delete": tp.get("tail_delete"),
                "style_width_wrap": bool(tp.get("widths") or tp.get("styles")),
                "frozen": bool(title == TAB_BR and int(tp.get("frozen_rows_before") or 0) != 1),
            } for title, tp in (plan.get("tabs") or {}).items() if tp.get("found")
        }
        return out

    journal: list[dict[str, Any]] = out["journal"]
    out["write_calls"] = 0

    def do(title: str, op: str, target: str, fn: Any, *args: Any, content: bool = True, **extra: Any) -> bool:
        ok, _resp = _run_call(journal, {"phase": "write", "op": op, "title": title, "target": target,
                                        "content": content, **extra}, fn, *args)
        out["write_calls"] = len([r for r in journal if r.get("phase") == "write"])
        if content:
            out["content_write_calls"] = len([r for r in journal if r.get("phase") == "write" and r.get("content")])
        return ok

    failed: dict[str, Any] | None = None
    for title in SUPPORT_TABS:
        tp = (plan.get("tabs") or {}).get(title) or {}
        if not tp.get("found"):
            continue
        sid = str(tp["sheet_id"])
        # 1) unmerge stale/existing data-area merges before writing values
        for rg in tp.get("unmerge") or []:
            if not do(title, "unmerge_cells", rg, adapter.unmerge_cells, support_token, f"{sid}!{rg}"):
                failed = {"title": title, "op": "unmerge_cells", "target": rg}
                break
        if failed:
            break
        # 2) rewrite compacted/sorted rows (only when content differs)
        cw = tp.get("cell_write")
        if cw:
            if not do(title, "batch_update_values", cw["range"], adapter.batch_update_values, support_token,
                      [(f"{sid}!{cw['range']}", cw["values"])], rows=len(cw["values"])):
                failed = {"title": title, "op": "batch_update_values", "target": cw["range"]}
                break
        # 3) rebuild merges
        for rg in tp.get("merge") or []:
            if not do(title, "merge_cells", rg, adapter.merge_cells, support_token, f"{sid}!{rg}"):
                failed = {"title": title, "op": "merge_cells", "target": rg}
                break
        if failed:
            break
        # 4) delete trailing blank rows (1-based inclusive; grid shrinks)
        td = tp.get("tail_delete")
        if td:
            fn = getattr(adapter, "delete_dimension", None)
            if fn is None:
                journal.append({"phase": "write", "op": "delete_dimension", "title": title,
                                "target": f"ROWS {td['start']}:{td['end']}", "content": True, "ok": False,
                                "error": {"type": "AttributeError", "message": "adapter has no delete_dimension"}})
                failed = {"title": title, "op": "delete_dimension", "target": f"ROWS {td['start']}:{td['end']}"}
                break
            if not do(title, "delete_dimension", f"{title}!ROWS:{td['start']}:{td['end']}", fn, support_token, sid,
                      "ROWS", int(td["start"]), int(td["end"])):
                failed = {"title": title, "op": "delete_dimension", "target": f"ROWS {td['start']}:{td['end']}"}
                break
        # 5) column widths (PUT dimension_range) — content=False (layout op, always re-asserted)
        for w in tp.get("widths") or []:
            if not do(title, "set_column_width", f"{w['column']}", adapter.set_column_width, support_token, sid,
                      int(w["start_column"]), int(w["end_column"]), int(w["pixel_size"]), content=False,
                      column=w["column"], pixel_size=w["pixel_size"], target_xlsx_width=w["target_xlsx_width"],
                      xlsx_baseline=w["xlsx_baseline"], factor=w["factor"]):
                failed = {"title": title, "op": "set_column_width", "target": w["column"]}
                break
        if failed:
            break
        # 6) styles (wrap) — content=False
        style_failed = False
        for st in tp.get("styles") or []:
            if not do(title, "set_cell_style", st["range"], adapter.set_cell_style, support_token, sid,
                      st["range"], st["style"], content=False, range=st["range"], style=st["style"]):
                failed = {"title": title, "op": "set_cell_style", "target": st["range"]}
                style_failed = True
                break
        if style_failed:
            break
        # 6b) R35: extend list data-validation to all content rows
        dv_failed = False
        for dvw in tp.get("dv_writes") or []:
            fn = getattr(adapter, "update_data_validation", None)
            if fn is None:
                journal.append({"phase": "write", "op": "update_data_validation", "title": title,
                                "ok": False, "error": {"type": "AttributeError", "message": "adapter has no update_data_validation"}})
                failed = {"title": title, "op": "update_data_validation", "target": ",".join(dvw.get("ranges") or [])}
                dv_failed = True
                break
            if not do(title, "update_data_validation", ",".join(dvw.get("ranges") or []), fn,
                      support_token, sid, dvw["ranges"], dvw["dataValidation"], content=False,
                      ranges=dvw["ranges"], data_validation=dvw["dataValidation"]):
                failed = {"title": title, "op": "update_data_validation", "target": ",".join(dvw.get("ranges") or [])}
                dv_failed = True
                break
        if dv_failed:
            break
        # 6c) R35: content-adaptive row heights (per BI content row)
        rh_failed = False
        _rh_fn = getattr(adapter, "set_row_height", None)
        for rh in tp.get("row_heights") or []:
            if _rh_fn is None:
                break
            if not do(title, "set_row_height", f"ROWS:{rh['row']}", _rh_fn,
                      support_token, sid, int(rh["row"]), int(rh["row"]), int(rh["height"]),
                      content=False, row=int(rh["row"]), height=int(rh["height"])):
                failed = {"title": title, "op": "set_row_height", "target": str(rh["row"])}
                rh_failed = True
                break
        if rh_failed:
            break
        # 7) freeze first row for BR
        if title == TAB_BR and int(tp.get("frozen_rows_before") or 0) != 1:
            props = {"frozenRowCount": 1, "frozenColCount": int(tp.get("frozen_cols") or 0)}
            if not do(title, "update_sheet_properties", "frozenRowCount=1", adapter.update_sheet_properties,
                      support_token, sid, props, content=False, properties=props):
                failed = {"title": title, "op": "update_sheet_properties", "target": "frozenRowCount=1"}
                break
    if failed:
        out["ok"] = False
        out["error"] = failed

    # read back everything readable
    after = read_support_snapshot(adapter, support_token, with_dv=True)
    out["after_meta"] = {
        title: {
            "sheet_id": (t.get("meta") or {}).get("sheet_id"),
            "row_count": ((t.get("meta") or {}).get("grid_properties") or {}).get("row_count"),
            "column_count": ((t.get("meta") or {}).get("grid_properties") or {}).get("column_count"),
            "frozen_row_count": ((t.get("meta") or {}).get("grid_properties") or {}).get("frozen_row_count"),
            "frozen_column_count": ((t.get("meta") or {}).get("grid_properties") or {}).get("frozen_column_count"),
            "merges": _norm_merges((t.get("meta") or {}).get("merges") or []),
            "dv_count": len(t["dv"]) if isinstance(t.get("dv"), list) else None,
        } for title, t in after["tabs"].items()
    }
    out["_after_snapshot"] = after
    out["_before_snapshot"] = before
    if not failed:
        state = check_support_state(model, after, receipts=journal, baseline=plan.get("baseline"),
                                    require_receipts=True)
        # additional before/after invariants: DV conditions preserved, expected effective rows equal
        extra_issues: list[str] = []
        for title in SUPPORT_TABS:
            tp = (plan.get("tabs") or {}).get(title) or {}
            b = before["tabs"].get(title) or {}
            a = after["tabs"].get(title) or {}
            if not tp.get("found") or not a:
                continue
            if _dv_signature(b.get("dv")) != _dv_signature(a.get("dv")):
                extra_issues.append(f"{title}: DV 条件/选项在写入后发生变化")
            # expected effective rows check
            exp_eff = tp.get("expected_effective_rows")
            if exp_eff is not None:
                ctx = _common({"title": title}, a)
                eff = _effective_rows(ctx["raw_mat"], ctx["merges"])
                w = int(tp.get("width") or ctx["width"])
                got = [eff[i][:w] for i in range(1, 1 + len(exp_eff))]
                if [[_cell_str(x).strip() for x in r] for r in got] != [[_cell_str(x).strip() for x in r] for r in exp_eff]:
                    extra_issues.append(f"{title}: 回读有效数据与计划不一致")
                # header untouched
                if [_cell_str(x).strip() for x in ctx["raw_mat"][0]] != [_cell_str(x).strip() for x in tp.get("header", [])]:
                    extra_issues.append(f"{title}: 表头发生变化")
            # before nonempty data content retained (multiset)
            # File-info is explicitly personalized from the FlowModel/date; its
            # expected new content was already checked above, so the old-template
            # content-retention invariant must not apply to it.
            if title == TAB_FILE_INFO:
                continue
            ctx_b = _common({"title": title}, b)
            eff_b = _effective_rows(ctx_b["raw_mat"], ctx_b["merges"])
            data_b = [eff_b[i] for i in range(1, len(eff_b)) if _row_nonempty(ctx_b["raw_mat"][i])]
            if title == TAB_BI:
                # content fields B.. excluding renumbered A
                bef = sorted(tuple(_cell_str(x).strip() for x in r[1:w]) for r in data_b)
                aft = sorted(tuple(_cell_str(x).strip() for x in r[1:w]) for r in eff[1:1 + len(data_b)])
                if bef != aft:
                    extra_issues.append(f"{title}: 数据内容在排序后发生变化（丢失/篡改字段）")
            elif title == TAB_L6:
                bef = sorted(tuple(_cell_str(x).strip() for x in r[3:]) for r in data_b)
                aft = sorted(tuple(_cell_str(x).strip() for x in r[3:]) for r in eff[1:1 + len(data_b)])
                if bef != aft:
                    extra_issues.append(f"{title}: L6 任务列在合并重建后发生变化")
            else:
                bef = sorted(tuple(_cell_str(x).strip() for x in r) for r in data_b)
                aft = sorted(tuple(_cell_str(x).strip() for x in r) for r in eff[1:1 + len(data_b)])
                if bef != aft:
                    extra_issues.append(f"{title}: 内容在空行清理后发生变化")
        state["before_after_issues"] = extra_issues
        state["ok"] = bool(state["ok"] and not extra_issues)
        out["verify"] = state
        out["ok"] = bool(out["ok"] and state["ok"])
    else:
        out["verify"] = check_support_state(model, after, receipts=journal, baseline=plan.get("baseline"),
                                            require_receipts=True)
    return out


def format_support_after_write(adapter: Any, tokens: Any, model: Any, *,
                               allow_write: bool = True,
                               baseline: Mapping[str, Any] | None = None,
                               baseline_xlsx: str | Path | None = None,
                               protected_tokens: Iterable[str] = (),
                               personalize_file_info: bool = False,
                               revision_date: str | None = None,
                               owner_name: str | None = None) -> dict[str, Any]:
    """Post-write hook API for author/refresh projection paths.

    ``tokens`` may be the tokens mapping (``{"support": "<token>", ...}``) or
    the support token string directly.  The template baseline is resolved from
``baseline_xlsx`` / ``FLOW_EXPERT_TEMPLATE_XLSX`` / the explicitly configured local
    template asset, falling back to the measured constants.

    Author/refresh wiring (root / entry_service owner):
        from .support_format import format_support_after_write
        fmt = format_support_after_write(adapter, tokens, model, allow_write=True)
        if not fmt.get("ok"):
            ...  # surface fmt["error"] / fmt["verify"]; never claim success

    Idempotent: a second call performs zero content writes (values / merges /
    row deletions); only style/width properties are re-asserted because Feishu
    exposes no GET for them.
    """
    if isinstance(tokens, Mapping):
        token = tokens.get("support") or tokens.get("support_token")
    else:
        token = tokens
    if not token:
        return {"ok": False, "error": {"code": "SUPPORT_TOKEN_MISSING",
                                       "message": "tokens mapping has no 'support' token"},
                "write_calls": 0, "content_write_calls": 0}
    xlsx = baseline_xlsx if baseline_xlsx is not None else default_template_xlsx_path()
    return format_support_sheet(adapter, str(token), model, allow_write=allow_write,
                                baseline=baseline, baseline_xlsx=xlsx,
                                protected_tokens=protected_tokens,
                                personalize_file_info=personalize_file_info,
                                revision_date=revision_date, owner_name=owner_name)
