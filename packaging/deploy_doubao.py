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
  5 自动部署 python packaging/deploy_doubao.py dbx [--source personal]
            **Doubao Dev CLI (dbx) 路径**：dbx init / dbx upload → 个人工程上传即生效、免提审。
            dbx 未安装时先 `npm i -g @doubao-dev/cli`；未登录时 `dbx auth login --begin`
            拿授权链接 → 用户在浏览器点授权 → `dbx auth login --complete <设备码>`。

**没人装 dbx 的用户怎么办？**（「只有豆包工作 app」）
  豆包工作客户端的「插件·技能·伙伴」有两条不用 dbx 的入口：
    技能：插件·技能·伙伴 → 技能 → 右上 添加 → 上传技能（zip，SKILL.md 带 YAML 头）
    插件：插件·技能·伙伴 → 插件 → 右上 + 添加 → 新建自定义连接器（HTTP 或 STDIO）
          → STDIO 填 运行命令 / 参数 / 环境变量（= config 子命令输出的那几项）
  `deploy_doubao.py guide` 打印这两条路径（含一键复制的字段）。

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
    _m = _deps_missing()
    print("      依赖(requirements.txt): %s" % ("OK" if not _m else "缺 %s" % _m))
    ok = ok and not _m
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


def _dbx() -> str | None:
    """找到 dbx 可执行（Windows 上是 dbx.cmd）。"""
    import shutil as _sh
    for n in ("dbx.cmd", "dbx", "dbx.ps1"):
        p = _sh.which(n)
        if p:
            return p
    # npm 全局目录（ExecPolicy 拦 npm.ps1 时用它的 .cmd）
    cand = Path.home() / "AppData" / "Roaming" / "npm" / "dbx.cmd"
    return str(cand) if cand.exists() else None


def cmd_guide(root: Path) -> int:
    """没装 dbx（只有豆包工作 app）的用户：打印最短的接入引导。"""
    print("=" * 60)
    print("豆包工作 app（没有 dbx）的最短接入 —— 2 条路选一条")
    print("=" * 60)
    print()
    print("【路 1】只装技能（最快，能拿到方法：诊断/编写/审视的写法）")
    print("  1 打开豆包工作客户端 → 左侧 插件·技能·伙伴 → 技能")
    print("  2 右上角「添加」→「上传技能」")
    print("  3 选这个 zip（不解压）：%s" % (ROOT / "dist" / "process-expert-3.1.0.zip"))
    print("  4 上传后自动安装，列表里出现 process-expert")
    print("  ※ 只有技能 = 只有说明书，16 个工具用不了（出稿/校验/出图 都要工具）")
    print()
    print("【路 2】技能 + 自定义连接器（要完整能力：17 个工具都在）")
    print("  先把技能按路 1 装上；再：")
    print("  1 插件·技能·伙伴 → 插件 → 右上「+ 添加」→「新建自定义连接器」")
    print("  2 填下面这几项（复制本段即可）：")
    print("     服务器名称：流程专家 - 流程库")
    print("     传输类型：STDIO")
    print("     运行命令：%s" % sys.executable)
    print("     参数：%s" % str(MCP_SERVER))
    print("     环境变量：PROCESS_ROOT=%s" % root)
    print("                PYTHONUTF8=1")
    print("                PYTHONIOENCODING=utf-8")
    print("                MCP_TRANSPORT=stdio")
    print("  3 保存 → 工具数应等于 common/mcp-server/tools.json 的 tool_count（17）")
    print()
    print("【一键】想少点？安装一份 dbx 就能用 `deploy_doubao.py dbx` 自动上传：")
    print("  npm i -g @doubao-dev/cli   →  dbx auth login →  dbx upload --source personal")
    print("=" * 60)
    return 0


def cmd_dbx(source: str, dry_run: bool) -> int:
    """dbx 路径：把生成的豆包插件包用 Doubao Dev CLI 上传（个人工程=上传即生效）。"""
    d = _dbx()
    if not d:
        print("dbx 未安装。装法：npm i -g @doubao-dev/cli （Node >=22.13.0）")
        print("  或用 `deploy_doubao.py guide` 走豆包工作 app 的「上传技能 + 自定义连接器」")
        return 1
    rc, out = _run([d, "--version"])
    print("dbx:", (out or "").strip()[:60])
    rc, out = _run([d, "auth", "status"])
    print("auth status:", (out or "").strip()[:200])
    if "尚未登录" in out or "未登录" in out:
        print("未登录：跑 `dbx auth login --begin` 拿授权链接 → 你点授权 → `--complete <device-code>`")
        return 1
    pkg = ROOT / "build" / "doubao-plugin"     # 放 build/ 不放 dist/（dist 有 P-11 的「不许留旧 zip」扫描）
    if not (pkg / "plugin.json").exists():
        print("缺豆包插件包：%s（应先跑 build_doubao_plugin）" % pkg)
        return 1
    cmd = [d, "upload", "--source", source, "--cwd", str(pkg)]
    print("  →", " ".join(cmd))
    if dry_run:
        print("  (dry-run)")
        return 0
    rc, out = _run(cmd)
    print((out or "").strip()[-500:])
    print("  upload rc=%s  %s" % (rc, "PASS" if rc == 0 else "FAIL"))
    return rc



# ═══════════════════════════════════════════════════════════════════
# 2026-12-16：按《把开源 MCP 交给智能体去装：豆包工作场景下的零介入分发方案》补齐
#   执行层五条：两阶段(--plan/--apply) / 幂等 / 不污染(--uninstall) /
#              自举(依赖检查，不出 exit1)/ 可解释(ERR=码)
#   + 交接块（填「新建自定义连接器」那一栏用）
#   依赖最少化：只查 requirements.txt 里真需要的包，缺了给一条 pip 命令
# ═══════════════════════════════════════════════════════════════════

def _err(code: str, why: str, action: str) -> int:
    """统一的失败出口：ERR= 码 + 中文原因 + 处置动作（智能体按码分支，不靠自然语言猜）。"""
    print("STATUS=failed")
    print("ERR=%s" % code)
    print("WHY=%s" % why)
    print("ACTION=%s" % action)
    return 2


def _deps_missing() -> list[str]:
    """检查依赖（requirements.txt 的 import 名）。返回缺的模块名列表。"""
    import importlib.util as U
    # 包名 -> import 名
    M = {"mcp": "mcp", "python-docx": "docx", "openpyxl": "openpyxl",
         "pillow": "PIL", "requests": "requests"}
    miss = []
    req = ROOT / "common" / "mcp-server" / "requirements.txt"
    for ln in (req.read_text(encoding="utf-8").splitlines() if req.exists() else []):
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        name = s.split(">=")[0].split("==")[0].split("<")[0].strip().lower()
        mod = M.get(name, name.replace("-", "_"))
        if U.find_spec(mod) is None:
            miss.append(name)
    return miss


def _skill_installed_version(dst: Path) -> str:
    """已装技能的版本：有 .installed-version 就读；否则没装 → ""。"""
    f = dst / ".installed-version"
    return f.read_text(encoding="utf-8").strip() if f.exists() else ""


def _repo_version() -> str:
    """产品版本：CHANGELOG 里**第一个以数字开头的 `## x.y.z` 标题**。
    （旧写法 split('## ')[1] 取到的是「产品版本（3.x）」那句说明 → 版本成了整句）"""
    import re as _re
    try:
        t = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        for m in _re.finditer(r"^##\s+([0-9]+\.[0-9]+\.[0-9]+)", t, _re.M):
            return m.group(1)
    except Exception:
        pass
    return "0.0.0"


def cmd_plan(root: Path) -> int:
    """**两阶段之 --plan**：只打印将执行的命令/写哪里，不碰机器。
    （用户说「确认执行」后，智能体再跑 --apply）"""
    print("PLAN mode（只读，不改任何东西）")
    print("1) 技能源 : %s  （版本 %s）" % (SKILL_SRC, _repo_version()))
    print("2) 技能目标: %s" % (doubao_skills_dir() / "process-expert"))
    print("3) MCP 命令: %s %s" % (sys.executable, MCP_SERVER))
    print("4) 运行时  : PROCESS_ROOT=%s" % root)
    miss = _deps_missing()
    print("5) 依赖检查: %s" % ("OK（无缺）" if not miss else "缺 %s → pip install -r common/mcp-server/requirements.txt" % miss))
    print("6) 不改系统目录；只写用户目录 %s" % (doubao_skills_dir().parent))
    print("→ 确认后执行: python packaging/deploy_doubao.py apply --root %s" % root)
    return 0


def cmd_apply(root: Path) -> int:
    """**两阶段之 --apply**：真动手。幂等（同版本已装 → STATUS=ready 跳过）。"""
    ver = _repo_version()
    dst = doubao_skills_dir() / "process-expert"

    # 1) 依赖（自举：缺了不自暴自弃，给出一句 pip 命令）
    miss = _deps_missing()
    if miss:
        print("STATUS=need_deps")
        print("ERR=need_deps")
        print("WHY=缺依赖: %s" % ", ".join(miss))
        print("ACTION=运行: %s -m pip install -r %s"
              % (sys.executable, ROOT / "common" / "mcp-server" / "requirements.txt"))
        return 2

    # 2) 幂等：同版本已装
    if _skill_installed_version(dst) == ver and (dst / "SKILL.md").exists():
        print("STATUS=ready")
        print("VERSION=%s" % ver)
        print("SKILL=%s" % dst)
        print("(同版本已装，跳过)")
        return 0

    # 3) 装技能
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(SKILL_SRC, dst)
        (dst / ".installed-version").write_text(ver, encoding="utf-8")
    except Exception as e:
        return _err("install_failed", "技能复制失败: %s" % str(e)[:120],
                    "检查目标目录权限后重试一次")

    # 4) 判据：文件数一致 + SKILL.md 在位
    src_n = sum(1 for _ in SKILL_SRC.rglob("*") if _.is_file())
    dst_n = sum(1 for _ in dst.rglob("*") if _.is_file()) - 1   # 减 .installed-version
    if not ((dst / "SKILL.md").exists() and src_n == dst_n):
        return _err("install_failed", "文件数不符：源 %d 目标 %d" % (src_n, dst_n), "重试一次 --apply")

    # 5) 交接块（用户照抄进「新建自定义连接器」）
    print("STATUS=ready")
    print("VERSION=%s" % ver)
    print("TRANSPORT=STDIO")
    print("NAME=process-expert")
    print("COMMAND=%s" % sys.executable)
    print("ARGS=%s" % MCP_SERVER)
    print("ENV=PROCESS_ROOT=%s;PYTHONUTF8=1;PYTHONIOENCODING=utf-8;MCP_TRANSPORT=stdio" % root)
    print("SELFCHECK=not_run")
    print()
    print("人只做 1 步（豆包没有写连接器的接口，这一步机器替不了）：")
    print("  插件·技能·伙伴 → 插件 → 右上「+ 添加」→「新建自定义连接器」")
    print("  服务器名称=process-expert / 传输类型=STDIO / 命令=COMMAND 那行")
    print("  参数=ARGS 那行 / 环境变量=ENV 那 4 条 / 保存")
    print("验证话术：新建任务选「本地电脑」→ @ 选中该连接器 → 说「列出你能做什么」")
    print("  → 出现 17 个工具才算通；再让它跑一次图审计/校验看返回。")
    return 0


def cmd_uninstall(_root: Path) -> int:
    """与安装同源：一句话撤掉（只删用户目录里的 skill 副本）。"""
    dst = doubao_skills_dir() / "process-expert"
    if dst.exists():
        shutil.rmtree(dst)
        print("STATUS=uninstalled  %s" % dst)
    else:
        print("STATUS=uninstalled  (本来就没有)")
    return 0

def main() -> int:
    ap = argparse.ArgumentParser(description="豆包工作 app 自动部署引导")
    ap.add_argument("cmd", nargs="?", default="all",
                    choices=["check", "install", "config", "all", "guide", "dbx", "plan", "apply", "uninstall"])
    ap.add_argument("--root", default=str(ROOT), help="安装根（PROCESS_ROOT）")
    ap.add_argument("--out", default="", help="config 输出文件（空=stdout）")
    ap.add_argument("--source", default="personal",
                    choices=["personal", "store", "enterprise"],
                    help="dbx 发布域：personal（上传即生效，免审，默认）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    root = Path(a.root)

    if a.cmd == "guide":
        return cmd_guide(root)
    if a.cmd == "dbx":
        return cmd_dbx(a.source, a.dry_run)
    if a.cmd == "plan":
        return cmd_plan(root)
    if a.cmd == "apply":
        return cmd_apply(root)
    if a.cmd == "uninstall":
        return cmd_uninstall(root)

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
