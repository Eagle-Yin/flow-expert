"""Command line entry for the four formal Flow Expert business intents.

Usage examples::

    python -m flow_expert_core.cli selftest
    python -m flow_expert_core.cli status --state-dir <dir>
    python -m flow_expert_core.cli intent author_or_update \
        --model-path <flow-model.json> \
        --testbed-config <testbed-config.json> --mode dry_run \
        --state-dir <dir> --job-id demo-author
    python -m flow_expert_core.cli intent sync_collaboration \
        --testbed-config <testbed-config.json> \
        --process-id <process-id> --request-text 刷新 --state-dir <dir>
    python -m flow_expert_core.cli intent review \
        --testbed-config <testbed-config.json> \
        --mode read_only --state-dir <dir>
    python -m flow_expert_core.cli intent finalize \
        --testbed-config <testbed-config.json>
    python -m flow_expert_core.cli intent author_or_update \
        --request-json '{"stage":1,"workflow_id":"demo","testbed_config":"...","content":{...}}'
    python -m flow_expert_core.cli intent author_or_update \
        --request-json '{"stage":1,"action":"confirm","workflow_id":"demo","confirm_by":"...","confirm_evidence":"..."}'
The core is a pure-tool package and never calls a model: there is no
model-generation entry.  Completed FlowModel/content must be supplied directly
by the caller/host model (e.g. ``author_or_update --model-path``) for
deterministic validation, projection, write/readback and rule review.
Three-stage collaboration is driven only through the existing
``author_or_update`` intent via request fields ``stage`` (1|2|3) and
``action`` (submit|confirm): stage1 four-part draft -> user confirmation ->
stage2 non-support enrichment -> user confirmation -> stage3 support files +
full final QualityGuard (zero deferred) -> user confirmation -> ``finalize``.
The plugin never generates content or calls a model; deferred rules are never
reported as passed.

Every command prints one JSON object to stdout.  Failures are structured with
``ok:false`` and non-empty ``stage`` / ``reason`` / ``hint``.  Tokens and
credentials are masked in stdout, job records and audit logs.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from .entry_service import (
    EntryService,
    ALL_INTENT_NAMES,
    default_state_dir,
    error_envelope,
    sanitize,
)


class CLIUsageError(Exception):
    pass


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise CLIUsageError(message)


def _load_request_text(source: str | None) -> dict[str, Any]:
    if source is None:
        return {}
    text = str(source).strip()
    if not text:
        return {}
    p = None
    if text.startswith("@"):
        p = Path(text[1:])
    elif not text.startswith("{"):
        cand = Path(text)
        if cand.is_file():
            p = cand
    if p is not None:
        if not p.is_file():
            raise CLIUsageError(f"request JSON 文件不存在：{p}")
        text = p.read_text(encoding="utf-8")
    try:
        obj = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise CLIUsageError(f"--request-json 不是合法 JSON（{type(exc).__name__}）") from None
    if not isinstance(obj, dict):
        raise CLIUsageError("--request-json 顶层必须是 JSON 对象")
    return obj


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(
        prog="python -m flow_expert_core.cli",
        description="流程专家正式产品入口：四业务意图（author_or_update / sync_collaboration / review / finalize）+ status、selftest。输出纯 JSON；默认只读/dry-run。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_intent = sub.add_parser("intent", help="执行四业务意图")
    p_intent.add_argument("intent", choices=list(ALL_INTENT_NAMES), help="业务意图（author_or_update / sync_collaboration / review / finalize）")
    p_intent.add_argument("--request-json", help="请求 JSON 字符串、@文件 或 JSON 文件路径")
    p_intent.add_argument("--request-file", help="请求 JSON 文件路径")
    p_intent.add_argument("--state-dir", help="作业/审计状态目录（默认 ~/.flow-expert/state 或 FLOW_EXPERT_STATE_DIR）")
    p_intent.add_argument("--job-id", help="可选固定作业 ID（字母/数字/._-）")
    p_intent.add_argument("--allow-write", action="store_true", help="显式允许写在线新副本/评论；默认 false")
    p_intent.add_argument("--env-file", help="文档平台凭据 .env 路径（默认读取 FLOW_EXPERT_ENV_FILE / FLOW_EXPERT_HOME/.env / ~/.flow-expert/.env）")
    p_intent.add_argument("--model-path", help="FlowModel 或闭合模型 JSON 路径")
    p_intent.add_argument("--testbed-config", help="新副本 config.json 路径（含 doc/support/scene tokens）")
    p_intent.add_argument("--template-schema", help="模板 SchemaGuard capture JSON 路径（默认 config 同目录 schema_expected.json）")
    p_intent.add_argument("--mode", help="author: validate_only|dry_run|apply|new|revise；review: read_only|write")
    p_intent.add_argument("--stage", help="三阶段 author_or_update 阶段声明：1|2|3（或 stage1|stage2|stage3）")
    p_intent.add_argument("--action", help="三阶段 author_or_update 动作：submit（默认）| confirm（确认当前阶段并等待人工确认）")
    p_intent.add_argument("--workflow-id", help="三阶段 workflow_id/流程标识（状态落盘于 state-dir/collaboration）")
    p_intent.add_argument("--process-id", help="流程/过程 ID")
    p_intent.add_argument("--flow", help="流程名/键")
    p_intent.add_argument("--hint", help="用户提示原文（sync 用途；用于线上证据冲突检测）")
    p_intent.add_argument("--intent-hint", dest="intent_hint", help="用户提示原文（同 --hint，按 spec 字段名）")
    p_intent.add_argument("--request-text", dest="request_text", help="用户原话/请求文本（如 刷新）")
    p_intent.add_argument("--evidence-dir", help="review/finalize 证据目录（默认 testbed config 同目录）")
    p_intent.add_argument("--threads-path", help="review/finalize threads.json 路径")
    p_intent.add_argument("--reviews-path", help="review 只读模式逐章质检证据 JSON 路径")
    p_intent.add_argument("--review-evidence", action="append", help="review 只读模式证据文件名/路径（可多次）")
    p_intent.add_argument("--seed-state-dir", help="sync 首次基线种子 state 目录（只读种子，写入本 state_dir）")
    p_intent.add_argument("--sync-state-dir", help="sync 快照/账本状态目录（默认 <state-dir>/processes/<process_id>）")
    p_intent.add_argument("--base-revision", help="sync 乐观并发 base doc revision")
    p_intent.add_argument("--base-snapshot-hash", help="sync 乐观并发 base snapshot hash")
    p_intent.add_argument("--confirm-by", help="finalize 人工确认人（真实用户/业务负责人）")
    p_intent.add_argument("--confirm-role", help="finalize 确认角色：user | business_owner")
    p_intent.add_argument("--confirm-at", help="finalize 确认时间（ISO 字符串，可选）")
    p_intent.add_argument("--confirm-evidence", help="finalize 确认证据（用户确认原文/工单/消息号）")
    p_intent.add_argument("--flow-title", help="流程标题（review 回复用，可选）")

    p_status = sub.add_parser("status", help="查询作业状态或入口/能力摘要")
    p_status.add_argument("--state-dir", help="状态目录")
    p_status.add_argument("--job-id", help="查询指定 job；留空返回状态摘要与最近作业")

    sub.add_parser("selftest", help="离线自检（不联网、不写状态）")

    # ---- User feedback / problem collection (product-level, issue doc only) ----
    p_fb = sub.add_parser("feedback", help="用户问题收集/登记/渲染/写入问题搜集文档（默认只读dry-run）")
    p_fb.add_argument("action", choices=["collect", "register", "list", "render", "update-status", "sync"])
    p_fb.add_argument("--text", help="用户反馈原文（collect）")
    p_fb.add_argument("--text-file", help="用户反馈原文文件（collect，UTF-8）")
    p_fb.add_argument("--source", default="用户反馈", help="问题来源")
    p_fb.add_argument("--context", default="", help="可选原始上下文")
    p_fb.add_argument("--force", action="store_true", help="collect 未命中关键词时也登记全文")
    p_fb.add_argument("--title", help="register 问题标题")
    p_fb.add_argument("--symptom", help="register 问题描述")
    p_fb.add_argument("--category", help="分类（缺省自动分类）")
    p_fb.add_argument("--severity", help="严重级 P0/P1/P2（缺省自动）")
    p_fb.add_argument("--status", default="待处理", help="状态（默认待处理）")
    p_fb.add_argument("--issue-id", help="update-status 问题ID")
    p_fb.add_argument("--note", default="", help="update-status 备注")
    p_fb.add_argument("--ledger", help="本地问题台账路径（默认 ~/.flow-expert/feedback/issues.jsonl）")
    p_fb.add_argument("--out", help="render 输出 Markdown 文件路径（缺省只回显）")
    p_fb.add_argument("--doc", help="问题搜集在线文档URL/token（sync；也可用 FLOW_EXPERT_FEEDBACK_DOC）")
    p_fb.add_argument("--env-file", help="文档平台凭据 .env 路径")
    p_fb.add_argument("--allow-write", action="store_true", help="显式允许写入指定问题搜集文档")
    p_fb.add_argument("--all", action="store_true", help="sync 时重新同步全部条目（默认仅未同步）")

    # ---- Round13 ops/knowledge commands (additive; existing commands unchanged) ----
    p_pre = sub.add_parser("preflight", help="就绪自检：模板哈希/规范版本/引擎可执行/folder 绑定/用户权限")
    p_pre.add_argument("--root", default=".", help="工作区根目录（默认当前目录）")
    p_pre.add_argument("--config", help="测试床 config.json；缺省读取 FLOW_EXPERT_PREFLIGHT_CONFIG，未配置则该项失败")
    p_pre.add_argument("--standard-manifest", help="标准资产清单路径（默认产品 flow_expert_core/standards/index.json；兼容显式旧 manifest）")
    p_pre.add_argument("--state-dir", help="把就绪审计事件写入 <state-dir>/readiness_audit.jsonl")

    p_k = sub.add_parser("knowledge", help="个人知识库（SQLite FTS5）：status / search / list / sources")
    p_k.add_argument("action", choices=["status", "search", "list", "sources"])
    p_k.add_argument("--root", default="knowledge", help="知识库根目录（默认 ./knowledge）")
    p_k.add_argument("--user", default="local-user", help="个人空间所属用户")
    p_k.add_argument("--space", help="显式空间 ID（personal:<user> 或 enterprise:<tenant>）")
    p_k.add_argument("--query", default="", help="search 查询词")
    p_k.add_argument("--tags", default="", help="search 标签过滤（逗号分隔）")
    p_k.add_argument("--limit", type=int, default=10)
    p_k.add_argument("--sources-file", help="sources 动作的来源清单 JSON 路径（必填，不设隐式默认）")
    p_k.add_argument("--register-to", help="sources 动作：登记到指定知识库根目录")

    p_j = sub.add_parser("jobs", help="异步作业状态：list / status（分步 stage/step/reason/hint 落盘）")
    p_j.add_argument("action", choices=["list", "status"])
    p_j.add_argument("--state-dir", help="状态目录（默认 ~/.flow-expert/state）")
    p_j.add_argument("--job-id", help="status 动作：作业 ID")

    p_col = sub.add_parser("collaboration", help="本地人机协同草稿状态（不读写线上文档）")
    p_col.add_argument("action", choices=["init", "show", "bind-document", "draft", "confirm-parts", "update", "complete",
                                          "confirm-non-support", "support", "confirm-final", "freeze"])
    p_col.add_argument("--file", required=True, help="调用方指定的本地协同状态JSON路径")
    p_col.add_argument("--process-code", help="init 流程标识")
    p_col.add_argument("--payload", help="draft/update/enrich 的输入JSON文件")
    p_col.add_argument("--summary", default="", help="本轮变更摘要（可选）")
    p_col.add_argument("--confirmed-by", help="confirm：真实用户/业务负责人，不得为AI")
    p_col.add_argument("--evidence", help="confirm：用户确认消息/证据")
    p_col.add_argument("--snapshot-hash", help="freeze：已冻结快照哈希")
    p_col.add_argument("--document-token", help="bind-document：唯一在线副本token")
    p_col.add_argument("--template-hash-before", help="bind-document：模板绑定前哈希")
    p_col.add_argument("--template-hash-after", help="bind-document：模板绑定后哈希")
    p_col.add_argument("--copy-proof", help="bind-document：模板副本创建证明")
    return parser


def _mask_urls(obj: Any) -> Any:
    """Mask doc/sheet URLs and token-like strings before printing knowledge output."""
    import re as _re

    from .knowledge import mask_token

    def _walk(x: Any) -> Any:
        if isinstance(x, str):
            def _sub(m: "_re.Match[str]") -> str:
                return m.group(1) + mask_token(m.group(2))
            x = _re.sub(r"(/(?:docx|sheets|wiki|file)/)([A-Za-z0-9_-]{12,})", _sub, x)
            x = _re.sub(r"(Bearer\s+)([A-Za-z0-9_\-\.]{12,})", lambda m: m.group(1) + mask_token(m.group(2)), x)
            return x
        if isinstance(x, dict):
            return {k: _walk(v) for k, v in x.items()}
        if isinstance(x, list):
            return [_walk(v) for v in x]
        return x

    return _walk(obj)


_FLAG_MAP = {
    "model_path": "model_path",
    "testbed_config": "testbed_config",
    "template_schema": "template_schema",
    "mode": "mode",
    "process_id": "process_id",
    "flow": "flow",
    "hint": "hint",
    "intent_hint": "intent_hint",
    "request_text": "request_text",
    "evidence_dir": "evidence_dir",
    "threads_path": "threads_path",
    "reviews_path": "reviews_path",
    "seed_state_dir": "seed_state_dir",
    "sync_state_dir": "sync_state_dir",
    "base_revision": "base_revision",
    "base_snapshot_hash": "base_snapshot_hash",
    "confirm_by": "confirm_by",
    "confirm_role": "confirm_role",
    "confirm_at": "confirm_at",
    "confirm_evidence": "confirm_evidence",
    "flow_title": "flow_title",
    "stage": "stage",
    "action": "action",
    "workflow_id": "workflow_id",
}


def _emit(obj: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    # Emit UTF-8 JSON even when stdout is a pipe on non-UTF-8 locales.
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - keep default stream if not reconfigurable
            pass
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except CLIUsageError as exc:
        _emit(error_envelope("cli", "INVALID_ARGUMENTS", str(exc), error_code="INVALID_ARGUMENTS"))
        return 2
    except SystemExit as exc:  # --help
        return int(exc.code or 0)

    if args.command == "selftest":
        svc = EntryService(state_dir=Path.cwd() / ".flow_expert_selftest_unused")
        result = svc.selftest()
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.command == "status":
        try:
            svc = EntryService(state_dir=args.state_dir)
            result = svc.status(args.job_id)
        except Exception as exc:  # noqa: BLE001
            result = error_envelope("status", type(exc).__name__.upper(),
                                    "查询状态失败；检查 state_dir 路径与读取权限",
                                    error_code=type(exc).__name__.upper(), message=str(exc)[:300])
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.command == "intent":
        try:
            if args.request_file and args.request_json:
                raise CLIUsageError("--request-file 与 --request-json 只能给一个")
            if args.request_file:
                rf = str(args.request_file).strip()
                req = _load_request_text(rf if rf.startswith("@") else "@" + rf)
            else:
                req = _load_request_text(args.request_json)
            for attr, key in _FLAG_MAP.items():
                val = getattr(args, attr, None)
                if val is not None:
                    req[key] = val
            if getattr(args, "review_evidence", None):
                req["review_evidence"] = list(args.review_evidence)
            state_dir = args.state_dir or req.get("state_dir")
            job_id = args.job_id or req.get("job_id")
            env_file = args.env_file or req.get("env_file")
            svc = EntryService(state_dir=state_dir, env_file=env_file)
            result = svc.run_intent(args.intent, req, allow_write=bool(args.allow_write), job_id=job_id)
        except CLIUsageError as exc:
            result = error_envelope("cli", "INVALID_ARGUMENTS", str(exc), error_code="INVALID_ARGUMENTS")
            _emit(result)
            return 2
        except Exception as exc:  # noqa: BLE001
            result = error_envelope("cli", type(exc).__name__.upper(),
                                    "CLI 启动/加载请求失败；检查参数与工作目录",
                                    error_code=type(exc).__name__.upper(), message=str(exc)[:300])
            _emit(sanitize(result))
            return 1
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.command == "preflight":
        try:
            from .readiness import run_readiness
            audit_path = None
            if args.state_dir:
                audit_path = Path(args.state_dir) / "readiness_audit.jsonl"
            root = Path(args.root)
            result = run_readiness(
                root,
                config_path=args.config,
                standard_manifest=args.standard_manifest,
                audit_path=audit_path,
            )
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "stage": "preflight", "reason": type(exc).__name__.upper(),
                      "hint": "检查 --root/--config/--standard-manifest 路径与读取权限后重试", "message": str(exc)[:300]}
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.command == "knowledge":
        try:
            from .knowledge import KnowledgeBase, SourceRegistry
            if args.action == "sources":
                if not args.sources_file:
                    _emit({"ok": False, "action": "sources", "stage": "knowledge",
                           "reason": "SOURCES_FILE_REQUIRED",
                           "hint": "sources 动作需要显式传入 --sources-file <来源清单 JSON>"})
                    return 1
                registry = SourceRegistry.from_file(args.sources_file)
                out: dict[str, Any] = {"ok": True, "action": "sources", "integrity": registry.integrity()}
                if args.register_to:
                    out["registration"] = registry.register_to(args.register_to)
                out["citations"] = _mask_urls(registry.citations())
                out["rejected"] = registry.rejected_citations()
                _emit(out)
                return 0
            kb = KnowledgeBase(args.root, user=args.user, space_id=args.space)
            if args.action == "status":
                result = kb.status()
            elif args.action == "search":
                tags = [t.strip() for t in str(args.tags or "").split(",") if t.strip()]
                result = kb.search(args.query, tags=tags or None, limit=args.limit)
            else:
                result = kb.list_records()
            _emit(_mask_urls(result))
            return 0 if result.get("ok") else 1
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "stage": "knowledge", "reason": type(exc).__name__.upper(),
                      "hint": "检查知识库根目录/参数与读取权限；先运行 knowledge status 确认索引可用", "message": str(exc)[:300]}
            _emit(_mask_urls(result))
            return 1

    if args.command == "collaboration":
        try:
            from . import collaboration_state as cs

            def _progress(state: Mapping[str, Any]) -> dict[str, Any]:
                return {
                    "process_code": state.get("process_code"), "stage": state.get("stage"),
                    "version": state.get("version"), "draft_sha256": state.get("draft_sha256"),
                    "has_confirmation": bool(state.get("confirmation")),
                    "has_non_support_confirmation": bool(state.get("non_support_confirmation")),
                    "online_document_bound": bool(state.get("online_document")),
                    "has_frozen_snapshot": bool(state.get("frozen")),
                    "next_action": cs.next_action(state), "state_file": str(Path(args.file).expanduser()),
                }

            file_path = Path(args.file).expanduser()
            if args.action == "init":
                state = cs.new_collaboration(args.process_code or "")
                cs.save_state(state, file_path)
            else:
                state = cs.load_state(file_path)
                if args.action == "show":
                    pass
                elif args.action == "bind-document":
                    state = cs.bind_online_document(
                        state, document_token=args.document_token or "",
                        template_hash_before=args.template_hash_before or "",
                        template_hash_after=args.template_hash_after or "", copy_proof=args.copy_proof or "")
                    cs.save_state(state, file_path)
                else:
                    if not args.payload and args.action in ("draft", "update", "complete", "support"):
                        raise cs.CollaborationStateError("COLLAB_PAYLOAD_REQUIRED", "此动作需要 --payload JSON文件")
                    payload = None
                    if args.payload:
                        try:
                            payload = json.loads(Path(args.payload).expanduser().read_text(encoding="utf-8-sig"))
                        except (OSError, ValueError) as exc:
                            raise cs.CollaborationStateError("COLLAB_PAYLOAD_INVALID", "payload无法读取或不是合法JSON") from exc
                    if args.action == "draft":
                        state = cs.submit_initial_draft(state, parts=payload, summary=args.summary)
                    elif args.action == "confirm-parts":
                        state = cs.confirm_four_parts(state, confirmed_by=args.confirmed_by or "", evidence=args.evidence or "")
                    elif args.action == "update":
                        updates = payload.get("updates") if isinstance(payload, Mapping) else payload
                        state = cs.apply_draft_updates(state, updates=updates, summary=args.summary)
                    elif args.action == "complete":
                        state = cs.submit_enrichment(state, enriched=payload, summary=args.summary)
                    elif args.action == "confirm-non-support":
                        state = cs.confirm_non_support(state, confirmed_by=args.confirmed_by or "", evidence=args.evidence or "")
                    elif args.action == "support":
                        state = cs.submit_support_files(state, support_files=payload, summary=args.summary)
                    elif args.action == "confirm-final":
                        state = cs.confirm_final(state, confirmed_by=args.confirmed_by or "", evidence=args.evidence or "")
                    elif args.action == "freeze":
                        state = cs.mark_frozen(state, frozen_snapshot_hash=args.snapshot_hash or "")
                    cs.save_state(state, file_path)
            result = {"ok": True, "action": args.action, "progress": _progress(state)}
        except cs.CollaborationStateError as exc:
            result = {"ok": False, "stage": "collaboration", "reason": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "stage": "collaboration", "reason": type(exc).__name__.upper(),
                      "message": str(exc)[:200]}
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.command == "jobs":
        try:
            from .jobs import JobError, JobManager
            jm = JobManager(args.state_dir or default_state_dir())
            if args.action == "list":
                result = {"ok": True, "jobs": jm.list_jobs()}
            else:
                if not args.job_id:
                    raise JobError("jobs", "JOB_ID_REQUIRED", "jobs status 需要 --job-id；先用 jobs list 查看可用作业。")
                result = jm.status(args.job_id)
        except Exception as exc:  # noqa: BLE001
            reason = getattr(exc, "reason", type(exc).__name__.upper())
            result = {"ok": False, "stage": "jobs", "reason": reason,
                      "hint": getattr(exc, "hint", "检查 --state-dir 与 --job-id；作业状态落盘在 <state-dir>/jobs/<job_id>/job.json"),
                      "message": str(exc)[:300]}
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.command == "feedback":
        try:
            from . import feedback as fb
            if args.action == "collect":
                text = args.text
                if not text and args.text_file:
                    text = Path(args.text_file).read_text(encoding="utf-8-sig")
                result = fb.collect_text(text=text or "", source=args.source, context=args.context,
                                         force=args.force, ledger=args.ledger)
            elif args.action == "register":
                if not (args.title or "").strip():
                    result = {"ok": False, "action": "register", "reason": "TITLE_REQUIRED",
                              "hint": "register 需要 --title（可选 --symptom）"}
                else:
                    result = fb.register_issue(title=args.title, symptom=args.symptom or args.title,
                                               category=args.category, severity=args.severity,
                                               source=args.source, status=args.status,
                                               raw_excerpt=args.context, ledger=args.ledger)
            elif args.action == "list":
                rows = fb.load_issues(args.ledger)
                result = {"ok": True, "action": "list", "total": len(rows), "issues": rows,
                          "ledger": str(Path(args.ledger).expanduser() if args.ledger else fb.default_ledger_path())}
            elif args.action == "render":
                md = fb.render_markdown(fb.load_issues(args.ledger))
                if args.out:
                    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(md, encoding="utf-8")
                    result = {"ok": True, "action": "render", "out": str(out), "chars": len(md)}
                else:
                    result = {"ok": True, "action": "render", "markdown": md}
            elif args.action == "update-status":
                result = fb.update_status(args.issue_id or "", status=args.status, note=args.note, ledger=args.ledger)
            else:
                doc = args.doc or os.environ.get("FLOW_EXPERT_FEEDBACK_DOC", "")
                if not doc:
                    result = {"ok": False, "action": "sync", "reason": "DOC_REQUIRED",
                              "hint": "提供 --doc <在线文档URL/token> 或设置 FLOW_EXPERT_FEEDBACK_DOC"}
                else:
                    adapter = None
                    if args.allow_write:
                        from .document_platforms import create_online_adapter, default_credentials_file
                        found = Path(args.env_file).expanduser() if args.env_file else default_credentials_file()
                        if found is None or not found.is_file():
                            result = {"ok": False, "action": "sync", "reason": "ENV_FILE_NOT_FOUND",
                                      "hint": "提供 --env-file 或配置对应文档平台凭据"}
                            _emit(result)
                            return 1
                        adapter, _config = create_online_adapter(env_file=found)
                    result = fb.sync_issues_to_document(doc=doc, allow_write=args.allow_write,
                                                        env_file=args.env_file, ledger=args.ledger,
                                                        only_new=not args.all, adapter=adapter)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "stage": "feedback", "reason": type(exc).__name__.upper(),
                      "hint": "检查反馈文本/台账路径/在线文档URL与凭据", "message": str(exc)[:300]}
        _emit(result)
        return 0 if result.get("ok") else 1

    _emit(error_envelope("cli", "INVALID_ARGUMENTS", "未知命令", error_code="INVALID_ARGUMENTS"))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
