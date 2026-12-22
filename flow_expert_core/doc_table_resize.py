"""Pure in-memory planner/executor/verifier for resizing the four protected
flow-document tables (KCP / roles / L5 activities / KPI) to model row counts.

Scope and boundaries
--------------------
* This module never performs network or file I/O and never imports a Feishu
  client.  :func:`plan_doc_table_resize` is pure data work;
  :func:`execute_doc_table_resize` only calls the two row methods of an
  injected adapter; :func:`verify_doc_table_resize` only checks numbers/headers
  supplied by the caller.
* Mapping is by **real header names** (the same header signatures as
  ``projector._classify_doc_table`` / ``doc_writer._classify_candidates``),
  never by table order or column number.  Tables are emitted in canonical
  order ``kcp``, ``roles``, ``l5``, ``kpi``.
* Data rows exclude the protected header row.  A template table's total row
  count (``row_count`` / ``row_size``, header included) yields
  ``current_data_rows = row_count - 1``.  Targets come from a FlowModel
  (``kcps`` / ``roles`` / ``activities`` / ``metrics`` lengths), a
  model-shaped mapping, or a ready projector / doc-writer plan (``row_count``
  per doc table).  An empty model list means target 0.

Feishu docx table row semantics used here (verified against the existing
product code and live scripts in this repository, not re-probed online here)
----------------------------------------------------------------------------
* Table row index ``0`` is the header row; data rows are ``1 .. row_size-1``.
* ``insert_table_row(doc_token, table_block_id, row_index)`` inserts one row at
  0-based ``row_index``; inserting at ``row_index == row_size`` appends at the
  end.  Expansion therefore appends at the **data-area tail**:
  ``row_index = current_total_rows, current_total_rows + 1, ...`` (the same
  pattern as the repository's existing online-bed build script and
  ``sync_engine.py``).  Each insert is one adapter call.
* ``delete_table_rows(doc_token, table_block_id, start_index, end_index)``
  deletes the 0-based **half-open** range ``[start_index, end_index)`` (the
  same convention as the online-bed build script's ``delete(target_rs, rs0)``
  and ``sync_engine.py``'s ``delete(row_index, row_index + 1)``).  Shrinking is a
  single delete of the data-area tail ``[target_data_rows + 1,
  current_total_rows)``; the header row ``0`` and the kept data rows are never
  included.
* Every row is either appended at the tail or removed from the tail only:
  no operation reorders or rewrites existing rows, and the header row is never
  touched.

Target 0 (explicit needs_review, never faked)
---------------------------------------------
Deleting *all* data rows would leave a header-only table.  That boundary is
not verified against the real Feishu API (live scripts never shrank a table to
``row_size == 1``), so when ``target_data_rows == 0`` and the template still
has data rows the plan is ``status="needs_review"`` / ``ok=False`` /
``executable=False``: the table records ``blocked_reason`` and **all**
operations in the plan are withheld (no partial write plan).  Executing such a
plan is refused with zero adapter calls.  If the template already has zero
data rows and the target is zero, no row change is needed (empty operations).

Plan statuses
-------------
* ``ready``: executable; per-table operations are present (possibly empty).
* ``needs_review``: structurally understood but blocked (target 0 with rows to
  delete); operations are withheld.
* ``rejected``: guard or structure failure (empty / protected ``doc_token``,
  invalid template schema, missing/duplicate/ambiguous table, unknown row
  count, unsupported model/plan, plan/template mismatch).  No operations.

Execution is fail-closed and never retries
------------------------------------------
:func:`execute_doc_table_resize` validates the plan (recomputing the safe
operations and comparing them) before any call.  ``dry_run=True`` (default)
makes zero adapter calls.  Applying calls, per operation, only
``adapter.insert_table_row(doc_token, block_id, row_index)`` or
``adapter.delete_table_rows(doc_token, block_id, start_index, end_index)``;
it never retries.  The first exception or explicit adapter failure result
stops immediately: the result is ``ok=False``, ``status="failed"``, with
``completed`` (succeeded operations only), ``remaining`` (the failed operation
and everything not attempted) and ``failed_operation``/``error``.  Succeeded
row operations are **not rolled back** here; the caller must read the live
document back and repair/decide before any cell writes.

Readback verification
---------------------
:func:`execute_doc_table_resize` has no read access to the document; it does
not claim success of the whole resize.  After reading the document back, pass
``after_rows_by_key`` to :func:`verify_doc_table_resize`.  Each value may be:

* a full rows matrix (``[[header cells...], [data row...], ...]``), or
* a mapping with ``rows`` (full matrix) or ``header`` + ``data_rows`` (int or
  list of data rows) / ``data`` / ``row_size``/``total_rows``/``row_count``
  (total rows incl. header), optionally ``block_id``; or
* an ``int`` data-row count only.

An ``int`` (or a mapping without a header list) can prove the count but not
that the header is unchanged; verification then fails closed with
``header_not_verified``.  The helper checks final data-row count equals the
target and the normalized header equals the protected template header.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Mapping

__all__ = [
    "PLAN_SCHEMA",
    "EXEC_RESULT_SCHEMA",
    "VERIFY_SCHEMA",
    "DOC_TABLE_KINDS",
    "plan_doc_table_resize",
    "execute_doc_table_resize",
    "verify_doc_table_resize",
]

PLAN_SCHEMA = "flow-expert.doc-table-resize.plan/1.0"
EXEC_RESULT_SCHEMA = "flow-expert.doc-table-resize.result/1.0"
VERIFY_SCHEMA = "flow-expert.doc-table-resize.verify/1.0"

DOC_TABLE_KINDS = ("kcp", "roles", "l5", "kpi")
_MODEL_SECTIONS = {"kcp": "kcps", "roles": "roles", "l5": "activities", "kpi": "metrics"}
_MISSING = object()


# ---------------------------------------------------------------------------
# Basic helpers (pure, no I/O)
# ---------------------------------------------------------------------------


def _issue(code: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message}
    item.update(extra)
    return item


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_seq(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes, bytearray))


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def _norm_key(value: Any) -> str:
    s = _norm_text(value).casefold().replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", s)


def _normalize_header(values: Any) -> list[str]:
    if not _is_seq(values):
        return []
    out = [_norm_text(v) for v in values]
    while out and out[-1] == "":
        out.pop()
    return out


def _classify_header(header: list[str]) -> list[str]:
    """All protected-table kinds whose real header signature matches."""
    keys = {_norm_key(h) for h in header}
    kinds: list[str] = []
    if "质量与风险控制要求" in keys and ("活动编号" in keys or "活动名称" in keys):
        kinds.append("kcp")
    if "角色名称" in keys or "授权规则" in keys:
        kinds.append("roles")
    if "活动描述" in keys and "责任角色" in keys:
        kinds.append("l5")
    if "指标名称" in keys or ("指标定义" in keys and "目标值" in keys):
        kinds.append("kpi")
    return kinds


def _normalize_protected(protected_tokens: Any) -> tuple[set[str] | None, dict[str, Any] | None]:
    if protected_tokens is None:
        return set(), None
    if isinstance(protected_tokens, str):
        items: list[Any] = [protected_tokens]
    elif isinstance(protected_tokens, Mapping):
        return None, _issue("invalid_protected_tokens", "protected_tokens must be an iterable of strings, not a mapping")
    else:
        try:
            items = list(protected_tokens)
        except TypeError:
            return None, _issue("invalid_protected_tokens", "protected_tokens must be an iterable of non-empty strings")
    out: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            return None, _issue(
                "invalid_protected_tokens", "protected_tokens entries must be strings",
                actual_type=type(item).__name__,
            )
        token = item.strip()
        if token:
            out.add(token)
    return out, None


def _plan_result(
    *, ok: bool, status: str, doc_token: str, issues: list[dict[str, Any]],
    advisories: list[dict[str, Any]], tables: list[dict[str, Any]], source: dict[str, Any] | None,
) -> dict[str, Any]:
    insert_ops = sum(1 for t in tables for o in t.get("operations") or [] if o.get("op") == "insert")
    delete_ops = sum(1 for t in tables for o in t.get("operations") or [] if o.get("op") == "delete")
    return {
        "schema": PLAN_SCHEMA,
        "ok": ok,
        "status": status,
        "executable": ok and status == "ready",
        "doc_token": doc_token,
        "issues": issues,
        "advisories": advisories,
        "source": copy.deepcopy(source) if source is not None else None,
        "tables": tables,
        "summary": {
            "tables": len(tables),
            "insert_ops": insert_ops,
            "delete_ops": delete_ops,
            "operations": insert_ops + delete_ops,
            "issues": len(issues),
        },
    }


def _rejected(
    doc_token: str, issues: list[dict[str, Any]], *, advisories: list[dict[str, Any]] | None = None,
    source: dict[str, Any] | None = None, status: str = "rejected",
) -> dict[str, Any]:
    return _plan_result(
        ok=False, status=status, doc_token=doc_token, issues=issues,
        advisories=list(advisories or []), tables=[], source=source,
    )


# ---------------------------------------------------------------------------
# Template schema parsing
# ---------------------------------------------------------------------------


def _raw_template_tables(template_schema: Any) -> tuple[list[Any] | None, dict[str, Any] | None]:
    if isinstance(template_schema, Mapping):
        t: Mapping[str, Any] = template_schema
        if isinstance(t.get("schema_baseline"), Mapping):
            t = t["schema_baseline"]
        raw: Any = _MISSING
        if isinstance(t.get("doc"), Mapping) and "tables" in t["doc"]:
            raw = t["doc"].get("tables")
        elif "tables" in t:
            raw = t.get("tables")
        elif "doc_tables" in t:
            raw = t.get("doc_tables")
        else:
            return None, _issue(
                "invalid_template_schema",
                "template_schema has no doc.tables / tables / doc_tables (capture v2, legacy baseline or table list expected)",
            )
    elif _is_seq(template_schema):
        raw = template_schema
    else:
        return None, _issue(
            "invalid_template_schema", "template_schema must be a mapping or a list of table descriptors",
            actual_type=type(template_schema).__name__,
        )
    if isinstance(raw, Mapping):
        raw = list(raw.values())
    if not _is_seq(raw):
        return None, _issue("invalid_template_schema", "template doc tables must be a list or mapping")
    return list(raw), None


def _parse_template(template_schema: Any) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    raw, err = _raw_template_tables(template_schema)
    if err is not None:
        return {}, [], [err]
    assert raw is not None
    issues: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []
    by_kind: dict[str, dict[str, Any]] = {}
    for pos, tab in enumerate(raw):
        if not isinstance(tab, Mapping):
            issues.append(_issue(
                "invalid_template_table", "template doc table entry must be a mapping",
                table_position=pos, actual_type=type(tab).__name__,
            ))
            continue
        header_raw = tab.get("header")
        header = _normalize_header(header_raw)
        if not header:
            issues.append(_issue(
                "invalid_template_table", "template doc table has no readable header row",
                table_position=pos, block_id=tab.get("block_id"),
            ))
            continue
        kinds = _classify_header(header)
        if len(kinds) > 1:
            issues.append(_issue(
                "ambiguous_table_header", "template table header matches more than one protected table signature",
                table_position=pos, block_id=tab.get("block_id"), candidates=kinds,
            ))
            continue
        if not kinds:
            ignored.append({"index": tab.get("index", pos), "block_id": tab.get("block_id")})
            continue
        kind = kinds[0]
        if kind in by_kind:
            issues.append(_issue(
                "duplicate_table", "template schema contains more than one table of this protected kind",
                table_key=kind, block_id=tab.get("block_id"), first_block_id=by_kind[kind]["block_id"],
            ))
            continue
        block_id = tab.get("block_id")
        if not isinstance(block_id, str) or not block_id.strip():
            issues.append(_issue(
                "missing_block_id", "template table has no usable block_id",
                table_key=kind, table_position=pos,
            ))
            continue
        total = tab.get("row_count")
        if total is None:
            total = tab.get("row_size")
        if not _is_int(total) or total < 1:
            issues.append(_issue(
                "unknown_row_count",
                "template table total row count (header included) is missing or not a positive integer; refusing to guess",
                table_key=kind, block_id=block_id.strip(), actual=total,
            ))
            continue
        by_kind[kind] = {
            "table_key": kind,
            "block_id": block_id.strip(),
            "header": header,
            "row_count": total,
        }
    missing = [k for k in DOC_TABLE_KINDS if k not in by_kind]
    if missing:
        issues.append(_issue(
            "table_missing",
            "template schema is missing one or more of the four protected doc tables (detected by real header names)",
            missing=missing,
        ))
    advisories: list[dict[str, Any]] = []
    if not issues and ignored:
        advisories.append({
            "code": "unclassified_template_tables",
            "message": "template tables not matching any protected header signature are ignored (never resized)",
            "tables": copy.deepcopy(ignored),
        })
    return by_kind, advisories, issues


# ---------------------------------------------------------------------------
# Target rows from a FlowModel or a plan
# ---------------------------------------------------------------------------


def _targets_from_model_like(obj: Any) -> tuple[dict[str, int] | None, list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    targets: dict[str, int] = {}
    for kind in DOC_TABLE_KINDS:
        attr = _MODEL_SECTIONS[kind]
        if not hasattr(obj, attr):
            issues.append(_issue(
                "unsupported_model", f"model has no {attr!r} section; refusing to guess target rows",
                table_key=kind, attribute=attr,
            ))
            continue
        val = getattr(obj, attr)
        if not _is_seq(val):
            issues.append(_issue(
                "invalid_model_section", f"model.{attr} must be a list/tuple of rows",
                table_key=kind, attribute=attr, actual_type=type(val).__name__,
            ))
            continue
        targets[kind] = len(val)
    if issues:
        return None, issues
    return targets, []


def _targets_from_model_mapping(data: Mapping[str, Any]) -> tuple[dict[str, int] | None, list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    targets: dict[str, int] = {}
    for kind in DOC_TABLE_KINDS:
        attr = _MODEL_SECTIONS[kind]
        val = data.get(attr)
        if not _is_seq(val):
            issues.append(_issue(
                "invalid_model_section", f"model mapping {attr!r} must be a list/tuple of rows",
                table_key=kind, attribute=attr, actual_type=type(val).__name__,
            ))
            continue
        targets[kind] = len(val)
    if issues:
        return None, issues
    return targets, []


def _plan_like_info(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, Mapping):
        data: Any = obj
    elif hasattr(obj, "tables") and not all(hasattr(obj, a) for a in _MODEL_SECTIONS.values()):
        to_dict = getattr(obj, "to_dict", None)
        if not callable(to_dict):
            return None
        try:
            data = to_dict()
        except Exception:  # noqa: BLE001 - treated as unsupported input
            return None
        if not isinstance(data, Mapping):
            return None
    else:
        return None
    if isinstance(data.get("doc"), Mapping) and _is_seq(data["doc"].get("tables")):
        return {
            "source": "projector_plan",
            "tables": list(data["doc"]["tables"]),
            "status": data.get("status"),
            "ok": data.get("ok"),
            "executable": data.get("executable"),
            "needs_review": data.get("needs_review"),
        }
    if _is_seq(data.get("tables")):
        return {
            "source": "doc_plan",
            "tables": list(data["tables"]),
            "status": data.get("status"),
            "ok": data.get("ok"),
            "executable": data.get("executable"),
            "needs_review": data.get("needs_review"),
        }
    return None


def _targets_from_plan(
    info: Mapping[str, Any], template_by_kind: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, int] | None, list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    status = info.get("status")
    if status is not None and status != "ready":
        issues.append(_issue(
            "plan_needs_review", "input plan is not ready (status is not 'ready'); refusing to resize from it",
            plan_status=status,
        ))
    if info.get("ok") is False:
        issues.append(_issue("plan_needs_review", "input plan reports ok=False"))
    if info.get("executable") is False:
        issues.append(_issue("plan_needs_review", "input plan reports executable=False"))
    nr = info.get("needs_review")
    if nr:
        issues.append(_issue(
            "plan_needs_review", "input plan carries needs_review items", needs_review_count=len(nr) if _is_seq(nr) else nr,
        ))
    raw_tables = info.get("tables") or []
    targets: dict[str, int] = {}
    if not raw_tables:
        issues.append(_issue("plan_table_missing", "input plan lists no doc tables"))
    for pos, tab in enumerate(raw_tables):
        if not isinstance(tab, Mapping):
            issues.append(_issue("invalid_plan_table", "plan doc table entry must be a mapping", table_position=pos))
            continue
        key = tab.get("key", tab.get("table_key"))
        if key not in DOC_TABLE_KINDS:
            issues.append(_issue(
                "unknown_plan_table_key", "plan doc table key is not one of the four protected kinds",
                table_position=pos, actual=key,
            ))
            continue
        kind = str(key)
        if kind in targets:
            issues.append(_issue("duplicate_plan_table", "plan lists a protected doc table more than once", table_key=kind))
            continue
        if tab.get("found") is False:
            issues.append(_issue("plan_table_missing", "plan marks a protected doc table as not found", table_key=kind))
            continue
        row_count = tab.get("row_count")
        if not _is_int(row_count) or row_count < 0:
            issues.append(_issue(
                "invalid_plan_row_count", "plan doc table row_count must be a non-negative integer",
                table_key=kind, actual=row_count,
            ))
            continue
        tpl = template_by_kind.get(kind)
        if tpl is not None:
            p_block = tab.get("block_id")
            if p_block is not None:
                if not isinstance(p_block, str) or p_block.strip() != tpl["block_id"]:
                    issues.append(_issue(
                        "plan_template_block_mismatch", "plan table block_id does not match the template table mapped by header",
                        table_key=kind, plan_block_id=p_block, template_block_id=tpl["block_id"],
                    ))
                    continue
            p_header = tab.get("header")
            if p_header is not None:
                if not _is_seq(p_header) or _normalize_header(p_header) != tpl["header"]:
                    issues.append(_issue(
                        "plan_template_header_mismatch", "plan table header does not match the template table mapped by header",
                        table_key=kind, expected=tpl["header"], actual=_normalize_header(p_header) if _is_seq(p_header) else p_header,
                    ))
                    continue
        targets[kind] = row_count
    missing = [k for k in DOC_TABLE_KINDS if k not in targets]
    if missing and raw_tables:
        issues.append(_issue("plan_table_missing", "input plan is missing protected doc tables", missing=missing))
    if issues:
        return None, issues
    return targets, []


# ---------------------------------------------------------------------------
# Operation planning
# ---------------------------------------------------------------------------


def _ops_for(current_data_rows: int, target_data_rows: int) -> list[dict[str, Any]]:
    """Safe tail-only operations; caller guarantees target >= 1 or both zero."""
    if target_data_rows > current_data_rows:
        current_total = current_data_rows + 1  # header + data rows
        return [
            {"op": "insert", "row_index": current_total + k}
            for k in range(target_data_rows - current_data_rows)
        ]
    if target_data_rows < current_data_rows:
        # Delete the surplus suffix of the data area as one half-open range.
        # target >= 1 here, so start_index >= 2: header (0) and kept rows untouched.
        return [{
            "op": "delete",
            "start_index": target_data_rows + 1,
            "end_index": current_data_rows + 1,
        }]
    return []


def plan_doc_table_resize(
    model_or_plan: Any,
    template_schema: Any,
    *,
    doc_token: Any,
    protected_tokens: Any = (),
    allow_zero_target: bool = False,
) -> dict[str, Any]:
    """Plan tail-only row inserts/deletes for the four protected document tables.

    ``model_or_plan``: FlowModel-like object (``kcps``/``roles``/``activities``/
    ``metrics`` lists), model-shaped mapping, projector plan (``doc.tables``),
    doc-writer plan (``tables``) or ``DocTablePlan``-like object with
    ``to_dict()``.  ``template_schema``: SchemaGuard capture v2 / legacy
    baseline / table list, used for real-header mapping and current row counts.
    ``doc_token`` must be a non-empty string not present in
    ``protected_tokens`` (template original, source, or any other protected
    object).  Inputs are never mutated.
    """
    token = doc_token.strip() if isinstance(doc_token, str) else ""
    protected, prot_err = _normalize_protected(protected_tokens)
    if not token:
        return _rejected("", [_issue(
            "doc_token_required", "doc_token must be a non-empty string; refusing to touch an unidentified document",
        )])
    if prot_err is not None:
        return _rejected(token, [prot_err])
    if protected and token in protected:
        return _rejected(token, [_issue(
            "doc_token_protected",
            "doc_token is a protected object (template original / source / other protected token); refusing to modify it",
        )])

    by_kind, advisories, tpl_issues = _parse_template(template_schema)

    targets: dict[str, int] | None = None
    source: dict[str, Any] = {}
    issues: list[dict[str, Any]] = []
    plan_info = _plan_like_info(model_or_plan)
    if plan_info is not None:
        source = {"kind": plan_info["source"]}
        targets, issues = _targets_from_plan(plan_info, by_kind)
    elif isinstance(model_or_plan, Mapping):
        if all(k in model_or_plan for k in _MODEL_SECTIONS.values()):
            source = {"kind": "model_dict"}
            targets, issues = _targets_from_model_mapping(model_or_plan)
        else:
            issues = [_issue(
                "unsupported_model_or_plan",
                "input is neither a FlowModel-like object nor a ready projector/doc-writer plan",
            )]
    else:
        if any(hasattr(model_or_plan, a) for a in _MODEL_SECTIONS.values()):
            source = {"kind": "model"}
            targets, issues = _targets_from_model_like(model_or_plan)
        else:
            issues = [_issue(
                "unsupported_model_or_plan",
                "input is neither a FlowModel-like object nor a ready projector/doc-writer plan",
            )]

    all_issues = list(tpl_issues) + list(issues)
    if all_issues or targets is None or len(by_kind) != len(DOC_TABLE_KINDS):
        return _rejected(token, all_issues, advisories=advisories, source=source)

    source = {"kind": source.get("kind"), "target_data_rows": copy.deepcopy(targets)}
    tables: list[dict[str, Any]] = []
    blocked_any = False
    for kind in DOC_TABLE_KINDS:
        tpl = by_kind[kind]
        current_data = tpl["row_count"] - 1
        target_data = targets[kind]
        blocked_reason: str | None = None
        if target_data == 0 and current_data > 0 and not allow_zero_target:
            blocked_reason = "zero_target_rows_needs_review"
            blocked_any = True
            all_issues.append(_issue(
                "zero_target_rows_needs_review",
                "target data rows is 0 while the template table still has data rows: deleting down to a "
                "header-only table is not verified against the real Feishu API; needs explicit review, "
                "no operations were planned for this table",
                table_key=kind, block_id=tpl["block_id"],
                current_data_rows=current_data, target_data_rows=0,
            ))
            ops: list[dict[str, Any]] = []
        else:
            ops = _ops_for(current_data, target_data)
        tables.append({
            "table_key": kind,
            "block_id": tpl["block_id"],
            "header": copy.deepcopy(tpl["header"]),
            "template_total_rows": tpl["row_count"],
            "current_data_rows": current_data,
            "current_total_rows": tpl["row_count"],
            "target_data_rows": target_data,
            "delta": target_data - current_data,
            "operations": ops,
            "expected_after": target_data + 1,
            "expected_after_data_rows": target_data,
            "blocked_reason": blocked_reason,
        })

    if blocked_any:
        # No partial write plan: withhold every table's operations.
        for t in tables:
            t["operations"] = []
        return _plan_result(
            ok=False, status="needs_review", doc_token=token, issues=all_issues,
            advisories=advisories, tables=tables, source=source,
        )
    result = _plan_result(
        ok=True, status="ready", doc_token=token, issues=[], advisories=advisories,
        tables=tables, source=source,
    )
    result["allow_zero_target"] = bool(allow_zero_target)
    return result


# ---------------------------------------------------------------------------
# Plan validation (also protects against tampered / unsafe plans)
# ---------------------------------------------------------------------------


def _validate_plan(plan: Any) -> list[dict[str, Any]]:
    if not isinstance(plan, Mapping):
        return [_issue("invalid_plan", "plan must be a mapping", actual_type=type(plan).__name__)]
    if plan.get("schema") != PLAN_SCHEMA:
        return [_issue("invalid_plan", "plan schema is not doc-table-resize plan schema", actual=plan.get("schema"))]
    if plan.get("ok") is not True or plan.get("status") != "ready" or plan.get("executable") is not True:
        return [_issue(
            "plan_not_executable", "plan is not ready/executable; refusing to execute or verify it",
            plan_status=plan.get("status"), plan_ok=plan.get("ok"), plan_executable=plan.get("executable"),
        )]
    issues: list[dict[str, Any]] = []
    allow_zero_target = plan.get("allow_zero_target") is True
    tok = plan.get("doc_token")
    if not isinstance(tok, str) or not tok.strip():
        issues.append(_issue("invalid_plan_doc_token", "plan doc_token is missing or empty"))
    tables = plan.get("tables")
    if not _is_seq(tables) or len(tables) != len(DOC_TABLE_KINDS):
        issues.append(_issue("invalid_plan_tables", "plan must list exactly the four protected doc tables"))
        return issues
    seen_kinds: set[str] = set()
    seen_blocks: set[str] = set()
    for pos, t in enumerate(tables):
        if not isinstance(t, Mapping):
            issues.append(_issue("invalid_plan_table", "plan table entry must be a mapping", table_position=pos))
            continue
        kind = t.get("table_key")
        if kind not in DOC_TABLE_KINDS:
            issues.append(_issue("invalid_plan_table_key", "plan table_key is not a protected doc table kind",
                                 table_position=pos, actual=kind))
            continue
        if kind in seen_kinds:
            issues.append(_issue("duplicate_plan_table", "plan repeats a protected doc table", table_key=kind))
            continue
        seen_kinds.add(kind)
        bid = t.get("block_id")
        if not isinstance(bid, str) or not bid.strip():
            issues.append(_issue("invalid_plan_block_id", "plan table block_id is missing or empty", table_key=kind))
        elif bid in seen_blocks:
            issues.append(_issue("duplicate_plan_block_id", "plan reuses a block_id across tables", table_key=kind, block_id=bid))
        else:
            seen_blocks.add(bid)
        if not _is_seq(t.get("header")) or not _normalize_header(t.get("header")):
            issues.append(_issue("invalid_plan_header", "plan table header is missing or empty", table_key=kind))
        cur = t.get("current_data_rows")
        tgt = t.get("target_data_rows")
        if not _is_int(cur) or cur < 0 or not _is_int(tgt) or tgt < 0:
            issues.append(_issue("invalid_plan_counts", "plan current/target data row counts must be non-negative integers",
                                 table_key=kind))
            continue
        if tgt == 0 and cur > 0 and not allow_zero_target:
            issues.append(_issue("unsafe_plan_operations", "ready plan would delete all data rows to a header-only table",
                                 table_key=kind))
            continue
        expected = _ops_for(cur, tgt)
        if t.get("operations") != expected:
            issues.append(_issue(
                "unsafe_plan_operations",
                "plan operations do not equal the safe tail-only operations recomputed from current/target rows",
                table_key=kind,
            ))
        if t.get("expected_after") is not None and t.get("expected_after") != tgt + 1:
            issues.append(_issue("invalid_plan_expected_after", "plan expected_after must equal target data rows + 1 (header)",
                                 table_key=kind, expected=tgt + 1, actual=t.get("expected_after")))
    missing = [k for k in DOC_TABLE_KINDS if k not in seen_kinds]
    if missing:
        issues.append(_issue("invalid_plan_tables", "plan is missing protected doc tables", missing=missing))
    return issues


def _flatten_operations(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in plan.get("tables") or []:
        for op in t.get("operations") or []:
            rec = {"table_key": t.get("table_key"), "block_id": t.get("block_id")}
            rec.update(copy.deepcopy(op))
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# Execution (injected adapter only; fail-closed; no retries)
# ---------------------------------------------------------------------------


def _adapter_failure_detail(result: Any) -> dict[str, Any] | None:
    """Interpret an adapter return.  None/plain data = success; explicit failure = dict."""
    if result is None:
        return None
    if isinstance(result, bool):
        if result:
            return None
        return {"type": "adapter_returned_failure", "message": "adapter returned False"}
    if not isinstance(result, Mapping):
        return None
    if "ok" in result and not result.get("ok"):
        return {"type": "adapter_returned_failure", "message": "adapter returned ok=false"}
    if "success" in result and not result.get("success"):
        return {"type": "adapter_returned_failure", "message": "adapter returned success=false"}
    if result.get("error"):
        return {"type": "adapter_returned_failure", "message": str(result.get("error"))[:300]}
    for key in ("code", "errcode"):
        if key in result:
            code = result.get(key)
            if code not in (None, 0, "0"):
                msg = result.get("msg") or result.get("message") or result.get("errmsg") or ""
                return {
                    "type": "adapter_returned_failure",
                    "message": f"adapter returned {key}={code!r}: {str(msg)[:240]}",
                    "code": code,
                }
    status = result.get("status")
    if isinstance(status, str) and status.strip().lower() in {"error", "failed", "fail", "failure", "rejected"}:
        return {"type": "adapter_returned_failure", "message": f"adapter returned status={status!r}"}
    return None


def execute_doc_table_resize(plan: Any, adapter: Any, *, dry_run: bool = True) -> dict[str, Any]:
    """Execute a ready resize plan against an injected adapter.

    Only ``adapter.insert_table_row`` and ``adapter.delete_table_rows`` are
    called, once per operation, with no retry.  ``dry_run=True`` (default)
    makes zero adapter calls (``adapter`` may be ``None``).  On the first
    exception or explicit adapter failure the result is fail-closed with
    ``ok=False``, ``completed`` and ``remaining`` (failed operation included).
    Executed successful operations are not rolled back by this function, and
    this function performs no readback — call
    :func:`verify_doc_table_resize` with refreshed document rows.
    """
    dry = bool(dry_run)
    plan_dict = plan if isinstance(plan, Mapping) else {}
    doc_token = plan_dict.get("doc_token") if isinstance(plan_dict.get("doc_token"), str) else ""
    validation = _validate_plan(plan)
    if validation:
        return {
            "schema": EXEC_RESULT_SCHEMA,
            "ok": False,
            "status": "refused",
            "dry_run": dry,
            "doc_token": doc_token,
            "calls": 0,
            "operations": [],
            "completed": [],
            "remaining": [],
            "failed_operation": None,
            "error": validation[0],
            "issues": validation,
            "plan_status": plan_dict.get("status"),
        }

    ops = _flatten_operations(plan_dict)
    base = {
        "schema": EXEC_RESULT_SCHEMA,
        "dry_run": dry,
        "doc_token": doc_token,
        "operations": copy.deepcopy(ops),
    }
    if dry:
        return {
            **base,
            "ok": True,
            "status": "dry_run",
            "calls": 0,
            "completed": [],
            "remaining": copy.deepcopy(ops),
            "failed_operation": None,
            "error": None,
        }
    if not ops:
        return {
            **base,
            "ok": True,
            "status": "noop",
            "calls": 0,
            "completed": [],
            "remaining": [],
            "failed_operation": None,
            "error": None,
        }
    if adapter is None:
        return {
            **base,
            "ok": False,
            "status": "refused",
            "calls": 0,
            "completed": [],
            "remaining": copy.deepcopy(ops),
            "failed_operation": None,
            "error": {"type": "adapter_required", "message": "adapter is required when dry_run=False"},
        }

    completed: list[dict[str, Any]] = []
    calls = 0
    failed_op: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    for rec in ops:
        calls += 1
        try:
            if rec["op"] == "insert":
                result = adapter.insert_table_row(doc_token, rec["block_id"], rec["row_index"])
            else:
                result = adapter.delete_table_rows(
                    doc_token, rec["block_id"], rec["start_index"], rec["end_index"],
                )
        except Exception as exc:  # noqa: BLE001 - every adapter failure is captured fail-closed
            failed_op = copy.deepcopy(rec)
            error = {"type": type(exc).__name__, "message": str(exc)[:300]}
            break
        failure = _adapter_failure_detail(result)
        if failure is not None:
            failed_op = copy.deepcopy(rec)
            error = failure
            break
        completed.append(copy.deepcopy(rec))

    if failed_op is not None:
        remaining = [copy.deepcopy(r) for r in ops[len(completed):]]
        return {
            **base,
            "ok": False,
            "status": "failed",
            "calls": calls,
            "completed": completed,
            "remaining": remaining,
            "failed_operation": failed_op,
            "error": error,
        }
    return {
        **base,
        "ok": True,
        "status": "applied",
        "calls": calls,
        "completed": completed,
        "remaining": [],
        "failed_operation": None,
        "error": None,
    }


# ---------------------------------------------------------------------------
# Readback verification
# ---------------------------------------------------------------------------


def _parse_after_rows(value: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Normalize one table's readback evidence into (header, data row count)."""
    issues: list[dict[str, Any]] = []
    header: list[str] | None = None
    count: int | None = None
    block_id: str | None = None

    if _is_int(value):
        if value < 0:
            issues.append(_issue("invalid_readback", "data row count must be non-negative", actual=value))
        else:
            count = value
        return {"actual_data_rows": count, "header_actual": None, "block_id": None}, issues

    if _is_seq(value):
        rows = list(value)
        if not rows or not all(_is_seq(r) for r in rows):
            issues.append(_issue("invalid_readback_rows", "readback rows must be a non-empty matrix of rows"))
            return {"actual_data_rows": None, "header_actual": None, "block_id": None}, issues
        header = _normalize_header(rows[0])
        count = len(rows) - 1
        return {"actual_data_rows": count, "header_actual": header, "block_id": None}, issues

    if not isinstance(value, Mapping):
        issues.append(_issue(
            "invalid_readback", "readback evidence must be rows matrix, mapping, or integer data-row count",
            actual_type=type(value).__name__,
        ))
        return {"actual_data_rows": None, "header_actual": None, "block_id": None}, issues

    m = value
    raw_bid = m.get("block_id")
    if isinstance(raw_bid, str) and raw_bid.strip():
        block_id = raw_bid.strip()

    def _explicit_header(keys: tuple[str, ...]) -> tuple[bool, list[str] | None]:
        for key in keys:
            if key in m and m.get(key) is not None:
                src = m.get(key)
                if not _is_seq(src):
                    issues.append(_issue("invalid_readback_header", f"readback {key} must be a list of header cells"))
                    return True, None
                return True, _normalize_header(src)
        return False, None

    if "rows" in m and m.get("rows") is not None:
        rows = m.get("rows")
        if not _is_seq(rows) or len(rows) == 0 or not all(_is_seq(r) for r in rows):
            issues.append(_issue("invalid_readback_rows", "readback rows must be a non-empty matrix of rows"))
            return {"actual_data_rows": None, "header_actual": None, "block_id": block_id}, issues
        header = _normalize_header(rows[0])
        count = len(rows) - 1
        for key in ("header", "header_raw"):
            if key in m and m.get(key) is not None:
                if not _is_seq(m.get(key)):
                    issues.append(_issue("invalid_readback_header", f"readback {key} must be a list of header cells"))
                elif _normalize_header(m.get(key)) != header:
                    issues.append(_issue(
                        "inconsistent_readback", f"readback {key} disagrees with rows[0]",
                        rows_header=header, reported_header=_normalize_header(m.get(key)),
                    ))
        for key in ("row_size", "total_rows", "row_count"):
            v = m.get(key)
            if v is not None and _is_int(v) and v != len(rows):
                issues.append(_issue(
                    "inconsistent_readback", f"readback {key} disagrees with number of rows",
                    rows_total=len(rows), reported=v,
                ))
        if "data_rows" in m and _is_int(m.get("data_rows")) and m.get("data_rows") != count:
            issues.append(_issue(
                "inconsistent_readback", "readback data_rows disagrees with rows matrix",
                rows_data=count, reported=m.get("data_rows"),
            ))
        if "data" in m and _is_seq(m.get("data")) and len(m.get("data")) != count:
            issues.append(_issue(
                "inconsistent_readback", "readback data disagrees with rows matrix",
                rows_data=count, reported=len(m.get("data")),
            ))
        return {"actual_data_rows": count, "header_actual": header, "block_id": block_id}, issues

    has_header, header = _explicit_header(("header_raw", "header"))
    if "data_rows" in m and m.get("data_rows") is not None:
        v = m.get("data_rows")
        if _is_int(v):
            if v < 0:
                issues.append(_issue("invalid_readback", "data_rows count must be non-negative", actual=v))
            else:
                count = v
        elif _is_seq(v):
            count = len(v)
        else:
            issues.append(_issue("invalid_readback", "readback data_rows must be an integer or a list of rows"))
    elif "data" in m and m.get("data") is not None:
        v = m.get("data")
        if _is_seq(v):
            count = len(v)
        else:
            issues.append(_issue("invalid_readback", "readback data must be a list of rows"))
    else:
        total = _MISSING
        for key in ("row_size", "total_rows", "row_count"):
            if m.get(key) is not None:
                total = m.get(key)
                break
        if _is_int(total) and total >= 1:
            count = total - 1
        elif total is not _MISSING:
            issues.append(_issue("invalid_readback", "readback total row count must be a positive integer", actual=total))
        else:
            issues.append(_issue(
                "invalid_readback", "readback mapping has neither rows/data_rows/data nor a total row count",
            ))
    if count is not None:
        for key in ("row_size", "total_rows", "row_count"):
            v = m.get(key)
            if v is not None and _is_int(v) and v != count + 1:
                issues.append(_issue(
                    "inconsistent_readback", f"readback {key} disagrees with data row count (+1 header)",
                    expected=count + 1, reported=v,
                ))
        if _is_seq(m.get("data_rows")) and len(m.get("data_rows")) != count:
            issues.append(_issue("inconsistent_readback", "readback data_rows list length disagrees with count"))
        if _is_seq(m.get("data")) and len(m.get("data")) != count:
            issues.append(_issue("inconsistent_readback", "readback data list length disagrees with count"))
    if not has_header:
        header = None
    return {"actual_data_rows": count, "header_actual": header, "block_id": block_id}, issues


def verify_doc_table_resize(plan: Any, after_rows_by_key: Any) -> dict[str, Any]:
    """Verify final data-row counts equal targets and headers are unchanged.

    ``after_rows_by_key`` maps each protected table key to its readback evidence
    (full rows matrix, mapping with header+data rows, or int data-row count).
    Count-only evidence fails with ``header_not_verified``; a tampered or
    non-ready plan fails with ``plan_not_executable`` / invalid plan issues.
    """
    validation = _validate_plan(plan)
    plan_dict = plan if isinstance(plan, Mapping) else {}
    doc_token = plan_dict.get("doc_token") if isinstance(plan_dict.get("doc_token"), str) else ""
    if validation:
        return {
            "schema": VERIFY_SCHEMA,
            "ok": False,
            "verified": False,
            "doc_token": doc_token,
            "tables": [],
            "issues": validation,
            "summary": {"tables": 0, "matched": 0, "mismatched": 0, "unknown_readback_keys": []},
        }
    if not isinstance(after_rows_by_key, Mapping):
        return {
            "schema": VERIFY_SCHEMA,
            "ok": False,
            "verified": False,
            "doc_token": doc_token,
            "tables": [],
            "issues": [_issue(
                "invalid_readback_structure", "after_rows_by_key must be a mapping of table_key -> readback evidence",
                actual_type=type(after_rows_by_key).__name__,
            )],
            "summary": {"tables": 0, "matched": 0, "mismatched": 0, "unknown_readback_keys": []},
        }

    plan_tables = list(plan_dict["tables"])
    expected_keys = {str(t["table_key"]) for t in plan_tables}
    top_issues: list[dict[str, Any]] = []
    unknown_keys: list[Any] = []
    for key in after_rows_by_key.keys():
        if key not in expected_keys:
            unknown_keys.append(key)
            top_issues.append(_issue(
                "unknown_readback_table", "after_rows_by_key contains a table key not present in the plan",
                table_key=str(key),
            ))

    results: list[dict[str, Any]] = []
    matched = 0
    for t in plan_tables:
        kind = str(t["table_key"])
        target = t["target_data_rows"]
        header_expected = list(t["header"])
        table_issues: list[dict[str, Any]] = []
        actual_count: int | None = None
        header_actual: list[str] | None = None

        if kind not in after_rows_by_key:
            table_issues.append(_issue(
                "missing_readback_table", "readback has no entry for this protected table",
                table_key=kind, block_id=t["block_id"],
            ))
        else:
            info, parse_issues = _parse_after_rows(after_rows_by_key[kind])
            for it in parse_issues:
                it.setdefault("table_key", kind)
                table_issues.append(it)
            actual_count = info["actual_data_rows"]
            header_actual = info["header_actual"]
            if info.get("block_id") is not None and info["block_id"] != t["block_id"]:
                table_issues.append(_issue(
                    "block_id_mismatch", "readback block_id does not match the planned table block_id",
                    table_key=kind, expected=t["block_id"], actual=info["block_id"],
                ))
            if actual_count is None:
                table_issues.append(_issue(
                    "data_row_count_missing", "readback did not provide a readable data-row count", table_key=kind,
                ))
            elif actual_count != target:
                table_issues.append(_issue(
                    "data_row_count_mismatch", "final data rows do not equal the target",
                    table_key=kind, expected=target, actual=actual_count,
                ))
            if header_actual is None:
                table_issues.append(_issue(
                    "header_not_verified",
                    "readback provides no header cells; cannot prove the header row is unchanged",
                    table_key=kind, expected=header_expected,
                ))
            elif header_actual != header_expected:
                table_issues.append(_issue(
                    "header_changed", "readback header row differs from the protected template header",
                    table_key=kind, expected=header_expected, actual=header_actual,
                ))

        data_match = actual_count is not None and actual_count == target
        header_match = None if header_actual is None else header_actual == header_expected
        table_ok = not table_issues
        if table_ok:
            matched += 1
        results.append({
            "table_key": kind,
            "block_id": t["block_id"],
            "ok": table_ok,
            "expected_data_rows": target,
            "actual_data_rows": actual_count,
            "data_rows_match": data_match,
            "expected_total_rows": target + 1,
            "actual_total_rows": None if actual_count is None else actual_count + 1,
            "header_expected": copy.deepcopy(header_expected),
            "header_actual": copy.deepcopy(header_actual),
            "header_match": header_match,
            "issues": table_issues,
        })

    all_issues = top_issues + [it for r in results for it in r["issues"]]
    ok = not all_issues and matched == len(plan_tables) and len(results) == len(DOC_TABLE_KINDS)
    return {
        "schema": VERIFY_SCHEMA,
        "ok": ok,
        "verified": ok,
        "doc_token": doc_token,
        "tables": results,
        "issues": all_issues,
        "summary": {
            "tables": len(results),
            "matched": matched,
            "mismatched": len(results) - matched,
            "unknown_readback_keys": copy.deepcopy(unknown_keys),
        },
    }
