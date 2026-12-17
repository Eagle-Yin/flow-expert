# -*- coding: utf-8 -*-
"""REQ-68 模板克隆发布（S3 主链）：每次发布 = copy 模板 docx → 填内容 → 换登记。

用法：python template_publish.py --flow <流程名> [--version <版本>] [--dry-run]
输出：最后一行 JSON {ok, doc_token, url, readback, ...}

- 只写内容：格式=模板副本自带（template_clone.fill_document）。
- 登记：data/registry.json[flow].doc_token/url/updated/history + data/feishu_docs.json 换新。
- --dry-run：只建副本+回读校验，随即删除副本，不动登记（演练用）。
"""
import argparse
import json
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import template_clone as tc  # noqa: E402
from _paths import data_dir  # noqa: E402


def _ddir():
    return Path(str(data_dir("data")))


def check_readback(rb):
    return (rb.get("root_children") == 25 and len(rb.get("tables") or []) == 4
            and rb.get("images") == 1 and rb.get("boards") == 0 and not rb.get("template_note_left")
            and rb.get("cells_with_blank_para", 0) == 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--flow", required=True)
    ap.add_argument("--version", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    ddir = _ddir()
    regp = ddir / "registry.json"
    reg = json.loads(regp.read_text(encoding="utf-8")) if regp.exists() else {"version": 1, "flows": {}}
    ent = (reg.get("flows") or {}).get(a.flow) or {}
    version = a.version or ent.get("version") or ""
    name = "%s流程文件" % a.flow
    old = ent.get("doc_token") or ""
    inplace = bool(old) and not a.dry_run
    if inplace:
        # 用户 2026-12-17 23:42：一个流程始终对应一份在线文档；同流程更新=就地同一 doc（URL 不变），
        # 只有新增流程（registry 无 doc_token）才 copy 模板新建。
        doc, url = old, (ent.get("url") or ("https://my.feishu.cn/docx/%s" % old))
        rb = tc.fill_document(doc, flow_name=a.flow)
    else:
        doc, url, rb = tc.build_from_template(name, a.flow)
    if not check_readback(rb):
        if not inplace:
            try:
                tc.delete_doc(doc)
            except Exception:
                pass
        print(json.dumps({"ok": False, "error": "模板副本回读校验未过", "readback": rb}, ensure_ascii=False))
        return 1
    if a.dry_run:
        d = tc.delete_doc(doc)
        print(json.dumps({"ok": True, "dry_run": True, "doc_token": doc, "deleted": d.get("code"),
                          "readback": rb}, ensure_ascii=False))
        return 0
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    hist = list(ent.get("history") or [])
    hist.append({"at": now, "backend": "feishu", "version": version})
    ent.update({"doc_token": doc, "url": url, "version": version, "backend": "feishu",
                "updated": now, "history": hist})
    reg.setdefault("flows", {})[a.flow] = ent
    regp.write_text(json.dumps(reg, ensure_ascii=False, indent=1), encoding="utf-8")
    fdp = ddir / "feishu_docs.json"
    fd = json.loads(fdp.read_text(encoding="utf-8")) if fdp.exists() else {}
    fd[a.flow] = {"doc": doc, "url": url, "title": name, "version": version, "updated": now}
    fdp.write_text(json.dumps(fd, ensure_ascii=False, indent=1), encoding="utf-8")
    # 形态事实（format 自检）以模板回读为准：H1×7 / 表 6 / 图 1（旧本地 docx 计数已不代表在线文档）
    (ddir / "template_last_publish.json").write_text(json.dumps(
        {"flow": a.flow, "doc_token": doc, "updated": now,
         "format": {"heads": rb.get("h1"), "tables": len(rb.get("tables") or []), "images": rb.get("images")}},
        ensure_ascii=False, indent=1), encoding="utf-8")
    _entry = {"doc_token": doc, "url": url, "version": version, "backend": "feishu",
              "updated": now, "history": hist}
    print(json.dumps({"ok": True, "doc_token": doc, "url": url, "mode": "template-clone", "entry": _entry,
                      "old_doc_token": old, "version": version, "updated": now, "readback": rb},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
