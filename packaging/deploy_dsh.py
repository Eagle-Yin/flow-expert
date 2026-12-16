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


def _strip_sop(text: str, allow_titles=None) -> str:
    """DSH 侧 `ensure_process_expert_mount.py` 会往 SKILL.md 注入「沙箱实测门禁 / 收敛归一」
    等挂载块（DSH 专属）。比较安装位与唯一源前要先去掉这些块 —— 否则 verify 永远假红。
    口径与 tests/test_package.py 的 P-38 相同：**唯一源之外的二级标题块整块丢弃**。
    """
    if allow_titles is None:
        allow_titles = {ln.strip()[3:].strip() for ln in text.splitlines()
                        if ln.strip().startswith("## ")}
    out, skipping = [], False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            skipping = (s[3:].strip() not in allow_titles)
        if not skipping:
            out.append(ln)
    return "\n".join(out)


def _skill_md_equiv(src_text: str, inst_text: str) -> bool:
    """安装位 SKILL.md 是否「= 唯一源 + 可能的 DSH 挂载段」。"""
    titles = {ln.strip()[3:].strip() for ln in src_text.splitlines()
              if ln.strip().startswith("## ")}
    return _strip_sop(inst_text, titles).strip() == src_text.strip()


def _tree_sha(d: Path) -> dict:
    """目录里所有文件（相对路径 → sha256 前12）。"""
    out = {}
    if d.exists():
        for f in sorted(d.rglob("*")):
            if f.is_file():
                out[str(f.relative_to(d)).replace("\\", "/")] = _sha(f)[:12]
    return out


def _install_matches_source() -> tuple[bool, str]:
    """安装位与唯一源是否一致（SKILL.md 走「去 DSH 挂载段后比对」，其它文件逐字节）。"""
    if not INST.exists():
        return False, "安装位不存在"
    s, i = _tree_sha(SRC), _tree_sha(INST)
    for k in sorted(set(s) | set(i)):
        if k == "SKILL.md":
            continue
        if s.get(k) != i.get(k):
            return False, "文件不一致: %s" % k
    try:
        st = (SRC / "SKILL.md").read_text(encoding="utf-8")
        it = (INST / "SKILL.md").read_text(encoding="utf-8")
    except Exception as e:
        return False, str(e)
    if not _skill_md_equiv(st, it):
        return False, "SKILL.md 不一致（去 DSH 挂载段后仍不同）"
    return True, "一致（SKILL.md 含 DSH 挂载段时按 P-38 口径豁免）"


def _p38() -> tuple[bool, str] | None:
    """复用 tests/test_package.py 的 P-38 判据（单一事实源：DSH 挂载段按 heading 比对）。
    导入失败返回 None（退回 _install_matches_source）。"""
    try:
        import importlib.util as _u
        f = ROOT / "tests" / "test_package.py"
        if not f.exists():
            return None
        spec = _u.spec_from_file_location("_tp_for_dsh", str(f))
        m = _u.module_from_spec(spec)
        spec.loader.exec_module(m)
        r = m.p38()
        return (bool(r[0]), str(r[1])[:160])
    except Exception:
        return None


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
    """只读核对 DSH desktop profile 的 flow-expert 连接器行。

    **标准做法**（2026-12-16）：`@deepseek-ai/dsh-mcp-manager/server` 的 server row
    （id `mcp-server-flow-expert`）—— 这样 DSH 的「连接器」页才列得出来（Connectors 页只列
    mcp-manager 的 server row）。旧的 `mcp-flow-expert`（@deepseek-ai/dsh-mcp-client 裸 insert 行）
    能跑但连接器列表不显示 → 视为旧形态，报出来。
    """
    if not PATCH.exists():
        return False, "找不到 %s" % PATCH
    t = PATCH.read_text(encoding="utf-8", errors="ignore")
    if "- id: mcp-server-flow-expert" not in t:
        if "- id: mcp-flow-expert" in t:
            return False, "还是旧的 mcp-flow-expert（dsh-mcp-client 裸行）→ 连接器列表不显示；应为 mcp-manager server row"
        return False, "cordis.patch.yml 里没有 mcp-server-flow-expert 条目"
    i = t.find("- id: mcp-server-flow-expert")
    blk = t[i:i + 900]
    ok = ("@deepseek-ai/dsh-mcp-manager/server" in blk and "serverName: flow-expert" in blk
          and "server.py" in blk and "PLUGIN_ROOT" in blk and "PLUGIN_DATA" in blk)
    return ok, "mcp-server-flow-expert (mcp-manager server row): %s" % (
        "指向 common/mcp-server/server.py ✓（连接器页可见）" if ok else "配置不全（看 cordis.patch.yml）")


def cmd_plan() -> int:
    print("PLAN（只读）")
    print("1) 技能源      : %s （%d 个文件）" % (SRC, len(_tree_sha(SRC))))
    print("2) DSH 安装位  : %s （存在=%s）" % (INST, INST.exists()))
    _pr = _p38()
    print("3) 差异        : %s" % ("一致" if (_pr[0] if _pr is not None else _install_matches_source()[0]) else "不一致（apply 会备份旧版后覆盖）"))
    ok, msg = _dsh_mcp_ok()
    print("4) DSH MCP 配置: %s" % msg)
    print("5) 将执行      : 备份 → 复制 → 校验 sha → selftest")
    return 0


def cmd_apply() -> int:
    if not SRC.exists():
        print("ERR=no_source  技能源不存在: %s" % SRC); return 1
    if not INST.parent.exists():
        print("ERR=no_dsh_dir  %s 不存在（DSH 没装？）" % INST.parent); return 1
    _pr = _p38()
    _m, _why = (_pr if _pr is not None else _install_matches_source())
    if _m:
        print("STATUS=ready (安装位已是最新，跳过)  version=%s  [%s]" % (_repo_version(), _why))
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
    same, _why = _install_matches_source()
    print("sha 一致=%s  files=%d  [%s]" % (same, len(_tree_sha(INST)), _why))
    print("STATUS=%s  version=%s" % ("ready" if same else "failed", _repo_version()))
    return 0 if same else 1


def cmd_verify() -> int:
    ok = True
    print("== verify ==")
    _r = _p38()
    if _r is not None:
        same, _why = _r
    else:
        same, _why = _install_matches_source()
    print("1) 安装位 == 唯一源 : %s  [%s]" % ("PASS" if same else "FAIL", _why))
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
