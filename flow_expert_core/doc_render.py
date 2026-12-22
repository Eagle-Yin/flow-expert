# -*- coding: utf-8 -*-
"""Round17 document presentation (UAT-R01/R02/R03/R04/R09) product module.

This module is the single product implementation for the *visible presentation* of
the Feishu Docx flow document:

* UAT-R01  3.1/7.1 reference sections = unordered-list bullet + ONE hyperlink
           whose visible text is ``{flow_title}场景清单`` / ``{flow_title}支撑文件``
           and whose URL is the current online support/scene copy. No raw URL text,
           no "流程场景清单：" prefix, no overview sentence, 7.2 stays blank.
* UAT-R02  Role/L5/KPI table data rows carry exactly the same visible formatting as
           the first data row (header row untouched): cell vertical alignment,
           paragraph alignment, inline bold/italic/underline/etc.
* UAT-R03  No light-red data row / cell background in the KPI table: all data-row
           cell backgrounds are cleared to default; inline red text/highlight is
           removed from data rows as well.
* UAT-R04  Template instructions ("模板说明，正式文件删除：…" / "质量与风险控制要求：…" /
           "配套PPI：…" placeholder block) must never be kept in the formal doc.
* UAT-R09  No static QA / quality remarks / appendix section in the document body
           (QA lives in the right-side comments; product must not write static QA).

Real Feishu APIs used:
* ``POST /docs_ai/v1/documents/{doc}/fetch`` with ``export_option.export_style_attrs``
  returns DocxXML including cell backgrounds / alignment / inline styles (the plain
  blocks API v1 does NOT return cell background colors or paragraph alignment).
* ``PUT /docs_ai/v1/documents/{doc}`` commands: ``block_replace`` (table block),
  ``block_delete`` (template-note / static-QA blocks).
* ``PATCH /docx/v1/documents/{doc}/blocks/{block_id}`` with
  ``update_text_elements`` for the bullet hyperlink (keeps the list block & its id).

All write helpers are dry-run by default (``allow_write=False``); protected tokens
may be passed and are refused before any API write.
"""
from __future__ import annotations

import copy
import json
import re
import hashlib
import os
import xml.etree.ElementTree as ET
from typing import Any, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------
DOC_AI_BASE = "/docs_ai/v1/documents"
ROLE_TABLE = "roles"
L5_TABLE = "l5"
KPI_TABLE = "kpi"
KCP_TABLE = "kcp"
NORMALIZED_TABLE_KINDS = (ROLE_TABLE, L5_TABLE, KPI_TABLE)
INLINE_FMT_ORDER = ("b", "i", "u", "del", "code")
INLINE_FMT_TAGS = set(INLINE_FMT_ORDER) | {"strong", "em", "span", "font"}
TEXT_COLOR_ATTRS = ("background-color", "text-color", "color")
TEMPLATE_NOTE_MARKERS = (
    "模板说明，正式文件删除", "模板说明,正式文件删除", "正式文件删除", "模板说明：", "模板说明:",
    "编写说明：", "编写说明:", "模板编写说明", "模板占位", "本段为模板说明",
)
STATIC_QA_MARKERS = ("质检评价", "质量提示", "质检结论", "质检意见", "智能体质检", "附录")


def mask_url(url: str) -> str:
    u = str(url or "")
    return re.sub(r"[A-Za-z0-9_-]{18,}", lambda m: m.group(0)[:4] + "…", u)


def platform_url(kind: str, token: str, configured_url: Any = None) -> str:
    """Single source for platform document URLs (config first, env base second).

    Returns an empty string when neither a configured URL nor an environment base
    is available, instead of fabricating a tenant-specific link.
    """
    if isinstance(configured_url, str) and configured_url.strip():
        return configured_url.strip()
    root = os.environ.get("FLOW_EXPERT_PLATFORM_URL_BASE", "").strip().rstrip("/")
    if not root:
        return ""
    segment = {"doc": "docx", "support": "sheets", "scene": "sheets"}[kind]
    return f"{root}/{segment}/{token}"


def short_link(kind: str, token: str) -> str:
    return platform_url(kind, token)


class DocRenderError(RuntimeError):
    def __init__(self, stage: str, reason: str, hint: str, *, extra: Mapping[str, Any] | None = None):
        super().__init__(f"{stage}/{reason}: {hint}")
        self.stage = stage
        self.reason = reason
        self.hint = hint
        self.extra = dict(extra or {})

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "stage": self.stage, "reason": self.reason, "hint": self.hint, **self.extra}


# ---------------------------------------------------------------------------
# DocxXML helpers (pure, offline-testable)
# ---------------------------------------------------------------------------

def parse_docxml(content: str) -> ET.Element:
    return ET.fromstring("<docroot>" + content + "</docroot>")


def serialize_element(el: ET.Element) -> str:
    return ET.tostring(el, encoding="unicode", short_empty_elements=True)


def text_of(el: ET.Element) -> str:
    return "".join(el.itertext())


def top_blocks(root: ET.Element) -> list[ET.Element]:
    return list(root)


def table_kind(tb: ET.Element) -> str:
    head = tb.find("thead")
    hdr = " ".join(text_of(x) for x in (list(head) if head is not None else []))
    cols = tb.find("colgroup")
    ncol = len(list(cols)) if cols is not None else 0
    if "指标名称" in hdr:
        return KPI_TABLE
    if "角色名称" in hdr:
        return ROLE_TABLE
    if "活动名称" in hdr and ("活动说明" in hdr or "活动描述" in hdr or "活动名称" in hdr and ncol == 6):
        return L5_TABLE
    if "质量与风险控制要求" in hdr or ("活动编号" in hdr and ncol == 4):
        return KCP_TABLE
    return "other"


def find_section_blocks(root: ET.Element, heading_pred) -> tuple[ET.Element | None, list[ET.Element]]:
    """Return (heading element, following top-level blocks until the next heading of same/higher level)."""
    els = top_blocks(root)
    start = None
    for i, el in enumerate(els):
        if el.tag in ("h1", "h2") and heading_pred(el.tag, text_of(el).strip()):
            start = i
            break
    if start is None:
        return None, []
    h = els[start]
    out: list[ET.Element] = []
    for el in els[start + 1:]:
        if h.tag == "h2" and el.tag in ("h1", "h2"):
            break
        if h.tag == "h1" and el.tag == "h1":
            break
        out.append(el)
    return h, out


def _clean_copy(el: ET.Element) -> ET.Element:
    n = copy.deepcopy(el)
    for x in n.iter():
        x.attrib.pop("id", None)
    return n


def _fill(el: ET.Element, parts: list[Any]) -> None:
    el.text = None
    for c in list(el):
        el.remove(c)
    last: ET.Element | None = None
    for p in parts:
        if isinstance(p, str):
            if last is None:
                el.text = (el.text or "") + p
            else:
                last.tail = (last.tail or "") + p
        else:
            el.append(p)
            last = p


def _collect_inline(node: ET.Element, out: list[Any]) -> None:
    def add_text(s: str | None) -> None:
        if s:
            out.append(s)
    add_text(node.text)
    for child in list(node):
        tag = child.tag
        if tag in INLINE_FMT_TAGS:
            _collect_inline(child, out)
        elif tag in ("br", "img", "a"):
            out.append(_clean_copy(child))
        else:
            new = ET.Element(tag, {k: v for k, v in child.attrib.items() if k != "id"})
            _collect_inline(child, [])  # not expected in table cell paragraphs
            sub: list[Any] = []
            _collect_inline(child, sub)
            _fill(new, sub)
            out.append(new)
        add_text(child.tail)


def _para_formats(p: ET.Element) -> set[str]:
    return {t.tag for t in p.iter() if t is not p and t.tag in INLINE_FMT_TAGS}


def _para_style_sig(p: ET.Element) -> dict[str, Any]:
    attrs = {k: v for k, v in p.attrib.items() if k != "id"}
    return {"attrs": attrs, "formats": sorted(_para_formats(p))}


def cell_style(cell: ET.Element) -> dict[str, Any]:
    attrs = {k: v for k, v in cell.attrib.items() if k not in ("id", "background-color")}
    ps = [json.dumps(_para_style_sig(p), ensure_ascii=False, sort_keys=True) for p in cell.findall("p")]
    return {"cell": attrs, "p_styles": sorted(set(ps))}


def row_style(tr: ET.Element) -> list[dict[str, Any]]:
    return [cell_style(c) for c in list(tr)]


def _data_rows(tb: ET.Element) -> list[ET.Element]:
    tbody = tb.find("tbody")
    return list(tbody) if tbody is not None else []


def normalize_table_element(tb: ET.Element, *, clear_data_background: bool = True) -> dict[str, Any]:
    """Normalize all data rows of a table to the first data row's visible formatting.

    Header row (thead) is untouched. Modifies ``tb`` in place.
    """
    rows = _data_rows(tb)
    info: dict[str, Any] = {"kind": table_kind(tb), "table_id": tb.get("id"), "data_rows": len(rows),
                            "removed_background_cells": 0, "removed_data_cell_attrs": 0,
                            "paragraphs_restyled": 0, "inline_format_tags_changed": 0, "changed": False}
    if len(rows) < 2:
        info["base_row"] = 0
        return info
    base = rows[0]
    base_cells = list(base)
    before_sig = [row_style(r) for r in rows]
    for tr in rows:
        cells = list(tr)
        for ci, cell in enumerate(cells):
            if ci >= len(base_cells):
                break
            bcell = base_cells[ci]
            # cell-level attrs: copy base (minus id), always strip background-color on data rows
            new_attrs = {k: v for k, v in bcell.attrib.items() if k not in ("id", "background-color")}
            if "background-color" in cell.attrib:
                info["removed_background_cells"] += 1
            old_attrs = {k: v for k, v in cell.attrib.items() if k not in ("id", "background-color")}
            if old_attrs != new_attrs:
                info["removed_data_cell_attrs"] += 1
            cell.attrib.clear()
            cell.attrib.update(new_attrs)
            # paragraph-level & inline formatting: copy base paragraph formatting
            bps = bcell.findall("p")
            for pi, p in enumerate(cell.findall("p")):
                bp = bps[min(pi, len(bps) - 1)] if bps else None
                b_attrs = {k: v for k, v in (bp.attrib.items() if bp is not None else []) if k != "id"}
                b_fmt = _para_formats(bp) if bp is not None else set()
                # collect original formatting for change accounting
                old_fmt = _para_formats(p)
                old_attrs = {k: v for k, v in p.attrib.items() if k != "id"}
                parts: list[Any] = []
                _collect_inline(p, parts)
                # count colored/highlighted spans removed
                colored = sum(1 for t in p.iter() if t is not p and any(k in t.attrib for k in TEXT_COLOR_ATTRS))
                info["colored_inline_removed"] = info.get("colored_inline_removed", 0) + colored
                container = parts
                for tag in reversed(INLINE_FMT_ORDER):
                    if tag in b_fmt:
                        w = ET.Element(tag)
                        _fill(w, container)
                        container = [w]
                p.attrib.clear()
                p.attrib.update(b_attrs)
                _fill(p, container)
                if old_attrs != b_attrs:
                    info["paragraphs_restyled"] += 1
                if old_fmt != b_fmt or colored:
                    info["inline_format_tags_changed"] += 1
    after_sig = [row_style(r) for r in rows]
    info["changed"] = bool(before_sig != after_sig or info["removed_background_cells"] or info["removed_data_cell_attrs"] or info["paragraphs_restyled"] or info["inline_format_tags_changed"])
    # verify every data row signature equals the first data row
    info["rows_consistent_after"] = all(s == after_sig[0] for s in after_sig)
    info["background_cells_after"] = sum(1 for r in rows for c in list(r) if "background-color" in c.attrib)
    return info


def collect_red_cells(tb: ET.Element) -> list[dict[str, Any]]:
    """List data-row cells with a non-default background color (light red row etc.)."""
    out: list[dict[str, Any]] = []
    rows = _data_rows(tb)
    for ri, tr in enumerate(rows, 1):
        for ci, cell in enumerate(list(tr)):
            bg = cell.get("background-color")
            if bg and bg.strip().lower() not in ("", "rgb(255,255,255)", "white", "transparent"):
                out.append({"row": ri, "col": ci, "background_color": bg})
    return out


def colored_inline_in_cells(tb: ET.Element, *, include_header: bool = False) -> list[dict[str, Any]]:
    """List inline text-color/background/highlight spans inside cells."""
    out: list[dict[str, Any]] = []
    tbody = tb.find("tbody")
    rows = list(tbody) if tbody is not None else []
    if include_header:
        thead = tb.find("thead")
        rows = (list(thead) if thead is not None else []) + rows
    for ri, tr in enumerate(rows):
        for ci, cell in enumerate(list(tr)):
            for t in cell.iter():
                if t is cell:
                    continue
                attrs = {k: v for k, v in t.attrib.items() if k in TEXT_COLOR_ATTRS}
                if attrs:
                    out.append({"row": ri, "col": ci, "tag": t.tag, "attrs": attrs, "text": text_of(t)[:30]})
    return out


def table_presentation_report(tb: ET.Element) -> dict[str, Any]:
    rows = _data_rows(tb)
    base = row_style(rows[0]) if rows else []
    mismatches: list[dict[str, Any]] = []
    for ri, tr in enumerate(rows[1:], 2):
        sig = row_style(tr)
        if sig != base:
            cols = [ci for ci in range(max(len(sig), len(base))) if ci >= len(sig) or ci >= len(base) or sig[ci] != base[ci]]
            mismatches.append({"data_row": ri, "cols": cols[:20], "count": len(cols)})
    red = collect_red_cells(tb)
    inline_colors = colored_inline_in_cells(tb)
    return {"kind": table_kind(tb), "table_id": tb.get("id"), "data_rows": len(rows),
            "base_row_style": base, "row_mismatches": mismatches,
            "rows_all_equal_first_data_row": not mismatches,
            "data_background_cells": red, "data_background_cell_count": len(red),
            "data_inline_color_spans": inline_colors, "data_inline_color_count": len(inline_colors)}


# ---------------------------------------------------------------------------
# document-level pure analysis / planning
# ---------------------------------------------------------------------------

def _is_template_note_text(t: str) -> bool:
    s = str(t or "")
    return any(m in s for m in TEMPLATE_NOTE_MARKERS)


def _is_static_qa_text(tag: str, t: str) -> bool:
    s = str(t or "").strip()
    if not s:
        return False
    if tag in ("h1", "h2", "h3", "h4"):
        return any(m in s for m in STATIC_QA_MARKERS)
    return bool(re.match(r"^(质检评价|质量提示|质检结论|质检意见|智能体质检评价|AI\s*质检|附录)", s)) or "质检评价如下" in s or "智能体质检评价" in s


def link_section_elements(root: ET.Element) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, code in (("scene", "3.1"), ("support", "7.1"), ("institution", "7.2")):
        h, body = find_section_blocks(root, lambda tag, t, code=code: tag == "h2" and t.startswith(code))
        lis = []
        for b in body:
            if b.tag == "ul":
                lis.extend(list(b))
            elif b.tag == "li":
                lis.append(b)
        out[key] = {"heading": {"tag": h.tag, "id": h.get("id"), "text": text_of(h).strip()} if h is not None else None,
                    "body_tags": [b.tag for b in body],
                    "lis": [{"id": li.get("id"), "text": text_of(li), "links": [a.get("href") for a in li.iter("a")],
                             "link_texts": [text_of(a) for a in li.iter("a")],
                             "raw_text_outside_links": "".join(x for x in _text_outside_links(li))} for li in lis],
                    "body_text": "".join(text_of(b) for b in body)}
    return out


def _text_outside_links(li: ET.Element) -> list[str]:
    parts: list[str] = []

    def walk(el: ET.Element, in_link: bool = False) -> None:
        if el.text and not in_link:
            parts.append(el.text)
        for ch in list(el):
            walk(ch, in_link or ch.tag == "a")
            if ch.tail and not in_link and ch.tail:
                parts.append(ch.tail)
    walk(li)
    return parts


def template_note_blocks(root: ET.Element) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, el in enumerate(top_blocks(root)):
        if el.tag == "table":
            continue
        t = text_of(el).strip()
        if _is_template_note_text(t):
            out.append({"index": i, "id": el.get("id"), "tag": el.tag, "text": t[:160]})
        elif el.tag == "blockquote":
            # a blockquote that only contains template instructions
            if any(_is_template_note_text(x) for x in t.split("\n")) or _is_template_note_text(t):
                out.append({"index": i, "id": el.get("id"), "tag": el.tag, "text": t[:160]})
    return out


def static_qa_blocks(root: ET.Element) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    els = top_blocks(root)
    skip_until_h1 = False
    for i, el in enumerate(els):
        t = text_of(el).strip()
        if el.tag == "table":
            if skip_until_h1:
                out.append({"index": i, "id": el.get("id"), "tag": el.tag, "text": "(table inside static QA/appendix section)"})
            continue
        if el.tag == "h1":
            skip_until_h1 = _is_static_qa_text(el.tag, t)
            if skip_until_h1:
                out.append({"index": i, "id": el.get("id"), "tag": el.tag, "text": t[:120]})
            continue
        if skip_until_h1:
            out.append({"index": i, "id": el.get("id"), "tag": el.tag, "text": t[:120]})
            continue
        if _is_static_qa_text(el.tag, t):
            out.append({"index": i, "id": el.get("id"), "tag": el.tag, "text": t[:120]})
    return out


def table_blocks(root: ET.Element) -> list[ET.Element]:
    return [el for el in top_blocks(root) if el.tag == "table"]


def audit_doc_presentation(content: str, *, flow_title: str, scene_url: str, support_url: str) -> dict[str, Any]:
    """Audit DocxXML against UAT-R01/R02/R03/R04/R09. Returns issues & evidence."""
    root = parse_docxml(content)
    issues: list[str] = []
    scene_display, support_display = reference_display_texts(flow_title)
    links = link_section_elements(root)
    # --- R01: links ---
    for key, expect_url, expect_text, code in (("scene", scene_url, scene_display, "3.1"), ("support", support_url, support_display, "7.1")):
        sec = links[key]
        if sec["heading"] is None:
            issues.append(f"R01:{key}:heading_{code}_missing")
        lis = sec["lis"]
        if len(lis) != 1:
            issues.append(f"R01:{key}:expected_one_bullet_got_{len(lis)}")
        for li in lis:
            if li["links"] != [expect_url]:
                issues.append(f"R01:{key}:link_url_mismatch_or_missing")
            if li["text"].strip() != expect_text:
                issues.append(f"R01:{key}:visible_text_not_flow_title_label")
            if li["link_texts"] and li["link_texts"][0].strip() != expect_text:
                issues.append(f"R01:{key}:link_display_text_mismatch")
            if "http://" in li["raw_text_outside_links"] or "https://" in li["raw_text_outside_links"]:
                issues.append(f"R01:{key}:raw_url_outside_link")
            if re.match(r"^\s*(流程场景清单|流程支撑文件)\s*[：:]", li["text"]):
                issues.append(f"R01:{key}:colon_prefix_text")
            if re.search(r"本流程共|共计\s*\d+\s*个场景|如下表所示|详见下表|（https?://", li["text"]):
                issues.append(f"R01:{key}:overview_sentence")
        if any(b.tag not in ("ul",) for b in []):
            pass
        non_list = [t for t in sec["body_tags"] if t not in ("ul",)]
        if non_list:
            issues.append(f"R01:{key}:non_bullet_body_blocks:{','.join(non_list)}")
    inst = links["institution"]
    if inst["heading"] is None:
        issues.append("R01:7.2_heading_missing")
    if inst["lis"]:
        issues.append("R01:7.2_should_stay_blank_but_has_list_items")
    if inst["body_text"].strip():
        issues.append("R01:7.2_should_stay_blank")
    # --- R04: template notes ---
    tn = template_note_blocks(root)
    if tn:
        issues.append(f"R04:template_note_blocks_present:{len(tn)}")
    full_text = text_of(root)
    for m in ("模板说明，正式文件删除", "模板说明,正式文件删除", "正式文件删除："):
        if m in full_text:
            issues.append(f"R04:template_note_text_present:{m}")
    # --- R09: static QA / appendix ---
    qa = static_qa_blocks(root)
    if qa:
        issues.append(f"R09:static_qa_or_appendix_blocks_present:{len(qa)}")
    # --- tables / R02 / R03 ---
    tables = table_blocks(root)
    kinds = [table_kind(t) for t in tables]
    table_reports = [table_presentation_report(t) for t in tables]
    for kind, rep in zip(kinds, table_reports):
        if kind in (ROLE_TABLE, L5_TABLE, KPI_TABLE):
            if not rep["rows_all_equal_first_data_row"]:
                issues.append(f"R02:{kind}:data_rows_differ_from_first_row:{len(rep['row_mismatches'])}")
            if rep["data_inline_color_count"]:
                issues.append(f"R03:{kind}:inline_text_color_or_highlight_in_data_rows:{rep['data_inline_color_count']}")
        if kind == KPI_TABLE:
            if rep["data_background_cell_count"]:
                issues.append(f"R03:kpi:light_red_or_colored_data_row_background:{rep['data_background_cell_count']} cells")
    # --- structure ---
    h1 = [el for el in top_blocks(root) if el.tag == "h1"]
    h2 = [el for el in top_blocks(root) if el.tag == "h2"]
    headings = {"h1": [text_of(x).strip() for x in h1], "h2": [text_of(x).strip() for x in h2]}
    if len(h1) != 7:
        issues.append(f"structure:expected_7_h1_got_{len(h1)}")
    if len(tables) != 4:
        issues.append(f"structure:expected_4_tables_got_{len(tables)}")
    if any("附录" in t for t in headings["h1"] + headings["h2"]):
        issues.append("R09:appendix_heading_present")
    return {
        "ok": not issues, "issues": issues,
        "flow_title": flow_title,
        "links": {"scene": {"url_masked": mask_url(scene_url), "expected_display_text": scene_display,
                            "lis": [{"block_id": li["id"], "text": li["text"], "text_masked": mask_url(li["text"]),
                                     "links_masked": [mask_url(u) for u in li["links"]],
                                     "link_texts_masked": [mask_url(t) for t in li["link_texts"]],
                                     "raw_text_outside_links": li["raw_text_outside_links"]} for li in links["scene"]["lis"]]},
                   "support": {"url_masked": mask_url(support_url), "expected_display_text": support_display,
                               "lis": [{"block_id": li["id"], "text": li["text"], "text_masked": mask_url(li["text"]),
                                        "links_masked": [mask_url(u) for u in li["links"]],
                                        "link_texts_masked": [mask_url(t) for t in li["link_texts"]],
                                        "raw_text_outside_links": li["raw_text_outside_links"]} for li in links["support"]["lis"]]},
                   "institution_7_2": {"heading": inst["heading"], "body_tags": inst["body_tags"], "body_text": inst["body_text"]}},
        "template_notes": tn, "static_qa_blocks": qa,
        "tables": [{"kind": k, "table_id": rep["table_id"], "data_rows": rep["data_rows"],
                    "rows_all_equal_first_data_row": rep["rows_all_equal_first_data_row"],
                    "row_mismatches": rep["row_mismatches"][:10],
                    "data_background_cell_count": rep["data_background_cell_count"],
                    "data_background_cells_sample": rep["data_background_cells"][:3],
                    "data_inline_color_count": rep["data_inline_color_count"],
                    "base_row_style": rep["base_row_style"]} for k, rep in zip(kinds, table_reports)],
        "structure": {"h1": headings["h1"], "h2": headings["h2"], "table_kinds": kinds,
                      "title": text_of(next((e for e in top_blocks(root) if e.tag == "title"), ET.Element("title"))).strip()[:60],
                      "images": len(list(root.iter("img"))), "blockquote_blocks": len([e for e in top_blocks(root) if e.tag == "blockquote"])},
    }


def reference_display_texts(flow_title: str) -> tuple[str, str]:
    """Visible hyperlink texts for 3.1 / 7.1: ``{flow_title}场景清单`` / ``{flow_title}支撑文件``."""
    t = str(flow_title or "").strip()
    return f"{t}场景清单", f"{t}支撑文件"


def is_template_note_text(text: str) -> bool:
    return _is_template_note_text(text)


def strip_template_note_text(value: Any) -> Any:
    """Projection-time filter (UAT-R04): drop template-instruction lines from cell text.

    Applied by projector.build_write_plan / doc_writer.build_doc_table_plan so model
    or template placeholder instructions never get projected into the formal doc.
    """
    if not isinstance(value, str) or not value:
        return value
    kept = [ln for ln in value.split("\n") if not any(m in ln for m in TEMPLATE_NOTE_MARKERS)]
    return "\n".join(kept).strip() if len(kept) != len(value.split("\n")) else value


def sanitize_plan_template_notes(plan: dict[str, Any]) -> int:
    """Filter template-instruction text out of projector write-plan row values in place. Returns changed count."""
    changed = 0
    support = plan.get("support") or {}
    for tab in support.get("tabs") or []:
        for row in tab.get("rows") or []:
            vals = row.get("values")
            if isinstance(vals, list):
                new = [strip_template_note_text(v) for v in vals]
                if new != vals:
                    changed += sum(1 for a, b in zip(vals, new) if a != b)
                    row["values"] = new
    doc = plan.get("doc") or {}
    for tab in doc.get("tables") or []:
        rows = tab.get("rows")
        if isinstance(rows, list):
            for ri, row in enumerate(rows):
                if isinstance(row, list):
                    new = [strip_template_note_text(v) for v in row]
                    if new != row:
                        changed += sum(1 for a, b in zip(row, new) if a != b)
                        rows[ri] = new
    return changed


# ---------------------------------------------------------------------------
# adapter operations (real Feishu APIs)
# ---------------------------------------------------------------------------

def _doc_ai_fetch(adapter: Any, doc_token: str) -> dict[str, Any]:
    data = adapter.client.api_data(
        "POST", f"{DOC_AI_BASE}/{doc_token}/fetch",
        body={"format": "xml", "export_option": {"export_block_id": True, "export_style_attrs": True, "export_cite_extra_data": True}},
        what="docs_ai fetch full styles",
    )
    doc = data.get("document") or {}
    return {"content": str(doc.get("content") or ""), "revision_id": doc.get("revision_id"), "document_id": doc.get("document_id") or doc_token}


def _doc_ai_update(adapter: Any, doc_token: str, body: Mapping[str, Any]) -> dict[str, Any]:
    return adapter.client.api_data("PUT", f"{DOC_AI_BASE}/{doc_token}", body=dict(body), what=f"docs_ai update {body.get('command')}")


def list_comments(adapter: Any, doc_token: str) -> dict[str, Any]:
    payload = adapter.client.api_data("GET", f"/drive/v1/files/{doc_token}/comments",
                                      params={"page_size": 100, "file_type": "docx"}, what="list comments")
    items = payload.get("items") or []
    return {"count": len(items), "ids": [c.get("comment_id") for c in items],
            "solved": sum(1 for c in items if c.get("is_solved")),
            "active": sum(1 for c in items if not c.get("is_solved")),
            "whole": sum(1 for c in items if c.get("is_whole"))}


def _guard(protected_tokens: Iterable[str], doc_token: str, stage: str) -> None:
    if doc_token in {str(x) for x in protected_tokens if x}:
        raise DocRenderError("write_guard", "PROTECTED_ORIGINAL_WRITE_FORBIDDEN",
                             "拒绝写入受保护的原件/模板/旧数据资产 token；只允许写入测试/UAT 候选副本", extra={"doc_token_masked": mask_url(doc_token)})


def patch_reference_links(adapter: Any, doc_token: str, *, flow_title: str, scene_url: str, support_url: str,
                          allow_write: bool = False, protected_tokens: Iterable[str] = ()) -> dict[str, Any]:
    """UAT-R01: rewrite 3.1/7.1 bullet blocks to ONE hyperlink (display text = flow title + label).

    Uses blocks API v1 to locate the bullet block ids and PATCH update_text_elements
    (keeps the list block id, so comments/anchors on surrounding blocks are intact).
    """
    _guard(protected_tokens, doc_token, "link_guard")
    scene_display, support_display = reference_display_texts(flow_title)
    items = adapter.list_doc_blocks(doc_token)
    B = {b.get("block_id"): b for b in items if isinstance(b, Mapping)}
    root = B.get(doc_token) or {}
    children = list(root.get("children") or [])
    targets: list[dict[str, Any]] = []
    current: str | None = None
    for idx, cid in enumerate(children):
        b = B.get(cid) or {}
        bt = b.get("block_type")
        t = ""
        for k in ("text", "bullet", "heading1", "heading2"):
            blk = b.get(k)
            if isinstance(blk, dict):
                t = "".join((e.get("text_run") or {}).get("content", "") for e in blk.get("elements") or [])
                break
        if bt in (3, 4) and t.strip():
            current = "scene" if ("3.1" in t and "场景" in t) else ("support" if ("7.1" in t and "支撑文件" in t) else ("other" if ("7.2" in t or "7、" in t or "3.2" in t or "4、" in t) else None))
            continue
        if current in ("scene", "support") and bt == 12:
            display, url, kind = (scene_display, scene_url, "scene") if current == "scene" else (support_display, support_url, "support")
            blk = b.get("bullet") or {}
            elems = blk.get("elements") or []
            before_links = [((e.get("text_run") or {}).get("text_element_style") or {}).get("link", {}).get("url") for e in elems]
            before_links = [u for u in before_links if u]
            targets.append({"kind": kind, "block_id": cid, "index": idx, "label": "场景清单" if kind == "scene" else "支撑文件",
                            "display_text": display, "url": url, "before_text": t, "before_links": before_links,
                            "already_ok": t.strip() == display and before_links == [url]})
    writes = 0
    changes = []
    for tg in targets:
        ch = {k: tg[k] for k in ("kind", "block_id", "index", "label")}
        ch.update({"display_text": tg["display_text"], "url_masked": mask_url(tg["url"]),
                   "before_text_masked": mask_url(tg["before_text"]), "before_links_masked": [mask_url(u) for u in tg["before_links"]],
                   "action": "no_op" if tg["already_ok"] else "patch_bullet_hyperlink"})
        changes.append(ch)
        if tg["already_ok"] or not allow_write:
            continue
        body = {"update_text_elements": {"elements": [{"text_run": {
            "content": tg["display_text"],
            "text_element_style": {"bold": False, "italic": False, "underline": False, "strikethrough": False, "inline_code": False,
                                   "link": {"url": tg["url"]}}},
        }]}}
        if hasattr(adapter, "_patch_block"):
            adapter._patch_block(doc_token, tg["block_id"], body, "rewrite delivery reference link (bullet hyperlink)")
        else:
            raise DocRenderError("link", "ADAPTER_UNSUPPORTED", "adapter has no _patch_block")
        writes += 1
    out = {"ok": True, "mode": "write" if allow_write else "dry_run", "write_calls": writes,
           "flow_title": flow_title, "expected": {"scene": {"display_text": scene_display, "url_masked": mask_url(scene_url)},
                                                  "support": {"display_text": support_display, "url_masked": mask_url(support_url)}},
           "targets": changes, "transformations": [{"kind": "scene", "op": "hyperlinked_short_label", "display_text": scene_display},
                                                    {"kind": "support", "op": "hyperlinked_short_label", "display_text": support_display}]}
    out["ok"] = bool(targets) and all(not c["action"].startswith("patch") or allow_write or True for c in changes) and len(targets) == 2
    if allow_write:
        # readback through docx XML (single authoritative style view) + blocks v1
        rb = _doc_ai_fetch(adapter, doc_token)
        aud = audit_doc_presentation(rb["content"], flow_title=flow_title, scene_url=scene_url, support_url=support_url)
        link_issues = [i for i in aud["issues"] if i.startswith("R01")]
        out["readback"] = {"revision_id": rb["revision_id"], "link_issues": link_issues,
                           "links": aud["links"], "ok": not link_issues}
        out["ok"] = not link_issues
    return out


def plan_presentation_cleanup(content: str, *, flow_title: str, scene_url: str, support_url: str) -> dict[str, Any]:
    """Pure planning: what to delete/replace in the doc to satisfy UAT-R01..R04/R09."""
    root = parse_docxml(content)
    notes = template_note_blocks(root)
    qa = static_qa_blocks(root)
    tables = []
    for tb in table_blocks(root):
        kind = table_kind(tb)
        if kind not in NORMALIZED_TABLE_KINDS:
            continue
        probe = copy.deepcopy(tb)
        info = normalize_table_element(probe)
        rep = table_presentation_report(tb)
        tables.append({"kind": kind, "table_id": tb.get("id"), "data_rows": rep["data_rows"],
                       "needs_normalize": bool(info["changed"] or not rep["rows_all_equal_first_data_row"] or rep["data_background_cell_count"] or rep["data_inline_color_count"]),
                       "removed_background_cells": info.get("removed_background_cells", 0),
                       "colored_inline_removed": info.get("colored_inline_removed", 0),
                       "paragraphs_restyled": info.get("paragraphs_restyled", 0),
                       "inline_format_tags_changed": info.get("inline_format_tags_changed", 0),
                       "rows_consistent_after": info.get("rows_consistent_after"),
                       "new_xml": serialize_element(_strip_ids(probe)),
                       "before_report": {"row_mismatches": rep["row_mismatches"], "data_background_cell_count": rep["data_background_cell_count"],
                                         "data_background_cells_sample": rep["data_background_cells"][:3],
                                         "data_inline_color_count": rep["data_inline_color_count"]}})
    return {"template_notes": notes, "static_qa_blocks": qa, "tables": tables}


def _strip_ids(el: ET.Element) -> ET.Element:
    for x in el.iter():
        x.attrib.pop("id", None)
    return el


def _definition_paragraphs(root: ET.Element) -> list[ET.Element]:
    """Return paragraph elements under section 1 (definition + scope)."""
    children = list(root)
    for i, el in enumerate(children):
        if el.tag == "h1" and text_of(el).strip().startswith("1、业务定义"):
            out = []
            for sib in children[i + 1:]:
                if sib.tag == "h1":
                    break
                if sib.tag == "p":
                    out.append(sib)
            return out
    return []


def plan_definition_scope_rewrite(content: str, *, definition: str | None = None,
                                  scope: str | None = None) -> dict[str, Any]:
    """Pure plan: replace the template's definition/scope paragraphs from model data."""
    if definition is None and scope is None:
        return {"skipped": True, "ok": True, "rewrites": [], "issues": []}
    root = parse_docxml(content)
    paras = _definition_paragraphs(root)
    targets: list[tuple[int, str, str]] = []
    if definition:
        targets.append((0, "definition", str(definition).strip()))
    if scope:
        targets.append((1, "scope", str(scope).strip()))
    issues: list[str] = []
    if len(paras) < (2 if definition and scope else 1):
        issues.append("定位不到第1章定义/范围段落")
        return {"skipped": False, "ok": False, "rewrites": [], "issues": issues}
    rewrites = []
    for idx, field, target in targets:
        el = paras[idx]
        actual = text_of(el).strip()
        rewrites.append({"block_id": el.get("id"), "field": field,
                         "before_text": actual, "after_text": target,
                         "changed": actual != target})
    return {"skipped": False, "ok": not issues, "rewrites": rewrites, "issues": issues}


def verify_definition_scope(content: str, *, definition: str | None = None,
                            scope: str | None = None) -> dict[str, Any]:
    """Deterministic readback: section-1 paragraphs must equal model definition/scope."""
    if definition is None and scope is None:
        return {"ok": True, "skipped": True, "issues": []}
    root = parse_docxml(content)
    paras = _definition_paragraphs(root)
    issues: list[str] = []
    checks: list[dict[str, Any]] = []
    for idx, field, expected in ((0, "definition", definition), (1, "scope", scope)):
        if not expected:
            continue
        if len(paras) <= idx:
            issues.append(f"missing_{field}_paragraph")
            checks.append({"field": field, "ok": False, "actual_sha256": None})
            continue
        actual = text_of(paras[idx]).strip()
        exp = str(expected).strip()
        ok = actual == exp
        checks.append({"field": field, "ok": ok,
                       "actual_sha256": hashlib.sha256(actual.encode("utf-8")).hexdigest(),
                       "expected_sha256": hashlib.sha256(exp.encode("utf-8")).hexdigest()})
        if not ok:
            issues.append(f"{field}_mismatch")
    return {"ok": not issues, "skipped": False, "checks": checks, "issues": issues}


def write_definition_scope(adapter: Any, doc_token: str, *, definition: str | None = None,
                           scope: str | None = None, allow_write: bool = False,
                           protected_tokens: Iterable[str] = ()) -> dict[str, Any]:
    """Focused stage-1 writer for chapter 1 business definition/scope only.

    Unlike ``normalize_document_presentation`` this never touches template
    notes, tables, links, images or any other chapter.  Dry-run (default) reads
    and plans with zero writes; apply patches only the two located paragraph
    blocks, then re-reads DocxXML and verifies both values.
    """
    _guard(protected_tokens, doc_token, "definition_scope_guard")
    out: dict[str, Any] = {
        "schema": "flow-expert.doc-render.definition/1.0", "ok": False,
        "status": "not_run", "dry_run": not allow_write, "doc_token_masked": mask_url(doc_token),
        "write_calls": 0, "actions": [], "plan": {}, "verification": {},
        "issues": [],
    }
    try:
        before = _doc_ai_fetch(adapter, doc_token)
    except Exception as exc:  # noqa: BLE001
        out.update({"status": "read_failed", "issues": [f"fetch_failed:{type(exc).__name__}"]})
        return out
    content = str(before.get("content") or "")
    plan = plan_definition_scope_rewrite(
        content, definition=(str(definition).strip() if definition is not None else None),
        scope=(str(scope).strip() if scope is not None else None),
    )
    out["plan"] = plan
    out["revision_before"] = before.get("revision_id")
    if plan.get("skipped"):
        out.update({"ok": True, "status": "skipped"})
        return out
    if not plan.get("ok"):
        out.update({"status": "needs_review", "issues": list(plan.get("issues") or [])})
        return out
    if not allow_write:
        out.update({"ok": True, "status": "dry_run"})
        return out
    patch = getattr(adapter, "patch_block_text", None)
    if not callable(patch):
        out.update({"status": "adapter_unsupported", "issues": ["adapter has no patch_block_text"]})
        return out
    for rw in plan.get("rewrites") or []:
        if not rw.get("changed"):
            continue
        bid = str(rw.get("block_id") or "")
        if not bid:
            out["issues"].append("missing_block_id:" + str(rw.get("field")))
            continue
        try:
            patch(doc_token, bid, str(rw.get("after_text") or ""))
            out["write_calls"] += 1
            out["actions"].append({
                "op": "rewrite_definition_scope", "field": rw.get("field"),
                "block_id": bid, "before_text": rw.get("before_text"),
                "after_text": rw.get("after_text"),
            })
        except Exception as exc:  # noqa: BLE001
            out["issues"].append(f"write_failed:{rw.get('field')}:{type(exc).__name__}")
    if out["issues"]:
        out.update({"status": "failed"})
        return out
    try:
        after = _doc_ai_fetch(adapter, doc_token)
        ver = verify_definition_scope(
            str(after.get("content") or ""),
            definition=(str(definition).strip() if definition is not None else None),
            scope=(str(scope).strip() if scope is not None else None),
        )
        out["verification"] = ver
        out["revision_after"] = after.get("revision_id")
        out["ok"] = bool(ver.get("ok"))
        out["status"] = "applied" if out["ok"] else "readback_mismatch"
        if not out["ok"]:
            out["issues"] = list(ver.get("issues") or [])
    except Exception as exc:  # noqa: BLE001
        out.update({"status": "readback_failed",
                    "issues": [f"readback_failed:{type(exc).__name__}"]})
    return out


def normalize_document_presentation(adapter: Any, doc_token: str, *, flow_title: str, scene_url: str, support_url: str,
                                    allow_write: bool = False, protected_tokens: Iterable[str] = (),
                                    evidence_dir: Any = None, definition: str | None = None,
                                    scope: str | None = None) -> dict[str, Any]:
    """One call product repair path for UAT-R01/R02/R03/R04/R09 on a doc copy.

    Default dry-run (zero writes). With ``allow_write=True``: deletes template-note
    and static-QA root blocks, normalizes 3.1/7.1 bullets to hyperlinked short labels,
    replaces roles/L5/KPI tables with normalized rows (clears red background), then
    reads back DocxXML + blocks + comments and audits everything.
    """
    _guard(protected_tokens, doc_token, "normalize_guard")
    before = _doc_ai_fetch(adapter, doc_token)
    content = before["content"]
    before_audit = audit_doc_presentation(content, flow_title=flow_title, scene_url=scene_url, support_url=support_url)
    plan = plan_presentation_cleanup(content, flow_title=flow_title, scene_url=scene_url, support_url=support_url)
    definition_plan = plan_definition_scope_rewrite(content, definition=definition, scope=scope)
    comments_before = list_comments(adapter, doc_token)
    result: dict[str, Any] = {"schema": "flow-expert.doc-render/v1", "ok": False, "mode": "write" if allow_write else "dry_run",
                              "doc_token_masked": mask_url(doc_token), "flow_title": flow_title,
                              "revision_before": before["revision_id"], "comments_before": comments_before,
                              "before_audit": before_audit, "plan": {"template_note_blocks": plan["template_notes"],
                                                                      "static_qa_blocks": plan["static_qa_blocks"],
                                                                      "tables": [{k: v for k, v in t.items() if k != "new_xml"} for t in plan["tables"]]},
                              "actions": [], "write_calls": 0}
    result["plan"]["definition_scope"] = definition_plan
    if not definition_plan.get("ok"):
        result["definition_scope_error"] = definition_plan.get("issues") or []
        return result
    if not allow_write:
        return result
    if evidence_dir is not None:
        from pathlib import Path
        ed = Path(evidence_dir)
        ed.mkdir(parents=True, exist_ok=True)
        (ed / f"before_{doc_token[:4]}_docx.xml").write_text(content, encoding="utf-8")
    actions: list[dict[str, Any]] = []
    writes = 0
    # 1) delete template-note + static-QA root blocks (one batch, comma-separated ids)
    del_ids = [b["id"] for b in plan["template_notes"] + plan["static_qa_blocks"] if b.get("id")]
    if del_ids:
        resp = _doc_ai_update(adapter, doc_token, {"format": "xml", "command": "block_delete", "block_id": ",".join(del_ids), "revision_id": -1})
        writes += 1
        actions.append({"op": "block_delete", "block_ids_removed": [i[:6] + "…" for i in del_ids],
                        "blocks": [{"tag": b["tag"], "text": b["text"][:100], "reason": "template_note" if b in plan["template_notes"] else "static_qa"} for b in plan["template_notes"] + plan["static_qa_blocks"]],
                        "result": str(resp.get("result") or "ok") if isinstance(resp, dict) else "ok"})
    # 2) bullets → hyperlinked short labels
    lres = patch_reference_links(adapter, doc_token, flow_title=flow_title, scene_url=scene_url, support_url=support_url,
                                 allow_write=True, protected_tokens=protected_tokens)
    writes += int(lres.get("write_calls") or 0)
    actions.append({"op": "rewrite_reference_links", "write_calls": lres.get("write_calls"), "targets": lres.get("targets")})
    # 2b) definition/scope paragraphs from the model (new-source copies only)
    for rw in definition_plan.get("rewrites") or []:
        if not rw.get("changed"):
            continue
        resp = adapter.patch_block_text(doc_token, rw["block_id"], rw["after_text"])
        writes += 1
        actions.append({"op": "rewrite_definition_scope", "field": rw["field"],
                        "block_id_masked": str(rw["block_id"] or "")[:6] + "…",
                        "before_sha256": hashlib.sha256(rw["before_text"].encode("utf-8")).hexdigest(),
                        "after_sha256": hashlib.sha256(rw["after_text"].encode("utf-8")).hexdigest(),
                        "result": "ok" if isinstance(resp, dict) else "submitted"})
    # 3) replace normalized tables
    for t in plan["tables"]:
        if not t.get("needs_normalize"):
            actions.append({"op": "table_noop", "kind": t["kind"], "table_id": t["table_id"]})
            continue
        resp = _doc_ai_update(adapter, doc_token, {"format": "xml", "command": "block_replace", "block_id": t["table_id"],
                                                    "content": t["new_xml"], "revision_id": -1})
        writes += 1
        new_blocks = []
        if isinstance(resp, dict):
            docd = resp.get("document") or {}
            new_blocks = [{"block_id_masked": str(b.get("block_id") or "")[:6] + "…", "block_type": b.get("block_type")} for b in (docd.get("new_blocks") or [])][:6]
        actions.append({"op": "table_block_replace", "kind": t["kind"], "old_table_id_masked": str(t["table_id"] or "")[:6] + "…",
                        "data_rows": t["data_rows"], "removed_background_cells": t["removed_background_cells"],
                        "colored_inline_removed": t["colored_inline_removed"], "paragraphs_restyled": t["paragraphs_restyled"],
                        "inline_format_tags_changed": t["inline_format_tags_changed"], "rows_consistent_after_plan": t["rows_consistent_after"],
                        "new_blocks": new_blocks, "result": str(resp.get("result") or "ok") if isinstance(resp, dict) else "ok"})
    # 4) readback: XML full styles + blocks v1 + comments
    after = _doc_ai_fetch(adapter, doc_token)
    after_content = after["content"]
    after_audit = audit_doc_presentation(after_content, flow_title=flow_title, scene_url=scene_url, support_url=support_url)
    definition_after = verify_definition_scope(after_content, definition=definition, scope=scope)
    blocks_after = adapter.list_doc_blocks(doc_token)
    comments_after = list_comments(adapter, doc_token)
    if evidence_dir is not None:
        from pathlib import Path
        ed = Path(evidence_dir)
        (ed / "after_docx.xml").write_text(after_content, encoding="utf-8")
        (ed / "after_blocks.json").write_text(json.dumps(blocks_after, ensure_ascii=False), encoding="utf-8")
    result.update({"revision_after": after["revision_id"], "write_calls": writes, "actions": actions,
                   "after_audit": after_audit, "definition_scope_after": definition_after,
                   "comments_after": comments_after,
                   "comments_preserved": comments_after["count"] == comments_before["count"] and comments_after["active"] == comments_before["active"],
                   "blocks_total_before": None, "blocks_total_after": len(blocks_after)})
    result["ok"] = bool(after_audit["ok"] and definition_after.get("ok") and result["comments_preserved"]
                        and comments_after["count"] == comments_before["count"])
    return result


__all__ = [
    "DocRenderError", "ROLE_TABLE", "L5_TABLE", "KPI_TABLE", "KCP_TABLE",
    "parse_docxml", "serialize_element", "text_of", "table_kind", "table_presentation_report",
    "normalize_table_element", "collect_red_cells", "colored_inline_in_cells", "row_style", "cell_style",
    "audit_doc_presentation", "reference_display_texts", "patch_reference_links",
    "plan_presentation_cleanup", "normalize_document_presentation", "list_comments", "mask_url", "short_link",
    "plan_definition_scope_rewrite", "verify_definition_scope", "platform_url",
    "write_definition_scope",
]
