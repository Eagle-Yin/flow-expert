# -*- coding: utf-8 -*-
"""流程图生成入口：读 spec，落坐标，出走线，画 PNG。

实现分散在同目录三个模块里——
  fg_common.py  字体/折行/拓扑分层/走线基元
  fg_layout.py  坐标（Lay 的 15 个阶段）
  fg_render.py  PIL 绘制
这里只留常量、main() 与对外重导出，保证旧调用方零改动。"""
import json
import os
import sys

from fg_common import *          # noqa: F401,F403  常量与工具
from fg_layout import Lay, layout
from fg_render import render, svg_edges
from fg_common import route_mjs
from router15 import route_all, align_fanout_verticals


def _round17_post_routes(routes, pos, nodes, edges):
    """Round17 UAT-R20/R21: minimal-bend post-pass for special top-band events.

    Only round17 graphs use this; ordinary/legacy graphs are untouched.
    * start_split scenario hex in the top band: 2-bend route to each activity.
    * S -> start_split hex: 2-bend route via a free channel left of the hex.
    * not-yet-retired top-band scenario hex (single target activity): 2-bend route.
    """
    def _entry_point(t, ty):
        # R34 port principle: normal flow always enters the activity body directly
        # on its left-edge centerline; FROM jump circles are annotations only.
        if not any(n.get("start_branch_event") for n in nodes.values()):
            for nid, bx in pos.items():
                if nid.startswith("FROM_%s_" % t) and bx["y"] - 0.5 <= ty <= bx["y"] + bx["h"] + 0.5:
                    return bx["x"], ty
        return pos[t]["x"], ty

    def _two_bend(h, t, xv_delta):
        hb, tb = pos[h], pos[t]
        sx, sy = hb["x"] + hb["w"], hb["y"] + hb["h"] / 2.0
        ty = tb["y"] + tb["h"] / 2.0
        tx, ty = _entry_point(t, ty)
        xv = max(sx + 18.0, tx - xv_delta)
        return [[sx, sy], [xv, sy], [xv, ty], [tx, ty]]

    start_hexes = sorted(
        [h for h, n in nodes.items() if (n.get("start_split") or n.get("start_branch_event")) and h in pos],
        key=lambda h: (pos[h]["y"], pos[h]["x"]),
    )
    for _hi, h in enumerate(start_hexes):
        for e in edges:
            if e.get("f") != h or e.get("loop"):
                continue
            t = e["t"]
            if t in pos and nodes.get(t, {}).get("type") == "act":
                key = h + "->" + t
                delta = 54.0 if ("FROM_%s_0" % t) in pos else 18.0
                if _hi == 0:
                    routes[key] = _two_bend(h, t, delta)
                else:
                    # Lower start-branch event: go below the activity row first, then
                    # right/up to the target so it never crosses the upper branch.
                    hb, tb = pos[h], pos[t]
                    sx0, sy0 = hb["x"] + hb["w"], hb["y"] + hb["h"] / 2.0
                    ty0 = tb["y"] + tb["h"] / 2.0
                    tx0, ty0 = _entry_point(t, ty0)
                    xv0 = max(sx0 + 18.0, tx0 - delta)
                    xd = sx0 + 20.0
                    yturn = tb["y"] + tb["h"] + 18.0
                    routes[key] = [[sx0, sy0], [xd, sy0], [xd, yturn], [xv0, yturn], [xv0, ty0], [tx0, ty0]]
        # S -> start_split: free channel between start right edge and hex left edge
        for k in list(routes):
            if not k.endswith("->" + h):
                continue
            f = k.split("->")[0]
            if nodes.get(f, {}).get("type") != "term" or f not in pos:
                continue
            fb, hb = pos[f], pos[h]
            sx = fb["x"] + fb["w"]
            sy = fb["y"] + fb["h"] / 2.0
            hx = hb["x"]
            hy = hb["y"] + hb["h"] / 2.0
            xv = max(sx + 20.0, hx - 40.0)
            if xv >= hx:
                xv = (sx + hx) / 2.0
            if abs(sy - hy) < 0.6 and _hi == 0:
                routes[k] = [[sx, sy], [hx, hy]]
            elif _hi == 0:
                # 5-point form (collinear mid point) keeps this deliberately chosen
                # start-entry channel intact (the generic 2-bend crossing repairer
                # otherwise re-centres it into the upstream hex box).
                routes[k] = [[sx, sy], [xv, sy], [xv, (sy + hy) / 2.0], [xv, hy], [hx, hy]]
            else:
                # R34: lower start-branch event is stacked below the first in the same
                # column; route down a free channel left of the hex column.
                _xc1 = sx + 57.0
                routes[k] = [[sx, sy], [_xc1, sy], [_xc1, hy], [hx, hy]]
    # top-band single-target scenario hex (not iface/downstream): 2-bend route
    for h, n in nodes.items():
        if h not in pos or n.get("type") != "hex" or n.get("start_split") or n.get("start_branch_event") or n.get("iface") or n.get("downstream"):
            continue
        hb = pos[h]
        if hb["y"] + hb["h"] / 2.0 > 60.0:
            continue
        outs = [e["t"] for e in edges if e.get("f") == h and not e.get("loop")
                and e["t"] in pos and nodes.get(e["t"], {}).get("type") == "act"]
        if len(outs) == 1:
            t = outs[0]
            delta = 54.0 if ("FROM_%s_0" % t) in pos else 18.0
            routes[h + "->" + t] = _two_bend(h, t, delta)
    # upstream iface hex whose current path pierces another box: route down a free channel
    def _seg_hits(pts, skip):
        for a, b in zip(pts, pts[1:]):
            x1, y1 = a; x2, y2 = b
            for nid, bx in pos.items():
                if nid in skip or nodes.get(nid, {}).get("type") == "ext":
                    continue
                if abs(x1 - x2) < 0.01:  # vertical
                    if bx["x"] + 1 < x1 < bx["x"] + bx["w"] - 1:
                        if min(max(y1, y2), bx["y"] + bx["h"]) - max(min(y1, y2), bx["y"]) > 1:
                            return nid
                elif abs(y1 - y2) < 0.01:  # horizontal
                    if bx["y"] + 1 < y1 < bx["y"] + bx["h"] - 1:
                        if min(max(x1, x2), bx["x"] + bx["w"]) - max(min(x1, x2), bx["x"]) > 1:
                            return nid
        return None
    for k in list(routes):
        f, _, t = k.partition("->")
        if f not in pos or t not in pos:
            continue
        fn = nodes.get(f, {})
        if fn.get("type") != "hex" or not (fn.get("iface") or fn.get("band") in ("up", "down")) or fn.get("start_split") or fn.get("start_branch_event"):
            continue
        pts = routes[k]
        if _seg_hits(pts, {f, t}) is None:
            continue
        hb, tb = pos[f], pos[t]
        sx = hb["x"] + hb["w"]
        sy = hb["y"] + hb["h"] / 2.0
        ty = tb["y"] + tb["h"] / 2.0
        tx = _entry_point(t, ty)[0] if nodes.get(t, {}).get("type") == "act" else tb["x"]
        # free channel: stay left of any top-band start_split hex
        hx_lefts = [pos[h]["x"] for h in start_hexes if pos[h]["x"] > sx + 10]
        xv = sx + 64.0
        if hx_lefts:
            if len(start_hexes) > 1:
                xv = max(sx + 14.0, min(hx_lefts) - 110.0)
            else:
                xv = max(sx + 18.0, min(hx_lefts) - 20.0)
        if xv >= tx - 4:
            xv = (sx + tx) / 2.0
        routes[k] = [[sx, sy], [xv, sy], [xv, ty], [tx, ty]]
    return routes


def canonical_name(spec: dict) -> str:
    """规范文件名：3.2-<L4 名>.png；L4 名来自 spec.meta.name。"""
    name = ((spec.get("meta") or {}).get("name") or "").strip()
    if not name:
        return "3.2.png"
    safe = name.replace("/", "_").replace("\\", "_").replace(":", "_")
    return "3.2-%s.png" % safe


def _round17_fix_crossings(routes, pos, nodes, edges):
    """Round17: repair single-crossing simple 2-bend routes by shifting the vertical channel.

    Legitimate-only: keeps endpoints and bend count identical, avoids boxes and eliminates
    strict interior crossings (T-junctions/overlaps remain allowed by A17)."""
    def _segs(pts):
        return list(zip(pts, pts[1:]))

    def _cross(s1, s2):
        (x1, y1), (x2, y2) = s1
        (x3, y3), (x4, y4) = s2
        v = h = None
        if abs(x1 - x2) < 0.01 and abs(y3 - y4) < 0.01:
            v, h = s1, s2
        elif abs(y1 - y2) < 0.01 and abs(x3 - x4) < 0.01:
            v, h = s2, s1
        else:
            return False
        x = v[0][0]
        y = h[0][1]
        if not (min(v[0][1], v[1][1]) + 0.01 < y < max(v[0][1], v[1][1]) - 0.01):
            return False
        if not (min(h[0][0], h[1][0]) + 0.01 < x < max(h[0][0], h[1][0]) - 0.01):
            return False
        return True

    def _hits_box(sg, bx):
        (x1, y1), (x2, y2) = sg
        if abs(x1 - x2) < 0.01:
            if bx["x"] + 1 < x1 < bx["x"] + bx["w"] - 1:
                return min(max(y1, y2), bx["y"] + bx["h"]) - max(min(y1, y2), bx["y"]) > 1
        elif abs(y1 - y2) < 0.01:
            if bx["y"] + 1 < y1 < bx["y"] + bx["h"] - 1:
                return min(max(x1, x2), bx["x"] + bx["w"]) - max(min(x1, x2), bx["x"]) > 1
        return False

    for k in list(routes):
        pts = routes[k]
        if len(pts) != 4:
            continue
        if not (abs(pts[0][1] - pts[1][1]) < 0.01 and abs(pts[1][0] - pts[2][0]) < 0.01
                and abs(pts[2][1] - pts[3][1]) < 0.01):
            continue
        f, _, t = k.partition("->")
        sx, sy = pts[0]
        tx, ty = pts[3]
        xv0 = pts[1][0]

        def bad(cand):
            for sg in _segs(cand):
                for nid, bx in pos.items():
                    if nid in (f, t) or nodes.get(nid, {}).get("type") == "ext":
                        continue
                    if _hits_box(sg, bx):
                        return True
            for k2, pts2 in routes.items():
                if k2 == k:
                    continue
                for a in _segs(cand):
                    for b in _segs(pts2):
                        if _cross(a, b):
                            return True
            return False

        if not bad(pts):
            continue
        lo, hi = int(sx + 18.0), int(tx - 18.0)
        best = None
        for xv in range(lo, hi + 1, 2):
            cand = [[sx, sy], [float(xv), sy], [float(xv), ty], [tx, ty]]
            if bad(cand):
                continue
            score = abs(xv - xv0)
            if best is None or score < best[0]:
                best = (score, cand)
        if best is not None:
            routes[k] = best[1]
    return routes


def _round17_finalize_routes(routes, pos, nodes, edges):
    """Round17 UAT-R20/R21 explicit minimal-bend paths for top-band scenario events."""
    def _entry(t, ty):
        # R34 port principle: normal flow always enters the activity body directly.
        if not any(n.get("start_branch_event") for n in nodes.values()):
            for nid, bx in pos.items():
                if nid.startswith("FROM_%s_" % t) and bx["y"] - 0.5 <= ty <= bx["y"] + bx["h"] + 0.5:
                    return bx["x"]
        return pos[t]["x"]

    starts = sorted(
        [h for h, n in nodes.items() if (n.get("start_split") or n.get("start_branch_event")) and h in pos],
        key=lambda h: (pos[h]["y"], pos[h]["x"]),
    )
    _is_branch_start = any(nodes.get(h, {}).get("start_branch_event") for h in starts)
    for _hi, h in enumerate(starts):
        hb = pos[h]
        hx = hb["x"]
        hy = hb["y"] + hb["h"] / 2.0
        sxh = hx + hb["w"]
        for k in list(routes):
            if not k.endswith("->" + h):
                continue
            f = k.split("->")[0]
            fb = pos.get(f)
            if fb is None:
                continue
            sx = fb["x"] + fb["w"]
            sy = fb["y"] + fb["h"] / 2.0
            if _hi == 0 and abs(sy - hy) < 0.6:
                _blk_ext = any(nodes.get(eid, {}).get("type") == "ext" and eid in pos
                               and pos[eid]["x"] >= sx - 1 and pos[eid]["x"] + pos[eid]["w"] <= hx
                               and pos[eid]["y"] <= sy <= pos[eid]["y"] + pos[eid]["h"]
                               for eid in nodes)
                if _blk_ext:
                    routes[k] = [[sx, sy], [sx + 12.0, sy], [sx + 12.0, 8.0],
                                 [hx - 15.0, 8.0], [hx - 15.0, hy], [hx, hy]]
                else:
                    routes[k] = [[sx, sy], [hx, hy]]
            elif _hi == 0:
                xv = max(sx + 20.0, hx - 40.0)
                if xv >= hx:
                    xv = (sx + hx) / 2.0
                routes[k] = [[sx, sy], [xv, sy], [xv, hy], [hx, hy]]
            else:
                # R34: lower start-branch event is stacked in the same column; route
                # down a channel left of the start-event column, never through a box.
                _ext_between = any(
                    nodes.get(eid, {}).get("type") == "ext" and eid in pos
                    and pos[eid]["x"] >= sx - 1 and pos[eid]["x"] + pos[eid]["w"] <= hx
                    for eid in nodes
                )
                xv = (sx + 20.0) if _ext_between else (sx + 57.0)
                if hx - sx < 70.0:
                    xv = sx + max(4.0, (hx - sx) / 2.0)
                routes[k] = [[sx, sy], [xv, sy], [xv, hy], [hx, hy]]
        for e in edges:
            if e.get("f") != h or e.get("loop"):
                continue
            t = e["t"]
            if t not in pos or nodes.get(t, {}).get("type") != "act":
                continue
            tb = pos[t]
            ty = tb["y"] + tb["h"] / 2.0
            tx = _entry(t, ty)
            has_from = any(nid.startswith("FROM_%s_" % t) and pos[nid]["y"] - 0.5 <= ty <= pos[nid]["y"] + pos[nid]["h"] + 0.5
                           for nid in pos)
            xv = max(sxh + 18.0, tx - (54.0 if has_from else 18.0))
            if xv >= tx - 4:
                xv = (sxh + tx) / 2.0
            if _hi == 0:
                if _is_branch_start and len(starts) > 1:
                    # top row = far-target branch: straight right on its own row
                    # (above all activity boxes) then down near the target and right
                    # into the activity body = exactly 2 bends (optimal path).
                    xnear = tx - 30.0
                    routes[h + "->" + t] = [[sxh, hy], [xnear, hy], [xnear, ty], [tx, ty]]
                else:
                    routes[h + "->" + t] = [[sxh, hy], [xv, hy], [xv, ty], [tx, ty]]
            else:
                # Lower branch: rise above the top band, travel right in the clean
                # top corridor, then drop just left of the target's FROM circles.
                xd = sxh + 20.0
                _merged_ext = any(
                    _e.get("kind") == "ext" and _e.get("t") in starts for _e in edges
                )
                if _merged_ext:
                    # Upstream ext occupies the lane left of the start column: go DOWN
                    # below the target row's FROM/TO circles, then right in the clean
                    # lower corridor, up at (tx - 2 columns), and horizontally into the
                    # target — avoids crossing the upper branch and direct 002→003.
                    xd = sxh + 15.0
                    yturn = ty + 270.0
                    xup = tx - 40.0
                    ty2 = ty + 26.0
                    routes[h + "->" + t] = [[sxh, hy], [xd, hy], [xd, yturn], [xup, yturn], [xup, ty2], [tx, ty2]]
                else:
                    if _is_branch_start and len(starts) > 1:
                        # lower row = near-target branch: tight right-exit channel
                        # down to the target row, then straight into the target.
                        xd2 = sxh + 14.0
                        routes[h + "->" + t] = [[sxh, hy], [xd2, hy], [xd2, ty], [tx, ty]]
                    else:
                        ytop = 8.0
                        xnear = tx - 30.0
                        routes[h + "->" + t] = [[sxh, hy], [xd, hy], [xd, ytop], [xnear, ytop], [xnear, ty], [tx, ty]]
    # upstream interface hex -> activity: drop through a free channel left of the start hex
    if starts:
        hleft = min(pos[h]["x"] for h in starts)
        for k in list(routes):
            f, _, t = k.partition("->")
            if f not in pos or t not in pos:
                continue
            fn = nodes.get(f, {})
            if fn.get("type") != "hex" or fn.get("start_split") or not (fn.get("iface") or fn.get("band") in ("up", "down")):
                continue
            if nodes.get(t, {}).get("type") != "act":
                continue
            hb, tb = pos[f], pos[t]
            sx, sy = hb["x"] + hb["w"], hb["y"] + hb["h"] / 2.0
            ty = tb["y"] + tb["h"] / 2.0
            if _is_branch_start and len(starts) > 1:
                xv = sx + 4.0
            else:
                xv = max(sx + 18.0, hleft - 40.0)
            if xv < tb["x"]:
                routes[k] = [[sx, sy], [xv, sy], [xv, ty], [tb["x"], ty]]
        # R34: upstream trigger hex feeding the SAME activity as a start-branch
        # event must route above the stacked start events and descend just left of
        # the target, avoiding the start-branch vertical/diagonal channels.
        _start_tgts = {}
        for _e in edges:
            if _e.get("f") in starts and nodes.get(_e.get("t"), {}).get("type") == "act":
                _start_tgts.setdefault(_e.get("t"), []).append(_e.get("f"))
        for k in list(routes):
            f, _, t = k.partition("->")
            if f not in pos or t not in pos:
                continue
            fn = nodes.get(f, {})
            if fn.get("type") != "hex" or fn.get("iface") != "up" or t not in _start_tgts:
                continue
            hb, tb = pos[f], pos[t]
            sx = hb["x"] + hb["w"]; sy = hb["y"] + hb["h"] / 2.0
            ty = tb["y"] + tb["h"] / 2.0
            # exit right and drop immediately left of the S→start-event channel
            routes[k] = [[sx, sy], [sx + 14.0, sy], [sx + 14.0, ty], [tb["x"], ty]]
    # R35/R34-new: downstream-call event placed in the top band (above all
    # swimlanes): route the source activity's call edge around the top-row
    # siblings and over the top band to the hex, then short right into ext.
    for k in list(routes):
        f, _, t = k.partition("->")
        if f not in pos or t not in pos:
            continue
        if not (nodes.get(f, {}).get("type") == "act" and nodes.get(t, {}).get("type") == "hex"
                and nodes.get(t, {}).get("downstream")):
            continue
        sb, hb = pos[f], pos[t]
        if hb["y"] + hb["h"] / 2.0 >= sb["y"]:
            continue
        sx = sb["x"] + sb["w"]; sy = sb["y"] + sb["h"] / 2.0
        xv = sx + 75.0
        ytop = 8.0
        hy = hb["y"] + hb["h"] / 2.0
        if xv < hb["x"]:
            # A50 compliant: right-out → ONE continuous vertical rise → right-in.
            routes[k] = [[sx, sy], [xv, sy], [xv, hy], [hb["x"], hy]]
    # R35/R34-new: a forward branch event moved into the top zone (below the very
    # top row but above all swimlanes): use the clean corridor just left of its
    # target activity and enter the activity body directly (2 bends, optimal).
    for k in list(routes):
        f, _, t = k.partition("->")
        if f not in pos or t not in pos:
            continue
        fn, tn = nodes.get(f, {}), nodes.get(t, {})
        if fn.get("type") != "hex" or tn.get("type") != "act" or fn.get("iface") or fn.get("downstream") \
                or fn.get("start_branch_event") or fn.get("start_split") or fn.get("band"):
            continue
        hb, tb = pos[f], pos[t]
        hy = hb["y"] + hb["h"] / 2.0
        if not (100.0 < hb["y"] < 280.0 and tb["x"] > hb["x"]):
            continue
        tx = tb["x"]; ty = tb["y"] + tb["h"] / 2.0
        xv = max(hb["x"] + hb["w"] + 18.0, tx - 18.0)
        if xv < tx - 2:
            routes[k] = [[hb["x"] + hb["w"], hy], [xv, hy], [xv, ty], [tx, ty]]
    # top-band single-target scenario hex -> activity: 2-bend path above chart
    for h, n in nodes.items():
        if h not in pos or n.get("type") != "hex" or n.get("start_split") or n.get("start_branch_event") or n.get("iface") or n.get("downstream"):
            continue
        hb = pos[h]
        if hb["y"] + hb["h"] / 2.0 > 60.0:
            continue
        outs = [e["t"] for e in edges if e.get("f") == h and not e.get("loop")
                and e["t"] in pos and nodes.get(e["t"], {}).get("type") == "act"]
        if len(outs) != 1:
            continue
        t = outs[0]
        tb = pos[t]
        ty = tb["y"] + tb["h"] / 2.0
        tx = _entry(t, ty)
        sx, sy = hb["x"] + hb["w"], hb["y"] + hb["h"] / 2.0
        has_from = any(nid.startswith("FROM_%s_" % t) and pos[nid]["y"] - 0.5 <= ty <= pos[nid]["y"] + pos[nid]["h"] + 0.5
                       for nid in pos)
        xv = max(sx + 18.0, tx - (54.0 if has_from else 18.0))
        if xv >= tx - 4:
            xv = (sx + tx) / 2.0
        routes[h + "->" + t] = [[sx, sy], [xv, sy], [xv, ty], [tx, ty]]
    return routes


def main():
    """命令行入口：flow_spec.json → out/ 下的 PNG 与 sidecar 文件。"""
    spec_p = sys.argv[1]
    outdir = sys.argv[2]
    os.makedirs(outdir, exist_ok=True)
    spec = json.load(open(spec_p, encoding="utf-8"))
    nodes, edges, loop_edges, froms, layer, pos, geo, ext_edges, groups = layout(spec)
    _meta = spec.get("meta") or {}
    _round17 = bool(_meta.get("round17") or ((_meta.get("options") or {}).get("round17")))
    routes_in = {}
    for e in edges:
        if e.get("kind") == "ext" or e.get("loop"):
            continue
        routes_in[e["f"] + "->" + e["t"]] = {"kind": "flow"}
    for e in loop_edges:
        routes_in[e["f"] + "->" + e["to_id"]] = {"kind": "loop"}
    json.dump({"pos": pos, "routes": routes_in, "geo": geo}, open(os.path.join(outdir, "routes.json"), "w",
              encoding="utf-8"), ensure_ascii=False, indent=1)
    canon = route_all(pos, nodes, edges, froms, ext_edges, loop_edges, geo, groups=groups, round17=_round17)
    if _round17:
        canon = _round17_finalize_routes(canon, pos, nodes, edges)
        canon = _round17_fix_crossings(canon, pos, nodes, edges)
        canon = align_fanout_verticals(canon, pos, nodes)
    json.dump({"routes": canon}, open(os.path.join(outdir, "avoid_routes2.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    png, routes = render(nodes, edges, loop_edges, froms, pos, geo, outdir, groups, round17=_round17)
    # E-ALT-4 特性开关：仅在「同活动多跳转」图上输出 iface 字段（多跳入/多跳出审计
    # 需要）；旧样例/单跳转图沿用旧白名单，routes_all.json 与旧 golden 逐字节一致。
    _lc_in, _lc_out = {}, {}
    for _e in loop_edges:
        _sa = _e.get("from_act") or _e["f"]
        _lc_in[_e["t"]] = _lc_in.get(_e["t"], 0) + 1
        _lc_out[_sa] = _lc_out.get(_sa, 0) + 1
    _multi = any(v > 1 for v in _lc_in.values()) or any(v > 1 for v in _lc_out.values())
    _keys = ("id", "type", "lane", "label", "doc", "kcp", "band", "anchor", "target", "owner",
             "slot", "attach", "src_hex", "auto", "gate", "op", "shared_fanout")
    _need_iface = _multi or ("FlowSpecCompiler" in str(((spec.get("meta") or {}).get("compiler")) or ""))
    if _need_iface:
        _keys = _keys + ("iface",)
    if _round17:
        _keys = _keys + ("downstream", "start_split", "start_branch_event", "branch_target")
    _payload = {"canvas": {"w": geo["w"], "h": geo["h"]}, "pos": pos, "routes": routes,
               "nodes": {k: {kk: vv for kk, vv in v.items() if kk in _keys}
                         for k, v in nodes.items()},
               "edges": edges + loop_edges, "ext_edges": ext_edges, "froms": froms, "groups": groups,
               "geo": {"lane_y0": LANE_Y0, "lane_h": LANE_H, "lane_x0": LANE_X0,
                       "rolew": ROLEW, "x0": X0, "pitch": PITCH, "colw": COLW, "colh": COLH}}
    if _round17:
        _payload["options"] = {"round17": True}
    json.dump(_payload,
              open(os.path.join(outdir, "routes_all.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    svg = svg_edges(routes, geo["w"], geo["h"], os.path.join(outdir, "edges.svg"))
    # 规范绑定名：出稿/文件库都认 3.2-<L4>.png，这里直接产一份，避免下游手工拷贝
    canon = canonical_name(spec)
    if os.path.basename(png) != canon:
        import shutil as _sh
        _sh.copy2(png, os.path.join(outdir, canon))
    # 越界/左行自检
    bad_l = [(k, (p[0], q[0])) for k, pts in routes.items() for p, q in seg_pts(pts, None) if q[0] < p[0] - 0.6]
    print("PNG", png, "SVG", svg, "EDGES", len(routes), "LEFTWARD", len(bad_l))
    if bad_l:
        print("LEFT_SEGS", bad_l[:6])
    print("GEO", geo["w"], geo["h"], "cols", geo["ncols"])



if __name__ == "__main__":
    main()
