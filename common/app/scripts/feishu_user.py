# -*- coding: utf-8 -*-
"""取飞书登录用户（2026-12-15 用户要求：「①取飞书登录用户」）。

背景：支撑文件「文件说明」的「拟制/修订责任人」列要写**当前用户**，
不是写死某个人名。

怎么拿（在本环境能用的路径）：

  ① 飞书 contact API（/contact/v3/users/{open_id}）→ **无权限**（41050 no user authority）
  ② /authen/v1/user_info → 需要 user_access_token（我们只有 tenant token）→ 不可用
  ③ **群成员 API**（/im/v1/chats → /im/v1/chats/{id}/members）→ 可用：
     群成员里 is_agent=False 的那位 = 用户本人（本机实测：ou_432f… 殷兵）
  ④ 兜底：data/hitl_state.json → step3_prev_confirmed.confirm_by（用户自己签过的名字）

用法：
  python feishu_user.py            # 打印当前用户（name）
  python feishu_user.py --json     # {"ok":true,"name":"殷兵","source":"chat_member",...}
  python feishu_user.py --selftest

返回 name 供 sheets 的「拟制/修订责任人」列写入。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

BASE = "https://open.feishu.cn/open-apis"


def _secret():
    """读 .credentials.yaml 里的 DSH_FEISHU_APP_SECRET_*（与 sheet_from_template 同源）。"""
    p = os.path.expanduser(r"~\.dsh\.credentials.yaml")
    try:
        import re
        t = open(p, encoding="utf-8", errors="ignore").read()
        m = re.search(r"DSH_FEISHU_APP_SECRET_[A-Z0-9]+\s*:\s*['\"]?([A-Za-z0-9_\-]+)", t)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _tok():
    import json as _j
    d = _j.dumps({"app_id": "cli_a91e8de18c389bdf", "app_secret": _secret()}).encode()
    req = urllib.request.Request(BASE + "/auth/v3/tenant_access_token/internal", data=d,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return _j.loads(r.read()).get("tenant_access_token", "")


def _get(path, tk):
    req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + tk})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def current_user():
    """返回 {"ok":bool,"name":str,"source":str,"open_id":str}。

    依次尝试：群成员 → hitl_state.confirm_by → 空。
    """
    tk = _tok()
    if tk:
        try:
            j = _get("/im/v1/chats?page_size=20", tk)
            for c in ((j.get("data") or {}).get("items") or []):
                cid = c.get("chat_id")
                if not cid:
                    continue
                jm = _get("/im/v1/chats/%s/members?page_size=20" % cid, tk)
                for it in ((jm.get("data") or {}).get("items") or []):
                    if it.get("is_agent"):
                        continue
                    nm = (it.get("name") or "").strip()
                    if nm:
                        return {"ok": True, "name": nm, "source": "chat_member",
                                "open_id": it.get("member_id", "")}
        except Exception:
            pass
    # 兜底：用户自己签过的 confirm_by
    try:
        from _paths import data_dir
        p = data_dir("data") / "hitl_state.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in ("step3_confirmed", "step3_prev_confirmed"):
            nm = ((d.get(k) or {}).get("confirm_by") or "").strip()
            if nm:
                return {"ok": True, "name": nm, "source": "hitl_state." + k, "open_id": ""}
    except Exception:
        pass
    return {"ok": False, "name": "", "source": "", "open_id": ""}


def selftest():
    r = current_user()
    if not r.get("ok") or not r.get("name"):
        print("SELFTEST FAIL 拿不到当前用户:", r)
        return 1
    print("SELFTEST PASS 当前用户=%s (%s)" % (r["name"], r["source"]))
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    r = current_user()
    if "--json" in sys.argv:
        print(json.dumps(r, ensure_ascii=False))
    else:
        print(r.get("name") or "")
    sys.exit(0 if r.get("ok") else 1)
