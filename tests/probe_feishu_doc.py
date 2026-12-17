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
from datetime import datetime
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


def _j_flow() -> str:
    """当前流程名（从 doc_content.json 的 l4_name 取，与渲染端同源）。"""
    import json as _jj
    _p = DEPLOY / "data" / "doc_content.json"
    try:
        return (_jj.loads(_p.read_text(encoding="utf-8")).get("l4_name") or "")
    except Exception:
        return ""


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
    # 按**解析后的时间**挑最新，不按字符串比较。
    # 历史缺陷：原用 `at >= best_at` 直接比字符串。两份注册表的时间格式
    # 曾不一致（feishu_docs 是 "%Y-%m-%d %H:%M"，registry 是 ISO 带 T），
    # 而 ' ' (32) < 'T' (84)——格式不同时比较结果与实际时间无关，只看格式。
    # 现在写入端已统一 ISO，这里再做一次解析，兼容历史遗留的旧格式。
    def _ts(s: str):
        s = (s or "").strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
                    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        return datetime.min

    best, best_at = None, datetime.min
    for _flow, ent in (d or {}).items():
        if not isinstance(ent, dict):
            continue
        tok = ent.get("doc") or ent.get("doc_token")
        _at = _ts(str(ent.get("updated") or ""))
        if tok and _at >= best_at:
            best, best_at = tok, _at
    return best


def _expected_multi() -> int | None:
    """按**当前数据**算应有多少个多段落单元格（不再拿历史 output docx 当基准）。

    历史缺陷：原来读 output/<流程>流程文件.docx，而那是 12-14 的旧稿（本地 56 格）；
    当前数据实际是 42 格 → D-12b 永远红（42/56）。产物不是事实源。
    口径与 render_docx 一致：
      · 三张内容表：xlsx 单元格（含表头行）值里有换行
      · KCP 表：doc_content.risk_controls 的 requirements >1 条时逐条「• 」成行 → 多段落
    """
    try:
        from openpyxl import load_workbook
        wbp = DEPLOY / "assets" / "流程文件模版.xlsx"
        if not wbp.exists():
            # 数据根 assets 是运行时副本（M1 起可删重建）→ 副本缺失回退仓库唯一源
            wbp = ROOT / "common" / "app" / "assets" / "流程文件模版.xlsx"
        wb = load_workbook(wbp, data_only=True)
        n = 0
        for sn in ("流程角色职责", "L5活动说明", "流程绩效指标"):
            ws = wb[sn]
            for row in ws.iter_rows(values_only=True):
                for v in row:
                    if v is not None and "\n" in str(v).strip():
                        n += 1
        dc = json.loads((DEPLOY / "data" / "doc_content.json").read_text(encoding="utf-8"))
        for rc in dc.get("risk_controls") or []:
            if len(rc.get("requirements") or []) > 1:
                n += 1
        return n
    except Exception:
        return None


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
    # D-11 线上文档里的超链接必须真的在、且指向 links.json 登记的地址。
    # 为什么单列：D-9 只查格子里有没有字；D-6 只看正文首段。
    # **正文里的两个引用链接**（3.1 场景清单 / 7.1 支撑文件）从来没人验过 ——
    # 如果同步时丢了 link 属性，块上的字还在，但用户点了没反应。
    _lk_p = DEPLOY / "data" / "links.json"
    if _lk_p.exists():
        try:
            _want_urls = set()
            _lk = json.loads(_lk_p.read_text(encoding="utf-8"))
            for _n, _e in (_lk.get("files") or {}).items():
                _u = (_e or {}).get("url")
                if _u:
                    _want_urls.add(_u)
            _got_urls = set()
            for _it in items:
                for _k, _v in _it.items():
                    if isinstance(_v, dict) and "elements" in _v:
                        for _el in (_v.get("elements") or []):
                            _tr = _el.get("text_run") or {}
                            _url = ((_tr.get("text_element_style") or {}).get("link") or {}).get("url")
                            if _url:
                                _got_urls.add(_url)
            _miss = _want_urls - _got_urls
            ck("D-11", "超链接指向已登记地址",
               bool(_want_urls) and not _miss,
               ("%d 个链接全部对得上" % len(_got_urls)) if not _miss
               else "缺 %d 个：%s" % (len(_miss), sorted(_miss)[:2]))
        except Exception as _e:
            ck("D-11", "超链接指向已登记地址", False, "比对失败：%s" % str(_e)[:60])
    else:
        ck("D-11", "超链接指向已登记地址", True, "跳过（本地无 links.json）")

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

    # D-9 表格必须有真实内容（**只看线上自身**，不与离线 docx 比对）。
    # 定位调整后：在线场景的交付物就是这份在线文档，离线 docx 只是导入用的
    # 中间文件、不是交付物。拿中间文件去校准交付物，等于把「导入器是否逐字
    # 复原」也当成产品要保证的事——那是重复工作，且必然要长期维护两边一致。
    byid9 = {i.get("block_id"): i for i in items}

    def _t9(bid: str, depth: int = 0) -> str:
        b = byid9.get(bid)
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
            out.append(_t9(kid, depth + 1))
        return "".join(out)

    _cells9 = [i for i in items if i.get("block_type") == 32]
    _ne9 = [_t9(c["block_id"]).strip() for c in _cells9]
    _ne9 = [x for x in _ne9 if x]
    # D-12 格式必须保留：标题加粗、单元格内换行（多条要求）不能被压平。
    # 为什么单列：D-9 只查「格子里有没有字」，**不查格式**。
    # 实测踩过：D-9 一开始以为线上表格是空的，查下去是单元格文字在子块里；
    # 同理，如果同步把多个段落压成一个，字还在但「• 1、… • 2、…」会连成一行，
    # 评审人看不清有几条 —— 而所有判据仍然全绿。
    _heads = [i for i in items if i.get("block_type") in (3, 4, 5)]
    _bold_n = 0
    for _h in _heads:
        for _k, _v in _h.items():
            if isinstance(_v, dict) and "elements" in _v:
                for _el in (_v.get("elements") or []):
                    _st = ((_el.get("text_run") or {}).get("text_element_style") or {})
                    if _st.get("bold"):
                        _bold_n += 1
    ck("D-12", "标题加粗保留", _heads and _bold_n >= len(_heads),
       "%d 个标题块，%d 个加粗" % (len(_heads), _bold_n))

    # 单元格内多段落：至少要有一定比例保留换行
    _multi = 0
    _cells_all = [i for i in items if i.get("block_type") == 32]
    for _c in _cells_all:
        _kids = (_c.get("children") or [])
        _paras = 0
        for _kid in _kids:
            _kb = _byid.get(_kid) or {}
            if _kb.get("block_type") == 2:
                _paras += 1
        if _paras > 1:
            _multi += 1
    # 阈值不能只写「>= 10」：若压平一半仍 > 10 会漏判。
    # 改为**按当前数据算期望的多段落单元格数**比对（允许 20% 损耗）——
    # 不再读历史 output docx（旧稿 56 ≠ 现数据 42，D-12b 永远红的根因）。
    _exp_multi = _expected_multi()
    if _exp_multi is not None and _exp_multi > 0:
        _ok = _multi >= _exp_multi * 0.8
        _note = "%d 个单元格多段落（按当前数据应 %d，允许损耗 20%%）" % (_multi, _exp_multi)
    else:
        _ok = _multi >= 10
        _note = "%d 个单元格保留多段落（共 %d）" % (_multi, len(_cells_all))
    ck("D-12b", "单元格换行保留", _ok, _note)

    ck("D-9", "表格有真实内容", len(_ne9) >= 100,
       "%d 个单元格有字（共 %d）" % (len(_ne9), len(_cells9)))

    # D-8 线上那张图必须是**真实可下载的成图**（只看线上自身）。
    # 定位调整后不再拿离线 PNG 比哈希：那是导入流程的内部一致性问题，
    # 不是交付物正确性。判据只需确认「线上图能下载、尺寸像一张成图」。
    if imgs:
        _tk = (imgs[0].get("image") or {}).get("token")
        _im0 = imgs[0].get("image") or {}
        _w, _h = _im0.get("width") or 0, _im0.get("height") or 0
        _blob = _getraw(tok, "/drive/v1/medias/%s/download" % _tk) if _tk else b""
        # **按实际图片像素判断，不按块属性尺寸**。
        # 实测：块的 width/height 是**显示尺寸**（737x315），
        # 而实际图片是 14918x6380、804638 字节 —— 用块属性判会把好图判成不合格。
        _rw = _rh = 0
        if _blob:
            try:
                from io import BytesIO
                from PIL import Image
                with Image.open(BytesIO(_blob)) as _im:
                    _rw, _rh = _im.size
            except Exception:
                pass
        _ok8 = bool(_blob) and _rw >= 800 and _rh >= 400
        ck("D-8", "线上图可下载且成图", _ok8,
           ("%d 字节，实际 %sx%s（块显示 %sx%s）" % (len(_blob), _rw, _rh, _w, _h))
           if _blob else "下载失败")
    else:
        ck("D-8", "线上图可下载且成图", False, "线上无图")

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
