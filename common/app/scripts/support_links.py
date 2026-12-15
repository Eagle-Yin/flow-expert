# -*- coding: utf-8 -*-
"""
在线表格链接登记表（links.json）——文档引用以「文件名称 + 在线链接」两段式输出（版本在文件说明页登记，不在引用里重复）
子命令：
  set   登记/更新一个文件的在线链接
  list  查看当前登记
  render 输出可直接粘进流程文件正文的引用段落（3.1 场景清单 / 7.1 支撑文件）
  check 与 Excel 版本表的版本号比对，发现漂移即告警
"""
import json, os, sys, argparse, datetime
from pathlib import Path

from _paths import data_dir
REG = Path(os.environ.get("LINKS_JSON") or data_dir("data") / "links.json")

def load():
    if REG.exists():
        return json.loads(REG.read_text(encoding="utf-8"))
    return {"l4": "", "doc_version": "", "files": {}}

def save(d):
    REG.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

def cmd_set(a):
    d = load()
    if a.l4: d["l4"] = a.l4
    if a.doc_version: d["doc_version"] = a.doc_version
    prev = (d["files"].get(a.name) or {})
    new = {
        "url": a.url,
        "token": a.token or "",
        "version": a.version,
        "sheet": a.sheet or "",
        "updated": a.date or datetime.date.today().isoformat(),
        "note": a.note or "",
        "count": a.count or "",
    }
    # **保留旧记录的额外字段**（如 members: {子表: 版本} —— spec_roles / sandbox_test /
    # fig_spec 都读它）。原实现 set 时重建 dict → members 会被抹掉（2026-12-15 发现）。
    for k, v in prev.items():
        if k not in new:
            new[k] = v
    d["files"][a.name] = new
    save(d)
    print(json.dumps({"ok": True, "name": a.name, "version": a.version}, ensure_ascii=False))

def cmd_list(a):
    d = load()
    print(json.dumps(d, ensure_ascii=False, indent=2))

def md_link(name, rec):
    return f"[{name}]({rec['url']})"

def cmd_render(a):
    d = load()
    files = d["files"]
    out = []
    scene = files.get("流程场景清单")
    if a.part in ("all", "3.1"):
        out.append("### 3.1 流程场景清单\n")
        if scene:
            head = f"本流程共 {scene['count']} 个场景，" if scene.get("count") else "流程场景"
            out.append(f"{head}按 L5 活动逐项标注是否涉及，明细见 "
                       + md_link("流程场景清单", scene)
                       + (f"：{scene['note']}" if scene.get("note") else "") + "。\n")
        else:
            out.append("（未登记在线链接：请在 data/links.json 的 files.流程场景清单.url "
                       "填入在线表链接后重跑；不要手写 URL 进正文，会与登记脱节）\n")

    support = [n for n in files if n != "流程场景清单"]
    if a.part in ("all", "7"):
        out.append("### 7.1 流程支撑文件\n")
        if not support:
            out.append("（未登记在线链接：请在 data/links.json 的 files.<支撑文件名>.url "
                       "填入在线表链接后重跑；不要手写 URL 进正文，会与登记脱节）\n")
        for n in support:
            rec = files[n]
            purpose = rec.get("note") or ""
            line = f"- {md_link(n, rec)}"
            if purpose:
                line += f"：{purpose}"
            out.append(line + "\n")
        out.append("\n> 版本以「文件说明」页登记为准。\n")
    print("".join(out))

def cmd_check(a):
    from openpyxl import load_workbook
    import importlib.util
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("ps", str(root / "scripts" / "parse_support.py"))
    ps = importlib.util.module_from_spec(spec); spec.loader.exec_module(ps)
    xlsx = getattr(a, "xlsx", "") or str(root / "assets" / "流程支撑文件.xlsx")
    data = ps.parse_version(load_workbook(xlsx, data_only=True)["文件说明"])
    latest = {}
    for v in data["versions"]:
        latest[v["file_name"]] = v["version"]      # 顺序扫描，后者覆盖前者
    d = load()
    drift = []
    for name, rec in d["files"].items():
        if name in latest and latest[name] != rec["version"]:
            drift.append({"file": name, "excel": latest[name], "link": rec["version"]})
    # 同一份文件的两处登记必须一致（硬）；正文 L4 与支撑文件 L4 是否同源由交付时核（提示）
    l4_sup = data["versions"][0]["l4_name"] if data["versions"] else ""
    l4_link = d.get("l4", "")
    l4_ok = not l4_link or not l4_sup or l4_link == l4_sup
    l4_doc = json.loads((data_dir("data") / "doc_content.json").read_text(encoding="utf-8")).get("l4_name", "")
    print(json.dumps({"pass": not drift and l4_ok, "drift": drift,
                      "l4": {"link": l4_link, "support": l4_sup, "match": l4_ok,
                             "doc_info": l4_doc, "doc_same": l4_doc == l4_sup},
                      "excel_latest": latest}, ensure_ascii=False))
    sys.exit(0 if not drift and l4_ok else 2)

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("--name", required=True); s.add_argument("--url", required=True)
    s.add_argument("--version", required=True); s.add_argument("--token", default="")
    s.add_argument("--sheet", default=""); s.add_argument("--l4", default="")
    s.add_argument("--doc-version", dest="doc_version", default="")
    s.add_argument("--date", default=""); s.add_argument("--note", default="")
    s.add_argument("--count", default="")
    s.set_defaults(fn=cmd_set)
    l = sub.add_parser("list"); l.set_defaults(fn=cmd_list)
    r = sub.add_parser("render")
    r.add_argument("--part", default="all", choices=["all", "3.1", "7"])
    r.set_defaults(fn=cmd_render)
    c = sub.add_parser("check"); c.add_argument("--xlsx", default=""); c.set_defaults(fn=cmd_check)
    a = p.parse_args()
    a.fn(a)
