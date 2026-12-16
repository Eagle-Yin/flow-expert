#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨平台连接器标准：**一份标准 MCP server 定义 → 各平台映射（受控差异化，不重写）**。

2026-12-16 用户定调：
  「不只是能用，而是按 SOP 机制要求长期可持续；基于原生的最小定制最少代码的极简极稳极优雅
   架构与编码风格；跨平台开源向标准化定位。」
  「需要按 dsh 及更多其他平台都认可的标准规范开源方式地设计产品架构、部署架构；
   不但是 dsh 要能看到，本次测试通过后还要在 hermes 测试通过。」

设计（唯一事实源）：
  `canonical()` 产出 **标准 MCP server 定义**（`mcpServers` 字典：command / args / env）——
  这是 MCP 生态通用形状（Claude Desktop / Cursor / VS Code / agent-plugins 1.0 的 connector.json
  / OpenCode 的 mcp 段都用同一套 command/args/env 语义）。
  各平台只做 **映射**，差异收在这一个文件里，不重写逻辑：
    dsh_row()      → DSH 的 @deepseek-ai/dsh-mcp-manager/server server row（Connectors 页可管理）
    hermes_entry() → Hermes config.yaml 的 mcp_servers.<name>（command/args/env）
    doubao_form()  → 豆包工作「新建自定义连接器」表单字段（STDIO）
    opencode_mcp() → opencode.json 的 mcp.servers.<name>（type local, command 数组）

约束：
  - 环境契约只有两个标准变量：PLUGIN_ROOT（安装根）/ PLUGIN_DATA（数据根）+
    PYTHONUTF8 / PYTHONIOENCODING / MCP_TRANSPORT —— 各平台一致。
  - 平台特有字段（DSH 的 serverName/transport、Hermes 的 connect_timeout/enabled、
    OpenCode 的 type: local …）只在对应映射函数里出现。
"""
from __future__ import annotations

from pathlib import Path

SERVER_NAME = "flow-expert"
DSH_ROW_ID = "mcp-server-flow-expert"
DSH_ROW_PLUGIN = "@deepseek-ai/dsh-mcp-manager/server"


def _abs(p: str) -> str:
    return str(Path(p).resolve())


def canonical(root: str, data: str, python: str) -> dict:
    """**标准 MCP server 定义**（跨平台唯一事实源）—— mcpServers 字典。"""
    return {
        "mcpServers": {
            SERVER_NAME: {
                "command": python,
                "args": ["-X", "utf8", _abs(str(Path(root) / "common" / "mcp-server" / "server.py"))],
                "env": {
                    "PLUGIN_ROOT": _abs(root),
                    "PLUGIN_DATA": _abs(data),
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                    "MCP_TRANSPORT": "stdio",
                },
            }
        }
    }


def dsh_row(root: str, data: str, python: str) -> dict:
    """DSH：@deepseek-ai/dsh-mcp-manager/server 的 **server row**（Connectors 页可见、可开关）。

    DSH 的「连接器」页只列 mcp-manager 的 server row（id 形如 mcp-server-<name>）——
    不是 @deepseek-ai/dsh-mcp-client 的裸 insert 行（那个能跑但连接器列表不显示）。
    """
    c = canonical(root, data, python)["mcpServers"][SERVER_NAME]
    return {
        "id": DSH_ROW_ID,
        "name": DSH_ROW_PLUGIN,
        "config": {
            "serverName": SERVER_NAME,
            "transport": "stdio",
            "command": c["command"],
            "args": list(c["args"]),
            "env": dict(c["env"]),
        },
    }


def hermes_entry(root: str, data: str, python: str) -> dict:
    """Hermes：config.yaml 的 mcp_servers.<name> 条目（command / args / env / enabled）。"""
    c = canonical(root, data, python)["mcpServers"][SERVER_NAME]
    return {
        "command": c["command"],
        "args": list(c["args"]),
        "env": dict(c["env"]),
        "enabled": True,
        "connect_timeout": 30.0,
    }


def doubao_form(root: str, data: str, python: str) -> dict:
    """豆包工作「新建自定义连接器」表单（STDIO）要填的字段。"""
    c = canonical(root, data, python)["mcpServers"][SERVER_NAME]
    return {
        "服务器名称": "流程专家 - 流程库",
        "传输类型": "STDIO",
        "运行命令": c["command"],
        "参数": " ".join(c["args"]),
        "环境变量": dict(c["env"]),
    }


def opencode_mcp(root: str, data: str, python: str) -> dict:
    """OpenCode：opencode.json 的 mcp.servers 条目（type local，command 数组）。"""
    c = canonical(root, data, python)["mcpServers"][SERVER_NAME]
    return {
        "type": "local",
        "command": [c["command"], *c["args"]],
        "environment": dict(c["env"]),
    }


def for_platform(platform: str, root: str, data: str, python: str) -> dict:
    fn = {"dsh": dsh_row, "hermes": hermes_entry, "doubao": doubao_form,
          "opencode": opencode_mcp}.get(platform)
    if fn is None:
        raise SystemExit("unknown platform %r (dsh|hermes|doubao|opencode)" % platform)
    return fn(root, data, python)


if __name__ == "__main__":
    import argparse
    import json
    import sys

    ap = argparse.ArgumentParser(description="跨平台连接器标准映射")
    ap.add_argument("platform", nargs="?", default="",
                    help="dsh | hermes | doubao | opencode（空 = 打印标准 mcpServers）")
    ap.add_argument("--root", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--python", default=sys.executable)
    a = ap.parse_args()
    if not a.platform:
        print(json.dumps(canonical(a.root, a.data, a.python), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(for_platform(a.platform, a.root, a.data, a.python), ensure_ascii=False, indent=2))
