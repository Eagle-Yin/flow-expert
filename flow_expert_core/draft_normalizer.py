"""Pure in-memory structural normalizer for FlowModel draft mappings.

Scope: only uniquely derivable structural consistency is normalized.  No
business content is invented, no entity is deleted, no pending assumption is
touched, and the quality guard is neither relaxed nor skipped.

Normalized aspects:
* ``scene_columns[].activity_ref`` is resolved by activity id/code and the
  ``title`` is set to the exact ``"{code} {name}"`` of the resolved activity.
* ``scenes[].activity_refs`` tokens are resolved to activity ids (deduplicated,
  blank items removed); ``scenes[].declared_activity_refs`` is synchronized to
  that list; ``scenes[].role_assignments`` activity keys are resolved to ids
  (role texts are preserved, conflicting keys for the same activity are never
  merged by guess); each ``activities[].scenario_refs`` is derived from the
  scenes ticking the activity.
* ``activities[].role_refs`` is resolved by role id/code.
* ``l6_tasks[].l5_ref`` is resolved by activity id/code and ``l5_name`` is
  synchronized to the activity name; ``responsible_role_ref`` and
  ``notify_role_refs`` are resolved by role id/code; ``scenario_refs`` is
  resolved by scene id/code.  Values of the policy's ``l6_empty_fields`` that
  belong to ``policy.l6_placeholder_values`` are cleared to ``""``; real
  content is never cleared.
* Exact duplicate items and blank items are removed from reference lists
  (role/activity/scene/kcp/ppi reference lists) without deleting entities.
* References that cannot be resolved uniquely (missing or ambiguous) are kept
  verbatim so QualityGuard can reject and report them.

No I/O, no network, no clock, no process-specific literals.  The input mapping
is never mutated; the returned value is a freshly deep-copied plain dict that
keeps every original field and unknown extra.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .model import MODEL_SCHEMA
from .policy import GuardPolicy

__all__ = ["normalize_draft"]


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _build_index(entities: list[Any]) -> dict[str, set[str]]:
    """Kind-scoped token index: id/code -> set of entity ids."""
    index: dict[str, set[str]] = {}
    for entity in entities:
        if not isinstance(entity, Mapping):
            continue
        entity_id = entity.get("id")
        if not isinstance(entity_id, str) or not entity_id.strip():
            continue
        for token in (entity_id, entity.get("code")):
            if isinstance(token, str) and token.strip():
                index.setdefault(token.strip(), set()).add(entity_id)
    return index


def _resolve(index: Mapping[str, set[str]], token: Any) -> str | None:
    """Resolve a token only when it maps to exactly one entity id."""
    if not isinstance(token, str):
        return None
    key = token.strip()
    if not key:
        return None
    found = index.get(key)
    if not found or len(found) != 1:
        return None
    return next(iter(found))


def _normalize_ref_list(value: Any, index: Mapping[str, set[str]] | None) -> Any:
    """Drop blank items, resolve optional index, remove exact duplicates."""
    if not isinstance(value, list):
        return value
    out: list[Any] = []
    for item in value:
        if isinstance(item, str) and not item.strip():
            continue
        resolved = _resolve(index, item) if index is not None else None
        normalized = resolved if resolved is not None else item
        if normalized in out:
            continue
        out.append(normalized)
    return out


def _normalize_role_assignments(
    value: Any, activity_index: Mapping[str, set[str]]
) -> Any:
    if not isinstance(value, Mapping):
        return value
    grouped: dict[Any, list[tuple[Any, Any]]] = {}
    for position, (key, role_text) in enumerate(value.items()):
        target = _resolve(activity_index, key)
        group_key: Any = ("resolved", target) if target is not None else ("raw", position)
        grouped.setdefault(group_key, []).append((key, role_text))
    result: dict[Any, Any] = {}
    for (kind, target), entries in grouped.items():
        if kind == "raw":
            key, role_text = entries[0]
            result[key] = role_text
            continue
        if len(entries) == 1:
            result[target] = entries[0][1]
            continue
        first_text = entries[0][1]
        if all(role_text == first_text for _, role_text in entries):
            result[target] = first_text
        else:
            # Conflicting texts for the same activity: never choose or drop one.
            for key, role_text in entries:
                result[key] = role_text
    return result


def _resolve_policy(policy: Any) -> Any:
    if policy is None:
        return GuardPolicy.load_default()
    if isinstance(policy, Mapping):
        return GuardPolicy.from_dict(copy.deepcopy(dict(policy)))
    return policy


def normalize_draft(draft: Mapping[str, Any], policy: GuardPolicy | None = None) -> dict[str, Any]:
    """Return a normalized deep copy of a FlowModel draft mapping."""
    if not isinstance(draft, Mapping):
        raise TypeError("draft must be a mapping")
    out: dict[str, Any] = copy.deepcopy(dict(draft))
    # The formal entry dispatches on this exact prefix. Normalize metadata to
    # the canonical FlowModel schema so a draft that passed QualityGuard cannot
    # be misclassified as a legacy flow2 mapping and have its ids rewritten.
    out["schema_version"] = MODEL_SCHEMA
    pol = _resolve_policy(policy)

    def entity_list(name: str) -> list[Any]:
        value = out.get(name)
        return value if isinstance(value, list) else []

    roles = entity_list("roles")
    activities = entity_list("activities")
    scenes = entity_list("scenes")
    scene_columns = entity_list("scene_columns")
    l6_tasks = entity_list("l6_tasks")

    role_index = _build_index(roles)
    activity_index = _build_index(activities)
    scene_index = _build_index(scenes)

    act_by_id: dict[Any, Mapping[str, Any]] = {}
    for act in activities:
        if isinstance(act, Mapping):
            act_by_id[act.get("id")] = act

    # 1) Scene columns: resolve activity_ref (id or code), exact title.
    for col in scene_columns:
        if not isinstance(col, dict):
            continue
        resolved = _resolve(activity_index, col.get("activity_ref"))
        act = act_by_id.get(resolved) if resolved is not None else None
        if act is not None:
            col["activity_ref"] = resolved
            col["title"] = f"{_text(act.get('code'))} {_text(act.get('name'))}"
            if not _text(col.get("role_text")):
                col["role_text"] = _text(act.get("role_text"))

    # 2) Scenes: ticks, declared sync, role assignment keys.
    for scene in scenes:
        if not isinstance(scene, dict):
            continue
        refs = scene.get("activity_refs")
        if isinstance(refs, list):
            refs = _normalize_ref_list(refs, activity_index)
            scene["activity_refs"] = refs
            scene["declared_activity_refs"] = list(refs)
        elif "activity_refs" not in scene and isinstance(
            scene.get("declared_activity_refs"), list
        ):
            scene["declared_activity_refs"] = []
        if "role_assignments" in scene:
            scene["role_assignments"] = _normalize_role_assignments(
                scene.get("role_assignments"), activity_index
            )

    # Derive each activity's scenario_refs from the authoritative scene ticks.
    for act in activities:
        if not isinstance(act, dict):
            continue
        act_id = act.get("id", "")
        derived: list[Any] = []
        for scene in scenes:
            if not isinstance(scene, Mapping):
                continue
            refs = scene.get("activity_refs")
            if not isinstance(refs, list):
                continue
            if act_id in refs:
                scene_id = scene.get("id", "")
                if scene_id not in derived:
                    derived.append(scene_id)
        act["scenario_refs"] = derived

    for act in activities:
        if isinstance(act, dict) and "role_refs" in act:
            act["role_refs"] = _normalize_ref_list(act.get("role_refs"), role_index)

    # 3) L6 references, l5_name sync, policy-driven placeholder clearing.
    placeholder_values = getattr(pol, "l6_placeholder_values", None) or []
    placeholders = {p for p in placeholder_values if isinstance(p, str)}
    empty_fields = getattr(pol, "l6_empty_fields", None) or {}
    for task in l6_tasks:
        if not isinstance(task, dict):
            continue
        resolved_act = _resolve(activity_index, task.get("l5_ref"))
        act = act_by_id.get(resolved_act) if resolved_act is not None else None
        if act is not None:
            task["l5_ref"] = resolved_act
            task["l5_name"] = _text(act.get("name"))
        if "responsible_role_ref" in task:
            resolved_role = _resolve(role_index, task.get("responsible_role_ref"))
            if resolved_role is not None:
                task["responsible_role_ref"] = resolved_role
        if "notify_role_refs" in task:
            task["notify_role_refs"] = _normalize_ref_list(
                task.get("notify_role_refs"), role_index
            )
        if "scenario_refs" in task:
            task["scenario_refs"] = _normalize_ref_list(
                task.get("scenario_refs"), scene_index
            )
        if isinstance(empty_fields, Mapping):
            for field in empty_fields.values():
                if not isinstance(field, str) or field not in task:
                    continue
                raw = task.get(field)
                if raw is None:
                    continue
                stripped = str(raw).strip()
                if stripped and stripped in placeholders:
                    task[field] = ""

    # 4) Other reference lists: exact duplicates and blank items only.
    for list_name, attrs in (
        ("kcps", ("ppi_refs", "scenario_refs")),
        ("ppis", ("kcp_refs",)),
        ("business_rules", ("applies_to_activity_refs",)),
    ):
        for entity in entity_list(list_name):
            if not isinstance(entity, dict):
                continue
            for attr in attrs:
                if attr in entity:
                    entity[attr] = _normalize_ref_list(entity.get(attr), None)

    return out
