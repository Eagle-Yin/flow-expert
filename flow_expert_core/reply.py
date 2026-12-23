"""ReplyBuilder — 程序拼装的固定三段交付回复（R-REPLY-001..007 / R-QA-003）。

设计口径（PRD v4.3 §5.4 + 02 规则 R-REPLY-001..006）：

* 段外标题行：``**《流程名》流程文件** [在线文档](当前在线文档短链接)``；
* 固定三段：``新增／修改内容`` → ``需澄清／确认内容`` → ``质检情况``；
* 每段：加粗小标题单独一行 + 一段正文；正文严格 ≤ ``max_chars_per_section``
  个字符（``count_chars`` = 去首尾空白后的全部字符，含中英文标点与内部空格，最严口径）；
* 无真实事实的段（无新增/修改、无需澄清/确认）连同小标题整段省略；质检段必须
  来自传入 ``qa`` 事实（无批注时可用 ``mode='format_self_check'`` 回退格式自检）；
* 内容只取事实摘要，程序只做标点/连接，不编造；超长、缺链接、含禁用词、事实与
  回复不一致一律返回结构化 ``ReplyIssue``（``build`` 抛 ``ReplyValidationError``），
  不静默截断、不静默拼出不合格回复。

本模块是纯函数/确定性实现：不联网、不读时钟、不随机、不读写文件（CLI 仅打印）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from .model import canonical_json, sha256_hex

SECTION_KEYS = ("completed", "pending", "qa")
DEFAULT_COMPLETED_TITLE = "新增／修改内容"
DEFAULT_PENDING_TITLE = "需澄清／确认内容"
DEFAULT_QA_TITLE = "质检情况"
DEFAULT_MAX_CHARS = 200
# A single static evaluation may legitimately exceed the legacy 200-char
# paragraph budget when several chapters need improvement. It is never
# truncated: the configured limit is an explicit fail-closed bound.
DEFAULT_MAX_STATIC_EVALUATION_CHARS = 4000
RATING_ORDER = ("高", "中", "低")
_RATING_LABELS = {"高": "高风险", "中": "中风险", "低": "低风险"}

# 工程词/内部过程/旧口径默认黑名单（可经 ReplyPolicy / ReplyBuilder(forbidden=...) 配置）
DEFAULT_FORBIDDEN_ASCII: tuple[str, ...] = (
    "step", "steps", "stage", "stages", "job", "jobs", "token", "tokens",
    "delivery_facts", "qa_facts", "reply_md", "schema", "advisory",
    "tool", "tools", "commit", "cua", "ask_user", "docx", "word",
    "offline", "json", "prompt", "gateway", "debug",
)
DEFAULT_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = (
    "定稿留痕", "留痕", "门禁", "闸门", "脚本", "任务SOP", "六要素",
    "确认标准", "确认时长", "请补充信息", "请选择", "请确认",
    "流程文件已生成", "离线", "附件", "工程词", "内部尾巴", "思考过程", "版本号",
)
DEFAULT_FORBIDDEN_REGEXES: tuple[str, ...] = (
    r"(?<![A-Za-z0-9])[vV]\d+(?:\.\d+)+(?![0-9])",
)
# 旧 SOP 六要素里的「确认内容」与现行小标题「需澄清／确认内容」子串重合，
# 因此只把「确认内容：/确认标准：/确认时长：」当标签使用视作旧结构痕迹。
DEFAULT_FORBIDDEN_LABEL_PATTERNS: tuple[str, ...] = (
    r"(?:^|[。；\n])\s*(?:确认内容|确认标准|确认时长)\s*[:：]",
)

LEGACY_HEADINGS = frozenset({
    "已完成", "待澄清", "待澄清／确认", "待澄清/确认", "待确认", "格式自检", "自检",
    "自检结果", "备注", "下一步", "本次完成", "完成事项", "待确认事项", "说明",
})
_CHAPTER_NUM_RE = re.compile(r"第[0-9一二三四五六七八九十百]+章")
_CN_OR_NUM_ITEM_RE = re.compile(r"(?:^|[；;。\n])\s*(?:\d+、|[一二三四五六七八九十]+、)")
_INLINE_LIST_RE = re.compile(r"(?:^|[；;。])\s*(?:[①-⑳]|\d+(?:、|[.．)）]\s+))")
_LINE_BULLET_RE = re.compile(
    r"^\s*(?:[-*+•●▪◦·]\s+|\d+[.．)）]\s+|\d+、\s*|[（(]\d+[)）]\s*|[①-⑳]\s*)",
    re.M,
)
_TABLE_LINE_RE = re.compile(r"^\s*\|", re.M)
_TABLE_SEP_RE = re.compile(r"\|\s*:?-{2,}|\|\s*:?-{2,}\s*\|")
_INLINE_BULLET_RE = re.compile(r"(?:^|[；;。])\s*[-*+•●▪◦·]\s+")
_OFFLINE_EXT_RE = re.compile(r"\.(?:docx?|xlsx?|pptx?|pdf|zip|rar|7z|csv|txt)$")
# R-CONTENT-003: facts items mentioning 7.2 / 制度支撑 are dropped (clause-level)
# before rendering so the excluded topic never enters the reply or pending section.
_EXCLUDED_FACT_RE = re.compile(r"(?:7\s*[\.．]\s*2|制度支撑|制度文件)")


class ReplyError(ValueError):
    """Base error for reply construction/validation."""


@dataclass(frozen=True)
class ReplyIssue:
    code: str
    message: str
    section: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "section": self.section,
            "detail": self.detail,
        }


class ReplyValidationError(ReplyError):
    """Raised by ReplyBuilder.build when the produced/checked reply is invalid."""

    def __init__(self, issues: Iterable[ReplyIssue], message: str | None = None):
        self.issues: list[ReplyIssue] = list(issues)
        codes = sorted({i.code for i in self.issues})
        super().__init__(message or ("回复校验未通过: " + ", ".join(codes)))

    @property
    def codes(self) -> list[str]:
        return sorted({i.code for i in self.issues})


@dataclass(frozen=True)
class ReplyPolicy:
    """Configurable reply shape and forbidden-word policy."""

    max_chars_per_section: int = DEFAULT_MAX_CHARS
    max_static_evaluation_chars: int = DEFAULT_MAX_STATIC_EVALUATION_CHARS
    completed_title: str = DEFAULT_COMPLETED_TITLE
    pending_title: str = DEFAULT_PENDING_TITLE
    qa_title: str = DEFAULT_QA_TITLE
    link_text: str = "在线文档"
    green_marker: str = "🟢"
    red_marker: str = "🔴"
    forbidden_ascii: tuple[str, ...] = DEFAULT_FORBIDDEN_ASCII
    forbidden_substrings: tuple[str, ...] = DEFAULT_FORBIDDEN_SUBSTRINGS
    forbidden_regexes: tuple[str, ...] = DEFAULT_FORBIDDEN_REGEXES
    forbidden_label_patterns: tuple[str, ...] = DEFAULT_FORBIDDEN_LABEL_PATTERNS
    rating_order: tuple[str, ...] = RATING_ORDER

    def __post_init__(self) -> None:
        if isinstance(self.max_chars_per_section, bool) or not isinstance(self.max_chars_per_section, int) or self.max_chars_per_section < 1:
            raise ReplyError("max_chars_per_section 必须为正整数")
        if isinstance(self.max_static_evaluation_chars, bool) or not isinstance(self.max_static_evaluation_chars, int) or self.max_static_evaluation_chars < 1:
            raise ReplyError("max_static_evaluation_chars 必须为正整数")
        titles = (self.completed_title, self.pending_title, self.qa_title)
        if any(not isinstance(t, str) or not t.strip() for t in titles):
            raise ReplyError("三段小标题必须为非空字符串")
        if len(set(titles)) != len(titles):
            raise ReplyError("三段小标题不得重复")
        if not isinstance(self.link_text, str) or not self.link_text.strip():
            raise ReplyError("link_text 必须为非空字符串")
        for pat in tuple(self.forbidden_regexes) + tuple(self.forbidden_label_patterns):
            re.compile(pat)

    def with_forbidden(self, extra_terms: Iterable[str]) -> "ReplyPolicy":
        """Return a copy with extra forbidden terms appended (configurable list)."""
        extras = tuple(str(t) for t in extra_terms if str(t))
        return replace(self, forbidden_substrings=self.forbidden_substrings + extras)

    def section_titles(self) -> dict[str, str]:
        return {
            "completed": self.completed_title,
            "pending": self.pending_title,
            "qa": self.qa_title,
        }


@dataclass(frozen=True)
class ReplyFacts:
    """Facts for one delivery reply.

    completed / pending: list of str or ``{"summary": "...", ...}``; extra keys such as
    ``chapter`` are ignored on purpose (never rendered as a chapter-by-chapter list).
    qa: facts from ``review.qa_facts`` (active_count, total_chapters, covered_chapters,
    missing_chapters, failed_chapters, rating_summary, status, ...) or a
    ``mode='format_self_check'`` fallback with ``format_check.summary``.
    """

    flow_title: str = ""
    doc_url: str = ""
    completed: Any = ()
    pending: Any = ()
    qa: Any = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReplyFacts":
        return cls(
            flow_title=data.get("flow_title", "") or "",
            doc_url=data.get("doc_url", "") or "",
            completed=data.get("completed", ()),
            pending=data.get("pending", ()),
            qa=data.get("qa"),
        )

    def to_dict(self) -> dict[str, Any]:
        def _plain(v: Any) -> Any:
            if isinstance(v, tuple):
                return [_plain(x) for x in v]
            if isinstance(v, list):
                return [_plain(x) for x in v]
            if isinstance(v, Mapping):
                return {str(k): _plain(x) for k, x in v.items()}
            return v

        return {
            "flow_title": self.flow_title,
            "doc_url": self.doc_url,
            "completed": _plain(self.completed),
            "pending": _plain(self.pending),
            "qa": _plain(self.qa),
        }


@dataclass(frozen=True)
class ReplyBuildResult:
    ok: bool
    text: str | None
    issues: tuple[ReplyIssue, ...] = ()
    section_counts: dict[str, int] = field(default_factory=dict)
    facts_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "issues": [i.to_dict() for i in self.issues],
            "section_counts": dict(self.section_counts),
            "facts_digest": self.facts_digest,
        }


# ---------------------------------------------------------------------------
# counting / text helpers
# ---------------------------------------------------------------------------

def count_chars(text: str) -> int:
    """Precise section-body length: all characters after stripping outer whitespace.

    Counts Chinese characters, ASCII letters/digits, and all Chinese/English
    punctuation (and internal spaces) — the strictest reading of “≤200字（含标点）”.
    """
    return len(str(text).strip())


def count_section_chars(reply_md: str, policy: ReplyPolicy | None = None) -> dict[str, int]:
    """Parse a reply and return per-section body character counts (missing -> 0)."""
    policy = policy or ReplyPolicy()
    _, parsed = _parse_sections(reply_md, policy)
    return {k: count_chars(parsed[k][1]) for k in SECTION_KEYS if k in parsed}


def _core_title(flow_title: str) -> str:
    t = str(flow_title).strip()
    if t.startswith("《") and t.endswith("》") and len(t) >= 2:
        t = t[1:-1].strip()
    if t.endswith("流程文件"):
        t = t[: -len("流程文件")].strip()
    return t


def _url_problem(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        return "缺少在线文档链接"
    u = url.strip()
    if re.search(r"\s", u):
        return "链接包含空白字符"
    if not re.match(r"^https?://", u, re.I):
        return "链接必须为 http/https 在线地址"
    parts = urlsplit(u)
    if not parts.netloc:
        return "链接缺少主机名"
    if _OFFLINE_EXT_RE.search(parts.path.lower()):
        return "链接指向离线文件而不是在线文档"
    return ""


def _plain_qa(qa: Any) -> Any:
    if qa is None or isinstance(qa, (str, int, float, bool)):
        return qa
    if isinstance(qa, Mapping):
        return {str(k): _plain_qa(v) for k, v in qa.items()}
    if isinstance(qa, (list, tuple)):
        return [_plain_qa(v) for v in qa]
    if hasattr(qa, "to_dict"):
        try:
            return _plain_qa(qa.to_dict())
        except Exception:  # pragma: no cover - defensive
            return str(qa)
    return str(qa)


def _canonical(obj: Any) -> str:
    try:
        return canonical_json(obj)
    except Exception:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


# ---------------------------------------------------------------------------
# facts normalization
# ---------------------------------------------------------------------------

def _drop_excluded_fact_text(text: str) -> str:
    """Remove clauses that mention the excluded 7.2 制度支撑 topic from one fact."""
    raw = str(text or "").strip()
    if not raw or not _EXCLUDED_FACT_RE.search(raw):
        return raw
    has_period = raw.endswith("。")
    clauses = re.split(r"[；;]", raw)
    kept: list[str] = []
    for clause in clauses:
        c = clause.strip()
        if not c or _EXCLUDED_FACT_RE.search(c):
            continue
        kept.append(c.rstrip("。；;").strip())
    out = "；".join(x for x in kept if x)
    if out and (has_period or True):
        out += "。"
    return out


def _drop_excluded_facts(raw: Any) -> Any:
    if isinstance(raw, (list, tuple)):
        out: list[Any] = []
        for item in raw:
            if isinstance(item, str):
                cleaned = _drop_excluded_fact_text(item)
                if cleaned:
                    out.append(cleaned)
            elif isinstance(item, Mapping) and isinstance(item.get("summary"), str):
                cleaned = _drop_excluded_fact_text(item["summary"])
                if cleaned:
                    new_item = dict(item)
                    new_item["summary"] = cleaned
                    out.append(new_item)
            else:
                out.append(item)
        return out
    return raw


filter_excluded_facts = _drop_excluded_facts


def _normalize_summaries(raw: Any, section: str) -> tuple[list[str], list[ReplyIssue]]:
    issues: list[ReplyIssue] = []
    if raw is None:
        return [], issues
    if isinstance(raw, Mapping):
        issues.append(ReplyIssue(
            "ENUMERATED_INPUT",
            f"{section} 不得传入按章节映射的字典；请传入事实摘要列表，由程序合并为一段概述",
            section=section,
        ))
        return [], issues
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        issues.append(ReplyIssue(
            "FACT_INVALID", f"{section} 必须为摘要列表（list[str] 或 list[{{'summary': ...}}]）", section=section
        ))
        return [], issues
    out: list[str] = []
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            summary = item.strip()
        elif isinstance(item, Mapping):
            if "summary" not in item:
                issues.append(ReplyIssue(
                    "FACT_INVALID", f"{section}[{idx}] 缺少 summary 字段", section=section,
                    detail={"index": idx},
                ))
                continue
            if not isinstance(item.get("summary"), str):
                issues.append(ReplyIssue(
                    "FACT_INVALID", f"{section}[{idx}].summary 必须为字符串", section=section,
                    detail={"index": idx},
                ))
                continue
            summary = item["summary"].strip()
        else:
            issues.append(ReplyIssue(
                "FACT_INVALID", f"{section}[{idx}] 必须为字符串或含 summary 的对象", section=section,
                detail={"index": idx},
            ))
            continue
        if not summary:
            issues.append(ReplyIssue("EMPTY_FACT", f"{section}[{idx}] 摘要为空", section=section, detail={"index": idx}))
            continue
        if "\n" in summary or "\r" in summary:
            issues.append(ReplyIssue(
                "MULTILINE_FACT", f"{section}[{idx}] 摘要含换行；每段正文必须是一段话", section=section,
                detail={"index": idx},
            ))
            continue
        out.append(summary)
    return out, issues


def _join_summaries(summaries: list[str], section: str) -> tuple[str, list[ReplyIssue]]:
    issues: list[ReplyIssue] = []
    cleaned: list[str] = []
    for idx, s in enumerate(summaries):
        c = s.strip().rstrip("。；;").strip()
        if not c:
            issues.append(ReplyIssue("EMPTY_FACT", f"{section}[{idx}] 去除句末标点后为空", section=section))
            continue
        cleaned.append(c)
    if not cleaned:
        return "", issues
    joined = "；".join(cleaned)
    if joined and joined[-1] not in "。！？!?":
        joined += "。"
    return joined, issues


def _chapter_names(value: Any) -> list[str]:
    names: list[str] = []
    if value is None:
        return names
    if isinstance(value, (str, Mapping)):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return names
    for x in value:
        if isinstance(x, str):
            n = x.strip()
        elif isinstance(x, Mapping):
            n = x.get("chapter") or x.get("chapter_title") or x.get("title") or x.get("chapter_key") or ""
            n = str(n).strip()
        else:
            n = ""
        if n and n not in names:
            names.append(n)
    return names


def _rating_clause(rating_summary: Mapping[str, int], policy: ReplyPolicy) -> str:
    parts: list[str] = []
    for key in policy.rating_order:
        n = rating_summary.get(key, 0)
        if n:
            label = _RATING_LABELS.get(key, f"{key}级")
            parts.append(f"{label}{n}章")
    return "其中" + "、".join(parts) if parts else ""


def static_evaluation_qa(qa_facts: Mapping[str, Any]) -> dict[str, Any]:
    """Adapt a stage ``qc_evaluation`` mapping into single-static-evaluation QA facts.

    The returned object is complete input for ``ReplyBuilder`` (mode
    ``static_evaluation``): one evaluation text, the rule-fact counts and the
    issue chapters that must stay covered. It never calls a model or writes
    comments.
    """
    data = dict(qa_facts or {})
    if "evaluation" not in data and isinstance(data.get("qc_evaluation"), Mapping):
        data = dict(data["qc_evaluation"])
    sections = data.get("evaluation_sections")
    chapters: list[str] = []
    if isinstance(sections, Mapping):
        for item in sections.get("chapters") or []:
            if isinstance(item, Mapping) and str(item.get("chapter") or "").strip():
                chapters.append(str(item["chapter"]).strip())
    elif isinstance(sections, (list, tuple)):
        for item in sections:
            if isinstance(item, Mapping) and str(item.get("chapter") or "").strip():
                chapters.append(str(item["chapter"]).strip())
    active = data.get("active_count")
    if not isinstance(active, int) or isinstance(active, bool):
        active = data.get("authoritative_active_count", 0)
    if not isinstance(active, int) or isinstance(active, bool):
        active = 0
    deferred = data.get("deferred_count", 0)
    if not isinstance(deferred, int) or isinstance(deferred, bool):
        deferred = 0
    final_pass = data.get("final_quality_pass")
    if not isinstance(final_pass, bool):
        final_pass = bool(active == 0 and deferred == 0 and data.get("full_rules") is True)
    return {
        "mode": "static_evaluation",
        "evaluation": str(data.get("evaluation") or ""),
        "active_count": active,
        "deferred_count": deferred,
        "required_chapters": chapters,
        "final_quality_pass": final_pass,
        "stage": data.get("stage"),
    }


def _looks_like_static_evaluation(body: str) -> bool:
    return bool(re.search(r"需改进|本阶段范围内符合要求|本次全量质检|符合规范要求|后续对象尚未校验", body))


def _analyze_static_evaluation(data: Mapping[str, Any], policy: ReplyPolicy) -> tuple[list[ReplyIssue], dict[str, Any] | None]:
    from .collaboration_quality import validate_static_evaluation

    issues: list[ReplyIssue] = []
    for bad_key in ("evaluations", "evaluation_list", "reviews", "comments"):
        if data.get(bad_key):
            issues.append(ReplyIssue("QA_MULTIPLE_EVALUATIONS",
                                     f"仅允许一条静态总评，不接受 {bad_key} 多条评价/评论", section="qa"))
    if issues:
        return issues, None
    evaluation = data.get("evaluation")
    if not isinstance(evaluation, str) or not evaluation.strip():
        return [ReplyIssue("QA_EVALUATION_MISSING", "静态总评缺少 evaluation 文本", section="qa")], None
    body = evaluation.strip()
    sections = data.get("evaluation_sections")
    chapters: list[str] = []
    if isinstance(sections, Mapping):
        for item in sections.get("chapters") or []:
            if isinstance(item, Mapping) and str(item.get("chapter") or "").strip():
                chapters.append(str(item["chapter"]).strip())
    elif isinstance(sections, (list, tuple)):
        for item in sections:
            if isinstance(item, Mapping) and str(item.get("chapter") or "").strip():
                chapters.append(str(item["chapter"]).strip())
    for item in data.get("required_chapters") or []:
        if str(item or "").strip() and str(item).strip() not in chapters:
            chapters.append(str(item).strip())

    active = data.get("active_count")
    if not isinstance(active, int) or isinstance(active, bool) or active < 0:
        if "active_count" in data and data.get("active_count") is not None:
            return [ReplyIssue("QA_FACT_INVALID", "qa.active_count 必须为非负整数", section="qa")], None
        active = data.get("authoritative_active_count", 0)
        if not isinstance(active, int) or isinstance(active, bool) or active < 0:
            return [ReplyIssue("QA_FACT_INVALID", "qa.active_count 必须为非负整数", section="qa")], None
    deferred = data.get("deferred_count", 0)
    if deferred is None:
        deferred = 0
    if not isinstance(deferred, int) or isinstance(deferred, bool) or deferred < 0:
        return [ReplyIssue("QA_FACT_INVALID", "qa.deferred_count 必须为非负整数", section="qa")], None
    final_pass = data.get("final_quality_pass")
    if final_pass is not None and not isinstance(final_pass, bool):
        return [ReplyIssue("QA_FACT_INVALID", "qa.final_quality_pass 必须为布尔值", section="qa")], None
    if final_pass is None:
        stage = str(data.get("stage") or "").strip().lower().replace("stage", "")
        if stage in ("1", "2"):
            final_pass = False
        elif stage == "3" or data.get("full_rules") is True or str(data.get("status") or "") in (
                "final", "final_for_user_review", "finalized"):
            final_pass = bool(active == 0 and deferred == 0)
        else:
            # Minimal facts without stage/final flag: counts still govern
            # active/deferred claims; full-pass wording is allowed only when
            # both counts are zero.
            final_pass = bool(active == 0 and deferred == 0)
    if active > 0 and final_pass:
        return [ReplyIssue("QA_FACTS_INCONSISTENT",
                           "active_count>0 时 final_quality_pass 不得为 True（规则结论不得被评价文字覆盖）", section="qa")], None
    if deferred > 0 and final_pass:
        return [ReplyIssue("QA_FACTS_INCONSISTENT",
                           "deferred_count>0 时 final_quality_pass 不得为 True（deferred 不记为通过）", section="qa")], None

    validation = validate_static_evaluation(
        body, active_count=active, deferred_count=deferred,
        required_chapters=chapters, final_quality_pass=final_pass,
    )
    for item in validation:
        issues.append(ReplyIssue("QA_" + str(item.get("code") or "EVALUATION_INVALID"),
                                 str(item.get("message") or "静态总评不合格"), section="qa"))
    if issues:
        return issues, None
    info = {
        "mode": "static_evaluation",
        "body": body,
        "evaluation": body,
        "active_count": active,
        "deferred_count": deferred,
        "final_quality_pass": bool(final_pass),
        "required_chapters": chapters,
    }
    return [], info


def _analyze_qa(qa: Any, policy: ReplyPolicy) -> tuple[list[ReplyIssue], dict[str, Any] | None]:
    """Validate qa facts and deterministically render the QA paragraph from them."""
    if qa is None:
        return [ReplyIssue("QA_MISSING", "缺少质检事实（qa）", section="qa")], None
    if isinstance(qa, Mapping):
        data = dict(qa)
    elif hasattr(qa, "to_dict"):
        try:
            data = dict(qa.to_dict())
        except Exception:
            data = None
    else:
        data = None
    if not isinstance(data, Mapping):
        return [ReplyIssue("QA_FACT_INVALID", "质检事实必须为对象", section="qa")], None

    if data.get("mode"):
        mode = data.get("mode")
    elif data.get("fallback") == "format_self_check":
        mode = "format_self_check"
    elif data.get("evaluation") and "total_chapters" not in data:
        mode = "static_evaluation"
    else:
        mode = "comments"
    if mode not in ("comments", "format_self_check", "static_evaluation"):
        return [ReplyIssue("QA_FACT_INVALID", f"未知质检模式：{mode}", section="qa")], None

    if mode == "static_evaluation":
        return _analyze_static_evaluation(data, policy)

    if mode == "format_self_check":
        fc = data.get("format_check")
        if not isinstance(fc, Mapping) or not isinstance(fc.get("summary"), str) or not fc["summary"].strip():
            return [ReplyIssue("QA_FACT_INVALID", "格式自检回退缺少 format_check.summary", section="qa")], None
        passed = fc.get("passed", True)
        if not isinstance(passed, bool):
            return [ReplyIssue("QA_FACT_INVALID", "format_check.passed 必须为布尔值", section="qa")], None
        summary = fc["summary"].strip()
        body = "格式自检：" + summary.rstrip("。；;") + "。"
        if not passed:
            body = f"{policy.red_marker} {body}"
        return [], {"mode": mode, "body": body, "passed": passed, "summary": summary, "complete": None}

    issues: list[ReplyIssue] = []
    active = data.get("active_count")
    total = data.get("total_chapters")
    if isinstance(active, bool) or not isinstance(active, int) or active < 0:
        issues.append(ReplyIssue("QA_FACT_INVALID", "qa.active_count 必须为非负整数", section="qa"))
    if isinstance(total, bool) or not isinstance(total, int) or total < 1:
        issues.append(ReplyIssue("QA_FACT_INVALID", "qa.total_chapters 必须为正整数", section="qa"))
    if issues:
        return issues, None
    assert isinstance(active, int) and isinstance(total, int)

    missing = _chapter_names(data.get("missing_chapters"))
    failed = _chapter_names(data.get("failed_chapters"))

    covered = data.get("covered_chapters")
    covered_count: int | None
    if isinstance(covered, (list, tuple)):
        covered_count = len(_chapter_names(covered))
    elif isinstance(covered, int) and not isinstance(covered, bool):
        covered_count = covered
    elif isinstance(data.get("covered_count"), int) and not isinstance(data.get("covered_count"), bool):
        covered_count = data["covered_count"]
    else:
        covered_count = active if active <= total else None
    if covered_count is None or covered_count < 0 or covered_count > total:
        return [ReplyIssue(
            "QA_FACT_INVALID",
            "active_count 超过 total_chapters 时必须提供有效的 covered_chapters/covered_count",
            section="qa",
        )], None
    duplicates = active - covered_count
    if duplicates < 0:
        return [ReplyIssue(
            "QA_FACTS_INCONSISTENT",
            f"active_count({active}) 小于已覆盖章节数({covered_count})",
            section="qa",
        )], None

    raw_rs = data.get("rating_summary") or {}
    if not isinstance(raw_rs, Mapping):
        return [ReplyIssue("QA_FACT_INVALID", "qa.rating_summary 必须为对象", section="qa")], None
    rating_summary: dict[str, int] = {}
    rs_issues: list[ReplyIssue] = []
    for k, v in raw_rs.items():
        if k not in policy.rating_order:
            rs_issues.append(ReplyIssue(
                "QA_RATING_MISMATCH", f"rating_summary 键 {k!r} 不在评价枚举 {list(policy.rating_order)} 内", section="qa"
            ))
            continue
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            rs_issues.append(ReplyIssue("QA_FACT_INVALID", f"rating_summary[{k!r}] 必须为非负整数", section="qa"))
            continue
        rating_summary[str(k)] = v
    if rs_issues:
        return rs_issues, None
    if rating_summary and sum(rating_summary.values()) != active:
        return [ReplyIssue(
            "QA_RATING_MISMATCH",
            f"rating_summary 合计 {sum(rating_summary.values())} 与 active_count {active} 不一致",
            section="qa",
        )], None

    complete = (active == total and covered_count == total and not missing and not failed and duplicates == 0)
    status = data.get("status")
    if status in ("complete", "incomplete"):
        if (status == "complete") != complete:
            return [ReplyIssue(
                "QA_FACTS_INCONSISTENT",
                f"status={status} 与计数事实不一致（active={active}, total={total}, covered={covered_count}, "
                f"missing={missing}, failed={failed}）",
                section="qa",
            )], None
    elif status == "empty":
        return [ReplyIssue("QA_FACTS_INCONSISTENT", "total_chapters>0 时 status 不能为 empty", section="qa")], None

    undisclosed: list[str] = []
    for n in missing + failed:
        if n not in undisclosed:
            undisclosed.append(n)
    rclause = _rating_clause(rating_summary, policy)

    if complete:
        body = f"{policy.green_marker} 质检批注 {active}/{total} 章已发布"
        if rclause:
            body += "，" + rclause
        body += "。"
    elif duplicates > 0:
        body = (
            f"{policy.red_marker} 质检批注 active 共{active}条，覆盖{covered_count}/{total}章，"
            f"重复{duplicates}条待清理"
        )
        if rclause:
            body += "，" + rclause
        body += "。"
    elif active == total:
        body = (
            f"{policy.red_marker} 质检批注 {active}/{total} 章已发布，"
            f"但{'、'.join(undisclosed or missing)}本轮质检未完成"
        )
        if rclause:
            body += "，" + rclause
        body += "。"
    else:
        body = f"{policy.red_marker} 质检批注 {active}/{total} 章已发布"
        if undisclosed:
            body += "，未发布：" + "、".join(undisclosed)
        else:
            body += f"，尚有{total - active}章未发布"
        if rclause:
            body += "，" + rclause
        body += "。"

    info = {
        "mode": mode,
        "body": body,
        "complete": complete,
        "active_count": active,
        "total_chapters": total,
        "covered_count": covered_count,
        "duplicates": duplicates,
        "missing": missing,
        "failed": failed,
        "undisclosed": undisclosed,
        "rating_summary": rating_summary,
        "rating_clause": rclause,
    }
    return [], info


def _prepare_facts(facts: Any, policy: ReplyPolicy) -> tuple[dict[str, Any] | None, list[ReplyIssue]]:
    issues: list[ReplyIssue] = []
    if isinstance(facts, ReplyFacts):
        f = facts
    elif isinstance(facts, Mapping):
        f = ReplyFacts(
            flow_title=facts.get("flow_title", "") if facts.get("flow_title") is not None else "",
            doc_url=facts.get("doc_url", "") if facts.get("doc_url") is not None else "",
            completed=facts.get("completed", ()),
            pending=facts.get("pending", ()),
            qa=facts.get("qa"),
        )
    else:
        return None, [ReplyIssue("INVALID_FACTS", "facts 必须为 ReplyFacts 或映射对象")]

    if not isinstance(f.flow_title, str) or not f.flow_title.strip():
        issues.append(ReplyIssue("MISSING_TITLE", "缺少流程标题 flow_title"))
    elif "\n" in f.flow_title or "\r" in f.flow_title:
        issues.append(ReplyIssue("TITLE_INVALID", "flow_title 不得包含换行"))
    elif not _core_title(f.flow_title):
        issues.append(ReplyIssue("TITLE_INVALID", "flow_title 去除书名号/流程文件后缀后为空"))

    if not isinstance(f.doc_url, str) or not f.doc_url.strip():
        issues.append(ReplyIssue("MISSING_LINK", "缺少在线文档短链接 doc_url", section="header"))
    else:
        problem = _url_problem(f.doc_url)
        if problem:
            issues.append(ReplyIssue("INVALID_LINK", problem, section="header", detail={"doc_url": f.doc_url}))

    comp_summaries, comp_issues = _normalize_summaries(f.completed, "completed")
    pend_summaries, pend_issues = _normalize_summaries(f.pending, "pending")
    issues.extend(comp_issues)
    issues.extend(pend_issues)
    completed_body, comp_join_issues = _join_summaries(comp_summaries, "completed")
    pending_body, pend_join_issues = _join_summaries(pend_summaries, "pending")
    issues.extend(comp_join_issues)
    issues.extend(pend_join_issues)

    qa_issues, qa_info = _analyze_qa(f.qa, policy)
    issues.extend(qa_issues)

    if issues:
        return None, issues

    assert qa_info is not None
    norm = {
        "flow_title": f.flow_title.strip(),
        "core_title": _core_title(f.flow_title),
        "doc_url": f.doc_url.strip(),
        "completed_summaries": comp_summaries,
        "pending_summaries": pend_summaries,
        "completed_body": completed_body,
        "pending_body": pending_body,
        "qa_info": qa_info,
        "qa": _plain_qa(f.qa),
    }
    return norm, []


# ---------------------------------------------------------------------------
# forbidden / shape scanning
# ---------------------------------------------------------------------------

def _forbidden_issues(text: str, policy: ReplyPolicy, section: str = "") -> list[ReplyIssue]:
    """Scan visible reply text (URL targets excluded) against the configured policy."""
    visible = re.sub(r"\]\([^)]*\)", "]()", text)
    visible = re.sub(r"https?://[^\s)\]]+", "", visible)
    found: list[ReplyIssue] = []
    seen: set[str] = set()

    for term in policy.forbidden_ascii:
        if not term:
            continue
        pat = r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])"
        if re.search(pat, visible, re.I) and term.casefold() not in seen:
            seen.add(term.casefold())
            found.append(ReplyIssue(
                "FORBIDDEN_TERM", f"出现禁用工程词/内部词：{term}", section=section,
                detail={"term": term, "kind": "ascii_word"},
            ))

    folded = visible.casefold()
    for term in policy.forbidden_substrings:
        if not term:
            continue
        if term.casefold() in folded and term.casefold() not in seen:
            seen.add(term.casefold())
            found.append(ReplyIssue(
                "FORBIDDEN_TERM", f"出现禁用词：{term}", section=section,
                detail={"term": term, "kind": "substring"},
            ))

    for pat in policy.forbidden_regexes:
        for m in re.finditer(pat, visible):
            key = m.group(0).casefold()
            if key in seen:
                continue
            seen.add(key)
            found.append(ReplyIssue(
                "FORBIDDEN_TERM", f"出现禁止的版本号/模式：{m.group(0)}", section=section,
                detail={"term": m.group(0), "kind": "regex"},
            ))

    for pat in policy.forbidden_label_patterns:
        m = re.search(pat, visible)
        if m:
            label = re.sub(r"[\s:：。；]", "", m.group(0))
            key = "label:" + label
            if key not in seen:
                seen.add(key)
                found.append(ReplyIssue(
                    "FORBIDDEN_TERM", f"出现旧确认清单式标签：{label}", section=section,
                    detail={"term": label, "kind": "label"},
                ))
    return found


def _body_shape_issues(body: str, section: str) -> list[ReplyIssue]:
    issues: list[ReplyIssue] = []
    if "\n" in body.strip():
        issues.append(ReplyIssue("PARAGRAPH_COUNT", "每段正文必须为一段话（不得换行分段）", section=section))
    if _TABLE_LINE_RE.search(body) or _TABLE_SEP_RE.search(body) or body.count("|") >= 2:
        issues.append(ReplyIssue("LIST_OR_TABLE", "回复禁止表格", section=section))
    if _LINE_BULLET_RE.search(body) or len(_INLINE_LIST_RE.findall(body)) >= 2 or len(_INLINE_BULLET_RE.findall(body)) >= 2:
        issues.append(ReplyIssue("LIST_OR_TABLE", "回复禁止列点/编号列表", section=section))
    # "不按章节罗列" applies to completed/pending summaries; the QA paragraph may
    # legitimately name several missing/failed chapters from qa_facts.
    if section != "qa" and (len(_CHAPTER_NUM_RE.findall(body)) >= 2 or len(_CN_OR_NUM_ITEM_RE.findall(body)) >= 2):
        issues.append(ReplyIssue("ENUMERATED_BY_CHAPTER", "回复不得按章节罗列", section=section))
    if re.search(r"[?？]", body):
        issues.append(ReplyIssue("QUESTION_NOT_ALLOWED", "回复不得向用户提问", section=section))
    return issues


def _parse_sections(reply_md: str, policy: ReplyPolicy) -> tuple[list[str], dict[str, tuple[str, str]]]:
    """Parse blocks after header -> (seen keys, {key: (title, body)}). Tolerant helper."""
    raw = str(reply_md or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return [], {}
    blocks = re.split(r"\n[ \t]*\n", raw)
    titles = {policy.completed_title: "completed", policy.pending_title: "pending", policy.qa_title: "qa"}
    seen: list[str] = []
    parsed: dict[str, tuple[str, str]] = {}
    for block in blocks[1:]:
        lines = block.split("\n")
        first = lines[0].strip()
        m = re.fullmatch(r"\*\*([^*\n]+)\*\*", first)
        if not m:
            continue
        key = titles.get(m.group(1).strip())
        if not key or key in parsed:
            continue
        seen.append(key)
        body = "\n".join(lines[1:]).strip()
        parsed[key] = (m.group(1).strip(), body)
    return seen, parsed


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------

def _validate(text: str, facts: Any, policy: ReplyPolicy) -> list[ReplyIssue]:
    if not isinstance(text, str) or not text.strip():
        return [ReplyIssue("EMPTY_REPLY", "回复为空")]
    norm: dict[str, Any] | None = None
    issues: list[ReplyIssue] = []
    if facts is not None:
        norm, fact_issues = _prepare_facts(facts, policy)
        issues.extend(fact_issues)

    raw = text.replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"\n[ \t]*\n[ \t]*\n", raw.strip()):
        issues.append(ReplyIssue("UNSTABLE_MARKDOWN", "存在连续空行/散乱空行"))
    stripped = raw.strip()
    blocks = re.split(r"\n[ \t]*\n", stripped) if stripped else []
    if not blocks:
        issues.append(ReplyIssue("EMPTY_REPLY", "回复为空"))
        return issues
    header_lines = blocks[0].split("\n")
    header = header_lines[0].strip()
    if len(header_lines) != 1:
        issues.append(ReplyIssue("HEADER_FORMAT", "标题行必须独占首行", section="header"))
    titles = {policy.completed_title: "completed", policy.pending_title: "pending", policy.qa_title: "qa"}
    legacy_check = {t.strip().strip("#*：: ") for t in [header] + [b.split("\n")[0].strip() for b in blocks[1:]]}
    for lbl in legacy_check:
        if lbl in LEGACY_HEADINGS:
            issues.append(ReplyIssue("LEGACY_STRUCTURE", f"出现旧四段/五段结构标题：{lbl}", section="header"))

    # ---- header: bold title + current online doc link (outside sections) ----
    header_links = re.findall(r"\[([^\]]*)\]\(([^)]*)\)", header)
    if not header_links:
        if re.search(r"https?://", stripped):
            issues.append(ReplyIssue("LINK_NOT_IN_HEADER", "在线链接必须位于段外标题行，不得放在正文段内", section="header"))
        else:
            issues.append(ReplyIssue("MISSING_LINK", "缺少当前在线文档短链接", section="header"))
    else:
        target = header_links[0][1]
        problem = _url_problem(target)
        if problem:
            issues.append(ReplyIssue("INVALID_LINK", problem, section="header", detail={"url": target}))
        if len(header_links) > 1:
            issues.append(ReplyIssue("EXTRA_LINK", "标题行只允许一个当前在线文档链接", section="header"))
    bold_title = re.search(r"\*\*([^*\n]+)\*\*", header)
    if not bold_title:
        issues.append(ReplyIssue("HEADER_FORMAT", "标题行缺少加粗标题", section="header"))
    elif "流程文件" not in bold_title.group(1):
        issues.append(ReplyIssue("TITLE_MISMATCH", "标题应包含流程文件标题（《流程名》流程文件）", section="header"))

    if norm is not None:
        expected_header = _build_header(norm, policy)
        if header != expected_header:
            if header_links and header_links[0][1].strip() != norm["doc_url"]:
                issues.append(ReplyIssue(
                    "LINK_MISMATCH", "回复链接与事实中的当前在线文档短链接不一致", section="header",
                    detail={"expected": norm["doc_url"], "actual": header_links[0][1].strip()},
                ))
            if norm["core_title"] not in header:
                issues.append(ReplyIssue(
                    "TITLE_MISMATCH", "回复标题与事实中的流程标题不一致", section="header",
                    detail={"expected": norm["core_title"]},
                ))
            issues.append(ReplyIssue("HEADER_FORMAT", "标题行与规范格式不一致", section="header"))
    elif not header_links:
        pass  # already reported MISSING_LINK / LINK_NOT_IN_HEADER

    if re.search(r"https?://", "\n\n".join(blocks[1:])):
        issues.append(ReplyIssue("EXTRA_LINK", "正文段内不得出现链接；只给标题行的当前在线文档链接"))

    # ---- parse section blocks ----
    seen: list[str] = []
    parsed: dict[str, tuple[str, str]] = {}
    for block in blocks[1:]:
        lines = block.split("\n")
        first = lines[0].strip()
        if first.startswith("#"):
            issues.append(ReplyIssue("LEGACY_STRUCTURE", "不得使用 Markdown 标题/旧版结构；每段使用加粗小标题", section="unknown"))
            continue
        m = re.fullmatch(r"\*\*([^*\n]+)\*\*", first)
        if not m:
            plain = first.strip("#*：: ")
            if first.startswith("**") and (plain in LEGACY_HEADINGS or first.endswith("**")):
                issues.append(ReplyIssue("LEGACY_STRUCTURE" if plain in LEGACY_HEADINGS else "UNKNOWN_SECTION",
                                         f"非规范小标题：{plain}", section="unknown"))
            else:
                issues.append(ReplyIssue("UNKNOWN_SECTION", f"非规范段落小标题：{plain[:40]}", section="unknown"))
            continue
        title = m.group(1).strip()
        if title in LEGACY_HEADINGS:
            issues.append(ReplyIssue("LEGACY_STRUCTURE", f"出现旧四段/五段结构标题：{title}", section="unknown"))
            continue
        key = titles.get(title)
        if key is None:
            issues.append(ReplyIssue("UNKNOWN_SECTION", f"未知段落小标题：{title}", section="unknown"))
            continue
        if key in parsed:
            issues.append(ReplyIssue("SECTION_DUPLICATE", f"段落重复：{title}", section=key))
            continue
        seen.append(key)
        if len(lines) < 2 or not lines[1].strip():
            issues.append(ReplyIssue("SECTION_EMPTY", f"段落「{title}」缺少正文", section=key))
            parsed[key] = (title, "")
            continue
        if len(lines) > 2:
            issues.append(ReplyIssue(
                "PARAGRAPH_COUNT", f"段落「{title}」正文必须为一段话（发现 {len(lines) - 1} 行）", section=key
            ))
        body = "\n".join(lines[1:]).strip()
        parsed[key] = (title, body)
        n = count_chars(body)
        limit = policy.max_chars_per_section
        if key == "qa":
            static_qa = bool(norm is not None and norm.get("qa_info", {}).get("mode") == "static_evaluation")
            if static_qa or (norm is None and _looks_like_static_evaluation(body)):
                limit = policy.max_static_evaluation_chars
        if n > limit:
            issues.append(ReplyIssue(
                "SECTION_TOO_LONG",
                f"段落「{title}」正文 {n} 字，超过上限 {limit} 字",
                section=key,
                detail={"chars": n, "limit": limit},
            ))
        issues.extend(_body_shape_issues(body, key))

    # ---- order / required qa ----
    order = {"completed": 0, "pending": 1, "qa": 2}
    seq = [order[k] for k in seen]
    if seq != sorted(seq):
        issues.append(ReplyIssue("SECTION_ORDER", "三段顺序必须为：新增／修改内容 → 需澄清／确认内容 → 质检情况"))
    if "qa" not in parsed:
        issues.append(ReplyIssue("SECTION_MISSING", "缺少质检情况段", section="qa"))

    # ---- forbidden terms across visible reply ----
    issues.extend(_forbidden_issues(stripped, policy))

    # ---- facts cross-checks ----
    if norm is not None:
        for key, expected in (("completed", norm["completed_body"]), ("pending", norm["pending_body"])):
            present = key in parsed
            if expected and not present:
                issues.append(ReplyIssue("SECTION_MISSING", f"事实中存在 {key} 摘要但回复缺少对应段落", section=key))
            if expected and present and parsed[key][1] != expected:
                issues.append(ReplyIssue(
                    "FACT_MISMATCH", f"段落「{titles_rev(key, policy)}」与事实摘要不一致（不得增删改事实）", section=key
                ))
            if not expected and present:
                issues.append(ReplyIssue(
                    "SECTION_UNEXPECTED", f"事实中无 {key} 内容却出现该段（无内容段应连同小标题整段省略）", section=key
                ))
        qa_info = norm["qa_info"]
        if "qa" in parsed:
            qbody = parsed["qa"][1]
            issues.extend(_check_qa_text(qbody, qa_info, policy))
            if qbody != qa_info["body"]:
                issues.append(ReplyIssue("QA_FACT_MISMATCH", "质检情况段与传入质检事实不一致", section="qa"))
    return _dedupe_issues(issues)


def titles_rev(key: str, policy: ReplyPolicy) -> str:
    return policy.section_titles()[key]


def _dedupe_issues(issues: list[ReplyIssue]) -> list[ReplyIssue]:
    out: list[ReplyIssue] = []
    seen: set[tuple[str, str, str]] = set()
    for i in issues:
        k = (i.code, i.section, i.message)
        if k in seen:
            continue
        seen.add(k)
        out.append(i)
    return out


def _check_qa_text(body: str, info: dict[str, Any], policy: ReplyPolicy) -> list[ReplyIssue]:
    issues: list[ReplyIssue] = []
    if info.get("mode") == "static_evaluation":
        from .collaboration_quality import validate_static_evaluation
        for item in validate_static_evaluation(
                body, active_count=info.get("active_count", 0),
                deferred_count=info.get("deferred_count", 0),
                required_chapters=info.get("required_chapters") or (),
                final_quality_pass=info.get("final_quality_pass")):
            issues.append(ReplyIssue("QA_" + str(item.get("code") or "EVALUATION_INVALID"),
                                     str(item.get("message") or "静态总评不合格"), section="qa"))
        return issues
    if info["mode"] == "format_self_check":
        if "格式自检" not in body:
            issues.append(ReplyIssue("QA_FACT_MISMATCH", "无批注回退时质检段必须明确说明为格式自检", section="qa"))
        if re.search(r"\d+\s*/\s*\d+", body) or re.search(r"\d+\s*(?:条|章)?\s*批注", body):
            issues.append(ReplyIssue("QA_COUNT_MISMATCH", "格式自检回退不得伪称批注计数", section="qa"))
        if not info["passed"] and policy.red_marker not in body:
            issues.append(ReplyIssue("QA_STATUS_MISMATCH", "格式自检未通过时必须标红", section="qa"))
        if info["passed"] and policy.red_marker in body:
            issues.append(ReplyIssue("QA_STATUS_MISMATCH", "格式自检通过时不得标红", section="qa"))
        if info["summary"] not in body:
            issues.append(ReplyIssue("QA_FACT_MISMATCH", "格式自检段与事实摘要不一致", section="qa"))
        return issues

    active = info["active_count"]
    total = info["total_chapters"]
    covered = info["covered_count"]
    duplicates = info["duplicates"]

    pairs = [(int(a), int(b)) for a, b in re.findall(r"(\d+)\s*/\s*(\d+)", body)]
    exp_pair = (covered, total) if duplicates > 0 else (active, total)
    if not pairs or any(p != exp_pair for p in pairs):
        issues.append(ReplyIssue(
            "QA_COUNT_MISMATCH",
            f"质检计数与真实批注计数不一致：事实 {exp_pair[0]}/{exp_pair[1]}，文本 {pairs or '未给出'}",
            section="qa",
            detail={"expected": f"{exp_pair[0]}/{exp_pair[1]}", "actual": [f"{a}/{b}" for a, b in pairs]},
        ))
    for m in re.finditer(r"(\d+)\s*(?:条|章)?\s*(?:active\s*)?批注", body):
        n_claim = int(m.group(1))
        if n_claim != active:
            issues.append(ReplyIssue(
                "QA_COUNT_MISMATCH",
                f"文本声称 {n_claim} 条批注，但真实 active 数为 {active}",
                section="qa", detail={"claimed": n_claim, "actual_active": active},
            ))
    if info.get("rating_summary"):
        rs = info["rating_summary"]
        for label, key in (("高风险", "高"), ("中风险", "中"), ("低风险", "低")):
            for m in re.finditer(re.escape(label) + r"\s*(\d+)\s*章", body):
                if int(m.group(1)) != rs.get(key, 0):
                    issues.append(ReplyIssue(
                        "QA_RATING_MISMATCH", f"文本「{label}{m.group(1)}章」与事实 {rs.get(key, 0)} 不一致", section="qa"
                    ))
    has_red = policy.red_marker in body
    has_green = policy.green_marker in body
    if info["complete"]:
        if not has_green or has_red:
            issues.append(ReplyIssue("QA_STATUS_MISMATCH", "全部已发时必须标绿且不得标红", section="qa"))
    else:
        if not has_red or has_green:
            issues.append(ReplyIssue("QA_STATUS_MISMATCH", "未全发/存在重复时必须标红且不得标绿", section="qa"))
        for name in info.get("undisclosed", []):
            if name not in body:
                issues.append(ReplyIssue("QA_FACT_MISMATCH", f"未说明缺失/失败章节：{name}", section="qa"))
    return issues


def validate_reply(text: str, facts: Any = None, policy: ReplyPolicy | None = None) -> list[ReplyIssue]:
    """Validate a reply text; optionally cross-check against the exact facts used.

    Returns a list of ``ReplyIssue`` (empty list == valid). Never raises for
    content problems. With ``facts`` supplied, the QA count/status and the
    completed/pending bodies are checked against facts (no fabricated numbers,
    no invented/omitted facts).
    """
    policy = policy or ReplyPolicy()
    return _validate(text, facts, policy)


def assert_valid_reply(text: str, facts: Any = None, policy: ReplyPolicy | None = None) -> str:
    issues = validate_reply(text, facts, policy)
    if issues:
        raise ReplyValidationError(issues)
    return text


# ---------------------------------------------------------------------------
# builder
# ---------------------------------------------------------------------------

def _build_header(norm: Mapping[str, Any], policy: ReplyPolicy) -> str:
    return f"**《{norm['core_title']}》流程文件** [{policy.link_text}]({norm['doc_url']})"


def _render_text(norm: Mapping[str, Any], policy: ReplyPolicy) -> str:
    blocks: list[str] = [_build_header(norm, policy)]
    if norm["completed_body"]:
        blocks.append(f"**{policy.completed_title}**\n{norm['completed_body']}")
    if norm["pending_body"]:
        blocks.append(f"**{policy.pending_title}**\n{norm['pending_body']}")
    blocks.append(f"**{policy.qa_title}**\n{norm['qa_info']['body']}")
    return "\n\n".join(blocks)


def _facts_digest(norm: Mapping[str, Any]) -> str:
    payload = {
        "flow_title": norm["flow_title"],
        "doc_url": norm["doc_url"],
        "completed": norm["completed_summaries"],
        "pending": norm["pending_summaries"],
        "qa": norm["qa"],
    }
    return sha256_hex(_canonical(payload).encode("utf-8"))


class ReplyBuilder:
    """Deterministic programmatic reply assembler (no network, no randomness)."""

    def __init__(self, policy: ReplyPolicy | None = None, *, forbidden: Iterable[str] | None = None):
        p = policy or ReplyPolicy()
        if forbidden:
            p = p.with_forbidden(forbidden)
        self.policy = p

    # -- public API ---------------------------------------------------------
    def build_result(self, facts: Any) -> ReplyBuildResult:
        """Assemble and validate; returns structured result, never fabricates text."""
        norm, fact_issues = _prepare_facts(facts, self.policy)
        if fact_issues or norm is None:
            return ReplyBuildResult(ok=False, text=None, issues=tuple(fact_issues))
        candidate = _render_text(norm, self.policy)
        counts = {k: count_chars(b) for k, b in (("completed", norm["completed_body"]), ("pending", norm["pending_body"]), ("qa", norm["qa_info"]["body"])) if b}
        digest = _facts_digest(norm)
        issues = _validate(candidate, facts, self.policy)
        if issues:
            return ReplyBuildResult(ok=False, text=None, issues=tuple(issues), section_counts=counts, facts_digest=digest)
        return ReplyBuildResult(ok=True, text=candidate, issues=(), section_counts=counts, facts_digest=digest)

    def build(self, facts: Any) -> str:
        """Return reply_md or raise ``ReplyValidationError`` with structured issues."""
        res = self.build_result(facts)
        if not res.ok or res.text is None:
            raise ReplyValidationError(res.issues)
        return res.text

    render = build

    def try_build(self, facts: Any) -> ReplyBuildResult:
        return self.build_result(facts)

    def validate(self, text: str, facts: Any = None) -> list[ReplyIssue]:
        return validate_reply(text, facts, self.policy)

    def count(self, reply_md: str) -> dict[str, int]:
        return count_section_chars(reply_md, self.policy)


# ---------------------------------------------------------------------------
# selftest / CLI
# ---------------------------------------------------------------------------

def selftest() -> dict[str, Any]:
    """Deterministic offline self-test used by ``python -m flow_expert_core.reply --selftest``."""
    builder = ReplyBuilder()
    facts = {
        "flow_title": "示例流程",
        "doc_url": "https://example.feishu.cn/docx/SelftestDoc01",
        "completed": [
            {"summary": "梳理业务定义与适用范围，补齐关键风险控制点与角色职责"},
            {"summary": "更新活动说明与绩效指标，并同步场景清单、流程图和支撑表"},
        ],
        "pending": [{"summary": "活动001的责任角色在场景清单与活动说明中不一致，待业务确认后统一"}],
        "qa": {
            "active_count": 7,
            "total_chapters": 7,
            "covered_chapters": [f"第{i}章" for i in range(1, 8)],
            "missing_chapters": [],
            "failed_chapters": [],
            "rating_summary": {"高": 1, "中": 2, "低": 4},
            "status": "complete",
        },
    }
    text1 = builder.build(facts)
    text2 = builder.build(facts)
    issues = validate_reply(text1, facts)
    counts = builder.count(text1)
    # required red: a lying QA text (claims 0 comments while facts say 7 active) must be rejected
    lying = text1.replace("质检批注 7/7 章已发布", "质检批注 0 条")
    lying_issues = validate_reply(lying, facts)
    red_ok = any(i.code == "QA_COUNT_MISMATCH" for i in lying_issues)
    overlong = dict(facts, completed=[{"summary": "甲" * 200}])
    over_issues = builder.build_result(overlong).issues
    over_ok = any(i.code == "SECTION_TOO_LONG" for i in over_issues)
    checks = {
        "deterministic": text1 == text2,
        "valid_no_issues": not issues,
        "all_sections_within_limit": all(v <= builder.policy.max_chars_per_section for v in counts.values()),
        "three_sections_present": all(t in text1 for t in ("**新增／修改内容**", "**需澄清／确认内容**", "**质检情况**")),
        "lying_qa_rejected": red_ok,
        "overlong_rejected": over_ok,
    }
    return {
        "schema": "flow.expert.reply.selftest/1.0",
        "ok": all(checks.values()),
        "checks": checks,
        "section_counts": counts,
        "reply_sha256": sha256_hex(text1.encode("utf-8")),
        "sample_reply": text1,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m flow_expert_core.reply", description="ReplyBuilder CLI (offline)")
    ap.add_argument("--selftest", action="store_true", help="run deterministic built-in self-test")
    ap.add_argument("--facts", help="path to a ReplyFacts JSON file; print validated reply_md or structured errors")
    args = ap.parse_args(argv)
    if args.selftest:
        res = selftest()
        print(json.dumps(res, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if res["ok"] else 1
    if args.facts:
        try:
            raw = json.loads(open(args.facts, encoding="utf-8").read())
        except Exception as exc:
            print(json.dumps({"ok": False, "issues": [{"code": "FACTS_UNREADABLE", "message": str(exc)}]}, ensure_ascii=False))
            return 2
        res = ReplyBuilder().build_result(raw)
        if res.ok:
            print(res.text)
            return 0
        print(json.dumps({"ok": False, "issues": [i.to_dict() for i in res.issues]}, ensure_ascii=False, indent=2))
        return 2
    ap.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
