"""Projector v0 + ReadbackVerifier (R0-05 first slice, pure data; never writes).

Projector turns a canonical FlowModel (flow_expert_core.model.FlowModel, loaded
through flow_expert_core.loaders.from_flow2 / from_baseline) plus a template
schema (SchemaGuard capture or legacy baseline.schema_baseline or a readback
snapshot header) into a deterministic JSON write plan:

  * support sheet: BI / L6 / business-rule data rows mapped to the template's
    real header names (never fixed column numbers);
  * scene sheet: 4 meta columns + dynamic activity columns, responsibility row,
    scenario rows and tick marks;
  * document: the four protected tables (KCP / roles / L5 / KPI) data rows via
    header-name column mapping (column-mapping plan only; doc cell write
    execution is out of scope for this slice);
  * needs_review (blocking: unmapped/missing columns, unresolved refs,
    template-DV-illegal values, unreadable template DV) and advisories
    (non-blocking: template DV row-range gaps, scene header refresh notes).

When there is any blocking needs_review item the plan status is
``needs_review`` and all write lists are emptied (no partial write plan).

ReadbackVerifier compares a ready plan with an actual readback snapshot
(mock or read-only online) and reports per-item diffs; missing rows/cells are
diffs, never passes.  ``read_online_snapshot`` is read-only (uses only read
methods of the adapter).

Not in this slice: online write execution / tail clearing / merges execution,
flowchart image regeneration, LLM involvement in facts (none here).
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .schema_guard import (
    clean_cell,
    col_index,
    col_letter,
    dv_lookup,
    norm_text,
    normalize_dv,
    normalize_header,
    normalize_merges,
    parse_a1_range,
    parse_doc_tables,
)

__all__ = [
    "PLAN_SCHEMA",
    "READBACK_SCHEMA",
    "READBACK_RESULT_SCHEMA",
    "CHECKMARK",
    "ProjectionConfig",
    "build_write_plan",
    "projection_expectation",
    "normalize_template",
    "read_online_snapshot",
    "ReadbackVerifier",
    "verify_readback",
]

PLAN_SCHEMA = "flow-expert.projector.plan/1.0"
READBACK_SCHEMA = "flow-expert.projector.readback/1.0"
READBACK_RESULT_SCHEMA = "flow-expert.projector.readback-result/1.0"
CHECKMARK = "✔️"
_MARK_VARIANTS = frozenset({"✔️", "✔", "√", "✓"})


@dataclass
class ProjectionConfig:
    """Optional overrides; defaults are detected from template header names."""

    checkmark: str = CHECKMARK
    support_tabs: dict[str, str] = field(default_factory=dict)  # kind "bi"/"l6"/"br" -> tab title
    doc_tables: dict[str, str] = field(default_factory=dict)    # kind "kcp"/"roles"/"l5"/"kpi" -> block_id
    scene_meta_col_count: int | None = None


# ---------------------------------------------------------------------------
# Header-name mapping specs (semantic field -> accepted template headers)
# ---------------------------------------------------------------------------

BI_SPECS = [
    ("seq", ["序号"]),
    ("l5", ["L5", "L5活动"]),
    ("bi_page", ["BI页面名称", "BI页面"]),
    ("field_category", ["属性字段分类"]),
    ("field_name", ["属性字段名称"]),
    ("field_desc", ["属性字段说明"]),
    ("field_format", ["字段格式"]),
    ("editable", ["是否可编辑"]),
    ("edit_method", ["编辑方式"]),
    ("required", ["是否必填"]),
    ("source_type", ["新增/引用"]),
    ("source", ["来源"]),
    ("remark", ["备注"]),
]

L6_SPECS = [
    ("l5_code", ["L5编号"]),
    ("l5_name", ["L5活动"]),
    ("business_scenario", ["业务场景"]),
    ("l6_code", ["L6编号"]),
    ("task_name", ["L6任务"]),
    ("task_description", ["L6作业顺序/操作步骤描述"]),
    ("responsible_role", ["L6责任角色"]),
    ("notify_rule", ["知会规则"]),
    ("notify_roles", ["知会角色"]),
    ("online", ["是否线上化"]),
    ("ai", ["是否AI"]),
    ("current_issue", ["现状问题描述"]),
    ("design_suggestion", ["流程设计建议"]),
    ("remark", ["备注"]),
]

BR_SPECS = [
    ("rule_no", ["规则编号"]),
    ("owning_l5", ["所属L5"]),
    ("owning_l6", ["所属L6"]),
    ("name", ["规则名称"]),
    ("description", ["规则描述"]),
    ("is_it", ["是否IT实现"]),
]

KCP_SPECS = [
    ("activity_code", ["活动编号"]),
    ("activity_name", ["活动名称"]),
    ("control_requirement", ["质量与风险控制要求"]),
    ("ppi_support_text", ["配套PPI"]),
]

ROLES_SPECS = [
    ("seq", ["序号"]),
    ("name", ["角色名称"]),
    ("duties", ["角色职责"]),
    ("positions", ["对应岗位/职位", "对应岗位"]),
    ("authorization_rules", ["授权规则"]),
]

L5_DOC_SPECS = [
    ("code", ["编号"]),
    ("name", ["活动名称"]),
    ("description", ["活动描述"]),
    ("role_text", ["责任角色"]),
    ("inputs", ["输入", "输入(对应BI表单)"]),
    ("outputs", ["输出", "输出(对应BI表单)"]),
]

KPI_SPECS = [
    ("seq", ["序号"]),
    ("name", ["指标名称"]),
    ("definition", ["指标定义"]),
    ("purpose", ["设置目的"]),
    ("target", ["目标值"]),
    ("responsible_role", ["责任角色"]),
    ("metric_type", ["指标类型"]),
    ("formula", ["计算公式"]),
    ("scope", ["适用范围"]),
    ("frequency", ["统计频率"]),
    ("dimension", ["统计维度"]),
    ("unit", ["度量单位"]),
    ("maturity", ["指标成熟度"]),
    ("data_source", ["数据来源"]),
]

SCENE_META_SPECS = [
    ("seq", ["序号"]),
    ("name", ["流程场景名称", "场景名称"]),
    ("trigger", ["上游触发业务"]),
    ("approval_route", ["审批路径"]),
    ("cross_level", ["是否跨层级", "跨层级"]),
    ("criteria", ["适用条件", "适用范围"]),
    ("example", ["示例"]),
]

DEFAULT_SCENE_META_HEADERS = ["序号", "流程场景名称", "上游触发业务", "审批路径"]


def _norm_key(text: Any) -> str:
    s = norm_text(text).casefold()
    s = s.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", s)


def _base_key(key: str) -> str:
    return re.sub(r"\([^()]*\)$", "", key)


def _match_field(header_text: Any, specs: Iterable[tuple[str, list[str]]]) -> str | None:
    key = _norm_key(header_text)
    if not key:
        return None
    base = _base_key(key)
    for field_name, aliases in specs:
        for alias in aliases:
            akey = _norm_key(alias)
            if key == akey or base == akey:
                return field_name
    return None


def _map_columns(
    header: list[str], specs: list[tuple[str, list[str]]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Map template header cells to semantic fields by header name (not index)."""
    cols: list[dict[str, Any]] = []
    used: dict[str, int] = {}
    for i, h in enumerate(header):
        field_name = _match_field(h, specs)
        if field_name is not None and field_name in used:
            field_name = None  # duplicate header for the same field: do not guess
        col = {
            "index": i + 1,
            "letter": col_letter(i + 1),
            "header": norm_text(h),
            "field": field_name,
            "status": "mapped" if field_name else "unmapped",
        }
        if field_name:
            used[field_name] = i
        cols.append(col)
    missing = [f for f, _ in specs if f not in used]
    return cols, missing


def _colref(col: Mapping[str, Any]) -> dict[str, Any]:
    return {"index": col.get("index"), "letter": col.get("letter"), "name": col.get("header")}


def _issue(code: str, scope: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "scope": scope, "message": message}
    for key, value in extra.items():
        if value is not None:
            item[key] = value
    return item


def _sha(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _numbered(lines: Iterable[Any]) -> str:
    """Number multi-line duties/auth rules; keep already-numbered or single lines verbatim.

    Flow2 closure formats multi-rule duties/auth as ``1、...\\n2、...``; the
    employee template stores already-numbered duties and single-line auth rules
    without a prefix.  Single unnumbered lines stay unnumbered.
    """
    vals = [str(x).strip() for x in (lines or []) if str(x).strip()]
    if not vals:
        return ""
    if len(vals) == 1:
        return vals[0]
    if all(re.match(r"^\d+[、.．)]", v) for v in vals):
        return "\n".join(vals)
    return "\n".join(f"{i}、{v}" for i, v in enumerate(vals, 1))


# ---------------------------------------------------------------------------
# Template normalization
# ---------------------------------------------------------------------------


def normalize_template(template: Mapping[str, Any]) -> dict[str, Any]:
    """Accept a SchemaGuard capture, legacy baseline.schema_baseline or wrapper."""
    if not isinstance(template, Mapping):
        raise TypeError(f"template schema must be a mapping, got {type(template).__name__}")
    t: Mapping[str, Any] = template
    if "schema_baseline" in t and isinstance(t["schema_baseline"], Mapping):
        t = t["schema_baseline"]
    if "doc" in t and "support" in t:
        doc_tables = []
        for i, tab in enumerate((t.get("doc") or {}).get("tables") or []):
            header = normalize_header(tab.get("header") or [])
            doc_tables.append({
                "index": i,
                "block_id": tab.get("block_id"),
                "cols": int(tab.get("cols") or tab.get("col_size") or len(header)),
                "row_count": tab.get("row_count", tab.get("row_size")),
                "header": header,
                "header_merges": tab.get("header_merges"),
            })
        tabs = []
        for i, tab in enumerate((t.get("support") or {}).get("tabs") or []):
            dv_status = tab.get("dv_status") or {"status": "ok"}
            tabs.append({
                "title": str(tab.get("title") or ""),
                "index": tab.get("index", i),
                "sheet_id": tab.get("sheet_id"),
                "header": normalize_header(tab.get("header") or []),
                "grid_cols": int(tab.get("grid_cols") or 0),
                "grid_rows": tab.get("grid_rows"),
                "dv": normalize_dv(tab.get("dv") or []) if dv_status.get("status", "ok") == "ok" else [],
                "dv_status": dv_status,
                "merges": copy.deepcopy(tab.get("merges") or {}),
                "frozen_rows": tab.get("frozen_rows"),
                "frozen_cols": tab.get("frozen_cols"),
            })
        origin = "capture" if t.get("schema") or "doc" in t else "legacy"
        return {"doc": {"tables": doc_tables}, "support": {"tabs": tabs}, "origin": origin}
    if "doc_tables" in t:
        doc_tables = []
        for i, tab in enumerate(t.get("doc_tables") or []):
            header = normalize_header(tab.get("header") or [])
            doc_tables.append({
                "index": i, "block_id": None, "cols": int(tab.get("cols") or len(header)),
                "row_count": None, "header": header, "header_merges": None,
            })
        tabs = []
        for i, tab in enumerate((t.get("support") or {}).get("tabs") or []):
            header = normalize_header(tab.get("header") or [])
            tabs.append({
                "title": str(tab.get("title") or ""), "index": tab.get("index", i), "sheet_id": None,
                "header": header, "grid_cols": int(tab.get("grid_cols") or len(header)), "grid_rows": None,
                "dv": normalize_dv(tab.get("dv") or []), "dv_status": {"status": "ok"},
                "merges": {}, "frozen_rows": None, "frozen_cols": None,
            })
        return {"doc": {"tables": doc_tables}, "support": {"tabs": tabs}, "origin": "legacy"}
    raise ValueError("unrecognized template schema: expected capture v2 or legacy schema_baseline")


# ---------------------------------------------------------------------------
# Support plan
# ---------------------------------------------------------------------------

_SUPPORT_KINDS = ("bi", "l6", "br")
_SUPPORT_LABELS = {"bi": "BI清单", "l6": "L6清单", "br": "业务规则"}
_SUPPORT_SPECS = {"bi": BI_SPECS, "l6": L6_SPECS, "br": BR_SPECS}


def _classify_support_tab(header: list[str]) -> str | None:
    keys = {_norm_key(h) for h in header}
    if "规则编号" in keys or ("规则名称" in keys and "规则描述" in keys):
        return "br"
    if "l6编号" in keys or "l6任务" in keys or "l6作业顺序/操作步骤描述" in keys:
        return "l6"
    if "bi页面名称" in keys or "属性字段名称" in keys or "字段格式" in keys:
        return "bi"
    return None


# Public single-source classifier: sync/format/audit must reuse this instead of
# matching template tab titles.
classify_support_tab = _classify_support_tab


def _section_captured(model: Any, section: str) -> bool:
    fn = getattr(model, "captured", None)
    if callable(fn):
        try:
            return bool(fn(section))
        except Exception:  # noqa: BLE001
            return True
    return True


def _lookups(model: Any) -> dict[str, dict[str, Any]]:
    act_by_id = {a.id: a for a in model.activities}
    act_by_code = {a.code: a for a in model.activities}
    l6_by_id = {t.id: t for t in model.l6_tasks}
    l6_by_code = {t.code: t for t in model.l6_tasks}
    return {"act_by_id": act_by_id, "act_by_code": act_by_code, "l6_by_id": l6_by_id, "l6_by_code": l6_by_code}


def _resolve_activity(ref: Any, look: Mapping[str, Any]) -> Any:
    if not ref:
        return None
    return look["act_by_id"].get(ref) or look["act_by_code"].get(ref)


def _resolve_l6(ref: Any, look: Mapping[str, Any]) -> Any:
    if not ref:
        return None
    return look["l6_by_id"].get(ref) or look["l6_by_code"].get(ref)


_INTERNAL_MARKER_RE = re.compile(
    r"closure_generated|pending_confirmation|closure_kind|generated_values|"
    r"source_l5_ref|source_l5_code|source_row\b", re.IGNORECASE)


def _bi_field_rows(model: Any, look: Mapping[str, Any], scope: str, sheet: str | None,
                   issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    items = list(model.bi_items)
    if items and all((getattr(b, "seq", 0) or 0) > 0 for b in items):
        items = sorted(items, key=lambda b: b.seq)
    # R255: BI rows are canonically ordered by the L5 activity sequence first
    # (R06), preserving BI item order inside the same activity.  Merge projection
    # and support_format writer must share this order or expected_data_merges
    # diverge (e.g. 001 状态信息 placed after 002 in raw seq order).
    try:
        from .support_format import activity_sequence
        _rank = {c: i for i, c in enumerate(activity_sequence(model))}
        _ordered = []
        for _idx, _b in enumerate(items):
            _act = _resolve_activity(_b.l5_ref, look)
            _code = str(getattr(_act, "code", "") or "")
            _ordered.append((_rank.get(_code, len(_rank) + 1), _idx, _b))
        _ordered.sort(key=lambda x: (x[0], x[1]))
        items = [x[2] for x in _ordered]
    except Exception:
        pass
    for i, b in enumerate(items):
        row = i + 2
        values: dict[str, Any] = {
            # BI 序号 is the displayed row ordinal after canonical activity
            # ordering, not the raw source seq (which may be reordered).
            "seq": str(i + 1), "bi_page": b.page, "field_category": b.category, "field_name": b.field_name,
            "field_desc": b.field_desc, "field_format": b.field_format, "editable": b.editable,
            "edit_method": b.edit_method, "required": b.required, "source_type": b.source_type,
            "source": b.source, "remark": b.remark,
        }
        leaked = [k for k, val in values.items()
                  if isinstance(val, str) and _INTERNAL_MARKER_RE.search(val)]
        if leaked:
            issues.append(_issue(
                "internal_marker_leak", scope,
                f"BI 第{i + 1}行（字段 {b.field_name}）人类可见列含内部生成标记：{','.join(leaked)}",
                sheet=sheet, row=row, field=",".join(leaked),
                actual="; ".join(f"{k}={values[k]}" for k in leaked),
                hint="内部provenance只能留在extras/provenance；回产品生成器清理业务列后重生成",
            ))
        act = _resolve_activity(b.l5_ref, look)
        if act is None:
            values["l5"] = None
            if b.l5_ref or b.l5_name:
                issues.append(_issue(
                    "unresolved_activity_ref", scope,
                    f"BI 第{i + 1}行（序号 {b.seq}，字段 {b.field_name}）的 L5 引用无法解析：{b.l5_ref!r}",
                    sheet=sheet, row=row, field="l5", actual=b.l5_ref,
                    hint="确认 FlowModel.bi_items.l5_ref 指向存在的 Activity.id，或修正数据；不编造 L5 编号/名称",
                ))
        else:
            l5_name = b.l5_name or act.name
            values["l5"] = f"{act.code} {l5_name}".strip()
        out.append(values)
    return out


def _l6_field_rows(model: Any, look: Mapping[str, Any], scope: str, sheet: str | None,
                   issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for i, t in enumerate(model.l6_tasks):
        row = i + 2
        act = _resolve_activity(t.l5_ref, look)
        if act is not None:
            l5_code = act.code
            l5_name = t.l5_name or act.name
        else:
            l5_code = None
            l5_name = t.l5_name or ""
            issues.append(_issue(
                "unresolved_activity_ref", scope,
                f"L6 {t.code} 的 L5 引用无法解析：{t.l5_ref!r}",
                sheet=sheet, row=row, field="l5_code", value=t.code, actual=t.l5_ref,
                hint="确认 FlowModel.l6_tasks.l5_ref 指向存在的 Activity.id；不编造 L5 编号",
            ))
        out.append({
            "l5_code": l5_code, "l5_name": l5_name, "business_scenario": t.business_scenario,
            "l6_code": t.code, "task_name": t.task_name, "task_description": t.task_description,
            "responsible_role": t.responsible_role_text, "notify_rule": t.notify_rule,
            "notify_roles": t.notify_role_text, "online": t.online, "ai": t.ai,
            "current_issue": t.current_issue, "design_suggestion": t.design_suggestion, "remark": t.remark,
        })
    return out


def _br_field_rows(model: Any, look: Mapping[str, Any], scope: str, sheet: str | None,
                   issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    # R35 (Round54 user rule): 业务规则表所属L5/L6必须写「编号+名称」，不能只写编号。
    _acts_by_code = {str(a.code): a for a in getattr(model, "activities", []) or []}
    _l6_by_code = {str(x.code): x for x in getattr(model, "l6_tasks", []) or []}

    def _l5_display(code: str) -> str:
        c = str(code)
        a = _acts_by_code.get(c)
        return f"{c} {a.name}" if a is not None and getattr(a, "name", "") else c

    def _l6_display(code: str) -> str:
        c = str(code)
        t = _l6_by_code.get(c)
        nm = getattr(t, "task_name", "") if t is not None else ""
        return f"{c} {nm}" if nm else c

    for i, br in enumerate(model.business_rules):
        row = i + 2
        act = _resolve_activity(br.owning_l5_ref, look) if br.owning_l5_ref else None
        l6 = _resolve_l6(br.owning_l6_ref, look) if br.owning_l6_ref else None
        owning_l5: Any = _l5_display(act.code) if act is not None else ("" if not br.owning_l5_ref else None)
        owning_l6: Any = _l6_display(l6.code) if l6 is not None else ("" if not br.owning_l6_ref else None)
        # Preserve multi-activity ownership only when the model explicitly carries
        # the approved display code lists (FlowModel owning_* is singular; the
        # converter stores all owning codes in extras). Legacy flow2 models keep
        # their single owning_* display values unchanged.
        _extras = getattr(br, "extras", None) or {}
        _l5codes = _extras.get("owning_l5_codes") if isinstance(_extras, Mapping) else None
        _l6codes = _extras.get("owning_l6_codes") if isinstance(_extras, Mapping) else None
        if isinstance(_l5codes, (list, tuple)) and _l5codes:
            owning_l5 = "、".join(_l5_display(x) for x in _l5codes)
        if isinstance(_l6codes, (list, tuple)) and _l6codes:
            owning_l6 = "、".join(_l6_display(x) for x in _l6codes)
        if br.owning_l5_ref and act is None:
            issues.append(_issue(
                "unresolved_activity_ref", scope,
                f"业务规则 {br.code} 的所属L5引用无法解析：{br.owning_l5_ref!r}",
                sheet=sheet, row=row, field="owning_l5", value=br.code, actual=br.owning_l5_ref,
                hint="确认 BusinessRule.owning_l5_ref 指向存在的 Activity.id；不编造所属 L5",
            ))
        if br.owning_l6_ref and l6 is None:
            issues.append(_issue(
                "unresolved_l6_ref", scope,
                f"业务规则 {br.code} 的所属L6引用无法解析：{br.owning_l6_ref!r}",
                sheet=sheet, row=row, field="owning_l6", value=br.code, actual=br.owning_l6_ref,
                hint="确认 BusinessRule.owning_l6_ref 指向存在的 L6Task.id；不编造所属 L6",
            ))
        out.append({
            "rule_no": br.code, "owning_l5": owning_l5, "owning_l6": owning_l6,
            "name": br.name, "description": br.description, "is_it": br.is_it,
        })
    return out


_FIELD_ROW_BUILDERS = {"bi": _bi_field_rows, "l6": _l6_field_rows, "br": _br_field_rows}


def _materialize_rows(cols: list[dict[str, Any]], field_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for i, frow in enumerate(field_rows):
        values = [frow.get(c["field"]) if c.get("field") else None for c in cols]
        rows.append({
            "data_row": i + 1,
            "sheet_row": i + 2,
            "values": values,
            "values_by_field": {c["field"]: frow.get(c["field"]) for c in cols if c.get("field")},
        })
    return rows


def _validate_dv(
    cols: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    dvs: Iterable[Mapping[str, Any]] | None,
    *,
    scope: str,
    sheet: str,
    dv_status: Mapping[str, Any] | None,
    issues: list[dict[str, Any]],
    advisories: list[dict[str, Any]],
) -> None:
    if dv_status is not None and dv_status.get("status", "ok") != "ok":
        issues.append(_issue(
            "template_dv_unreadable", scope,
            f"模板页签「{sheet}」DV 不可读（{dv_status.get('reason')}），无法校验单元格合法性",
            sheet=sheet, actual=dv_status, hint="重新只读捕获模板 schema 或修复 DV 查询范围后再生成写计划",
        ))
        return
    dvs_list = list(dvs or [])
    for row in rows:
        for col in cols:
            if not col.get("field"):
                continue
            val = row["values_by_field"].get(col["field"])
            if val is None:
                continue
            dv = dv_lookup(dvs_list, col["index"], row["sheet_row"])
            if dv is None:
                continue
            if str(val) not in dv["options"]:
                issues.append(_issue(
                    "dv_illegal", scope,
                    f"值 {val!r} 不在模板单元格 {col['letter']}{row['sheet_row']} 的 DV 选项 {dv['options']} 内",
                    sheet=sheet, row=row["sheet_row"], column=_colref(col), field=col["field"],
                    value=val, expected=dv["options"], actual=val,
                    hint="按模板 DV 允许值修正模型/映射或等待模板版本化；禁止写入非法值",
                ))
    # template DV row-range gaps for columns that declare list DV somewhere
    for col in cols:
        if not col.get("field"):
            continue
        has_dv = False
        for d in dvs_list:
            if str(d.get("type", "")).lower() != "list":
                continue
            for rng in d.get("ranges") or []:
                try:
                    p = parse_a1_range(str(rng))
                except ValueError:
                    continue
                if p["c1"] <= col["index"] <= p["c2"]:
                    has_dv = True
                    break
            if has_dv:
                break
        if not has_dv:
            continue
        uncovered = [row["sheet_row"] for row in rows if dv_lookup(dvs_list, col["index"], row["sheet_row"]) is None]
        if uncovered:
            advisories.append(_issue(
                "dv_uncovered", scope,
                f"模板 DV 未覆盖「{col['header']}」列的 {len(uncovered)} 个数据行（行 {uncovered[0]}..{uncovered[-1]}）："
                "这些值未被模板下拉约束（不是非法值，是模板覆盖缺口），需业务确认超 DV 行策略或模板版本化",
                sheet=sheet, column=_colref(col), field=col["field"],
                covered_rows=len(rows) - len(uncovered), uncovered_rows=len(uncovered),
                first_uncovered_row=uncovered[0], last_uncovered_row=uncovered[-1],
                rows=uncovered[:120],
                hint="把模板 DV 范围扩到全部数据行，或由业务书面接受超出 DV 区域的行",
            ))


def _l6_expected_merges(cols: list[dict[str, Any]], rows: list[dict[str, Any]]) -> list[list[int]]:
    """Data-area merges for L6: A/B per consecutive L5 group, C when the group's business scenario is identical."""
    by_field = {c["field"]: c for c in cols if c.get("field")}
    l5c = by_field.get("l5_code")
    l5n = by_field.get("l5_name")
    biz = by_field.get("business_scenario")
    if not (l5c and l5n and biz) or not rows:
        return []
    merges: list[list[int]] = []
    n = len(rows)
    biz_all = {rows[k]["values_by_field"].get("business_scenario") for k in range(n)}
    whole_biz_merge = (
        n > 1 and len(biz_all) == 1
        and any(str(v or "").strip() for v in biz_all)
    )
    if whole_biz_merge:
        # one business-scenario value for the whole column: merge the full data range
        merges.append([rows[0]["sheet_row"] - 1, biz["index"] - 1, rows[-1]["sheet_row"] - 1, biz["index"] - 1])
    i = 0
    while i < n:
        j = i + 1
        while j < n and rows[j]["values_by_field"].get("l5_code") == rows[i]["values_by_field"].get("l5_code"):
            j += 1
        if j - i > 1:
            r1 = rows[i]["sheet_row"] - 1
            r2 = rows[j - 1]["sheet_row"] - 1
            cols: list[tuple[dict[str, Any], bool]] = [(l5c, True), (l5n, True)]
            if not whole_biz_merge:
                cols.append((biz, len({rows[k]["values_by_field"].get("business_scenario") for k in range(i, j)}) == 1))
            for col, cond in cols:
                if cond:
                    merges.append([r1, col["index"] - 1, r2, col["index"] - 1])
        i = j
    return sorted(merges)


def _plan_support(model: Any, template: Mapping[str, Any], config: ProjectionConfig,
                  issues: list[dict[str, Any]], advisories: list[dict[str, Any]]) -> dict[str, Any]:
    look = _lookups(model)
    tabs = template["support"]["tabs"]
    detected: dict[str, list[dict[str, Any]]] = {}
    for tab in tabs:
        kind = _classify_support_tab(tab.get("header") or [])
        if kind:
            detected.setdefault(kind, []).append(tab)
    plan_tabs: list[dict[str, Any]] = []
    for kind in _SUPPORT_KINDS:
        scope = "support." + kind
        title_override = config.support_tabs.get(kind)
        title = title_override or (_SUPPORT_LABELS[kind])
        candidates = [t for t in tabs if t.get("title") == title_override] if title_override else detected.get(kind, [])
        if not candidates:
            issues.append(_issue(
                "support_tab_not_found", scope,
                f"模板支撑表中找不到 {kind.upper()} 页签（按列头签名检测）",
                expected=_SUPPORT_LABELS[kind], hint="核对模板页签与列头，或在 ProjectionConfig.support_tabs 显式指定页签名",
            ))
            plan_tabs.append({"key": kind, "title": None, "found": False, "rows": [], "row_count": 0,
                              "columns": [], "header": [], "expected_data_merges": [], "writes": []})
            continue
        if len(candidates) > 1:
            issues.append(_issue(
                "support_tab_ambiguous", scope,
                f"模板支撑表中有多个页签匹配 {kind.upper()} 列头签名：{[c.get('title') for c in candidates]}",
                hint="在 ProjectionConfig.support_tabs 显式指定页签名，避免猜测",
            ))
        tab = candidates[0]
        sheet_title = str(tab.get("title") or "")
        specs = _SUPPORT_SPECS[kind]
        cols, missing = _map_columns(tab.get("header") or [], specs)
        if missing:
            alias_by_field = {f: a for f, a in specs}
            for field_name in missing:
                issues.append(_issue(
                    "template_missing_column", scope,
                    f"模板页签「{sheet_title}」缺少列：{alias_by_field[field_name][0]}（字段 {field_name}）",
                    sheet=sheet_title, field=field_name, expected=alias_by_field[field_name][0], actual=None,
                    hint="模板列头不满足映射要求；不按列号猜测、不跳过写入所需字段",
                ))
        for col in cols:
            if col["status"] == "unmapped":
                issues.append(_issue(
                    "unmapped_template_column", scope,
                    f"模板页签「{sheet_title}」第{col['index']}列列头 {col['header']!r} 无法映射到字段（不猜测、不写值）",
                    sheet=sheet_title, column=_colref(col), actual=col["header"],
                    hint="在映射配置中登记该列头，或确认模板是否多出未知列",
                ))
        section = {"bi": "bi_items", "l6": "l6", "br": "business_rules"}[kind]
        if not _section_captured(model, section):
            issues.append(_issue(
                "model_section_not_captured", scope,
                f"FlowModel 未捕获 {section} 段（captured_sections 缺失），不能把空列表当作「无数据」生成 {kind.upper()} 写计划",
                sheet=sheet_title, field=section, expected=f"captured_sections 含 {section}", actual="not captured",
                hint="从包含该段的源重新加载模型（如 flow2 closed model）；或明确只投影已捕获部分并经人工确认",
            ))
        field_rows = _FIELD_ROW_BUILDERS[kind](model, look, scope, sheet_title, issues)
        rows = _materialize_rows(cols, field_rows)
        _validate_dv(cols, rows, tab.get("dv"), scope=scope, sheet=sheet_title,
                     dv_status=tab.get("dv_status"), issues=issues, advisories=advisories)
        if kind == "l6":
            merges = _l6_expected_merges(cols, rows)
        elif kind == "bi":
            # BI display groups (L5 / BI page / field category): all repeated
            # consecutive blocks are merged on EVERY flow (not only employee-style).
            # Compute from the projected rows using the product's canonical business
            # run key (B=L5, C=page across adjacent activities, D=category within page).
            from .support_format import _bi_runs
            _mat = [[str(x if x is not None else "") for x in (r.get("values") or [])] for r in rows]
            merges = []
            for _c in (1, 2, 3):
                if not _mat or _c >= len(_mat[0]):
                    continue
                for _i, _j in _bi_runs(_mat, _c):
                    if _j - _i > 1:
                        merges.append([int(rows[_i]["sheet_row"]) - 1, _c, int(rows[_j - 1]["sheet_row"]) - 1, _c])
            merges = sorted(merges)
        else:
            merges = []
        plan_tabs.append({
            "key": kind,
            "title": sheet_title,
            "found": True,
            "sheet_id": tab.get("sheet_id"),
            "header": list(tab.get("header") or []),
            "grid_cols": tab.get("grid_cols"),
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "dv": copy.deepcopy(list(tab.get("dv") or [])),
            "dv_status": copy.deepcopy(tab.get("dv_status") or {"status": "ok"}),
        "expected_data_merges": merges,
        # BI tabs may carry pre-existing vertical merge groups (employee-style);
        # the projection does not own BI merges, so the writer must preserve them.
        "preserve_merges": kind == "bi",
        "writes": [],
        })
    return {"tabs": plan_tabs}


# ---------------------------------------------------------------------------
# Scene plan
# ---------------------------------------------------------------------------


def _scene_activity_columns(model: Any) -> list[dict[str, Any]]:
    cols: list[dict[str, Any]] = []
    scene_cols = list(getattr(model, "scene_columns", []) or [])
    if scene_cols:
        for sc in scene_cols:
            act = _resolve_activity(sc.activity_ref, _lookups(model))
            # Activity code/name are authoritative on the Activity entity.
            # Presentation code is always the two-digit 01..99 business code;
            # internal model codes such as A01 remain on Activity/source_code.
            raw_code = act.code if act is not None else sc.code
            _m = re.match(r"^[A-Za-z]+0*(\d{1,2})$", str(raw_code or "").strip())
            code = f"{int(_m.group(1)):02d}" if _m else raw_code
            name = act.name if act is not None else (sc.name or "")
            title = f"{code} {name}".strip()
            raw_title = str(sc.title or "").strip()
            raw_canonical = f"{raw_code} {name}".strip()
            irregular = bool(raw_title and raw_title not in (title, raw_canonical))
            cols.append({
                "code": code, "source_code": raw_code, "name": name, "title": title,
                "title_irregular": irregular,
                "role_text": sc.role_text, "activity_ref": sc.activity_ref,
            })
    else:
        for a in model.activities:
            cols.append({
                "code": a.code, "name": a.name, "title": f"{a.code} {a.name}".strip(),
                "role_text": a.role_text, "activity_ref": a.id,
            })
    return cols


_SCENE_META_GETTERS = {
    "seq": lambda s, i: str(s.seq or i + 1),
    "name": lambda s, i: s.name,
    "trigger": lambda s, i: s.trigger,
    "approval_route": lambda s, i: s.approval_route,
    "cross_level": lambda s, i: s.cross_level,
    "criteria": lambda s, i: s.criteria,
    "example": lambda s, i: s.example,
}


def _plan_scene(model: Any, scene_layout: Mapping[str, Any] | None, config: ProjectionConfig,
                issues: list[dict[str, Any]], advisories: list[dict[str, Any]]) -> dict[str, Any]:
    scope = "scene"
    layout = dict(scene_layout or {})
    header_source = layout.get("header")
    if header_source:
        header = normalize_header(header_source)
        layout_source = "template"
    else:
        header = list(DEFAULT_SCENE_META_HEADERS)
        layout_source = "default"
    meta_count = config.scene_meta_col_count or layout.get("meta_col_count") or 4
    try:
        meta_count = int(meta_count)
    except (TypeError, ValueError):
        meta_count = 4
    columns: list[dict[str, Any]] = []
    meta_fields: dict[int, str] = {}
    for i in range(meta_count):
        h = header[i] if i < len(header) else ""
        field_name = _match_field(h, SCENE_META_SPECS)
        if field_name is None:
            issues.append(_issue(
                "scene_meta_unmapped", scope,
                f"场景清单第{i + 1}列元信息表头 {h!r} 无法映射到场景字段（序号/名称/触发/审批路径/跨层级等）",
                sheet=layout.get("sheet_title"), row=2, column={"index": i + 1, "letter": col_letter(i + 1), "name": h or None},
                actual=h, hint="场景清单前 4 列应为 4 元信息表头；按真实表头映射，不按列号猜字段",
            ))
            columns.append({"index": i + 1, "letter": col_letter(i + 1), "kind": "meta", "header": h,
                            "field": None, "status": "unmapped"})
        else:
            meta_fields[i] = field_name
            columns.append({"index": i + 1, "letter": col_letter(i + 1), "kind": "meta", "header": h,
                            "field": field_name, "status": "mapped"})
    activity_cols = _scene_activity_columns(model)
    layout_activity_headers = header[meta_count:] if len(header) > meta_count else []
    planned_titles = [c["title"] for c in activity_cols]
    if layout_source == "template" and layout_activity_headers != planned_titles:
        advisories.append(_issue(
            "scene_activity_headers_refresh", scope,
            f"模板场景表活动列头（{len(layout_activity_headers)} 列）与当前模型活动列（{len(planned_titles)} 列）不同；"
            "场景清单是灵活表，写计划会按模型重写第2行活动列头与第3行责任角色",
            sheet=layout.get("sheet_title"), expected=planned_titles, actual=layout_activity_headers,
        ))
    for j, ac in enumerate(activity_cols):
        idx = meta_count + 1 + j
        col = {
            "index": idx, "letter": col_letter(idx), "kind": "activity", "header": ac["title"],
            "field": None, "status": "mapped", "activity_code": ac["code"],
            "activity_ref": ac["activity_ref"], "role_text": ac["role_text"],
        }
        if ac.get("source_code") != ac["code"]:
            col["source_code"] = ac.get("source_code")
        if ac.get("title_irregular"):
            col["title_irregular"] = True
        columns.append(col)
    header_values: list[Any] = []
    role_values: list[Any] = []
    for i in range(meta_count):
        header_values.append(header[i] if i < len(header) else None)
        role_values.append("")
    for ac in activity_cols:
        header_values.append(ac["title"])
        role_values.append(ac["role_text"])
    rows: list[dict[str, Any]] = []
    check_count = 0
    for i, s in enumerate(model.scenes):
        sheet_row = 4 + i
        row_values: list[Any] = []
        meta_values: dict[str, Any] = {}
        for j in range(meta_count):
            field_name = meta_fields.get(j)
            if field_name is None:
                row_values.append(None)
            else:
                val = _SCENE_META_GETTERS[field_name](s, i)
                row_values.append(val)
                meta_values[field_name] = val
        ticked = set(s.activity_refs or [])
        matrix_row = ((s.extras or {}).get("matrix_row") or {}) if isinstance(s.extras, Mapping) else {}
        marks: dict[str, str] = {}
        for ac in activity_cols:
            ref = ac["activity_ref"]
            tick = bool(ref and ref in ticked)
            if not ticked and matrix_row:
                tick = bool(matrix_row.get(ac["code"]))
            mark = config.checkmark if tick else ""
            marks[ac.get("source_code") or ac["code"]] = mark
            row_values.append(mark)
            if mark:
                check_count += 1
        rows.append({
            "sheet_row": sheet_row,
            "values": row_values,
            "meta": meta_values,
            "marks": marks,
            "by_column": {columns[k]["letter"]: row_values[k] for k in range(len(columns))},
            "scenario": {"code": s.code, "name": s.name},
        })
    sheet = layout.get("sheet_title")
    plan = {
        "layout_source": layout_source,
        "sheet_title": sheet,
        "sheet_id": layout.get("sheet_id"),
        "meta_col_count": meta_count,
        "columns": columns,
        "header": header_values,
        "role_row_values": role_values,
        "header_row": 2,
        "role_row": 3,
        "first_data_row": 4,
        "rows": rows,
        "row_count": len(rows),
        "checkmark_count": check_count,
        "checkmark": config.checkmark,
        "writes": [],
    }
    if layout.get("role_row") is not None:
        actual_roles = [norm_text(x) for x in (layout.get("role_row") or [])][: len(columns)]
        if actual_roles and actual_roles != [norm_text(x) for x in role_values]:
            plan["template_role_row"] = [norm_text(x) for x in (layout.get("role_row") or [])]
    return plan


# ---------------------------------------------------------------------------
# Doc plan
# ---------------------------------------------------------------------------

_DOC_KINDS = ("kcp", "roles", "l5", "kpi")
_DOC_LABELS = {
    "kcp": "关键风险控制点（KCP）",
    "roles": "流程角色职责",
    "l5": "L5活动说明",
    "kpi": "流程绩效指标（KPI）",
}
_DOC_SPECS = {"kcp": KCP_SPECS, "roles": ROLES_SPECS, "l5": L5_DOC_SPECS, "kpi": KPI_SPECS}


def _classify_doc_table(header: list[str]) -> str | None:
    keys = {_norm_key(h) for h in header}
    if "质量与风险控制要求" in keys and ("活动编号" in keys or "活动名称" in keys):
        return "kcp"
    if "角色名称" in keys or "授权规则" in keys:
        return "roles"
    if "活动描述" in keys and "责任角色" in keys:
        return "l5"
    if "指标名称" in keys or ("指标定义" in keys and "目标值" in keys):
        return "kpi"
    return None


def _doc_field_rows(kind: str, model: Any, look: Mapping[str, Any], scope: str, table_label: str,
                    issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if kind == "kcp":
        items = sorted(model.kcps, key=lambda k: (k.seq or 0))
        rich_kcp = (str(((getattr(model, "extras", None) or {}).get("kcp_projection_profile") or ""))
                    == "risk_objective_ppi_v1")
        ppi_by_ref = {}
        for p in (getattr(model, "ppis", None) or []):
            for key in (getattr(p, "id", ""), getattr(p, "code", "")):
                if key:
                    ppi_by_ref[str(key)] = p
        for i, k in enumerate(items):
            row = i + 2
            act = _resolve_activity(k.activity_ref, look)
            code = act.code if act is not None else None
            name = k.activity_name or (act.name if act is not None else "")
            if code is None:
                issues.append(_issue(
                    "unresolved_activity_ref", scope,
                    f"KCP {k.code or i + 1}（{k.activity_name}）的活动引用无法解析：{k.activity_ref!r}",
                    table=table_label, row=row, field="activity_code", actual=k.activity_ref,
                    hint="确认 FlowModel.kcps.activity_ref 指向存在的 Activity.id；不编造 KCP 活动编号",
                ))
            control_text = str(getattr(k, "control_requirement", "") or "")
            if rich_kcp:
                control_parts = []
                if str(getattr(k, "risk", "") or "").strip():
                    control_parts.append("风险：" + str(k.risk).strip())
                if str(getattr(k, "control_objective", "") or "").strip():
                    control_parts.append("控制目标：" + str(k.control_objective).strip())
                if control_text.strip():
                    control_parts.append("控制要求：" + control_text.strip())
                if control_parts:
                    control_text = "\n".join(control_parts)
            support_text = str(getattr(k, "ppi_support_text", "") or "").strip()
            if not support_text:
                labels = []
                for ref in (getattr(k, "ppi_refs", None) or []):
                    ref_s = str(ref if ref is not None else "").strip()
                    if not ref_s:
                        continue
                    p = ppi_by_ref.get(ref_s)
                    if p is not None:
                        label = f"{getattr(p, 'code', '') or ''} {getattr(p, 'name', '') or ''}".strip()
                        labels.append(label or f"未解析PPI：{ref_s}")
                    else:
                        labels.append(f"未解析PPI：{ref_s}")
                support_text = "；".join(x for x in labels if x)
            out.append({
                "activity_code": code, "activity_name": name,
                "control_requirement": control_text, "ppi_support_text": support_text,
            })
    elif kind == "roles":
        for i, r in enumerate(model.roles):
            seq = r.code.strip() if isinstance(r.code, str) and r.code.strip().isdigit() else str(i + 1)
            out.append({
                "seq": seq, "name": r.name, "duties": _numbered(r.duties),
                "positions": "\n".join(str(x) for x in (r.positions or [])),
                "authorization_rules": _numbered(r.authorization_rules),
            })
    elif kind == "l5":
        for a in model.activities:
            out.append({
                "code": a.code, "name": a.name, "description": a.description, "role_text": a.role_text,
                "inputs": "\n".join(str(x) for x in (a.inputs or [])),
                "outputs": "\n".join(str(x) for x in (a.outputs or [])),
            })
    elif kind == "kpi":
        items = list(model.metrics)
        if items and all((getattr(m, "seq", 0) or 0) > 0 for m in items):
            items = sorted(items, key=lambda m: m.seq)
        for m in items:
            out.append({
                "seq": str(m.seq), "name": m.name, "definition": m.definition, "purpose": m.purpose,
                "target": m.target, "responsible_role": m.responsible_role_text, "metric_type": m.metric_type,
                "formula": m.formula, "scope": m.scope, "frequency": m.frequency, "dimension": m.dimension,
                "unit": m.unit, "maturity": m.maturity, "data_source": m.data_source,
            })
    return out


def _plan_doc(model: Any, template: Mapping[str, Any], config: ProjectionConfig,
              issues: list[dict[str, Any]], advisories: list[dict[str, Any]]) -> dict[str, Any]:
    look = _lookups(model)
    tables = template["doc"]["tables"]
    detected: dict[str, list[dict[str, Any]]] = {}
    for tab in tables:
        kind = _classify_doc_table(tab.get("header") or [])
        if kind:
            detected.setdefault(kind, []).append(tab)
    plan_tables: list[dict[str, Any]] = []
    for kind in _DOC_KINDS:
        scope = "doc." + kind
        label = _DOC_LABELS[kind]
        override_block = config.doc_tables.get(kind)
        if override_block:
            candidates = [t for t in tables if t.get("block_id") == override_block]
            if not candidates:
                candidates = [t for t in tables if t.get("index") == override_block]
        else:
            candidates = detected.get(kind, [])
        if not candidates:
            issues.append(_issue(
                "doc_table_not_found", scope,
                f"模板流程文档中找不到受保护表「{label}」（按列头签名检测）",
                expected=label, hint="核对模板文档四表表头，或在 ProjectionConfig.doc_tables 显式指定 block_id",
            ))
            plan_tables.append({"key": kind, "label": label, "found": False, "rows": [], "row_count": 0,
                                "columns": [], "header": [], "writes": []})
            continue
        if len(candidates) > 1:
            issues.append(_issue(
                "doc_table_ambiguous", scope,
                f"模板文档中有多张表匹配「{label}」列头签名：{[c.get('block_id') for c in candidates]}",
                hint="在 ProjectionConfig.doc_tables 显式指定 block_id，避免猜测",
            ))
        tab = candidates[0]
        specs = _DOC_SPECS[kind]
        cols, missing = _map_columns(tab.get("header") or [], specs)
        if missing:
            alias_by_field = {f: a for f, a in specs}
            for field_name in missing:
                issues.append(_issue(
                    "template_missing_column", scope,
                    f"文档表「{label}」缺少列：{alias_by_field[field_name][0]}（字段 {field_name}）",
                    table=label, field=field_name, expected=alias_by_field[field_name][0], actual=None,
                    hint="模板列头不满足映射要求；不按列号猜测、不跳过写入所需字段",
                ))
        for col in cols:
            if col["status"] == "unmapped":
                issues.append(_issue(
                    "unmapped_template_column", scope,
                    f"文档表「{label}」第{col['index']}列列头 {col['header']!r} 无法映射到字段（不猜测、不写值）",
                    table=label, column=_colref(col), actual=col["header"],
                    hint="在映射配置中登记该列头，或确认模板是否多出未知列",
                ))
        section = {"kcp": "kcps", "roles": "roles", "l5": "activities", "kpi": "metrics"}[kind]
        if not _section_captured(model, section):
            issues.append(_issue(
                "model_section_not_captured", scope,
                f"FlowModel 未捕获 {section} 段（captured_sections 缺失），不能把空列表当作「无数据」生成「{label}」写计划",
                table=label, field=section, expected=f"captured_sections 含 {section}", actual="not captured",
                hint="从包含该段的源重新加载模型，或明确只投影已捕获部分并经人工确认",
            ))
        field_rows = _doc_field_rows(kind, model, look, scope, label, issues)
        rows = _materialize_rows(cols, field_rows)
        current_total = tab.get("row_count")
        target_total = 1 + len(rows)
        plan_tables.append({
            "key": kind,
            "label": label,
            "found": True,
            "index": tab.get("index"),
            "block_id": tab.get("block_id"),
            "header": list(tab.get("header") or []),
            "cols": tab.get("cols"),
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "template_total_rows": current_total,
            "target_total_rows": target_total,
            "row_ops": {
                "insert_rows": max(0, target_total - int(current_total)) if current_total is not None else None,
                "delete_rows": max(0, int(current_total) - target_total) if current_total is not None else None,
            } if current_total is not None else None,
            "writes": [],
        })
    return {"tables": plan_tables, "writes": []}


# ---------------------------------------------------------------------------
# Plan assembly
# ---------------------------------------------------------------------------


def build_write_plan(
    model: Any,
    template: Mapping[str, Any],
    *,
    scene_layout: Mapping[str, Any] | None = None,
    config: ProjectionConfig | None = None,
) -> dict[str, Any]:
    """Build a deterministic pure-data write plan from FlowModel + template schema."""
    if not hasattr(model, "activities") or not hasattr(model, "bi_items"):
        raise TypeError("model must be a FlowModel (flow_expert_core.model.FlowModel)")
    cfg = config or ProjectionConfig()
    tpl = normalize_template(template)
    issues: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = []

    support = _plan_support(model, tpl, cfg, issues, advisories)
    scene = _plan_scene(model, scene_layout, cfg, issues, advisories)
    doc = _plan_doc(model, tpl, cfg, issues, advisories)
    # UAT-R04: template instructions / placeholder notes never enter projected cell values
    try:
        from .doc_render import sanitize_plan_template_notes
        template_notes_filtered = sanitize_plan_template_notes({"support": support, "doc": doc})
    except Exception:  # noqa: BLE001 - filter must never break projection
        template_notes_filtered = 0

    ready = not issues
    if ready:
        for tab in support["tabs"]:
            rows = tab.get("rows") or []
            if rows:
                last_col = col_letter(len(tab["columns"]))
                last_row = rows[-1]["sheet_row"]
                tab["writes"] = [{
                    "op": "values_batch_update",
                    "sheet": tab["title"],
                    "sheet_id": tab.get("sheet_id"),
                    "range": f"A2:{last_col}{last_row}",
                    "row_start": 2,
                    "row_end": last_row,
                    "values": [r["values"] for r in rows],
                    "expected_data_merges": tab.get("expected_data_merges") or [],
                }]
        if scene.get("rows") is not None:
            width = len(scene["columns"])
            header_vals = list(scene["header"])
            role_vals = list(scene["role_row_values"])
            body = [list(r["values"]) for r in scene["rows"]]
            n = 2 + len(body)
            if width:
                scene["writes"] = [{
                    "op": "values_batch_update",
                    "sheet": scene.get("sheet_title"),
                    "sheet_id": scene.get("sheet_id"),
                    "range": f"A2:{col_letter(width)}{1 + n}",
                    "row_start": 2,
                    "row_end": 1 + n,
                    "values": [header_vals, role_vals] + body,
                    "expected_data_merges": [],
                }]
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "status": "ready" if ready else "needs_review",
        "ok": ready,
        "executable": ready,
        "needs_review": issues,
        "advisories": advisories,
        "process": {"code": getattr(model.process, "code", ""), "name": getattr(model.process, "name", "")},
        "model": {
            "content_hash": model.content_hash() if hasattr(model, "content_hash") else _sha(model.to_dict()),
            "counts": {
                "roles": len(model.roles), "activities": len(model.activities), "scenes": len(model.scenes),
                "kcps": len(model.kcps), "metrics": len(model.metrics), "l6_tasks": len(model.l6_tasks),
                "bi_items": len(model.bi_items), "business_rules": len(model.business_rules),
            },
        },
        "template": {
            "origin": tpl.get("origin"),
            "doc_tables": len(tpl["doc"]["tables"]),
            "support_tabs": [t.get("title") for t in tpl["support"]["tabs"]],
        },
        "support": support,
        "scene": scene,
        "doc": doc,
    }
    support_rows = {t["key"]: t.get("row_count", 0) for t in support["tabs"]}
    plan["summary"] = {
        "support_rows": support_rows,
        "scene": {"columns": len(scene["columns"]), "activity_columns": sum(1 for c in scene["columns"] if c.get("kind") == "activity"),
                  "scenarios": scene.get("row_count", 0), "checkmarks": scene.get("checkmark_count", 0)},
        "doc_rows": {t["key"]: t.get("row_count", 0) for t in doc["tables"]},
        "needs_review": len(issues),
        "advisories": len(advisories),
        "write_ops": sum(len(t.get("writes") or []) for t in support["tabs"]) + len(scene.get("writes") or []),
    }
    plan["plan_sha256"] = _sha(plan)
    return plan


def projection_expectation(plan: Mapping[str, Any]) -> dict[str, list[list[int]]]:
    """Data-area merge expectations derived from a write plan (for SchemaGuard projection=)."""
    out: dict[str, list[list[int]]] = {}
    for tab in (plan.get("support") or {}).get("tabs") or []:
        title = tab.get("title")
        if title:
            out[str(title)] = normalize_merges(tab.get("expected_data_merges") or [])
    return out


# ---------------------------------------------------------------------------
# Read-only snapshot
# ---------------------------------------------------------------------------


def read_online_snapshot(
    adapter: Any,
    doc_token: str,
    support_token: str,
    scene_token: str | None = None,
    *,
    max_rows: int = 500,
    scene_max_rows: int = 200,
) -> dict[str, Any]:
    """Read-only snapshot of doc tables, support tabs and scene sheet values."""
    meta = adapter.get_doc_meta(doc_token) or {}
    blocks = adapter.list_doc_blocks(doc_token)
    parsed = parse_doc_tables(blocks, doc_token)
    doc = {
        "token": doc_token,
        "revision": meta.get("revision_id"),
        "title": meta.get("title") or "",
        "tables": [
            {"block_id": t["block_id"], "index": t["index"], "header": t["header"],
             "cols": t["col_size"], "rows": t["rows"]}
            for t in parsed
        ],
    }
    sheets = adapter.get_sheets(support_token) or []
    indexed = list(enumerate(sheets))
    indexed.sort(key=lambda p: (p[1].get("index") if isinstance(p[1].get("index"), int) else 10**6, p[0]))
    tabs: list[dict[str, Any]] = []
    for _pos, s in indexed:
        sid = s.get("sheet_id")
        gp = s.get("grid_properties") or {}
        cols = int(gp.get("column_count") or 0)
        rows = int(gp.get("row_count") or 0)
        cap = min(rows, max_rows) if rows else 0
        vals = adapter.get_values(support_token, sid, f"A1:{col_letter(max(cols, 1))}{max(cap, 1)}") if sid and cols else []
        matrix = [[clean_cell(x) for x in (r or [])] for r in vals]
        tabs.append({
            "title": s.get("title") or "",
            "sheet_id": sid,
            "index": s.get("index"),
            "grid_rows": rows,
            "grid_cols": cols,
            "header": normalize_header(matrix[0] if matrix else []),
            "values": matrix,
            "merges": normalize_merges(s.get("merges") or []),
            "frozen_rows": gp.get("frozen_row_count"),
            "frozen_cols": gp.get("frozen_column_count"),
            "truncated": bool(rows > cap),
        })
    scene: dict[str, Any] | None = None
    if scene_token:
        scene_sheets = adapter.get_sheets(scene_token) or []
        if scene_sheets:
            info = next((s for s in scene_sheets if s.get("title") == "流程场景清单"), None)
            if info is None:
                info = sorted(scene_sheets, key=lambda s: (s.get("index") if isinstance(s.get("index"), int) else 10**6))[0]
            sid = info.get("sheet_id")
            gp = info.get("grid_properties") or {}
            cols = int(gp.get("column_count") or 0)
            rows = int(gp.get("row_count") or 0)
            cap = min(rows, scene_max_rows) if rows else 1
            vals = adapter.get_values(scene_token, sid, f"A1:{col_letter(max(cols, 1))}{max(cap, 1)}") if sid and cols else []
            matrix = [[clean_cell(x) for x in (r or [])] for r in vals]
            scene = {
                "sheet_id": sid,
                "sheet_title": info.get("title") or "",
                "grid_rows": rows,
                "grid_cols": cols,
                "values": matrix,
                "header": normalize_header(matrix[1] if len(matrix) > 1 else []),
                "role_row": matrix[2] if len(matrix) > 2 else [],
                "merges": normalize_merges(info.get("merges") or []),
                "truncated": bool(rows > cap),
            }
    return {"schema": READBACK_SCHEMA, "doc": doc, "support": {"tabs": tabs}, "scene": scene}


# ---------------------------------------------------------------------------
# Readback verifier
# ---------------------------------------------------------------------------


def _mk_diff(scope: str, dtype: str, message: str, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"scope": scope, "type": dtype, "message": message}
    for k in ("sheet", "table", "row", "column", "letter", "header", "field", "expected", "actual"):
        if k in kw:
            d[k] = kw[k]
    for k, v in kw.items():
        if k not in d:
            d[k] = v
    return d


def _is_mark(value: Any) -> bool:
    return str(value).replace("\ufe0f", "").strip() in {m.replace("\ufe0f", "") for m in _MARK_VARIANTS}


def _mark_eq(expected: Any, actual: Any) -> bool:
    e = clean_cell(expected)
    a = clean_cell(actual) if actual is not None else ""
    if _is_mark(e):
        return _is_mark(a)
    return e.strip() == a.strip()


def _expand_merges(matrix: list[list[str]], merges: Iterable[Any] | None) -> list[list[str]]:
    """Propagate top-left value across merged regions (Feishu returns blanks for covered cells)."""
    regs = normalize_merges(merges or [])
    if not regs:
        return matrix
    rows = [list(r) for r in matrix]
    for r1, c1, r2, c2 in regs:
        if r1 >= len(rows):
            continue
        top = rows[r1][c1] if c1 < len(rows[r1]) else ""
        for r in range(r1, min(r2 + 1, len(rows))):
            need = max(len(rows[r]), c2 + 1)
            if len(rows[r]) < need:
                rows[r].extend([""] * (need - len(rows[r])))
            for c in range(c1, c2 + 1):
                rows[r][c] = top
    return rows


class ReadbackVerifier:
    """Compare a ready write plan with an actual readback snapshot."""

    def __init__(self, plan: Mapping[str, Any]) -> None:
        self.plan = plan

    def verify(self, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        plan = self.plan or {}
        diffs: list[dict[str, Any]] = []
        checked_cells = 0
        checked_rows = 0
        tabs_verified: list[str] = []
        tables_verified: list[str] = []

        def add(scope: str, dtype: str, message: str, **kw: Any) -> None:
            diffs.append(_mk_diff(scope, dtype, message, **kw))

        if plan.get("status") != "ready":
            add("plan", "plan_not_ready",
                "写计划状态不是 ready（存在阻塞 needs_review 项），回读核对不予通过",
                expected="ready", actual=plan.get("status"),
                needs_review_count=len(plan.get("needs_review") or []))
            report = self._report(diffs, checked_cells, checked_rows, tabs_verified, tables_verified)
            return report

        snap = snapshot or {}
        support_actual = {t.get("title"): t for t in ((snap.get("support") or {}).get("tabs") or [])}

        # ---------------- support tabs ----------------
        for tab in (plan.get("support") or {}).get("tabs") or []:
            key = tab.get("key")
            scope = "support." + str(key)
            title = tab.get("title")
            if not tab.get("found", True) or title is None:
                add(scope, "missing_tab", f"写计划中 {key} 页签未找到/未生成", sheet=None, expected=None, actual=None)
                continue
            act = support_actual.get(title)
            if act is None:
                add(scope, "missing_tab", f"回读缺少支撑表页签「{title}」", sheet=title, expected=title, actual=None)
                continue
            matrix = [[clean_cell(x) for x in (r or [])] for r in (act.get("values") or [])]
            # Feishu returns blanks for cells covered by a merge: expand top-left values
            # using the actual tab merges before comparing planned full-row values.
            matrix = _expand_merges(matrix, act.get("merges") or [])
            header_line = matrix[0] if matrix else []
            expected_header = [norm_text(h) for h in (tab.get("header") or [])]
            actual_header = normalize_header(header_line)
            if actual_header[:len(expected_header)] != expected_header or any(x for x in actual_header[len(expected_header):]):
                add(scope, "header_mismatch", f"支撑表「{title}」表头与模板不一致",
                    sheet=title, expected=expected_header, actual=actual_header)
            cols = [c for c in tab.get("columns") or [] if c.get("field")]
            planned_rows = tab.get("rows") or []
            for row in planned_rows:
                sheet_row = int(row["sheet_row"])
                ridx = sheet_row - 1
                exp_vals = row.get("values") or []
                if ridx >= len(matrix):
                    nonempty = [(i + 1, v) for i, v in enumerate(exp_vals) if v not in (None, "")]
                    add(scope, "missing_row", f"支撑表「{title}」回读缺少数据行 {sheet_row}（期望 {len(nonempty)} 个非空单元格）",
                        sheet=title, row=sheet_row, expected=row.get("values_by_field") or exp_vals, actual=None)
                    checked_cells += len(cols)
                    checked_rows += 1
                    continue
                actual_row = matrix[ridx]
                for c in cols:
                    ci = c["index"] - 1
                    exp = exp_vals[ci] if ci < len(exp_vals) else None
                    if exp is None:
                        continue
                    checked_cells += 1
                    if ci >= len(actual_row):
                        got_cell: Any = None
                    else:
                        got_cell = actual_row[ci]
                    if got_cell is None:
                        if clean_cell(exp) != "":
                            add(scope, "missing_cell",
                                f"支撑表「{title}」{c['letter']}{sheet_row} 回读缺失（列越界）",
                                sheet=title, row=sheet_row, column=c["index"], letter=c["letter"],
                                header=c.get("header"), field=c.get("field"), expected=exp, actual=None)
                        continue
                    exp_clean, got_clean = clean_cell(exp), clean_cell(got_cell)
                    same_value = exp_clean == got_clean
                    if (not same_value and c.get("field") == "l5_code"
                            and str(exp_clean).isdigit() and str(got_clean).isdigit()):
                        # Feishu numeric cells drop leading zeros; L5 code 001
                        # reads back as 1 and is semantically the same activity.
                        same_value = int(str(exp_clean)) == int(str(got_clean))
                    if not same_value:
                        add(scope, "value_mismatch",
                            f"支撑表「{title}」{c['letter']}{sheet_row}（{c.get('header') or c.get('field')}）不一致",
                            sheet=title, row=sheet_row, column=c["index"], letter=c["letter"],
                            header=c.get("header"), field=c.get("field"),
                            expected=clean_cell(exp), actual=clean_cell(got_cell))
                checked_rows += 1
            # rows beyond planned data must be empty
            last_planned = max([int(r["sheet_row"]) for r in planned_rows] or [1])
            for ridx in range(last_planned, len(matrix)):
                data = matrix[ridx]
                nonempty = [(col_letter(ci + 1), clean_cell(data[ci])) for ci in range(len(data)) if clean_cell(data[ci]).strip()]
                if nonempty:
                    add(scope, "extra_data_row",
                        f"支撑表「{title}」第{ridx + 1}行在写计划之外仍有数据（{len(nonempty)} 个非空单元格）",
                        sheet=title, row=ridx + 1, expected="", actual=nonempty[:8])
            # data-area merges
            if "expected_data_merges" in tab and act.get("merges") is not None:
                actual_merges = normalize_merges(act.get("merges") or [])
                actual_data = [m for m in actual_merges if m[0] >= 1]
                exp_merges = normalize_merges(tab.get("expected_data_merges") or [])
                if actual_data != exp_merges:
                    add(scope, "merge_mismatch", f"支撑表「{title}」数据区合并与写计划预期不一致",
                        sheet=title, expected=exp_merges, actual=actual_data)
            tabs_verified.append(title)

        # ---------------- scene ----------------
        splan = plan.get("scene") or {}
        scope = "scene"
        if splan.get("row_count") is not None:
            sact = snap.get("scene")
            if not sact:
                add(scope, "missing_tab", "回读缺少场景清单表", expected=splan.get("sheet_title"), actual=None)
            else:
                matrix = [[clean_cell(x) for x in (r or [])] for r in (sact.get("values") or [])]
                cols = splan.get("columns") or []
                width = len(cols)
                # header row = sheet row 2 → matrix index 1
                exp_header = [clean_cell(v) if v is not None else "" for v in (splan.get("header") or [])]
                act_row = matrix[1] if len(matrix) > 1 else []
                act_header = [norm_text(act_row[i]) if i < len(act_row) else "" for i in range(max(width, len(act_row)))]
                hdr_mismatch = []
                for i in range(max(len(exp_header), len(act_header))):
                    ev = exp_header[i] if i < len(exp_header) else None
                    av = act_header[i] if i < len(act_header) else None
                    if i >= len(act_header) and ev == "":
                        continue
                    if i >= len(exp_header) and (av == "" or av is None):
                        continue
                    if (ev if ev is not None else "") != (av if av is not None else ""):
                        hdr_mismatch.append({"index": i + 1, "letter": col_letter(i + 1), "expected": ev, "actual": av})
                if hdr_mismatch:
                    add(scope, "header_mismatch", "场景清单第2行表头与写计划不一致",
                        sheet=sact.get("sheet_title"), row=2, expected=exp_header,
                        actual=normalize_header(act_header), columns=hdr_mismatch)
                # role row = sheet row 3 → matrix index 2
                exp_role = [clean_cell(v) for v in (splan.get("role_row_values") or [])]
                act_role = matrix[2] if len(matrix) > 2 else []
                for i, c in enumerate(cols):
                    ev = exp_role[i] if i < len(exp_role) else ""
                    if i >= len(act_role):
                        got_r: Any = None
                    else:
                        got_r = act_role[i]
                    checked_cells += 1
                    if got_r is None:
                        if ev != "":
                            add(scope, "missing_cell",
                                f"场景清单第3行 {c['letter']}3 责任角色缺失", sheet=sact.get("sheet_title"),
                                row=3, column=c["index"], letter=c["letter"], header=c.get("header"),
                                expected=ev, actual=None)
                        continue
                    if norm_text(ev) != norm_text(got_r):
                        add(scope, "value_mismatch",
                            f"场景清单第3行 {c['letter']}3 责任角色不一致",
                            sheet=sact.get("sheet_title"), row=3, column=c["index"], letter=c["letter"],
                            header=c.get("header"), expected=ev, actual=clean_cell(got_r))
                planned_scene_rows = splan.get("rows") or []
                for row in planned_scene_rows:
                    sheet_row = int(row["sheet_row"])
                    ridx = sheet_row - 1
                    if ridx >= len(matrix):
                        add(scope, "missing_row", f"场景清单回读缺少场景行 {sheet_row}",
                            sheet=sact.get("sheet_title"), row=sheet_row, expected=row.get("values"), actual=None)
                        checked_cells += width
                        checked_rows += 1
                        continue
                    actual_row = matrix[ridx]
                    exp_vals = row.get("values") or []
                    for i, c in enumerate(cols):
                        ev = exp_vals[i] if i < len(exp_vals) else ""
                        if i >= len(actual_row):
                            got_v: Any = None
                        else:
                            got_v = actual_row[i]
                        checked_cells += 1
                        if c.get("kind") == "activity":
                            ok = _mark_eq(ev, got_v)
                        else:
                            ok = (got_v is not None and clean_cell(ev) == clean_cell(got_v))
                        if not ok:
                            dtype = "missing_cell" if (got_v is None and clean_cell(ev) != "") else "value_mismatch"
                            add(scope, dtype,
                                f"场景清单 {c['letter']}{sheet_row}（{c.get('header') or c.get('field')}）不一致",
                                sheet=sact.get("sheet_title"), row=sheet_row, column=c["index"], letter=c["letter"],
                                header=c.get("header"), field=c.get("field") or c.get("activity_code"),
                                expected=ev, actual=got_v)
                    checked_rows += 1
                last_planned_scene = max([int(r["sheet_row"]) for r in planned_scene_rows] or [3])
                for ridx in range(last_planned_scene, len(matrix)):
                    data = matrix[ridx]
                    nonempty = [(col_letter(ci + 1), clean_cell(data[ci])) for ci in range(len(data)) if clean_cell(data[ci]).strip()]
                    if nonempty:
                        add(scope, "extra_data_row",
                            f"场景清单第{ridx + 1}行在写计划之外仍有数据（{len(nonempty)} 个非空单元格）",
                            sheet=sact.get("sheet_title"), row=ridx + 1, expected="", actual=nonempty[:8])
            tabs_verified.append("scene")

        # ---------------- doc tables ----------------
        dplan = plan.get("doc") or {}
        dact = snap.get("doc") or {}
        act_tables = dact.get("tables") or []
        for tplan in dplan.get("tables") or []:
            key = tplan.get("key")
            scope = "doc." + str(key)
            label = tplan.get("label")
            if not tplan.get("found", True):
                add(scope, "missing_table", f"写计划中文档表「{label}」未找到/未生成", table=key, expected=label, actual=None)
                continue
            act_t: dict[str, Any] | None = None
            if tplan.get("block_id"):
                act_t = next((t for t in act_tables if t.get("block_id") == tplan["block_id"]), None)
            if act_t is None and tplan.get("index") is not None:
                idx = int(tplan["index"])
                if 0 <= idx < len(act_tables):
                    act_t = act_tables[idx]
            if act_t is None:
                add(scope, "missing_table", f"回读缺少文档表「{label}」", table=key, expected=label, actual=None)
                continue
            rows = act_t.get("rows") or []
            actual_header = normalize_header(rows[0] if rows else [])
            expected_header = [norm_text(h) for h in (tplan.get("header") or [])]
            if actual_header[:len(expected_header)] != expected_header or any(x for x in actual_header[len(expected_header):]):
                add(scope, "header_mismatch", f"文档表「{label}」表头与模板不一致",
                    table=key, expected=expected_header, actual=actual_header)
            cols = [c for c in tplan.get("columns") or [] if c.get("field")]
            planned = tplan.get("rows") or []
            for i, row in enumerate(planned):
                table_row_idx = i + 1  # table row 0 is the header
                exp_vals = row.get("values") or []
                if table_row_idx >= len(rows):
                    add(scope, "missing_row",
                        f"文档表「{label}」缺少第{table_row_idx + 1}表行（数据行 {i + 1}）",
                        table=key, row=table_row_idx + 1, expected=row.get("values_by_field") or exp_vals, actual=None)
                    checked_rows += 1
                    checked_cells += len(cols)
                    continue
                actual_row = rows[table_row_idx]
                for c in cols:
                    ci = c["index"] - 1
                    ev = exp_vals[ci] if ci < len(exp_vals) else None
                    if ev is None:
                        continue
                    checked_cells += 1
                    if ci >= len(actual_row):
                        got_d: Any = None
                    else:
                        got_d = actual_row[ci]
                    if got_d is None:
                        if clean_cell(ev) != "":
                            add(scope, "missing_cell",
                                f"文档表「{label}」{c['letter']}{table_row_idx + 1} 回读缺失（列越界）",
                                table=key, row=table_row_idx + 1, column=c["index"], letter=c["letter"],
                                header=c.get("header"), field=c.get("field"), expected=ev, actual=None)
                        continue
                    if clean_cell(ev) != clean_cell(got_d):
                        add(scope, "value_mismatch",
                            f"文档表「{label}」{c['letter']}{table_row_idx + 1}（{c.get('header') or c.get('field')}）不一致",
                            table=key, row=table_row_idx + 1, column=c["index"], letter=c["letter"],
                            header=c.get("header"), field=c.get("field"),
                            expected=clean_cell(ev), actual=clean_cell(got_d))
                checked_rows += 1
            expected_total = 1 + len(planned)
            for ridx in range(expected_total, len(rows)):
                add(scope, "extra_row", f"文档表「{label}」多出第{ridx + 1}行（模板/写计划只应有 {expected_total} 行）",
                    table=key, row=ridx + 1, expected=None, actual=[clean_cell(x) for x in (rows[ridx] or [])[:8]])
            tables_verified.append("doc." + str(key))

        return self._report(diffs, checked_cells, checked_rows, tabs_verified, tables_verified)

    @staticmethod
    def _report(diffs: list[dict[str, Any]], checked_cells: int, checked_rows: int,
                tabs_verified: list[str], tables_verified: list[str]) -> dict[str, Any]:
        by_scope: dict[str, int] = {}
        by_type: dict[str, int] = {}
        for d in diffs:
            by_scope[d["scope"]] = by_scope.get(d["scope"], 0) + 1
            by_type[d["type"]] = by_type.get(d["type"], 0) + 1
        return {
            "schema": READBACK_RESULT_SCHEMA,
            "ok": not diffs,
            "diff_count": len(diffs),
            "diffs": diffs,
            "checked_cells": checked_cells,
            "checked_rows": checked_rows,
            "tabs_verified": tabs_verified,
            "tables_verified": tables_verified,
            "summary": {"by_scope": by_scope, "by_type": by_type},
        }


def verify_readback(plan: Mapping[str, Any], snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return ReadbackVerifier(plan).verify(snapshot)
