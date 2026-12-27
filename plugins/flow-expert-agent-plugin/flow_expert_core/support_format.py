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
import json
import re
import math
import time
import unicodedata
import hashlib
import os
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Iterable, Mapping

from .activity_codes import InvalidActivityCode, normalize_activity_code

__all__ = [
    "SUPPORT_TABS",
    "DEFAULT_TEMPLATE_BASELINE",
    "xlsx_width_to_px",
    "load_template_baseline",
    "default_template_xlsx_path",
    "activity_sequence",
    "validate_owner_name",
    "plan_support_format",
    "read_support_snapshot",
    "format_support_sheet",
    "format_support_after_write",
    "check_support_state",
    "build_template_style_matrix",
    "expected_template_dv_groups",
    "expected_width_targets",
    "template_dv_value_constraints",
    "validate_template_dv_values",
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
        TAB_BI: {"A": 3.66, "B": 8.73, "C": 9.12, "D": 10.48, "E": 23.04, "F": 74.88,
                 "G": 6.48, "H": 6.4, "I": 9.18, "J": 5.8, "K": 6.59, "L": 13.8},
        TAB_L6: {"A": 5.35, "B": 7.94, "C": 13.35, "D": 6.03, "E": 17.97, "F": 44.11,
                 "G": 12.56, "H": 17.52, "I": 12.45, "J": 7.49, "K": 7.23, "L": 9.86},
        TAB_BR: {"A": 4.0, "B": 15.49, "C": 7.15, "D": 15.49, "E": 51.77, "F": 10.31},
    },
}

# Excel width (characters) -> Feishu online pixel size.  Measured against the
# real online template copy (r2520 get_sheet_structure) for every template
# column: Feishu imports xlsx widths as round(chars * 8.869 + 5.3).  The old
# 7.5 factor under-sized every rewritten column (e.g. BR C=116px while the
# inherited B was 143px), which is itself a template-inheritance defect.
PX_PER_XLSX_WIDTH = 8.869
PX_OFFSET = 5.3
ROW_HEIGHT_SCALE = 1.26
WRAP_ENABLED = 2  # Feishu Sheets style: 0/1 no wrap, 2 wrap


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def xlsx_width_to_px(width: float) -> int:
    return int(math.floor(float(width) * PX_PER_XLSX_WIDTH + PX_OFFSET + 0.5))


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

_XLSX_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_TEMPLATE_BORDER_DEFAULT = "#1F2329"


def _norm_hex_color(value: Any) -> str | None:
    """Normalize '#rgb', 'rgb(r, g, b)' and ARGB values to '#RRGGBB'."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    m = re.match(r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", s, re.I)
    if m:
        try:
            return "#" + "".join(f"{max(0, min(255, int(x))):02X}" for x in m.groups())
        except Exception:  # noqa: BLE001
            return None
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 8:
        s = s[2:]
    if re.fullmatch(r"[0-9A-Fa-f]{6}", s):
        return "#" + s.upper()
    return None


def _default_template_cell_style() -> dict[str, Any]:
    return {
        "cell_styles": {
            "word_wrap": "auto-wrap",
            "horizontal_alignment": "center",
            "vertical_alignment": "middle",
            "font_family": "Calibri",
            "font_size": 12,
            "font_weight": "normal",
            "font_color": "#000000",
            "background_color": "#FFFFFF",
        },
        "border_styles": {s: {"style": "none"} for s in ("top", "bottom", "left", "right")},
    }


def _xlsx_side_to_sheet_ai(side_el: ET.Element | None) -> dict[str, Any]:
    if side_el is None or not (side_el.get("style") or "").strip():
        return {"style": "none"}
    raw_style = (side_el.get("style") or "thin").strip().lower()
    if raw_style in ("thin", "medium", "thick"):
        weight, line = raw_style, "solid"
    elif raw_style in ("dashed", "dotted", "double", "hair"):
        weight, line = "thin", raw_style
    else:
        weight, line = "thin", "solid"
    color = None
    color_el = side_el.find(f"{{{_XLSX_NS}}}color")
    if color_el is not None:
        raw = color_el.get("rgb")
        if raw and raw.upper() not in ("00000000", "FF000000"):
            # A fully transparent 00000000 template colour is an authoring
            # artifact in the source asset; the visible template grid uses the
            # dark #1F2329 border shared by the data rows.
            color = _norm_hex_color(raw)
        elif raw and raw.upper() == "FF000000":
            color = _TEMPLATE_BORDER_DEFAULT
    return {"style": line, "weight": weight, "color": color or _TEMPLATE_BORDER_DEFAULT}


def _parse_template_tabs(xlsx_path: Path) -> dict[str, Any]:
    """Read widths, DV, header/data prototype styles and purity from xlsx."""
    ns = f"{{{_XLSX_NS}}}"
    tabs: dict[str, Any] = {}
    with zipfile.ZipFile(xlsx_path) as z:
        names = set(z.namelist())
        # --- shared strings -------------------------------------------------
        sst: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{ns}si"):
                sst.append("".join((t.text or "") for t in si.iter(f"{ns}t")))
        # --- styles ---------------------------------------------------------
        fonts: list[dict[str, Any]] = []
        fills: list[str | None] = []
        borders: list[dict[str, Any]] = []
        xfs: list[dict[str, Any]] = []
        if "xl/styles.xml" in names:
            st_root = ET.fromstring(z.read("xl/styles.xml"))
            _fonts_el = st_root.find(f"{ns}fonts")
            for f in (list(_fonts_el) if _fonts_el is not None else []):
                name_el = f.find(f"{ns}name")
                sz_el = f.find(f"{ns}sz")
                b_el = f.find(f"{ns}b")
                c_el = f.find(f"{ns}color")
                fonts.append({
                    "name": name_el.get("val") if name_el is not None else "Calibri",
                    "size": float(sz_el.get("val")) if sz_el is not None and sz_el.get("val") else 12.0,
                    "bold": bool(b_el is not None and (b_el.get("val") or "1") not in ("0", "false")),
                    "color": _norm_hex_color(c_el.get("rgb")) if c_el is not None else None,
                })
            _fills_el = st_root.find(f"{ns}fills")
            for fl in (list(_fills_el) if _fills_el is not None else []):
                pf = fl.find(f"{ns}patternFill")
                color = None
                if pf is not None and (pf.get("patternType") or "") == "solid":
                    fg = pf.find(f"{ns}fgColor")
                    if fg is not None:
                        raw = fg.get("rgb")
                        if raw:
                            color = _norm_hex_color(raw)
                            if color == "#000000" and raw.upper() == "00000000":
                                color = None
                fills.append(color)
            _borders_el = st_root.find(f"{ns}borders")
            for bd in (list(_borders_el) if _borders_el is not None else []):
                sides = {}
                for side in ("top", "bottom", "left", "right"):
                    sides[side] = _xlsx_side_to_sheet_ai(bd.find(f"{ns}{side}"))
                borders.append(sides)
            xfs_root = st_root.find(f"{ns}cellXfs")
            for xf in (list(xfs_root) if xfs_root is not None else []):
                al = xf.find(f"{ns}alignment")
                xfs.append({
                    "fontId": int(xf.get("fontId") or 0),
                    "fillId": int(xf.get("fillId") or 0),
                    "borderId": int(xf.get("borderId") or 0),
                    "horizontal": al.get("horizontal") if al is not None else None,
                    "vertical": al.get("vertical") if al is not None else None,
                    "wrap": bool(al is not None and (al.get("wrapText") or "0") in ("1", "true", "True")),
                })

        def xf_to_style(idx: int) -> dict[str, Any]:
            if not xfs:
                return _default_template_cell_style()
            xf = xfs[idx] if 0 <= idx < len(xfs) else xfs[0]
            font = fonts[xf["fontId"]] if 0 <= xf["fontId"] < len(fonts) else {}
            fill = fills[xf["fillId"]] if 0 <= xf["fillId"] < len(fills) else None
            border = borders[xf["borderId"]] if 0 <= xf["borderId"] < len(borders) else None
            h = (xf.get("horizontal") or "left").lower()
            h = {"center": "center", "left": "left", "right": "right", "justify": "left"}.get(h, "left")
            v = (xf.get("vertical") or "center").lower()
            v = {"center": "middle", "middle": "middle", "top": "top", "bottom": "bottom"}.get(v, "middle")
            return {
                "cell_styles": {
                    "word_wrap": "auto-wrap" if xf.get("wrap") else "nowrap",
                    "horizontal_alignment": h,
                    "vertical_alignment": v,
                    "font_family": font.get("name") or "Calibri",
                    "font_size": float(font.get("size") or 12.0),
                    "font_weight": "bold" if font.get("bold") else "normal",
                    "font_color": font.get("color") or "#000000",
                    "background_color": fill or "#FFFFFF",
                },
                "border_styles": copy.deepcopy(border) if border else {
                    s: {"style": "none"} for s in ("top", "bottom", "left", "right")
                },
            }

        # --- workbook sheets ------------------------------------------------
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        rid2target = {r.get("Id"): (r.get("Target") or "").lstrip("/") for r in rels}

        def _cell_value(cell: ET.Element) -> str:
            t = cell.get("t") or ""
            if t == "inlineStr":
                return "".join((x.text or "") for x in cell.iter(f"{ns}t"))
            v = cell.find(f"{ns}v")
            raw = (v.text or "") if v is not None and v.text is not None else ""
            if t == "s":
                try:
                    return sst[int(raw)]
                except Exception:  # noqa: BLE001
                    return raw
            if t == "b":
                return "TRUE" if raw == "1" else "FALSE"
            return raw

        _sheets_el = wb.find(f"{ns}sheets")
        for sh in (list(_sheets_el) if _sheets_el is not None else []):
            title = sh.get("name") or ""
            target = rid2target.get(sh.get(f"{{{_XLSX_REL_NS}}}id"), "")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in names:
                continue
            root = ET.fromstring(z.read(target))
            # column widths
            wmap: dict[str, float] = {}
            cols_el = root.find(f"{ns}cols")
            for col in (list(cols_el) if cols_el is not None else []):
                try:
                    mn, mx = int(col.get("min") or 0), int(col.get("max") or 0)
                    w = col.get("width")
                except (TypeError, ValueError):
                    continue
                if w is None or mn <= 0:
                    continue
                for ci in range(mn, min(max(mn, mx), 512) + 1):
                    wmap[col_letter(ci)] = round(float(w), 4)
            # cells
            cells: dict[tuple[int, int], dict[str, Any]] = {}
            sd = root.find(f"{ns}sheetData")
            for row in (list(sd) if sd is not None else []):
                if row.tag != f"{ns}row":
                    continue
                rr = int(row.get("r") or 0)
                if rr <= 0:
                    continue
                cur_c = 0
                for c in row.findall(f"{ns}c"):
                    ref = c.get("r") or ""
                    m = re.match(r"^([A-Z]+)(\d+)$", ref)
                    if m:
                        cc = col_index(m.group(1))
                    else:
                        cur_c += 1
                        cc = cur_c
                    cur_c = cc
                    cells[(rr, cc)] = {
                        "style_idx": int(c.get("s") or 0),
                        "value": _cell_value(c),
                    }
            # header values
            header_cols = [cc for (rr, cc), info in cells.items()
                           if rr == 1 and not _is_blank_cell(info["value"])]
            header_width = max(header_cols) if header_cols else max((cc for (_, cc) in cells), default=0)
            header = [_cell_str(cells.get((1, cc), {}).get("value")) for cc in range(1, header_width + 1)]
            # formatted last row (styled cells or values or explicit row heights)
            formatted_rows = [rr for (rr, cc), info in cells.items()
                              if info["style_idx"] > 0 or not _is_blank_cell(info["value"])]
            formatted_last_row = max(formatted_rows or [1])
            # purity: data area (rows >= 2) must be completely blank
            business_cells = []
            for (rr, cc), info in sorted(cells.items()):
                if rr >= 2 and not _is_blank_cell(info["value"]):
                    business_cells.append(f"{col_letter(cc)}{rr}={str(info['value'])[:24]}")
            # data validations
            dvs: list[dict[str, Any]] = []
            dvs_el = root.find(f"{ns}dataValidations")
            for dv in (list(dvs_el) if dvs_el is not None else []):
                if dv.tag != f"{ns}dataValidation":
                    continue
                typ = (dv.get("type") or "").strip().lower()
                sqref = dv.get("sqref") or ""
                ranges = _normalize_sqref_ranges(sqref)
                allow_blank = str(dv.get("allowBlank") or "0").strip().lower() in ("1", "true")
                f1 = dv.find(f"{ns}formula1")
                formula = (f1.text or "") if f1 is not None else ""
                if typ == "list":
                    cond = _parse_list_formula(formula)
                    options: dict[str, Any] = {"multipleValues": False, "highlightValidData": False}
                elif typ == "date":
                    cond = []
                    options = {"isDatePickerVisibleInCell": True}
                else:
                    cond = []
                    options = {}
                dvs.append({
                    "type": typ, "conditionValues": cond, "options": options,
                    "ranges": ranges, "sqref": sqref, "allowBlank": allow_blank,
                })
            # prototype styles: header row 1 per column; data prototype row 2
            # (fall back to later styled data rows per column if row2 lacks a
            # cell, e.g. an authoring gap in the template).
            header_styles: dict[str, Any] = {}
            data_styles: dict[str, Any] = {}
            for cc in range(1, max(header_width, 1) + 1):
                cl = col_letter(cc)
                hinfo = cells.get((1, cc))
                if hinfo is not None:
                    header_styles[cl] = xf_to_style(hinfo["style_idx"])
                dinfo = cells.get((2, cc))
                if dinfo is not None and (dinfo["style_idx"] > 0 or data_styles.get(cl) is None):
                    data_styles[cl] = xf_to_style(dinfo["style_idx"])
                if cl not in data_styles:
                    for rr in range(3, formatted_last_row + 1):
                        info = cells.get((rr, cc))
                        if info is not None and info["style_idx"] > 0:
                            data_styles[cl] = xf_to_style(info["style_idx"])
                            break
                if cl not in data_styles:
                    data_styles[cl] = _default_template_cell_style()
                if cl not in header_styles:
                    header_styles[cl] = copy.deepcopy(data_styles[cl])
            tabs[title] = {
                "title": title,
                "widths": wmap,
                "header": header,
                "header_width": header_width,
                "formatted_last_row": formatted_last_row,
                "dv": dvs,
                "header_styles": header_styles,
                "data_styles": data_styles,
                "business_cells": business_cells,
                "row_count": formatted_last_row,
                "col_count": header_width,
                "freeze": {"rows": 0, "cols": 0},
            }
    return tabs


def _parse_list_formula(formula: str) -> list[str]:
    raw = (formula or "").strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        raw = raw[1:-1].replace('""', '"')
    if not raw:
        return []
    return [part for part in raw.split(",")]


def _normalize_sqref_ranges(sqref: str) -> list[str]:
    out: list[str] = []
    for token in str(sqref or "").split():
        a = token.split("!")[-1].strip().upper()
        m = re.match(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$", a)
        if not m:
            continue
        c1, r1 = m.group(1), int(m.group(2))
        c2, r2 = (m.group(3), int(m.group(4))) if m.group(3) else (c1, r1)
        out.append(f"{c1}{min(r1, r2)}:{c2}{max(r1, r2)}")
    return out


def load_template_baseline(xlsx_path: str | Path | None = None) -> dict[str, Any]:
    """Measure the support template xlsx (read-only) or fall back to constants."""
    if xlsx_path is not None:
        p = Path(xlsx_path)
        if not p.is_file():
            base = copy.deepcopy(DEFAULT_TEMPLATE_BASELINE)
            base.update({"valid": False, "tabs": {},
                         "issues": [f"TEMPLATE_UNREADABLE: 模板文件不存在: {p}"]})
            return base
        try:
            tabs = _parse_template_tabs(p)
        except Exception as exc:  # noqa: BLE001
            base = copy.deepcopy(DEFAULT_TEMPLATE_BASELINE)
            base.update({"valid": False, "tabs": {},
                         "source_path": str(p),
                         "issues": [f"TEMPLATE_UNREADABLE: {type(exc).__name__}: {exc}"]})
            return base
        widths = {title: dict(tab.get("widths") or {}) for title, tab in tabs.items()}
        issues: list[str] = []
        for title in SUPPORT_TABS:
            tab = tabs.get(title)
            if tab is None:
                issues.append(f"TEMPLATE_INVALID: 缺少页签 {title}")
                continue
            if tab.get("business_cells"):
                issues.append(
                    f"TEMPLATE_HAS_BUSINESS_CONTENT: {title} 数据区含业务内容: "
                    f"{tab['business_cells'][:5]}"
                )
            if title in (TAB_BI, TAB_L6, TAB_BR) and not tab.get("dv"):
                issues.append(f"TEMPLATE_DV_MISSING: {title} 模板缺少数据验证定义")
        return {
            "source": "template_xlsx_measured",
            "source_path": str(p),
            "source_sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "widths": widths,
            "tabs": tabs,
            "valid": not issues,
            "issues": issues,
        }
    return copy.deepcopy(DEFAULT_TEMPLATE_BASELINE)


def default_template_xlsx_path() -> str | None:
    """Locate the real support template asset (read-only baseline) if present."""
    candidates = []
    env = os.environ.get("FLOW_EXPERT_TEMPLATE_XLSX")
    if env:
        candidates.append(Path(env))
    candidates.append(Path(__file__).resolve().parent / "assets" / "templates" / "流程支撑文件.xlsx")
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
# Template contract helpers (DV / styles / widths / structure)
# ---------------------------------------------------------------------------

def _norm_dv_range(rng: Any) -> str | None:
    s = str(rng or "").split("!")[-1].strip().upper()
    m = re.match(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$", s)
    if not m:
        return None
    c1, r1 = m.group(1), int(m.group(2))
    c2, r2 = (m.group(3), int(m.group(4))) if m.group(3) else (c1, r1)
    return f"{c1}{min(r1, r2)}:{c2}{max(r1, r2)}"


def _dv_ranges_coverage(ranges: Iterable[Any]) -> set[tuple[str, int]]:
    cov: set[tuple[str, int]] = set()
    for rng in ranges or []:
        s = str(rng or "").split("!")[-1].strip().upper()
        m = re.match(r"^([A-Z]+)(\d+):([A-Z]+)(\d+)$", s)
        if not m:
            continue
        c1, r1, c2, r2 = col_index(m.group(1)), int(m.group(2)), col_index(m.group(3)), int(m.group(4))
        for c in range(min(c1, c2), max(c1, c2) + 1):
            for rr in range(min(r1, r2), max(r1, r2) + 1):
                cov.add((col_letter(c), rr))
    return cov


def _expand_template_dv_ranges(template_ranges: Iterable[Any], data_last_row: int,
                               template_last_row: int) -> list[str]:
    """Extend a template DV group to every content row without stealing holes.

    * a single-cell range (``K2``) stays fixed;
    * a range starting at row 2 is the open main range -> col2:col{last};
    * a range running past the template's formatted data area (``K6:K40``)
      is a tail range -> col{r1}:col{last};
    * a bounded inner range inside the template data area (``K3:K5``) keeps
      its bounds, clamped to the current last row.
    """
    out: list[str] = []
    if data_last_row < 2:
        return out
    for rng in template_ranges or []:
        s = str(rng or "").split("!")[-1].strip().upper()
        m = re.match(r"^([A-Z]+)(\d+):([A-Z]+)(\d+)$", s)
        if not m:
            continue
        ca, ra, cb, rb = m.group(1), int(m.group(2)), m.group(3), int(m.group(4))
        if col_index(ca) != col_index(cb):
            cols = [col_letter(c) for c in range(col_index(ca), col_index(cb) + 1)]
        else:
            cols = [ca]
        r1, r2 = min(ra, rb), max(ra, rb)
        for col in cols:
            if r1 == r2:
                if r1 >= 2 and r1 <= data_last_row:
                    out.append(f"{col}{r1}:{col}{r1}")
            elif r1 <= 2:
                out.append(f"{col}2:{col}{max(data_last_row, 2)}")
            elif r2 > template_last_row:
                if data_last_row >= r1:
                    out.append(f"{col}{r1}:{col}{data_last_row}")
            else:
                end = min(r2, data_last_row)
                if end >= r1:
                    out.append(f"{col}{r1}:{col}{end}")
    return out


def expected_template_dv_groups(base_tab: Mapping[str, Any] | None, data_last_row: int) -> list[dict[str, Any]]:
    """Expected DV groups (type/options/ranges) derived from the template."""
    if not isinstance(base_tab, Mapping):
        return []
    last_formatted = int(base_tab.get("formatted_last_row") or 1)
    groups: list[dict[str, Any]] = []
    for g in base_tab.get("dv") or []:
        if not isinstance(g, Mapping):
            continue
        typ = str(g.get("type") or "list")
        cond = [str(x) for x in (g.get("conditionValues") or [])]
        target = _expand_template_dv_ranges(g.get("ranges") or [], data_last_row, last_formatted)
        groups.append({
            "type": typ,
            "conditionValues": cond,
            "ranges": sorted(target),
            "coverage": sorted([f"{c}{r}" for c, r in _dv_ranges_coverage(target)]),
        })
    return groups


def _normalize_online_dv(dvs: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(dvs, list):
        return out
    for d in dvs:
        if not isinstance(d, Mapping):
            continue
        typ = str(d.get("dataValidationType") or d.get("type") or "")
        raw_cond = d.get("conditionValues")
        cond = [str(x) for x in raw_cond] if isinstance(raw_cond, list) else []
        ranges = []
        for r in d.get("ranges") or []:
            nr = _norm_dv_range(r)
            if nr:
                ranges.append(nr)
        out.append({
            "type": typ,
            "conditionValues": cond,
            "options": copy.deepcopy(d.get("options") or {}),
            "ranges": sorted(set(ranges)),
            "coverage": _dv_ranges_coverage(ranges),
        })
    return out


def _dv_options_for_write(existing: Mapping[str, Any] | None, cond: list[str]) -> dict[str, Any]:
    if not isinstance(existing, Mapping):
        return {"multipleValues": False, "highlightValidData": False}
    opts = existing.get("options") if isinstance(existing.get("options"), Mapping) else {}
    multiple = bool(opts.get("multipleValues", False))
    highlight = bool(opts.get("highlightValidData", False))
    out: dict[str, Any] = {"multipleValues": multiple, "highlightValidData": highlight}
    if highlight:
        colors = opts.get("colors")
        if not isinstance(colors, list) or len(colors) != len(cond):
            cmap = opts.get("colorValueMap") if isinstance(opts.get("colorValueMap"), Mapping) else {}
            colors = [cmap.get(str(v)) for v in cond]
        if colors and all(isinstance(c, str) and c for c in colors):
            out["colors"] = list(colors)
        else:
            out["highlightValidData"] = False
            out.pop("colors", None)
    return out


def _plan_dv(tab_plan: dict[str, Any], tab: Mapping[str, Any], base_tab: Mapping[str, Any] | None,
             data_last_row: int, issues: list[str]) -> None:
    """Plan DV restoration from the template contract (independent of online state)."""
    if not isinstance(base_tab, Mapping) or not base_tab.get("dv"):
        tab_plan["dv_writes"] = []
        tab_plan["dv_expected"] = []
        return
    title = str(tab_plan.get("title") or "")
    expected = expected_template_dv_groups(base_tab, data_last_row)
    # Fail closed if the template's own range layout leaves a column gap.
    cols = sorted({c for g in expected for c, _r in _dv_ranges_coverage(g["ranges"])})
    all_cov: set[tuple[str, int]] = set()
    for g in expected:
        cov = _dv_ranges_coverage(g["ranges"])
        all_cov |= cov
    gaps = []
    if data_last_row >= 2:
        for col in cols:
            for rr in range(2, data_last_row + 1):
                if (col, rr) not in all_cov:
                    gaps.append(f"{col}{rr}")
    if gaps:
        issues.append(f"{title}: 模板DV覆盖存在缺口: {gaps[:8]}")
    existing = _normalize_online_dv(tab.get("dv") if isinstance(tab, Mapping) else [])
    writes: list[dict[str, Any]] = []
    for g in expected:
        exp_cov = _dv_ranges_coverage(g["ranges"])
        best = None
        best_score = -1
        for ex in existing:
            if ex["type"] != g["type"]:
                continue
            if g["type"] == "list" and ex["conditionValues"] != g["conditionValues"]:
                continue
            overlap = len(ex["coverage"] & exp_cov)
            same_ranges = set(ex["ranges"]) == set(g["ranges"])
            if overlap <= 0 and not same_ranges:
                continue
            score = overlap * 2 + (1 if same_ranges else 0)
            if score > best_score:
                best, best_score = ex, score
        # List groups are (re)asserted after value/merge writes every run so a
        # value write that silently clears DV cannot survive.  Date validation
        # is only written when missing/not covering the data rows (the public
        # update doc only documents list type; avoid touching a valid date DV).
        if g["type"] == "date":
            need_write = best is None or set(best["ranges"]) != set(g["ranges"])
        else:
            need_write = True
        if not need_write:
            continue
        if g["type"] == "date":
            dv_payload: dict[str, Any] = {"options": {"isDatePickerVisibleInCell": True}}
        else:
            dv_payload = {
                "conditionValues": list(g["conditionValues"]),
                "options": _dv_options_for_write(best, list(g["conditionValues"])),
            }
        writes.append({
            "type": g["type"],
            "ranges": list(g["ranges"]),
            "dataValidation": dv_payload,
        })
    tab_plan["dv_writes"] = writes
    tab_plan["dv_expected"] = [
        {"type": g["type"], "conditionValues": g["conditionValues"], "ranges": g["ranges"]}
        for g in expected
    ]


def _template_list_dv_cells(base_tab: Mapping[str, Any] | None,
                            data_last_row: int) -> dict[tuple[str, int], dict[str, Any]]:
    """Map every data-area cell covered by a template list DV to its options."""
    if not isinstance(base_tab, Mapping) or not base_tab.get("dv"):
        return {}
    header = list(base_tab.get("header") or [])
    base_groups = [g for g in (base_tab.get("dv") or []) if isinstance(g, Mapping)]
    expected = expected_template_dv_groups(base_tab, data_last_row)
    cells: dict[tuple[str, int], dict[str, Any]] = {}
    for bg, eg in zip(base_groups, expected):
        if eg.get("type") != "list":
            continue
        opts = [str(o).strip() for o in (eg.get("conditionValues") or [])]
        allow_blank = bool(bg.get("allowBlank", True))
        for col, row in _dv_ranges_coverage(eg.get("ranges") or []):
            if row < 2 or row > data_last_row:
                continue
            ci = col_index(col)
            hdr = str(header[ci - 1]) if 0 < ci <= len(header) else ""
            cells[(col, row)] = {
                "column": col, "row": row, "header": hdr,
                "options": opts, "allowBlank": allow_blank,
            }
    return cells


def template_dv_value_constraints(base_tab: Mapping[str, Any] | None,
                                  data_last_row: int) -> dict[str, dict[str, Any]]:
    """Column -> template dropdown options/header summary for value compliance."""
    cells = _template_list_dv_cells(base_tab, data_last_row)
    out: dict[str, dict[str, Any]] = {}
    for (col, row), meta in sorted(cells.items()):
        rec = out.setdefault(col, {
            "column": col, "header": meta["header"],
            "options": [], "allowBlank": True, "rows": 0,
        })
        if meta["options"] not in rec["options"]:
            rec["options"].append(meta["options"])
        rec["allowBlank"] = bool(rec["allowBlank"] and meta["allowBlank"])
        rec["rows"] += 1
    return out


def validate_template_dv_values(title: str, header: Iterable[Any], data_rows: Iterable[Iterable[Any]],
                                base_tab: Mapping[str, Any] | None, data_last_row: int,
                                *, phase: str = "planned") -> dict[str, Any]:
    """Validate every data-row value against the template's list DV options.

    Generic: columns and allowed options come exclusively from the template
    contract (no hard-coded H/BI columns).  Illegal values fail closed and are
    never rewritten automatically.
    """
    constraints = _template_list_dv_cells(base_tab, data_last_row)
    rows = [list(r or []) for r in (data_rows or [])]
    violations: list[dict[str, Any]] = []
    if constraints:
        for (col, row), meta in sorted(constraints.items(), key=lambda kv: (kv[0][1], col_index(kv[0][0]))):
            ri = row - 2
            raw = rows[ri][col_index(col) - 1] if 0 <= ri < len(rows) and col_index(col) - 1 < len(rows[ri]) else ""
            value = "" if raw is None else str(raw).strip()
            opts = meta["options"]
            if value == "":
                if meta["allowBlank"]:
                    continue
                violations.append({
                    "title": title, "phase": phase,
                    "cell": f"{col}{row}", "column": col, "row": row,
                    "header": meta["header"], "value": "",
                    "allowedOptions": opts, "reason": "blank_not_allowed",
                })
                continue
            if value not in opts:
                violations.append({
                    "title": title, "phase": phase,
                    "cell": f"{col}{row}", "column": col, "row": row,
                    "header": meta["header"], "value": value[:120],
                    "allowedOptions": opts, "reason": "not_in_options",
                })
    return {
        "ok": not violations,
        "title": title,
        "phase": phase,
        "checked": len(constraints),
        "violation_count": len(violations),
        "violations": violations,
        "constraints": template_dv_value_constraints(base_tab, data_last_row),
    }


def _plan_dv_value_validation(tab_plan: dict[str, Any], header: Iterable[Any],
                              data_rows: Iterable[Iterable[Any]],
                              base_tab: Mapping[str, Any] | None,
                              issues: list[str], title: str) -> None:
    rows = [list(r or []) for r in (data_rows or [])]
    res = validate_template_dv_values(title, header, rows, base_tab, 1 + len(rows), phase="planned")
    tab_plan["dv_value_checked"] = res["checked"]
    tab_plan["dv_value_violation_count"] = res["violation_count"]
    tab_plan["dv_value_violations"] = res["violations"][:100]
    if res["constraints"]:
        tab_plan["dv_value_constraints"] = res["constraints"]
    if res["violations"]:
        sample = res["violations"][:5]
        sample_txt = "; ".join(
            f"{v['cell']}({v['header']})={v['value']!r} not in {v['allowedOptions']}"
            for v in sample
        )
        issues.append(
            f"DV_VALUE_INVALID: {title}: {res['violation_count']} 个数据行下拉值不在模板允许选项内，"
            f"拒绝写入/假绿: {sample_txt}"
        )


def _verify_dv_values(title: str, header: Iterable[Any], data_rows: Iterable[Iterable[Any]],
                      base_tab: Mapping[str, Any] | None, data_last_row: int) -> tuple[list[str], dict[str, Any]]:
    issues: list[str] = []
    details: dict[str, Any] = {}
    res = validate_template_dv_values(title, header, data_rows, base_tab, data_last_row, phase="readback")
    if not res["constraints"]:
        return issues, details
    details["dv_value_checked"] = res["checked"]
    details["dv_value_violation_count"] = res["violation_count"]
    details["dv_value_violations"] = res["violations"][:50]
    details["dv_value_constraints"] = res["constraints"]
    if res["violations"]:
        sample = "; ".join(
            f"{v['cell']}({v['header']})={v['value']!r} not in {v['allowedOptions']}"
            for v in res["violations"][:5]
        )
        issues.append(
            f"{title}: 模板下拉值不合规（回读）: {res['violation_count']} 个数据行值不在模板选项内: {sample}"
        )
    return issues, details


def _style_for_column(base_tab: Mapping[str, Any], kind: str, col: str) -> dict[str, Any]:
    styles = base_tab.get(kind)
    if isinstance(styles, Mapping):
        got = styles.get(col)
        if isinstance(got, Mapping):
            return copy.deepcopy(dict(got))
        for v in styles.values():
            if isinstance(v, Mapping):
                return copy.deepcopy(dict(v))
    return _default_template_cell_style()


def build_template_style_matrix(base_tab: Mapping[str, Any], data_count: int,
                                width: int) -> list[list[dict[str, Any]]]:
    """Build the full expected sheet_ai style matrix: row1 header + data rows."""
    w = max(1, int(width))
    n = max(0, int(data_count))
    header = [_style_for_column(base_tab, "header_styles", col_letter(c)) for c in range(1, w + 1)]
    rows: list[list[dict[str, Any]]] = [header]
    data_proto = [_style_for_column(base_tab, "data_styles", col_letter(c)) for c in range(1, w + 1)]
    for _ in range(n):
        rows.append(copy.deepcopy(data_proto))
    return rows


def _style_chunks(data_count: int, width: int, chunk_rows: int = 20) -> list[dict[str, Any]]:
    total = 1 + max(0, int(data_count))
    last_col = col_letter(max(1, int(width)))
    chunks = []
    start = 1
    while start <= total:
        end = min(total, start + chunk_rows - 1)
        chunks.append({"range": f"A{start}:{last_col}{end}", "start_row": start, "end_row": end})
        start = end + 1
    return chunks


def expected_width_targets(title: str, base: Mapping[str, Any]) -> dict[str, tuple[float, int]]:
    """Expected online pixel width for every column the formatter owns."""
    base_tab = (base.get("tabs") or {}).get(title) or {}
    widths = base_tab.get("widths") or (base.get("widths") or {}).get(title) or {}
    header = base_tab.get("header") or []
    out: dict[str, tuple[float, int]] = {}
    if title == TAB_FILE_INFO:
        base_e = float(widths.get("E", 60.0))
        target = round(base_e * 2.0, 4)
        out["E"] = (target, xlsx_width_to_px(target))
        return out
    has_contract = bool(base.get("tabs"))
    if title in (TAB_BI, TAB_L6) and not has_contract:
        return out
    header_cols = len(header) if header else len(widths)
    if title != TAB_BR or has_contract:
        for col, w in widths.items():
            if col_index(col) > header_cols:
                continue
            out[col] = (round(float(w), 4), xlsx_width_to_px(float(w)))
    if title == TAB_BR:
        base_b = float(widths.get("B", 15.493))
        base_e = float(widths.get("E", 51.7746))
        out["C"] = (round(base_b, 4), xlsx_width_to_px(round(base_b, 4)))
        out["E"] = (round(base_e * 2.0, 4), xlsx_width_to_px(round(base_e * 2.0, 4)))
    return out


def _parse_style_readback(raw: Any) -> dict[str, Any]:
    """Convert sheet_ai get_cell_ranges output to {'A1': {cell_styles,border_styles}}."""
    out: dict[str, Any] = {"cells": {}, "has_more": False, "range": None, "truncated": False}
    if not isinstance(raw, Mapping):
        return {"cells": {}, "has_more": False, "range": None, "truncated": True}
    out["has_more"] = bool(raw.get("has_more"))
    ranges = raw.get("ranges") or []
    if not ranges or not isinstance(ranges[0], Mapping):
        return out
    r0 = ranges[0]
    out["range"] = r0.get("actual_range") or r0.get("range")
    row_indices = [int(x) for x in (r0.get("row_indices") or [])]
    col_indices = [str(x).upper() for x in (r0.get("col_indices") or [])]
    cells = r0.get("cells") or []
    for i, rr in enumerate(row_indices):
        line = cells[i] if i < len(cells) and isinstance(cells[i], list) else []
        for j, cl in enumerate(col_indices):
            cell = line[j] if j < len(line) and isinstance(line[j], Mapping) else {}
            out["cells"][f"{cl}{rr}"] = {
                "cell_styles": copy.deepcopy(cell.get("cell_styles") or {}),
                "border_styles": copy.deepcopy(cell.get("border_styles") or {}),
            }
    return out


def _parse_dim_ranges(items: Any, *, numeric: bool) -> dict[int, int]:
    out: dict[int, int] = {}
    for item in items or []:
        if not isinstance(item, Mapping):
            continue
        rg = str((item.get("rows") if numeric else item.get("cols")) or "")
        try:
            a, b = (rg.split(":", 1) + [rg.split(":", 1)[0]])[:2]
            if numeric:
                start, end = int(a), int(b)
            else:
                start, end = col_index(a.strip()), col_index(b.strip())
            val = item.get("height" if numeric else "width")
            if val is None:
                continue
            v = int(round(float(val)))
        except Exception:  # noqa: BLE001
            continue
        for x in range(start, min(end, start + 500) + 1):
            out[x] = v
    return out


def _compare_style_cell(expected: Mapping[str, Any], actual: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    exp_st = expected.get("cell_styles") if isinstance(expected.get("cell_styles"), Mapping) else {}
    exp_bd = expected.get("border_styles") if isinstance(expected.get("border_styles"), Mapping) else {}
    got = actual if isinstance(actual, Mapping) else {}
    got_st = got.get("cell_styles") if isinstance(got.get("cell_styles"), Mapping) else {}
    got_bd = got.get("border_styles") if isinstance(got.get("border_styles"), Mapping) else {}
    mismatches: list[dict[str, Any]] = []
    # text attributes
    for key in ("word_wrap", "vertical_alignment"):
        if exp_st.get(key) is not None and got_st.get(key) != exp_st.get(key):
            mismatches.append({"field": key, "expected": exp_st.get(key), "actual": got_st.get(key)})
    if "horizontal_alignment" in exp_st:
        exp_h = exp_st.get("horizontal_alignment") or "left"
        got_h = got_st.get("horizontal_alignment") or "left"
        if got_h != exp_h:
            mismatches.append({"field": "horizontal_alignment", "expected": exp_h, "actual": got_h})
    if exp_st.get("font_weight") is not None:
        exp_w = exp_st.get("font_weight") or "normal"
        got_w = got_st.get("font_weight") or "normal"
        if got_w != exp_w:
            mismatches.append({"field": "font_weight", "expected": exp_w, "actual": got_w})
    if exp_st.get("font_size") is not None:
        try:
            exp_sz = float(exp_st.get("font_size"))
            got_sz = float(got_st.get("font_size")) if got_st.get("font_size") is not None else 12.0
            if abs(got_sz - exp_sz) > 0.01:
                mismatches.append({"field": "font_size", "expected": exp_sz, "actual": got_st.get("font_size")})
        except (TypeError, ValueError):
            mismatches.append({"field": "font_size", "expected": exp_st.get("font_size"), "actual": got_st.get("font_size")})
    if exp_st.get("font_family"):
        exp_f = str(exp_st.get("font_family")).strip()
        got_f = str(got_st.get("font_family") or "").strip()
        if exp_f.casefold() not in ("calibri", "") and got_f.casefold() != exp_f.casefold():
            mismatches.append({"field": "font_family", "expected": exp_f, "actual": got_f or None})
    exp_color = _norm_hex_color(exp_st.get("font_color")) or "#000000"
    got_color = _norm_hex_color(got_st.get("font_color")) or "#000000"
    if got_color != exp_color:
        mismatches.append({"field": "font_color", "expected": exp_color, "actual": got_color})
    exp_bg = _norm_hex_color(exp_st.get("background_color")) or "#FFFFFF"
    got_bg = _norm_hex_color(got_st.get("background_color")) or "#FFFFFF"
    if got_bg != exp_bg:
        mismatches.append({"field": "background_color", "expected": exp_bg, "actual": got_bg})
    # borders
    for side in ("top", "bottom", "left", "right"):
        exp_side = exp_bd.get(side) if isinstance(exp_bd.get(side), Mapping) else {"style": "none"}
        got_side = got_bd.get(side) if isinstance(got_bd.get(side), Mapping) else {"style": "none"}
        exp_style = str(exp_side.get("style") or "none").lower()
        got_style = str(got_side.get("style") or "none").lower()
        if exp_style == "none":
            if got_style not in ("none", ""):
                mismatches.append({"field": f"border.{side}.style", "expected": "none", "actual": got_side.get("style")})
            continue
        if got_style != exp_style:
            mismatches.append({"field": f"border.{side}.style", "expected": exp_style, "actual": got_side.get("style")})
            continue
        if exp_side.get("weight") and str(got_side.get("weight") or "").lower() != str(exp_side.get("weight")).lower():
            mismatches.append({"field": f"border.{side}.weight", "expected": exp_side.get("weight"), "actual": got_side.get("weight")})
        exp_c = _norm_hex_color(exp_side.get("color")) or _TEMPLATE_BORDER_DEFAULT
        got_c = _norm_hex_color(got_side.get("color")) or ""
        if got_c != exp_c:
            mismatches.append({"field": f"border.{side}.color", "expected": exp_c, "actual": got_c or None})
    return mismatches


def _compare_style_matrix(expected: list[list[dict[str, Any]]], cells_map: Mapping[str, Any],
                          width: int, total_rows: int | None = None) -> list[dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    rows = total_rows if total_rows is not None else len(expected)
    for r in range(1, min(rows, len(expected)) + 1):
        for c in range(1, min(width, len(expected[r - 1])) + 1):
            ref = f"{col_letter(c)}{r}"
            for m in _compare_style_cell(expected[r - 1][c - 1], cells_map.get(ref)):
                mismatches.append({"cell": ref, **m})
    return mismatches


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------

def _width_specs(tab_plan: dict[str, Any], baseline: Mapping[str, Any]) -> None:
    title = tab_plan["title"]
    widths = (baseline.get("widths") or {}).get(title) or {}
    base_tab = (baseline.get("tabs") or {}).get(title) or {}
    header = base_tab.get("header") or []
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
        header_cols = len(header) if header else len(widths)
        if base_tab:
            for col, w in widths.items():
                if col_index(col) > header_cols:
                    continue
                if col in ("C", "E"):
                    continue
                specs.append({
                    "column": col, "start_column": col_index(col), "end_column": col_index(col),
                    "xlsx_baseline": float(w), "target_xlsx_width": round(float(w), 4),
                    "factor": 1.0, "pixel_size": xlsx_width_to_px(float(w)),
                })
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
    elif title in (TAB_BI, TAB_L6) and base_tab:
        # Inherit every template column width (including newly appended rows).
        header_cols = len(header) if header else len(widths)
        for col, w in widths.items():
            if col_index(col) > header_cols:
                continue
            specs.append({
                "column": col, "start_column": col_index(col), "end_column": col_index(col),
                "xlsx_baseline": float(w), "target_xlsx_width": round(float(w), 4),
                "factor": 1.0, "pixel_size": xlsx_width_to_px(float(w)),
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


_OWNER_NAME_PLACEHOLDERS = frozenset({
    "用户", "当前用户", "用户本人", "流程专家", "流程助手", "助手", "ai助手",
    "智能助手", "助手ai", "ai", "系统", "系统管理员", "机器人", "机器人账号",
    "eagle's agent", "eagle’s agent", "eagles agent", "兵哥", "测试用户", "测试",
    "测试人员", "示例用户", "示例", "demo", "test", "tester", "unknown", "none",
    "null", "n/a", "na", "-", "—", "待确认", "待补充", "占位",
})


def validate_owner_name(owner_name: Any) -> str:
    """Return the real owner display name or raise ``OWNER_NAME_REQUIRED``.

    File-info personalisation must carry the current user's authenticated
    display name (or an explicitly supplied real operator name).  Empty values
    and generic role/placeholder labels are rejected; the product must never
    silently fall back to ``用户`` or another canned label.
    """
    raw = unicodedata.normalize("NFKC", str(owner_name if owner_name is not None else "")).strip()
    collapsed = re.sub(r"\s+", " ", raw).strip()
    key = collapsed.casefold()
    if not collapsed or key in _OWNER_NAME_PLACEHOLDERS:
        raise ValueError(
            "OWNER_NAME_REQUIRED: 文件说明拟制/修订责任人必须显式提供当前用户的真实飞书账号显示名，"
            f"不能为空或占位/角色词：{owner_name!r}"
        )
    return collapsed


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
    owner = validate_owner_name(owner_name) if personalize else ""
    if personalize and model is not None:
        proc = getattr(model, "process", None)
        proc_name = str(getattr(proc, "name", "") or getattr(proc, "code", "") or "").strip()
        meta = getattr(model, "meta", None) or {}
        doc_date = str(meta.get("date") or "").strip() if isinstance(meta, Mapping) else ""
        if revision_date:
            doc_date = str(revision_date).strip()
        note = "依据来源文件与质量意见报告拟制，含已明确事项；最终以业务定稿为准。"
        rows = []
        for i, file_name in enumerate((TAB_BI, TAB_L6, TAB_BR)):
            rows.append([
                proc_name if i == 0 else "",
                file_name, owner, doc_date, note,
            ])
        if proc_name:
            cur_rows = [
                ([_cell_str(eff[i][j]).strip() if j < len(eff[i]) else "" for j in range(5)]
                 if i < len(eff) else [""] * 5)
                for i in range(1, 4)
            ]
            merged_rows = _planned_effective_rows(
                list(tab_plan.get("header") or []), rows,
                list(ctx.get("merges") or []),
                int(ctx.get("width") or 5),
            )
            want_rows = [
                [_cell_str(merged_rows[i][j]).strip() if j < len(merged_rows[i]) else ""
                 for j in range(5)]
                for i in range(3)
            ] if len(merged_rows) >= 3 else []
            # Idempotent: a second run on already-personalised rows performs
            # zero content writes; layout/style verification still runs.
            tab_plan["cell_write"] = None if cur_rows == want_rows else {
                "range": "A2:E4", "values": rows
            }
            # The template keeps a vertical merge on column A (rows 2..4).
            # After writing, readback expands merged slave cells from their
            # master, so the expected effective rows must apply the same
            # existing merges; otherwise verification compares "" with the
            # master's process name and falsely reports a mismatch.
            tab_plan["expected_effective_rows"] = merged_rows
            tab_plan["file_info_personalized"] = True
            last_row = max(last_row, 1 + len(rows))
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
    _width_specs(tab_plan, baseline)
    # R35: content-adaptive heights for EVERY BI content row (including rows 2..8).
    tab_plan["row_heights"] = _adaptive_row_heights(rep_rows, baseline, TAB_BI)
    _bi_base = (baseline.get("tabs") or {}).get(TAB_BI) or {}
    _plan_dv_value_validation(tab_plan, header, rep_rows, _bi_base, issues, TAB_BI)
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


def _l6_l5_code_from_row(row: list[str], width: int) -> str:
    """Resolve the L5 code for one effective L6 row.

    Column A is authoritative when present (legacy spellings normalised to
    canonical two digits).  When A is blank, the L6 code prefix is used as a
    fallback; both two-digit (``01-01``) and historical three-digit
    (``001-01``) prefixes are accepted.  An unresolvable row yields ``""`` and
    is never merged or given a fabricated code.
    """
    if width > 0:
        raw = str(row[0] if row[0] is not None else "").strip()
        if raw:
            try:
                return normalize_activity_code(raw)
            except InvalidActivityCode:
                return raw
    if width > 3:
        code = str(row[3] if row[3] is not None else "").strip()
        m = re.match(r"^\s*(\d{2,3})\s*[-_]", code)
        candidate = m.group(1) if m else code
        try:
            return normalize_activity_code(candidate)
        except InvalidActivityCode:
            return ""
    return ""


def _l6_merge_runs(eff_rows: list[list[str]], width: int) -> list[dict[str, Any]]:
    """Group effective L6 rows by consecutive identical L5 (A/B) groups.

    Shared by ``_plan_l6`` and the read-back verifier so expected merges,
    expected effective rows and reported groups can never drift apart.
    Column A or the L6-code prefix identifies the L5; a non-empty B text that
    differs from the group's B also starts a new group (A/B must agree).
    """
    raw_runs: list[dict[str, Any]] = []
    for idx, row in enumerate(eff_rows):
        key = _l6_l5_code_from_row(row, width)
        b = str(row[1] if width > 1 and row[1] is not None else "").strip()
        if raw_runs:
            cur = raw_runs[-1]
            if key and cur["key"] == key:
                ref_b = cur["b"]
                if not (ref_b and b and ref_b != b):
                    if not ref_b and b:
                        cur["b"] = b
                    cur["end"] = idx + 1
                    continue
        raw_runs.append({"key": key, "start": idx, "end": idx + 1, "b": b})
    runs: list[dict[str, Any]] = []
    for run in raw_runs:
        i, j = run["start"], run["end"]
        g_len = j - i
        key = run["key"]
        group = eff_rows[i:j]
        nonempty_c: list[str] = []
        for r in group:
            if width > 2 and r[2] is not None and str(r[2]).strip() != "":
                nonempty_c.append(str(r[2]).strip())
        same_c = bool(nonempty_c) and len(set(nonempty_c)) == 1
        c_master = nonempty_c[0] if same_c else ""
        master_a = next((str(r[0]).strip() for r in group
                         if width > 0 and r[0] is not None and str(r[0]).strip() != ""), "")
        master_b = next((str(r[1]).strip() for r in group
                         if width > 1 and r[1] is not None and str(r[1]).strip() != ""), "")
        merged_cols: list[int] = []
        if g_len > 1 and key:
            merged_cols.append(0)
            if width > 1:
                merged_cols.append(1)
            if same_c and width > 2:
                merged_cols.append(2)
        runs.append({
            "key": key, "start": i, "end": j, "row_count": g_len,
            "c_merged": (2 in merged_cols), "c_master": c_master,
            "master_a": master_a, "master_b": master_b,
            "merged_cols": merged_cols,
        })
    return runs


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
    runs = _l6_merge_runs(eff_rows, width)
    groups_info: list[dict[str, Any]] = []
    for run in runs:
        i, j = run["start"], run["end"]
        g_len = j - i
        merged = g_len > 1 and bool(run["key"])
        for k in range(i, j):
            row = list(eff_rows[k])
            if merged:
                if k == i:
                    if width > 0 and str(row[0] or "").strip() == "" and run["master_a"]:
                        row[0] = run["master_a"]
                    if width > 1 and str(row[1] or "").strip() == "" and run["master_b"]:
                        row[1] = run["master_b"]
                    if run["c_merged"] and width > 2:
                        row[2] = run["c_master"]
                else:
                    if width > 0:
                        row[0] = ""
                    if width > 1:
                        row[1] = ""
                    if run["c_merged"] and width > 2:
                        row[2] = ""
            rep_rows.append(row)
        run_merges: list[list[int]] = []
        for c in run["merged_cols"]:
            m = [i + 1, c, j, c]
            expected_merges.append(m)
            run_merges.append(m)
        groups_info.append({
            "l5_code": run["key"],
            "start_row": i + 2,
            "end_row": j + 1,
            "row_count": g_len,
            "l6_codes": [
                str(eff_rows[k][3] or "").strip() if width > 3 else ""
                for k in range(i, j)
            ],
            "merged_columns": [col_letter(c + 1) for c in run["merged_cols"]],
            "merges": run_merges,
        })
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
    tab_plan["l6_groups"] = groups_info
    tab_plan["c_merges_expected"] = [m for m in expected_merges if m[1] == 2]
    tab_plan["blank_rows_before"] = [r + 1 for r in range(1, max(idxs + [1])) if r not in idxs]
    _width_specs(tab_plan, baseline)
    # R-L6-006: long text wraps and row heights adapt to content (no clipped
    # fixed 90pt rows); every L6 content row gets a content-adaptive height.
    tab_plan["row_heights"] = (
        _adaptive_row_heights(rep_rows, baseline, TAB_L6)
        if (baseline.get("tabs") or {}) else []
    )
    _l6_base = (baseline.get("tabs") or {}).get(TAB_L6) or {}
    _plan_dv_value_validation(tab_plan, header, rep_rows, _l6_base, issues, TAB_L6)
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
    base_tab = (baseline.get("tabs") or {}).get(TAB_BR) or {}
    tab_plan["frozen_cols_target"] = int((base_tab.get("freeze") or {}).get("cols") or 0)
    tab_plan["frozen_cols_before"] = ctx["frozen_cols"]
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
    _plan_dv_value_validation(tab_plan, header, rows, base_tab, issues, TAB_BR)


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
            if (title == TAB_BI and ci in (1, 2, 3)) or (title == TAB_L6 and ci in (1, 2)):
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
                         owner_name: str | None = None,
                         require_template_contract: bool = True) -> dict[str, Any]:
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
    if base.get("valid") is False:
        issues.extend(str(x) for x in (base.get("issues") or ["TEMPLATE_INVALID: 模板源无效"]))
    if require_template_contract and (not isinstance(base.get("tabs"), Mapping) or not base.get("tabs")):
        issues.append(
            "TEMPLATE_CONTRACT_MISSING: 模板基线缺少 DV/样式契约（需可读的源码模板 xlsx 资产）"
        )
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
        base_tab = (base.get("tabs") or {}).get(title) or {}
        if title == TAB_FILE_INFO:
            _plan_dv(plan, tab, base_tab, 4, issues)
        else:
            _plan_dv(plan, tab, base_tab, 1 + int(plan.get("data_count") or 0), issues)
            if title in (TAB_BI, TAB_L6, TAB_BR) and base_tab.get("header_styles"):
                n = int(plan.get("data_count") or 0)
                w = int(plan.get("width") or 0) or len(plan.get("header") or []) or 1
                plan["style_range"] = f"A1:{col_letter(w)}{1 + n}"
                plan["style_chunks"] = _style_chunks(n, w)
        if title != TAB_BR:
            if base_tab:
                plan["frozen_rows_target"] = int((base_tab.get("freeze") or {}).get("rows") or 0)
                plan["frozen_cols_target"] = int((base_tab.get("freeze") or {}).get("cols") or 0)
            else:
                # Legacy minimal adapter / widths-only baseline: never touch
                # freeze state beyond the historical BR first-row rule.
                plan["frozen_rows_target"] = int(ctx["frozen_rows"])
                plan["frozen_cols_target"] = int(ctx["frozen_cols"])
        else:
            plan.setdefault("frozen_rows_target", 1)
            plan.setdefault("frozen_cols_target", int(ctx["frozen_cols"]) if not base_tab else
                            int((base_tab.get("freeze") or {}).get("cols") or 0))
        plan["frozen_rows_before"] = int(ctx["frozen_rows"])
        plan["frozen_cols_before"] = int(ctx["frozen_cols"])
        # keep small summary fields; drop internal raw matrices
        plan["_ctx"] = None
        plan.pop("_ctx", None)
        plans[title] = plan
    return {"tabs": plans, "issues": issues, "baseline": base}


# ---------------------------------------------------------------------------
# Snapshot reading
# ---------------------------------------------------------------------------

def read_support_snapshot(adapter: Any, support_token: str, *, with_dv: bool = True,
                          with_structure: bool = False, with_styles: bool = False) -> dict[str, Any]:
    """Read sheets metadata + values (+ DV, layout structure, real styles)."""
    sheets = adapter.get_sheets(support_token) or []
    tabs: dict[str, Any] = {}
    _structure_fn = getattr(adapter, "get_sheet_structure", None)
    _styles_fn = getattr(adapter, "get_cell_range_styles", None)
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
        if with_structure and callable(_structure_fn):
            try:
                struct = _structure_fn(support_token, sid)
                tab["structure"] = {
                    "column_widths": copy.deepcopy(struct.get("column_widths") or []),
                    "row_heights": copy.deepcopy(struct.get("row_heights") or []),
                    "col_widths": _parse_dim_ranges(struct.get("column_widths"), numeric=False),
                    "row_heights_px": _parse_dim_ranges(struct.get("row_heights"), numeric=True),
                    "revision": struct.get("revision"),
                    "frozen_rows": struct.get("frozen_rows"),
                    "frozen_columns": struct.get("frozen_columns"),
                }
            except Exception as exc:  # noqa: BLE001
                tab["structure"] = {"error": f"{type(exc).__name__}: {exc}"}
        if with_styles and title in (TAB_BI, TAB_L6, TAB_BR) and callable(_styles_fn):
            raw_mat = [[_cell_str(c) for c in (r or [])] for r in (values or [])]
            width = _meaningful_width(raw_mat, cols)
            nonempty = [i for i in range(len(raw_mat)) if _row_nonempty(raw_mat[i])]
            last = (max(nonempty) + 1) if nonempty else 1
            style_rng = f"A1:{col_letter(max(width, 1))}{last}"
            try:
                raw_styles = _styles_fn(
                    support_token, sid, style_rng,
                    cell_limit=max(6000, width * last * 2),
                    max_chars=max(2_000_000, width * last * 400),
                )
                parsed = _parse_style_readback(raw_styles)
                parsed["requested_range"] = style_rng
                tab["styles_readback"] = parsed
            except Exception as exc:  # noqa: BLE001
                tab["styles_readback"] = {"error": f"{type(exc).__name__}: {exc}", "cells": {}}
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


def _verify_dv_groups(title: str, tab: Mapping[str, Any], base_tab: Mapping[str, Any] | None,
                      data_last_row: int) -> tuple[list[str], dict[str, Any]]:
    issues: list[str] = []
    details: dict[str, Any] = {}
    if not isinstance(base_tab, Mapping) or not base_tab.get("dv"):
        return issues, details
    if data_last_row < 2:
        details["dv_expected"] = []
        return issues, details
    expected = expected_template_dv_groups(base_tab, data_last_row)
    actual = _normalize_online_dv(tab.get("dv"))
    details["dv_expected"] = [
        {"type": g["type"], "conditionValues": g["conditionValues"], "ranges": g["ranges"]}
        for g in expected
    ]
    details["dv_actual"] = [
        {"type": a["type"], "conditionValues": a["conditionValues"], "ranges": a["ranges"]}
        for a in actual
    ]
    missing: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for g in expected:
        exp_cov = _dv_ranges_coverage(g["ranges"])
        match = None
        best = -1
        for a in actual:
            if a["type"] != g["type"]:
                continue
            if g["type"] == "list" and a["conditionValues"] != g["conditionValues"]:
                continue
            ov = len(a["coverage"] & exp_cov)
            if ov > best and ov > 0:
                match, best = a, ov
        if match is None or not exp_cov.issubset(match["coverage"]):
            missing.append({
                "type": g["type"], "conditionValues": g["conditionValues"],
                "ranges": g["ranges"],
            })
        for a in actual:
            if a["type"] == g["type"] and (g["type"] != "list" or a["conditionValues"] == g["conditionValues"]):
                continue
            bad = sorted(a["coverage"] & exp_cov)
            if bad:
                conflicts.append({
                    "cells": [f"{c}{r}" for c, r in bad[:5]],
                    "expected": {"type": g["type"], "conditionValues": g["conditionValues"]},
                    "actual": {"type": a["type"], "conditionValues": a["conditionValues"]},
                })
    details["dv_missing"] = missing
    details["dv_conflicts"] = conflicts[:10]
    if missing:
        issues.append(f"{title}: 模板DV继承不完整（缺组/选项或范围未覆盖全部数据行）: {missing[:3]}")
    if conflicts:
        issues.append(f"{title}: DV选项冲突（同一单元格被其他选项组覆盖）: {conflicts[:2]}")
    return issues, details


def _verify_template_styles(title: str, tab: Mapping[str, Any], base_tab: Mapping[str, Any] | None,
                            data_count: int, width: int, recs: list[Mapping[str, Any]],
                            require_receipts: bool,
                            plan_tab: Mapping[str, Any] | None) -> tuple[list[str], dict[str, Any]]:
    issues: list[str] = []
    details: dict[str, Any] = {}
    if title not in (TAB_BI, TAB_L6, TAB_BR) or not isinstance(base_tab, Mapping) or not base_tab.get("header_styles"):
        return issues, details
    expected = build_template_style_matrix(base_tab, data_count, width)
    rb = tab.get("styles_readback")
    if isinstance(rb, Mapping) and rb.get("error"):
        issues.append(f"{title}: 模板样式回读失败: {rb.get('error')}")
        return issues, details
    if isinstance(rb, Mapping) and not rb.get("error") and rb.get("cells"):
        if rb.get("has_more") or rb.get("truncated"):
            issues.append(f"{title}: 样式回读被截断，无法证明模板格式完整继承")
        mism = _compare_style_matrix(expected, rb.get("cells") or {}, width, 1 + data_count)
        details["style_checked_cells"] = width * (1 + data_count)
        details["style_mismatch_count"] = len(mism)
        details["style_mismatches"] = mism[:30]
        if mism:
            issues.append(f"{title}: 模板样式继承不完整 mismatch={len(mism)} 例: {mism[:3]}")
    else:
        style_recs = [r for r in recs if r.get("title") == title and r.get("op") == "set_cell_range_format"]
        details["template_style_receipts"] = [
            {"range": r.get("range"), "ok": r.get("ok"),
             "code": _find_key(r.get("response"), "code"),
             "updatedCells": _find_key(r.get("response"), "updated_cells_count")
             or _find_key(r.get("response"), "updatedCells")}
            for r in style_recs
        ]
        chunks = (plan_tab or {}).get("style_chunks") or []
        if chunks:
            missing = [
                c.get("range") for c in chunks
                if not any(r.get("ok") and str(r.get("target") or r.get("range") or "") == c.get("range")
                           for r in style_recs)
            ]
            if missing and (recs or require_receipts):
                issues.append(f"{title}: 缺少模板样式写入回执/回读 chunks={missing[:5]}")
            elif not recs and not require_receipts:
                details["template_style_readback"] = "unavailable (no sheet_ai style readback in snapshot)"
        elif (recs or require_receipts) and not any(r.get("ok") for r in style_recs):
            issues.append(f"{title}: 缺少模板样式写入回执")
        else:
            details["template_style_readback"] = "unavailable (no sheet_ai style readback in snapshot)"
    return issues, details


def _verify_layout(title: str, tab: Mapping[str, Any], ctx: Mapping[str, Any], base: Mapping[str, Any],
                   recs: list[Mapping[str, Any]], require_receipts: bool,
                   plan_tab: Mapping[str, Any] | None) -> tuple[list[str], dict[str, Any]]:
    issues: list[str] = []
    details: dict[str, Any] = {}
    base_tab = (base.get("tabs") or {}).get(title) or {}
    if isinstance(plan_tab, Mapping) and plan_tab.get("frozen_rows_target") is not None:
        target_rows = int(plan_tab.get("frozen_rows_target") or 0)
    else:
        target_rows = 1 if title == TAB_BR else int((base_tab.get("freeze") or {}).get("rows") or 0)
    if isinstance(plan_tab, Mapping) and plan_tab.get("frozen_cols_target") is not None:
        target_cols = int(plan_tab.get("frozen_cols_target") or 0)
    else:
        target_cols = 0 if title == TAB_BR else int((base_tab.get("freeze") or {}).get("cols") or 0)
    details["frozen_row_count"] = ctx["frozen_rows"]
    details["frozen_column_count"] = ctx["frozen_cols"]
    details["frozen_target"] = {"rows": target_rows, "cols": target_cols}
    if int(ctx["frozen_rows"]) != target_rows or int(ctx["frozen_cols"]) != target_cols:
        issues.append(
            f"{title}: 冻结状态与模板契约不一致 frozen_row_count={ctx['frozen_rows']} "
            f"frozen_column_count={ctx['frozen_cols']} expected rows={target_rows} cols={target_cols}"
        )
    # ---- column widths ------------------------------------------------
    targets = expected_width_targets(title, base) if base.get("tabs") else {}
    width_recs = [r for r in recs if r.get("title") == title and r.get("op") == "set_column_width"]
    details["width_receipts"] = [
        {"column": r.get("column"), "pixel_size": r.get("pixel_size"),
         "code": (r.get("response") or {}).get("code"),
         "target_xlsx_width": r.get("target_xlsx_width")}
        for r in width_recs
    ]
    details["expected_widths_px"] = {
        col: {"xlsx_width": tw, "pixel_size": px} for col, (tw, px) in targets.items()
    }
    struct = tab.get("structure") if isinstance(tab.get("structure"), Mapping) else None
    if struct and struct.get("error") and (recs or require_receipts):
        issues.append(f"{title}: 结构/列宽/行高回读失败: {struct.get('error')}")
    if struct and "error" not in struct:
        col_read = {int(k): int(v) for k, v in (struct.get("col_widths") or {}).items()}
        details["width_readback"] = {col: col_read.get(col_index(col)) for col in targets}
        for col, (tw, px) in targets.items():
            got = col_read.get(col_index(col))
            if got is None:
                issues.append(f"{title}: 列宽回读缺失 col={col} expected={px}px")
            elif int(got) != int(px):
                issues.append(
                    f"{title}: 列宽回读不符 col={col} expected={px}px actual={got}px "
                    f"(xlsx target {tw})"
                )
    else:
        details["width_readback"] = "unavailable (no sheet_ai get_sheet_structure in snapshot)"
        for col, (tw, px) in targets.items():
            hit = [
                r for r in width_recs
                if str(r.get("column")) == col and int(r.get("pixel_size") or 0) == px
                and (r.get("response") or {}).get("code") == 0
            ]
            if not hit:
                if require_receipts or recs:
                    issues.append(f"{title}: 缺少列宽写入回执 column={col} pixel_size={px} code=0")
                else:
                    details.setdefault("unverified_without_receipts", []).append(f"{col}={px}px")
    # ---- row heights --------------------------------------------------
    if (isinstance(plan_tab, Mapping) and plan_tab.get("row_heights")
            and struct and "error" not in struct):
        exp = {
            int(rh["row"]): max(1, int(round(int(rh["height"]) * ROW_HEIGHT_SCALE)))
            for rh in plan_tab["row_heights"]
        }
        got_rows = {int(k): int(v) for k, v in (struct.get("row_heights_px") or {}).items()}
        mis = []
        for r, eh in sorted(exp.items()):
            gh = got_rows.get(r)
            if gh is None:
                mis.append({"row": r, "expected": eh, "actual": None})
            elif int(gh) != int(eh):
                mis.append({"row": r, "expected": eh, "actual": gh})
        details["row_height_expected"] = exp
        details["row_height_readback"] = {r: got_rows.get(r) for r in sorted(exp)}
        if mis:
            issues.append(f"{title}: 行高回读不符 {len(mis)} 行: {mis[:5]}")
    else:
        details["row_height_readback"] = "unavailable or not planned"
    # ---- file-info wrap receipt (legacy v2 path) ----------------------
    if title == TAB_FILE_INFO:
        wrap_recs = [
            r for r in recs
            if r.get("title") == title and r.get("op") == "set_cell_style"
            and str(r.get("range") or "").startswith("E")
        ]
        details["wrap_receipts"] = [
            {"range": r.get("range"), "style": r.get("style"),
             "code": (r.get("response") or {}).get("code"),
             "updatedCells": _find_key(r.get("response"), "updatedCells")}
            for r in wrap_recs
        ]
        ok_wrap = any(
            (r.get("response") or {}).get("code") == 0
            and int(_find_key(r.get("response"), "updatedCells") or 0) > 0
            for r in wrap_recs
        )
        if not ok_wrap:
            if require_receipts or recs:
                issues.append(f"{title}: 缺少 wrap 样式写入回执 code=0 且 updatedCells>0")
            else:
                details.setdefault("unverified_without_receipts", []).append("wrap E")
    details["width_and_style_issues"] = list(issues)
    return issues, details


def check_support_state(model: Any, snapshot: Mapping[str, Any], *, receipts: Iterable[Mapping[str, Any]] | None = None,
                        baseline: Mapping[str, Any] | None = None,
                        baseline_xlsx: str | Path | None = None,
                        require_receipts: bool = False,
                        plan: Mapping[str, Any] | None = None,
                        require_template_contract: bool = True) -> dict[str, Any]:
    """Verify UAT-R05..R08 (values, merges, DV, template styles, widths/heights/freeze)."""
    base = copy.deepcopy(baseline) if baseline is not None else load_template_baseline(baseline_xlsx)
    recs = list(receipts or [])
    tabs = snapshot.get("tabs") or {}
    seq_model = activity_sequence(model)
    rank = {c: i for i, c in enumerate(seq_model)}
    bi_expected = _model_bi_expected(model, seq_model)
    l6_expected_codes = _model_l6_codes(model)
    br_expected_codes = _model_br_codes(model)
    rules: dict[str, Any] = {}
    plan_tabs = (plan or {}).get("tabs") if isinstance(plan, Mapping) else None
    if not isinstance(plan_tabs, Mapping):
        plan_tabs = {}
    if base.get("valid") is False:
        tpl_issues = [f"模板源无效: {x}" for x in (base.get("issues") or ["TEMPLATE_INVALID"])]
        return {
            "ok": False,
            "rules": {
                rid: {"ok": False, "issues": list(tpl_issues), "details": {}}
                for rid in ("R05", "R06", "R07", "R08")
            },
        }
    has_contract = bool(base.get("tabs"))

    # ---------------- R05 文件说明 ----------------
    tab = tabs.get(TAB_FILE_INFO)
    issues: list[str] = []
    details: dict[str, Any] = {}
    if require_template_contract and not has_contract:
        issues.append("TEMPLATE_CONTRACT_MISSING: 模板基线缺少 DV/样式契约")
    if tab is None:
        issues.append("缺少页签 文件说明")
    else:
        ctx = _common({"title": TAB_FILE_INFO}, tab)
        _contract_p = Path(__file__).resolve().parent / "standards" / "template-contract.json"
        _contract = json.loads(_contract_p.read_text(encoding="utf-8"))
        _expected_hdr = next((list(t.get("header") or [])
                              for t in (_contract.get("support") or {}).get("tabs") or []
                              if t.get("name") == TAB_FILE_INFO), [])
        _actual_hdr = [str(x).strip() if x is not None else ""
                       for x in (ctx["raw_mat"][0][:len(_expected_hdr)]
                                 if ctx["raw_mat"] else [])]
        _norm_hdr = lambda xs: [re.sub(r"\s+", "", str(x or "")) for x in xs]
        if not _expected_hdr or _norm_hdr(_actual_hdr) != _norm_hdr(_expected_hdr):
            issues.append("文件说明 row1 表头不符合契约五列规范")
        details["expected_header"] = _expected_hdr
        details["actual_header"] = _actual_hdr
        nonempty = [i for i in range(len(ctx["raw_mat"])) if _row_nonempty(ctx["raw_mat"][i])]
        details["nonempty_rows"] = [i + 1 for i in nonempty]
        if not nonempty:
            issues.append("文件说明 为空")
        base_tab = (base.get("tabs") or {}).get(TAB_FILE_INFO) or {}
        dv_iss, dv_det = _verify_dv_groups(TAB_FILE_INFO, tab, base_tab, 4)
        details.update(dv_det)
        issues.extend(dv_iss)
        lay_iss, lay_det = _verify_layout(TAB_FILE_INFO, tab, ctx, base, recs, require_receipts,
                                          plan_tabs.get(TAB_FILE_INFO))
        details.update(lay_det)
        issues.extend(lay_iss)
        if len(nonempty) > 4:
            issues.append("文件说明 存在异常多行/空白行")
    rules["R05"] = {"ok": not issues, "issues": issues, "details": details}

    # ---------------- R06 BI清单 ----------------
    tab = tabs.get(TAB_BI)
    issues = []
    details = {}
    if require_template_contract and not has_contract:
        issues.append("TEMPLATE_CONTRACT_MISSING: 模板基线缺少 DV/样式契约")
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
        base_tab = (base.get("tabs") or {}).get(TAB_BI) or {}
        dv_iss, dv_det = _verify_dv_groups(TAB_BI, tab, base_tab, 1 + n)
        details.update(dv_det)
        issues.extend(dv_iss)
        val_iss, val_det = _verify_dv_values(
            TAB_BI, raw_mat[0] if raw_mat else [],
            [eff[i] for i in range(1, 1 + n)], base_tab, 1 + n,
        )
        details.update(val_det)
        issues.extend(val_iss)
        st_iss, st_det = _verify_template_styles(TAB_BI, tab, base_tab, n, width, recs,
                                                 require_receipts, plan_tabs.get(TAB_BI))
        details.update(st_det)
        issues.extend(st_iss)
        lay_iss, lay_det = _verify_layout(TAB_BI, tab, ctx, base, recs, require_receipts,
                                          plan_tabs.get(TAB_BI))
        details.update(lay_det)
        issues.extend(lay_iss)
    rules["R06"] = {"ok": not issues, "issues": issues, "details": details}

    # ---------------- R07 L6清单 ----------------
    tab = tabs.get(TAB_L6)
    issues = []
    details = {}
    if require_template_contract and not has_contract:
        issues.append("TEMPLATE_CONTRACT_MISSING: 模板基线缺少 DV/样式契约")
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
        eff_rows = [eff[k] for k in range(1, 1 + n)]
        for run in _l6_merge_runs(eff_rows, width):
            s, e = run["start"], run["end"]
            for c in run["merged_cols"]:
                exp_merges.append([s + 1, c, e, c])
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
        base_tab = (base.get("tabs") or {}).get(TAB_L6) or {}
        dv_iss, dv_det = _verify_dv_groups(TAB_L6, tab, base_tab, 1 + n)
        details.update(dv_det)
        issues.extend(dv_iss)
        val_iss, val_det = _verify_dv_values(
            TAB_L6, raw_mat[0] if raw_mat else [],
            [eff[i] for i in range(1, 1 + n)], base_tab, 1 + n,
        )
        details.update(val_det)
        issues.extend(val_iss)
        st_iss, st_det = _verify_template_styles(TAB_L6, tab, base_tab, n, width, recs,
                                                 require_receipts, plan_tabs.get(TAB_L6))
        details.update(st_det)
        issues.extend(st_iss)
        lay_iss, lay_det = _verify_layout(TAB_L6, tab, ctx, base, recs, require_receipts,
                                          plan_tabs.get(TAB_L6))
        details.update(lay_det)
        issues.extend(lay_iss)
    rules["R07"] = {"ok": not issues, "issues": issues, "details": details}

    # ---------------- R08 业务规则 ----------------
    tab = tabs.get(TAB_BR)
    issues = []
    details = {}
    if require_template_contract and not has_contract:
        issues.append("TEMPLATE_CONTRACT_MISSING: 模板基线缺少 DV/样式契约")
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
        details["dv_count"] = len(tab.get("dv") or []) if isinstance(tab.get("dv"), list) else tab.get("dv")
        base_tab = (base.get("tabs") or {}).get(TAB_BR) or {}
        dv_iss, dv_det = _verify_dv_groups(TAB_BR, tab, base_tab, 1 + n)
        details.update(dv_det)
        issues.extend(dv_iss)
        val_iss, val_det = _verify_dv_values(
            TAB_BR, raw_mat[0] if raw_mat else [],
            [raw_mat[i] for i in range(1, 1 + n)], base_tab, 1 + n,
        )
        details.update(val_det)
        issues.extend(val_iss)
        st_iss, st_det = _verify_template_styles(TAB_BR, tab, base_tab, n, width, recs,
                                                 require_receipts, plan_tabs.get(TAB_BR))
        details.update(st_det)
        issues.extend(st_iss)
        lay_iss, lay_det = _verify_layout(TAB_BR, tab, ctx, base, recs, require_receipts,
                                          plan_tabs.get(TAB_BR))
        details.update(lay_det)
        issues.extend(lay_iss)
        if ctx["frozen_rows"] != 1:
            issues.append(f"业务规则 未冻结首行: frozen_row_count={ctx['frozen_rows']} (expected 1)")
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
        elif rec["op"] == "set_cell_range_format":
            upd = _find_key(resp, "updated_cells_count")
            if upd is None:
                upd = _find_key(resp, "updatedCells")
            rec["updatedCells"] = upd
            rec["style_effect_ok"] = bool(ok and upd is not None and int(upd) > 0)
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
    _full_template_mode = all(
        callable(getattr(adapter, name, None))
        for name in ("set_cell_range_format", "get_cell_range_styles", "get_sheet_structure")
    )
    if not _full_template_mode:
        # Legacy/minimal adapters (tests or old gateways) have no sheet_ai
        # style/layout readback: keep the historical widths-only plan instead
        # of pretending to verify template inheritance they cannot read.
        _base_src = copy.deepcopy(baseline) if baseline is not None else load_template_baseline(baseline_xlsx)
        _legacy_base = copy.deepcopy(_base_src) if isinstance(_base_src, Mapping) else {}
        _legacy_base.pop("tabs", None)
        _legacy_base.pop("valid", None)
        _legacy_base.pop("issues", None)
        _plan_baseline = _legacy_base
    else:
        _plan_baseline = baseline
    before = read_support_snapshot(adapter, support_token, with_dv=True)
    plan = plan_support_format(model, before, baseline=_plan_baseline,
                               baseline_xlsx=baseline_xlsx,
                               personalize_file_info=personalize_file_info,
                               revision_date=revision_date, owner_name=owner_name,
                               require_template_contract=_full_template_mode)
    out: dict[str, Any] = {
        "ok": True, "dry_run": not allow_write, "token": mask_token(support_token),
        "plan": plan, "journal": [], "write_calls": 0, "content_write_calls": 0,
        "tab_ops": {}, "verify": None, "error": None,
        "template_readback": _full_template_mode,
    }
    if plan.get("issues"):
        out["ok"] = False
        out["issues"] = list(plan["issues"])
    _fatal = [
        i for i in (plan.get("issues") or [])
        if str(i).startswith(("TEMPLATE_", "模板源无效", "DV_VALUE_INVALID"))
    ]
    if _fatal and allow_write:
        out["ok"] = False
        _dv_invalid = any(str(x).startswith("DV_VALUE_INVALID") for x in _fatal)
        _violations: list[dict[str, Any]] = []
        _constraints: dict[str, Any] = {}
        for _t, _tp in (plan.get("tabs") or {}).items():
            for _v in _tp.get("dv_value_violations") or []:
                if len(_violations) < 100:
                    _violations.append(_v)
            if _tp.get("dv_value_constraints"):
                _constraints[_t] = _tp.get("dv_value_constraints")
        out["error"] = {
            "title": None, "op": "preflight",
            "reason": "DV_VALUE_INVALID" if _dv_invalid else "TEMPLATE_SOURCE_INVALID",
            "message": "; ".join(str(x) for x in _fatal),
            "violations": _violations,
            "constraints": _constraints,
        }
        out["write_calls"] = 0
        out["content_write_calls"] = 0
        return out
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
            "style_range": tp.get("style_range"), "style_chunks": tp.get("style_chunks") or [],
            "dv_writes": tp.get("dv_writes") or [], "dv_expected": tp.get("dv_expected") or [],
            "dv_value_checked": tp.get("dv_value_checked"),
            "dv_value_violation_count": tp.get("dv_value_violation_count"),
            "dv_value_constraints": tp.get("dv_value_constraints") or {},
            "row_heights": tp.get("row_heights") or [],
            "frozen_rows_target": tp.get("frozen_rows_target"),
            "frozen_cols_target": tp.get("frozen_cols_target"),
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
                "template_styles": bool(tp.get("style_chunks")),
                "dv_writes": len(tp.get("dv_writes") or []),
                "frozen": bool(
                    int(tp.get("frozen_rows_before") or 0) != int(tp.get("frozen_rows_target") or 0)
                    or int(tp.get("frozen_cols_before") or 0) != int(tp.get("frozen_cols_target") or 0)
                ),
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
        _real_fmt = getattr(adapter, "set_cell_range_format", None)
        _real_read = getattr(adapter, "get_cell_range_styles", None)
        _has_real_fmt = callable(_real_fmt) and callable(_real_read)
        _has_read_dv = callable(getattr(adapter, "get_data_validations", None))
        # 6) legacy v2 appendStyle: file-info E always; BI/L6/BR only as a
        # fallback when the adapter lacks the sheet_ai style surface.
        style_failed = False
        for st in tp.get("styles") or []:
            if _has_real_fmt and title in (TAB_BI, TAB_L6, TAB_BR):
                continue
            if not do(title, "set_cell_style", st["range"], adapter.set_cell_style, support_token, sid,
                      st["range"], st["style"], content=False, range=st["range"], style=st["style"]):
                failed = {"title": title, "op": "set_cell_style", "target": st["range"]}
                style_failed = True
                break
        if style_failed:
            break
        # 6a) file-info E real auto-wrap through sheet_ai + readback
        if _has_real_fmt and title == TAB_FILE_INFO and tp.get("file_info_personalized"):
            _last = 1 + len(((tp.get("cell_write") or {}).get("values") or []))
            if _last >= 2:
                _wrap_rng = f"E2:E{_last}"
                _wrap_cells = [[{"cell_styles": {"word_wrap": "auto-wrap"}}] for _ in range(_last - 1)]
                if not do(title, "set_cell_range_format", _wrap_rng, _real_fmt, support_token, sid,
                          _wrap_rng, _wrap_cells, content=False, range=_wrap_rng):
                    failed = {"title": title, "op": "set_cell_range_format", "target": _wrap_rng}
                    break
                try:
                    _rb = _real_read(support_token, sid, _wrap_rng, cell_limit=6000, max_chars=2000000)
                    _range0 = ((_rb.get("ranges") or [{}])[0])
                    _stcells = _range0.get("cells") or []
                    _wrap_ok = bool(_stcells) and all(
                        ((_cell.get("cell_styles") or {}).get("word_wrap") == "auto-wrap")
                        for _row in _stcells for _cell in _row
                    )
                except Exception:  # noqa: BLE001
                    _wrap_ok = False
                if not _wrap_ok:
                    journal.append({"phase": "write", "op": "readback_wrap", "title": title,
                                    "target": _wrap_rng, "ok": False,
                                    "error": {"type": "ReadbackMismatch",
                                              "message": "支撑数据区自动折行回读未生效，拒绝记为格式通过"}})
                    failed = {"title": title, "op": "readback_wrap", "target": _wrap_rng}
                    break
                journal.append({"phase": "write", "op": "readback_wrap", "title": title,
                                "target": _wrap_rng, "ok": True})
        # 6b) full template style matrix (header + every data row), verified by
        # real style readback.  Never trust a code=0 receipt alone.
        if _has_real_fmt and tp.get("style_chunks"):
            _style_base = ((plan.get("baseline") or {}).get("tabs") or {}).get(title) or {}
            _n = int(tp.get("data_count") or 0)
            _w = max(1, int(tp.get("width") or 0) or len(tp.get("header") or []))
            _full = build_template_style_matrix(_style_base, _n, _w)
            _style_failed = False
            for ch in tp.get("style_chunks") or []:
                sr, er = int(ch["start_row"]), int(ch["end_row"])
                _cells = _full[sr - 1:er]
                if not do(title, "set_cell_range_format", ch["range"], _real_fmt, support_token, sid,
                          ch["range"], _cells, content=False, range=ch["range"], rows=len(_cells)):
                    failed = {"title": title, "op": "set_cell_range_format", "target": ch["range"]}
                    _style_failed = True
                    break
            if _style_failed:
                break
            for _attempt in range(6):
                try:
                    _raw_rb = _real_read(
                        support_token, sid, tp["style_range"],
                        cell_limit=max(6000, _w * (1 + _n) * 2),
                        max_chars=max(2_000_000, _w * (1 + _n) * 400),
                    )
                    _parsed_rb = _parse_style_readback(_raw_rb)
                    _mism = _compare_style_matrix(_full, _parsed_rb.get("cells") or {}, _w, 1 + _n)
                    _styles_ok = bool(
                        _parsed_rb.get("cells") and not _parsed_rb.get("has_more")
                        and not _parsed_rb.get("truncated") and not _mism
                    )
                except Exception as exc:  # noqa: BLE001
                    _mism = [{"error": f"{type(exc).__name__}: {exc}"}]
                    _styles_ok = False
                if _styles_ok:
                    break
                time.sleep(0.7)
            journal.append({
                "phase": "write", "op": "readback_styles", "title": title,
                "target": tp["style_range"], "ok": _styles_ok,
                "mismatch_count": len(_mism), "mismatches": _mism[:20],
            })
            if not _styles_ok:
                failed = {"title": title, "op": "readback_styles", "target": tp["style_range"]}
                break
        # 6c) restore/extend every template DV group (list/date) independently
        dv_failed = False
        for dvw in tp.get("dv_writes") or []:
            fn = getattr(adapter, "update_data_validation", None)
            if fn is None:
                journal.append({"phase": "write", "op": "update_data_validation", "title": title,
                                "ok": False, "error": {"type": "AttributeError", "message": "adapter has no update_data_validation"}})
                failed = {"title": title, "op": "update_data_validation", "target": ",".join(dvw.get("ranges") or [])}
                dv_failed = True
                break
            _dv_type = str(dvw.get("type") or "list")
            _dv_ranges = list(dvw.get("ranges") or [])
            _dv_payload = dvw["dataValidation"]
            if _dv_type != "list":
                _dv_call = (lambda fn=fn, ranges=_dv_ranges, payload=_dv_payload, typ=_dv_type:
                            fn(support_token, sid, ranges, payload, dv_type=typ))
            else:
                _dv_call = (lambda fn=fn, ranges=_dv_ranges, payload=_dv_payload:
                            fn(support_token, sid, ranges, payload))
            if not do(title, "update_data_validation", ",".join(_dv_ranges), _dv_call, content=False,
                      ranges=_dv_ranges, data_validation=_dv_payload, dv_type=_dv_type):
                failed = {"title": title, "op": "update_data_validation", "target": ",".join(_dv_ranges)}
                dv_failed = True
                break
        if dv_failed:
            break
        # 6d) immediate DV readback: detect overwrite/clear right after writes
        _dv_base = ((plan.get("baseline") or {}).get("tabs") or {}).get(title) or {}
        if _dv_base.get("dv") and _has_read_dv:
            _dv_rng = ""
            for _attempt in range(8):
                try:
                    _grid_cols = min(max(int(tp.get("grid_cols") or 26), 1), 26)
                    _last_data = 4 if title == TAB_FILE_INFO else 1 + int(tp.get("data_count") or 0)
                    # Read back only to the actual content row (and at least the
                    # four template file-info rows); template snapshots may record
                    # a nominal 200-row grid while the live sheet grid is smaller,
                    # which Feishu rejects with 90202 even though all DVs exist.
                    _dv_rng = f"A1:{col_letter(_grid_cols)}{max(4, _last_data)}"
                    _dv_after = adapter.get_data_validations(support_token, sid, _dv_rng)
                    _dv_iss, _dv_det = _verify_dv_groups(title, {"dv": _dv_after}, _dv_base, _last_data)
                    _dv_ok = not _dv_iss
                except Exception as exc:  # noqa: BLE001
                    _dv_iss = [f"DV readback error: {type(exc).__name__}: {exc}"]
                    _dv_det = {}
                    _dv_ok = False
                if _dv_ok:
                    break
                time.sleep(0.75)
            journal.append({
                "phase": "write", "op": "readback_dv", "title": title, "target": _dv_rng,
                "ok": _dv_ok, "issues": _dv_iss[:5],
                "missing": (_dv_det.get("dv_missing") or [])[:5],
            })
            if not _dv_ok:
                failed = {"title": title, "op": "readback_dv", "target": _dv_rng}
                break
        # 6e) content-adaptive row heights (BI/L6/BR content rows)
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
        # 7) freeze state follows the template (BR additionally freezes row 1)
        _t_rows = int(tp.get("frozen_rows_target") or 0)
        _t_cols = int(tp.get("frozen_cols_target") or 0)
        if (int(tp.get("frozen_rows_before") or 0) != _t_rows
                or int(tp.get("frozen_cols_before") or 0) != _t_cols):
            props = {"frozenRowCount": _t_rows, "frozenColCount": _t_cols}
            if not do(title, "update_sheet_properties", f"rows={_t_rows},cols={_t_cols}",
                      adapter.update_sheet_properties, support_token, sid, props, content=False,
                      properties=props):
                failed = {"title": title, "op": "update_sheet_properties",
                          "target": f"rows={_t_rows},cols={_t_cols}"}
                break
    if failed:
        out["ok"] = False
        out["error"] = failed

    # read back everything readable
    after = read_support_snapshot(adapter, support_token, with_dv=True,
                                  with_structure=True, with_styles=True)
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
                                    require_receipts=True, plan=plan,
                                    require_template_contract=_full_template_mode)
        # additional before/after invariants: DV conditions preserved, expected effective rows equal
        extra_issues: list[str] = []
        for title in SUPPORT_TABS:
            tp = (plan.get("tabs") or {}).get(title) or {}
            b = before["tabs"].get(title) or {}
            a = after["tabs"].get(title) or {}
            if not tp.get("found") or not a:
                continue
            _base_tab = ((plan.get("baseline") or {}).get("tabs") or {}).get(title) or {}
            if not _base_tab.get("dv") and _dv_signature(b.get("dv")) != _dv_signature(a.get("dv")):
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
                                            require_receipts=True, plan=plan,
                                            require_template_contract=_full_template_mode)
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
