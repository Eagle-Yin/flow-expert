"""Scene-sheet write executor (R5): the ONLY flexible tab of a process workbook.

Design boundaries
-----------------
* The scene tab ("流程场景清单") is the one flexible table: its activity columns
  (and scenario rows) may be added/removed/renamed/reticked as the FlowModel
  changes.  Everything else in the workbook is protected elsewhere (SchemaGuard).
* ``SceneSheetPlan`` is the complete expected state of the scene tab: row 1
  group header + merges, row 2 column headers (``编号 名称`` for activities),
  row 3 responsibility roles, row 4.. scenario rows and the tick matrix.
  It can be built from a FlowModel (``build_scene_plan`` / ``SceneSheetPlan.from_model``,
  reusing ``projector._plan_scene`` so there is only one plan semantics) or
  adopted from a projector plan (``SceneSheetPlan.from_projector``).
* ``execute_scene_plan(adapter, scene_token, plan, dry_run=False)``:
  read live structure/values -> diff -> write ONLY changed cells via
  ``values_batch_update`` (single-cell ranges use ``A1:A1`` form) -> adjust
  merges (row 1 group merges and meta vertical merges) -> read back cell by
  cell + merges + data validations + frozen state -> return structured result.
  A second run on the written sheet is a strict no-op (0 write calls).
* Activity-column deletion policy:
    - ``column_policy="clear"`` (default, safe): keep the grid width, clear all
      surplus column contents (row 1..last scan row), shrink the row-1 activity
      merge to the planned width; report ``grid_cols_after`` > planned width.
    - ``column_policy="shrink"``: after clearing/shrinking merges, delete the
      trailing surplus columns through ``DELETE .../dimension_range`` and verify
      the grid actually shrank.  If the API deletes fewer columns than asked the
      remaining surplus cells are cleared and reported.
  Meta columns (1..4) are NEVER deleted; only verified trailing columns beyond
  the planned width are removed.
* Adding columns/rows: when the planned width/rows exceed the live grid,
  ``POST .../dimension_range`` appends COLUMNS/ROWS and the new grid size is
  re-read and verified before writing.
* Validation is fail-closed: missing meta columns, unrecognised meta headers,
  malformed activity headers, roles not present in the FlowModel, duplicate
  activity codes/titles or malformed plan shapes put the plan in
  ``needs_review`` and the writer sends ZERO write calls.
* This module never imports mvp_flow / offline office libraries and never
  hardcodes provider tokens or credentials.  It uses the adapter's write methods
  (``batch_update_values`` / ``merge_cells`` / ``unmerge_cells``) and its
  ``client.api_data`` for ``dimension_range`` (the provider adapter has no
  dimension method; provider modules are not modified here).  Fake adapters used in
  tests may expose ``add_dimension`` / ``delete_dimension`` hooks instead.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from .projector import (
    CHECKMARK,
    ProjectionConfig,
    SCENE_META_SPECS,
    _match_field,
    _plan_scene,
)
from .schema_guard import (
    clean_cell,
    col_letter,
    norm_text,
    normalize_dv,
    normalize_merges,
    parse_a1_range,
)

__all__ = [
    "SCENE_PLAN_SCHEMA",
    "SCENE_RESULT_SCHEMA",
    "SCENE_LAYOUT_SCHEMA",
    "DEFAULT_GROUP_LABELS",
    "SceneSheetPlan",
    "SceneWriterError",
    "build_scene_plan",
    "read_scene_layout",
    "verify_scene_layout",
    "execute_scene_plan",
    "apply_scene_plan",
    "layout_digest",
    "restore_scene_layout",
]

SCENE_PLAN_SCHEMA = "flow-expert.scene-writer.plan/1.0"
SCENE_RESULT_SCHEMA = "flow-expert.scene-writer.result/1.0"
SCENE_LAYOUT_SCHEMA = "flow-expert.scene-writer.layout/1.0"

DEFAULT_GROUP_LABELS = ("流程场景", "流程场景要素", "L5活动与责任角色")
SCENE_TAB_TITLE = "流程场景清单"
_MARK_VARIANTS = frozenset({"✔️", "✔", "√", "✓"})


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


class SceneWriterError(RuntimeError):
    """Structured scene-writer error (stage / reason / hint)."""

    def __init__(self, message: str, *, stage: str = "scene_writer", reason: str = "error", hint: str = "") -> None:
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        return {"stage": self.stage, "reason": self.reason, "hint": self.hint, "message": str(self)}


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _sha(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _issue(issue_code: str, message: str, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = dict(kw)
    d["code"] = issue_code
    d["scope"] = "scene"
    d["message"] = message
    return d


def _a1_range(r1: int, c1: int, r2: int, c2: int) -> str:
    """A1 range from 1-based inclusive bounds."""
    return f"{col_letter(c1)}{r1}:{col_letter(c2)}{r2}"


def _merge_a1(m: list[int]) -> str:
    r1, c1, r2, c2 = m
    return _a1_range(r1 + 1, c1 + 1, r2 + 1, c2 + 1)


def _merge_api_range(sheet_id: str, m: list[int]) -> str:
    return f"{sheet_id}!{_merge_a1(m)}"


def _cell(matrix: list[list[Any]], r: int, c: int) -> str:
    """1-based cell access on a cleaned matrix; missing cells read as ''."""
    if 1 <= r <= len(matrix):
        row = matrix[r - 1]
        if 1 <= c <= len(row):
            return clean_cell(row[c - 1])
    return ""


# ---------------------------------------------------------------------------
# Row-1 group headers and expected merges
# ---------------------------------------------------------------------------


def _row1_groups(meta_count: int, n_act: int) -> list[dict[str, Any]]:
    """Row-1 group header spans derived from the real flow2 layout.

    flow2 bed actual row 1: A1:B1="流程场景" (seq+name), C1:D1="流程场景要素"
    (trigger+approval route), E1:<last>="L5活动与责任角色" (all activity cols).
    """
    groups: list[dict[str, Any]] = []
    if meta_count >= 1:
        groups.append({
            "start": 1, "end": min(2, meta_count), "kind": "meta", "key": "scene",
            "default_label": DEFAULT_GROUP_LABELS[0],
        })
    if meta_count >= 3:
        groups.append({
            "start": 3, "end": meta_count, "kind": "meta", "key": "elements",
            "default_label": DEFAULT_GROUP_LABELS[1],
        })
    if n_act >= 1:
        groups.append({
            "start": meta_count + 1, "end": meta_count + n_act, "kind": "activity", "key": "activities",
            "default_label": DEFAULT_GROUP_LABELS[2],
        })
    return groups


def _compose_row1(groups: list[dict[str, Any]], width: int, live_row1: Any = None) -> list[str]:
    row1 = [""] * max(width, 0)
    live = list(live_row1) if isinstance(live_row1, (list, tuple)) else []
    for g in groups:
        label = g["default_label"]
        idx = g["start"] - 1
        if 0 <= idx < len(live):
            cand = norm_text(live[idx])
            if cand:
                label = cand
        if 0 <= idx < len(row1):
            row1[idx] = label
    return row1


def _compose_merges(groups: list[dict[str, Any]], meta_count: int) -> list[list[int]]:
    """Expected merges (0-based inclusive [r1,c1,r2,c2]) for rows 1..3."""
    out: list[list[int]] = []
    for g in groups:
        if g["end"] > g["start"]:
            out.append([0, g["start"] - 1, 0, g["end"] - 1])
    for c in range(max(meta_count, 0)):
        out.append([1, c, 2, c])
    return normalize_merges(out)


# ---------------------------------------------------------------------------
# SceneSheetPlan
# ---------------------------------------------------------------------------


@dataclass
class SceneSheetPlan:
    """Complete expected state of the scene tab (pure data, deterministic)."""

    header: list[Any]
    role_row_values: list[Any]
    rows: list[dict[str, Any]]
    columns: list[dict[str, Any]]
    meta_col_count: int = 4
    row1: list[Any] = field(default_factory=list)
    row1_groups: list[dict[str, Any]] = field(default_factory=list)
    merges: list[list[int]] = field(default_factory=list)
    checkmark: str = CHECKMARK
    checkmark_count: int = 0
    sheet_title: str = SCENE_TAB_TITLE
    sheet_id: str | None = None
    header_row: int = 2
    role_row: int = 3
    first_data_row: int = 4
    issues: list[dict[str, Any]] = field(default_factory=list)
    advisories: list[dict[str, Any]] = field(default_factory=list)
    layout_source: str = "default"
    role_names: list[str] | None = None
    source: dict[str, Any] = field(default_factory=dict)
    preserve_role_row: bool = False

    # -- derived -----------------------------------------------------------
    @property
    def width(self) -> int:
        return int(self.meta_col_count) + sum(1 for c in (self.columns or []) if c.get("kind") == "activity")

    @property
    def total_cols(self) -> int:
        return self.width

    @property
    def row_count(self) -> int:
        return len(self.rows or [])

    @property
    def needed_rows(self) -> int:
        return int(self.first_data_row) - 1 + self.row_count

    @property
    def status(self) -> str:
        return "ready" if not self.issues else "needs_review"

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def executable(self) -> bool:
        return self.ok

    def desired_matrix(self) -> list[list[str]]:
        """Expected cell strings for rows 1..needed_rows, each of length width."""
        width = self.width
        out = [[clean_cell(x) for x in (self.row1 or [])]]
        out.append([clean_cell(x) for x in (self.header or [])])
        out.append([clean_cell(x) for x in (self.role_row_values or [])])
        for r in self.rows or []:
            out.append([clean_cell(x) for x in (r.get("values") or [])])
        return [(row + [""] * width)[:width] for row in out]

    # -- serialization -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "schema": SCENE_PLAN_SCHEMA,
            "status": self.status,
            "ok": self.ok,
            "executable": self.executable,
            "sheet_title": self.sheet_title,
            "sheet_id": self.sheet_id,
            "meta_col_count": int(self.meta_col_count),
            "width": self.width,
            "needed_rows": self.needed_rows,
            "columns": copy.deepcopy(self.columns),
            "header": copy.deepcopy(self.header),
            "row1": copy.deepcopy(self.row1),
            "row1_groups": copy.deepcopy(self.row1_groups),
            "merges": normalize_merges(self.merges),
            "role_row_values": copy.deepcopy(self.role_row_values),
            "header_row": int(self.header_row),
            "role_row": int(self.role_row),
            "first_data_row": int(self.first_data_row),
            "rows": copy.deepcopy(self.rows),
            "row_count": self.row_count,
            "checkmark": self.checkmark,
            "checkmark_count": int(self.checkmark_count),
            "layout_source": self.layout_source,
            "role_names": None if self.role_names is None else list(self.role_names),
            "source": copy.deepcopy(self.source),
            "preserve_role_row": bool(self.preserve_role_row),
            "needs_review": copy.deepcopy(self.issues),
            "advisories": copy.deepcopy(self.advisories),
        }
        d["plan_sha256"] = _sha(d)
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "SceneSheetPlan":
        issues = list(d.get("needs_review") or d.get("issues") or [])
        obj = cls(
            header=[clean_cell(x) for x in (d.get("header") or [])],
            role_row_values=[clean_cell(x) for x in (d.get("role_row_values") or [])],
            rows=[
                {
                    "sheet_row": int(r.get("sheet_row", 4 + i)),
                    "values": [clean_cell(x) for x in (r.get("values") or [])],
                    **({"scenario": copy.deepcopy(r.get("scenario"))} if r.get("scenario") is not None else {}),
                }
                for i, r in enumerate(d.get("rows") or [])
            ],
            columns=copy.deepcopy(list(d.get("columns") or [])),
            meta_col_count=int(d.get("meta_col_count") or 4),
            row1=[clean_cell(x) for x in (d.get("row1") or [])],
            row1_groups=copy.deepcopy(list(d.get("row1_groups") or [])),
            merges=normalize_merges(d.get("merges") or []),
            checkmark=str(d.get("checkmark") or CHECKMARK),
            checkmark_count=int(d.get("checkmark_count") or 0),
            sheet_title=str(d.get("sheet_title") or SCENE_TAB_TITLE),
            sheet_id=d.get("sheet_id"),
            header_row=int(d.get("header_row") or 2),
            role_row=int(d.get("role_row") or 3),
            first_data_row=int(d.get("first_data_row") or 4),
            issues=issues,
            advisories=copy.deepcopy(list(d.get("advisories") or [])),
            layout_source=str(d.get("layout_source") or "default"),
            role_names=(None if d.get("role_names") is None else list(d.get("role_names") or [])),
            source=copy.deepcopy(dict(d.get("source") or {})),
            preserve_role_row=bool(d.get("preserve_role_row", False)),
        )
        return obj

    # -- constructors ------------------------------------------------------
    @classmethod
    def from_projector(
        cls,
        plan: Mapping[str, Any],
        *,
        model: Any = None,
        live_row1: Any = None,
        validate: bool = True,
    ) -> "SceneSheetPlan":
        """Adopt a projector plan (full write plan or its ``scene`` sub-plan)."""
        if not isinstance(plan, Mapping):
            raise TypeError("plan must be a mapping (projector write plan or scene sub-plan)")
        full: Mapping[str, Any] | None = None
        if isinstance(plan.get("scene"), Mapping):
            full = plan
            sc: Mapping[str, Any] = plan["scene"]
        elif plan.get("schema") == SCENE_PLAN_SCHEMA:
            return cls.from_dict(plan)
        else:
            sc = plan
        base_issues: list[dict[str, Any]] = []
        if full is not None:
            base_issues = [copy.deepcopy(x) for x in (full.get("needs_review") or [])
                           if isinstance(x, Mapping) and x.get("scope") == "scene"]
        base_issues += [copy.deepcopy(x) for x in (sc.get("needs_review") or []) if isinstance(x, Mapping)]
        advisories = [copy.deepcopy(x) for x in (sc.get("advisories") or []) if isinstance(x, Mapping)]
        if full is not None:
            advisories += [copy.deepcopy(x) for x in (full.get("advisories") or [])
                           if isinstance(x, Mapping) and x.get("scope") == "scene"]
        obj = cls._from_scene_dict(
            sc, model=model, base_issues=base_issues, advisories=advisories,
            live_row1=live_row1 if live_row1 is not None else sc.get("row1"),
            preserve_role_row=bool(plan.get("preserve_role_row", False)) if isinstance(plan, Mapping) else False,
        )
        if full is not None:
            obj.source["full_plan_status"] = full.get("status")
            obj.source["full_plan_sha256"] = full.get("plan_sha256")
        if validate:
            obj.issues = _validate_plan(obj, model=model, base_issues=obj.issues)
        return obj

    @classmethod
    def from_model(
        cls,
        model: Any,
        *,
        scene_layout: Mapping[str, Any] | None = None,
        config: ProjectionConfig | None = None,
        sheet_title: str | None = None,
        sheet_id: str | None = None,
        preserve_role_row: bool = False,
    ) -> "SceneSheetPlan":
        layout = dict(scene_layout or {})
        p_issues: list[dict[str, Any]] = []
        p_advisories: list[dict[str, Any]] = []
        sc = _plan_scene(model, layout, config or ProjectionConfig(), p_issues, p_advisories)
        if preserve_role_row:
            width = len(sc.get("columns") or [])
            live_role = [clean_cell(x) for x in (layout.get("role_row") or [])]
            sc["role_row_values"] = (live_role + [""] * width)[:width]
        obj = cls._from_scene_dict(
            sc, model=model, layout=layout, base_issues=p_issues, advisories=p_advisories,
            live_row1=layout.get("row1") if layout.get("row1") is not None else sc.get("row1"),
            preserve_role_row=preserve_role_row,
        )
        if sheet_title:
            obj.sheet_title = sheet_title
        if sheet_id:
            obj.sheet_id = sheet_id
        obj.issues = _validate_plan(obj, model=model, base_issues=obj.issues)
        return obj

    @classmethod
    def _from_scene_dict(
        cls,
        sc: Mapping[str, Any],
        *,
        model: Any = None,
        layout: Mapping[str, Any] | None = None,
        base_issues: list[dict[str, Any]] | None = None,
        advisories: list[dict[str, Any]] | None = None,
        live_row1: Any = None,
        preserve_role_row: bool = False,
    ) -> "SceneSheetPlan":
        lay = dict(layout or {})
        meta_count = int(sc.get("meta_col_count") or 4)
        try:
            meta_count = int(meta_count)
        except (TypeError, ValueError):
            meta_count = 4
        columns = copy.deepcopy(list(sc.get("columns") or []))
        n_act = sum(1 for c in columns if c.get("kind") == "activity")
        width = meta_count + n_act
        header = [clean_cell(x) for x in (sc.get("header") or [])]
        role_vals = [clean_cell(x) for x in (sc.get("role_row_values") or [])]
        rows: list[dict[str, Any]] = []
        check_count = 0
        for i, r in enumerate(sc.get("rows") or []):
            vals = [clean_cell(x) for x in (r.get("values") or [])]
            check_count += sum(1 for x in vals if norm_text(x) in _MARK_VARIANTS)
            row_out: dict[str, Any] = {"sheet_row": int(r.get("sheet_row", 4 + i)), "values": vals}
            if isinstance(r.get("scenario"), Mapping):
                row_out["scenario"] = copy.deepcopy(dict(r["scenario"]))
            rows.append(row_out)
        groups = _row1_groups(meta_count, n_act)
        row1 = _compose_row1(groups, width, live_row1)
        merges = _compose_merges(groups, meta_count)
        role_names: list[str] | None = None
        if model is not None:
            names: set[str] = set()
            for role in getattr(model, "roles", []) or []:
                if getattr(role, "name", ""):
                    names.add(norm_text(role.name))
                if getattr(role, "code", ""):
                    names.add(norm_text(role.code))
            role_names = sorted(names)
        source = {
            "layout_source": sc.get("layout_source") or "projector",
            "model_content_hash": model.content_hash() if hasattr(model, "content_hash") else None,
            "process": {
                "code": getattr(getattr(model, "process", None), "code", "") if model is not None else "",
                "name": getattr(getattr(model, "process", None), "name", "") if model is not None else "",
            },
        }
        obj = cls(
            header=header,
            role_row_values=role_vals,
            rows=rows,
            columns=columns,
            meta_col_count=meta_count,
            row1=row1,
            row1_groups=groups,
            merges=merges,
            checkmark=str(sc.get("checkmark") or CHECKMARK),
            checkmark_count=int(sc.get("checkmark_count") if sc.get("checkmark_count") is not None else check_count),
            sheet_title=str(sc.get("sheet_title") or lay.get("sheet_title") or SCENE_TAB_TITLE),
            sheet_id=sc.get("sheet_id") or lay.get("sheet_id"),
            header_row=int(sc.get("header_row") or 2),
            role_row=int(sc.get("role_row") or 3),
            first_data_row=int(sc.get("first_data_row") or 4),
            issues=list(base_issues or []),
            advisories=list(advisories or []),
            layout_source=str(sc.get("layout_source") or "default"),
            role_names=role_names,
            source=source,
            preserve_role_row=bool(preserve_role_row),
        )
        return obj


def build_scene_plan(
    model: Any,
    *,
    scene_layout: Mapping[str, Any] | None = None,
    config: ProjectionConfig | None = None,
    sheet_title: str | None = None,
    sheet_id: str | None = None,
    preserve_role_row: bool = False,
) -> SceneSheetPlan:
    """Build the complete expected scene-sheet state from a FlowModel."""
    if not hasattr(model, "activities") or not hasattr(model, "scenes"):
        raise TypeError("model must be a FlowModel (flow_expert_core.model.FlowModel)")
    return SceneSheetPlan.from_model(
        model, scene_layout=scene_layout, config=config, sheet_title=sheet_title, sheet_id=sheet_id,
        preserve_role_row=preserve_role_row,
    )


# ---------------------------------------------------------------------------
# Plan validation (fail-closed -> needs_review)
# ---------------------------------------------------------------------------


def _validate_plan(
    obj: SceneSheetPlan,
    *,
    model: Any = None,
    base_issues: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = list(base_issues or [])
    meta_count = int(obj.meta_col_count)
    width = obj.width
    header = list(obj.header or [])
    role_vals = list(obj.role_row_values or [])

    if meta_count < 4:
        out.append(_issue(
            "scene_meta_column_missing",
            f"场景表需要 4 个元信息列（序号/名称/触发/审批路径等），计划只有 {meta_count} 列",
            expected=4, actual=meta_count,
        ))
    if len(header) != width:
        out.append(_issue(
            "scene_plan_shape_invalid",
            f"表头列数 {len(header)} 与计划列数 {width} 不一致",
            expected=width, actual=len(header),
        ))
    if len(role_vals) != width:
        out.append(_issue(
            "scene_plan_shape_invalid",
            f"责任角色行列数 {len(role_vals)} 与计划列数 {width} 不一致",
            expected=width, actual=len(role_vals),
        ))
    for i, r in enumerate(obj.rows or []):
        vals = r.get("values") or []
        if len(vals) != width:
            out.append(_issue(
                "scene_plan_shape_invalid",
                f"场景第 {r.get('sheet_row')} 行列数 {len(vals)} 与计划列数 {width} 不一致",
                row=r.get("sheet_row"), expected=width, actual=len(vals),
            ))

    # ---- meta columns ----
    fields: dict[int, str] = {}
    for i in range(meta_count):
        letter = col_letter(i + 1)
        h = header[i] if i < len(header) else ""
        if not norm_text(h):
            out.append(_issue(
                "scene_meta_column_missing",
                f"元信息列 {letter} 表头为空（缺列）", column=letter, expected_header=None, actual=h,
            ))
            continue
        f = _match_field(h, SCENE_META_SPECS)
        if f is None:
            out.append(_issue(
                "scene_meta_header_irregular",
                f"元信息列 {letter} 表头 {norm_text(h)!r} 无法映射到场景字段",
                column=letter, actual=h, hint="前 4 列应为 序号/流程场景名称/上游触发业务/审批路径（以实际 flow2 场景表为准）",
            ))
        else:
            fields[i] = f
    field_values = set(fields.values())
    if "seq" not in field_values:
        out.append(_issue("scene_meta_column_missing", "元信息缺少「序号」列", field="seq"))
    if "name" not in field_values:
        out.append(_issue("scene_meta_column_missing", "元信息缺少「流程场景名称/场景名称」列", field="name"))

    # ---- activity columns ----
    acts = [c for c in (obj.columns or []) if c.get("kind") == "activity"]
    by_id: dict[str, Any] = {}
    by_code: dict[str, Any] = {}
    if model is not None:
        for a in getattr(model, "activities", []) or []:
            if getattr(a, "id", ""):
                by_id[str(a.id)] = a
            if getattr(a, "code", ""):
                by_code[str(a.code)] = a
    allowed_roles: set[str] | None = None
    if model is not None:
        allowed_roles = set()
        for r in getattr(model, "roles", []) or []:
            if getattr(r, "name", ""):
                allowed_roles.add(norm_text(r.name))
            if getattr(r, "code", ""):
                allowed_roles.add(norm_text(r.code))
    seen_codes: dict[str, str] = {}
    seen_titles: dict[str, str] = {}
    for idx, ac in enumerate(acts):
        default_letter = col_letter(meta_count + 1 + idx)
        letter = str(ac.get("letter") or default_letter)
        code = norm_text(ac.get("activity_code") or ac.get("code") or "")
        title = norm_text(ac.get("header") or ac.get("title") or "")
        name = norm_text(ac.get("name") or "")
        m = re.match(r"^(\S+)\s+(\S.*)$", title)
        if m is not None and not name:
            name = m.group(2).strip()
        canonical_title = f"{code} {name}".strip() if code and name else ""
        bad_title = False
        if ac.get("title_irregular") or not code or not name or m is None or "\n" in str(ac.get("header") or ""):
            bad_title = True
        elif m.group(1) != code or title != canonical_title:
            bad_title = True
        if bad_title:
            out.append(_issue(
                "scene_activity_header_irregular",
                f"活动列 {letter} 列头不规范：{title or ac.get('header')!r}（应形如「编号 名称」，编号/名称均非空）",
                column=letter, actual=title, expected=canonical_title or None,
                activity_code=code or None, activity_name=name or None,
            ))
        if model is not None:
            act = by_id.get(str(ac.get("activity_ref") or "")) or by_code.get(code)
            if act is None:
                out.append(_issue(
                    "scene_activity_unknown",
                    f"活动列 {letter}（{title or code}）在 FlowModel.activities 中找不到对应活动",
                    column=letter, actual=code, activity_ref=ac.get("activity_ref"),
                ))
            else:
                act_raw = str(getattr(act, "code", "") or "").strip()
                _m2 = re.match(r"^[A-Za-z]+0*(\d{1,2})$", act_raw)
                act_code_display = f"{int(_m2.group(1)):02d}" if _m2 else act_raw
                act_title = f"{act_code_display} {getattr(act, 'name', '')}".strip()
                if title != act_title and not bad_title:
                    out.append(_issue(
                        "scene_activity_header_irregular",
                        f"活动列 {letter} 列头 {title!r} 与模型活动「{act_title}」不一致（应形如「编号 名称」）",
                        column=letter, actual=title, expected=act_title,
                    ))
        if not obj.preserve_role_row:
            role_text = norm_text(ac.get("role_text") or "")
            if not role_text:
                out.append(_issue(
                    "scene_activity_role_illegal",
                    f"活动列 {title or letter} 责任角色为空",
                    column=letter, header=title,
                ))
            elif allowed_roles is not None:
                tokens = [norm_text(t) for t in re.split(r"[、,，/;；]+", role_text) if norm_text(t)]
                ok_role = bool(allowed_roles) and (
                    role_text in allowed_roles or (bool(tokens) and all(t in allowed_roles for t in tokens))
                )
                if not ok_role:
                    out.append(_issue(
                        "scene_activity_role_illegal",
                        f"活动列 {title or letter} 责任角色 {role_text!r} 不在 FlowModel.roles 中",
                        column=letter, header=title, role_text=role_text,
                        allowed_roles=sorted(allowed_roles),
                    ))
        if code:
            if code in seen_codes:
                out.append(_issue(
                    "scene_activity_duplicate",
                    f"活动编号 {code} 重复出现（列 {seen_codes[code]} 与 {letter}）",
                    activity_code=code, columns=[seen_codes[code], letter],
                ))
            else:
                seen_codes[code] = letter
        if title:
            if title in seen_titles:
                out.append(_issue(
                    "scene_activity_duplicate",
                    f"活动列头 {title!r} 重复出现（列 {seen_titles[title]} 与 {letter}）",
                    header=title, columns=[seen_titles[title], letter],
                ))
            else:
                seen_titles[title] = letter

    # ---- scenario rows ----
    name_col = next((i + 1 for i, f in fields.items() if f == "name"), None)
    seq_col = next((i + 1 for i, f in fields.items() if f == "seq"), None)
    seen_names: dict[str, int] = {}
    for r in obj.rows or []:
        row_no = r.get("sheet_row")
        vals = list(r.get("values") or [])
        nv = norm_text(vals[name_col - 1]) if name_col and name_col - 1 < len(vals) else ""
        sv = norm_text(vals[seq_col - 1]) if seq_col and seq_col - 1 < len(vals) else ""
        if not nv:
            out.append(_issue("scene_row_invalid", f"场景第 {row_no} 行「流程场景名称」为空", row=row_no, field="name"))
        elif nv in seen_names:
            out.append(_issue(
                "scene_row_invalid", f"场景名称 {nv!r} 重复（第 {seen_names[nv]} 行与第 {row_no} 行）",
                row=row_no, field="name", duplicate_of=seen_names[nv],
            ))
        else:
            seen_names[nv] = int(row_no) if row_no is not None else 0
        if not sv:
            out.append(_issue("scene_row_invalid", f"场景第 {row_no} 行「序号」为空", row=row_no, field="seq"))
    return out


# ---------------------------------------------------------------------------
# Read-only live layout reader + independent verifier
# ---------------------------------------------------------------------------


def _pick_sheet(sheets: list[dict[str, Any]], sheet_title: str | None) -> dict[str, Any] | None:
    if not sheets:
        return None
    if sheet_title:
        for s in sheets:
            if s.get("title") == sheet_title:
                return s
    for s in sheets:
        if s.get("title") == SCENE_TAB_TITLE:
            return s
    indexed = list(enumerate(sheets))
    indexed.sort(key=lambda p: (p[1].get("index") if isinstance(p[1].get("index"), int) else 10**6, p[0]))
    return indexed[0][1]


def _read_dv(adapter: Any, token: str, sid: str, grid_cols: int, grid_rows: int) -> dict[str, Any]:
    fn = getattr(adapter, "get_data_validations", None)
    if not callable(fn):
        return {"status": "unavailable", "items": [], "error": "adapter has no get_data_validations"}
    if grid_cols < 1:
        return {"status": "ok", "items": []}
    rng = f"A1:{col_letter(grid_cols)}{min(max(grid_rows, 1), 200)}"
    try:
        raw = fn(token, sid, rng)
        items = normalize_dv(raw or [])
        return {"status": "ok", "items": items, "raw_count": len(raw or [])}
    except Exception as exc:  # noqa: BLE001 - reported as unreadable, never faked ok
        return {"status": "unreadable", "items": [], "error": str(exc)[:240]}


def read_scene_layout(
    adapter: Any,
    scene_token: str,
    *,
    sheet_title: str | None = None,
    max_scan_rows: int | None = None,
) -> dict[str, Any]:
    """Read the live scene tab: grid, values matrix, merges, frozen, DV."""
    sheets = adapter.get_sheets(scene_token) or []
    info = _pick_sheet(list(sheets), sheet_title)
    if info is None:
        raise SceneWriterError(
            f"scene sheet not found in spreadsheet {scene_token!r} (wanted title {sheet_title!r})",
            stage="read", reason="sheet_not_found",
            hint="核对 scene_token 与页签名；不猜测/不新建页签",
        )
    sid = str(info.get("sheet_id") or "")
    gp = info.get("grid_properties") or {}
    grid_rows = int(gp.get("row_count") or 0)
    grid_cols = int(gp.get("column_count") or 0)
    scan_rows = grid_rows if max_scan_rows is None else min(grid_rows, int(max_scan_rows))
    scan_rows = max(scan_rows, 1)
    values: list[list[str]] = []
    if sid and grid_cols > 0:
        rng = f"A1:{col_letter(max(grid_cols, 1))}{scan_rows}"
        raw = adapter.get_values(scene_token, sid, rng) or []
        for r in raw:
            row = [clean_cell(x) for x in (r or [])]
            values.append((row + [""] * grid_cols)[:grid_cols])
    while len(values) < scan_rows:
        values.append([""] * grid_cols)
    merges = normalize_merges(info.get("merges") or [])
    frozen_rows = gp.get("frozen_row_count", info.get("frozen_row_count"))
    frozen_cols = gp.get("frozen_column_count", info.get("frozen_column_count"))
    dv = _read_dv(adapter, scene_token, sid, grid_cols, grid_rows)
    row1 = values[0] if len(values) > 0 else []
    header = values[1] if len(values) > 1 else []
    role_row = values[2] if len(values) > 2 else []
    layout: dict[str, Any] = {
        "schema": SCENE_LAYOUT_SCHEMA,
        "sheet_token": scene_token,
        "sheet_id": sid,
        "sheet_title": str(info.get("title") or ""),
        "sheet_index": info.get("index"),
        "grid_rows": grid_rows,
        "grid_cols": grid_cols,
        "grid_properties": {"row_count": grid_rows, "column_count": grid_cols,
                            "frozen_row_count": frozen_rows, "frozen_column_count": frozen_cols},
        "frozen_rows": frozen_rows,
        "frozen_cols": frozen_cols,
        "merges": merges,
        "values": values,
        "row1": list(row1),
        "header": list(header),
        "role_row": list(role_row),
        "dv": dv,
        "truncated": bool(grid_rows > scan_rows),
        "scan_rows": scan_rows,
    }
    layout["digest"] = layout_digest(layout)
    return layout


def layout_digest(live: Mapping[str, Any]) -> str:
    """Stable digest of the semantic scene state (grid/values/merges/frozen)."""
    payload = {
        "sheet_id": live.get("sheet_id"),
        "sheet_title": live.get("sheet_title"),
        "grid_rows": live.get("grid_rows"),
        "grid_cols": live.get("grid_cols"),
        "frozen_rows": live.get("frozen_rows"),
        "frozen_cols": live.get("frozen_cols"),
        "merges": normalize_merges(live.get("merges") or []),
        "values": [[clean_cell(x) for x in r] for r in (live.get("values") or [])],
    }
    return _sha(payload)


def verify_scene_layout(live: Mapping[str, Any], plan: SceneSheetPlan) -> dict[str, Any]:
    """Independent readback verifier: every expected cell + surplus + merges."""
    width = plan.width
    expected = plan.desired_matrix()
    needed_rows = plan.needed_rows
    expected_merges = _expected_merges_of(plan)
    values = [[clean_cell(x) for x in r] for r in (live.get("values") or [])]
    grid_cols = int(live.get("grid_cols") or 0)
    grid_rows = int(live.get("grid_rows") or 0)
    mismatches: list[dict[str, Any]] = []
    checked_cells = 0
    for r in range(1, needed_rows + 1):
        for c in range(1, width + 1):
            checked_cells += 1
            actual = _cell(values, r, c)
            exp = expected[r - 1][c - 1] if r - 1 < len(expected) else ""
            if actual != exp:
                mismatches.append({
                    "type": "value_mismatch", "row": r, "col": c,
                    "cell": f"{col_letter(c)}{r}", "expected": exp, "actual": actual,
                })
    if grid_cols < width:
        mismatches.append({"type": "grid_too_narrow", "expected": width, "actual": grid_cols})
    if grid_rows < needed_rows:
        mismatches.append({"type": "grid_too_short", "expected": needed_rows, "actual": grid_rows})
    # surplus = any non-empty cell outside the expected rectangle
    surplus: list[dict[str, Any]] = []
    scan_rows = len(values)
    for r in range(1, scan_rows + 1):
        row = values[r - 1]
        for c in range(1, max(len(row), grid_cols) + 1):
            if r <= needed_rows and c <= width:
                continue
            val = clean_cell(row[c - 1]) if c - 1 < len(row) else ""
            if val != "":
                surplus.append({"row": r, "col": c, "cell": f"{col_letter(c)}{r}", "value": val})
    actual_merges = normalize_merges(live.get("merges") or [])
    merges_ok = actual_merges == expected_merges
    if not merges_ok:
        mismatches.append({
            "type": "merge_mismatch", "expected": expected_merges, "actual": actual_merges,
            "extra": [m for m in actual_merges if m not in expected_merges],
            "missing": [m for m in expected_merges if m not in actual_merges],
        })
    surplus_checked = max(0, scan_rows * max(grid_cols, 0) - needed_rows * width)
    ok = not mismatches and not surplus and merges_ok
    return {
        "ok": bool(ok),
        "checked_cells": checked_cells,
        "surplus_checked": surplus_checked,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:60],
        "surplus_count": len(surplus),
        "surplus": surplus[:60],
        "residue_clean": not surplus,
        "merges_ok": merges_ok,
        "merges_expected": expected_merges,
        "merges_actual": actual_merges,
        "grid_cols": grid_cols,
        "grid_rows": grid_rows,
        "width": width,
        "needed_rows": needed_rows,
        "truncated": bool(live.get("truncated")),
    }


def _expected_merges_of(plan: SceneSheetPlan) -> list[list[int]]:
    if plan.merges:
        return normalize_merges(plan.merges)
    groups = plan.row1_groups or _row1_groups(int(plan.meta_col_count), plan.width - int(plan.meta_col_count))
    return _compose_merges(groups, int(plan.meta_col_count))


# ---------------------------------------------------------------------------
# Dimension-range helpers (add / delete columns & rows)
# ---------------------------------------------------------------------------


def _add_dimension(adapter: Any, token: str, sheet_id: str, major: str, length: int) -> dict[str, Any]:
    fn = getattr(adapter, "add_dimension", None)
    if callable(fn):
        res = fn(token, sheet_id, major, int(length))
        return res if isinstance(res, dict) else {"raw": res}
    client = getattr(adapter, "client", None)
    if client is not None and hasattr(client, "api_data"):
        return client.api_data(
            "POST", f"/sheets/v2/spreadsheets/{token}/dimension_range",
            body={"dimension": {"sheetId": sheet_id, "majorDimension": major, "length": int(length)}},
            what="add dimension",
        )
    raise SceneWriterError(
        f"adapter cannot add {major} dimensions: no add_dimension hook and no client.api_data",
        stage="dimension", reason="unsupported_adapter",
        hint="provider adapters are supported through client.api_data; fake adapters must implement add_dimension",
    )


def _delete_dimension(adapter: Any, token: str, sheet_id: str, major: str,
                      start_index: int, end_index: int) -> dict[str, Any]:
    """Delete a trailing dimension range.

    Observed live behaviour (flow2 bed build_scene.py: grid 21 cols, start=13,
    end=21 -> delCount=9 -> grid 12) means startIndex/endIndex are 1-based
    inclusive here.  We always pass start=target+1, end=current.
    """
    fn = getattr(adapter, "delete_dimension", None)
    if callable(fn):
        res = fn(token, sheet_id, major, int(start_index), int(end_index))
        return res if isinstance(res, dict) else {"raw": res}
    client = getattr(adapter, "client", None)
    if client is not None and hasattr(client, "api_data"):
        return client.api_data(
            "DELETE", f"/sheets/v2/spreadsheets/{token}/dimension_range",
            body={"dimension": {"sheetId": sheet_id, "majorDimension": major,
                                "startIndex": int(start_index), "endIndex": int(end_index)}},
            what="delete dimension",
        )
    raise SceneWriterError(
        f"adapter cannot delete {major} dimensions: no delete_dimension hook and no client.api_data",
        stage="dimension", reason="unsupported_adapter",
        hint="Use column_policy='clear' if the adapter cannot delete dimensions",
    )


def _sheet_by_id(adapter: Any, token: str, sid: str) -> dict[str, Any]:
    for s in adapter.get_sheets(token) or []:
        if str(s.get("sheet_id")) == sid:
            return s
    raise SceneWriterError(f"sheet {sid!r} disappeared from spreadsheet {token!r}",
                           stage="dimension", reason="sheet_not_found")


def _refresh_sheet(adapter: Any, token: str, sid: str, *, expect_cols: int | None = None,
                   expect_rows: int | None = None, sleep_fn: Any = None, attempts: int = 6) -> dict[str, Any]:
    sleep = sleep_fn or time.sleep
    info: dict[str, Any] = {}
    for i in range(max(attempts, 1)):
        info = _sheet_by_id(adapter, token, sid)
        gp = info.get("grid_properties") or {}
        cols = int(gp.get("column_count") or 0)
        rows = int(gp.get("row_count") or 0)
        if (expect_cols is None or cols == expect_cols) and (expect_rows is None or rows == expect_rows):
            break
        if i < attempts - 1:
            sleep(0.35)
    return info


# ---------------------------------------------------------------------------
# Diff / batching helpers
# ---------------------------------------------------------------------------


def _build_batches(sid: str, changes: list[dict[str, Any]], batch_size: int = 50,
                   batch_cell_limit: int = 2000) -> list[dict[str, Any]]:
    """Group changed cells into values_batch_update ranges (single cell A1:A1)."""
    ordered = sorted(changes, key=lambda x: (int(x["row"]), int(x["col"])))
    batches: list[dict[str, Any]] = []
    cur_ranges: list[tuple[str, list[list[str]]]] = []
    cur_cells: list[dict[str, Any]] = []
    cur_count = 0
    i = 0
    while i < len(ordered):
        ch = ordered[i]
        r = int(ch["row"])
        c1 = int(ch["col"])
        group = [ch]
        c2 = c1
        j = i + 1
        while j < len(ordered) and int(ordered[j]["row"]) == r and int(ordered[j]["col"]) == c2 + 1:
            group.append(ordered[j])
            c2 = int(ordered[j]["col"])
            j += 1
        rng = (f"{sid}!{col_letter(c1)}{r}:{col_letter(c2)}{r}" if c2 > c1
               else f"{sid}!{col_letter(c1)}{r}:{col_letter(c1)}{r}")
        vals = [[clean_cell(g["to"]) for g in group]]
        if cur_ranges and (len(cur_ranges) >= max(1, int(batch_size)) or cur_count + len(group) > batch_cell_limit):
            batches.append({"ranges": cur_ranges, "cells": cur_cells})
            cur_ranges, cur_cells, cur_count = [], [], 0
        cur_ranges.append((rng, vals))
        cur_cells.extend(group)
        cur_count += len(group)
        i = j
    if cur_ranges:
        batches.append({"ranges": cur_ranges, "cells": cur_cells})
    return batches


def _check_live_structure(plan: SceneSheetPlan, live: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Live scene sheet must be recognisable before we rewrite anything."""
    issues: list[dict[str, Any]] = []
    meta_count = int(plan.meta_col_count)
    values = live.get("values") or []
    if int(live.get("grid_cols") or 0) < 1 or int(live.get("grid_rows") or 0) < 1:
        issues.append(_issue("scene_live_grid_invalid", "线上场景表 grid 行列数无效，拒绝写入",
                             grid_cols=live.get("grid_cols"), grid_rows=live.get("grid_rows")))
        return issues
    header2 = values[1] if len(values) > 1 else []
    mapped: set[str] = set()
    for i in range(meta_count):
        letter = col_letter(i + 1)
        h = norm_text(header2[i]) if i < len(header2) else ""
        if not h:
            issues.append(_issue(
                "scene_live_meta_header_missing",
                f"线上场景表第 2 行元信息列 {letter} 表头为空，无法确认是场景清单",
                column=letter,
            ))
            continue
        f = _match_field(h, SCENE_META_SPECS)
        if f is None:
            issues.append(_issue(
                "scene_live_meta_header_irregular",
                f"线上场景表第 2 行元信息列 {letter} 表头 {h!r} 不规范/无法映射到场景字段，拒绝猜测重写",
                column=letter, actual=h,
            ))
        else:
            mapped.add(f)
    if "seq" not in mapped or "name" not in mapped:
        issues.append(_issue(
            "scene_live_meta_header_irregular",
            f"线上场景表元信息列映射不完整（需要序号/名称列，实际映射 {sorted(mapped)}）",
            mapped=sorted(mapped),
        ))
    return issues


def _plan_summary(plan: SceneSheetPlan) -> dict[str, Any]:
    acts = [c for c in (plan.columns or []) if c.get("kind") == "activity"]
    return {
        "sheet_title": plan.sheet_title,
        "meta_cols": int(plan.meta_col_count),
        "activity_cols": [{"letter": c.get("letter"), "header": c.get("header"),
                           "code": c.get("activity_code"), "role": c.get("role_text")} for c in acts],
        "activity_count": len(acts),
        "total_cols": plan.width,
        "row_count": plan.row_count,
        "needed_rows": plan.needed_rows,
        "checkmarks": int(plan.checkmark_count),
        "merges": _expected_merges_of(plan),
        "meta_headers": [clean_cell(x) for x in (plan.header or [])[: int(plan.meta_col_count)]],
    }


def _base_result(plan: SceneSheetPlan, *, dry_run: bool, column_policy: str, started_at: str) -> dict[str, Any]:
    return {
        "schema": SCENE_RESULT_SCHEMA,
        "status": "unknown",
        "ok": False,
        "no_op": False,
        "dry_run": bool(dry_run),
        "column_policy": column_policy,
        "started_at": started_at,
        "finished_at": None,
        "plan_sha256": _sha(plan.to_dict()),
        "expected": _plan_summary(plan),
        "grid_before": None,
        "grid_after": None,
        "diff": {},
        "writes": [],
        "write_calls": 0,
        "value_write_calls": 0,
        "cell_writes": 0,
        "readback": None,
        "residue": None,
        "issues": [],
        "error": None,
        "rollback": None,
    }


def _coerce_plan(plan: Any) -> SceneSheetPlan:
    if isinstance(plan, SceneSheetPlan):
        return plan
    if isinstance(plan, Mapping):
        if plan.get("schema") == SCENE_PLAN_SCHEMA:
            return SceneSheetPlan.from_dict(plan)
        return SceneSheetPlan.from_projector(plan)
    raise TypeError(f"plan must be SceneSheetPlan or mapping, got {type(plan).__name__}")


# ---------------------------------------------------------------------------
# execute_scene_plan
# ---------------------------------------------------------------------------


def execute_scene_plan(
    adapter: Any,
    scene_token: str,
    plan: Any,
    dry_run: bool = False,
    *,
    column_policy: str = "clear",
    row_policy: str = "clear",
    batch_size: int = 50,
    batch_cell_limit: int = 2000,
    max_scan_rows: int | None = None,
    op_delay: float = 0.0,
    sleep_fn: Any = None,
) -> dict[str, Any]:
    """Execute a scene-sheet plan with diff-only writes, readback and rollback."""
    started_at = _now_iso()
    if column_policy not in ("clear", "shrink"):
        raise ValueError("column_policy must be 'clear' or 'shrink'")
    if row_policy not in ("clear", "shrink"):
        raise ValueError("row_policy must be 'clear' or 'shrink'")
    sp = _coerce_plan(plan)
    result = _base_result(sp, dry_run=dry_run, column_policy=column_policy, started_at=started_at)
    sleep = sleep_fn or time.sleep

    if not sp.ok:
        result.update({
            "status": "needs_review", "ok": False, "finished_at": _now_iso(),
            "issues": copy.deepcopy(sp.issues),
        })
        return result

    # ---- read live state ----
    try:
        live0 = read_scene_layout(adapter, scene_token, sheet_title=sp.sheet_title, max_scan_rows=max_scan_rows)
    except SceneWriterError as exc:
        result.update({"status": "failed", "ok": False, "finished_at": _now_iso(), "error": exc.to_dict()})
        return result
    except Exception as exc:  # noqa: BLE001 - surface structured failure
        result.update({"status": "failed", "ok": False, "finished_at": _now_iso(),
                       "error": {"stage": "read", "reason": "read_failed", "type": exc.__class__.__name__,
                                 "message": str(exc)[:500]}})
        return result

    sid = live0["sheet_id"]
    title = live0["sheet_title"]
    live_issues = _check_live_structure(sp, live0)
    if live_issues:
        result.update({
            "status": "needs_review", "ok": False, "finished_at": _now_iso(),
            "issues": live_issues, "grid_before": _grid_of(live0),
            "readback": None,
        })
        return result

    width = sp.width
    needed_rows = sp.needed_rows
    expected = sp.desired_matrix()
    expected_merges = _expected_merges_of(sp)
    grid_cols0 = int(live0["grid_cols"])
    grid_rows0 = int(live0["grid_rows"])
    values0 = live0["values"]
    scan_rows = len(values0)
    merges0 = normalize_merges(live0["merges"])
    frozen0 = [live0.get("frozen_rows"), live0.get("frozen_cols")]
    dv0 = live0["dv"]

    result["grid_before"] = _grid_of(live0)
    result["sheet"] = {"token": scene_token, "sheet_id": sid, "sheet_title": title}

    # ---- diff: cells ----
    changes: list[dict[str, Any]] = []
    for r in range(1, needed_rows + 1):
        for c in range(1, width + 1):
            exp = expected[r - 1][c - 1]
            cur = _cell(values0, r, c)
            if cur != exp:
                changes.append({"row": r, "col": c, "cell": f"{col_letter(c)}{r}",
                                "from": cur, "to": exp, "kind": "plan"})
    # surplus columns
    extra_cols = max(0, grid_cols0 - width)
    deleted_cols_planned = extra_cols if (column_policy == "shrink" and extra_cols > 0) else 0
    skipped_deleted_cells: list[dict[str, Any]] = []
    if extra_cols > 0:
        if column_policy == "clear":
            for r in range(1, scan_rows + 1):
                for c in range(width + 1, grid_cols0 + 1):
                    cur = _cell(values0, r, c)
                    if cur != "":
                        changes.append({"row": r, "col": c, "cell": f"{col_letter(c)}{r}",
                                        "from": cur, "to": "", "kind": "surplus_column"})
        else:
            for r in range(1, scan_rows + 1):
                for c in range(width + 1, grid_cols0 + 1):
                    cur = _cell(values0, r, c)
                    if cur != "":
                        skipped_deleted_cells.append({"row": r, "col": c, "cell": f"{col_letter(c)}{r}", "value": cur})
    # surplus rows (remaining columns only; surplus columns handled above)
    if scan_rows > needed_rows:
        for r in range(needed_rows + 1, scan_rows + 1):
            for c in range(1, width + 1):
                cur = _cell(values0, r, c)
                if cur != "":
                    changes.append({"row": r, "col": c, "cell": f"{col_letter(c)}{r}",
                                    "from": cur, "to": "", "kind": "surplus_row"})
    _row_shrink_capable = (hasattr(adapter, "delete_dimension")
                           or hasattr(getattr(adapter, "client", None), "api_data"))
    deleted_rows_planned = (grid_rows0 - needed_rows) if (
        row_policy == "shrink" and _row_shrink_capable
        and grid_rows0 > needed_rows and scan_rows >= grid_rows0) else 0

    # ---- diff: merges ----
    extra_merges = [m for m in merges0 if m not in expected_merges]
    missing_merges = [m for m in expected_merges if m not in merges0]

    # ---- diff: grid ----
    add_cols = max(0, width - grid_cols0)
    add_rows = max(0, needed_rows - grid_rows0)

    def _merge_summary() -> dict[str, Any]:
        return {
            "expected": expected_merges,
            "actual_before": merges0,
            "extra_to_unmerge": extra_merges,
            "extra_a1": [_merge_a1(m) for m in extra_merges],
            "missing_to_merge": missing_merges,
            "missing_a1": [_merge_a1(m) for m in missing_merges],
        }

    result["diff"] = {
        "cells": changes[:400],
        "cell_change_count": len(changes),
        "cell_change_count_by_kind": _count_by(changes, "kind"),
        "columns_to_add": add_cols,
        "rows_to_add": add_rows,
        "columns_to_delete": deleted_cols_planned,
        "columns_surplus_retained": (extra_cols if column_policy == "clear" else 0),
        "cells_in_deleted_columns_skipped": len(skipped_deleted_cells),
        "merges": _merge_summary(),
    }

    # ---- planned ops ----
    value_batches = _build_batches(sid, changes, batch_size=batch_size, batch_cell_limit=batch_cell_limit)
    planned = {
        "add_columns": add_cols,
        "add_rows": add_rows,
        "delete_columns": deleted_cols_planned,
        "delete_rows": deleted_rows_planned,
        "unmerge_merges": [_merge_a1(m) for m in extra_merges],
        "merge_merges": [_merge_a1(m) for m in missing_merges],
        "value_batches": len(value_batches),
        "value_ranges": [rng for b in value_batches for rng, _ in b["ranges"]],
        "value_cells": len(changes),
        "planned_write_calls": (
            (1 if add_cols else 0) + (1 if add_rows else 0) + len(extra_merges)
            + len(value_batches) + (1 if deleted_cols_planned else 0) + len(missing_merges)
            + (1 if deleted_rows_planned else 0)
        ),
    }
    result["planned"] = planned

    nothing_to_do = (
        not changes and not extra_merges and not missing_merges
        and add_cols == 0 and add_rows == 0 and deleted_cols_planned == 0 and deleted_rows_planned == 0
    )

    if dry_run:
        result.update({
            "status": "dry_run", "ok": True, "no_op": False,
            "would_write": not nothing_to_do, "finished_at": _now_iso(),
            "grid_after": None,
        })
        return result

    if nothing_to_do:
        # verify the live state is already exactly as planned before calling it no-op
        verify0 = verify_scene_layout(live0, sp)
        result.update({
            "status": "no_op" if verify0["ok"] else "readback_mismatch",
            "ok": bool(verify0["ok"]), "no_op": True, "write_calls": 0,
            "readback": _readback_block(verify0, live0, live0, dv0, dv0, frozen0, frozen0),
            "residue": {"nonempty_surplus": verify0["surplus"], "clean": verify0["residue_clean"]},
            "finished_at": _now_iso(), "grid_after": _grid_of(live0),
            "diff": {**result["diff"], "cells": [], "cell_change_count": 0,
                     "cell_change_count_by_kind": {}},
        })
        return result

    # =====================================================================
    # Apply (with compensation on failure)
    # =====================================================================
    ops_done: dict[str, Any] = {"added_columns": 0, "added_rows": 0, "unmerged": [], "merged": [],
                                "deleted_columns_requested": 0, "deleted_columns": 0,
                                "deleted_rows_requested": 0, "deleted_rows": 0}
    attempted_cells: list[dict[str, Any]] = []
    write_calls = 0
    value_write_calls = 0
    writes: list[dict[str, Any]] = []

    def _delay() -> None:
        if op_delay and op_delay > 0:
            sleep(op_delay)

    try:
        # 1) expand grid
        if add_cols:
            _add_dimension(adapter, scene_token, sid, "COLUMNS", add_cols)
            write_calls += 1
            ops_done["added_columns"] = add_cols
            writes.append({"op": "add_dimension", "dimension": "COLUMNS", "length": add_cols})
            _delay()
        if add_rows:
            _add_dimension(adapter, scene_token, sid, "ROWS", add_rows)
            write_calls += 1
            ops_done["added_rows"] = add_rows
            writes.append({"op": "add_dimension", "dimension": "ROWS", "length": add_rows})
            _delay()
        if add_cols or add_rows:
            _refresh_sheet(adapter, scene_token, sid,
                           expect_cols=max(grid_cols0, width), expect_rows=max(grid_rows0, needed_rows),
                           sleep_fn=sleep)

        # 2) unmerge extra merges (stale row-1 spans / old data merges)
        for m in extra_merges:
            rng = _merge_api_range(sid, m)
            adapter.unmerge_cells(scene_token, rng)
            write_calls += 1
            ops_done["unmerged"].append(_merge_a1(m))
            writes.append({"op": "unmerge_cells", "range": _merge_a1(m)})
            _delay()

        # 3) write changed cells (diff-only)
        for batch in value_batches:
            ranges = [(rng, vals) for rng, vals in batch["ranges"]]
            batch_cells = batch["cells"]
            attempted_cells.extend(batch_cells)
            adapter.batch_update_values(scene_token, ranges)
            write_calls += 1
            value_write_calls += 1
            writes.append({
                "op": "values_batch_update",
                "ranges": [rng for rng, _ in ranges],
                "cell_count": len(batch_cells),
            })
            _delay()

        # 4) shrink trailing columns (shrink policy only; after unmerge, never meta cols)
        remaining_surplus_cols: list[int] = []
        if deleted_cols_planned > 0:
            ops_done["deleted_columns_requested"] = deleted_cols_planned
            _delete_dimension(adapter, scene_token, sid, "COLUMNS", width + 1, grid_cols0)
            write_calls += 1
            info_after = _refresh_sheet(adapter, scene_token, sid, expect_cols=width, sleep_fn=sleep)
            gp_after = info_after.get("grid_properties") or {}
            grid_cols_now = int(gp_after.get("column_count") or 0)
            ops_done["deleted_columns"] = max(0, grid_cols0 - grid_cols_now)
            writes.append({"op": "delete_dimension", "dimension": "COLUMNS",
                           "startIndex": width + 1, "endIndex": grid_cols0,
                           "requested": deleted_cols_planned, "deleted": ops_done["deleted_columns"],
                           "grid_cols_after": grid_cols_now})
            _delay()
            if grid_cols_now > width:
                remaining_surplus_cols = list(range(width + 1, grid_cols_now + 1))

        # fallback: if DELETE did not remove all trailing columns, clear their contents
        if remaining_surplus_cols:
            live_mid = read_scene_layout(adapter, scene_token, sheet_title=title, max_scan_rows=max_scan_rows)
            extra_changes: list[dict[str, Any]] = []
            for r in range(1, len(live_mid["values"]) + 1):
                for c in remaining_surplus_cols:
                    cur = _cell(live_mid["values"], r, c)
                    if cur != "":
                        extra_changes.append({"row": r, "col": c, "cell": f"{col_letter(c)}{r}",
                                              "from": cur, "to": "", "kind": "surplus_column_fallback"})
            for batch in _build_batches(sid, extra_changes, batch_size=batch_size, batch_cell_limit=batch_cell_limit):
                ranges = [(rng, vals) for rng, vals in batch["ranges"]]
                batch_cells = batch["cells"]
                attempted_cells.extend(batch_cells)
                adapter.batch_update_values(scene_token, ranges)
                write_calls += 1
                value_write_calls += 1
                writes.append({"op": "values_batch_update", "fallback": "surplus_columns",
                               "ranges": [rng for rng, _ in ranges], "cell_count": len(batch_cells)})
                _delay()
            changes = changes + extra_changes

        # 5) merge missing expected merges (recompute against current state)
        cur_info = _sheet_by_id(adapter, scene_token, sid)
        cur_merges = normalize_merges(cur_info.get("merges") or [])
        # any still-extra merge after delete? remove first, then merge expected
        for m in list(cur_merges):
            if m not in expected_merges:
                rng = _merge_api_range(sid, m)
                adapter.unmerge_cells(scene_token, rng)
                write_calls += 1
                ops_done["unmerged"].append(_merge_a1(m))
                writes.append({"op": "unmerge_cells", "range": _merge_a1(m), "post_delete": True})
                _delay()
        cur_info = _sheet_by_id(adapter, scene_token, sid)
        cur_merges = normalize_merges(cur_info.get("merges") or [])
        for m in expected_merges:
            if m not in cur_merges:
                rng = _merge_api_range(sid, m)
                adapter.merge_cells(scene_token, rng)
                write_calls += 1
                ops_done["merged"].append(_merge_a1(m))
                writes.append({"op": "merge_cells", "range": _merge_a1(m)})
                _delay()

        # 6) shrink trailing rows only when the entire surplus area was blank
        # in the original live snapshot. Rollback re-adds empty rows.
        if deleted_rows_planned > 0:
            ops_done["deleted_rows_requested"] = deleted_rows_planned
            _delete_dimension(adapter, scene_token, sid, "ROWS", needed_rows + 1, grid_rows0)
            write_calls += 1
            info_rows = _refresh_sheet(adapter, scene_token, sid, expect_rows=needed_rows, sleep_fn=sleep)
            gp_rows = info_rows.get("grid_properties") or {}
            grid_rows_now = int(gp_rows.get("row_count") or 0)
            ops_done["deleted_rows"] = max(0, grid_rows0 - grid_rows_now)
            writes.append({"op": "delete_dimension", "dimension": "ROWS",
                           "startIndex": needed_rows + 1, "endIndex": grid_rows0,
                           "requested": deleted_rows_planned, "deleted": ops_done["deleted_rows"],
                           "grid_rows_after": grid_rows_now})
            _delay()
    except Exception as exc:  # noqa: BLE001 - compensate + record, never claim success
        rollback = _compensate_scene(
            adapter, scene_token, sid, title, live0, ops_done, attempted_cells,
            batch_size=batch_size, batch_cell_limit=batch_cell_limit,
            max_scan_rows=max_scan_rows, sleep_fn=sleep,
        )
        restored = rollback.get("restored")
        result.update({
            "status": "failed_compensated" if restored else "failed",
            "ok": False, "no_op": False, "write_calls": write_calls,
            "value_write_calls": value_write_calls,
            "cell_writes": sum(1 for _ in attempted_cells),
            "writes": writes, "finished_at": _now_iso(),
            "error": {"stage": "write", "type": exc.__class__.__name__, "message": str(exc)[:500],
                      "write_calls_before_error": write_calls},
            "rollback": rollback,
        })
        return result

    # ---- readback (fresh full read) ----
    try:
        live1 = read_scene_layout(adapter, scene_token, sheet_title=title, max_scan_rows=max_scan_rows)
    except Exception as exc:  # noqa: BLE001
        result.update({
            "status": "readback_mismatch", "ok": False, "no_op": False,
            "write_calls": write_calls, "value_write_calls": value_write_calls,
            "cell_writes": len(attempted_cells), "writes": writes,
            "finished_at": _now_iso(),
            "error": {"stage": "readback", "type": exc.__class__.__name__, "message": str(exc)[:500]},
        })
        return result

    verify = verify_scene_layout(live1, sp)
    frozen1 = [live1.get("frozen_rows"), live1.get("frozen_cols")]
    dv1 = live1["dv"]
    readback_block = _readback_block(verify, live0, live1, dv0, dv1, frozen0, frozen1)
    # shrink-policy consistency: requested deletions must be recorded honestly
    if deleted_cols_planned > 0 and int(live1["grid_cols"]) >= grid_cols0:
        readback_block["columns_deleted_note"] = (
            f"requested delete of {deleted_cols_planned} columns but grid_cols_after={live1['grid_cols']}"
        )
    ok = bool(verify["ok"] and readback_block["frozen"]["unchanged"] is True
              and readback_block["dv"]["unchanged"] is not False)
    result.update({
        "status": "applied" if ok else "readback_mismatch",
        "ok": ok, "no_op": False, "write_calls": write_calls,
        "value_write_calls": value_write_calls, "cell_writes": len(attempted_cells),
        "writes": writes, "grid_after": _grid_of(live1),
        "readback": readback_block,
        "residue": {"nonempty_surplus": verify["surplus"], "clean": verify["residue_clean"]},
        "columns_deleted": ops_done.get("deleted_columns", 0),
        "rows_deleted": ops_done.get("deleted_rows", 0),
        "columns_added": ops_done.get("added_columns", 0),
        "rows_added": ops_done.get("added_rows", 0),
        "finished_at": _now_iso(),
    })
    return result


def apply_scene_plan(adapter: Any, scene_token: str, plan: Any, **kwargs: Any) -> dict[str, Any]:
    """Alias of :func:`execute_scene_plan` (write mode unless dry_run=True)."""
    return execute_scene_plan(adapter, scene_token, plan, **kwargs)


# ---------------------------------------------------------------------------
# Result helpers / compensation
# ---------------------------------------------------------------------------


def _grid_of(live: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "rows": live.get("grid_rows"),
        "cols": live.get("grid_cols"),
        "frozen_rows": live.get("frozen_rows"),
        "frozen_cols": live.get("frozen_cols"),
    }


def _count_by(items: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for it in items:
        k = str(it.get(key))
        out[k] = out.get(k, 0) + 1
    return out


def _readback_block(
    verify: dict[str, Any],
    live_before: Mapping[str, Any],
    live_after: Mapping[str, Any],
    dv_before: Mapping[str, Any],
    dv_after: Mapping[str, Any],
    frozen_before: list[Any],
    frozen_after: list[Any],
) -> dict[str, Any]:
    frozen_ok = frozen_before == frozen_after
    dv_b = dv_before or {}
    dv_a = dv_after or {}
    if dv_b.get("status") == "ok" and dv_a.get("status") == "ok":
        dv_unchanged: bool | None = dv_b.get("items") == dv_a.get("items")
        dv_status = "verified" if dv_unchanged else "changed"
    else:
        dv_unchanged = None
        dv_status = "unreadable"
    return {
        "ok": bool(verify["ok"] and frozen_ok and dv_unchanged is not False),
        "checked_cells": verify["checked_cells"],
        "surplus_checked": verify["surplus_checked"],
        "mismatch_count": verify["mismatch_count"],
        "mismatches": verify["mismatches"],
        "surplus_count": verify["surplus_count"],
        "surplus": verify["surplus"],
        "residue_clean": verify["residue_clean"],
        "merges_ok": verify["merges_ok"],
        "merges_expected": verify["merges_expected"],
        "merges_actual": verify["merges_actual"],
        "grid_ok": not any(m.get("type", "").startswith("grid_") for m in verify["mismatches"]),
        "grid_before": _grid_of(live_before),
        "grid_after": _grid_of(live_after),
        "frozen": {"before": frozen_before, "after": frozen_after, "unchanged": frozen_ok},
        "dv": {
            "status": dv_status,
            "unchanged": dv_unchanged,
            "before_count": len(dv_b.get("items") or []),
            "after_count": len(dv_a.get("items") or []),
            "before_status": dv_b.get("status"),
            "after_status": dv_a.get("status"),
            "items_sha256": _sha(dv_a.get("items") or []),
        },
        "values_sha256": _sha([[clean_cell(x) for x in r] for r in (live_after.get("values") or [])]),
    }


def _compensate_scene(
    adapter: Any,
    scene_token: str,
    sid: str,
    title: str,
    live0: Mapping[str, Any],
    ops_done: Mapping[str, Any],
    attempted_cells: list[dict[str, Any]],
    *,
    batch_size: int,
    batch_cell_limit: int,
    max_scan_rows: int | None,
    sleep_fn: Any = None,
) -> dict[str, Any]:
    """Best-effort rollback: restore written values, undo merges, drop added dims."""
    actions: list[dict[str, Any]] = []
    # A shrink may have deleted surplus rows; re-add them BEFORE restoring any
    # original values that lived in those rows.
    deleted_rows = int(ops_done.get("deleted_rows_requested") or 0)
    if deleted_rows:
        try:
            _add_dimension(adapter, scene_token, sid, "ROWS", deleted_rows)
            actions.append({"op": "restore_deleted_empty_rows", "length": deleted_rows, "ok": True})
        except Exception as exc:  # noqa: BLE001
            actions.append({"op": "restore_deleted_empty_rows", "ok": False, "error": str(exc)[:300]})
    # 1) restore original values for every attempted cell that now differs
    try:
        live_now = read_scene_layout(adapter, scene_token, sheet_title=title, max_scan_rows=max_scan_rows)
        restore_changes: list[dict[str, Any]] = []
        for ch in attempted_cells:
            r, c = int(ch["row"]), int(ch["col"])
            orig = clean_cell(ch.get("from"))
            cur = _cell(live_now["values"], r, c)
            if cur != orig and c <= int(live_now["grid_cols"]) and r <= int(live_now["grid_rows"]):
                restore_changes.append({"row": r, "col": c, "cell": ch.get("cell"),
                                        "from": cur, "to": orig, "kind": "rollback"})
        for batch in _build_batches(sid, restore_changes, batch_size=batch_size, batch_cell_limit=batch_cell_limit):
            ranges = [(rng, vals) for rng, vals in batch["ranges"]]
            adapter.batch_update_values(scene_token, ranges)
            actions.append({"op": "restore_values", "ranges": [rng for rng, _ in ranges],
                            "cell_count": len(batch["cells"]), "ok": True})
    except Exception as exc:  # noqa: BLE001
        actions.append({"op": "restore_values", "ok": False, "error": str(exc)[:300]})

    # 2) undo added merges, restore unmerged merges
    for rng in reversed(list(ops_done.get("merged") or [])):
        try:
            adapter.unmerge_cells(scene_token, f"{sid}!{rng}")
            actions.append({"op": "unmerge_added_merge", "range": rng, "ok": True})
        except Exception as exc:  # noqa: BLE001
            actions.append({"op": "unmerge_added_merge", "range": rng, "ok": False, "error": str(exc)[:300]})
    for rng in reversed(list(ops_done.get("unmerged") or [])):
        try:
            adapter.merge_cells(scene_token, f"{sid}!{rng}")
            actions.append({"op": "remerge_original", "range": rng, "ok": True})
        except Exception as exc:  # noqa: BLE001
            actions.append({"op": "remerge_original", "range": rng, "ok": False, "error": str(exc)[:300]})

    # 3) remove dimensions that were appended by this execution (they were empty before)
    added_cols = int(ops_done.get("added_columns") or 0)
    added_rows = int(ops_done.get("added_rows") or 0)
    grid_cols0 = int(live0["grid_cols"])
    grid_rows0 = int(live0["grid_rows"])
    if added_cols:
        try:
            _delete_dimension(adapter, scene_token, sid, "COLUMNS", grid_cols0 + 1, grid_cols0 + added_cols)
            actions.append({"op": "delete_added_columns", "startIndex": grid_cols0 + 1,
                            "endIndex": grid_cols0 + added_cols, "ok": True})
        except Exception as exc:  # noqa: BLE001
            actions.append({"op": "delete_added_columns", "ok": False, "error": str(exc)[:300]})
    if added_rows:
        try:
            _delete_dimension(adapter, scene_token, sid, "ROWS", grid_rows0 + 1, grid_rows0 + added_rows)
            actions.append({"op": "delete_added_rows", "startIndex": grid_rows0 + 1,
                            "endIndex": grid_rows0 + added_rows, "ok": True})
        except Exception as exc:  # noqa: BLE001
            actions.append({"op": "delete_added_rows", "ok": False, "error": str(exc)[:300]})

    # 4) verify restored state equals the state before execution
    restored: bool | None = None
    final_digest: str | None = None
    try:
        fin = read_scene_layout(adapter, scene_token, sheet_title=title, max_scan_rows=max_scan_rows)
        final_digest = layout_digest(fin)
        same_dims = int(fin["grid_cols"]) == grid_cols0 and int(fin["grid_rows"]) == grid_rows0
        same_values = fin["values"] == live0["values"]
        same_merges = normalize_merges(fin["merges"]) == normalize_merges(live0["merges"])
        restored = bool(same_dims and same_values and same_merges)
        actions.append({"op": "verify_restore", "ok": restored, "digest": final_digest,
                        "same_dims": same_dims, "same_values": same_values, "same_merges": same_merges})
    except Exception as exc:  # noqa: BLE001
        actions.append({"op": "verify_restore", "ok": False, "error": str(exc)[:300]})
    irreversible: dict[str, Any] = {}
    if int(ops_done.get("deleted_columns") or 0) > 0 or int(ops_done.get("deleted_columns_requested") or 0) > 0:
        irreversible["deleted_columns"] = {
            "requested": ops_done.get("deleted_columns_requested"),
            "deleted": ops_done.get("deleted_columns"),
            "note": "deleted trailing columns were surplus (stale) columns; their old contents are not restored",
        }
    return {
        "attempted": True,
        "actions": actions,
        "restored": restored,
        "final_digest": final_digest,
        "before_digest": layout_digest(live0),
        "irreversible": irreversible,
    }


def restore_scene_layout(
    adapter: Any,
    scene_token: str,
    snapshot: Mapping[str, Any],
    *,
    sheet_title: str | None = None,
    max_scan_rows: int | None = None,
    batch_size: int = 50,
    batch_cell_limit: int = 2000,
) -> dict[str, Any]:
    """Best-effort cross-component rollback to a ``read_scene_layout`` snapshot.

    Restores grid dimensions, merges and cell values of the one scene tab, then
    independently reads the layout back and reports whether it matches the
    snapshot.  Failures are returned as structured evidence, never hidden.
    """
    out: dict[str, Any] = {
        "schema": "flow-expert.scene-writer.restore/1.0", "ok": False,
        "status": "not_run", "write_calls": 0, "actions": [],
    }
    try:
        sid = str(snapshot.get("sheet_id") or "")
        title = str(sheet_title or snapshot.get("sheet_title") or SCENE_TAB_TITLE)
        snap_cols = int(snapshot.get("grid_cols") or 0)
        snap_rows = int(snapshot.get("grid_rows") or 0)
        if not sid or snap_cols < 1 or snap_rows < 1:
            raise ValueError("invalid scene snapshot")
        snap_values = [[clean_cell(x) for x in (r or [])] for r in (snapshot.get("values") or [])]
        snap_values = [(row + [""] * snap_cols)[:snap_cols] for row in snap_values]
        snap_merges = normalize_merges(snapshot.get("merges") or [])
        cur = read_scene_layout(adapter, scene_token, sheet_title=title, max_scan_rows=max_scan_rows)
        cur_cols = int(cur.get("grid_cols") or 0)
        cur_rows = int(cur.get("grid_rows") or 0)
        if cur_cols < snap_cols:
            _add_dimension(adapter, scene_token, sid, "COLUMNS", snap_cols - cur_cols)
            out["write_calls"] += 1
            out["actions"].append({"op": "add_columns", "n": snap_cols - cur_cols})
        elif cur_cols > snap_cols:
            _delete_dimension(adapter, scene_token, sid, "COLUMNS", snap_cols + 1, cur_cols)
            out["write_calls"] += 1
            out["actions"].append({"op": "delete_columns", "start": snap_cols + 1, "end": cur_cols})
        if cur_rows < snap_rows:
            _add_dimension(adapter, scene_token, sid, "ROWS", snap_rows - cur_rows)
            out["write_calls"] += 1
            out["actions"].append({"op": "add_rows", "n": snap_rows - cur_rows})
        elif cur_rows > snap_rows:
            _delete_dimension(adapter, scene_token, sid, "ROWS", snap_rows + 1, cur_rows)
            out["write_calls"] += 1
            out["actions"].append({"op": "delete_rows", "start": snap_rows + 1, "end": cur_rows})
        cur_info = _sheet_by_id(adapter, scene_token, sid)
        cur_merges = normalize_merges(cur_info.get("merges") or [])
        for m in cur_merges:
            if m not in snap_merges:
                adapter.unmerge_cells(scene_token, _merge_api_range(sid, m))
                out["write_calls"] += 1
                out["actions"].append({"op": "unmerge", "range": _merge_a1(m)})
        for m in snap_merges:
            if m not in cur_merges:
                adapter.merge_cells(scene_token, _merge_api_range(sid, m))
                out["write_calls"] += 1
                out["actions"].append({"op": "merge", "range": _merge_a1(m)})
        mid = read_scene_layout(adapter, scene_token, sheet_title=title, max_scan_rows=max_scan_rows)
        changes: list[dict[str, Any]] = []
        for r in range(1, snap_rows + 1):
            for c in range(1, snap_cols + 1):
                exp = snap_values[r - 1][c - 1] if r - 1 < len(snap_values) else ""
                got = _cell(mid.get("values") or [], r, c)
                if got != exp:
                    changes.append({"row": r, "col": c, "cell": f"{col_letter(c)}{r}",
                                    "from": got, "to": exp, "kind": "rollback"})
        for batch in _build_batches(sid, changes, batch_size=batch_size, batch_cell_limit=batch_cell_limit):
            adapter.batch_update_values(scene_token, [(rng, vals) for rng, vals in batch["ranges"]])
            out["write_calls"] += 1
            out["actions"].append({"op": "restore_values", "cell_count": len(batch["cells"])})
        fin = read_scene_layout(adapter, scene_token, sheet_title=title, max_scan_rows=max_scan_rows)
        dims_ok = int(fin.get("grid_cols") or 0) == snap_cols and int(fin.get("grid_rows") or 0) == snap_rows
        values_ok = all(
            _cell(fin.get("values") or [], r, c)
            == (snap_values[r - 1][c - 1] if r - 1 < len(snap_values) else "")
            for r in range(1, snap_rows + 1) for c in range(1, snap_cols + 1)
        )
        merges_ok = normalize_merges(fin.get("merges") or []) == snap_merges
        out.update({
            "ok": bool(dims_ok and values_ok and merges_ok),
            "status": "restored" if (dims_ok and values_ok and merges_ok) else "restore_incomplete",
            "dims_ok": dims_ok, "values_ok": values_ok, "merges_ok": merges_ok,
            "final_digest": layout_digest(fin), "before_digest": layout_digest(snapshot),
        })
    except Exception as exc:  # noqa: BLE001
        out.update({"ok": False, "status": "restore_failed", "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
    return out
