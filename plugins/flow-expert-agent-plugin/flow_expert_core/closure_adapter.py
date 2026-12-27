# -*- coding: utf-8 -*-
"""Process-agnostic write-plan adaptation helpers for captured FlowModels.

Nothing in this module contains process names, fixed activity codes, fixed
counts, file paths or tenant-specific values; every decision is derived from
the plan and model arguments.
"""
from __future__ import annotations

import copy
import json
from typing import Any, Mapping

from .model import FlowModel, sha256_hex
from .schema_guard import col_letter


def _sha_obj(obj: Any) -> str:
    return sha256_hex(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def compute_bi_expected_merges(rows: list[Mapping[str, Any]], cols: list[Mapping[str, Any]]) -> list[list[int]]:
    """Contiguous equal-value groups for parent-L5, page and category columns."""
    col_by_field = {c.get("field"): c for c in cols if c.get("field")}

    def _value(row: Mapping[str, Any], field: str) -> str:
        return str((row.get("values_by_field") or {}).get(field) or "").strip()

    merges: list[list[int]] = []

    def _collect(field: str, key_fn) -> None:
        col = col_by_field.get(field)
        if not col or not rows:
            return
        i = 0
        while i < len(rows):
            key = key_fn(rows[i])
            j = i + 1
            while j < len(rows) and key_fn(rows[j]) == key:
                j += 1
            nonempty = any(part for part in (key if isinstance(key, tuple) else (key,)))
            if nonempty and j - i > 1:
                merges.append([
                    int(rows[i]["sheet_row"]) - 1,
                    int(col["index"]) - 1,
                    int(rows[j - 1]["sheet_row"]) - 1,
                    int(col["index"]) - 1,
                ])
            i = j

    _collect("l5", lambda r: _value(r, "l5"))
    _collect("bi_page", lambda r: _value(r, "bi_page"))
    _collect("field_category", lambda r: (_value(r, "bi_page"), _value(r, "field_category")))
    return sorted(merges)


def adapt_write_plan(plan: Mapping[str, Any], model: FlowModel, *, support_only: bool = True) -> dict[str, Any]:
    """Adapt a projector plan for a captured model without touching projector code.

    * BR multi-owning cells are restored from ``extras.owning_l5_codes`` /
      ``owning_l6_codes`` (the projector only emits the first owning code).
    * BI data-area merges are derived from contiguous equal groups (parent L5,
      page, category-within-page) so pre-existing formatting is preserved and
      appended rows do not create spurious merges.
    * support writes are rebuilt from the adapted rows; optionally scene writes
      are removed so the support executor only handles support tabs.
    """
    adapted = copy.deepcopy(dict(plan))
    rules = list(model.business_rules)
    for tab in (adapted.get("support") or {}).get("tabs") or []:
        key = tab.get("key")
        cols = [c for c in (tab.get("columns") or []) if c.get("field")]
        col_by_field = {c.get("field"): c for c in cols}
        rows = list(tab.get("rows") or [])
        if key == "br":
            for row, rule in zip(rows, rules):
                extras = rule.extras or {}
                for field, codes_key in (("owning_l5", "owning_l5_codes"), ("owning_l6", "owning_l6_codes")):
                    codes = [str(x) for x in (extras.get(codes_key) or []) if str(x).strip()]
                    if not codes:
                        continue
                    value = "、".join(codes)
                    row.setdefault("values_by_field", {})[field] = value
                    col = col_by_field.get(field)
                    if col and isinstance(row.get("values"), list):
                        idx = int(col["index"]) - 1
                        if 0 <= idx < len(row["values"]):
                            row["values"][idx] = value
        if key == "bi":
            tab["expected_data_merges"] = compute_bi_expected_merges(rows, cols)
        if rows and cols:
            last_col = col_letter(len(cols))
            last_row = int(rows[-1]["sheet_row"])
            tab["writes"] = [{
                "op": "values_batch_update",
                "sheet": tab.get("title"),
                "sheet_id": tab.get("sheet_id"),
                "range": f"A2:{last_col}{last_row}",
                "row_start": 2,
                "row_end": last_row,
                "values": [copy.deepcopy(r.get("values") or []) for r in rows],
                "expected_data_merges": copy.deepcopy(tab.get("expected_data_merges") or []),
            }]
            tab["row_count"] = len(rows)
    if support_only:
        scene = adapted.get("scene")
        if isinstance(scene, dict) and scene.get("writes"):
            scene["writes"] = []
    summary = adapted.get("summary")
    if isinstance(summary, dict):
        summary["write_ops"] = sum(len(t.get("writes") or []) for t in (adapted.get("support") or {}).get("tabs") or []) + len((adapted.get("scene") or {}).get("writes") or [])
    adapted["plan_sha256"] = _sha_obj({k: v for k, v in adapted.items() if k != "plan_sha256"})
    return adapted


__all__ = [
    "compute_bi_expected_merges",
    "adapt_write_plan",
    "_sha_obj",
]
