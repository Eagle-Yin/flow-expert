# -*- coding: utf-8 -*-
"""渲染：把坐标画成 PNG，并写 labels.json。

render() 原本 194 行，按绘制阶段拆成 6 个函数；参数表由各段
真实用到的名字算出，不靠人抄。"""
import json
import os
import re

from PIL import Image, ImageDraw, ImageFont

from fg_common import *   # noqa: F401,F403  常量与绘制基元
from fg_common import seg_pts, head, font, wrap_px, wrap_px_balanced


def _render_setup(nodes, pos, geo):
    """建画布、画笔与字体工厂，返回 (im, d, K, F, S)。"""
    W, H = geo["w"], geo["h"]
    S = SCALE
    im = Image.new("RGB", (int(W * S), int(H * S)), "white")
    d = ImageDraw.Draw(im)
    K = lambda v: v * S

    def F(sz, bold=False):
        """字号按逻辑像素给定，绘制时同步乘 SCALE（否则 2 倍画布上文字只有一半大）"""
        return font(int(round(sz * S)), bold)

    def R(box, **kw):
        """按缩放比把逻辑坐标转成画布像素坐标。"""
        x, y, w, h = box["x"], box["y"], box["w"], box["h"]
        d.rectangle([K(x), K(y), K(x + w), K(y + h)], **kw)
    W, H = geo["w"], geo["h"]
    return im, d, K, F, S, W, H



def _render_draw_lanes(im, d, K, F, S, W, H, LANE_H, LANE_X0, LANE_Y0, ROLEW, geo, nodes, pos):
    """泳道底纹、文档与 KCP 装饰。"""
    # 泳道
    for i, ln in enumerate(geo["lanes"]):
        y = LANE_Y0 + i * LANE_H
        d.rectangle([K(LANE_X0), K(y), K(W - 20), K(y + LANE_H)],
                    fill=C["lane"] if i % 2 == 0 else C["lane_alt"], outline=C["grid"], width=2)
        d.rectangle([K(LANE_X0), K(y), K(LANE_X0 + ROLEW), K(y + LANE_H)],
                    fill=C["role_bg"], outline=C["grid"], width=2)
        f = F(24, True)
        ls = wrap_px(ln, f, (ROLEW - 24) * S)
        ty = y + LANE_H / 2 - len(ls) * 28 / 2
        for k, t in enumerate(ls):
            d.text((K(LANE_X0 + ROLEW / 2), K(ty + k * 28)), t, font=f, fill="#243044", anchor="mm")

    # 文档装饰（KCP 用活动框红边框+浅红底色标识，不再挂倒三角，2026-12-08 定）
    for nid, n in nodes.items():
        if n.get("doc"):
            b = pos[nid + "_doc"]
            x, y, w, h = b["x"], b["y"], b["w"], b["h"]
            d.line([K(x), K(y), K(x + w), K(y)], fill=C["doc_s"], width=2)
            d.line([K(x), K(y), K(x), K(y + h - 7)], fill=C["doc_s"], width=2)
            d.line([K(x + w), K(y), K(x + w), K(y + h - 7)], fill=C["doc_s"], width=2)
            d.line([K(x), K(y + h - 7), K(x + w * 0.72), K(y + h - 7)], fill=C["doc_s"], width=2)
            d.line([K(x + w * 0.72), K(y + h - 7), K(x + w * 0.86), K(y + h - 2)], fill=C["doc_s"], width=2)
            d.line([K(x + w * 0.86), K(y + h - 2), K(x + w), K(y + h - 7)], fill=C["doc_s"], width=2)
            f = F(10)
            for k, t in enumerate(wrap_px(n["doc"], f, (w - 8) * S)):
                d.text((K(x + w / 2), K(y + (h - 7) / 2 + k * 13)), t, font=f, fill="#5A4522", anchor="mm")



def _render_draw_iface(im, d, K, F, S, W, H, nodes, pos):
    """外部接口块。"""
    # 外部接口块
    for nid, n in nodes.items():
        if n["type"] != "ext":
            continue
        b = pos[nid]
        x, y, w, h = b["x"], b["y"], b["w"], b["h"]
        # 上下游流程＝「预定义流程」矩形（左右双竖线），与场景/事件六边形区分
        d.rectangle([K(x), K(y), K(x + w), K(y + h)], fill=C["ext_f"], outline=C["ext_s"], width=2)
        d.line([K(x + 9), K(y), K(x + 9), K(y + h)], fill=C["ext_s"], width=2)
        d.line([K(x + w - 9), K(y), K(x + w - 9), K(y + h)], fill=C["ext_s"], width=2)
        # Keep text between the two inner rules: 9px rule inset + 5px ink gap
        # on each side, shared with the layout height calculation and A10.
        f = F(EXT_FSZ)
        ls = wrap_px(n["label"], f, (w - EXT_INSET) * S)
        for k, t in enumerate(ls):
            d.text((K(x + w / 2), K(y + h / 2 - (len(ls) - 1) * EXT_LH / 2 + k * EXT_LH)),
                   t, font=f, fill="#4A5160", anchor="mm")



def _render_draw_lines(im, d, K, F, S, W, H, froms, outdir, pos):
    """读走线、画连线与 FROM 连接符箭头，返回 routes。"""
    routes = json.load(open(os.path.join(outdir, "avoid_routes2.json"), encoding="utf-8"))["routes"]

    # 连线
    for k, pts in routes.items():
        for (x1, y1), (x2, y2) in seg_pts(pts, None):
            d.line([K(x1), K(y1), K(x2), K(y2)], fill=C["line"], width=2)
        hp = head(pts[-2], pts[-1], C["line"])
        d.polygon([(K(a), K(b)) for a, b in hp], fill=C["line"])
    # FROM 连接符 -> 活动 的短箭头（水平左进：由圆右缘指向活动左缘）
    for nid, aa in froms.items():
        a = pos[nid]
        for i, _ in enumerate(aa):
            fb = pos["FROM_%s_%d" % (nid, i)]
            cy = fb["y"] + fb["h"] / 2
            x0, x1 = fb["x"] + fb["w"], a["x"]
            d.line([K(x0), K(cy), K(x1), K(cy)], fill=C["from_s"], width=2)
            d.polygon([(K(x1), K(cy)), (K(x1 - 8), K(cy - 5)), (K(x1 - 8), K(cy + 5))],
                      fill=C["from_s"])
    return routes



def numbering_plan(nodes, groups):
    """UAT-R19 编号计划：协同组成员不再各自编号；仅框左上角显示一次组编号；普通活动保留框外编号。"""
    members = set()
    group_codes = []
    for g in groups or []:
        ms = [m for m in (g.get("members") or []) if m in nodes]
        members.update(ms)
        main = next((m for m in ms if "#" not in m), ms[0] if ms else None)
        m = re.match(r"^(\d+)", str(main or ""))
        if m:
            group_codes.append(m.group(1))
    individual = [nid for nid in nodes if re.match(r"^\d+", nid) and nid not in members]
    return {"group_members": sorted(members), "group_codes": group_codes, "individual": individual}


def _render_draw_nodes(im, d, K, F, S, W, H, HEXTIP, nodes, pos, groups=None):
    """活动、事件、六边形、圆与连接符。"""
    _num = numbering_plan(nodes, groups or [])
    _group_members = set(_num["group_members"])
    # 节点
    for nid, n in nodes.items():
        if n["type"] == "ext":
            continue
        b = pos[nid]
        x, y, w, h, t = b["x"], b["y"], b["w"], b["h"], n["type"]
        if t == "act":
            is_kcp = bool(n.get("kcp"))
            fill = C["kcp_f"] if is_kcp else C["act_f"]
            outline = C["kcp_s"] if is_kcp else C["act_s"]
            d.rounded_rectangle([K(x), K(y), K(x + w), K(y + h)], radius=K(8),
                                fill=fill, outline=outline, width=3)
            # 数字编号放框外左上角：下缘与框顶重合、与活动左对齐（业务评审 2026-12-08 定）
            _m = re.match(r"^(\d+)", nid)
            if _m and nid not in _group_members:
                d.text((K(x), K(y)), _m.group(1), font=F(ACT_NUM_FSZ, True), fill="#16233D", anchor="ls")
            f, col, lh, pad = F(ACT_FSZ, True), "#16233D", ACT_FSZ + 5, 20
        elif t in ("evt", "hex"):
            # 场景/事件：六边形（左右尖角＝左进右出；禁止五边形/箭头形）
            d.polygon([(K(x + HEXTIP), K(y)), (K(x + w - HEXTIP), K(y)), (K(x + w), K(y + h / 2)),
                       (K(x + w - HEXTIP), K(y + h)), (K(x + HEXTIP), K(y + h)), (K(x), K(y + h / 2))],
                      fill=C["evt_f"], outline=C["evt_s"])
            d.line([K(x + HEXTIP), K(y), K(x + w - HEXTIP), K(y), K(x + w), K(y + h / 2),
                    K(x + w - HEXTIP), K(y + h), K(x + HEXTIP), K(y + h), K(x), K(y + h / 2),
                    K(x + HEXTIP), K(y)], fill=C["evt_s"], width=3, joint="curve")
            f, col, lh, pad = F(24, True), "#0E4E2C", 29, 2 * HEXTIP + 4
        elif t == "term":
            d.rounded_rectangle([K(x), K(y), K(x + w), K(y + h)], radius=K(h / 2),
                                fill=C["term_f"], outline=C["term_s"], width=3)
            f, col, lh, pad = F(24, True), "#12235C", 29, 18
        elif t in ("gate", "and"):
            d.ellipse([K(x), K(y), K(x + w), K(y + h)], fill=C["gate_f"], outline=C["gate_s"], width=3)
            d.text((K(x + w / 2), K(y + h / 2)), n.get("gate") or n.get("op") or "AND", font=F(13, True),
                   fill="#4B21A8", anchor="mm")
            continue
        elif t in ("to", "from"):
            fl, st = (C["to_f"], C["to_s"]) if t == "to" else (C["from_f"], C["from_s"])
            d.ellipse([K(x), K(y), K(x + w), K(y + h)], fill=fl, outline=st, width=3)
            if t == "from" and h < 40:
                # E-ALT-4：同一活动多来源时跳入圆按活动高度缩小并纵向排布；
                # 圆内只画来源活动编号，字号随圆径缩放（与 A10 文字溢出判据同口径）。
                fs = max(8, int(round(h * 0.42)))
                d.text((K(x + w / 2), K(y + h / 2)), n["label"], font=F(fs, True), fill=st, anchor="mm")
                continue
            # 图例口径：「跳出」= TO（转出到目标活动）；「跳入」= FROM（由源活动跳回）
            zh = "跳出" if t == "to" else "跳入"
            d.text((K(x + w / 2), K(y + 13)), zh, font=F(11, True), fill=st, anchor="mm")
            d.text((K(x + w / 2), K(y + h - 14)), n["label"], font=F(15, True), fill=st, anchor="mm")
            continue
        # 框内文字：活动名称须去数字编号前缀（编号已画框外左上角，§21.1；名称列取 L5 活动说明去编号部分）
        _lab = re.sub(r"^\d+\s*", "", n["label"]) if t == "act" else n["label"]
        if t == "term":
            # Stadium caps narrow the usable width on the first/last line.
            # Use the exact line set selected by the shared capsule policy.
            lines = term_box_layout(_lab)["lines"]
        else:
            lines = wrap_px_balanced(_lab, f, (w - pad) * S)
        for k, t2 in enumerate(lines):
            d.text((K(x + w / 2), K(y + h / 2 + (k - (len(lines) - 1) / 2.0) * lh)), t2,
                   font=f, fill=col, anchor="mm")



def _render_draw_labels(im, d, K, F, S, W, H, LANE_X0, ROLEW, outdir, pos, routes):
    """标签避让、写 labels.json，返回 png 路径。"""
    # 线上禁止文本（条件/场景已全部承载于六边形节点）
    labs = []
    labs.sort(key=lambda z: -len(z[1]))
    nb = [(b["x"] - 4, b["y"] - 4, b["x"] + b["w"] + 4, b["y"] + b["h"] + 4) for b in pos.values()]
    placed, plab = [], []

    def sc(bb):
        """取缩放后的尺寸（宽或高）。"""
        s2 = 0
        for bx in nb:
            if not (bb[2] < bx[0] or bb[0] > bx[2] or bb[3] < bx[1] or bb[1] > bx[3]):
                s2 += 12
        for pb in placed:
            if not (bb[2] < pb[0] or bb[0] > pb[2] or bb[3] < pb[1] or bb[1] > pb[3]):
                s2 += 12
        for kk, pp in routes.items():
            for p2, q2 in seg_pts(pp, None):
                if inter_box(p2, q2, bb):
                    s2 += 2
        if bb[0] < LANE_X0 + ROLEW or bb[2] > W - 24 or bb[1] < 4 or bb[3] > H - 4:
            s2 += 400
        return s2

    for k, txt, e in labs:
        pts = routes[k]
        f = font(11)
        lines = wrap_px(txt, f, 190)
        lw = max(f.getlength(t) for t in lines) + 8
        lh = len(lines) * 15 + 4
        cands = []
        for (x1, y1), (x2, y2) in seg_pts(pts, None):
            if abs(y1 - y2) < 0.6 and abs(x2 - x1) > 60:
                mx = (x1 + x2) / 2
                cands += [(mx, y1 - 6 - lh / 2), (mx, y1 + 6 + lh / 2)]
            elif abs(x1 - x2) < 0.6 and abs(y2 - y1) > 50:
                cands.append((x1 + 8 + lw / 2, (y1 + y2) / 2))
        best, bs = None, 1e9
        for cx, cy in cands:
            bb = (cx - lw / 2, cy - lh / 2, cx + lw / 2, cy + lh / 2)
            v = sc(bb)
            if v < bs:
                bs, best = v, bb
        if best is None or bs > 0:                     # 候选全撞 → 路径周边网格细扫
            xs2 = [pts[0][0], pts[-1][0]] + [p[0] for p in pts]
            ys2 = [p[1] for p in pts]
            gy = min(ys2) - 110.0
            while gy < max(ys2) + 110.0:
                gx = min(xs2) - 110.0
                while gx < max(xs2) + 110.0:
                    bb = (gx - lw / 2, gy - lh / 2, gx + lw / 2, gy + lh / 2)
                    v = sc(bb)
                    if v < bs:
                        bs, best = v, bb
                    gx += 6.0
                gy += 6.0
        if not best:
            continue
        placed.append(best)
        plab.append({"key": k, "text": txt, "box": [round(v, 1) for v in best], "score": bs})
        d.rectangle([K(best[0]), K(best[1]), K(best[2]), K(best[3])], fill="white")
        for i, t2 in enumerate(lines):
            d.text((K((best[0] + best[2]) / 2), K(best[1] + 2 + 7 + i * 15)), t2, font=f,
                   fill=C["lab"], anchor="mm")

    png = os.path.join(outdir, "preview.png")
    im.save(png)
    json.dump(plab, open(os.path.join(outdir, "labels.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    return png



def _dash_rect(d, K, x0, y0, x1, y1, color, dash=8, gap=6, width=2):
    """画虚线矩形框（PIL 无原生虚线，四边分段画）。坐标均逻辑像素，K 负责缩放。"""
    x = x0
    while x < x1:
        xe = min(x + dash, x1)
        d.line([K(x), K(y0), K(xe), K(y0)], fill=color, width=width)
        d.line([K(x), K(y1), K(xe), K(y1)], fill=color, width=width)
        x = xe + gap
    y = y0
    while y < y1:
        ye = min(y + dash, y1)
        d.line([K(x0), K(y), K(x0), K(ye)], fill=color, width=width)
        d.line([K(x1), K(y), K(x1), K(ye)], fill=color, width=width)
        y = ye + gap


def _render_draw_groups(im, d, K, groups, pos, round17=False):
    """多角色协同虚线框：同一编号的多份副本框在一起（含主份与各泳道副本）。"""
    for g in groups:
        members = [m for m in (g.get("members") or []) if m in pos]
        if len(members) < 2:
            continue
        xs = [pos[m]["x"] for m in members]
        ys = [pos[m]["y"] for m in members]
        xe = [pos[m]["x"] + pos[m]["w"] for m in members]
        ye = [pos[m]["y"] + pos[m]["h"] for m in members]
        pad = 8 if round17 else 14
        _dash_rect(d, K, min(xs) - pad, min(ys) - pad, max(xe) + pad, max(ye) + pad, C["group_s"])


def render(nodes, edges, loop_edges, froms, pos, geo, outdir, groups=None, round17=False):
    """把布局结果画成 PNG，写 labels.json，返回 (png 路径, 走线)。"""
    im, d, K, F, S, W, H = _render_setup(nodes, pos, geo)
    _render_draw_lanes(im, d, K, F, S, W, H, LANE_H, LANE_X0, LANE_Y0, ROLEW, geo, nodes, pos)
    _render_draw_iface(im, d, K, F, S, W, H, nodes, pos)
    _render_draw_groups(im, d, K, groups or [], pos, round17=round17)
    _num = numbering_plan(nodes, groups or []) if round17 else {"group_members": []}
    for _g in (groups or []) if round17 else []:
        _ms = [m for m in (_g.get("members") or []) if m in pos]
        _main = next((m for m in _ms if "#" not in m), _ms[0] if _ms else None)
        _m = re.match(r"^(\d+)", str(_main or ""))
        if _m and _ms:
            _x0 = min(pos[m]["x"] for m in _ms) - 8
            _y0 = min(pos[m]["y"] for m in _ms) - 8
            d.text((K(_x0), K(_y0)), _m.group(1), font=F(ACT_NUM_FSZ, True), fill="#16233D", anchor="ls")
    routes = _render_draw_lines(im, d, K, F, S, W, H, froms, outdir, pos)
    _render_draw_nodes(im, d, K, F, S, W, H, HEXTIP, nodes, pos, groups if round17 else [])
    png = _render_draw_labels(im, d, K, F, S, W, H, LANE_X0, ROLEW, outdir, pos, routes)
    return png, routes



def svg_edges(routes, W, H, path):
    """把全部走线渲染成 SVG 的 <path> 集合。"""
    out = ['<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d">' % (W, H, W, H)]
    out.append('<rect width="%d" height="%d" fill="none"/>' % (W, H))
    for k, pts in routes.items():
        dd = "M %.1f %.1f " % (pts[0][0], pts[0][1]) + " ".join("L %.1f %.1f" % (p[0], p[1]) for p in pts[1:])
        out.append('<path d="%s" fill="none" stroke="#3A4252" stroke-width="1.6" marker-end="url(#ah)"/>' % dd)
    out.insert(1, '<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
                  'markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#3A4252"/></marker></defs>')
    out.append("</svg>")
    open(path, "w", encoding="utf-8").write("\n".join(out))
    return path
