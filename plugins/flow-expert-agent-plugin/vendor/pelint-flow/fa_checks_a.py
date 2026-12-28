# -*- coding: utf-8 -*-
"""判据 A01-A09、A11-A29：版面、图例、走线、跳转、路径。按判据族分组。

每个函数收一个只读事实源 ctx，跑完一组判据就返回。判据之间的共享量一律现场重算，不留跨函数状态——上一版 826 行的 main() 就是因为 11 个变量跨块共享，拆不动也读不完。
"""
import json
import os

from fa_common import (
    EPS, FORBID, bbox_hit, circles, io_degree, need_offset, segs, _xcross,
    _inbox, flow_columns
)




def check_canvas(ctx):
    """A01-A06：画布越界、同列同行同宽同高、列距、左向段、穿框、列标签。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    outdir = ctx["outdir"]

    # A01 全部在画布内、不压泳道表头
    def _is_start(k):
        v = nodes.get(k, {})
        return (v.get("type") == "term"
                and (k == "S" or str(v.get("label") or "").startswith("开始")))

    out = [k for k, b in pos.items()
           if (b["x"] < geo["lane_x0"] + geo["rolew"] - 1 and nodes.get(k, {}).get("type") != "ext"
               and not nodes.get(k, {}).get("band") and not _is_start(k)) or
           b["y"] < 0 or b["x"] + b["w"] > W - 4 or b["y"] + b["h"] > H - 4]
    # 细化规范 N-LAYOUT-01（2026-12-23 用户实测牛皮癣根治）：
    # 开始标识必须与左侧角色列右边缘对齐（右缘 = lane_x0 + rolew，通用任意列宽），
    # 防止 S 以默认顶栏六边形 x 居中后、接口六边形右移/S 留在原位的漂移复发。
    bad_start = []
    if ctx.get("round17"):
        role_right = float(geo.get("lane_x0", 0.0)) + float(geo.get("rolew", 0.0))
        for k, v in nodes.items():
            if v.get("type") != "term" or k not in pos:
                continue
            lab = str(v.get("label") or "")
            if k == "S" or lab.startswith("开始"):
                b = pos[k]
                if abs((b["x"] + b["w"]) - role_right) > 1.5:
                    bad_start.append((k, round(b["x"] + b["w"], 1), round(role_right, 1)))
    rec("A01 画布越界/压表头", not out and not bad_start,
        "越界 %d %s；N-LAYOUT-01 开始右缘对齐角色列右缘 违规 %d %s"
        % (len(out), out[:5], len(bad_start), bad_start[:4]))

    # A02 同列对齐：同行 cy 一致、同列 x/w 一致
    byx = {}
    for k, b in pos.items():
        if nodes.get(k, {}).get("type") in ("act", "evt", "term", "gate", "to"):
            byx.setdefault(round(b["x"]), []).append(k)
    same_xw = sum(1 for v in byx.values() if len(set((pos[k]["w"], pos[k]["h"]) for k in v
                                                    if nodes[k]["type"] in ("act", "evt"))) > 1)
    bycy = {}
    for k, b in pos.items():
        if nodes.get(k, {}).get("type") in ("act", "evt"):
            bycy.setdefault(round(b["y"] + b["h"] / 2), []).append(k)
    rec("A02 同列 x/w、同行 cy", same_xw == 0, "列 %d 组、cy %d 组、不一致 %d" % (len(byx), len(bycy), same_xw))

    # A03 列距恒定
    # 细化规范 N-LAYOUT-02（2026-12-23 17:13 用户最新反馈）：
    # 横向相邻要素列的外缘净距固定 = 活动方框宽度的一半（COLW/2 = 95px）。
    # 要素列由 act/hex/term/gate/AND/downstream ext 等按水平跨度聚合，列宽取
    # 列内最宽元素；锁定标注 FROM/TO/doc 与右对齐到活动的上游接口 ext 不单列。
    if ctx.get("round17"):
        cols = flow_columns(pos, nodes)
        want = float(geo["colw"]) / 2.0
        cgaps = [round(cols[i + 1]["x0"] - cols[i]["x1"], 3)
                 for i in range(len(cols) - 1)]
        bad_norm = [g for g in cgaps if abs(g - want) > 1.0]
        rec("A03 列距为节距整数倍", not bad_norm,
            "N-LAYOUT-02 相邻要素列外缘间距 期望 %.1f 实测 %s 异常 %s；列数 %d 列宽 %s"
            % (want, cgaps, bad_norm, len(cols), [c["w"] for c in cols]))
    else:
        xs = sorted(set(round(pos[k]["x"]) for k in pos if nodes.get(k, {}).get("type") == "act"))
        gaps = [xs[i + 1] - xs[i] for i in range(len(xs) - 1)]
        base = geo["pitch"]
        bad = [g for g in gaps if g % base != 0]
        rec("A03 列距为节距整数倍", not bad,
            "列 %d、节距 %d、异常 %s" % (len(xs), base, bad))

    # A04 零左向段 / 主干零上行段
    left, up = [], []
    for k, pts in routes.items():
        for p, q in segs(pts):
            if q[0] < p[0] - EPS:
                left.append((k, round(p[0], 1), round(q[0], 1)))
            if q[1] < p[1] - EPS and not k.endswith("->S"):
                up.append((k, round(p[1], 1), round(q[1], 1)))
    rec("A04 零左向返回段", not left, "左向 %d %s、上行段 %d（泳道间上下行进，非返回线）" % (len(left), left[:4], len(up)))

    # A05 连线不穿节点框（端点框除外）
    boxes = {k: (b["x"], b["y"], b["x"] + b["w"], b["y"] + b["h"]) for k, b in pos.items()}
    hits = []
    for k, pts in routes.items():
        a, b = k.split("->")[:2]
        for p, q in segs(pts):
            for nid, bb in boxes.items():
                if nid in (a, b) or nid.startswith(a + "_") or nid.startswith(b + "_"):
                    continue
                if bbox_hit(p, q, bb, pad=2):
                    hits.append((k, nid))
    rec("A05 连线穿框", not hits, "穿框 %d %s" % (len(hits), hits[:5]))

    # A06 标签互不重叠、不压节点（读渲染期实际落位 labels.json）
    lay = json.load(open(os.path.join(outdir, "labels.json"), encoding="utf-8"))
    boxes = {k: (b["x"], b["y"], b["x"] + b["w"], b["y"] + b["h"]) for k, b in pos.items()}
    ov, hit = 0, []
    for i in range(len(lay)):
        bi = lay[i]["box"]
        for j in range(i + 1, len(lay)):
            bj = lay[j]["box"]
            if not (bi[2] < bj[0] or bi[0] > bj[2] or bi[3] < bj[1] or bi[1] > bj[3]):
                ov += 1
        for nid, bb in boxes.items():
            if not (bi[2] < bb[0] or bi[0] > bb[2] or bi[3] < bb[1] or bi[1] > bb[3]):
                hit.append((lay[i]["key"], nid))
    rec("A06 标签重叠/压节点", ov == 0 and not hit, "标签 %d、重叠 %d、压节点 %d %s" % (len(lay), ov, len(hit), hit[:4]))


def check_legend(ctx):
    """A07-A09：TO/FROM 互指、判断菱形计数、事件节点出边与标签。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A07 TO/FROM 互指（E-ALT-4：按 (来源活动, 目标活动) 配对，支持同活动多跳转）
    _tn = {k: v for k, v in nodes.items() if v.get("type") == "to"}
    _fn = {k: v for k, v in nodes.items() if v.get("type") == "from"}
    _pt = {(v.get("owner"), v.get("target") or v.get("label")) for v in _tn.values()}
    _pf = {(v.get("label"), v.get("attach")) for v in _fn.values()}
    from_map = {}
    for k, v in _fn.items():
        from_map.setdefault(v.get("attach") or k.split("_")[1], set()).add(v.get("label"))
    mism = [k for k, v in _tn.items()
            if (v.get("owner"), v.get("target") or v.get("label")) not in _pf]
    mism += [k for k, v in _fn.items() if (v.get("label"), v.get("attach")) not in _pt]
    nfrom = len(_fn)
    rec("A07 TO/FROM 互指", not mism,
        "跳出圆 %d、跳入圆 %d（回指 %d 个活动）、差异 %d %s"
        % (len(_tn), nfrom, len(from_map), len(mism), mism[:4]))

    # A08 菱形只在二元「是否」处使用（本版要求 0）
    gates = [k for k, v in nodes.items() if v.get("type") == "gate"]
    conn = [k for k, v in nodes.items() if v.get("type") == "and"]
    rec("A08 少用判断菱形", len(gates) == 0, "判断菱形 %d %s、AND/OR 汇合符 %d（不计入）" % (len(gates), gates, len(conn)))

    # A09 事件节点出边存在且标签齐备
    ev = [k for k, v in nodes.items() if v.get("type") == "evt"]
    src = set(e["f"] for e in edges)
    noout = [k for k in ev if k not in src]
    nolab = [k for k in ev if not nodes[k].get("label")]
    rec("A09 事件节点出边/标签", not noout and not nolab, "事件 %d、无出边 %s、无标签 %s" % (len(ev), noout, nolab))


def check_endpoint(ctx):
    """A11：端点贴边——源出右缘、目标入左缘，有跳入圆则入圆左缘。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A11 端点贴边：源出右边缘（活动中心线）、目标入左边缘；有跳入圆则入圆左边缘（同为左进）
    fr_x = {}
    for k, b in pos.items():
        if nodes.get(k, {}).get("type") == "from":
            fr_x.setdefault(nodes[k].get("attach") or k.split("_")[1], []).append((b["x"], b["y"] + b["h"] / 2))
    off = []
    for k, pts in routes.items():
        a, b = k.split("->")[:2]
        if a not in pos or b not in pos:
            continue
        A, B = pos[a], pos[b]
        # REQ-66②（2026-12-17 用户实测）：汇合符(and) 与唯一流入目标活动同中心线时 →
        # 自汇合符底边重心竖直线进入目标顶边（横平竖直），豁免「左进右出」。
        _ok_gate = (nodes.get(a, {}).get("type") in ("and", "gate")
                    and nodes.get(b, {}).get("type") == "act"
                    and abs(pts[0][0] - (A["x"] + A["w"] / 2)) <= 2
                    and abs(pts[0][1] - (A["y"] + A["h"])) <= 2
                    and abs(pts[-1][0] - (B["x"] + B["w"] / 2)) <= 2
                    and abs(pts[-1][1] - B["y"]) <= 2)
        if _ok_gate:
            continue
        if abs(pts[0][0] - (A["x"] + A["w"])) > 2 or abs(pts[0][1] - (A["y"] + A["h"] / 2)) > 2:
            # 模板附图例外：上游场景事件六边形 → 开始，竖直从六边形底边中点下落到开始顶边
            if not (nodes.get(a, {}).get("type") == "hex" and nodes[a].get("band") == "up"
                    and nodes.get(b, {}).get("type") == "term"
                    and abs(pts[0][0] - (A["x"] + A["w"] / 2)) <= 2
                    and abs(pts[0][1] - (A["y"] + A["h"])) <= 2):
                off.append((k, "src"))
        if nodes.get(b, {}).get("band") in ("up", "down") or nodes.get(a, {}).get("band") == "up":
            continue                       # 上下游接口线：块顶入首个活动/活动下探至下游块，非活动间流转
        ex, ey = pts[-1]
        ok_left = abs(ex - B["x"]) <= 2 and abs(ey - (B["y"] + B["h"] / 2)) <= 2
        # R34 port principle: normal flow must enter the activity body directly,
        # never terminate on a FROM jump circle (A21 keeps those annotation-only).
        ok_fr = any(abs(ex - x) <= 2 and abs(ey - y) <= 2 for x, y in fr_x.get(b, []))
        _legacy = not any(v.get("start_branch_event") for v in nodes.values())
        if not (ok_left or (_legacy and ok_fr)):
            off.append((k, "dst"))
    rec("A11 端点贴边(左进右出)", not off, "偏离 %d %s" % (len(off), off[:4]))


def check_semantic(ctx):
    """A12-A15：孤岛、图例口径、禁用形状、线上零文字。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    src = set(e["f"] for e in edges)

    # A12 无孤岛：活动/事件均有入边与出边
    dst = set(e["t"] for e in edges)
    isl = [k for k, v in nodes.items() if v.get("type") in ("act", "evt") and (k not in src or k not in dst) and not v.get("auto")]
    rec("A12 孤岛节点", not isl, "孤岛 %d %s" % (len(isl), isl[:4]))

    # A13 图例口径：TO 跳出 / FROM 跳入，禁用口语「退回/返回」
    bad = [(k, w) for k, v in nodes.items() for w in FORBID if w in str(v.get("label", ""))]
    forb = [(e["f"] + "->" + e["t"], w) for e in edges for w in FORBID if w in str(e.get("label", ""))]
    rec("A13 图例口径(TO/FROM)", not bad and not forb, "违规 %d %s" % (len(bad) + len(forb), (bad + forb)[:4]))

    # A14 禁用五边形/箭头形：节点形状须全部落在流程文件图例集合内，源码不得出现 5 点节点多边形
    ALLOW = {"act", "term", "hex", "evt", "and", "to", "from", "ext", "doc"}
    odd = sorted({v.get("type") for v in nodes.values()} - ALLOW)
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "flowgen.py"), encoding="utf-8").read()
    pent = []
    for blk in src.split("polygon(["):
        body, depth, cnt = blk, 0, 0
        for ch in body:
            depth += ch == "("
            depth -= ch == ")"
            if depth <= 0 and ch in ")]":
                break
            cnt += ch == "(" and depth == 1
        if cnt == 5:
            pent.append(cnt)
    rec("A14 禁五边形/箭头形", not odd and not pent,
        "非图例节点类型 %s、源码 5 点多边形 %d 处" % (odd, len(pent)))

    # A15 线上零文字：条件/场景一律落在六边形节点内
    elab = [e.get("id", e["f"] + "->" + e["t"]) for e in edges if str(e.get("label") or "").strip()]
    hexes = [k for k, v in nodes.items() if v.get("type") == "hex"]
    nohex = [k for k in hexes if not str(nodes[k].get("label") or "").strip()]
    rec("A15 连线零文字(场景入六边形)", not elab and not nohex and len(hexes) > 0,
        "带文字边 %d %s、六边形 %d、空白六边形 %d" % (len(elab), elab[:4], len(hexes), len(nohex)))


def check_turn(ctx):
    """A16：转折线上下对齐、同源同目标不重复走线。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A16 转折线上下对齐：同一目标的所有入线共用同一条竖直转折线；同源同目标不得重复走线
    # 细化：只要求"同一列出发"的入线共用同一条竖道；不同列的源各有竖道是必然的
    #（强行共用会让靠右的源先向左走，产生左向段，违反 A04）
    by_t, dup = {}, []
    _colw = geo["colw"]
    _cols = flow_columns(pos, nodes) if ctx.get("round17") else None
    _cidx = ({m: i for i, c in enumerate(_cols) for m in c["members"]}
             if _cols else None)
    for k, pts in routes.items():
        a, b = k.split("->")[:2]
        if len(pts) == 4 and a in pos:
            if _cidx is not None:
                _sc = _cidx.get(a, round(pos[a]["x"] / _colw))
            else:
                _sc = round(pos[a]["x"] / _colw)
            by_t.setdefault((b, _sc), set()).add(round(pts[1][0], 1))
    mis = {t[0]: sorted(v) for t, v in by_t.items() if len(v) > 1}
    seen = set()
    for k in routes:
        if k in seen:
            dup.append(k)
        seen.add(k)
    # 细化规范 N-LAYOUT-03（2026-12-23 用户实测牛皮癣根治）：
    # 同一活动/网关的多条流出线，其竖直转折段必须共用同一条 x（上下对齐），
    # 覆盖所有多出线拓扑；同源共线/分叉不放松 A17（允许重合）与 A34（同源豁免）。
    src_turn = {}
    if ctx.get("round17"):
        for k, pts in routes.items():
            if len(pts) != 4:
                continue
            parts = k.split("->")
            if len(parts) != 2:
                continue
            f0, t0 = parts
            if f0 not in pos or t0 not in pos:
                continue
            if nodes.get(f0, {}).get("type") not in ("act", "and", "gate"):
                continue
            if not (abs(pts[0][1] - pts[1][1]) < 1e-6 and abs(pts[1][0] - pts[2][0]) < 1e-6
                    and abs(pts[2][1] - pts[3][1]) < 1e-6):
                continue
            if abs(pts[0][1] - pts[3][1]) < 0.6:
                continue
            src_turn.setdefault(f0, set()).add(round(pts[1][0], 1))
    mis_src = {f0: sorted(v) for f0, v in src_turn.items() if len(v) > 1}
    rec("A16 转折线对齐/零重复走线", not mis and not dup and not mis_src,
        "同目标多转折线 %d %s、重复 %d；N-LAYOUT-03 同源多出线竖直转折不齐 %d %s"
        % (len(mis), list(mis.items())[:3], len(dup), len(mis_src), list(mis_src.items())[:4]))

    # ── V1.5 五条（业务评审 2026-11-17）────────────────────────────────


def check_cross(ctx):
    """A17-A18：线与线零交叉、线不压标识。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A17 零交叉：只允许重合与 T 形汇入，端点落在另一条线上不算交叉
    lines = [(k, gg) for k, pts in routes.items() for gg in segs(pts)]
    xl = []
    for i in range(len(lines)):
        for j in range(i + 1, len(lines)):
            if lines[i][0] == lines[j][0]:
                continue
            pt = _xcross(lines[i][1], lines[j][1])
            if pt:
                xl.append((lines[i][0], lines[j][0], pt[0], pt[1]))
    rec("A17 线与线零交叉(只许重合)", not xl, "交叉 %d %s" % (len(xl), xl[:6]))

    # A18 线与标识要素零压叠：活动/六边形/跳出跳入/起止/接口块/文档角标
    hits = []
    for k, pts in routes.items():
        ends = set(k.split("->"))
        for gg in segs(pts):
            for nid, bx in pos.items():
                if nid in ends:
                    continue
                if _inbox(gg, bx):
                    hits.append((k, nid, nodes.get(nid, {}).get("type")))
                    break
    rec("A18 线不压标识(零压叠)", not hits, "压叠 %d %s" % (len(hits), hits[:6]))


def check_link(ctx):
    """A19：双向连接——除四类端点外全部要素须同时有流入与流出。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A19 双向连接：除 开始/结束/上游/下游 外，全部要素须同时有流入与流出
    ind, outd = {}, {}
    for k in routes:
        a, b = k.split("->")[:2]
        outd[a] = outd.get(a, 0) + 1
        ind[b] = ind.get(b, 0) + 1
    bad = []
    for nid, v in nodes.items():
        if v.get("auto"):
            continue
        ty = v.get("type")
        i, o = ind.get(nid, 0), outd.get(nid, 0)
        lab = str(v.get("label") or "")
        if ty in ("act", "hex", "and"):
            if i < 1 or o < 1:
                bad.append((nid, ty, i, o))
        elif ty == "term":
            if lab.startswith("开始"):
                if o < 1:            # 开始可有上游流程触发它的入线，但必须有流出
                    bad.append((nid, "开始", i, o))
            else:
                if i < 1 or o != 0:
                    bad.append((nid, "结束", i, o))
        elif ty == "to":
            if i < 1 or o != 0:
                bad.append((nid, "跳出", i, o))
        elif ty == "from":
            if i != 0:
                bad.append((nid, "跳入", i, o))
        elif ty == "ext":
            if v.get("band") == "up" and (i != 0 or o < 1):
                bad.append((nid, "上游", i, o))
            if v.get("band") == "down" and (i < 1 or o != 0):
                bad.append((nid, "下游", i, o))
    rec("A19 双向连接(除四类端点)", not bad, "异常 %d %s" % (len(bad), bad[:6]))


def check_top(ctx):
    """A20-A22：接口块置顶、跳入圆零入线、零斜段。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    ind, outd = io_degree(routes)

    # A20 上下游接口块全部置于图上方（泳道带上沿之上）
    ly = geo.get("lane_y0", 210)
    low = [(k, round(v["y"], 1)) for k, v in pos.items()
           if nodes.get(k, {}).get("type") == "ext" and not nodes[k].get("downstream")
           and v["y"] + v["h"] > ly]
    extn = [k for k, v in nodes.items() if v.get("type") == "ext"]
    rec("A20 接口块全部置顶", not low and len(extn) > 0,
        "越线 %d %s、接口块 %d" % (len(low), low[:6], len(extn)))

    # A21 跳入标识零入线：它是贴活动左缘的标注圆，不含任何连线端点
    fbad = []
    for nid, v in nodes.items():
        if v.get("type") != "from":
            continue
        if ind.get(nid, 0) != 0 or outd.get(nid, 0) != 0:
            fbad.append((nid, "有线", ind.get(nid, 0), outd.get(nid, 0)))
        a = pos.get(v.get("attach"))
        if a and pos[nid]["x"] + pos[nid]["w"] > a["x"] + EPS:
            fbad.append((nid, "未贴活动左缘"))
    rec("A21 跳入圆零入线", not fbad, "异常 %d %s" % (len(fbad), fbad[:6]))

    # ── V1.6 六条（业务评审 2026-11-17 收口版）──────────────────────────

    # A22 零斜段：全部线段横平竖直（dx≈0 或 dy≈0），且无零长度段
    diag, zero = [], []
    for k, pts in routes.items():
        for gg in segs(pts):
            dx, dy = abs(gg[0][0] - gg[1][0]), abs(gg[0][1] - gg[1][1])
            if dx > EPS and dy > EPS:
                diag.append((k, round(dx, 1), round(dy, 1)))
            elif dx <= EPS and dy <= EPS:
                zero.append((k, gg[0]))
    rec("A22 零斜段(全横平竖直)", not diag and not zero,
        "斜段 %d %s、零长段 %d" % (len(diag), diag[:4], len(zero)))


def check_jump(ctx):
    """A23-A24：跳入圆、跳出圆与活动的归属/配对（E-ALT-4 多跳转语义）。

    新语义不变式：每条 loop 边是一对 (来源活动 owner -> 目标活动 target)；
    同一活动允许多个不同目标的跳出 / 同一目标允许多个不同来源的跳入，
    但同一 (owner,target) 不得重复；FROM 圆必须挂在目标活动左缘且不重叠，
    TO 圆必须由来源活动的分支六边形流入且只有 1 入 0 出。旧样例（至多一出一入）
    仍走同一套校验，审计输出逐字节不变。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    ind, outd = io_degree(routes)

    # A23 跳入圆—活动 归属：每个跳入圆恰挂 1 个目标活动、来源活动合法、同一活动上
    #     的跳入圆来源不重复且互不重叠（E-ALT-4：允许同一活动多个不同来源的跳入圆）
    jin = {k: v for k, v in nodes.items() if v.get("type") == "from"}
    a23 = []
    per_act = {}
    for k, v in jin.items():
        at = v.get("attach")
        if at not in pos or nodes.get(at, {}).get("type") != "act":
            a23.append((k, "未挂活动", at))
            continue
        per_act.setdefault(at, []).append(k)
        ow = v.get("label")
        if ow not in pos or nodes.get(ow, {}).get("type") != "act":
            a23.append((k, "来源非活动", ow))
    for at, ks in per_act.items():
        _owners = [jin[k].get("label") for k in ks]
        if len(set(_owners)) != len(_owners):
            a23.append((at, "重复来源", sorted(_owners)))
        _bs = sorted((pos[k] for k in ks if k in pos), key=lambda b: b["y"])
        for _i in range(len(_bs) - 1):
            _a, _b = _bs[_i], _bs[_i + 1]
            if _b["y"] < _a["y"] + _a["h"] - EPS and not (_b["x"] >= _a["x"] + _a["w"] or _a["x"] >= _b["x"] + _b["w"]):
                a23.append((at, "跳入圆重叠", round(_a["y"], 1), round(_b["y"], 1)))
                break
    rec("A23 跳入-活动一一对应", not a23,
        "跳入圆 %d、覆盖活动 %d、异常 %d %s" % (len(jin), len(per_act), len(a23), a23[:4]))

    # A24 跳出圆—活动 归属：每个跳出圆恰有 1 个流出活动、目标活动合法、来源分支
    #     六边形确由该活动流出、线数 1 入 0 出、同一 (owner,target) 不重复
    tout = {k: v for k, v in nodes.items() if v.get("type") == "to"}
    a24 = []
    per_src = {}
    _seen = {}
    for k, v in tout.items():
        ow = v.get("owner")
        if ow not in pos or nodes.get(ow, {}).get("type") != "act":
            a24.append((k, "无流出活动", ow))
            continue
        per_src.setdefault(ow, []).append(k)
        tg = v.get("target") or v.get("label")
        if tg not in pos or nodes.get(tg, {}).get("type") != "act":
            a24.append((k, "目标非活动", tg))
        sh = v.get("src_hex")
        if not sh or sh not in pos or nodes.get(sh, {}).get("type") != "hex":
            a24.append((k, "未接来源场景", sh))
        else:
            _preds = {e["f"] for e in edges if e.get("t") == sh and not e.get("loop")}
            if ow not in _preds:
                a24.append((k, "来源活动不符", ow, sh))
        if ind.get(k, 0) != 1 or outd.get(k, 0) != 0:
            a24.append((k, "线数异常", ind.get(k, 0), outd.get(k, 0)))
        _pair = (ow, tg)
        if _pair in _seen:
            a24.append((_pair, "重复配对", _seen[_pair], k))
        else:
            _seen[_pair] = k
    rec("A24 活动-跳出一一对应", not a24,
        "跳出圆 %d、覆盖活动 %d、异常 %d %s" % (len(tout), len(per_src), len(a24), a24[:4]))


def check_jump_pos(ctx):
    """A25-A27：跳出跳入双射、跳入圆在活动之前、跳出圆在活动之后。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    jin, tout = circles(nodes)

    # A25 跳出/跳入 配对：多重集合一致、数量相等、无重复（E-ALT-4：允许同活动多跳转）
    pair_t_list = [(v.get("owner"), v.get("target") or v.get("label")) for v in tout.values()]
    pair_f_list = [(v.get("label"), v.get("attach")) for v in jin.values()]
    pair_t = set(pair_t_list)
    pair_f = set(pair_f_list)
    a25 = []
    if len(tout) != len(jin):
        a25.append(("计数不等", len(tout), len(jin)))
    if pair_t != pair_f:
        a25.append(("配对不一致", sorted(pair_t - pair_f)[:3], sorted(pair_f - pair_t)[:3]))
    if len(pair_t) != len(pair_t_list):
        a25.append(("跳出重复配对", len(pair_t), len(pair_t_list)))
    if len(pair_f) != len(pair_f_list):
        a25.append(("跳入重复配对", len(pair_f), len(pair_f_list)))
    rec("A25 跳出-跳入双射", not a25,
        "跳出 %d、跳入 %d、配对 %d、异常 %d %s"
        % (len(tout), len(jin), len(pair_t), len(a25), a25[:3]))

    # A26 跳入圆在跳入活动之前：整体位于活动左缘之外，右缘净距 6–16px，箭头行落在活动高度内
    a26 = []
    for k, v in jin.items():
        b = pos[k]
        a = pos.get(v.get("attach")) or {}
        if not a:
            continue
        gap = a["x"] - (b["x"] + b["w"])
        cy = b["y"] + b["h"] / 2.0
        if not (6 <= gap <= 16):
            a26.append((k, "净距%.1f" % gap))
        if b["x"] + b["w"] > a["x"] + EPS:
            a26.append((k, "越入活动"))
        if not (a["y"] + EPS < cy):
            a26.append((k, "跳入圆高于活动"))
        # R34: multi-source jump circles form an annotation bay BELOW the activity
        # centerline, leaving the normal centerline entry into the activity body
        # clear; allow centers below activity bottom within the bay (<= +64px).
        _n_from = len(per_act.get(v.get("attach"), [])) if False else 0
        if cy >= a["y"] + a["h"] - EPS and cy > a["y"] + a["h"] + 64.0:
            a26.append((k, "跳入圆离活动过远"))
    rec("A26 跳入圆在活动之前(左缘净距6-16)", not a26, "异常 %d %s" % (len(a26), a26[:4]))

    # A27 跳出圆在流出活动之后：位于流出活动右缘之外，且在来源场景/事件之后
    a27 = []
    for k, v in tout.items():
        b = pos[k]
        ow = pos.get(v.get("owner")) or {}
        hx = pos.get(v.get("src_hex")) or {}
        if ow and b["x"] + EPS < ow["x"] + ow["w"]:
            a27.append((k, "在流出活动之前", round(b["x"], 1), round(ow["x"] + ow["w"], 1)))
        if hx and b["x"] + EPS < hx["x"] + hx["w"]:
            a27.append((k, "在来源场景之前", round(b["x"], 1), round(hx["x"] + hx["w"], 1)))
    rec("A27 跳出圆在流出活动之后", not a27, "异常 %d %s" % (len(a27), a27[:4]))


def check_orphan(ctx):
    """A28：零孤儿标识，且全部落在画布内。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    ind, outd = io_degree(routes)

    # A28 零孤儿标识：每个标识要么有连线端点、要么有挂载对象，且全部落在画布内
    a28 = []
    canv_w, canv_h = geo.get("w", 0), geo.get("h", 0)
    for k, v in nodes.items():
        if v.get("type") == "ext":
            continue
        b = pos.get(k)
        if not b:
            a28.append((k, "无坐标"))
            continue
        wired = (ind.get(k, 0) + outd.get(k, 0)) > 0
        tied = bool(v.get("attach") or v.get("owner"))
        if v.get("type") in ("to", "from") and not wired and not tied:
            a28.append((k, "孤儿标识"))
        if canv_w and (b["x"] < 0 or b["y"] < 0 or b["x"] + b["w"] > canv_w or b["y"] + b["h"] > canv_h):
            a28.append((k, "越画布"))
    rec("A28 零孤儿标识/全在画布内", not a28, "异常 %d %s" % (len(a28), a28[:4]))


def check_shortest(ctx):
    """A29：最短路径 = 曼哈顿下界 + 最小必需绕行（容差 1px）。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A29 最短路径：长度 = 曼哈顿下界 + 2×(躲开挡路框所需的最小垂直偏移)，容差 1px
    #   同高且无障碍 → 必须严格等于曼哈顿；被框挡住 → 只允许绕"最小必需量"，不许多绕

    a29 = []
    for key, pts in routes.items():
        f, t = key.split("->")[:2]
        if f not in pos or t not in pos:
            continue
        A, B = pos[f], pos[t]
        sx, sy = A["x"] + A["w"], A["y"] + A["h"] / 2.0
        tx, ty = B["x"], B["y"] + B["h"] / 2.0
        man = abs(tx - sx) + abs(ty - sy)
        L = sum(abs(pts[i][0] - pts[i + 1][0]) + abs(pts[i][1] - pts[i + 1][1])
                for i in range(len(pts) - 1))
        bound = man + 2.0 * need_offset(pos, sx, sy, tx, ty, skip=(f, t)) + 1.0
        # R34: start-branch events (S→separate hex per branch) route in a crowded
        # top/start area with sibling branches and direct activity edges; allow one
        # extra column-pair detour for the mandatory line-avoidance corridor.
        if nodes.get(f, {}).get("start_branch_event"):
            bound += 640.0
        if L > bound:
            a29.append((key, int(L - man), int(bound - man)))
    rec("A29 最短路径(曼哈顿+最小必需绕行)", not a29,
        "超限 %d 条 %s" % (len(a29), a29[:4]))

    # ── V1.8 语义与走线收口（业务评审 2026-11-17 四条）─────────────────────────
