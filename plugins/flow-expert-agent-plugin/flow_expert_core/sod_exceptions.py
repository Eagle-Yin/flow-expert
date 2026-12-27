"""Evidence-backed per-pair exceptions for the adjacent same-role SOD rule.

The mechanism is process-neutral and read-only.  Exceptions are taken only
from ``FlowModel.extras["sod_same_role_exceptions"]`` as a list.  A malformed
or conflicting entry never raises and never exempts a pair; the original rule
still reports the violation.

An entry is valid only when all of the following hold:

* it is a mapping with ``prev_activity_ref`` and ``next_activity_ref`` that
  resolve uniquely by id or code (normalized to id) to exactly adjacent
  activities in ``model.activities`` order;
* ``role_refs`` is a non-empty list whose normalized set equals both
  activities' normalized ``role_refs`` set (their shared role set);
* ``source_evidence`` is a non-empty list of mappings, each carrying
  non-empty bounded strings ``source_id``, ``locator`` and ``quote``
  (whitespace-trimmed; duplicates are collapsed);
* ``status`` is exactly ``pending_confirmation`` or ``confirmed``;
* optional ``reason``, when present, is a non-empty bounded string.

Each valid entry exempts only its own adjacent pair.  If more than one entry
claims the same adjacent pair (a duplicate or conflicting pair claim), none of
those entries exempts it.  Entries for different pairs are independent.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .model import FlowModel

EXCEPTIONS_KEY = "sod_same_role_exceptions"
VALID_STATUSES = frozenset({"pending_confirmation", "confirmed"})
EVIDENCE_FIELDS = ("source_id", "locator", "quote")

MAX_REF_LENGTH = 512
MAX_SOURCE_ID_LENGTH = 512
MAX_LOCATOR_LENGTH = 2048
MAX_QUOTE_LENGTH = 8192
MAX_REASON_LENGTH = 4096

_EVIDENCE_LIMITS = {
    "source_id": MAX_SOURCE_ID_LENGTH,
    "locator": MAX_LOCATOR_LENGTH,
    "quote": MAX_QUOTE_LENGTH,
}

_ROLE_VALUE_TYPES = (list, tuple, set, frozenset)


def _text(value: Any, max_length: int) -> str | None:
    """Return a trimmed non-empty bounded string, or None when invalid."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_length:
        return None
    return cleaned


def _resolve_activity(activities: list[Any], token: Any) -> int | None:
    """Resolve an activity id/code token to one unique position, or None."""
    ref = _text(token, MAX_REF_LENGTH)
    if ref is None:
        return None
    hits: list[int] = []
    for idx, act in enumerate(activities):
        aid = getattr(act, "id", None)
        if not isinstance(aid, str) or not aid.strip():
            continue
        code = getattr(act, "code", None)
        if ref == aid.strip() or (isinstance(code, str) and ref == code.strip()):
            hits.append(idx)
    if len(hits) != 1:
        return None
    return hits[0]


class _RoleIndex:
    """Normalize role id/code tokens to role ids without guessing ambiguity."""

    def __init__(self, roles: list[Any]):
        self.ids: set[str] = set()
        codes: dict[str, set[str]] = {}
        for role in roles:
            rid = getattr(role, "id", None)
            if not isinstance(rid, str) or not rid.strip():
                continue
            self.ids.add(rid)
            code = getattr(role, "code", None)
            if isinstance(code, str) and code.strip():
                codes.setdefault(code.strip(), set()).add(rid)
        self._codes = codes

    def normalize(self, token: str) -> str | None:
        ref = token.strip()
        if not ref:
            return None
        if ref in self.ids:
            return ref
        ids = self._codes.get(ref)
        if ids:
            if len(ids) == 1:
                return next(iter(ids))
            return None
        # Unknown tokens stay literal so they can only match an activity's
        # literal role_ref; they never invent a role-table match.
        return ref


def _role_set(values: Any, role_index: _RoleIndex) -> frozenset[str] | None:
    """Normalize a role_refs collection to a set of role ids, or None."""
    if not isinstance(values, _ROLE_VALUE_TYPES):
        return None
    out: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            return None
        ref = _text(value, MAX_REF_LENGTH)
        if ref is None:
            return None
        normalized = role_index.normalize(ref)
        if normalized is None:
            return None
        out.add(normalized)
    return frozenset(out)


def _pair_key(item: Any, activities: list[Any]) -> tuple[str, str] | None:
    """Resolve an entry's prev/next refs to an ordered adjacent id pair."""
    if not isinstance(item, Mapping):
        return None
    prev_pos = _resolve_activity(activities, item.get("prev_activity_ref"))
    next_pos = _resolve_activity(activities, item.get("next_activity_ref"))
    if prev_pos is None or next_pos is None or next_pos != prev_pos + 1:
        return None
    prev_act = activities[prev_pos]
    next_act = activities[next_pos]
    prev_id = getattr(prev_act, "id", None)
    next_id = getattr(next_act, "id", None)
    if not isinstance(prev_id, str) or not prev_id.strip():
        return None
    if not isinstance(next_id, str) or not next_id.strip():
        return None
    return (prev_id, next_id)


def _validate_entry(
    item: Any,
    pair: tuple[str, str] | None,
    activities: list[Any],
    role_index: _RoleIndex,
) -> frozenset[str] | None:
    """Validate a pair-claiming entry; return its normalized role set or None."""
    if pair is None or not isinstance(item, Mapping):
        return None

    status = item.get("status")
    if not isinstance(status, str) or status.strip() not in VALID_STATUSES:
        return None

    if "reason" in item:
        if _text(item.get("reason"), MAX_REASON_LENGTH) is None:
            return None

    raw_roles = item.get("role_refs")
    if not isinstance(raw_roles, list) or not raw_roles:
        return None
    entry_roles = _role_set(raw_roles, role_index)
    if not entry_roles:
        return None

    prev_act = None
    next_act = None
    for idx in range(len(activities) - 1):
        if (
            getattr(activities[idx], "id", None) == pair[0]
            and getattr(activities[idx + 1], "id", None) == pair[1]
        ):
            if prev_act is not None:
                return None
            prev_act = activities[idx]
            next_act = activities[idx + 1]
    if prev_act is None or next_act is None:
        return None

    prev_roles = _role_set(getattr(prev_act, "role_refs", None), role_index)
    next_roles = _role_set(getattr(next_act, "role_refs", None), role_index)
    if not prev_roles or not next_roles or prev_roles != next_roles:
        return None
    if entry_roles != prev_roles:
        return None

    raw_evidence = item.get("source_evidence")
    if not isinstance(raw_evidence, list) or not raw_evidence:
        return None
    seen: set[tuple[str, str, str]] = set()
    for evidence in raw_evidence:
        if not isinstance(evidence, Mapping):
            return None
        normalized: list[str] = []
        for field in EVIDENCE_FIELDS:
            value = _text(evidence.get(field), _EVIDENCE_LIMITS[field])
            if value is None:
                return None
            normalized.append(value)
        seen.add((normalized[0], normalized[1], normalized[2]))
    if not seen:
        return None
    return prev_roles


def same_role_exception_pairs(model: FlowModel) -> frozenset[tuple[str, str]]:
    """Return adjacent activity-id pairs validly exempted by the model.

    Pure read-only: the model and its extras are never mutated, and malformed
    data yields an empty result instead of an exception.
    """
    try:
        extras = getattr(model, "extras", None)
        if not isinstance(extras, Mapping):
            return frozenset()
        raw = extras.get(EXCEPTIONS_KEY)
        if not isinstance(raw, list) or not raw:
            return frozenset()
        raw_activities = getattr(model, "activities", None)
        if not isinstance(raw_activities, list):
            return frozenset()
        activities = list(raw_activities)
        raw_roles = getattr(model, "roles", None)
        roles = list(raw_roles) if isinstance(raw_roles, (list, tuple)) else []
        role_index = _RoleIndex(roles)

        claims: dict[tuple[str, str], int] = {}
        candidates: list[tuple[str, str]] = []
        for item in raw:
            pair: tuple[str, str] | None = None
            role_set: frozenset[str] | None = None
            try:
                pair = _pair_key(item, activities)
                if pair is not None:
                    claims[pair] = claims.get(pair, 0) + 1
                role_set = _validate_entry(item, pair, activities, role_index)
            except Exception:
                pair = None
                role_set = None
            if pair is not None and role_set is not None:
                candidates.append(pair)

        exempt: set[tuple[str, str]] = set()
        for pair in candidates:
            if claims.get(pair) == 1:
                exempt.add(pair)
        return frozenset(exempt)
    except Exception:
        return frozenset()
