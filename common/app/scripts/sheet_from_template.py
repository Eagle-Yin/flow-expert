# -*- coding: utf-8 -*-
"""按兵哥给的模板原样复制，生成一套流程配套在线表（场景清单 + 支撑文件）。

模板 -> 复制（页签/页签名/列/列名/底色/下拉全部随复制保留）-> 清空数据区 -> 写本流程数据 -> 合并/列宽。
数据源：assets/流程文件模版.xlsx（场景清单、L5 活动）；data/doc_content.json（L4 名与版本）。
"""
import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
import time
import json
import os
import sys
import urllib.request
from pathlib import Path

from openpyxl import load_workbook

from _paths import data_dir
PKG = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG / "scripts"))
import parse_workbook as pw  # noqa: E402

BASE = "https://open.feishu.cn/open-apis"
_cands = [p for p in env_candidates()] + [PKG.parents[1] / ".env"]
# 只选**真实存在且含所需键**的候选；一个都没有时给 None，由调用方报明确错误，
# 不要拿一个不存在的路径去 read_text（会抛 FileNotFoundError，掩盖真正原因）。
ENV_FILE = next((c for c in _cands
                 if c.exists() and "FEISHU_APP_ID" in c.read_text(encoding="utf-8", errors="ignore")),
                None)
# **2026-12-15 用户指令**：模板改为用户手改的这张（他调过列宽/下拉 sqref）。
# 原 XOjmsIxblhQuOetLFYscX7xXnuJ（wiki 模板）是旧的 → 复制出来样式不对。
TPL_SUPPORT = "XOjmsIxblhQuOetLFYscX7xXnuJ"      # wiki KPSBwU6vCiycVrkq9jGcjQIDnwK（用户 2026-12-15 纠正：这才是模板）
TPL_SCENE = "VdyNsq17Rh4nHjtk385cPYTSnAc"        # wiki KgH9wYUCnit2rykx1IpcD7TKnBb

env = {}
if ENV_FILE is None:
    # 没有可用凭证文件时不要崩：后面按需报「缺凭证」的明确错误，
    # 而不是在 import 期抛 FileNotFoundError（那条信息看不出真正原因）。
    pass
else:
    for line in open(ENV_FILE, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v.strip()
OWNER = env.get("FEISHU_OWNER_OPEN_ID", "")

CFG = json.loads((data_dir("data") / "doc_content.json").read_text(encoding="utf-8"))
LINKS = json.loads((data_dir("data") / "links.json").read_text(encoding="utf-8"))
L4 = CFG["l4_name"]
STREAM = L4[:-2] if L4.endswith("流程") else L4   # 表名前缀用流程名（不带“流程”二字）
VER = CFG["doc_version"]
_WB_SRC = (data_dir("assets") / "流程文件模版.xlsx")
if not _WB_SRC.exists():
    _WB_SRC = PKG / "assets" / "流程文件模版.xlsx"
WB = load_workbook(_WB_SRC, data_only=True)
SCENE = pw.parse_scene(WB["流程场景清单"])
ACTS = SCENE["activities_definition"]


def api(path, data=None, token=None, method=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(BASE + path, data=body, method=method or ("POST" if body else "GET"))
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        return json.load(urllib.request.urlopen(req, timeout=90))
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"code": -1, "msg": raw[:300]}


_TOK = None
_FOLDER = None


def _require_env() -> None:
    """缺凭证时给出**可操作的明确错误**，不要抛 KeyError 之类看不出原因的东西。"""
    miss = [k for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET") if not env.get(k)]
    if miss:
        raise RuntimeError(
            "缺少在线文档凭证 %s。请在宿主工作区放一个 .env（由 host_paths.env_candidates() "
            "给出候选位置）。交付形态只有在线文档一种。" % ", ".join(miss))


def tok() -> str:
    """按需取 tenant_access_token。

    不要写成模块级常量：导入期就发网络请求会让「只是 import 一下」的调用
    （如自检扫源码）因为缺凭证直接崩，掩盖真正原因。
    """
    global _TOK
    if _TOK is None:
        _require_env()
        _TOK = api("/auth/v3/tenant_access_token/internal",
                   {"app_id": env["FEISHU_APP_ID"],
                    "app_secret": env["FEISHU_APP_SECRET"]})["tenant_access_token"]
    return _TOK


def folder() -> str:
    global _FOLDER
    if _FOLDER is None:
        _FOLDER = api("/drive/explorer/v2/root_folder/meta", token=tok())["data"]["token"]
    return _FOLDER


def copy_tpl(tpl, name, force=False):
    """同名已存在就复用，避免重复复制（应用无删除权限）。带版本后缀（…Vx.yy）的也算同名。

    force=True：**不复用，强制从 tpl 复制一份新的**（2026-12-15 用户指令：
      模板换成 wiki 那张（XOjms…）后，旧的同名表 G32dsi… 还是旧模板的产物；
      复用它 = 沿用错误格式 → 必须从 wiki 模板重新 copy 一张）。
    """
    if not force:
        for f in (api("/drive/v1/files?folder_token=%s&page_size=200" % folder(), token=tok()).get("data") or {}).get("files", []):
            if f["type"] == "sheet" and (f["name"] == name or f["name"].startswith(name + "V")):
                return f["token"], "https://my.feishu.cn/sheets/" + f["token"]
    r = api("/drive/v1/files/%s/copy" % tpl,
            {"name": name, "folder_token": folder(), "type": "sheet"}, token=tok())
    assert r.get("code") == 0, r
    f = r["data"]["file"]
    return f["token"], f.get("url") or "https://my.feishu.cn/sheets/" + f["token"]


def tabs(token, tries=15, wait=2):
    """刚复制出的表 ContentMeta 还在处理（601124041），需等待就绪。"""
    q = {}
    for _ in range(tries):
        q = api("/sheets/v3/spreadsheets/%s/sheets/query" % token, token=tok())
        if q.get("code") == 0:
            return {s["title"]: s for s in q["data"]["sheets"]}
        if q.get("code") in (601124041, 1061045, 90224):
            time.sleep(wait)
            continue
        break
    assert q.get("code") == 0, q


def put(token, ranges):
    vr = [{"range": r, "values": v} for r, v in ranges]
    w = api("/sheets/v2/spreadsheets/%s/values_batch_update" % token, {"valueRanges": vr}, token=tok())
    assert w.get("code") == 0, w


def _addr(rng):
    """'sid!A2:L60' -> (col0, row0, col1, row1) 零基"""
    body = rng.split("!")[1]
    a, b = body.split(":")
    def rc(x):
        letters = "".join(c for c in x if c.isalpha())
        col = 0
        for ch in letters:
            col = col * 26 + ord(ch) - 64
        return col - 1, int("".join(c for c in x if c.isdigit())) - 1
    return rc(a) + rc(b)


def blank(token, ranges):
    """把数据区写成空串：保留格式与下拉，只清内容。"""
    vr = []
    for r in ranges:
        c0, r0, c1, r1 = _addr(r)
        vr.append({"range": r, "values": [[""] * (c1 - c0 + 1) for _ in range(r1 - r0 + 1)]})
    w = api("/sheets/v2/spreadsheets/%s/values_batch_update" % token, {"valueRanges": vr}, token=tok())
    assert w.get("code") == 0, w


def drop_tabs(token, keep_sid, keep_name):
    """模板复制会带来别的页签：只留数据页，其余删掉，页签改回标准名。接口不对会静默 404，必须验返回码。"""
    def batch(reqs):
        r = api("/sheets/v2/spreadsheets/%s/sheets_batch_update" % token, {"requests": reqs}, token=tok(), method="POST")
        assert r.get("code") == 0, r
        return r

    for meta in list(tabs(token).values()):
        sid = meta.get("sheet_id")
        if sid and sid != keep_sid:
            batch([{"deleteSheet": {"sheetId": sid}}])
    for meta in tabs(token).values():
        if meta.get("sheet_id") == keep_sid and keep_name and meta.get("title") != keep_name:
            batch([{"updateSheet": {"properties": {"sheetId": keep_sid, "title": keep_name}}}])


def unfreeze(token, sheet_id):
    """取消模板继承的冻结行列（兵哥 2026-12-08 定：场景清单表不冻结）。"""
    r = api("/sheets/v2/spreadsheets/%s/sheets_batch_update" % token,
            {"requests": [{"updateSheet": {"properties": {"sheetId": sheet_id,
                                                         "frozenRowCount": 0, "frozenColCount": 0}}}]},
            token=tok(), method="POST")
    assert r.get("code") == 0, r


def add_cols(token, sheet_id, n):
    if n <= 0:
        return
    r = api("/sheets/v2/spreadsheets/%s/dimension_range" % token, {"dimension": {
        "sheetId": sheet_id, "majorDimension": "COLUMNS", "length": n}}, token=tok())
    assert r.get("code") == 0, r


def unmerge_all(token, sheet_id):
    """模板自带的合并格先拆掉：不拆就写值，落在合并区内的值会被吞掉并整体左移。"""
    q = api("/sheets/v3/spreadsheets/%s/sheets/query" % token, token=tok())
    sh = [x for x in q["data"]["sheets"] if x["sheet_id"] == sheet_id][0]
    from openpyxl.utils import get_column_letter as _gl
    for m in sh.get("merges") or []:
        rg = "%s!%s%d:%s%d" % (sheet_id, _gl(m["start_column_index"] + 1), m["start_row_index"] + 1,
                               _gl(m["end_column_index"] + 1), m["end_row_index"] + 1)
        # 正确入口是 POST /unmerge_cells（DELETE /merge_cells 是 404，旧写法等于没拆）
        r = api("/sheets/v2/spreadsheets/%s/unmerge_cells" % token, {"range": rg}, token=tok())
        assert r.get("code") in (0, 91402), ("unmerge 失败", rg, r)


def merge(token, rg):
    r = api("/sheets/v2/spreadsheets/%s/merge_cells" % token,
            {"range": rg, "mergeType": "MERGE_ALL"}, token=tok())
    if r.get("code") != 0:
        print("merge %s -> %s %s" % (rg, r.get("code"), r.get("msg")), file=sys.stderr)


def widths(token, sheet_id, px, groups=()):
    """列宽按内容给：px 按列顺序，行高不动。

    飞书 dimension_range 的 startIndex/endIndex 是 1-based 闭区间（0 会报 90202）。
    被组头合并覆盖的列（如场景表 C1:D1）必须整段一次下发，单列 PUT 回 code 0 但宽度不变。
    """
    skip = set()
    for a, b in groups:                      # 1-based 闭区间 [a, b]
        w = int(max(px[a - 1:b]))
        r = api("/sheets/v2/spreadsheets/%s/dimension_range" % token,
                {"dimension": {"sheetId": sheet_id, "majorDimension": "COLUMNS",
                               "startIndex": a, "endIndex": b},
                 "dimensionProperties": {"visible": True, "pixelSize": w, "fixedSize": w}},
                token=tok(), method="PUT")
        assert r.get("code") == 0, (a, b, w, r)
        skip.update(range(a, b + 1))
    for i, w in enumerate(px):
        if (i + 1) in skip:
            continue
        r = api("/sheets/v2/spreadsheets/%s/dimension_range" % token,
                {"dimension": {"sheetId": sheet_id, "majorDimension": "COLUMNS",
                               "startIndex": i + 1, "endIndex": i + 1},
                 # 必须带 fixedSize，只给 pixelSize 时接口回 code 0 但宽度不变
                 "dimensionProperties": {"visible": True, "pixelSize": int(w), "fixedSize": int(w)}},
                token=tok(), method="PUT")
        assert r.get("code") == 0, (i, w, r)


def disp(s):
    return sum(2 if ord(c) > 0x2E80 else 1 for c in str(s or ""))


def auto_px(cols_values, min_px=60, max_px=420):
    out = []
    for col in cols_values:
        m = max([disp(c) for c in col] + [3])
        out.append(min(max_px, max(min_px, 15 * m + 18)))
    return out


def grant(token, kind="sheet"):
    """给**用户**（FEISHU_OWNER_OPEN_ID）授 full_access —— 2026-12-16 用户实测：
    「流程文件及其流程支撑文件，仍未默认给用户编辑权限」。

    根因：.env 里没有 FEISHU_OWNER_OPEN_ID → OWNER="" → member_id 为空 → 接口报错，
    但旧代码**只看 code 不报**，于是线上只剩 appid 一个 full_access，用户只有只读。
    现在：OWNER 为空 → 直接报出「缺 FEISHU_OWNER_OPEN_ID」；返回 code!=0 → 打印 msg。
    kind: sheet / docx（飞书权限 API 的 type 参数）。
    """
    if not OWNER:
        print("grant: 缺 FEISHU_OWNER_OPEN_ID（.env 未配）→ 无法给用户授编辑权", file=sys.stderr)
        return -1
    p = api("/drive/v1/permissions/%s/members?type=%s" % (token, kind),
            {"member_type": "openid", "member_id": OWNER, "perm": "full_access"}, token=tok())
    if p.get("code") not in (0, None):
        print("grant %s 失败：%s" % (token[:12], str(p.get("msg"))[:80]), file=sys.stderr)
    return p.get("code")


def fill_from_xlsx(token, t, keep_template=False):
    # keep_template=True：**模板（wiki）复制后格式已对，不再下发样式** ——
    # 2026-12-15 用户实测：「表格模板（列名、宽度、颜色、粗细、居中）还是改错」
    # 根因：fill_from_xlsx 又按 源表 xlsx 的 width 做 px 换算（width*7.5）复盖了
    # 复制来的原宽（缩成 ~0.8 倍：12.1→9.6，64.7→54.0）；表头色也按本地 xlsx
    # 的灰纸盖成灰（wiki 模板是红：BI C00000 / L6 D83931 / 规则 C00000）。
    # 开关为真时 **只写值 + 填空白**（_fill_down_blanks），不动任何格式。

    """把 assets/流程支撑文件.xlsx 的四个页签整表写进线上表。

    内容一律来自源表（唯一事实源）；引擎只搬运，不拼内容——早先版本在这里手工拼「文件说明」
    并把子表地址写进「当前版本」列，结果 BI 清单与业务规则整页是空的。
    """
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter as col
    book = data_dir("assets") / "流程支撑文件.xlsx"
    if not book.exists():
        book = PKG / "assets" / "流程支撑文件.xlsx"
    if not book.exists():
        return {"filled": 0, "why": "源表不存在"}
    wb = load_workbook(book, data_only=True)
    # **拟制/修订责任人 = 当前飞书登录用户**（2026-12-15 用户要求「①取飞书登录用户」）。
    # 取不到就保持源表原值（不写空）。
    try:
        import feishu_user as _fu
        _op = (_fu.current_user() or {}).get("name") or ""
    except Exception:
        _op = ""
    vr = []
    for n in ("文件说明", "1、BI清单", "2、L6清单", "3、业务规则"):
        rows = [["" if c is None else (c.strftime("%Y-%m-%d") if hasattr(c, "strftime") else str(c).strip())
                 for c in r] for r in wb[n].iter_rows(values_only=True)]
        while rows and not any(x for x in rows[-1]):
            rows.pop()          # 只去尾部空行；中间空行是模板合并区的占位行，删掉会让整表上移错位
        if not rows:
            continue
        nc = max(len(r) for r in rows)
        # 文件说明：第3列「拟制/修订责任人」= 当前用户（_op）；表头行不动
        if n == "文件说明" and _op:
            for _row in rows:
                if len(_row) > 2 and _row[2] not in ("", "拟制/修订责任人"):
                    _row[2] = _op
        vr.append({"range": "%s!A1:%s%d" % (t[n]["sheet_id"], col(nc), len(rows)), "values": rows})
        # **清掉源表行数之外的旧行**（实测：L6 线上还残留 016/017 两行旧数据，
        # 源表只有 001-015 十八行；只写 A1:M18 覆盖不到 19-22 行）。
        # 把 len(rows)+1 起写到 200 行的空串，整表与源表完全一致。
        _tail_from = len(rows) + 1
        if _tail_from <= 200:
            vr.append({"range": "%s!A%d:%s200" % (t[n]["sheet_id"], _tail_from, col(nc)),
                       "values": [[""] * nc for _ in range(201 - _tail_from)]})
    api("/sheets/v2/spreadsheets/%s/values_batch_update" % token,
        {"valueRanges": vr}, token=tok(), method="POST")

    # **删掉线上超出模板列数的列**（2026-12-15 用户要求删列后的必然后果）。
    # 第一版写成「把模板之后的列写空到 Z」——**那是错的**：
    # 实测线上列数被撑到 26 列（空列一大堆），用户看到「少了很多东西，且改错了」。
    # 正确做法是 DELETE dimension_range 把超出的列**删掉**，
    # 让线上列数与源表一致（5 / 13 / 13 / 6）。
    # 失败要报出来：不能静默继续（否则线上列数不对也没人知道）。
    _q = api("/sheets/v3/spreadsheets/%s/sheets/query" % token, token=tok())
    _cur = {s.get("title"): ((s.get("grid_properties") or {}).get("column_count"))
            for s in ((_q.get("data") or {}).get("sheets") or [])}
    for n in ("文件说明", "1、BI清单", "2、L6清单", "3、业务规则"):
        if n not in _cur or _cur[n] is None:
            continue
        _want = wb[n].max_column          # 源表列数
        if _cur[n] > _want:
            _r = api("/sheets/v2/spreadsheets/%s/dimension_range" % token,
                     {"dimension": {"sheetId": t[n]["sheet_id"],
                                    "majorDimension": "COLUMNS",
                                    "startIndex": _want + 1,
                                    "endIndex": _cur[n]}}, token=tok(), method="DELETE")
            if _r.get("code") not in (0, None):
                print("删列 %s 失败：%s" % (n, _r.get("msg")), file=sys.stderr)

    if keep_template:
        # 模板（wiki）复制后 widths/表头样式已对 → **不动 widths/styles**。
        # 但 **合并区必须换成 assets 的**：wiki 模板那份的合并区按模板自己的行
        # 分段（76/40 行）分好组，套到本流程 31/18 行的数据上就是错的
        # （实测得到 39/29 merges = 模板原分组）。
        # 所以这里只做「unmerge 模板自带 → merge assets 的合并区」。
        from openpyxl import load_workbook as _lw
        _wbf = _lw(book)
        fmt = {"merged": 0}
        for n in ("文件说明", "1、BI清单", "2、L6清单", "3、业务规则"):
            if n not in t:
                continue
            sid = t[n]["sheet_id"]
            wsn = _wbf[n]
            _mq = api("/sheets/v3/spreadsheets/%s/sheets/query" % token, token=tok())
            _msh = [x for x in ((_mq.get("data") or {}).get("sheets") or [])
                    if x.get("sheet_id") == sid]
            for _m in ((_msh[0].get("merges") or []) if _msh else []):
                from openpyxl.utils import get_column_letter as _gl3
                _rg = "%s!%s%d:%s%d" % (sid, _gl3(_m["start_column_index"] + 1),
                                        _m["start_row_index"] + 1,
                                        _gl3(_m["end_column_index"] + 1),
                                        _m["end_row_index"] + 1)
                _ur = api("/sheets/v2/spreadsheets/%s/unmerge_cells" % token,
                          {"range": _rg}, token=tok(), method="POST")
                if _ur.get("code") not in (0, 91402):
                    print("unmerge %s -> %s" % (_rg, str(_ur.get("msg"))[:50]), file=sys.stderr)
            # **不再用 assets 的 merged_cells**（那只有 9/4 个，D 列等没合）→
            # 改用**固定规则**（MERGE_GROUP_COLS：BI 的 B/C/D、L6 的 A/B/C）
            # 按同值连续段自动合并（_auto_merge_groups，在 unmerge 之后调）。
        _nm = _auto_merge_groups(token, t, wb)
        fmt["merged"] = fmt.get("merged", 0) + _nm
        _prune_extra_dv(token, t, wb)   # 删掉 assets 里已没有的下拉(误设)
        _fill_down_blanks(token, t, wb)
        _delete_trailing_blank_rows(token, t, wb)   # 删尾部空行（用户：还有空白行没删）
        return {"filled": len(vr), "format": fmt}

    # **格式必须跟着源表一起下发**。历史缺陷：这里只写值，列宽与合并区
    # 「随 wiki 模板复制而来，引擎不再猜」—— 而 wiki 模板是默认列宽、
    # 默认无合并，于是线上「文件说明」页签与源表长得完全不一样
    # （实测线上 columnWidths 0 条、merges 空，而源表有 11 个合并区）。
    fmt = {"merged": 0, "widths": 0}
    wb_f = load_workbook(book)
    for n in ("文件说明", "1、BI清单", "2、L6清单", "3、业务规则"):
        if n not in t:
            continue
        sid = t[n]["sheet_id"]
        ws = wb_f[n]
        # **清掉线上现有合并区**：原来这里调 `merges_clear` —— 那是个
        # **404 不存在的接口**，还被 try/except 吞掉 → 一直没清。
        # 上一轮我加的那些合并（BI 49）就因此留在线上。
        # 正确入口：POST /unmerge_cells（逐区域），参见 unmerge_all()。
        _mq = api("/sheets/v3/spreadsheets/%s/sheets/query" % token, token=tok())
        _msh = [x for x in ((_mq.get("data") or {}).get("sheets") or [])
                if x.get("sheet_id") == sid]
        for _m in ((_msh[0].get("merges") or []) if _msh else []):
            from openpyxl.utils import get_column_letter as _gl2
            _rg = "%s!%s%d:%s%d" % (sid, _gl2(_m["start_column_index"] + 1),
                                    _m["start_row_index"] + 1,
                                    _gl2(_m["end_column_index"] + 1),
                                    _m["end_row_index"] + 1)
            _ur = api("/sheets/v2/spreadsheets/%s/unmerge_cells" % token,
                      {"range": _rg}, token=tok(), method="POST")
            if _ur.get("code") not in (0, 91402):
                print("unmerge %s -> %s" % (_rg, str(_ur.get("msg"))[:50]), file=sys.stderr)
        # 合并区逐个下发：merge_cells 的 range 只接受一个区域。
        # **必须带 mergeType**（不加回 code 9999「Missing required parameter: MergeType」），
        # 而这里从不检查返回码 → 之前「回 code 0 其实没合并」。
        # 实测线上 merges 掉到 1（只有 _add_merge_groups 补的那些生效）。
        for mr in sorted(str(r) for r in ws.merged_cells.ranges):
            _r = api("/sheets/v2/spreadsheets/%s/merge_cells" % token,
                     {"range": "%s!%s" % (sid, mr), "mergeType": "MERGE_ALL"},
                     token=tok(), method="POST")
            if _r.get("code") == 0:
                fmt["merged"] += 1
            else:
                print("合并 %s 失败：%s" % (mr, str(_r.get("msg"))[:70]), file=sys.stderr)
        # widths() 按列序取 px，必须给全列；没有显式宽度的用 Excel 默认 8.43
        px = []
        for c in range(1, ws.max_column + 1):
            d = ws.column_dimensions.get(col(c))
            w = d.width if (d is not None and d.width) else 8.43
            px.append(int(round(float(w) * 7.5)))
        if px:
            widths(token, sid, px)
            fmt["widths"] += len(px)

        # **样式必须从源表读出来后下发**（2026-12-15 用户反馈：
        # 「拟制/修订说明」列没有与其他列一样加粗+居中+灰色背景；
        # 3 页签最后一列格式与其他列不同）。
        # 根因：fill_from_xlsx 一直只写值 + 列宽 + 合并，**从未下发样式** ——
        # 于是线上支撑文件四个页签的「加粗/居中/底色」全是 wiki 默认，
        # 与源表长得完全不同。style_scene 只对场景清单用过，支撑文件没接。
        # 这里从源表逐格读 font.bold / alignment.horizontal / fill.fgColor，
        # 译成飞书 style 对象后经 style_cells 下发（它按 8 列切段防截断）。
        _st = _push_support_styles(token, sid, ws, fmt)
        fmt["styles"] = fmt.get("styles", 0) + _st
    # **按用户要求「能合并就合并、做不到就不合并、但不能为空」补合并**
    # （2026-12-15 对三个数据页签的反馈：「修改优化都不对，重新来」）。
    # 现状：B/C 有合并，D（属性字段分类）等列只有组首行有值、下面留空、也没合并。
    _fill_down_blanks(token, t, wb)
    _push_empty_merges(token, t, wb_f, fmt)
    return {"filled": len(vr), "format": fmt}


def _push_support_styles(token, sid, ws, fmt):
    """把源表（openpyxl 读到的）样式译成飞书 style 并下发。返回下发请求数。"""
    _H = {"center": 1, "left": 0, "right": 2}     # 飞书 hAlign：0 左 1 中 2 右
    _V = {"top": 0, "center": 1, "bottom": 2}
    n = 0
    # 逐行下发（单行 × 最多 8 列/段，style_cells 内部切段）
    for r in range(1, ws.max_row + 1):
        # 这一行所有列有样式的拼成一个 st 对象（同一样式整行下发最省）
        st = None
        for c in range(1, ws.max_column + 1):
            cell = ws.cell(r, c)
            cur = {}
            if cell.font and cell.font.bold:
                cur["font"] = {"bold": True}
            if cell.alignment and cell.alignment.horizontal:
                cur["hAlign"] = _H.get(cell.alignment.horizontal, 1)
                cur["vAlign"] = _V.get(cell.alignment.vertical or "center", 1)
            if cell.alignment and cell.alignment.wrap_text:
                cur["wrap"] = 2
            if cell.fill and cell.fill.fill_type == "solid":
                fg = cell.fill.fgColor
                rgb = getattr(fg, "rgb", None)
                if rgb and isinstance(rgb, str):
                    cur["backColor"] = "#" + rgb[-6:]
            if cur:
                st = st or {}
                st.update(cur)
        if st:
            style_cells(token, sid, "A%d:%s%d" % (r, _col_letter(ws.max_column), r), st)
            n += 1
    return n


def _col_letter(n):
    from openpyxl.utils import get_column_letter
    return get_column_letter(n)


REG_ONE = str(data_dir("data") / "template_sheets.json")


def guard_one(kind):
    """一个流程一份文件：注册表里已有这张表就拒绝再复制一份。"""
    if "--allow-new" in sys.argv:
        return
    try:
        with open(REG_ONE, encoding="utf-8") as f:
            ent = (json.load(f) or {}).get(kind) or {}
    except Exception:
        return
    if ent.get("token"):
        raise SystemExit("%s 已存在（%s）：一个流程只留一份。就地更新用 update_sheets.py 指向这个 token；"
                         "确要另建一份加 --allow-new，并在注册表里换掉旧指针。" % (kind, ent.get("url")))


def build_support():
    guard_one("流程支撑文件")
    # **2026-12-15 用户纠正模板源为 wiki 那张（XOjms…）后：**
    # 旧同名表 G32dsi… 是「按错的模板」生成的产物，不能复用 —— 要从 wiki 模板
    # 重新复制一份（force=True）。名字带 V2，避免与旧表撞名。
    token, url = copy_tpl(TPL_SUPPORT, "%s流程支撑文件V2" % STREAM, force=True)
    t = tabs(token)
    blank(token, ["%s!A3:G30" % t["文件说明"]["sheet_id"],
                  "%s!A2:L60" % t["1、BI清单"]["sheet_id"],
                  "%s!A2:L200" % t["2、L6清单"]["sheet_id"],
                  "%s!A2:F60" % t["3、业务规则"]["sheet_id"]])
    # 内容一律来自源表 assets/流程支撑文件.xlsx（唯一事实源）；列宽随 wiki 模板复制而来，引擎不再猜
    # 2026-12-15：模板从 wiki 复制后格式已对 → keep_template=True，
    # 不再按 assets 的 width 重算 px 覆盖（那会把列宽再缩 0.8 倍）。
    filled = fill_from_xlsx(token, t, keep_template=True)
    return {"token": token, "url": url, "perm": grant(token), "tabs": list(t),
            "l5_rows": len(ACTS), "filled": filled}



def row_heights(token, sid, spec):
    """按下发文本的行数定行高（飞书没有「自动行高」接口）。spec：{行号: 像素}。"""
    for r, px in spec.items():
        api("/sheets/v2/spreadsheets/%s/dimension_range" % token,
            {"dimension": {"sheetId": sid, "majorDimension": "ROWS",
                           "startIndex": r, "endIndex": r},
             "dimensionProperties": {"visible": True, "pixelSize": px, "fixedSize": px}},
            token=tok(), method="PUT")


def style_cells(token, sid, rg, style):
    """按 8 列切段下发：一次跨整行所有列的样式请求会被服务端静默截断，末尾几列拿不到样式。"""
    import re
    from openpyxl.utils import column_index_from_string as ci, get_column_letter as gl
    m = re.match(r"([A-Z]+)(\d+):([A-Z]+)(\d+)$", rg)
    if not m:
        segs = [rg]
    else:
        c1, r1, c2, r2 = m.group(1), m.group(2), m.group(3), m.group(4)
        segs = ["%s%s:%s%s" % (gl(a), r1, gl(min(a + 7, ci(c2))), r2)
                for a in range(ci(c1), ci(c2) + 1, 8)]
    for seg in segs:
        r = api("/sheets/v2/spreadsheets/%s/style" % token,
                {"appendStyle": {"range": "%s!%s" % (sid, seg), "style": style}},
                token=tok(), method="PUT")
        if r.get("code") not in (0, None):
            print("style %s: %s" % (seg, r.get("msg")), file=sys.stderr)
            continue
        # **code 0 不等于生效**（错题集 E01）——style 接口的成功返回里带
        # `data.updates.updatedCells`；实测一次正常写入是 5（A2:E2 五格）。
        # 若它为 0，说明这次样式压根没落到格子上（如范围写错/被截断），
        # 必须报出来而不是静默通过 —— 否则「样式没生效」会被当成功。
        _up = ((r.get("data") or {}).get("updates") or {})
        _n = _up.get("updatedCells")
        if _n in (0, None):
            print("style %s: updatedCells=%s（样式未生效）" % (seg, _n), file=sys.stderr)


def style_scene(token, sid, last, nrow):
    """照模板的底色与对齐：标题两行 DEE0E3 加粗居中、子表头行 F8F9FA 居中、数据居中折行，场景名称列加粗靠左。

    一次请求跨行跨列会被服务端静默截断（回 code 0、部分单元格拿不到样式），
    所以按「单行 × 最多 8 列」下发：行数 × 段数就是请求数，慢但每格都真拿到样式。
    """
    box = {"borderType": "FULL_BORDER", "borderColor": "#000000"}   # 模板每格四边细黑框
    # bold 只能走 font 对象下发：扁平的 bold 字段接口回 code 0 但从不落盘（本轮实测），
    # 之前「第 2 行活动名没加粗」就是它被判成成功、实际没生效。
    head = dict(box, hAlign=1, vAlign=1, wrap=2, font={"bold": True})
    sub = dict(box, hAlign=1, vAlign=1, wrap=2)
    for r in range(1, nrow + 1):
        if r <= 2:
            st = dict(head, backColor="#DEE0E3")
        elif r == 3:
            st = dict(sub, backColor="#F8F9FA")
        else:
            st = sub
        style_cells(token, sid, "A%d:%s%d" % (r, last, r), st)
    if nrow > 3:
        # 场景名称列整列加粗靠左（合并格的锚点也要带，否则合并后的长名称看着像未加粗）
        style_cells(token, sid, "B4:B%d" % nrow, dict(box, hAlign=0, vAlign=1, wrap=2, font={"bold": True}))



def build_scene(model=None, tpl=None, name=None, spec=True):
    """通用场景清单生成器：只认 model（要素列、活动、场景、打勾），不认识任何具体流程。

    model = {"element_labels": [...], "activities_definition": [{code,name,role}], "scenes": [{scene_id,scene_name,elements:[...],activities:{code:bool}}]}
    """
    if model is None and name is None:
        guard_one("流程场景清单")
    model = model or SCENE
    ELEMS = model["element_labels"]
    ACTS_ = model["activities_definition"]
    scenes = model["scenes"]
    token, url = copy_tpl(tpl or TPL_SCENE, name or ("%s流程场景清单" % STREAM))
    t = tabs(token)
    sid = sorted(t.values(), key=lambda x: x.get("index", 0))[0]["sheet_id"]   # 模板第一个页签，不认页签名
    drop_tabs(token, sid, "流程场景清单")                                        # 多余页签不留：一个流程一份文件
    unfreeze(token, sid)                                                          # 场景清单表不冻结
    ncol = 2 + len(ELEMS) + len(ACTS_)
    def grid_cols():
        return [x for x in api("/sheets/v3/spreadsheets/%s/sheets/query" % token, token=tok())["data"]["sheets"]
                if x["sheet_id"] == sid][0]["grid_properties"]["column_count"]
    cur = grid_cols()
    if cur > ncol:                                  # 多次运行会残留空列，先削平
        api("/sheets/v2/spreadsheets/%s/dimension_range" % token,
            {"dimension": {"sheetId": sid, "majorDimension": "COLUMNS",
                           "startIndex": ncol, "endIndex": cur}}, token=tok(), method="DELETE")
    add_cols(token, sid, max(0, ncol - cur))
    unmerge_all(token, sid)
    def col(i):
        return chr(64 + i) if i <= 26 else "A" + chr(64 + i - 26)
    last = col(ncol)
    blank(token, ["%s!A1:%s200" % (sid, last)])
    cur = grid_cols()
    if cur > ncol:                                  # clear 之后可能又长出空列，收掉
        api("/sheets/v2/spreadsheets/%s/dimension_range" % token,
            {"dimension": {"sheetId": sid, "majorDimension": "COLUMNS",
                           "startIndex": ncol, "endIndex": cur}}, token=tok(), method="DELETE")
    def cjk(x):                       # 汉字数（半角按 0.5 计）
        return sum(2 if ord(ch) > 0x2E80 else 1 for ch in str(x or "")) / 2.0

    def px2(text, pad=18, min_px=64):
        """折行封顶 2 行所需的列宽：内容一分为二后最长那行的宽度 + 内边距。

        宽了浪费版面、窄了折成 3 行；配合 wrap 开关让内容自动折成 2 行。
        系数取 13（1 汉字 ≈ 13 px，线上实测），与判据 sheet_spec 的 CW=13/9 同口径；
        早先取 9（1 列宽字 ≈ 9 px）把「列宽字」当「汉字」用，少算 1.44 倍导致折 3 行。
        """
        return max(min_px, int(-(-cjk(text) // 2)) * 13 + pad)

    act_px = [max(px2(a["code"] + " " + a["name"]), px2(a["role"])) for a in ACTS_]
    ne = len(ELEMS)
    def clean(x):                  # 折行靠 wrap 自动，值里一律不插换行
        return "".join(str(x or "").splitlines()).strip()
    # 行布局照模板：第1行组头、第2行列名（序号/名称/要素名/活动名）、第3行角色；值里不插 \n，靠 wrap 自动折行
    head = [["流程场景", ""] + ["流程场景要素"] + [""] * (ne - 1) + ["L5活动与责任角色"] + [""] * (len(ACTS_) - 1),
            ["序号", "流程场景名称"] + [clean(l) for l in ELEMS] + [clean(a["code"]) + " " + clean(a["name"]) for a in ACTS_],
            ["", ""] + [""] * ne + [clean(a["role"]) for a in ACTS_]]
    # 列宽按「自动折行封顶 2 行」定：值里不插 \n，靠 wrap 开关＋列宽自然折成 2 行
    w_name = px2(max([clean(s_["scene_name"]) for s_ in scenes] + ["流程场景名称"], key=cjk))
    rows = [[s_["scene_id"], clean(s_["scene_name"])] +
            [clean(v) for v in s_["elements"]] +
            ["√" if s_["activities"].get(a["code"]) else "" for a in ACTS_] for s_ in scenes]
    put(token, [("%s!A1:%s%d" % (sid, last, 3 + len(rows)), head + rows)])
    elem_end = col(2 + ne)                    # 要素最后一列列号
    act_start = col(3 + ne)                   # 活动第一列列号
    # 合并结构照模板：三组组头各在第 1 行跨其列、序号/名称/要素列各跨 2-3 行、活动名第2行/角色第3行
    merge(token, "%s!A1:B1" % sid)
    merge(token, "%s!C1:%s1" % (sid, elem_end))
    merge(token, "%s!%s1:%s1" % (sid, act_start, last))
    merge(token, "%s!A2:A3" % sid)
    merge(token, "%s!B2:B3" % sid)
    for ei in range(ne):
        ci = 3 + ei
        merge(token, "%s!%s2:%s3" % (sid, col(ci), col(ci)))
    # 要素同值的相邻场景纵向合并（任何要素列通用）
    for ei in range(ne):
        ci = 3 + ei
        i = 0
        while i < len(rows):
            j = i
            while j + 1 < len(rows) and rows[j + 1][ci - 1] == rows[i][ci - 1]:
                j += 1
            if j > i:
                merge(token, "%s!%s%d:%s%d" % (sid, col(ci), 4 + i, col(ci), 4 + j))
            i = j + 1
    # 打勾集合相同的场景，场景名称合并成一格（核心口径：同编排合并）
    from collections import defaultdict
    groups = defaultdict(list)
    for i, s_ in enumerate(scenes):
        groups[tuple(sorted(k for k, v in s_["activities"].items() if v))].append(i)
    for idx in groups.values():
        if len(idx) > 1:
            merge(token, "%s!B%d:B%d" % (sid, 4 + idx[0], 4 + idx[-1]))
    style_scene(token, sid, last, 3 + len(rows))
    # 活动列每列按自己的活动名与角色名定宽（各列不同），其余列宽按同一把尺子算好
    elem_px = [px2(max([clean(lab)] + [clean(s_["elements"][ei]) for s_ in scenes], key=cjk)) for ei, lab in enumerate(ELEMS)]
    px = [max(48, px2("序号")), w_name] + elem_px + act_px
    widths(token, sid, px, groups=[(3, 2 + ne)])
    row_heights(token, sid, {1: 28, 2: 46, 3: 64, **{4 + i: 40 for i in range(len(rows))}})
    if spec:
        import sheet_spec                # 格式判据与生成端同源，不通过即不出稿
        fails = sheet_spec.check(token, model, tok())
        assert not fails, fails
    return {"token": token, "url": url, "perm": grant(token), "cols": ncol,
            "merged_groups": sum(1 for v in groups.values() if len(v) > 1)}


if __name__ == "__main__":
    out = {"流程支撑文件": build_support(), "流程场景清单": build_scene()}
    (data_dir("data") / "template_sheets.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                                      encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1))


def _fill_down_blanks(token, tabs, wb):
    """把「组首有值、下面空白」的格**填上值**（用户 2026-12-15）：

      「共3个页签各行记录，如果能做到合并单元格就合并，如果做不到就不合并，
       **但不能为空，应该是什么内容就填写什么内容（允许重复）**」

    上一轮我把它理解成「补合并」——**错了**：合并之后从属格的值仍是 None，
    用户看到的还是「空了一大片」。

    做法（最保守）：对**不在合并区里**、且**上方有值**的空白格，
    重复写上方的值。**已有的合并区不动**（那是用户模板原样）。
    这样：合并的归合并（原样保留），没合并的空白全部填上。
    """
    n = 0
    _pending = []
    for nm in ("1、BI清单", "2、L6清单", "3、业务规则"):
        if nm not in tabs or nm not in wb:
            continue
        ws = wb[nm]
        sid = tabs[nm]["sheet_id"]
        for r in range(2, ws.max_row + 1):
            for c in range(1, ws.max_column + 1):
                if ws.cell(r, c).value not in (None, ""):
                    continue
                # 合并区内的从属格本来就没有值（合并的语义）—— 跳过
                if any(m.min_row <= r <= m.max_row and m.min_col <= c <= m.max_col
                       for m in ws.merged_cells.ranges):
                    continue
                # 取上方最近的非空值（**只在上方数据行里找，不许越过表头行 rr=1**）
                # 2026-12-16 修：原来 range(r-1, 0, -1) 会走到 1 号行（表头），
                # 把「编辑方式」这类表头文字填进了数据格 → 「编辑方式」成了第9列的值
                up = None
                for rr in range(r - 1, 1, -1):
                    v = ws.cell(rr, c).value
                    if v not in (None, ""):
                        up = v
                        break
                if up is None:
                    continue
                # 收集成批次，**一次 values_batch_update 写完**。
                # 逐格调 API：第一轮 89 次 → 飞到第 7 个之后全都回 NOTEXIST
                # （限流/频控）。改成一次 batch 后一把写完（飞书单次 ≤ 5000 格）。
                _pending.append({"range": "%s!%s%d:%s%d" % (sid, _col_letter(c), r, _col_letter(c), r),
                                 "values": [[str(up)]]})
    if _pending:
        _res = api("/sheets/v2/spreadsheets/%s/values_batch_update" % token,
                   {"valueRanges": _pending}, token=tok(), method="POST")
        if _res.get("code") not in (0, None):
            print("填空失败：%s" % str(_res.get("msg"))[:80], file=sys.stderr)
        else:
            n = sum(int(rr.get("updatedCells") or 0)
                    for rr in ((_res.get("data") or {}).get("responses") or []))
    return n


def _push_empty_merges(token, tabs, wb, fmt):
    """（占位）上一轮加的「连续同值补合并」已按用户要求撤回。

    重新下发线上表时，源表已有的合并区（B/C）按源表走；
    被上一轮多合并的区域已随 values_batch_update 一起清掉（merges_clear）。
    本函数留空：不再自己算合并。
    """
    return 0

def _prune_extra_dv(token, tabs, wb):
    """把线上 assets 里**没有**的下拉(DV)删掉（2026-12-16 用户「按下拉选项填值」的对症）。

    实测：用户给的 wiki 模板里 BI 的 `K2:K76 L2:L32` 是**一个** DV 对象（连了两列）
    → L「来源」被套了「新增/引用」的选项（值是来源名）；L6 的 H2:H21「知会规则」
    被套了「下一节点…」的选项（值是自由描述）。用户：「模板中已做好了下拉选项的，
    没有按照下拉选项填写值，导致无效」。

    处置：**不改值**（毁语义），而是把这两段误设 DV 从**线上**删掉 ——
    assets 是权威：assets 里 DV 已删（.bak-before-dv-prune 备份），线上就跟。

    飞书 sheets v2 接口：
      GET  /sheets/v2/spreadsheets/{token}/dataValidation?range=<sheetId>!A1:Z200
      DELETE /sheets/v2/spreadsheets/{token}/dataValidation
             {"dataValidationRanges":[{"range":"<sheetId>!L2:L32"}]}
    """
    from openpyxl.utils import range_boundaries as _rb
    # assets 的 DV 覆盖（按 页签名 -> [(rng_str), ...]）
    want = {}
    for nm in ("1、BI清单", "2、L6清单", "3、业务规则"):
        if nm in wb:
            want[nm] = [p for dv in wb[nm].data_validations.dataValidation
                        for p in str(dv.sqref).split()]

    def _cov(rs, brute=""):
        built = set()
        for rng in rs:
            try:
                c1, r1, c2, r2 = _rb(rng)
                for rr in range(r1, r2 + 1):
                    for cc in range(c1, c2 + 1):
                        built.add((rr, cc))
            except Exception:
                pass
        return built

    n = 0
    for nm, meta in tabs.items():
        if nm not in want:
            continue
        sid = meta["sheet_id"]
        wset = _cov(want.get(nm, []))
        try:
            # 查 DV 的 range **必须落在表网格内**（A1:Z200 会 90202 range exceeds grid limits）
            from openpyxl.utils import get_column_letter as _gl
            _lastc = _gl(wb[nm].max_column)
            _lastr = wb[nm].max_row + 12
            j = api("/sheets/v2/spreadsheets/%s/dataValidation?range=%s!A1:%s%d"
                    % (token, sid, _lastc, _lastr), token=tok())
        except Exception:
            continue
        for d in ((j.get("data") or {}).get("dataValidations") or []):
            for rg in (d.get("ranges") or []):
                # 线上 range 取 表格内部分
                body = rg.split("!")[-1]
                try:
                    c1, r1, c2, r2 = _rb(body)
                except Exception:
                    continue
                cells = {(rr, cc) for rr in range(r1, r2 + 1) for cc in range(c1, c2 + 1)}
                if cells and not (cells & wset):
                    _del = api("/sheets/v2/spreadsheets/%s/dataValidation" % token,
                               {"dataValidationRanges": [{"range": rg}]},
                               token=tok(), method="DELETE")
                    if _del.get("code") == 0:
                        n += 1
                        print("  DV 误设已删:", rg, file=sys.stderr)
                    else:
                        print("  DV 删失败 %s: %s" % (rg, str(_del.get("msg"))[:60]), file=sys.stderr)
    return n


# **固定程序：按 wiki 模板的标准自动合并「分组列」的同值组**
# （2026-12-16 用户：「仍有部分列的下拉选项、部分行的合并没做好，需按相同标准检查、调整，
#  最好设计一个固定程序来做，如果每次都需要模型来做，不如不做这个合并」）
# 从 wiki 模板（XOjms…）逐列数出来的规则：
#   BI  ：B(L5) C(BI页面名称) D(属性字段分类) —— 这 3 列有合并，其余不合并
#   L6  ：A(L5编号) B(L5活动) C(业务场景) —— 这 3 列有合并
#   业务规则：不合并
# 合并口径：**同一列里「连续同值」的段，段长>1 就合并**（不看有没有合并过的痕迹）。
MERGE_GROUP_COLS = {"文件说明": [1], "1、BI清单": [2, 3, 4], "2、L6清单": [1, 2, 3], "3、业务规则": []}


def _auto_merge_groups(token, tabs, wb):
    """按固定规则（MERGE_GROUP_COLS）把同值连续段合并。返回合并个数。"""
    from openpyxl.utils import get_column_letter as _gl
    n = 0
    for nm, cols in MERGE_GROUP_COLS.items():
        if nm not in tabs or nm not in wb:
            continue
        ws = wb[nm]
        sid = tabs[nm]["sheet_id"]
        last = ws.max_row
        # 有效数据末行（避免把 200 行网格全扫）
        for r in range(last, 1, -1):
            if any(ws.cell(r, c).value not in (None, "") for c in range(1, ws.max_column + 1)):
                last = r
                break
        # 合并区的从属格是 None —— 要按「主格值」算（2026-12-16 实测：
        # 不这样做 → D 列 基本信息 只有 r2 一格有值 → 组不成组 → 不合并 → 只有 4 个）。
        _mval = {}
        for _m in ws.merged_cells.ranges:
            _top = ws.cell(_m.min_row, _m.min_col).value
            for _rr in range(_m.min_row, _m.max_row + 1):
                for _cc in range(_m.min_col, _m.max_col + 1):
                    _mval[(_rr, _cc)] = _top

        def _eff(r_, c_):
            v_ = ws.cell(r_, c_).value
            if v_ in (None, "") and (r_, c_) in _mval and _mval[(r_, c_)] not in (None, ""):
                return _mval[(r_, c_)]
            if v_ in (None, ""):
                # **assets 的合并区可能是「错位」的**（主格无值，值在上一行）——
                # 实测 C3:C16 的主格 C3=None，值在 C2（上一行的非空值）。
                # 这时按「向上取最近非空」把组值补出来（与 _fill_down_blanks 同口径）。
                for _rr in range(r_ - 1, 1, -1):
                    _v = ws.cell(_rr, c_).value
                    if _v not in (None, ""):
                        return _v
            return v_

        for c in cols:
            r = 2
            while r <= last:
                v = _eff(r, c)
                if v in (None, ""):
                    r += 1
                    continue
                e = r
                while e + 1 <= last and _eff(e + 1, c) == v:
                    e += 1
                if e > r:
                    _rg = "%s!%s%d:%s%d" % (sid, _gl(c), r, _gl(c), e)
                    _r = api("/sheets/v2/spreadsheets/%s/merge_cells" % token,
                             {"range": _rg, "mergeType": "MERGE_ALL"}, token=tok(), method="POST")
                    if _r.get("code") == 0:
                        n += 1
                    else:
                        print("auto merge %s 失败：%s" % (_rg, str(_r.get("msg"))[:60]), file=sys.stderr)
                r = e + 1
    return n


def _delete_trailing_blank_rows(token, tabs, wb):
    """**删掉尾部空白行**（2026-12-16 用户：「还有空白行没有删除」）。

    实测 V2c：grid 200 行，有效行只到 4/31/18/15（文件说明/BI/L6/规则）——
    后面全是空行。按 wb（assets）算「最后有效行」，再把 last+1..row_count 删掉。
    用 DELETE /sheets/v2/spreadsheets/{token}/dimension_range，majorDimension=ROWS。
    """
    q = api("/sheets/v3/spreadsheets/%s/sheets/query" % token, token=tok())
    cur = {s.get("title"): ((s.get("grid_properties") or {}).get("row_count"))
           for s in ((q.get("data") or {}).get("sheets") or [])}
    n = 0
    for nm in ("文件说明", "1、BI清单", "2、L6清单", "3、业务规则"):
        if nm not in tabs or nm not in wb or cur.get(nm) is None:
            continue
        ws = wb[nm]
        last = 1
        for r in range(ws.max_row, 1, -1):
            if any(ws.cell(r, c).value not in (None, "") for c in range(1, ws.max_column + 1)):
                last = r
                break
        total = cur[nm]
        if total > last:
            sid = tabs[nm]["sheet_id"]
            _r = api("/sheets/v2/spreadsheets/%s/dimension_range" % token,
                     {"dimension": {"sheetId": sid, "majorDimension": "ROWS",
                                    "startIndex": last + 1, "endIndex": total}},
                     token=tok(), method="DELETE")
            if _r.get("code") == 0:
                n += total - last
            else:
                print("删空行 %s 失败：%s" % (nm, str(_r.get("msg"))[:60]), file=sys.stderr)
    return n
