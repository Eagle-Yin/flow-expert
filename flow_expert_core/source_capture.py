"""Capture-manifest metadata for caller-supplied FlowModel drafts from sources.

The projector distinguishes "section was inspected and is empty" from
"section was never captured".  A caller-supplied (host-model generated) draft
may attempt every canonical section without carrying that capture manifest.
This pure helper records only that fact; it never claims empty content is
confirmed and never relaxes QualityGuard. Empty BI/L6 sections activate their
coverage rules and must be completed by the caller.  This module never calls
a model.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any, Iterable

CAPTURED_SECTIONS: tuple[str, ...] = (
    "activities", "bi_items", "business_rules", "kcps", "l6",
    "metrics", "ppis", "roles", "scenes", "support_files",
)


def stamp_capture_manifest(
    draft: Mapping[str, Any],
    *,
    sections: Iterable[str] | None = None,
    mode: str = "caller_supplied",
) -> dict[str, Any]:
    """Return a deep copy carrying an explicit captured-sections manifest."""
    if not isinstance(draft, Mapping):
        raise TypeError("draft must be a mapping")
    declared = list(CAPTURED_SECTIONS if sections is None else sections)
    if any(not isinstance(name, str) or not name.strip() for name in declared):
        raise ValueError("captured section names must be non-empty strings")
    out = copy.deepcopy(dict(draft))
    meta = out.get("meta")
    if meta is not None and not isinstance(meta, dict):
        raise ValueError("draft.meta must be an object")
    meta = dict(meta or {})
    meta["captured_sections"] = sorted(set(declared))
    meta["capture"] = {
        "mode": str(mode),
        "attempted_sections": meta["captured_sections"],
        "note": (
            "Caller supplied a full canonical schema draft. Empty sections "
            "remain pending business confirmation; coverage gaps must be "
            "filled by caller-supplied content."
        ),
    }
    out["meta"] = meta
    return out
