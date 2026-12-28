# -*- coding: utf-8 -*-
"""走线求解 · 主流程：让位、纠偏与 route_all 编排。

阶段基座（RouteCtx、col/gap_*、建图与初步走线）在 r15_base.py。
"""

from r15_base import *  # noqa: F401,F403  阶段函数与工具全部复用



def stage_long_haul(ctx, geo, nodes, pos):
    """长途线：走廊行取最短可行。"""
    # ── 4b) 长途线：走廊行取"最短可行"（V1.7 最短路径原则）
    def _dd(pts):
        out = [list(pts[0])]
        for p in pts[1:]:
            if abs(p[0] - out[-1][0]) > 1e-6 or abs(p[1] - out[-1][1]) > 1e-6:
                out.append(list(p))
        return out

    def _len(pts):
        return sum(abs(pts[i][0] - pts[i + 1][0]) + abs(pts[i][1] - pts[i + 1][1])
                   for i in range(len(pts) - 1))

    _boxes = [(nid, b["x"], b["y"], b["w"], b["h"]) for nid, b in pos.items()]

    def _hitseg(p, q, skip, clr=6.0):
        x1, y1 = p
        x2, y2 = q
        for nid, bx, by, bw, bh in _boxes:
            if nid in skip:
                continue
            L, R, T, B = bx - clr, bx + bw + clr, by - clr, by + bh + clr
            if abs(y1 - y2) < 1e-6:
                if not (T < y1 < B):
                    continue
                if max(x1, x2) > L and min(x1, x2) < R:
                    return True
            elif abs(x1 - x2) < 1e-6:
                if not (L < x1 < R):
                    continue
                if max(y1, y2) > T and min(y1, y2) < B:
                    return True
        return False

    def _proper(a, b, c, d):
        def ins(v, s, e):
            """第 n 列的左缘 x 坐标。"""
            return min(s, e) + EPS < v < max(s, e) - EPS
        if abs(a[1] - b[1]) < 1e-6 and abs(c[0] - d[0]) < 1e-6:
            return ins(c[0], a[0], b[0]) and ins(a[1], c[1], d[1])
        if abs(a[0] - b[0]) < 1e-6 and abs(c[1] - d[1]) < 1e-6:
            return ins(c[1], a[1], b[1]) and ins(a[0], c[0], d[0])
        return False

    def _valid(pts, skip):
        segs = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
        for s0, s1 in segs:
            if _hitseg(s0, s1, skip):
                return False
            for o in ctx.routes.values():
                for i in range(len(o) - 1):
                    if _proper(s0, s1, o[i], o[i + 1]):
                        return False
        return True

    lane_ids = [nodes[n]["lane"] for n in nodes if isinstance(nodes.get(n, {}).get("lane"), int)]
    nlanes = (max(lane_ids) + 1) if lane_ids else 14
    rows = {ctx.TOPY}
    for i in range(nlanes):
        t0 = ctx.lane_y0 + i * geo["lane_h"]
        rows.add(t0 + 20.0)
        rows.add(t0 + geo["lane_h"] - 20.0)
    for _nid, _bx, _by, _bw, _bh in _boxes:      # 障碍框上下沿外 8px 也可作走廊行：绕行只需最小偏移
        rows.add(_by - 8.0)
        rows.add(_by + _bh + 8.0)
    rows = sorted(rows)

    _lh = []
    for key, kf, kt, sy, ty in ctx.long_haul:
        f, t = key.split("->")
        sx = pos[f]["x"] + pos[f]["w"]
        ex = pos[t]["x"]
        _lh.append((abs(ex - sx) + abs(ty - sy), key, f, t, sx, ex, sy, ty))
    _lh.sort(key=lambda r: (round(r[0], 1), r[1]))

    for man0, key, f, t, sx, ex, sy, ty in _lh:
        xu, xd = ctx.chan[key + "#up"], ctx.chan[key + "#dn"]
        cands = []
        for yc in sorted(set(rows) | {sy, ty}):
            pts = _dd([[sx, sy], [xu, sy], [xu, yc], [xd, yc], [xd, ty], [ex, ty]])
            if len(pts) < 2:
                continue
            cands.append((_len(pts), yc, pts))
        cands.sort(key=lambda c: (round(c[0], 1), c[1]))
        picked = None
        for L0, yc, pts in cands:
            if _valid(pts, (f, t)):
                picked = pts
                break
        if picked is None:
            picked = _dd([[sx, sy], [xu, sy], [xu, ctx.TOPY], [xd, ctx.TOPY], [xd, ty], [ex, ty]])
        ctx.routes[key] = picked



def stage_down_iface(ctx, pos):
    """下游接口块：右行至块左侧再上行。"""
    # ── 5) 下游接口块：走廊右行至块左侧，再上行进块左缘
    for key, kf, sy, bid in ctx.ext_down:
        b = pos[bid]
        rx = b["x"] - 30.0
        f = key.split("->")[0]
        sx = pos[f]["x"] + pos[f]["w"]
        up = ctx.chan[key + "#up"]
        bcy = b["y"] + b["h"] / 2.0
        ctx.routes[key] = [[sx, sy], [up, sy], [up, ctx.TOPY], [rx, ctx.TOPY], [rx, bcy], [b["x"], bcy]]



def stage_up_iface(ctx, pos):
    """上游接口块：块右缘 → 横 → 竖 → 首活动。"""
    # ── 6) 上游接口块：块右缘 → 短横 → 竖直 → 进首活动左缘
    for key, bid, t in ctx.ext_up:
        b, tp = pos[bid], pos[t]
        bcy = b["y"] + b["h"] / 2.0
        ty = tp["y"] + tp["h"] / 2.0
        cx = tp["x"] - 18.0
        ctx.routes[key] = [[b["x"] + b["w"], bcy], [cx, bcy], [cx, ty], [tp["x"], ty]]



def stage_chain(ctx, edges, ext_edges, gap_hi, geo, nodes, pos):
    """上下游链统一覆盖，六边形不可省。"""
    # ── 6c) 上下游链统一覆盖（模板附图：块→六边形→开始 / 活动→六边形→块，六边形不可省）
    #      这三段由本条统一成路，不再走带内通道（否则六边形与块同列相邻会被打成回折+左向段）
    for e in ext_edges:
        h, b = e["f"], e["t"]
        if nodes.get(h, {}).get("type") != "hex" or h not in pos or b not in pos:
            continue
        hb, bb = pos[h], pos[b]
        hy = hb["y"] + hb["h"] / 2.0
        ctx.routes[h + "->" + b] = [[hb["x"] + hb["w"], hy], [bb["x"], hy]]
        srcs = [x["f"] for x in edges if x["t"] == h] + [x["f"] for x in ext_edges if x["t"] == h]
        srcs = [s0 for s0 in srcs if s0 in pos]
        if not srcs:
            continue
        a0, ab = srcs[0], pos[srcs[0]]
        if nodes.get(a0, {}).get("type") == "ext":                 # 上游：块右缘 → 六边形
            by = ab["y"] + ab["h"] / 2.0
            ctx.routes[a0 + "->" + h] = ([[ab["x"] + ab["w"], by], [hb["x"], by], [hb["x"], hy]]
                                     if abs(by - hy) > 1.0 else [[ab["x"] + ab["w"], hy], [hb["x"], hy]])
        elif nodes.get(a0, {}).get("type") == "term":              # 六边形 → 开始（同列竖落）
            cx = hb["x"] + hb["w"] / 2.0
            ctx.routes[h + "->" + a0] = [[cx, hb["y"] + hb["h"]], [cx, ab["y"]]]
        else:                                                      # 下游：活动/汇合点 → 场景六边形（左进）
            # 通用规则（业务评审 2026-12-10 定）：从流出节点右缘流出，向右走；若流出节点
            # 同时流向「结束节点」，就与那条线同向合并（起步段共线），合并一段后在
            # 结束节点左缘之前向上直行到六边形中心高度，折右进六边形左缘。不冲天绕顶。
            # 合并段长度是随机数（在流出节点右缘之后、结束节点左缘之前任意取）；此处
            # 取结束节点左缘留 40px 间隙，作为确定值，保证重渲留痕可复现。
            sy = ab["y"] + ab["h"] / 2.0
            sx = ab["x"] + ab["w"]
            xup = hb["x"] - 40.0
            for _e in edges + ext_edges:
                if _e.get("f") == a0 and nodes.get(_e.get("t"), {}).get("type") == "term" \
                        and _e.get("t") in pos:
                    xup = pos[_e["t"]]["x"] - 40.0
                    break
            xup = max(sx + 1.0, min(xup, hb["x"] - 40.0))
            if abs(sy - hy) <= 1.0:                                # 同高：右行直进
                ctx.routes[a0 + "->" + h] = [[sx, sy], [hb["x"], hy]]
            else:                                                  # 异高：右行合并 → 向上直行 → 折右进
                ctx.routes[a0 + "->" + h] = [[sx, sy], [xup, sy], [xup, hy], [hb["x"], hy]]
    # 上游六边形 → 首活动：与"开始→首活动"共用同一条竖道（A16：同目标只许一条转折线）
    for e in edges:
        f0, t0 = e["f"], e["t"]
        if nodes.get(f0, {}).get("type") != "hex" or nodes[f0].get("band") != "up" or t0 not in pos:
            continue
        hb, tb = pos[f0], pos[t0]
        hy, ty = hb["y"] + hb["h"] / 2.0, tb["y"] + tb["h"] / 2.0
        hxr = hb["x"] + hb["w"]
        # REQ-66①（2026-12-17 用户实测）：六边形右缘已对齐其目标的「流入活动」右缘时 →
        # 自右顶点竖直升落（上下对齐）到目标中心线，再右行进左缘；横平竖直。
        preds = [e2["f"] for e2 in edges if e2["t"] == t0 and e2["f"] in pos
                 and nodes.get(e2["f"], {}).get("type") == "act"]
        if any(abs(pos[p0]["x"] + pos[p0]["w"] - hxr) <= 1.0 for p0 in preds):
            ctx.routes[f0 + "->" + t0] = [[hxr, hy], [hxr, ty], [tb["x"], ty]]
        else:
            xr = tb["x"] - 40.0
            ctx.routes[f0 + "->" + t0] = [[hb["x"] + hb["w"], hy], [xr, hy], [xr, ty], [tb["x"], ty]]

    # 六边形 → 开始：竖直落入开始顶边（模板附图：开始居中于六边形正下方）
    for e in edges:
        f0, t0 = e["f"], e["t"]
        if nodes.get(f0, {}).get("type") == "hex" and nodes[f0].get("band") == "up" \
                and nodes.get(t0, {}).get("type") == "term" and f0 in pos and t0 in pos:
            hb, sb = pos[f0], pos[t0]
            cx = hb["x"] + hb["w"] / 2.0
            ctx.routes[f0 + "->" + t0] = [[cx, hb["y"] + hb["h"]], [cx, sb["y"]]]
    # 开始 → 首活动
    for k, pts in list(ctx.routes.items()):
        f0, t0 = k.split("->")[:2]
        if nodes.get(f0, {}).get("type") == "term" and nodes.get(f0, {}).get("band") == "up" and t0 in pos:
            sb, tb = pos[f0], pos[t0]
            sy, ty = sb["y"] + sb["h"] / 2.0, tb["y"] + tb["h"] / 2.0
            ctx.routes[k] = [[sb["x"] + sb["w"], sy], [tb["x"] - 40.0, sy], [tb["x"] - 40.0, ty], [tb["x"], ty]]
    # REQ-66②：汇合符与唯一流入目标活动同中心线 → 自汇合符底边重心竖直线落入目标顶边（横平竖直）
    for e in edges:
        f0, t0 = e["f"], e["t"]
        if nodes.get(f0, {}).get("type") not in ("and", "gate") or f0 not in pos or t0 not in pos:
            continue
        if nodes.get(t0, {}).get("type") != "act":
            continue
        gb, tb = pos[f0], pos[t0]
        cx = gb["x"] + gb["w"] / 2.0
        if abs(cx - (tb["x"] + tb["w"] / 2.0)) <= 1.0:
            ctx.routes[f0 + "->" + t0] = [[cx, gb["y"] + gb["h"]], [cx, tb["y"]]]



def stage_sibling(ctx, edges, geo, nodes, pos):
    """兄弟六边形竖道按越上越靠右分配。"""
    # ── 6e) 兄弟六边形（父节点相同、父节点就是场景事件本身）：竖道按"越上越靠右"
    #      上分支竖段在最右，下分支横段从其左侧汇入——只在端点相接，不内部穿越（A17）
    _par = {}
    for e in edges:
        if e.get("loop") or nodes.get(e["t"], {}).get("type") != "hex":
            continue
        _par.setdefault(e["f"], []).append(e["t"])
    for _f, hs in _par.items():
        hs = [h for h in hs if h in pos]
        if len(hs) < 2:
            continue
        _ord = sorted(hs, key=lambda h: pos[h]["y"])          # 上→下
        _skip = {n.get("src_hex") for n in nodes.values() if n.get("type") == "to"}
        for _i, h0 in enumerate(_ord):
            if h0 in _skip:                     # 带"跳出圆"的分支由跳出线单独走，不在此重排
                continue
            hb = pos[h0]
            sx, sy = hb["x"] + hb["w"], hb["y"] + hb["h"] / 2.0
            for e in edges:
                if e["f"] != h0 or e.get("loop") or e["t"] not in pos:
                    continue
                tb = pos[e["t"]]
                ty = tb["y"] + tb["h"] / 2.0
                if abs(sy - ty) < 1.0:
                    ctx.routes[h0 + "->" + e["t"]] = [[sx, sy], [tb["x"], ty]]
                    continue
                _lim = tb["x"] - 24.0
                _xc = None
                # V2.11：源与目标相隔 ≥2 列时（同源兄弟被归到同一列后常见），竖道必须落在
                # **目标前一列的通道内**，横段走在源行上。若仍按"源右侧 +20"起算，竖道会从
                # 源与目标之间的活动行中穿过，切断该行的活动直连（实测切断了 场景①→012 的入线）。
                _gapk = int(round((tb["x"] - hb["x"]) / float(geo["pitch"])))
                if _gapk >= 2:
                    _cands = [_lim - 28.0 * (len(_ord) - 1 - _i) - 12.0 * _d for _d in range(0, 22)]
                else:
                    _cands = [sx + 20.0 + 28.0 * (len(_ord) - 1 - _i) + 12.0 * _d for _d in range(0, 22)]
                for _x2 in _cands:                  # 竖道不许压任何其它标识（跳出圆也在内）
                    if _x2 <= sx + 6 or _x2 >= tb["x"] - 6:
                        continue
                    if not any(k2 not in (h0, e["t"])
                               and b2["x"] - 6 < _x2 < b2["x"] + b2["w"] + 6
                               and b2["y"] - 6 < max(sy, ty) and min(sy, ty) < b2["y"] + b2["h"] + 6
                               for k2, b2 in pos.items()):
                        _xc = _x2
                        break
                if _xc is None:
                    _xc = _lim
                _blk = [b2 for k2, b2 in pos.items() if k2 not in (h0, e["t"])
                        and b2["y"] - 6 < ty < b2["y"] + b2["h"] + 6
                        and _xc < b2["x"] + b2["w"] + 6 and b2["x"] < tb["x"]]
                if _blk:                        # 横段被挡：下沉到挡路框下方再右行、回升进左缘
                    _yb = max(b2["y"] + b2["h"] for b2 in _blk) + 22.0
                    ctx.routes[h0 + "->" + e["t"]] = [[sx, sy], [_xc, sy], [_xc, _yb],
                                                  [tb["x"] - 26.0, _yb], [tb["x"] - 26.0, ty], [tb["x"], ty]]
                else:
                    ctx.routes[h0 + "->" + e["t"]] = [[sx, sy], [_xc, sy], [_xc, ty], [tb["x"], ty]]



def stage_hex_to_act(ctx, nodes, pos):
    """六边形→活动：被挡时先升框上 8px 再右行落回。"""
    # ── 6h) 六边形 → 活动：同高直连若被中间框挡住，先升到该框上方 8px、右行、再落回目标中心线
    for _k in list(ctx.routes):
        f0, t0 = _k.split("->")[:2]
        if nodes.get(f0, {}).get("type") != "hex" or f0 not in pos or t0 not in pos:
            continue
        if nodes.get(t0, {}).get("type") not in ("act", "and", "term"):
            continue
        A, B = pos[f0], pos[t0]
        sx, sy = A["x"] + A["w"], A["y"] + A["h"] / 2.0
        tx, ty = B["x"], B["y"] + B["h"] / 2.0
        if abs(sy - ty) > 1.0:
            continue
        _blk = [b2 for k2, b2 in pos.items()
                if k2 not in (f0, t0) and b2["x"] > sx + 6 and b2["x"] + 6 < tx
                and b2["y"] - 6 < sy < b2["y"] + b2["h"] + 6]
        if not _blk:
            continue
        # 让开高度必须"超过兄弟六边形的横向出线"：否则会横穿它们（A17）
        # 让开高度取"所有兄弟出线之上"（或之下）：只在上方就够，且不与兄弟横段同高
        _sib_y = [pos[k2]["y"] + pos[k2]["h"] / 2.0 for k2, v2 in nodes.items()
                  if v2.get("type") == "hex" and k2 != f0 and k2 in pos
                  and abs(pos[k2]["x"] - A["x"]) < 1.0]
        # 上绕/下绕两个候选，取"横向段不与已定竖道相交"的那一侧（A17）
        def _vx_range():
            out = []
            for _kk, _pp in ctx.routes.items():
                if _kk == _k:
                    continue
                for _i2 in range(len(_pp) - 1):
                    p2, q2 = _pp[_i2], _pp[_i2 + 1]
                    if abs(p2[0] - q2[0]) < 1e-6 and abs(p2[1] - q2[1]) > 1e-6:
                        out.append((p2[0], min(p2[1], q2[1]), max(p2[1], q2[1])))
            return out
        _vr = _vx_range()
        _up = min(b2["y"] for b2 in _blk) - 12.0
        _dn = max(b2["y"] + b2["h"] for b2 in _blk) + 12.0
        _hit_up = any(_lo < vx < _hi and min(_up, sy) < vy1 and max(_up, sy) > vy0
                      for vx, vy0, vy1 in _vr for _lo, _hi in [(min(sx, tx), max(sx, tx))])
        _hit_dn = any(_lo < vx < _hi and min(_dn, sy) < vy1 and max(_dn, sy) > vy0
                      for vx, vy0, vy1 in _vr for _lo, _hi in [(min(sx, tx), max(sx, tx))])
        # 挡路的是场景事件六边形时一律下绕：六边形上方常有上游来的竖道，下沿是空的
        if any(nodes.get(k2, {}).get("type") == "hex" for k2, b2 in pos.items()
               if b2 in _blk) or (_hit_up and not _hit_dn):
            _yb = _dn
        else:
            _yb = _up
        if _sib_y:
            _yb = min(_yb, min(_sib_y) - 14.0)
        if sy - _yb < 12 or _yb < ctx.TOPY + 6:
            _yb = max(b2["y"] + b2["h"] for b2 in _blk) + 16.0
            if _sib_y:
                _yb = max(_yb, max(_sib_y) + 16.0)
        # 竖道必须落在"所有兄弟六边形右侧、且在所有已定兄弟竖道右侧"，
        # 这样升/降时不会横穿兄弟的横段（A17）
        _prev = [pp[1][0] for kk, pp in ctx.routes.items()
                 if len(pp) >= 3 and kk.split("->")[0] in pos and kk != _k
                 and abs(pos[kk.split("->")[0]]["x"] - A["x"]) < 1.0]
        # sy 上的横段只走到兄弟竖道右侧 12px 就转竖，长度最小；再右行到目标左缘外 26
        # 竖道取"目标左缘外 26"，且必须位于兄弟竖道右侧 12px 以外（避免横穿兄弟横段）
        _xr2 = max([tx - 26.0] + [ctx.x0 + 12.0 for ctx.x0 in _prev])
        # 若 sy 段会穿过上游来的竖道，就先竖直升到 _yb 再右行（竖先横后）
        _vs = []
        for _kk, _pp in ctx.routes.items():
            if _kk == _k:
                continue
            for _i2 in range(len(_pp) - 1):
                p2, q2 = _pp[_i2], _pp[_i2 + 1]
                if abs(p2[0] - q2[0]) < 1e-6 and min(p2[1], q2[1]) < sy < max(p2[1], q2[1])                         and sx < p2[0] < tx:
                    _vs.append(p2[0])
        if _vs:
            _xv = max(_vs) + 12.0
            ctx.routes[_k] = [[sx, sy], [_xv, sy], [_xv, _yb], [tx - 26.0, _yb],
                          [tx - 26.0, ty], [tx, ty]]
        else:
            ctx.routes[_k] = [[sx, sy], [_xr2, sy], [_xr2, _yb],
                          [tx - 26.0, _yb], [tx - 26.0, ty], [tx, ty]]



def stage_vdedup(ctx, pos):
    """竖道重复消解。"""
    # ── 6i) 竖道重复消解：两个"不同源、不同目标"的线若共用同一竖道 x，
    #      后来的那条整体右移 16px（只动它自己的竖段与相邻横段端点）
    def _vsegs(pts):
        out = []
        for i2 in range(len(pts) - 1):
            p1, q1 = pts[i2], pts[i2 + 1]
            if abs(p1[0] - q1[0]) < 1e-6 and abs(p1[1] - q1[1]) > 1e-6:
                out.append((i2, round(p1[0], 1)))
        return out

    _used = {}
    for k, pts in list(ctx.routes.items()):
        f0, t0 = k.split("->")[0], k.split("->")[-1]
        for i2, ctx.x0 in _vsegs(pts):
            _clash = None
            for (kk, ii), xx in _used.items():
                f1, t1 = kk.split("->")[0], kk.split("->")[-1]
                if abs(xx - ctx.x0) < 1.0 and f0 != f1 and t0 != t1                         and f0 in pos and f1 in pos and abs(pos[f0]["x"] - pos[f1]["x"]) > 1.0:
                    _clash = (kk, ii, xx)
                    break
            if _clash:
                _nx = ctx.x0 + 16.0
                pts[i2][0] = _nx
                pts[i2 + 1][0] = _nx
                ctx.routes[k] = pts
                _used[(k, i2)] = _nx
            else:
                _used[(k, i2)] = ctx.x0



def stage_hcross(ctx, nodes, pos):
    """横段越框改走下沿。"""
    # ── 6j) 横段越框（非端点）时改走该框下沿：这次交叉来自"上绕"，改下绕即可避开上游来的竖道
    _hexs = [(k, b) for k, b in pos.items() if nodes.get(k, {}).get("type") == "hex"]
    for _k, _pts in list(ctx.routes.items()):
        f0, t0 = _k.split("->")[0], _k.split("->")[-1]
        for _i in range(len(_pts) - 1):
            p1, q1 = _pts[_i], _pts[_i + 1]
            if abs(p1[1] - q1[1]) > 1e-6 or abs(p1[0] - q1[0]) < 8:
                continue
            _lo, _hi = min(p1[0], q1[0]), max(p1[0], q1[0])
            for hk, hb in _hexs:
                if hk in (f0, t0):
                    continue
                if hb["x"] < _hi and hb["x"] + hb["w"] > _lo and hb["y"] < p1[1] < hb["y"] + hb["h"]:
                    _yb = hb["y"] + hb["h"] + 18.0
                    _pts[_i][1] = _yb
                    _pts[_i + 1][1] = _yb
                    ctx.routes[_k] = _pts
                    break



def stage_cross_fix(ctx, pos):
    """收尾消交叉：平移到最近空行。"""
    # ── 6k) 收尾消交叉：横段若与别的竖段"内部相交"，把该横段平移到最近的空行
    def _prop(p1, q1, p2, q2):
        if abs(p1[1] - q1[1]) < 1e-6 and abs(p2[0] - q2[0]) < 1e-6:
            h, v = (p1, q1), (p2, q2)
        elif abs(p1[0] - q1[0]) < 1e-6 and abs(p2[1] - q2[1]) < 1e-6:
            h, v = (p2, q2), (p1, q1)
        else:
            return False
        x, y = v[0][0], h[0][1]
        return (min(h[0][0], h[1][0]) + 1 < x < max(h[0][0], h[1][0]) - 1
                and min(v[0][1], v[1][1]) + 1 < y < max(v[0][1], v[1][1]) - 1)

    for _k, _pts in list(ctx.routes.items()):
        for _i in range(len(_pts) - 1):
            p1, q1 = _pts[_i], _pts[_i + 1]
            if abs(p1[1] - q1[1]) > 1e-6 or abs(p1[0] - q1[0]) < 10:
                continue
            _bad = False
            for _kk, _pp in ctx.routes.items():
                if _kk == _k:
                    continue
                for _j in range(len(_pp) - 1):
                    if _prop(p1, q1, _pp[_j], _pp[_j + 1]):
                        _bad = True
                        break
                if _bad:
                    break
            if not _bad:
                continue
            # 平移方向先朝目标（目标在下先下移、在上先上移）：避免"往反方向绕顶"的长绕行
            _pf, _pt = _k.split("->")[0], _k.split("->")[-1]
            _down = (_pt in pos and _pf in pos
                     and (pos[_pt]["y"] + pos[_pt]["h"] / 2.0) > (pos[_pf]["y"] + pos[_pf]["h"] / 2.0))
            _steps = [22.0, 44.0, 66.0, 88.0, 110.0, 132.0, 154.0, 176.0, 198.0, 220.0]
            _order = [d for s0 in _steps for d in ((s0, -s0) if _down else (-s0, s0))]
            for _dy in _order:
                _y2 = p1[1] + _dy
                _o1, _o2 = [_p1 for _p1 in p1], [_q1 for _q1 in q1]
                _o1[1] = _y2
                _o2[1] = _y2
                _ok = True
                for _kk, _pp in ctx.routes.items():
                    if _kk == _k:
                        continue
                    for _j in range(len(_pp) - 1):
                        if _prop(_o1, _o2, _pp[_j], _pp[_j + 1]):
                            _ok = False
                            break
                    if not _ok:
                        break
                # 不许穿框
                if _ok:
                    for _k2, _b in pos.items():
                        if _b["x"] - 6 < max(_o1[0], _o2[0]) and min(_o1[0], _o2[0]) < _b["x"] + _b["w"] + 6                                 and _b["y"] - 6 < _y2 < _b["y"] + _b["h"] + 6:
                            _ok = False
                            break
                if _ok:
                    _pts[_i][1] = _y2
                    _pts[_i + 1][1] = _y2
                    ctx.routes[_k] = _pts
                    break



def stage_dedup_pts(ctx):
    """折点去重：去掉零长段。"""
    # ── 7) 折点去重：同一 y 的端点直连时通道竖段长度为零，去掉零长段
    #      （A22 要求全部线段横平竖直且无零长度段）
    for k, pts in list(ctx.routes.items()):
        out = [list(pts[0])]
        for p in pts[1:]:
            if abs(p[0] - out[-1][0]) > 1e-6 or abs(p[1] - out[-1][1]) > 1e-6:
                out.append(list(p))
        if abs(out[0][0] - out[-1][0]) < 1e-6 and abs(out[0][1] - out[-1][1]) < 1e-6:
            out = out[:-1]
        _o = [out[0]]
        for q in out[1:]:
            _o.append(q)
            while len(_o) >= 3:
                a1, b1, c1 = _o[-3], _o[-2], _o[-1]
                _col = (abs(a1[0] - b1[0]) < 1e-6 and abs(b1[0] - c1[0]) < 1e-6) or                        (abs(a1[1] - b1[1]) < 1e-6 and abs(b1[1] - c1[1]) < 1e-6)
                if _col:
                    _o.pop(-2)
                else:
                    break
        ctx.routes[k] = _o

    return ctx.routes



def route_all(pos, nodes, edges, froms, ext_edges, loop_edges, geo):
    """把布局结果算成走线；实现分散在 15 个阶段函数里。"""
    ctx = RouteCtx(geo, pos)
    stage_jump_edges(ctx, loop_edges=loop_edges, pos=pos)
    stage_collect(ctx, col=col, edges=edges, pos=pos)
    stage_iface_edges(ctx, col=col, edges=edges, ext_edges=ext_edges, nodes=nodes, pos=pos)
    stage_order(ctx, gap_hi=gap_hi, gap_lo=gap_lo, pos=pos)
    stage_build(ctx, pos=pos)
    stage_long_haul(ctx, geo=geo, nodes=nodes, pos=pos)
    stage_down_iface(ctx, pos=pos)
    stage_up_iface(ctx, pos=pos)
    stage_chain(ctx, edges=edges, ext_edges=ext_edges, gap_hi=gap_hi, geo=geo, nodes=nodes, pos=pos)
    stage_sibling(ctx, edges=edges, geo=geo, nodes=nodes, pos=pos)
    stage_hex_to_act(ctx, nodes=nodes, pos=pos)
    stage_vdedup(ctx, pos=pos)
    stage_hcross(ctx, nodes=nodes, pos=pos)
    stage_cross_fix(ctx, pos=pos)
    stage_inflow_align(ctx, nodes=nodes, pos=pos, edges=edges)
    stage_dedup_pts(ctx)
    return ctx.routes


def stage_inflow_align(ctx, nodes, pos, edges):
    """REQ-85①（2026-12-18 用户实测）：同一目标的多条流入线上下垂直对齐。

    若目标的某条流入来自上游 hex（band=up）且其竖段已在 x=xr（六边形右缘），
    其它「act→该目标」的 4 点折线（竖段 x 与 hex 不同）改走同一 x=xr。"""
    hexin = {}
    for e in edges:
        f0, t0 = e.get("f"), e.get("t")
        if nodes.get(f0, {}).get("type") == "hex" and f0 in pos and t0 in pos:
            bt = ctx.routes.get(f0 + "->" + t0)
            if bt and len(bt) >= 2 and abs(bt[0][0] - bt[1][0]) < 1e-6:
                hexin.setdefault(t0, set()).add(round(bt[0][0], 1))
    for t0, xs in hexin.items():
        if len(xs) != 1:
            continue
        xr = next(iter(xs))
        for k, pts in list(ctx.routes.items()):
            if not k.endswith("->" + t0):
                continue
            f0 = k.split("->")[0]
            if nodes.get(f0, {}).get("type") != "act":
                continue
            if len(pts) == 4 and abs(pts[1][0] - pts[2][0]) < 1e-6 \
                    and abs(pts[0][1] - pts[1][1]) < 1e-6 and abs(pts[2][1] - pts[3][1]) < 1e-6:
                pts[1][0] = xr
                pts[2][0] = xr
