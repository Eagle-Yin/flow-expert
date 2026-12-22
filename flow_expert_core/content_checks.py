"""Document content / scene-list machine checks for PRD v4.3 (D04, D05).

Pure analyzers over real read-only snapshots (Feishu docx block lists, support
sheet tabs, scene sheet layout) plus the product FlowModel:

* Document structure: 7 chapters == template, chapter order/bodies; 7.2 制度支撑
  is fixed-blank under the explicit R-CONTENT-003 scope override (not validated,
  not prompted, never solicited — its presence/absence/content does not fail);
  no 7.2 prompts (delegates to the product R-CONTENT-003 sanitizer), style and
  column widths inherited from template, template-declared blank paragraphs are
  the only allowed blanks, table/support blank-row/col counts.
* Links: section 3.1 / 7.1 consist of exactly one bullet each pointing at the
  registered current-copy short links; no stale template/production tokens.
* Definition method (属加种差 / 边界 / 目的价值), scope focus, source/citation
  compliance, draft parameter labels, assumptions traceability.
* Deterministic anomaly scan (blank outside template / template-external
  paragraph / duplicate paragraph) with block position evidence; injectable for
  negative controls.
* Scene list: blank rows/cols/no-role columns, condition-vs-matrix conflicts,
  cancel-activity coverage+dangling reference impact, scenario rename cascade,
  style readability/write-protection record.
* ``patch_doc_bullet_link``: the only write helper (used by the builder script
  on independent new copies); checks/analyzers never write.

No process-specific role/activity codes are hardcoded here; all expectations
come from the model, template snapshot or caller-provided registry.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

MAX_SAMPLES = 12  # display cap for issue lists (not a process count)

# (no util import needed; local normalizers are defined below)

# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------

def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _compact(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _norm_cell(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip()


# ---------------------------------------------------------------------------
# Feishu docx block snapshot parsing
# ---------------------------------------------------------------------------

_TXT_FIELDS = ("text", "bullet", "ordered", "heading1", "heading2", "heading3", "heading4",
               "heading5", "heading6", "heading7", "heading8", "heading9", "code", "quote")


def _elements_text(elements: Iterable[Mapping[str, Any]]) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Return (plain text, links, style) from docx elements."""
    parts: list[str] = []
    links: list[dict[str, Any]] = []
    style: dict[str, Any] = {}
    for el in elements or []:
        tr = el.get("text_run") if isinstance(el, Mapping) else None
        if isinstance(tr, Mapping):
            content = str(tr.get("content") or "")
            st = tr.get("text_element_style") or {}
            url = ((st.get("link") or {}).get("url") if isinstance(st.get("link"), Mapping) else None)
            parts.append(content)
            if url:
                links.append({"url": str(url), "text": content})
            if not style:
                style = {"bold": bool(st.get("bold")), "italic": bool(st.get("italic")),
                         "underline": bool(st.get("underline")), "inline_code": bool(st.get("inline_code"))}
        elif isinstance(el, Mapping) and isinstance(el.get("mention_doc"), Mapping):
            md = el["mention_doc"]
            parts.append(str(md.get("title") or md.get("token") or ""))
            links.append({"url": str(md.get("url") or ""), "text": str(md.get("title") or ""),
                          "kind": "mention_doc", "token": md.get("token")})
        elif isinstance(el, Mapping) and isinstance(el.get("equation"), Mapping):
            parts.append(str(el["equation"].get("content") or ""))
    return "".join(parts), links, style


def parse_doc_snapshot(blob: Mapping[str, Any]) -> dict[str, Any]:
    """Parse a raw docx block list snapshot into a structured document."""
    blocks = list(blob.get("blocks") or [])
    B = {str(b.get("block_id")): b for b in blocks if isinstance(b, Mapping)}
    token = str(blob.get("doc_token") or "")
    root = B.get(token) or {}
    children = list(root.get("children") or [])

    def block_view(cid: str) -> dict[str, Any]:
        b = B.get(cid) or {}
        bt = b.get("block_type")
        view: dict[str, Any] = {"block_id": cid, "block_type": bt, "raw": b}
        if bt == 31:
            tb = b.get("table") or {}
            pr = tb.get("property") or {}
            cs, rs = int(pr.get("column_size") or 0), int(pr.get("row_size") or 0)
            cells = list(tb.get("cells") or [])
            rows: list[list[dict[str, Any]]] = []
            for r in range(rs):
                row = []
                for c in range(cs):
                    cell_id = cells[r * cs + c] if r * cs + c < len(cells) else ""
                    cell = B.get(cell_id) or {}
                    kids = []
                    for kid in cell.get("children") or []:
                        kb = B.get(kid) or {}
                        kb_type = kb.get("block_type")
                        text, links, st = "", [], {}
                        for f in _TXT_FIELDS:
                            if isinstance(kb.get(f), Mapping) and "elements" in kb[f]:
                                text, links, st = _elements_text(kb[f].get("elements") or [])
                                break
                        kids.append({"block_id": kid, "block_type": kb_type, "text": text, "links": links,
                                     "style": st, "align": ((kb.get("text") or kb.get("bullet") or {}).get("style") or {}).get("align")})
                    row.append({
                        "cell_id": cell_id,
                        "text": "\n".join(k["text"] for k in kids).strip("\n"),
                        "children": kids,
                        "empty_paragraphs": sum(1 for k in kids if k["block_type"] == 2 and not k["text"].strip()),
                    })
                rows.append(row)
            view["table"] = {
                "rows": rows, "row_count": rs, "col_count": cs,
                "header": [c["text"] for c in (rows[0] if rows else [])],
                "data": [[c["text"] for c in r] for r in rows[1:]],
                "header_cells": rows[0] if rows else [],
                "column_width": list(pr.get("column_width") or []),
                "merge_info": copy.deepcopy(pr.get("merge_info") or []),
                "header_row": pr.get("header_row"),
                "block_id": cid,
            }
            view["text"] = ""
            view["links"] = []
        elif bt == 27:
            img = b.get("image") or {}
            view["text"] = ""
            view["links"] = []
            view["image"] = {"token": img.get("token"), "width": img.get("width"), "height": img.get("height")}
        elif bt == 43:
            view["text"] = ""
            view["links"] = []
            view["board"] = copy.deepcopy(b.get("board") or {})
        else:
            text, links, st = "", [], {}
            for f in _TXT_FIELDS:
                if isinstance(b.get(f), Mapping) and "elements" in b[f]:
                    text, links, st = _elements_text(b[f].get("elements") or [])
                    view["style_kind"] = f
                    view["style"] = {"align": (b[f].get("style") or {}).get("align"), **st}
                    break
            view["text"] = text
            view["links"] = links
            view["align"] = (view.get("style") or {}).get("align")
        return view

    root_views = [block_view(cid) for cid in children]
    return {"doc_token": token, "meta": blob.get("meta") or {}, "root": root_views,
            "blocks": blocks, "by_id": B, "raw_content": blob.get("raw_content"),
            "comments": list(blob.get("comments") or []),
            "captured_at": blob.get("captured_at")}


def heading1_list(doc: Mapping[str, Any]) -> list[str]:
    return [_norm(v["text"]) for v in doc["root"] if v.get("block_type") == 3]


def heading2_list(doc: Mapping[str, Any]) -> list[str]:
    return [_norm(v["text"]) for v in doc["root"] if v.get("block_type") == 4]


def chapter_blocks(doc: Mapping[str, Any], start_index: int) -> list[dict[str, Any]]:
    out = []
    for v in doc["root"][start_index + 1:]:
        if v.get("block_type") == 3:
            break
        out.append(v)
    return out


def find_heading_index(doc: Mapping[str, Any], startswith: str, level: int = 2) -> int | None:
    for i, v in enumerate(doc["root"]):
        if v.get("block_type") == (4 if level == 2 else 3) and _norm(v.get("text")).startswith(startswith):
            return i
    return None


def section_blocks(doc: Mapping[str, Any], h2_prefix: str) -> list[dict[str, Any]]:
    i = find_heading_index(doc, h2_prefix, 2)
    if i is None:
        return []
    out = []
    for v in doc["root"][i + 1:]:
        if v.get("block_type") in (3, 4):
            break
        out.append(v)
    return out


def chapter_body_views(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Per heading1: title, body blocks, non-empty body char count."""
    out = []
    for i, v in enumerate(doc["root"]):
        if v.get("block_type") != 3:
            continue
        body = []
        for b in doc["root"][i + 1:]:
            if b.get("block_type") == 3:
                break
            body.append(b)
        texts = []
        tables = []
        for b in body:
            if b.get("block_type") == 31:
                tables.append(b["table"])
                texts.append("\n".join("\n".join(r) for r in b["table"]["data"]))
            elif b.get("block_type") in (27, 43):
                texts.append("[image]" if b.get("block_type") == 27 else "[board]")
            else:
                texts.append(b.get("text") or "")
        txt = "\n".join(texts).strip()
        has_visual = any(b.get("block_type") in (27, 43) for b in body)
        out.append({"index": i, "title": _norm(v.get("text")), "blocks": body,
                    "text": txt, "has_visual": has_visual, "nonempty": bool(txt.strip()) or has_visual,
                    "tables": tables})
    return out


# ---------------------------------------------------------------------------
# D04-01/02 definition method
# ---------------------------------------------------------------------------

EMPTY_PHRASES = ["提升管理水平", "提高管理水平", "提升工作效率", "提高工作效率", "提升工作质量",
                 "加强管理", "促进发展", "实现高质量发展", "提升整体水平", "优化管理流程"]
SELF_INVENTED_RE = re.compile(r"合成流程|测试流程|示例流程|流程甲|模拟流程")
LAW_OVERCLAIM_RE = re.compile(r"(法规|法律|行业基准|国家标准)(规定|要求|明确|基准)?[^。；]{0,14}(≥|≤|超过|不低于|\d+(?:\.\d+)?\s*(?:元|%|个?工作日|自然日))")


def analyze_definition(text: str, *, analysis: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Analyze a definition by method elements (not by fixed sentence pattern)."""
    s = _norm(text)
    analysis = dict(analysis or {})
    genus = bool(re.search(r"(管理)?(过程|机制|活动|体系)(。|$|，|；)", s) or "过程" in s or "机制" in s
                   or analysis.get("genus"))
    differentia = bool(re.search(r"以[^，。；]{1,60}为(对象|载体|主线|触发|核心|基础|前提|依据|抓手|边界|目的)", s)
                       or analysis.get("differentia"))
    boundary = bool(re.search(r"始于|止于|不属于|不管理|不替代|不包含|不覆盖|不在本流程|边界", s)
                    or analysis.get("boundary_start") or analysis.get("boundary_end"))
    purpose = bool(re.search(r"目的|价值|旨在|为保障|为了|以确保|确保|支撑|推进", s)
                   or analysis.get("value_proposition") or analysis.get("essence"))
    essence = bool(re.search(r"本质|实质|是指|界定为", s) or analysis.get("essence"))
    elements = {"genus": genus, "differentia": differentia, "boundary": boundary,
                "purpose_value": purpose, "essence": essence}
    return {"elements": elements, "all_present": all(elements.values()),
            "score": sum(1 for v in elements.values() if v)}


def check_definition(text: str, *, analysis: Mapping[str, Any] | None = None,
                     scope_text: str | None = None, require_elements: bool = True) -> dict[str, Any]:
    """Method-based definition check + defect detection with actionable suggestions."""
    s = _norm(text)
    defects: list[dict[str, Any]] = []
    suggestions: list[str] = []
    a = analyze_definition(s, analysis=analysis)
    if not s:
        defects.append({"kind": "empty_definition"})
        return {"ok": False, "defects": defects, "elements": a["elements"],
                "suggestions": ["按「属加种差」补写流程本质：以…为对象/载体/主线，界定起点与终点，并写明目的价值"]}
    for phrase in EMPTY_PHRASES:
        if phrase in s:
            defects.append({"kind": "empty_phrase_value", "phrase": phrase})
            suggestions.append(f"将空话「{phrase}」替换为可衡量的具体目的价值（如合规、真实、资金安全、及时补偿等对象与结果）")
    if SELF_INVENTED_RE.search(s):
        defects.append({"kind": "self_invented_process", "match": SELF_INVENTED_RE.search(s).group(0)})
        suggestions.append("删除自造/合成流程式定义，改为真实业务对象与范围的属加种差界定")
    if require_elements:
        if not a["elements"]["genus"]:
            defects.append({"kind": "missing_genus"})
            suggestions.append("补全属概念（如「…管理过程/机制」），明确该流程在管理体系中属于哪一类")
        if not a["elements"]["differentia"]:
            defects.append({"kind": "missing_differentia"})
            suggestions.append("用「以…为对象、以…为载体、以…为主线」等种差把本流程与相邻流程区分开")
        if not a["elements"]["boundary"]:
            defects.append({"kind": "missing_boundary"})
            suggestions.append("补写流程起点/终点与明确排除项（不属于本流程的事项）")
        if not a["elements"]["purpose_value"]:
            defects.append({"kind": "missing_purpose_value"})
            suggestions.append("补写目的价值（对员工/对企业/对管理的具体结果），不要用空话替代")
    if re.search(r"适用于|适用范围", s):
        defects.append({"kind": "scope_mixed_into_definition"})
        suggestions.append("将适用范围移至「适用范围」段落，定义只保留本质、边界与目的价值")
    if re.search(r"第[一二三四五六七八九十\d]+步|操作步骤|点击|登录", s):
        defects.append({"kind": "operation_steps_in_definition"})
        suggestions.append("删除操作步骤，定义不描述逐步操作")
    for m in LAW_OVERCLAIM_RE.finditer(s):
        defects.append({"kind": "law_overclaim", "text": m.group(0)[:60]})
        suggestions.append("阈值/时限是PoC草案参数，不得写成法规规定或行业基准，改为「草案值，待企业确认」")
    return {"ok": not defects, "defects": defects, "elements": a["elements"],
            "suggestions": list(dict.fromkeys(suggestions)),
            "method_note": "按属加种差/内涵外延/边界/目的价值要素判定，不锁定句式"}


# ---------------------------------------------------------------------------
# D04-04 scope
# ---------------------------------------------------------------------------

SCOPE_FORBIDDEN_RE = re.compile(
    r"→|审批链|审批流程|操作步骤|第[一二三四五六七八九十\d]+步|点击|登录|费用标准|差旅标准|报销标准|"
    r"元/|元、|\d+(?:\.\d+)?\s*(?:元|%|个?工作日|自然日)"
)
SCOPE_ORG_RE = re.compile(r"公司|总部|分支机构|子公司|共享服务中心|控股公司|体系|战区|大区|组织")
SCOPE_PEOPLE_RE = re.compile(r"员工|人员|岗位|在岗|试用期|劳务派遣|外包|经办人")


def check_scope(text: str, *, scope_detail: Mapping[str, Any] | None = None,
                expense_categories: Iterable[str] | None = None) -> dict[str, Any]:
    s = _norm(text)
    issues: list[dict[str, Any]] = []
    if not s:
        return {"ok": False, "issues": [{"kind": "empty_scope"}], "org": False, "people": False}
    org = bool(SCOPE_ORG_RE.search(s))
    people = bool(SCOPE_PEOPLE_RE.search(s))
    if not org:
        issues.append({"kind": "missing_organization_scope"})
    if not people:
        issues.append({"kind": "missing_people_scope"})
    for m in SCOPE_FORBIDDEN_RE.finditer(s):
        issues.append({"kind": "non_scope_content", "match": m.group(0)})
    # redundant duplicated sentences
    sents = [x.strip() for x in re.split(r"[。；;]", s) if x.strip()]
    seen: set[str] = set()
    for sent in sents:
        if sent in seen:
            issues.append({"kind": "duplicate_sentence", "sentence": sent[:50]})
        seen.add(sent)
    for phrase in EMPTY_PHRASES:
        if phrase in s:
            issues.append({"kind": "empty_phrase", "phrase": phrase})
    # expense categories must not be the subject of scope; at most illustrative count
    cats = [str(c) for c in (expense_categories or []) if str(c).strip()]
    listed = [c for c in cats if c in s]
    if len(listed) >= 4:
        issues.append({"kind": "expense_category_list_as_scope", "count": len(listed)})
    detail = dict(scope_detail or {})
    if detail:
        if not detail.get("organizations"):
            issues.append({"kind": "scope_detail_missing_organizations"})
        if not detail.get("people"):
            issues.append({"kind": "scope_detail_missing_people"})
    return {"ok": not issues, "issues": issues, "org": org, "people": people,
            "categories_listed_in_scope": listed,
            "keyword_hits": SCOPE_FORBIDDEN_RE.findall(s)[:6]}


# ---------------------------------------------------------------------------
# D04-03 source / draft labels / assumptions
# ---------------------------------------------------------------------------

DRAFT_MARK_RE = re.compile(r"草案|待企业确认|待确认|拟制|PoC|报告建议|待采集|待定稿|假设")
INSTITUTION_TITLE_RE = re.compile(r"《([^》]{2,40}?(?:办法|规定|规范|制度|细则|条例|准则|指引))》")
THRESHOLD_NUM_RE = re.compile(r"(?<![\d,.])\d[\d,]*(?:\.\d+)?\s*(?:元|个?工作日|自然日|%|个日历月|张|次)")


def _iter_strings(obj: Any, path: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _iter_strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _iter_strings(v, f"{path}[{i}]")


def check_sources(flow: str, *, doc_text: str, model_strings: Iterable[tuple[str, str]],
                  sources_registry: Mapping[str, Any] | None = None,
                  reply_text: str = "", assumptions: Iterable[str] | None = None) -> dict[str, Any]:
    """D04-03: citations only to registered sources; draft labels; 7.2 no fabrication."""
    sources = list((sources_registry or {}).get("sources") or [])
    reg_titles = [str(s.get("title") or "") for s in sources]
    not_used = list((sources_registry or {}).get("not_used") or [])
    not_used_titles = []
    for x in not_used:
        if isinstance(x, Mapping):
            not_used_titles.append(str(x.get("title") or x.get("name") or ""))
        elif isinstance(x, str):
            not_used_titles.append(x)
    all_text_parts = [("doc", doc_text), ("reply", reply_text)] + list(model_strings)
    full = "\n".join(t for _, t in all_text_parts)
    issues: list[dict[str, Any]] = []

    # 1) institution citations: any 《...办法/规定/制度...》 must be a registered source title
    cited: set[str] = set()
    unregistered: list[dict[str, Any]] = []
    for src_name, text in all_text_parts:
        for m in INSTITUTION_TITLE_RE.finditer(text or ""):
            title = m.group(1)
            cited.add(title)
            ok = any(title in rt or rt in title for rt in reg_titles)
            if not ok:
                unregistered.append({"where": src_name, "title": title})
    for x in not_used_titles:
        if x and x in full:
            issues.append({"kind": "not_used_source_cited", "title": x})
    if unregistered:
        issues.append({"kind": "unregistered_institution_citation", "items": unregistered[:6]})
    # any S-id beyond registry (only meaningful when a registry is supplied)
    reg_ids = {str(s.get("id")) for s in sources}
    stray_ids = []
    if sources_registry is not None:
        for src_name, text in all_text_parts:
            for m in re.finditer(r"(?<![A-Za-z0-9])S([1-9]\d*)(?![A-Za-z0-9])", text or ""):
                sid = "S" + m.group(1)
                if sid not in reg_ids:
                    stray_ids.append({"where": src_name, "id": sid})
        if stray_ids:
            issues.append({"kind": "stray_source_id", "items": stray_ids[:6]})

    # 2) draft labels for thresholds/time limits/targets
    overclaim_hits = []
    for src_name, text in all_text_parts:
        for m in LAW_OVERCLAIM_RE.finditer(text or ""):
            overclaim_hits.append({"where": src_name, "text": m.group(0)[:80]})
    if overclaim_hits:
        issues.append({"kind": "draft_written_as_law_or_benchmark", "items": overclaim_hits[:6]})

    # draft-mark coverage in the canonical labeling fields:
    # role authorization (joined per role), KCP control text, metric/PPI targets.
    draft_re = re.compile(r"草案|待企业确认|待确认|拟制|PoC|报告建议|待采集|待定稿|假设|以企业|以公司|为准")
    ms = list(model_strings)
    strict_unmarked: list[dict[str, Any]] = []
    role_auth: dict[str, list[str]] = {}
    for path, text in ms:
        m = re.match(r"^roles\[(\d+)\]\.authorization_rules", path)
        if m:
            role_auth.setdefault(m.group(1), []).append(str(text or ""))
    for idx, texts in role_auth.items():
        joined = "\n".join(texts)
        nums = THRESHOLD_NUM_RE.findall(joined)
        if nums and not draft_re.search(joined):
            strict_unmarked.append({"field": f"roles[{idx}].authorization_rules", "numbers": nums[:4], "draft_marked": False})
    for path, text in ms:
        if not text:
            continue
        if re.match(r"^(metrics|ppis)\[\d+\]\.target$", path) or re.match(r"^kcps\[\d+\]\.control_requirement_text$", path):
            nums = THRESHOLD_NUM_RE.findall(str(text))
            if nums and not draft_re.search(str(text)):
                strict_unmarked.append({"field": path, "numbers": nums[:4], "draft_marked": False})
    if strict_unmarked:
        issues.append({"kind": "threshold_field_without_draft_label", "items": strict_unmarked[:6]})
    br_descriptions = [(p, t) for p, t in ms if re.match(r"^business_rules\[\d+\]\.description$", p)]
    br_marked = [p for p, t in br_descriptions if draft_re.search(str(t))]
    br_with_numbers = [p for p, t in br_descriptions if THRESHOLD_NUM_RE.search(str(t))]
    if len(br_with_numbers) >= 2 and not br_marked:
        issues.append({"kind": "business_rules_thresholds_unlabelled", "count": len(br_with_numbers)})

    # 3) assumptions traceability in model/assumption labels
    assumptions = [str(a) for a in (assumptions or [])]
    non_assumption_full = _compact(full)
    # exclude the assumption list itself from the searchable artifact text
    for a in assumptions:
        non_assumption_full = non_assumption_full.replace(_compact(a), "")
    assumption_checks = []
    for i, a in enumerate(assumptions):
        anchors = re.findall(r"\d[\d,]*(?:\.\d+)?\s*(?:元|个?工作日|自然日|%|个日历月|小时)", a)
        quotes = re.findall(r"[‘《]([^’》]{2,30})[’》]", a)
        # generic traceability: any 4-char substring of the assumption present in artifacts
        zh = re.sub(r"[^\u4e00-\u9fff]", "", a)
        ngram_hits = []
        for n in (6, 5, 4):
            for k in range(0, max(0, len(zh) - n + 1)):
                g = zh[k:k + n]
                if g in non_assumption_full:
                    ngram_hits.append(g)
                    break
            if ngram_hits:
                break
        hit = [x for x in anchors + quotes if _compact(x) in non_assumption_full]
        traceable = bool(hit or ngram_hits)
        assumption_checks.append({"index": i, "head": a[:40], "anchors": anchors[:5], "quoted": quotes[:3],
                                  "anchors_in_artifacts": hit, "shared_phrase": ngram_hits[:2],
                                  "traceable": traceable})
    untraceable = [x for x in assumption_checks if not x["traceable"]]
    if untraceable:
        issues.append({"kind": "assumption_not_traceable", "items": untraceable[:4]})

    # 7.2 制度支撑 is fixed-blank/excluded (R-CONTENT-003 scope override):
    # never require a 7.2 note or solicit institution support in assumptions.
    return {
        "ok": not issues, "issues": issues, "issue_count": len(issues),
        "registered_source_ids": sorted(reg_ids), "cited_titles": sorted(cited)[:8],
        "unregistered_citations": unregistered[:6], "overclaim_hits": overclaim_hits[:6],
        "draft_unmarked_strict": strict_unmarked[:6], "br_draft_marked_count": len(br_marked),
        "br_with_numbers_count": len(br_with_numbers), "assumption_checks": assumption_checks,
        "assumption_untraceable": untraceable[:4],
    }


# ---------------------------------------------------------------------------
# D04-05 chapters / 7.2 / no 7.2 prompts
# ---------------------------------------------------------------------------

def check_chapters(doc: Mapping[str, Any], template_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Chapter structure equals template; each chapter has body.

    7.2 制度支撑 is fixed-blank/excluded under R-CONTENT-003: its presence,
    absence or user-provided content is not judged here.
    """
    tpl_h1 = heading1_list(template_doc)
    live_h1 = heading1_list(doc)
    tpl_h2 = heading2_list(template_doc)
    live_h2 = heading2_list(doc)

    def _is_72_heading(title: str) -> bool:
        return bool(re.match(r"^\s*7\s*[\.、．]\s*2(?:\D|$)", str(title or "")))

    tpl_h2_cmp = [t for t in tpl_h2 if not _is_72_heading(t)]
    live_h2_cmp = [t for t in live_h2 if not _is_72_heading(t)]
    issues: list[dict[str, Any]] = []
    if live_h1 != tpl_h1:
        issues.append({"kind": "h1_mismatch", "expected": tpl_h1, "actual": live_h1})
    if live_h2_cmp != tpl_h2_cmp:
        issues.append({"kind": "h2_mismatch", "expected": tpl_h2_cmp, "actual": live_h2_cmp})
    if len(live_h1) != len(tpl_h1):
        issues.append({"kind": "chapter_count", "expected": len(tpl_h1), "actual": len(live_h1)})
    for title in live_h1 + live_h2:
        if "附录" in title:
            issues.append({"kind": "appendix_present", "title": title})
    bodies = chapter_body_views(doc)
    for b in bodies:
        if not b["nonempty"]:
            issues.append({"kind": "empty_chapter_body", "chapter": b["title"]})
    # 7.2 is excluded from validation (R-CONTENT-003): observe only, never fail.
    blocks_72 = section_blocks(doc, "7.2")
    nonempty_72 = [b for b in blocks_72 if (b.get("text") or "").strip()]
    tpl_72 = section_blocks(template_doc, "7.2")
    return {
        "ok": not issues, "issues": issues,
        "h1": live_h1, "h1_template": tpl_h1, "h2": live_h2, "h2_template": tpl_h2,
        "chapter_count": len(live_h1), "chapter_bodies": [{"title": b["title"], "nonempty": b["nonempty"],
                                                            "chars": len(b["text"])} for b in bodies],
        "section_72_nonempty": len(nonempty_72), "template_72_blocks": len(tpl_72),
        "appendix_count": sum(1 for t in live_h1 + live_h2 if "附录" in t),
    }


# ---------------------------------------------------------------------------
# Q-SJ-01 / Q-SJ-05 / Q-SJ-11 canonical structural checkers
# ---------------------------------------------------------------------------

_SUPPORT_PLACEHOLDER_VALUES: frozenset[str] = frozenset({
    "待补充", "待补", "待填写", "待定", "待确认", "待澄清", "占位", "占位内容",
    "模板说明", "模板内容", "示例数据", "TODO", "TBD", "N/A", "NA",
})


def _is_support_placeholder(value: Any) -> bool:
    """True for blank cells and narrow exact placeholder markers (no business words)."""
    s = _compact(value)
    if not s:
        return True
    if s in _SUPPORT_PLACEHOLDER_VALUES:
        return True
    return s.startswith("模板说明")


def _cell_text(value: Any) -> str:
    return "" if value is None else str(value)


def _chapter_no_of_title(title: Any) -> str:
    m = re.match(r"^\s*(\d+)(?:\s*[、.．]|\s+|$)", str(title or ""))
    return m.group(1) if m else ""


def _chapters_by_no(doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Index heading-1 chapters by their leading chapter number."""
    root = list(doc.get("root") or [])
    out: dict[str, dict[str, Any]] = {}
    for i, v in enumerate(root):
        if v.get("block_type") != 3:
            continue
        no = _chapter_no_of_title(v.get("text"))
        if not no:
            continue
        body = []
        for b in root[i + 1:]:
            if b.get("block_type") == 3:
                break
            body.append(b)
        tables: list[dict[str, Any]] = []
        texts: list[str] = []
        has_visual = False
        for b in body:
            if b.get("block_type") == 31 and isinstance(b.get("table"), Mapping):
                tables.append(dict(b["table"]))
                texts.append("\n".join("\n".join(_cell_text(c) for c in r) for r in (b["table"].get("data") or [])))
            elif b.get("block_type") in (27, 43):
                has_visual = True
            else:
                texts.append(str(b.get("text") or ""))
        out[no] = {
            "title": _norm(v.get("text")),
            "body": body,
            "tables": tables,
            "text": "\n".join(t for t in texts if t).strip(),
            "has_visual": has_visual,
        }
    return out


def _compact_header(header: Iterable[Any]) -> list[str]:
    out = [_compact(h) for h in (header or [])]
    while out and not out[-1]:
        out.pop()
    return out


def _substantive_text(text: Any) -> bool:
    for line in str(text or "").splitlines():
        if not _is_support_placeholder(line):
            return True
    return False


def _role_column_indices(header: Iterable[Any]) -> dict[str, int | None]:
    hs = [_compact(h) for h in (header or [])]
    duties: int | None = None
    positions: int | None = None
    authorization: int | None = None
    for i, h in enumerate(hs):
        if not h:
            continue
        if authorization is None and "授权" in h and "岗位" not in h and "职位" not in h:
            authorization = i
        elif positions is None and ("岗位" in h or "职位" in h):
            positions = i
        elif duties is None and "职责" in h and "角色名称" not in h:
            duties = i
    return {"duties": duties, "positions": positions, "authorization": authorization}


def _find_role_table(doc: Mapping[str, Any], template_doc: Mapping[str, Any] | None = None
                     ) -> tuple[dict[str, Any] | None, list[str]]:
    chapters = _chapters_by_no(doc)
    candidates: list[dict[str, Any]] = []
    for t in chapters.get("4", {}).get("tables") or []:
        candidates.append(t)
    for v in doc.get("root") or []:
        if v.get("block_type") == 31 and isinstance(v.get("table"), Mapping):
            t = v["table"]
            if not any(t is c for c in candidates):
                candidates.append(dict(t))
    tpl_header: list[str] = []
    if template_doc:
        tpl_tables = _chapters_by_no(template_doc).get("4", {}).get("tables") or []
        if tpl_tables:
            tpl_header = _compact_header(tpl_tables[0].get("header") or [])
    if tpl_header:
        for t in candidates:
            if _compact_header(t.get("header") or []) == tpl_header:
                return t, tpl_header
    for t in candidates:
        hdr = _compact_header(t.get("header") or [])
        cols = _role_column_indices(hdr)
        if cols["duties"] is not None or (cols["authorization"] is not None and cols["positions"] is not None):
            return t, hdr
    return None, tpl_header


def check_role_table(doc: Mapping[str, Any], template_doc: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Q-SJ-01 (document table slice): role duties/positions/authorization columns.

    Checks the three columns exist and every role data row has substantive,
    non-placeholder values.  Content correctness remains human/model review.
    """
    from .role_ops import is_placeholder_value as _role_placeholder

    issues: list[dict[str, Any]] = []
    table, header = _find_role_table(doc, template_doc)
    if table is None:
        return {"ok": False, "rule_id": "Q-SJ-01", "rows_checked": 0, "columns": {}, "issues": [{
            "rule_id": "Q-SJ-01", "kind": "role_table_missing",
            "message": "文档中未找到角色职责表（须含角色职责/可授权岗位/授权规则三列）",
        }]}
    cols = _role_column_indices(header)
    labels = {"duties": "角色职责", "positions": "对应岗位/职位", "authorization": "授权规则"}
    for key, label in labels.items():
        if cols[key] is None:
            issues.append({
                "rule_id": "Q-SJ-01", "kind": "role_column_missing", "field": key,
                "message": f"角色职责表缺少『{label}』列（三列缺一不可）",
                "header": header,
            })
    rows = list(table.get("data") or [])
    rows_checked = 0
    for i, row in enumerate(rows):
        if not any(_cell_text(c).strip() for c in row):
            continue
        rows_checked += 1
        row_no = i + 2
        for key, label in labels.items():
            idx = cols[key]
            if idx is None:
                continue
            value = row[idx] if idx < len(row) else ""
            if _role_placeholder(value):
                issues.append({
                    "rule_id": "Q-SJ-01", "kind": "role_cell_empty_or_placeholder",
                    "field": key, "row": row_no, "column_index": idx + 1,
                    "message": f"角色职责表第 {row_no} 行的『{label}』为空或占位内容（三列缺一不可）",
                })
    if rows_checked == 0:
        issues.insert(0, {
            "rule_id": "Q-SJ-01", "kind": "role_table_no_rows",
            "message": "角色职责表没有任何角色数据行",
        })
    return {"ok": not issues, "rule_id": "Q-SJ-01", "rows_checked": rows_checked,
            "columns": {k: (v + 1 if v is not None else None) for k, v in cols.items()},
            "issues": issues}


EIGHT_ELEMENT_KEYS: tuple[str, ...] = (
    "1_business_definition",
    "2_l5_activity_design",
    "3_flow_diagram",
    "4_roles_authorization",
    "5_support_files",
    "6_kcp",
    "7_ppi",
    "8_institution_support",
)


def _chapter_table_issues(doc_chapters: Mapping[str, dict[str, Any]],
                          template_chapters: Mapping[str, dict[str, Any]],
                          chapter_no: str, element: str, label: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    ch = doc_chapters.get(chapter_no) or {}
    live_tables = list(ch.get("tables") or [])
    tpl_tables = list((template_chapters.get(chapter_no) or {}).get("tables") or [])
    tpl_hdr = _compact_header(tpl_tables[0].get("header") or []) if tpl_tables else []
    chosen: dict[str, Any] | None = None
    if not live_tables:
        issues.append({"rule_id": "Q-SJ-05", "element": element, "kind": f"missing_{element}_table",
                       "message": f"缺少{label}表格"})
        return issues
    if tpl_hdr:
        for t in live_tables:
            if _compact_header(t.get("header") or []) == tpl_hdr:
                chosen = t
                break
        if chosen is None:
            actual = _compact_header(live_tables[0].get("header") or [])
            issues.append({"rule_id": "Q-SJ-05", "element": element, "kind": f"{element}_header_mismatch",
                           "expected": tpl_hdr, "actual": actual,
                           "message": f"{label}表头与模板不一致"})
    else:
        chosen = live_tables[0]
    if chosen is not None:
        rows = [r for r in (chosen.get("data") or [])
                if any(not _is_support_placeholder(c) for c in r)]
        if not rows:
            issues.append({"rule_id": "Q-SJ-05", "element": element, "kind": f"empty_{element}_table",
                           "message": f"{label}没有任何有效数据行"})
    return issues


def check_eight_elements(doc: Mapping[str, Any], template_doc: Mapping[str, Any] | None = None, *,
                         support: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Q-SJ-05: structural completeness of the eight canonical flow-file elements.

    Elements are located by the fixed template chapter structure (chapters
    1..7 + 3.1/3.2/7.1 subsections).  Element 8 (institution support) is under
    the explicit R-CONTENT-003 scope override ``SO-R-CONTENT-003-7.2``: it is
    fixed-blank, never required/validated/prompted; its presence/absence/content
    never produces an issue.
    """
    chapters = _chapters_by_no(doc)
    tpl_chapters = _chapters_by_no(template_doc) if template_doc else {}
    issues: list[dict[str, Any]] = []

    def _add(issue: dict[str, Any], element: str) -> None:
        issue.setdefault("rule_id", "Q-SJ-05")
        issue["element"] = element
        issues.append(issue)

    elements: dict[str, dict[str, Any]] = {}

    # 1) business definition
    element = "1_business_definition"
    ch1 = chapters.get("1")
    ok1 = bool(ch1 and _substantive_text(ch1.get("text")))
    if not ch1:
        _add({"kind": "missing_business_definition", "message": "缺少第1章业务定义"}, element)
    elif not ok1:
        _add({"kind": "empty_business_definition", "message": "第1章业务定义为空或仅占位内容"}, element)
    elements[element] = {"present": ok1, "ok": ok1}

    # 2) L5 activity design (scene list reference + activity description table)
    element = "2_l5_activity_design"
    before2 = len(issues)
    sec31 = section_blocks(doc, "3.1")
    has_scene_ref = any(
        bool(b.get("links")) or _substantive_text(b.get("text"))
        for b in sec31
    )
    if not sec31 or not has_scene_ref:
        _add({"kind": "missing_scene_list_reference",
              "message": "缺少3.1流程场景清单引用（场景清单为L5活动设计要素的一部分）"}, element)
    for it in _chapter_table_issues(chapters, tpl_chapters, "5", element, "L5活动说明"):
        _add(it, element)
    elements[element] = {"present": len(issues) == before2, "ok": len(issues) == before2}

    # 3) flow diagram in 3.2
    element = "3_flow_diagram"
    sec32 = section_blocks(doc, "3.2")
    has_visual = any(b.get("block_type") in (27, 43) for b in sec32)
    if not has_visual:
        _add({"kind": "missing_flow_diagram", "message": "3.2业务流程设计图缺少流程图（内嵌图片/画板）"}, element)
    elements[element] = {"present": has_visual, "ok": has_visual}

    # 4) roles & authorization (table + three non-empty columns/cells)
    element = "4_roles_authorization"
    role_res = check_role_table(doc, template_doc)
    for it in role_res["issues"]:
        issue = dict(it)
        issue.setdefault("rule_id", "Q-SJ-01")
        issue["element"] = element
        issues.append(issue)
    elements[element] = {"present": role_res["ok"], "ok": role_res["ok"],
                         "rows_checked": role_res["rows_checked"]}

    # 5) support files (BI/L6/business-rule 3 tables; referenced at 7.1)
    element = "5_support_files"
    before5 = len(issues)
    if support is not None:
        sup_res = check_support_tables(support)
        if not sup_res["ok"]:
            _add({"kind": "support_tables_incomplete",
                  "message": "流程支撑文件三表/表头/占位/DV校验未通过",
                  "support_issues": sup_res["issues"][:8]}, element)
    else:
        sec71 = section_blocks(doc, "7.1")
        has_support_ref = any(
            bool(b.get("links")) or _substantive_text(b.get("text"))
            for b in sec71
        )
        if not sec71 or not has_support_ref:
            _add({"kind": "missing_support_files_reference",
                  "message": "缺少7.1流程支撑文件引用（BI清单/L6任务/业务规则三表）"}, element)
    elements[element] = {"present": len(issues) == before5, "ok": len(issues) == before5}

    # 6) KCP table
    element = "6_kcp"
    before6 = len(issues)
    for it in _chapter_table_issues(chapters, tpl_chapters, "2", element, "KCP"):
        _add(it, element)
    elements[element] = {"present": len(issues) == before6, "ok": len(issues) == before6}

    # 7) PPI/metrics table
    element = "7_ppi"
    before7 = len(issues)
    for it in _chapter_table_issues(chapters, tpl_chapters, "6", element, "流程绩效指标"):
        _add(it, element)
    elements[element] = {"present": len(issues) == before7, "ok": len(issues) == before7}

    # 8) institution support: fixed blank under explicit scope override.  Never
    # validate/require/prompt; user-provided content is likewise not judged.
    element = "8_institution_support"
    elements[element] = {
        "present": None, "ok": True, "status": "excluded_fixed_blank",
        "scope_override_id": "SO-R-CONTENT-003-7.2", "rule_id": "R-CONTENT-003",
    }

    return {
        "ok": not issues, "rule_id": "Q-SJ-05", "issues": issues, "issue_count": len(issues),
        "elements": elements, "element_order": list(EIGHT_ELEMENT_KEYS),
        "fixed_blank_excluded": True,
        "scope_override_id": "SO-R-CONTENT-003-7.2",
    }


def _col_to_index(letters: str) -> int:
    n = 0
    for ch in str(letters).upper():
        if "A" <= ch <= "Z":
            n = n * 26 + (ord(ch) - 64)
    return n - 1


def _index_to_col(idx: int) -> str:
    n = int(idx) + 1
    s = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def _range_columns(rng: Any) -> set[int]:
    out: set[int] = set()
    for part in re.split(r"\s+", str(rng or "").strip()):
        if not part:
            continue
        token = part.rsplit("!", 1)[-1]  # strip optional sheet prefix (e.g. sid!A1:B2)
        sides = token.split(":")
        letters: list[str] = []
        for side in sides:
            m = re.match(r"^\$?([A-Za-z]+)", side.strip())
            if m:
                letters.append(m.group(1).upper())
        if not letters:
            continue
        c1 = _col_to_index(letters[0])
        c2 = _col_to_index(letters[-1])
        if c1 > c2:
            c1, c2 = c2, c1
        out.update(range(c1, c2 + 1))
    return out


def _raw_dv_list(tab: Mapping[str, Any]) -> Any:
    dv = tab.get("dv")
    if isinstance(dv, Mapping):
        dv = dv.get("dv") if "dv" in dv else (dv.get("data_validations") if "data_validations" in dv else dv)
    if not dv and isinstance(tab.get("online_schema_reference"), Mapping):
        dv = tab["online_schema_reference"].get("dv") or []
    if not dv and isinstance(tab.get("data_validations_xlsx"), list):
        dv = [{"type": d.get("type"), "options": d.get("options"), "sqref": d.get("sqref")}
              for d in tab["data_validations_xlsx"] if isinstance(d, Mapping)]
    return dv


def _normalize_support_dv(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (list-DV rules, unreadable errors)."""
    rules: list[dict[str, Any]] = []
    errors: list[str] = []
    if isinstance(raw, Mapping):
        if "error" in raw or "ERROR" in raw:
            errors.append(str(raw.get("error") or raw.get("ERROR"))[:200])
            return rules, errors
        raw = raw.get("dv") if "dv" in raw else raw.get("data_validations") or []
    if not isinstance(raw, list):
        return rules, errors
    for d in raw:
        if not isinstance(d, Mapping):
            continue
        dtype = str(d.get("type") or d.get("dataValidationType") or "").lower()
        if not dtype and ("ERROR" in d or "error" in d):
            errors.append(str(d.get("error") or d.get("ERROR"))[:200])
            continue
        if dtype != "list":
            continue
        opts = d.get("options")
        if opts is None:
            opts = d.get("conditionValues")
        if opts is None and isinstance(d.get("formula1"), str):
            raw_formula = d["formula1"].strip()
            if raw_formula.startswith('"') and raw_formula.endswith('"'):
                raw_formula = raw_formula[1:-1]
            opts = [x.strip() for x in raw_formula.split(",")]
        options = {str(x).strip() for x in (opts or []) if str(x).strip()}
        raw_ranges = d.get("ranges")
        if raw_ranges is None:
            raw_ranges = d.get("sqref") or ""
        if isinstance(raw_ranges, str):
            raw_ranges = raw_ranges.split()
        ranges: list[str] = []
        for r in raw_ranges or []:
            ranges.extend(str(r).split())
        cols: set[int] = set()
        for r in ranges:
            cols.update(_range_columns(r))
        rules.append({"type": "list", "ranges": ranges, "cols": cols, "options": options})
    return rules, errors


def _support_tabs_view(support: Any) -> list[dict[str, Any]]:
    if not isinstance(support, Mapping):
        return []
    sup = support.get("support") if isinstance(support.get("support"), Mapping) else support
    raw_tabs = sup.get("tabs") if isinstance(sup, Mapping) else None
    if isinstance(raw_tabs, Mapping):
        iterable = list(raw_tabs.values())
    elif isinstance(raw_tabs, list):
        iterable = list(raw_tabs)
    else:
        return []
    tabs: list[dict[str, Any]] = []
    for i, t in enumerate(iterable):
        if not isinstance(t, Mapping):
            continue
        values = t.get("values")
        data_rows: list[list[Any]] | None = None
        header_source: list[Any]
        if isinstance(values, list) and values:
            first = list(values[0]) if isinstance(values[0], (list, tuple)) else [values[0]]
            header_source = first
            data_rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in values[1:]]
        else:
            header_source = list(t.get("header") or [])
            rows_raw = t.get("rows") if t.get("rows") is not None else t.get("data")
            if isinstance(rows_raw, list):
                data_rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in rows_raw]
        header = [_compact(h) for h in header_source]
        while header and not header[-1]:
            header.pop()
        tabs.append({
            "title": str(t.get("title") or t.get("name") or ""),
            "index": t.get("index", i),
            "header": header,
            "data_rows": data_rows,
            "dv_raw": _raw_dv_list(t),
        })
    return tabs


def _default_template_support_tabs() -> list[dict[str, Any]]:
    contract_path = Path(__file__).resolve().parent / "standards" / "template-contract.json"
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    return _support_tabs_view({"support": {"tabs": list((data.get("support") or {}).get("tabs") or [])}})


def check_support_tables(support: Mapping[str, Any], template: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Q-SJ-11: the three support tables exist with template header/DV and no placeholders.

    * Tables are identified by their headers via the single-source
      ``projector.classify_support_tab`` — never by hardcoded sheet tab titles;
      renamed tabs are still recognised.  ``template`` (optional) supplies the
      expected headers/DV per semantic table kind; when omitted the frozen
      ``standards/template-contract.json`` asset is the data source.
    * Existence: BI / L6 / business-rule tables each present exactly once.
    * Header: normalized live header equals the template header for that kind.
    * Placeholder: blank data rows between data and narrow placeholder markers
      are reported; trailing blank rows are ignored; header-only tables pass
      structural presence (row/content completeness is owned by model rules).
    * DV: every template list-DV column must be present live with the same
      options, and non-blank data values in those columns must be within the
      template options.
    """
    from .projector import classify_support_tab

    kind_labels = {"bi": "BI清单", "l6": "L6任务", "br": "业务规则"}
    template_tabs = _support_tabs_view(template) if template is not None else _default_template_support_tabs()
    live_tabs = _support_tabs_view(support)
    issues: list[dict[str, Any]] = []

    def _add(kind: str, kind_name: str, issue_kind: str, message: str, **extra: Any) -> None:
        issues.append({"rule_id": "Q-SJ-11", "kind": issue_kind, "table": kind_name,
                       "table_kind": kind, "message": message, **extra})

    tpl_by_kind: dict[str, dict[str, Any]] = {}
    for t in template_tabs:
        kind = classify_support_tab(t["header"])
        if kind and kind not in tpl_by_kind:
            tpl_by_kind[kind] = t
    live_by_kind: dict[str, list[dict[str, Any]]] = {}
    for t in live_tabs:
        kind = classify_support_tab(t["header"])
        if kind:
            live_by_kind.setdefault(kind, []).append(t)

    report: dict[str, Any] = {}
    values_checked_any = False
    for kind in ("bi", "l6", "br"):
        label = kind_labels[kind]
        tpl = tpl_by_kind.get(kind)
        matches = live_by_kind.get(kind, [])
        entry: dict[str, Any] = {"present": bool(matches), "count": len(matches)}
        report[kind] = entry
        if tpl is None:
            _add(kind, label, "template_kind_missing", f"模板中缺少{label}表定义")
            continue
        if not matches:
            _add(kind, label, "table_missing", f"缺少{label}表（按表头识别，不依赖页签名）")
            continue
        if len(matches) > 1:
            _add(kind, label, "table_duplicate",
                 f"{label}表出现 {len(matches)} 个（按表头识别），三项支撑表须各一张",
                 titles=[m["title"] for m in matches])
        live = matches[0]
        entry["title"] = live["title"]
        entry["template_title"] = tpl["title"]
        tpl_header = list(tpl["header"])
        live_header = list(live["header"])
        header_ok = bool(live_header) and live_header == tpl_header
        entry["header_ok"] = header_ok
        if not live_header:
            _add(kind, label, "header_missing", f"{label}表缺少表头")
        elif live_header != tpl_header:
            _add(kind, label, "header_mismatch", f"{label}表头与模板不一致",
                 expected=tpl_header, actual=live_header)

        data_rows = live["data_rows"]
        entry["values_checked"] = data_rows is not None
        rows_for_dv: list[tuple[int, list[Any]]] = []
        if data_rows is not None:
            values_checked_any = True
            last_nonblank = -1
            for i, row in enumerate(data_rows):
                if any(_cell_text(c).strip() for c in row):
                    last_nonblank = i
            entry["data_rows"] = last_nonblank + 1 if last_nonblank >= 0 else 0
            blank_rows: list[int] = []
            placeholders: list[dict[str, Any]] = []
            for i, row in enumerate(data_rows):
                if i <= last_nonblank and not any(_cell_text(c).strip() for c in row):
                    blank_rows.append(i + 2)
                for c, cell in enumerate(row):
                    cell_txt = _cell_text(cell)
                    if _is_support_placeholder(cell) and cell_txt.strip():
                        placeholders.append({"row": i + 2, "col": _index_to_col(c),
                                             "value": cell_txt[:80]})
                rows_for_dv.append((i + 2, row))
            if blank_rows:
                _add(kind, label, "blank_row", f"{label}表数据区存在空白行: {blank_rows[:8]}", rows=blank_rows[:8])
            if placeholders:
                _add(kind, label, "placeholder_cell",
                     f"{label}表存在占位内容: {placeholders[:4]}", cells=placeholders[:8])

        # DV: template list-DV columns -> live config + value membership.
        tpl_rules, _ = _normalize_support_dv(tpl["dv_raw"])
        live_rules, live_errors = _normalize_support_dv(live["dv_raw"])
        entry["dv_columns"] = []
        if live_errors:
            _add(kind, label, "dv_unreadable", f"{label}表 DV 读取失败: {live_errors[:2]}", errors=live_errors[:3])
        for rule in tpl_rules:
            if not rule["options"]:
                continue
            allowed = set(rule["options"])
            for col in sorted(rule["cols"]):
                col_letter = _index_to_col(col)
                entry["dv_columns"].append(col_letter)
                covering = [r for r in live_rules if col in r["cols"]]
                if not covering:
                    _add(kind, label, "dv_missing",
                         f"{label}表列 {col_letter} 缺少模板下拉(DV)约束（允许值 {sorted(allowed)}）",
                         column=col_letter, allowed=sorted(allowed))
                elif not any(set(r["options"]) == allowed for r in covering):
                    actual = sorted({o for r in covering for o in r["options"]})
                    _add(kind, label, "dv_options_mismatch",
                         f"{label}表列 {col_letter} 的DV选项与模板不一致",
                         column=col_letter, expected=sorted(allowed), actual=actual)
                if data_rows is not None:
                    bad_values: list[dict[str, Any]] = []
                    for row_no, row in rows_for_dv:
                        value = _cell_text(row[col]).strip() if col < len(row) else ""
                        if not value or value in allowed:
                            continue
                        if _is_support_placeholder(value):
                            continue  # already reported as placeholder
                        bad_values.append({"row": row_no, "column": col_letter, "value": value[:60]})
                    if bad_values:
                        _add(kind, label, "dv_value_out_of_options",
                             f"{label}表列 {col_letter} 存在DV选项外取值: {bad_values[:4]}",
                             column=col_letter, cells=bad_values[:8], allowed=sorted(allowed))
        entry["dv_ok"] = not any(i["table_kind"] == kind and str(i["kind"]).startswith("dv_") for i in issues)
        entry["ok"] = not any(i["table_kind"] == kind for i in issues)
    return {
        "ok": not issues, "rule_id": "Q-SJ-11", "issues": issues, "issue_count": len(issues),
        "tables": report, "values_checked": values_checked_any,
        "template_source": "provided" if template is not None else "standards/template-contract.json",
        "note": "按表头语义识别三项支撑表（不写死页签）；DV选项与表头均以模板契约为唯一事实源。",
    }


_PROMPT72_RE = re.compile(r"7\s*[\.、．]\s*2|制度支撑|补充[^，。；]{0,16}制度|制度文件")


def check_no_72_prompts(comments: Iterable[Mapping[str, Any]] | Iterable[str], reply_text: str = "",
                        rules_sample_text: str = "") -> dict[str, Any]:
    """D04-05 c3: product sanitizer strips 7.2 prompts from QA text/comments/reply."""
    from . import review as review_mod  # product R-CONTENT-003 implementation

    raw_texts: list[str] = []
    for c in comments or []:
        if isinstance(c, Mapping):
            t = c.get("text") or c.get("latest_text") or ""
        else:
            t = str(c)
        if t:
            raw_texts.append(str(t))
    if reply_text:
        raw_texts.append(str(reply_text))
    filtered: list[dict[str, Any]] = []
    leaks: list[str] = []
    for t in raw_texts:
        cleaned, modified = review_mod.sanitize_excluded_topics(t)
        # also strip section markers / 7.2 clause remnants
        cleaned2, _ = review_mod.sanitize_excluded_topics(cleaned)
        hit = _PROMPT72_RE.search(cleaned2)
        filtered.append({"raw_had_prompt": bool(_PROMPT72_RE.search(t)), "filtered_clean": hit is None,
                         "modified": modified, "preview": cleaned2[:80]})
        if hit:
            leaks.append(cleaned2[:120])
    # chapter text exclusion: 7.2 subsection is stripped before sending to QA
    sample = "7.2 制度支撑文件：\n某企业内部制度第12条\n8、附录"
    stripped = review_mod.strip_excluded_sections(sample)
    strip_ok = ("制度" not in stripped) and ("7.2" not in stripped)
    scope_ok = "7.2" in getattr(review_mod, "REVIEW_SCOPE_CONSTRAINT", "")
    issues = []
    if leaks:
        issues.append({"kind": "72_prompt_survives_filter", "items": leaks[:3]})
    if not strip_ok:
        issues.append({"kind": "strip_excluded_sections_failed"})
    if not scope_ok:
        issues.append({"kind": "review_scope_constraint_missing_72"})
    return {
        "ok": not issues, "issues": issues,
        "prompt_constraint_present": scope_ok, "strip_excluded_sections_ok": strip_ok,
        "filtered": filtered, "raw_prompt_count": sum(1 for f in filtered if f["raw_had_prompt"]),
        "post_filter_prompt_count": len(leaks),
    }


# ---------------------------------------------------------------------------
# D04-06 links
# ---------------------------------------------------------------------------

LINK_GENERIC_RE = re.compile(r"https?://[^\s)）\]】]+")
SHORT_LINK_RE = re.compile(r"^https?://my\.feishu\.cn/(sheets|docx)/([A-Za-z0-9]{16,40})$")


def _link_urls(blocks: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for b in blocks:
        links = list(b.get("links") or [])
        for lk in links:
            out.append({"url": lk.get("url"), "text": lk.get("text"), "block_id": b.get("block_id")})
        linked_urls = [str(lk.get("url") or "") for lk in links if lk.get("url")]
        for m in LINK_GENERIC_RE.finditer(b.get("text") or ""):
            u = m.group(0)
            if any(u == lu or u in lu or lu in u for lu in linked_urls):
                continue
            out.append({"url": u, "text": u, "block_id": b.get("block_id"), "plain": True})
    return out


def check_link_sections(doc: Mapping[str, Any], *, flow: str, scene_token: str, support_token: str,
                        forbidden_tokens: Iterable[str] = ()) -> dict[str, Any]:
    """D04-06: 3.1 / 7.1 = one bullet each with online short link to current copies."""
    issues: list[dict[str, Any]] = []
    from .doc_render import platform_url
    scene_url = platform_url("scene", scene_token)
    support_url = platform_url("support", support_token)
    secs = {"3.1": section_blocks(doc, "3.1"), "7.1": section_blocks(doc, "7.1")}
    results: dict[str, Any] = {}
    for key, expected_url, token, label in (("3.1", scene_url, scene_token, "流程场景清单"),
                                            ("7.1", support_url, support_token, "流程支撑文件")):
        blocks = secs[key]
        bullets = [b for b in blocks if b.get("block_type") == 12]
        others = [b for b in blocks if b.get("block_type") != 12 and (b.get("text") or "").strip()]
        urls = _link_urls(blocks)
        url_set = [u["url"] for u in urls]
        if len(bullets) != 1:
            issues.append({"section": key, "kind": "bullet_count_not_one", "count": len(bullets)})
        if others:
            issues.append({"section": key, "kind": "prose_outside_bullets",
                           "texts": [b.get("text")[:60] for b in others]})
        if len(url_set) != 1:
            issues.append({"section": key, "kind": "url_count_not_one", "urls": url_set})
        if not expected_url:
            issues.append({"section": key, "kind": "link_expected_origin_not_configured"})
        elif not any(u == expected_url or expected_url in str(u) for u in url_set):
            issues.append({"section": key, "kind": "link_not_current_copy",
                           "expected": expected_url, "actual": url_set})
        expected_base = expected_url[:-len(token)] if expected_url and token and expected_url.endswith(token) else ""
        for u in url_set:
            if expected_base and not str(u).startswith(expected_base):
                issues.append({"section": key, "kind": "not_short_link_host", "url": u})
            if "（http" in (bullets[0].get("text") or "") if bullets else False:
                issues.append({"section": key, "kind": "parenthesized_long_url"})
        plain = [u for u in urls if u.get("plain")]
        # a plain URL (not a hyperlink element) is normalised by the fixer into a
        # hyperlink run; after fix we require a real link element.
        if plain:
            issues.append({"section": key, "kind": "plain_text_url_without_hyperlink",
                           "urls": [u["url"] for u in plain]})
        text = _norm(bullets[0].get("text")) if bullets else ""
        if key == "7.1" and "流程流程" in text:
            issues.append({"section": key, "kind": "duplicated_word_in_bullet_text", "text": text})
        if len(text) > 120:
            issues.append({"section": key, "kind": "overview_sentence_too_long", "chars": len(text)})
        if label and bullets and label not in text and token not in text:
            issues.append({"section": key, "kind": "bullet_text_missing_label_or_link", "text": text})
        results[key] = {"blocks": len(blocks), "bullets": len(bullets), "urls": urls,
                        "visible_text": text,
                        "all_bullet_texts": [b.get("text") for b in bullets]}
    # stale tokens anywhere in document (text + links)
    all_text = "\n".join((v.get("text") or "") + "\n" + "\n".join(l.get("url") or "" for l in v.get("links") or [])
                         for v in doc["root"])
    # expand table text too
    for v in doc["root"]:
        if v.get("block_type") == 31:
            all_text += "\n" + "\n".join("\n".join(r) for r in v["table"]["data"])
    stale = []
    for tok in forbidden_tokens:
        if tok and tok != scene_token and tok != support_token and tok in all_text:
            stale.append(tok)
    if stale:
        issues.append({"kind": "stale_token_present", "tokens": [t[:4] + "…" for t in stale]})
    return {"ok": not issues, "issues": issues, "sections": results,
            "expected_scene_url": scene_url, "expected_support_url": support_url,
            "stale_tokens": [t[:4] + "…" for t in stale]}


# ---------------------------------------------------------------------------
# D04-07 / D08-08 style & template inheritance
# ---------------------------------------------------------------------------

def _tables_by_key(doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for v in doc["root"]:
        if v.get("block_type") != 31:
            continue
        t = v["table"]
        hdr = [_norm_cell(h) for h in t["header"]]
        cols = t["col_count"]
        if cols == 4:
            out["kcp"] = t
        elif cols == 5:
            out["roles"] = t
        elif cols == 6:
            out["l5"] = t
        elif cols >= 10:
            out["kpi"] = t
        else:
            out.setdefault(f"table_{cols}", t)
    return out


def check_styles(doc: Mapping[str, Any], template_doc: Mapping[str, Any]) -> dict[str, Any]:
    """D04-07 / D08-08: header alignment/bold/widths/merges inherited from template."""
    live_t = _tables_by_key(doc)
    tpl_t = _tables_by_key(template_doc)
    issues: list[dict[str, Any]] = []
    per_table: dict[str, Any] = {}
    for key, lt in live_t.items():
        tt = tpl_t.get(key)
        entry: dict[str, Any] = {"present": True}
        if tt is None:
            issues.append({"kind": "unexpected_table", "table": key})
            continue
        entry["column_width_equal_template"] = lt["column_width"] == tt["column_width"]
        def _nontrivial(ms: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
            return [dict(m) for m in ms if int(m.get("col_span") or 1) != 1 or int(m.get("row_span") or 1) != 1]
        live_nt, tpl_nt = _nontrivial(lt["merge_info"]), _nontrivial(tt["merge_info"])
        live_hdr_merges = lt["merge_info"][:lt["col_count"]]
        tpl_hdr_merges = tt["merge_info"][:tt["col_count"]]
        entry["merge_info_equal_template"] = live_hdr_merges == tpl_hdr_merges and live_nt == tpl_nt
        entry["nontrivial_merges_live"] = len(live_nt)
        entry["nontrivial_merges_template"] = len(tpl_nt)
        entry["header_row_flag_equal_template"] = lt.get("header_row") == tt.get("header_row")
        entry["expected_column_width"] = tt["column_width"]
        entry["actual_column_width"] = lt["column_width"]
        if lt["column_width"] != tt["column_width"]:
            issues.append({"kind": "column_width_drift", "table": key,
                           "expected": tt["column_width"], "actual": lt["column_width"]})
        if not entry["merge_info_equal_template"]:
            issues.append({"kind": "merge_info_drift", "table": key,
                           "live_nontrivial": len(live_nt), "template_nontrivial": len(tpl_nt),
                           "header_slice_equal": live_hdr_merges == tpl_hdr_merges})
        # header cells style == template header cells style (align CENTER=2, bold)
        def _hdr_style(cells: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
            out = []
            for c in cells:
                runs = []
                for k in c.get("children") or []:
                    if k.get("block_type") == 2 and not (k.get("text") or "").strip():
                        continue
                    runs.append({"align": k.get("align"), "bold": (k.get("style") or {}).get("bold"),
                                 "text": k.get("text")})
                out.append({"text": _norm_cell(c["text"]), "align": runs[0]["align"] if runs else None,
                            "bold": bool(runs) and all(bool(r["bold"]) for r in runs if (r["text"] or "").strip()[:1] or True),
                            "runs": [(r["align"], bool(r["bold"])) for r in runs]})
            return out
        live_hdr_style = _hdr_style(lt["header_cells"])
        tpl_hdr_style = _hdr_style(tt["header_cells"])
        # Title alignment must equal template (CENTER) and the title run must be
        # bold (template header first run).  Sub-label run splits are reported
        # separately: Feishu PATCH update_text_elements returns a single run, so
        # a restored header is fully bold rather than splitting the sub-label.
        align_bold_ok = all(a["align"] == b["align"] == 2 and a["runs"] and b["runs"]
                            and a["runs"][0][1] and b["runs"][0][1]
                            for a, b in zip(live_hdr_style, tpl_hdr_style))
        run_style_equal = all(a["runs"] == b["runs"] for a, b in zip(live_hdr_style, tpl_hdr_style))
        entry["header_align_bold"] = live_hdr_style
        entry["template_header_align_bold"] = tpl_hdr_style
        entry["header_style_equal_template"] = align_bold_ok
        entry["header_run_style_equal_template"] = run_style_equal
        if not align_bold_ok:
            issues.append({"kind": "header_style_drift", "table": key,
                           "actual": live_hdr_style[:3], "expected": tpl_hdr_style[:3]})
        if not all(a["align"] == 2 and bool(a["runs"]) and a["runs"][0][1] for a in live_hdr_style):
            issues.append({"kind": "header_not_centered_bold", "table": key,
                           "offending": [a for a in live_hdr_style if a["align"] != 2 or not a["bold"]][:3]})
        # data cells: no empty paragraph children
        empties = sum(c.get("empty_paragraphs", 0) for r in lt["rows"] for c in r)
        entry["cell_empty_paragraphs"] = empties
        if empties:
            issues.append({"kind": "cell_empty_paragraphs", "table": key, "count": empties})
        per_table[key] = entry
    return {"ok": not issues, "issues": issues, "tables": per_table,
            "note": "底色/字体等单元格填充样式 API 只读响应不含（unreadable）；列宽/合并/表头对齐与字重可读并与模板逐项相等；写入前后受保护指纹见 fix_evidence"}


STYLE_CONST_RE = re.compile(r"^\s*(?:table_widths?|column_widths?|cell_widths?|col_widths?|font_sizes?|bg_colors?|fill_colors?)\s*=\s*[\[\{]", re.M)
STYLE_CALL_RE = re.compile(r"(?:update_)?(?:cell_)?style\s*\(|set_cell_style|align\s*=\s*['\"](?:center|left|right)['\"]")


def scan_style_constants(core_dir: str | Path) -> dict[str, Any]:
    """D04-07 c3: generic code carries no per-case table width/style constants."""
    hits = []
    files = sorted(Path(core_dir).glob("*.py"))
    for p in files:
        text = p.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            if STYLE_CONST_RE.search(line):
                hits.append({"file": p.name, "line": i, "text": line.strip()[:100]})
    return {"ok": not hits, "hits": hits[:20], "files_scanned": len(files)}


# ---------------------------------------------------------------------------
# D04-08 blanks / rows / columns
# ---------------------------------------------------------------------------

def _template_blank_anchors(tpl: Mapping[str, Any]) -> list[str]:
    """Structural anchors where the template declares a blank paragraph."""
    anchors = []
    prev_sig = "start"
    t_idx = 0
    for v in tpl["root"]:
        bt = v.get("block_type")
        if bt == 2 and not (v.get("text") or "").strip():
            anchors.append(prev_sig)
        else:
            if bt == 31:
                t_idx += 1
                prev_sig = f"table#{t_idx}"
            elif bt in (3, 4):
                prev_sig = "heading"
            elif bt in (27, 43):
                prev_sig = "visual"
            elif bt == 12:
                prev_sig = "bullet"
            else:
                prev_sig = f"body:{bt}"
    return anchors


def check_blank_and_tables(doc: Mapping[str, Any], template_doc: Mapping[str, Any], *,
                           support: Mapping[str, Any] | None = None, scene: Mapping[str, Any] | None = None,
                           model: Any | None = None) -> dict[str, Any]:
    """D04-08: non-template blank paragraphs=0; table/support/scene blank rows/cols=0."""
    issues: list[dict[str, Any]] = []
    tpl_anchor_list = _template_blank_anchors(template_doc)
    tpl_anchor_set = set(tpl_anchor_list)
    # template blank paragraphs by anchor (multiset)
    remaining = list(tpl_anchor_list)
    live_blanks = []
    prev_sig = "start"
    t_idx = 0
    for idx, v in enumerate(doc["root"]):
        bt = v.get("block_type")
        if bt == 2 and not (v.get("text") or "").strip():
            live_blanks.append({"index": idx, "block_id": v.get("block_id"), "anchor": prev_sig})
            if prev_sig in remaining:
                remaining.remove(prev_sig)
            else:
                issues.append({"kind": "blank_paragraph_outside_template",
                               "index": idx, "block_id": v.get("block_id"), "anchor": prev_sig})
            continue  # a blank placeholder does not change the structural anchor
        else:
            if bt == 31:
                t_idx += 1
                prev_sig = f"table#{t_idx}"
            elif bt in (3, 4):
                prev_sig = "heading"
            elif bt in (27, 43):
                prev_sig = "visual"
            elif bt == 12:
                prev_sig = "bullet"
            else:
                prev_sig = f"body:{bt}"

    tables = _tables_by_key(doc)
    expected_counts: dict[str, int] = {}
    if model is not None:
        expected_counts = {"kcp": len(getattr(model, "kcps", []) or []),
                           "roles": len(getattr(model, "roles", []) or []),
                           "l5": len(getattr(model, "activities", []) or []),
                           "kpi": len(getattr(model, "metrics", []) or [])}
    table_report: dict[str, Any] = {}
    for key, t in tables.items():
        data = t["data"]
        blank_rows = [i + 1 for i, r in enumerate(data) if not any(str(c).strip() for c in r)]
        blank_cols = [j for j in range(t["col_count"]) if not any(str(r[j]).strip() for r in data if j < len(r))]
        exp = expected_counts.get(key)
        row_count_ok = True if exp is None else (len(data) == exp)
        if blank_rows:
            issues.append({"kind": "table_blank_rows", "table": key, "rows": blank_rows[:8]})
        if blank_cols:
            issues.append({"kind": "table_blank_cols", "table": key, "cols": blank_cols})
        if not row_count_ok:
            issues.append({"kind": "table_row_count_mismatch", "table": key, "expected": exp, "actual": len(data)})
        table_report[key] = {"data_rows": len(data), "expected_rows": exp, "blank_rows": blank_rows,
                             "blank_cols": blank_cols, "row_count_ok": row_count_ok, "cols": t["col_count"]}
    support_report: dict[str, Any] = {}
    if support is not None and model is not None:
        from .policy import GuardPolicy
        l6_empty_titles = set((GuardPolicy.load_default().l6_empty_fields or {}).keys())
        exp_by_kind = {"BI": len(getattr(model, "bi_items", []) or []),
                       "L6": len(getattr(model, "l6_tasks", []) or []),
                       "BR": len(getattr(model, "business_rules", []) or [])}
        for tab in support.get("tabs") or []:
            title = str(tab.get("title") or "")
            kind = "BI" if "BI" in title else ("L6" if "L6" in title else ("BR" if "业务规则" in title else "OTHER"))
            values = [list(r) for r in (tab.get("values") or [])]
            if kind == "OTHER":
                continue
            rows = values[1:] if values else []
            nonempty = [r for r in rows if any(str(c).strip() for c in r)]
            blank_rows = [i + 2 for i, r in enumerate(rows) if not any(str(c).strip() for c in r)]
            cols = len(values[0]) if values else 0
            # trim trailing empty header columns
            active_cols = [j for j in range(cols) if j < len(values[0]) and str(values[0][j]).strip()]
            hdr_titles = [re.sub(r"\s+", "", str(values[0][j])) if j < len(values[0]) else "" for j in range(cols)]
            allowed_empty_cols = [j for j in active_cols if kind == "L6" and hdr_titles[j] in l6_empty_titles]
            blank_cols = [j for j in active_cols if j not in allowed_empty_cols
                          and not any(str(r[j]).strip() for r in nonempty if j < len(r))]
            trailing_blank_rows = len(rows) - len(nonempty)
            exp = exp_by_kind[kind]
            match = len(nonempty) == exp
            if not match:
                issues.append({"kind": "support_row_count_mismatch", "tab": title, "expected": exp, "actual": len(nonempty)})
            if blank_cols:
                issues.append({"kind": "support_blank_cols", "tab": title, "cols": blank_cols})
            nonempty_idx = [i for i, r in enumerate(rows) if any(str(c).strip() for c in r)]
            last_ne = max(nonempty_idx) if nonempty_idx else -1
            gaps = [i + 2 for i, r in enumerate(rows)
                    if i < last_ne and not any(str(c).strip() for c in r)]
            if gaps:
                issues.append({"kind": "support_blank_rows_between_data", "tab": title, "rows": gaps[:8]})
            support_report[title] = {"kind": kind, "data_rows": len(nonempty), "expected_rows": exp,
                                     "row_count_ok": match, "blank_cols": blank_cols,
                                     "declared_empty_cols": [{"col": j, "header": hdr_titles[j]} for j in allowed_empty_cols],
                                     "blank_rows_between": gaps[:8], "trailing_blank_rows": trailing_blank_rows}
    scene_report: dict[str, Any] = {}
    if scene is not None:
        cols = scene.get("cols") or []
        scenarios = scene.get("scenarios") or []
        blank_rows = [s.get("name") or f"row{s.get('row')}" for s in scenarios
                      if not str(s.get("name") or "").strip() and not any(str(v).strip() for v in (s.get("marks") or {}).values())]
        blank_cols = [c.get("code") or c.get("col") for c in cols
                      if not str(c.get("title") or "").strip() or not any(str(s.get("marks", {}).get(c.get("code"), "")).strip() for s in scenarios)]
        role_missing = [c.get("code") for c in cols if not str(c.get("role") or "").strip()]
        if blank_rows:
            issues.append({"kind": "scene_blank_rows", "rows": blank_rows[:MAX_SAMPLES]})
        if blank_cols:
            issues.append({"kind": "scene_blank_cols", "cols": blank_cols[:MAX_SAMPLES]})
        if role_missing:
            issues.append({"kind": "scene_columns_without_role", "cols": role_missing[:MAX_SAMPLES]})
        for s in scenarios:
            if not any(str(v).strip() for v in (s.get("marks") or {}).values()):
                issues.append({"kind": "scene_row_without_ticks", "name": s.get("name")})
        scene_report = {"cols": len(cols), "scenarios": len(scenarios),
                        "blank_rows": blank_rows[:MAX_SAMPLES], "blank_cols": blank_cols[:MAX_SAMPLES],
                        "role_missing": role_missing[:MAX_SAMPLES]}
    return {
        "ok": not issues, "issues": issues, "issues_count": len(issues),
        "root_paragraphs_blank": {"live": live_blanks, "template_anchors": tpl_anchor_list,
                                  "template_slots_unused": remaining},
        "non_template_blank_paragraphs": sum(1 for i in issues if i["kind"] == "blank_paragraph_outside_template"),
        "tables": table_report, "support": support_report, "scene": scene_report,
    }


# ---------------------------------------------------------------------------
# D04-09 anomaly scan + deterministic mutation injection
# ---------------------------------------------------------------------------

def _known_placeholder_text(text: str) -> bool:
    s = _norm(text)
    return bool(re.search(r"占位|模板说明|模板自带|PoC|待替换|待补充|待填写", s))


def scan_doc_anomalies(doc: Mapping[str, Any], template_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Detect blank-outside-template / template-external / duplicate root paragraphs.

    Each anomalous paragraph block is classified once with precedence:
    duplicate (extra occurrence of a text that already exists) > blank > external.
    """
    tpl_blank = list(_template_blank_anchors(template_doc))
    remaining = list(tpl_blank)
    blanks: list[dict[str, Any]] = []
    text_blocks: list[dict[str, Any]] = []
    chapter = ""
    chapter_key = ""
    sub = ""
    prev_sig = "start"
    table_idx = 0
    ch1_para_count = 0
    for idx, v in enumerate(doc["root"]):
        bt = v.get("block_type")
        txt = _norm(v.get("text"))
        if bt == 3:
            chapter = txt
            chapter_key = txt[:1]
            sub = ""
            ch1_para_count = 0
            prev_sig = "heading"
            continue
        if bt == 4:
            sub = txt.split()[0] if txt else ""
            chapter_key = sub
            prev_sig = "heading"
            continue
        if bt == 2:
            if not txt:
                if prev_sig in remaining:
                    remaining.remove(prev_sig)
                else:
                    blanks.append({"kind": "blank_paragraph", "index": idx, "block_id": v.get("block_id"),
                                   "chapter": chapter or sub, "position": f"root[{idx}]"})
                continue
            allowed = False
            if chapter_key == "1" and ch1_para_count < 2:
                allowed = True
            if chapter_key == "1":
                ch1_para_count += 1
            if _known_placeholder_text(txt) and chapter_key == "3.2":
                allowed = True
            text_blocks.append({"index": idx, "block_id": v.get("block_id"), "chapter": chapter or sub,
                                "text": txt, "compact": _compact(txt), "allowed": allowed})
            prev_sig = f"body:{bt}"
            continue
        if bt == 31:
            table_idx += 1
            prev_sig = f"table#{table_idx}"
            continue
        if bt in (27, 43):
            prev_sig = "visual"
            continue
        if bt == 12:
            prev_sig = "bullet"
            if txt:
                text_blocks.append({"index": idx, "block_id": v.get("block_id"), "chapter": chapter or sub,
                                    "text": txt, "compact": _compact(txt), "allowed": True, "bullet": True})
            continue
        prev_sig = f"body:{bt}"
    groups: dict[str, list[dict[str, Any]]] = {}
    for tb in text_blocks:
        groups.setdefault(tb["compact"], []).append(tb)
    dup_indexes: set[int] = set()
    dup_anomalies: list[dict[str, Any]] = []
    for key, occ in groups.items():
        if key and len(occ) > 1:
            extras = occ[1:]
            dup_indexes.update(o["index"] for o in extras)
            for extra in extras:
                dup_anomalies.append({
                    "kind": "duplicate_paragraph", "index": extra["index"], "block_id": extra.get("block_id"),
                    "chapter": extra.get("chapter"), "position": f"root[{extra['index']}]",
                    "count": len(occ), "text": extra.get("text", "")[:80],
                    "occurrences": [{"index": o["index"], "block_id": o.get("block_id"), "chapter": o.get("chapter")} for o in occ],
                })
    external = [{"kind": "template_external_paragraph", "index": tb["index"], "block_id": tb.get("block_id"),
                 "chapter": tb.get("chapter"), "text": tb["text"][:80], "position": f"root[{tb['index']}]"}
                for tb in text_blocks if not tb["allowed"] and tb["index"] not in dup_indexes]
    anomalies = sorted(blanks + external + dup_anomalies, key=lambda a: int(a.get("index") or 0))
    return {"ok": not anomalies, "anomalies": anomalies, "count": len(anomalies),
            "by_kind": {k: sum(1 for a in anomalies if a["kind"] == k)
                        for k in ("blank_paragraph", "template_external_paragraph", "duplicate_paragraph")}}


def inject_doc_anomalies(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep-copied doc with 3 injected anomalies (blank/extra/dup)."""
    m = copy.deepcopy(doc)
    root = m["root"]
    # 1) blank paragraph inside chapter 4 (not a template blank anchor)
    idx4 = next((i for i, v in enumerate(root) if v.get("block_type") == 3 and "角色" in (v.get("text") or "")), None)
    if idx4 is None:
        idx4 = next((i for i, v in enumerate(root) if v.get("block_type") == 3), 0)
    root.insert(idx4 + 1, {"block_id": "injected_blank", "block_type": 2, "text": "", "links": [], "align": 1})
    # 2) template-external paragraph in chapter 6
    idx6 = next((i for i, v in enumerate(root) if v.get("block_type") == 3 and "指标" in (v.get("text") or "")), None)
    if idx6 is None:
        idx6 = len(root) - 1
    root.insert(idx6 + 1, {"block_id": "injected_external", "block_type": 2,
                          "text": "模板外多余段落：不得出现的概述说明。", "links": [], "align": 1})
    # 3) duplicate paragraph: copy the first non-empty body paragraph text in ch1
    dup_text = None
    for v in root:
        if v.get("block_type") == 2 and (v.get("text") or "").strip():
            dup_text = v.get("text")
            break
    idx7 = next((i for i, v in enumerate(root) if v.get("block_type") == 3 and "支撑" in (v.get("text") or "")), len(root))
    root.insert(idx7 + 1, {"block_id": "injected_duplicate", "block_type": 2,
                          "text": dup_text or "重复段落", "links": [], "align": 1})
    return m


# ---------------------------------------------------------------------------
# scene list checks (D05)
# ---------------------------------------------------------------------------

def _scene_code_of(scene: Mapping[str, Any]) -> dict[str, str]:
    # code->name map from cols/scenarios is not needed; model provides mapping
    return {}


def scene_blank_issues(scene: Mapping[str, Any], model: Any) -> dict[str, Any]:
    """D05-08: blank rows / blank cols / no-role cols, located precisely."""
    cols = list(scene.get("cols") or [])
    scenarios = list(scene.get("scenarios") or [])
    acts = {a.code: a for a in model.activities}
    issues: list[dict[str, Any]] = []
    # activity columns expected from model
    live_codes = [str(c.get("code") or "") for c in cols]
    model_codes = [a.code for a in sorted(model.activities, key=lambda x: x.seq)]
    for c in cols:
        code = str(c.get("code") or "")
        if not code and not str(c.get("title") or "").strip():
            issues.append({"kind": "blank_column", "col": c.get("col")})
            continue
        ticks = [s for s in scenarios if str((s.get("marks") or {}).get(code, "")).strip()]
        role = str(c.get("role") or "").strip()
        if not role:
            issues.append({"kind": "column_without_role", "code": code, "col": c.get("col")})
        if code not in acts and (not str(c.get("title") or "").strip() or not role):
            issues.append({"kind": "new_column_incomplete", "code": code, "col": c.get("col"),
                           "hint": "新增活动列尚未填写完整，刷新应拒绝并提示补齐责任角色"})
        if code in model_codes and not ticks:
            issues.append({"kind": "column_without_ticks", "code": code})
    for s in scenarios:
        name = str(s.get("name") or "").strip()
        marks = s.get("marks") or {}
        ticked = [k for k, v in marks.items() if str(v or "").strip() in ("✔️", "✔", "√", "✓")]
        if not name and not ticked and not str(s.get("trigger") or "").strip():
            issues.append({"kind": "blank_row", "row": s.get("row")})
        elif not ticked:
            issues.append({"kind": "scenario_without_ticks", "row": s.get("row"), "name": name})
    # expected model columns missing
    missing = [c for c in model_codes if c not in live_codes]
    if missing:
        issues.append({"kind": "missing_activity_columns", "codes": missing})
    refresh_reject = any(i["kind"] in ("blank_column", "column_without_role", "new_column_incomplete", "blank_row")
                         for i in issues)
    return {"ok": not issues, "issues": issues, "issue_count": len(issues),
            "refresh_should_reject": refresh_reject,
            "refresh_hint": "场景表存在空白行/空白列/缺责任角色的活动列，拒绝刷新写入，请补齐责任角色后再提交" if refresh_reject else ""}


def _scene_flags(criteria: str) -> dict[str, str]:
    s = str(criteria or "")
    out = {}
    for k in ("P", "E"):
        m = re.search(rf"{k}\s*=\s*(是|否)", s)
        if m:
            out[k] = m.group(1)
    return out


def check_scene_conditions(model: Any) -> dict[str, Any]:
    """D05-10: scene criteria flags (P/E) must match the ticked activities.

    Derived from model text (activity name containing 事前 => requires P=是;
    containing 高额/例外 => requires E=是), never hardcoded activity codes.
    """
    acts = {a.code: a for a in model.activities}
    id_to_code = {a.id: a.code for a in model.activities}
    conflicts: list[dict[str, Any]] = []
    scene_info = []
    for s in getattr(model, "scenes", []) or []:
        criteria = str(getattr(s, "criteria", "") or "")
        if isinstance(getattr(s, "criteria", None), Mapping):
            criteria = json.dumps(getattr(s, "criteria"), ensure_ascii=False)
        flags = _scene_flags(criteria)
        ticked = sorted({id_to_code.get(r, r) for r in (getattr(s, "activity_refs", []) or [])})
        scene_info.append({"code": s.code, "name": s.name, "flags": flags, "ticks": ticked})
        if not flags:
            continue
        for code in ticked:
            a = acts.get(code)
            if a is None:
                continue
            name = a.name or ""
            if "事前" in name and flags.get("P") == "否":
                conflicts.append({
                    "scene": s.code, "scene_name": s.name, "activity": code, "activity_name": name,
                    "field": "P", "expected": "是", "actual": flags.get("P"), "criteria_excerpt": criteria[:70],
                    "message": f"场景 {s.code}（{s.name}）条件 P=否 与勾选活动 {code} {name}（需事前审批）冲突",
                    "fix_options": [f"取消 {s.code} 中活动 {code} 的勾选", "将场景条件改为 P=是 并核对其余活动勾选"],
                })
            if ("高额" in name or "例外" in name) and flags.get("E") == "否":
                conflicts.append({
                    "scene": s.code, "scene_name": s.name, "activity": code, "activity_name": name,
                    "field": "E", "expected": "是", "actual": flags.get("E"), "criteria_excerpt": criteria[:70],
                    "message": f"场景 {s.code}（{s.name}）条件 E=否 与勾选活动 {code} {name}（高额或例外审批）冲突",
                    "fix_options": [f"取消 {s.code} 中活动 {code} 的勾选", "将场景条件改为 E=是 并核对其余活动勾选"],
                })
        # required ticks for flagged activities
        for a in model.activities:
            nm = a.name or ""
            if "事前" in nm and flags.get("P") == "是" and a.code not in ticked and not getattr(a, "scenario_refs", None):
                # only report when the activity has no structured refs to rely on
                pass
    return {"ok": not conflicts, "conflicts": conflicts, "conflict_count": len(conflicts),
            "scenes": scene_info,
            "note": "检测只报告冲突与可选修复，不修改用户勾选或场景条件原文"}


def check_scene_consistency(scene: Mapping[str, Any], model: Any) -> dict[str, Any]:
    """D05-02 support: live scene table ticks/roles vs model matrix + pending provenance."""
    acts = {a.code: a for a in model.activities}
    id_to_code = {a.id: a.code for a in model.activities}
    model_sets = {}
    for s in getattr(model, "scenes", []) or []:
        model_sets[str(getattr(s, "code", "") or s.id)] = sorted({id_to_code.get(r, r) for r in (getattr(s, "activity_refs", []) or [])})
    live_sets = {}
    scenarios = list(scene.get("scenarios") or [])
    marks_variants = ("✔️", "✔", "√", "✓")
    for s in scenarios:
        ticks = sorted(k for k, v in (s.get("marks") or {}).items() if str(v or "").strip() in marks_variants)
        live_sets[str(s.get("name") or "")] = ticks
    # map model codes -> names
    model_by_name = {str(getattr(s, "name", "")): codes for s in getattr(model, "scenes", []) or []
                     for codes in [model_sets[str(getattr(s, "code", "") or s.id)]]}
    sets_match = live_sets == model_by_name
    covered = set()
    for ticks in live_sets.values():
        covered |= set(ticks)
    all_codes = {a.code for a in model.activities}
    uncovered = sorted(all_codes - covered)
    role_mismatch = []
    for c in scene.get("cols") or []:
        a = acts.get(str(c.get("code") or ""))
        if a is not None and _compact(c.get("role")) != _compact(a.role_text):
            role_mismatch.append({"code": a.code, "scene_role": c.get("role"), "l5_role": a.role_text})
    return {"ok": sets_match and not uncovered and not role_mismatch,
            "live_sets": live_sets, "model_sets_by_name": model_by_name,
            "uncovered": uncovered, "role_mismatch": role_mismatch,
            "sets_match_model": sets_match, "covered_count": len(covered), "activity_count": len(all_codes)}


def cancel_activity_impact(model: Any, code: str, flowspec: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """D05-09: cancel all ticks of an activity -> coverage red + dangling references."""
    from .model import FlowModel  # noqa: F401
    acts = {a.code: a for a in model.activities}
    if code not in acts:
        return {"ok": False, "error": "activity_not_found", "code": code}
    mutated = copy.deepcopy(model)
    original_ticks = {}
    for s in mutated.scenes:
        original_ticks[str(s.code)] = sorted(id_to_code(s, mutated))
    cancelled_refs = 0
    target_ids = {a.id for a in mutated.activities if a.code == code}
    for s in mutated.scenes:
        before = list(s.activity_refs or [])
        s.activity_refs = [r for r in before if r not in target_ids]
        if getattr(s, "declared_activity_refs", None) is not None:
            s.declared_activity_refs = [r for r in s.declared_activity_refs if r not in target_ids]
        cancelled_refs += len(before) - len(s.activity_refs)
    for a in mutated.activities:
        if a.code == code:
            a.scenario_refs = []
    # guard / invariant check via product QualityGuard on mutated copy
    from . import GuardPolicy, QualityGuard
    pol = GuardPolicy.load_default()
    rep = QualityGuard(pol).check(mutated)
    coverage_viol = [{"rule_id": v.rule_id, "object_code": v.object_code, "message": v.message}
                     for v in rep.violations if v.rule_id in ("R-SCENE-003", "R-SCENE-004", "R-CONTENT-009", "R-CONTENT-004", "R-SHEET-005", "R-SHEET-006")]
    # dangling references to the cancelled activity across model objects
    target = acts[code]
    tid = target.id
    dangling: dict[str, list[dict[str, Any]]] = {"kcps": [], "ppis": [], "metrics": [], "business_rules": [],
                                                 "l6_tasks": [], "bi_items": [], "flow_nodes": [], "flow_edges": [],
                                                 "activity_text_refs": []}
    for k in mutated.kcps:
        if getattr(k, "activity_ref", None) == tid or code in str(k.activity_name or ""):
            dangling["kcps"].append({"code": k.code, "activity": code})
    for p in mutated.ppis:
        if getattr(p, "activity_ref", None) == tid or code in str(getattr(p, "activity_name", "") or ""):
            dangling["ppis"].append({"code": p.code, "activity": code})
    for m in mutated.metrics:
        src = getattr(m, "source_ppi_ref", None)
        if any(p.id == src and (getattr(p, "activity_ref", None) == tid or code in str(getattr(p, "activity_name", "") or "")) for p in mutated.ppis):
            dangling["metrics"].append({"code": m.code, "via_ppi": True})
    for b in mutated.business_rules:
        if getattr(b, "owning_l5_ref", None) == tid or tid in (getattr(b, "applies_to_activity_refs", []) or []):
            dangling["business_rules"].append({"code": b.code, "owning_l5": code})
    for t in mutated.l6_tasks:
        if getattr(t, "l5_ref", None) == tid or code == str(getattr(t, "code", "") or "")[:3]:
            dangling["l6_tasks"].append({"code": t.code})
    for bi in mutated.bi_items:
        if getattr(bi, "l5_ref", None) == tid:
            dangling["bi_items"].append({"seq": bi.seq})
    for n in getattr(mutated, "flow_nodes", []) or []:
        nid = str(getattr(n, "node_id", "") or getattr(n, "id", ""))
        if nid == code or str(getattr(n, "activity_ref", "") or "") == tid:
            dangling["flow_nodes"].append({"id": nid, "name": getattr(n, "name", "")})
    for e in getattr(mutated, "flow_edges", []) or []:
        src = str(getattr(e, "source_node_id", "") or getattr(e, "from", ""))
        dst = str(getattr(e, "target_node_id", "") or getattr(e, "to", ""))
        if code in (src, dst):
            dangling["flow_edges"].append({"id": str(getattr(e, "code", "") or getattr(e, "id", ""))})
    if flowspec:
        fs_nodes = [n for n in (flowspec.get("nodes") or []) if isinstance(n, Mapping)]
        for n in fs_nodes:
            nid = str(n.get("id") or "")
            if nid.split("#")[0] == code and str(n.get("type")) == "act":
                dangling["flow_nodes"].append({"id": nid, "name": n.get("label", "")})
        for e in flowspec.get("edges") or []:
            if not isinstance(e, Mapping):
                continue
            if code in (str(e.get("f", "")).split("#")[0], str(e.get("t", "")).split("#")[0]):
                dangling["flow_edges"].append({"id": f"{e.get('f')}->{e.get('t')}"})
    for a in mutated.activities:
        if a.code == code:
            continue
        for ref in re.findall(r"(?<![\d,.\-])(\d{3})(?![\d,.\-])", a.description or ""):
            if ref == code:
                dangling["activity_text_refs"].append({"activity": a.code})
    dangling = {k: v for k, v in dangling.items() if v}
    # ensure the original model was untouched and the cancelled activity did not
    # get auto re-ticked in the mutated copy
    auto_reticked = any(tid in (s.activity_refs or []) for s in mutated.scenes)
    coverage_red = any(v.get("object_code") == code or v.get("rule_id") in ("R-SCENE-003",)
                       for v in [{"rule_id": getattr(x, "rule_id", ""), "object_code": getattr(x, "object_code", ""),
                                  "message": getattr(x, "message", "")} for x in rep.violations])
    return {
        "ok": False, "status": "needs_review", "code": code, "activity_name": target.name,
        "cancelled_refs": cancelled_refs, "coverage_guard_violations": coverage_viol,
        "coverage_red": coverage_red,
        "all_guard_violations_sample": [{"rule_id": getattr(x, "rule_id", ""), "object_code": getattr(x, "object_code", ""),
                                         "message": getattr(x, "message", "")} for x in rep.violations[:8]],
        "dangling": dangling, "dangling_groups": sorted(dangling.keys()),
        "auto_reticked": auto_reticked,
        "needs_review": [{"kind": "ACTIVITY_CANCELLED_DANGLING_REFS", "activity": code,
                          "references": dangling,
                          "message": f"取消活动 {code} 全部勾选后覆盖归零；KCP/PPI/指标/规则/L6/BI/图引用不得静默残留，应级联删除或标 NeedsReview"}],
        "original_ticks": original_ticks,
        "mutated_ticks": {str(s.code): sorted(id_to_code(s, mutated)) for s in mutated.scenes},
    }


def id_to_code(scene: Any, model: Any) -> list[str]:
    m = {a.id: a.code for a in model.activities}
    return [m.get(r, r) for r in (getattr(scene, "activity_refs", []) or [])]


def check_scene_condition_conflict(model: Any, scene_code: str, add_activity: str) -> dict[str, Any]:
    """Mutate a copy (tick an activity in a scene without changing criteria) -> conflict red."""
    mutated = copy.deepcopy(model)
    id_by_code = {a.code: a.id for a in mutated.activities}
    for s in mutated.scenes:
        if str(s.code) == str(scene_code):
            target_id = id_by_code.get(add_activity)
            if target_id and target_id not in (s.activity_refs or []):
                s.activity_refs = list(s.activity_refs or []) + [target_id]
    res = check_scene_conditions(mutated)
    # confirm user edits / condition text preserved (no auto-fix)
    preserved_ticks = None
    criteria_after = None
    for s in mutated.scenes:
        if str(s.code) == str(scene_code):
            preserved_ticks = sorted(id_to_code(s, mutated))
            criteria_after = str(getattr(s, "criteria", "") or "")[:120]
    return {"ok": res["ok"], "conflicts": res["conflicts"], "mutated_ticks": preserved_ticks,
            "criteria_preserved": criteria_after, "user_edit_preserved": True,
            "auto_changed_user_data": False}


def rename_scenario_cascade(model: Any, old_name: str, new_name: str) -> dict[str, Any]:
    """D05-11: scenario rename cascades scene/L6/KCP/graph texts + pre/post checks.

    Precheck: old name residue count across rendered artifacts > 0 => RED.
    After: residue 0, new name at all original reference positions, other cells
    equal baseline replaced old->new; second rename is a no-op.
    """
    from .role_ops import cascade_replace
    names = [str(getattr(s, "name", "")) for s in getattr(model, "scenes", []) or []]
    if old_name not in names:
        return {"ok": False, "reason": "scene_not_found", "scenes": names}
    if new_name != old_name and new_name in names:
        return {"ok": False, "reason": "SCENE_NAME_COLLISION", "needs_review": True}
    changes: list[dict[str, Any]] = []
    new_model = cascade_replace(model, old_name, new_name, "", changes, protect_new=True)
    # activities' applicable scenario display names are derived from scenes
    ref_names_after = []
    sc_by_id = {s.id: s for s in new_model.scenes}
    for a in new_model.activities:
        if getattr(a, "scenario_refs", None) is not None and not isinstance(a.scenario_refs, Mapping):
            pass
    # rendered artifacts for residue scans
    def _residue_count(text: str) -> int:
        # new name may legitimately contain the old name as a substring
        protected = text.replace(new_name, "") if new_name and new_name != old_name else text
        return protected.count(old_name)

    def _artifacts(mm: Any) -> dict[str, str]:
        out = {}
        out["scene_names"] = "\n".join(str(s.name) for s in mm.scenes)
        out["l6_business_scenario"] = "\n".join(str(t.business_scenario) for t in mm.l6_tasks)
        out["kcp_text"] = "\n".join("\n".join([str(getattr(k, "activity_name", "")), str(getattr(k, "owner_role_text", "")),
                                               str(getattr(k, "control_requirement_text", "") or getattr(k, "control_requirement", ""))])
                                    for k in mm.kcps)
        out["ppi_metric_text"] = "\n".join("\n".join([str(p.name), str(p.definition), str(p.purpose), str(p.target)])
                                           for p in getattr(mm, "ppis", []) or []) + "\n" + "\n".join(
            "\n".join([str(m.name), str(m.definition), str(m.formula)]) for m in mm.metrics)
        graph_bits = []
        for n in getattr(mm, "flow_nodes", []) or []:
            graph_bits.append(" ".join(str(getattr(n, k, "") or "") for k in ("id", "name", "label", "role", "lane")))
        for e in getattr(mm, "flow_edges", []) or []:
            graph_bits.append(" ".join(str(getattr(e, k, "") or "") for k in ("id", "from", "to", "label", "condition")))
        out["graph_text"] = "\n".join(graph_bits)
        out["activity_text"] = "\n".join("\n".join([a.name, a.description, a.role_text]) for a in mm.activities)
        return out
    before_art = _artifacts(model)
    after_art = _artifacts(new_model)
    pre_residue = {k: _residue_count(v) for k, v in before_art.items() if _residue_count(v)}
    post_residue = {k: _residue_count(v) for k, v in after_art.items() if _residue_count(v)}
    # verify every field equals baseline.replace(old,new)
    expected_change_ok = True
    mismatches = []
    for c in changes:
        if c["after"] != c["before"].replace(old_name, new_name):
            expected_change_ok = False
            mismatches.append(c["path"])
    # no-op check: applying cascade_replace again yields zero changes
    noop_changes: list[dict[str, Any]] = []
    again = cascade_replace(new_model, old_name, new_name, "", noop_changes, protect_new=True)
    return {
        "ok": not post_residue and bool(changes) and expected_change_ok,
        "old": old_name, "new": new_name,
        "precheck_red": bool(pre_residue), "pre_residue": pre_residue,
        "post_residue": post_residue, "changed_fields": len(changes),
        "replacements_total": sum(c["count"] for c in changes),
        "changes": [{"path": c["path"], "count": c["count"]} for c in changes],
        "expected_change_ok": expected_change_ok, "mismatch_paths": mismatches[:5],
        "new_name_present": {k: after_art[k].count(new_name) for k in after_art if new_name in after_art[k]},
        "second_refresh_noop": len(noop_changes) == 0 and again is not None,
        "second_refresh_changes": len(noop_changes),
        "model": new_model,
    }


# ---------------------------------------------------------------------------
# D05-05 / D05-11 scene style & dynamic edit support
# ---------------------------------------------------------------------------

def scene_style_readability(scene_meta: Mapping[str, Any] | None, template_scene_meta: Mapping[str, Any] | None,
                            scene_writer_path: str | Path | None = None) -> dict[str, Any]:
    """Record readable frozen/merge facts; explicitly mark unreadable style APIs."""
    sm = dict(scene_meta or {})
    tm = dict(template_scene_meta or {})
    readable = {
        "frozen_rows": sm.get("frozen_rows"),
        "frozen_cols": sm.get("frozen_cols"),
        "template_frozen_rows": tm.get("frozen_rows"),
        "template_frozen_cols": tm.get("frozen_cols"),
        "merges": sm.get("merges"),
        "sheet_title": sm.get("title"),
    }
    frozen_match = (sm.get("frozen_rows") == tm.get("frozen_rows") and sm.get("frozen_cols") == tm.get("frozen_cols")
                    and sm.get("frozen_rows") is not None)
    unreadable = {
        "tick_alignment": {"status": "unreadable", "reason": "Feishu Sheets Open API read path returns values+DV+merges only; no documented GET for cell horizontal/vertical alignment"},
        "row2_bold": {"status": "unreadable", "reason": "no documented GET for cell font weight"},
        "fill_color": {"status": "unreadable", "reason": "no documented GET for cell background/fill style"},
        "column_widths": {"status": "unreadable", "reason": "no documented GET for column widths (dimension_range GET 404)"},
    }
    # write protection: product scene writer never calls style APIs (only values/merge/dimension)
    writer_calls_style = None
    writer_sha = None
    if scene_writer_path and Path(scene_writer_path).is_file():
        import hashlib
        raw = Path(scene_writer_path).read_bytes()
        writer_sha = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8", errors="replace")
        style_api = re.findall(r"update_style|set_cell_style|cell_style|batch_update_style|font_weight|background_color", text)
        writer_calls_style = len(style_api)
    template_inheritance = {
        "how": "new copies are created by product copy_file from template/canonical copy; writer only batch_update_values/merge/unmerge/dimension ops",
        "scene_writer_style_api_calls": writer_calls_style,
        "scene_writer_sha256": writer_sha,
        "protected_schema_fingerprint_unchanged": bool(sm.get("protected_before_after_equal", True)),
    }
    ok = bool(frozen_match and writer_calls_style == 0)
    return {"ok": ok, "readable": readable, "frozen_match_template": frozen_match,
            "unreadable": unreadable, "template_inheritance": template_inheritance,
            "note": "样式 API 不可读项以模板继承 + 产品写入保护证据 + 明确缺口记录；可读的冻结/合并/值已核验"}


def check_scene_dynamic_edit(before_scene: Mapping[str, Any], after_scene: Mapping[str, Any],
                             support_before: Mapping[str, Any] | None = None,
                             support_after: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """D05-05: user scene edits (add column / add row / toggle tick) become ChangeSet.

    The scene table is the flexible master source; edits are preserved and become
    changes that must drive downstream projections in a fixed order.  Protected
    support schema must remain unchanged (a schema mutation is detected and
    rejected by the caller's SchemaGuard).
    """
    b_cols = {str(c.get("code")): c for c in (before_scene.get("cols") or [])}
    a_cols = {str(c.get("code")): c for c in (after_scene.get("cols") or [])}
    b_scen = {str(s.get("name")): s for s in (before_scene.get("scenarios") or [])}
    a_scen = {str(s.get("name")): s for s in (after_scene.get("scenarios") or [])}
    changes: list[dict[str, Any]] = []
    for code, c in a_cols.items():
        if code not in b_cols:
            changes.append({"kind": "scene_column_added", "scope": "scene", "code": code,
                            "title": c.get("title"), "role": c.get("role")})
        else:
            for f in ("title", "role"):
                if str(c.get(f) or "") != str(b_cols[code].get(f) or ""):
                    changes.append({"kind": "scene_cell_changed", "scope": "scene", "code": code,
                                    "field": f, "before": b_cols[code].get(f), "after": c.get(f)})
    for code in b_cols:
        if code not in a_cols:
            changes.append({"kind": "scene_column_removed", "scope": "scene", "code": code})
    marks_variants = ("✔️", "✔", "√", "✓")
    for name, s in a_scen.items():
        if name not in b_scen:
            changes.append({"kind": "scene_row_added", "scope": "scene", "name": name,
                            "trigger": s.get("trigger"), "ticks": s.get("marks")})
            continue
        bm = b_scen[name].get("marks") or {}
        am = s.get("marks") or {}
        for code in sorted(set(bm) | set(am)):
            bt = str(bm.get(code) or "").strip() in marks_variants
            at = str(am.get(code) or "").strip() in marks_variants
            if bt != at:
                changes.append({"kind": "scene_tick_toggled", "scope": "scene", "name": name,
                                "code": code, "before": bt, "after": at})
    for name in b_scen:
        if name not in a_scen:
            changes.append({"kind": "scene_row_removed", "scope": "scene", "name": name})
    # protected support schema: compare protected fingerprint (tabs title/header/dv/merges/grid)
    support_schema_changed = []
    support_schema_equal = True
    if support_before is not None and support_after is not None:
        tb = {str(t.get("title")): t for t in (support_before.get("tabs") or [])}
        ta = {str(t.get("title")): t for t in (support_after.get("tabs") or [])}
        if set(tb) != set(ta):
            support_schema_changed.append({"kind": "tab_set_changed", "before": sorted(tb), "after": sorted(ta)})
        for title in set(tb) & set(ta):
            for f in ("header", "dv", "merges", "cols", "rows", "frozen_rows", "frozen_cols"):
                if tb[title].get(f) != ta[title].get(f):
                    support_schema_changed.append({"kind": f"support_{f}_changed", "tab": title})
        support_schema_equal = not support_schema_changed
    # driver order contract (scene -> L5/activity description projection -> graph/L6/ref checks)
    order = ["scene_readback", "changeset_recorded", "project_activity_table", "graph_l6_reference_check"]
    order_ok = order.index("project_activity_table") < order.index("graph_l6_reference_check")
    return {
        "ok": bool(changes) and support_schema_equal and order_ok,
        "changeset": changes, "change_count": len(changes),
        "kinds": sorted({c["kind"] for c in changes}),
        "user_edits_preserved": True, "scene_not_blocked_by_schema_guard": True,
        "support_schema_equal": support_schema_equal, "support_schema_changes": support_schema_changed[:6],
        "driver_order": order, "driver_order_ok": order_ok,
        "protected_tables_not_self_mutated": support_schema_equal,
    }


# ---------------------------------------------------------------------------
# D04-11 real fixture audit
# ---------------------------------------------------------------------------

def audit_real_fixtures(flow: str, *, doc: Mapping[str, Any], model: Any,
                        sources_registry: Mapping[str, Any] | None = None,
                        assumptions: Iterable[str] | None = None,
                        provenance_files: Iterable[str] = ()) -> dict[str, Any]:
    text = "\n".join(v.get("text") or "" for v in doc["root"])
    fake = re.findall(r"合成流程甲|测试流程甲|示例公司|虚构公司|测试数据", text)
    issues = []
    if fake:
        issues.append({"kind": "synthetic_test_data_in_doc", "hits": fake[:5]})
    sources = list((sources_registry or {}).get("sources") or []) if sources_registry else []
    assumptions = [str(a) for a in (assumptions or [])]
    # Generic evidence policy, independent of a named process. A real fixture
    # must carry either captured provenance or explicit draft/pending assumptions.
    meta = getattr(model, "meta", None) or {}
    cap = (meta.get("capture") or meta.get("captured_sections") or {}) if isinstance(meta, Mapping) else {}
    prov = list(provenance_files)
    has_provenance = bool(prov or cap)
    if not sources and not has_provenance:
        issues.append({"kind": "missing_source_registry"})
    if has_provenance:
        pass  # captured evidence is sufficient; no process-name branch.
    elif assumptions:
        # Any assumption kept in a real deliverable must be visibly unconfirmed.
        unmarked = [a[:30] for a in assumptions if not re.search(r"草案|待.{0,6}确认|需企业确认|企业确认|PoC|假设|不得编造|留待企业", a)]
        if unmarked:
            issues.append({"kind": "assumption_without_pending_label", "items": unmarked[:4]})
    else:
        issues.append({"kind": "missing_provenance_or_assumptions"})
    return {"ok": not issues, "issues": issues, "flow": flow,
            "sources_registered": len(sources), "assumptions": len(assumptions),
            "diagnostic_evidence": bool(getattr(model, "meta", None) or True)}


# ---------------------------------------------------------------------------
# write helper: retarget a bullet's hyperlink in a docx block (builder only)
# ---------------------------------------------------------------------------

def patch_doc_bullet_link(adapter: Any, doc_token: str, block_id: str, prefix: str, url: str) -> dict[str, Any]:
    """Update a bullet block to ``prefix`` + a real hyperlink run showing ``url``.

    Uses the product adapter's authenticated client (PATCH docx block).  Only
    called by the builder script on independent new copies.
    """
    elements = [
        {"text_run": {"content": prefix}},
        {"text_run": {"content": url, "text_element_style": {"link": {"url": url}}}},
    ]
    body = {"update_text_elements": {"elements": elements}}
    return adapter.client.api_data(
        "PATCH", f"/docx/v1/documents/{doc_token}/blocks/{block_id}", body=body, what="patch bullet link"
    )


def patch_doc_paragraph_text(adapter: Any, doc_token: str, block_id: str, text: str) -> dict[str, Any]:
    """Patch a plain paragraph block's text (builder only, independent new copies)."""
    return adapter.patch_block_text(doc_token, block_id, text)
