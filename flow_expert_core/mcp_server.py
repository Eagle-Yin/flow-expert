"""Minimal stdio MCP bridge for local host/connector integration.

Protocol: JSON-RPC 2.0, one JSON object per stdin/stdout line (MCP stdio).
All tool calls delegate to the installed formal CLI, so they inherit the same
guards and receipts.  The MCP surface is read-only unless the *local* process
environment explicitly enables FLOW_EXPERT_MCP_ALLOW_WRITE=1; a model cannot
turn on write access through tool arguments.

Pure-tool plugin boundary: this server exposes only status, selftest and the
four business intents (author_or_update / sync_collaboration / review /
finalize).  It never configures, probes or calls a model; removed
model-generation / legacy collaboration tools are not declared.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__ as _PACKAGE_VERSION

SERVER_NAME = "flow-expert"
VERSION = _PACKAGE_VERSION
BASE = Path(__file__).resolve().parents[1]

_SURFACE = json.loads((Path(__file__).resolve().with_name("surface_contract.json")).read_text(encoding="utf-8"))


def _surface_text(template: str) -> str:
    text = str(template)
    for key, value in (_SURFACE.get("canonical") or {}).items():
        text = text.replace("{{canonical:" + key + "}}", str(value))
    if "{{canonical:" in text:
        raise KeyError(f"surface_contract has unresolved placeholder: {text[:120]}")
    return text


_MCP = _SURFACE["mcp"]
BUSINESS_INTENTS = ("author_or_update", "sync_collaboration", "review", "finalize")
LEGACY_MODEL_INTENTS = ("create_from_sources",)

TOOLS = [
    {"name": "flow_expert_status",
     "description": _surface_text(_MCP["tools"]["flow_expert_status"]),
     "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string", "description": "可选作业 ID"}, "state_dir": {"type": "string", "description": "可选状态目录"}}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": "flow_expert_selftest",
     "description": _surface_text(_MCP["tools"]["flow_expert_selftest"]),
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": "flow_expert_intent",
     "description": _surface_text(_MCP["tools"]["flow_expert_intent"]),
     "inputSchema": {"type": "object", "properties": {
         "intent": {"type": "string", "enum": list(BUSINESS_INTENTS)},
         "request": {"type": "object", "description": _surface_text(_MCP["intent_request_description"])},
         "allow_write": {"type": "boolean", "default": False, "description": _surface_text(_MCP["intent_allow_write_description"])}},
       "required": ["intent"], "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": True}},
    {"name": "flow_expert_feedback",
     "description": _surface_text(_MCP["tools"]["flow_expert_feedback"]),
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["collect", "register", "list", "render", "update-status", "sync"]},
         "text": {"type": "string"}, "title": {"type": "string"}, "symptom": {"type": "string"},
         "category": {"type": "string"}, "severity": {"type": "string", "enum": ["P0", "P1", "P2"]},
         "status": {"type": "string"}, "source": {"type": "string"}, "context": {"type": "string"},
         "issue_id": {"type": "string"}, "note": {"type": "string"}, "force": {"type": "boolean"},
         "allow_write": {"type": "boolean", "default": False}, "doc": {"type": "string"},
         "env_file": {"type": "string"}, "ledger": {"type": "string"}, "out": {"type": "string"},
         "all": {"type": "boolean"}},
       "required": ["action"], "additionalProperties": False},
     "annotations": {"readOnlyHint": False}},
]


def _cli(args: list[str], timeout: int = 300) -> tuple[bool, str]:
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONPATH=str(BASE))
    try:
        r = subprocess.run([sys.executable, "-B", "-m", "flow_expert_core.cli", *args], cwd=str(BASE), env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, json.dumps({"ok": False, "stage": "mcp", "reason": "CLI_TIMEOUT", "hint": f"exceeded {timeout}s"}, ensure_ascii=False)
    out = (r.stdout or "").strip()
    try:
        data = json.loads(out)
        ok = r.returncode == 0 and data.get("ok") is not False
        return ok, json.dumps(data, ensure_ascii=False)
    except Exception:
        return False, json.dumps({"ok": False, "stage": "mcp", "reason": "CLI_NON_JSON", "exit_code": r.returncode,
                                  "stdout_tail": out[-1500:], "stderr_tail": (r.stderr or "")[-1500:]}, ensure_ascii=False)


def _state_dir(args: dict | None = None) -> Path:
    raw = (args or {}).get("state_dir") or os.environ.get("FLOW_EXPERT_STATE_DIR")
    if raw:
        return Path(str(raw)).expanduser().resolve()
    return (Path.home() / ".flow-expert" / "state").resolve()


def call_tool(name: str, args: dict) -> tuple[bool, str]:
    if not isinstance(args, dict):
        return False, json.dumps({"ok": False, "stage": "mcp", "reason": "INVALID_ARGUMENTS"}, ensure_ascii=False)
    if name == "flow_expert_status":
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            return _cli(["status", "--state-dir", str(_state_dir(args))])
        return _cli(["status", "--state-dir", str(_state_dir(args)), "--job-id", job_id])
    if name == "flow_expert_selftest":
        return _cli(["selftest"], timeout=180)
    if name == "flow_expert_feedback":
        action = str(args.get("action") or "list")
        allowed_actions = ("collect", "register", "list", "render", "update-status", "sync")
        if action not in allowed_actions:
            return False, json.dumps({"ok": False, "stage": "mcp", "reason": "UNKNOWN_FEEDBACK_ACTION",
                                      "hint": f"仅支持：{', '.join(allowed_actions)}"}, ensure_ascii=False)
        a = ["feedback", action]
        for key, flag in (("text", "--text"), ("title", "--title"), ("symptom", "--symptom"),
                          ("category", "--category"), ("severity", "--severity"), ("status", "--status"),
                          ("source", "--source"), ("context", "--context"), ("issue_id", "--issue-id"),
                          ("note", "--note"), ("ledger", "--ledger"), ("out", "--out"),
                          ("env_file", "--env-file")):
            val = args.get(key)
            if isinstance(val, str) and val:
                a += [flag, val]
        if args.get("force") is True:
            a.append("--force")
        if args.get("all") is True:
            a.append("--all")
        doc = args.get("doc") or os.environ.get("FLOW_EXPERT_FEEDBACK_DOC") or ""
        if action == "sync":
            if not doc:
                return False, json.dumps({"ok": False, "action": "sync", "stage": "mcp",
                                          "reason": "FEEDBACK_DOC_NOT_CONFIGURED",
                                          "hint": "请显式传 doc 或配置 FLOW_EXPERT_FEEDBACK_DOC；未配置时不会向任何默认文档写入"}, ensure_ascii=False)
            a += ["--doc", str(doc)]
        write = args.get("allow_write") is True
        if write and os.environ.get("FLOW_EXPERT_MCP_ALLOW_WRITE") != "1":
            return False, json.dumps({"ok": False, "stage": "mcp", "reason": "MCP_WRITE_NOT_ENABLED",
                                      "hint": "当前是未经安装包装器启动的原始MCP进程，默认只读。请由安装器生成并启用本地启动器。"}, ensure_ascii=False)
        if write:
            a.append("--allow-write")
        return _cli(a, timeout=120)
    if name == "flow_expert_intent":
        intent = str(args.get("intent") or "")
        request = args.get("request") if isinstance(args.get("request"), dict) else {}
        if intent in LEGACY_MODEL_INTENTS:
            return False, json.dumps({
                "ok": False, "intent": intent, "stage": "mcp",
                "reason": "MODEL_GENERATION_NOT_SUPPORTED", "error_code": "MODEL_GENERATION_NOT_SUPPORTED",
                "hint": "来源自动生成/模型生成入口已移除；流程专家不调用模型，请由调用方提供已完成 FlowModel 后调用 author_or_update",
                "write_calls": 0, "online_writes": 0, "applied": False, "delivered": False,
            }, ensure_ascii=False)
        if intent not in BUSINESS_INTENTS:
            return False, json.dumps({"ok": False, "intent": intent, "stage": "mcp",
                                      "reason": "UNKNOWN_INTENT", "error_code": "UNKNOWN_INTENT",
                                      "hint": f"仅支持四业务意图：{', '.join(BUSINESS_INTENTS)}"}, ensure_ascii=False)
        from .entry_service import model_config_request_error
        model_cfg_error = model_config_request_error(intent, request)
        if model_cfg_error is not None:
            return False, json.dumps(model_cfg_error, ensure_ascii=False)
        write = bool(args.get("allow_write"))
        if write and os.environ.get("FLOW_EXPERT_MCP_ALLOW_WRITE") != "1":
            return False, json.dumps({"ok": False, "stage": "mcp", "reason": "MCP_WRITE_NOT_ENABLED",
                                      "hint": "当前是未经安装包装器启动的原始MCP进程，默认只读。请由安装器重新生成并启用flow-expert-mcp本地启动器；不要要求豆包聊天用户寻找不存在的界面开关。"}, ensure_ascii=False)
        a = ["intent", intent, "--request-json", json.dumps(request, ensure_ascii=False)]
        if write:
            a.append("--allow-write")
        return _cli(a, timeout=int((request.get("timeout") or 300) if isinstance(request.get("timeout"), (int, float)) else 300))
    return False, json.dumps({"ok": False, "stage": "mcp", "reason": "UNKNOWN_TOOL", "tool": name}, ensure_ascii=False)


def handle(msg: dict) -> dict | None:
    method = msg.get("method"); rid = msg.get("id")
    if rid is None:  # notification
        return None
    if method == "initialize":
        result = {"protocolVersion": msg.get("params", {}).get("protocolVersion") or "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER_NAME, "version": VERSION}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}; name = p.get("name", ""); args = p.get("arguments") or {}
        ok, text = call_tool(name, args)
        result = {"content": [{"type": "text", "text": text}], "isError": not ok}
    elif method in ("resources/list", "prompts/list"):
        result = {"resources": []} if method == "resources/list" else {"prompts": []}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main() -> int:
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line.decode("utf-8-sig"))
            out = handle(msg)
            if out is not None:
                sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n"); sys.stdout.flush()
        except Exception as exc:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {type(exc).__name__}"}}) + "\n"); sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
