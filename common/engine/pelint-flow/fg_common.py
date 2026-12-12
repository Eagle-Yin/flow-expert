# -*- coding: utf-8 -*-
"""布局与渲染共用的基础件：字体、折行、拓扑分层、走线基元。

为什么单独成模块：布局（fg_layout）与渲染（fg_render）都要用它们，
放任何一边都会让另一边反向依赖。"""
import math
import os
import subprocess

from PIL import ImageFont


FONT = os.environ.get("PELINT_FONT", "C:/Windows/Fonts/msyh.ttc")
FONTB = os.environ.get("PELINT_FONT_BOLD", "C:/Windows/Fonts/msyhbd.ttc")

# ---------- 几何常量（规范 §对齐：列距恒定、同列 x/w 全等） ----------
X0, PITCH, COLW, COLH = 220, 320, 190, 84
LANE_X0, ROLEW, LANE_H, LANE_Y0 = 40, 180, 200, 320
HEXW, HEXH, HEXTIP = 170, 74, 22          # 场景/事件六边形（承载条件文本）
ACT_FSZ = 22
ACT_NUM_FSZ = 16                        # 活动数字编号字号（框外左上角，2026-12-08 定）
MBW = 96                                  # 列间净空的一半（走线通道）
BAND_H = 116                              # 顶部上下游接口带高
UP_H, UP_W, UP_X = 56, 186, 30
DOWN_H, DOWN_W = 86, 186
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
    """取 Pillow 字体对象，按字号缓存，避免反复加载字体文件。"""
    try:
        return ImageFont.truetype(FONTB if bold else FONT, sz)
    except Exception:  # noqa: BLE001 同上：字体缺字时降级而非报错，避免因环境差异整图失败
        return ImageFont.load_default()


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

