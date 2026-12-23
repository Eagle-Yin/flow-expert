"""Role responsibility / authorization / rename-cascade operations (PRD v4.3 D07).

Pure in-memory helpers on FlowModel instances (no file or network I/O):

* ``check_role_columns``: deterministic structural check for Q-SJ-01 — the
  three role columns (duties / positions / authorization_rules) must exist,
  be non-empty and not placeholders.  No business wordlists; semantic quality
  is left to human/model review.
* ``analyze_role_responsibilities``: deterministic ADVISORY extraction for
  R-CONTENT-005 (which authorization elements are textually evidenced and
  whether duty text contains operation-step wording).  It never acts as a hard
  gate; R-CONTENT-005 is MANUAL/MODEL in the canonical registry.
* ``check_role_duties``: duties describe accountability/outcome (not UI steps),
  contain responsibility objects, do not conflict with SOD authorization rules,
  positions are present and match role identity.
* ``check_authorization``: every role's authorization rules cover grant /
  change / revoke; optional flow-specific safety checks (avoidance & separation
  & draft amount labels) for the expense flow.
* ``rename_role``: full-model cascade of a role rename with a machine-checkable
  audit (every string field == baseline.replace(old, new), nothing else).
* ``add_role`` / ``delete_role`` / ``cascade_delete_role``: collision and
  dangling-reference handling that never silently merges or drops references;
  unresolved cases return ``needs_review`` with the exact referencing objects.
* ``sod_check``: policy-driven adjacent same-role + incompatible-duty check with
  an explicit exemption whitelist that records its basis (no exemption => red).

All functions return plain dicts so handlers/tests can cite them as evidence.
"""
from __future__ import annotations

import copy
import dataclasses
import re
from typing import Any, Iterable, Mapping

UI_ACTION_RE = re.compile(
    r"点击|鼠标|双击|登录系统|打开.{0,6}(页面|菜单|窗口|系统)|在.{0,8}系统中?(新建|填写|输入|上传|点击|选择)"
)
ACCOUNTABILITY_RE = re.compile(
    r"负责|承担|责任|监督|统筹|审核|审批|复核|支付|付款|记账|归档|办理|执行|核算|把关|维护|管理|协调|出具|"
    r"确认|配合|提供|反馈|核对|接收|协助|遵守|跟踪|分派|更新|如实|落实|编制|分析|评价|检查"
)
# generic responsibility-object groups a caller may require across a role table
ROLE_THEME_GROUPS: dict[str, str] = {
    "真实性": r"真实性",
    "合规性": r"合规",
    "审批": r"审批",
    "支付": r"支付|付款",
    "记账归档": r"记账.*归档|归档.*记账|记账|归档",
}
NEGATION_RE = re.compile(r"不得|禁止|不承担|不兼任|不代行|不代替|无权|免于|不得以|未经批准|不得自行|暂停|停止|阻止|拒绝|报告|上报|移交")
CLAUSE_SPLIT_RE = re.compile(r"[。；;\n]+")

# Exact-value placeholders (format, not business content).  Kept generic and
# shared by the deterministic Q-SJ-01 checker and the document-level checker.
PLACEHOLDER_VALUES: frozenset[str] = frozenset({
    "无", "暂无", "无内容", "略", "待补充", "待补", "待定", "待确认", "待填写",
    "待澄清", "占位", "占位内容", "未填写", "未明确", "TODO", "TBD", "N/A", "NA",
    "/", "—", "-", "……", "...",
})

# Generic authorization lifecycle element families for the R-CONTENT-005
# advisory analyzer (normative element names, not process/business words).
AUTH_ELEMENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "授予依据": re.compile(
        r"依据|根据|按照|依照|遵照|按[^，。；\n]{0,16}(?:制度|办法|规定|规则|规范|流程|授权)"
    ),
    "授予对象": re.compile(r"岗位|职位|个人|人员|任职者|在岗|经办人|责任人|岗/人|人岗"),
    "岗人变化调整": re.compile(
        r"变化|变动|异动|调整|变更|调岗|转岗|离岗|离职|上岗|任职变动|人变|岗变|随岗|随人|岗/人|人/岗"
    ),
    "撤销授权": re.compile(r"撤销|收回|取消|解除|终止|失效|注销"),
}
_PENDING_AUTHORIZATION_RE = re.compile(
    r"待澄清|待确认|待企业确认|草案|PoC|按企业相关授权管理制度执行"
)


def is_placeholder_value(value: Any) -> bool:
    """True for empty/whitespace-only values and exact generic placeholders."""
    normalized = re.sub(r"\s+", "", str(value if value is not None else ""))
    return not normalized or normalized in PLACEHOLDER_VALUES


def _raw_role_values(r: Any, attr: str) -> list[str]:
    if isinstance(r, Mapping):
        raw = r.get(attr)
    else:
        raw = getattr(r, attr, None)
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    return [str(x) for x in raw]


ROLE_COLUMN_FIELDS: tuple[tuple[str, str], ...] = (
    ("duties", "职责描述"),
    ("positions", "可授权岗位/职位"),
    ("authorization_rules", "授权规则"),
)


def check_role_columns(model: Any) -> dict[str, Any]:
    """Q-SJ-01: each role has non-empty, non-placeholder duties/positions/auth.

    Pure structure/placeholder check.  It intentionally does NOT judge whether
    duties describe "why responsible" rather than steps, nor whether
    authorization wording is legally/professionally adequate (R-CONTENT-005 is
    MANUAL/MODEL).
    """
    issues: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for r in getattr(model, "roles", []) or []:
        rid, rcode = _role_refs(r)
        name = _role_name(r)
        row: dict[str, Any] = {"role": name, "role_id": rid, "role_code": rcode, "fields": {}}
        for attr, label in ROLE_COLUMN_FIELDS:
            raw_values = _raw_role_values(r, attr)
            substantive = [v for v in raw_values if not is_placeholder_value(v)]
            placeholder_items = [v for v in raw_values if str(v).strip() and is_placeholder_value(v)]
            row["fields"][attr] = {"nonempty": bool(substantive), "count": len(substantive)}
            if not substantive:
                kind = "placeholder" if placeholder_items else "empty"
                issues.append({
                    "rule_id": "Q-SJ-01", "kind": f"{kind}_{attr}", "category": kind,
                    "role": name, "role_id": rid, "role_code": rcode,
                    "field": attr, "column": label,
                    "message": f"角色『{name}』的{label}列（{attr}）为空或占位内容（三列缺一不可）",
                })
            elif placeholder_items:
                issues.append({
                    "rule_id": "Q-SJ-01", "kind": f"placeholder_entry_{attr}", "category": "placeholder",
                    "role": name, "role_id": rid, "role_code": rcode,
                    "field": attr, "column": label,
                    "message": f"角色『{name}』的{label}列（{attr}）包含占位内容，须填写实质说明",
                })
        rows.append(row)
    return {"ok": not issues, "rule_id": "Q-SJ-01", "issues": issues,
            "issue_count": len(issues), "roles": len(getattr(model, "roles", []) or []),
            "rows": rows}


def analyze_role_responsibilities(model: Any) -> dict[str, Any]:
    """R-CONTENT-005 ADVISORY analyzer (never a hard gate).

    Extracts objective textual evidence for the four normative authorization
    elements and scans duty text for generic UI/operation-step wording.  The
    judgments "职责写的是为什么事负责而不是操作步骤" and "授权规则专业/合规"
    remain MANUAL/MODEL; the advisory is meant for authoring hints and review
    suggestions, not for QualityGuard errors.
    """
    advisories: list[dict[str, Any]] = []
    per_role: dict[str, dict[str, Any]] = {}
    for r in getattr(model, "roles", []) or []:
        name = _role_name(r)
        duties = _raw_role_values(r, "duties")
        auth = _raw_role_values(r, "authorization_rules")
        duty_text = "\n".join(duties)
        auth_text = "\n".join(auth)
        step_hits = sorted({m.group(0) for m in UI_ACTION_RE.finditer(duty_text)})
        elements = {key: bool(rx.search(auth_text)) for key, rx in AUTH_ELEMENT_PATTERNS.items()}
        missing = [k for k, v in elements.items() if not v]
        pending = bool(_PENDING_AUTHORIZATION_RE.search(auth_text))
        role_adv: list[dict[str, Any]] = []
        if step_hits:
            role_adv.append({
                "rule_id": "R-CONTENT-005", "kind": "duty_mentions_operation_step",
                "severity": "advisory", "role": name, "hits": step_hits[:5],
                "message": f"角色『{name}』职责描述出现操作步骤式措辞（建议改为说明为什么事负责；人工/模型评审）",
            })
        if auth_text.strip() and missing and not pending:
            role_adv.append({
                "rule_id": "R-CONTENT-005", "kind": "authorization_element_not_evidenced",
                "severity": "advisory", "role": name, "missing_elements": missing,
                "message": f"角色『{name}』授权规则未检出要素 {missing} 的文本证据（提示；语义由人工/模型评审）",
            })
        per_role[name] = {
            "duties": duties, "authorization_rules": auth,
            "elements": elements, "missing_elements": missing,
            "operation_step_hits": step_hits[:5], "pending_exception": pending,
        }
        advisories.extend(role_adv)
    return {"rule_id": "R-CONTENT-005", "advisory_only": True, "gate_effect": "none",
            "semantic_owner": "MANUAL/MODEL", "ok": not advisories,
            "advisories": advisories, "advisory_count": len(advisories),
            "roles": len(getattr(model, "roles", []) or []), "per_role": per_role}


# ---------------------------------------------------------------------------
# roles
# ---------------------------------------------------------------------------

def _role_name(r: Any) -> str:
    return str(getattr(r, "name", r.get("name", "")) if isinstance(r, Mapping) else getattr(r, "name", ""))


def _role_duties(r: Any) -> list[str]:
    v = r.get("duties") if isinstance(r, Mapping) else getattr(r, "duties", [])
    return [str(x) for x in (v or []) if str(x).strip()]


def _role_auth(r: Any) -> list[str]:
    v = r.get("authorization_rules") if isinstance(r, Mapping) else getattr(r, "authorization_rules", [])
    return [str(x) for x in (v or []) if str(x).strip()]


def _role_positions(r: Any) -> list[str]:
    v = r.get("positions") if isinstance(r, Mapping) else getattr(r, "positions", [])
    return [str(x) for x in (v or []) if str(x).strip()]


def _role_refs(r: Any) -> tuple[str, str]:
    if isinstance(r, Mapping):
        return str(r.get("id") or ""), str(r.get("code") or r.get("name") or "")
    return str(getattr(r, "id", "") or ""), str(getattr(r, "code", "") or getattr(r, "name", "") or "")


def _positive_clauses(rule: str) -> list[str]:
    """Return clauses that are affirmative (negated clauses are dropped)."""
    out = []
    for clause in CLAUSE_SPLIT_RE.split(str(rule or "")):
        c = clause.strip()
        if c and not NEGATION_RE.search(c):
            out.append(c)
    return out


def check_role_duties(model: Any, *, flow: str | None = None, policy: Any = None,
                      themes: Mapping[str, str] | None = None) -> dict[str, Any]:
    """D07-02: duties are accountability statements, not UI steps; no SOD conflict."""
    issues: list[dict[str, Any]] = []
    per_role: dict[str, dict[str, Any]] = {}
    sod_rules = list(getattr(policy, "sod_incompatible", []) or []) if policy is not None else []
    all_duty_text: list[str] = []
    for r in model.roles:
        name = _role_name(r)
        duties = _role_duties(r)
        positions = _role_positions(r)
        auth = _role_auth(r)
        duty_text = "\n".join(duties)
        auth_text = "\n".join(auth)
        all_duty_text.append(duty_text)
        role_issues: list[dict[str, Any]] = []
        if not name.strip():
            role_issues.append({"kind": "empty_role_name"})
        if not duties:
            role_issues.append({"kind": "empty_duties"})
        if not positions:
            role_issues.append({"kind": "empty_positions"})
        if not auth:
            role_issues.append({"kind": "empty_authorization"})
        if UI_ACTION_RE.search(duty_text):
            role_issues.append({"kind": "ui_operation_in_duties",
                                "hits": UI_ACTION_RE.findall(duty_text)[:3]})
        if duties and not ACCOUNTABILITY_RE.search(duty_text):
            role_issues.append({"kind": "missing_accountability_statement"})
        # blank/duplicate positions
        if any(not p.strip() for p in positions):
            role_issues.append({"kind": "blank_position"})
        if len(positions) != len(set(positions)):
            role_issues.append({"kind": "duplicate_position"})
        # duty <-> authorization conflict (positive duties only)
        for rule in sod_rules:
            if str(rule.get("role", "")).strip() != name:
                continue
            kws = [str(k) for k in (rule.get("duty_keywords") or [])]
            for clause in _positive_clauses(duty_text):
                hit = [k for k in kws if k in clause]
                # ignore clauses that explicitly say "不..." inside nested wording
                if hit and not re.search(r"(不得|禁止|不兼任|不承担|不负责)", clause):
                    role_issues.append({"kind": "duty_authorization_conflict", "role": name,
                                        "keyword": hit[0], "clause": clause[:60]})
        # duties vs authorization consistency: role should not hold an explicit
        # positive authorization for a SOD-forbidden keyword (e.g. cashier审核)
        for rule in sod_rules:
            if str(rule.get("role", "")).strip() != name:
                continue
            kws = [str(k) for k in (rule.get("duty_keywords") or [])]
            for clause in _positive_clauses(auth_text):
                hit = [k for k in kws if k in clause and re.search(k + r"(权限|职责|工作|岗)", clause)]
                if hit:
                    role_issues.append({"kind": "authorization_grants_forbidden_duty",
                                        "role": name, "keyword": hit[0], "clause": clause[:60]})
        per_role[name] = {"issues": role_issues, "duty_count": len(duties), "auth_count": len(auth),
                          "position_count": len(positions)}
        for it in role_issues:
            issues.append({"role": name, **it})

    # theme coverage (expense) / general accountability objects (employee)
    theme_defs = dict(themes or {})
    themes_covered: dict[str, list[str]] = {}
    union = "\n".join(all_duty_text)
    if theme_defs:
        for key, pat in theme_defs.items():
            rx = re.compile(pat)
            themes_covered[key] = [_role_name(r) for r in model.roles if rx.search("\n".join(_role_duties(r)))]
            if not themes_covered[key]:
                issues.append({"role": "*", "kind": "missing_responsibility_object", "theme": key})
    else:
        # all roles individually carry an accountability statement; overall
        # duties cover at least approval/handling/records style objects.
        for r in model.roles:
            names = [x for x in _role_duties(r)]
            themes_covered[_role_name(r)] = sorted({m.group(0) for n in names for m in ACCOUNTABILITY_RE.finditer(n)})
            if not themes_covered[_role_name(r)]:
                issues.append({"role": _role_name(r), "kind": "missing_accountability_object"})
    return {"ok": not issues, "issues": issues, "issue_count": len(issues),
            "roles": len(model.roles), "per_role": per_role, "themes_covered": themes_covered}


def check_authorization(model: Any, *, flow: str | None = None, policy: Any = None,
                        safety_cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """D07-03: each role's authorization covers grant / change / revoke (+ safety)."""
    issues: list[dict[str, Any]] = []
    per_role: dict[str, dict[str, Any]] = {}
    grant_re = re.compile(r"授予|授权")
    change_re = re.compile(r"变更|调整")
    revoke_re = re.compile(r"撤销|收回|取消")
    for r in model.roles:
        name = _role_name(r)
        rules = _role_auth(r)
        joined = "\n".join(rules)
        flags = {
            "grant": bool(grant_re.search(joined)),
            "change": bool(change_re.search(joined)),
            "revoke": bool(revoke_re.search(joined)),
            "nonempty": bool(rules),
        }
        per_role[name] = flags
        for k in ("grant", "change", "revoke"):
            if not flags[k]:
                issues.append({"role": name, "kind": f"missing_{k}", "rules": joined[:80]})
    safety: dict[str, Any] = {}
    cfg = dict(safety_cfg or {})
    if cfg or getattr(policy, "sod_incompatible", None):
        by_name = {_role_name(r): r for r in model.roles}
        def _text(rn: str) -> str:
            r = by_name.get(rn)
            return "\n".join(_role_duties(r) + _role_auth(r)) if r is not None else ""
        # avoidance: keyword count across roles (caller supplies keyword/minimum)
        avoid_kw = str(cfg.get("avoidance_keyword") or "")
        avoid: dict[str, Any] = {"keyword": avoid_kw}
        if avoid_kw:
            roles_with = [rn for rn in by_name if avoid_kw in _text(rn)]
            need = int(cfg.get("avoidance_min_roles") or 1)
            avoid.update({"roles_with_keyword": roles_with, "count": len(roles_with), "required_min": need})
            if len(roles_with) < need:
                issues.append({"role": "*", "kind": "missing_avoidance_rule", "count": len(roles_with), "required": need})
        # separation: policy-driven SOD rules: the constrained role must carry a
        # negated exclusion covering its incompatible duty keywords.
        separation: dict[str, Any] = {}
        for rule in getattr(policy, "sod_incompatible", []) or []:
            rn = str(rule.get("role", "")).strip()
            if not rn or rn not in by_name:
                continue
            kws = [str(k) for k in (rule.get("duty_keywords") or [])]
            text = _text(rn)
            if not kws:
                continue
            pat = r"(不得|禁止|不)[^。；]{0,16}(兼任|承担|负责|从事)[^。；]{0,24}(" + "|".join(re.escape(k) for k in kws) + r")"
            neg_ok = bool(re.search(pat, text))
            separation[rn] = {"negated_exclusion": neg_ok, "keywords": kws}
            if not neg_ok:
                issues.append({"role": rn, "kind": "missing_soD_separation_text"})
        # optional caller-declared roles that must state a negation keyword
        for rn, must in (cfg.get("separation_roles") or {}).items():
            text = _text(str(rn))
            ok = bool(text) and all(str(m) in text for m in ([must] if isinstance(must, str) else list(must)))
            separation.setdefault(str(rn), {})["must_contain"] = must
            separation[str(rn)]["present"] = ok
            if str(rn) in by_name and not ok:
                issues.append({"role": str(rn), "kind": "missing_separation_rule"})
        cashier_negative = all(v.get("negated_exclusion") for v in separation.values() if isinstance(v, dict) and "negated_exclusion" in v)
        reviewer_sep = cashier_negative
        draft_amounts: dict[str, list[dict[str, Any]]] = {}
        all_text_fields = []
        for r in model.roles:
            all_text_fields.append(("role:" + _role_name(r), "\n".join(_role_auth(r))))
        for k in getattr(model, "kcps", []) or []:
            all_text_fields.append(("kcp:" + str(getattr(k, "code", "")), "\n".join([str(getattr(k, "control_requirement_text", "") or ""), str(getattr(k, "risk", "") or "")])))
        for b in getattr(model, "business_rules", []) or []:
            all_text_fields.append(("br:" + str(getattr(b, "code", "")), str(getattr(b, "description", "") or "")))
        amt_pat = str(cfg.get("draft_amount_pattern") or r"\d{2},\d{3}(?:\.\d+)?")
        draft_re = re.compile(str(cfg.get("draft_markers") or r"草案|待.{0,4}确认|PoC|以企业|以公司|为准"))
        for label, text in all_text_fields:
            for m in re.finditer(amt_pat, text):
                ctx = text[max(0, m.start() - 30): m.end() + 30]
                field_marked = bool(draft_re.search(text))
                draft_amounts.setdefault(label, []).append({"context": ctx, "marked_draft": field_marked})
        # Role authorization rules and business rules must carry a draft/pending
        # marker; KCP control text may restate the amount and is reported only.
        unmarked = [{"field": k, **it} for k, items in draft_amounts.items() if not k.startswith("kcp:")
                    for it in items if not it["marked_draft"]]
        kcp_amount_mentions = {k: v for k, v in draft_amounts.items() if k.startswith("kcp:")}
        if unmarked:
            issues.append({"role": "*", "kind": "amount_not_marked_draft", "items": unmarked[:4]})
        safety = {"avoidance": avoid, "separation": separation, "policy_negations_ok": cashier_negative,
                  "draft_amounts": draft_amounts,
                  "kcp_amount_mentions": kcp_amount_mentions,
                  "unmarked_amounts": unmarked[:4], "policy_sod_rules": len(getattr(policy, "sod_incompatible", []) or []) if policy is not None else None}
    return {"ok": not issues, "issues": issues, "issue_count": len(issues),
            "roles": len(model.roles), "per_role": per_role, "safety": safety}


# ---------------------------------------------------------------------------
# generic object-graph cascade (rename / scan)
# ---------------------------------------------------------------------------

def _is_dataclass_obj(x: Any) -> bool:
    return dataclasses.is_dataclass(x) and not isinstance(x, type)


def cascade_replace(obj: Any, old: str, new: str, path: str = "", changes: list[dict[str, Any]] | None = None,
                    *, protect_new: bool = False) -> Any:
    """Deep-copy ``obj`` replacing every occurrence of ``old`` with ``new`` in strings."""
    changes = changes if changes is not None else []
    if isinstance(obj, str):
        if old and old in obj:
            if protect_new and new and new != old:
                sentinel = "\x00__NEW__\x00"
                protected = obj.replace(new, sentinel)
                if old in protected:
                    replaced = protected.replace(old, new).replace(sentinel, new)
                    # count only replacements outside already-new occurrences
                    cnt = protected.count(old)
                    changes.append({"path": path, "before": obj, "after": replaced, "count": cnt})
                    return replaced
                return obj
            changes.append({"path": path, "before": obj, "after": obj.replace(old, new), "count": obj.count(old)})
            return obj.replace(old, new)
        return obj
    if _is_dataclass_obj(obj):
        kwargs = {}
        for f in dataclasses.fields(obj):
            kwargs[f.name] = cascade_replace(getattr(obj, f.name), old, new, f"{path}.{f.name}" if path else f.name, changes,
                                             protect_new=protect_new)
        try:
            return type(obj)(**kwargs)
        except Exception:
            clone = copy.deepcopy(obj)
            for k, v in kwargs.items():
                try:
                    setattr(clone, k, v)
                except Exception:
                    pass
            return clone
    if isinstance(obj, list):
        return [cascade_replace(x, old, new, f"{path}[{i}]", changes, protect_new=protect_new) for i, x in enumerate(obj)]
    if isinstance(obj, tuple):
        return tuple(cascade_replace(x, old, new, f"{path}[{i}]", changes, protect_new=protect_new) for i, x in enumerate(obj))
    if isinstance(obj, dict):
        return {k: cascade_replace(v, old, new, f"{path}.{k}", changes, protect_new=protect_new) for k, v in obj.items()}
    return obj


def scan_obj_strings(obj: Any, needle: str, path: str = "", out: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Find every string field containing ``needle`` (paths + preview)."""
    out = out if out is not None else []
    if not needle:
        return out
    if isinstance(obj, str):
        if needle in obj:
            out.append({"path": path, "count": obj.count(needle), "preview": obj[:120]})
        return out
    if _is_dataclass_obj(obj):
        for f in dataclasses.fields(obj):
            scan_obj_strings(getattr(obj, f.name), needle, f"{path}.{f.name}" if path else f.name, out)
        return out
    if isinstance(obj, (list, tuple)):
        for i, x in enumerate(obj):
            scan_obj_strings(x, needle, f"{path}[{i}]", out)
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            scan_obj_strings(v, needle, f"{path}.{k}", out)
        return out
    return out


def rename_role(model: Any, old_name: str, new_name: str) -> dict[str, Any]:
    """Renames a role across every model text field (activities, L6, scene, KPI, graph)."""
    if not old_name or not new_name:
        return {"ok": False, "reason": "empty_name", "model": model, "audit": {}}
    names = [_role_name(r) for r in model.roles]
    if old_name not in names:
        if new_name in names:
            return {"ok": False, "reason": "no_change", "model": model,
                    "audit": {"old": old_name, "new": new_name, "changed_fields": 0,
                              "replacements_total": 0, "changes": [], "old_name_residue": [],
                              "old_name_residue_count": 0, "already_renamed": True}}
        return {"ok": False, "reason": "role_not_found", "model": model, "audit": {"roles": names}}
    if new_name != old_name and new_name in names:
        return {"ok": False, "reason": "ROLE_NAME_COLLISION", "needs_review": True, "model": model,
                "audit": {"conflict_role": new_name, "message": f"角色重名碰撞：目标名『{new_name}』已存在，拒绝静默合并/重复创建"}}
    changes: list[dict[str, Any]] = []
    new_model = cascade_replace(model, old_name, new_name, "", changes)
    residue = scan_obj_strings(new_model, old_name)
    return {
        "ok": not residue and bool(changes),
        "reason": "ok" if changes and not residue else ("no_change" if not changes else "residue"),
        "model": new_model,
        "audit": {
            "old": old_name, "new": new_name,
            "changed_fields": len(changes),
            "replacements_total": sum(c["count"] for c in changes),
            "changes": [{"path": c["path"], "count": c["count"], "before_preview": c["before"][:90], "after_preview": c["after"][:90]} for c in changes],
            "old_name_residue": residue[:5],
            "old_name_residue_count": len(residue),
        },
    }


# ---------------------------------------------------------------------------
# collision / delete / merge (never silent)
# ---------------------------------------------------------------------------

def _new_audit(action: str, reason: str, **extra: Any) -> dict[str, Any]:
    return {"action": action, "reason": reason, "silent": False, **extra}


def add_role(model: Any, role: Any = None, *, name: str | None = None, code: str | None = None,
             duties: list[str] | None = None, positions: list[str] | None = None,
             authorization_rules: list[str] | None = None) -> dict[str, Any]:
    """Add a role; name/code collisions return NeedsReview without mutating the model."""
    from .model import Role  # lazy import

    if role is None:
        role = Role(id="", code=code or "", name=name or "", duties=list(duties or []),
                    positions=list(positions or []), authorization_rules=list(authorization_rules or []))
    rname = _role_name(role)
    rcode = str(getattr(role, "code", "") or "")
    existing_names = [_role_name(r) for r in model.roles]
    existing_codes = [str(getattr(r, "code", "") or "") for r in model.roles]
    conflicts = []
    if rname in existing_names:
        conflicts.append({"kind": "name_collision", "value": rname})
    if rcode and rcode in existing_codes:
        conflicts.append({"kind": "code_collision", "value": rcode})
    if conflicts:
        return {"ok": False, "status": "needs_review", "conflicts": conflicts,
                "needs_review": [{"kind": "ROLE_COLLISION", "conflicts": conflicts,
                                  "message": f"角色『{rname or rcode}』与现有角色冲突，拒绝静默合并/重复创建"}],
                "model": model, "audit": _new_audit("add_role", "ROLE_COLLISION", conflicts=conflicts,
                                                    existing_role_names=existing_names)}
    new_model = copy.deepcopy(model)
    new_model.roles.append(role)
    return {"ok": True, "status": "added", "conflicts": [], "needs_review": [],
            "model": new_model, "audit": _new_audit("add_role", "added", role=rname, code=rcode)}


def delete_role_references(model: Any, role: Any) -> dict[str, list[dict[str, Any]]]:
    """Enumerate every reference to a role across activities/L6/KCP/PPI/metrics/scenes."""
    rid = str(getattr(role, "id", "") or "")
    rname = _role_name(role)
    refs: dict[str, list[dict[str, Any]]] = {"activities": [], "l6": [], "kcps": [], "ppis": [],
                                             "metrics": [], "scenes": [], "scene_columns": [],
                                             "flow_nodes": []}
    for a in getattr(model, "activities", []) or []:
        if rid and rid in (getattr(a, "role_refs", []) or []):
            refs["activities"].append({"code": a.code, "name": a.name, "role_text": a.role_text})
        elif rname and rname in str(getattr(a, "role_text", "") or ""):
            refs["activities"].append({"code": a.code, "name": a.name, "role_text": a.role_text})
    for t in getattr(model, "l6_tasks", []) or []:
        hit = (rid and (getattr(t, "responsible_role_ref", None) == rid or rid in (getattr(t, "notify_role_refs", []) or []))) \
            or (rname and (rname in str(getattr(t, "responsible_role_text", "") or "") or rname in str(getattr(t, "notify_role_text", "") or "")))
        if hit:
            refs["l6"].append({"code": t.code, "responsible_role": t.responsible_role_text, "notify_role": t.notify_role_text})
    for k in getattr(model, "kcps", []) or []:
        if (rid and getattr(k, "owner_role_ref", None) == rid) or (rname and rname in str(getattr(k, "owner_role_text", "") or "")):
            refs["kcps"].append({"code": k.code, "owner_role": k.owner_role_text})
    for p in getattr(model, "ppis", []) or []:
        if rname and rname in str(getattr(p, "responsible_role", "") or ""):
            refs["ppis"].append({"code": p.code, "responsible_role": getattr(p, "responsible_role", "")})
    for m in getattr(model, "metrics", []) or []:
        if (rid and getattr(m, "responsible_role_ref", None) == rid) or (rname and rname in str(getattr(m, "responsible_role_text", "") or "")):
            refs["metrics"].append({"code": m.code, "responsible_role": m.responsible_role_text})
    for s in getattr(model, "scenes", []) or []:
        ra = getattr(s, "role_assignments", None)
        if rname and (rname in str(ra or "")):
            refs["scenes"].append({"code": s.code, "name": s.name, "role_assignments": ra})
    for c in getattr(model, "scene_columns", []) or []:
        if rname and rname in str(getattr(c, "role_text", "") or ""):
            refs["scene_columns"].append({"code": c.code, "role_text": c.role_text})
    for n in getattr(model, "flow_nodes", []) or []:
        if rname and (rname in str(getattr(n, "role", "") or "") or rname in str(getattr(n, "lane", "") or "")):
            refs["flow_nodes"].append({"id": getattr(n, "id", ""), "name": getattr(n, "name", "") or getattr(n, "label", ""), "role": getattr(n, "role", None), "lane": getattr(n, "lane", None)})
    return {k: v for k, v in refs.items() if v}


def delete_role(model: Any, role_ref: str, *, cascade: bool = False) -> dict[str, Any]:
    """Delete/replace a role: refuses to leave silent dangling refs.

    With ``cascade=False`` any reference yields ``needs_review`` with the full
    reference list and the model is returned unchanged (user data preserved).
    With ``cascade=True`` the role is removed from all reference lists/texts and
    the caller must re-run QualityGuard to confirm the cascade is consistent.
    """
    role = next((r for r in model.roles if _role_name(r) == role_ref or str(getattr(r, "code", "") or "") == role_ref
                 or str(getattr(r, "id", "") or "") == role_ref), None)
    if role is None:
        return {"ok": False, "status": "needs_review", "reason": "role_not_found",
                "needs_review": [{"kind": "ROLE_NOT_FOUND", "role_ref": role_ref}],
                "model": model, "audit": _new_audit("delete_role", "role_not_found", role_ref=role_ref)}
    refs = delete_role_references(model, role)
    if refs and not cascade:
        return {
            "ok": False, "status": "needs_review", "reason": "ROLE_REFERENCED",
            "references": refs, "deleted": False,
            "needs_review": [{"kind": "ROLE_IN_USE", "role": _role_name(role), "references": refs,
                              "message": f"角色『{_role_name(role)}』仍被引用，拒绝静默删除/留下悬空引用"}],
            "model": model, "audit": _new_audit("delete_role", "ROLE_REFERENCED", role=_role_name(role), references=refs),
        }
    # cascade: deep copy, remove role and references
    rid = str(getattr(role, "id", "") or "")
    rname = _role_name(role)
    new_model = copy.deepcopy(model)
    new_model.roles = [r for r in new_model.roles if not (_role_name(r) == rname and str(getattr(r, "code", "") or "") == str(getattr(role, "code", "") or ""))]
    removed: list[dict[str, Any]] = []
    for a in new_model.activities:
        if rid:
            before = list(a.role_refs or [])
            a.role_refs = [x for x in before if x != rid]
            if a.role_refs != before:
                removed.append({"kind": "activity_role_ref", "code": a.code})
        if rname and rname in str(a.role_text or ""):
            parts = [p for p in re.split(r"[/、,，]", str(a.role_text)) if p.strip() and p.strip() != rname]
            a.role_text = "/".join(x.strip() for x in parts)
            removed.append({"kind": "activity_role_text", "code": a.code})
        if rname and rname in str(a.description or ""):
            a.description = a.description.replace(rname, "")
            removed.append({"kind": "activity_description_text", "code": a.code})
    for t in new_model.l6_tasks:
        if rid and getattr(t, "responsible_role_ref", None) == rid:
            t.responsible_role_ref = ""
            removed.append({"kind": "l6_responsible_ref", "code": t.code})
        if rid and rid in (t.notify_role_refs or []):
            t.notify_role_refs = [x for x in t.notify_role_refs if x != rid]
            removed.append({"kind": "l6_notify_ref", "code": t.code})
        for fld in ("responsible_role_text", "notify_role_text"):
            val = str(getattr(t, fld, "") or "")
            if rname and rname in val:
                setattr(t, fld, val.replace(rname, ""))
                removed.append({"kind": f"l6_{fld}", "code": t.code})
    for k in new_model.kcps:
        if rid and getattr(k, "owner_role_ref", None) == rid:
            k.owner_role_ref = ""
            removed.append({"kind": "kcp_owner_ref", "code": k.code})
        if rname and rname in str(k.owner_role_text or ""):
            k.owner_role_text = k.owner_role_text.replace(rname, "")
            removed.append({"kind": "kcp_owner_text", "code": k.code})
    for m in new_model.metrics:
        if rid and getattr(m, "responsible_role_ref", None) == rid:
            m.responsible_role_ref = ""
            removed.append({"kind": "metric_role_ref", "code": m.code})
        if rname and rname in str(m.responsible_role_text or ""):
            m.responsible_role_text = m.responsible_role_text.replace(rname, "")
            removed.append({"kind": "metric_role_text", "code": m.code})
    for c in getattr(new_model, "scene_columns", []) or []:
        if rname and rname in str(c.role_text or ""):
            c.role_text = c.role_text.replace(rname, "")
            removed.append({"kind": "scene_column_role_text", "code": c.code})
    for s in getattr(new_model, "scenes", []) or []:
        ra = getattr(s, "role_assignments", None)
        if isinstance(ra, Mapping) and rname:
            changed = False
            new_ra = {}
            for k, v in ra.items():
                if rname not in str(v or ""):
                    new_ra[k] = v
                    continue
                parts = [p for p in re.split(r"[/、,，]", str(v)) if p.strip() and p.strip() != rname]
                if parts:
                    new_ra[k] = "/".join(x.strip() for x in parts)
                changed = True
            if changed:
                try:
                    setattr(s, "role_assignments", new_ra)
                except Exception:
                    pass
                removed.append({"kind": "scene_role_assignments", "code": getattr(s, "code", "")})
    for n in getattr(new_model, "flow_nodes", []) or []:
        if rname and str(getattr(n, "role", "") or "") == rname:
            try:
                setattr(n, "role", "")
            except Exception:
                pass
            removed.append({"kind": "flow_node_role", "id": getattr(n, "id", "")})
    return {"ok": True, "status": "cascaded", "references_before": refs, "removed": removed,
            "needs_review": [], "model": new_model,
            "audit": _new_audit("delete_role", "cascaded", role=rname, removed=removed)}


# ---------------------------------------------------------------------------
# SOD with exemption whitelist
# ---------------------------------------------------------------------------

def sod_check(model: Any, policy: Any, exemptions: Iterable[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Policy-driven SOD check (R-SCENE-004 equivalent) with explicit exemptions.

    ``exemptions`` items: {"pair": [code_a, code_b], "kind": "协同/主辅责/明确合并角色", "basis": "..."}.
    An exemption only suppresses the adjacent-same-role finding for that ordered
    pair and is recorded in ``exempted`` with its basis; incompatible-duty rules
    are never exempted.  No exemption => violation stays red.
    """
    acts = list(model.activities)
    viol: list[dict[str, Any]] = []
    exempted: list[dict[str, Any]] = []
    ex_list = [dict(x) for x in (exemptions or []) if isinstance(x, Mapping)]

    def _match_exemption(prev: Any, cur: Any, role_text: str) -> dict[str, Any] | None:
        for ex in ex_list:
            pair = ex.get("pair") or ex.get("activities") or []
            if len(pair) != 2:
                continue
            a, b = str(pair[0]), str(pair[1])
            if {a, b} == {prev.code, cur.code} and str(ex.get("basis", "")).strip() and str(ex.get("kind", "")).strip():
                return ex
        return None

    for prev, cur in zip(acts, acts[1:]):
        pset, cset = set(prev.role_refs or []), set(cur.role_refs or [])
        # Multi-role collaborative activities (2+ roles, dashed group) are
        # exempt from the consecutive same-role prohibition.
        collab_policy = bool((getattr(model, "extras", None) or {}).get("collaboration_role_sets_exempt"))
        if pset and pset == cset and not (collab_policy and len(pset) > 1):
            item = {"rule_id": "R-SCENE-004", "object_type": "activity", "object_code": cur.code,
                    "field": "role_refs", "pair": [prev.code, cur.code], "role": cur.role_text,
                    "message": f"相邻活动 {prev.code} {prev.name} 与 {cur.code} {cur.name} 责任角色相同：{cur.role_text}"}
            ex = _match_exemption(prev, cur, cur.role_text)
            if ex is not None:
                exempted.append({**item, "exemption_kind": str(ex.get("kind")), "basis": str(ex.get("basis")),
                                 "exempted": True})
            else:
                viol.append(item)
    role_by_name = {_role_name(r): getattr(r, "id", "") for r in model.roles}
    for rule in getattr(policy, "sod_incompatible", []) or []:
        role_name = str(rule.get("role", "")).strip()
        role_id = role_by_name.get(role_name)
        if not role_id:
            continue
        kws = [str(k) for k in (rule.get("duty_keywords") or [])]
        for a in acts:
            if role_id in (a.role_refs or []):
                hit = [k for k in kws if k in (a.name or "")]
                if hit:
                    reason = rule.get("reason") or "不相容职责配置"
                    viol.append({"rule_id": "R-SCENE-004", "object_type": "activity", "object_code": a.code,
                                 "field": "role_refs", "role": role_name,
                                 "message": f"角色『{role_name}』承担含『{hit[0]}』的职责活动『{a.name}』，违反不相容职责分离（{reason}）"})
    return {"ok": not viol, "violations": viol, "exempted": exempted,
            "violation_count": len(viol), "exemption_count": len(ex_list)}


def guard_violations(report: Any, rules: set[str] | None = None) -> list[dict[str, Any]]:
    out = []
    for v in getattr(report, "violations", []) or []:
        rid = getattr(v, "rule_id", "")
        if rules is not None and rid not in rules:
            continue
        out.append({"rule_id": rid, "object_type": getattr(v, "object_type", ""),
                    "object_code": getattr(v, "object_code", ""), "field": getattr(v, "field", ""),
                    "message": getattr(v, "message", "")})
    return out
