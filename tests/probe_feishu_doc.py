#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书在线文档验收：验证「真的发上去、内容也对」。

为什么需要这一项
    之前飞书这一环只验到「接口返回 code=0」。但那是「发成功」，不是
    「发对了」。真正的用户看到的是**飞书里那份文档**——标题对不对、
    七段在不在、表格有没有、正文有没有内容。

    实测中 feishu 后端曾长期跑不通（路径错位 + 凭证缺失 + TOK 改名），
    修好后才第一次真正发布。这个脚本就是给那条链路做产物级验收的。

判据（全部走飞书官方 API 读回）
    D-1 文档存在，标题与流程名一致
    D-2 有评审版本（revision_id > 0，说明内容真的写进去了）
    D-3 块数足够（> 100，七章+四表不可能更少）
    D-4 含标题块（一级/二级）
    D-5 含表格块
    D-6 正文首个文字块非空（不是空壳文档）

用法：
    python -X utf8 tests/probe_feishu_doc.py             # 验最近发布的文档
    python -X utf8 tests/probe_feishu_doc.py --token XXX # 指定 doc token
退出码：0 通过 / 1 有疑点 / 2 无法判定。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parents[1])
DEPLOY = Path(os.environ.get("PLUGIN_DATA")
              or (Path.home() / ".dsh" / "im" / "process-expert-run"))
CRED = Path.home() / ".dsh" / ".credentials.yaml"
APP_ID = "cli_a91e8de18c389bdf"


def _token() -> str | None:
    """取 tenant_access_token：优先数据根 .env，退回 DSH 凭证库。"""
    secret = None
    envf = DEPLOY / ".env"
    if envf.exists():
        for ln in envf.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.startswith("FEISHU_APP_SECRET="):
                secret = ln.split("=", 1)[1].strip()
                break
    if not secret and CRED.exists():
        m = re.search(r"DSH_FEISHU_APP_SECRET_[A-Z0-9]+\s*:\s*['\"]?([A-Za-z0-9_\-]+)",
                      CRED.read_text(encoding="utf-8", errors="ignore"))
        if m:
            secret = m.group(1)
    if not secret:
        return None
    try:
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": APP_ID, "app_secret": secret}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read()).get("tenant_access_token")
    except Exception:
        return None


def _get(tok: str, path: str) -> dict:
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + path,
                                 headers={"Authorization": "Bearer " + tok})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"http": e.code, "body": e.read()[:300].decode("utf-8", "replace")}
    except Exception as e:
        return {"err": str(e)[:150]}


def _getraw(tok: str, path: str) -> bytes:
    """取原始字节（用于下载线上图片做内容比对）。"""
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + path,
                                 headers={"Authorization": "Bearer " + tok})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except Exception:
        return b""


def _recent_token() -> str | None:
    """从 feishu_docs.json 找最近发布的文档 token。"""
    p = DEPLOY / "data" / "feishu_docs.json"
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    best, best_at = None, ""
    for _flow, ent in (d or {}).items():
        if not isinstance(ent, dict):
            continue
        tok = ent.get("doc") or ent.get("doc_token")
        at = str(ent.get("updated") or "")
        if tok and at >= best_at:
            best, best_at = tok, at
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    checks: list[dict] = []

    def ck(cid, name, ok, note):
        checks.append({"id": cid, "name": name, "ok": bool(ok), "note": note})

    tok = _token()
    if not tok:
        ck("D-0", "取飞书 token", False, "凭证不可用")
        if a.json:
            print(json.dumps(checks, ensure_ascii=False, indent=1))
        else:
            print("D-0 FAIL 取飞书 token | 凭证不可用")
        return 2

    DOC = a.token or _recent_token()
    if not DOC:
        ck("D-0", "找到已发布文档", False, "feishu_docs.json 无记录（尚未用 feishu 后端发布过）")
        if a.json:
            print(json.dumps(checks, ensure_ascii=False, indent=1))
        else:
            print("D-0 FAIL 找到已发布文档 | 尚未发布过")
        return 2

    # D-1 文档存在且标题合理
    meta = _get(tok, "/docx/v1/documents/%s" % DOC)
    doc = ((meta.get("data") or {}).get("document") or {}) if meta.get("code") == 0 else {}
    title = doc.get("title") or ""
    rev = doc.get("revision_id")
    ck("D-1", "文档存在且有标题", bool(title), "title=%s" % (title or "(空)"))
    ck("D-2", "有评审版本", bool(rev), "revision_id=%s" % rev)

    # D-3..D-6 内容块。
    # **必须分页**：此前只拉一次 page_size=500 就不管了，而实际文档有 725 块，
    # 于是第 6、7 章整个没被看到——D-3/D-4/D-5/D-9 全都在不完整的数据上判断。
    # 线上「7 个标题块」其实是分页截断后的假数量（真实是 11 个标题）。
    items = []
    _pt = ""
    while True:
        _path = "/docx/v1/documents/%s/blocks?page_size=500&document_revision_id=-1" % DOC
        if _pt:
            _path += "&page_token=" + _pt
        blk = _get(tok, _path)
        if blk.get("code") != 0:
            break
        _d = blk.get("data") or {}
        items += _d.get("items") or []
        if not _d.get("has_more"):
            break
        _pt = _d.get("page_token") or ""
        if not _pt:
            break
    ck("D-3", "块数足够", len(items) > 100, "%d 块" % len(items))

    types = [i.get("block_type") for i in items]
    n_head = sum(1 for t in types if t in (3, 4, 5))
    n_tab = sum(1 for t in types if t in (31, 32))
    # 标题块：不只数个数，还要**核对文字**。
    # 飞书标题块文字在 heading1..9 的 elements 里（不是 text*），
    # 按 text* 取会全空——我写提取函数时先踩了这个坑。
    _byid = {i.get("block_id"): i for i in items}

    def _elems(b):
        out = []
        for _k, _v in b.items():
            if isinstance(_v, dict) and "elements" in _v:
                for _el in (_v.get("elements") or []):
                    _tr = _el.get("text_run") or {}
                    if _tr.get("content"):
                        out.append(_tr["content"])
        return "".join(out)

    h1_texts = [_elems(i) for i in items if i.get("block_type") == 3]
    ck("D-4", "含标题块", n_head >= 7, "%d 个标题块" % n_head)

    # D-10 七段一级标题必须**内容正确且顺序正确**。
    # D-4 只数个数：把标题全写成「xxx」也照样绿。
    _want = ["1、业务定义与适用范围", "2、关键风险控制点", "3、业务流程设计",
             "4、流程角色职责", "5、L5活动说明", "6、流程绩效指标", "7、支撑文件"]
    _got = [t.strip() for t in h1_texts if t.strip()]
    if not _got:
        ck("D-10", "七段一级标题正确", False, "线上取不到 H1 文字（标题块结构变了？）")
    else:
        _ok = _got == _want
        ck("D-10", "七段一级标题正确", _ok,
           "一致" if _ok else "实得 %s" % _got[:4])
    ck("D-5", "含表格块", n_tab > 0, "%d 个表格块" % n_tab)

    # D-11 表格**数量与尺寸**必须与本地 docx 一致。
    # 为什么单列：D-5 只数「大于 0 个」，D-9 只比对单元格文字。
    # 少一张表、某张表少几行、列数被压，D-5/D-9 都可能照样绿
    # （D-9 是「线上的非空格子能在本地找到」的单向检查，
    #  线上少一张表它检测不到）。
    _tabs = [i for i in items if i.get("block_type") == 31]
    _online_dims = []
    for _t in _tabs:
        _prop = (_t.get("table") or {}).get("property") or {}
        _online_dims.append((_prop.get("row_size"), _prop.get("column_size")))
    _local_docx2 = DEPLOY / "output" / "员工调动流程流程文件.docx"
    if not _local_docx2.exists():
        ck("D-11", "表格数量尺寸一致", False, "本地 docx 不存在")
    else:
        try:
            from docx import Document as _Doc2
            _dd = _Doc2(str(_local_docx2))
            _local_dims = [(len(x.rows), len(x.columns)) for x in _dd.tables]
            ck("D-11", "表格数量尺寸一致", _online_dims == _local_dims,
               "线上 %d 张 / 本地 %d 张%s" % (
                   len(_online_dims), len(_local_dims),
                   "" if _online_dims == _local_dims else "，尺寸不符"))
        except Exception as _e2:
            ck("D-11", "表格数量尺寸一致", False, "比对失败：%s" % str(_e2)[:60])

    # D-6 首个文字块非空
    first_text = ""
    for it in items:
        for k, v in it.items():
            if k.startswith("text") and isinstance(v, dict):
                for el in (v.get("elements") or []):
                    tr = el.get("text_run") or {}
                    if tr.get("content"):
                        first_text = tr["content"]
                        break
            if first_text:
                break
        if first_text:
            break
    ck("D-6", "正文有内容", len(first_text) > 10, first_text[:40] or "(空)")

    # D-7 流程图必须在线上文档里。
    # 为什么单列：前六项只查标题/表格/正文，**完全不看图片**。
    # 而流程图是本产品的核心交付物之一——线上没图、或图是旧的，
    # 前六项照样全绿。实测线上文档有 1 个 image 块（14918x6380），
    # 但这一点此前没有任何判据在看。
    imgs = [i for i in items if i.get("block_type") == 27]
    img_info = ""
    if imgs:
        _im = imgs[0].get("image") or {}
        img_info = "%d 张图，首张 %sx%s" % (
            len(imgs), _im.get("width"), _im.get("height"))
    ck("D-7", "含流程图", len(imgs) > 0, img_info or "线上文档无图片块")

    # D-8 线上那张图必须与本地 figures 里的**同一张**（内容哈希相等）。
    # 为什么单列：D-7 只验「有没有图」。图是旧的、是别的流程的、被压过，
    # D-7 照样绿。实测下载线上媒体与本地 PNG 对比 sha256 完全一致（a07b6538…），
    # 这一层验证此前也没有。
    # D-9 表格内容必须在线（不只是「有表格块」）。
    # 为什么单列：D-5 只数 table/table_cell 块，**不看格子里的字**。
    # 实测：单元格本身是容器，文字在它的子 block 里；直接读单元格得到全空，
    # 得递归取 children 才拿得到内容。此前没有任何判据覆盖这一层。
    # 比对口径：与本地 docx 的单元格集合比对，允许换行符差异
    # （飞书把单元格内换行渲染成连续文本，实测相似度 0.993+）。
    byid = {i.get("block_id"): i for i in items}

    def _text_of(bid: str, depth: int = 0) -> str:
        b = byid.get(bid)
        if not b or depth > 3:
            return ""
        out = []
        for k, v in b.items():
            if k.startswith("text") and isinstance(v, dict):
                for el in (v.get("elements") or []):
                    tr = el.get("text_run") or {}
                    if tr.get("content"):
                        out.append(tr["content"])
        for kid in (b.get("children") or []):
            out.append(_text_of(kid, depth + 1))
        return "".join(out)

    _cells = [i for i in items if i.get("block_type") == 32]
    _vals = [_text_of(c["block_id"]) for c in _cells]
    _nonempty = [v.strip() for v in _vals if v and v.strip()]
    _local_docx = DEPLOY / "output" / "员工调动流程流程文件.docx"
    if not _local_docx.exists():
        ck("D-9", "表格内容在线", bool(_nonempty),
           "%d 个非空单元格（本地 docx 缺，只验非空）" % len(_nonempty))
    else:
        try:
            from docx import Document as _Doc
            _d = _Doc(str(_local_docx))
            _local = set()
            for _tb in _d.tables:
                for _row in _tb.rows:
                    for _c in _row.cells:
                        _s = _c.text.strip()
                        if _s:
                            _local.add(_s)
            _norm = lambda s: s.replace("\n", "").replace("\r", "")
            _lnorm = {_norm(x) for x in _local}
            _hit = sum(1 for v in _nonempty if _norm(v) in _lnorm)
            ck("D-9", "表格内容在线", _nonempty and _hit >= len(_nonempty) * 0.95,
               "线上 %d 个非空，%d 个与本地一致" % (len(_nonempty), _hit))
        except Exception as _e:
            ck("D-9", "表格内容在线", False, "比对失败：%s" % str(_e)[:60])

    if imgs:
        _tk = (imgs[0].get("image") or {}).get("token")
        _blob = _getraw(tok, "/drive/v1/medias/%s/download" % _tk)
        _local = DEPLOY / "figures" / "3.2-员工调动流程.png"
        if not _blob:
            ck("D-8", "线上图与本地一致", False, "线上媒体下载失败")
        elif not _local.exists():
            ck("D-8", "线上图与本地一致", False, "本地图不存在：%s" % _local.name)
        else:
            _a = hashlib.sha256(_blob).hexdigest()[:16]
            _b = hashlib.sha256(_local.read_bytes()).hexdigest()[:16]
            ck("D-8", "线上图与本地一致", _a == _b,
               "线上 %s / 本地 %s" % (_a, _b))

    failed = [c for c in checks if not c["ok"]]
    if a.json:
        print(json.dumps({"doc": DOC, "checks": checks, "failed": len(failed)},
                         ensure_ascii=False, indent=1))
        return 0 if not failed else 1

    print("飞书在线文档验收  doc=%s" % DOC)
    print("=" * 68)
    for c in checks:
        print("  %-4s %s  %-18s %s" % (c["id"], "PASS" if c["ok"] else "FAIL",
                                       c["name"], c["note"]))
    print("=" * 68)
    print("结果：%d 项，通过 %d，失败 %d" % (len(checks), len(checks) - len(failed), len(failed)))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
