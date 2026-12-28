"""Deterministic review facts, chapter extraction and comment planning.

The Flow Expert core is a pure-tool package: this module never calls a model
and has no model-review port.  It provides:

1. Chapter extraction: ``extract_sections(blocks, config)`` turns document
   blocks into ordered ``Section`` objects (configurable filters, no hardcoded
   chapter names/counts).
2. Deterministic rule facts: ``QualityGuard``/``GuardReport``/rule findings
   are associated to chapters as ``RuleFinding`` entries through
   ``associate_rule_findings`` and ``ReviewService.rule_findings``.
3. Comment plan and facts: ``plan_comments`` (idempotent dedupe, at most one
   active comment per chapter, human confirmation required for finalize) and
   ``qa_facts`` (real active counts, coverage/missing/failed chapters and
   rating summary for the reply's third section).
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field as dc_field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .model import FlowModel, canonical_json, sha256_hex
from .policy import GuardPolicy
from .quality_guard import QualityGuard
from .quality_standard import (
    STRUCTURED_SECTIONS,
    quality_provenance,
)
from .rules import GuardReport, Violation

RATING_ENUM: tuple[str, ...] = ("高", "中", "低")
_CONFIRMATION_GUARD_POLICY = Path(__file__).resolve().with_name("policies") / "confirmation_identity.json"


@lru_cache(maxsize=1)
def _confirmation_model_families() -> frozenset[str]:
    """Load the provider-neutral family-name lexicon from external policy data.

    Missing or malformed policy data fails closed: finalization cannot accept a
    confirmation when the guard's vocabulary is unavailable.
    """
    try:
        data = json.loads(_CONFIRMATION_GUARD_POLICY.read_text(encoding="utf-8"))
        if data.get("schema") != "flow-expert.confirmation-identity-guard/1.0":
            raise ValueError("unexpected schema")
        families = data.get("model_family_tokens")
        if not isinstance(families, list) or not families:
            raise ValueError("model_family_tokens must be a non-empty list")
        cleaned = frozenset(
            unicodedata.normalize("NFKC", str(token)).casefold().strip()
            for token in families
            if isinstance(token, str) and token.strip()
        )
        if not cleaned or not all(re.fullmatch(r"[a-z]+", token) for token in cleaned):
            raise ValueError("model_family_tokens must contain plain ASCII family names")
        return cleaned
    except Exception as exc:
        raise ReviewPlanError("confirmation_identity_guard_unavailable") from exc


class ReviewError(ValueError):
    """Base error for review planning/extraction."""


class SectionExtractionError(ReviewError):
    """Malformed blocks or duplicate chapter keys."""


class ReviewPlanError(ReviewError):
    """Invalid review/thread input or impossible plan."""


# ===========================================================================
# 1. Chapter/section model
# ===========================================================================

@dataclass(frozen=True)
class SectionExtractConfig:
    """Configurable extraction/filter policy (no chapter names hardcoded)."""

    heading_level: int = 1
    exclude_title_patterns: tuple[str, ...] = (r"^\s*目\s*录\s*$", r"^\s*封\s*面\s*$")
    include_title_patterns: tuple[str, ...] = ()
    exclude_block_ids: tuple[str, ...] = ()
    keep_empty: bool = True
    include_subheadings_in_text: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.heading_level, bool) or not isinstance(self.heading_level, int) or not (1 <= self.heading_level <= 9):
            raise SectionExtractionError("heading_level 必须为 1..9 的整数")
        for pat in tuple(self.exclude_title_patterns) + tuple(self.include_title_patterns):
            re.compile(pat)


@dataclass(frozen=True)
class Section:
    chapter_key: str
    title: str
    block_id: str
    text: str
    order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "chapter_key": self.chapter_key,
            "title": self.title,
            "block_id": self.block_id,
            "text": self.text,
            "order": self.order,
        }


_TXT_KEYS = (
    "text", "page", "heading1", "heading2", "heading3", "heading4", "heading5",
    "heading6", "heading7", "heading8", "heading9", "bullet", "ordered",
    "quote", "code", "todo", "callout",
)


def _elements_text(v: Any) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, Mapping):
        els = v.get("elements")
        if isinstance(els, list):
            parts: list[str] = []
            for e in els:
                if not isinstance(e, Mapping):
                    continue
                tr = e.get("text_run")
                if isinstance(tr, Mapping) and isinstance(tr.get("content"), str):
                    parts.append(tr["content"])
                eq = e.get("equation")
                if isinstance(eq, Mapping) and isinstance(eq.get("content"), str):
                    parts.append(eq["content"])
            return "".join(parts)
    return ""


def _block_text(block: Mapping[str, Any]) -> str:
    for k in _TXT_KEYS:
        if k in block:
            txt = _elements_text(block.get(k))
            if txt:
                return txt
    # lightweight block might carry "text" only, handled above; fall back to any headingN
    for k in _TXT_KEYS:
        if k in block:
            return _elements_text(block.get(k))
    return ""


def _heading_level(block: Mapping[str, Any]) -> int | None:
    lvl = block.get("heading_level", block.get("level"))
    if isinstance(lvl, int) and not isinstance(lvl, bool) and 1 <= lvl <= 9:
        return lvl
    if isinstance(lvl, str) and lvl.strip().isdigit() and 1 <= int(lvl.strip()) <= 9:
        return int(lvl.strip())
    for i in range(1, 10):
        if isinstance(block.get(f"heading{i}"), Mapping):
            return i
    bt = block.get("block_type")
    if isinstance(bt, bool):
        return None
    if isinstance(bt, int):
        if 3 <= bt <= 11:  # Feishu heading1..heading9
            return bt - 2
        return None
    if isinstance(bt, str):
        s = bt.strip().lower()
        m = re.fullmatch(r"(?:heading|h)[-_ ]?([1-9])", s)
        if m:
            return int(m.group(1))
        if s in ("heading", "title"):
            return 1
        if s in ("paragraph", "text", "body", "bullet", "table", "cell"):
            return None
    return None


def _child_refs(block: Mapping[str, Any]) -> list[Any]:
    refs: list[Any] = []
    ch = block.get("children")
    if isinstance(ch, (list, tuple)):
        refs.extend(ch)
    bt = block.get("block_type")
    table = block.get("table")
    if (bt == 31 or bt == "table") and isinstance(table, Mapping):
        cells = table.get("cells")
        if isinstance(cells, (list, tuple)):
            refs.extend(cells)
    if (bt == 31 or bt == "table") and isinstance(block.get("cells"), (list, tuple)):
        refs.extend(block["cells"])
    return refs


def _flatten_events(items: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    by_id: dict[str, Mapping[str, Any]] = {}
    for b in items:
        bid = b.get("block_id")
        if isinstance(bid, str) and bid:
            if bid in by_id and by_id[bid] is not b:
                raise SectionExtractionError(f"blocks 中存在重复 block_id：{bid}")
            by_id[bid] = b
    referenced: set[str] = set()
    for b in items:
        for ref in _child_refs(b):
            if isinstance(ref, str) and ref:
                referenced.add(ref)
    roots = [b for b in items if not (isinstance(b.get("block_id"), str) and b["block_id"] in referenced)]
    if not roots:
        roots = list(items)
    events: list[Mapping[str, Any]] = []
    visited: set[int] = set()
    visiting: set[int] = set()

    def walk(b: Mapping[str, Any]) -> None:
        oid = id(b)
        if oid in visited or oid in visiting:
            return
        visiting.add(oid)
        visited.add(oid)
        events.append(b)
        for ref in _child_refs(b):
            if isinstance(ref, Mapping):
                walk(ref)
            elif isinstance(ref, str):
                child = by_id.get(ref)
                if child is not None:
                    walk(child)
        visiting.discard(oid)

    for r in roots:
        walk(r)
    # include orphans not reachable from roots (defensive, preserves list order)
    for b in items:
        if id(b) not in visited:
            walk(b)
    return events


def extract_sections(
    blocks: Any,
    config: SectionExtractConfig | Mapping[str, Any] | None = None,
    **overrides: Any,
) -> list[Section]:
    """Extract ordered level-1 heading sections from docx blocks.

    ``blocks`` may be:
    * a Feishu docx flat block list ``[{block_id, block_type, heading1|heading2|text|…,
      children|table.cells|parent_id}]`` or ``{"items": [...]}`` API response;
    * a lightweight nested tree ``[{block_id, block_type, heading_level, text, children}]``
      where ``children`` holds nested dict blocks or block_ids, or a single root dict.

    Only headings at ``config.heading_level`` (default 1) open a chapter.  Sub-headings
    (level > target) and all other blocks contribute text to the current chapter.
    Blocks before the first selected heading (cover/page/TOC) are ignored.  Filtering
    is configurable (``exclude_title_patterns`` / ``include_title_patterns`` /
    ``exclude_block_ids``); nothing about process chapter names or counts is hardcoded.
    """
    if config is None:
        cfg = SectionExtractConfig(**overrides)
    elif isinstance(config, Mapping):
        merged = dict(config)
        merged.update(overrides)
        cfg = SectionExtractConfig(**merged)
    elif isinstance(config, SectionExtractConfig):
        cfg = replace(config, **overrides) if overrides else config
    else:
        raise SectionExtractionError("config 必须为 SectionExtractConfig 或映射")

    if isinstance(blocks, Mapping):
        if "items" in blocks and isinstance(blocks["items"], (list, tuple)):
            raw_items = list(blocks["items"])
        else:
            raw_items = [blocks]
    elif isinstance(blocks, (list, tuple)):
        raw_items = list(blocks)
    else:
        raise SectionExtractionError("blocks 必须为列表或单个根对象")
    items = [b for b in raw_items if isinstance(b, Mapping)]
    if not items:
        return []

    events = _flatten_events(items)
    sections: list[Section] = []
    current: dict[str, Any] | None = None
    parts: list[str] = []
    keys_seen: set[str] = set()

    def flush() -> None:
        nonlocal current, parts
        if current is None:
            return
        text = "\n".join(parts).strip()
        if cfg.keep_empty or text:
            title = current["title"]
            if not cfg.keep_empty and not text:
                pass
            else:
                sections.append(Section(
                    chapter_key=current["chapter_key"],
                    title=title,
                    block_id=current["block_id"],
                    text=text,
                    order=len(sections),
                ))
        current = None
        parts = []

    for ev in events:
        lvl = _heading_level(ev)
        if lvl == cfg.heading_level:
            flush()
            title = _block_text(ev).strip()
            if not title:
                continue
            bid = str(ev.get("block_id") or "").strip()
            raw_key = str(ev.get("chapter_key") or ev.get("key") or bid or f"s{len(sections) + 1}").strip()
            if not raw_key:
                raw_key = f"s{len(sections) + 1}"
            if raw_key in keys_seen:
                raise SectionExtractionError(f"重复的章节键 chapter_key：{raw_key}")
            if bid and bid in cfg.exclude_block_ids:
                continue
            if any(re.search(p, title) for p in cfg.exclude_title_patterns):
                continue
            if cfg.include_title_patterns and not any(re.search(p, title) for p in cfg.include_title_patterns):
                continue
            keys_seen.add(raw_key)
            current = {"chapter_key": raw_key, "title": title, "block_id": bid or raw_key}
            parts = []
        elif lvl is not None and lvl > cfg.heading_level:
            if current is not None and cfg.include_subheadings_in_text:
                txt = _block_text(ev).strip()
                if txt:
                    parts.append(txt)
        elif lvl is not None and lvl < cfg.heading_level:
            # heading above target level does not open a chapter; ignore its own text
            continue
        else:
            if current is not None:
                txt = _block_text(ev).strip()
                if txt:
                    parts.append(txt)
    flush()
    return sections


# Alias matching the older MVP naming
extract_chapters = extract_sections


def _as_sections(sections: Any) -> list[Section]:
    if isinstance(sections, Mapping):
        sections = [sections]
    if hasattr(sections, "sections") and not isinstance(sections, (str, bytes, Mapping, list, tuple)):
        sections = sections.sections
    out: list[Section] = []
    for i, s in enumerate(list(sections or [])):
        if isinstance(s, Section):
            out.append(s)
        elif isinstance(s, Mapping):
            key = str(s.get("chapter_key") or s.get("block_id") or f"s{i + 1}")
            title = str(s.get("title") or s.get("chapter") or "").strip()
            out.append(Section(
                chapter_key=key, title=title,
                block_id=str(s.get("block_id") or key),
                text=str(s.get("text") or ""),
                order=int(s.get("order", i)),
            ))
        else:
            raise ReviewError(f"sections[{i}] 必须为 Section 或映射")
    return out


# ===========================================================================
# 2. Rule layer
# ===========================================================================

@dataclass(frozen=True)
class RuleFinding:
    rule_id: str
    message: str
    severity: str = "error"
    object_type: str = ""
    object_code: str = ""
    field: str = ""
    chapter: str | None = None
    detail: dict[str, Any] = dc_field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "message": self.message,
            "severity": self.severity,
            "object_type": self.object_type,
            "object_code": self.object_code,
            "field": self.field,
            "chapter": self.chapter,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class RuleLayerResult:
    by_chapter: dict[str, tuple[RuleFinding, ...]]
    unmapped: tuple[RuleFinding, ...]
    checked: bool = True
    total: int = 0
    source: str = ""

    def for_chapter(self, chapter_key: str) -> tuple[RuleFinding, ...]:
        return self.by_chapter.get(chapter_key, ())

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "total": self.total,
            "source": self.source,
            "by_chapter": {k: [f.to_dict() for f in v] for k, v in self.by_chapter.items()},
            "unmapped": [f.to_dict() for f in self.unmapped],
        }


def normalize_finding(item: Any) -> RuleFinding:
    if isinstance(item, RuleFinding):
        return item
    if isinstance(item, Violation):
        return RuleFinding(
            rule_id=item.rule_id, message=item.message, severity=item.severity,
            object_type=item.object_type, object_code=item.object_code,
            field=item.field, chapter=None, detail=dict(item.detail or {}),
        )
    if isinstance(item, Mapping):
        rid = str(item.get("rule_id") or item.get("rule") or item.get("id") or "").strip()
        msg = str(item.get("message") or item.get("msg") or "").strip()
        if not rid or not msg:
            raise ReviewError("规则发现缺少 rule_id 或 message")
        chapter = item.get("chapter") or item.get("chapter_key") or item.get("chapter_title")
        detail = item.get("detail") if isinstance(item.get("detail"), Mapping) else {}
        return RuleFinding(
            rule_id=rid, message=msg, severity=str(item.get("severity") or "error"),
            object_type=str(item.get("object_type") or ""),
            object_code=str(item.get("object_code") or item.get("object_id") or ""),
            field=str(item.get("field") or ""),
            chapter=str(chapter) if chapter is not None else None,
            detail=dict(detail),
        )
    raise ReviewError(f"无法识别的规则发现：{type(item).__name__}")


def _resolve_section_refs(ref: Any, sections: list[Section]) -> list[Section]:
    if ref is None:
        return []
    if isinstance(ref, (str, Section)):
        refs = [ref]
    elif isinstance(ref, (list, tuple, set)):
        refs = list(ref)
    else:
        return []
    out: list[Section] = []
    for r in refs:
        if isinstance(r, Section):
            out.append(r)
            continue
        s = str(r).strip()
        if not s:
            continue
        if s in ("*", "all", "全部", "所有章节"):
            for sec in sections:
                if sec not in out:
                    out.append(sec)
            continue
        for sec in sections:
            if s == sec.chapter_key or s == sec.title.strip():
                if sec not in out:
                    out.append(sec)
    return out


def associate_rule_findings(
    findings: Any,
    sections: Sequence[Section] | Sequence[Mapping[str, Any]],
    mapping: Mapping[str, Any] | Callable[[RuleFinding, list[Section]], Any] | None = None,
    *,
    source: str = "",
) -> RuleLayerResult:
    """Associate deterministic rule findings with chapters.

    Association order per finding:
    1. explicit ``chapter`` / ``chapter_key`` / ``chapter_title`` on the finding;
    2. ``mapping`` callable ``(finding, sections) -> chapter refs`` or mapping whose
       keys are tried in order: ``rule_id:object_type``, ``rule_id:field``, ``rule_id``,
       ``object_type.field``, ``object_type``, ``field``, ``*`` (value may be a chapter
       key/title, a list/tuple, or ``"*"`` for all chapters);
    3. otherwise the finding is kept in ``unmapped`` (never silently dropped).
    """
    secs = _as_sections(sections)
    if findings is None:
        raw: list[Any] = []
    elif isinstance(findings, GuardReport):
        raw = list(findings.violations)
    elif isinstance(findings, (Violation, RuleFinding, Mapping)):
        raw = [findings]
    else:
        raw = list(findings)
    normalized = [normalize_finding(x) for x in raw]

    by_chapter: dict[str, list[RuleFinding]] = {s.chapter_key: [] for s in secs}
    unmapped: list[RuleFinding] = []
    for f in normalized:
        matched: list[Section] = []
        if f.chapter:
            matched = _resolve_section_refs(f.chapter, secs)
        if not matched and mapping is not None:
            ref: Any = None
            if callable(mapping):
                ref = mapping(f, secs)
            elif isinstance(mapping, Mapping):
                keys = [
                    f"{f.rule_id}:{f.object_type}",
                    f"{f.rule_id}:{f.field}",
                    f.rule_id,
                    f"{f.object_type}.{f.field}",
                    f.object_type,
                    f.field,
                    "*",
                ]
                for key in keys:
                    if key and key in mapping:
                        ref = mapping[key]
                        break
            matched = _resolve_section_refs(ref, secs)
        if matched:
            for sec in matched:
                by_chapter.setdefault(sec.chapter_key, []).append(replace(f, chapter=sec.chapter_key))
        else:
            unmapped.append(f)
    by = {s.chapter_key: tuple(by_chapter.get(s.chapter_key, ())) for s in secs}
    total = sum(len(v) for v in by.values())
    return RuleLayerResult(by_chapter=by, unmapped=tuple(unmapped), checked=True, total=total, source=source)


# ===========================================================================
# 3. LLM candidate layer + ReviewService
# ===========================================================================

# R-CONTENT-003 (ISS-028 / FS-041): 7.2「制度支撑」子节固定留空，
# 不校验、不提示、不索要、不编造、不进待澄清/advisory。这里做三层防护：
# 1) 送模型的章节文本先剥离 7.2 子节；2) prompt 明示范围约束；3) 模型输出
# 再经确定性过滤器去掉涉及 7.2/制度支撑的短句（仅剩此类内容时给规则化兜底）。
EXCLUDED_SECTION_RE = re.compile(
    r"^\s*(?:7\s*[\.、．]\s*2(?:\s|$|[：:.、])|制度支撑(?:文件)?\s*(?:[：:]|$))"
)
_EXCLUDED_TOPIC_RE = re.compile(
    r"(?:7\s*[\.、．]\s*2|制度支撑|制度文件|补充[^，。；;]{0,16}制度)"
)
_EXCLUDED_NEXT_SECTION_RE = re.compile(
    r"^\s*(?:7\s*[\.、．]\s*1|8\s*[\.、．、]|[一二三四五六七八九十]+\s*[、\.．])"
)
_CLAUSE_SPLIT_RE = re.compile(r"([，,；;。！!？?])")
EXCLUDED_TOPIC_FALLBACK_EVALUATION = (
    "本章可核对的支撑信息不完整，缺少具体文件名称、版本号及维护责任人，可追溯性不足"
)
EXCLUDED_TOPIC_FALLBACK_SUGGESTION = (
    "建议补充所提供支撑文件或表格的名称、版本号、生效日期及维护责任人，便于业务核对与追溯"
)
REVIEW_SCOPE_CONSTRAINT = (
    "【范围约束·必须遵守】不评价、不提及、不校验、不索要 7.2 制度支撑文件（包括其是否为空、缺失或需补充），"
    "输出中不得出现「7.2」「制度支撑」「请补充制度支撑文件」等字样；若本章为支撑文件，仅评价 7.1 中已给出的"
    "流程支撑表链接或文件名称、版本、责任人等可核对信息，不得要求补充制度文件。\n"
    "【重点识别】关键控制被弱化或删减（例如删除「异常情形暂停并升级」、把「不得执行」改为「可先执行后补批」等"
    "控制语义缺失或反转）须判「高」并明确指出被弱化的具体控制点；业务定义若用空话替代目的价值、缺少流程本质/内涵或"
    "本流程差异化专业描述、或把边界与适用混入业务场景，须明确指出；不强制属加种差等固定句式；不得编造制度、法规或外部依据。\n"
    "【引用段规范·强制】3.1 场景清单与 7.1 支撑文件引用段按产品规范只保留在线链接（无概述句、不重复展示表格/清单），这是完全合规的；"
    "不得声称场景清单/支撑文件“仅给出标题”“缺少实质内容”“无法判断”“无法核对”，不得要求补充名称/版本/责任人表、概述句、重复清单或在线展示表格；"
    "同时系统实测已确认存在的"
    "内嵌图片/流程图，不得称其缺失或仅有标题（以【系统实测事实】为准）。\n"
)


def strip_excluded_sections(text: str) -> str:
    """Remove the 7.2 制度支撑 subsection from chapter text before QA (R-CONTENT-003)."""
    lines = str(text or "").splitlines()
    out: list[str] = []
    skipping = False
    for line in lines:
        s = line.strip()
        if skipping and _EXCLUDED_NEXT_SECTION_RE.match(s):
            skipping = False
        if EXCLUDED_SECTION_RE.match(s):
            skipping = True
            continue
        if not skipping:
            out.append(line)
    return "\n".join(out).strip()


def sanitize_excluded_topics(text: str) -> tuple[str, bool]:
    """Drop clauses that mention 7.2 / 制度支撑 from model QA text.

    Returns (cleaned_text, was_modified). Never raises; deterministic.
    """
    raw = str(text or "").strip()
    if not raw or not _EXCLUDED_TOPIC_RE.search(raw):
        return raw, False
    sentences = re.split(r"(?<=[。！？!?；;])", raw)
    kept_sentences: list[str] = []
    for sent in sentences:
        if not sent.strip():
            continue
        parts = _CLAUSE_SPLIT_RE.split(sent)
        buf: list[str] = []
        i = 0
        while i < len(parts):
            clause = parts[i]
            delim = parts[i + 1] if i + 1 < len(parts) else ""
            if not _EXCLUDED_TOPIC_RE.search(clause):
                buf.append(clause + delim)
            i += 2
        cleaned = "".join(buf)
        cleaned = re.sub(r"^[，,；;、\s]+", "", cleaned)
        cleaned = re.sub(r"([，,；;])\s*(?=[，,；;。！？!?]|$)", "", cleaned)
        cleaned = re.sub(r"^(?:并且|并|同时|且|以及|及|另外|此外)[，,]?\s*", "", cleaned)
        if cleaned.strip("，,；;。！？!? \t"):
            kept_sentences.append(cleaned)
    out = "".join(kept_sentences).strip()
    out = re.sub(r"[，,；;]{2,}", "，", out)
    out = re.sub(r"[，,；;]\s*$", "", out)
    out = re.sub(r"^[，,；;。！？!? \t]+", "", out)
    if out and out[-1] not in "。！？!?":
        out += "。"
    return out, True


def _rule_note(findings: Sequence[RuleFinding], max_items: int = 3) -> str:
    n = len(findings)
    if n == 0:
        return "规则检查未发现结构问题"
    shown = list(findings)[:max(1, max_items)]
    parts = []
    for f in shown:
        msg = f.message.strip().rstrip("。；;")
        parts.append(f"{f.rule_id}：{msg}")
    note = f"规则检查发现{n}项问题，其中{'；'.join(parts)}"
    if n > len(shown):
        note += f"等共{n}项"
    return note


def _count_findings(text: str) -> int:
    """Count numbered/bulleted finding items (1. / 2. / ① / 一、 or lines)."""
    t = str(text or "").strip()
    if not t:
        return 0
    nums = re.findall(r"(?:^|[\s；;。\n])(?:[1-9]\s*[\.、．)）]|[①-⑨]|[一二三四五六七八九]\s*、)", t)
    if nums:
        return len(nums)
    lines = [ln for ln in t.splitlines() if ln.strip()]
    return len(lines) if len(lines) > 1 else 1


_RULE_CODE_PARENS_RE = re.compile(r"[（(][^（）()]*(?:Q|R)-[A-Z0-9][A-Z0-9-]*[^（）()]*[）)]")
_RULE_CODE_RE = re.compile(r"(?:依据|根据|按照|满足|符合)?\s*(?:Q|R)-[A-Z0-9]+(?:-[A-Z0-9]+)*(?:\s*[、,，/和与]\s*(?:Q|R)-[A-Z0-9]+(?:-[A-Z0-9]+)*)*")
_LINK_FALSE_CLAIM_RE = re.compile(
    r"(?:仅|只)(?:给出|提供|有|显示|列出).{0,18}(?:标题|标题式表述|链接?式)|"
    r"未(?:提供|给出|说明|展示|展示出).{0,18}(?:实质内容|具体内容|在线链接|链接|内容|清单|矩阵|场景要素)|"
    r"(?:缺少|缺失).{0,16}(?:可核对|实质信息|实质内容|在线链接|链接|内容|清单)|"
    r"无法(?:判断|核对)|未展示|未体现.{0,10}矩阵|"
    r"(?:建议|应|需).{0,22}(?:补充|列出|展示|明确).{0,22}(?:场景清单|场景要素|活动覆盖矩阵|支撑文件|三张表|BI清单)|"
    r"(?:在|于|对)?\s*(?:场景清单|支撑文件|3\.1|7\.1)[^。；;]{0,30}(?:补充|列出|展示|明确|添加|给出)|"
    r"(?:补充|列出|展示|明确|添加)[^。；;]{0,24}(?:场景清单|场景要素|活动覆盖矩阵|活动打勾矩阵|支撑文件|三张表|BI清单|L6任务清单)"
)


def _concise_user_review(text: str, chapter_title: str, *, is_suggestion: bool = False) -> str:
    """Round30 user-facing review normalizer.

    * drops Q-*/R-* internal codes and '依据 Q-…' citations;
    * removes deterministic hallucinations that the compliant 3.1/7.1 link-only
      references '仅给出标题/缺少内容/无法判断' (product facts say links + image exist);
    * compliant prose (no improvement marker) becomes a short conclusion;
    * caps long prose near 100 Chinese chars without padding short conclusions.
    """
    s = str(text or "").strip()
    if not s:
        return ""
    s = _RULE_CODE_PARENS_RE.sub("", s)
    s = _RULE_CODE_RE.sub("", s)
    s = re.sub(r"(?:依据|根据|按照)\s*[《「“\"']?", r"", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ，,；;。")
    if any(k in str(chapter_title or "") for k in ("业务流程设计", "支撑文件")) or True:
        _sents = re.split(r"(?<=[。！？!?；;])", s)
        _kept = [x for x in _sents if not _LINK_FALSE_CLAIM_RE.search(x)]
        s = "".join(_kept).strip()
    s = re.sub(r"^[，,；;、。\s]+", "", s).strip()
    if not s:
        return "本章符合流程质量规范要求，未发现明显问题。" if not is_suggestion else ""
    _improve = any(k in s for k in ("但", "不足", "需", "建议", "风险", "缺", "弱化", "不一致", "偏差", "可完善", "可优化", "待"))
    if not is_suggestion and not _improve and len(s) > 60:
        return "本章符合流程质量规范要求，未发现明显问题。"
    limit = 38 if is_suggestion else 65
    if len(s) > limit:
        cut = s[:limit]
        m = max(cut.rfind("。"), cut.rfind("；"), cut.rfind("，"), cut.rfind("、"))
        if m >= 22:
            cut = cut[: m + 1]
        s = cut.rstrip("，,；;、 ") + "。"
        s = s.replace("。。", "。")
    return s


def format_comment(
    chapter_title: str,
    evaluation: str,
    suggestion: str,
    *,
    rule_findings: Sequence[RuleFinding] = (),
    rule_checked: bool = False,
    max_rule_items: int = 3,
    structured: bool = True,
) -> str:
    """R-QA-001 / UAT-R12 comment text.

    Legacy mode keeps the flat paragraph for callers that need it; default is
    the structured, readable four-section comment:

      【章节】质检评价：
      【独立质检意见】...
      【规范依据】...（Q-*/R-* + 本章证据）
      【发现与风险】...（2-4条）
      【优化建议】
      修改建议：...

    The header still starts with 【章节】质检评价： so old managed-comment
    recognition and legacy tests remain compatible.
    """
    ev_raw = str(evaluation).strip()
    sg_raw = str(suggestion).strip()
    if not structured:
        ev = ev_raw.rstrip("。；; ")
        if rule_checked:
            note = _rule_note(list(rule_findings), max_rule_items)
            ev = f"{ev}；{note}" if ev else note
        return f"【{chapter_title}】质检评价：{ev}；修改建议：{sg_raw}"
    if not any(mk in ev_raw for mk in _STRUCTURED_MARKERS):
        # Round30 concise professional review: compliant chapters carry only a
        # conclusion (no code citations / rationale); suggestions are appended
        # only when improvement is needed. No Q-*/R-* codes in user-facing text.
        sg = re.sub(r"^\s*(?:【优化建议】|修改建议[:：])\s*", "", sg_raw).strip()
        ev = _concise_user_review(ev_raw, chapter_title)
        sg = _concise_user_review(sg, chapter_title, is_suggestion=True)
        lines = [f"【{chapter_title}】质检评价：", ev or "本章符合流程质量规范要求，未发现明显问题。"]
        if sg:
            lines.append(f"改进建议：{sg}")
        return "\n".join(lines)
    parts = parse_structured_evaluation(ev_raw)
    opinion = (parts.get("opinion") or "").strip()
    basis = (parts.get("basis") or "").strip()
    findings = (parts.get("findings") or "").strip()
    if not parts.get("_has_markers"):
        # Legacy flat evaluation: keep the judgement as the independent opinion and
        # do not duplicate it into findings; real model output is prompted to
        # provide all sections (usage.structure_ok records whether it did).
        opinion = ev_raw.rstrip("。；; ")
    if not opinion:
        opinion = ev_raw.rstrip("。；; ") or "本章已按规范完成核查，总体判断见下方发现与建议。"
    if not basis:
        basis = "依据《流程文件质量管理参考规范》与结构化规则库（Q-*）及六维评分口径、产品固定规则层（R-*）核查本章"
    if rule_checked:
        note = _rule_note(list(rule_findings), max_rule_items)
        basis = f"{basis.rstrip('。；; ')}；产品固定规则层：{note}"
    if not findings:
        findings = "模型未分条输出发现与风险，详见独立质检意见与结构规则层结果。"
    sg = re.sub(r"^\s*【优化建议】\s*", "", sg_raw)
    sg = re.sub(r"^\s*修改建议[:：]\s*", "", sg).strip()
    lines = [
        f"【{chapter_title}】质检评价：",
        f"{STRUCTURED_SECTIONS[0]}{opinion}",
        f"{STRUCTURED_SECTIONS[1]}{basis}",
        f"{STRUCTURED_SECTIONS[2]}{findings}",
        STRUCTURED_SECTIONS[3],
        f"修改建议：{sg}",
    ]
    return "\n".join(lines)


_STRUCTURED_MARKERS = (STRUCTURED_SECTIONS[0], STRUCTURED_SECTIONS[1], STRUCTURED_SECTIONS[2], STRUCTURED_SECTIONS[3])


def parse_structured_evaluation(text: str) -> dict[str, Any]:
    """Split a model evaluation into 〔独立质检意见/规范依据/发现与风险〕 bodies.

    Returns dict with keys opinion/basis/findings/extra and ``_has_markers`` bool +
    ``_present`` list. Never raises on arbitrary text.
    """
    raw = str(text or "").strip()
    out: dict[str, Any] = {"opinion": "", "basis": "", "findings": "", "extra": "",
                           "_has_markers": False, "_present": []}
    positions: list[tuple[int, str]] = []
    for marker in _STRUCTURED_MARKERS:
        idx = raw.find(marker)
        if idx >= 0:
            positions.append((idx, marker))
    if not positions:
        return out
    positions.sort()
    out["_has_markers"] = True
    key_by_marker = {STRUCTURED_SECTIONS[0]: "opinion", STRUCTURED_SECTIONS[1]: "basis",
                     STRUCTURED_SECTIONS[2]: "findings", STRUCTURED_SECTIONS[3]: "suggestion"}
    preamble = raw[:positions[0][0]].strip()
    if preamble:
        out["extra"] = preamble
    merged: dict[str, str] = {}
    for i, (idx, marker) in enumerate(positions):
        end = positions[i + 1][0] if i + 1 < len(positions) else len(raw)
        body = raw[idx + len(marker):end].strip()
        key = key_by_marker[marker]
        if key == "suggestion":
            if body:
                merged["suggestion_extra"] = (merged.get("suggestion_extra", "") + " " + body).strip()
            continue
        merged[key] = (merged.get(key, "") + "\n" + body).strip() if key in merged else body
        out["_present"].append(key)
    for k in ("opinion", "basis", "findings"):
        out[k] = merged.get(k, "")
    if merged.get("suggestion_extra"):
        out["extra"] = (out["extra"] + " " + merged["suggestion_extra"]).strip()
    return out


def parse_comment_structure(comment_text: str) -> dict[str, Any]:
    """Parse a managed review comment (new structured OR legacy flat format)."""
    text = str(comment_text or "").strip()
    m = re.match(r"^【(?P<title>[^】\n]+)】质检评价：\s*(?P<rest>.*)$", text, re.S)
    out: dict[str, Any] = {"title": m.group("title").strip() if m else "", "legacy": True,
                           "opinion": "", "basis": "", "findings": "", "suggestion": ""}
    rest = (m.group("rest") if m else text).strip()
    if any(mk in rest for mk in _STRUCTURED_MARKERS):
        out["legacy"] = False
        ev_part, sg_part = rest, ""
        if STRUCTURED_SECTIONS[3] in rest:
            ev_part, sg_part = rest.split(STRUCTURED_SECTIONS[3], 1)
        parts = parse_structured_evaluation(ev_part)
        out.update({"opinion": parts.get("opinion", ""), "basis": parts.get("basis", ""),
                    "findings": parts.get("findings", ""),
                    "suggestion": re.sub(r"^\s*修改建议[:：]\s*", "", sg_part.strip()).strip()})
    else:
        # legacy: 【章节】质检评价：ev；修改建议：sg
        if "；修改建议：" in rest:
            ev, sg = rest.split("；修改建议：", 1)
        else:
            ev, sg = rest, ""
        out.update({"opinion": ev.strip(), "suggestion": sg.strip()})
    return out


def chapter_content_hash(title: str, text: str) -> str:
    return sha256_hex(canonical_json({"title": title, "text": text}).encode("utf-8"))


def review_content_hash(
    chapter_title: str,
    source_hash: str,
    rating: str | None,
    evaluation: str | None,
    suggestion: str | None,
    comment_text: str | None,
) -> str:
    return sha256_hex(canonical_json({
        "chapter": chapter_title,
        "chapter_content_hash": source_hash,
        "rating": rating,
        "evaluation": evaluation,
        "suggestion": suggestion,
        "comment_text": comment_text,
    }).encode("utf-8"))


@dataclass(frozen=True)
class ChapterReview:
    chapter_key: str
    chapter: str
    order: int = 0
    status: str = "ok"  # "ok" | "error"
    rating: str | None = None
    evaluation: str | None = None
    suggestion: str | None = None
    comment_text: str | None = None
    content_hash: str | None = None
    chapter_content_hash: str = ""
    rule_findings: tuple[RuleFinding, ...] = ()
    rule_summary: str = ""
    error: str | None = None
    error_kind: str | None = None
    reason: str | None = None
    stage: str | None = None
    usage: dict[str, Any] = dc_field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "chapter_key": self.chapter_key,
            "chapter": self.chapter,
            "order": self.order,
            "status": self.status,
            "ok": self.ok,
            "rating": self.rating,
            "evaluation": self.evaluation,
            "suggestion": self.suggestion,
            "comment_text": self.comment_text,
            "content_hash": self.content_hash,
            "chapter_content_hash": self.chapter_content_hash,
            "rule_findings": [f.to_dict() if isinstance(f, RuleFinding) else dict(f) for f in self.rule_findings],
            "rule_summary": self.rule_summary,
            "error": self.error,
            "error_kind": self.error_kind,
            "reason": self.reason,
            "stage": self.stage,
            "usage": dict(self.usage or {}),
        }


@dataclass(frozen=True)
class ReviewRun:
    sections: tuple[Section, ...]
    reviews: tuple[ChapterReview, ...]
    rule_layer: RuleLayerResult | None = None
    standard_version: str = ""
    quality_basis: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.reviews)

    @property
    def total_chapters(self) -> int:
        return len(self.sections)

    def __iter__(self):
        return iter(self.reviews)

    def __len__(self) -> int:
        return len(self.reviews)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "flow.expert.review.run/1.0",
            "standard_version": self.standard_version,
            "review_meta": {
                "standard_version": self.standard_version,
                "quality_basis": dict(self.quality_basis or {}),
            },
            "sections": [s.to_dict() for s in self.sections],
            "reviews": [r.to_dict() for r in self.reviews],
            "rule_layer": self.rule_layer.to_dict() if self.rule_layer is not None else None,
            "counts": {
                "total_chapters": len(self.sections),
                "ok": sum(1 for r in self.reviews if r.ok),
                "error": sum(1 for r in self.reviews if not r.ok),
            },
        }


class ReviewService:
    """Deterministic review facts service (rule findings only, no model port)."""

    def __init__(
        self,
        *,
        policy: GuardPolicy | None = None,
        standard_version: str = "flow-expert.quality/default",
    ):
        self.policy = policy or GuardPolicy.load_default()
        self.standard_version = str(standard_version)
        self.quality_basis = quality_provenance()

    # -- chapter extraction -------------------------------------------------
    def sections(self, blocks: Any, config: SectionExtractConfig | Mapping[str, Any] | None = None, **overrides: Any) -> list[Section]:
        return extract_sections(blocks, config, **overrides)

    # -- rule layer ---------------------------------------------------------
    def rule_findings(
        self,
        sections: Sequence[Section] | Sequence[Mapping[str, Any]],
        *,
        model: FlowModel | None = None,
        report: GuardReport | None = None,
        violations: Iterable[Any] | None = None,
        mapping: Mapping[str, Any] | Callable[[RuleFinding, list[Section]], Any] | None = None,
    ) -> RuleLayerResult | None:
        secs = _as_sections(sections)
        if report is not None:
            return associate_rule_findings(report, secs, mapping, source="GuardReport")
        if violations is not None:
            return associate_rule_findings(list(violations), secs, mapping, source="violations")
        if model is not None:
            rep = QualityGuard(self.policy).check(model)
            return associate_rule_findings(rep, secs, mapping, source="QualityGuard")
        return None

# ===========================================================================
# 4. Comment plan: idempotent create/update/resolve/cleanup/skip + finalize gate
# ===========================================================================

ACTION_ORDER = ("create", "update", "resolve", "cleanup", "skip")


@dataclass(frozen=True)
class FinalizeConfirmation:
    """Explicit human finalize confirmation; AI/assistant actors are never valid."""

    confirmed: bool = False
    confirmed_by: str = ""
    role: str = ""
    confirmed_at: str = ""

    @classmethod
    def user(cls, confirmed_by: str, confirmed_at: str = "") -> "FinalizeConfirmation":
        return cls(confirmed=True, confirmed_by=confirmed_by, role="user", confirmed_at=confirmed_at)

    @classmethod
    def business_owner(cls, confirmed_by: str, confirmed_at: str = "") -> "FinalizeConfirmation":
        return cls(confirmed=True, confirmed_by=confirmed_by, role="business_owner", confirmed_at=confirmed_at)


@dataclass(frozen=True)
class CommentThread:
    comment_id: str
    chapter: str
    status: str = "active"  # active | resolved
    rating: str | None = None
    content_hash: str = ""
    created_at: str = ""
    chapter_title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "comment_id": self.comment_id,
            "chapter": self.chapter,
            "status": self.status,
            "rating": self.rating,
            "content_hash": self.content_hash,
            "created_at": self.created_at,
            "chapter_title": self.chapter_title or self.chapter,
        }


@dataclass(frozen=True)
class CommentAction:
    action: str
    chapter: str
    chapter_title: str
    reason: str
    comment_id: str | None = None
    content_hash: str | None = None
    rating: str | None = None
    text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "chapter": self.chapter,
            "chapter_title": self.chapter_title,
            "reason": self.reason,
            "comment_id": self.comment_id,
            "content_hash": self.content_hash,
            "rating": self.rating,
            "text": self.text,
        }


@dataclass(frozen=True)
class CommentPlan:
    mode: str
    actions: tuple[CommentAction, ...]
    can_finalize: bool
    blockers: tuple[str, ...]
    confirmation: dict[str, Any] | None
    projected_active_count: int
    projected_active_by_chapter: dict[str, int]
    counts: dict[str, int]

    def actions_of(self, kind: str) -> list[CommentAction]:
        return [a for a in self.actions if a.action == kind]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "flow.expert.comment-plan/1.0",
            "mode": self.mode,
            "actions": [a.to_dict() for a in self.actions],
            "can_finalize": self.can_finalize,
            "blockers": list(self.blockers),
            "confirmation": self.confirmation,
            "projected_active_count": self.projected_active_count,
            "projected_active_by_chapter": dict(self.projected_active_by_chapter),
            "counts": dict(self.counts),
        }


def _norm_thread_status(item: Mapping[str, Any]) -> str:
    st = item.get("status")
    if st is None and "is_solved" in item:
        st = "resolved" if item.get("is_solved") else "active"
    s = str(st or "").strip().lower()
    if s in ("active", "open", "unsolved", "false"):
        return "active"
    if s in ("resolved", "solved", "closed", "true"):
        return "resolved"
    raise ReviewPlanError(f"批注状态非法：{item.get('status')!r}（仅支持 active/resolved）")


def _normalize_threads(existing_threads: Any) -> list[CommentThread]:
    if existing_threads is None:
        return []
    out: list[CommentThread] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(list(existing_threads)):
        if isinstance(item, CommentThread):
            cid, chapter = item.comment_id, item.chapter
            status, rating, chash, created = item.status, item.rating, item.content_hash, item.created_at
            chapter_title = item.chapter_title or item.chapter
        elif isinstance(item, Mapping):
            cid = str(item.get("comment_id") or "").strip()
            chapter = str(item.get("chapter") or item.get("chapter_title") or item.get("chapter_key") or "").strip()
            if not cid or not chapter:
                raise ReviewPlanError(f"existing_threads[{idx}] 缺少 comment_id 或 chapter")
            status = _norm_thread_status(item)
            raw_rating = item.get("rating")
            rating = str(raw_rating).strip() if raw_rating is not None and str(raw_rating).strip() else None
            chash = str(item.get("content_hash") or "")
            created = str(item.get("created_at") or "")
            chapter_title = str(item.get("chapter_title") or item.get("chapter") or chapter)
        else:
            raise ReviewPlanError(f"existing_threads[{idx}] 必须为 CommentThread 或映射")
        if not cid or not chapter:
            raise ReviewPlanError(f"existing_threads[{idx}] 缺少 comment_id 或 chapter")
        if status not in ("active", "resolved"):
            status = _norm_thread_status({"status": status})
        if cid in seen_ids:
            # duplicate rows for the same comment id: first occurrence wins (idempotent read)
            continue
        seen_ids.add(cid)
        out.append(CommentThread(
            comment_id=cid, chapter=chapter, status=status, rating=rating,
            content_hash=chash, created_at=created, chapter_title=chapter_title,
        ))
    return out


def _review_from_mapping(item: Mapping[str, Any], idx: int) -> ChapterReview:
    chapter_title = str(item.get("chapter") or item.get("chapter_title") or item.get("title") or "").strip()
    chapter_key = str(item.get("chapter_key") or item.get("key") or chapter_title).strip()
    if not chapter_title or not chapter_key:
        raise ReviewPlanError(f"new_reviews[{idx}] 缺少章节名")
    status = str(item.get("status") or "").strip().lower()
    rating = item.get("rating")
    rating = str(rating) if rating is not None else None
    evaluation = item.get("evaluation")
    evaluation = str(evaluation) if evaluation is not None else None
    suggestion = item.get("suggestion")
    suggestion = str(suggestion) if suggestion is not None else None
    comment_text = item.get("comment_text")
    comment_text = str(comment_text) if comment_text is not None else None
    content_hash = item.get("content_hash")
    content_hash = str(content_hash) if content_hash is not None else None
    source_hash = str(item.get("chapter_content_hash") or "")
    if not status:
        status = "ok" if rating and (comment_text or (evaluation and suggestion)) else "error"
    if status not in ("ok", "error"):
        raise ReviewPlanError(f"new_reviews[{idx}].status 非法：{status!r}")
    if status == "ok":
        if not rating:
            raise ReviewPlanError(f"new_reviews[{idx}] 合格条目缺少 rating")
        if not comment_text:
            if evaluation is None or suggestion is None:
                raise ReviewPlanError(f"new_reviews[{idx}] 缺少 comment_text 或 evaluation/suggestion")
            comment_text = f"【{chapter_title}】质检评价：{evaluation}；修改建议：{suggestion}"
        if not content_hash:
            content_hash = review_content_hash(chapter_title, source_hash, rating, evaluation, suggestion, comment_text)
    else:
        rating = None
        content_hash = None
    raw_rf = item.get("rule_findings") or ()
    findings = tuple(normalize_finding(x) for x in raw_rf) if raw_rf else ()
    return ChapterReview(
        chapter_key=chapter_key, chapter=chapter_title, order=int(item.get("order", idx)),
        status=status, rating=rating, evaluation=evaluation, suggestion=suggestion,
        comment_text=comment_text, content_hash=content_hash, chapter_content_hash=source_hash,
        rule_findings=findings,
        rule_summary=str(item.get("rule_summary") or ""),
        error=item.get("error"), error_kind=item.get("error_kind"),
        reason=item.get("reason"), stage=item.get("stage"),
        usage=dict(item.get("usage") or {}),
    )


def _normalize_reviews(new_reviews: Any) -> list[ChapterReview]:
    if new_reviews is None:
        raw: list[Any] = []
    elif isinstance(new_reviews, Mapping):
        if isinstance(new_reviews.get("reviews"), (list, tuple)):
            raw = list(new_reviews["reviews"])
        elif "chapter" in new_reviews or "chapter_title" in new_reviews or "chapter_key" in new_reviews:
            raw = [new_reviews]
        else:
            raw = []
    elif hasattr(new_reviews, "reviews") and not isinstance(new_reviews, (str, bytes)):
        raw = list(new_reviews.reviews)
    elif isinstance(new_reviews, (str, bytes)):
        raise ReviewPlanError("new_reviews 必须为审核条目列表或 ReviewRun")
    else:
        raw = list(new_reviews)

    out: list[ChapterReview] = []
    seen_keys: dict[str, int] = {}
    seen_titles: dict[str, int] = {}
    for idx, item in enumerate(raw):
        if isinstance(item, ChapterReview):
            rv = item
        elif isinstance(item, Mapping):
            rv = _review_from_mapping(item, idx)
        else:
            raise ReviewPlanError(f"new_reviews[{idx}] 必须为 ChapterReview 或映射")
        if not rv.chapter.strip() or not rv.chapter_key.strip():
            raise ReviewPlanError(f"new_reviews[{idx}] 缺少章节名")
        if rv.chapter_key in seen_keys or rv.chapter.strip() in seen_titles:
            raise ReviewPlanError(f"new_reviews 中同一章节出现多条：{rv.chapter_key} / {rv.chapter}")
        seen_keys[rv.chapter_key] = idx
        seen_titles[rv.chapter.strip()] = idx
        out.append(rv)
    return out


def _normalize_confirmation(confirmation: Any) -> tuple[dict[str, Any] | None, list[str], bool]:
    """Return (normalized valid confirmation | None, blockers, ai_declared)."""
    if confirmation is None:
        return None, ["user_confirmation_required"], False
    if isinstance(confirmation, FinalizeConfirmation):
        data: dict[str, Any] = {
            "confirmed": confirmation.confirmed,
            "confirmed_by": confirmation.confirmed_by,
            "role": confirmation.role,
            "confirmed_at": confirmation.confirmed_at,
        }
    elif isinstance(confirmation, Mapping):
        data = dict(confirmation)
    else:
        return None, ["confirmation_invalid"], False

    confirmed = data.get("confirmed")
    if confirmed is not True:
        if confirmed is False or confirmed is None:
            return None, ["user_confirmation_required"], False
        return None, ["confirmation_invalid"], False

    role_raw = str(data.get("role") or "").strip()
    by = str(data.get("confirmed_by") or data.get("by") or "").strip()
    # Match the same width/case normalization used by the owner-name guard.
    # Keep the original human display name for evidence, but never inspect
    # the raw spelling when deciding whether the actor is an AI identity.
    role_guard = unicodedata.normalize("NFKC", role_raw).strip()
    by_guard = unicodedata.normalize("NFKC", by).strip()
    actor_raw = str(data.get("actor_type") or data.get("declared_by") or data.get("source") or "").strip()
    actor_type = unicodedata.normalize("NFKC", actor_raw).strip().casefold()
    role_l = role_guard.casefold()
    role_map = {
        "user": "user", "用户": "user",
        "business_owner": "business_owner", "business owner": "business_owner",
        "业务定稿人": "business_owner", "定稿人": "business_owner",
    }
    ai_roles = {
        "ai", "assistant", "agent", "bot", "model", "llm", "system",
        "智能体", "大模型", "助手", "人工智能", "机器人", "流程专家", "自动确认",
    }
    ai_name_re = re.compile(
        r"(?i)(?<![a-z])(?:ai|assistant|agent|bot|model|llm)(?![a-z])"
        r"|智能体|大模型|助手|机器人|人工智能|流程专家|自动确认"
    )

    def _looks_like_versioned_model_id(value: str) -> bool:
        """Recognize model-family and versioned model identifiers.

        A bare model-family word is sufficient; its lexicon is external policy
        data, not a platform dependency or model configuration.  No endpoint,
        credential or model API is read.  Confirmation is a red line: ambiguous
        handles fail closed rather than risk accepting an AI identity.

        Human handles normally have no version/size tokens; four-digit groups
        (for example ``alice-2024``) are treated as names, not model versions.
        A lone short-v version suffix (``wang-v2``, ``alicev2``, ``李四v2``)
        does not indicate a model.  An otherwise unknown unseparated English
        handle ending in a non-v number (``user123``, ``Alice88``) remains
        fail-closed because it is ambiguous; use a name with ``-`` or a
        Chinese name when that is not desired.
        """
        normalized = unicodedata.normalize("NFKC", value or "")
        model_families = _confirmation_model_families()
        for token in re.findall(r"[A-Za-z0-9_.:/-]+", normalized):
            parts = [p for p in re.split(r"[-_./:]", token) if p]
            if not re.search(r"[A-Za-z]", token):
                continue
            if any(re.fullmatch(r"\d{4,}", p) for p in parts):
                continue
            lowered = [p.casefold() for p in parts]
            first_family = re.sub(r"v?\d.*$", "", lowered[0])
            if first_family in model_families:
                return True
            if re.fullmatch(r"v\d{1,2}", lowered[0]):
                continue
            if len(parts) == 1:
                if re.search(r"[a-z]+v\d{1,2}$", lowered[0]):
                    continue
                # No delimiter: a single alphanumeric token is a model/version
                # candidate (other than the documented vN handle suffix) unless
                # its only digits are a year-like 4+ group.
                digits = re.findall(r"\d+", token)
                if digits and any(len(group) <= 3 for group in digits):
                    return True
                continue
            digit_groups = re.findall(r"\d+", token)
            # A mixed letter+digit version segment (``4o``, ``v4``, ``35b``)
            # distinguishes a versioned identifier from plain names/numbers.
            # A lone ``vN`` suffix is an ordinary human handle pattern and is
            # not enough on its own (see wang-v2 below).
            has_size_or_mix = any(
                re.search(r"[A-Za-z]", p)
                and re.search(r"\d", p)
                and len(re.findall(r"\d", p)) <= 3
                and not re.fullmatch(r"v\d+", p.casefold())
                for p in parts
            )
            if len(digit_groups) >= 2 or (digit_groups and has_size_or_mix):
                return True
        return False

    ai_actor = actor_type in {
        "ai", "assistant", "agent", "model", "llm", "bot", "system",
        "智能体", "流程专家", "自动确认", "auto",
    }
    ai_declared = (
        ai_actor
        or role_l in ai_roles
        or bool(ai_name_re.search(role_guard))
        or bool(by_guard and ai_name_re.search(by_guard))
        or _looks_like_versioned_model_id(role_raw)
        or bool(by and _looks_like_versioned_model_id(by))
    )
    canonical_role = role_map.get(role_l)
    blockers: list[str] = []
    if ai_declared:
        blockers.append("ai_cannot_finalize")
    else:
        if canonical_role is None:
            blockers.append("confirmation_invalid")
        if not by:
            blockers.append("confirmation_invalid")
    if blockers:
        return None, blockers, ai_declared
    norm = {
        "confirmed": True,
        "role": canonical_role,
        "confirmed_by": by,
        "confirmed_at": str(data.get("confirmed_at") or data.get("at") or ""),
    }
    return norm, [], ai_declared


def _apply_actions_offline(threads: list[CommentThread], actions: Sequence[CommentAction], *, prefix: str = "planned-") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for t in threads:
        d = t.to_dict()
        d["chapter_title"] = t.chapter_title or t.chapter
        d["history"] = []
        rows.append(d)
    by_id = {r["comment_id"]: r for r in rows}
    existing_ids = set(by_id)
    planned_seq = 0
    for a in actions:
        if a.action == "create":
            planned_seq += 1
            base = f"{prefix}{a.chapter}"
            cid = base
            n = 2
            while cid in existing_ids:
                cid = f"{base}-{n}"
                n += 1
            existing_ids.add(cid)
            row = {
                "comment_id": cid,
                "chapter": a.chapter,
                "chapter_title": a.chapter_title,
                "status": "active",
                "rating": a.rating,
                "content_hash": a.content_hash or "",
                "created_at": "",
                "history": [],
            }
            rows.append(row)
            by_id[cid] = row
        elif a.action == "update":
            row = by_id.get(a.comment_id or "")
            if row is None:
                raise ReviewPlanError(f"update 目标批注不存在：{a.comment_id}")
            row["history"].append({"rating": row.get("rating"), "content_hash": row.get("content_hash"), "text": row.get("text")})
            row["status"] = "active"
            row["rating"] = a.rating
            row["content_hash"] = a.content_hash or ""
            row["text"] = a.text
        elif a.action in ("resolve", "cleanup"):
            row = by_id.get(a.comment_id or "")
            if row is None:
                raise ReviewPlanError(f"{a.action} 目标批注不存在：{a.comment_id}")
            row["status"] = "resolved"
            row["resolved_reason"] = a.reason
        elif a.action == "skip":
            pass
        else:
            raise ReviewPlanError(f"未知批注动作：{a.action}")
    return rows


def simulate_apply(existing_threads: Any, plan: CommentPlan, *, prefix: str = "planned-") -> list[dict[str, Any]]:
    """Apply a plan to an in-memory thread list (offline simulation; never calls online)."""
    threads = _normalize_threads(existing_threads)
    if not isinstance(plan, CommentPlan):
        raise ReviewPlanError("plan 必须为 CommentPlan")
    return _apply_actions_offline(threads, plan.actions, prefix=prefix)


def plan_comments(
    existing_threads: Any,
    new_reviews: Any = (),
    confirmation: FinalizeConfirmation | Mapping[str, Any] | None = None,
    *,
    finalize: bool = False,
    resolve_absent: bool = False,
) -> CommentPlan:
    """Plan idempotent comment actions offline (R-QA-001/002/003).

    Review mode (default, no valid human finalize confirmation):
      * one primary action per chapter in new_reviews: ``create`` (no active thread),
        ``update`` (active thread exists but rating/content_hash changed), ``skip``
        (same rating+content_hash, or review failed);
      * every extra active thread beyond the kept one becomes ``cleanup``;
      * other chapters are untouched unless ``resolve_absent=True`` (then their active
        threads get ``resolve``);
      * ok reviews becoming active never exceed 1 per chapter.

    Finalize mode (``finalize=True`` or a confirmation is supplied with empty
    new_reviews): only a valid user/business-owner confirmation (``confirmed is True``
    + allowed role + non-empty confirmed_by, not AI) allows ``can_finalize=True``;
    all active threads get ``resolve`` (archive), already-resolved get ``skip``.
    AI self-declared confirmation is rejected with blocker ``ai_cannot_finalize``.
    Unconfirmed finalize never emits destructive actions and ``can_finalize`` is False.
    """
    threads = _normalize_threads(existing_threads)
    reviews = _normalize_reviews(new_reviews)
    conf_norm, conf_blockers, _ = _normalize_confirmation(confirmation)
    confirmation_valid = conf_norm is not None and not conf_blockers
    if finalize and reviews:
        raise ReviewPlanError("finalize 模式不能与 new_reviews 同时使用")
    finalize_mode = bool(finalize) or (confirmation is not None and not reviews)

    actions: list[CommentAction] = []

    def _counts(acts: Sequence[CommentAction]) -> dict[str, int]:
        c = Counter(a.action for a in acts)
        return {k: int(c.get(k, 0)) for k in ACTION_ORDER}

    def _finish(mode: str) -> CommentPlan:
        # verify projections and per-chapter active <= 1
        rows = _apply_actions_offline(threads, actions)
        active_rows = [r for r in rows if r["status"] == "active"]
        by_chapter: dict[str, int] = {}
        for r in active_rows:
            by_chapter[r["chapter"]] = by_chapter.get(r["chapter"], 0) + 1
        overflow = {k: v for k, v in by_chapter.items() if v > 1}
        if overflow:
            raise ReviewPlanError(f"计划应用后每章 active>1：{overflow}")
        projected = len(active_rows)
        blockers: list[str] = []
        if not confirmation_valid:
            blockers.extend(conf_blockers)
        if projected > 0:
            blockers.append("active_comments_remaining")
        can_finalize = bool(confirmation_valid and projected == 0 and mode == "finalize")
        return CommentPlan(
            mode=mode,
            actions=tuple(actions),
            can_finalize=can_finalize,
            blockers=tuple(dict.fromkeys(blockers)),
            confirmation=conf_norm if confirmation_valid else None,
            projected_active_count=projected,
            projected_active_by_chapter=dict(sorted(by_chapter.items())),
            counts=_counts(actions),
        )

    if finalize_mode:
        if not confirmation_valid:
            return _finish("finalize")
        for t in threads:
            if t.status == "active":
                actions.append(CommentAction(
                    "resolve", t.chapter, t.chapter, "finalize_archive",
                    comment_id=t.comment_id, rating=t.rating, content_hash=t.content_hash,
                ))
            else:
                actions.append(CommentAction(
                    "skip", t.chapter, t.chapter, "already_resolved",
                    comment_id=t.comment_id, rating=t.rating, content_hash=t.content_hash,
                ))
        return _finish("finalize")

    # ---- normal review mode ----
    def _match_review(chapter: str) -> ChapterReview | None:
        c = chapter.strip()
        for r in reviews:
            if c == r.chapter_key or c == r.chapter.strip():
                return r
        return None

    groups: dict[str, list[CommentThread]] = {}
    raw_key_of: dict[str, str] = {}
    for t in threads:
        r = _match_review(t.chapter)
        key = r.chapter_key if r is not None else t.chapter.strip()
        groups.setdefault(key, []).append(t)
        raw_key_of[t.comment_id] = key
    title_of: dict[str, str] = {r.chapter_key: r.chapter for r in reviews}
    for t in threads:
        k = raw_key_of[t.comment_id]
        title_of.setdefault(k, t.chapter)

    processed: set[str] = set()
    for r in reviews:
        processed.add(r.chapter_key)
        actives = sorted(
            [t for t in groups.get(r.chapter_key, []) if t.status == "active"],
            key=lambda t: (t.created_at, t.comment_id),
        )
        if not r.ok:
            if actives:
                canonical = actives[0]
                actions.append(CommentAction(
                    "skip", r.chapter_key, r.chapter, "review_failed",
                    comment_id=canonical.comment_id, rating=canonical.rating, content_hash=canonical.content_hash,
                ))
                for extra in actives[1:]:
                    actions.append(CommentAction(
                        "cleanup", r.chapter_key, r.chapter, "stale_duplicate_active",
                        comment_id=extra.comment_id, rating=extra.rating, content_hash=extra.content_hash,
                    ))
            else:
                actions.append(CommentAction("skip", r.chapter_key, r.chapter, "review_failed"))
            continue

        matching = [t for t in actives if t.rating == r.rating and t.content_hash == (r.content_hash or "")]
        if matching:
            canonical = matching[0]
            actions.append(CommentAction(
                "skip", r.chapter_key, r.chapter, "unchanged",
                comment_id=canonical.comment_id, rating=canonical.rating, content_hash=canonical.content_hash,
            ))
        elif actives:
            canonical = actives[-1]
            reason = "rating_changed" if canonical.rating != r.rating else "content_changed"
            actions.append(CommentAction(
                "update", r.chapter_key, r.chapter, reason,
                comment_id=canonical.comment_id, rating=r.rating, content_hash=r.content_hash, text=r.comment_text,
            ))
        else:
            canonical = None
            actions.append(CommentAction(
                "create", r.chapter_key, r.chapter, "no_active_comment",
                rating=r.rating, content_hash=r.content_hash, text=r.comment_text,
            ))
        for extra in actives:
            if canonical is not None and extra.comment_id == canonical.comment_id:
                continue
            actions.append(CommentAction(
                "cleanup", r.chapter_key, r.chapter, "stale_duplicate_active",
                comment_id=extra.comment_id, rating=extra.rating, content_hash=extra.content_hash,
            ))

    # chapters not present in new_reviews
    handled: set[str] = set(processed)
    for t in threads:
        key = raw_key_of[t.comment_id]
        if key in handled:
            continue
        handled.add(key)
        if resolve_absent:
            for x in groups.get(key, []):
                if x.status == "active":
                    actions.append(CommentAction(
                        "resolve", key, title_of.get(key, key), "chapter_not_in_review",
                        comment_id=x.comment_id, rating=x.rating, content_hash=x.content_hash,
                    ))

    return _finish("review")


# ===========================================================================
# 5. QA facts (source of truth for ReplyBuilder's 质检情况)
# ===========================================================================

def qa_facts(
    reviews: Any,
    existing_threads: Any,
    delivery: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute truthful QA facts from reviews + current comment threads.

    ``existing_threads`` is the actual state read back from the online document
    (or the offline simulation of a plan).  Counts always reflect real active
    threads — duplicates are counted and reported, never hidden.
    """
    rvs = _normalize_reviews(reviews)
    threads = _normalize_threads(existing_threads)
    delivery = dict(delivery or {})

    universe: list[tuple[str, str]] = [(r.chapter_key, r.chapter) for r in rvs]
    known_keys = {k for k, _ in universe}
    known_titles = {t.strip() for _, t in universe}
    if isinstance(delivery.get("chapters"), (list, tuple)):
        for i, ch in enumerate(delivery["chapters"]):
            if isinstance(ch, Mapping):
                title = str(ch.get("title") or ch.get("chapter") or ch.get("chapter_title") or "").strip()
                key = str(ch.get("chapter_key") or ch.get("key") or ch.get("block_id") or title or f"s{i + 1}")
            else:
                title = str(ch).strip()
                key = title
            if not title:
                continue
            if key not in known_keys and title not in known_titles:
                universe.append((key, title))
                known_keys.add(key)
                known_titles.add(title)
    delivery_total = delivery.get("total_chapters")
    if isinstance(delivery_total, int) and not isinstance(delivery_total, bool) and delivery_total > 0:
        total = max(delivery_total, len(universe))
    else:
        total = len(universe)

    lookup: dict[str, int] = {}
    for idx, (key, title) in enumerate(universe):
        lookup[key.strip()] = idx
        lookup[title.strip()] = idx

    active_threads = [t for t in threads if t.status == "active"]
    active_count = len(active_threads)
    per_universe: dict[int, int] = {i: 0 for i in range(len(universe))}
    extras: list[str] = []
    active_ids: list[str] = []
    for t in active_threads:
        active_ids.append(t.comment_id)
        c = t.chapter.strip()
        idx = lookup.get(c)
        if idx is None:
            # tolerate chapter title with surrounding punctuation whitespace mismatch only exact
            idx = lookup.get(c.strip(" ：:、"))
        if idx is not None:
            per_universe[idx] += 1
        else:
            if c not in extras:
                extras.append(c)
    covered_chapters = [title for i, (_, title) in enumerate(universe) if per_universe[i] > 0]
    covered_count = len(covered_chapters)
    missing_chapters = [title for i, (_, title) in enumerate(universe) if per_universe[i] == 0]
    failed_chapters = [r.chapter for r in rvs if not r.ok]
    failures = [
        {
            "chapter": r.chapter, "chapter_key": r.chapter_key, "stage": r.stage or "review",
            "reason": r.reason or r.error_kind or "error", "error": r.error or "",
        }
        for r in rvs if not r.ok
    ]
    duplicate_active_count = max(0, active_count - covered_count)

    rating_summary: dict[str, int] = {}
    if active_count > 0:
        ratings = [t.rating for t in active_threads]
        if all(r in RATING_ENUM for r in ratings):
            cnt = Counter(ratings)
            rating_summary = {k: int(cnt.get(k, 0)) for k in RATING_ENUM}

    complete = (
        total >= 1
        and active_count == total
        and covered_count == total
        and not missing_chapters
        and not failed_chapters
        and duplicate_active_count == 0
        and not extras
        and len(rvs) == len(universe)
        and total == len(universe)
    )
    status = "empty" if total == 0 else ("complete" if complete else "incomplete")
    return {
        "active_count": active_count,
        "total_chapters": total,
        "covered_chapters": covered_chapters,
        "missing_chapters": missing_chapters,
        "failed_chapters": failed_chapters,
        "rating_summary": rating_summary,
        "status": status,
        "all_posted": complete,
        "complete": complete,
        "covered_count": covered_count,
        "duplicate_active_count": duplicate_active_count,
        "unexpected_active_chapters": extras,
        "failures": failures,
        "active_comment_ids": active_ids,
        "reviews_ok": sum(1 for r in rvs if r.ok),
        "reviews_failed": sum(1 for r in rvs if not r.ok),
    }


__all__ = [
    "SectionExtractConfig",
    "Section",
    "SectionExtractionError",
    "ReviewError",
    "ReviewPlanError",
    "extract_sections",
    "extract_chapters",
    "RuleFinding",
    "RuleLayerResult",
    "normalize_finding",
    "associate_rule_findings",
    "format_comment",
    "review_content_hash",
    "chapter_content_hash",
    "ChapterReview",
    "ReviewRun",
    "ReviewService",
    "FinalizeConfirmation",
    "CommentThread",
    "CommentAction",
    "CommentPlan",
    "plan_comments",
    "simulate_apply",
    "qa_facts",
]
