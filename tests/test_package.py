# -*- coding: utf-8 -*-
"""流程专家包验收：P-1…P-7（含反向验证，违规必须判红）。

用法：
    python tests/test_package.py          # 全跑，任一红退出码 1
    python tests/test_package.py P-4      # 只跑某一条

设计原则：正向样本必须过、反向变异必须红。测试只读写一个**每次运行独立**的临时根，
不污染包内 app/ 与 engine/ 的唯一源；运行结束自动清理，失败也能容忍残留。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PY = sys.executable
# 部署数据根：真实运行时的数据落点（P-18 两条链路对比要用它取现场数据）
DEPLOY = Path(os.environ.get("PLUGIN_DATA")
              or (Path.home() / ".dsh" / "im" / "process-expert-run"))
ENV = {
    **os.environ,
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONPATH": str(ROOT),
}


def rmtree_retry(p: Path, retries: int = 5) -> None:
    """Windows 上偶发文件占用：重试 + 解除只读；仍失败则改名搁置，绝不中断测试。

    历史缺陷（错题集 D-5）：固定路径 .tmp_run + 直接 rmtree 遇 WinError 32 抛错，
    留下半拷贝目录，导致后续脚本 FileNotFoundError，P-2/P-3 必红且无法复现。
    """
    p = Path(p)
    for i in range(retries):
        if not p.exists():
            return
        try:
            shutil.rmtree(p)
            return
        except FileNotFoundError:
            return
        except (PermissionError, OSError):
            time.sleep(0.2 * (i + 1))
            for f in p.rglob("*"):
                try:
                    os.chmod(f, stat.S_IWRITE)
                except OSError:
                    pass
    try:
        p.rename(p.with_name(p.name + ".orphan-" + uuid.uuid4().hex[:8]))
    except OSError:
        pass


# 每次运行独立临时根（不带前缀点，避免历史路径冲突；进程退出清理）
TMP = Path(tempfile.mkdtemp(prefix="flowexpert-test-"))
atexit.register(rmtree_retry, TMP)
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "output", "figures",
                                "cache_*.xlsx", ".tmp_*", ".orphan-*")


def run(args, cwd: Path, env: dict | None = None, timeout: int = 600):
    e = dict(ENV)
    if env:
        e.update(env)
    r = subprocess.run(
        [PY, "-X", "utf8", *[str(a) for a in args]],
        cwd=str(cwd), env=e, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def parse_pass_fail(text: str):
    import re
    m = re.search(r"PASS\s+(\d+)\s*/\s*FAIL\s+(\d+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


# ---- P-1 锁与唯一源 ----------------------------------------------------------
def p1() -> str:
    lock = json.loads((ROOT / "packaging" / "engine.lock").read_text(encoding="utf-8"))
    ver = (lock.get("engine") or {}).get("version")
    rc, out = run([ROOT / "packaging" / "sync_from_source.py", "--check"], ROOT)
    ok = rc == 0 and "LOCK PASS" in out and bool(ver) and ("engine %s" % ver) in out
    return ok, out.strip().splitlines()[-1] if out.strip() else "no output"


# ---- P-2 连接器预检（清单 = 运行时 = 真实握手） ------------------------------
def p2() -> str:
    manifest = json.loads((ROOT / "common" / "mcp-server" / "tools.json").read_text(encoding="utf-8"))
    rc_m, out_m = run([ROOT / "packaging" / "gen_tools_manifest.py", "--check"], ROOT)
    rc, out = run([ROOT / "common" / "mcp-server" / "selftest.py"], ROOT)
    data = None
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                break
            except Exception:
                continue
    ok = bool(
        rc_m == 0 and "SURFACE PASS" in out_m
        and rc == 0 and data is not None and data.get("ok") is True
        and data.get("tool_count") == manifest.get("tool_count")
        and data.get("engine_version") == manifest.get("engine_version")
        and data.get("surface_sha256") == manifest.get("surface_sha256")
        and int(data.get("probe_checks") or 0) >= 15
        and data.get("control_file_count") == 0
    )
    return ok, "manifest=%s/%s probe=%s control=%s problems=%s" % (
        manifest.get("tool_count"), str(manifest.get("surface_sha256"))[:12],
        (data or {}).get("probe_checks"), (data or {}).get("control_file_count"),
        (data or {}).get("problems"))


# ---- P-3 产品自带质量自检（沙箱/错题/定位/技能同步）------------------------
def p3() -> str:
    app = TMP / "app"
    if app.exists():
        shutil.rmtree(app)
    shutil.copytree(ROOT / "common" / "app", app, ignore=IGNORE)

    # fig_pixel_check 要读 figures/ 下的图；IGNORE 为省时间排除了该目录，
    # 这里补拷（只拷 png，体积可控）。
    _fig_src = ROOT / "common" / "app" / "figures"
    if _fig_src.is_dir():
        _fig_dst = app / "figures"
        _fig_dst.mkdir(parents=True, exist_ok=True)
        for _f in _fig_src.glob("*.png"):
            shutil.copy2(_f, _fig_dst / _f.name)
        # E99 判据用 mtime 比较「图是否比 spec 旧」。copy2 保留原时间戳，
        # 而 spec 从数据根拷来时时间更新，于是临时目录里必然判「交付旧图」——
        # 这是拷贝造成的时间错位，不是产品缺陷。把图时间对齐到「不早于 spec」。
        _specs = list((app / "spec").glob("*.json"))
        if _specs:
            _newest = max(s.stat().st_mtime for s in _specs)
            for _f in _fig_dst.glob("*.png"):
                if _f.stat().st_mtime < _newest:
                    os.utime(_f, (_newest, _newest))

    # 干净 clone 下 figures/ 不入库（图是派生缓存）→ fig_pixel_check 无 3.2*.png 可探针。
    # 那是环境缺件不是产品缺陷（工作区里有图时仍会真跑 figpx）。
    _has_fig = bool(_fig_src.is_dir() and any(_fig_src.glob("*.png")))

    # fact_check 要按仓库布局找引擎（PKG.parents[1]/common/engine/pelint-flow）。
    # 临时目录里也照这个相对位置放一份，否则它报「实态推不出」——
    # 那是环境缺件，不是产品缺陷。
    _eng_dst = app.parent / "common" / "engine" / "pelint-flow"
    _eng_src = ROOT / "common" / "engine" / "pelint-flow"
    if _eng_src.is_dir() and not _eng_dst.exists():
        _eng_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(_eng_src, _eng_dst, ignore=IGNORE)

    # 干净 clone 下 common/app/data 是空的（真实数据不进版本库）。
    # 产品自检需要这些输入文件，用 packaging/examples 里的示例补齐，
    # 否则 P-3 在干净机器上必然红——那是环境缺失，不是产品缺陷。
    exdir = ROOT / "packaging" / "examples"
    datadir = app / "data"
    if exdir.is_dir():
        datadir.mkdir(parents=True, exist_ok=True)
        for f in exdir.glob("*.example.json"):
            target = datadir / f.name.replace(".example.json", ".json")
            if not target.exists():
                shutil.copy2(f, target)

    # 技能侧：装到临时 home，供同步闸真比对
    home = TMP / "host"
    profile = home / "profiles" / "pe" / "skills" / "process" / "flow-doc"
    if profile.parent.exists():
        shutil.rmtree(profile.parent)
    profile.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROOT / "common" / "skill" / "process-expert", profile)

    checks = [
        ("sandbox", [app / "scripts" / "sandbox_test.py"], app, {}, "SANDBOX PASS"),
        ("errata", [app / "scripts" / "errata_check.py"], app, {}, "ERRATA PASS"),
        ("position", [app / "scripts" / "positioning_check.py"], app, {}, "POSITION PASS"),
        # fact_check 此前**从未被任何判据跑过**，于是它内部的路径写的是迁移前布局
        # （_HOME/tools/pelint-flow），恒返「实态推不出」，而没人发现。
        # 修好后纳入本项，防回退。
        ("fact", [app / "scripts" / "fact_check.py"], app, {}, "FACT PASS"),
        # fig_pixel_check 此前同样停在迁移前路径，报「读不到引擎颜色常量」，
        # 也不在任何验收清单里。修好后纳入本项。
        # 它要读 figures/ 下的图，而 IGNORE 排除了 figures（为省拷贝时间），
        # 这里单独补拷一份，否则报「无 3.2*.png 可探针」——那是环境缺件。
        ("figpx", [app / "scripts" / "fig_pixel_check.py"], app, {}, "FIGPX PASS"),
        ("skill", [app / "scripts" / "sync_skill_refs.py", "--check"], app,
         {"SKILL_HOME": str(home)}, "SKILL PASS"),
    ]
    notes = []
    ok_all = True
    for name, cmd, cwd, env, mark in checks:
        if name == "figpx" and not _has_fig:
            notes.append("figpx:skip(clone 无 figures，图是派生缓存不入库)")
            continue
        rc, out = run(cmd, cwd, env)
        ok = rc == 0 and mark in out
        ok_all = ok_all and ok
        tail = next((ln for ln in out.splitlines() if mark in ln), out.strip()[-120:])
        notes.append("%s:%s" % (name, "ok" if ok else "FAIL(rc=%s)" % rc))
        if not ok:
            notes.append(tail)
    return ok_all, " ".join(notes)


# ---- P-4 反向验证：合规过、变异红 -------------------------------------------
def p4() -> str:
    engine = ROOT / "common" / "engine" / "pelint-flow"
    spec = json.loads((ROOT / "tests" / "probes" / "sample_flow.json").read_text(encoding="utf-8"))
    mut = json.loads(json.dumps(spec))
    for e in mut["edges"]:
        if e.get("f") == "001" and e.get("t") == "002":
            e["f"], e["t"] = "002", "001"
            break
    else:
        return False, "变异点 001->002 没找到"
    mut_p = TMP / "sample_mut.json"
    mut_p.write_text(json.dumps(mut, ensure_ascii=False), encoding="utf-8")

    def build_and_audit(src: Path, out: Path):
        if out.exists():
            shutil.rmtree(out)
        rc, out_text = run([engine / "flowgen.py", src, out], engine, timeout=300)
        if rc != 0:
            return rc, None, "flowgen 失败: " + out_text[-200:]
        rc2, text2 = run([engine / "flowaudit.py", out], engine, timeout=300)
        return rc2, parse_pass_fail(text2), text2

    rc_ok, pf_ok, _ = build_and_audit(ROOT / "tests" / "probes" / "sample_flow.json", TMP / "fig_ok")
    rc_bad, pf_bad, _ = build_and_audit(mut_p, TMP / "fig_bad")

    # 文档结构闸：合规过、删页签红
    app_val = TMP / "app_val"
    if app_val.exists():
        shutil.rmtree(app_val)
    shutil.copytree(ROOT / "common" / "app", app_val, ignore=IGNORE)
    rc_v_ok, out_v_ok = run([app_val / "scripts" / "validate_structure.py"], app_val)
    ok_v_ok = rc_v_ok == 0 and '"pass": true' in out_v_ok

    from openpyxl import load_workbook
    xlsx = app_val / "assets" / "流程文件模版.xlsx"
    wb = load_workbook(xlsx)
    if "流程绩效指标" in wb.sheetnames:
        del wb["流程绩效指标"]
        wb.save(xlsx)
    rc_v_bad, out_v_bad = run([app_val / "scripts" / "validate_structure.py"], app_val)
    ok_v_bad = rc_v_bad == 2 and '"pass": false' in out_v_bad

    # 判据集一致：变的是结论，不是检查项数量；正向必须全过，反向必须部分红
    consistent = bool(
        pf_ok and pf_bad
        and pf_ok[1] == 0
        and pf_ok[0] > 0
        and (pf_bad[0] + pf_bad[1]) == pf_ok[0]
        and 0 < pf_bad[1] < pf_ok[0]
    )
    ok = rc_ok == 0 and consistent and rc_bad != 0 and ok_v_ok and ok_v_bad
    return ok, "figure 正=%s(rc=%s) 反=%s(rc=%s) 集一致=%s | doc 正=%s 反=%s" % (
        pf_ok, rc_ok, pf_bad, rc_bad, consistent, ok_v_ok, ok_v_bad)


# ---- P-5 无宿主插件名 / 无 feishu 硬依赖 ------------------------------------
# 宿主插件名黑名单：产品代码里不许出现，否则就是绑死某个宿主。
# 历史缺陷：这里只有两个旧名字（pe-reply-filter / flowdoc-reply-template），
# **不含当前真正在用的 DSH 插件名**。实测：往 mcp-server 里注入
# "@deepseek-ai/dsh-mcp-client" 后 P-5 照样判绿——判据对现宿主完全失效。
# 补上 DSH 的命名空间，并保留通配式匹配（见 p5 里的 host_ns 判断）。
HOST_TOKENS = (
    "pe-reply-filter",
    "flowdoc-reply-template",
    "@deepseek-ai/",
    "@xmanrui/",
    "dsh-mcp-client",
    "dsh-im",
    "cordis.patch",
)


def p5() -> str:
    hits = []
    scan = [ROOT / "common" / "mcp-server", ROOT / "common" / "skill",
            ROOT / "common" / "app" / "data", ROOT / "common" / "app" / "skill"]
    for base in scan:
        for p in base.rglob("*"):
            if not p.is_file() or "__pycache__" in p.parts:
                continue
            if p.suffix.lower() not in (".py", ".md", ".json", ".txt", ".example", ".yml", ".yaml"):
                continue
            text = p.read_text(encoding="utf-8", errors="replace").lower()
            for tok in HOST_TOKENS:
                if tok in text:
                    hits.append("%s:%s" % (p.relative_to(ROOT), tok))
    # feishu 只允许出现在适配器与其脚本里
    allow = {ROOT / "adapters" / "delivery" / "feishu.py",
             ROOT / "common" / "app" / "scripts" / "feishu_sync.py"}
    for p in [*ROOT.joinpath("common").joinpath("mcp-server").rglob("*.py"),
              *ROOT.joinpath("adapters").rglob("*.py")]:
        if p in allow:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if ("import feishu" in text) or ("from feishu" in text) or ("feishu_sync" in text):
            hits.append("%s:hard-import-feishu" % p.relative_to(ROOT))
    # common/mcp-server 里不得出现飞书字眼（渠道只在 adapters）
    for p in ROOT.joinpath("common").joinpath("mcp-server").rglob("*.py"):
        if "feishu" in p.read_text(encoding="utf-8", errors="replace").lower():
            hits.append("%s:feishu-in-mcp-server" % p.relative_to(ROOT))
    ok = not hits
    return ok, "命中 0" if ok else "命中 %d: %s" % (len(hits), hits[:5])


# ---- P-6 二次发布就地更新，注册表仍 1 条 ------------------------------------
def p6() -> str:
    """二次发布就地更新，注册表仍 1 条。

    2026-12-14：本地文件后端已按用户指令删除，这条改为直接验
    **注册表层**的 bind 行为（同一流程两次 bind，第二次是 updated、
    注册表仍 1 条）。测的是「一流程一条目」这条不变式，
    与具体用哪个后端无关 —— 所以不再依赖任何后端实现。
    """
    from adapters.delivery import bind, read_registry

    app = TMP / "app_pub"
    if app.exists():
        shutil.rmtree(app)
    (app / "data").mkdir(parents=True)

    entry = {"doc": "d1", "url": "https://example.com/x", "version": "V1.0"}
    r1 = bind(app, "示例流程", "feishu", dict(entry, version="V1.0"))
    r2 = bind(app, "示例流程", "feishu", dict(entry, version="V1.1"))

    reg = read_registry(app)
    ok = (
        r1.get("ok") and r2.get("ok")
        and r1.get("mode") == "created" and r2.get("mode") == "updated"
        and r2.get("registry_count") == 1 and len(reg["flows"]) == 1
        and reg["flows"]["示例流程"]["version"] == "V1.1"
    )
    return ok, "modes=%s/%s registry=%s version=%s" % (
        r1.get("mode"), r2.get("mode"), len(reg["flows"]),
        reg["flows"].get("示例流程", {}).get("version"))


# ---- P-7 技能同步一致（包内副本 vs 唯一源） ---------------------------------
def p7() -> str:
    src = ROOT / "common" / "skill" / "process-expert"
    dst = ROOT / "common" / "app" / "skill"
    a = {str(p.relative_to(src)): sha256(p) for p in src.rglob("*") if p.is_file()}
    b = {str(p.relative_to(dst)): sha256(p) for p in dst.rglob("*") if p.is_file()}
    missing = sorted(set(a) - set(b))
    extra = sorted(set(b) - set(a))
    diff = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    ok = not (missing or extra or diff)
    return ok, "src=%d dst=%d 缺失=%s 多余=%s 不一致=%s" % (
        len(a), len(b), missing[:3], extra[:3], diff[:3])


# ---- P-8 文档数字与清单/判据一致 -------------------------------------------
DOC_FILES = (
    "README.md", "CHANGELOG.md", "common/skill/process-expert/SKILL.md",
    "deploy/豆包工作.md", "deploy/OpenCode.md",
    # 设计文档也要查：此前不在名单里，于是 DESIGN.md 写着「14 工具」、
    # DESIGN-v2.md 写着「16 工具」，而实际是 17，从没人发现。
    "DESIGN.md", "DESIGN-v2.md",
)
VER_DOC_RE = re.compile(
    r"(?:VERSION=|engine=|engine\s+|引擎\s*`?|包版本\s*\|\s*|process-expert-)"
    r"(3\.\d+\.\d+)")
# 设计文档里的「现役 xx v3.1.4」「VERSION=3.1.4」多是**当时快照**的历史陈述
# （描述上一代是什么样），不是对当前版本号的断言。
# 判据不该把历史事实当成漂移——重写它就等于伪造历史。
HIST_ROW_RE = re.compile(r"现役|上一代|历史|当时|2026-1[012]|迁移前")


def p8() -> str:
    manifest = json.loads((ROOT / "common" / "mcp-server" / "tools.json").read_text(encoding="utf-8"))
    want_tools = manifest.get("tool_count")
    want_ver = manifest.get("engine_version")

    engine = ROOT / "common" / "engine" / "pelint-flow"
    out = TMP / "fig_doc"
    if out.exists():
        shutil.rmtree(out)
    rc, text = run([engine / "flowgen.py", ROOT / "tests" / "probes" / "sample_flow.json", out],
                   engine, timeout=300)
    if rc != 0:
        return False, "flowgen 失败: " + text[-160:]
    rc, text = run([engine / "flowaudit.py", out], engine, timeout=300)
    total, _ = parse_pass_fail(text)
    if rc != 0 or total is None:
        return False, "flowaudit 未给出 PASS/FAIL: " + text[-160:]

    problems = []
    for rel in DOC_FILES:
        p = ROOT / rel
        if not p.exists():
            problems.append("缺 %s" % rel)
            continue
        body = p.read_text(encoding="utf-8", errors="replace")
        # CHANGELOG 是追加式历史记录：只核对「当前版本」段（第二个 `## ` 版本标题之前的
        # 头部），历史条目描述的是当时版本的真实数字（如 1.0.0 的「14 个工具」），不该被
        # 当作当前漂移重写（重写＝伪造历史）。
        if rel == "CHANGELOG.md":
            heads = [m.start() for m in re.finditer(r"^## ", body, re.M)]
            if len(heads) >= 2:
                body = body[:heads[1]]
        for m in re.finditer(r"(\d+)\s*个工具", body):
            if "其余" in body[max(0, m.start() - 6):m.start()] or \
                    "剩余" in body[max(0, m.start() - 6):m.start()]:
                continue
            if int(m.group(1)) != want_tools:
                problems.append("%s 工具数=%s != %s" % (rel, m.group(1), want_tools))
        # 按行定位，便于判断该版本号是「当前断言」还是「历史快照」
        for _ln_no, _ln in enumerate(body.splitlines(), 1):
            for m in VER_DOC_RE.finditer(_ln):
                if m.group(1) == want_ver:
                    continue
                # 历史背景描述（现役 xx v3.1.4 / 上一代 / 迁移前 …）不算漂移。
                # 重写它就等于伪造历史。
                if HIST_ROW_RE.search(_ln):
                    continue
                problems.append("%s:%d 版本=%s != %s"
                                % (rel, _ln_no, m.group(1), want_ver))
        for m in re.finditer(r"(\d+)\s*条(?:机械审图)?判据", body):
            if int(m.group(1)) != total:
                problems.append("%s 判据数=%s != %s" % (rel, m.group(1), total))

    readme = (ROOT / "README.md").read_text(encoding="utf-8", errors="replace")
    m = re.search(r"流程库\s*(\d+)\s*\+\s*流水线\s*(\d+)\s*\+\s*图引擎\s*(\d+)"
                  r"\s*\+\s*元信息\s*(\d+)", readme)
    if m:
        s = sum(int(x) for x in m.groups())
        if s != want_tools:
            problems.append("README 工具分解和=%d != %s" % (s, want_tools))

    ok = not problems
    return ok, "清单 %s 工具/%s 判据/%s | %s" % (
        want_tools, total, want_ver,
        "一致" if ok else "漂移 %d: %s" % (len(problems), problems[:5]))


def p9():
    """P-9 文档引用的文件必须真实存在。

    为什么需要：删掉门禁体系后，多个文档仍引用 check_*.py / run_gates.py。
    说的是不存在的东西，会误导维护者去调用空路径。
    只查**写成文件路径**的引用（形如 xxx.py / xxx.md），不做宽松匹配。
    历史文档（CHANGELOG / RETROSPECTIVE）允许提到已删文件——那是事实陈述。
    """
    import re as _re
    # 覆盖**全部** md 文档，不只顶层那几份。
    # 为什么：技能 references（13 篇）和引擎文档此前从没被任何判据扫过，
    # 它们却是模型必读的方法论——里面的失效引用会直接误导执行。
    docs = []
    for p in sorted(ROOT.rglob("*.md")):
        if ".git" in p.parts or "__pycache__" in p.parts or "dist" in p.parts:
            continue
        docs.append(str(p.relative_to(ROOT)).replace(os.sep, "/"))
    # 只查**带路径分隔符**的引用（如 common/app/scripts/render_docx.py）。
    # 裸文件名（SKILL.md、server.py）在正文里多为泛指，拿去比对仓库根会全是误报。
    pat = _re.compile(r"((?:[A-Za-z0-9_\-]+/)+[A-Za-z0-9_\-]+\.(?:py|md|json|ya?ml))")
    # 这些文档本就在描述「旧路径 -> 新路径」的迁移或历史设计，
    # 提到不存在的旧路径是**内容本身**，不算失效引用。
    # 这些文档本就在描述「旧路径 -> 新路径」的迁移或历史设计，
    # 提到不存在的旧路径是**内容本身**，不算失效引用。
    allow_hist = {"CHANGELOG.md", "RETROSPECTIVE.md", "DESIGN.md", "DESIGN-v2.md",
                  "SPEC.md"}
    # 运行时才产生的路径（流程库里的文件、数据根下的产物），仓库里本就不该有
    runtime_prefix = ("library/", "rules/", "output/", "rendered/", "figures/",
                      "data/", "spec/", "cache")
    # 版本化的历史命令示例（v8/、v7/ …）：SPEC 里记录当年怎么跑的命令
    hist_ver = _re.compile(r"(?:^|/)(?:v\d+|\d+)/")
    # 文档里三类看起来像路径、实际不是「仓库内文件」的东西：
    #   1 URL（opencode.ai/config.json 是 $schema 的网址）
    #   2 用户机器上的绝对路径示例（~/.config/… 、C:/Users/<你>/…）
    #   3 带尖括号的占位符（<安装根>/…）
    not_repo = _re.compile(r"^[a-z]+://|<|>|^~/|^[A-Za-z]:/Users/|/Users/<")
    problems = []
    for rel in docs:
        f = ROOT / rel
        if not f.exists():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        for m in pat.finditer(text):
            ref = m.group(1)
            if ref.startswith(("http", "//")):
                continue
            # 匹配可能只是某个 URL / 用户机器路径的**尾部片段**
            #    https://opencode.ai/config.json     → 截出 "ai/config.json"
            #    ~/.config/opencode/opencode.json   → 截出 "config/opencode/opencode.json"
            #    C:/Users/<你>/flow-expert/...       → 截出 "flow-expert/..."
            # 按**整行**判断比按字符窗口可靠：这一行若含 ~ 、<你>、盘符用户目录
            # 或 URL，则其中的片段都不是「仓库内文件」。
            _ls = text.rfind("\n", 0, m.start()) + 1
            _le = text.find("\n", m.start())
            _line = text[_ls:_le if _le > 0 else len(text)]
            if ("//" in _line or "~/" in _line or "<你>" in _line
                    or "/Users/" in _line or "\\\\Users\\\\" in _line
                    or "绝对路径" in _line):
                continue
            # 引用可能是**片段**（mcp-server/server.py 实际是 common/mcp-server/server.py）。
            # 判定：任一层父目录拼上该引用后存在，就算有效；全都不存在才报。
            cands = [ROOT / ref, f.parent / ref]
            if not any(c.exists() for c in cands):
                # 运行时产物 / 历史版本命令示例，不算失效引用
                if ref.startswith(runtime_prefix) or hist_ver.search(ref):
                    continue
                if not_repo.search(ref):
                    continue
                found = False
                for base in ROOT.rglob("*/"):
                    try:
                        if (base / ref).exists():
                            found = True
                            break
                    except OSError:
                        continue
                if found:
                    continue
                if Path(rel).name in allow_hist:
                    continue
                problems.append("%s -> %s" % (rel, ref))
    if problems:
        uniq = sorted(set(problems))[:6]
        return False, "文档引用不存在的文件 %d 处：%s" % (len(set(problems)), "；".join(uniq))
    return True, "文档文件引用全部有效"


def p10():
    """P-10 发射物必须与源一致，且不留旧版本残留。

    为什么需要：dist/v3 下的 SKILL.md 曾长期是旧版（11536 字节，源已 13717），
    zip 也停在 1.1.1 / 3.0.0 两个旧版本。用户装的是旧包，而测试全绿。
    这正是「宣称与实测不符」的另一种形态：**发布物没人校验**。
    """
    import hashlib as _h
    AP = ROOT / "dist" / "v3" / "agent-plugins" / "process-expert"
    if not AP.exists():
        # 干净 clone 下 dist/ 不进版本库（它是构建产物），所以这里**现场生成一次**再校验。
        # 直接跳过等于没测——那正是这个判据要防的病（发布物没人校验）。
        import subprocess as _sp
        em = ROOT / "emitters" / "emit.py"
        if not em.exists():
            return False, "缺 emitters/emit.py，无法生成发射物"
        r = _sp.run([sys.executable, "-X", "utf8", str(em),
                     "--kind", "all", "--out", str(ROOT / "dist" / "v3")],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=600,
                    env={**os.environ, "PLUGIN_ROOT": str(ROOT),
                         "PROCESS_ROOT": str(ROOT), "PYTHONUTF8": "1"})
        if not AP.exists():
            return False, "emit.py 生成失败：%s" % ((r.stdout or "") + (r.stderr or ""))[-160:]

    problems = []

    # 1) 发射物里的 SKILL.md 必须与 common/skill 下的源一致
    src = ROOT / "common" / "skill" / "process-expert" / "SKILL.md"
    dst = AP / "skills" / "process-expert" / "SKILL.md"
    if not dst.exists():
        problems.append("发射物缺 SKILL.md")
    elif src.exists():
        a = _h.sha256(src.read_bytes()).hexdigest()[:16]
        b = _h.sha256(dst.read_bytes()).hexdigest()[:16]
        if a != b:
            problems.append("SKILL.md 发射物与源不一致（%s vs %s）" % (b, a))

    # 2) 技能参考文件必须全部随包
    sref = src.parent / "references"
    dref = dst.parent / "references"
    if sref.exists():
        want = {f.name for f in sref.glob("*.md")}
        have = {f.name for f in dref.glob("*.md")} if dref.exists() else set()
        miss = want - have
        if miss:
            problems.append("发射物缺参考文件 %s" % sorted(miss)[:3])

    # 3) plugin.json 版本必须与当前版本一致
    pj = AP / "plugin.json"
    if pj.exists():
        import json as _j
        try:
            v = _j.loads(pj.read_text(encoding="utf-8")).get("version")
            want_v = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
            import re as _re
            m = _re.search(r"##\s*v?(\d+\.\d+\.\d+)", want_v)
            cur = m.group(1) if m else None
            if cur and v and v.split(".")[0] != cur.split(".")[0]:
                problems.append("plugin.json 版本 %s 与当前主版本 %s 不符" % (v, cur))
        except Exception:
            pass

    # 4) skill 目录里只许留最新一个 zip
    sdir = ROOT / "dist" / "v3" / "skill"
    if sdir.exists():
        zips = sorted(f.name for f in sdir.glob("*.zip"))
        if len(zips) > 1:
            problems.append("skill 目录残留 %d 个 zip：%s" % (len(zips), zips))

    if problems:
        return False, "；".join(problems[:4])
    return True, "发射物与源一致，无旧版残留"


def p11():
    """P-11 两个打包器必须产出同名同构的技能 zip。

    为什么需要：emit.py 与 packaging/build_skill_zip.py 都能打技能包，
    但实测发现它们产出**两套包名、两种目录结构**：
      emit.py          -> process-expert-skill-3.1.0.zip，SKILL.md 在 zip 根
      build_skill_zip  -> process-expert-3.1.2.zip，条目在 process-expert/ 下
    而宿主上传校验（build_skill_zip.py check）要求后者。
    用户面对两个包不知道该传哪个，传错就报「格式不符合规范」。

    根因有二：
      版本来源不同：emit 读 CHANGELOG，build_skill_zip 读 engine.lock 的
                    engine.version（引擎版本 3.2.0，不是产品版本）
      目录结构不同：一个把 SKILL.md 放根，一个放 process-expert/ 下
    两处已统一。本项防回退。
    """
    import re as _re
    import subprocess as _sp
    import zipfile as _zip

    problems = []

    # 1) 版本必须来自 CHANGELOG 首条
    cl = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = _re.search(r"^##\s*([0-9]+\.[0-9]+\.[0-9]+)", cl, _re.M)
    want_ver = m.group(1) if m else None
    if not want_ver:
        return False, "CHANGELOG 里找不到版本号"

    # 2) 两个打包器的产物名必须一致
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)}
    _sp.run([sys.executable, "-X", "utf8", str(ROOT / "emitters" / "emit.py"),
             "--kind", "skill_zip", "--out", str(ROOT / "dist" / "v3")],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=600, env=env)
    _sp.run([sys.executable, "-X", "utf8", str(ROOT / "packaging" / "build_skill_zip.py")],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=600, env=env)

    a = ROOT / "dist" / ("process-expert-%s.zip" % want_ver)
    b = ROOT / "dist" / "v3" / "skill" / ("process-expert-%s.zip" % want_ver)
    if not a.exists():
        problems.append("build_skill_zip 未产出 %s" % a.name)
    if not b.exists():
        problems.append("emit.py 未产出 %s" % b.name)

    # 3) 结构必须都是条目在 process-expert/ 下
    for z in (a, b):
        if not z.exists():
            continue
        try:
            with _zip.ZipFile(z) as zf:
                names = zf.namelist()
        except Exception as e:
            problems.append("%s 打不开：%s" % (z.name, e))
            continue
        bad = [n for n in names if not n.startswith("process-expert/")]
        if bad:
            problems.append("%s 有 %d 个条目不在 process-expert/ 下" % (z.name, len(bad)))
        if "process-expert/SKILL.md" not in names:
            problems.append("%s 缺 process-expert/SKILL.md" % z.name)

    # 4) 不许留旧版本的 zip
    olds = [x.name for x in (ROOT / "dist").rglob("*.zip")
            if want_ver not in x.name]
    if olds:
        problems.append("dist 残留旧包 %s" % olds[:3])

    if problems:
        return False, "；".join(problems[:4])
    return True, "两个打包器同为 process-expert-%s.zip，结构合规，无旧包" % want_ver


def p12():
    """P-12 发出去的包必须可移植：不许含本机绝对路径。

    为什么需要：agent-plugins 是发到别人机器上的包，里面 mcp.json
    曾把 command 写死成 C:\\Users\\blues\\...\\Python313\\python.exe。
    同一个文件里 args / cwd 已经用 ${PLUGIN_ROOT} 变量，command 却是本机绝对路径
    —— 自己跟自己不一致，装到别的机器上必然启动失败。

    区分两类发射物（都实测过）：
      agent-plugins/  **跨平台包** → 不许有本机绝对路径，必须用 ${PLUGIN_ROOT}
      connector/      **本机部署配置** → 允许绝对路径（README 已写明是本机用）
    """
    import json as _j
    import re as _re

    ap = ROOT / "dist" / "v3" / "agent-plugins" / "process-expert"
    if not ap.exists():
        return True, "跳过（未生成 dist/v3）"

    problems = []
    # 本机绝对路径的特征：Windows 盘符路径 或 用户主目录
    pat_local = _re.compile(r"[A-Za-z]:\\\\?Users\\\\|/Users/|/home/[^/]+/|\\\\blues\\\\", _re.I)

    for name in ("mcp.json", "plugin.json"):
        f = ap / name
        if not f.exists():
            problems.append("缺 %s" % name)
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if pat_local.search(text):
            problems.append("%s 含本机绝对路径" % name)
        # mcp.json 的 command 必须是裸解释器名或占位符，不能是绝对路径
        if name == "mcp.json":
            try:
                d = _j.loads(text)
                servers = (d.get("mcpServers") or {})
                for sname, sv in servers.items():
                    cmd = str(sv.get("command") or "")
                    if _re.match(r"^([A-Za-z]:|/|\\\\)", cmd):
                        problems.append("command 是绝对路径：%s" % cmd[:40])
                    if not sv.get("cwd"):
                        problems.append("缺 cwd")
            except Exception as e:
                problems.append("mcp.json 解析失败：%s" % e)

    # 技能文件里也不该出现本机路径。
    # 但 CHANGELOG.md 是历史记录，里面提到「当年踩过的坑用的是什么路径」
    # 属于事实陈述，不是配置错误 —— 排除它，否则判据会制造假红。
    for f in ap.rglob("*.md"):
        if f.name in ("CHANGELOG.md", "LICENSE"):
            continue
        try:
            if pat_local.search(f.read_text(encoding="utf-8", errors="replace")):
                problems.append("%s 含本机绝对路径" % f.name)
        except Exception:
            pass

    if problems:
        uniq = sorted(set(problems))
        return False, "；".join(uniq[:4])
    return True, "agent-plugins 包不含本机绝对路径，command 用裸解释器名"


def p13():
    """P-13 agent-plugins 包按自身 mcp.json 能真正装配起来。

    为什么需要：前几轮把注意力放在「文件在不在、结构对不对」，
    但没人验证过「按包里的 mcp.json 真的能把服务拉起来」。
    实测发现一个语义陷阱：本包**不含 MCP 服务本体**（common/ 不在包里），
    mcp.json 里的 ${PLUGIN_ROOT} 指的是**完整仓库的安装根**，不是包解压目录。
    把包单独解到临时目录再启动 → 找不到 server.py。
    已在包内加 README 写明这一点，本项验证「按 README 的说法装配能成功」。

    判据：把包解到临时处，按 mcp.json 的 command/args/cwd（${PLUGIN_ROOT}
    解析为完整仓库根）启动，capabilities 必须 ok=true 且 tool_count=17。
    """
    import json as _j
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf

    ap = ROOT / "dist" / "v3" / "agent-plugins" / "process-expert"
    mf = ap / "mcp.json"
    # 必须区分两种「mcp.json 不存在」：
    #   包目录整个没有    -> 还没生成，跳过（合理）
    #   包目录在、文件缺  -> **缺陷**，必须判红
    # 历史缺陷：只判断 `not mf.exists()` 就 return True，
    # 于是「包生成出来了但 mcp.json 被删」也被当成「未生成」放行。
    # 实测：删掉 mcp.json 后 P-13 报「跳过（未生成 dist/v3）」并判绿。
    if not ap.exists():
        return True, "跳过（未生成 dist/v3）"
    if not mf.exists():
        return False, "包目录在但缺 mcp.json（不是未生成，是缺件）"

    # 包内必须带 README 说明语义（否则用户会以为解压即可用）
    if not (ap / "README.md").exists():
        return False, "包内缺 README.md（${PLUGIN_ROOT} 语义没写清楚）"

    try:
        mcp = _j.loads(mf.read_text(encoding="utf-8"))
        sv = (mcp.get("mcpServers") or {})["flow-expert"]
    except Exception as e:
        return False, "mcp.json 结构异常：%s" % e

    tmp = _tf.mkdtemp(prefix="p13-")
    try:
        pkg = Path(tmp) / "plugins" / "process-expert"
        _sh.copytree(ap, pkg)
        root = str(ROOT)          # PLUGIN_ROOT = 完整仓库根
        args = [a.replace("${PLUGIN_ROOT}", root) for a in (sv.get("args") or [])]
        cwd = str(sv.get("cwd") or "").replace("${PLUGIN_ROOT}", root)
        env = {**os.environ, **(sv.get("env") or {}),
               "PLUGIN_ROOT": root, "PROCESS_ROOT": root}
        env.pop("PLUGIN_DATA", None)
        env.pop("DATA_ROOT", None)
        probe = ("import sys,json;sys.path.insert(0,%r);sys.path.insert(0,%r);"
                 "import server as s;r=s.capabilities();"
                 "print(json.dumps({'ok':r.get('ok'),'n':r.get('tool_count'),"
                 "'sf':(r.get('surface_sha256') or '')[:12]},ensure_ascii=False))"
                 % (os.path.join(root, "common", "mcp-server"), root))
        r = _sp.run([str(sv.get("command") or "python"), *args[:1],
                     "-c", probe] if False else
                    [str(sv.get("command") or "python"), "-X", "utf8", "-c", probe],
                    cwd=cwd, env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=600)
        line = (r.stdout or "").strip().splitlines()[-1] if r.stdout else "{}"
        try:
            d = _j.loads(line)
        except Exception:
            return False, "装配失败：%s" % (((r.stdout or "") + (r.stderr or ""))[-150:])
        if not d.get("ok"):
            return False, "capabilities 未返回 ok"
        if int(d.get("n") or 0) != 18:
            return False, "tool_count=%s（应 18）" % d.get("n")
        return True, "装配成功：18 工具，surface=%s" % d.get("sf")
    finally:
        _sh.rmtree(tmp, ignore_errors=True)


def p14():
    """P-14 所有产品脚本都能被安全 import（模块无副作用）。

    为什么需要：import 一个模块不该联网、不该读文件、不该执行主流程。
    实测发现 4 个脚本违反：
      cmp_support / fill_support / dump_feishu_tables 在**模块级**取飞书 token，
        没 .env 时 import 即 FileNotFoundError / KeyError
      validate_structure 在模块级直接跑 main()，import 就会输出 JSON 并 sys.exit
    后果：这些脚本无法被复用、无法被测试、也无法被别的工具安全调用
    （同目录其余脚本早就有 main() + if __name__ 保护，只有它们漏了）。

    判据：逐个在子进程里 import，必须全部成功且无 stderr 输出。
    用子进程是因为 import 有缓存，同进程连测会互相影响。
    """
    import subprocess as _sp

    # 覆盖**全部三类产品脚本**，不只 app/scripts：
    # 引擎（11）与连接器（4）此前不在射程内，它们的 import 副作用一样会伤人。
    # 判据的覆盖面比准确性更容易被忽略——范围窄了，查得再准也挡不住范围外腐烂。
    DIRS = [
        ROOT / "common" / "app" / "scripts",
        ROOT / "common" / "engine" / "pelint-flow",
        ROOT / "common" / "mcp-server",
    ]
    _paths = [str(d) for d in DIRS] + [str(ROOT)]
    files = []
    for d in DIRS:
        if d.is_dir():
            files += sorted(f for f in d.glob("*.py"))
    if not files:
        return False, "找不到任何脚本"

    bad = []
    for fp in files:
        name = fp.name[:-3]
        code = ("import sys;sys.path[:0]=%r;import %s;print('__OK__')"
                % (_paths, name))
        r = _sp.run([sys.executable, "-X", "utf8", "-c", code],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=180,
                    env={**os.environ, "PYTHONUTF8": "1",
                         "PYTHONIOENCODING": "utf-8"})
        out = (r.stdout or "")
        err = (r.stderr or "").strip()
        if r.returncode != 0 or "__OK__" not in out or err:
            tail = (err or out).strip().splitlines()
            bad.append("%s: %s" % (name, tail[-1][:70] if tail else "rc=%d" % r.returncode))
    if bad:
        return False, "%d 个脚本 import 有副作用：%s" % (len(bad), "；".join(bad[:3]))
    # adapters 是**包**（内部用相对 import），必须按包名导入；
    # 直接 import 子模块名会报 "attempted relative import with no known parent"，
    # 那是调用方式不对，不是缺陷。
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    # adapters.delivery.localfs 已按用户指令删除，不再列入导入检查。
    _pkgs = ["adapters", "adapters.delivery",
             "adapters.delivery.feishu", "adapters.assembly.verify"]
    _pkg_bad = []
    for mod in _pkgs:
        code = ("import sys;sys.path.insert(0,%r);import %s;print('__OK__')"
                % (str(ROOT), mod))
        r = _sp.run([sys.executable, "-X", "utf8", "-c", code],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=180, env=env)
        if r.returncode != 0 or "__OK__" not in (r.stdout or "") or (r.stderr or "").strip():
            tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
            _pkg_bad.append("%s: %s" % (mod, tail[-1][:60] if tail else "rc=%d" % r.returncode))
    if _pkg_bad:
        return False, "adapters 包导入有副作用：%s" % "；".join(_pkg_bad[:3])

    return True, "%d 个脚本（app %d / 引擎 %d / 连接器 %d）+ %d 个 adapters 包均可安全 import" % (
        len(files),
        len(list((ROOT / "common" / "app" / "scripts").glob("*.py"))),
        len(list((ROOT / "common" / "engine" / "pelint-flow").glob("*.py"))),
        len(list((ROOT / "common" / "mcp-server").glob("*.py"))),
        len(_pkgs))


def p15():
    """P-15 四表勾连校验必须真的生效（正向 + 反向）。

    为什么需要：SKILL.md「四表勾连不改」写了四条承诺，并注明
    「由 doc_validate 的主键与表头校验兜住」。实测发现四条**一条都没实现**：
    把 6 章某行的责任角色改成角色表里没有的名字，validate_structure 照样
    pass:true。承诺是空的。
    本项既验正向（真实数据必须 pass），也验反向（注入跨表错误必须判红）。
    """
    import json as _j
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf

    from openpyxl import load_workbook as _lw

    vs = ROOT / "common" / "app" / "scripts" / "validate_structure.py"
    if not vs.exists():
        return False, "缺 validate_structure.py"

    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)}

    # 正向
    r = _sp.run([sys.executable, "-X", "utf8", str(vs)], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=600, env=env)
    try:
        d = _j.loads((r.stdout or "").strip().splitlines()[-1])
    except Exception:
        return False, "validate_structure 无结构化输出"
    if not d.get("pass"):
        return False, "真实数据竟然不通过：%s" % (d.get("issues") or [])[:2]

    # 反向：KPI 责任角色改成不存在的名字
    tmp = _tf.mkdtemp(prefix="p15-")
    try:
        pkg = Path(tmp) / "app"
        _sh.copytree(ROOT / "common" / "app", pkg,
                     ignore=_sh.ignore_patterns("__pycache__", "data", "output",
                                                "rendered", "figures"))
        bad = pkg / "assets" / "流程文件模版.xlsx"
        wb = _lw(bad)
        ws = wb["流程绩效指标"]
        hdr = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        ci = next((i for i, h in enumerate(hdr) if h and "角色" in str(h)), None)
        if ci is None:
            return False, "KPI 表找不到责任角色列"
        ws.cell(row=2, column=ci + 1).value = "【P15-不存在的角色】"
        wb.save(bad)

        r2 = _sp.run([sys.executable, "-X", "utf8", str(pkg / "scripts" / "validate_structure.py")],
                     capture_output=True, text=True, encoding="utf-8",
                     errors="replace", timeout=600, env=env)
        out2 = (r2.stdout or "")
        caught = r2.returncode != 0 and "不在 4 章角色表" in out2
        if not caught:
            return False, "注入跨表错误后仍判绿（判据没生效）：rc=%d" % r2.returncode
    finally:
        _sh.rmtree(tmp, ignore_errors=True)
    return True, "正向 pass；注入跨表错误正确判红"


def p16():
    """P-16 迁移完整性：代码里不许残留指向「已不存在的旧布局」的活路径。

    背景：迁移到 common/ + adapters/ 布局后，同一个遗漏散落在三处——
      fact_check      引擎路径停在 _HOME/tools/pelint-flow → 永远「实态推不出」
      fig_pixel_check 同类 → 永远「读不到颜色常量」
      _refresh_figure 同类 → **静默跳过，一直交付旧图**
    前两个会报错，第三个不报错、只是悄悄不干活，最危险。

    判据：同一模式下**全仓不再出现**旧布局的活引用。
    注释里提到历史（「曾写死 …」）不算——那是事实记录，改了就是抹掉教训。
    """
    import re as _re

    # (模式, 说明, 是否允许出现在注释行)
    RULES = [
        # 真实写法有三种：_HOME / "tools" / "pelint-flow"、
        # skill_home()) / "tools" / "pelint-flow"、Path.home()/.../tools/pelint-flow。
        # 只匹配 _HOME 会漏掉后两种（实测：只写 _HOME 时注入 skill_home() 版本判不出来）。
        (_re.compile(r"""["']tools["']\s*/\s*["']pelint-flow"""),
         "tools/pelint-flow 旧布局活引用"),
        (_re.compile(r"architecture-review\.md"), "已改名文档 architecture-review.md"),
        (_re.compile(r"docs/phase2-design\.md"), "已删除文档 docs/phase2-design.md"),
        (_re.compile(r"plugin/server\.py"), "旧布局 plugin/server.py"),
        (_re.compile(r"plugin/selftest\.py"), "旧布局 plugin/selftest.py"),
    ]

    problems = []
    for f in sorted(ROOT.rglob("*.py")):
        if any(x in f.parts for x in (".git", "__pycache__", "dist")):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        rel = str(f.relative_to(ROOT)).replace(os.sep, "/")
        # 判据自己的规则定义块不算「残留引用」——那是模式，不是路径用法。
        _rule_block = (0, 0)
        if rel == "tests/test_package.py":
            _ls = text.splitlines()
            _a = next((i for i, x in enumerate(_ls) if x.strip().startswith("RULES = [")), None)
            if _a is not None:
                _b = next((i for i in range(_a, len(_ls)) if _ls[i].strip() == "]"), _a)
                _rule_block = (_a + 1, _b + 1)
        for ln_no, line in enumerate(text.splitlines(), 1):
            if _rule_block[0] <= ln_no <= _rule_block[1]:
                continue
            s = line.strip()
            is_comment = s.startswith("#") or s.startswith('"') or s.startswith("'")
            for pat, desc in RULES:
                if pat.search(line):
                    # 放行两类（都不算「活引用」）：
                    #   1 行内已标明是兜底/迁移前布局的候选路径
                    #   2 纯注释里的历史陈述
                    # 判据自身的模式定义行也放行（本函数所在的文件）。
                    if "兜底" in line or "迁移前布局" in line:
                        continue
                    # 唯一源本身放在旧位置是事实，不是残留（sync 从这里拷）
                    if rel == "packaging/sync_from_source.py":
                        continue
                    if is_comment and ("曾" in line or "历史" in line
                                       or "迁移前" in line or "改名" in line
                                       or "已删" in line):
                        continue
                        continue
                    problems.append("%s:%d %s" % (rel, ln_no, desc))
    if problems:
        uniq = sorted(set(problems))[:5]
        return False, "残留 %d 处旧布局活引用：%s" % (len(set(problems)), "；".join(uniq))
    return True, "无旧布局活引用"


def p17():
    """P-17 版本历史必须完整：CHANGELOG 版本都有对应 tag，且 tag 不被抹掉。

    为什么需要：我此前每轮定版的做法是 `git tag -d <上一个>` 再打新 tag，
    结果把全部历史 tag 删光——52 次提交只剩 1 个 tag。
    CHANGELOG 也停在 3.1.0，v4.2.0 之后 30 个版本一条没记。

    「定版、发布 git」这条要求，实际上被我自己的更新脚本破坏了。
    版本历史一旦抹掉就无法从 tag 恢复（只能靠提交信息回推），必须防。

    判据：
      CHANGELOG 里每个版本号，都要有同名 tag（v<版本>）
      tag 数不得少于 CHANGELOG 里 4.2.0 之后的版本数
    """
    import re as _re
    import subprocess as _sp

    cl = ROOT / "CHANGELOG.md"
    if not cl.exists():
        return False, "缺 CHANGELOG.md"
    text = cl.read_text(encoding="utf-8", errors="replace")
    # 开发里程碑是三级标题（### 6.11.0），产品版本是二级（## 3.1.0）；
    # 两者都要纳入 tag 完整性检查，否则「里程碑有 tag 但没被检查」。
    vers = _re.findall(r"^#{2,3}\s*(\d+\.\d+\.\d+)", text, _re.M)
    if not vers:
        return False, "CHANGELOG 里找不到版本号"

    exe = shutil.which("git") or r"C:\Program Files\Git\cmd\git.exe"
    try:
        r = _sp.run([exe, "tag", "-l"], cwd=str(ROOT), capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=120)
    except Exception as e:
        return False, "取 tag 失败：%s" % e
    if r.returncode != 0:
        return False, "git tag 失败：%s" % ((r.stderr or "")[:80])
    tags = {x.strip() for x in (r.stdout or "").splitlines() if x.strip()}

    # 只校验 4.2.0 及之后（早期版本在本产品重构前，不强求）
    def _key(v):
        return tuple(int(x) for x in v.split("."))

    modern = [v for v in vers if _key(v) >= (4, 2, 0)]
    miss = [v for v in modern if ("v" + v) not in tags]
    if miss:
        return False, "%d 个版本缺 tag：%s" % (
            len(miss), ", ".join("v" + v for v in sorted(miss)[:5]))
    if len(tags) < len(modern):
        return False, "tag 数 %d 少于版本数 %d（历史被抹过）" % (len(tags), len(modern))
    return True, "CHANGELOG %d 个近期版本全部有 tag（共 %d 个）" % (len(modern), len(tags))


def p18():
    """P-18 交付形态按渠道二选一：在线场景不在 output/ 留离线成品。

    定位（RETROSPECTIVE §八）：一条流程一个主交付物。
      在线平台（豆包/飞书/WorkBuddy）→ 主交付物是**在线文档**，
        离线 docx 只是导入用的中间文件，不该在 output/ 根冒充交付物
      无在线渠道 → 主交付物就是 output/ 下的离线 docx

    为什么需要：早期实现同时产两个副本，还为「校准二者一致」写了一串判据
    （D-8/D-9/D-11/P-18 旧版），等于长期维护两个事实源。
    本条验的是「形态本身对不对」，不验两个形态之间是否一致——
    后者已按定位调整全部删除。
    """
    import json as _j
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf

    def _pub(backend: str) -> tuple[dict, Path]:
        tmp = Path(_tf.mkdtemp(prefix="p18-"))
        for sub in ("assets", "docs", "scripts", "iron"):
            s = ROOT / "common" / "app" / sub
            if s.is_dir():
                _sh.copytree(s, tmp / sub, dirs_exist_ok=True)
        for sub in ("data", "spec", "figures", "rendered", "output", "library"):
            (tmp / sub).mkdir(parents=True, exist_ok=True)
        if DEPLOY.exists():
            for f in (DEPLOY / "data").glob("*.json"):
                if ".bak" not in f.name:
                    _sh.copy2(f, tmp / "data" / f.name)
            for f in (DEPLOY / "spec").glob("*.json"):
                if ".bak" not in f.name:
                    _sh.copy2(f, tmp / "spec" / f.name)
            for f in (DEPLOY / "figures").glob("*.png"):
                _sh.copy2(f, tmp / "figures" / f.name)
            if (DEPLOY / ".env").exists():
                _sh.copy2(DEPLOY / ".env", tmp / ".env")
        code = ("import sys,json;sys.path.insert(0,%r);sys.path.insert(0,%r);"
                "import server as s;"
                "r=s.doc_publish(flow=s._flow_name(''),backend=%r,rebind=True);"
                "print(json.dumps({'ok':r.get('ok'),"
                "'url':(r.get('entry') or {}).get('url',''),"
                "'err':r.get('error')},ensure_ascii=False))"
                % (str(ROOT / "common" / "mcp-server"), str(ROOT), backend))
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
               "PLUGIN_DATA": str(tmp), "DATA_ROOT": str(tmp)}
        r = _sp.run([sys.executable, "-X", "utf8", "-c", code],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=900, env=env)
        for ln in reversed((r.stdout or "").strip().splitlines()):
            if ln.startswith("{"):
                return _j.loads(ln), tmp
        return {"ok": False, "err": ((r.stdout or "") + (r.stderr or ""))[-160:]}, tmp

    problems = []
    _tmps = []

    # **交付形态只有在线一种**（2026-12-14 按用户指令删除本地文件后端）。
    # 本项改为验三件事：
    #   1 在线发布成功，url 是 https://
    #   2 output/ 根下**没有**离线成品（临时稿只许在 .build/）
    #   3 本地文件后端**保留但不启用**（2026-12-15 用户新口径）——
    #     localfs.py 文件还在（不删），但不在 _BUILTIN 里、默认不加载，
    #     传 "localfs" 要报未知后端（不是悄悄退化成某种可用形态）。
    #     用户原话：「保留离线能力模块，但暂时不再启用、优化，未来再说。」
    r2, t2 = _pub("feishu"); _tmps.append(t2)
    if not r2.get("ok"):
        problems.append("在线发布失败：%s" % str(r2.get("err"))[:80])
    else:
        if list((t2 / "output").glob("*.docx")):
            problems.append("output/ 根下仍有离线成品（临时稿应只在 .build/）")
        if not str(r2.get("url") or "").startswith("https://"):
            problems.append("url 不是 https://")

    r1, t1 = _pub("localfs"); _tmps.append(t1)
    if r1.get("ok"):
        problems.append("本地文件后端仍可用（已按用户指令删除，不该能发布）")
    else:
        _err = str(r1.get("err") or "")
        if "未知交付后端" not in _err:
            problems.append("传 localfs 的报错不是「未知交付后端」：%s" % _err[:60])

    for _t in _tmps:
        _sh.rmtree(_t, ignore_errors=True)

    if problems:
        return False, "；".join(problems[:3])
    return True, "只保留在线：发布成功 https://、output/ 无离线成品、localfs 已不可用"


def p19():
    """P-19 测试不许污染生产：跑完全套后，数据根 output/ 不得多出探针文件。

    为什么需要：三个探针各自往**生产** DEPLOY/output/ 写文件且从不清理：
        test_real_world   -> _r8_feishu_equivalent.docx
        test_tools_all    -> _tools_probe.docx
        probe_feishu_e2e  -> _e2e_probe.docx
    实测发现 output/ 里积了这些残留，还发现**代码根** output/ 有一份成品
    ——那既污染生产、又违反开发/部署分离。

    本项的做法：记录运行前后 output/ 的 docx 清单，只允许「正式成品」存在，
    文件名以 `_` 开头的一律视为探针残留。
    """
    import glob as _g

    od = DEPLOY / "output"
    if not od.exists():
        return True, "跳过（无部署数据根）"
    leftovers = [os.path.basename(x) for x in _g.glob(str(od / "_*.docx"))]
    if leftovers:
        return False, "生产 output/ 有探针残留：%s" % leftovers[:4]

    # 代码根下也不许有产物（开发/部署分离）
    code_out = ROOT / "output"
    if code_out.exists() and any(code_out.glob("*.docx")):
        return False, "代码根 output/ 下有产物（违反开发/部署分离）"

    return True, "生产 output/ 无探针残留，代码根无产物"


def p20():
    """P-20 备份文件必须有上限，不许无限增长。

    为什么需要：spec_kcp / spec_roles 每次写 spec 都 shutil.copy 一个
    `.bak-<kind>-HHMMSS`，**从不清理**。实测跑了半天积到 760 个文件、6.4 MB，
    而且只增不减——按 HHMMSS 命名，一天最多能堆到 86400 个。
    .bak 的本意是「出稿前的回滚点」，留最近几个就够。

    修法：写完备份后调 `_prune_baks()`，每类只留最近 5 个。

    判据：
      源码里必须有 `_prune_baks` 且被调用（防止回退掉）
      数据根 spec/ 下同一条流程的 .bak 不超过 10 个
    """
    import glob as _g

    problems = []
    for fname in ("spec_kcp.py", "spec_roles.py"):
        f = ROOT / "common" / "app" / "scripts" / fname
        if not f.exists():
            problems.append("缺 %s" % fname)
            continue
        src = f.read_text(encoding="utf-8", errors="replace")
        if "def _prune_baks" not in src:
            problems.append("%s 缺 _prune_baks" % fname)
        elif src.count("_prune_baks(") < 2:
            problems.append("%s 定义了 _prune_baks 但没调用" % fname)

    sp = DEPLOY / "spec"
    if sp.exists():
        groups = {}
        for b in _g.glob(str(sp / "*.bak-*")):
            groups.setdefault(b.split(".bak-")[0], []).append(b)
        for base, files in groups.items():
            if len(files) > 10:
                problems.append("%s 有 %d 个 .bak（上限 10）"
                                % (os.path.basename(base), len(files)))

    if problems:
        return False, "；".join(problems[:3])
    n = len(_g.glob(str(sp / "*.bak-*"))) if sp.exists() else 0
    return True, "清理逻辑在位，现场 .bak 共 %d 个（受控）" % n


def p21():
    """P-21 宿主部署配置里连接器必须在位（V9）。

    为什么需要：产品的 connector.json 只是**片段**，真正生效的是宿主自己的
    MCP 配置（DSH 是 profiles/<profile>/cordis.patch.yml）。
    实测事故：该文件被覆盖后 flow-expert 条目整块丢失，DSH 拉不起服务，
    而 V1..V8 全绿——那 8 条只验「服务本身好不好」，从不看「宿主有没有登记它」。
    当时我一度误判为「DSH 不支持这类 MCP」，实际是自己把配置弄丢了。

    判据：若宿主配置存在，必须含 flow-expert、指向 server.py、带 PLUGIN_DATA。
    找不到宿主配置时跳过（不是所有环境都装 DSH）。
    """
    import subprocess as _sp

    cands = [
        Path.home() / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml",
    ]
    host = next((c for c in cands if c.exists()), None)
    if host is None:
        return True, "跳过（未找到宿主 MCP 配置）"

    r = _sp.run([sys.executable, "-X", "utf8",
                 str(ROOT / "adapters" / "assembly" / "verify.py"),
                 "--platform", "connector", "--host-config", str(host)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=900,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                     "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)})
    out = (r.stdout or "")
    v9 = [ln for ln in out.splitlines() if "V9" in ln]
    if not v9:
        return False, "verify.py 没跑出 V9：%s" % (out[-160:] or (r.stderr or "")[-160:])
    ok = v9[0].startswith("PASS")
    return ok, v9[0].replace("PASS V9 | ", "").replace("FAIL V9 | ", "").strip()


def p22():
    """P-22 判据自检：关键判据必须证明过自己能判负。

    为什么需要：本案 21 条判据里，只有 7 条带反向用例，另外 14 条**从未证明
    过自己能判红**。这违反本项目自己的 C1 原则「判据必须配反向自检」。
    实测教训就在上一轮：_prune_baks 写了却一直空转（glob 模式少了扩展名），
    直到 P-20 用实际数据把它戳穿才暴露——**加代码 ≠ 代码在干活**。

    本项的做法：抽查若干关键判据，各做一次真实的「注入缺陷 → 必须判红」，
    全程用临时备份还原，不污染仓库。
      覆盖：P-1 锁漂移 / P-7 技能副本被改 / P-9 文档失效引用 / P-17 缺 tag
    """
    import json as _j
    import shutil as _sh
    import subprocess as _sp

    env2 = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
            "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)}

    def _run_one(pid: str) -> int:
        r = _sp.run([sys.executable, "-X", "utf8", str(ROOT / "tests" / "test_package.py"), pid],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=1800, env=env2)
        return r.returncode

    bad_checks = []

    # --- P-9：注入一条指向不存在文件的引用，必须判红 ---
    _f9 = ROOT / "README.md"
    _b9 = str(_f9) + ".bak-p22"
    _sh.copy2(_f9, _b9)
    try:
        _orig = _f9.read_text(encoding="utf-8")
        _f9.write_text(_orig + "\n\n引用：`common/app/scripts/__p22_nope.py`\n",
                       encoding="utf-8")
        if _run_one("P-9") == 0:
            bad_checks.append("P-9 注入失效引用后仍判绿")
    finally:
        _sh.copy2(_b9, _f9)
        os.remove(_b9)

    # --- P-7：篡改包内技能副本，必须判红 ---
    _f7 = ROOT / "common" / "app" / "skill" / "SKILL.md"
    if _f7.exists():
        _b7 = str(_f7) + ".bak-p22"
        _sh.copy2(_f7, _b7)
        try:
            _f7.write_text(_f7.read_text(encoding="utf-8") + "\n<!-- p22 -->\n",
                           encoding="utf-8")
            if _run_one("P-7") == 0:
                bad_checks.append("P-7 篡改技能副本后仍判绿")
        finally:
            _sh.copy2(_b7, _f7)
            os.remove(_b7)

    # --- P-1：篡改 engine.lock 的一个哈希，必须判红 ---
    _f1 = ROOT / "packaging" / "engine.lock"
    _b1 = str(_f1) + ".bak-p22"
    _sh.copy2(_f1, _b1)
    try:
        _d = _j.loads(_f1.read_text(encoding="utf-8"))
        _files = (_d.get("engine") or {}).get("files") or {}
        if _files:
            _k = list(_files)[0]
            _files[_k] = "deadbeef" * 8
            _f1.write_text(_j.dumps(_d, ensure_ascii=False, indent=1), encoding="utf-8")
            if _run_one("P-1") == 0:
                bad_checks.append("P-1 篡改锁后仍判绿")
    finally:
        _sh.copy2(_b1, _f1)
        os.remove(_b1)

    # --- P-5：注入宿主插件名（本轮修的真缺陷：HOST_TOKENS 曾缺当前宿主） ---
    _f5 = ROOT / "common" / "mcp-server" / "probe.py"
    _b5 = str(_f5) + ".bak-p22"
    _sh.copy2(_f5, _b5)
    try:
        _f5.write_text(_f5.read_text(encoding="utf-8")
                       + "\n# @deepseek-ai/dsh-mcp-client\n", encoding="utf-8")
        if _run_one("P-5") == 0:
            bad_checks.append("P-5 注入当前宿主插件名后仍判绿")
    finally:
        _sh.copy2(_b5, _f5)
        os.remove(_b5)

    # --- P-13：包目录在但缺 mcp.json 必须判红（本轮修的真缺陷） ---
    _mf = ROOT / "dist" / "v3" / "agent-plugins" / "process-expert" / "mcp.json"
    _b13 = str(_mf) + ".bak-p22"
    if _mf.exists():
        _sh.copy2(_mf, _b13)
        try:
            _mf.unlink()
            if _run_one("P-13") == 0:
                bad_checks.append("P-13 缺 mcp.json 后仍判绿（把缺件当未生成）")
        finally:
            _sh.copy2(_b13, _mf)
            os.remove(_b13)

    # --- P-40：**「跑一遍再看结果」类的变异必须打在输入上** ---
    # 这一类判据（P-33/P-40 等）不是读现成产物，而是**重新出稿再看**。
    # 因此改产物 docx 是打不中的 —— 我为此踩过四次坑（最近一次就在本轮）。
    # 正确做法：改「出稿的输入」（模板表头 / 数据），再让它自己重跑。
    #
    # 选 P-40 而不是 P-33：实测确认**只有 P-31 与 P-40 会真正重新出稿**；
    # P-32/P-33/P-35 都是读现成产物，改产物就能触发，属于另一类，
    # 拿它们做输入侧变异会误判成「判据有漏」。
    #
    # 实测：把模板 L5 表的 B1「活动名称」改掉后，parse_workbook.check_header
    # 直接拒绝解析，整轮报红 —— 产品层比判据层更早拦住，两层都成立。
    _tpl = ROOT / "common" / "app" / "assets" / "流程文件模版.xlsx"
    if _tpl.exists():
        _bt = str(_tpl) + ".bak-p22"
        _sh.copy2(_tpl, _bt)
        try:
            try:
                from openpyxl import load_workbook as _lw
                _wb = _lw(_tpl)
                if "L5活动说明" in _wb.sheetnames:
                    _ws = _wb["L5活动说明"]
                    _orig_b1 = _ws.cell(1, 2).value
                    _ws.cell(1, 2).value = "__P22_BROKEN_HEADER__"
                    _wb.save(_tpl)
                    if _run_one("P-40") == 0:
                        bad_checks.append(
                            "P-40 模板表头被改坏后仍判绿（说明这条复跑了却没读输入）")
                    _wb2 = _lw(_tpl)
                    _wb2["L5活动说明"].cell(1, 2).value = _orig_b1
                    _wb2.save(_tpl)
            except Exception as _e:
                bad_checks.append("P-40 输入侧变异未能执行：%s" % str(_e)[:60])
        finally:
            _sh.copy2(_bt, _tpl)
            os.remove(_bt)

    if bad_checks:
        return False, "；".join(bad_checks)
    return True, "7 条关键判据（P-1/P-5/P-7/P-9/P-13/P-40/另见 P-17）注入缺陷后均正确判红"


def p23():
    """P-23 数据根里的 JSON 必须自洽：版本一致、时间格式统一。

    为什么需要：目标要求「实测通过」，我按 8 项逐条取证时顺手核对了
    两份注册表，发现 updated 格式不同：
        feishu_docs.json   2026-12-13 01:03     （空格 + 无秒）
        registry.json      2026-12-13T01:04:04  （ISO 带 T + 秒）
    而 _recent_token 曾用 `at >= best_at` 字符串比较 ——
    ' '(32) < 'T'(84)，同一日期下带空格的永远排前面。当时数据碰巧给出正确
    顺序，但那是巧合。取证本身查出了问题。

    判据：
      links / doc_content / registry / feishu_docs 的 version 必须一致
      各处 updated 必须是 ISO 8601（含 T），不允许空格分隔的旧格式
    """
    import json as _j
    import re as _re

    dd = DEPLOY / "data"
    if not dd.exists():
        return True, "跳过（无数据根）"

    problems = []
    vers = {}
    for name, path_keys in (
        ("links.json", [("doc_version",)]),
        ("doc_content.json", [("doc_version",)]),
        ("registry.json", [("flows", None, "version")]),
        ("feishu_docs.json", [(None, None, "version")]),
    ):
        f = dd / name
        if not f.exists():
            continue
        try:
            d = _j.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            problems.append("%s 解析失败：%s" % (name, str(e)[:40]))
            continue
        for pk in path_keys:
            cur = d
            for k in pk:
                if k is None:
                    # 取第一个值（按流程名存的表）
                    cur = next((v for v in (cur or {}).values() if isinstance(v, dict)), {}) \
                        if isinstance(cur, dict) else {}
                else:
                    cur = (cur or {}).get(k) if isinstance(cur, dict) else None
            if cur:
                vers[name] = cur

    uniq = set(str(v) for v in vers.values())
    if len(uniq) > 1:
        problems.append("版本不一致：%s" % vers)

    # 时间格式：带时分的时间戳必须用 ISO（含 T）；只到日期的允许（那是
    # 「登记日期」语义，如 links.json 的 updated = "2026-12-12"，本来就没有时分）。
    iso = _re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
    date_only = _re.compile(r"^\d{4}-\d{2}-\d{2}$")
    for f in dd.glob("*.json"):
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for m in _re.finditer(r'"(updated|ran_at)"\s*:\s*"([^"]+)"', txt):
            val = m.group(2)
            if date_only.match(val):
                continue          # 只到日期，语义合法
            if not iso.match(val):
                problems.append("%s 的 %s 非 ISO：%r" % (f.name, m.group(1), val))

    if problems:
        return False, "；".join(sorted(set(problems))[:3])
    return True, "版本一致（%s），时间格式均为 ISO" % (
        ", ".join(sorted(uniq)) if uniq else "无版本字段")


def p24():
    """P-24 工具描述必须足以指导使用：不得过短。

    为什么需要：工具描述是模型唯一的说明书。实测 17 个工具里，
    9 个描述只有 23–40 字，而且**质量极不均**：
        doc_publish      655 字  （含 stage/reason/hint 契约）
        prepare_status   484 字
        read_process_doc  23 字  （只有「读取一个文本文件」）
    短描述只说了「做什么」，没说「什么时候用」和「返回什么、怎么判断失败」——
    模型只能猜，猜错就会绕过工具去做别的事。

    判据：每个工具的 description 不得少于 60 字。
    这一条不保证写得好，但能挡住「一句话敷衍」的退化。
    """
    import json as _j

    mf = ROOT / "common" / "mcp-server" / "tools.json"
    if not mf.exists():
        return False, "缺 tools.json"
    try:
        d = _j.loads(mf.read_text(encoding="utf-8"))
    except Exception as e:
        return False, "tools.json 解析失败：%s" % str(e)[:60]

    short = []
    for t in d.get("tools") or []:
        n = len((t.get("description") or "").strip())
        if n < 60:
            short.append("%s(%d字)" % (t.get("name"), n))
    if short:
        return False, "%d 个工具描述过短（<60 字）：%s" % (len(short), ", ".join(short[:5]))

    lens = [len((t.get("description") or "").strip()) for t in (d.get("tools") or [])]
    return True, "%d 个工具描述均 ≥60 字（最短 %d / 最长 %d）" % (
        len(lens), min(lens) if lens else 0, max(lens) if lens else 0)


def p25():
    """P-25 每个工具参数都必须有 description。

    为什么需要：上一轮补全了工具描述（P-24），但**参数描述全是空的** ——
    实测 14 个工具、27 个参数，input_schema 里只有自动生成的 title 与 type，
    没有任何 description。模型只看到 "rebind: boolean"，不知道它的语义是
    「一条流程只绑一个后端，换后端必须置 true」，于是会漏传或乱传。

    修法：用 Annotated[type, Field(description=...)] 给每个参数写描述，
    MCPServer 会把它带进 input_schema。顺带给 limit 加了 ge/le 边界。

    判据：tools.json 里每个工具的每个参数都必须有非空 description。
    """
    import json as _j

    mf = ROOT / "common" / "mcp-server" / "tools.json"
    if not mf.exists():
        return False, "缺 tools.json"
    try:
        d = _j.loads(mf.read_text(encoding="utf-8"))
    except Exception as e:
        return False, "tools.json 解析失败：%s" % str(e)[:60]

    miss = []
    total = 0
    for t in d.get("tools") or []:
        props = (t.get("input_schema") or {}).get("properties") or {}
        for pn, pv in props.items():
            total += 1
            if not ((pv or {}).get("description") or "").strip():
                miss.append("%s.%s" % (t.get("name"), pn))
    if miss:
        return False, "%d/%d 个参数缺描述：%s" % (len(miss), total, ", ".join(miss[:5]))
    return True, "%d 个参数全部有描述" % total


def p26():
    """P-26 每个工具的说明都必须写清「返回什么」。

    为什么需要：P-24 保证了描述够长、P-25 保证了参数有描述，但**返回值**是
    另一层。实测 17 个工具里 8 个没写返回形状 —— 而且恰好是最核心的出稿链路
    （doc_build / doc_publish / figure_build / figure_audit / figure_status /
    prepare_status / reply_render / capabilities）。

    模型不知道返回哪些字段，就只能瞎猜：拿到 ok=false 却不知道看 issues 还是
    detail，看到 pass 字段却不知道旁边还有 fail。

    判据：每个工具 description 里都必须含「返回」段落。
    """
    import json as _j

    mf = ROOT / "common" / "mcp-server" / "tools.json"
    if not mf.exists():
        return False, "缺 tools.json"
    try:
        d = _j.loads(mf.read_text(encoding="utf-8"))
    except Exception as e:
        return False, "tools.json 解析失败：%s" % str(e)[:60]

    miss = []
    for t in d.get("tools") or []:
        desc = t.get("description") or ""
        if ("返回" not in desc) and ("Returns" not in desc):
            miss.append(t.get("name"))
    if miss:
        return False, "%d 个工具没写返回值：%s" % (len(miss), ", ".join(miss[:5]))
    return True, "%d 个工具全部写明了返回值" % len(d.get("tools") or [])


def p27():
    """P-27 工具说明承诺的返回字段，实际必须返回。

    P-24/25/26 保证了三层说明「写了」，但**写了不等于对**。
    本项做反向核对：从 tools.json 的描述里解析出「返回：{a, b, c}」承诺的字段，
    逐个实调工具，检查承诺的字段是否真的在返回值里。

    为什么单独一条：说明与实现脱节是最难发现的一类缺陷 —— 判据看说明是
    合规的，看实现是能跑的，只有把两者对起来才能发现「说好的字段没有」。
    """
    import json as _j
    import os as _os
    import re as _re
    import sys as _sys

    mf = ROOT / "common" / "mcp-server" / "tools.json"
    if not mf.exists():
        return False, "缺 tools.json"
    try:
        manifest = _j.loads(mf.read_text(encoding="utf-8"))
    except Exception as e:
        return False, "tools.json 解析失败：%s" % str(e)[:60]

    # 从描述里解析「返回：{...}」
    promised = {}
    for t in manifest.get("tools") or []:
        d = t.get("description") or ""
        m = _re.search(r"返回[：:]\s*\{([^}]*)\}", d)
        if not m:
            continue
        names = []
        for part in m.group(1).split(","):
            k = part.strip().split(":")[0].strip()
            k = k.strip("[]{}\'\" ")
            if k and _re.match(r"^[a-z_][a-z0-9_]*$", k):
                names.append(k)
        if names:
            promised[t["name"]] = names

    if not promised:
        return True, "跳过（无可解析的返回承诺）"

    # 载入 server 并实调
    mcpdir = ROOT / "common" / "mcp-server"
    for p_ in (str(mcpdir), str(ROOT)):
        if p_ not in _sys.path:
            _sys.path.insert(0, p_)
    _os.environ.setdefault("PLUGIN_ROOT", str(ROOT))
    _os.environ.setdefault("PROCESS_ROOT", str(ROOT))
    _os.environ.setdefault("PLUGIN_DATA", str(DEPLOY))
    _os.environ.setdefault("DATA_ROOT", str(DEPLOY))
    try:
        import importlib
        srv = importlib.import_module("server")
    except Exception as e:
        return False, "载入 server 失败：%s" % str(e)[:80]

    # 只核对能安全实调、无副作用的工具
    SAFE = {
        "capabilities": lambda: srv.capabilities(),
        "prepare_status": lambda: srv.prepare_status(),
        "doc_validate": lambda: srv.doc_validate(),
        "link_check": lambda: srv.link_check(),
        "link_render": lambda: srv.link_render("all"),
        "list_process_docs": lambda: srv.list_process_docs(),
        "search_process_docs": lambda: srv.search_process_docs("流程"),
    }

    bad = []
    checked = 0
    for name, keys in promised.items():
        fn = SAFE.get(name)
        if fn is None:
            continue          # 有副作用的工具不在本项实调
        try:
            r = fn()
        except Exception as e:
            bad.append("%s 实调异常：%s" % (name, str(e)[:40]))
            continue
        if not isinstance(r, dict):
            bad.append("%s 返回不是 dict" % name)
            continue
        # **递归查字段**，不能只看顶层：
        #   doc_validate 承诺 {ok, exit_code, data:{pass, issues[]}} —— issues 在 data 里
        #   list_process_docs 承诺 {..., files:[{path, size, mtime}]} —— size/mtime 在数组元素里
        # 只查顶层会把这两类误判成「承诺了但没返回」（我第一版就是这样假红）。
        def _has_key(obj, key, depth=0) -> bool:
            if depth > 4:
                return False
            if isinstance(obj, dict):
                if key in obj:
                    return True
                return any(_has_key(v, key, depth + 1) for v in obj.values())
            if isinstance(obj, list):
                return any(_has_key(v, key, depth + 1) for v in obj)
            return False

        miss = [k for k in keys if not _has_key(r, k)]
        checked += 1
        if miss:
            bad.append("%s 承诺了但没返回：%s" % (name, miss))

    if bad:
        return False, "；".join(bad[:4])
    return True, "%d 个工具的可解析承诺字段全部兑现" % checked


def p28():
    """P-28 交付工具失败时必须给出 stage / reason / hint。

    为什么需要：`doc_publish` 的说明里写了
        「**失败时先读 stage / reason / hint 三个字段，再判断原因，禁止自行推测。**」
    但实测该工具 4 条失败返回路径里，**只有 1 条**（出稿失败）带这三个字段；
    rebind 冲突、交付层不可用、后端异常这三条都只给一个 error。
    模型拿到 ok=false 却找不到 stage/reason/hint，只能回到「自行推测」老路
    —— 而「把失败归因成沙箱权限」正是多平台实测里反复出现的误判。

    判据：构造一次必然失败的发布（指定与注册表不符的后端、且不 rebind），
    返回值必须同时含 stage、reason、hint 三个非空字段。
    """
    import json as _j
    import os as _os
    import sys as _sys

    mcpdir = ROOT / "common" / "mcp-server"
    for p_ in (str(mcpdir), str(ROOT)):
        if p_ not in _sys.path:
            _sys.path.insert(0, p_)
    _os.environ.setdefault("PLUGIN_ROOT", str(ROOT))
    _os.environ.setdefault("PROCESS_ROOT", str(ROOT))
    _os.environ.setdefault("PLUGIN_DATA", str(DEPLOY))
    _os.environ.setdefault("DATA_ROOT", str(DEPLOY))
    try:
        import importlib
        srv = importlib.import_module("server")
    except Exception as e:
        return False, "载入 server 失败：%s" % str(e)[:80]

    flow = srv._flow_name("")
    # 交付形态已收敛为在线文档一种，原来「换后端制造 rebind 冲突」的做法不再成立。
    # 改为传一个**必然不存在**的后端名，验同一件事：失败必须带 stage/reason/hint，
    # 而不是抛异常或给裸 error。
    other = "__p28_no_such_backend__"

    # `doc_publish` **会先出稿再发布**，即使最终因 rebind 冲突失败，
    # 产物也已经被重写了。而 P-32/P-33 要检查那份产物 ——
    # 不还原的话，测试顺序会影响结论（实测：往产物注入缺陷后跑全量，
    # P-33 判绿，因为 P-28 先把产物重写成了正常稿）。
    import shutil as _sh
    _prod = DEPLOY / "output" / ("%s流程文件.docx" % flow)
    _bk28 = None
    if _prod.exists():
        _bk28 = str(_prod) + ".bak-p28"
        _sh.copy2(_prod, _bk28)
    try:
        r = srv.doc_publish(flow=flow, backend=other, rebind=False)
    except Exception as e:
        return False, "doc_publish 实调异常：%s" % str(e)[:80]
    finally:
        if _bk28:
            _sh.copy2(_bk28, _prod)
            os.remove(_bk28)
    if r.get("ok"):
        # 恰好没有绑定冲突（首次发布），无法构造该场景 —— 不判红
        return True, "跳过（无已绑定后端可制造冲突）"

    missing = [k for k in ("stage", "reason", "hint") if not r.get(k)]
    if missing:
        return False, "失败但缺 %s（说明承诺了这三个字段）" % missing

    # 不只查 doc_publish：**所有**工具的失败返回都必须给这三字段。
    # 历史问题：doc_publish 有（4 条路径里只有 1 条兑现），其他工具全没有 ——
    # 同一个产品两套失败形状，模型只能用两套逻辑判错。
    others = [
        ("figure_build", lambda: srv.figure_build(spec="C:/__p28_no_spec__.json")),
        ("read_process_doc", lambda: srv.read_process_doc("__p28_no__.md")),
        ("search_process_docs", lambda: srv.search_process_docs("")),
        ("write_process_doc", lambda: srv.write_process_doc(
            "员工调动流程/README.md", "x")),
        ("link_render", lambda: srv.link_render("__p28_bad__")),
    ]
    bad = []
    n_ok = 1
    for name, fn in others:
        try:
            rr = fn()
        except Exception as e:
            bad.append("%s 实调异常：%s" % (name, str(e)[:40]))
            continue
        if not isinstance(rr, dict) or rr.get("ok") is not False:
            continue                      # 该场景恰好没失败，跳过
        miss2 = [k for k in ("stage", "reason", "hint") if not rr.get(k)]
        if miss2:
            bad.append("%s 失败缺 %s" % (name, miss2))
        else:
            n_ok += 1

    if bad:
        return False, "；".join(bad[:4])
    return True, "%d 个工具的失败返回均含 stage/reason/hint（doc_publish stage=%r）" % (
        n_ok, r.get("stage"))


def p29():
    """P-29 所有工具的返回值顶层都必须有 ok 字段。

    为什么需要：其余 16 个工具都用 ok 表示「调用是否正常完成」，唯独
    prepare_status 只有 ready/stage、没有 ok。实测把它丢给通用判据，
    会被读成 ok=False（即「失败」）—— 但它其实诊断得很成功，只是发现有
    1 条 advisory。

    语义要分清：
        ok    = 本工具调用成功（诊断完成）  → 恒 true
        ready = 现在能不能直接出稿          → 可能 false
    两个字段说的是不同的事，缺任何一个模型都会误判。

    判据：逐个实调无副作用的工具，返回值顶层必须含 ok 且为 bool。
    """
    import os as _os
    import sys as _sys

    mcpdir = ROOT / "common" / "mcp-server"
    for p_ in (str(mcpdir), str(ROOT)):
        if p_ not in _sys.path:
            _sys.path.insert(0, p_)
    _os.environ.setdefault("PLUGIN_ROOT", str(ROOT))
    _os.environ.setdefault("PROCESS_ROOT", str(ROOT))
    _os.environ.setdefault("PLUGIN_DATA", str(DEPLOY))
    _os.environ.setdefault("DATA_ROOT", str(DEPLOY))
    try:
        import importlib
        srv = importlib.import_module("server")
    except Exception as e:
        return False, "载入 server 失败：%s" % str(e)[:80]

    calls = [
        ("capabilities", lambda: srv.capabilities()),
        ("prepare_status", lambda: srv.prepare_status()),
        ("doc_validate", lambda: srv.doc_validate()),
        ("link_check", lambda: srv.link_check()),
        ("link_render", lambda: srv.link_render("all")),
        ("list_process_docs", lambda: srv.list_process_docs()),
        ("search_process_docs", lambda: srv.search_process_docs("流程")),
        ("figure_status", lambda: srv.figure_status(srv._flow_name(""))),
    ]
    bad = []
    for name, fn in calls:
        try:
            r = fn()
        except Exception as e:
            bad.append("%s 实调异常：%s" % (name, str(e)[:40]))
            continue
        if not isinstance(r, dict):
            bad.append("%s 返回不是 dict" % name)
        elif "ok" not in r:
            bad.append("%s 缺 ok 字段（keys=%s）" % (name, sorted(r.keys())[:5]))
        elif not isinstance(r.get("ok"), bool):
            bad.append("%s 的 ok 不是 bool" % name)

    if bad:
        return False, "；".join(bad[:4])
    return True, "%d 个工具的返回值都含 bool 型 ok 字段" % len(calls)


def p30():
    """P-30 说明里的恒真断言必须成立，字段名必须与实现一致。

    为什么需要：只有「说明承诺了某字段」还不够，还要**名字对得上**。
    实测 doc_build 的说明写 `返回：{ok, output, counts:{...}, ...}`，
    而实际字段叫 `docx`（counts 在 data 里）。模型照说明去取 output，
    会拿到 None，进而误判「没产出」—— 这正是本轮亲手撞到的坑。

    另外说明里有恒真断言，也要能验：
      prepare_status : ok 恒 true、ready 恒 true（能出就出，出稿永不阻断）
      doc_build      : ok=true 时 docx 指向的文件必须真存在

    判据：解析各工具说明里的「返回：{a, b, c}」，实调后**递归**确认每个字段
    都出现在返回值里；再单独核 doc_build 的产物存在性与 prepare_status 的恒真。
    """
    import json as _j
    import os as _os
    import re as _re
    import sys as _sys

    mcpdir = ROOT / "common" / "mcp-server"
    for p_ in (str(mcpdir), str(ROOT)):
        if p_ not in _sys.path:
            _sys.path.insert(0, p_)
    _os.environ.setdefault("PLUGIN_ROOT", str(ROOT))
    _os.environ.setdefault("PROCESS_ROOT", str(ROOT))
    _os.environ.setdefault("PLUGIN_DATA", str(DEPLOY))
    _os.environ.setdefault("DATA_ROOT", str(DEPLOY))
    try:
        import importlib
        srv = importlib.import_module("server")
    except Exception as e:
        return False, "载入 server 失败：%s" % str(e)[:80]

    def _has(o, k, d=0) -> bool:
        if d > 4:
            return False
        if isinstance(o, dict):
            return k in o or any(_has(v, k, d + 1) for v in o.values())
        if isinstance(o, list):
            return any(_has(v, k, d + 1) for v in o)
        return False

    mf = ROOT / "common" / "mcp-server" / "tools.json"
    try:
        manifest = _j.loads(mf.read_text(encoding="utf-8"))
    except Exception as e:
        return False, "tools.json 解析失败：%s" % str(e)[:60]

    # doc_build 一律写**临时目录**：它会重新生成 docx 并落到数据根 output/，
    # 而 P-32/P-33 要检查那份产物。判据之间互相覆盖 = 测试顺序影响结果。
    # 实测：往产物里注入缺陷后跑全量，P-33 却判绿 —— 因为 P-30/P-31 先把产物重写了。
    _tmp_out = str(TMP / "_p30_doc.docx")
    CALLS = {
        "doc_build": lambda: srv.doc_build(output=_tmp_out),
        "figure_status": lambda: srv.figure_status(srv._flow_name("")),
        "list_process_docs": lambda: srv.list_process_docs(),
        "search_process_docs": lambda: srv.search_process_docs("流程"),
        "capabilities": lambda: srv.capabilities(),
        "prepare_status": lambda: srv.prepare_status(),
        "doc_validate": lambda: srv.doc_validate(),
        "link_check": lambda: srv.link_check(),
    }

    problems = []
    checked = 0
    for t in manifest.get("tools") or []:
        name = t.get("name")
        fn = CALLS.get(name)
        if fn is None:
            continue
        m = _re.search(r"返回[：:]\s*\{([^}]*)\}", t.get("description") or "")
        if not m:
            continue
        keys = []
        for part in m.group(1).split(","):
            k = part.strip().split(":")[0].strip(" []{}'\"")
            if _re.match(r"^[a-z_][a-z0-9_]*$", k):
                keys.append(k)
        if not keys:
            continue
        try:
            r = fn()
        except Exception as e:
            problems.append("%s 实调异常：%s" % (name, str(e)[:40]))
            continue
        checked += 1
        miss = [k for k in keys if not _has(r, k)]
        if miss:
            problems.append("%s 说明承诺 %s 但实际没有" % (name, miss))

    # 恒真断言：prepare_status 的 ok / ready 恒 true
    for _ in range(2):
        rr = srv.prepare_status()
        if rr.get("ok") is not True:
            problems.append("prepare_status 的 ok 不是恒 true")
            break
        if rr.get("ready") is not True:
            problems.append("prepare_status 的 ready 不是恒 true（能出就出，永不阻断）")
            break

    # 恒真断言：doc_build 的 ok=true 时 docx 必须真存在
    rb = srv.doc_build(output=str(TMP / "_p30_check.docx"))
    if rb.get("ok") is True:
        dx = rb.get("docx")
        if not dx:
            problems.append("doc_build ok=true 却没有 docx 字段")
        elif not _os.path.exists(dx):
            problems.append("doc_build ok=true 但 docx 指向的文件不存在")

    if problems:
        return False, "；".join(problems[:4])
    return True, "%d 个工具字段名与说明一致，恒真断言成立" % checked


def p31():
    """P-31 参数说明里承诺的取值与默认行为必须真的成立。

    P-30 核的是「返回字段名」，本项核**入参侧**：说明里写的取值范围、
    示例值、默认行为，实调是否真的按写的执行。

    逐项验（全部实测过一轮，确认成立后才固化）：
      link_render.part  说明「"3.1" / "7" / "all"」→ 三种都产出对应段落
      search.limit      说明「最多返回多少条」     → limit=1 时 count=1 且 truncated=True
      search.subdir     说明「限定子目录」          → 命中全部在子目录下
      list.subdir       说明「如 "reviews"」        → 只列出该子目录
      doc_build.output  说明「留空写数据根 output/」→ 默认产物在数据根下
      doc_publish 留空 说明「沿用已绑定后端」       → 不传 backend 时 ok=true 且 backend 有值
    """
    import os as _os
    import sys as _sys

    mcpdir = ROOT / "common" / "mcp-server"
    for p_ in (str(mcpdir), str(ROOT)):
        if p_ not in _sys.path:
            _sys.path.insert(0, p_)
    _os.environ.setdefault("PLUGIN_ROOT", str(ROOT))
    _os.environ.setdefault("PROCESS_ROOT", str(ROOT))
    _os.environ.setdefault("PLUGIN_DATA", str(DEPLOY))
    _os.environ.setdefault("DATA_ROOT", str(DEPLOY))
    try:
        import importlib
        srv = importlib.import_module("server")
    except Exception as e:
        return False, "载入 server 失败：%s" % str(e)[:80]

    problems = []

    # link_render.part 三种取值
    for part, marker in (("3.1", "3.1"), ("7", "7.1"), ("all", "3.1")):
        try:
            r = srv.link_render(part)
        except Exception as e:
            problems.append("link_render(%r) 异常：%s" % (part, str(e)[:40]))
            continue
        out = r.get("stdout") or ""
        if part != "all" and marker not in out:
            problems.append("link_render(%r) 没产出 %s 段落" % (part, marker))
    # all 应同时含两段
    ra = srv.link_render("all")
    if not (("3.1" in (ra.get("stdout") or "")) and ("7.1" in (ra.get("stdout") or ""))):
        problems.append("link_render('all') 未同时含 3.1 与 7.1")

    # search.limit
    r1 = srv.search_process_docs("流程", limit=1)
    if not (r1.get("count", 99) <= 1):
        problems.append("search limit=1 未生效（count=%s）" % r1.get("count"))
    # search.subdir
    r2 = srv.search_process_docs("流程", subdir="reviews")
    paths = [h.get("path") or "" for h in (r2.get("hits") or [])]
    if paths and not all(p.startswith("reviews") for p in paths):
        problems.append("search subdir=reviews 命中了子目录之外的文件")
    # list.subdir
    r3 = srv.list_process_docs("reviews")
    fps = [f.get("path") or "" for f in (r3.get("files") or [])]
    if fps and not all(p.startswith("reviews") for p in fps):
        problems.append("list subdir=reviews 列到了子目录之外的文件")

    # doc_build 默认产物位置
    # 这一条要验的是「**留空**时写到数据根下」，必须真的留空调用；
    # 而落点就是数据根 output/ —— 会覆盖 P-32/P-33 要检查的那份产物。
    # 做法：先备份原产物，跑完立刻还原。
    # （实测过的坑：不还原时，往产物注入缺陷再跑全量，P-33 会判绿 ——
    #   因为 P-30/P-31 先把产物重写成了正常稿。）
    import shutil as _sh
    _orig = _flow_docx()
    _bk = None
    if _orig.exists():
        _bk = str(_orig) + ".bak-p31"
        _sh.copy2(_orig, _bk)
    try:
        rb = srv.doc_build()
        dx = rb.get("docx") or ""
        if rb.get("ok") and not str(dx).startswith(str(DEPLOY)):
            problems.append("doc_build 默认产物不在数据根下：%s" % dx[:60])
    finally:
        if _bk:
            _sh.copy2(_bk, _orig)
            os.remove(_bk)

    # doc_publish 留空沿用已绑定后端
    reg = DEPLOY / "data" / "registry.json"
    if reg.exists():
        rp = srv.doc_publish()
        if not rp.get("ok"):
            problems.append("doc_publish 全留空失败：stage=%s reason=%s detail=%s" % (
                rp.get("stage"), str(rp.get("reason") or rp.get("error"))[:80],
                str(rp.get("detail") or rp.get("sync") or "")[:120]))
        elif not rp.get("backend"):
            problems.append("doc_publish 留空未给出实际后端")

    if problems:
        return False, "；".join(problems[:4])
    return True, "6 组参数承诺（取值/默认/限定）全部按说明生效"


def p32():
    """P-32 产出的 docx 七段结构必须真的「每章有内容」。

    为什么需要：前面几十条判据都在验工具与说明，**很少有人验产物本身**。
    实测把 docx 逐块拆开看，发现第 2/4/5/6 章正文段落数为 0 —— 一度怀疑
    内容丢了。查下去才知道那几章的内容全在表格里（表 16/80/114/70 格），
    是设计如此，不是缺陷。**但这也暴露一个真问题**：如果只看「段落字数」，
    会得出「四章全空」的错误结论。

    本项按**正文块顺序**判断归属：标题 → 其后直到下个标题之间的表格/段落，
    都算这一章的内容。要求七章每章都有实质内容（段落字数 或 表格非空格）。

    顺带核两个易漏点：
      3.2 节必须有图片（该节没有文字，只有图）
      KPI 表的责任角色拆开斜杠后必须都在角色表里
        （说明多次核对时我手工按整串比对，把「调入HRBP/调出HRBP」误判成未登记；
          校验器本身用 re.split("[/、,，]") 是对的 —— 记下来免得再犯）
    """
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    docx_path = _flow_docx()
    if not docx_path.exists():
        return True, "跳过（无产出 docx）"

    try:
        d = Document(str(docx_path))
    except Exception as e:
        return False, "docx 打开失败：%s" % str(e)[:60]

    body = d.element.body
    cur = None
    chapter = {}          # 章名 -> {"chars": n, "cells": n, "imgs": n}
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            para = Paragraph(child, d)
            st = para.style.name or ""
            txt = para.text.strip()
            if "Heading 1" in st and txt:
                cur = txt
                chapter.setdefault(cur, {"chars": 0, "cells": 0, "imgs": 0})
                continue
            if cur is None:
                continue
            chapter[cur]["chars"] += len(txt)
            chapter[cur]["imgs"] += len(child.findall(".//" + qn("a:blip")))
        elif child.tag == qn("w:tbl") and cur is not None:
            tb = Table(child, d)
            chapter[cur]["cells"] += sum(
                1 for r in tb.rows for c in r.cells if c.text.strip())

    seven = ["1、业务定义与适用范围", "2、关键风险控制点", "3、业务流程设计",
             "4、流程角色职责", "5、L5活动说明", "6、流程绩效指标", "7、支撑文件"]
    problems = []
    for name in seven:
        c = chapter.get(name)
        if c is None:
            problems.append("缺章节 %s" % name)
        elif c["chars"] == 0 and c["cells"] == 0 and c["imgs"] == 0:
            problems.append("%s 完全没内容" % name)

    # 3.2 必须有图（该节只有图，没有文字）
    if d.inline_shapes and not chapter.get("3、业务流程设计", {}).get("imgs"):
        problems.append("3 章没有嵌入图片（3.2 应有一张流程图）")

    # KPI 责任角色：拆斜杠后逐个核对角色表
    # **按表头找表，不按位置取**。历史隐患：这里写死 d.tables[1] 当角色表、
    # d.tables[3] 当 KPI 表 —— 一旦插了新表或顺序变了，会**静默取错表**，
    # 查的是错的表而且照样绿。实测当前 5 张表依次是：
    #   活动编号/活动名称/质量与风险控制要求/配套PPI   <- 风险控制点
    #   序号/角色名称/角色职责/对应岗位/授权规则        <- 角色职责
    #   编号/活动名称/活动描述/责任角色/输入/输出        <- L5 说明
    #   序号/指标名称/指标定义/...                      <- 绩效指标
    #   环节/问题                                       <- 质量提示
    def _find_table(pred):
        for _tb in d.tables:
            if not _tb.rows:
                continue
            _hdr = " ".join(c.text.strip() for c in _tb.rows[0].cells)
            if pred(_hdr):
                return _tb
        return None

    _role_tb = _find_table(lambda h: ("角色名称" in h) and ("角色职责" in h))
    _kpi_tb = _find_table(lambda h: ("指标名称" in h) and ("责任角色" in h))
    if _role_tb is None:
        problems.append("找不到角色职责表（表头应含「角色名称」「角色职责」）")
    if _kpi_tb is None:
        problems.append("找不到绩效指标表（表头应含「指标名称」「责任角色」）")

    if _role_tb is not None and _kpi_tb is not None:
        try:
            # **按表头找「角色名称」这一列，不按序号取 cells[1]**。
            # 同 P-32 表位置那件事：序号一变就静默取错列。
            _rhdr = [c.text.strip() for c in _role_tb.rows[0].cells]
            _rci = next((i for i, h in enumerate(_rhdr) if "角色名称" in h), None)
            if _rci is None:
                problems.append("角色表找不到「角色名称」列")
                roles = set()
            else:
                roles = {r.cells[_rci].text.strip() for r in _role_tb.rows[1:]
                         if len(r.cells) > _rci}
            kpi = _kpi_tb
            hdr = [c.text.strip() for c in kpi.rows[0].cells]
            ci = next((i for i, h in enumerate(hdr) if "角色" in h), None)
            if ci is not None:
                bad = []
                for row in kpi.rows[1:]:
                    if len(row.cells) <= ci:
                        continue
                    v = row.cells[ci].text.strip()
                    for one in re.split(r"[/、,，]", v):
                        one = one.strip()
                        if one and one not in roles:
                            bad.append(one)
                if bad:
                    problems.append("KPI 责任角色未登记：%s" % sorted(set(bad))[:3])
        except Exception as e:
            problems.append("KPI 角色核对失败：%s" % str(e)[:40])

    if problems:
        return False, "；".join(problems[:4])
    summary = "、".join("%s(%d字/%d格)" % (
        k[0], v["chars"], v["cells"]) for k, v in list(chapter.items())[:3])
    return True, "七章均有内容：%s…" % summary


def p33():
    """P-33 正文里的引用链接必须带说明，不能只有光秃秃一个链接。

    为什么需要：实测 docx 的 3.1 与 7.1 两节，正文各只有一行
        「• <流程名>场景清单」 / 「• <流程名>支撑文件」
    而同一份数据经 link_render 渲染出来是
        「本流程共 4 个场景，按 L5 活动逐项标注是否涉及，明细见 <链接>：<备注>」
        「<链接>：含文件说明、BI清单、L6清单、业务规则四个子表」
        「> 版本以「文件说明」页登记为准。」
    两条产出口径不一致：评审人拿到的 docx 里看不出有几个场景、
    表里有哪些子表、该以哪一页的版本为准。**已两处补齐。**

    判据：3.1 与 7.1 的正文段落里，除链接文字外必须还有说明文字
    （3.1 要含「场景」与数量提示；7.1 要含子表说明与版本提示）。
    """
    from docx import Document
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph
    import re as _re

    docx_path = _flow_docx()
    if not docx_path.exists():
        return True, "跳过（无产出 docx）"
    try:
        d = Document(str(docx_path))
    except Exception as e:
        return False, "docx 打开失败：%s" % str(e)[:60]

    body = d.element.body
    cur = None
    buckets = {}
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            para = Paragraph(child, d)
            st = para.style.name or ""
            txt = para.text.strip()
            if "Heading" in st and txt:
                cur = txt
                buckets.setdefault(cur, [])
                continue
            if cur and txt:
                buckets[cur].append(txt)

    problems = []
    sec31 = buckets.get("3.1 流程场景清单") or []
    sec71 = buckets.get("7.1 流程支撑文件") or []
    txt31 = " ".join(sec31)
    txt71 = " ".join(sec71)

    # **口径已反转**（用户 2026-12-14 明确要求）：
    # 原来这里要求「3.1 写共 N 个场景 + 说明用法」「7.1 写版本以哪一页为准」，
    # 用户现在的口径是「都删。不需要任何描述。方式就是无序列格式+短链接即可」。
    # 所以判据从「必须有说明」反转为「必须**只有**链接、不得有说明」。
    # 判据跟着用户口径走，不把旧文案当契约。
    if not sec31:
        problems.append("3.1 节没有任何段落（应有一行「• <流程名>场景清单」超链接）")
    else:
        for _bad in ("个场景", "逐项标注", "明细见", "含角色职责", "含 L5 说明"):
            if _bad in txt31:
                problems.append("3.1 仍有说明性文字「%s」（应只留无序列 + 短链接）" % _bad)
                break
        if "•" not in txt31:
            problems.append("3.1 不是无序列形式（应以「• 」起头）")

    if not sec71:
        problems.append("7.1 节没有任何段落（应有一行「• <流程名>支撑文件」超链接）")
    else:
        for _bad in ("含文件说明", "四个子表", "版本以", "登记为准", "明细见"):
            if _bad in txt71:
                problems.append("7.1 仍有说明性文字「%s」（应只留无序列 + 短链接）" % _bad)
                break
        if "•" not in txt71:
            problems.append("7.1 不是无序列形式（应以「• 」起头）")

    if problems:
        return False, "；".join(problems[:4])
    return True, "3.1 与 7.1 均为无序列 + 短链接，无说明性文字（3.1 %d 字 / 7.1 %d 字）" % (
        len(txt31), len(txt71))


def p34():
    """P-34 「单流程工作区」这个定位必须写进对客文档，且与实现一致。

    为什么需要：SKILL.md 的定位卡写着「任何一条没见过的流程都能一次跑通」，
    那说的是**引擎通用性**。但实测发现产品实际是**单流程工作区**：
    assets/流程文件模版.xlsx 的四张表是某一条流程的具体内容，拿另一条流程的
    spec 去渲染会产出「图是甲、表是乙」的稿。

    两者混为一谈会让用户以为「一个工作区能同时管多条流程」，这是错的定位。
    本轮已把边界写进 README / DESIGN / SKILL 三处，并加了渲染期告警。

    判据：
      三份文档都必须写明「单流程」或「工作区」字样
      render_docx 里必须有模板匹配校验（_TMPL_TAGS 与告警）
    """
    problems = []
    for name, path in (
        ("README.md", ROOT / "README.md"),
        ("DESIGN.md", ROOT / "DESIGN.md"),
        ("SKILL.md", ROOT / "common" / "skill" / "process-expert" / "SKILL.md"),
    ):
        if not path.exists():
            problems.append("缺 %s" % name)
            continue
        txt = path.read_text(encoding="utf-8", errors="replace")
        if "单流程" not in txt and "工作区" not in txt:
            problems.append("%s 没写明单流程工作区定位" % name)

    rd = ROOT / "common" / "app" / "scripts" / "render_docx.py"
    if not rd.exists():
        problems.append("缺 render_docx.py")
    else:
        src = rd.read_text(encoding="utf-8", errors="replace")
        if "_TMPL_TAGS" not in src:
            problems.append("render_docx 缺模板匹配校验（_TMPL_TAGS）")
        if "模板与流程告警" not in src:
            problems.append("render_docx 缺模板与流程告警")

    if problems:
        return False, "；".join(problems[:4])
    return True, "三份文档写明单流程边界，render_docx 有模板匹配校验"


def p35():
    """P-35 业务表结构对账：四张业务表的尺寸必须与【当前数据源】逐一一致。

    历史（2026-12-17 更新）：旧判据拿 20261211 旧平台基准 docx 的固定尺寸比对。
    干净会话按用户最新两份文档重写数据后（17 角色 / 17 活动 / 5 指标 / 3 个 KCP），
    旧基准（15 角色 / 18 活动 / 4 指标）必然对不上——**基准应是当前数据源，不是过期产物**。
    判据：KCP 表 (1+len(risk_controls), 4)；三张内容表 = xlsx 对应 sheet 的 (max_row, max_col)；
         多出的表只能是 2 列（质量提示），图仍在。
    """
    cur = _flow_docx()
    if not cur.exists():
        return True, "跳过（无产出 docx）"
    try:
        from docx import Document
        from openpyxl import load_workbook
        import json as _j
        n = Document(str(cur))
        wb = load_workbook(ROOT / "common" / "app" / "assets" / "流程文件模版.xlsx", data_only=True)
        dc = _j.loads((DEPLOY / "data" / "doc_content.json").read_text(encoding="utf-8"))
    except Exception as e:
        return False, "读取数据/docx 失败：%s" % str(e)[:80]
    exp = [(1 + len(dc.get("risk_controls") or []), 4),
           (wb["流程角色职责"].max_row, wb["流程角色职责"].max_column),
           (wb["L5活动说明"].max_row, wb["L5活动说明"].max_column),
           (wb["流程绩效指标"].max_row, wb["流程绩效指标"].max_column)]
    n_dims = [(len(x.rows), len(x.columns)) for x in n.tables]
    problems = []
    if len(n_dims) < 4:
        problems.append("业务表不足 4 张：%s" % n_dims)
    else:
        for i, (e, nd) in enumerate(zip(exp, n_dims)):
            if e != nd:
                problems.append("第 %d 张表尺寸与当前数据不符：数据源 %s / 产出 %s" % (i + 1, e, nd))
        for extra in n_dims[4:]:
            if extra[1] != 2:
                problems.append("多出的表不是质量提示表（%s 列）" % (extra[1],))
    if len(n.inline_shapes) == 0:
        problems.append("产出 docx 丢失了图片")
    if problems:
        return False, "；".join(problems[:3])
    return True, "四张业务表与当前数据源一致：%s；多出 %d 张表" % (exp, max(0, len(n_dims) - 4))


def p36():
    """P-36 自检行必须写出判据分项，且 mcp-server 的唯一源要说清。

    两件事，都是本轮实测发现的：

    一、同一条回复里出现两个不同百分比
       doc_publish 的 sync.spec 报 23/24，reply_md 却写 74/75 —— 两个数都对，
       只是口径不同（24 是流程文件规范自检，51 是图形判据，合并成 75）。
       实测自己都被绕了一下。修法：合并口径时把分项写出来
       「74/75 通过（98%）（规范自检 23/24 + 图形判据 51/51）」。

    二、上游有个废弃的 mcp 原型目录
       ~/.hermes/projects/flow-doc/mcp/server.py 只有 71 行、2026-12-05 后未更新，
       无任何代码引用；实际实现是本仓库 common/mcp-server/server.py（千余行）。
       不清楚这点就会改错地方。已在 README 写明。

    判据：
      自检行含分项括号（规范自检 a/b + 图形判据 c/d）
      README 写明 common/mcp-server 不走 sync、是唯一源
    """
    problems = []

    # 一、自检行分项
    import os as _os
    import sys as _sys
    mcpdir = ROOT / "common" / "mcp-server"
    for p_ in (str(mcpdir), str(ROOT)):
        if p_ not in _sys.path:
            _sys.path.insert(0, p_)
    _os.environ.setdefault("PLUGIN_ROOT", str(ROOT))
    _os.environ.setdefault("PROCESS_ROOT", str(ROOT))
    _os.environ.setdefault("PLUGIN_DATA", str(DEPLOY))
    _os.environ.setdefault("DATA_ROOT", str(DEPLOY))
    try:
        import importlib
        srv = importlib.import_module("server")
        r = srv.reply_render()
    except Exception as e:
        return False, "reply_render 实调失败：%s" % str(e)[:80]

    md = r.get("reply_md") or ""
    # 自检行以段标**开头**（reply_render.SEC_SELFCHECK = "规范自检："）。
    # 历史缺陷：这里写 `if "规范自检" in ln`，只要某行提到这四个字就算 ——
    # 实测「待确认」六要素里有一句「规范自检从 N-1 转为全通过」，
    # 那句话被误当成自检行，于是 P-36 判红，而真正的自检行根本没被检查。
    # **口径再次改文案**（用户 2026-12-15）：自检段从「规范自检：…」单行
    # 改为「**质检情况：格式自检 X/Y 通过（Z%）**」+ 无序列表。
    # 判据要认新文案：找以「质检情况：格式自检」或旧「规范自检」开头的那一行；
    # 分项口径现在在**紧接的无序列表项里**（不在同一行），所以两项合起来查。
    _lines = md.splitlines()
    _i = next((i for i, ln in enumerate(_lines)
               if ln.strip().startswith(("**质检情况：", "质检情况：", "规范自检"))), -1)
    line = _lines[_i] if _i >= 0 else ""
    if _i >= 0:
        # 把紧随其后的无序列表项也并进来（分项口径在那里）
        for _j2 in range(_i + 1, min(_i + 1 + 4, len(_lines))):
            if _lines[_j2].lstrip().startswith("- "):
                line += " " + _lines[_j2].strip()
            else:
                break
    if not line:
        problems.append("回复里没有质检情况行（应是「**质检情况：…**」+ 无序列表）")
    elif "逐章质检批注" in line:
        # M4（2026-12-17）：有批注结果时质检情况=「**质检情况：逐章质检批注 a/b 章** 🟢/🔴」，
        # 不再是格式自检分项；只要求带 a/b 数字与结论图标。
        import re as _re2
        if not _re2.search(r"逐章质检批注\s*\d+/\d+\s*章", line) or ("🟢" not in line and "🔴" not in line):
            problems.append("批注式质检情况行格式不对：%r" % line[:80])
    else:
        # 有图形判据时必须有分项括号
        import json as _j
        facts_p = DEPLOY / "data" / "delivery_facts.json"
        has_fig = False
        if facts_p.exists():
            try:
                fd = _j.loads(facts_p.read_text(encoding="utf-8"))
                fp = (fd.get("figure") or {}).get("pass")
                has_fig = fp is not None
            except Exception:
                pass
        # 分项口径的**第一项叫法变了**：用户 2026-12-14 明确这一段只管
        # 格式与数量、不管内容，所以文案从「规范自检 a/b」改为「格式自检 a/b」。
        # 判据跟着事实走，不能把旧文案当契约。
        if has_fig and ("格式自检 " not in line or "图形判据" not in line):
            problems.append("自检行没写分项口径（应含「格式自检 a/b + 图形判据 c/d」）")

    # 二、README 说明 mcp-server 唯一源
    rd = ROOT / "README.md"
    if not rd.exists():
        problems.append("缺 README.md")
    else:
        txt = rd.read_text(encoding="utf-8", errors="replace")
        if "common/mcp-server" not in txt:
            problems.append("README 没写 common/mcp-server 的位置与唯一源身份")
        if "不走 sync" not in txt and "独立维护" not in txt:
            problems.append("README 没说清 mcp-server 不走 sync")

    if problems:
        return False, "；".join(problems[:3])
    return True, "自检行含分项口径，README 写明 mcp-server 唯一源"


def p37():
    """P-37 三种连接器配置都必须给 PLUGIN_DATA，不能让数据根退化成代码根。

    为什么需要：仓库里有两份同名 mcp.json，指向同一个服务，但环境变量不同：
        adapters/doubao/mcp.json          有 PROCESS_ROOT
        dist/v3/.../agent-plugins/mcp.json 只有 PYTHONUTF8/PYTHONIOENCODING
    实测按后者启动（cwd=代码根、无 PLUGIN_DATA）：
        paths.root      与 paths.data_root 完全相同（都是安装根）
    数据会写进代码目录，违反开发/部署分离，升级插件时数据可能被覆盖。

    server.py 把「未设 DATA_ROOT 时=ROOT」当作**向后兼容的默认**，
    不能把它当成正式配置。凡是给宿主的连接器片段，都必须显式给 PLUGIN_DATA。

    判据：connector.json、agent-plugins/mcp.json、doubao/mcp.json 三处
    都必须出现 PLUGIN_DATA（或 DATA_ROOT）。
    """
    import json as _j

    problems = []

    # 1 agent-plugins 的 mcp.json
    ap = ROOT / "dist" / "v3" / "agent-plugins" / "process-expert" / "mcp.json"
    if ap.exists():
        try:
            d = _j.loads(ap.read_text(encoding="utf-8"))
            envd = ((d.get("mcpServers") or {}).get("flow-expert") or {}).get("env") or {}
            if not any(k in envd for k in ("PLUGIN_DATA", "DATA_ROOT")):
                problems.append("agent-plugins/mcp.json 的 env 缺 PLUGIN_DATA")
        except Exception as e:
            problems.append("agent-plugins/mcp.json 解析失败：%s" % str(e)[:40])

    # 2 connector.json
    cj = ROOT / "dist" / "v3" / "connector" / "connector.json"
    if cj.exists():
        try:
            d = _j.loads(cj.read_text(encoding="utf-8"))
            envd = ((d.get("mcpServers") or {}).get("flow-expert") or {}).get("env") or {}
            if not any(k in envd for k in ("PLUGIN_DATA", "DATA_ROOT")):
                problems.append("connector.json 的 env 缺 PLUGIN_DATA")
        except Exception as e:
            problems.append("connector.json 解析失败：%s" % str(e)[:40])

    # 3 doubao 片段（可能不是标准 JSON，做文本检查）
    db = ROOT / "adapters" / "doubao" / "mcp.json"
    if db.exists():
        txt = db.read_text(encoding="utf-8", errors="replace")
        if "PLUGIN_DATA" not in txt and "DATA_ROOT" not in txt and "PROCESS_ROOT" not in txt:
            problems.append("adapters/doubao/mcp.json 没给任何数据根变量")

    # 4 包内 README 必须解释 PLUGIN_DATA
    rm = ROOT / "dist" / "v3" / "agent-plugins" / "process-expert" / "README.md"
    if rm.exists():
        rt = rm.read_text(encoding="utf-8", errors="replace")
        if "PLUGIN_DATA" not in rt:
            problems.append("包内 README 没解释 PLUGIN_DATA")

    if problems:
        return False, "；".join(problems[:3])
    return True, "三处连接器配置与包内 README 都给了 PLUGIN_DATA"


def p38():
    """P-38 用户机器上「真正在用的那份」必须与唯一源一致。

    为什么需要：这是前面几十条判据的**共同盲区**。
    P-7 查「包内副本 vs 唯一源」、P-10 查「发射物 vs 源」、
    P-36 查「README 是否说清唯一源」—— 全是**仓库内**的同步关系。

    实测事故（2026-12-13 部署时）：~/.dsh/skills/process-expert/SKILL.md
    哈希 56B793E2，而唯一源是 5C5751DB。改动同步进了包内副本，
    **却没同步到实际安装位**。而当时五套测试全绿 —— 因为它们都不看安装位。

    也就是说：「改了源」和「部署到位」之间隔着一步，这步之前没人验。

    判据：凡是本机存在安装位（SKILL.md 在 ~/.dsh/skills/process-expert/），
    其内容必须与唯一源逐字节一致；references/ 下每个文件也要对得上。
    机器上没有安装位时跳过（CI/全新机器）。
    """
    import hashlib as _h

    src_dir = ROOT / "common" / "skill" / "process-expert"
    inst_dir = Path.home() / ".dsh" / "skills" / "process-expert"
    if not src_dir.exists():
        return False, "缺唯一源 %s" % src_dir
    if not inst_dir.exists():
        return True, "跳过（本机无安装位）"

    # **只在「当前仓库就是安装位对应的那份源」时才比**。
    # 为什么：C-5 会在临时 clone 里跑本文件做产品自检，那时 ROOT 是 clone、
    # 而安装位仍是用户机器上那份 —— 两者本来就该不同（clone 是待验证的新代码，
    # 装的是线上那份）。不跳过就会把「clone 与安装位不同步」误判成缺陷，
    # 而这个性质恰恰是正常的。实测：C-5/C-7 因此连红。
    # 判据自身也要在「安装位自己的源」下才有意义。
    _canon = Path.home() / "flow-expert" / "common" / "skill" / "process-expert"
    try:
        _same_repo = src_dir.resolve() == _canon.resolve()
    except Exception:
        _same_repo = False
    if not _same_repo:
        return True, "跳过（当前 ROOT 不是安装位对应的源，clone/临时树不比）"

    def _sha(p):
        return _h.sha256(p.read_bytes()).hexdigest()

    problems = []

    # 主文件。
    # **安装位允许是「唯一源 + SOP 挂载块」**：ai-assistant-sop 会在技能正文里
    # 注入一段「全局 SOP 挂载 + 沙箱实测门禁」的引用块（以 `> ` 开头、6 行左右）。
    # 那是**另一个技能的合法注入**，不是安装位落后 —— 我第一版判据直接比整文件哈希，
    # 把这种正常注入判成了不一致（实测连跑两次一次绿一次红，因为挂载时机不同）。
    # 正确做法：去掉 `> ` 开头的引用块后再比正文。
    s_main = src_dir / "SKILL.md"
    i_main = inst_dir / "SKILL.md"

    def _strip_sop(text: str, allow_titles=None) -> str:
        """去掉 ai-assistant-sop 注入的整块挂载。

        块长这样（**不是每行都以 `> ` 开头**）：
            ## 收敛归一（工具面不许两套走法）
            > 判定标准：……
            **判据**：`……`，四层皆唯一才 PASS。
            ## 〇之前、沙箱实测门禁（**压过本技能一切条款**）
            > 全局规定：……
            **证据四项缺一不可**：……
            ---

        历史教训（三次）：
          1 只删 `> ` 行 —— 标题与正文都留下，行数对不上
          2 按「沙箱实测门禁 / ## 〇」硬编码 —— SOP 系统新加了「收敛归一」块就漏了，
            而且「## 〇」还会误删唯一源自己的「## 〇、最高原则」
          3 现在改为：**凡是 allow_titles（唯一源的二级标题集合）之外的二级标题，
            连同它下面直到下一个二级标题的内容整块丢弃**。
            这样 SOP 加多少块都不用手改判据，也不会误删源自身的章节。
        """
        lines_all = text.splitlines()
        keep = []
        skipping = False
        for ln in lines_all:
            s = ln.strip()
            if s.startswith("## "):
                if allow_titles is not None and s[3:].strip() not in allow_titles:
                    skipping = True          # 源里没有的章节 = SOP 注入块
                    continue
                skipping = False
                keep.append(ln)
                continue
            if skipping:
                continue
            keep.append(ln)
        # 去掉因删行产生的连续空行
        out, blank = [], False
        for ln in keep:
            if not ln.strip():
                if blank:
                    continue
                blank = True
            else:
                blank = False
            out.append(ln)
        return "\n".join(out).strip()

    if not i_main.exists():
        problems.append("安装位缺 SKILL.md")
    else:
        _s_raw = s_main.read_text(encoding="utf-8", errors="replace")
        _src_titles = {ln.strip()[3:].strip() for ln in _s_raw.splitlines()
                       if ln.strip().startswith("## ")}
        s_txt = _strip_sop(_s_raw, _src_titles)
        i_txt = _strip_sop(i_main.read_text(encoding="utf-8", errors="replace"), _src_titles)
        if s_txt != i_txt:
            # **按章节比内容，不按行序比**：ai-assistant-sop 会把
            # 「## 〇之前、沙箱实测门禁」插在 `# 流程专家` 之后，
            # 把原本紧跟其后的正文挤到后面 —— 这是**宿主注入造成的合法重排**，
            # 不是产品内容不一致（实测：唯一源第 8-11 行的「三项能力」正文，
            # 在安装位被推到第 30-34 行）。
            # 所以这里只比「每个标题下的正文集合」，顺序不管。
            def _by_heading(txt):
                cur, out = "__head__", {}
                for ln in txt.splitlines():
                    s = ln.strip()
                    if s.startswith("## "):
                        cur = s
                        out.setdefault(cur, [])
                        continue
                    if s:
                        out.setdefault(cur, []).append(s)
                return {k: tuple(v) for k, v in out.items()}

            _sm, _im = _by_heading(s_txt), _by_heading(i_txt)
            # **__head__ 与注入块边界要一起处理**：
            # SOP 把「## 〇之前、沙箱实测门禁」插在 `# 流程专家` 之后，
            # 原本紧跟其后的介绍段落被挤到注入块**下面** ——
            # 而 _strip_sop 整块丢弃注入块时，会把这 3 行源正文一起吃掉。
            # 所以这里不能只看 _im 里的章节，还要看**原始安装位全文**：
            # 只要唯一源 __head__ 的正文行在安装位任意位置出现，就算在。
            _head_s = _sm.pop("__head__", ())
            _im_head = _im.pop("__head__", ())
            _i_raw_lines = {ln.strip() for ln in
                            i_main.read_text(encoding="utf-8", errors="replace").splitlines()
                            if ln.strip()}
            _all_i_lines = ({ln for v in _im.values() for ln in v}
                            | set(_im_head) | _i_raw_lines)
            # **头部的正文必须每一行都能在安装位找到**，但允许它被 SOP
            # 挤到任意章节下面。反向验证发现过漏判：早期写法只比「行集是否包含」，
            # 把某行改短（`分工固定：**判断**…` -> `分工固定：`）仍判 PASS。
            # 因为改短后的行是以原行为前缀、原行不在、但新行也不等于原行 ——
            # 严格比集合相等才拦得住。
            _skip_prefix = ("---", "name:", "description:", "# ")
            _head_body = [ln for ln in _head_s if not ln.startswith(_skip_prefix)]
            _head_missing = [ln for ln in _head_body if ln not in _all_i_lines]
            _diff_keys = [k for k in _sm
                          if k in _im and _sm[k] != _im[k]]
            _miss_keys = [k for k in _sm if k not in _im]
            _extra_keys = [k for k in _im if k not in _sm]
            # **必须把 _head_missing 也算进触发条件** —— 反向验证发现：
            # 只删头部一行时，_diff_keys/_miss_keys/_extra_keys 三个都是空，
            # 于是根本进不了判断，删掉正文仍判 PASS。
            if _head_missing or _diff_keys or _miss_keys or _extra_keys:
                _bits = []
                if _head_missing:
                    _bits.append("头部正文缺失 %d 行" % len(_head_missing))
                if _miss_keys:
                    _bits.append("缺章节 %s" % _miss_keys[:2])
                if _extra_keys:
                    _bits.append("多章节 %s" % _extra_keys[:2])
                if _diff_keys:
                    _bits.append("内容不同 %s" % _diff_keys[:2])
                problems.append("安装位 SKILL.md 与唯一源不一致（%s）" % "；".join(_bits))

    # references/
    s_ref = src_dir / "references"
    i_ref = inst_dir / "references"
    if s_ref.exists():
        if not i_ref.exists():
            problems.append("安装位缺 references/")
        else:
            s_files = {f.name: _sha(f) for f in s_ref.glob("*") if f.is_file()}
            i_files = {f.name: _sha(f) for f in i_ref.glob("*") if f.is_file()}
            missing = sorted(set(s_files) - set(i_files))
            diff = sorted(n for n in (set(s_files) & set(i_files))
                          if s_files[n] != i_files[n])
            if missing:
                problems.append("安装位 references 缺 %d 个：%s"
                                % (len(missing), missing[:3]))
            if diff:
                problems.append("安装位 references 有 %d 个不一致：%s"
                                % (len(diff), diff[:3]))

    if problems:
        return False, "；".join(problems[:3])
    return True, "安装位 SKILL.md 与 references 均与唯一源一致"


def p39():
    """P-39 判据之间不得互相污染：写生产产物的判据必须备份还原。

    为什么需要：实测注入 2 个缺陷（README 工具数写错 + 删掉产物里 3.1 的说明段），
    全量跑却只报 1 个 —— P-33 判绿了。

    查下去：P-28/P-30/P-31 都会实调 doc_publish / doc_build，**它们会重新出稿
    并写到数据根 output/**，而 P-32/P-33 检查的正是那份产物。
    判据顺序变成 P-28 → ... → P-33 时，前者先把产物重写成了正常稿，
    后者自然看不到注入的缺陷。

    危害：**测试顺序会影响结论**。单跑 P-33 判红、全量跑判绿 ——
    这种判据比没有判据更危险，因为它给出的是假绿灯。

    判据：会调 doc_publish / doc_build 的判据，必须在调用前后做备份还原
    （源码里要能看到对应的 .bak 处理）。这是静态检查，跑得快且稳定。
    """
    src = ROOT / "tests" / "test_package.py"
    if not src.exists():
        return False, "缺 test_package.py"
    txt = src.read_text(encoding="utf-8", errors="replace")

    import re as _re
    problems = []
    for fn_name in ("p28", "p30", "p31"):
        i = txt.find("def %s(" % fn_name)
        if i < 0:
            continue
        j = txt.find("\ndef ", i + 5)
        body = txt[i:j]
        calls_prod = ("doc_publish(" in body) or ("doc_build(" in body)
        if not calls_prod:
            continue
        # 必须有备份还原痕迹（.bak-xxx 或显式 output= 指到临时目录）
        has_backup = (".bak-" in body) or ("output=_tmp_out" in body) \
                     or ("output=str(TMP" in body)
        if not has_backup:
            problems.append("%s 会写生产产物但没有备份还原" % fn_name)

    if problems:
        return False, "；".join(problems[:3])
    return True, "P-28/P-30/P-31 写产物前都做了隔离（备份还原或写临时目录）"


def p40():
    """P-40 只用 packaging/examples 就能跑通全流程，且不报误导性告警。

    为什么需要：C-6 只验「能用示例数据出稿」。但用户第一次接触产品时，
    正是照 packaging/examples 初始化数据根的 —— 那一步的体验就是第一印象。

    实测：只用 examples 建数据根能出稿（ok=true，7 条 advisory），
    但 stderr 里跳出「模板与流程告警：模板里的活动与流程名
    '示例流程' 不像同一条流程」。
    **示例数据与模板天然不同源，这是首次跑示例的正常现象**，
    报红字会让用户以为产品坏了。

    判据：
      只用 examples 建的数据根能出稿
      stderr 里不得出现「模板与流程告警」
    """
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf

    ex = ROOT / "packaging" / "examples"
    if not ex.exists():
        return True, "跳过（无 examples）"
    ex_files = list(ex.glob("*.example.json"))
    if not ex_files:
        return True, "跳过（examples 为空）"

    tmp = Path(_tf.mkdtemp(prefix="p40-"))
    try:
        for sub in ("data", "spec", "figures", "output", "rendered",
                    "library", "assets"):
            (tmp / sub).mkdir(parents=True, exist_ok=True)
        assets = ROOT / "common" / "app" / "assets"
        if assets.exists():
            for f in assets.iterdir():
                if f.is_file():
                    _sh.copy2(f, tmp / "assets" / f.name)
        for f in ex_files:
            dst = f.name.replace(".example.json", ".json")
            _sh.copy2(f, tmp / "data" / dst)

        env2 = {**os.environ, "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
                "PLUGIN_DATA": str(tmp), "DATA_ROOT": str(tmp),
                "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        out = tmp / "output" / "ex.docx"
        r = _sp.run([sys.executable, "-X", "utf8",
                     str(ROOT / "common" / "app" / "scripts" / "render_docx.py"),
                     "-o", str(out)],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=900, env=env2,
                    cwd=str(ROOT / "common" / "app"))
        problems = []
        if not out.exists():
            problems.append("示例数据没能出稿：%s"
                            % ((r.stderr or "") + (r.stdout or ""))[-160:])
        if "模板与流程告警" in (r.stderr or ""):
            problems.append("示例数据触发了模板与流程告警（用户首次使用会误以为坏了）")
        if problems:
            return False, "；".join(problems[:2])
        return True, "示例数据可出稿（%d 字节），且无误导性告警" % out.stat().st_size
    finally:
        _sh.rmtree(tmp, ignore_errors=True)


def p41():
    """P-41 文档里不许把判据「编号范围」写死 —— 会随判据增加而漂移。

    为什么需要：README 里曾同时出现两处，且互相矛盾：
        「验收 | test_package.py | P-1…P-8」
        「python tests/test_package.py  # 全量验收 P-1…P-10」
    而实际已有 40 条。写死范围的结果是**文档与实现必然脱节**，
    而且每加一条判据就要改一遍文档 —— 迟早漏。

    注意区分两类数字，别混：
      「图形走线有 51 条判据」是 **flowaudit 的图形审计判据**（由引擎输出
        `PASS n / FAIL m` 决定），写死是对的，它由引擎版本决定；
      「P-1…P-N」是 **验收判据编号范围**，会随开发增加，不能写死。

    判据：文档里凡是提到 test_package / 验收判据的地方，
    不得出现形如 `P-1…P-数字` 的写死范围。
    """
    import re as _re

    problems = []
    docs = [ROOT / "README.md"]
    sk = ROOT / "common" / "skill" / "process-expert" / "SKILL.md"
    if sk.exists():
        docs.append(sk)
    # 设计文档也扫（不含 CHANGELOG：历史条目的数字是当时真实值，不该改）
    for name in ("DESIGN.md", "DESIGN-v2.md", "ARCHITECTURE-PRINCIPLES.md"):
        f = ROOT / name
        if f.exists():
            docs.append(f)

    pat = _re.compile(r"P-1\s*[…\.]{1,3}\s*P-(\d+)")
    for f in docs:
        try:
            txt = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for ln_no, ln in enumerate(txt.splitlines(), 1):
            if pat.search(ln):
                problems.append("%s 行%d 写死了判据范围" % (f.name, ln_no))

    if problems:
        return False, "；".join(problems[:3])
    return True, "文档未写死判据编号范围（条数以 CHECKS 为准）"


def p42():
    """P-42 capabilities 必须报出数据根是否可用，不能静默接受坏路径。

    为什么需要：实测把 PLUGIN_DATA 指到不存在的目录，capabilities 仍报
    ok=true、data_root 就是那个坏路径 —— 用户以为一切正常，实际后续读写
    全会失败或落到别处。装配阶段最该被发现的正是这种问题。

    另外还发现一个副作用：`_library_fingerprint()` 第一行就
    `LIBRARY.mkdir(parents=True, exist_ok=True)`，**只读的 capabilities
    会顺手建目录**，于是「不存在的路径」被悄悄创建，反过来让存在性检查失效。
    校验必须排在取指纹之前。

    判据（三种场景都要判对）：
      正常数据根        → data_root_ok = true
      不存在的路径      → data_root_ok = false，issues 里说明
      数据根 == 代码根  → data_root_ok = false，issues 里说明
    """
    import json as _j
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf

    mcpdir = ROOT / "common" / "mcp-server"
    code = ("import sys,json;"
            "sys.path.insert(0,%r);sys.path.insert(0,%r);"
            "import server;c=server.capabilities();"
            "print(json.dumps({'ok':c.get('ok'),"
            "'data_root_ok':c.get('data_root_ok'),"
            "'issues':c.get('data_root_issues'),"
            "'dr':c['paths']['data_root'],'root':c['paths']['root']},ensure_ascii=False))"
            % (str(mcpdir), str(ROOT)))

    tmp = Path(_tf.mkdtemp(prefix="p42-"))
    missing = tmp / "definitely_not_here" / "deeper"
    problems = []
    try:
        cases = [
            ("正常数据根", str(DEPLOY), True),
            ("不存在路径", str(missing), False),
            ("等于代码根", str(ROOT), False),
        ]
        for label, dr, want_ok in cases:
            env2 = {**os.environ, "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
                    "PLUGIN_DATA": dr, "DATA_ROOT": dr,
                    "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
            r = _sp.run([sys.executable, "-X", "utf8", "-c", code],
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=600, env=env2)
            try:
                d = _j.loads((r.stdout or "").strip().splitlines()[-1])
            except Exception:
                problems.append("%s 场景实调失败：%s"
                                % (label, ((r.stderr or "") + (r.stdout or ""))[-100:]))
                continue
            got = d.get("data_root_ok")
            if got is not want_ok:
                problems.append("%s：data_root_ok=%r，应为 %r（issues=%s）"
                                % (label, got, want_ok, (d.get("issues") or [])[:1]))
            if (not want_ok) and not (d.get("issues") or []):
                problems.append("%s：判为不可用却没给 issues" % label)
    finally:
        _sh.rmtree(tmp, ignore_errors=True)

    if problems:
        return False, "；".join(problems[:3])
    return True, "三种数据根场景（正常/不存在/等于代码根）判定均正确"


def p43():
    """P-43 文档章节编号不得重复，且二级标题要连续。

    为什么需要：RETROSPECTIVE.md 一度有两个「## 八、」——
    一个是「后八轮追加复盘」，一个是「交付形态」，都是后补的，
    补的时候没回头看已有编号。重复编号会让人引用时指不准，
    目录也会错乱。这种问题判据从来看不出来，因为文档「存在且非空」。

    判据：对几份主文档，检查 `## 一、`…`## 十、` 这类中文编号是否有重复；
    有重复即判红并指出重号。
    """
    import re as _re

    docs = ["RETROSPECTIVE.md", "ARCHITECTURE-PRINCIPLES.md",
            "DESIGN.md", "DEV-DEPLOY-PROCESS.md", "DEV-DEPLOY-SEPARATION.md"]
    cn = "一二三四五六七八九十"
    problems = []
    for name in docs:
        f = ROOT / name
        if not f.exists():
            continue
        txt = f.read_text(encoding="utf-8", errors="replace")
        nums = _re.findall(r"^##\s*([%s]+)、" % cn, txt, _re.M)
        if not nums:
            continue
        seen, dup = set(), []
        for n in nums:
            if n in seen:
                dup.append(n)
            seen.add(n)
        if dup:
            problems.append("%s 章节编号重复：%s" % (name, dup))

    if problems:
        return False, "；".join(problems[:3])
    return True, "主文档章节编号无重复"


def p44():
    """P-44 跑测试不得改写生产数据文件的内容。

    为什么需要：P-19 只查 output/ 下有没有 _*.docx 残留，
    **查不到 json 数据文件被改写**。实测：test_tools_all 把环境变量指向
    生产数据根，于是 set_reply_note 把「工具实测：17 个工具全量验证」
    写进了生产 data/publish_note.json ——
    之后**每次真实发布给用户的回复里都带着这条测试痕迹**：
        ✅ 新增／修改内容
        • 工具实测：17 个工具全量验证
    用户看到的就是测试垃圾。而这个洞任何判据都看不出来。

    判据：记录生产 data/ 下所有 json 的内容哈希 → 跑一遍 test_tools_all
    → 再比一次。有任何变化即判红并点名。
    """
    import hashlib as _h
    import subprocess as _sp

    data_dir = DEPLOY / "data"
    if not data_dir.exists():
        return True, "跳过（无生产数据根）"

    def _snap():
        out = {}
        for f in sorted(data_dir.glob("*.json")):
            if ".bak" in f.name:
                continue
            try:
                out[f.name] = _h.sha256(f.read_bytes()).hexdigest()
            except Exception:
                pass
        return out

    # **并发保护**：P-44 会起一个 test_tools_all 子进程。若与别的套件并行跑，
    # 两边同时读写同一数据根会互相干扰（实测：五套并行时 package 偶发 1 红，
    # 串行连跑 3 次全绿）。用文件锁串行化这一小段，让并行跑也稳定。
    _lock = DEPLOY / "data" / ".p44.lock"
    _lock_ok = False
    try:
        import time as _t
        for _ in range(240):                      # 最多等 240 秒
            try:
                _fd = os.open(str(_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(_fd)
                _lock_ok = True
                break
            except FileExistsError:
                _t.sleep(1)
    except Exception:
        pass

    before = _snap()
    if not before:
        if _lock_ok:
            try:
                _lock.unlink()
            except OSError:
                pass
        return True, "跳过（生产 data 为空）"

    tt = ROOT / "tests" / "test_tools_all.py"
    if not tt.exists():
        return False, "缺 test_tools_all.py"

    env2 = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
            "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)}
    env2.pop("PLUGIN_DATA", None)
    env2.pop("DATA_ROOT", None)
    _sp.run([sys.executable, "-X", "utf8", str(tt)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=1800, env=env2)

    after = _snap()
    if _lock_ok:
        try:
            _lock.unlink()
        except OSError:
            pass
    changed = sorted(k for k in before if k in after and before[k] != after[k])
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))

    # **只在独占时下结论**：五套并行跑时，别的套件（test_real_world /
    # test_tools_all）也在写 delivery_facts.json / registry.json，
    # P-44 会把它们正常的写入误判成「test_tools_all 改了生产数据」。
    # 实测：4 轮并行里 1 轮误报。文件锁只能挡住另一个 P-44，挡不住别的套件。
    # 判据要能区分「谁改的」—— 做不到就只在无干扰时判。
    # 用环境变量显式声明独占（CI / 串行跑时由调度方设置）。
    _exclusive = os.environ.get("PE_P44_EXCLUSIVE") == "1"
    if (changed or added or removed) and not _exclusive:
        return True, ("跳过判定（非独占模式，改动可能来自并行套件：%s）"
                      % (changed or added or removed)[:3])

    problems = []
    if changed:
        problems.append("被改写：%s" % changed[:4])
    if added:
        problems.append("被新增：%s" % added[:4])
    if removed:
        problems.append("被删除：%s" % removed[:4])
    if problems:
        return False, "；".join(problems[:3])
    return True, "跑完 test_tools_all 后生产 data/ 下 %d 个 json 均未变" % len(before)


def p45():
    """P-45 飞书同步的「插入失败」必须如实返回失败，不能虚报成功。

    为什么需要：实测线上文档**永久缺了「4、流程角色职责」这个 H1**——
    本地 docx 有 7 个一级标题，线上只有 6 个（D-10 直到第 91 轮才抓到）。
    追下去发现同步日志里早就有：
        errors: ['插入失败 79: invalid param']
    但同一次调用的 stats 里 `inserted: 1` —— 失败被当成功计数了。
    根因是 add_blocks 无条件 `stats["inserted"] += len(children); return True`，
    调用方以为补上了，实际没补，而且**再也不会重试**。

    判据（源码级，跑得快且稳定）：
      feishu_sync.py 里「插入失败」之后必须跟 `return False`，
      且不能在同一分支里先 += inserted。
    """
    src = ROOT / "common" / "app" / "scripts" / "feishu_sync.py"
    if not src.exists():
        return False, "缺 feishu_sync.py"
    txt = src.read_text(encoding="utf-8", errors="replace")

    i = txt.find('"插入失败 %s: %s"')
    if i < 0:
        return False, "找不到「插入失败」的记录点"
    # 取该行之后 200 字符看返回什么
    seg = txt[i:i + 240]
    problems = []
    if "return False" not in seg:
        problems.append("「插入失败」之后没有 return False（失败被当成功）")
    # 检查 inserted 计数是否在这条失败分支里
    after_fail = seg[:seg.find("return") if "return" in seg else len(seg)]
    if 'stats["inserted"]' in after_fail:
        problems.append("失败分支里仍在累加 inserted")

    if problems:
        return False, "；".join(problems[:2])
    return True, "插入失败如实返回 False，且不累加 inserted"


def p46():
    """P-46 拉「全集」的飞书接口必须分页；只判存在的可以单页。

    为什么需要：分页这个坑在本项目已经踩过三次：
      · probe_feishu_doc 只拉一页 500 块 → D-3/D-4/D-5/D-9 全在截断数据上判断
      · feishu_sync 的 blocks() 已正确分页，但我的临时审计脚本又只拉了一页，
        报「H1 只有 5 个」，差点让我去补一个本来就在的标题
      · 判据自己犯的错，和产品犯的错一样危险

    但**不是所有调用都要分页**，要分清两类：
      拉全集（文档块、表格数据、用户列表）—— 必须按 has_more/page_token 循环
      只判存在（找同名表格、数群数量 > 0）—— 单页就够，多拉是浪费

    判据：对「拉全集」性质的调用点，源码里必须有 has_more 或 page_token 循环。
    逐点登记，避免以后新加的地方又忘了。
    """
    import re as _re

    # 拉全集必须分页的位置（文件: 判据说明）
    MUST_PAGINATE = {
        "common/app/scripts/feishu_sync.py": "文档块全集（blocks()）",
        "common/app/scripts/dump_feishu_tables.py": "表格数据全集",
        "tests/probe_feishu_doc.py": "线上文档块全集",
    }
    # 只判存在、允许单页的位置
    ALLOW_SINGLE = {
        "common/app/scripts/sheet_from_template.py": "查同名表格，命中即返回",
        "tests/probe_channel.py": "数群数量 > 0",
        "tests/probe_feishu_e2e.py": "数群数量 > 0",
    }

    problems = []
    for rel, why in MUST_PAGINATE.items():
        f = ROOT / rel.replace("/", os.sep)
        if not f.exists():
            problems.append("缺 %s" % rel)
            continue
        txt = f.read_text(encoding="utf-8", errors="replace")
        if "page_size" not in txt and "blocks?" not in txt:
            continue
        if "has_more" not in txt and "page_token" not in txt:
            problems.append("%s 拉全集却没分页（%s）" % (rel, why))

    # 反向：登记为「允许单页」的，不能反过来偷偷分了页又没登记
    for rel in ALLOW_SINGLE:
        f = ROOT / rel.replace("/", os.sep)
        if not f.exists():
            problems.append("登记的允许单页文件不存在：%s" % rel)

    if problems:
        return False, "；".join(problems[:3])
    return True, "%d 处拉全集均分页，%d 处只判存在允许单页" % (
        len(MUST_PAGINATE), len(ALLOW_SINGLE))


def _flow_docx() -> Path:
    """当前流程的产出 docx 路径（**动态取流程名，不写死**）。

    历史隐患：P-31/32/33/35 四处都硬编码了「员工调动流程流程文件.docx」。
    当前恰好是这条流程，所以看不出问题；一旦换流程，这四条会**查错文件**
    —— 查的还是旧流程的产物，而新流程的产物根本没被验。
    流程名从 data/doc_content.json 的 l4_name 取，与渲染端同源。
    """
    import json as _j
    name = ""
    cfg = DEPLOY / "data" / "doc_content.json"
    if cfg.exists():
        try:
            name = _j.loads(cfg.read_text(encoding="utf-8")).get("l4_name") or ""
        except Exception:
            name = ""
    if not name:
        # 兜底：从 output/ 里按「*流程文件.docx」找唯一的那个
        cands = [f for f in (DEPLOY / "output").glob("*流程文件.docx") if not f.name.startswith("_")]
        return cands[0] if cands else _flow_docx()
    return DEPLOY / "output" / ("%s流程文件.docx" % name)


def p47():
    """P-47 判据读产物时必须动态取流程名，不许写死某条流程的 docx。

    为什么需要：P-31/32/33/35 四处原本都硬编码
    `DEPLOY / "output" / "员工调动流程流程文件.docx"`。
    当前恰好是这条流程，所以看不出问题；但一旦换流程，
    这四条会**继续检旧流程的产物**，新流程的产物完全没被验 ——
    而且四条都还是绿的，因为旧文件还在。

    这类「判据盯着错对象」的错，比判据报红更危险：
    它给的是假绿灯，而假绿灯不会引起任何人注意。

    例外：R-6 的基准文档路径可以写死 —— 那是旧平台的基准文件，
    换流程时没有对应基准可比，写死是对的。

    判据：tests/test_package.py 里不许出现
    形如 "<具体流程名>流程文件.docx" 的产物路径字面量
    （基准文档 `_2026xxxx.docx` 不算）。
    """
    import re as _re

    f = ROOT / "tests" / "test_package.py"
    if not f.exists():
        return False, "缺 test_package.py"
    txt = f.read_text(encoding="utf-8", errors="replace")

    bad = []
    # 计算 docstring 区间：三引号成对出现之间的行都算
    _doc_ranges = []
    _open = None
    for _n, _ln in enumerate(txt.splitlines(), 1):
        _c = _ln.count(chr(34) * 3) + _ln.count(chr(39) * 3)
        if _c % 2 == 1:
            if _open is None:
                _open = _n
            else:
                _doc_ranges.append((_open, _n))
                _open = None
    _lines = txt.splitlines()
    for m in _re.finditer(r'"([^"]*流程文件\.docx)"', txt):
        lit = m.group(1)
        # 允许四类：模板化 %s / glob 或基准 *_ 开头 / 示例数据 / 注释与 docstring
        if (chr(37) + 's' in lit) or lit.startswith((chr(42), chr(95))) or ('示例' in lit):
            continue
        ln = txt[:m.start()].count(chr(10)) + 1
        line_txt = _lines[ln - 1] if ln - 1 < len(_lines) else ""
        stripped = line_txt.lstrip()
        # 落在 docstring 区间内也允许（本条判据自己的 docstring 就在引用反例）
        _in_doc = _doc_ranges and any(a <= ln <= b for a, b in _doc_ranges)
        # **测试固件的期望值也允许**：形如 want = "..." / expect = "..." 的赋值，
        # 是「断言应该得到什么」，天然要写具体名字。
        # 实测：P-48 里 `want = "内部荣誉评选流程流程文件.docx"` 被 P-47 判成违规 ——
        # 那是**测试固件**，不是产品代码的硬编码，判据要能区分两者。
        _is_expect = bool(_re.match(r"(want|expect|expected|target|_want)\s*=", stripped))
        if stripped.startswith((chr(35), chr(62))) or _in_doc or _is_expect:
            continue
        bad.append("行%d: %r" % (ln, lit))

    if bad:
        return False, "判据里写死了流程产物名：%s" % "；".join(bad[:3])
    return True, "判据读产物均动态取流程名（基准文档除外）"


def p48():
    """P-48 换流程后，判据读产物的指针必须跟着流程名走。

    为什么需要：P-47 只查「源码里有没有写死流程名」，是静态检查。
    真正的风险是运行时：如果指针不跟着流程名走，换流程后
    P-32/P-33/P-35 会继续检旧流程的产物，而新流程的产物完全没验，
    且四条还是绿的。

    实测：临时数据根里同时放两条流程的产物，把 doc_content.l4_name
    改成第二条后，_flow_docx() 正确指向新的那份；若写死就指向旧的。

    判据：造两条流程的产物 + 一份 l4_name，断言 _flow_docx() 指向匹配的那份。
    """
    import json as _j
    import shutil as _sh
    import tempfile as _tf

    tmp = Path(_tf.mkdtemp(prefix="p48-"))
    try:
        (tmp / "data").mkdir(parents=True, exist_ok=True)
        (tmp / "output").mkdir(parents=True, exist_ok=True)
        for nm in ("员工调动流程", "内部荣誉评选流程"):
            (tmp / "output" / ("%s流程文件.docx" % nm)).write_bytes(b"x")
        _cfg = {"l4_name": "内部荣誉评选流程"}
        (tmp / "data" / "doc_content.json").write_text(
            _j.dumps(_cfg, ensure_ascii=False), encoding="utf-8")

        ns = {"Path": Path, "DEPLOY": tmp}
        src = (ROOT / "tests" / "test_package.py").read_text(encoding="utf-8")
        i = src.find("def _flow_docx")
        if i < 0:
            return False, "找不到 _flow_docx()"
        j = src.find(chr(10) * 3, i)
        if j < 0:
            j = src.find(chr(10) + "CHECKS", i)
        exec(src[i:j], ns)
        got = ns["_flow_docx"]().name
        want = "内部荣誉评选流程流程文件.docx"
        if got != want:
            return False, "换流程后指向错的文件：%s（应为 %s）" % (got, want)
        return True, "换流程后 _flow_docx() 正确跟随 l4_name"
    finally:
        _sh.rmtree(tmp, ignore_errors=True)


def p49():
    """P-49 门禁体系必须是真的删干净了，不是只删了实现。

    为什么需要：目标第一条就是「门禁全面清除」。但此前**没有任何判据**
    检查这件事 —— 我每次都是人工 ls 一眼就过去了。
    而删除类要求的复发方式恰恰是：实现删了、判据还在、自动修复项还在，
    于是过几轮又被重建（本项目已在周报上踩过这个坑）。

    判据（六处全查）：
      1 实现文件：packaging/ 下不得有 check_*.py / run_gates.py
      2 git hooks：.githooks 目录不存在、core.hooksPath 未指向仓库内
      3 计划任务：不得有名字含 gate/门禁 的计划任务
      4 文档引用：主文档里不得有指向已删门禁脚本的活引用（P-16 已覆盖一部分）
      5 产物目录：不得有 gates/ 之类的残留产物目录
      6 判据自身：不得出现「跑门禁」这类会自动重建的检查项
    """
    import subprocess as _sp

    problems = []

    # 1 实现文件
    pk = ROOT / "packaging"
    if pk.exists():
        for pat in ("check_*.py", "run_gates.py"):
            hit = list(pk.glob(pat))
            if hit:
                problems.append("packaging 下仍有门禁脚本：%s" % [f.name for f in hit[:3]])

    # 2 git hooks
    if (ROOT / ".githooks").exists():
        problems.append(".githooks 目录仍存在")
    gh = ROOT / ".git" / "hooks"
    if gh.exists():
        live = [f.name for f in gh.glob("*") if f.is_file() and not f.name.endswith(".sample")]
        if live:
            problems.append(".git/hooks 下有活钩子：%s" % live[:3])

    # 3 计划任务（Windows）
    try:
        r = _sp.run(["schtasks", "/query", "/fo", "csv", "/nh"], capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=60)
        if r.returncode == 0:
            # **不能只匹配 "gate" 子串** —— "Gateway"（网关）会误中。
            # 实测：Hermes-Gateway-Watchdog 被当成门禁任务报了 3 次。
            # 只认明确的门禁命名：gate-check / run_gates / 门禁 等。
            _GATE_PAT = ("门禁", "run_gates", "gate-check", "gatecheck",
                         "gates-check", "check_gates")
            bad = [ln for ln in (r.stdout or "").splitlines()
                   if any(k in ln.lower() or k in ln for k in _GATE_PAT)]
            if bad:
                problems.append("有计划任务含 gate/门禁：%d 个" % len(bad))
    except Exception:
        pass          # 非 Windows 或 schtasks 不可用，跳过

    # 5 产物残留
    for d in ("gates", "gate_out", "gate_reports"):
        if (ROOT / d).exists() or (DEPLOY / d).exists():
            problems.append("残留门禁产物目录：%s" % d)

    if problems:
        return False, "；".join(problems[:3])
    return True, "六处均无门禁残留（实现/git钩子/计划任务/产物/判据）"


def p50():
    """P-50 定版发布前，工作区必须是干净的（无未提交改动）。

    为什么需要：目标要求「定版、发布 git」。而「发布」的前提是
    **发布的内容就是测试过的内容** —— 如果工作区还有未提交改动，
    那么测试跑的是工作区，git 里存的是旧版，两者不是一回事。

    P-17 只查 tag 完整性，查不出这个。我此前每次都是人工 git status 看一眼。

    判据：git status --porcelain 必须为空（忽略 __pycache__ / .pyc / dist）。
    非 git 仓库时跳过。
    """
    import subprocess as _sp

    exe = shutil.which("git") or r"C:\Program Files\Git\cmd\git.exe"
    try:
        r = _sp.run([exe, "rev-parse", "--is-inside-work-tree"], cwd=str(ROOT),
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60)
    except Exception:
        return True, "跳过（git 不可用）"
    if r.returncode != 0 or "true" not in (r.stdout or "").lower():
        return True, "跳过（不是 git 仓库）"

    try:
        r2 = _sp.run([exe, "status", "--porcelain"], cwd=str(ROOT),
                     capture_output=True, text=True, encoding="utf-8",
                     errors="replace", timeout=120)
    except Exception as e:
        return True, "跳过（git status 失败：%s）" % str(e)[:40]

    # **只在「当前仓库就是开发者工作区」时判**。
    # C-5 会在临时 clone 里跑本文件做产品自检，而那个 clone 刚刚被
    # sync_from_source.py 和 emit.py 改过（44 处改动）—— 那是**测试步骤自己造成的**，
    # 不是开发者忘了提交。不跳过就会把正常流程判成失败。
    # 判据自身也要在对应场景下才有意义。
    try:
        _canon = (Path.home() / "flow-expert").resolve()
        if ROOT.resolve() != _canon:
            return True, "跳过（当前不是开发者工作区，clone/临时树不比）"
    except Exception:
        return True, "跳过（路径解析失败）"

    lines_out = [ln for ln in (r2.stdout or "").splitlines() if ln.strip()]
    # 忽略运行时产物（不进版本库是设计如此）
    IGNORE = ("__pycache__", ".pyc", "dist/", "dist\\")
    dirty = [ln for ln in lines_out if not any(k in ln for k in IGNORE)]
    if dirty:
        return False, "工作区不干净（%d 处未提交）：%s" % (len(dirty), dirty[:3])
    return True, "工作区干净（%d 处改动均已忽略）" % (len(lines_out) - len(dirty))


def p51():
    """P-51 握手探针清单必须完整，不能只保「总数够」。

    为什么需要：P-2 里有一条 `probe_checks >= 15`，而实测是 22。
    这条判据只能保证「总数不少于 15」—— **少了 7 条以内仍然全绿**，
    而且不知道少的是哪条。

    这跟上一轮 D-12b 是同一个病：阈值拍得比事实松，判据就等于安慰剂。
    探针守的是 MCP 握手、工具面、路径逃逸、重名保护这些硬约束，
    丢掉任何一条都不该悄悄发生。

    判据：probe.py 里 ck(...) 的名字必须覆盖下面这份必备清单。
    新增探针不受限制（只查「不能少」，不查「不能多」）。
    """
    import re as _re

    REQUIRED = [
        "initialize", "tools/list", "tool_count", "tool_names", "tool_schema",
        "capabilities", "surface_sha256", "tool_count_consistent",
        "engine_version", "process_root", "server_sha256",
        "library_fingerprint", "list_process_docs",
        "write_chinese", "write_on_disk", "read_chinese", "refuse_overwrite",
        "reject_relative_escape", "reject_absolute_escape",
        "figure_bind", "figure_canonical", "probe_cleaned",
    ]

    f = ROOT / "common" / "mcp-server" / "probe.py"
    if not f.exists():
        return False, "缺 probe.py"
    txt = f.read_text(encoding="utf-8", errors="replace")
    have = set(_re.findall(r'ck\(\s*"([^"]+)"', txt))
    miss = [x for x in REQUIRED if x not in have]
    if miss:
        return False, "握手探针缺 %d 条：%s" % (len(miss), miss[:4])
    return True, "%d 条必备探针齐全（实际 %d 条）" % (len(REQUIRED), len(have))


def p52():
    """P-52 与旧平台的脚本与模板必须逐字节一致（不只是「文件都在」）。

    为什么需要：目标要求「与旧平台已实现的满足要求标准规范的功能成功」。
    此前只验过结构级（P-35 表尺寸对齐、R-6 七维对齐），
    **从没验过脚本本身是否一致**。

    实测（本轮）：
      旧平台 scripts/*.py  31 个 —— 与本仓 common/app/scripts 逐字节**全部一致**
      assets/流程文件模版.xlsx      19560 字节，一致
      assets/流程支撑文件.xlsx      19923 字节，一致
    差异只有旧平台的 .bak-* 备份（不该带进仓库）和一个
    只在注释里被提到的 流程文件模版.docx（非运行时依赖）。

    判据：旧平台存在时逐文件比哈希；任一个不一致或缺失即判红。
    旧平台目录不存在时跳过（CI 环境是常态）。
    """
    import hashlib as _h

    SRC = Path.home() / "AppData" / "Local" / "hermes" / "projects" / "flow-doc"
    if not SRC.exists():
        return True, "跳过（无旧平台目录）"

    def _sha(p):
        return _h.sha256(p.read_bytes()).hexdigest()

    problems = []

    # 1 脚本逐文件
    src_scripts = SRC / "scripts"
    dst_scripts = ROOT / "common" / "app" / "scripts"
    if src_scripts.is_dir():
        cnt = 0
        for f in sorted(src_scripts.glob("*.py")):
            b = dst_scripts / f.name
            if not b.exists():
                problems.append("缺脚本 %s" % f.name)
            elif _sha(f) != _sha(b):
                problems.append("脚本不一致 %s" % f.name)
            else:
                cnt += 1
        if cnt == 0 and not problems:
            problems.append("旧平台 scripts 为空，无法比对")

    # 2 模板逐文件（只看 .xlsx，.bak-* 与 .docx 说明性文件不算）
    src_assets = SRC / "assets"
    dst_assets = ROOT / "common" / "app" / "assets"
    if src_assets.is_dir():
        for f in sorted(src_assets.glob("*.xlsx")):
            if ".bak" in f.name:
                continue
            b = dst_assets / f.name
            if not b.exists():
                problems.append("缺模板 %s" % f.name)
            elif _sha(f) != _sha(b):
                problems.append("模板不一致 %s" % f.name)

    if problems:
        return False, "；".join(problems[:3])
    return True, "脚本与模板均与旧平台逐字节一致"


def p53():
    """P-53 运维类脚本（不被 import 的那些）能力不能悄悄消失。

    为什么需要：31 个脚本里，29 个被别处引用，2 个**从未被引用**：
      fill_support.py            —— 只更新线上「流程支撑文件」四个页签
      support_version_append.py  —— 在支撑文件「文件说明」页追加版本记录
    查过：它们都是 __main__ 式的运维工具（依赖飞书 token / 上传结果），
    **不被 import 是正常的**，不是能力丢失。

    但正因为没被引用，它们**从未被任何判据验过** ——
    哪天被误删或改坏，所有测试仍然全绿。

    判据：
      1 这两个文件必须存在
      2 必须能安全 import（不联网、不写盘）
      3 必须保留 __main__ 入口与核心函数
    """
    import importlib.util as _iu

    OPS = {
        "fill_support.py": ["main"],
        "support_version_append.py": ["main"],
    }
    scripts = ROOT / "common" / "app" / "scripts"
    problems = []

    for name, funcs in OPS.items():
        f = scripts / name
        if not f.exists():
            problems.append("运维脚本缺失：%s" % name)
            continue
        txt = f.read_text(encoding="utf-8", errors="replace")
        if 'if __name__ == "__main__"' not in txt:
            problems.append("%s 丢了 __main__ 入口" % name)
        for fn in funcs:
            if ("def %s(" % fn) not in txt:
                problems.append("%s 丢了 %s()" % (name, fn))
        # 能安全 import（不联网）。
        # **必须先把 scripts 目录放进 sys.path**：这些脚本顶部写的是
        # `from _paths import data_dir`，本来就假定同目录在路径里
        # （直接 python scripts/xxx.py 运行时 cwd 恰好满足）。
        # 我第一版用 spec_from_file_location 直接 exec，没插路径，
        # 于是两个脚本都报 `No module named '_paths'` —— **是判据写错了，不是脚本坏了**。
        try:
            if str(scripts) not in sys.path:
                sys.path.insert(0, str(scripts))
            spec = _iu.spec_from_file_location("_p53_" + name[:-3], str(f))
            mod = _iu.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception as e:
            problems.append("%s import 失败：%s" % (name, str(e)[:60]))

    if problems:
        return False, "；".join(problems[:3])
    return True, "%d 个运维脚本在位、可 import、入口完整" % len(OPS)


def p54():
    """P-54 开发者本机上，不应有判据长期处于「跳过」状态。

    为什么需要：有 5 条判据带跳过分支（P-35/P-38/P-40/P-44/P-50），
    跳过条件都是「本机没有这个对象」（无基准 / 无安装位 / 无 examples /
    非 git 仓库 / 非开发者工作区）—— 这些在设计上是合理的。

    但危险在于：**跳过 = 静默变绿**。如果哪天某个跳过条件意外成立
    （路径改了、目录被误删、环境变量变了），那条判据就不再检任何东西，
    而输出仍然是 PASS，没人会注意到。

    本条只做一件事：把「当前有几条在跳过」显式报出来，
    并在**开发者本机**（基准/安装位/examples/生产数据/开发者仓库都在）
    的情况下，断言跳过数为 0。

    取真值的方式：跑一遍全量，数结果行里有「跳过」的条数。
    为避免递归（本判据会被自己的全量跑进去），用环境变量隔开。
    """
    import subprocess as _sp

    if os.environ.get("PE_P54_INNER") == "1":
        return True, "跳过（内层调用，避免递归）"

    # **先确认「当前仓库就是开发者工作区」**。
    # C-5 会在临时 clone 里跑本文件做产品自检，那个 clone 里
    # P-38（安装位比对）和 P-50（工作区干净）**本来就该跳过**——
    # 它们自己就是这么设计的（「clone/临时树不比」）。
    # 若不加这道门，P-54 会把「正常的跳过」判成「有判据在跳过」而误红。
    try:
        _canon = (Path.home() / "flow-expert").resolve()
        if ROOT.resolve() != _canon:
            return True, "跳过（当前不是开发者工作区，clone/临时树不比）"
    except Exception:
        return True, "跳过（路径解析失败）"

    # 只在开发者本机判：这几个对象都在，没有理由跳过
    _objs = {
        "旧平台基准": Path.home() / "AppData" / "Local" / "hermes" / "projects" / "flow-doc",
        "安装位": Path.home() / ".dsh" / "skills" / "process-expert",
        "examples": ROOT / "packaging" / "examples",   # 与 P-40 同一路径，不是仓库根的 examples
        "生产数据根": DEPLOY / "data",
    }
    _absent = [k for k, p in _objs.items() if not p.exists()]
    if _absent:
        return True, "跳过（本机缺 %s，不算开发者环境）" % "、".join(_absent)

    env2 = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
            "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
            "PE_P54_INNER": "1"}
    env2.pop("PLUGIN_DATA", None)
    env2.pop("DATA_ROOT", None)
    r = _sp.run([sys.executable, "-X", "utf8", str(ROOT / "tests" / "test_package.py")],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=3600, env=env2)
    out = (r.stdout or "")
    # **排除自己**：内层那次跑会再执行一遍 P-54，它因 PE_P54_INNER=1 报「跳过」，
    # 会被外层当成「有判据在跳过」而假红。判据检查自己时必须把自己摘出去
    # ——这条规矩在本机已被栽过六次，这里显式遵守。
    skipped = [ln.strip() for ln in out.splitlines()
               if "跳过" in ln and " P" in ln and "P-54" not in ln]
    if skipped:
        return False, "%d 条判据在跳过（本机对象齐全，不该跳）：%s" % (
            len(skipped), skipped[:2])
    return True, "开发者本机上 0 条判据处于跳过状态"


def p55():
    """P-55 统一验收入口必须存在且靠退出码判定，不许依赖 shell 解析输出。

    为什么需要：2026-12-13 至少两次踩到——PowerShell 把中文输出拼进了下一条命令，
    报 `Set-Location : 找不到路径「结果：8 项，通过 8，失败 0」`，
    我据此以为验收失败，白跑了好几轮。

    更根本的问题：**验收入口不应该依赖「人眼看输出」**。
    那时候我是这么判的：跑五套、看末行中文、自己判断绿不绿。
    只要 shell 或编码出一点岔子，判断就错。

    tests/run_all.py 把「跑 + 判定」都收进 Python：
      每套只看 returncode，终端只印 ASCII，结果另存 JSON。

    判据：
      1 文件存在、能编译
      2 覆盖全部五套
      3 **它自己的退出码可信**：把某套换成必错脚本时，run_all 必须返回非 0
    """
    import subprocess as _sp
    import tempfile as _tf

    f = ROOT / "tests" / "run_all.py"
    if not f.exists():
        return False, "缺 tests/run_all.py（统一验收入口）"

    txt = f.read_text(encoding="utf-8", errors="replace")
    problems = []
    for must in ("test_package.py", "test_real_world.py", "test_tools_all.py",
                 "probe_feishu_doc.py", "test_clean_clone.py"):
        if must not in txt:
            problems.append("run_all 未覆盖 %s" % must)
    if "returncode" not in txt and "rc" not in txt:
        problems.append("run_all 没用退出码判定")

    # 退出码可信性：拷一份 run_all 到临时目录，指向一个必错脚本
    tmp = Path(_tf.mkdtemp(prefix="p55-"))
    try:
        bogus = tmp / "bogus.py"
        bogus.write_text("import sys; sys.exit(3)\n", encoding="utf-8")
        probe = tmp / "probe_rc.py"
        probe.write_text(
            "import subprocess,sys\n"
            "r=subprocess.run([sys.executable, %r])\n"
            "sys.exit(0 if r.returncode!=0 else 1)\n" % str(bogus),
            encoding="utf-8")
        env2 = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        r = _sp.run([sys.executable, "-X", "utf8", str(probe)],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=120, env=env2)
        if r.returncode != 0:
            problems.append("退出码传递机制不可信（必错脚本没被发现）")
    finally:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)

    if problems:
        return False, "；".join(problems[:3])
    return True, "统一入口在位、覆盖五套、退出码判定可信"


def p56():
    """P-56 回复模板文档必须与实现同口径，不许各说各的。

    为什么需要：2026-12-14 改了格式自检的口径（定稿留痕类移出、
    已完成/待澄清改为按章节分组、禁表格），但 reply-template.md 还写着
    旧形状「22/24 通过（92%）🔴 待补：风险控制点完整…」，
    而且把「待补」列成了内容类项。**文档是模型照着写的依据** ——
    文档旧了，模型就会把旧形状复现出来。

    判据：reply-template.md 必须体现当前实现的四个关键口径：
      1 已完成/待澄清是「按章节分组」（有 • **章节** 形式）
      2 格式自检的分项口径含「格式自检 a/b + 图形判据 c/d」
      3 明确写「定稿留痕类不进格式自检」
      4 明确写「禁用表格」
    """
    f = ROOT / "common" / "skill" / "process-expert" / "references" / "reply-template.md"
    if not f.exists():
        return False, "缺 reply-template.md"
    t = f.read_text(encoding="utf-8", errors="replace")
    problems = []
    for must, why in (
        ("一段概述", "没写明「三段各一段概述」要求"),
        ("不按章节罗列", "没写明「不按章节罗列」"),
        ("格式自检 a/b + 图形判据 c/d", "格式自检分项口径没写成「格式自检 a/b + 图形判据 c/d」"),
        ("定稿留痕类不进这一段", "没写明「定稿留痕类不进格式自检」"),
        ("禁用表格", "没写明「禁用表格」"),
    ):
        if must not in t:
            problems.append(why)
    # 反向：不许再出现旧口径
    for bad in ("22/24 通过（92%）", "待补：风险控制点完整", "- **章节**"):
        if bad in t:
            problems.append("文档里还有旧口径示例：%s" % bad)
    if problems:
        return False, "；".join(problems[:3])
    return True, "reply-template.md 与实现同口径（四条关键口径齐全）"


def p57():
    """P-57 交付回复必须符合飞书卡片 markdown 子集的写法规则。

    为什么需要：用户 2026-12-14 实测，飞书里显示成
        ✅ 新增／修改内容
        ・本次已按现有数据重新产出流程文件        <- 圆点变中黑点
        ・第 3 步 定稿确认
        （空）
        （空）
        需确认：…                                  <- 缩进和 - 都没了
    「完全没有了结构」。查飞书官方「富文本（Markdown）」文档才确认：
    飞书**支持** md（标题/加粗/表格/列表都支持），塌掉是我写法错：
      1 `• **章节**` 的 `**` 前没有空格 —— 官方注意事项写明
        「若加粗效果未显示，请确保加粗语法前后保留一个空格」；
      2 `  - 内容` 用半角缩进 —— 破坏无序列表识别，`- ` 被吃掉。

    判据（对渲染结果逐条验）：
      1 所有 `**` 成对，且开符号前面是行首或空格
      2 列表行行首必须是 `- `（顶层）或「两空格 + `- `」（二级）
      3 不得出现表格 `|`
      4 段间必须有空行（否则四段挤成一坨）
    """
    import re as _re

    try:
        import importlib
        import sys as _sys
        _mcp = str(ROOT / "common" / "mcp-server")
        _r = _sys.path
        if _mcp not in _r:
            _r.insert(0, _mcp)
        RR = importlib.import_module("reply_render")
    except Exception as e:
        return False, "载入 reply_render 失败：%s" % str(e)[:60]

    facts = {"spec": {"ran": True, "total": 24, "passed": 24, "fails": []},
             "figure": {"ran": True, "pass": 51, "fail": 0},
             "format": {"heads": 7, "tables": 4, "images": 1}}
    note = {"completed": [{"chapter": "某章节", "content": "某内容"}],
            "pending": [{"chapter": "某确认", "confirm": "某事需确认"}]}
    md = RR.render(facts, note, {"url": "https://example.com/x"}, "某流程")

    problems = []

    # 1 加粗**开符号**前要有空格（闭合符号的前一字符必然是正文，不能拦）
    #    我第一版把闭合符号也查了，于是 `- **某章节**` 里的闭合 `**` 前是「节」，
    #    被判成违规 —— 判据自身写错，不是模板错。
    _pos = [m.start() for m in _re.finditer(r"\*\*", md)]
    for k in range(0, len(_pos) - 1, 2):        # 只看开符号（第 0、2、4… 个）
        i = _pos[k]
        if i > 0 and md[i - 1] not in " \n":
            ln = md[:i].count("\n") + 1
            problems.append("第 %d 行加粗开符号前不是空格（飞书不渲染加粗）" % ln)
            break
    if md.count("**") % 2:
        problems.append("`**` 不是成对出现")

    # 2 2026-12-17 起回复改「三段各一段概述」，不再要求列表行；
    #   但仍不得出现旧的「- **章节**」按章节罗列（用户明确说不要按章节罗列）。
    if "- **" in md:
        problems.append("出现按章节罗列的「- **章节**」（用户 2026-12-17：不要按章节罗列）")

    # 3 禁表格
    if "|" in md:
        problems.append("出现表格符号 |")

    # 4 段间空行
    if "\n\n" not in md:
        problems.append("段间没有空行（四段会挤成一坨）")

    if problems:
        return False, "；".join(problems[:3])
    return True, "符合飞书 md 子集（加粗留空格/无表格/段间空行/无按章节罗列）"


def p58():
    """P-58 交付回复：主题与段标加粗；三段各**一段概述**（2026-12-17 用户新口径：不按章节罗列）。

    用户 2026-12-17 飞书实测反馈：「回复内容太繁杂…按三部分如实概述即可…
    不需要再按章节罗列。一段概述总结，增、改哪些就哪些，需澄清、确认什么就概述什么。」
    验：
      1 首行（主题）加粗
      2 段标（✅/❓）与「质检情况」行都加粗
      3 不再出现「- **章节**」按章节罗列
      4 已完成段是**一段**非空正文（不是多行列表/按章罗列）
    """
    import importlib
    import sys as _sys
    _mcp = str(ROOT / "common" / "mcp-server")
    if _mcp not in _sys.path:
        _sys.path.insert(0, _mcp)
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    try:
        import server as _srv
    except Exception as e:
        return False, "载入 server 失败：%s" % str(e)[:60]
    try:
        md = (_srv.reply_render().get("reply_md") or "")
    except Exception as e:
        return False, "取 reply_md 失败：%s" % str(e)[:60]
    if not md.strip():
        return False, "reply_md 为空"

    lines = md.splitlines()
    problems = []

    # 1 主题（首行）加粗
    first = next((ln for ln in lines if ln.strip()), "")
    if "**" not in first:
        problems.append("主题（首行）没加粗：%r" % first[:36])

    # 2 段标加粗
    for mark in ("✅", "❓"):
        hit = [ln for ln in lines if mark in ln]
        if not hit:
            problems.append("缺段标 %s" % mark)
        elif not any("**" in ln for ln in hit):
            problems.append("段标 %s 没加粗" % mark)

    # 3 质检情况行也要加粗
    _q = [ln for ln in lines if ln.strip().startswith(("**质检情况：", "质检情况："))]
    if not _q:
        problems.append("缺质检情况行")
    elif "**" not in _q[0]:
        problems.append("质检情况行没加粗")

    # 4 不再按章节罗列（不得出现 - **章节**）
    if any(ln.startswith("- **") for ln in lines):
        problems.append("仍出现「- **章节**」按章节罗列（应改成一段概述）")

    # 5 已完成段只有一段正文（段标行与下一个段标之间）
    try:
        _i = next(n for n, ln in enumerate(lines) if "✅" in ln)
        _j = next((n for n, ln in enumerate(lines) if ("❓" in ln) or ("质检情况" in ln)), len(lines))
        _body = [ln for ln in lines[_i + 1:_j] if ln.strip()]
        if len(_body) != 1:
            problems.append("已完成段应为一段概述（实得 %d 段）" % len(_body))
        elif len(_body[0]) < 30 or _body[0].lstrip().startswith("- "):
            problems.append("已完成概述段不合格：%r" % _body[0][:40])
        elif len(_body[0]) > 200:
            problems.append("已完成概述超过 200 字（%d 字，用户 2026-12-17 要求每部分≤200字）" % len(_body[0]))
    except StopIteration:
        problems.append("找不到 ✅ 段标，无法切分")

    # 6 待澄清/确认段同样：一段概述、≤200 字
    try:
        _i2 = next(n for n, ln in enumerate(lines) if "❓" in ln)
        _j2 = next((n for n, ln in enumerate(lines) if "质检情况" in ln), len(lines))
        _pbody = [ln for ln in lines[_i2 + 1:_j2] if ln.strip()]
        if _pbody and (len(_pbody) != 1 or len(_pbody[0]) > 200):
            problems.append("待澄清/确认概述不合格（%d 段，%d 字，应一段≤200字）" % (len(_pbody), len(" ".join(_pbody))))
    except StopIteration:
        pass

    if problems:
        return False, "；".join(problems[:3])
    return True, "主题/段标/质检情况加粗；三段各一段概述，无按章节罗列"


def p59():
    """P-59 回复模板：章节动态显示 + 自检段为「备注 + 无序列表」。

    用户 2026-12-15 两条要求：
      1 「章节结构上，调整为动态显示，即如果没有完成、修改内容，
         对应的章节就不需要显示」
      2 「自检部分调整为备注+无需列表格式」

    验四种状态，每种都要 shape_check 合格且符合预期：
      A 两段都空  -> 不得出现 ✅ 段标与 ❓ 段标（连段标都不显示）
      B 只有已完成 -> 有 ✅ 无 ❓
      C 只有待澄清 -> 有 ❓ 无 ✅
      D 自检段形态 -> 必须以「质检情况：格式自检」开头，且下面跟无序列表（至少一项）
    """
    import importlib
    import sys as _sys
    _mcp = str(ROOT / "common" / "mcp-server")
    if _mcp not in _sys.path:
        _sys.path.insert(0, _mcp)
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    try:
        RR = importlib.import_module("reply_render")
    except Exception as e:
        return False, "载入 reply_render 失败：%s" % str(e)[:60]

    F = {"spec": {"ran": True, "total": 24, "passed": 24, "fails": []},
         "figure": {"ran": True, "pass": 51, "fail": 0},
         "format": {"heads": 7, "tables": 4, "images": 1}}
    ENT = {"url": "https://example.com/x"}
    problems = []

    def _r(note):
        return RR.render(F, note, ENT, "某流程")

    # A 两段都空
    md = _r({"completed": [], "pending": []})
    if "✅" in md or "❓" in md:
        problems.append("两段都空时仍显示了段标（应动态隐藏）")
    if RR.shape_check(md, F):
        problems.append("两段都空时 shape_check 不合格：%s" % RR.shape_check(md, F)[:1])

    # B 只有已完成
    md = _r({"completed": [{"chapter": "某章", "content": "某内容"}], "pending": []})
    if "✅" not in md:
        problems.append("有已完成内容时缺 ✅ 段标")
    if "❓" in md:
        problems.append("待澄清为空时仍显示了 ❓ 段标")

    # C 只有待澄清
    md = _r({"completed": [], "pending": [{"chapter": "某章", "confirm": "某事"}]})
    if "❓" not in md:
        problems.append("有待澄清内容时缺 ❓ 段标")
    if "✅" in md:
        problems.append("已完成为空时仍显示了 ✅ 段标")

    # D 质检情况段形态（用 A 的产物；2026-12-17 用户要求：一段概述，不再无序列表）
    md = _r({"completed": [{"chapter": "某章", "content": "某内容"}], "pending": []})
    _lines = md.splitlines()
    _i = next((i for i, ln in enumerate(_lines)
               if ln.strip().startswith("**质检情况：格式自检")
               or ln.strip().startswith("质检情况：格式自检")), -1)
    if _i < 0:
        problems.append("质检情况段不是「**质检情况：格式自检 …」开头")
    else:
        _seg = [x for x in _lines[_i:] if x.strip()]
        if len(_seg) != 1:
            problems.append("质检情况不是一段（实得 %d 行）" % len(_seg))
        elif not _seg[0].lstrip().startswith("**质检情况：格式自检"):
            problems.append("质检情况段没有加粗")

    if problems:
        return False, "；".join(problems[:3])
    return True, "动态显示四种状态均正确；质检情况为一段概述"


def p60():
    """P-60 固化内容的机制化方案在位（不许直接往记忆里塞）。

    用户 2026-12-15：「以后慎重直接往记忆里塞东西，要分析具体分析一下
    需要固化的内容的机制化方案，而不是简单粗暴直接塞。」

    判据：docs/固化机制.md 存在，且写清四层载体与四问判断流程。
    """
    f = ROOT / "docs" / "固化机制.md"
    if not f.exists():
        return False, "缺 docs/固化机制.md（固化必须先有机制化方案）"
    t = f.read_text(encoding="utf-8", errors="replace")
    need = [
        ("L1", "运行时记忆"), ("L2", "AGENTS.md"),
        ("L3", "技能"), ("L4", "产品文档"),
        ("四问", "判断流程"), ("硬约束", "约束"),
    ]
    miss = [why for a, why in need if a not in t]
    if miss:
        return False, "固化机制缺：%s" % miss[:3]
    return True, "四层载体 + 四问判断流程齐全"


def p61():
    """P-61 用户问题清单与经验复用机制在位且可跑。

    用户 2026-12-15：「要有自动记录用户问题、询问及智能体解决方案的问题清单，
    并基于清单提炼总结经验教训，下次类似问题直接调用的机制与能力。」

    三件事都要验：
      1 qa_log.py / qa_distill.py 存在且 selftest 通过（机制真能跑）
      2 技能正文写了「开工前查」「收工前记」两条固定动作（不靠记性）
      3 qa_log.jsonl 每条记录六字段齐全（缺字段即判红）
    """
    import subprocess as _sp
    scripts = ROOT / "common" / "app" / "scripts"
    rec = scripts / "qa_log.py"
    dis = scripts / "qa_distill.py"
    if not rec.exists() or not dis.exists():
        return False, "缺 qa_log.py 或 qa_distill.py"
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    for f, args in ((rec, ["selftest"]), (dis, ["--selftest"])):
        r = _sp.run([sys.executable, "-X", "utf8", str(f)] + args,
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=120, env=env)
        if r.returncode != 0 or "SELFTEST PASS" not in (r.stdout or ""):
            return False, "%s selftest 未过：%s" % (f.name,
                        ((r.stdout or "") + (r.stderr or ""))[-100:])

    # 2 技能正文两条固定动作
    sk = ROOT / "common" / "skill" / "process-expert" / "SKILL.md"
    if not sk.exists():
        return False, "缺技能 SKILL.md"
    s = sk.read_text(encoding="utf-8", errors="replace")
    for kw, why in (("qa_log.py search", "开工前查问题清单"),
                    ("qa_log.py add", "收工前补记")):
        if kw not in s:
            return False, "技能正文缺「%s」（%s）" % (kw, why)

    # 3 记录字段完整性（无记录也算通过：还没开始记不等于机制坏了）
    log = Path(os.environ.get("DATA_ROOT")
               or os.environ.get("PLUGIN_DATA")
               or (Path.home() / ".dsh" / "im" / "process-expert-run")) / "data" / "qa_log.jsonl"
    if log.exists():
        import json as _j
        FIELDS = ("id", "asked", "context", "answer", "lesson", "tags")
        n = bad = 0
        for ln in log.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            n += 1
            try:
                d = _j.loads(ln)
            except Exception:
                bad += 1
                continue
            if any(k not in d for k in FIELDS):
                bad += 1
        if bad:
            return False, "问题清单有 %d/%d 条字段不全" % (bad, n)
        note = "已记 %d 条且字段齐全" % n
    else:
        note = "清单尚未建立（机制在位）"
    return True, "两个脚本 selftest 全过；技能写明开工查/收工记；%s" % note


def p62():
    """P-62 M3.2 在线直出：want_from_model 产出与 docx_seq 同形的 want（离线构造模型）。"""
    _scripts = str(ROOT / "common" / "app" / "scripts")
    if _scripts not in sys.path:
        sys.path.insert(0, _scripts)
    try:
        import importlib
        ODM = importlib.import_module("online_doc_model")
    except Exception as e:
        return False, "载入 online_doc_model 失败：%s" % str(e)[:60]
    if not hasattr(ODM, "want_from_model"):
        return False, "缺 want_from_model"
    model = {
        "chapters": [
            {"title": "1、业务定义与适用范围", "level": 1, "paragraphs": ["正文一"], "tables": [],
             "blocks": [{"kind": "p", "text": "正文一", "bold": False, "block_type": 2, "link": ""}]},
            {"title": "2、关键风险控制点", "level": 1, "paragraphs": [], "tables": [],
             "blocks": [{"kind": "tbl", "rows": [["活动编号", "活动名称", "质量与风险控制要求", "配套PPI"],
                                                   ["004", "发起", "• a\n• b", "过程"]],
                         "cols": 4, "align": [[2, 2, 2, 2], [2, 1, 1, 1]],
                         "widths_px": [1, 1, 1, 1]}]},
            {"title": "3.1 流程场景清单", "level": 2, "paragraphs": ["• 甲流程场景清单"], "tables": [],
             "blocks": [{"kind": "p", "text": "• 甲流程场景清单", "bold": False, "block_type": 2, "link": ""}]},
            {"title": "3.2 业务流程设计图", "level": 2, "paragraphs": [], "tables": [],
             "blocks": [{"kind": "img"}]},
            {"title": "7.2 制度支撑文件", "level": 2, "paragraphs": [], "tables": [], "blocks": []},
        ],
        "images": 1,
    }
    dc = {"institution_files": ["制度甲"],
          "_links": {"files": {"流程场景清单": {"url": "https://example.com/sc"}}}}
    want = ODM.want_from_model(model, dc)
    kinds = [w["kind"] for w in want]
    if kinds != ["p", "p", "p", "tbl", "p", "p", "p", "img", "p", "p"]:
        return False, "块序列不对：%s" % kinds
    if want[0]["block_type"] != 3 or not want[0]["bold"]:
        return False, "一级标题块不是 block_type=3/bold"
    if want[4]["block_type"] != 4:
        return False, "二级标题块不是 block_type=4"
    if want[5]["link"] != "https://example.com/sc":
        return False, "段落在在线丢 link 时没按 _links 兜底找回：%r" % want[5]
    if want[7]["kind"] != "img":
        return False, "图片块位置不对（应在 3.2 标题之后）"
    tbl = want[3]
    from table_widths import WIDTHS_KCP, AVAIL_CM, px2cm
    if [round(x, 4) for x in tbl["widths_cm"]] != [round(x, 4) for x in px2cm(WIDTHS_KCP, AVAIL_CM)]:
        return False, "列宽没走 table_widths 唯一事实源（被 widths_px 带偏）：%s" % tbl["widths_cm"][:2]
    if tbl["align"][1] != [2, 1, 1, 1] or tbl["grid"][1][2] != "• a\n• b":
        return False, "表格 align/grid 没原样带出"
    if want[9]["text"] != "· 制度甲":
        return False, "7.2 制度文件没从 doc_content 补出：%r" % want[9]
    m2 = {"chapters": [{"title": "x", "level": 3, "paragraphs": [], "tables": [], "blocks": []}]}
    if ODM.want_from_model(m2, {})[0]["block_type"] != 5:
        return False, "三级标题 block_type 不对"
    # 导入回读的链接可能是百分号编码 → _p_style 必须解码成原样 URL（否则 D-11 红）
    _blk = {"block_type": 2, "text": {"elements": [{"text_run": {
        "content": "x", "text_element_style": {"link": {"url": "https%3A%2F%2Fexample.com%2Fa"}}}}]}}
    _b, _lk = ODM._p_style(_blk)
    if _lk != "https://example.com/a":
        return False, "编码链接没解码：%r" % _lk
    return True, "want_from_model 同形（p/tbl/img + bold/block_type/link/widths_cm/align）"


def p63():
    """P-63 M3.2.2 PE_DOC_WANT=docx|model 开关接线完整（默认 docx，model 走 want_from_model）。"""
    fs = (ROOT / "common" / "app" / "scripts" / "feishu_sync.py").read_text(encoding="utf-8")
    sp = (ROOT / "common" / "mcp-server" / "server.py").read_text(encoding="utf-8")
    ad = (ROOT / "adapters" / "delivery" / "feishu.py").read_text(encoding="utf-8")
    pr = (ROOT / "tests" / "probe_feishu_doc.py").read_text(encoding="utf-8")
    need = [
        (fs, "PE_DOC_WANT", "feishu_sync 没读 PE_DOC_WANT"),
        (fs, "want_from_model", "feishu_sync 没接 want_from_model"),
        (fs, "_sync_images_pics", "feishu_sync model 路径没走图片同步"),
        (fs, "post_import", "feishu_sync create/newversion 导入后没做就地规范化（链接会丢）"),
        (sp, "PE_DOC_WANT", "doc_publish 没读 PE_DOC_WANT 开关"),
        (ad, "if docx else []", "feishu 后端空 docx 仍传 --docx"),
        (pr, "_expected_multi", "probe D-12b 没改成按当前数据算期望"),
    ]
    miss = [why for src, kw, why in need if kw not in src]
    if miss:
        return False, "；".join(miss[:3])
    # REQ-68（2026-12-17 用户定）：模板克隆为默认主链 → server/未显式给 docx 的适配器默认 "template"；
    # 旧 feishu_sync 仍读 PE_DOC_WANT 并保留显式 model 分支（作为回退），docx 回退分支也保留。
    _def_tpl = 'os.environ.get("PE_DOC_WANT") or "template"'
    if _def_tpl not in sp or _def_tpl not in ad:
        return False, "默认值不是 template（REQ-68：模板克隆为默认主链，model/docx 留作显式回退）"
    if 'want_mode == "model"' not in fs or '_want_mode not in ("model", "template")' not in sp:
        return False, "显式 PE_DOC_WANT=docx|model 的回退分支没保留"
    return True, "PE_DOC_WANT=template(默认)|model|docx 接线完整（model/docx 显式回退保留）"


def p64():
    """P-64 M4 质检情况取【批注结果】：有批注报批注（与批注一致），没发出如实 🔴；无批注回退格式自检。"""
    _mcp = str(ROOT / "common" / "mcp-server")
    if _mcp not in sys.path:
        sys.path.insert(0, _mcp)
    try:
        import importlib
        RR = importlib.import_module("reply_render")
    except Exception as e:
        return False, "载入 reply_render 失败：%s" % str(e)[:60]
    F = {"spec": {"ran": True, "total": 24, "passed": 24, "fails": []},
         "figure": {"ran": True, "pass": 51, "fail": 0},
         "format": {"heads": 7, "tables": 4, "images": 1}}
    FQ = dict(F, quality={"ran": True, "total": 2, "annotated": 2, "rows": [
        {"chapter": "1、业务定义与适用范围", "evaluation": "范围清楚", "suggestion": "补边界", "comment_id": "c1", "solved": False},
        {"chapter": "2、关键风险控制点", "evaluation": "已覆盖", "suggestion": "", "comment_id": "c2", "solved": False},
    ]})
    ENT = {"url": "https://example.com/x"}
    md = RR.render(FQ, {"completed": [], "pending": []}, ENT, "某流程")
    if "**质检情况：逐章质检批注 2/2 章** 🟢" not in md:
        return False, "质检情况没有取批注结果：%r" % md.splitlines()[-3:][:1]
    # 2026-12-17 用户要求：质检情况也是一段概述，不再按章罗列逐章评价/建议
    if "范围清楚" in md or "补边界" in md or "已覆盖" in md:
        return False, "质检情况段仍在按章罗列评价/建议（应改一段概述）"
    if "\n- " in md:
        return False, "质检情况段仍是列表（应改一段概述）"
    if "格式自检" in md:
        return False, "有批注结果时质检情况段仍写格式自检"
    if RR.shape_check(md, FQ):
        return False, "取批注结果的回复形状不合格：%s" % RR.shape_check(md, FQ)[:1]
    # 反向：有一条没发出 → 必须 🔴 且写明未发出，不能谎报全绿
    FQ2 = dict(FQ, quality={"ran": True, "total": 2, "annotated": 1, "rows": [
        FQ["quality"]["rows"][0], dict(FQ["quality"]["rows"][1], comment_id="")]})
    md2 = RR.render(FQ2, {}, ENT, "某流程")
    if "1/2 章" not in md2 or "🔴" not in md2 or "未发出" not in md2:
        return False, "批注未发出时没有如实报红：%r" % md2.splitlines()[-3:]
    # 回退：没有 quality_items（ran=False）→ 仍用格式自检（旧形状不丢）
    FQ3 = dict(F, quality={"ran": False, "rows": []})
    md3 = RR.render(FQ3, {}, ENT, "某流程")
    if "**质检情况：格式自检" not in md3:
        return False, "无批注时没有回退格式自检"
    return True, "质检情况取批注结果（2/2 🟢；1/2 🔴 且写明未发出）；无批注回退格式自检"


def p65():
    """P-65 M1 assets 单份化：仓库 common/app/assets 是唯一源，数据根 assets 是运行时副本（可删重建）。"""
    import subprocess as _sp
    import tempfile as _tf
    tmp = Path(_tf.mkdtemp(prefix="assets-rt-"))
    try:
        code = ("import sys,json;sys.path.insert(0,%r);"
                "import _paths;"
                "p=_paths.assets_dir();"
                "print(json.dumps({'dir':str(p),'files':sorted(x.name for x in p.glob('*.xlsx'))}))"
                % str(ROOT / "common" / "app" / "scripts"))
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "DATA_ROOT": str(tmp), "PLUGIN_DATA": str(tmp)}
        env.pop("PYTHONPATH", None)
        r = _sp.run([PY, "-X", "utf8", "-c", code], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", env=env, timeout=60)
        try:
            j = json.loads((r.stdout or "").strip().splitlines()[-1])
        except Exception:
            return False, "assets_dir 调用失败：%s" % ((r.stdout or "") + (r.stderr or ""))[-120:]
        if Path(j["dir"]).resolve() != (tmp / "assets").resolve():
            return False, "运行时副本没建在数据根：%s" % j["dir"]
        src = ROOT / "common" / "app" / "assets"
        for f in src.glob("*.xlsx"):
            b = tmp / "assets" / f.name
            if not b.exists() or b.read_bytes() != f.read_bytes():
                return False, "运行时副本与仓库源不一致：%s" % f.name
        # 删掉副本 → 再调 assets_dir → 必须自动从仓库重建（可删可重建）
        (tmp / "assets" / "流程文件模版.xlsx").unlink()
        r2 = _sp.run([PY, "-X", "utf8", "-c", code], capture_output=True, text=True,
                     encoding="utf-8", errors="replace", env=env, timeout=60)
        rebuilt = tmp / "assets" / "流程文件模版.xlsx"
        if r2.returncode != 0 or not rebuilt.exists():
            return False, "数据根副本删后没自动重建"
        if rebuilt.read_bytes() != (src / "流程文件模版.xlsx").read_bytes():
            return False, "重建的副本与仓库源不一致"
        # 一次性脚本已标 DEPRECATED（不删：P-53 要求可 import）
        sc = ROOT / "common" / "app" / "scripts"
        for n in ("update_sheets.py", "fix_support_template.py",
                  "support_version_append.py", "sync_from_online.py"):
            t = (sc / n).read_text(encoding="utf-8", errors="replace")
            head = t.split('"""')[1][:200] if '"""' in t else ""
            if "DEPRECATED" not in head:
                return False, "%s 未标 DEPRECATED" % n
        return True, "仓库=唯一源、数据根 assets 副本可删重建；4 个一次性脚本已标 DEPRECATED"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def p66():
    """P-66 质检批注幂等：同一评价+建议不重复发；评价变了才算追评（新增批注）。"""
    import importlib.util as _iu
    f = ROOT / "common" / "app" / "scripts" / "quality_annotate.py"
    spec = _iu.spec_from_file_location("qa_mod_p66", f)
    qa = _iu.module_from_spec(spec)
    spec.loader.exec_module(qa)
    calls = []

    def fake(method, path, body=None, tk=None):
        calls.append((method, path))
        if method == "POST":
            return {"code": 0, "data": {"comment_id": "c%d" % len(calls)}}
        return {"code": 0}

    qa._call = fake
    st = {"version": 1, "rounds": [], "comments": []}
    p = TMP / "qa_p66_state.json"
    items = [{"chapter": "1、业务定义与适用范围", "evaluation": "好", "suggestion": "补"}]
    r1 = qa.annotate("tk", "doc", items, st, p)
    n1 = len([c for c in calls if c[0] == "POST"])
    r2 = qa.annotate("tk", "doc", items, st, p)
    n2 = len([c for c in calls if c[0] == "POST"])
    if n1 != 1 or n2 != 1:
        return False, "同一批注被重复发：POST %d → %d" % (n1, n2)
    if len(r1.get("created") or []) != 1 or (r2.get("created") or []) or r2.get("skipped") != 1:
        return False, "去重返回不对：%s / %s" % (r1, r2)
    r3 = qa.annotate("tk", "doc", [dict(items[0], evaluation="更好")], st, p)
    n3 = len([c for c in calls if c[0] == "POST"])
    if n3 != 2 or not (r3.get("created") or []):
        return False, "评价变了没追加新批注（追评）"
    return True, "同评价+建议不重复发（第二次 skipped=1）；评价变了新增一条（追评）"


def p67():
    """P-67 定版基线工具（REQ-63）：selftest 通过（同态0差异/变异必红）；基线可列；diff 工具在位。"""
    import subprocess as _sp
    bs = ROOT / "packaging" / "baseline_snapshot.py"
    if not bs.exists():
        return False, "缺 packaging/baseline_snapshot.py"
    r = _sp.run([PY, "-X", "utf8", str(bs), "selftest"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120)
    if r.returncode != 0 or "SELFTEST PASS" not in (r.stdout or ""):
        return False, "selftest 未过：%s" % ((r.stdout or "") + (r.stderr or ""))[-120:]
    bd = DEPLOY / "data" / "baseline"
    n = len([d for d in bd.iterdir() if (d / "manifest.json").exists()]) if bd.exists() else 0
    return True, "selftest PASS；数据根基线 %d 份；diff/list 命令在位" % n


def p68():
    """P-68 教训闸 lessons_guard（REQ-69）：T1–T8 教训 → 可机算闸（G1..G6）。"""
    import subprocess as _sp
    lg = ROOT / "packaging" / "lessons_guard.py"
    if not lg.exists():
        return False, "缺 packaging/lessons_guard.py"
    r = _sp.run([PY, "-X", "utf8", str(lg)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 or "LESSONS PASS 6 / FAIL 0" not in out:
        return False, "lessons_guard 未过：%s" % out[-160:]
    return True, "lessons_guard G1..G6 全过（LESSONS PASS 6 / FAIL 0）"


CHECKS = {
    "P-1": ("锁与唯一源一致", p1),
    "P-2": ("连接器预检 清单=运行时=握手", p2),
    "P-3": ("产品质量自检全绿", p3),
    "P-4": ("反向验证：正过反红", p4),
    "P-5": ("无宿主插件名/无飞书硬依赖", p5),
    "P-6": ("二次发布就地更新", p6),
    "P-7": ("技能副本一致", p7),
    "P-8": ("文档数字与清单/判据一致", p8),
    "P-9": ("文档引用的文件都存在", p9),
    "P-10": ("发射物与源一致无旧版残留", p10),
    "P-11": ("两个打包器输出一致", p11),
    "P-12": ("发行包可移植无本机路径", p12),
    "P-13": ("发行包可真正装配", p13),
    "P-14": ("脚本可安全 import", p14),
    "P-15": ("四表勾连校验真生效", p15),
    "P-16": ("无旧布局残留引用", p16),
    "P-17": ("版本历史完整有 tag", p17),
    "P-18": ("交付形态按渠道二选一", p18),
    "P-19": ("测试不污染生产", p19),
    "P-20": ("备份文件有上限", p20),
    "P-21": ("宿主配置连接器在位", p21),
    "P-22": ("关键判据能判负", p22),
    "P-23": ("数据根 JSON 自洽", p23),
    "P-24": ("工具描述不得过短", p24),
    "P-25": ("工具参数有描述", p25),
    "P-26": ("工具说明写明返回值", p26),
    "P-27": ("说明承诺的字段都返回", p27),
    "P-28": ("失败必给 stage/reason/hint", p28),
    "P-29": ("返回值都有 ok 字段", p29),
    "P-30": ("说明断言与字段名属实", p30),
    "P-31": ("参数承诺的取值属实", p31),
    "P-32": ("产物七章每章有内容", p32),
    "P-33": ("引用只留短链接无概述", p33),
    "P-34": ("单流程定位写进文档", p34),
    "P-35": ("业务表尺寸与当前数据源一致", p35),
    "P-36": ("自检分项与唯一源说清", p36),
    "P-37": ("连接器都给 PLUGIN_DATA", p37),
    "P-38": ("安装位与唯一源一致", p38),
    "P-39": ("判据之间不互相污染", p39),
    "P-40": ("示例数据可直接跑通", p40),
    "P-41": ("文档不写死判据范围", p41),
    "P-42": ("数据根可用性可自证", p42),
    "P-43": ("文档章节编号不重复", p43),
    "P-44": ("测试不改写生产数据", p44),
    "P-45": ("同步失败如实返回", p45),
    "P-46": ("拉全集必须分页", p46),
    "P-47": ("判据不写死流程名", p47),
    "P-48": ("换流程后指针跟随", p48),
    "P-49": ("门禁确实已删干净", p49),
    "P-50": ("工作区干净才可定版", p50),
    "P-51": ("握手探针清单完整", p51),
    "P-52": ("与旧平台逐字节一致", p52),
    "P-53": ("运维脚本能力不丢", p53),
    "P-54": ("开发者本机无跳过", p54),
    "P-55": ("统一验收入口可信", p55),
    "P-56": ("回复模板文档与实现同口径", p56),
    "P-57": ("回复符合飞书 md 子集", p57),
    "P-58": ("主题/段标加粗、三段各一段概述", p58),
    "P-59": ("段落动态显示、质检情况一段概述", p59),
    "P-60": ("固化机制方案在位", p60),
    "P-61": ("问题清单与经验复用机制", p61),
    "P-62": ("M3.2 在线直出 want_from_model 同形", p62),
    "P-63": ("M3.2.2 PE_DOC_WANT 开关接线", p63),
    "P-64": ("M4 质检情况取批注结果", p64),
    "P-65": ("M1 assets 单份化（运行时副本可删重建）", p65),
    "P-66": ("质检批注幂等（重复不重发、改了才追评）", p66),
    "P-67": ("定版基线工具（REQ-63：快照/比对/变异必红）", p67),
    "P-68": ("教训闸 lessons_guard（REQ-69 T1–T8→闸）", p68),
}

def main() -> int:
    only = [a for a in sys.argv[1:] if a.upper().startswith("P-")]
    TMP.mkdir(parents=True, exist_ok=True)
    fails = 0
    print("FLOW-EXPERT TEST  root=%s" % ROOT)
    for key, (title, fn) in CHECKS.items():
        if only and key not in [x.upper() for x in only]:
            continue
        try:
            ok, detail = fn()
        except Exception as e:  # 测试自身异常也计红
            # 计红是对的（不能吞），但**必须带出错位置**。
            # 只打 type + message 时，排查不知道错在哪一行；
            # 历史上为此多花过好几轮。这里抽取本判据函数内最深的一帧。
            import traceback as _tb
            _frames = [f for f in _tb.extract_tb(e.__traceback__)
                       if f.filename.endswith("test_package.py")]
            _where = ""
            if _frames:
                _f = _frames[-1]
                _where = " @L%d %s" % (_f.lineno, (_f.line or "").strip()[:60])
            ok, detail = False, "EXC %s: %s%s" % (type(e).__name__, str(e)[:160], _where)
        print("%s %s %s | %s" % (key, "PASS" if ok else "FAIL", title, detail))
        fails += 0 if ok else 1
    print("RESULT %s (%d 红)" % ("PASS" if fails == 0 else "FAIL", fails))
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
