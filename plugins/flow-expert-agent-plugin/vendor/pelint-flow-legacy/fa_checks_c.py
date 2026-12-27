# -*- coding: utf-8 -*-
"""判据 A10、A30-A33：语义必经与折线最小化。

单列成模块，凑齐 600 行上限。
"""

from fa_common import F, hex_ids, need_offset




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
    for key, pts in routes.items():
        f, t = key.split("->")[:2]
        if f not in pos or t not in pos:
            continue
        A, B = pos[f], pos[t]
        sy = A["y"] + A["h"] / 2.0
        ty = B["y"] + B["h"] / 2.0
        kf = int(round((A["x"] - geo["x0"]) / pitch_))
        kt = int(round((B["x"] - geo["x0"]) / pitch_))
        bends = max(0, len(pts) - 2)
        if abs(sy - ty) < 1.0:
            need = 4 if need_offset(pos, A["x"] + A["w"], sy, B["x"], ty) > 0 else 0
        elif abs(kt - kf) == 1:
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
            f, pad, lh = F(22, True), 20, 27
        elif t == "hex":
            f, pad, lh = F(13, True), 50, 17
        elif t in ("term", "to", "from"):
            f, pad, lh = F(20 if t == "term" else 15, True), 18, 24
        elif t == "ext":
            f, pad, lh = F(12), 12, 15
        else:
            continue
        ls = wrap(v.get("label", ""), f, b["w"] - pad)
        if len(ls) * lh > b["h"] + 1:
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
        if n_out != 1:
            a30.append((h, n_out))
    rec("A30 场景事件出度恒为1", not a30, "异常 %d %s" % (len(a30), a30[:4]))

    # A31 场景事件不共享目标、且不指向另一个场景事件
    a31 = []
    tgt_cnt = {}
    for h in hexes:
        for t in outs_map.get(h, []):
            tgt_cnt.setdefault(t, []).append(h)
            if nodes.get(t, {}).get("type") == "hex":
                a31.append((h, "指向场景事件", t))
    for t, hs in tgt_cnt.items():
        if len(hs) > 1:
            a31.append((t, "多场景指向", hs))
    rec("A31 场景事件-目标一一对应", not a31, "异常 %d %s" % (len(a31), a31[:4]))
