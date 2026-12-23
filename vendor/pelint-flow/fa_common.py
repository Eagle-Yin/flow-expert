# -*- coding: utf-8 -*-
"""审图公共件：字体、几何谓词、派生量。全部无状态，可单独单元测试。

为什么单独成模块：44 条判据里 4 个纯几何谓词（_V/_H/_xcross/_inbox）与
绕行下界 need_offset 被多条判据共用。留在 main() 里就成了局部函数，
拆判据时必然复制粘贴，而复制一份就会有改一处漏一处的那天。
"""
import json
import math
import os
import sys

from PIL import Image, ImageFont
try:
    from .font_resolver import font_path, load_font, FontUnavailableError
except ImportError:  # direct script execution with this dir on sys.path
    from font_resolver import font_path, load_font, FontUnavailableError

EPS = 0.6
FORBID = ["退回", "返回", "退回至", "回到"]        # A13 图例口径：只许 TO 跳出 / FROM 跳入


def F(sz, b=False):
    """Cross-platform CJK font; missing glyphs fail explicitly."""
    return load_font(sz, b)


def segs(pts):
    """把折线点列拆成线段 [(x1,y1,x2,y2), ...]。"""
    return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]


def bbox_hit(p, q, bb, pad=0.0):
    """两个矩形是否相交（含边界接触）。"""
    x0, y0, x1, y1 = bb[0] - pad, bb[1] - pad, bb[2] + pad, bb[3] + pad
    ax, ay = p; bx, by = q
    n = max(2, int(max(abs(bx - ax), abs(by - ay)) / 3))
    for i in range(1, n):
        t = i / float(n)
        x, y = ax + (bx - ax) * t, ay + (by - ay) * t
        if x0 < x < x1 and y0 < y < y1:
            return True
    return False



def _V(gg):
    return abs(gg[0][0] - gg[1][0]) < EPS and abs(gg[0][1] - gg[1][1]) > EPS


def _H(gg):
    return abs(gg[0][1] - gg[1][1]) < EPS and abs(gg[0][0] - gg[1][0]) > EPS


def _xcross(s1, s2):
    if _V(s1) and _H(s2):
        v, h = s1, s2
    elif _H(s1) and _V(s2):
        v, h = s2, s1
    else:
        return None
    x, y = v[0][0], h[0][1]
    if not (min(v[0][1], v[1][1]) + EPS < y < max(v[0][1], v[1][1]) - EPS):
        return None
    if not (min(h[0][0], h[1][0]) + EPS < x < max(h[0][0], h[1][0]) - EPS):
        return None
    return (round(x, 1), round(y, 1))


def _inbox(gg, bx):
    x1, y1, x2, y2 = bx["x"], bx["y"], bx["x"] + bx["w"], bx["y"] + bx["h"]
    if _H(gg):
        y = gg[0][1]
        if not (y1 + EPS < y < y2 - EPS):
            return False
        lo, hi = min(gg[0][0], gg[1][0]), max(gg[0][0], gg[1][0])
        return min(hi, x2) - max(lo, x1) > EPS
    if _V(gg):
        x = gg[0][0]
        if not (x1 + EPS < x < x2 - EPS):
            return False
        lo, hi = min(gg[0][1], gg[1][1]), max(gg[0][1], gg[1][1])
        return min(hi, y2) - max(lo, y1) > EPS
    return False



def need_offset(pos, sx, sy, tx, ty, clr=8.0, skip=()):
    """绕行下界：源—目标包围盒内若有框挡路，最少必须让开多少。

    旧实现只在"源与目标同高"时计算，斜向/需要下绕的线一律被判超限——这是误判
    （实测：HX_EVT5_020→020 被 012 挡住，必须下绕 22px，来回 128px，属最小必需绕行）。
    现按包围盒判定：框落在源—目标矩形内，取"可从上下两侧让开的最小净距"的一半作为下界。
    """
    if skip:
        _skip = set(skip)
    else:
        _skip = set()
    if False:  # 兼容旧签名占位，逻辑见下
        return 0.0
    lo, hi = min(sx, tx), max(sx, tx)
    ylo, yhi = min(sy, ty), max(sy, ty)
    best = None
    for nid, b in pos.items():
        if nid in _skip:
            continue
        bx, by, bw, bh = b["x"], b["y"], b["w"], b["h"]
        if not (bx - clr > lo and bx + bw + clr < hi):
            continue
        if not (by - clr < yhi and by + bh + clr > ylo):
            continue
        if by - clr < sy < by + bh + clr and by - clr < ty < by + bh + clr:
            # 框横跨源—目标连线：必须向上或向下让开，来回各一次 → 下界 2*(净距+间隙)
            d = min(sy - by, by + bh - sy) + clr
            best = 2.0 * d if best is None else min(best, 2.0 * d)
            continue
        for d in (sy - (by + bh), by - sy, ty - (by + bh), by - ty):
            if d > 0:
                best = d if best is None else min(best, d)
    return best or 0.0




def io_degree(routes):
    """由走线表算各节点入度与出度。

    原实现散落在 A19/A21/A24/A28 四处各写一遍，改一处漏三处。
    """
    ind, outd = {}, {}
    for k in routes:
        a, b = k.split("->")[:2]
        outd[a] = outd.get(a, 0) + 1
        ind[b] = ind.get(b, 0) + 1
    return ind, outd


def circles(nodes):
    """拆出跳入圆与跳出圆两组，供 A23-A27 使用。"""
    jin = {k: v for k, v in nodes.items() if v.get("type") == "from"}
    tout = {k: v for k, v in nodes.items() if v.get("type") == "to"}
    return jin, tout


def hex_ids(nodes):
    """全部六边形节点 id，按 nodes 的迭代顺序。"""
    return [k for k, v in nodes.items() if v.get("type") == "hex"]


def direct_pairs(nodes, edges, pos):
    """同行「活动→活动」直连段清单（V2.10）。

    为什么单独成函数：A41/A42/A43 三条判据都依赖它，原来夹在 A41 与 A42
    之间，属于隐式共享状态；改成显式函数后每条判据都能自己算出同一份清单。
    """
    out = []
    for e in edges:
        if e.get("loop"):
            continue
        if (nodes.get(e["f"], {}).get("type") == "act"
                and nodes.get(e["t"], {}).get("type") == "act"
                and e["f"] in pos and e["t"] in pos):
            p1, p2 = pos[e["f"]], pos[e["t"]]
            cy1 = p1["y"] + p1["h"] / 2.0
            if abs(cy1 - (p2["y"] + p2["h"] / 2.0)) <= 1.0:
                out.append((e["f"], e["t"], p1["x"] + p1["w"], p2["x"], cy1))
    return out


def hex_by_src(nodes, edges, pos):
    """按源活动分组「场景事件六边形」：{源活动: [六边形...]}。

    A41 与 A42 都要按源分组看兄弟六边形，此前各自内联了一份同样的循环，
    抽成一处，两边共用同一个口径（跳过 loop、只认无 iface 的 hex 目标）。
    """
    out = {}
    for e in edges:
        if e.get("loop"):
            continue
        if (nodes.get(e["t"], {}).get("type") == "hex"
                and not nodes[e["t"]].get("iface")):
            out.setdefault(e["f"], []).append(e["t"])
    return out


def sibling_targets(src, hs, edges, pos):
    """给一组同源兄弟六边形，找出每个兄弟唯一的下游目标。

    返回 (hs, tg)：hs 是过滤掉「不在 pos」后的兄弟列表，tg 是
    {六边形: 唯一目标}。下列任一情况返回 (None, None)，调用方直接跳过——
    A41 与 A42 对此的判断完全一致，抽成一处保证口径不分叉：
      · 有效兄弟少于 2 个（不是「兄弟」，无需对它们判对齐）
      · 源活动本身不在 pos（无从比较位置）
      · 有兄弟的下游目标不是恰好 1 个（流向不唯一，属于别的判据管）
    """
    hs = [h for h in hs if h in pos]
    if len(hs) < 2 or src not in pos:
        return None, None
    tg = {}
    for h in hs:
        t = [e["t"] for e in edges
             if e["f"] == h and not e.get("loop") and e["t"] in pos]
        if len(t) == 1:
            tg[h] = t[0]
    if len(tg) != len(hs):
        return None, None
    return hs, tg


def flow_columns(pos, nodes):
    """Geometric element columns for the packed-layout norm (N-LAYOUT-02).

    Eligible horizontal-flow elements: act/evt/hex/term/AND/gate and external
    blocks (band != up). Annotations (FROM/TO/doc) and band-up external blocks
    are anchored decorations and excluded. Overlapping horizontal spans belong
    to one column; the column width is the max member width. Columns are
    returned sorted left->right: [{"x0","x1","w","members"}, ...].
    """
    items = []
    for k, b in pos.items():
        v = nodes.get(k) or {}
        t = v.get("type")
        if t not in ("act", "evt", "hex", "term", "and", "gate", "ext"):
            continue
        if t == "ext" and str(v.get("band") or "") == "up":
            continue
        x0 = float(b["x"])
        x1 = x0 + float(b.get("w", 0))
        items.append((x0, x1, k))
    items.sort(key=lambda z: (z[0], z[1], z[2]))
    cols = []
    for x0, x1, k in items:
        if cols and x0 < cols[-1]["x1"] - 0.5:
            c = cols[-1]
            c["members"].append(k)
            c["x1"] = max(c["x1"], x1)
        else:
            cols.append({"x0": x0, "x1": x1, "members": [k]})
    for c in cols:
        c["w"] = round(c["x1"] - c["x0"], 3)
    return cols
