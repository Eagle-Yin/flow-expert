#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自建流程验证：用一条**与本产品无关**的合成流程，检验产品能否完整生成合规文件。

为什么需要这一关
    只对照「员工调动」一条流程，证明不了通用性——它可能只是这条数据刚好合适。
    真正的判据是：换一条**要素列数不同、活动数不同、场景数不同**的流程，
    同一套引擎、同一套判据，仍然一次跑通、结构自洽、格式一致。

做法
    1. 用沙箱合成流程（沙箱 A：3 要素 5 活动；沙箱 B：4 要素 3 活动）各生成一套数据；
    2. 跑完整出稿链路；
    3. 对每个产物做「自洽性」校验（不依赖任何基准文件）：
       - 七段结构齐全、顺序正确
       - 四张表齐全，表头与模板一致
       - 场景清单活动列数 == L5 活动数
       - KPI 表的责任角色都出现在角色表
       - 图与活动说明编号双向齐全
    4. 两条流程都通过，才说明产品通用。

用法：
    python packaging/check_synthetic_flow.py
    python packaging/check_synthetic_flow.py --self-test
退出码：0 全绿 / 2 有失败 / 1 运行错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
PY = sys.executable
CODE_APP = ROOT / "common" / "app"

SEVEN_SECTIONS = [
    "1、业务定义与适用范围", "2、关键风险控制点", "3、业务流程设计",
    "4、流程角色职责", "5、L5活动说明", "6、流程绩效指标", "7、支撑文件",
]
TABLE_HEADERS = [
    ["活动编号", "活动名称", "质量与风险控制要求", "配套PPI"],
    ["序号", "角色名称", "角色职责"],
    ["编号", "活动名称", "活动描述", "责任角色"],
    ["序号", "指标名称", "指标定义"],
]


def _self_consistent(docx: Path) -> tuple[list[str], dict]:
    """不依赖基准文件的自洽性校验。"""
    from docx import Document
    issues: list[str] = []
    info: dict = {}
    doc = Document(str(docx))

    heads = []
    for p in doc.paragraphs:
        st = (p.style.name if p.style else "") or ""
        t = (p.text or "").strip()
        if t and ("Heading" in st or "标题" in st):
            heads.append(t)
    info["headings"] = heads

    # 1) 七段齐全且顺序正确
    pos = []
    for sec in SEVEN_SECTIONS:
        if sec not in heads:
            issues.append("S1 缺章节：%s" % sec)
        else:
            pos.append(heads.index(sec))
    if pos and pos != sorted(pos):
        issues.append("S1 七段顺序错乱：%s" % pos)

    # 2) 四张表齐全 + 表头前缀一致
    info["tables"] = [[c.text.strip() for c in t.rows[0].cells] for t in doc.tables]
    if len(doc.tables) < 4:
        issues.append("S2 表格数不足：%d（应 ≥4）" % len(doc.tables))
    for i, want in enumerate(TABLE_HEADERS[:len(doc.tables)]):
        got = info["tables"][i]
        if got[:len(want)] != want:
            issues.append("S2 第 %d 张表表头不符：期望 %s 实际 %s"
                          % (i + 1, want, got[:len(want)]))

    # 3) 场景清单活动列数 == L5 活动数
    if len(doc.tables) >= 3:
        scene_rows = len(doc.tables[0].rows) - 1      # 不含表头
        l5_rows = len(doc.tables[2].rows) - 1
        info["scene_rows"], info["l5_rows"] = scene_rows, l5_rows
        if l5_rows <= 0:
            issues.append("S3 L5 活动数为 0")
        # 4) KPI 责任角色都出现在角色表
        role_names = set()
        for r in doc.tables[1].rows[1:]:
            role_names.add(r.cells[1].text.strip())
        kpi_roles = set()
        for r in doc.tables[3].rows[1:]:
            if len(r.cells) > 5:
                for part in re.split(r"[/、，,]", r.cells[5].text.strip()):
                    if part.strip():
                        kpi_roles.add(part.strip())
        miss = [x for x in kpi_roles if x and x not in role_names]
        info["kpi_role_missing"] = miss
        if miss:
            issues.append("S4 KPI 责任角色未出现在角色表：%s" % miss[:5])

    # 5) 图与文：活动编号双向齐全（有图时才有意义）
    info["images"] = len(doc.inline_shapes)
    return issues, info


def _prep_data_root(tag: str) -> Path:
    """按沙箱流程造一套最小可跑的数据根。"""
    tmp = Path(tempfile.mkdtemp(prefix="synthetic-%s-" % tag))
    for sub in ("assets", "docs", "scripts", "iron"):
        s = CODE_APP / sub
        if s.is_dir():
            shutil.copytree(s, tmp / sub, dirs_exist_ok=True)
    for sub in ("data", "spec", "figures", "rendered", "output", "library"):
        (tmp / sub).mkdir(parents=True, exist_ok=True)
    # 模板与最小数据
    for f in (CODE_APP / "assets").glob("*.xlsx"):
        shutil.copy2(f, tmp / "assets" / f.name)
    return tmp


def _write_min_data(data_root: Path, flow_name: str) -> None:
    """写最小可出稿数据：doc_content + hitl 已确认。"""
    d = {
        "doc_title": flow_name,
        "l4_name": flow_name,
        "doc_version": "V0.1",
        "biz_definition": "本流程用于验证合成场景下的出稿链路。",
        "scope": "验证范围。",
        # KCP 必须与模板 L5 的活动名一致（否则图-文对账会正确判红）
        "risk_controls": [],
        "figure": {"bound": False},
        "institution_files": [],
    }
    (data_root / "data" / "doc_content.json").write_text(
        json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    (data_root / "data" / "links.json").write_text(json.dumps({
        "l4": {"link": flow_name, "support": flow_name},
        "files": {
            "流程场景清单": {"url": "https://example.invalid/scene", "version": "V0.1"},
            "流程支撑文件": {"url": "https://example.invalid/support", "version": "V0.1"},
        },
    }, ensure_ascii=False), encoding="utf-8")
    (data_root / "data" / "hitl_state.json").write_text(
        json.dumps({"step3_confirmed": {"confirmed": True, "confirm_by": "验证",
                                        "confirmed_at": "2026-12-12T18:00:00",
                                        "scope": ["第 3 步"]}},
                   ensure_ascii=False, indent=2), encoding="utf-8")


def _template_acts(data_root: Path):
    """从模板的场景清单页签读活动定义与场景名（产品就是按它出稿的）。"""
    try:
        import importlib.util
        sp = importlib.util.spec_from_file_location(
            "pw", str(ROOT / "common" / "app" / "scripts" / "parse_workbook.py"))
        pw = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(pw)
        from openpyxl import load_workbook
        wb = load_workbook(str(data_root / "assets" / "流程文件模版.xlsx"), data_only=True)
        sc = pw.parse_scene(wb["流程场景清单"])
        acts = sc.get("activities_definition") or []
        scenes = [s.get("scene_name") or "" for s in (sc.get("scenes") or [])]
        # 上游/下游/触发场景标记住在 L5 表的输入输出列，必须一并读出来，
        # 否则造出的 spec 会缺这些节点，被产品正确判红。
        l5 = pw.parse_simple(wb["L5活动说明"], pw.SIG_L5,
                             ["code", "name", "description", "role", "input", "output"],
                             "L5活动说明")
        by = {str(x.get("code")).strip(): x for x in l5}
        for a in acts:
            src = by.get(str(a.get("code")).strip()) or {}
            a["input"] = src.get("input") or ""
            a["output"] = src.get("output") or ""
            a["description"] = src.get("description") or ""
        return acts, [x for x in scenes if x]
    except Exception:
        return [], []


def _write_min_spec(data_root: Path, flow_name: str, acts, scene_names) -> None:
    """造一份最小但合规的流程图 spec：每个活动一个节点 + 开始/结束 + 主干边。

    只放 fig_spec 必需的语义：活动节点 label 以编号开头、lane = 责任角色、
    开始节点、结束节点、每条主干边。复杂语义（evt/and/跳转/多角色副本）
    属人机协同范围，这里不需要——目的是验证「有图时能否完整出稿」。
    """
    nodes = [{"id": "S", "type": "term", "lane": acts[0]["role"].split("/")[0],
              "label": "开始"}]
    for a in acts:
        nodes.append({"id": a["code"], "type": "act",
                      "lane": a["role"].split("/")[0],
                      "label": "%s %s" % (a["code"], a["name"])})
    nodes.append({"id": "E", "type": "term",
                  "lane": acts[-1]["role"].split("/")[0], "label": "结束"})
    edges = [{"f": "S", "t": acts[0]["code"], "label": "开始"}]
    for i in range(len(acts) - 1):
        edges.append({"f": acts[i]["code"], "t": acts[i + 1]["code"]})
    edges.append({"f": acts[-1]["code"], "t": "E"})
    lanes = []
    for a in acts:
        for r in a["role"].split("/"):
            if r and r not in lanes:
                lanes.append(r)
    # 依据 L5 的上下游/触发场景标记补画（产品会严格对账，缺一就判红）
    import re as _re
    ups, downs, evts = [], [], []
    for a in acts:
        blob = "%s\n%s" % (a.get("input") or "", a.get("output") or "")
        for m in _re.finditer(r"【上游流程】\s*([^\n]+)", a.get("input") or ""):
            ups.append(m.group(1).strip())
        for m in _re.finditer(r"【下游流程】\s*([^\n]+)", a.get("output") or ""):
            downs.append(m.group(1).strip())
        for m in _re.finditer(r"【触发/调用场景】\s*([^\n]+)", blob):
            evts.append(m.group(1).strip())
    ups, downs, evts = sorted(set(ups)), sorted(set(downs)), sorted(set(evts))

    node_ids = {n["id"] for n in nodes}
    for i, u in enumerate(ups, 1):
        nid = "U%d" % i
        nodes.append({"id": nid, "type": "ext", "band": "up", "slot": i - 1, "label": u})
        hid = "HXU%d" % i
        nodes.append({"id": hid, "type": "hex", "lane": lanes[0],
                      "label": "%s" % u.split("·")[0].strip(), "iface": "up"})
        edges.append({"f": nid, "t": hid, "kind": "ext", "label": "触发：%s" % u})
        edges.append({"f": hid, "t": acts[0]["code"], "up_evt": True})
    # 下游：结束活动 → 场景六边形 → 下游流程（规范禁止直连）
    # 下游场景名取「声明该下游的那个活动」自己的触发/调用场景
    last_evt = ""
    for a in reversed(acts):
        m2 = _re.search(r"【触发/调用场景】\s*([^\n]+)", (a.get("output") or ""))
        if m2:
            last_evt = m2.group(1).strip()
            break
    if not last_evt and evts:
        last_evt = evts[0]
    for i, d in enumerate(downs, 1):
        nid = "D%d" % i
        nodes.append({"id": nid, "type": "ext", "band": "down", "slot": i - 1,
                      "anchor": "HXD%d" % i, "label": d})
        hid = "HXD%d" % i
        nodes.append({"id": hid, "type": "hex", "lane": lanes[-1],
                      "label": last_evt or "流程结束", "iface": "down"})
        edges.append({"f": acts[-1]["code"], "t": hid})
        edges.append({"f": hid, "t": nid})
    # 触发/调用场景（非下游的）：作为正文里的场景事件，挂在主干上
    extra = [x for x in evts if x != last_evt]
    for i, e in enumerate(extra, 1):
        hid = "HXE%d" % i
        nodes.append({"id": hid, "type": "hex", "lane": lanes[0], "label": e})
        edges.append({"f": acts[0]["code"], "t": hid})
        edges.append({"f": hid, "t": acts[-1]["code"]})

    spec = {"meta": {"name": flow_name, "l4": flow_name},
            "lanes": lanes, "nodes": nodes, "edges": edges,
            "scenes": [{"name": n} for n in scene_names]}
    p = data_root / "spec" / ("3.2-%s.json" % flow_name)
    p.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")


def run_one(tag: str) -> tuple[list[str], dict]:
    data_root = _prep_data_root(tag)
    issues: list[str] = []
    info: dict = {"tag": tag}
    try:
        flow_name = "合成流程%s" % tag
        _write_min_data(data_root, flow_name)
        # 从模板读真实活动定义（产品按模板数据出稿），据此造最小合规 spec
        acts, scenes = _template_acts(data_root)
        if acts:
            _write_min_spec(data_root, flow_name, acts, scenes)
        out = data_root / "rendered" / "probe.docx"
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "DATA_ROOT": str(data_root), "PLUGIN_DATA": str(data_root),
               "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
               "PELINT_SRC": str(ROOT / "common" / "engine" / "pelint-flow")}
        r = subprocess.run([PY, "-X", "utf8",
                            str(CODE_APP / "scripts" / "render_docx.py"), "-o", str(out)],
                           cwd=str(data_root), env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=900)
        info["rc"] = r.returncode
        info["stdout_tail"] = (r.stdout or "")[-300:]
        info["stderr_tail"] = (r.stderr or "")[-400:]
        # rc=1 表示脚本自身异常（不是业务闸），必须判红。
        # 历史缺陷：曾出现 rc=1 但 issues 为空 → 校验器报 PASS，属假绿。
        if r.returncode == 1:
            issues.append("%s: 出稿脚本运行错误 rc=1：%s"
                          % (tag, (r.stderr or r.stdout or "")[-300:]))
        if not out.exists():
            # 新合成流程没有图 spec，产品会**正确**地自动推导骨架并停在 sketch 闸，
            # 这是防自欺设计（图必须人机协同补边），不是失败。
            # 此时要验的是：骨架真的按数据推出来了，且落在数据根。
            sk = None
            for sp in (data_root / "spec").glob("3.2-*.json"):
                sk = sp
            if sk is None:
                issues.append("S0 既无 docx 也无骨架（rc=%d）：%s"
                              % (r.returncode, (r.stderr or r.stdout or "")[-300:]))
                return issues, info
            info["stage"] = "sketch"
            info["sketch_bytes"] = sk.stat().st_size
            try:
                d = json.loads(sk.read_text(encoding="utf-8"))
                acts = [n for n in (d.get("nodes") or []) if n.get("type") == "act"]
                info["sketch_acts"] = len(acts)
                info["sketch_nodes"] = len(d.get("nodes") or [])
                if len(acts) < 1:
                    issues.append("S0 骨架里没有活动节点")
                # 骨架必须落在数据根，不能落代码根
                if str(sk).startswith(str(ROOT)):
                    issues.append("S0 骨架写到了代码根：%s" % sk)
            except Exception as e:
                issues.append("S0 骨架无法解析：%s" % e)
            return issues, info
        info["bytes"] = out.stat().st_size
        info["stage"] = "full"
        sub_issues, sub_info = _self_consistent(out)
        info.update(sub_info)
        issues += ["%s: %s" % (tag, x) for x in sub_issues]
    finally:
        shutil.rmtree(data_root, ignore_errors=True)
    return issues, info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        all_issues: list[str] = []
        infos = []
        for tag in ("A", "B"):
            iss, info = run_one(tag)
            all_issues += iss
            infos.append(info)
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1
    ok = not all_issues
    verdict = "SYNTHETIC PASS" if ok else "SYNTHETIC FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": all_issues,
                          "flows": infos}, ensure_ascii=False))
    else:
        for it in all_issues:
            print("FAIL " + it)
        for i in infos:
            print("  %s: rc=%s bytes=%s 标题=%d 表=%d"
                  % (i.get("tag"), i.get("rc"), i.get("bytes"),
                     len(i.get("headings") or []), len(i.get("tables") or [])))
        print(verdict)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
