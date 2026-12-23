# -*- coding: utf-8 -*-
"""INC-0633: single deterministic content-ownership audit for stage1/2.

Pure checks only: callers pass raw online readbacks + config + model content.
No business word blacklists; ownership is decided by document/scene/sheet
structure and the new-copy tokens.  The same functions serve the in-process
write gates and the offline read-only incident audit tool.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import doc_render as dr

HEADINGS = (
    "1、业务定义与适用范围",
    "2、关键风险控制点",
    "3、业务流程设计",
    "4、流程角色职责",
    "5、L5活动说明",
    "6、流程绩效指标",
    "7、支撑文件",
)
TABLE_HEADERS = {
    "roles": ["序号", "角色名称", "角色职责", "对应岗位/职位", "授权规则"],
    "kcp": ["活动编号", "活动名称", "质量与风险控制要求", "配套PPI"],
    "l5": ["编号", "活动名称", "活动描述", "责任角色", "输入", "输出"],
    "kpi": ["序号", "指标名称", "指标定义", "设置目的", "目标值", "责任角色",
            "指标类型", "计算公式", "适用范围", "统计频率", "统计维度",
            "度量单位", "指标成熟度", "数据来源"],
}
SCENE_META = ["序号", "流程场景名称", "上游触发业务", "是否跨层级"]


def _norm(v: Any) -> str:
    return re.sub(r"\s+", "", str(v or "")).strip()


def _clean_header(rows: Sequence[Sequence[Any]] | None) -> list[str]:
    if not rows:
        return []
    return [_norm(x) for x in rows[0]]


def _header_matches(kind: str, got: Sequence[str], expected: Sequence[str]) -> bool:
    if len([x for x in got]) != len(expected):
        return False
    for gi, (g, e) in enumerate(zip([_norm(x) for x in got], [_norm(x) for x in expected])):
        if kind == "l5" and gi == 4 and g.startswith("输入"):
            continue
        if kind == "l5" and gi == 5 and g.startswith("输出"):
            continue
        if g != e:
            return False
    return True


def load_support_headers(root: Path | None = None) -> dict[str, list[str]]:
    base = Path(root) if root else Path(__file__).resolve().parent
    c = json.loads((base / "standards" / "template-contract.json").read_text(encoding="utf-8"))
    return {str(t["name"]): [str(x) for x in (t.get("header") or [])]
            for t in (c.get("support") or {}).get("tabs") or []}


def _top_sections(root: Any) -> tuple[list[str], list[tuple[str, list[Any]]]]:
    """Return h1 headings and (h1 heading, following top blocks) pairs."""
    headings: list[str] = []
    sections: list[tuple[str, list[Any]]] = []
    current = ""
    follow: list[Any] = []
    for el in dr.top_blocks(root):
        if el.tag == "h1":
            if current or follow:
                sections.append((current, follow))
            current = dr.text_of(el).strip()
            headings.append(current)
            follow = []
        else:
            follow.append(el)
    if current or follow:
        sections.append((current, follow))
    return headings, sections


def _table_maps(root: Any) -> tuple[dict[str, Any], list[str]]:
    issues: list[str] = []
    out: dict[str, Any] = {}
    for tb in dr.table_blocks(root):
        try:
            kind = dr.table_kind(tb)
        except Exception:
            kind = ""
        if not kind or kind in out:
            issues.append(f"document_table_kind_invalid_or_duplicate:{kind!r}")
            continue
        out[kind] = tb
    return out, issues


def _table_rows_xml(tb: Any) -> list[list[str]]:
    trs = tb.findall(".//tr")
    rows: list[list[str]] = []
    for tr in trs:
        cells = tr.findall("./th") + tr.findall("./td")
        rows.append([dr.text_of(c).strip() for c in cells])
    return rows


def _scan_links_xml(root: Any) -> set[str]:
    found: set[str] = set()
    for el in root.iter():
        if el.tag == "cite":
            tok = el.attrib.get("doc-id") or ""
            if tok:
                found.add(tok)
        if el.tag == "a" and el.attrib.get("href"):
            found.add(el.attrib["href"])
        for k, v in el.attrib.items():
            if "token" in k.lower() and v:
                found.add(str(v))
    return found


def _scan_links_blocks(blocks: Iterable[Mapping[str, Any]]) -> set[str]:
    found: set[str] = set()
    for b in blocks or []:
        payload = b.get("bullet") or b.get("text") or {}
        for el in payload.get("elements") or []:
            md = el.get("mention_doc") if isinstance(el, Mapping) else None
            if isinstance(md, Mapping):
                if md.get("token"):
                    found.add(str(md["token"]))
                if md.get("url"):
                    found.add(str(md["url"]))
            if isinstance(el, Mapping) and el.get("text_run"):
                style = (el.get("text_run") or {}).get("text_element_style") or {}
                link = style.get("link") or {}
                if isinstance(link, Mapping) and link.get("url"):
                    found.add(str(link["url"]))
    return found


def audit_blank_document(doc_xml: str, blocks: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Fail-closed check that a newly copied document is a blank structure."""
    issues: list[str] = []
    try:
        root = dr.parse_docxml(doc_xml)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "issues": [f"document_xml_invalid:{type(exc).__name__}"], "headings": []}
    headings, sections = _top_sections(root)
    if len(headings) != len(HEADINGS):
        issues.append(f"document_heading_count:{len(headings)}!={len(HEADINGS)}")
    for i, expected in enumerate(HEADINGS):
        if i >= len(headings) or not headings[i].startswith(expected):
            issues.append(f"document_heading_mismatch:{i + 1}:{headings[i] if i < len(headings) else 'missing'}")
    tables, ti = _table_maps(root)
    issues.extend(ti)
    for kind, expected in TABLE_HEADERS.items():
        tb = tables.get(kind)
        if tb is None:
            issues.append(f"document_table_missing:{kind}")
            continue
        rows = _table_rows_xml(tb)
        if not rows:
            issues.append(f"document_table_empty:{kind}")
            continue
        if not _header_matches(kind, rows[0], expected):
            issues.append(f"document_table_header_mismatch:{kind}")
        for ri, row in enumerate(rows[1:], start=2):
            if any(str(c).strip() for c in row):
                issues.append(f"template_residue:table:{kind}:row{ri}")
                break
    for heading, follow in sections:
        in_section1 = heading.startswith("1、")
        sub = ""
        uls_by_sub: dict[str, list[Any]] = {}
        for el in follow:
            if el.tag in ("h2", "h3"):
                sub = dr.text_of(el).strip()
                continue
            if el.tag == "ul":
                uls_by_sub.setdefault(sub, []).append(el)
                continue
            if el.tag == "table":
                continue
            if el.tag == "whiteboard":
                issues.append("template_residue:whiteboard")
                continue
            txt = dr.text_of(el).strip()
            if el.tag == "blockquote":
                issues.append("template_residue:blockquote")
                continue
            if el.tag == "p":
                if txt:
                    issues.append(f"template_residue:paragraph:{heading[:6]}:{txt[:24]}" if not in_section1
                                  else f"template_residue:section1_paragraph:{txt[:24]}")
            elif el.tag in ("img", "image"):
                issues.append("template_residue:image")
            elif el.tag not in ("title", "hr"):
                if txt:
                    issues.append(f"template_residue:block:{el.tag}:{txt[:24]}")
        for sub_text, uls in uls_by_sub.items():
            texts = [_norm(dr.text_of(u)) for u in uls]
            if sub_text.startswith("3.1"):
                if texts != [_norm("流程场景清单")]:
                    issues.append(f"template_residue:bullet_text_3.1:{texts}")
            elif sub_text.startswith("7.1"):
                if texts != [_norm("流程支撑文件")]:
                    issues.append(f"template_residue:bullet_text_7.1:{texts}")
            else:
                issues.append(f"template_residue:unexpected_bullets:{sub_text[:8]}")
    links = _scan_links_xml(root) | _scan_links_blocks(blocks or [])
    if links:
        issues.append("template_residue:old_links:" + ",".join(sorted(links))[:160])
    return {"ok": not issues, "issues": issues, "headings": headings}


def _links_from_blocks(blocks: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in blocks or []:
        if int(b.get("block_type") or 0) != 12:
            continue
        payload = b.get("bullet") or {}
        txt = "".join(str((el.get("text_run") or {}).get("content") or "")
                      for el in (payload.get("elements") or []) if isinstance(el, Mapping))
        urls: list[str] = []
        tokens: list[str] = []
        for el in payload.get("elements") or []:
            if not isinstance(el, Mapping):
                continue
            md = el.get("mention_doc")
            if isinstance(md, Mapping):
                if md.get("url"):
                    urls.append(str(md["url"]))
                if md.get("token"):
                    tokens.append(str(md["token"]))
            tr = el.get("text_run") or {}
            link = ((tr.get("text_element_style") or {}).get("link") or {}) if isinstance(tr, Mapping) else {}
            if isinstance(link, Mapping) and link.get("url"):
                urls.append(str(link["url"]))
        out.append({"text": txt.strip(), "urls": urls, "tokens": tokens})
    return out


def audit_stage1_document(doc_xml: str, blocks: Sequence[Mapping[str, Any]] | None, table_rows: Mapping[str, list[list[Any]]] | None,
                          *, tokens: Mapping[str, str], urls: Mapping[str, str], flow_title: str,
                          definition: str, scope: str, activity_rows: Sequence[Sequence[Any]] | None = None,
                          expected_table_rows: Mapping[str, list[list[Any]]] | None = None) -> dict[str, Any]:
    issues: list[str] = []
    try:
        root = dr.parse_docxml(doc_xml)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "issues": [f"document_xml_invalid:{type(exc).__name__}"]}
    headings, sections = _top_sections(root)
    if len(headings) != len(HEADINGS):
        issues.append(f"document_heading_count:{len(headings)}")
    for i, expected in enumerate(HEADINGS):
        if i >= len(headings) or not headings[i].startswith(expected):
            issues.append(f"document_heading_mismatch:{i + 1}")
    # document presentation rules (links/template notes/7.2 blank/tables)
    try:
        pres = dr.audit_doc_presentation(doc_xml, flow_title=flow_title,
                                         scene_url=str(urls.get("scene") or ""),
                                         support_url=str(urls.get("support") or ""))
        for it in pres.get("issues") or []:
            code = it.get("code") if isinstance(it, Mapping) else str(it)
            issues.append(f"doc_presentation:{code}")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"doc_presentation_audit_failed:{type(exc).__name__}")
    try:
        ver = dr.verify_definition_scope(doc_xml, definition=definition, scope=scope or None)
        if not ver.get("ok"):
            issues.extend(f"definition:{x}" for x in (ver.get("issues") or []))
    except Exception as exc:  # noqa: BLE001
        issues.append(f"definition_verify_failed:{type(exc).__name__}")
    # paragraphs outside section 1 must be empty; no blockquotes/unknown text blocks
    for heading, follow in sections:
        in_s1 = heading.startswith("1、")
        for el in follow:
            if el.tag in ("table", "ul", "whiteboard", "img", "image", "h2", "h3", "title"):
                continue
            if el.tag == "blockquote":
                issues.append("template_residue:blockquote")
                continue
            if el.tag == "p" and not in_s1 and dr.text_of(el).strip():
                issues.append(f"foreign_text:paragraph:{heading[:6]}")
    tables, ti = _table_maps(root)
    issues.extend(ti)
    for kind, expected in TABLE_HEADERS.items():
        tb = tables.get(kind)
        if tb is None:
            issues.append(f"document_table_missing:{kind}")
            continue
        rows = _table_rows_xml(tb)
        if not rows or not _header_matches(kind, rows[0], expected):
            issues.append(f"document_table_header_mismatch:{kind}")
        if kind in ("roles", "kcp", "kpi"):
            if expected_table_rows is not None and kind in expected_table_rows:
                data = rows[1:]
                exp = expected_table_rows.get(kind) or []
                if len(data) != len(exp) or any([_norm(x) for x in a] != [_norm(x) for x in b]
                                                 for a, b in zip(data, exp)):
                    issues.append(f"table_rows_mismatch:{kind}")
            else:
                for ri, row in enumerate(rows[1:], start=2):
                    if any(str(c).strip() for c in row):
                        issues.append(f"old_table_content:{kind}:row{ri}")
                        break
        if kind == "l5":
            data = rows[1:]
            if activity_rows is None:
                issues.append("l5_expected_rows_missing")
            if activity_rows is not None:
                if len(data) != len(activity_rows):
                    issues.append(f"l5_row_count:{len(data)}!={len(activity_rows)}")
                for idx, (got, exp) in enumerate(zip(data, activity_rows), start=1):
                    g = [_norm(x) for x in got]
                    e = [_norm(x) for x in exp]
                    if g != e:
                        issues.append(f"l5_row_mismatch:{idx}")
                        break
    # links in XML blocks must be exactly the new-copy scene/support URLs
    allowed_urls = {str(urls.get("scene") or ""), str(urls.get("support") or "")}
    allowed_tokens = {str(tokens.get("scene") or ""), str(tokens.get("support") or "")}
    link_tokens = _scan_links_xml(root)
    for t in link_tokens:
        if t in allowed_urls or t in allowed_tokens:
            continue
        issues.append(f"unexpected_document_link:{t[:80]}")
    blinks = _links_from_blocks(blocks)
    seen_urls: dict[str, int] = {}
    try:
        exp_scene_text, exp_support_text = dr.reference_display_texts(flow_title)
    except Exception:
        exp_scene_text, exp_support_text = "", ""
    for bl in blinks:
        text = _norm(bl["text"])
        target = "scene" if text == _norm(exp_scene_text) else ("support" if text == _norm(exp_support_text) else None)
        if target:
            if len(bl["urls"]) != 1:
                issues.append(f"{target}_link_count_or_missing_url")
            elif bl["urls"][0] in allowed_urls:
                seen_urls[target] = seen_urls.get(target, 0) + 1
            else:
                issues.append("scene_link_token_mismatch")
                issues.append(f"{target}_link_token_mismatch")
        elif bl["urls"] and any(u in allowed_urls for u in bl["urls"]):
            issues.append(f"unexpected_link_bullet_text:{text[:30]}")
    if "scene" not in seen_urls:
        issues.append("scene_link_not_bound_to_new_copy")
    if "support" not in seen_urls:
        issues.append("support_link_not_bound_to_new_copy")
    if seen_urls.get("scene", 0) != 1:
        issues.append(f"scene_link_count:{seen_urls.get('scene', 0)}")
    if seen_urls.get("support", 0) != 1:
        issues.append(f"support_link_count:{seen_urls.get('support', 0)}")
    return {"ok": not issues, "issues": issues}


def audit_blank_scene(values: Sequence[Sequence[Any]] | None) -> dict[str, Any]:
    issues: list[str] = []
    rows = [list(r) for r in (values or [])]
    if len(rows) < 2:
        return {"ok": False, "issues": ["scene_rows_missing"]}
    if _norm(rows[1][0] if len(rows[1]) > 0 else "") != "序号":
        issues.append("scene_meta_header_missing:A")
    hdr = [_norm(x) for x in rows[1][:4]]
    if hdr != [_norm(x) for x in SCENE_META]:
        issues.append(f"scene_meta_header_mismatch:{hdr}")
    for ri, row in enumerate(rows, start=1):
        if ri <= 2:
            continue
        for ci, cell in enumerate(row, start=1):
            if str(cell or "").strip():
                issues.append(f"template_residue:scene:r{ri}c{ci}")
                break
        if issues and issues[-1].startswith("template_residue:scene"):
            break
    for ri, row in enumerate(rows, start=1):
        for ci in range(5, len(row) + 1):
            if str(row[ci - 1] or "").strip():
                issues.append(f"template_residue:scene_activity_column:{ci}")
                break
        if issues and issues[-1].startswith("template_residue:scene_activity_column"):
            break
    return {"ok": not issues, "issues": issues}


def _scene_nonempty_extra(values: Sequence[Sequence[Any]], width: int, needed_rows: int) -> list[str]:
    issues: list[str] = []
    for ri, row in enumerate(values, start=1):
        if ri > needed_rows:
            if any(str(c or "").strip() for c in row):
                issues.append(f"scene_surplus_row:{ri}")
                break
        if len(row) > width and any(str(c or "").strip() for c in row[width:]):
            issues.append(f"scene_surplus_column_after:{width}")
            break
    return issues


def audit_scene_matrix(values: Sequence[Sequence[Any]] | None, expected: Sequence[Sequence[Any]]) -> dict[str, Any]:
    """Exact compare of live scene matrix rows/cols plus no surplus values."""
    issues: list[str] = []
    rows = [list(r) for r in (values or [])]
    exp = [list(r) for r in (expected or [])]
    if not exp:
        return {"ok": False, "issues": ["expected_scene_missing"]}
    width = len(exp[0])
    for ri, erow in enumerate(exp, start=1):
        lrow = rows[ri - 1] if ri - 1 < len(rows) else []
        for ci in range(width):
            got = _norm(lrow[ci]) if ci < len(lrow) else ""
            want = _norm(erow[ci]) if ci < len(erow) else ""
            if got != want:
                issues.append(f"scene_cell_mismatch:r{ri}c{ci + 1}")
                break
        if issues:
            break
    issues.extend(_scene_nonempty_extra(rows, width=width, needed_rows=len(exp)))
    return {"ok": not issues, "issues": issues}


def audit_blank_support(values_by_tab: Mapping[str, Sequence[Sequence[Any]]] | None,
                        *, headers: Mapping[str, Sequence[str]] | None = None) -> dict[str, Any]:
    issues: list[str] = []
    vals = dict(values_by_tab or {})
    hdrs = dict(headers or load_support_headers())
    if not hdrs:
        return {"ok": False, "issues": ["support_contract_headers_missing"]}
    if set(vals.keys()) != set(hdrs.keys()):
        issues.append(f"support_tabs_mismatch:extra={sorted(set(vals.keys()) - set(hdrs.keys()))},missing={sorted(set(hdrs.keys()) - set(vals.keys()))}")
    for tab, expected in hdrs.items():
        if tab not in vals:
            issues.append(f"support_tab_missing:{tab}")
            continue
        rows = [list(r) for r in (vals[tab] or [])]
        if not rows:
            issues.append(f"support_header_missing:{tab}")
            continue
        if [_norm(x) for x in rows[0][:len(expected)]] != [_norm(x) for x in expected]:
            issues.append(f"support_header_mismatch:{tab}")
        for ri, row in enumerate(rows[1:], start=2):
            if any(str(c or "").strip() for c in row):
                issues.append(f"support_residue:{tab}:row{ri}")
                break
    return {"ok": not issues, "issues": issues}


__all__ = [
    "HEADINGS", "TABLE_HEADERS", "SCENE_META", "load_support_headers",
    "audit_blank_document", "audit_stage1_document", "audit_blank_scene",
    "audit_scene_matrix", "audit_blank_support",
]
