"""User feedback / problem collection for Flow Expert.

The collector is deliberately product-level: it never reads or writes a process
document, and online-document writes are limited to the explicitly requested
feedback document.  Collection is deterministic and works offline; platform
sync is an explicit opt-in step (``allow_write=True``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

DOC_TOKEN_RE = re.compile(r"/(?:docx|docs)/([A-Za-z0-9_-]{12,})")
PROBLEM_HINTS = (
    "不能", "无法", "失败", "报错", "错误", "异常", "问题", "bug", "BUG", "困难",
    "不一致", "缺失", "缺少", "卡住", "崩溃", "太慢", "不对", "失效", "歧义", "误导",
    "希望", "建议", "需要", "应该", "请", "优化", "改进", "重复", "错位", "重叠",
)
CATEGORY_HINTS = {
    "安装部署": ("安装", "部署", "启动", "插件", "profile", "DSH", "豆包", "Hermes", "zip"),
    "图表": ("图", "连线", "箭头", "泳道", "对齐", "重叠", "截断", "A17", "A36"),
    "文档": ("文档", "章节", "表格", "批注", "回复", "BI", "L5", "L6", "KCP", "规则"),
    "导出": ("导出", "xlsx", "Excel", "行高", "边框", "换行", "宽度"),
    "测试": ("测试", "用例", "PoC", "manual", "UAT", "验收"),
    "权限": ("权限", "授权", "token", "凭据", "登录"),
    "性能": ("慢", "卡", "超时", "耗时", "性能"),
    "交互": ("交互", "按钮", "界面", "提示", "引导", "新会话", "重启"),
}


def default_ledger_path() -> Path:
    raw = os.environ.get("FLOW_EXPERT_FEEDBACK_LEDGER")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".flow-expert" / "feedback" / "issues.jsonl"


def parse_doc_token(value: str) -> str:
    text = (value or "").strip()
    m = DOC_TOKEN_RE.search(text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{12,}", text):
        return text
    raise ValueError("invalid document URL/token")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _fingerprint(title: str, symptom: str) -> str:
    return hashlib.sha256((_norm(title) + "|" + _norm(symptom)).encode("utf-8")).hexdigest()[:16]


def _category(text: str) -> str:
    for cat, words in CATEGORY_HINTS.items():
        if any(w in text for w in words):
            return cat
    return "其他"


def _severity(text: str) -> str:
    if any(w in text for w in ("崩溃", "数据丢失", "无法使用", "完全不能", "阻塞")):
        return "P0"
    if any(w in text for w in ("失败", "报错", "无法", "不能", "异常", "错位", "不一致")):
        return "P1"
    return "P2"


@dataclass
class FeedbackIssue:
    issue_id: str
    title: str
    symptom: str
    category: str = "其他"
    severity: str = "P2"
    status: str = "待处理"
    source: str = "用户反馈"
    raw_excerpt: str = ""
    fingerprint: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    synced_doc: str = ""
    synced_at: str = ""


def load_issues(path: str | Path | None = None) -> list[dict[str, Any]]:
    p = Path(path).expanduser() if path else default_ledger_path()
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def save_issues(issues: Iterable[Mapping[str, Any]], path: str | Path | None = None) -> Path:
    p = Path(path).expanduser() if path else default_ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in issues), encoding="utf-8")
    tmp.replace(p)
    return p


def _next_id(issues: list[Mapping[str, Any]], now: str) -> str:
    day = now[:10].replace("-", "")
    prefix = f"FB-{day}-"
    nums = []
    for i in issues:
        iid = str(i.get("issue_id") or "")
        if iid.startswith(prefix):
            try:
                nums.append(int(iid[len(prefix):]))
            except ValueError:
                pass
    return f"{prefix}{(max(nums) + 1 if nums else 1):04d}"


def _add_one(issues: list[dict[str, Any]], *, title: str, symptom: str, source: str,
             raw_excerpt: str = "", category: str | None = None, severity: str | None = None,
             status: str = "待处理") -> tuple[dict[str, Any], bool]:
    title, symptom = _norm(title)[:120], _norm(symptom)
    fp = _fingerprint(title, symptom)
    for old in issues:
        if old.get("fingerprint") == fp:
            return old, False
    now = _now()
    issue = asdict(FeedbackIssue(
        issue_id=_next_id(issues, now), title=title, symptom=symptom,
        category=category or _category(title + " " + symptom),
        severity=severity or _severity(title + " " + symptom), status=status,
        source=source, raw_excerpt=_norm(raw_excerpt or symptom), fingerprint=fp,
        created_at=now, updated_at=now,
    ))
    issues.append(issue)
    return issue, True


def register_issue(*, title: str, symptom: str = "", category: str | None = None,
                   severity: str | None = None, source: str = "用户要求登记",
                   status: str = "待处理", raw_excerpt: str = "",
                   ledger: str | Path | None = None) -> dict[str, Any]:
    issues = load_issues(ledger)
    issue, created = _add_one(issues, title=title, symptom=symptom or title, source=source,
                              raw_excerpt=raw_excerpt, category=category, severity=severity, status=status)
    if created:
        save_issues(issues, ledger)
    return {"ok": True, "action": "register", "created": created, "issue": issue,
            "total": len(issues), "ledger": str(Path(ledger).expanduser() if ledger else default_ledger_path())}


def collect_text(*, text: str, source: str = "用户反馈", context: str = "",
                 force: bool = False, ledger: str | Path | None = None) -> dict[str, Any]:
    """Extract actionable problem statements from free-form user feedback.

    This is an explainable local extractor (no network/model dependency):
    bullet/line splitting plus concrete problem/request hints. ``force=True``
    registers the whole text even when no hint matches.
    """
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "action": "collect", "reason": "EMPTY_TEXT", "hint": "提供用户反馈原文"}
    pieces: list[str] = []
    for line in raw.splitlines():
        line = re.sub(r"^\s*(?:[-*•]|\d+[.、)]|[（(]\d+[)）])\s*", "", line).strip()
        if not line:
            continue
        for sent in re.split(r"(?<=[。！？!?；;])", line):
            sent = _norm(sent).strip("，,；; ")
            if len(sent) >= 6 and (any(h in sent for h in PROBLEM_HINTS) or force):
                pieces.append(sent)
    if not pieces:
        if force:
            pieces = [_norm(raw)]
        else:
            return {"ok": True, "action": "collect", "created": [], "duplicates": [],
                    "reason": "NO_ACTIONABLE_PROBLEM_FOUND",
                    "hint": "输入未命中问题/需求关键词；如确需登记可显式 register 或 force=true"}
    issues = load_issues(ledger)
    created, duplicates = [], []
    for piece in pieces[:20]:
        title = piece if len(piece) <= 120 else piece[:117] + "..."
        tmp_issues = issues
        issue, is_new = _add_one(tmp_issues, title=title, symptom=piece, source=source,
                                 raw_excerpt=context or raw, status="待处理")
        (created if is_new else duplicates).append(issue)
    if created:
        save_issues(issues, ledger)
    return {"ok": True, "action": "collect", "created": created, "duplicates": duplicates,
            "total": len(issues), "ledger": str(Path(ledger).expanduser() if ledger else default_ledger_path())}


def render_markdown(issues: Iterable[Mapping[str, Any]], *, title: str = "流程专家用户问题搜集") -> str:
    rows = list(issues)
    lines = [f"# {title}", "", f"> 更新时间：{_now()}　条目数：{len(rows)}", ""]
    if not rows:
        lines.append("暂无登记问题。")
        return "\n".join(lines).rstrip() + "\n"
    for i, r in enumerate(rows, start=1):
        lines += [
            f"## {r.get('issue_id', '')}　{r.get('title', '')}".rstrip(),
            "",
            f"- 分类：{r.get('category', '其他')}",
            f"- 严重级：{r.get('severity', 'P2')}",
            f"- 状态：{r.get('status', '待处理')}",
            f"- 来源：{r.get('source', '')}",
            f"- 登记时间：{r.get('created_at', '')}",
            f"- 问题描述：{r.get('symptom', '')}",
        ]
        if r.get("raw_excerpt"):
            lines.append(f"- 原始摘录：{r.get('raw_excerpt', '')}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def update_status(issue_id: str, *, status: str, note: str = "",
                  ledger: str | Path | None = None) -> dict[str, Any]:
    issues = load_issues(ledger)
    for i in issues:
        if i.get("issue_id") == issue_id:
            i["status"] = status
            i["updated_at"] = _now()
            if note:
                i["resolution_note"] = note
            save_issues(issues, ledger)
            return {"ok": True, "action": "update_status", "issue": i}
    return {"ok": False, "action": "update_status", "reason": "NOT_FOUND", "issue_id": issue_id}


def _run(text: str) -> dict[str, Any]:
    return {"text_run": {"content": text}}


def _blocks_from_markdown(markdown: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for raw in markdown.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.startswith("### "):
            blocks.append({"block_type": 5, "heading3": {"elements": [_run(line[4:])]}})
        elif line.startswith("## "):
            blocks.append({"block_type": 4, "heading2": {"elements": [_run(line[3:])]}})
        elif line.startswith("# "):
            blocks.append({"block_type": 3, "heading1": {"elements": [_run(line[2:])]}})
        else:
            blocks.append({"block_type": 2, "text": {"elements": [_run(line)]}})
    return blocks


def sync_issues_to_feishu(*, doc: str, allow_write: bool = False, env_file: str | Path | None = None,
                          ledger: str | Path | None = None, only_new: bool = True,
                          adapter: Any | None = None) -> dict[str, Any]:
    token = parse_doc_token(doc)
    issues = load_issues(ledger)
    pending = [i for i in issues if not (only_new and i.get("synced_doc") == token)]
    if not pending:
        return {"ok": True, "action": "sync", "dry_run": not allow_write, "pending": 0,
                "reason": "NO_PENDING_ISSUES", "doc_token": token[:6] + "…"}
    md = render_markdown(pending)
    if not allow_write:
        return {"ok": True, "action": "sync", "dry_run": True, "pending": len(pending),
                "doc_token": token[:6] + "…", "markdown_preview": md[:1200],
                "hint": "确认预览后加 --allow-write 才会写入指定问题搜集文档"}
    if adapter is None:
        from .feishu_online import FeishuOnlineAdapter, config_from_env, load_env_file
        override = os.environ.get("FLOW_EXPERT_ENV_FILE") or (
            str(Path(os.environ["FLOW_EXPERT_HOME"]).expanduser() / ".env") if os.environ.get("FLOW_EXPERT_HOME") else "")
        candidates = [Path(env_file)] if env_file else [
            *([Path(override)] if override else []),
            Path.home() / ".flow-expert" / ".env",
        ]
        found = next((p for p in candidates if p.is_file()), None)
        if found is None:
            return {"ok": False, "action": "sync", "reason": "ENV_FILE_NOT_FOUND",
                    "hint": "提供 --env-file 或配置对应文档平台凭据"}
        adapter = FeishuOnlineAdapter(config_from_env(load_env_file(found)))
    meta = adapter.get_doc_meta(token)
    raw_before = adapter.get_doc_raw_content(token) or ""
    items = adapter.list_doc_blocks(token)
    root = next((b for b in items if b.get("block_id") == token), items[0] if items else {})
    index = len(root.get("children") or [])
    blocks = _blocks_from_markdown(md)
    created = []
    for start in range(0, len(blocks), 40):
        chunk = blocks[start:start + 40]
        data = adapter.client.api_data(
            "POST", f"/docx/v1/documents/{token}/blocks/{token}/children",
            body={"children": chunk, "index": index}, what="append feedback markdown",
        )
        created.extend(data.get("children") or [])
        index += len(chunk)
    raw_after = adapter.get_doc_raw_content(token) or ""
    first_id = str(pending[0].get("issue_id") or "")
    verified = first_id in raw_after and len(raw_after) >= len(raw_before)
    if not verified:
        return {"ok": False, "action": "sync", "reason": "READBACK_MISMATCH",
                "hint": "已发起写入但回读未找到首个问题ID；请人工核对文档，勿重复写入",
                "doc_token": token[:6] + "…", "blocks": len(created)}
    now = _now()
    for i in issues:
        if i.get("issue_id") in {p.get("issue_id") for p in pending}:
            i["synced_doc"] = token
            i["synced_at"] = now
            i["updated_at"] = now
    save_issues(issues, ledger)
    return {"ok": True, "action": "sync", "dry_run": False, "pending": len(pending),
            "doc_token": token[:6] + "…", "title": meta.get("title"),
            "blocks_created": len(created), "verified": True,
            "raw_before_chars": len(raw_before), "raw_after_chars": len(raw_after)}


sync_issues_to_document = sync_issues_to_feishu


__all__ = [
    "FeedbackIssue", "collect_text", "default_ledger_path", "load_issues", "parse_doc_token",
    "register_issue", "render_markdown", "save_issues", "sync_issues_to_feishu",
    "sync_issues_to_document", "update_status",
]
