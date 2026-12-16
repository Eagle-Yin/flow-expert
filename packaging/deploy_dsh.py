#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DSH 生产部署 —— 一键执行（2026-12-16 用户：「走成一键执行的方式部署在 dsh 上」）。

DSH 侧的两件事：
  1) **技能安装位** `~/.dsh/skills/process-expert/` —— 必须与唯一源
     `common/skill/process-expert/` 逐字节一致（P-38 判据）。
  2) **MCP 配置** —— DSH desktop profile 的 `cordis.patch.yml` 里 `mcp-flow-expert`
     指向 `common/mcp-server/server.py`（stdio，PLUGIN_ROOT / PLUGIN_DATA 两环境变量）。
     这份 config 归 DSH profile（**只读核对**；要改必须走 profile-write-gate.py，本脚本不改它）。

用法（一键）：
    python packaging/deploy_dsh.py            # = plan → apply → verify（默认）
    python packaging/deploy_dsh.py plan       # 只读：将要做什么
    python packaging/deploy_dsh.py apply      # 备份旧技能 → 复制最新技能 → 校验 sha
    python packaging/deploy_dsh.py verify     # 核对安装位/ MCP 配置 / selftest
    python packaging/deploy_dsh.py uninstall  # 移除安装位（可选）

退出码：0 全绿；1 有红；2 用法错
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "common" / "skill" / "process-expert"
MCP_SERVER = ROOT / "common" / "mcp-server" / "server.py"
SELFTEST = ROOT / "common" / "mcp-server" / "selftest.py"
TOOLS_JSON = ROOT / "common" / "mcp-server" / "tools.json"
DSH_HOME = Path(os.path.expanduser("~")) / ".dsh"
INST = DSH_HOME / "skills" / "process-expert"
PATCH = DSH_HOME / "profiles" / "desktop" / "cordis.patch.yml"


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else ""


def _tree_sha(d: Path) -> dict:
    """目录里所有文件（相对路径 → sha256 前12）。"""
    out = {}
    if d.exists():
        for f in sorted(d.rglob("*")):
            if f.is_file():
                out[str(f.relative_to(d)).replace("\\", "/")] = _sha(f)[:12]
    return out


def _repo_version() -> str:
    import re
    try:
        t = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        for m in re.finditer(r"^##\s+([0-9]+\.[0-9]+\.[0-9]+)", t, re.M):
            return m.group(1)
    except Exception:
        pass
    return "0.0.0"


def _dsh_mcp_ok() -> tuple[bool, str]:
    """只读核对 DSH desktop profile 的 mcp-flow-expert 配置。"""
    if not PATCH.exists():
        return False, "找不到 %s" % PATCH
    t = PATCH.read_text(encoding="utf-8", errors="ignore")
    i = t.find("- id: mcp-flow-expert")
    if i < 0:
        return False, "cordis.patch.yml 里没有 mcp-flow-expert 条目"
    blk = t[i:i + 900]
    ok = ("server.py" in blk) and ("PLUGIN_ROOT" in blk) and ("PLUGIN_DATA" in blk)
    return ok, "mcp-flow-expert: %s" % ("指向 common/mcp-server/server.py ✓" if ok else "配置不全（看 cordis.patch.yml）")


def cmd_plan() -> int:
    print("PLAN（只读）")
    print("1) 技能源      : %s （%d 个文件）" % (SRC, len(_tree_sha(SRC))))
    print("2) DSH 安装位  : %s （存在=%s）" % (INST, INST.exists()))
    print("3) 差异        : %s" % ("一致" if _tree_sha(SRC) == _tree_sha(INST) else "不一致（apply 会备份旧版后覆盖）"))
    ok, msg = _dsh_mcp_ok()
    print("4) DSH MCP 配置: %s" % msg)
    print("5) 将执行      : 备份 → 复制 → 校验 sha → selftest")
    return 0


def cmd_apply() -> int:
    if not SRC.exists():
        print("ERR=no_source  技能源不存在: %s" % SRC); return 1
    if not INST.parent.exists():
        print("ERR=no_dsh_dir  %s 不存在（DSH 没装？）" % INST.parent); return 1
    if _tree_sha(SRC) == _tree_sha(INST):
        print("STATUS=ready (安装位已是最新，跳过)  version=%s" % _repo_version())
        return 0
    # 备份
    bak = INST.with_name("process-expert.bak-" + __import__("time").strftime("%Y%m%d-%H%M%S"))
    if INST.exists():
        shutil.copytree(INST, bak)
        print("备份旧安装位 -> %s" % bak)
    # 复制（清掉旧的，避免残留 broken 文件）
    if INST.exists():
        shutil.rmtree(INST)
    shutil.copytree(SRC, INST)
    # 校验
    same = _tree_sha(SRC) == _tree_sha(INST)
    print("sha 一致=%s  files=%d" % (same, len(_tree_sha(INST))))
    print("STATUS=%s  version=%s" % ("ready" if same else "failed", _repo_version()))
    return 0 if same else 1


def cmd_verify() -> int:
    ok = True
    print("== verify ==")
    same = _tree_sha(SRC) == _tree_sha(INST)
    print("1) 安装位 == 唯一源 : %s" % ("PASS" if same else "FAIL"))
    ok &= same
    mok, msg = _dsh_mcp_ok()
    print("2) DSH MCP 配置     : %s  (%s)" % ("PASS" if mok else "FAIL", msg))
    ok &= mok
    # tools.json 17 个
    try:
        n = json.loads(TOOLS_JSON.read_text(encoding="utf-8")).get("tool_count")
        print("3) 工具面           : %s 个" % n)
    except Exception as e:
        print("3) tools.json 读不了: %s" % e); ok = False
    # selftest
    if SELFTEST.exists():
        r = subprocess.run([sys.executable, "-X", "utf8", str(SELFTEST)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           cwd=str(ROOT))
        last = (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else ""
        print("4) selftest         : rc=%s %s" % (r.returncode, last[:120]))
        ok &= r.returncode == 0
    print("RESULT %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def cmd_uninstall() -> int:
    if INST.exists():
        shutil.rmtree(INST); print("已移除 %s" % INST)
    else:
        print("本来就没有 %s" % INST)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="DSH 生产部署（一键）")
    ap.add_argument("cmd", nargs="?", default="all",
                    choices=["plan", "apply", "verify", "all", "uninstall"])
    a = ap.parse_args()
    if a.cmd == "plan":
        return cmd_plan()
    if a.cmd == "apply":
        return cmd_apply()
    if a.cmd == "verify":
        return cmd_verify()
    if a.cmd == "uninstall":
        return cmd_uninstall()
    rc = cmd_plan()
    rc = cmd_apply() or rc
    rc = cmd_verify() or rc
    return rc


if __name__ == "__main__":
    sys.exit(main())
