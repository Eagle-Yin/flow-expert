# -*- coding: utf-8 -*-
"""一个流程一份文件 · 版本不漂到正文。

三条机检：
  1) 交付可见处（回复文字、正文渲染产物）不出现版本号——版本只登记在支撑文件「文件说明」页签；
  2) 正文与交付里出现的飞书表格/文档地址，必须来自注册表（data/links.json + data/template_sheets.json
     + data/feishu_docs.json），多出来的地址＝旧版残留、多份文件；
  3) 注册表里同一个流程只能有一份场景清单、一份支撑文件、一份文档。

跑法：python scripts/one_file_check.py   （退出码 0=干净，1=有问题）
"""
import json
import re
import sys
from pathlib import Path

from _paths import data_dir
PKG = Path(__file__).resolve().parent.parent
VER = re.compile(r"V\d+\.\d+")
SHEET = re.compile(r"sheets/([A-Za-z0-9]{16,})")
DOCX = re.compile(r"docx/([A-Za-z0-9]{16,})")


def _json(p):
    # p 形如 "data/links.json"，统一走数据根（data_dir("data")）而非代码根
    try:
        return json.loads((data_dir("data") / p.split("/", 1)[1]).read_text(encoding="utf-8"))
    except Exception:
        return {}


def registry():
    sheets, docs = set(), set()
    for name, ent in (_json("data/links.json").get("files") or {}).items():
        if ent.get("token"):
            sheets.add(ent["token"])
    for name, ent in (_json("data/template_sheets.json") or {}).items():
        if ent.get("token"):
            sheets.add(ent["token"])
    for name, ent in (_json("data/feishu_docs.json") or {}).items():
        if ent.get("doc"):
            docs.add(ent["doc"])
    return sheets, docs


def visible_texts():
    """交付可见的文本：回复正文（publish_note）与正文渲染产物。"""
    out = []
    note = _json("data/publish_note.json")
    for k in ("summary", "pending"):
        out += [("data/publish_note.json", s) for s in (note.get(k) or [])]
    for p in sorted((data_dir("rendered")).glob("*.md")):
        out.append((str(p.relative_to(data_dir("rendered"))), p.read_text(encoding="utf-8")))
    return out


def main():
    sheets, docs = registry()
    fails = []
    for where, text in visible_texts():
        for m in VER.finditer(text):
            fails.append("%s 出现版本号 %s——版本只登记在支撑文件「文件说明」页签" % (where, m.group(0)))
        for m in SHEET.finditer(text):
            if m.group(1) not in sheets:
                fails.append("%s 指向未登记的在线表 %s——旧版残留或多建了一份" % (where, m.group(1)))
        for m in DOCX.finditer(text):
            if m.group(1) not in docs:
                fails.append("%s 指向未登记的文档 %s" % (where, m.group(1)))

    canon = _json("data/doc_content.json").get("doc_version") or ""
    reg = _json("data/links.json").get("files") or {}
    for kind, ent in reg.items():
        if canon and ent.get("version") and ent["version"] != canon:
            fails.append("注册表 %s 版本 %s 与正文版本 %s 不一致——版本只有一个来源"
                         % (kind, ent["version"], canon))
    for kind in ("流程场景清单", "流程支撑文件"):
        if kind not in reg:
            fails.append("注册表缺「%s」——一个流程必须且只能有一份" % kind)

    for f in dict.fromkeys(fails):
        print("FAIL " + f)
    print("ONE-FILE %s 场景清单/支撑文件各 %d 份，地址 %d 个，问题 %d 条"
          % ("PASS" if not fails else "FAIL",
             sum(1 for k in ("流程场景清单", "流程支撑文件") if k in reg), len(sheets), len(set(fails))))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
