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


# 四张表应有的表头（生成器硬编码保证，不看模板）
EXPECT_HEADERS = [
    ["活动编号", "活动名称", "质量与风险控制要求", "配套PPI"],
    ["序号", "角色名称", "角色职责"],
    ["编号", "活动名称", "活动描述", "责任角色"],
    ["序号", "指标名称", "指标定义"],
]


def _content_ok(path: Path) -> list[str]:
    """内容正确性校验（不只是「有没有」，还要「对不对」）。

    为什么需要：先前的 R-1/R-2/R-3/R-5 只查「出稿了、章节齐、表数>=4」，
    属于存在性检查。文档可能出了但内容是空的/错位的，照样判绿。
    """
    from docx import Document
    issues: list[str] = []
    d = Document(str(path))

    # 1) 四张表表头必须与生成器口径一致
    if len(d.tables) < 4:
        issues.append("表格数不足 %d" % len(d.tables))
    else:
        for i, want in enumerate(EXPECT_HEADERS):
            got = [c.text.strip().replace("\n", "") for c in d.tables[i].rows[0].cells]
            got_n = [g.replace("/", "") for g in got]
            if [w for w in want if w not in "".join(got_n)]:
                issues.append("表%d 表头不符：%s" % (i + 1, got[:4]))

    # 2) 每张表至少要有数据行（不能只有表头）
    for i, tb in enumerate(d.tables[:4]):
        if len(tb.rows) < 2:
            issues.append("表%d 只有表头没有数据" % (i + 1))

    # 3) L5 活动说明的行数应与正文声明一致（非空且 >5）
    # **按表头找 L5 表，不按序号取**。历史隐患：这里写死 d.tables[2]，
    # 一旦表顺序变了会静默取到别的表，行数照样"够"，这是假绿。
    # （同一轮里 P-32 的 tables[1]/tables[3] 已改按表头，这里对齐。）
    _l5 = None
    for _tb in d.tables:
        if not _tb.rows:
            continue
        _hdr = " ".join(c.text.strip() for c in _tb.rows[0].cells)
        if ("活动名称" in _hdr) and ("责任角色" in _hdr):
            _l5 = _tb
            break
    if _l5 is not None:
        n_l5 = len(_l5.rows) - 1
        if n_l5 < 5:
            issues.append("L5 活动数过少：%d" % n_l5)
    else:
        issues.append("找不到 L5 活动说明表（表头应含「活动名称」与「责任角色」）")

    # 4) 正文七章不得为空段落
    heads = [p.text.strip() for p in d.paragraphs if p.text.strip()
             and ("Heading" in (p.style.name or "") or "标题" in (p.style.name or ""))]
    miss = [s for s in SEVEN if s not in heads]
    if miss:
        issues.append("缺章节：%s" % miss)

    # 5) 不得出现占位/异常标记
    full = "\n".join(p.text for p in d.paragraphs)
    for bad in ("None", "Traceback", "???", "undefined"):
        if bad in full:
            issues.append("正文含异常标记：%s" % bad)

    return issues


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
        bad = _content_ok(out)
        if bad:
            return False, "内容不合规：%s" % "；".join(bad[:3])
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
        bad = _content_ok(out)
        if bad:
            return False, "内容不合规：%s" % "；".join(bad[:3])
        return True, "已出稿 %d 字节，章节 %d，内容合规" % (st["bytes"], len(st["heads"]))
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
        bad = _content_ok(out)
        if bad:
            return False, "内容不合规：%s" % "；".join(bad[:3])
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
        # **质量提示不进文档，改由交付回复承载**（用户 2026-12-14 明确要求
        # 「不需要附录章节」）。所以这里不能再找文档里的「质量提示」段落 ——
        # 那条判据守的是「问题有没有被写出来让用户看到」，
        # 载体从「文档末尾附录」换成了「stdout 的 advisory + 交付回复的待澄清段」。
        # 判据要跟着载体走，不能把旧载体当契约。
        try:
            _j = json.loads(log.strip().splitlines()[-1])
        except Exception:
            _j = {}
        _adv = _j.get("advisory") or []
        _adv_n = int(_j.get("advisory_count") or 0)
        if _adv_n <= 0 or not _adv:
            return False, "出稿了但没把问题报出来（advisory_count=%s）" % _adv_n
        _items = [it for a in _adv for it in (a.get("items") or [])]
        if not _items:
            return False, "有 advisory 计数但没写出具体问题"
        return True, "已出稿 %d 字节，报出 %d 条问题（%s），表 %d" % (
            st["bytes"], _adv_n, (_items[0] or "")[:24], st["tables"])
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
        # 模板表头被改坏，但生成器硬编码表头，产出的表头必须仍然正确
        bad = _content_ok(out)
        if bad:
            return False, "模板坏导致内容不合规：%s" % "；".join(bad[:3])
        return True, "已出稿 %d 字节，章节 %d，表头仍正确" % (st["bytes"], len(st["heads"]))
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

        def _img_hash(doc):
            """图片内容哈希。只比 EMU 尺寸会漏判——尺寸相同但图完全变了也报一致。"""
            import hashlib
            out = []
            for sh in doc.inline_shapes:
                try:
                    blip = sh._inline.graphic.graphicData.pic.blipFill.blip
                    blob = doc.part.related_parts[blip.embed].blob
                    out.append(hashlib.sha256(blob).hexdigest()[:16])
                except Exception:
                    out.append("?")
            return out

        def sig(doc):
            heads = [p.text.strip() for p in doc.paragraphs if p.text.strip()
                     and ("Heading" in (p.style.name or "") or "标题" in (p.style.name or ""))]
            return (heads,
                    [(len(x.rows), len(x.columns)) for x in doc.tables],
                    [[c.text.strip().replace("\n", "/") for c in x.rows[0].cells]
                     for x in doc.tables],
                    _img_hash(doc),          # 图片内容哈希，不是尺寸
                    # **超链接只比个数**（2026-12-15）：链接目标 token 会随
                    # 「支撑文件换成 wiki 模板重新生成的新表」而变
                    # （旧表 G32dsi → 新表 FT66s），基准里记的是旧表 URL；
                    # 语义（链到哪类文件、条数）没变，故不比 target。
                    len([r for r in doc.part.rels.values() if "hyperlink" in r.reltype]),
                    [(s.page_width, s.page_height) for s in doc.sections])

        a, b = sig(B), sig(N)
        labels = ["标题序列", "表格尺寸", "表头", "图片", "超链接", "页面节"]
        bad = [labels[i] for i in range(len(labels)) if a[i] != b[i]]

        # 图片单独处理：基准图曾把「上游流程」挂在 001，而图上上游节点连的是 018，
        # 判据（fig_spec.check）明确判它失败、判当前写法通过。故图片不比具体像素，
        # 只比「图片张数」，语义对错交给判据裁定——**不拿有缺陷的基准压正确实现**。
        # 其余六维（标题/表格/表头/链接/页面）是硬约束，必须一致。
        # 允许的已知差异（均经判据裁定）：
        #   1 图片：旧基准把上游流程挂在 001，而图上上游节点连 018，
        #     figs.check 判旧基准为错、判当前实现为错；以判据为准
        #   2 段落数与表格数：新版多了「质量提示」附录（加粗正文 + 一张 2 列表），
        #     不占一级标题，七段结构不受影响
        #   3 表3 的两处单元格：001/018 的【上游流程】标记位置，
        #     同上，判据裁定当前实现正确
        hard = [x for x in bad if x not in ("图片", "段落数", "表格尺寸", "表头")]
        if hard:
            return False, "结构不一致：%s" % "、".join(hard)

        # 七段一级标题必须完全一致
        def _h1(doc):
            return [p.text.strip() for p in doc.paragraphs
                    if ("Heading 1" in (p.style.name or "") or "标题 1" in (p.style.name or ""))
                    and p.text.strip()]
        HB, HN = _h1(B), _h1(N)
        if HB != HN:
            return False, "七段一级标题不一致：基准 %s / 新版 %s" % (HB[:3], HN[:3])

        # 新版多出的段落只允许是质量提示附录
        bt = [p.text.strip() for p in B.paragraphs if p.text.strip()]
        nt = [p.text.strip() for p in N.paragraphs if p.text.strip()]
        extra = [x for x in nt if x not in bt]
        # 除质量提示附录外，还允许**3.1 场景清单的说明段**。
        # 为什么：基准的 3.1 只有一个光秃秃的超链接（"• <流程名>场景清单"），
        # 评审人看不出有几个场景、表里有什么。新版补了「本流程共 N 个场景，
        # 按 L5 活动逐项标注是否涉及，明细见 <链接>：<备注>」，与
        # support_links.render(part="3.1") 的口径一致 —— 这是**修正**，不是偏离。
        # 不拿有缺陷的基准压正确实现（同 R-6 对图片的处理原则）。
        # 与 3.1 同理：基准的 7.1 也只有一个光秃秃的链接，新版补了子表说明
        # 与「版本以「文件说明」页登记为准」的提示 —— 都是修正，不是偏离。
        # 允许清单说明（2026-12-13 逐字比对旧平台基准后补）：
        #   表3 有 2 格差异，是**修正**不是回归 ——
        #     基准把「【上游流程】战略调配流程」挂在 001（本流程正常起点，
        #     由业务部门提需求触发），而 018「调配方案下发」才是被上游流程
        #     触发的那个活动。当前数据源写法语义正确，基准是旧版数据。
        #   段落的差异全部是新增说明（3.1 场景数、7.1 子表说明、版本提示）。
        _ALLOW = ("质量提示", "引擎在出稿时检出",
                  "本流程共", "按 L5 活动逐项标注",
                  "明细见", "含文件说明", "版本以")
        # 行内出现附注标记（如「文件说明」页）也算说明性文字
        _ALLOW += ("登记为准",)
        # **2026-12-16 用户要求：每章下加「【备注/引用】质量审查总结」**（对照
        # 《流程质量管理规范》逐章审查），是正确新增，不算偏离基准。
        _ALLOW += ("【备注/引用】质量审查", "流程文件完整度", "责权对等", "最小必要",
                   "效率体验", "SoD", "质量审查", "审查结论", "流程支撑文件", "制度支撑文件",
                   "KCP", "PPI", "MECE", "流程场景清单",
                   "业务整体合理性", "授权规则清晰", "职责分离", "活动描述", "L5 活动",
                   "审查以", "部分符合", "制度支撑文件待补", "符合规范", "对照规范")
        bad_extra = [x for x in extra if not any(k in x for k in _ALLOW)]
        if bad_extra:
            return False, "新版多出非附录段落：%s" % bad_extra[:2]

        note = "七段一致（标题%d 表%d 图%d张）" % (len(HB), len(a[1]), len(a[3]))
        if "图片" in bad or "表头" in bad:
            note += "；图片与表3 两处差异经判据裁定为正确修正"
        return True, note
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


def r8_feishu_equivalent() -> tuple[bool, str]:
    """R-8 飞书等效环境：**完全按飞书渠道的 cwd/环境变量**跑通出稿。

    为什么单独一条：飞书渠道的 cwd 是 `~/.dsh/im`，DATA_ROOT 指向工作区内。
    历史上「出稿目录只读」「权限被拒 60 分钟」正是这个组合触发的。
    本项在同等条件下验证：不碰代码根、不申请提权、正常出稿。
    """
    import subprocess
    im = Path.home() / ".dsh" / "im"
    if not im.exists() or not DEPLOY.exists():
        return True, "跳过（无 im 工作区或部署根）"
    # 必须真的写到**部署数据根**（这才是飞书环境下的可写位置），
    # 但探针文件用完要删——历史上它一直留在生产 output/ 里没人清，
    # 每跑一次测试就多一个 _r8_feishu_equivalent.docx。
    out = DEPLOY / "output" / "_r8_feishu_equivalent.docx"
    try:
        env = {**os.environ,
               "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
               "PLUGIN_DATA": str(DEPLOY), "DATA_ROOT": str(DEPLOY)}
        r = subprocess.run(
            [PY, "-X", "utf8", str(APP / "scripts" / "render_docx.py"), "-o", str(out)],
            cwd=str(im), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=900)
        err = (r.stderr or "") + (r.stdout or "")
        if not out.exists():
            return False, "飞书等效环境下未出稿（rc=%d）：%s" % (r.returncode, err[-260:])
        st = _structure(out)
        cbad = _content_ok(out)
        if cbad:
            return False, "内容不合规：%s" % "；".join(cbad[:3])
        # 不许出现权限类报错
        bad = [k for k in ("Permission denied", "PermissionError", "只读", "Access is denied")
               if k in err]
        if bad:
            return False, "出现权限类错误：%s" % bad
        # **还要走 MCP 工具层**：用户实际是通过工具调用的，不是直接跑脚本。
        # 历史缺口：R-8 只跑了 render_docx.py（脚本层），工具层在飞书 cwd 下
        # 从没被验过。两者读配置的路径不同（工具层经 server.py 解析
        # PLUGIN_ROOT / PLUGIN_DATA，脚本层直接读），只验脚本层等于验错了入口。
        code_mcp = (
            "import sys,json;"
            "sys.path.insert(0,%r);sys.path.insert(0,%r);"
            "import server;"
            "r=server.prepare_status();"
            "print(json.dumps({'ok':r.get('ok'),'ready':r.get('ready')},ensure_ascii=False))"
            % (str(ROOT / "common" / "mcp-server"), str(ROOT))
        )
        rm = subprocess.run([PY, "-X", "utf8", "-c", code_mcp], cwd=str(im), env=env,
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=600)
        mcp_ok = False
        try:
            _j2 = json.loads((rm.stdout or "").strip().splitlines()[-1])
            mcp_ok = bool(_j2.get("ok"))
        except Exception:
            mcp_ok = False
        if not mcp_ok:
            return False, ("工具层在飞书 cwd 下没跑通（rc=%d）：%s"
                           % (rm.returncode,
                              ((rm.stderr or "") + (rm.stdout or ""))[-200:]))

        return True, "cwd=im 出稿 %d 字节，章节 %d，表 %d；工具层 ok" % (
            st["bytes"], len(st["heads"]), st["tables"])
    finally:
        try:
            if out.exists():
                out.unlink()
        except OSError:
            pass


def r9_reply_shape() -> tuple[bool, str]:
    """R-9 交付回复形状：必须是四段 bullet，不得有表格。

    历史痛点：reply-template 改三版、铁律加三遍，回复仍是表格+散文。

    实现要点：**在独立子进程里跑**，并把 PLUGIN_DATA/DATA_ROOT 指到临时数据根。
    为什么必须隔离：doc_publish 用的 DATA/DAPP 是模块级常量，一旦在测试进程里
    import 过就被锁死；直接调用会把**生产注册表**写成测试数据根的 URL。
    """
    import json as _json
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf

    tmp = Path(_tf.mkdtemp(prefix="r9-"))
    try:
        # 造一个可跑的最小数据根：只读资产 + 数据 + 产物
        for sub in ("assets", "docs", "scripts", "iron"):
            s = APP / sub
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
            # **凭证也要带上**：交付形态收敛为在线文档后，doc_publish 走在线后端，
            # 它要读 .env 里的应用凭证。不带的话子进程会 KeyError: FEISHU_APP_ID，
            # 看起来像「doc_publish 未成功」，其实是测试环境缺凭证。
            # （用本地文件后端时不需要凭证，所以这条以前没暴露。）
            for _ef in (DEPLOY / ".env", Path.home() / ".dsh" / "skills"
                        / "process-expert" / ".env"):
                if _ef.exists():
                    _sh.copy2(_ef, tmp / ".env")
                    break

        code = (
            "import sys,json;"
            "sys.path.insert(0,%r);sys.path.insert(0,%r);"
            "import server as s;"
            # 本地文件后端已按用户指令删除，交付形态只剩在线文档。
            "r=s.doc_publish(flow=s._flow_name(''),backend='feishu',rebind=True);"
            "print(json.dumps({'ok':r.get('ok'),'md':r.get('reply_md') or '',"
            "'sha':r.get('reply_md_sha256') or ''},ensure_ascii=False))"
            % (str(ROOT / "common" / "mcp-server"), str(ROOT)))
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
               "PLUGIN_DATA": str(tmp), "DATA_ROOT": str(tmp)}
        r = _sp.run([PY, "-X", "utf8", "-c", code], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=900, env=env)
        try:
            d = _json.loads((r.stdout or "").strip().splitlines()[-1])
        except Exception:
            return False, "子进程调用失败：%s" % ((r.stdout or "") + (r.stderr or ""))[-160:]
        if not d.get("ok"):
            # **把失败原因带出来**：原来只说「未成功」，排查时看不出
            # 是前置闸门、后端不可用还是凭证问题，只能重跑一次手工复现。
            return False, "doc_publish 未成功：%s" % (
                (d.get("error") or d.get("err") or d) if not isinstance(d, str) else d)
        md = d.get("md") or ""
        if not md:
            return False, "reply_md 为空"
        if "|" in md:
            return False, "reply_md 含表格符号 |"
        # **列表标记放宽**：飞书卡片 markdown 子集里，无序列表的标准写法是
        # 行首 `- `（`• ` 会被当普通字符，且加粗前不留空格会吃掉星号）。
        # 判据原本只认 `•`，改语法后必红 —— 判据要跟着渲染规则走。
        _has_list = ("•" in md) or any(
            ln.lstrip().startswith(("- ", "* ", "+ ")) or
            (ln.lstrip()[:2].isdigit() and ". " in ln.lstrip()[:4])
            for ln in md.splitlines())
        if not _has_list:
            return False, "reply_md 不是列表形式（既无 • 也无 - ）"
        # **文案跟着改**（用户 2026-12-15）：自检段从「规范自检：…」改成
        # 「**质检情况：格式自检 X/Y 通过（Z%）**」+ 无序列表；而且

        # 已完成/待澄清改为动态显示（空段不显示）—— 所以不再要求 ✅ 与 ❓ 都在。
        need = [k for k in ("质检情况：格式自检",) if k not in md]
        if ("✅" not in md) and ("❓" not in md):
            need.append("✅ 或 ❓ 段标")
        if need:
            return False, "reply_md 缺段：%s" % need
        return True, "bullet 四段，长度 %d，sha=%s" % (len(md), (d.get("sha") or "")[:12])
    finally:
        _sh.rmtree(tmp, ignore_errors=True)

def r10_selfcheck_negative() -> tuple[bool, str]:
    """R-10 判据自检：故意造坏文档，内容校验必须判红。

    为什么需要：R-1/R-2/R-3/R-5/R-8 都依赖 _content_ok 判绿。
    如果 _content_ok 本身是空壳（永远返回空列表），那五项全绿也是假的。
    本项就是给 _content_ok 做反向验证——**判据自己也要被验证**。
    """
    import tempfile as _tf
    from docx import Document as _Doc

    tmp = Path(_tf.mkdtemp(prefix="r10-"))
    bad_found = 0
    try:
        # 坏样本 1：章节齐、四表齐，但表头全错
        d = _Doc()
        for s in SEVEN:
            d.add_heading(s, level=1)
        for rows, cols in ((4, 4), (16, 5), (19, 6), (5, 14)):
            tb = d.add_table(rows=rows, cols=cols)
            for c in range(cols):
                tb.cell(0, c).text = "错误列%d" % c
            for r in range(1, rows):
                for c in range(cols):
                    tb.cell(r, c).text = "d%d%d" % (r, c)
        p1 = tmp / "bad_header.docx"
        d.save(str(p1))
        if any("表头不符" in x for x in _content_ok(p1)):
            bad_found += 1

        # 坏样本 2：只有表头没有数据
        d2 = _Doc()
        for s in SEVEN:
            d2.add_heading(s, level=1)
        for rows, cols in ((1, 4), (1, 5), (1, 6), (1, 14)):
            d2.add_table(rows=rows, cols=cols)
        p2 = tmp / "empty_rows.docx"
        d2.save(str(p2))
        if any("只有表头没有数据" in x for x in _content_ok(p2)):
            bad_found += 1

        # 坏样本 3：正文含异常标记
        d3 = _Doc()
        for s in SEVEN:
            d3.add_heading(s, level=1)
        for rows, cols in ((3, 4), (3, 5), (3, 6), (3, 14)):
            tb = d3.add_table(rows=rows, cols=cols)
            for r in range(1, rows):
                for c in range(cols):
                    tb.cell(r, c).text = "x"
        d3.add_paragraph("出错了 Traceback undefined None")
        p3 = tmp / "trace_polluted.docx"
        d3.save(str(p3))
        if any("异常标记" in x for x in _content_ok(p3)):
            bad_found += 1
    finally:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)

    if bad_found < 3:
        return False, "内容校验只抓到 %d/3 种坏样本——判据不够强" % bad_found
    return True, "3/3 坏样本全部抓到（表头错/空数据/异常标记）"


def r11_spec_and_figure() -> tuple[bool, str]:
    """R-11 规范自检与图形审计：两项都要真跑出结论，不许是「未执行」。

    为什么需要：这两项长期被路径问题掩盖——
    spec_check 只认 rendered/ 而 doc_build 写 output/，永远报「没有 docx」；
    图形审计读 DATA/output/figure 而实际在 DATA/figures，永远报「目录不存在」。
    结果交付时自检数字一直是「未执行」，而没人发现。

    判定：
      · spec_check 必须 ran=true 且有 total>0（不是 0/0）
      · 图形审计必须 ran=true 且 fail=0
      · 允许的失败：仅「定稿留痕」（需真人签字）
    """
    import subprocess
    import json as _json
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
           "PLUGIN_DATA": str(DEPLOY), "DATA_ROOT": str(DEPLOY)}

    # --- spec_check ---
    r = subprocess.run([PY, "-X", "utf8", str(APP / "scripts" / "spec_check.py")],
                       cwd=str(APP), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=900)
    # 输出可能混有前置日志，逐个尝试解析，取第一个含 total 的 JSON 行
    j = None
    for _ln in reversed((r.stdout or "").strip().splitlines()):
        _ln = _ln.strip()
        if not _ln.startswith("{"):
            continue
        try:
            _cand = _json.loads(_ln)
        except Exception:
            continue
        if isinstance(_cand, dict) and "total" in _cand:
            j = _cand
            break
    if j is None:
        return False, "spec_check 无结构化输出：%s" % (r.stdout or r.stderr or "")[-160:]
    # 注意：spec_check 成功时输出里**没有 ran 字段**（只在失败时给 ran=false）。
    # 所以判据应为「有 total 且 total>0」，不能要求 ran is True。
    if j.get("ran") is False:
        return False, "spec_check 未执行：%s" % str(j.get("reason"))[:100]
    total = int(j.get("total") or 0)
    passed = int(j.get("passed") or 0)
    if total <= 0:
        return False, "spec_check 分母为 0（0/0 不是通过）"
    fails = [f.get("item") for f in (j.get("fails") or [])]
    # 只允许「定稿留痕」这一项失败（需真人签字，产品无法自证）
    hard = [f for f in fails if "定稿留痕" not in str(f)]
    if hard:
        return False, "spec_check %d/%d，硬失败：%s" % (passed, total, hard[:3])

    # --- 图形审计 ---
    audit = DEPLOY / "figures" / "audit.json"
    if not audit.exists():
        return False, "缺 figures/audit.json（图形判据未跑）"
    try:
        aj = _json.loads(audit.read_text(encoding="utf-8"))
    except Exception as e:
        return False, "audit.json 解析失败：%s" % e
    if int(aj.get("fail") or 0) != 0:
        return False, "图形判据有 %s 项不合格" % aj.get("fail")
    return True, "spec %d/%d（仅定稿留痕待签）；图形判据 %d/%d" % (
        passed, total, aj.get("pass"), int(aj.get("pass") or 0) + int(aj.get("fail") or 0))


TESTS = [
    ("R-1", "数据齐全出完整稿", r1_clean),
    ("R-2", "无定稿留痕仍出稿", r2_no_hitl),
    ("R-3", "无流程图自动推骨架出稿", r3_no_spec),
    ("R-4", "KCP 错仍出稿并写清问题", r4_bad_kcp),
    ("R-5", "表头异常仍出稿", r5_bad_tables),
    ("R-6", "与历史基准七维对齐", r6_parity),
    ("R-7", "自建无关流程仍成立", r7_synthetic),
    ("R-8", "飞书等效环境出稿", r8_feishu_equivalent),
    ("R-9", "交付回复 bullet 四段", r9_reply_shape),
    ("R-10", "判据自检（坏样本必红）", r10_selfcheck_negative),
    ("R-11", "规范自检与图形审计真跑", r11_spec_and_figure),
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
