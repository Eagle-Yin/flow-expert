"""Single source of truth for process activity codes.

User-confirmed rule (2026-12-20, 2026-12-22): business activity codes are
the two-digit numbers 01..99 on every artifact (model, document tables,
support sheets, scene sheet and flowchart).  Legacy ``A01``/``T-A01``/
``001`` spellings are accepted only as input aliases and migrated to the
canonical two-digit form; they must never be emitted as activity codes.
"""
from __future__ import annotations

import re
import unicodedata

ACTIVITY_CODE_RE = re.compile(r"^(0[1-9]|[1-9][0-9])$")
_LEGACY_RE = re.compile(
    r"^(?:(?:T|ACT)[-_ ]?)?(?:A[-_ ]?)?0*([1-9][0-9]?)$",
    re.IGNORECASE,
)


class InvalidActivityCode(ValueError):
    """Raised when a value cannot be a valid 01..99 activity code."""


def is_canonical_activity_code(value: object) -> bool:
    return isinstance(value, str) and bool(ACTIVITY_CODE_RE.fullmatch(value))


def normalize_activity_code(value: object, *, allow_legacy: bool = True) -> str:
    """Return the canonical two-digit activity code or raise InvalidActivityCode."""
    raw = unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()
    if ACTIVITY_CODE_RE.fullmatch(raw):
        return raw
    if allow_legacy:
        m = _LEGACY_RE.fullmatch(raw)
        if m:
            return f"{int(m.group(1)):02d}"
    raise InvalidActivityCode(
        f"活动编号必须为两位数字01–99（不使用A前缀/三位数）：{value!r}"
    )


def canonicalize_activity_code_or_keep(value: object) -> str:
    """Migrate recognised legacy spellings; return other strings unchanged.

    Used at legacy model boundaries so unrelated synthetic identifiers keep
    their historical behaviour; strict validation is available via
    :func:`validate_activity_code`.
    """
    try:
        return normalize_activity_code(value)
    except InvalidActivityCode:
        return str(value if value is not None else "").strip()


def validate_activity_code(value: object) -> None:
    normalize_activity_code(value, allow_legacy=False)


_L6_FROM_CODE_RE = re.compile(
    r"^(?:T[-_]?)?(?:A[-_]?)?0*([1-9][0-9]?)(?:[-_ ]\d{1,2})?$",
    re.IGNORECASE,
)


def infer_l5_code_from_l6_code(code: object) -> str:
    """Infer the owning canonical L5 code from a legacy/canonical L6 code.

    Accepted shapes include ``01-01``, ``001-01``, ``T-A01``, ``T-01`` and
    ``L6-001-02``.  Returns ``""`` when no canonical L5 code can be inferred;
    callers must not fabricate an owning activity in that case.
    """
    raw = unicodedata.normalize("NFKC", str(code if code is not None else "")).strip()
    if not raw:
        return ""
    raw = re.sub(r"^L6[-_ ]*", "", raw, flags=re.IGNORECASE)
    m = _L6_FROM_CODE_RE.fullmatch(raw)
    if not m:
        return ""
    try:
        return normalize_activity_code(m.group(1))
    except InvalidActivityCode:
        return ""


def _normalize_model_l6_tasks(model: object, acts: list[object], mapping: dict[str, str]) -> None:
    """Rewrite L6 codes as pure numeric ``{L5code}-{NN}`` hierarchy.

    L6 tasks are grouped by their owning L5 activity (resolved from l5_ref,
    then l5_name, then a legacy/canonical L6 code prefix).  Ordering is by the
    owning activity's position in the model, then the task's original
    order/seq; order numbers restart at 01 inside every L5.  Tasks whose L5
    cannot be resolved are preserved unchanged (never given a fabricated
    code) and appended after the resolved tasks for validation to report.
    """
    tasks = list(getattr(model, "l6_tasks", None) or [])
    if not tasks:
        return

    acts_by_id: dict[str, object] = {}
    acts_by_code: dict[str, object] = {}
    acts_by_alias: dict[str, object] = {}
    act_rank: dict[int, int] = {}

    def _register_aliases(act: object, raw_code: str, canonical: str) -> None:
        keys = [raw_code]
        try:
            keys.append(normalize_activity_code(raw_code))
        except InvalidActivityCode:
            pass
        keys.append(canonical)
        for alias in getattr(act, "aliases", None) or []:
            a = str(alias or "").strip()
            if not a:
                continue
            keys.extend([a, a.casefold()])
            try:
                keys.append(normalize_activity_code(a))
            except InvalidActivityCode:
                pass
        for key in keys:
            if key:
                acts_by_alias.setdefault(str(key), act)
                acts_by_alias.setdefault(str(key).casefold(), act)

    for idx, act in enumerate(acts):
        act_rank[id(act)] = idx
        aid = str(getattr(act, "id", "") or "").strip()
        code = str(getattr(act, "code", "") or "").strip()
        if aid:
            acts_by_id[aid] = act
        if code:
            acts_by_code[code] = act
        # raw old activity code -> canonical code, for legacy l5_ref values
        for old, new in mapping.items():
            if new == code:
                _register_aliases(act, old, code)
        _register_aliases(act, code, code)

    def _resolve_activity(task: object) -> object | None:
        ref = str(getattr(task, "l5_ref", "") or "").strip()
        if ref:
            act = acts_by_id.get(ref) or acts_by_code.get(ref) or acts_by_alias.get(ref)
            if act is None:
                act = acts_by_alias.get(ref.casefold())
            if act is None:
                try:
                    act = acts_by_code.get(normalize_activity_code(ref))
                except InvalidActivityCode:
                    act = None
            if act is None:
                inferred = infer_l5_code_from_l6_code(ref)
                if inferred:
                    act = acts_by_code.get(inferred)
            if act is not None:
                return act
        name = unicodedata.normalize("NFKC", str(getattr(task, "l5_name", "") or "")).strip()
        if name:
            matches = [a for a in acts if str(getattr(a, "name", "") or "").strip() == name]
            if len(matches) == 1:
                return matches[0]
            titled = [
                a for a in acts
                if f"{getattr(a, 'code', '')} {getattr(a, 'name', '')}".strip() == name
            ]
            if len(titled) == 1:
                return titled[0]
        inferred = infer_l5_code_from_l6_code(getattr(task, "code", ""))
        if inferred:
            act = acts_by_code.get(inferred)
            if act is None:
                act = acts_by_alias.get(inferred)
            if act is not None:
                return act
        return None

    resolved: list[tuple[int, float, int, object]] = []
    unresolved: list[tuple[int, object]] = []
    for idx, task in enumerate(tasks):
        act = _resolve_activity(task)
        if act is None:
            unresolved.append((idx, task))
            continue
        # Bind the task to its resolved activity so downstream projection and
        # validation share one canonical reference.
        ref_value = str(getattr(act, "id", "") or "").strip() or str(getattr(act, "code", "") or "")
        if ref_value:
            task.l5_ref = ref_value
        raw_seq = getattr(task, "seq", 0)
        try:
            seq_rank = float(raw_seq) if raw_seq is not None else 0.0
        except (TypeError, ValueError):
            seq_rank = 0.0
        if seq_rank <= 0:
            seq_rank = float(idx + 1)
        resolved.append((act_rank[id(act)], seq_rank, idx, task))

    resolved.sort(key=lambda item: (item[0], item[1], item[2]))
    counts: dict[int, int] = {}
    code_map: dict[str, str] = {}
    ordered: list[object] = []
    for rank, _seq, _idx, task in resolved:
        counts[rank] = counts.get(rank, 0) + 1
        old_code = str(getattr(task, "code", "") or "").strip()
        new_code = f"{getattr(acts[rank], 'code', '')}-{counts[rank]:02d}"
        if old_code and old_code != new_code:
            if old_code in code_map and code_map[old_code] != new_code:
                code_map[old_code] = ""
            else:
                code_map[old_code] = new_code
            aliases = getattr(task, "aliases", None)
            if aliases is None:
                aliases = []
                task.aliases = aliases
            if old_code not in aliases:
                aliases.append(old_code)
        task.code = new_code
        ordered.append(task)
    ordered.extend(task for _idx, task in unresolved)
    for i, task in enumerate(ordered):
        task.seq = i + 1
    model.l6_tasks = ordered

    # Keep business-rule references valid when a legacy model referenced an L6
    # by code rather than by id.  Ambiguous legacy collisions are left alone.
    task_ids = {str(getattr(t, "id", "") or "") for t in ordered}
    if code_map:
        for rule in getattr(model, "business_rules", None) or []:
            ref = str(getattr(rule, "owning_l6_ref", "") or "")
            if ref and ref not in task_ids and ref in code_map and code_map[ref]:
                rule.owning_l6_ref = code_map[ref]


def normalize_model_activity_codes(model: object) -> object:
    """Canonicalise every activity code on a FlowModel before authoring.

    Keeps legacy model fixtures accepted at the core boundary, while every
    official author/apply artifact is emitted with 01..99 codes.  References
    are by activity id; denormalised scene-column titles, L6 prefixes and
    explicit code mentions in descriptions are migrated together.
    """
    # Canonical policy flag: official authoring treats 2+ roles on one
    # activity as a collaborative (dashed-group) activity exempt from the
    # consecutive same-role prohibition.
    extras = getattr(model, "extras", None)
    if isinstance(extras, dict):
        extras["collaboration_role_sets_exempt"] = True
    acts = list(getattr(model, "activities", None) or [])
    mapping: dict[str, str] = {}
    for act in acts:
        old = str(getattr(act, "code", "") or "").strip()
        new = normalize_activity_code(old)
        if old != new:
            mapping[old] = new
        act.code = new
    # L6 codes are always normalised, even when every activity code was already
    # canonical (the legacy early-return used to skip L6 migration entirely).
    _normalize_model_l6_tasks(model, acts, mapping)
    if not mapping:
        return model
    for col in getattr(model, "scene_columns", None) or []:
        act = next((a for a in acts if a.id == getattr(col, "activity_ref", "")), None)
        if act is not None:
            col.title = f"{act.code} {act.name}"
    node_id_map: dict[str, str] = {}
    for node in getattr(model, "flow_nodes", None) or []:
        ref = str(getattr(node, "activity_ref", "") or "")
        if ref in mapping:
            node.activity_ref = mapping[ref]
        old_nid = str(getattr(node, "node_id", "") or "")
        if old_nid in mapping:
            node_id_map[old_nid] = mapping[old_nid]
            node.node_id = mapping[old_nid]
        if str(getattr(node, "id", "") or "") in mapping:
            node.id = mapping[str(node.id)]
    for edge in getattr(model, "flow_edges", None) or []:
        for attr in ("source_node_id", "target_node_id"):
            val = str(getattr(edge, attr, "") or "")
            if val in node_id_map:
                setattr(edge, attr, node_id_map[val])
    def _migrate_text(text: str) -> str:
        out = text
        for old, new in mapping.items():
            out = re.sub(rf"(?<![A-Za-z0-9]){re.escape(old)}(?![0-9])", new, out)
        return out
    for act in acts:
        if act.description:
            act.description = _migrate_text(act.description)
    return model
