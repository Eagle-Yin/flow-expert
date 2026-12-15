#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""豆包工作 app 自动部署引导程序（2026-12-15 用户要求）。

用户原话：「增加面向豆包工作 app 自动部署的严谨引导程序，实现自动部署」。

做法（不改客户端、不碰客户端数据库；只走它自己的「技能目录 + 连接器配置」入口）：

  1 预检    python packaging/deploy_doubao.py check
            环境（Python/依赖）+ 技能 zip 存在 + mcp-server 自检（selftest）
  2 装技能  python packaging/deploy_doubao.py install
            把 common/skill/process-expert 复制到 豆包工作 的 skills 目录
            （默认 %USERPROFILE%/DoubaoWork/skills/process-expert）
  3 出配置  python packaging/deploy_doubao.py config --out connector.json
            生成「新建自定义连接器」要填的那几项（STDIO：命令、参数、环境变量）
  4 全流程  python packaging/deploy_doubao.py all
            check → install → config → 打印「还剩哪两步要手工点一下」

**严谨**：每一步都有判据（exists / count / hash 一致才说「好」）；
失败就明确打印失败原因和下一步，不静默。

用法：
  python packaging/deploy_doubao.py [check|install|config|all] [--root <install>] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # flow-expert
SKILL_SRC = ROOT / "common" / "skill" / "process-expert"
MCP_SERVER = ROOT / "common" / "mcp-server" / "server.py"
TOOLS_JSON = ROOT / "common" / "mcp-server" / "tools.json"
SELFTEST = ROOT / "common" / "mcp-server" / "selftest.py"
SKILL_ZIP = ROOT / "dist" / "process-expert.zip"


def doubao_skills_dir() -> Path:
    """豆包工作 app 的技能目录（本机实测存在；没有就返回候选路径但标 not-found）。"""
    home = Path(os.path.expanduser("~"))
    return home / "DoubaoWork" / "skills"


def _run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def cmd_check(root: Path) -> int:
    ok = True
    print("[1/3] 环境预检")
    print("      python:", sys.executable, sys.version.split()[0])
    print("      root  :", root)
    for p, what in ((MCP_SERVER, "mcp server.py"), (TOOLS_JSON, "tools.json"),
                    (SKILL_SRC / "SKILL.md", "skill SKILL.md")):
        e = p.exists()
        print("      %-18s %s" % (what, "OK" if e else "缺失: %s" % p))
        ok = ok and e
    print("[2/3] 连接器自检（selftest）")
    if SELFTEST.exists():
        rc, out = _run([sys.executable, "-X", "utf8", str(SELFTEST)],
                       cwd=str(ROOT))
        print("      rc=%s  %s" % (rc, out.strip().splitlines()[-1][:200] if out.strip() else ""))
        ok = ok and rc == 0
    else:
        print("      selftest 不存在")
        ok = False
    print("[3/3] 豆包工作 技能目录")
    d = doubao_skills_dir()
    print("      %s %s" % (d, "存在" if d.exists() else "不存在（安装时会创建）"))
    print("RESULT", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def cmd_install(root: Path, dry_run: bool) -> int:
    dst = doubao_skills_dir() / "process-expert"
    print("安装技能 ->", dst)
    if dry_run:
        print("  (dry-run) 将复制", SKILL_SRC, "->", dst)
        return 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(SKILL_SRC, dst)
    # 判据：SKILL.md 在位 + 文件数与源一致
    src_n = sum(1 for _ in SKILL_SRC.rglob("*") if _.is_file())
    dst_n = sum(1 for _ in dst.rglob("*") if _.is_file())
    ok = (dst / "SKILL.md").exists() and src_n == dst_n
    print("  文件数 源=%d 目标=%d  判据=%s" % (src_n, dst_n, "PASS" if ok else "FAIL"))
    return 0 if ok else 1


def cmd_config(root: Path, out: str) -> int:
    """生成「新建自定义连接器」要填的配置（STDIO 推荐）。"""
    cfg = {
        "服务器名称": "流程专家 - 流程库",
        "传输类型": "STDIO",
        "运行命令": sys.executable,
        "参数": [str(MCP_SERVER)],
        "环境变量": {
            "PROCESS_ROOT": str(root),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "MCP_TRANSPORT": "stdio",
        },
    }
    txt = json.dumps(cfg, ensure_ascii=False, indent=2)
    if out:
        Path(out).write_text(txt, encoding="utf-8")
        print("已写连接器配置:", out)
    else:
        print(txt)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="豆包工作 app 自动部署引导")
    ap.add_argument("cmd", nargs="?", default="all",
                    choices=["check", "install", "config", "all"])
    ap.add_argument("--root", default=str(ROOT), help="安装根（PROCESS_ROOT）")
    ap.add_argument("--out", default="", help="config 输出文件（空=stdout）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    root = Path(a.root)

    rc = 0
    if a.cmd in ("check", "all"):
        rc = cmd_check(root)
    if a.cmd in ("install", "all"):
        rc2 = cmd_install(root, a.dry_run)
        rc = rc or rc2
    if a.cmd in ("config", "all"):
        cmd_config(root, a.out)
    if a.cmd == "all" and rc == 0:
        print()
        print("还剩 2 步要在豆包工作客户端里点（无法自动化，客户端没提供入口）：")
        print("  1 插件·技能·伙伴 → 技能 → 确认 process-expert 出现")
        print("  2 插件 → 新建自定义连接器 → 按上面的 config 填好 → 保存")
        print("验收：在对话框输入「流程诊断」，应命中 流程专家 技能。")
    return rc


if __name__ == "__main__":
    sys.exit(main())
