# -*- coding: utf-8 -*-
"""User-provided quality standard assets (UAT-R10) as the single product source.

The three files under ``flow_expert_core/standards/`` are verbatim copies of the
user's 《流程文件质量管理参考规范》 assets (read-only source: the old
flow-expert checkout; copied once, never modified there):

  * quality-standard.md        — 规范全文
  * quality-rules.json         — 结构化规则库 Q-ZZ-01..03 / Q-SJ-01..15
  * quality-review-rubric.md   — 六维 100 分评分口径 / 结论阈值 / 一票否决 / 打分纪律

This module loads them **after verifying ``standards/index.json``** (all indexed
standard assets must exist and match their recorded version/sha256/chars, fail
closed on drift), fingerprints them (SHA-256), reads rubric machine config and
canonical rules from ``quality-rules.json`` (single registry, no Python copies),
and renders the review prompt context + provenance.  R-CONTENT-003 scope is the
explicit ``scope_overrides`` entry in ``quality-rules.json``: the excluded 7.2
制度支撑 subsection is never evaluated/asked for; Q-SJ-14 keeps its ID, but its
body is overridden by the product rule R-CONTENT-003.
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

from .standards import AssetIntegrityError, AssetMissingError

__all__ = [
    "STANDARDS_DIR",
    "QUALITY_STANDARD_VERSION",
    "verify_standards_index",
    "load_quality_assets",
    "quality_assets_fingerprint",
    "quality_provenance",
    "render_quality_context",
    "sanitize_quality_scope",
    "STRUCTURED_SECTIONS",
    "STRUCTURED_FORMAT_SPEC",
    "REVIEW_OUTPUT_CONTRACT",
]

STANDARDS_DIR = Path(__file__).resolve().parent / "standards"
STANDARDS_INDEX_FILE = STANDARDS_DIR / "index.json"
QUALITY_STANDARD_FILE = STANDARDS_DIR / "quality-standard.md"
QUALITY_RULES_FILE = STANDARDS_DIR / "quality-rules.json"
QUALITY_RUBRIC_FILE = STANDARDS_DIR / "quality-review-rubric.md"

QUALITY_STANDARD_VERSION = "process-quality-standard/v1.1 (quality-rules v1.1 + rubric v1.0)"

_EXCLUDED_SCOPE_RE = re.compile(
    r"(?:7\s*[\.．]\s*2\s*制度支撑(?:文件)?|制度支撑(?:文件)?|7\s*[\.．]\s*2)"
)
_EXCLUDED_NOTE = "〔按产品规则 R-CONTENT-003 排除的子节：固定留空，不校验、不提示、不索要、不评价〕"

STRUCTURED_SECTIONS = ("【独立质检意见】", "【规范依据】", "【发现与风险】", "【优化建议】")
CONCISE_SECTIONS = ("【质检结论】", "【改进依据】", "【改进建议】")

STRUCTURED_FORMAT_SPEC = (
    "【输出文本结构·必须遵守】质检评价固定为一条静态总评（不分多条评价、不按章节拆成多条评论、不另发多条回复）：专业简练的中文，约 50-100 字为精炼基准（自然表达、不要硬凑字数），问题较多时完整覆盖全部需改进章节、不截断不丢项。\n"
    "1）先用一句话给出整体结论与问题范围；存在尚未校验的后续对象时如实说明其尚未校验，存在需改进问题时不得写成通过。\n"
    "2）仅对有问题的章节展开：用简洁专业语言说明问题、所依据的《流程文件质量管理参考规范》的实质要求与原因/风险，并给出可执行的改进建议；符合规范要求的章节合并一句直接给结论（如「其余章节符合要求。」），不要分析原因，不要罗列依据/规则编号。\n"
    "3）严禁在评价中输出 Q-SJ-xx、Q-xx、R-xxxx 等规则编码，不写「依据 Q-…」这类内部引用，不要机械逐条罗列；用规范中的定义与要求结合事实说明。\n"
    "4）只呈现一条总评，不写分节标题、不揉成模板长文；不写入文档正文、不创建评论；保持自然分段与专业语气。\n"
)

REVIEW_OUTPUT_CONTRACT = (
    "【质量依据·强制】你必须以用户提供的《流程文件质量管理参考规范》全文、结构化规则库 Q-* 与六维评分口径作为唯一审查依据，"
    "并结合产品固定规则层 R-* 的确定性发现（见【结构规则发现】）；不得脱离规范自由发挥、不得编造制度/法规条款或来源。"
    "产品为纯工具：不调用模型、不创建/写入评论、不向文档正文写入静态质检内容；对外评价固定为一条静态总评（见输出结构）。"
    "评价面向业务用户：用专业简练语言引用规范中的实质要求与事实证据，不输出 Q-*/R-* 规则编码；符合要求直接给结论，需改进才说明依据、原因与可执行建议。"
    "规则结论（active/deferred 计数）是权威事实，评价文字不得覆盖或改写；存在需改进问题时不得写通过，存在未校验对象时不得写全部通过。\n"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def sanitize_quality_scope(text: str) -> str:
    """Remove excluded 7.2/制度支撑 wording from standard text used in prompts."""
    return _EXCLUDED_SCOPE_RE.sub(_EXCLUDED_NOTE, str(text or ""))


def verify_standards_index(standards_dir: str | Path | None = None) -> dict[str, Any]:
    """Verify every indexed standard asset against its recorded version/sha256.

    Fail-closed: a missing index/asset or any hash/chars/version drift raises
    ``AssetMissingError`` / ``AssetIntegrityError``.  Paths are confined to the
    standards directory so a tampered index cannot point outside it.
    """
    base = Path(standards_dir).resolve() if standards_dir is not None else STANDARDS_DIR.resolve()
    idx_path = base / "index.json"
    if not idx_path.is_file():
        raise AssetMissingError(f"standards index not found: {idx_path}")
    try:
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AssetIntegrityError(f"standards index unreadable/invalid JSON: {exc}") from exc
    entries = idx.get("entries") if isinstance(idx, Mapping) else None
    if not isinstance(entries, list) or not entries:
        raise AssetIntegrityError("standards index must contain a non-empty 'entries' list")
    if not idx.get("version"):
        raise AssetIntegrityError("standards index missing version")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise AssetIntegrityError(f"invalid standards index entry: {entry!r}")
        rel = str(entry.get("file") or "").strip()
        if not rel or Path(rel).is_absolute():
            raise AssetIntegrityError(f"invalid index entry file: {rel!r}")
        if rel in seen:
            raise AssetIntegrityError(f"duplicate index entry file: {rel}")
        seen.add(rel)
        if not str(entry.get("version") or "").strip():
            raise AssetIntegrityError(f"index entry missing version: {rel}")
        path = (base / rel).resolve()
        try:
            path.relative_to(base)
        except ValueError as exc:
            raise AssetIntegrityError(f"index entry escapes standards dir: {rel}") from exc
        if not path.is_file():
            raise AssetMissingError(f"indexed standard asset missing: {rel} -> {path}")
        raw = path.read_bytes()
        expected = str(entry.get("sha256") or "")
        actual = _sha256_bytes(raw)
        if not expected or actual != expected:
            raise AssetIntegrityError(
                f"indexed asset sha256 mismatch for {rel}: expected={expected or '<missing>'} actual={actual}"
            )
        if "bytes" in entry and int(entry.get("bytes")) != len(raw):
            raise AssetIntegrityError(
                f"indexed asset bytes mismatch for {rel}: expected={entry.get('bytes')} actual={len(raw)}"
            )
        if "chars" in entry:
            try:
                chars = len(raw.decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise AssetIntegrityError(f"indexed asset is not UTF-8 text: {rel}") from exc
            if int(entry.get("chars")) != chars:
                raise AssetIntegrityError(
                    f"indexed asset chars mismatch for {rel}: expected={entry.get('chars')} actual={chars}"
                )
    for required in ("quality-standard.md", "quality-rules.json", "quality-review-rubric.md"):
        if required not in seen:
            raise AssetIntegrityError(f"standards index does not register required quality asset: {required}")
    return idx


def _rubric_config(a: Mapping[str, Any]) -> dict[str, Any]:
    """Machine-readable rubric config from quality-rules.json (single registry)."""
    cfg = (a.get("rules_doc") or {}).get("rubric")
    if not isinstance(cfg, Mapping):
        raise AssetIntegrityError("quality-rules.json missing rubric machine config")
    weights = cfg.get("weights")
    thresholds = cfg.get("conclusion_thresholds")
    veto = cfg.get("veto")
    discipline = cfg.get("discipline")
    report_structure = cfg.get("report_structure")
    if not isinstance(weights, Mapping) or not weights:
        raise AssetIntegrityError("quality-rules.json rubric.weights must be a non-empty object")
    for key in ("可发布", "有条件通过", "不通过"):
        if not isinstance(thresholds, Mapping) or not str(thresholds.get(key) or "").strip():
            raise AssetIntegrityError(f"quality-rules.json rubric.conclusion_thresholds missing {key}")
    if not isinstance(veto, list) or not veto:
        raise AssetIntegrityError("quality-rules.json rubric.veto must be a non-empty list")
    if not isinstance(discipline, list) or not discipline:
        raise AssetIntegrityError("quality-rules.json rubric.discipline must be a non-empty list")
    if not isinstance(report_structure, list) or not report_structure:
        raise AssetIntegrityError("quality-rules.json rubric.report_structure must be a non-empty list")
    return {
        "source": str(cfg.get("source") or "quality-review-rubric.md"),
        "weights": {str(k): int(v) for k, v in weights.items()},
        "conclusion_thresholds": {str(k): str(v) for k, v in thresholds.items()},
        "veto": [str(x) for x in veto],
        "discipline": [str(x) for x in discipline],
        "report_structure": [str(x) for x in report_structure],
    }


@lru_cache(maxsize=1)
def load_quality_assets() -> dict[str, Any]:
    """Verify the standards index, then load the three quality assets + registry."""
    verify_standards_index(STANDARDS_DIR)
    standard_raw = QUALITY_STANDARD_FILE.read_text(encoding="utf-8")
    rules_raw = QUALITY_RULES_FILE.read_text(encoding="utf-8")
    rubric_raw = QUALITY_RUBRIC_FILE.read_text(encoding="utf-8")
    rules_doc = json.loads(rules_raw)
    rules = [dict(r) for r in (rules_doc.get("rules") or []) if isinstance(r, Mapping)]
    dimensions = [dict(d) for d in (rules_doc.get("dimensions") or []) if isinstance(d, Mapping)]
    rule_ids = [str(r.get("id") or "") for r in rules if r.get("id")]
    canonical_rules = [dict(r) for r in (rules_doc.get("canonical_rules") or []) if isinstance(r, Mapping)]
    if len(rules_doc.get("canonical_rules") or []) != len(canonical_rules):
        raise AssetIntegrityError("quality-rules.json canonical_rules must be a list of objects")
    for rule in canonical_rules:
        for field in ("rule_id", "old_ids", "source", "scope", "check_class", "owner", "notes"):
            if field not in rule:
                raise AssetIntegrityError(
                    f"canonical rule {rule.get('rule_id') or '<unknown>'} missing field: {field}"
                )
        if rule.get("check_class") not in ("AUTO", "MANUAL", "MODEL", "ADVISORY"):
            raise AssetIntegrityError(
                f"canonical rule {rule.get('rule_id')} invalid check_class: {rule.get('check_class')!r}"
            )
    files = {
        "quality-standard.md": {"path": str(QUALITY_STANDARD_FILE), "bytes": len(standard_raw.encode("utf-8")),
                                "sha256": _sha256_bytes(standard_raw.encode("utf-8"))},
        "quality-rules.json": {"path": str(QUALITY_RULES_FILE), "bytes": len(rules_raw.encode("utf-8")),
                               "sha256": _sha256_bytes(rules_raw.encode("utf-8"))},
        "quality-review-rubric.md": {"path": str(QUALITY_RUBRIC_FILE), "bytes": len(rubric_raw.encode("utf-8")),
                                     "sha256": _sha256_bytes(rubric_raw.encode("utf-8"))},
    }
    combined = _sha256_text("|".join(files[k]["sha256"] for k in (
        "quality-standard.md", "quality-rules.json", "quality-review-rubric.md")))
    out = {
        "standard_text": standard_raw,
        "rules_text": rules_raw,
        "rubric_text": rubric_raw,
        "rules_doc": rules_doc,
        "rules": rules,
        "canonical_rules": canonical_rules,
        "dimensions": dimensions,
        "rule_ids": rule_ids,
        "files": files,
        "combined_sha256": combined,
    }
    out["rubric"] = _rubric_config(out)
    return out


def quality_assets_fingerprint() -> dict[str, Any]:
    a = load_quality_assets()
    return {
        "version": QUALITY_STANDARD_VERSION,
        "combined_sha256": a["combined_sha256"],
        "files": {k: {"sha256": v["sha256"], "bytes": v["bytes"]} for k, v in a["files"].items()},
        "rule_count": len(a["rule_ids"]),
        "rule_ids": list(a["rule_ids"]),
        "rules_sha256": a["files"]["quality-rules.json"]["sha256"],
        "standard_sha256": a["files"]["quality-standard.md"]["sha256"],
        "rubric_sha256": a["files"]["quality-review-rubric.md"]["sha256"],
    }


def quality_provenance() -> dict[str, Any]:
    a = load_quality_assets()
    fp = quality_assets_fingerprint()
    cfg = _rubric_config(a)
    fp["rubric_weights"] = dict(cfg["weights"])
    fp["rubric_conclusion_thresholds"] = dict(cfg["conclusion_thresholds"])
    fp["rubric_veto"] = list(cfg["veto"])
    fp["scope_rule"] = "R-CONTENT-003 (excluded subsection not evaluated/mentioned/requested)"
    return fp


def _render_rules(a: Mapping[str, Any]) -> str:
    lines: list[str] = []
    dim_names = {d.get("id"): d.get("name") for d in a["dimensions"]}
    for r in a["rules"]:
        rid = str(r.get("id") or "")
        if rid == "Q-SJ-14":
            # Product scope override (R-CONTENT-003): keep the rule ID, drop the excluded topic.
            body = ("按产品固定规则 R-CONTENT-003：该子节固定留空，不校验、不提示、不索要、不评价"
                    "（内容在送模型前已剥离；不得输出任何相关提示）。")
            lines.append(f"- {rid}｜维度：{dim_names.get(r.get('dim'), r.get('dim'))}｜要素：排除子节（按 R-CONTENT-003）｜{body}")
            continue
        rule_txt = sanitize_quality_scope(str(r.get("rule") or ""))
        ev = sanitize_quality_scope(str(r.get("evidence") or ""))
        lines.append(
            f"- {rid}｜维度：{dim_names.get(r.get('dim'), r.get('dim'))}｜原则：{r.get('principle')}｜"
            f"要素：{r.get('element')}｜规则：{rule_txt}｜证据：{ev}｜检查：{r.get('check')}"
        )
    return "\n".join(lines)


_STANDARD_RULES_HEAD = """\
【用户质量规范·唯一审查依据（产品内置副本，UAT-R10）】
文件名：quality-standard.md / quality-rules.json / quality-review-rubric.md
版本：{version}
资产指纹 sha256：standard={std} rules={rules} rubric={rubric} combined={combined}
以下规范全文与结构化规则库必须逐条遵循；内部证据字段保留规则 ID（Q-*，有产品规则层时含 R-*）与本章证据，面向业务用户的评价正文不输出规则编码。
"""


def _rubric_compact(a: Mapping[str, Any]) -> str:
    cfg = a.get("rubric") if isinstance(a.get("rubric"), Mapping) else _rubric_config(a)
    weights = "；".join(f"{k} {v} 分" for k, v in cfg["weights"].items())
    th = cfg["conclusion_thresholds"]
    th_pub = str(th.get("可发布", ">=85")).replace(">=", "≥")
    return (
        "六维权重：" + weights + "。\n"
        f"结论阈值：总分{th_pub} 可发布（列建议改）；{th.get('有条件通过')} 有条件通过（必须列必改项并复评）；{th.get('不通过')} 不通过（列重写范围）。\n"
        "一票否决（不论总分）：" + "；".join(cfg["veto"]) + "。\n"
        "打分纪律：" + "；".join(cfg["discipline"]) + "。\n"
        "审视固定结构：" + "；".join(cfg["report_structure"]) + "。\n"
    )


def render_quality_context(*, rule_context: str = "", rule_ids: Sequence[str] | None = None,
                           include_standard_full: bool = True, max_chars: int = 26000) -> str:
    """Render the full standard + rule library + rubric + product fixed rule layer."""
    a = load_quality_assets()
    fp = quality_assets_fingerprint()
    head = _STANDARD_RULES_HEAD.format(
        version=QUALITY_STANDARD_VERSION, std=fp["standard_sha256"][:16],
        rules=fp["rules_sha256"][:16], rubric=fp["rubric_sha256"][:16],
        combined=fp["combined_sha256"][:16],
    )
    standard_txt = sanitize_quality_scope(a["standard_text"]) if include_standard_full else ""
    parts = [head, "【规范全文（quality-standard.md）】\n" + standard_txt,
             "【结构化规则库（quality-rules.json，共%d条，必须按ID引用）】\n%s" % (
                 len(a["rule_ids"]), _render_rules(a)),
             "【评分与审视口径（quality-review-rubric.md）】\n" + _rubric_compact(a),
             REVIEW_OUTPUT_CONTRACT]
    prod = ["【产品固定规则层（确定性规则，必须同时遵守）】"]
    if rule_ids:
        uniq_ids: list[str] = []
        for rid in rule_ids:
            if rid and str(rid) not in uniq_ids:
                uniq_ids.append(str(rid))
        prod.append("本轮规则层命中的规则/发现 ID：" + "、".join(uniq_ids))
    prod.append("固定规则：质检口径以最新单条静态总评为准（R-QA-003/R-QA-004：回复只给一条总评，不分多条评价、不按章节拆评论；"
                "只展开有问题需改进章节，合规章节合并结论；不输出 Q/R 规则编码；50-100 字为精炼基准不硬凑，问题多完整覆盖不截断；"
                "active>0 或 deferred>0 不得写通过；纯工具不调用模型、不写评论、不写文档正文）；"
                "R-CONTENT-003 已排除子节不评价/不提及/不校验/不索要；"
                "R-DOC-001/UAT-R01 3.1/7.1 仅无序列+短链接（不因只给链接而要求补充清单/概述句/重复表）；"
                "R-SCENE-001 场景清单唯一在线表；质检须基于系统实测事实（已确认存在的内嵌图片/流程图不得称缺失）；"
                "R-SHEET/R-SCENE/R-COLLAB 等结构硬规则由 QualityGuard 机检。")
    prod.append("【结构规则发现】" + (rule_context or "本次未提供结构规则结果。"))
    parts.append("\n".join(prod))
    parts.append(STRUCTURED_FORMAT_SPEC)
    out = "\n\n".join(p for p in parts if p)
    if max_chars and len(out) > max_chars:
        # Never silently drop the rule library: trim only the rubric/standard appendix if needed.
        keep_rules = "\n".join(parts[:3])
        out = keep_rules + "\n\n" + parts[3] + "\n\n" + parts[4] + "\n\n" + parts[5]
        if len(out) > max_chars:
            out = out[:max_chars]
    return out
