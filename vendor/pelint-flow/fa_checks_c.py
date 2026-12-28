# -*- coding: utf-8 -*-
"""判据 A10、A30-A33：语义必经与折线最小化。

单列成模块，凑齐 600 行上限。
"""

from fa_common import F, hex_ids, need_offset, flow_columns
from fg_common import (
    EXT_FSZ, EXT_INSET, EXT_LH, TERM_FSZ, TERM_LH, capsule_inner_width,
    term_box_layout,
)




def check_sem_b(ctx):
    """A32：上下游必经场景事件，开始只流出、结束只流入。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A32 上下游必须经场景事件；开始只流出、结束只流入
    a32 = []
    ind, outd2 = {}, {}
    for e in edges:
        outd2[e["f"]] = outd2.get(e["f"], 0) + 1
        ind[e["t"]] = ind.get(e["t"], 0) + 1
    for e in edges:
        fs, tt = nodes.get(e["f"], {}), nodes.get(e["t"], {})
        if fs.get("type") == "ext" and fs.get("band") == "up":
            if tt.get("type") != "hex":
                a32.append((e["f"], "上游未经场景事件", e["t"], tt.get("type")))
        if tt.get("type") == "ext" and tt.get("band") == "down":
            if fs.get("type") != "hex":
                a32.append((e["t"], "下游未经场景事件", e["f"], fs.get("type")))
    for k, v in nodes.items():
        if v.get("type") == "term":
            if v.get("id") == "S":
                _from_hex = [e["f"] for e in edges
                             if e["t"] == k and nodes.get(e["f"], {}).get("type") == "hex"]
                if ind.get(k, 0) > len(_from_hex) or not outd2.get(k, 0):
                    a32.append(("S", "开始只可被场景事件流入且必须流出",
                                ind.get(k, 0), len(_from_hex)))
            if v.get("id") != "S" and (outd2.get(k, 0) or not ind.get(k, 0)):
                a32.append((k, "结束只可流入", ind.get(k, 0), outd2.get(k, 0)))
    rec("A32 上下游经场景事件/起止单向", not a32, "异常 %d %s" % (len(a32), a32[:4]))


def check_bend(ctx):
    """A33：折线最小化，折点数等于理论最小值。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A33 折线最小化：折点数等于理论最小值（同高 0、异高 相邻列 2、异高 跨列 4）
    a33 = []
    colw_, pitch_ = geo["colw"], geo["pitch"]
    _cols33 = flow_columns(pos, nodes) if ctx.get("round17") else None
    _cidx33 = ({m: i for i, c in enumerate(_cols33) for m in c["members"]}
               if _cols33 else None)
    for key, pts in routes.items():
        f, t = key.split("->")[:2]
        if f not in pos or t not in pos:
            continue
        A, B = pos[f], pos[t]
        sy = A["y"] + A["h"] / 2.0
        ty = B["y"] + B["h"] / 2.0
        if _cidx33 is not None:
            kf = _cidx33.get(f)
            kt = _cidx33.get(t)
        else:
            kf = int(round((A["x"] - geo["x0"]) / pitch_))
            kt = int(round((B["x"] - geo["x0"]) / pitch_))
        bends = max(0, len(pts) - 2)
        if abs(sy - ty) < 1.0:
            need = 4 if need_offset(pos, A["x"] + A["w"], sy, B["x"], ty) > 0 else 0
        elif kf is not None and kt is not None and abs(kt - kf) == 1:
            need = 2
        else:
            need = 4
        if bends > need:
            a33.append((key, bends, need))
    rec("A33 折线最小化(仅直角折线)", not a33, "超折 %d 条 %s" % (len(a33), a33[:4]))


def check_text(ctx):
    """A10：文字不溢出（PIL 实测折行后行高×行数 ≤ 框高）。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A10 文字不溢出（PIL 实测：按内宽折行后，行高 × 行数 ≤ 框高）
    def wrap(txt, f, maxw):
        """按字数贪心折行，返回行列表。"""
        out, cur = [], ""
        for ch in txt:
            if ch == "\n":
                out.append(cur); cur = ""; continue
            if f.getlength(cur + ch) > maxw and cur:
                out.append(cur); cur = ch
            else:
                cur += ch
        out.append(cur)
        return out

    ovf = []
    for k, v in nodes.items():
        if k not in pos:
            continue
        b, t = pos[k], v.get("type")
        if t == "act":
            f, pad, lh = F(24, True), 20, 29
        elif t == "hex":
            f, pad, lh = F(24, True), 48, 29
        elif t == "from" and b["h"] < 40:
            # E-ALT-4：多来源跳入圆按活动高度缩小，字号/内边距与 fg_render 同口径
            fs = max(8, int(round(b["h"] * 0.42)))
            f, pad, lh = F(fs, True), max(1, int(round(fs * 0.25))), fs + 3
        elif t == "term":
            # Match the lines actually drawn by the shared stadium policy, then
            # verify the *actual* box from routes_all.json.  Width matters here:
            # a stadium's rounded caps remove width near its top/bottom ink band.
            f, lh = F(TERM_FSZ, True), TERM_LH
            ls = term_box_layout(str(v.get("label", "")))["lines"]
            avail = capsule_inner_width(b["w"], b["h"], len(ls))
            widths = [f.getlength(line) for line in ls]
            if (len(ls) * lh > b["h"] + 1
                    or any(wd + 3.0 > avail for wd in widths)):
                ovf.append((k, "stadium", len(ls), max(widths or [0.0]), round(avail, 2), b["h"]))
            continue
        elif t in ("to", "from"):
            f, pad, lh = F(15, True), 18, 24
        elif t == "ext":
            # Two inner rules are drawn at 9px from each edge; leave 5px more
            # on both sides for glyph ink.  Anything measured against the old
            # 12px total pad crossed the inner rules (and sometimes the border).
            f, pad, lh = F(EXT_FSZ), EXT_INSET, EXT_LH
        else:
            continue
        ls = wrap(v.get("label", ""), f, b["w"] - pad)
        if (len(ls) * lh > b["h"] + 1
                or (t == "ext" and any(f.getlength(line) > b["w"] - pad + 1 for line in ls))):
            ovf.append((k, len(ls), len(ls) * lh, b["h"]))
    rec("A10 文字溢出", not ovf, "溢出 %d %s" % (len(ovf), ovf[:4]))


def check_sem_a(ctx):
    """A30-A31：场景事件出度恒为 1、场景事件与目标一一对应。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    hexes = hex_ids(nodes)

    # A30 场景事件出度恒为 1：一个场景/事件只能流向 1 个要素
    a30 = []
    hexes = [k for k, v in nodes.items() if v.get("type") == "hex"]
    outs_map = {}
    for _k in routes:                      # 用路由事实源，一条线只算一次
        _f, _t = _k.split("->")[:2]
        if nodes.get(_t, {}).get("type") == "from":
            continue                       # 跳入圆是标注，不算流向；跳出圆是回退出口，算唯一流向
        outs_map.setdefault(_f, []).append(_t)
    for h in hexes:
        n_out = len(outs_map.get(h, []))
        _ss = nodes.get(h, {}).get("start_split")
        _sf = bool(nodes.get(h, {}).get("shared_fanout"))
        if _sf:
            _tg = outs_map.get(h, [])
            _decl_in = [e for e in edges if e.get("t") == h and not e.get("loop")]
            _ok = (n_out >= 2 and len(set(_tg)) == len(_tg)
                   and all(nodes.get(t, {}).get("type") == "ext"
                           and nodes.get(t, {}).get("band") == "down" for t in _tg)
                   and len(_decl_in) == 1
                   and nodes.get(_decl_in[0].get("f"), {}).get("type") in ("act", "and"))
            if not _ok:
                a30.append((h, n_out, "shared_fanout需一共享事件六边形经唯一入边指向>=2个不同下游接口块"))
        elif _ss:
            _tg = [t for t in outs_map.get(h, []) if nodes.get(t, {}).get("type") == "act"]
            if not (2 <= n_out == len(_tg)):
                a30.append((h, n_out, "start_split需仅指向>=2活动"))
        elif n_out != 1:
            a30.append((h, n_out))
    rec("A30 场景事件出度恒为1", not a30, "异常 %d %s" % (len(a30), a30[:4]))

    # A31 场景事件不指向另一个场景事件；多场景指向同一目标（E-ALT-4）仅允许
    #     目标为活动且各场景来自**互不相同**的来源活动（flow2：005→EVT_E13→007
    #     与 006→EVT_E17→007 是两条合法业务分支）；同源重复分支/多指向非活动仍红。
    a31 = []
    tgt_cnt = {}
    for h in hexes:
        _srcs = []
        for _e in edges:
            if _e.get("t") == h and not _e.get("loop") and _e.get("f") in nodes \
                    and nodes.get(_e["f"], {}).get("type") == "act":
                _srcs.append(_e["f"])
        for t in outs_map.get(h, []):
            tgt_cnt.setdefault(t, []).append((h, tuple(sorted(_srcs))))
            if nodes.get(t, {}).get("type") == "hex":
                a31.append((h, "指向场景事件", t))
    # R34 (user principle):
    #  * each upstream-flow trigger event (hex iface=up) may flow into exactly ONE activity;
    #  * different START trigger events (start_branch_event from S) must not flow into
    #    the same activity;
    #  * an activity MAY receive one upstream trigger event + one start trigger event
    #    (e.g., 001 is triggered both by upstream budget/standard release and by the
    #    start condition "需事前审批的费用提出支出需求").
    for h in hexes:
        if nodes.get(h, {}).get("iface") == "up":
            _ao = [t for t in outs_map.get(h, []) if nodes.get(t, {}).get("type") == "act"]
            if len(_ao) != 1:
                a31.append((h, "上游触发事件须仅流入一个对应活动", _ao))
    for t, hs in tgt_cnt.items():
        starts = [(h, s) for h, s in hs if nodes.get(h, {}).get("start_branch_event")]
        ups = [(h, s) for h, s in hs if nodes.get(h, {}).get("iface") == "up"]
        if len(starts) > 1:
            a31.append((t, "多个开始触发事件流入同一活动", [h for h, _s in starts]))
        if len(ups) > 1:
            a31.append((t, "多个上游触发事件流入同一活动", [h for h, _s in ups]))
        rest = [(h, s) for h, s in hs if not nodes.get(h, {}).get("start_branch_event")
                and nodes.get(h, {}).get("iface") != "up"]
        # legacy single start_split compatibility (not used by new R34 flows)
        if any(nodes.get(h, {}).get("start_split") for h, _s in rest):
            rest = [(h, s) for h, s in rest if not nodes.get(h, {}).get("start_split")]
            if len(rest) <= 1:
                continue
        if len(rest) > 1:
            _acts = [s for _h, ss in rest for s in ss]
            if nodes.get(t, {}).get("type") != "act":
                a31.append((t, "多场景指向", [h for h, _s in rest]))
            elif any(len(ss) != 1 for _h, ss in rest) or len(set(_acts)) != len(_acts):
                a31.append((t, "同源重复场景指向", [(h, list(ss)) for h, ss in rest]))
    rec("A31 场景事件-目标一一对应", not a31, "异常 %d %s" % (len(a31), a31[:4]))


def check_round17(ctx):
    """UAT-R13..R23（Round17 规格额外判据 A54-A62，全部可失败）。"""
    geo, nodes, edges, routes, pos, rec = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"], ctx["rec"])
    groups = ctx.get("groups") or []
    ext_edges = ctx.get("ext_edges") or []
    x0, pitch, colw = geo["x0"], geo["pitch"], geo["colw"]
    def _segs(pts):
        return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    def _hit_box(pts, skip=()):
        for k, b in pos.items():
            if k in skip or nodes.get(k, {}).get("type") == "ext":
                continue
            x1, y1 = b["x"] - 2, b["y"] - 2
            x2, y2 = b["x"] + b["w"] + 2, b["y"] + b["h"] + 2
            for p, q in _segs(pts):
                if abs(p[0] - q[0]) < 0.6:
                    lo, hi = min(p[1], q[1]), max(p[1], q[1])
                    if x1 < p[0] < x2 and lo < y2 and hi > y1:
                        return k
                else:
                    lo, hi = min(p[0], q[0]), max(p[0], q[0])
                    if y1 < p[1] < y2 and lo < x2 and hi > x1:
                        return k
        return None
    def _cross(pts, key):
        f0 = key.split("->")[0]
        bad = 0
        for k2, q2 in routes.items():
            if k2 == key or k2.split("->")[0] == f0:
                continue
            for p, q in _segs(pts):
                for r, s in _segs(q2):
                    if abs(p[0] - q[0]) < 0.6 and abs(r[1] - s[1]) < 0.6:
                        if min(r[0], s[0]) < p[0] < max(r[0], s[0]) and min(p[1], q[1]) < r[1] < max(p[1], q[1]):
                            bad += 1
                    if abs(p[1] - q[1]) < 0.6 and abs(r[0] - s[0]) < 0.6:
                        if min(p[0], q[0]) < r[0] < max(p[0], q[0]) and min(r[1], s[1]) < p[1] < max(r[1], s[1]):
                            bad += 1
        return bad
    # A54 R13：右出首段水平且长度>0
    a54 = []
    for k, pts in routes.items():
        if len(pts) < 2:
            continue
        f = k.split("->")[0]
        if f not in pos:
            continue
        (sx, sy), (nx, ny) = pts[0], pts[1]
        if abs(sy - ny) > 0.6 or nx - sx <= 0.6:
            a54.append((k, round(nx - sx, 1), round(ny - sy, 1)))
    rec("A54 UAT-R13 右出首段水平>0", not a54, "违规 %d %s" % (len(a54), a54[:4]))
    # A55 R14 上游外部标识就近/右对齐前一个活动标识
    a55 = []
    for e in ext_edges:
        a, b = e.get("f"), e.get("t")
        if nodes.get(a, {}).get("type") == "ext" and nodes.get(a, {}).get("band") == "up":
            ext, h = a, b
        elif nodes.get(b, {}).get("type") == "ext" and nodes.get(b, {}).get("band") == "up":
            ext, h = b, a
        else:
            continue
        if ext not in pos or h not in pos or nodes.get(h, {}).get("type") != "hex":
            continue
        targets = [x["t"] for x in edges if not x.get("loop") and x["f"] == h
                   and nodes.get(x["t"], {}).get("type") == "act" and x["t"] in pos]
        if not targets:
            continue
        hb = pos[h]
        A = targets[0]
        for t0 in targets:
            preds = [x["f"] for x in edges if not x.get("loop") and x["t"] == t0
                     and nodes.get(x["f"], {}).get("type") == "act" and x["f"] in pos]
            hit = [p for p in preds if abs(pos[p]["x"] + pos[p]["w"] - (hb["x"] + hb["w"])) <= 1.0]
            if hit:
                # UAT-R14：HXU 对齐的前驱活动（03）的前一个活动（02）才是外部标识右对齐基准
                A = max(hit, key=lambda p: pos[p]["x"])
                break
        ab = pos[A]
        cand = [x["f"] for x in edges if not x.get("loop") and x["t"] == A
                and nodes.get(x["f"], {}).get("type") == "act" and x["f"] in pos
                and pos[x["f"]]["x"] + pos[x["f"]]["w"] <= hb["x"] - 1.0]
        if cand:
            P = max(cand, key=lambda p: pos[p]["x"] + pos[p]["w"])
            want = pos[P]["x"] + pos[P]["w"]
            gap = hb["x"] - (pos[ext]["x"] + pos[ext]["w"])
            if abs(pos[ext]["x"] + pos[ext]["w"] - want) > 1.0 or gap < -1.0 or gap > 600.0:
                a55.append((ext, "未右对齐前一个活动标识或过远", round(pos[ext]["x"] + pos[ext]["w"], 1), round(want, 1)))
        else:
            gap = hb["x"] - (pos[ext]["x"] + pos[ext]["w"])
            if gap < -1.0 or gap > 60.0:
                a55.append((ext, "未紧邻上游事件左侧", round(gap, 1)))
    rec("A55 UAT-R14 上游外部标识就近/右对齐", not a55, "违规 %d %s" % (len(a55), a55[:4]))
    # A56 R15 下游外部标识紧邻触发事件/调用点并同中心线
    a56 = []
    for e in ext_edges:
        a, b = e.get("f"), e.get("t")
        if not (nodes.get(a, {}).get("type") == "hex" and nodes.get(b, {}).get("type") == "ext"):
            continue
        if nodes.get(b, {}).get("band") != "down":
            continue
        if a not in pos or b not in pos:
            continue
        # A shared event hex feeding N parallel downstream blocks is verified
        # as one aligned, group-centred fanout by A36 (uniform row pitch,
        # common left x, hex centred on the group, and horizontal gap <=160).
        # A 1:1 centreline check per edge is geometrically impossible for N>1
        # and would contradict A36/A20; keep A36's stricter group verification.
        if nodes.get(a, {}).get("shared_fanout"):
            continue
        hb, eb = pos[a], pos[b]
        gap = eb["x"] - (hb["x"] + hb["w"])
        cyd = abs((hb["y"] + hb["h"] / 2.0) - (eb["y"] + eb["h"] / 2.0))
        if gap < -1.0 or gap > 160.0 or cyd > 2.0:
            a56.append((a, b, round(gap, 1), round(cyd, 1)))
    rec("A56 UAT-R15 下游外部标识紧邻调用点", not a56, "违规 %d %s" % (len(a56), a56[:4]))
    # A57 R16 协同虚线框内仅活动
    a57 = []
    boxes = []
    for g in groups:
        ms = [m for m in (g.get("members") or []) if m in pos]
        if not ms:
            continue
        bx1 = min(pos[m]["x"] for m in ms) - 8.0
        by1 = min(pos[m]["y"] for m in ms) - 8.0
        bx2 = max(pos[m]["x"] + pos[m]["w"] for m in ms) + 8.0
        by2 = max(pos[m]["y"] + pos[m]["h"] for m in ms) + 8.0
        boxes.append((g, set(ms), bx1, by1, bx2, by2))
        for m in ms:
            if nodes.get(m, {}).get("type") != "act":
                a57.append((g.get("id"), "成员非活动", m, nodes.get(m, {}).get("type")))
        for k, n in nodes.items():
            if k in ms or k not in pos or n.get("type") == "act":
                continue
            b = pos[k]
            if b["x"] < bx2 and bx1 < b["x"] + b["w"] and b["y"] < by2 and by1 < b["y"] + b["h"]:
                a57.append((g.get("id"), "框内出现非活动", k, n.get("type")))
    rec("A57 UAT-R16 协同框内仅活动", not a57, "违规 %d %s" % (len(a57), a57[:4]))
    # A58 R17/R18 汇入协同主活动的控制节点：框外、与主活动同行左侧、水平直入主活动左缘
    a58 = []
    gmain = {}
    for g, ms, bx1, by1, bx2, by2 in boxes:
        main = next((m for m in ms if "#" not in m), None)
        if main:
            gmain[main] = (g, bx1)
    for nid, n in nodes.items():
        if n.get("type") not in ("and", "gate") or nid not in pos:
            continue
        outs = [x["t"] for x in edges if not x.get("loop") and x["f"] == nid and x["t"] in pos]
        tgt = next((t for t in outs if t in gmain), None)
        if tgt is None:
            continue
        gb, tb = pos[nid], pos[tgt]
        g, bx1 = gmain[tgt]
        cy = tb["y"] + tb["h"] / 2.0
        pts = routes.get(nid + "->" + tgt) or []
        straight = (len(pts) == 2 and abs(pts[0][1] - cy) <= 1.0 and abs(pts[1][1] - cy) <= 1.0
                    and abs(pts[0][0] - (gb["x"] + gb["w"])) <= 1.0 and abs(pts[1][0] - tb["x"]) <= 1.0)
        # R32: uniform spacing — AND/gate (56px) one standard center-pitch (320px)
        # left of the activity yields an edge gap of 197px (same as AND1→012-015);
        # allow up to 200px instead of the old arbitrary 120px.
        if (abs(gb["y"] + gb["h"] / 2.0 - cy) > 1.0 or gb["x"] + gb["w"] > tb["x"] + 1.0
                or tb["x"] - (gb["x"] + gb["w"]) > 200.0 or gb["x"] + gb["w"] > bx1 or not straight):
            a58.append((nid, tgt, g.get("id")))
    rec("A58 UAT-R17/R18 控制节点同行左邻框外水平入主活动", not a58, "违规 %d %s" % (len(a58), a58[:4]))
    # A59 R19 协同编号结构（渲染编号计划另测：框内成员不重复编号）
    a59 = []
    for g in groups:
        ms = list(g.get("members") or [])
        mains = [m for m in ms if "#" not in m]
        if len(mains) != 1:
            a59.append((g.get("id"), "无唯一主份"))
            continue
        m0 = mains[0]
        import re as _re
        mm = _re.match(r"^(\d+)", str(m0))
        if not mm:
            a59.append((g.get("id"), "主份无编号"))
            continue
        code = mm.group(1)
        if not all(str(m).startswith(code + "#") or m == m0 for m in ms):
            a59.append((g.get("id"), "成员编号非同一活动", ms))
        if not str(g.get("id") or "").startswith(code):
            a59.append((g.get("id"), "框编号与活动编号不一致", code))
    rec("A59 UAT-R19 协同组编号唯一/成员同码", not a59, "违规 %d %s" % (len(a59), a59[:4]))
    # A60 R20 开始不得直接扇出多活动；start_split 场景事件唯一
    a60 = []
    s_id = next((k for k, v in nodes.items() if v.get("type") == "term" and (k == "S" or v.get("label") == "开始")), None)
    if s_id and s_id in pos:
        s_outs = [t for k, t in ((kk.split("->")[0], kk.split("->")[1]) for kk in routes if kk.startswith(s_id + "->"))]
        sb = pos[s_id]
        s_cy = sb["y"] + sb["h"] / 2.0
        # R34: start may fan out to multiple branch events ONLY when every branch has
        # its own trigger/call hex identifier and each hex leads to exactly one activity;
        # the start event and its branch event(s) must share the same centerline.
        _branch_ok = bool(s_outs) and all(
            nodes.get(t, {}).get("type") == "hex" and nodes.get(t, {}).get("start_branch_event")
            for t in s_outs
        )
        if _branch_ok:
            targets = []
            _aligned_one = False
            for t in s_outs:
                h_outs = [x["t"] for x in edges if not x.get("loop") and x["f"] == t]
                if len(h_outs) != 1 or nodes.get(h_outs[0], {}).get("type") != "act":
                    a60.append((t, "开始分支事件须一枝一活动", h_outs))
                targets.extend(h_outs)
                if t in pos:
                    hb = pos[t]
                    if abs((hb["y"] + hb["h"] / 2.0) - s_cy) <= 1.0:
                        _aligned_one = True
            if len(set(targets)) != len(targets):
                a60.append((s_id, "开始分支事件目标活动重复", targets))
            if not _aligned_one:
                a60.append((s_id, "开始事件与对应事件未左右对齐", s_outs))
        elif len(s_outs) > 1:
            a60.append((s_id, "开始直接多路扇出", len(s_outs)))
            if any(nodes.get(t, {}).get("type") == "act" for t in s_outs):
                a60.append((s_id, "开始直接流向多个活动", s_outs))
        for t in s_outs:
            if nodes.get(t, {}).get("type") == "hex":
                h_outs = [x["t"] for x in edges if not x.get("loop") and x["f"] == t]
                if len(h_outs) > 1 and not nodes.get(t, {}).get("start_split"):
                    a60.append((t, "普通场景事件多出流", len(h_outs)))
    rec("A60 UAT-R20 开始经唯一场景事件分流", not a60, "违规 %d %s" % (len(a60), a60[:4]))
    # A61 R21 bend-aware：若存在折角更少且不压框/不交叉/更短或等长的正交候选，实际方案判负
    a61 = []
    for k, pts in routes.items():
        if len(pts) < 2:
            continue
        f, t = k.split("->")[0], k.split("->")[-1]
        if f not in pos or t not in pos:
            continue
        bends = max(0, len(pts) - 2)
        if bends <= 0:
            continue
        sx, sy = pts[0]
        tx, ty = pos[t]["x"], pos[t]["y"] + pos[t]["h"] / 2.0
        if nodes.get(t, {}).get("type") != "act":
            continue
        length = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in _segs(pts))
        cands = []
        if bends <= 2:
            continue
        if abs(sy - ty) < 1.0:
            cands.append((0, [[sx, sy], [tx, ty]]))
        else:
            for ci in (sx + 18.0, (sx + tx) / 2.0, tx - 18.0):
                cands.append((2, [[sx, sy], [ci, sy], [ci, ty], [tx, ty]]))
        for cb, cp in cands:
            clen = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in _segs(cp))
            if cb >= bends or clen > length + 1.0:
                continue
            if _hit_box(cp, skip=(f, t,)) is None and _cross(cp, k) == 0:
                a61.append((k, bends, cb, round(length, 1), round(clen, 1)))
                break
    rec("A61 UAT-R21 折角/交叉/长度综合最优", not a61, "非最优 %d %s" % (len(a61), a61[:4]))
    # A62 R22 事件/场景/终止紧跟来源活动下一列
    a62 = []
    _cols62 = flow_columns(pos, nodes) if ctx.get("round17") else None
    _cidx62 = ({m: i for i, c in enumerate(_cols62) for m in c["members"]}
               if _cols62 else None)
    def _col_act(b):
        return int(round((b["x"] - x0) / pitch))
    for k, v in nodes.items():
        if k not in pos:
            continue
        typ = v.get("type")
        if typ == "term" and (v.get("band") or k == "S" or v.get("label") == "开始"):
            continue
        if typ == "hex" and (v.get("iface") or v.get("band")):
            continue
        if typ not in ("term", "hex"):
            continue
        preds = [e["f"] for e in edges if not e.get("loop") and e["t"] == k
                 and nodes.get(e["f"], {}).get("type") == "act" and e["f"] in pos]
        if not preds:
            continue
        if _cidx62 is not None:
            src_col = min(_cidx62.get(p, _col_act(pos[p])) for p in preds) + 1
            col = _cidx62.get(k)
        else:
            src_col = min(_col_act(pos[p]) for p in preds) + 1
            if typ == "term":
                col = int(round((pos[k]["x"] - (colw - pos[k]["w"]) / 2.0 - x0) / pitch))
            else:
                col = int(round((pos[k]["x"] - x0) / pitch))
        if col != src_col:
            a62.append((k, col, src_col))
    rec("A62 UAT-R22 事件/终止紧跟来源活动下一列", not a62, "违规 %d %s" % (len(a62), a62[:4]))
    # A63 R23 下游转移/调用不得用终止节点代替（含"移交/下游触发/调用下游"的终止节点判红）
    a63 = []
    for k, v in nodes.items():
        if v.get("type") == "term":
            lab = str(v.get("label") or "")
            if any(w in lab for w in ("移交", "下游触发", "调用下游", "下游流程")):
                a63.append((k, lab[:24]))
    rec("A63 UAT-R23 下游调用不以终止节点代替", not a63, "违规 %d %s" % (len(a63), a63[:4]))
