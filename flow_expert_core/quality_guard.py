"""QualityGuard v1: InvariantEngine + text/DV quality rules.

Adds the machine-checkable content rules that need the policy:
* L5 description required sections (R-COLLAB-004);
* L5 inputs/outputs non-empty, no duplicates, no overlap (R-CONTENT-006);
* 3-digit activity-code references inside descriptions resolve (R-COLLAB-005);
* configured enum / template-DV option checks (R-TPL-005).

Together with ``InvariantEngine`` every rule can fail and emits structured
violations; nothing passes silently.
"""
from __future__ import annotations

import re

from .invariants import InvariantEngine
from . import l5_semantics as L5
from .model import FlowModel


class QualityGuard(InvariantEngine):
    def collect(self, model: FlowModel):
        super().collect(model)
        self._check_l5_segments(model)
        self._check_io(model)
        self._check_text_code_refs(model)
        self._check_markers(model)
        self._check_enums(model)
        return list(self._violations)

    # -- L5 required sections ---------------------------------------------
    def _check_l5_segments(self, model: FlowModel) -> None:
        self._mark("R-COLLAB-004")
        if not self.policy.enforce_required_segments:
            return
        for a in model.activities:
            desc = a.description or ""
            # Single canonical source (l5_semantics): all five segments
            # (触发/动作/完成标准/判定条件/时限) mandatory; no sample min-length threshold.
            res = L5.check_segments(desc, a.code, placeholders=self.policy.l6_placeholder_values)
            for issue in res["issues"]:
                kind = str(issue.get("kind") or "")
                label = str(issue.get("segment") or "")
                if kind == "missing_segment":
                    msg = f"活动 {a.code} {a.name} 的描述缺少必需段「{label}」"
                elif kind == "placeholder_or_empty":
                    msg = f"活动 {a.code} {a.name} 的描述必需段「{label}」为空或占位内容"
                elif kind == "duplicate_segment":
                    msg = f"活动 {a.code} {a.name} 的描述必需段「{label}」重复"
                elif kind == "segment_order":
                    msg = (f"活动 {a.code} {a.name} 的描述必需段顺序应为"
                           f" {'/'.join(L5.REQUIRED_SEGMENTS)}")
                elif kind == "unexpected_segment":
                    msg = f"活动 {a.code} {a.name} 的描述包含非规范必需段"
                else:
                    msg = f"活动 {a.code} {a.name} 的描述必需段校验失败: {kind}"
                self._add(
                    "R-COLLAB-004", "activity", a.id, a.code, "description", msg,
                    detail={"kind": kind, "segment": label},
                )

    # -- L5 inputs / outputs ----------------------------------------------
    def _check_io(self, model: FlowModel) -> None:
        self._mark("R-CONTENT-006")
        for a in model.activities:
            in_items = [str(x).strip() for x in (a.inputs or [])]
            out_items = [str(x).strip() for x in (a.outputs or [])]
            for field, items, label in (("inputs", in_items, "输入"), ("outputs", out_items, "输出")):
                if not [x for x in items if x]:
                    self._add("R-CONTENT-006", "activity", a.id, a.code, field,
                              f"活动 {a.code} {a.name} 的{label}为空")
                    continue
                if any(not x for x in items):
                    self._add("R-CONTENT-006", "activity", a.id, a.code, field,
                              f"活动 {a.code} 的{label}包含空白项")
                counts: dict[str, int] = {}
                for x in items:
                    if x:
                        counts[x] = counts.get(x, 0) + 1
                for x, n in counts.items():
                    if n > 1:
                        self._add("R-CONTENT-006", "activity", a.id, a.code, field,
                                  f"活动 {a.code} 的{label}内部重复: {x!r}（{n} 次）")
            overlap = sorted({x for x in in_items if x} & {x for x in out_items if x})
            for x in overlap:
                self._add("R-CONTENT-006", "activity", a.id, a.code, "outputs",
                          f"活动 {a.code} 的输入与输出重复: {x!r}")

    # -- 3-digit activity-code references in descriptions ------------------
    def _check_text_code_refs(self, model: FlowModel) -> None:
        self._mark("R-COLLAB-005")
        rx = re.compile(self.policy.activity_code_pattern)
        act_codes = {a.code for a in model.activities}
        for a in model.activities:
            found = sorted(set(rx.findall(a.description or "")))
            for code in found:
                if code not in act_codes:
                    self._add("R-COLLAB-005", "activity", a.id, a.code, "description",
                              f"活动 {a.code} 的描述引用了不存在的活动编号 {code}")

    # -- R-CONTENT-007 structured L5 markers ------------------------------
    def _check_markers(self, model: FlowModel) -> None:
        self._mark("R-CONTENT-007")
        collected = L5.collect_markers(model)
        has_graph = bool(model.flow_nodes or model.flow_edges)
        # Bare synthetic drafts without structured markers or a flow graph are
        # out of scope for the structured-marker rule.
        if not collected["markers"] and not has_graph:
            return
        # Full graph-consistency check only when the model carries its own
        # flow graph; otherwise run diagram-independent syntax/pairing checks
        # (the external flowspec is not available inside QualityGuard).
        result = L5.validate_markers(model) if has_graph else L5.validate_marker_syntax(model)
        act_by_code = {str(a.code): a for a in model.activities}
        for issue in result.get("issues", []):
            code = str(issue.get("code") or "")
            act = act_by_code.get(code)
            object_type = "activity" if (code and act is not None) else ("activity" if code else "model")
            field = str(issue.get("column") or issue.get("token") or issue.get("kind") or "markers")
            message = issue.get("message") or f"结构化标记违规: {issue.get('kind')}"
            detail = {k: v for k, v in issue.items() if k != "message"}
            self._add("R-CONTENT-007", object_type, act.id if act else code, code, field,
                      message, detail=detail)

    # -- enum / DV constraints ---------------------------------------------
    def _check_enums(self, model: FlowModel) -> None:
        self._mark("R-TPL-005")
        targets = {
            "l6": (model.l6_tasks, "l6"),
            "business_rule": (model.business_rules, "business_rule"),
            "bi": (model.bi_items, "bi"),
        }
        for key in sorted(self.policy.enums):
            prefix, _, attr = key.partition(".")
            if not attr or prefix not in targets:
                continue
            items, object_type = targets[prefix]
            allowed = list(self.policy.enums[key])
            for item in items:
                value = getattr(item, attr, None)
                value_str = "" if value is None else str(value).strip()
                if value_str in allowed:
                    continue
                code = str(getattr(item, "code", "") or getattr(item, "seq", "") or item.id)
                self._add(
                    "R-TPL-005", object_type, item.id, code, attr,
                    f"{code} 的 {attr} 取值『{value_str}』不在允许枚举 {allowed} 内（模板 DV / 策略约束）",
                    detail={"allowed": allowed, "actual": value_str},
                )
