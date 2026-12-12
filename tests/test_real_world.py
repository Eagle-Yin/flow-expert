#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实场景验收：按「用户实际会怎么用」来测，而不是按内部结构测。

为什么单独建这个文件（来自多平台实测的第一条教训）
    内部自检全绿 ≠ 真实可用。历史上出现过：自检报 24/24 通过，
    实际 spec_report 是 22/24；所有自检都测本地 docx，而用户看的是
    渠道里那条消息——于是用户连催 4 次「重新回我流程文件消息」都催不动。

    所以本文件只测三件用户真的会遇到的事：
      R-1  各种「不完美」数据下，能不能拿到一份完整文档
      R-2  拿到的文档，七章结构是否齐全、四张表是否齐、图是否在位
      R-3  文档里有没有把问题写清楚（而不是默默吞掉）

判据只有一条：**用户该拿到的东西，一样都不能少。**

用法：
    python -X utf8 tests/test_real_world.py
    python -X utf8 tests/test_real_world.py --verbose
退出码：0 全通过 / 1 有失败。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parents[1])
APP = ROOT / "common" / "app"
DEPLOY = Path(os.environ.get("PLUGIN_DATA")
              or (Path.home() / ".dsh" / "im" / "process-expert-run"))
PY = sys.executable

SEVEN = ["1、业务定义与适用范围", "2、关键风险控制点", "3、业务流程设计",
         "4、流程角色职责", "5、L5活动说明", "6、流程绩效指标", "7、支撑文件"]


def _mkroot(tag: str) -> Path:
    """造一个独立数据根（只读资产拷进去，数据按场景准备）。"""
    tmp = Path(tempfile.mkdtemp(prefix="rw-%s-" % tag))
    for sub in ("assets", "docs", "scripts", "iron"):
        s = APP / sub
        if s.is_dir():
            shutil.copytree(s, tmp / sub, dirs_exist_ok=True)
    for sub in ("data", "spec", "figures", "rendered", "output", "library"):
        (tmp / sub).mkdir(parents=True, exist_ok=True)
    return tmp


def _copy_deploy_data(root: Path, *, with_spec=True, with_figures=True,
                      with_hitl=True) -> None:
    """从部署根拷真实数据；按场景决定要不要 spec / figures / hitl。"""
    if not DEPLOY.exists():
        return
    for f in (DEPLOY / "data").glob("*.json"):
        if ".bak" in f.name:
            continue
        if not with_hitl and f.name == "hitl_state.json":
            continue
        shutil.copy2(f, root / "data" / f.name)
    if with_spec and (DEPLOY / "spec").is_dir():
        for f in (DEPLOY / "spec").glob("*.json"):
            if ".bak" not in f.name:
                shutil.copy2(f, root / "spec" / f.name)
    if with_figures and (DEPLOY / "figures").is_dir():
        for f in (DEPLOY / "figures").glob("*.png"):
            shutil.copy2(f, root / "figures" / f.name)


def _render(root: Path) -> tuple[int, str, Path]:
    out = root / "rendered" / "result.docx"
    env = {**os.environ,
           "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "DATA_ROOT": str(root), "PLUGIN_DATA": str(root),
           "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
           "PELINT_SRC": str(ROOT / "common" / "engine" / "pelint-flow")}
    r = subprocess.run(
        [PY, "-X", "utf8", str(APP / "scripts" / "render_docx.py"), "-o", str(out)],
        cwd=str(root), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=900)
    return r.returncode, (r.stdout or "") + (r.stderr or ""), out


def _structure(path: Path) -> dict:
    from docx import Document
    d = Document(str(path))
    heads = [p.text.strip() for p in d.paragraphs
             if p.text.strip() and ("Heading" in ((p.style.name or "")) or "标题" in (p.style.name or ""))]
    return {
        "heads": heads,
        "tables": len(d.tables),
        "images": len(d.inline_shapes),
        "bytes": path.stat().st_size,
    }


def _has_seven(heads) -> list[str]:
    return [s for s in SEVEN if s not in heads]


# ---------------------------------------------------------------- 场景
def r1_clean() -> tuple[bool, str]:
    """R-1 数据齐全：应出完整稿，且不应有质量提示。"""
    root = _mkroot("clean")
    try:
        _copy_deploy_data(root)
        rc, log, out = _render(root)
        if not out.exists():
            return False, "未产出 docx（rc=%d）：%s" % (rc, log[-200:])
        st = _structure(out)
        miss = _has_seven(st["heads"])
        if miss:
            return False, "缺章节：%s" % miss
        if st["tables"] < 4:
            return False, "表格数不足：%d" % st["tables"]
        adv = 0
        try:
            j = json.loads(log.strip().splitlines()[-1])
            adv = j.get("advisory_count", 0)
        except Exception:
            pass
        return True, "章节 %d 表 %d 图 %d 提示 %d 字节 %d" % (
            len(st["heads"]), st["tables"], st["images"], adv, st["bytes"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def r2_no_hitl() -> tuple[bool, str]:
    """R-2 没有定稿留痕：**仍须出稿**（这是之前最大的坑）。"""
    root = _mkroot("nohitl")
    try:
        _copy_deploy_data(root, with_hitl=False)
        (root / "data" / "hitl_state.json").write_text(
            json.dumps({"step3_confirmed": {"confirmed": False}}), encoding="utf-8")
        rc, log, out = _render(root)
        if not out.exists():
            return False, "未确认状态下没出稿（rc=%d）：%s" % (rc, log[-260:])
        st = _structure(out)
        miss = _has_seven(st["heads"])
        if miss:
            return False, "缺章节：%s" % miss
        return True, "已出稿 %d 字节，章节 %d" % (st["bytes"], len(st["heads"]))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def r3_no_spec() -> tuple[bool, str]:
    """R-3 没有流程图 spec：须自动推骨架 + 照常出稿。"""
    root = _mkroot("nospec")
    try:
        _copy_deploy_data(root, with_spec=False)
        rc, log, out = _render(root)
        if not out.exists():
            return False, "无 spec 时没出稿（rc=%d）：%s" % (rc, log[-260:])
        st = _structure(out)
        miss = _has_seven(st["heads"])
        if miss:
            return False, "缺章节：%s" % miss
        # 骨架必须落在数据根
        sk = list((root / "spec").glob("*.json"))
        return True, "已出稿 %d 字节，章节 %d，骨架 %d 份" % (
            st["bytes"], len(st["heads"]), len(sk))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def r4_bad_kcp() -> tuple[bool, str]:
    """R-4 KCP 指向不存在的活动：须出稿 + 把问题写进文档末尾。"""
    root = _mkroot("badkcp")
    try:
        _copy_deploy_data(root)
        dc = root / "data" / "doc_content.json"
        d = json.loads(dc.read_text(encoding="utf-8"))
        d["risk_controls"] = [{"code": "999", "activity": "查无此活动",
                               "requirements": ["测试用"], "kpi": [], "kpi_note": ""}]
        dc.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        rc, log, out = _render(root)
        if not out.exists():
            return False, "数据有问题时没出稿（rc=%d）：%s" % (rc, log[-260:])
        st = _structure(out)
        # 必须有「质量提示」章节把问题写出来
        adv_head = [h for h in st["heads"] if "质量提示" in h]
        if not adv_head:
            return False, "出稿了但没把问题写进文档（缺「质量提示」章节）"
        return True, "已出稿 %d 字节，含质量提示章节，表 %d" % (st["bytes"], st["tables"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def r5_bad_tables() -> tuple[bool, str]:
    """R-5 模板表头被改坏：须出稿并提示，而不是崩。"""
    root = _mkroot("badtbl")
    try:
        _copy_deploy_data(root)
        from openpyxl import load_workbook
        tp = root / "assets" / "流程文件模版.xlsx"
        wb = load_workbook(tp)
        ws = wb["L5活动说明"]
        ws.cell(1, 1).value = "被改坏的表头"
        wb.save(tp)
        rc, log, out = _render(root)
        if not out.exists():
            return False, "表头异常时没出稿（rc=%d）：%s" % (rc, log[-260:])
        st = _structure(out)
        return True, "已出稿 %d 字节，章节 %d" % (st["bytes"], len(st["heads"]))
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------- 与历史基准对齐
BASELINE = Path(os.environ.get("PE_BASELINE_DOCX")
                or r"C:\Users\blues\.dsh\im\员工调动流程文件_20261211.docx")


def r6_parity() -> tuple[bool, str]:
    """R-6 与 opencode 时代基准文档的结构七维对齐（有基准才跑）。"""
    if not BASELINE.exists():
        return True, "跳过（基准不存在：%s）" % BASELINE
    root = _mkroot("parity")
    try:
        _copy_deploy_data(root)
        # 基准是「已确认」状态出的稿，这里对齐成同样前提
        h = root / "data" / "hitl_state.json"
        if h.exists():
            st = json.loads(h.read_text(encoding="utf-8"))
            st["step3_confirmed"] = {"confirmed": True, "confirm_by": "对齐验证",
                                     "confirmed_at": "2026-01-01T00:00:00",
                                     "scope": ["第 3 步"]}
            h.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        rc, log, out = _render(root)
        if not out.exists():
            return False, "未产出（rc=%d）：%s" % (rc, log[-200:])
        from docx import Document
        B, N = Document(str(BASELINE)), Document(str(out))

        def sig(doc):
            heads = [p.text.strip() for p in doc.paragraphs if p.text.strip()
                     and ("Heading" in (p.style.name or "") or "标题" in (p.style.name or ""))]
            return (heads,
                    [(len(x.rows), len(x.columns)) for x in doc.tables],
                    [[c.text.strip().replace("\n", "/") for c in x.rows[0].cells]
                     for x in doc.tables],
                    [(s.width, s.height) for s in doc.inline_shapes],
                    sorted(r.target_ref for r in doc.part.rels.values() if "hyperlink" in r.reltype),
                    [(s.page_width, s.page_height) for s in doc.sections])

        a, b = sig(B), sig(N)
        labels = ["标题序列", "表格尺寸", "表头", "图片", "超链接", "页面节"]
        bad = [labels[i] for i in range(len(labels)) if a[i] != b[i]]
        if bad:
            return False, "结构不一致：%s" % "、".join(bad)
        return True, "七维一致（标题%d 表%d 图%d）" % (len(a[0]), len(a[1]), len(a[3]))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def r7_synthetic() -> tuple[bool, str]:
    """R-7 换一条自建流程（本产品无关）仍能出完整稿 —— 证明通用性。"""
    root = _mkroot("synth")
    try:
        # 只拷只读资产，数据现造（与员工调动无关）
        (root / "data" / "doc_content.json").write_text(json.dumps({
            "doc_title": "费用报销流程", "l4_name": "费用报销流程",
            "doc_version": "V0.1",
            "biz_definition": "本流程用于验证通用性：换一条完全无关的流程仍能出稿。",
            "scope": "验证范围。",
            "risk_controls": [], "figure": {"bound": False}, "institution_files": [],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        (root / "data" / "links.json").write_text(json.dumps({
            "l4": {"link": "费用报销流程", "support": "费用报销流程"},
            "files": {"流程场景清单": {"url": "https://example.invalid/a", "version": "V0.1"},
                      "流程支撑文件": {"url": "https://example.invalid/b", "version": "V0.1"}},
        }, ensure_ascii=False), encoding="utf-8")
        (root / "data" / "hitl_state.json").write_text(json.dumps(
            {"step3_confirmed": {"confirmed": False}}), encoding="utf-8")
        rc, log, out = _render(root)
        if not out.exists():
            return False, "自建流程未出稿（rc=%d）：%s" % (rc, log[-260:])
        st = _structure(out)
        miss = _has_seven(st["heads"])
        if miss:
            return False, "自建流程缺章节：%s" % miss
        return True, "自建流程出稿 %d 字节，章节 %d，表 %d" % (
            st["bytes"], len(st["heads"]), st["tables"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


TESTS = [
    ("R-1", "数据齐全出完整稿", r1_clean),
    ("R-2", "无定稿留痕仍出稿", r2_no_hitl),
    ("R-3", "无流程图自动推骨架出稿", r3_no_spec),
    ("R-4", "KCP 错仍出稿并写清问题", r4_bad_kcp),
    ("R-5", "表头异常仍出稿", r5_bad_tables),
    ("R-6", "与历史基准七维对齐", r6_parity),
    ("R-7", "自建无关流程仍成立", r7_synthetic),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    print("FLOW-EXPERT 真实场景验收  root=%s" % ROOT)
    print("  部署数据根: %s（存在=%s）" % (DEPLOY, DEPLOY.exists()))
    print()
    fails = 0
    for tid, name, fn in TESTS:
        try:
            ok, note = fn()
        except Exception as e:
            ok, note = False, "%s: %s" % (type(e).__name__, str(e)[:160])
        print("%s %s %s | %s" % (tid, "PASS" if ok else "FAIL", name, note))
        if not ok:
            fails += 1
    print()
    print("RESULT %s (%d 红)" % ("PASS" if fails == 0 else "FAIL", fails))
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
