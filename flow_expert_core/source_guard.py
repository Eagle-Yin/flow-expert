"""M12 citation guard: fabricated / unregistered institutional citations and
draft parameters misrepresented as law (PRD v4.3 RULE-KB-01, TC-D13-02).

Design goals
------------
* Any ``《...》`` document title referenced in a business rule, control
  requirement, metric definition or institutional-support field must resolve
  to a *registered* source (``SourceRegistry``).  Unregistered titles are
  reported with rule id ``SRC-UNREG-001`` and never enter accepted citations.
* A numeric threshold stated as a legal/regulatory requirement is reported
  with ``SRC-LAWCLAIM-002`` unless the sentence is explicitly marked as a
  draft assumption / negation.
* Draft institutional-support section (7.2) stays ``pending_confirmation`` /
  empty until a real enterprise institution is registered; guard output is
  only a check result and never writes fabricated text into the model.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

from .knowledge import SourceRegistry, canonical_json, sha256_text

GUARD_RULES: dict[str, str] = {
    "SRC-UNREG-001": "引用了未登记的制度/文件名称（未在来源登记表注册）",
    "SRC-LAWCLAIM-002": "把草案数值参数表述为法规/法定/制度规定（来源原文不支持）",
    "SRC-NOSRC-004": "依据/来源缺少可追溯来源（无 ID/URL/哈希）",
}

_CITATION_RE = re.compile(r"《([^《》]{2,80})》(?:\s*(第[零一二三四五六七八九十百千0-9]+条(?:之[零一二三四五六七八九十]+)?))?")
_NORM_TITLE = re.compile(r"(法|办法|条例|规定|规范|准则|指引|细则|制度|通知|公告|意见|决定|规则|标准|章程)$")
_BASIS_PREFIX = re.compile(r"(依据|根据|按照|遵照|依照|遵循|符合|违反|对照|参照)\s*[:：]?\s*$")
_CLAUSE_NUM = re.compile(r"第[零一二三四五六七八九十百千0-9]+条")
_CLAUSE_RE = re.compile(r"(第[零一二三四五六七八九十百千0-9]+条)")
_LAW_WORDS = re.compile(r"(?:法规|法律|法定|行政法规|部门规章|条例|制度)(?:明确)?(?:规定|要求|标准)")
_NUM_PARAM = re.compile(r"\d[\d,，\.]*\s*(?:元|万元|%|个?工作日|天|小时|次)")
_NEGATION = re.compile(r"(不是|并非|非法律|不属于|不构成|不作为|未将|未从|不得作为|草案|假设|待确认|待企业|拟)")
_SOURCE_REF_RE = re.compile(r"依据\s*[:：]?\s*$")


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[。；;\n]", str(text or "")) if s.strip()]


def _is_negated(sentence: str) -> bool:
    return bool(_NEGATION.search(sentence))


def _snippet(text: str, start: int, end: int, pad: int = 24) -> str:
    a = max(0, start - pad)
    b = min(len(text), end + pad)
    return text[a:b].replace("\n", " ").strip()


class CitationGuard:
    """Deterministic text/model citation checker bound to a SourceRegistry."""

    def __init__(self, registry: SourceRegistry | None, *, enterprise_institutions: Iterable[Mapping[str, Any]] | None = None):
        self.registry = registry
        self.enterprise = [dict(x) for x in (enterprise_institutions or [])]

    # -- single text ------------------------------------------------------
    def check_text(self, text: Any, *, field: str = "", object_type: str = "", object_code: str = "") -> dict[str, Any]:
        if text is None:
            return {"ok": True, "issues": [], "accepted_citations": [], "fields_scanned": 0}
        if isinstance(text, (list, tuple)):
            parts = [str(x) for x in text if isinstance(x, (str, int, float))]
            body = "\n".join(parts)
        else:
            body = str(text)
        issues: list[dict[str, Any]] = []
        accepted: list[dict[str, Any]] = []
        for m in _CITATION_RE.finditer(body):
            title = m.group(1).strip()
            clause = m.group(2) or ""
            prefix = body[max(0, m.start() - 10):m.start()]
            is_normative = bool(clause) or bool(_BASIS_PREFIX.search(prefix)) or bool(_NORM_TITLE.search(title))
            if not is_normative:
                # business form / record / evidence name (not a normative source citation)
                continue
            src = self.registry.match(title) if self.registry is not None else None
            if src is None:
                # an enterprise institution explicitly registered by a business owner could match here
                ent = next((e for e in self.enterprise
                            if title in str(e.get("title") or "") or str(e.get("title") or "") in title), None)
                if ent is not None:
                    accepted.append({"source_id": ent.get("id") or ent.get("title"), "title": title,
                                     "clause": clause, "field": field, "object_type": object_type,
                                     "object_code": object_code, "registered": True, "kind": "enterprise"})
                    continue
                issues.append({
                    "rule_id": "SRC-UNREG-001", "severity": "red", "object_type": object_type,
                    "object_code": object_code, "field": field,
                    "message": f"未登记的来源引用：《{title}》{(' ' + clause) if clause else ''} 不在来源登记表中",
                    "evidence": _snippet(body, m.start(), m.end()), "unregistered_title": title, "clause": clause,
                })
            else:
                accepted.append({
                    "source_id": src.get("id"), "title": title, "clause": clause, "field": field,
                    "object_type": object_type, "object_code": object_code, "registered": True,
                    "kind": "external_source", "url": src.get("url"), "sha256": src.get("sha256"),
                })
        # law-claim rule: numeric parameter + "法规/法律规定/制度要求" in the same sentence
        offset = 0
        for sent in _sentences(body):
            idx = body.find(sent, offset)
            offset = (idx + len(sent)) if idx >= 0 else offset
            if _is_negated(sent):
                continue
            if (_LAW_WORDS.search(sent) or _CLAUSE_NUM.search(sent)) and _NUM_PARAM.search(sent):
                issues.append({
                    "rule_id": "SRC-LAWCLAIM-002", "severity": "red", "object_type": object_type,
                    "object_code": object_code, "field": field,
                    "message": "数值参数被表述为法规/法定/制度规定，而已登记来源原文不支持该具体阈值",
                    "evidence": sent[:180],
                })
        # bare "依据：" without any citation/source id is unsourced
        if re.search(r"依据\s*[:：]\s*(?:$|[，,。；;])", body):
            issues.append({
                "rule_id": "SRC-NOSRC-004", "severity": "red", "object_type": object_type,
                "object_code": object_code, "field": field,
                "message": "出现「依据：」但未给出任何已登记来源", "evidence": body[:120],
            })
        return {"ok": not issues, "issues": issues, "accepted_citations": accepted,
                "fields_scanned": 1 if body.strip() else 0}

    # -- model-wide scan --------------------------------------------------
    @staticmethod
    def _as_mapping(model: Any) -> dict[str, Any]:
        if isinstance(model, Mapping):
            return dict(model)
        if hasattr(model, "to_dict"):
            try:
                return dict(model.to_dict())
            except Exception:  # noqa: BLE001
                pass
        if hasattr(model, "raw") and isinstance(getattr(model, "raw"), Mapping):
            return dict(getattr(model, "raw"))
        return {}

    def _supports(self, text: Any, *, object_type: str, object_code: str, field: str) -> Iterable[dict[str, Any]]:
        if text is None or text == "" or text == []:
            return []
        res = self.check_text(text, field=field, object_type=object_type, object_code=object_code)
        return [dict(res, _single=True)]

    def check_model(self, model: Any) -> dict[str, Any]:
        data = self._as_mapping(model)
        issues: list[dict[str, Any]] = []
        accepted: list[dict[str, Any]] = []
        fields_scanned = 0

        def scan(text: Any, *, object_type: str, object_code: str, field: str) -> None:
            nonlocal fields_scanned
            res = self.check_text(text, field=field, object_type=object_type, object_code=object_code)
            fields_scanned += res["fields_scanned"]
            issues.extend(res["issues"])
            accepted.extend(res["accepted_citations"])

        for rule in data.get("business_rules") or []:
            if not isinstance(rule, Mapping):
                continue
            code = str(rule.get("rule_no") or rule.get("code") or rule.get("id") or "")
            for key in ("name", "description", "rule_desc", "rule_text", "basis", "依据"):
                if key in rule:
                    scan(rule.get(key), object_type="business_rule", object_code=code, field=f"business_rules.{key}")
        for kcp in data.get("kcps") or []:
            if not isinstance(kcp, Mapping):
                continue
            code = str(kcp.get("id") or kcp.get("kcp_no") or kcp.get("code") or "")
            for key in ("risk", "control_objective", "control_requirements", "control_requirement_text",
                        "control_measures", "control_measure_text", "evidence", "basis"):
                if key in kcp:
                    scan(kcp.get(key), object_type="kcp", object_code=code, field=f"kcps.{key}")
        for ppi in data.get("ppis") or []:
            if not isinstance(ppi, Mapping):
                continue
            code = str(ppi.get("id") or ppi.get("code") or "")
            for key in ("definition", "formula", "purpose", "target", "notes", "basis"):
                if key in ppi:
                    scan(ppi.get(key), object_type="ppi", object_code=code, field=f"ppis.{key}")
        for metric in data.get("metrics") or []:
            if not isinstance(metric, Mapping):
                continue
            code = str(metric.get("metric_id") or metric.get("code") or metric.get("id") or "")
            for key in ("definition", "formula", "purpose", "target", "scope", "notes"):
                if key in metric:
                    scan(metric.get(key), object_type="metric", object_code=code, field=f"metrics.{key}")
        for act in data.get("activities") or []:
            if not isinstance(act, Mapping):
                continue
            code = str(act.get("code") or act.get("id") or "")
            for key in ("description", "trigger", "completion_criteria", "actions", "decision_conditions", "basis"):
                if key in act:
                    scan(act.get(key), object_type="activity", object_code=code, field=f"activities.{key}")
        for idx, item in enumerate(data.get("assumptions_pending_confirmation") or []):
            scan(item, object_type="assumption", object_code=f"assumption-{idx + 1}",
                 field=f"assumptions_pending_confirmation[{idx}]")
        for key in ("institutional_support", "institution_support", "institutional_basis", "section_7_2"):
            if key in data:
                scan(data.get(key), object_type="institutional_support", object_code="7.2", field=key)

        # dedupe issues by rule+object+field+evidence
        seen: set[str] = set()
        uniq: list[dict[str, Any]] = []
        for it in issues:
            k = canonical_json([it["rule_id"], it["object_type"], it["object_code"], it["field"], it.get("evidence")])
            if k in seen:
                continue
            seen.add(k)
            uniq.append(it)
        support = self.institutional_support_state(data, uniq)
        red = [i for i in uniq if i.get("severity") == "red"]
        report = {
            "ok": not uniq,
            "status": "pass" if not uniq else "needs_review",
            "rules": dict(GUARD_RULES),
            "fields_scanned": fields_scanned,
            "issue_count": len(uniq),
            "red_count": len(red),
            "rule_ids_hit": sorted({i["rule_id"] for i in uniq}),
            "issues": uniq,
            "accepted_citations": accepted,
            "accepted_count": len(accepted),
            "institutional_support": support["institutional_support"],
            "section_7_2": support["section_7_2"],
            "model_sha256": sha256_text(canonical_json(data)),
        }
        return report

    def institutional_support_state(self, data: Mapping[str, Any], issues: list[dict[str, Any]]) -> dict[str, Any]:
        """7.2 institutional support never gets auto-filled from unverified text."""
        raw = None
        for key in ("institutional_support", "institution_support", "institutional_basis", "section_7_2"):
            if key in data and data.get(key):
                raw = data.get(key)
                break
        related = [i for i in issues if i.get("object_type") == "institutional_support"]
        if raw:
            text = json.dumps(raw, ensure_ascii=False) if not isinstance(raw, str) else raw
            # only a registered enterprise institution reference may fill 7.2
            reg = self.check_text(text, field="section_7_2", object_type="institutional_support", object_code="7.2")
            ent_ok = any(c.get("kind") == "enterprise" for c in reg["accepted_citations"]) and not reg["issues"]
            if ent_ok:
                state = {"title": "制度支撑（7.2）", "status": "registered", "filled": True,
                         "value": text[:400], "auto_filled_from_unregistered": False}
            else:
                state = {"title": "制度支撑（7.2）", "status": "pending_confirmation", "filled": False,
                         "value": None, "rejected_value_excerpt": text[:120],
                         "auto_filled_from_unregistered": False}
        else:
            state = {"title": "制度支撑（7.2）", "status": "pending_confirmation", "filled": False,
                     "value": None, "auto_filled_from_unregistered": False}
        state["rejected_issues"] = len(related)
        return {"institutional_support": state, "section_7_2": dict(state)}


def check_model_citations(model: Any, registry: SourceRegistry | None, *,
                          enterprise_institutions: Iterable[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    return CitationGuard(registry, enterprise_institutions=enterprise_institutions).check_model(model)


def check_text_citations(text: Any, registry: SourceRegistry | None) -> dict[str, Any]:
    return CitationGuard(registry).check_text(text)


def legitimate_citation_sample(registry: SourceRegistry) -> dict[str, Any]:
    """Reference statement citing registered sources with clause numbers (must pass)."""
    adopted = registry.citations()
    if adopted:
        first = adopted[0]
        clause = ""
        src = registry.by_id(first["source_id"]) or {}
        locs = src.get("key_locations") or []
        if locs:
            clause = str(locs[0])
        text = f"依据《{first['title']}》{clause}，并结合 {first['source_id']} 登记原文确定控制原则。"
    else:
        text = "依据已登记来源确定控制原则。"
    res = check_text_citations(text, registry)
    return {"text": text, "ok": res["ok"], "issues": res["issues"],
            "accepted_citations": res["accepted_citations"]}
