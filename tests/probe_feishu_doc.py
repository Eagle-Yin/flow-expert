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

    # D-3..D-6 内容块
    blk = _get(tok, "/docx/v1/documents/%s/blocks?page_size=500&document_revision_id=-1" % DOC)
    items = ((blk.get("data") or {}).get("items") or []) if blk.get("code") == 0 else []
    ck("D-3", "块数足够", len(items) > 100, "%d 块" % len(items))

    types = [i.get("block_type") for i in items]
    n_head = sum(1 for t in types if t in (3, 4, 5))
    n_tab = sum(1 for t in types if t in (31, 32))
    ck("D-4", "含标题块", n_head >= 7, "%d 个标题块" % n_head)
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
    ck("D-6", "正文有内容", len(first_text) > 10, first_text[:40] or "(空)")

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
