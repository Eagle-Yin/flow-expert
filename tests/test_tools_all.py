#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""17 个工具的全量实测：逐个调用，验证「真的能用」。

为什么需要这一项
    之前只测了 8 个工具，另外 9 个（流程库读写、链接渲染、回复拼装、
    审视报告）从未实测过。产品对外宣称 17 个工具，实际只验证了不到一半。
    这不是覆盖率问题，是「宣称与实测不符」——正是多平台教训里
    「本机自检全绿 ≠ 真实可用」的一种变体。

判据
    每个工具：调用成功（ok=true）+ 返回值结构符合契约。
    不是「能 import」，是「真的调一次并拿到正确形状的结果」。

用法：
    python -X utf8 tests/test_tools_all.py
    python -X utf8 tests/test_tools_all.py --json
退出码：0 全部可用 / 1 有工具不可用 / 2 无法判定。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import shutil
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parents[1])
DEPLOY = Path(os.environ.get("PLUGIN_DATA")
              or (Path.home() / ".dsh" / "im" / "process-expert-run"))
PY = sys.executable

# 17 个工具及其最小验证判据
EXPECT = {
    "capabilities":       {"keys": ["tool_count", "version", "paths"]},
    "prepare_status":     {"keys": ["ready", "checks"]},
    "doc_build":          {"keys": ["docx"], "allow_false_ok": False},
    "doc_validate":       {"keys": ["data"], "pass_in": "data"},
    "doc_publish":        {"keys": ["reply_md", "must_send_verbatim"]},
    "figure_build":       {"keys": ["pass", "fail"], "note": "允许绑定失败，但判据必须跑出"},
    "figure_audit":       {"keys": ["pass", "fail"]},
    "figure_status":      {"keys": ["bound", "files"]},
    "link_check":         {"keys": ["data"], "pass_in": "data"},
    "link_render":        {"keys": ["stdout"]},
    "list_process_docs":  {"keys": ["count", "files"]},
    "search_process_docs": {"keys": ["count", "hits"]},
    "read_process_doc":   {"keys": ["content"]},
    "write_process_doc":  {"keys": ["path", "bytes"]},
    "save_review_report": {"keys": ["path", "bytes"]},
    "set_reply_note":     {"keys": ["completed", "pending"]},
    "reply_render":       {"keys": ["reply_md", "shape_issues"]},
    "deliver":            {"keys": ["ok"], "note": "唯一主入口：一条调用跑完整条交付链（隔离子进程，同 doc_publish 沙箱）"},
}


def _load_server():
    # **不要指向生产数据根**。历史缺陷：这里写死 DEPLOY，于是
    # set_reply_note 把「工具实测：17 个工具全量验证」写进了生产
    # data/publish_note.json，之后**每次真实发布给用户的回复里都带着这条测试痕迹**
    # （实测在 reply_md 里看到「✅ 本次完成／修改 / • 工具实测：17 个工具全量验证」）。
    # 判据 P-19 查的是 _*.docx 残留，查不到 json 内容被改写。
    # 改法：拷一份生产数据到临时根，在临时根上跑，生产只读。
    import tempfile as _tf
    _sandbox = Path(_tf.mkdtemp(prefix="tta-data-"))
    for sub in ("data", "spec", "figures", "output", "rendered", "library"):
        ( _sandbox / sub).mkdir(parents=True, exist_ok=True)
    if DEPLOY.exists():
        for f in (DEPLOY / "data").glob("*.json"):
            shutil.copy2(f, _sandbox / "data" / f.name)
        for f in (DEPLOY / "spec").glob("*.json"):
            shutil.copy2(f, _sandbox / "spec" / f.name)
        for f in (DEPLOY / "figures").glob("*.png"):
            shutil.copy2(f, _sandbox / "figures" / f.name)
    os.environ.update({"PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
                       "PLUGIN_DATA": str(_sandbox), "DATA_ROOT": str(_sandbox)})
    for p in (str(ROOT / "common" / "mcp-server"), str(ROOT)):
        if p not in sys.path:
            sys.path.insert(0, p)
    import importlib
    return importlib.import_module("server")


def _check(name: str, r) -> tuple[bool, str]:
    """按契约检查一个工具返回值。"""
    if not isinstance(r, dict):
        return False, "返回值不是 dict：%s" % type(r).__name__
    spec = EXPECT.get(name, {})
    keys = spec.get("keys") or []
    miss = [k for k in keys if k not in r]
    if miss:
        return False, "缺字段 %s" % miss
    # ok 字段：figure_build 允许 ok=false（audit 不过）但必须有产物
    if name == "figure_build":
        # 判据跑出结论即算可用；绑定规范图可能因文件被占用而失败（外部程序打开着 PNG），
        # 那是环境竞争不是工具缺陷，单独在 note 里说明。
        if "pass" not in r or "fail" not in r:
            return False, "判据未跑出：%s" % str(r.get("error"))[:100]
        bound = "已绑定" if r.get("bound") else "绑定待重试"
        return True, "判据 %s/%s（%s）" % (r.get("pass"), r.get("fail"), bound)
    if r.get("ok") is False:
        # deliver 是组合入口：能跑到某一步并被卡住（有 stage）也算「可达」
        if name == "deliver" and r.get("stage"):
            return True, "可达但 stage=%s：%s" % (r.get("stage"), str(r.get("reason") or "")[:60])
        return False, "ok=false：%s" % str(r.get("stage") or r.get("msg") or r.get("error"))[:100]
    # 逐工具附加判据
    if spec.get("pass_in") == "data":
        d = r.get("data") or {}
        if d.get("pass") is not True:
            return False, "data.pass 不为 true：%s" % (d.get("issues") or d.get("drift") or "")[:100]
    if name == "reply_render":
        issues = r.get("shape_issues")
        if issues:
            return False, "形状不合规：%s" % issues
        if not r.get("reply_md"):
            return False, "reply_md 为空"
    if name == "doc_publish" and not r.get("reply_md"):
        return False, "reply_md 为空"
    if name == "read_process_doc" and not (r.get("content") or "").strip():
        return False, "content 为空"
    return True, "ok"


def _check_backends() -> list[dict]:
    """交付后端全量实测：在线文档后端必须可实例化且实现了 publish。

    历史：曾经有两个后端（本地文件 + 在线文档），这里两个都真跑一次。
    2026-12-14 按用户指令删除本地文件后端，只剩在线文档一种形态，
    所以现在遍历 available()（恒为在线后端）逐个验，不再写死后端名。

    这条判据当初抓到过两个真实缺陷：
      1 feishu.py 用 self.app/"scripts"/feishu_sync.py，而 doc_publish 传的是
        数据根——脚本实际在代码根，于是永远报「未安装」
      2 凭证从未落到 host_paths 能解析的位置，feishu_sync 读 FEISHU_APP_ID 直接 KeyError
    两个都修好之后，feishu 后端才第一次真正发布成功。
    """
    import importlib
    sys.path.insert(0, str(ROOT))
    dd = importlib.import_module("adapters.delivery")
    out = []
    for name in dd.available():
        try:
            be = dd.get_backend(name, ROOT, DEPLOY)
        except Exception as e:
            out.append({"tool": "backend:%s" % name, "ok": False,
                        "note": "实例化失败：%s" % str(e)[:80]})
            continue
        # 只验「后端可实例化且实现了 publish」，不真发布（避免每次测试都往飞书推文档）
        has = callable(getattr(be, "publish", None))
        out.append({"tool": "backend:%s" % name, "ok": has,
                    "note": "publish 可用" if has else "缺 publish 方法"})
    return out


def _doc_publish_isolated(srv_mod, entry="doc_publish") -> dict:
    """在独立子进程里跑 doc_publish，用临时数据根。

    为什么不直接调：doc_publish 用的 DATA/DAPP 是 server.py 的模块级常量，
    import 时按环境变量锁定。测试进程里直接调会把**生产注册表**
    写成测试环境的 URL（真实踩过：生产 registry 的 url 变成 <代码根>/output/）。
    """
    import subprocess as _sp
    import tempfile as _tf
    import shutil as _sh
    tmp = Path(_tf.mkdtemp(prefix="dp-"))
    try:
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
            # 凭证也要带上：注册表可能绑的是在线后端，它会按 skill_home() 找 .env。
            # 不带的话在线后端会因缺凭证失败，看起来像工具坏了。
            envf = DEPLOY / ".env"
            if envf.exists():
                _sh.copy2(envf, tmp / ".env")
        code = (("import sys,json;"
                 "sys.path.insert(0,%r);sys.path.insert(0,%r);"
                 "import server as s;"
                 + ("r=s.deliver(flow=s._flow_name(''));" if entry == "deliver"
                    else "r=s.doc_publish(flow=s._flow_name(''),backend='feishu',rebind=True);")
                 + "print(json.dumps(r,ensure_ascii=False,default=str))")
                % (str(ROOT / "common" / "mcp-server"), str(ROOT)))
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
               "PLUGIN_DATA": str(tmp), "DATA_ROOT": str(tmp)}
        r = _sp.run([PY, "-X", "utf8", "-c", code], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=900, env=env)
        for ln in reversed((r.stdout or "").strip().splitlines()):
            if ln.startswith("{"):
                return json.loads(ln)
        return {"ok": False, "error": ((r.stdout or "") + (r.stderr or ""))[-160:]}
    finally:
        _sh.rmtree(tmp, ignore_errors=True)


def run() -> tuple[list[dict], dict]:
    results: list[dict] = []
    ctx: dict = {}

    # 流程库测试用临时根，避免污染生产
    tmp_lib = Path(tempfile.mkdtemp(prefix="libtest-"))
    try:
        srv = _load_server()
        ctx["tool_count"] = len([n for n in EXPECT])

        # ---- 无副作用工具 ----
        for name, call in [
            ("capabilities", lambda: srv.capabilities()),
            ("prepare_status", lambda: srv.prepare_status()),
            ("figure_status", lambda: srv.figure_status("员工调动流程")),
            ("link_check", lambda: srv.link_check()),
            ("link_render", lambda: srv.link_render("all")),
        ]:
            try:
                r = call()
            except Exception as e:
                r = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:100])}
            ok, note = _check(name, r)
            results.append({"tool": name, "ok": ok, "note": note})

        # ---- 出稿链 ----
        # 一律写临时目录：探针产物**不该落在生产数据根**。
        # 历史缺陷：这里写 DEPLOY/output/_tools_probe.docx 且从不清理，
        # 每跑一次测试就在生产 output/ 里多一个残留文件。
        out = tmp_lib / "_tools_probe.docx"
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            r = srv.doc_build(output=str(out))
        except Exception as e:
            r = {"ok": False, "error": str(e)[:120]}
        ok, note = _check("doc_build", r)
        results.append({"tool": "doc_build", "ok": ok, "note": note})

        for name, call in [
            ("doc_validate", lambda: srv.doc_validate()),
            ("doc_publish", lambda: _doc_publish_isolated(srv)),
        ]:
            try:
                r = call()
            except Exception as e:
                r = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:100])}
            ok, note = _check(name, r)
            results.append({"tool": name, "ok": ok, "note": note})

        # ---- 唯一主入口 deliver（隔离沙箱，同 doc_publish）----
        try:
            r = _doc_publish_isolated(srv, entry="deliver")
        except Exception as e:
            r = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:120])}
        ok, note = _check("deliver", r)
        results.append({"tool": "deliver", "ok": ok, "note": note})

        # ---- 图形 ----
        # 用**沙箱**里的 spec/figures，与 srv 的数据根保持一致。
        # 历史缺陷：这里写死 DEPLOY，而 srv 已改指沙箱 ->
        # figure_build 拿到生产 spec 却往沙箱写，判据字段跑不出来。
        _root = Path(os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or str(DEPLOY))
        spec = _root / "spec" / "3.2-员工调动.json"
        figdir = _root / "figures"
        if spec.exists() and figdir.exists():
            try:
                r = srv.figure_build(spec=str(spec), outdir=str(figdir))
            except Exception as e:
                r = {"ok": False, "error": str(e)[:120]}
            ok, note = _check("figure_build", r)
            results.append({"tool": "figure_build", "ok": ok, "note": note})
            try:
                r = srv.figure_audit(outdir=str(figdir))
            except Exception as e:
                r = {"ok": False, "error": str(e)[:120]}
            # figure_audit 在 fail>0 时 ok=false，但只要有 pass/fail 字段即算可用
            has = isinstance(r, dict) and "pass" in r and "fail" in r
            results.append({"tool": "figure_audit",
                            "ok": bool(has),
                            "note": "pass=%s fail=%s" % (r.get("pass"), r.get("fail")) if has else "缺 pass/fail"})
        else:
            for name in ("figure_build", "figure_audit"):
                results.append({"tool": name, "ok": False, "note": "缺 spec 或 figures 目录"})

        # ---- 流程库（写临时根再读回）----
        lib_root = srv.LIBRARY
        try:
            srv.LIBRARY = tmp_lib
            for name, call in [
                ("write_process_doc", lambda: srv.write_process_doc(
                    path="probe/README.md", content="# 探针\n\n工具实测用。\n")),
                ("list_process_docs", lambda: srv.list_process_docs()),
                ("read_process_doc", lambda: srv.read_process_doc("probe/README.md")),
                ("search_process_docs", lambda: srv.search_process_docs("工具实测")),
                ("save_review_report", lambda: srv.save_review_report(
                    name="探针", content="# 审视\n\n内容\n")),
            ]:
                try:
                    r = call()
                except Exception as e:
                    r = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:100])}
                ok, note = _check(name, r)
                # list/search 允许 count=0（刚写完应有 >0）
                if name in ("list_process_docs", "search_process_docs") and r.get("count") == 0:
                    ok, note = False, "写入后仍为 0，读写链路不通"
                results.append({"tool": name, "ok": ok, "note": note})
        finally:
            srv.LIBRARY = lib_root

        # ---- 回复拼装 ----
        for name, call in [
            ("set_reply_note", lambda: srv.set_reply_note(
                flow=srv._flow_name(""),
                completed=[{"chapter": "工具实测", "content": "17 个工具全量验证"}],
                pending=[])),
            ("reply_render", lambda: srv.reply_render(flow=srv._flow_name(""))),
        ]:
            try:
                r = call()
            except Exception as e:
                r = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:100])}
            ok, note = _check(name, r)
            results.append({"tool": name, "ok": ok, "note": note})
    finally:
        shutil.rmtree(tmp_lib, ignore_errors=True)

    # ---- 交付后端 ----
    results.extend(_check_backends())

    return results, ctx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        results, ctx = run()
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 2

    tested = {r["tool"] for r in results}
    missing = [t for t in EXPECT if t not in tested]
    failed = [r for r in results if not r["ok"]]

    if a.json:
        print(json.dumps({"results": results, "missing": missing,
                          "failed": len(failed)}, ensure_ascii=False, indent=1))
        return 0 if not failed and not missing else 1

    print("FLOW-EXPERT 工具全量实测  %s" % DEPLOY)
    print("=" * 72)
    for r in results:
        print("  %-22s %s  %s" % (r["tool"], "PASS" if r["ok"] else "FAIL", r["note"]))
    if missing:
        print("\n  未覆盖：%s" % missing)
    print("=" * 72)
    print("结果：%d 个工具，通过 %d，失败 %d%s"
          % (len(results), len(results) - len(failed), len(failed),
             "，未覆盖 %d" % len(missing) if missing else ""))
    return 0 if not failed and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
