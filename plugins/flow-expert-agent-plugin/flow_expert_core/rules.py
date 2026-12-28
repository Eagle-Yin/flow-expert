"""Violation / report types and the rule-id catalog (mapped to 02 rule IDs)."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# Rule ids are the 02 design ids where a machine-checkable equivalent exists.
RULE_CATALOG: dict[str, dict[str, str]] = {
    "R-TPL-005": {"domain": "模板与文档格式", "title": "下拉/DV 继承且只允许合法选项值", "severity": "error"},
    "R-SHEET-004": {"domain": "支撑表", "title": "BI 的 L5 活动与场景清单、活动说明一致；序号/顺序连续；字段分类/说明/格式/编辑方式/必填/来源等实质完整（下拉需有选项）", "severity": "error"},
    "R-SHEET-005": {"domain": "支撑表", "title": "L6 覆盖全部 L5；编号为两位L5编号-两位顺序号且唯一连续；任务名/描述非空且不照抄 L5；责任角色在角色表且属于对应活动；L/M/N 无内容留空", "severity": "error"},
    "R-SHEET-006": {"domain": "支撑表", "title": "业务规则/KCP/PPI 引用的活动编号存在且名称一致、归属与适用活动有效、描述可执行不复述流程，无悬空引用", "severity": "error"},
    "R-SHEET-007": {"domain": "支撑表", "title": "文件说明拟制/修订责任人=当前用户在线文档账号显示名（3行同一真实责任人；禁用户/流程专家/助手/AI/系统/机器人名/昵称/空占位；无法解析阻断）", "severity": "error"},
    "R-SCENE-002": {"domain": "场景清单", "title": "场景清单无空白行/空白列，活动列头为「编号 活动名称」", "severity": "error"},
    "R-SCENE-003": {"domain": "场景清单", "title": "场景 MECE：勾选集合非空且两两不同，覆盖全部 L5，矩阵一致", "severity": "error"},
    "R-SCENE-004": {"domain": "场景清单", "title": "SOD：同角色不得连续负责2个及以上独立活动（多角色协同虚线框豁免）；不相容职责由配置驱动", "severity": "error"},
    "R-SCENE-005": {"domain": "场景清单", "title": "场景清单版式：调用编排✔每活动格独立居中、禁止跨列合并；仅同列相邻同内容可合并；格式/行高列宽/自动换行等版式不回退", "severity": "error"},
    "R-SCENE-006": {"domain": "场景清单", "title": "场景清单责任角色与活动说明一致（场景→活动说明方向）", "severity": "error"},
    "R-CONTENT-004": {"domain": "业务内容", "title": "KCP 控制要求格式统一；每个 KCP 至少关联 1 个有效 PPI 且可追溯（引用可解析）；责任角色有效", "severity": "error"},
    "R-CONTENT-006": {"domain": "业务内容", "title": "L5 输入输出不重复、非空", "severity": "error"},
    "R-CONTENT-008": {"domain": "业务内容", "title": "活动责任角色引用必须存在于角色职责表", "severity": "error"},
    "R-CONTENT-009": {"domain": "业务内容", "title": "PPI/KPI 指标定义、公式、目标、责任角色齐全且与源 PPI 一致", "severity": "error"},
    "R-COLLAB-004": {"domain": "人机协同与刷新", "title": "程序 QualityGuard：L5活动说明必需段五段：触发、动作、完成标准、判定条件、时限", "severity": "error"},
    "R-COLLAB-005": {"domain": "人机协同与刷新", "title": "编号/名称唯一，引用图全部解析有效（正文编号/场景/矩阵/流程）", "severity": "error"},
    "R-COLLAB-007": {"domain": "人机协同与刷新", "title": "动态实体 UUID 主键唯一", "severity": "error"},
    "R-FLOW-009": {"domain": "流程图", "title": "流程图节点/连线与活动、角色、KCP 同源可解析", "severity": "error"},
    "R-QA-001": {"domain": "质检评价", "title": "【已停止/superseded】逐章批注/每章一条评论的旧口径不再执行；现行为纯工具静态单条总评", "severity": "warning"},
    "R-QA-002": {"domain": "质检评价", "title": "【已停止/superseded】每章1条 active 评论与幂等评论口径不再执行；不写平台评论", "severity": "warning"},
    "R-QA-003": {"domain": "质检评价", "title": "用户修改/阶段确认后更新同一条静态总评；仅真实用户/业务负责人确认后封板", "severity": "error"},
    "R-QA-004": {"domain": "质检评价", "title": "规则事实（QualityGuard/章节一致性）为唯一权威；单条静态总评只展开问题章节、合规合并结论、7.2不评、无Q/R编码、50-100字参考且不截断丢项、不得覆盖规则结论或伪称通过", "severity": "error"},
}


def _registry_collab_004_title(rule_id: str = "R-COLLAB-004") -> str:
    """Return the R-COLLAB-004 title from the single machine registry.

    ``standards/quality-rules.json#canonical_rules`` is the sole authority for
    the required L5 segments (five segments incl. 时限).  The literal title
    above keeps ``RULE_CATALOG`` statically parseable; at runtime the registry
    title wins and a missing entry fails closed instead of letting a stale
    four-segment label leak into diagnostics/prompts.
    """
    path = Path(__file__).resolve().parent / "standards" / "quality-rules.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    for rule in doc.get("canonical_rules") or []:
        if isinstance(rule, dict) and rule.get("rule_id") == rule_id:
            title = str(rule.get("title") or "").strip()
            if title:
                return f"程序 QualityGuard：{title}"
            break
    raise RuntimeError(f"quality-rules.json missing canonical rule title for {rule_id}")


RULE_CATALOG["R-COLLAB-004"]["title"] = _registry_collab_004_title()

SEVERITY_ORDER = {"error": 0, "warning": 1}


@dataclass(frozen=True)
class Violation:
    rule_id: str
    object_type: str
    object_id: str
    object_code: str
    field: str
    severity: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict, compare=False)

    def sort_key(self) -> tuple:
        return (
            self.rule_id,
            self.object_type,
            self.object_code,
            self.object_id,
            self.field,
            SEVERITY_ORDER.get(self.severity, 9),
            self.message,
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


@dataclass
class GuardReport:
    violations: list[Violation] = field(default_factory=list)
    checked_rules: list[str] = field(default_factory=list)
    model_hash: str = ""
    policy_hash: str = ""

    @property
    def ok(self) -> bool:
        return not self.violations

    @property
    def count(self) -> int:
        return len(self.violations)

    def filter(
        self,
        rule_id: str | None = None,
        object_type: str | None = None,
        object_code: str | None = None,
        field: str | None = None,
    ) -> list[Violation]:
        out = []
        for v in self.violations:
            if rule_id is not None and v.rule_id != rule_id:
                continue
            if object_type is not None and v.object_type != object_type:
                continue
            if object_code is not None and object_code not in v.object_code:
                continue
            if field is not None and v.field != field:
                continue
            out.append(v)
        return out

    def by_rule(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for v in self.violations:
            out[v.rule_id] = out.get(v.rule_id, 0) + 1
        return dict(sorted(out.items()))

    def by_field(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for v in self.violations:
            key = f"{v.rule_id}:{v.object_type}.{v.field}"
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items()))

    def to_dict(self, include_violations: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "ok": self.ok,
            "count": self.count,
            "by_rule": self.by_rule(),
            "by_field": self.by_field(),
            "checked_rules": list(self.checked_rules),
            "model_hash": self.model_hash,
            "policy_hash": self.policy_hash,
        }
        if include_violations:
            d["violations"] = [v.to_dict() for v in self.violations]
        return d

    def assert_ok(self) -> "GuardReport":
        if self.violations:
            lines = [
                f"{v.rule_id} [{v.object_type} {v.object_code}].{v.field}: {v.message}"
                for v in self.violations[:20]
            ]
            raise AssertionError(
                f"QualityGuard failed with {len(self.violations)} violation(s):\n  " + "\n  ".join(lines)
            )
        return self
