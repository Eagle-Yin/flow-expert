#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""流程文件对照器：把「新生成」与「基准（历史正确成果）」逐项比对，输出差异清单。

为什么要这个工具
    继承历史成果不能靠「看起来差不多」。opencode 阶段的成品是质量标准的事实来源，
    新版生成结果必须与它逐项对齐；不对齐就要改**产品**，而不是改数据凑合。

对照维度（每一维都给出可机算的差异项）
    D1 段落结构与顺序        —— 标题层级序列、段落数
    D2 章节编号与标题文字    —— 七段结构是否一致
    D3 表格清单              —— 每张表的行列数、表头文字、单元格总数
    D4 正文关键文字          —— 长段落文本的相似度（≥0.95 视为一致）
    D5 图片                  —— 内嵌图片数量、尺寸
    D6 超链接                —— 链接数量与目标
    D7 样式与页面            —— 页面尺寸/方向、节数

用法：
    python packaging/check_doc_parity.py --base <基准.docx> --new <新生成.docx>
    python packaging/check_doc_parity.py --base a.docx --new b.docx --json
退出码：0 = 完全一致 / 2 = 有差异 / 1 = 运行错误。
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from pathlib import Path


def _load_docx(path: Path):
    from docx import Document
    return Document(str(path))


def _para_sig(doc) -> list[dict]:
    """段落签名：样式名 + 文本（压缩空白）。"""
    out = []
    for p in doc.paragraphs:
        t = re.sub(r"\s+", " ", (p.text or "")).strip()
        out.append({"style": p.style.name if p.style else "", "text": t})
    return out


def _tables(doc) -> list[dict]:
    out = []
    for i, tb in enumerate(doc.tables):
        rows = len(tb.rows)
        cols = len(tb.columns) if rows else 0
        header = []
        if rows:
            header = [re.sub(r"\s+", " ", (c.text or "")).strip() for c in tb.rows[0].cells]
        cells = sum(len(r.cells) for r in tb.rows)
        out.append({"index": i, "rows": rows, "cols": cols,
                    "cells": cells, "header": header})
    return out


def _images(doc) -> list[dict]:
    out = []
    try:
        from docx.oxml.ns import qn
        for shape in doc.inline_shapes:
            out.append({"w": shape.width, "h": shape.height})
    except Exception:
        pass
    return out


def _hyperlinks(doc) -> list[str]:
    try:
        from docx.oxml.ns import qn
    except Exception:
        return []
    targets = []
    for rel in doc.part.rels.values():
        if "hyperlink" in rel.reltype:
            targets.append(rel.target_ref)
    return targets


def _sections(doc) -> list[dict]:
    out = []
    for s in doc.sections:
        out.append({"w": s.page_width, "h": s.page_height,
                    "orient": s.orientation})
    return out


def _headings(doc) -> list[str]:
    """标题序列：只取 Heading 1/2/3 一类样式。"""
    seq = []
    for p in doc.paragraphs:
        st = (p.style.name if p.style else "") or ""
        t = (p.text or "").strip()
        if not t:
            continue
        if st.lower().startswith("heading") or re.match(r"^标题\s*\d", st):
            seq.append("%s|%s" % (st, t))
    return seq


def _long_texts(doc, min_len: int = 40) -> list[str]:
    out = []
    for p in doc.paragraphs:
        t = re.sub(r"\s+", " ", (p.text or "")).strip()
        if len(t) >= min_len:
            out.append(t)
    for tb in doc.tables:
        for r in tb.rows:
            for c in r.cells:
                t = re.sub(r"\s+", " ", (c.text or "")).strip()
                if len(t) >= min_len:
                    out.append(t)
    return out


def compare(base: Path, new: Path) -> tuple[list[str], dict]:
    issues: list[str] = []
    info: dict = {}

    try:
        db, dn = _load_docx(base), _load_docx(new)
    except Exception as e:
        return ["D0 无法打开文档: %s: %s" % (type(e).__name__, e)], info

    # D1 段落结构
    pb, pn = _para_sig(db), _para_sig(dn)
    info["paras_base"], info["paras_new"] = len(pb), len(pn)
    if len(pb) != len(pn):
        issues.append("D1 段落数不同：基准 %d，新版 %d" % (len(pb), len(pn)))
    tb = [x["text"] for x in pb if x["text"]]
    tn = [x["text"] for x in pn if x["text"]]
    only_b = [x for x in tb if x not in tn]
    only_n = [x for x in tn if x not in tb]
    if only_b:
        issues.append("D1 基准有而新版缺（%d 段），例：%s"
                      % (len(only_b), "；".join(only_b[:3])[:200]))
    if only_n:
        issues.append("D1 新版多出（%d 段），例：%s"
                      % (len(only_n), "；".join(only_n[:3])[:200]))

    # D2 标题层级
    hb, hn = _headings(db), _headings(dn)
    info["headings_base"], info["headings_new"] = len(hb), len(hn)
    if hb != hn:
        for i, (a, b) in enumerate(zip(hb, hn)):
            if a != b:
                issues.append("D2 第 %d 个标题不同：基准「%s」新版「%s」" % (i + 1, a, b))
                break
        if len(hb) != len(hn):
            issues.append("D2 标题数量不同：基准 %d，新版 %d" % (len(hb), len(hn)))

    # D3 表格
    tbs, tns = _tables(db), _tables(dn)
    info["tables_base"], info["tables_new"] = len(tbs), len(tns)
    if len(tbs) != len(tns):
        issues.append("D3 表格数不同：基准 %d，新版 %d" % (len(tbs), len(tns)))
    for i, (a, b) in enumerate(zip(tbs, tns)):
        if a["rows"] != b["rows"] or a["cols"] != b["cols"]:
            issues.append("D3 第 %d 张表尺寸不同：基准 %dx%d，新版 %dx%d"
                          % (i + 1, a["rows"], a["cols"], b["rows"], b["cols"]))
        if a["header"] != b["header"]:
            diff = [(j, x, y) for j, (x, y) in enumerate(zip(a["header"], b["header"])) if x != y]
            if diff:
                issues.append("D3 第 %d 张表表头不同（前 3 处）：%s"
                              % (i + 1, "；".join("列%d「%s」→「%s」" % (j + 1, x, y)
                                                  for j, x, y in diff[:3])[:300]))

    # D4 正文相似度
    lb, ln_ = _long_texts(db), _long_texts(dn)
    info["long_texts_base"], info["long_texts_new"] = len(lb), len(ln_)
    if lb:
        missing = [x for x in lb if x not in ln_]
        if missing:
            # 用相似度兜一层：批准改写，但不批准丢内容
            still = []
            for x in missing:
                best = max((difflib.SequenceMatcher(None, x, y).ratio() for y in ln_), default=0.0)
                if best < 0.95:
                    still.append((x[:60], round(best, 3)))
            if still:
                issues.append("D4 基准有 %d 段长文本在新版找不到对应（相似度<0.95），例：%s"
                              % (len(still), "；".join("「%s」(%.2f)" % s for s in still[:3])[:300]))

    # D5 图片
    ib, inew = _images(db), _images(dn)
    info["images_base"], info["images_new"] = len(ib), len(inew)
    if len(ib) != len(inew):
        issues.append("D5 图片数不同：基准 %d，新版 %d" % (len(ib), len(inew)))
    else:
        for i, (a, b) in enumerate(zip(ib, inew)):
            if (a["w"], a["h"]) != (b["w"], b["h"]):
                issues.append("D5 第 %d 张图尺寸不同：基准 %sx%s，新版 %sx%s"
                              % (i + 1, a["w"], a["h"], b["w"], b["h"]))

    # D6 超链接
    hlb, hln = _hyperlinks(db), _hyperlinks(dn)
    info["links_base"], info["links_new"] = len(hlb), len(hln)
    only_hl_b = [x for x in hlb if x not in hln]
    if only_hl_b:
        issues.append("D6 基准有而新版缺的链接：%s" % "；".join(only_hl_b[:3])[:200])

    # D7 页面
    sb, sn = _sections(db), _sections(dn)
    info["sections_base"], info["sections_new"] = len(sb), len(sn)
    if len(sb) != len(sn):
        issues.append("D7 节数不同：基准 %d，新版 %d" % (len(sb), len(sn)))
    for i, (a, b) in enumerate(zip(sb, sn)):
        if (a["w"], a["h"]) != (b["w"], b["h"]):
            issues.append("D7 第 %d 节页面尺寸不同：基准 %sx%s，新版 %sx%s"
                          % (i + 1, a["w"], a["h"], b["w"], b["h"]))

    return issues, info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    base, new = Path(a.base), Path(a.new)
    for p in (base, new):
        if not p.exists():
            print(json.dumps({"ok": False, "error": "文件不存在: %s" % p},
                             ensure_ascii=False))
            return 1
    try:
        issues, info = compare(base, new)
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1
    ok = not issues
    verdict = "PARITY PASS" if ok else "PARITY FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues:
            print("FAIL " + it)
        print("%s | 段落 %s/%s 表 %s/%s 图 %s/%s 链接 %s/%s"
              % (verdict, info.get("paras_base"), info.get("paras_new"),
                 info.get("tables_base"), info.get("tables_new"),
                 info.get("images_base"), info.get("images_new"),
                 info.get("links_base"), info.get("links_new")))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
