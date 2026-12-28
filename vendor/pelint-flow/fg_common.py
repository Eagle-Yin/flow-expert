# -*- coding: utf-8 -*-
"""布局与渲染共用的基础件：字体、折行、拓扑分层、走线基元。

为什么单独成模块：布局（fg_layout）与渲染（fg_render）都要用它们，
放任何一边都会让另一边反向依赖。"""
import math
import os
import subprocess

from PIL import ImageFont
try:
    from .font_resolver import font_path, load_font, FontUnavailableError
except ImportError:
    from font_resolver import font_path, load_font, FontUnavailableError


# ---------- 几何常量（规范 §对齐：列距恒定、同列 x/w 全等） ----------
X0, PITCH, COLW, COLH = 220, 320, 190, 84
LANE_X0, ROLEW, LANE_H, LANE_Y0 = 40, 180, 200, 320
HEXW, HEXH, HEXTIP = 170, 110, 22          # 场景/事件六边形（承载条件文本）
ACT_FSZ = 24
ACT_NUM_FSZ = 24                        # 活动数字编号字号（框外左上角，2026-12-08 定）
# Typography is a geometry contract shared by layout, rendering and A10.
# A term is a stadium (radius = height/2), not a rectangle: a glyph box near
# the rounded cap has less usable width than a glyph on the centre line.
# Multi-line terms get extra vertical breathing room so their first/last line
# stays comfortably inside the straight part of the stadium.  Extended
# interface blocks reserve both the 9px double-rule inset and a 5px ink gap.
TERM_FSZ, TERM_LH, TERM_MIN_W, TERM_MIN_H = 24, 29, 124, 56
TERM_MULTILINE_VPAD, TERM_INSET = 36, 4
EXT_FSZ, EXT_LH, EXT_INSET = 24, 29, 28
MBW = 96                                  # 列间净空的一半（走线通道）
BAND_H = 116                              # 顶部上下游接口带高
UP_H, UP_W, UP_X = 160, 186, 30
DOWN_H, DOWN_W = 132, 186
PAD_R = 70
SCALE = 2


C = dict(
    lane="#FFFFFF", lane_alt="#F7F9FC", role_bg="#EDF2F9", role_ln="#C6D0DE",
    act_f="#FFFFFF", act_s="#000000", evt_f="#EAF8EF", evt_s="#1F9254",
    term_f="#DCE8FF", term_s="#1D39C4", gate_f="#F3EEFF", gate_s="#7B4DFF",
    to_f="#FFF1E6", to_s="#E8730C", from_f="#FFF7E6", from_s="#E8730C",
    ext_f="#FAFAFB", ext_s="#9AA1AD", doc_f="#FFFFFF", doc_s="#8A6D3B",
    kcp_f="#FFEBEE", kcp_s="#E53935", line="#3A4252", lab="#1F2430", grid="#D6DEEA",
    group_s="#8A94A6")



def font(sz, bold=False):
    """Cross-platform CJK font; missing glyphs fail explicitly."""
    return load_font(sz, bold)


def wrap_px(text, f, maxw):
    """按像素宽度折行（中英混排按实际测宽，不按字数估算）。"""
    lines, cur = [], ""
    for ch in text:
        if ch == "\n":
            lines.append(cur); cur = ""; continue
        if f.getlength(cur + ch) <= maxw:
            cur += ch
        else:
            lines.append(cur); cur = ch
    if cur:
        lines.append(cur)
    return lines or [""]


def wrap_px_balanced(text, f, maxw):
    """按实际测宽折行，并在不增加行数的前提下把各行尽量排匀。

    节点文字居中时，贪心折行常留下单字尾行。这里保留原文换行段，
    用二分找到能维持原行数的最小行宽：行数与布局/A10 的度量完全一致，
    只改善行长分布，不改变字体、画布、节点尺寸或文字内容。
    """
    out = []
    for para in str(text).split("\n"):
        greedy = wrap_px(para, f, maxw)
        if len(greedy) <= 1:
            out.extend(greedy)
            continue
        lo, hi = 0.0, float(maxw)
        for _ in range(24):
            mid = (lo + hi) / 2.0
            if len(wrap_px(para, f, mid)) <= len(greedy):
                hi = mid
            else:
                lo = mid
        out.extend(wrap_px(para, f, hi))
    return out or [""]


def capsule_inner_width(w, h, nlines, lh=TERM_LH):
    """Usable width of a horizontal stadium at the outer line's ink band.

    The renderer anchors every line at its centre and uses PIL's
    rounded_rectangle(radius=h/2).  For n lines the outermost glyph band
    reaches y = n*line_height/2 from the centre.  The stadium is the
    Minkowski sum of its horizontal core (w-h) and two radius-h/2 caps.
    Return zero for an invalid capsule (narrower than its caps or too short).
    """
    w, h = float(w), float(h)
    if w < h or nlines < 1:
        return 0.0
    r = h / 2.0
    y = nlines * float(lh) / 2.0
    if y >= r:
        return 0.0
    return max(0.0, (w - h) + 2.0 * math.sqrt(r * r - y * y))


def term_box_layout(label, measure_font=None):
    """Return the smallest deterministic stadium that contains every line.

    Layout, renderer and regression tests share this one policy.  Grow width
    in four-pixel steps; for each width iterate the line count to a fixed
    point.  Lines use the existing balanced wrapper, so the line count is the
    same as greedy wrapping but orphan glyphs are avoided.  The fit test
    subtracts a real geometric inset, not merely line-height padding.
    """
    f = measure_font or font(TERM_FSZ, True)
    text = str(label)
    for w in range(TERM_MIN_W, 8193, 4):
        n, seen = 1, set()
        for _ in range(24):
            h = float(TERM_MIN_H if n == 1 else n * TERM_LH + TERM_MULTILINE_VPAD)
            if w < h:
                break
            avail = capsule_inner_width(w, h, n)
            if avail <= TERM_INSET:
                break
            maxw = math.floor(avail - TERM_INSET)
            lines = wrap_px_balanced(text, f, maxw)
            n2 = len(lines)
            if n2 == n:
                if max((f.getlength(t) for t in lines), default=0.0) <= maxw:
                    return {"w": w, "h": h, "lines": lines}
                break
            if n2 in seen:
                break
            seen.add(n)
            n = n2
    raise ValueError("TERM_TEXT_TOO_LONG: cannot fit terminal label in a capsule")


def _topo_layer(n, layer, visiting, preds):
    """拓扑分层（递归）。闭环直接退出——结构坏了就不该继续出图。"""
    if n in layer:
        return layer[n]
    if n in visiting:
        raise SystemExit("cycle at " + n)
    visiting.add(n)
    ps = preds.get(n) or []
    v = 0 if not ps else 1 + max(_topo_layer(p, layer, visiting, preds) for p in ps)
    visiting.discard(n)
    layer[n] = v
    return v


def route_mjs(mjs, outdir):
    """把折线点列格式化成 SVG path 的 M/L 指令串。"""
    r = subprocess.run(["node", mjs, outdir.replace("\\", "/")], capture_output=True, text=True)
    print("ROUTE_EXIT", r.returncode, (r.stdout or "").strip()[:200], (r.stderr or "").strip()[:300])


def head(p0, p1, color, size=7.0, svg_out=None):
    """单条走线的箭头头部几何参数。"""
    ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
    a1, a2 = ang + math.radians(152), ang - math.radians(152)
    pts = [p1, (p1[0] + size * math.cos(a1), p1[1] + size * math.sin(a1)),
           (p1[0] + size * math.cos(a2), p1[1] + size * math.sin(a2))]
    return pts


def seg_pts(p, s):
    """折线上按累计长度取第 t（0–1）处的点。"""
    return [(p[i], p[i + 1]) for i in range(len(p) - 1)]


def inter_box(p, q, bb):
    """折线是否穿过指定矩形（用于避让检查）。"""
    x0, y0, x1, y1 = bb
    for (ax, ay), (bx, by) in [(p, q)]:
        for t in [i / 10.0 for i in range(1, 10)]:
            x, y = ax + (bx - ax) * t, ay + (by - ay) * t
            if x0 <= x <= x1 and y0 <= y <= y1:
                return True
    return False


def orth(pts, vert_first=False):
    """把点列规范成正交折线（相邻两段必为横或竖）。"""
    q = [pts[0]]
    for p in pts[1:]:
        last = q[-1]
        if abs(p[0] - last[0]) > 0.5 and abs(p[1] - last[1]) > 0.5:
            q.append((last[0], p[1]) if vert_first else (p[0], last[1]))
        if abs(p[0] - q[-1][0]) > 0.5 or abs(p[1] - q[-1][1]) > 0.5:
            q.append(p)
    r = [q[0]]
    for p in q[1:]:
        if len(r) >= 2 and (abs(r[-2][0] - r[-1][0]) < 0.5 and abs(r[-1][0] - p[0]) < 0.5 or
                            abs(r[-2][1] - r[-1][1]) < 0.5 and abs(r[-1][1] - p[1]) < 0.5):
            r[-1] = p
        else:
            r.append(p)
    return r


def snap(routes, pos, nodes):
    """左进右出硬约束：源出右边缘中点、目标入左边缘中点"""
    out = {}
    for k, pts in routes.items():
        a, b = k.split("->")[:2]
        pts = [tuple(p) for p in pts]
        if a in pos and nodes.get(a, {}).get("type") != "ext":
            s = (pos[a]["x"] + pos[a]["w"], pos[a]["y"] + pos[a]["h"] / 2.0)
            pts = [s] + [p for p in pts if abs(p[0] - s[0]) > 0.5 or abs(p[1] - s[1]) > 0.5]
        if b in pos and not nodes.get(b, {}).get("band"):
            e = (pos[b]["x"], pos[b]["y"] + pos[b]["h"] / 2.0)
            pts = [p for p in pts if abs(p[0] - e[0]) > 0.5 or abs(p[1] - e[1]) > 0.5] + [e]
        cands = [orth(pts, False), orth(pts, True)]
        cands.sort(key=lambda c: sum(1 for i in range(len(c) - 1) if c[i + 1][0] < c[i][0] - 0.6))
        out[k] = cands[0]
    return out
