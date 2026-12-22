"""Guard policy: all configurable thresholds / enum ranges / SOD rules.

Kernel code contains no process-specific roles, activity codes or counts.
Everything that may differ per standard/template/process lives in the policy
JSON (``policies/default.json``) or is supplied by the caller.
"""
from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .model import canonical_json, sha256_hex

POLICY_SCHEMA = "flow-expert.guard-policy/1.0"
DEFAULT_POLICY_PATH = Path(__file__).resolve().parent / "policies" / "default.json"
ORG_POLICY_ENV = "FLOW_EXPERT_ORG_POLICY"
STAGE1_ROLE_FALLBACK_ENV = "FLOW_EXPERT_STAGE1_ROLE_FALLBACK_LABEL"
DEFAULT_STAGE1_ROLE_FALLBACK_LABEL = "待确认角色"


def _col_to_index(col: str) -> int:
    n = 0
    for ch in col.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _range_columns(rng: str) -> list[str]:
    """'G2:G76' -> ['G']; 'H2:H76' -> ['H'].  Supports A1 / A1:B2 style."""
    cols: list[str] = []
    for part in str(rng).split(":"):
        m = re.match(r"([A-Za-z]+)", part.strip())
        if m:
            cols.append(m.group(1).upper())
    return cols


@dataclass
class GuardPolicy:
    schema: str = POLICY_SCHEMA
    required_l5_segments: list[str] = field(
        default_factory=lambda: ["触发", "动作", "完成标准", "判定条件", "时限"]
    )
    enforce_required_segments: bool = True
    activity_code_pattern: str = r"(?<![\d,.\-])(\d{3})(?![\d,.\-])"
    role_separator: str = "/"
    role_list_separators: str = r"[/、,，]"
    # Presentation fallback label for the stage1 draft diagram when the host
    # supplies no role/role_text yet.  Configurable per organization policy or
    # per request; stage2 replaces the fallback lane with real roles.
    stage1_role_fallback_label: str = DEFAULT_STAGE1_ROLE_FALLBACK_LABEL
    l6_placeholder_values: list[str] = field(
        default_factory=lambda: ["无", "暂无", "不适用", "/", "—", "-", "N/A", "NA", "无内容"]
    )
    # Support-sheet L6 columns that carry no content and must stay blank
    # (R-SHEET-005 "L/M 无内容留空，不硬凑字数"). Mapping: template header
    # title -> canonical L6Task field. Data-driven; override per template.
    l6_empty_fields: dict[str, str] = field(default_factory=lambda: {
        "现状问题描述": "current_issue",
        "流程设计建议": "design_suggestion",
        "备注": "remark",
    })
    enums: dict[str, list[str]] = field(default_factory=dict)
    dv_bindings: dict[str, str] = field(default_factory=dict)
    sod_incompatible: list[dict[str, Any]] = field(default_factory=list)
    require_kcp_ppi: bool = True
    require_ppi_metric: bool = True
    require_ppi_kcp: bool = True
    require_control_text: bool = True
    require_bi_coverage: bool = True
    require_flow_activity_nodes: bool = True

    def __post_init__(self) -> None:
        # Validate the configurable regex/separator early (fail loud, not silent).
        re.compile(self.activity_code_pattern)
        re.compile(self.role_list_separators)
        if not self.role_separator:
            raise ValueError("role_separator must be non-empty")
        if not str(self.stage1_role_fallback_label or "").strip():
            raise ValueError("stage1_role_fallback_label must be non-empty")

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "GuardPolicy":
        data = data or {}
        known = {f.name for f in fields(cls)}
        return cls(**{k: copy.deepcopy(v) for k, v in data.items() if k in known})

    @classmethod
    def from_json(cls, path: str | Path) -> "GuardPolicy":
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"guard policy not found: {p}")
        return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))

    @classmethod
    def load_default(cls) -> "GuardPolicy":
        policy = cls.from_json(DEFAULT_POLICY_PATH)
        org_path = os.environ.get(ORG_POLICY_ENV, "").strip()
        if org_path:
            p = Path(org_path).expanduser()
            if not p.is_file():
                raise FileNotFoundError(f"organization policy not found ({ORG_POLICY_ENV}): {p}")
            org = json.loads(p.read_text(encoding="utf-8"))
            known = {f.name for f in fields(cls)}
            overlays = {k: copy.deepcopy(v) for k, v in org.items() if k in known}
            base = policy.to_dict(); base.update(overlays)
            policy = cls.from_dict(base)
        return policy

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def digest(self) -> str:
        return sha256_hex(canonical_json(self.to_dict()))

    def with_enums(self, overrides: dict[str, list[str]]) -> "GuardPolicy":
        new = copy.deepcopy(self)
        for key, options in overrides.items():
            new.enums[key] = list(options)
        return new

    def with_template_schema(self, schema_baseline: dict[str, Any]) -> "GuardPolicy":
        """Derive DV enum constraints from a support-sheet schema snapshot.

        Only list-type data validations are used; ``dv_bindings`` maps a
        template column header to a FlowModel field (``<entity>.<attr>``).
        Template schema is data, not a hardcoded column layout.
        """
        new = copy.deepcopy(self)
        support = (schema_baseline or {}).get("support") or {}
        for tab in support.get("tabs", []) or []:
            header = [str(h) for h in (tab.get("header") or [])]
            for dv in tab.get("dv", []) or []:
                if str(dv.get("type", "")).lower() != "list":
                    continue
                options = [str(o) for o in (dv.get("options") or [])]
                if not options:
                    continue
                for rng in dv.get("ranges", []) or []:
                    cols = _range_columns(rng)
                    if not cols:
                        continue
                    idx = _col_to_index(cols[0])
                    if 0 <= idx < len(header):
                        title = header[idx]
                        model_field = self.dv_bindings.get(title)
                        if model_field:
                            new.enums[model_field] = list(options)
        return new


def resolve_stage1_role_fallback_label(explicit: str | None = None) -> str:
    """Resolve stage1 fallback label: explicit request > env > org/default policy."""
    value = str(explicit or "").strip()
    if value:
        return value
    env_value = os.environ.get(STAGE1_ROLE_FALLBACK_ENV, "").strip()
    if env_value:
        return env_value
    try:
        policy_value = str(GuardPolicy.load_default().stage1_role_fallback_label or "").strip()
    except Exception:  # noqa: BLE001
        policy_value = ""
    return policy_value or DEFAULT_STAGE1_ROLE_FALLBACK_LABEL
