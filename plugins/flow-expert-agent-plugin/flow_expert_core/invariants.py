"""InvariantEngine v1: machine-checkable structural and reference invariants.

Every rule is fallible: it emits a ``Violation`` with rule_id mapped to the
02 rule design (R-SCENE-* / R-CONTENT-* / R-SHEET-* / R-FLOW-* / R-COLLAB-*),
object type/id/code, field, severity and message.  Failures are never
swallowed.  Process-specific data enters only through the FlowModel and
``GuardPolicy``.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any, Iterable

from .model import FlowModel, canonical_json, sha256_hex
from .policy import GuardPolicy
from .role_ops import PLACEHOLDER_VALUES, check_role_columns, is_placeholder_value
from .rules import RULE_CATALOG, GuardReport, Violation
from .sod_exceptions import same_role_exception_pairs


def _dups(values: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return {k: n for k, n in out.items() if n > 1}


# Support-sheet / rule content placeholders.  Generic values only: no business
# field names or process values live in the rule engine.
_CONTENT_PLACEHOLDERS = frozenset(PLACEHOLDER_VALUES) | frozenset({
    "不适用", "不涉及", "待完善", "未提供", "不详", "未知", "请补充",
    "示例", "同上", "见上", "空", "省略",
})

# BI fields that must carry substantive content (remark may stay blank).
_BI_SUBSTANTIVE_FIELDS = (
    ("page", "BI页面名称"),
    ("field_name", "属性字段名称"),
    ("category", "属性字段分类"),
    ("field_desc", "属性字段说明"),
    ("source", "来源"),
    ("field_format", "字段格式"),
    ("editable", "是否可编辑"),
    ("edit_method", "编辑方式"),
    ("required", "是否必填"),
    ("source_type", "新增/引用"),
)

_L6_CODE_RE = re.compile(r"^(\d{2})-(\d{2})$")
_COPY_THRESHOLD = 0.92


def _is_placeholder(text: Any) -> bool:
    """True when a content value is empty or a generic placeholder."""
    value = str(text if text is not None else "").strip()
    if not value:
        return True
    if is_placeholder_value(value):
        return True
    return re.sub(r"\s+", "", value) in _CONTENT_PLACEHOLDERS


def _normalize_for_copy(text: Any) -> str:
    """Normalize text for verbatim/near-verbatim copy detection.

    Removes whitespace, punctuation and the trailing 【结束规则】 clause, and
    strips the standard L5 segment labels so a copied L5 description disguised
    as ordered steps is still recognized.
    """
    raw = unicodedata.normalize("NFKC", str(text or ""))
    raw = re.sub(r"【结束规则】[^\n]*", "", raw)
    raw = re.sub(r"(?:触发|动作|完成标准|判定条件|时限)\s*[：:]", "", raw)
    return re.sub(r"[\W_]+", "", raw, flags=re.UNICODE)


def _is_verbatim_copy(left: Any, right: Any) -> bool:
    a, b = _normalize_for_copy(left), _normalize_for_copy(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if difflib.SequenceMatcher(None, a, b).ratio() >= _COPY_THRESHOLD:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 4 and shorter in longer and len(shorter) / len(longer) >= 0.5:
        return True
    return False


_FORMULA_RE = re.compile(r"(?:[=＝×÷]|公式|计算|合计|汇总|扣减|乘以|除以|占比)")
_THRESHOLD_RE = re.compile(
    r"(?:[<>≤≥]=?|不低于|不超过|不少于|不多于|不高于|至少|至多|大于|小于|等于|超过|低于|高于|"
    r"以内|以上|以下|上限|下限|阈值|"
    r"\d+(?:\.\d+)?\s*(?:%|％|元|万元|天|日|个工作日|工作日|小时|分钟|次|份|倍|人|个|项|条|分))"
)
_CONDITION_RE = re.compile(
    r"(?:若|如果|倘若|凡是|凡|一旦|除非|否则|满足|符合|达到|超出|超过|不一致|缺失|遗漏|逾期|超期|"
    r"齐全|后方可|方可|后才能|"
    r"未(?:提供|提交|通过|完成|满足|达到|经|在|按|及时|齐全)|"
    r"不(?:符合|满足|一致|齐全|完整|足|超过|低于)|"
    r"无.{0,8}(?:不得|不予|不能))"
)
_ACTION_RE = re.compile(
    r"(?:则|即|应|须|需|必须|不得|禁止|严禁|不予|退回|驳回|拒绝|通过|放行|提交|审批|复核|审核|"
    r"核验|校验|检查|核对|判断|判定|触发|计入|扣除|暂停|终止|冻结|通知|告知|补正|补齐|重新|"
    r"方可|才能|可继续|自动|记录|留痕|归档|支付|付款|入账|发放|调整|清零|转交|升级|上报|报批|"
    r"批准|同意|变更为|更新为|标记为|判定为|视为|作废|失效|生效|提供|上传|填写|录入|选择|签署|"
    r"签订|比对|计算|汇总|受理|报销|核定|解除|执行)"
)
_CONTROL_RE = re.compile(
    r"(?:必须|应当|应在|应于|应按|应自|应及时|应由|应予|不得|禁止|严禁|"
    r"仅(?:允许|限|可由)?|只(?:允许|能|可)|须|需(?:要)?|"
    r"由.{1,15}(?:负责|审批|复核|审核|确认)|未经.{1,25}不得|须经|需经|"
    r"按.{1,15}(?:规定|标准|制度|口径|规则|要求|原则))"
)


def _rule_description_executable(text: Any) -> bool:
    """Heuristic: does a business-rule description state executable logic?

    Accepts explicit formulas/thresholds, condition→action judgments and
    control/deontic constraints; rejects bare slogans and plain process-step
    narration.  It is a structural guard, not a substitute for business review.
    """
    value = str(text or "").strip()
    if len(_normalize_for_copy(value)) < 4:
        return False
    has_formula = bool(_FORMULA_RE.search(value))
    has_threshold = bool(_THRESHOLD_RE.search(value))
    has_condition = bool(_CONDITION_RE.search(value))
    has_action = bool(_ACTION_RE.search(value))
    has_control = bool(_CONTROL_RE.search(value))
    if has_formula:
        return True
    if has_threshold and (has_action or has_condition or has_control):
        return True
    if has_condition and has_action:
        return True
    if has_control and has_action:
        return True
    return False


class InvariantEngine:
    """Deterministic reference/structure rules over a canonical FlowModel."""

    def __init__(self, policy: GuardPolicy | None = None):
        self.policy = policy or GuardPolicy.load_default()
        self._violations: list[Violation] = []
        self._evaluated: set[str] = set()

    # -- plumbing ----------------------------------------------------------
    def _mark(self, *rule_ids: str) -> None:
        self._evaluated.update(rule_ids)

    def _add(
        self,
        rule_id: str,
        object_type: str,
        object_id: str,
        object_code: str,
        field: str,
        message: str,
        severity: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        sev = severity or RULE_CATALOG.get(rule_id, {}).get("severity", "error")
        self._violations.append(Violation(
            rule_id=rule_id,
            object_type=object_type,
            object_id=object_id or "",
            object_code=object_code or "",
            field=field,
            severity=sev,
            message=message,
            detail=detail or {},
        ))

    # -- entry -------------------------------------------------------------
    def collect(self, model: FlowModel) -> list[Violation]:
        self._violations = []
        self._evaluated = set()
        self._check_entity_identity(model)
        self._check_roles(model)
        self._check_activities(model)
        self._check_scenes(model)
        self._check_sod(model)
        self._check_l6(model)
        self._check_bi(model)
        self._check_kcp_ppi_metrics(model)
        self._check_business_rules(model)
        self._check_flow(model)
        return list(self._violations)

    def check(self, model: FlowModel) -> GuardReport:
        vs = sorted(self.collect(model), key=lambda v: v.sort_key())
        return GuardReport(
            violations=vs,
            checked_rules=sorted(self._evaluated),
            model_hash=sha256_hex(canonical_json(model.to_dict())),
            policy_hash=self.policy.digest(),
        )

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _role_names(model: FlowModel) -> dict[str, str]:
        return {r.id: r.name for r in model.roles}

    # -- rule group 1: identity / uniqueness ------------------------------
    def _check_entity_identity(self, model: FlowModel) -> None:
        self._mark("R-COLLAB-007", "R-COLLAB-005", "R-SCENE-002", "R-SHEET-006", "R-FLOW-009")

        def dup_ids(kind: str, items: list[Any], code_of) -> None:
            counts = _dups([x.id for x in items if x.id])
            seen = set()
            for x in items:
                if not x.id:
                    self._add("R-COLLAB-007", kind, "", code_of(x), "id",
                              f"{kind} 实体缺少稳定 UUID: {code_of(x)}")
                elif x.id in counts and x.id not in seen:
                    seen.add(x.id)
                    self._add("R-COLLAB-007", kind, x.id, code_of(x), "id",
                              f"{kind} 稳定 UUID 重复: {x.id}")

        def dup_field(kind: str, items: list[Any], attr: str, rule_id: str, required: bool = False) -> None:
            vals = [str(getattr(x, attr)) for x in items]
            counts = _dups(vals)
            seen = set()
            for x in items:
                v = str(getattr(x, attr))
                code = getattr(x, "code", "") or getattr(x, "name", "") or x.id
                if required and not v.strip():
                    self._add(rule_id, kind, x.id, code, attr, f"{kind} 的 {attr} 不能为空")
                elif v in counts:
                    key = (attr, v)
                    if key in seen:
                        continue
                    seen.add(key)
                    self._add(rule_id, kind, x.id, v, attr,
                              f"{kind} 的 {attr} 不唯一: {v!r}（出现 {counts[v]} 次）")

        dup_ids("role", model.roles, lambda x: x.name or x.code)
        dup_ids("activity", model.activities, lambda x: x.code or x.name)
        dup_ids("scene", model.scenes, lambda x: x.code or x.name)
        dup_ids("kcp", model.kcps, lambda x: x.code)
        dup_ids("ppi", model.ppis, lambda x: x.code)
        dup_ids("metric", model.metrics, lambda x: x.code)
        dup_ids("l6", model.l6_tasks, lambda x: x.code)
        dup_ids("bi", model.bi_items, lambda x: str(x.seq))
        dup_ids("business_rule", model.business_rules, lambda x: x.code)
        dup_ids("flow_node", model.flow_nodes, lambda x: x.node_id)
        dup_ids("flow_edge", model.flow_edges, lambda x: x.code)

        dup_field("role", model.roles, "name", "R-COLLAB-005", required=True)
        dup_field("role", model.roles, "code", "R-COLLAB-005")
        dup_field("activity", model.activities, "code", "R-COLLAB-005", required=True)
        dup_field("activity", model.activities, "name", "R-COLLAB-005", required=True)
        dup_field("scene", model.scenes, "code", "R-COLLAB-005", required=True)
        dup_field("scene", model.scenes, "name", "R-COLLAB-005")
        for s in model.scenes:
            if not s.name.strip():
                self._add("R-SCENE-002", "scene", s.id, s.code or s.id, "name", f"场景 {s.code} 名称为空")
        dup_field("kcp", model.kcps, "code", "R-COLLAB-005", required=True)
        dup_field("ppi", model.ppis, "code", "R-COLLAB-005", required=True)
        dup_field("metric", model.metrics, "code", "R-COLLAB-005", required=True)
        dup_field("l6", model.l6_tasks, "code", "R-COLLAB-005", required=True)
        dup_field("business_rule", model.business_rules, "code", "R-SHEET-006", required=True)
        dup_field("flow_node", model.flow_nodes, "node_id", "R-FLOW-009", required=True)
        dup_field("flow_edge", model.flow_edges, "code", "R-FLOW-009", required=True)

    # -- rule group 1b: role three columns (Q-SJ-01) -----------------------
    def _check_roles(self, model: FlowModel) -> None:
        self._mark("Q-SJ-01")
        res = check_role_columns(model)
        by_name = {r.name: r for r in model.roles}
        for item in res["issues"]:
            role = by_name.get(str(item.get("role") or ""))
            self._add(
                "Q-SJ-01", "role", item.get("role_id") or (role.id if role else ""),
                item.get("role_code") or str(item.get("role") or ""),
                str(item.get("field") or ""), str(item.get("message") or ""),
                detail={"kind": item.get("kind"), "column": item.get("column")},
            )

    # -- rule group 2: activities / role refs -----------------------------
    def _check_activities(self, model: FlowModel) -> None:
        self._mark("R-CONTENT-008", "R-CONTENT-008B", "R-COLLAB-005")
        role_ids = {r.id for r in model.roles}
        role_names = self._role_names(model)
        role_sep = self.policy.role_separator
        scene_ids = {s.id for s in model.scenes}
        for a in model.activities:
            if not a.role_refs:
                self._add("R-CONTENT-008", "activity", a.id, a.code, "role_refs",
                          f"活动 {a.code} {a.name} 没有责任角色（role_text={a.role_text!r}）")
            for ref in a.role_refs:
                if ref not in role_ids:
                    self._add("R-CONTENT-008", "activity", a.id, a.code, "role_refs",
                              f"活动 {a.code} 的责任角色引用不在角色职责表中: {ref!r}")
            for ref in a.scenario_refs:
                if ref not in scene_ids:
                    self._add("R-COLLAB-005", "activity", a.id, a.code, "scenario_refs",
                              f"活动 {a.code} 引用的场景不存在: {ref!r}")
            for code in a.extras.get("unresolved_scenarios", []) or []:
                self._add("R-COLLAB-005", "activity", a.id, a.code, "scenario_refs",
                          f"活动 {a.code} 的 applicable_scenarios 引用了不存在的场景: {code!r}")
            # R-CONTENT-008B (AUTO format/reference slice only): multiple
            # responsible roles are written with the canonical separator and in
            # the same order as role_refs.  Whether the first role is genuinely
            # primary or roles are jointly responsible is MANUAL/MODEL.
            expected_tokens = [role_names.get(ref, str(ref)) for ref in (a.role_refs or [])]
            actual_tokens = [t.strip() for t in str(a.role_text or "").split(role_sep) if t.strip()]
            if expected_tokens and (len(expected_tokens) > 1 or len(actual_tokens) > 1):
                if actual_tokens != expected_tokens:
                    self._add(
                        "R-CONTENT-008B", "activity", a.id, a.code, "role_text",
                        f"活动 {a.code} 的多角色责任角色文本『{a.role_text}』须用「{role_sep}」分隔"
                        f"且顺序与角色引用一致（期望『{role_sep.join(expected_tokens)}』）；"
                        "主责/辅责或共同负责的业务语义由人工/模型评审",
                        detail={"expected_tokens": expected_tokens, "actual_tokens": actual_tokens},
                    )

    # -- rule group 3: scenes MECE / coverage / matrix / role row ----------
    def _check_scenes(self, model: FlowModel) -> None:
        self._mark("R-SCENE-002", "R-SCENE-003", "R-SCENE-006", "R-COLLAB-005")
        act_by_id = {a.id: a for a in model.activities}
        scene_by_id = {s.id: s for s in model.scenes}
        role_names = self._role_names(model)
        sep = self.policy.role_separator
        role_checked: set[tuple] = set()

        for s in model.scenes:
            code = s.code or s.name
            if not s.name.strip():
                self._add("R-SCENE-002", "scene", s.id, code, "name", f"场景 {code} 名称为空")
            if not s.activity_refs:
                self._add("R-SCENE-003", "scene", s.id, code, "activity_refs",
                          f"场景 {s.name or code} 未勾选任何活动")
            for ref in s.activity_refs:
                if ref not in act_by_id:
                    self._add("R-COLLAB-005", "scene", s.id, code, "activity_refs",
                              f"场景 {s.name or code} 勾选了不存在的活动引用: {ref!r}")
            for c in s.extras.get("unresolved_marks", []) or []:
                self._add("R-COLLAB-005", "scene", s.id, code, "activity_refs",
                          f"场景 {s.name or code} 的勾选矩阵引用了不存在的活动编号: {c!r}")
            for ref in s.declared_activity_refs:
                if ref not in act_by_id:
                    self._add("R-COLLAB-005", "scene", s.id, code, "declared_activity_refs",
                              f"场景 {s.name or code} 声明适用了不存在的活动引用: {ref!r}")
            for c in s.extras.get("unresolved_declared_codes", []) or []:
                self._add("R-COLLAB-005", "scene", s.id, code, "declared_activity_refs",
                          f"场景 {s.name or code} 的 applicable_activities 引用了不存在的活动编号: {c!r}")
            tick_set, decl_set = set(s.activity_refs), set(s.declared_activity_refs)
            if tick_set != decl_set:
                only_tick = sorted({act_by_id[r].code for r in tick_set - decl_set if r in act_by_id} | {str(r) for r in tick_set - decl_set if r not in act_by_id})
                only_decl = sorted({act_by_id[r].code for r in decl_set - tick_set if r in act_by_id} | {str(r) for r in decl_set - tick_set if r not in act_by_id})
                self._add("R-SCENE-003", "scene", s.id, code, "declared_activity_refs",
                          f"场景 {s.name or code} 声明适用活动与场景矩阵勾选不一致: 仅矩阵勾选={only_tick} 仅声明={only_decl}")
            # scene-sheet responsibility row vs L5 responsibility roles
            for act_ref, role_text in (s.role_assignments or {}).items():
                act = act_by_id.get(act_ref)
                if act is None:
                    self._add("R-COLLAB-005", "scene", s.id, code, "role_assignments",
                              f"场景清单责任角色行引用了不存在的活动: {act_ref!r}")
                    continue
                expected = {t.strip() for t in role_text.replace("／", "/").split(sep) if t.strip()}
                actual = {role_names.get(r, str(r)) for r in act.role_refs}
                if expected and expected != actual:
                    key = (act.id, frozenset(expected), frozenset(actual))
                    if key in role_checked:
                        continue
                    role_checked.add(key)
                    self._add("R-SCENE-006", "activity", act.id, act.code, "scene_role",
                              f"场景清单活动 {act.code} 责任角色『{role_text}』与活动说明责任角色『{act.role_text}』不一致")

        # R-SCENE-003 strict activity-set MECE: each scene's ticked activity
        # set must be non-empty and pairwise distinct. Scenes with the same
        # activity set MUST be merged regardless of trigger / organization /
        # approval scope / applicability condition differences.
        groups: dict[frozenset[str], list[Any]] = {}
        for s in model.scenes:
            if s.activity_refs:
                groups.setdefault(frozenset(s.activity_refs), []).append(s)
        for group in groups.values():
            if len(group) > 1:
                codes = "+".join(s.code or s.name for s in group)
                for s in group:
                    self._add("R-SCENE-003", "scene", s.id, s.code or s.name, "activity_refs",
                              f"场景勾选活动集合重复（相同活动集合必须合并）: {codes}",
                              detail={"group": [x.code or x.name for x in group],
                                      "activity_refs": sorted(group[0].activity_refs)})

        # coverage: every activity in at least one scene
        covered: set[str] = set()
        for s in model.scenes:
            covered.update(s.activity_refs)
        for a in model.activities:
            if a.id not in covered:
                self._add("R-SCENE-003", "activity", a.id, a.code, "scenario_refs",
                          f"活动 {a.code} {a.name} 未被任何场景覆盖")

        # activity.scenario_refs must equal the scenes that tick it
        for a in model.activities:
            derived = {s.id for s in model.scenes if a.id in s.activity_refs}
            actual = set(a.scenario_refs)
            if derived != actual:
                only_act = sorted({scene_by_id[r].code for r in actual - derived if r in scene_by_id} | {str(r) for r in actual - derived if r not in scene_by_id})
                only_matrix = sorted({scene_by_id[r].code for r in derived - actual if r in scene_by_id})
                self._add("R-SCENE-003", "activity", a.id, a.code, "scenario_refs",
                          f"活动 {a.code} 适用场景与其在场景矩阵中的勾选列不一致: 仅活动声明={only_act} 仅矩阵勾选={only_matrix}")

        # scene activity-column headers: "{code} {name}"
        for col in model.scene_columns:
            act = act_by_id.get(col.activity_ref)
            if act is None:
                self._add("R-COLLAB-005", "scene_column", col.activity_ref or col.code, col.code, "activity_ref",
                          f"场景清单活动列 {col.code} 找不到对应活动")
                continue
            norm = " ".join(str(col.title).replace("\n", " ").split())
            expected_title = f"{act.code} {act.name}"
            if norm != expected_title:
                self._add("R-SCENE-002", "scene_column", act.id, col.code, "title",
                          f"场景清单活动列头应为『{expected_title}』，实际为『{col.title}』")

    # -- rule group 4: SOD ------------------------------------------------
    def _check_sod(self, model: FlowModel) -> None:
        self._mark("R-SCENE-004")
        acts = model.activities
        exempt_pairs = same_role_exception_pairs(model)
        _collab_policy = bool((getattr(model, "extras", None) or {}).get("collaboration_role_sets_exempt"))
        for prev, cur in zip(acts, acts[1:]):
            pset, cset = set(prev.role_refs), set(cur.role_refs)
            # User rule (2026-12-18/22): same-role consecutive independent
            # activities are forbidden; multi-role collaborative activities
            # (dashed group, role_refs has 2+ roles) are exempt.
            if pset and pset == cset:
                if _collab_policy and len(pset) > 1:
                    continue
                if (prev.id, cur.id) in exempt_pairs:
                    continue
                self._add("R-SCENE-004", "activity", cur.id, cur.code, "role_refs",
                          f"相邻活动 {prev.code} {prev.name} 与 {cur.code} {cur.name} 责任角色相同：{cur.role_text}")
        role_by_name = {r.name: r.id for r in model.roles}
        for rule in self.policy.sod_incompatible or []:
            role_name = str(rule.get("role", "")).strip()
            role_id = role_by_name.get(role_name)
            if not role_id:
                continue
            keywords = [str(k) for k in (rule.get("duty_keywords") or [])]
            for a in acts:
                if role_id in a.role_refs:
                    hit = [k for k in keywords if k in (a.name or "")]
                    if hit:
                        reason = rule.get("reason") or "不相容职责配置"
                        self._add("R-SCENE-004", "activity", a.id, a.code, "role_refs",
                                  f"角色『{role_name}』承担含『{hit[0]}』的职责活动『{a.name}』，违反不相容职责分离（{reason}）")

    # -- rule group 5: L6 -------------------------------------------------
    def _check_l6(self, model: FlowModel) -> None:
        self._mark("R-SHEET-005", "R-SHEET-006", "R-COLLAB-005")
        role_ids = {r.id for r in model.roles}
        act_by_id = {a.id: a for a in model.activities}
        scene_ids = {s.id for s in model.scenes}
        covered: dict[str, int] = {}
        code_counts = _dups([str(t.code or "").strip() for t in model.l6_tasks if str(t.code or "").strip()])
        seen_codes: set[str] = set()
        group_tasks: dict[str, list[Any]] = {}
        for t in model.l6_tasks:
            code = t.code or t.id
            act = act_by_id.get(t.l5_ref)
            if act is None:
                self._add("R-SHEET-005", "l6", t.id, code, "l5_ref",
                          f"L6 {code} 引用的 L5 活动不存在: {t.l5_ref!r}")
            else:
                covered[t.l5_ref] = covered.get(t.l5_ref, 0) + 1
                group_tasks.setdefault(t.l5_ref, []).append(t)
                if t.l5_name and t.l5_name != act.name:
                    self._add("R-SHEET-006", "l6", t.id, code, "l5_name",
                              f"L6 {code} 的 L5 活动名称『{t.l5_name}』与现存活动『{act.code} {act.name}』不一致")
            # R-SHEET-005: pure numeric hierarchical code
            # "{两位L5编号}-{两位顺序号}" (e.g. 01-01); no letter prefixes /
            # legacy three-digit or T-/L6- spellings.
            raw_code = str(t.code or "").strip()
            m = _L6_CODE_RE.fullmatch(raw_code)
            if not m:
                self._add(
                    "R-SHEET-005", "l6", t.id, code, "code",
                    f"L6 编号须为「两位L5编号-两位顺序号」（如 01-01、01-02），"
                    f"不得使用字母前缀/T-/L6-/三位历史编号: {t.code!r}",
                    detail={"actual": t.code, "expected_pattern": r"^\d{2}-\d{2}$"},
                )
            elif act is not None and m.group(1) != str(act.code):
                self._add(
                    "R-SHEET-005", "l6", t.id, code, "code",
                    f"L6 编号 {t.code} 的 L5 前缀与所属活动编号 {act.code} 不一致（跨 L5 串号）",
                    detail={"prefix": m.group(1), "activity_code": str(act.code)},
                )
            if raw_code:
                if raw_code in seen_codes:
                    self._add(
                        "R-SHEET-005", "l6", t.id, code, "code",
                        f"L6 编号重复: {raw_code!r}（出现 {code_counts.get(raw_code, 2)} 次；每个任务编号须唯一）",
                    )
                else:
                    seen_codes.add(raw_code)
            if t.responsible_role_ref not in role_ids:
                self._add("R-SHEET-005", "l6", t.id, code, "responsible_role_ref",
                          f"L6 {code} 责任角色不在角色职责表中: {t.responsible_role_ref!r}")
            elif act is not None and act.role_refs and t.responsible_role_ref not in act.role_refs:
                self._add(
                    "R-SHEET-005", "l6", t.id, code, "responsible_role_ref",
                    f"L6 {code} 责任角色不在所属活动 {act.code} {act.name} 的责任角色集合内: "
                    f"{t.responsible_role_ref!r}",
                )
            for ref in t.notify_role_refs:
                if ref not in role_ids:
                    self._add("R-SHEET-005", "l6", t.id, code, "notify_role_refs",
                              f"L6 {code} 知会角色不在角色职责表中: {ref!r}")
            # R-SHEET-005: task name / operation steps must be substantive and
            # must not copy or near-verbatim reproduce the owning L5 activity.
            for field, label in (("task_name", "L6 任务名"),
                                 ("task_description", "L6 作业步骤描述")):
                val = str(getattr(t, field, "") or "").strip()
                if not val:
                    self._add("R-SHEET-005", "l6", t.id, code, field,
                              f"L6 {code} 的{label}不能为空")
                    continue
                if _is_placeholder(val):
                    self._add("R-SHEET-005", "l6", t.id, code, field,
                              f"L6 {code} 的{label}不能是占位内容『{val}』")
                    continue
                if act is not None and (
                    _is_verbatim_copy(val, act.name) or _is_verbatim_copy(val, act.description)
                ):
                    self._add(
                        "R-SHEET-005", "l6", t.id, code, field,
                        f"L6 {code} 的{label}照抄或近逐字复制所属 L5 活动 {act.code} 的"
                        "名称/描述，须改写为具体可执行的作业任务或操作步骤",
                    )
            for title, field in (self.policy.l6_empty_fields or {}).items():
                val = str(getattr(t, field, "") or "").strip()
                if not val:
                    continue
                if val in self.policy.l6_placeholder_values:
                    message = f"L6 {code} 的 {title}（{field}）无内容时应留空，不得填占位词『{val}』"
                else:
                    snippet = val if len(val) <= 40 else val[:40] + "…"
                    message = (
                        f"L6 {code} 的 {title}（{field}）无内容时应留空（不硬凑字数），"
                        f"不得填充『{snippet}』"
                    )
                self._add("R-SHEET-005", "l6", t.id, code, field, message)
            for ref in t.scenario_refs:
                if ref not in scene_ids:
                    self._add("R-COLLAB-005", "l6", t.id, code, "scenario_refs",
                              f"L6 {code} 引用的场景不存在: {ref!r}")
        # R-SHEET-005: within each L5 group codes start at -01 and are
        # continuous in row order; rows follow the L5 activity order.
        for l5_ref, tasks in group_tasks.items():
            act = act_by_id.get(l5_ref)
            if act is None:
                continue
            for idx, t in enumerate(tasks, 1):
                expected = f"{act.code}-{idx:02d}"
                actual = str(t.code or "").strip()
                if actual != expected:
                    self._add(
                        "R-SHEET-005", "l6", t.id, t.code or t.id, "code",
                        f"L6 {act.code} 组内编号须从 {act.code}-01 起顺序连续递增："
                        f"第 {idx} 条应为 {expected}，实际为 {actual!r}",
                    )
        act_order = {a.id: i for i, a in enumerate(model.activities)}
        prev_order = -1
        for t in model.l6_tasks:
            if t.l5_ref not in act_order:
                continue
            cur_order = act_order[t.l5_ref]
            if cur_order < prev_order:
                self._add(
                    "R-SHEET-005", "l6", t.id, t.code or t.id, "order",
                    f"L6 任务 {t.code or t.id} 未按 L5 活动顺序排列（先列后续活动再回列前序活动）",
                )
            prev_order = max(prev_order, cur_order)
        for a in model.activities:
            if not covered.get(a.id):
                self._add("R-SHEET-005", "activity", a.id, a.code, "l6_tasks",
                          f"L6 任务清单未覆盖活动 {a.code} {a.name}（每活动至少 1 条）")

    # -- rule group 6: BI -------------------------------------------------
    def _check_bi(self, model: FlowModel) -> None:
        if not model.captured("bi_items"):
            return
        self._mark("R-SHEET-004")
        act_by_id = {a.id: a for a in model.activities}
        items = model.bi_items
        referenced: set[str] = set()
        for b in items:
            code = str(b.seq)
            act = act_by_id.get(b.l5_ref)
            if act is None:
                self._add("R-SHEET-004", "bi", b.id, code, "l5_ref",
                          f"BI 序号 {b.seq} 引用的 L5 活动不存在: {b.l5_ref!r}")
            else:
                referenced.add(b.l5_ref)
                if b.l5_name and b.l5_name != act.name:
                    self._add("R-SHEET-004", "bi", b.id, code, "l5_name",
                              f"BI 序号 {b.seq} 的 L5 活动名称『{b.l5_name}』与现存活动『{act.code} {act.name}』不一致")
            # R-SHEET-004: every captured BI field must be substantive, not an
            # empty/placeholder shell (remark remains optional).
            for attr, label in _BI_SUBSTANTIVE_FIELDS:
                field = "bi_page" if attr == "page" else attr
                val = str(getattr(b, attr, "") or "").strip()
                if not val:
                    self._add("R-SHEET-004", "bi", b.id, code, field,
                              f"BI 序号 {b.seq} 的{label}为空")
                elif _is_placeholder(val):
                    self._add("R-SHEET-004", "bi", b.id, code, field,
                              f"BI 序号 {b.seq} 的{label}不能是占位内容『{val}』")
            # R-SHEET-004: a dropdown edit method must carry real options.
            edit_method = str(b.edit_method or "").strip()
            if "下拉" in edit_method:
                options: list[str] = []
                extras = b.extras or {}
                for key in ("options", "option_values"):
                    raw_opts = extras.get(key)
                    tokens: list[str] = []
                    if isinstance(raw_opts, (list, tuple, set)):
                        tokens = [str(x).strip() for x in raw_opts if str(x).strip()]
                    elif isinstance(raw_opts, str):
                        tokens = [x.strip() for x in re.split(r"[,，、;；/|]", raw_opts) if x.strip()]
                    tokens = [x for x in tokens if not _is_placeholder(x)]
                    if tokens:
                        options = tokens
                        break
                if not options:
                    self._add(
                        "R-SHEET-004", "bi", b.id, code, "edit_method",
                        f"BI 序号 {b.seq} 的编辑方式含「下拉」但 extras.options/option_values "
                        "没有有效选项（不接受无选项下拉）",
                        detail={"edit_method": edit_method,
                                "options": extras.get("options"),
                                "option_values": extras.get("option_values")},
                    )
        if self.policy.require_bi_coverage:
            for a in model.activities:
                if a.id not in referenced:
                    self._add("R-SHEET-004", "activity", a.id, a.code, "bi_items",
                              f"BI 清单未覆盖活动 {a.code} {a.name}（BI 的 L5 活动集合须与场景/L5 一致）")
        # sequence continuity: strictly +1 starting at 1 in row order
        for i, b in enumerate(items):
            if i == 0:
                if b.seq != 1:
                    self._add("R-SHEET-004", "bi", b.id, str(b.seq), "seq",
                              f"BI 序号应从 1 开始，实际为 {b.seq}")
            else:
                prev = items[i - 1]
                if b.seq != prev.seq + 1:
                    self._add("R-SHEET-004", "bi", b.id, str(b.seq), "seq",
                              f"BI 序号不连续: 上一行 {prev.seq}，本行 {b.seq}（应为 {prev.seq + 1}）")
        # page continuity: a page name must not reappear after leaving it, UNLESS
        # the model is ordered by activity code (UAT-R06 takes precedence; a BI
        # page may be shared by non-adjacent activities, e.g. 006/009 share a page
        # with 007/008 in between). At least one ordering contract must hold.
        _code_by_act = {a.id: str(a.code) for a in model.activities}
        _item_codes = [_code_by_act.get(b.l5_ref, "") for b in items if _code_by_act.get(b.l5_ref)]
        _activity_ordered = bool(_item_codes) and all(a <= b for a, b in zip(_item_codes, _item_codes[1:]))
        if not _activity_ordered:
            closed: set[str] = set()
            prev_page: str | None = None
            for b in items:
                page = b.page.strip()
                if not page or page == prev_page:
                    continue
                if page in closed:
                    self._add("R-SHEET-004", "bi", b.id, str(b.seq), "bi_page",
                              f"BI 页面『{page}』在序号 {b.seq} 处不连续重复出现（页面块须连续；或按UAT-R06活动顺序排列）")
                if prev_page:
                    closed.add(prev_page)
                prev_page = page

    # -- rule group 7: KCP / PPI / metrics --------------------------------
    def _check_kcp_ppi_metrics(self, model: FlowModel) -> None:
        self._mark("R-SHEET-006", "R-CONTENT-004", "R-CONTENT-009", "Q-SJ-12", "Q-SJ-13")
        role_ids = {r.id for r in model.roles}
        act_by_id = {a.id: a for a in model.activities}
        kcp_by_id = {k.id: k for k in model.kcps}
        ppi_by_id = {p.id: p for p in model.ppis}
        metric_by_id = {m.id: m for m in model.metrics}
        numbered_re = re.compile(r"^(?:\d+[、.．)）]|[（(]\d+[)）])")
        bullet_re = re.compile(r"^[•·\-*●○■□▪➢]\s*")

        # Q-SJ-12: a process must carry 1–3 KCPs (0 or >3 must not pass).
        if self.policy.require_kcp_ppi:
            kcp_count = len(model.kcps)
            if kcp_count < 1 or kcp_count > 3:
                self._add(
                    "Q-SJ-12", "kcp", "", "", "kcps",
                    f"KCP 数量为 {kcp_count}，应为 1–3 个（至少 1 个、不超过 3 个）",
                    detail={"count": kcp_count, "min": 1, "max": 3},
                )

        # Q-SJ-13: at least one PPI must exist; metrics of kind PPI count only
        # as PPI if they are actual PPI projections (kind/source_ppi_ref set).
        if self.policy.require_kcp_ppi or self.policy.require_ppi_metric:
            has_ppi = bool(model.ppis) or any(
                str(getattr(m, "kind", "") or "").strip().upper() == "PPI"
                or bool(getattr(m, "source_ppi_ref", ""))
                for m in model.metrics
            )
            if not has_ppi:
                self._add(
                    "Q-SJ-13", "ppi", "", "", "ppis",
                    "流程至少应设计 1 个 PPI（当前 0 个）",
                    detail={"count": 0, "min": 1},
                )

        for k in model.kcps:
            code = k.code or k.id
            act = act_by_id.get(k.activity_ref)
            if act is None:
                src = k.extras.get("source_activity_code", k.activity_ref)
                self._add("R-SHEET-006", "kcp", k.id, code, "activity_ref",
                          f"KCP {code} 引用的活动不存在: {src!r}")
            elif k.activity_name and k.activity_name != act.name:
                self._add("R-SHEET-006", "kcp", k.id, code, "activity_name",
                          f"KCP {code} 活动名称『{k.activity_name}』与现存活动『{act.code} {act.name}』不一致")
            text = (k.control_requirement or "").strip()
            if self.policy.require_control_text and not text:
                self._add("R-CONTENT-004", "kcp", k.id, code, "control_requirement",
                          f"KCP {code} 的质量与风险控制要求为空")
            elif text:
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                numbered = sum(1 for ln in lines if numbered_re.match(ln))
                bullets = sum(1 for ln in lines if bullet_re.match(ln))
                if bullets:
                    self._add("R-CONTENT-004", "kcp", k.id, code, "control_requirement",
                              f"KCP {code} 控制要求禁止使用项目符号（应为纯文本或统一编号）")
                elif 0 < numbered < len(lines):
                    self._add("R-CONTENT-004", "kcp", k.id, code, "control_requirement",
                              f"KCP {code} 控制要求存在编号与普通文本混排（{numbered}/{len(lines)} 行编号）")
            if k.owner_role_text and k.owner_role_ref not in role_ids:
                self._add("R-CONTENT-004", "kcp", k.id, code, "owner_role_ref",
                          f"KCP {code} 责任角色不在角色职责表中: {k.owner_role_text!r}")
            elif k.owner_role_ref and k.owner_role_ref not in role_ids:
                self._add("R-CONTENT-004", "kcp", k.id, code, "owner_role_ref",
                          f"KCP {code} 责任角色引用不存在: {k.owner_role_ref!r}")
            # R-CONTENT-004 / R-CONTENT-009 / Q-SJ-12: every KCP must link at
            # least one existing, bidirectional PPI.  Explicit link is either
            # ``ppi_refs`` resolving to a PPI entity or a substantive
            # ``ppi_support_text`` naming an existing PPI (which must still
            # reverse-link this KCP).  Dangling/blank refs never pass silently.
            if self.policy.require_kcp_ppi:
                resolved_ppis: list[Any] = []
                for ref in (k.ppi_refs or []):
                    if ref in ppi_by_id:
                        p = ppi_by_id[ref]
                        resolved_ppis.append(p)
                        if k.id not in p.kcp_refs:
                            self._add("R-CONTENT-004", "kcp", k.id, code, "ppi_refs",
                                      f"KCP {code} 的配套 PPI {p.code} 未反向关联本 KCP")
                    elif ref in metric_by_id:
                        # A metric id stays resolvable (not dangling) but does
                        # not by itself replace the PPI↔KCP link.
                        continue
                    else:
                        self._add("R-SHEET-006", "kcp", k.id, code, "ppi_refs",
                                  f"KCP {code} 的配套 PPI/指标引用不存在: {ref!r}")
                        self._add("R-CONTENT-004", "kcp", k.id, code, "ppi_refs",
                                  f"KCP {code} 的配套 PPI 引用无法解析: {ref!r}")
                support_text = str(k.ppi_support_text or "").strip()
                support_matched: list[Any] = []
                if support_text and not _is_placeholder(support_text):
                    for p in model.ppis:
                        p_code = str(p.code or "").strip()
                        p_name = str(p.name or "").strip()
                        if (p_code and p_code in support_text) or (p_name and p_name in support_text):
                            support_matched.append(p)
                if support_matched and not resolved_ppis:
                    if any(k.id in p.kcp_refs for p in support_matched):
                        resolved_ppis.extend(support_matched)
                    else:
                        self._add("R-CONTENT-004", "kcp", k.id, code, "ppi_support_text",
                                  f"KCP {code} 的配套 PPI 说明关联的 PPI 未反向关联本 KCP")
                if not resolved_ppis and not support_matched:
                    self._add(
                        "R-CONTENT-004", "kcp", k.id, code, "ppi_refs",
                        f"KCP {code} 未关联任何有效的配套 PPI（每个 KCP 至少关联 1 个存在的 PPI，"
                        "或在配套 PPI 说明中明确关联）",
                        detail={"ppi_refs": list(k.ppi_refs or []),
                                "ppi_support_text": support_text},
                    )
                    self._add(
                        "Q-SJ-12", "kcp", k.id, code, "ppi_refs",
                        f"KCP {code} 未配置至少 1 个可解析的配套 PPI",
                        detail={"ppi_refs": list(k.ppi_refs or []),
                                "ppi_support_text": support_text},
                    )

        for p in model.ppis:
            code = p.code or p.id
            for field in ("name", "definition", "purpose", "formula", "target"):
                val = str(getattr(p, field) or "").strip()
                if not val:
                    self._add("R-CONTENT-009", "ppi", p.id, code, field, f"PPI {code} 的 {field} 不能为空")
                elif is_placeholder_value(val) and not (
                    field == "target" and re.search(r"待澄清|待确认|待企业确认|草案|PoC", val)
                ):
                    self._add("R-CONTENT-009", "ppi", p.id, code, field,
                              f"PPI {code} 的 {field} 不能是占位内容『{val}』")
            if not str(getattr(p, "data_source", "") or "").strip():
                self._add("R-CONTENT-009", "ppi", p.id, code, "data_source",
                          f"PPI {code} 的 data_source（数据来源）不能为空")
            elif is_placeholder_value(getattr(p, "data_source", "")):
                self._add("R-CONTENT-009", "ppi", p.id, code, "data_source",
                          f"PPI {code} 的 data_source（数据来源）不能是占位内容")
            act = act_by_id.get(p.activity_ref)
            if act is None:
                self._add("R-SHEET-006", "ppi", p.id, code, "activity_ref",
                          f"PPI {code} 引用的活动不存在: {p.activity_ref!r}")
            else:
                if p.activity_name and p.activity_name != act.name:
                    self._add("R-SHEET-006", "ppi", p.id, code, "activity_name",
                              f"PPI {code} 活动名称『{p.activity_name}』与现存活动『{act.code} {act.name}』不一致")
                if p.responsible_role_ref not in role_ids:
                    self._add("R-CONTENT-009", "ppi", p.id, code, "responsible_role_ref",
                              f"PPI {code} 责任角色不在角色职责表中: {p.responsible_role_text or p.responsible_role_ref!r}")
                elif p.responsible_role_ref not in act.role_refs:
                    self._add("R-CONTENT-009", "ppi", p.id, code, "responsible_role_ref",
                              f"PPI {code} 责任角色『{p.responsible_role_text}』不在活动 {act.code} 的责任角色中")
            if self.policy.require_ppi_metric:
                m = metric_by_id.get(p.metric_ref)
                if not p.metric_ref or m is None:
                    self._add("R-CONTENT-009", "ppi", p.id, code, "metric_ref",
                              f"PPI {code} 未关联存在的指标: {p.metric_ref!r}")
                elif m.source_ppi_ref != p.id:
                    self._add("R-CONTENT-009", "ppi", p.id, code, "metric_ref",
                              f"指标 {m.code} 未反向关联 PPI {code}")
            if self.policy.require_ppi_kcp:
                if not p.kcp_refs:
                    self._add("R-CONTENT-009", "ppi", p.id, code, "kcp_refs",
                              f"PPI {code} 未关联任何 KCP（PPI-KCP 可追溯性）")
                for ref in p.kcp_refs:
                    k = kcp_by_id.get(ref)
                    if k is None:
                        self._add("R-CONTENT-009", "ppi", p.id, code, "kcp_refs",
                                  f"PPI {code} 关联的 KCP 不存在: {ref!r}")
                        continue
                    if p.id not in k.ppi_refs:
                        support_text = str(k.ppi_support_text or "").strip()
                        linked_by_text = bool(
                            support_text and not _is_placeholder(support_text)
                            and ((p.code and str(p.code) in support_text)
                                 or (p.name and str(p.name) in support_text))
                        )
                        if not linked_by_text:
                            self._add("R-CONTENT-009", "ppi", p.id, code, "kcp_refs",
                                      f"KCP {k.code} 未反向关联 PPI {code}")
                    if k.activity_ref and p.activity_ref and k.activity_ref != p.activity_ref:
                        self._add("R-CONTENT-009", "ppi", p.id, code, "kcp_refs",
                                  f"PPI {code} 与关联 KCP {k.code} 的活动不一致")

        for m in model.metrics:
            code = m.code or m.id
            for field in ("name", "definition", "formula", "target"):
                val = str(getattr(m, field) or "").strip()
                if not val:
                    self._add("R-CONTENT-009", "metric", m.id, code, field, f"指标 {code} 的 {field} 不能为空")
                elif is_placeholder_value(val) and not (
                    field == "target" and re.search(r"待澄清|待确认|待企业确认|草案|PoC", val)
                ):
                    self._add("R-CONTENT-009", "metric", m.id, code, field,
                              f"指标 {code} 的 {field} 不能是占位内容『{val}』")
            if not str(getattr(m, "data_source", "") or "").strip():
                self._add("R-CONTENT-009", "metric", m.id, code, "data_source",
                          f"指标 {code} 的 data_source（数据来源）不能为空")
            elif is_placeholder_value(getattr(m, "data_source", "")):
                self._add("R-CONTENT-009", "metric", m.id, code, "data_source",
                          f"指标 {code} 的 data_source（数据来源）不能是占位内容")
            if m.responsible_role_ref not in role_ids:
                self._add("R-CONTENT-009", "metric", m.id, code, "responsible_role_ref",
                          f"指标 {code} 责任角色不在角色职责表中: {m.responsible_role_text or m.responsible_role_ref!r}")
            if m.kind == "PPI" or m.source_ppi_ref:
                p = ppi_by_id.get(m.source_ppi_ref)
                if self.policy.require_ppi_metric:
                    if not m.source_ppi_ref or p is None:
                        self._add("R-CONTENT-009", "metric", m.id, code, "source_ppi_ref",
                                  f"PPI 型指标 {code} 未关联存在的源 PPI: {m.source_ppi_ref!r}")
                    else:
                        for field in ("name", "definition", "purpose", "formula", "target",
                                      "metric_type", "unit", "frequency", "dimension", "data_source"):
                            if str(getattr(m, field) or "") != str(getattr(p, field) or ""):
                                self._add("R-CONTENT-009", "metric", m.id, code, field,
                                          f"指标 {code} 的 {field} 与源 PPI {p.code} 不一致（同源投影须逐项一致）")
                        if m.responsible_role_ref != p.responsible_role_ref:
                            self._add("R-CONTENT-009", "metric", m.id, code, "responsible_role_ref",
                                      f"指标 {code} 的责任角色与源 PPI {p.code} 不一致")
                        if p.metric_ref and p.metric_ref != m.id:
                            self._add("R-CONTENT-009", "metric", m.id, code, "source_ppi_ref",
                                      f"源 PPI {p.code} 反向关联的不是本指标")

    # -- rule group 8: business rules -------------------------------------
    def _check_business_rules(self, model: FlowModel) -> None:
        self._mark("R-SHEET-006")
        act_by_id = {a.id: a for a in model.activities}
        l6_by_id = {t.id: t for t in model.l6_tasks}
        for r in model.business_rules:
            code = r.code or r.id
            l5_ok = r.owning_l5_ref in act_by_id
            owning_act = act_by_id.get(r.owning_l5_ref)
            if not l5_ok:
                self._add("R-SHEET-006", "business_rule", r.id, code, "owning_l5_ref",
                          f"业务规则 {code} 所属 L5 活动不存在: {r.owning_l5_ref!r}")
            l6 = l6_by_id.get(r.owning_l6_ref)
            if l6 is None:
                self._add("R-SHEET-006", "business_rule", r.id, code, "owning_l6_ref",
                          f"业务规则 {code} 所属 L6 任务不存在: {r.owning_l6_ref!r}")
            elif l5_ok and l6.l5_ref != r.owning_l5_ref:
                self._add("R-SHEET-006", "business_rule", r.id, code, "owning_l6_ref",
                          f"业务规则 {code} 所属 L6 {l6.code} 不属于所属 L5 {r.owning_l5_ref}")
            applies = list(r.applies_to_activity_refs or [])
            if not applies:
                self._add(
                    "R-SHEET-006", "business_rule", r.id, code, "applies_to_activity_refs",
                    f"业务规则 {code} 未指定适用活动（applies_to_activity_refs 不能为空，至少 1 个有效活动）",
                )
            for ref in applies:
                if ref not in act_by_id:
                    self._add("R-SHEET-006", "business_rule", r.id, code, "applies_to_activities",
                              f"业务规则 {code} 适用的活动不存在: {ref!r}")
            for field, label in (("name", "规则名称"), ("description", "规则描述")):
                val = str(getattr(r, field) or "").strip()
                if not val:
                    self._add("R-SHEET-006", "business_rule", r.id, code, field,
                              f"业务规则 {code} 的{label}（{field}）不能为空")
                elif _is_placeholder(val):
                    self._add("R-SHEET-006", "business_rule", r.id, code, field,
                              f"业务规则 {code} 的{label}（{field}）不能是占位内容『{val}』")
            description = str(r.description or "").strip()
            if description and not _is_placeholder(description):
                if not _rule_description_executable(description):
                    self._add(
                        "R-SHEET-006", "business_rule", r.id, code, "description",
                        f"业务规则 {code} 的规则描述未体现可执行逻辑（须为条件→判断→动作，"
                        "或明确计算公式/阈值/控制约束；不能是口号或流程步骤复述）",
                    )
                if owning_act is not None and _is_verbatim_copy(description, owning_act.description):
                    self._add(
                        "R-SHEET-006", "business_rule", r.id, code, "description",
                        f"业务规则 {code} 的规则描述与所属 L5 活动 {owning_act.code} 的描述"
                        "相同或近逐字复制，须提炼为稳定、具体到字段/业务判断的业务规则",
                    )

    # -- rule group 9: flow nodes / edges ---------------------------------
    def _check_flow(self, model: FlowModel) -> None:
        if not model.captured("flow"):
            return
        self._mark("R-FLOW-009")
        act_by_id = {a.id: a for a in model.activities}
        role_by_name = {r.name: r.id for r in model.roles}
        role_names = self._role_names(model)
        kcp_by_id = {k.id: k for k in model.kcps}
        node_keys = {n.node_id for n in model.flow_nodes}
        for e in model.flow_edges:
            code = e.code or e.id
            if e.source_node_id not in node_keys:
                self._add("R-FLOW-009", "flow_edge", e.id, code, "source_node_id",
                          f"流程连线 {code} 的起点节点不存在: {e.source_node_id!r}")
            if e.target_node_id not in node_keys:
                self._add("R-FLOW-009", "flow_edge", e.id, code, "target_node_id",
                          f"流程连线 {code} 的终点节点不存在: {e.target_node_id!r}")
        for n in model.flow_nodes:
            code = n.node_id or n.id
            role_text = (n.role_text or "").strip()
            if role_text and role_text not in role_by_name:
                self._add("R-FLOW-009", "flow_node", n.id, code, "role_text",
                          f"流程节点 {code} 的泳道/角色不在角色职责表中: {role_text!r}")
            if n.activity_ref:
                act = act_by_id.get(n.activity_ref)
                if act is None:
                    self._add("R-FLOW-009", "flow_node", n.id, code, "activity_ref",
                              f"流程节点 {code} 引用的活动不存在: {n.activity_ref!r}")
                else:
                    if n.name and act.name not in n.name:
                        self._add("R-FLOW-009", "flow_node", n.id, code, "name",
                                  f"流程节点 {code} 名称『{n.name}』与活动『{act.code} {act.name}』不一致")
                    if role_text and role_text in role_by_name:
                        act_role_names = {role_names.get(r, str(r)) for r in act.role_refs}
                        if role_text not in act_role_names:
                            self._add("R-FLOW-009", "flow_node", n.id, code, "role_text",
                                      f"流程节点 {code} 的泳道/角色『{role_text}』不在活动 {act.code} 的责任角色中")
            if n.kcp_ref:
                k = kcp_by_id.get(n.kcp_ref)
                if k is None:
                    self._add("R-FLOW-009", "flow_node", n.id, code, "kcp_ref",
                              f"流程节点 {code} 引用的 KCP 不存在: {n.kcp_ref!r}")
                elif n.activity_ref and k.activity_ref != n.activity_ref:
                    self._add("R-FLOW-009", "flow_node", n.id, code, "kcp_ref",
                              f"流程节点 {code} 的 KCP {k.code} 不属于该节点活动")
            elif n.kcp_flag:
                self._add("R-FLOW-009", "flow_node", n.id, code, "kcp_ref",
                          f"流程节点 {code} 带 KCP 标记但没有可解析的 KCP 引用")
        if self.policy.require_flow_activity_nodes:
            for a in model.activities:
                if not any(n.activity_ref == a.id for n in model.flow_nodes):
                    self._add("R-FLOW-009", "activity", a.id, a.code, "flow_nodes",
                              f"流程图缺少活动 {a.code} {a.name} 的节点")
