"""Resolve adjacent same-role R-SCENE-004 conflicts from real source evidence.

The resolver is pure, read-only and process-neutral.  It never talks to the
network, never reads or writes files, and never mutates its inputs.  Given a
FlowModel draft (mapping or :class:`FlowModel`) and verified source snapshots
in the ``flow_expert_core.source_intake`` shape, it:

1. Detects adjacent activities whose non-empty ``role_refs`` sets are equal
   (the adjacent same-role branch of ``R-SCENE-004``).  When ``guard_report``
   is supplied, only pairs that also carry an adjacent-same-role
   ``R-SCENE-004`` violation for the next activity are considered.  Keyword
   violations of ``sod_incompatible`` are never handled or weakened.
2. For each such pair, searches the real ``snapshots[*].blocks`` for source
   blocks that directly identify each activity's responsibility text:

   * same block: activity name/code followed by the responsibility text;
   * adjacent block row: activity identifier block immediately followed by a
     responsibility text block (or marker + name + responsibility text);
   * aligned table columns: an ordered activity listing (marker/name rows or
     combined rows) and an ordered responsibility column of the same length
     in the same source, aligned row by row.

   A source block is accepted only when its trimmed text is exactly the
   activity's ``role_text`` and the role names/codes/ids in that text resolve
   (strictly, by the model's role table) to exactly the activity's normalized
   ``role_refs`` set.  Occurrence of a role keyword alone is never evidence.
3. Builds one exception entry per fully evidenced conflict pair in the strict
   contract of :mod:`flow_expert_core.sod_exceptions`::

       prev_activity_ref / next_activity_ref / role_refs /
       source_evidence[{source_id, locator, pointer, quote}] /
       status / reason

   ``quote`` is the original source block text, copied verbatim.  Pairs
   without exact evidence are not added and are reported under
   ``unresolved`` with an ``unresolved_reason``.
4. Existing entries in ``draft.extras["sod_same_role_exceptions"]`` are
   preserved verbatim.  Any existing entry claiming the same adjacent pair
   (by normalized id/code resolution, valid or malformed) blocks adding a
   duplicate for that pair so a previously valid exemption is never poisoned
   into a duplicate/conflicting claim.
5. Appends only valid entries to a deep-copied draft.  Activities, roles,
   assumptions and every other field stay untouched.  The merged draft is
   then independently checked with the real :class:`QualityGuard` using an
   in-memory default :class:`GuardPolicy` (no disk read); its summary is
   returned under ``quality_guard``.  Callers must still re-run their own
   real policy guard before accepting the draft.

Return shape (plain dict)::

    {
      "schema": "flow.expert.source-sod-resolver/1.0",
      "ok": True,
      "status": "pending_confirmation" | "confirmed",
      "changed": bool,
      "draft": <deep-copied merged FlowModel dict>,
      "added": [<new exception entries>],
      "added_exceptions": [<same entries, convenience alias>],
      "resolved_pairs": [[prev_id, next_id], ...],
      "existing_pairs": [[prev_id, next_id], ...],
      "unresolved_reason": "<joined reasons or null>",
      "unresolved": [{
          "prev_activity_ref", "next_activity_ref",
          "prev_code", "next_code", "role_refs",
          "code", "unresolved_reason", "failures": [...]
      }, ...],
      "candidates": [{"prev_activity_ref", "next_activity_ref",
                      "prev_code", "next_code"}, ...],
      "quality_guard": {"policy", "passed", "count", "by_rule",
                        "r_scene_004"},
    }

``draft`` is always a plain dict; an input :class:`FlowModel` is serialized
without mutating it.  ``status`` must be exactly one of
``pending_confirmation`` / ``confirmed`` (after trimming); any other value
raises ``ValueError`` before any work is done.
"""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .model import FlowModel
from .policy import GuardPolicy
from .quality_guard import QualityGuard
from .sod_exceptions import (
    EXCEPTIONS_KEY,
    MAX_REF_LENGTH,
    MAX_REASON_LENGTH,
    VALID_STATUSES,
)

RESOLVER_SCHEMA = "flow.expert.source-sod-resolver/1.0"
DEFAULT_STATUS = "pending_confirmation"

CODE_EXISTING_CLAIM_PRESERVED = "EXISTING_CLAIM_PRESERVED"
CODE_EXISTING_EXCEPTIONS_INVALID = "EXISTING_EXCEPTIONS_INVALID"
CODE_ACTIVITY_REF_UNRESOLVED = "ACTIVITY_REF_UNRESOLVED"
CODE_ROLE_REFS_UNRESOLVED = "ROLE_REFS_UNRESOLVED"
CODE_ACTIVITY_ROLE_TEXT_MISSING = "ACTIVITY_ROLE_TEXT_MISSING"
CODE_ROLE_TEXT_MISMATCH = "ROLE_TEXT_MISMATCH"
CODE_ROLE_SET_MISMATCH = "ROLE_SET_MISMATCH"
CODE_EVIDENCE_NOT_FOUND = "EVIDENCE_NOT_FOUND"

_ROLE_SPLIT_RE = re.compile(r"[/／]")
_WS_RE = re.compile(r"\s+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]")
_DECOR = " \t\r\n\u3000:：|｜,，;；-—–()（）[]【】{}｛｝<>《》\"'“”‘’"
_HEAD_SPLIT_RE = re.compile(
    r"[\s\u3000:：|｜,，;；\-—–()（）\[\]【】{}｛｝<>《》]+"
)
_ROLE_VALUE_TYPES = (list, tuple, set, frozenset)


@dataclass(frozen=True)
class _BlockRef:
    source_id: str
    source_order: int
    block_index: int
    pointer: str
    text: str

    @property
    def locator(self) -> str:
        return f"blocks[{self.block_index}] {self.pointer}"


@dataclass(frozen=True)
class _SourceView:
    source_id: str
    order: int
    lines: tuple[_BlockRef | None, ...]


@dataclass(frozen=True)
class _ActivityRow:
    activity_index: int
    blocks: tuple[_BlockRef, ...]


@dataclass(frozen=True)
class _SourceAnalysis:
    source: _SourceView
    activity_runs: tuple[tuple[_ActivityRow, ...], ...]
    role_runs: tuple[tuple[_BlockRef, ...], ...]


@dataclass(frozen=True)
class _EvidenceMatch:
    linkage: str
    role_block: _BlockRef
    identifier_blocks: tuple[_BlockRef, ...]


@dataclass(frozen=True)
class _ActivityFailure:
    activity: Any
    code: str
    reason: str


class _RefNormalizer:
    """Mirror ``sod_exceptions._RoleIndex`` normalization (ids/codes/literals)."""

    def __init__(self, roles: list[Any]):
        self._ids: set[str] = set()
        codes: dict[str, set[str]] = {}
        for role in roles:
            rid = getattr(role, "id", None)
            if not isinstance(rid, str) or not rid.strip():
                continue
            self._ids.add(rid)
            code = getattr(role, "code", None)
            if isinstance(code, str) and code.strip():
                codes.setdefault(code.strip(), set()).add(rid)
        self._codes = codes

    def normalize(self, token: str) -> str | None:
        ref = token.strip()
        if not ref:
            return None
        if ref in self._ids:
            return ref
        ids = self._codes.get(ref)
        if ids:
            if len(ids) == 1:
                return next(iter(ids))
            return None
        return ref


class _RoleLookup:
    """Resolve role names / codes / ids appearing in source text."""

    def __init__(self, roles: list[Any]):
        exact: dict[str, set[str]] = {}
        lenient: dict[str, set[str]] = {}
        for role in roles:
            rid = getattr(role, "id", None)
            if not isinstance(rid, str) or not rid.strip():
                continue
            for raw in (
                getattr(role, "name", None),
                getattr(role, "code", None),
                rid,
            ):
                if not isinstance(raw, str):
                    continue
                token = raw.strip()
                if not token:
                    continue
                exact.setdefault(token, set()).add(rid)
                squeezed = _WS_RE.sub("", token)
                if squeezed:
                    lenient.setdefault(squeezed, set()).add(rid)
        self._exact = exact
        self._lenient = lenient

    def resolve(self, token: str) -> str | None:
        if not isinstance(token, str):
            return None
        text = token.strip()
        if not text:
            return None
        ids = self._exact.get(text)
        if ids and len(ids) == 1:
            return next(iter(ids))
        return None

    def resolve_lenient(self, token: str) -> str | None:
        if not isinstance(token, str):
            return None
        text = _WS_RE.sub("", token)
        if not text:
            return None
        ids = self._lenient.get(text)
        if ids and len(ids) == 1:
            return next(iter(ids))
        return None


def _norm_ws(value: str) -> str:
    return _WS_RE.sub(" ", value).strip()


def _parse_role_text(
    text: Any, lookup: _RoleLookup, *, lenient: bool = False
) -> frozenset[str] | None:
    """Parse a strict role list text into a non-empty set of role ids."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    out: set[str] = set()
    for part in _ROLE_SPLIT_RE.split(stripped):
        token = part.strip()
        if not token:
            return None
        if len(token) > MAX_REF_LENGTH:
            return None
        rid = lookup.resolve_lenient(token) if lenient else lookup.resolve(token)
        if rid is None:
            return None
        out.add(rid)
    return frozenset(out) if out else None


def _normalize_role_refs(values: Any, normalizer: _RefNormalizer) -> list[str] | None:
    if not isinstance(values, _ROLE_VALUE_TYPES):
        return None
    ordered: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            return None
        ref = value.strip()
        if not ref or len(ref) > MAX_REF_LENGTH:
            return None
        normalized = normalizer.normalize(ref)
        if normalized is None:
            return None
        if normalized not in seen:
            seen.add(normalized)
            ordered.append(normalized)
    return ordered if ordered else None


def _resolve_activity_position(activities: list[Any], token: Any) -> int | None:
    """Resolve id/code token to one unique activity position (sod_exceptions parity)."""
    if not isinstance(token, str):
        return None
    ref = token.strip()
    if not ref or len(ref) > MAX_REF_LENGTH:
        return None
    hits: list[int] = []
    for idx, act in enumerate(activities):
        aid = getattr(act, "id", None)
        if not isinstance(aid, str) or not aid.strip():
            continue
        code = getattr(act, "code", None)
        if ref == aid.strip() or (
            isinstance(code, str) and ref == code.strip()
        ):
            hits.append(idx)
    if len(hits) != 1:
        return None
    return hits[0]


def _marker_token_strings(act: Any) -> list[str]:
    tokens: list[str] = []
    code = getattr(act, "code", None)
    if isinstance(code, str):
        code_clean = code.strip()
        if code_clean:
            tokens.append(code_clean)
            match = re.search(r"(\d+)$", code_clean)
            if match:
                digits = match.group(1)
                if digits not in tokens:
                    tokens.append(digits)
                normalized = digits.lstrip("0") or "0"
                if normalized not in tokens:
                    tokens.append(normalized)
    seq = getattr(act, "seq", None)
    if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0:
        if str(seq) not in tokens:
            tokens.append(str(seq))
    return tokens


def _marker_matches(text: Any, act: Any) -> bool:
    if not isinstance(text, str):
        return False
    candidate = text.strip()
    if not candidate:
        return False
    folded = candidate.casefold()
    return any(token.casefold() == folded for token in _marker_token_strings(act))


def _name_matches(text: Any, act: Any) -> bool:
    if not isinstance(text, str):
        return False
    name = _norm_ws(str(getattr(act, "name", "") or ""))
    if not name:
        return False
    return _norm_ws(text) == name


def _leading_marker_length(text: str, act: Any) -> int | None:
    best: int | None = None
    folded = text.casefold()
    for token in _marker_token_strings(act):
        size = len(token)
        if size <= 0 or len(folded) < size:
            continue
        if folded[:size] != token.casefold():
            continue
        if len(text) > size and _ASCII_WORD_RE.match(text[size]):
            continue
        if best is None or size > best:
            best = size
    return best


def _name_boundary_after(text: str, end: int) -> bool:
    return end >= len(text) or not re.match(r"\w", text[end], re.UNICODE)


def _combined_identifies(text: str, act: Any) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    marker_len = _leading_marker_length(stripped, act)
    if marker_len is not None:
        remainder = stripped[marker_len:].strip().strip(_DECOR).strip()
        if _name_matches(remainder, act):
            return True
    name = str(getattr(act, "name", "") or "").strip()
    if name and stripped.startswith(name) and _name_boundary_after(stripped, len(name)):
        remainder = stripped[len(name):].strip().strip(_DECOR).strip()
        if _marker_matches(remainder, act):
            return True
    return False


def _inline_extract_role_text(text: str, act: Any) -> str | None:
    """Return role text following a leading activity identifier in one block."""
    stripped = text.strip().lstrip(_DECOR).strip()
    if not stripped:
        return None
    remainder: str | None = None
    marker_len = _leading_marker_length(stripped, act)
    if marker_len is not None:
        after = stripped[marker_len:]
        trimmed = after.lstrip(_DECOR)
        name = str(getattr(act, "name", "") or "").strip()
        if name and trimmed.startswith(name) and _name_boundary_after(trimmed, len(name)):
            remainder = trimmed[len(name):]
        else:
            # Allow the name after a space/punctuation that _DECOR did not eat.
            rest_norm = trimmed.strip()
            if name and rest_norm.startswith(name) and _name_boundary_after(rest_norm, len(name)):
                remainder = rest_norm[len(name):]
            else:
                remainder = after
    else:
        name = str(getattr(act, "name", "") or "").strip()
        if name and stripped.startswith(name) and _name_boundary_after(stripped, len(name)):
            remainder = stripped[len(name):]
    if remainder is None:
        return None
    candidate = remainder.strip().strip(_DECOR).strip()
    return candidate or None


def _collect_sources(snapshots: Any) -> list[_SourceView]:
    entries: list[Any] = []
    if snapshots is None:
        return []
    if isinstance(snapshots, Mapping):
        if "sources" in snapshots and "source_id" not in snapshots:
            raw_sources = snapshots.get("sources")
            if isinstance(raw_sources, (list, tuple)):
                entries = list(raw_sources)
        else:
            entries = [snapshots]
    elif isinstance(snapshots, (list, tuple)):
        for item in snapshots:
            if not isinstance(item, Mapping):
                continue
            if "sources" in item and "source_id" not in item:
                raw_sources = item.get("sources")
                if isinstance(raw_sources, (list, tuple)):
                    entries.extend(raw_sources)
            else:
                entries.append(item)
    views: list[_SourceView] = []
    for order, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            continue
        raw_sid = entry.get("source_id")
        if not isinstance(raw_sid, str) or not raw_sid.strip():
            continue
        source_id = raw_sid.strip()
        raw_blocks = entry.get("blocks")
        if not isinstance(raw_blocks, (list, tuple)):
            continue
        lines: list[_BlockRef | None] = []
        for idx, raw_block in enumerate(raw_blocks):
            if not isinstance(raw_block, Mapping):
                lines.append(None)
                continue
            raw_pointer = raw_block.get("pointer")
            text = raw_block.get("text")
            if (
                not isinstance(raw_pointer, str)
                or not raw_pointer.strip()
                or not isinstance(text, str)
                or not text.strip()
            ):
                lines.append(None)
                continue
            lines.append(
                _BlockRef(
                    source_id=source_id,
                    source_order=order,
                    block_index=idx,
                    pointer=raw_pointer.strip(),
                    text=text,
                )
            )
        views.append(_SourceView(source_id=source_id, order=order, lines=tuple(lines)))
    return views


def _unique_marker_activity(text: str, activities: list[Any]) -> int | None:
    hits = [idx for idx, act in enumerate(activities) if _marker_matches(text, act)]
    return hits[0] if len(hits) == 1 else None


def _unique_name_activity(text: str, activities: list[Any]) -> int | None:
    hits = [idx for idx, act in enumerate(activities) if _name_matches(text, act)]
    return hits[0] if len(hits) == 1 else None


def _pair_row(
    lines: tuple[_BlockRef | None, ...], pos: int, activities: list[Any]
) -> _ActivityRow | None:
    if pos + 1 >= len(lines):
        return None
    first, second = lines[pos], lines[pos + 1]
    if first is None or second is None:
        return None
    marker_idx = _unique_marker_activity(first.text.strip(), activities)
    if marker_idx is None:
        return None
    name_idx = _unique_name_activity(second.text, activities)
    if name_idx is None or name_idx != marker_idx:
        return None
    return _ActivityRow(activity_index=marker_idx, blocks=(first, second))


def _name_row(
    lines: tuple[_BlockRef | None, ...], pos: int, activities: list[Any]
) -> _ActivityRow | None:
    ref = lines[pos]
    if ref is None:
        return None
    idx = _unique_name_activity(ref.text, activities)
    if idx is None:
        return None
    return _ActivityRow(activity_index=idx, blocks=(ref,))


def _combined_row(
    lines: tuple[_BlockRef | None, ...], pos: int, activities: list[Any]
) -> _ActivityRow | None:
    ref = lines[pos]
    if ref is None:
        return None
    hits = [
        idx for idx, act in enumerate(activities) if _combined_identifies(ref.text, act)
    ]
    if len(hits) != 1:
        return None
    return _ActivityRow(activity_index=hits[0], blocks=(ref,))


def _marker_row(
    lines: tuple[_BlockRef | None, ...], pos: int, activities: list[Any]
) -> _ActivityRow | None:
    ref = lines[pos]
    if ref is None:
        return None
    idx = _unique_marker_activity(ref.text.strip(), activities)
    if idx is None:
        return None
    return _ActivityRow(activity_index=idx, blocks=(ref,))


def _collect_activity_runs(
    lines: tuple[_BlockRef | None, ...], activities: list[Any]
) -> tuple[tuple[_ActivityRow, ...], ...]:
    runs: list[tuple[_ActivityRow, ...]] = []
    total = len(lines)

    i = 0
    while i < total:
        if _pair_row(lines, i, activities) is not None:
            rows: list[_ActivityRow] = []
            j = i
            while j < total:
                row = _pair_row(lines, j, activities)
                if row is None:
                    break
                rows.append(row)
                j += 2
            if len(rows) >= 2:
                runs.append(tuple(rows))
            i = j if j > i else i + 1
        else:
            i += 1

    for getter in (_name_row, _combined_row, _marker_row):
        i = 0
        while i < total:
            row = getter(lines, i, activities)
            if row is not None:
                rows = []
                j = i
                while j < total:
                    nxt = getter(lines, j, activities)
                    if nxt is None:
                        break
                    rows.append(nxt)
                    j += 1
                if len(rows) >= 2:
                    runs.append(tuple(rows))
                i = j if j > i else i + 1
            else:
                i += 1
    return tuple(runs)


def _collect_role_runs(
    lines: tuple[_BlockRef | None, ...], lookup: _RoleLookup
) -> tuple[tuple[_BlockRef, ...], ...]:
    runs: list[tuple[_BlockRef, ...]] = []
    total = len(lines)
    i = 0
    while i < total:
        ref = lines[i]
        if ref is not None and _parse_role_text(ref.text, lookup, lenient=True) is not None:
            run: list[_BlockRef] = []
            j = i
            while j < total:
                cur = lines[j]
                if cur is None or _parse_role_text(cur.text, lookup, lenient=True) is None:
                    break
                run.append(cur)
                j += 1
            if len(run) >= 2:
                runs.append(tuple(run))
            i = j if j > i else i + 1
        else:
            i += 1
    return tuple(runs)


def _identify_activity_block(text: str, activities: list[Any]) -> int | None:
    hits: list[int] = []
    for idx, act in enumerate(activities):
        if _marker_matches(text, act) or _name_matches(text, act):
            hits.append(idx)
        elif _combined_identifies(text, act):
            hits.append(idx)
    return hits[0] if len(hits) == 1 else None


def _analyze_sources(sources: list[_SourceView], activities: list[Any], lookup: _RoleLookup) -> list[_SourceAnalysis]:
    analyses: list[_SourceAnalysis] = []
    for source in sources:
        analyses.append(
            _SourceAnalysis(
                source=source,
                activity_runs=_collect_activity_runs(source.lines, activities),
                role_runs=_collect_role_runs(source.lines, lookup),
            )
        )
    return analyses


def _find_activity_evidence(
    act_index: int,
    activities: list[Any],
    analyses: list[_SourceAnalysis],
    lookup: _RoleLookup,
    target_roles: frozenset[str],
) -> tuple[list[_EvidenceMatch], list[tuple[str, str]]]:
    """Find direct source role blocks for one activity (exact criteria only)."""
    act = activities[act_index]
    expected = str(getattr(act, "role_text", "") or "").strip()
    matches: list[_EvidenceMatch] = []
    diagnostics: list[tuple[str, str]] = []

    def classify(
        candidate_text: str,
        linkage: str,
        role_block: _BlockRef,
        identifier_blocks: tuple[_BlockRef, ...],
    ) -> None:
        clean = candidate_text.strip()
        if not clean:
            return
        if _parse_role_text(clean, lookup, lenient=True) is None:
            return
        if clean != expected:
            diagnostics.append(
                (
                    CODE_ROLE_TEXT_MISMATCH,
                    f"来源块 {role_block.source_id}:{role_block.locator} 的职责文本与活动 "
                    f"{getattr(act, 'code', '') or getattr(act, 'id', '')} 的 role_text 不一致",
                )
            )
            return
        parsed = _parse_role_text(clean, lookup, lenient=False)
        if parsed is None or parsed != target_roles:
            diagnostics.append(
                (
                    CODE_ROLE_SET_MISMATCH,
                    f"来源块 {role_block.source_id}:{role_block.locator} 的职责角色集合与活动 "
                    f"{getattr(act, 'code', '') or getattr(act, 'id', '')} 的 role_refs 不一致",
                )
            )
            return
        matches.append(
            _EvidenceMatch(
                linkage=linkage,
                role_block=role_block,
                identifier_blocks=identifier_blocks,
            )
        )

    for analysis in analyses:
        lines = analysis.source.lines
        # 1) same block: activity identifier followed by role text
        for ref in lines:
            if ref is None:
                continue
            extracted = _inline_extract_role_text(ref.text, act)
            if extracted is not None:
                classify(extracted, "inline", ref, (ref,))

        # 2) adjacent row blocks: identifier block immediately before role block
        for pos, ref in enumerate(lines):
            if ref is None or pos < 1:
                continue
            if _parse_role_text(ref.text, lookup, lenient=True) is None:
                continue
            prev_ref = lines[pos - 1]
            if prev_ref is None:
                continue
            bound = _identify_activity_block(prev_ref.text, activities)
            if bound != act_index:
                continue
            identifier_blocks: list[_BlockRef] = [prev_ref]
            if pos >= 2:
                before = lines[pos - 2]
                if before is not None and _marker_matches(before.text.strip(), act):
                    if _name_matches(prev_ref.text, act) or _combined_identifies(prev_ref.text, act):
                        identifier_blocks.append(before)
            classify(ref.text, "adjacent_row", ref, tuple(identifier_blocks))

        # 3) aligned columns: equal-length activity listing + role column
        for activity_run in analysis.activity_runs:
            for role_run in analysis.role_runs:
                if len(activity_run) != len(role_run):
                    continue
                for row_pos, row in enumerate(activity_run):
                    if row.activity_index != act_index:
                        continue
                    role_block = role_run[row_pos]
                    classify(role_block.text, "aligned_table_rows", role_block, row.blocks)

    rank = {"inline": 0, "adjacent_row": 1, "aligned_table_rows": 2}
    matches.sort(
        key=lambda item: (
            rank.get(item.linkage, 9),
            item.role_block.source_order,
            item.role_block.block_index,
            item.role_block.pointer,
        )
    )
    deduped: list[_EvidenceMatch] = []
    seen: set[tuple[str, int, int, str]] = set()
    for match in matches:
        ref = match.role_block
        key = (ref.source_id, ref.source_order, ref.block_index, match.linkage)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(match)
    return deduped, diagnostics


def _extract_guard_violations(guard_report: Any) -> list[dict[str, Any]] | None:
    if guard_report is None:
        return None
    raw: Any
    if isinstance(guard_report, Mapping):
        raw = guard_report.get("violations")
    else:
        raw = getattr(guard_report, "violations", None)
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            "guard_report must be a GuardReport or mapping carrying a violations list"
        )
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            out.append(dict(item))
        elif hasattr(item, "rule_id"):
            out.append(
                {
                    key: getattr(item, key, None)
                    for key in (
                        "rule_id",
                        "object_type",
                        "object_id",
                        "object_code",
                        "field",
                        "severity",
                        "message",
                    )
                }
            )
    return out


def _is_adjacent_same_role_violation(
    violation: Mapping[str, Any], prev: Any, cur: Any
) -> bool:
    if violation.get("rule_id") != "R-SCENE-004":
        return False
    object_type = violation.get("object_type")
    if object_type not in (None, "activity"):
        return False
    field = violation.get("field")
    if field not in (None, "role_refs"):
        return False
    message = str(violation.get("message") or "")
    if not (message.startswith("相邻活动 ") and "责任角色相同" in message):
        return False
    object_id = violation.get("object_id")
    if object_id not in (None, ""):
        return str(object_id) == str(getattr(cur, "id", ""))
    return str(violation.get("object_code") or "") == str(getattr(cur, "code", ""))


def _candidate_pairs(
    activities: list[Any], violations: list[dict[str, Any]] | None
) -> list[tuple[int, Any, Any]]:
    pairs: list[tuple[int, Any, Any]] = []
    for pos in range(len(activities) - 1):
        prev = activities[pos]
        cur = activities[pos + 1]
        try:
            prev_set = set(prev.role_refs)
            cur_set = set(cur.role_refs)
        except TypeError:
            continue
        if not prev_set or prev_set != cur_set:
            continue
        if violations is not None and not any(
            _is_adjacent_same_role_violation(v, prev, cur) for v in violations
        ):
            continue
        pairs.append((pos, prev, cur))
    return pairs


def _existing_claims(
    existing: list[Any], activities: list[Any]
) -> set[tuple[int, int]]:
    claims: set[tuple[int, int]] = set()
    for item in existing:
        if not isinstance(item, Mapping):
            continue
        try:
            prev_pos = _resolve_activity_position(
                activities, item.get("prev_activity_ref")
            )
            next_pos = _resolve_activity_position(
                activities, item.get("next_activity_ref")
            )
        except Exception:
            continue
        if prev_pos is not None and next_pos is not None and next_pos == prev_pos + 1:
            claims.add((prev_pos, next_pos))
    return claims


def _unresolved_entry(
    prev: Any, cur: Any, role_refs: list[str], code: str, reason: str,
    failures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "prev_activity_ref": str(getattr(prev, "id", "") or ""),
        "next_activity_ref": str(getattr(cur, "id", "") or ""),
        "prev_code": str(getattr(prev, "code", "") or ""),
        "next_code": str(getattr(cur, "code", "") or ""),
        "role_refs": list(role_refs),
        "code": code,
        "unresolved_reason": reason,
        "failures": list(failures or []),
    }


def _failure_reason(act: Any, text: str) -> str:
    label = str(getattr(act, "code", "") or getattr(act, "id", "") or "")
    return f"活动 {label}: {text}"


def _evidence_for_activity(
    act_index: int,
    activities: list[Any],
    analyses: list[_SourceAnalysis],
    lookup: _RoleLookup,
    target_roles: frozenset[str],
) -> tuple[list[_EvidenceMatch], _ActivityFailure | None]:
    act = activities[act_index]
    role_text = str(getattr(act, "role_text", "") or "").strip()
    if not role_text:
        return [], _ActivityFailure(
            act,
            CODE_ACTIVITY_ROLE_TEXT_MISSING,
            _failure_reason(act, "role_text 为空，无法与来源职责文本精确匹配"),
        )
    matches, diagnostics = _find_activity_evidence(
        act_index, activities, analyses, lookup, target_roles
    )
    if matches:
        return matches, None
    for code in (CODE_ROLE_TEXT_MISMATCH, CODE_ROLE_SET_MISMATCH):
        reasons = [text for diag_code, text in diagnostics if diag_code == code]
        if reasons:
            return [], _ActivityFailure(
                act,
                code,
                _failure_reason(act, "；".join(dict.fromkeys(reasons))),
            )
    return [], _ActivityFailure(
        act,
        CODE_EVIDENCE_NOT_FOUND,
        _failure_reason(
            act,
            "未在来源快照中找到与活动名称/编号直接对应且职责文本精确匹配的来源块",
        ),
    )


def _build_exception(
    prev: Any,
    cur: Any,
    canonical_roles: list[str],
    prev_matches: list[_EvidenceMatch],
    next_matches: list[_EvidenceMatch],
    status: str,
) -> dict[str, Any]:
    evidence: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for match in (prev_matches[0], next_matches[0]):
        ref = match.role_block
        key = (ref.source_id, ref.locator, ref.text)
        if key in seen:
            continue
        seen.add(key)
        evidence.append(
            {
                "source_id": ref.source_id,
                "locator": ref.locator,
                "pointer": ref.pointer,
                "quote": ref.text,
                "block_index": ref.block_index,
                "linkage": match.linkage,
            }
        )
    reason = (
        f"来源职责文本逐字匹配相邻活动 {getattr(prev, 'code', '')} 与 "
        f"{getattr(cur, 'code', '')} 的责任角色，按来源证据登记同角色例外（{status}）"
    )
    if len(reason) > MAX_REASON_LENGTH:
        reason = reason[:MAX_REASON_LENGTH]
    return {
        "prev_activity_ref": prev.id,
        "next_activity_ref": cur.id,
        "role_refs": list(canonical_roles),
        "source_evidence": evidence,
        "status": status,
        "reason": reason,
    }


def _quality_guard_summary(merged: Mapping[str, Any]) -> dict[str, Any]:
    model_input = copy.deepcopy(dict(merged))
    if not isinstance(model_input.get("extras"), dict):
        model_input["extras"] = {}
    model = FlowModel.from_dict(model_input)
    report = QualityGuard(GuardPolicy()).check(model)
    return {
        "policy": "in_memory_default",
        "passed": bool(report.ok),
        "count": report.count,
        "by_rule": report.by_rule(),
        "r_scene_004": [v.to_dict() for v in report.filter("R-SCENE-004")],
    }


def resolve_sod_exceptions(
    draft: Any,
    snapshots: Any,
    guard_report: Any = None,
    *,
    status: str = DEFAULT_STATUS,
) -> dict[str, Any]:
    """Resolve evidenced adjacent same-role R-SCENE-004 pairs in a draft copy.

    See the module docstring for the exact contract and return shape.  Raises
    ``ValueError`` for an invalid ``status``, an invalid ``guard_report``
    shape, or a draft that cannot be interpreted as a FlowModel mapping.
    """
    if not isinstance(status, str) or status.strip() not in VALID_STATUSES:
        raise ValueError(
            "status must be one of: " + ", ".join(sorted(VALID_STATUSES))
        )
    clean_status = status.strip()

    if isinstance(draft, FlowModel):
        out_draft: dict[str, Any] = copy.deepcopy(draft.to_dict())
    elif isinstance(draft, Mapping):
        out_draft = copy.deepcopy(dict(draft))
    else:
        raise TypeError("draft must be a FlowModel or FlowModel-shaped mapping")

    try:
        model_input = copy.deepcopy(out_draft)
        if not isinstance(model_input.get("extras"), dict):
            # Keep malformed extras untouched in the returned draft; only the
            # read-only model view needs a mapping to construct FlowModel.
            model_input["extras"] = {}
        model = FlowModel.from_dict(model_input)
    except Exception as exc:
        raise ValueError("draft cannot be interpreted as a FlowModel mapping") from exc

    violations = _extract_guard_violations(guard_report)
    activities = list(model.activities)
    roles = list(model.roles)
    normalizer = _RefNormalizer(roles)
    lookup = _RoleLookup(roles)
    sources = _collect_sources(snapshots)
    analyses = _analyze_sources(sources, activities, lookup)

    pairs = _candidate_pairs(activities, violations)
    candidates = [
        {
            "prev_activity_ref": str(getattr(prev, "id", "") or ""),
            "next_activity_ref": str(getattr(cur, "id", "") or ""),
            "prev_code": str(getattr(prev, "code", "") or ""),
            "next_code": str(getattr(cur, "code", "") or ""),
        }
        for _, prev, cur in pairs
    ]

    added: list[dict[str, Any]] = []
    resolved_pairs: list[list[str]] = []
    existing_pairs: list[list[str]] = []
    unresolved: list[dict[str, Any]] = []

    # Inspect the existing extras container without mutating anything yet.
    extras_existing = out_draft.get("extras")
    extras_container_ok = True
    existing_entries: list[Any] = []
    existing_list_ok = True
    if "extras" in out_draft and extras_existing is not None:
        if not isinstance(extras_existing, dict):
            extras_container_ok = False
        elif EXCEPTIONS_KEY in extras_existing:
            raw_existing = extras_existing.get(EXCEPTIONS_KEY)
            if isinstance(raw_existing, list):
                existing_entries = list(raw_existing)
            else:
                existing_list_ok = False
    claims = _existing_claims(existing_entries, activities) if existing_list_ok else set()

    for pos, prev, cur in pairs:
        raw_role_refs = list(prev.role_refs) if isinstance(prev.role_refs, list) else []
        prev_roles = _normalize_role_refs(prev.role_refs, normalizer)
        next_roles = _normalize_role_refs(cur.role_refs, normalizer)
        canonical_roles = list(prev_roles) if prev_roles is not None else []
        if (
            prev_roles is None
            or next_roles is None
            or not prev_roles
            or set(prev_roles) != set(next_roles)
        ):
            unresolved.append(
                _unresolved_entry(
                    prev,
                    cur,
                    canonical_roles or raw_role_refs,
                    CODE_ROLE_REFS_UNRESOLVED,
                    _failure_reason(
                        prev,
                        "相邻活动的 role_refs 无法按角色表归一化为一致的非空角色集合，未添加例外",
                    ),
                )
            )
            continue

        if not extras_container_ok:
            unresolved.append(
                _unresolved_entry(
                    prev,
                    cur,
                    canonical_roles,
                    CODE_EXISTING_EXCEPTIONS_INVALID,
                    "draft.extras 不是对象，保留原值不覆盖，未添加例外",
                )
            )
            continue
        if not existing_list_ok:
            unresolved.append(
                _unresolved_entry(
                    prev,
                    cur,
                    canonical_roles,
                    CODE_EXISTING_EXCEPTIONS_INVALID,
                    f"draft.extras.{EXCEPTIONS_KEY} 现有值不是列表，保留原值不覆盖，未添加例外",
                )
            )
            continue
        if (pos, pos + 1) in claims:
            existing_pairs.append(
                [str(getattr(prev, "id", "") or ""), str(getattr(cur, "id", "") or "")]
            )
            unresolved.append(
                _unresolved_entry(
                    prev,
                    cur,
                    canonical_roles,
                    CODE_EXISTING_CLAIM_PRESERVED,
                    "该相邻对已有例外声明（按 id/code 归一化识别），保留原声明不覆盖，未追加重复声明",
                )
            )
            continue

        prev_pos = _resolve_activity_position(activities, getattr(prev, "id", None))
        next_pos = _resolve_activity_position(activities, getattr(cur, "id", None))
        if prev_pos != pos or next_pos != pos + 1:
            unresolved.append(
                _unresolved_entry(
                    prev,
                    cur,
                    canonical_roles,
                    CODE_ACTIVITY_REF_UNRESOLVED,
                    _failure_reason(
                        prev,
                        "活动 id 无法在模型中唯一解析为相邻对，未添加例外",
                    ),
                )
            )
            continue

        target_roles = frozenset(canonical_roles)
        prev_matches, prev_failure = _evidence_for_activity(
            pos, activities, analyses, lookup, target_roles
        )
        next_matches, next_failure = _evidence_for_activity(
            pos + 1, activities, analyses, lookup, target_roles
        )
        failures = [item for item in (prev_failure, next_failure) if item is not None]
        if failures:
            failure_dicts = [
                {
                    "activity_ref": str(getattr(item.activity, "id", "") or ""),
                    "activity_code": str(getattr(item.activity, "code", "") or ""),
                    "code": item.code,
                    "reason": item.reason,
                }
                for item in failures
            ]
            unresolved.append(
                _unresolved_entry(
                    prev,
                    cur,
                    canonical_roles,
                    failures[0].code,
                    "；".join(item.reason for item in failures),
                    failure_dicts,
                )
            )
            continue

        exception = _build_exception(
            prev, cur, canonical_roles, prev_matches, next_matches, clean_status
        )
        added.append(exception)
        resolved_pairs.append([str(prev.id), str(cur.id)])

    if added:
        extras = out_draft.get("extras")
        if not isinstance(extras, dict):
            extras = {}
            out_draft["extras"] = extras
        current = extras.get(EXCEPTIONS_KEY)
        existing_copy = copy.deepcopy(current) if isinstance(current, list) else []
        extras[EXCEPTIONS_KEY] = existing_copy + copy.deepcopy(added)

    quality_guard = _quality_guard_summary(out_draft)
    unresolved_reason = (
        "；".join(item["unresolved_reason"] for item in unresolved)
        if unresolved
        else None
    )
    return {
        "schema": RESOLVER_SCHEMA,
        "ok": True,
        "status": clean_status,
        "changed": bool(added),
        "draft": out_draft,
        "added": copy.deepcopy(added),
        "added_exceptions": copy.deepcopy(added),
        "resolved_pairs": resolved_pairs,
        "existing_pairs": existing_pairs,
        "unresolved": unresolved,
        "unresolved_reason": unresolved_reason,
        "candidates": candidates,
        "quality_guard": quality_guard,
    }


__all__ = [
    "RESOLVER_SCHEMA",
    "DEFAULT_STATUS",
    "CODE_EXISTING_CLAIM_PRESERVED",
    "CODE_EXISTING_EXCEPTIONS_INVALID",
    "CODE_ACTIVITY_REF_UNRESOLVED",
    "CODE_ROLE_REFS_UNRESOLVED",
    "CODE_ACTIVITY_ROLE_TEXT_MISSING",
    "CODE_ROLE_TEXT_MISMATCH",
    "CODE_ROLE_SET_MISMATCH",
    "CODE_EVIDENCE_NOT_FOUND",
    "resolve_sod_exceptions",
]
