# -*- coding: utf-8 -*-
"""走线求解 · 基座：状态容器、几何工具、建图与初步走线阶段。

从 router15.py 切出（原 677 行超 600 行线）。这里放 route_all 前半段的
阶段函数：建节点、收边、排序列、铺直连。后半段的让位与纠偏在 router15.py。
"""

# -*- coding: utf-8 -*-
"""V1.5 确定性走线器（通道路由，零交叉构造）。

业务评审 2026-11-17 五条 → 直接编码：
 1 跳入圆不吃任何入线（贴活动左上/左下外侧的纯标注圆）；
 2 线与线只允许重合、禁止交叉（判据：交点同时位于两条线段内部）；
 3 线不得进入任何标识要素的矩形内部；
 4 除 开始/结束/上游/下游 外，所有活动、场景六边形、汇合点必须同时有流入与流出；
 5 上下游接口块全部置顶，且自身仍遵守右出左进。

构造：
 · 相邻两列之间是一条"走线带"。带内每条线 = 右出 → 在带内竖直 → 左进目标。
   同一带内的竖直道按"排列搜索"定序，取零交叉（必要时最少交叉）的一种；
   同源同向的线可共道（重合），这是被允许的。
 · 跨列长途线先升到顶部走廊 TOPY（接口带之下、泳道之上），沿走廊右行，
   再在目标左侧的走线带下降；两段升降都作为该带的成员参与定序。
 · 跳入圆不参与路由（它是标注），跳出圆紧贴来源六边形右缘，连线是一条短直段。
"""

from fa_common import flow_columns

EPS = 0.6

TOPY_OFF = 24          # 顶部走廊在泳道带上沿之上 24px


def _paths_from_order(members, chans):
    """members: [(key, sy, ty)] 按给定顺序占用 chans（升序）。返回 key->path。"""
    out = {}
    for (key, sy, ty), x in zip(members, chans):
        g = members and None
    return out


def _solve_gap(members, gap_lo, gap_hi, lo=None, hi=None):
    """Assign vertical channels within one routing band.

    SPEC §12-2 / A34: one channel per distinct target in the band; lines into
    the same target share a channel; the lower source takes the left channel.
    Long-haul ``#up/#dn`` risers keep the legacy shared-channel behaviour.
    """
    if not members:
        return {}
    a = gap_lo + 20.0 if lo is None else max(gap_lo + 8.0, lo)
    b = gap_hi - 62.0 if hi is None else min(gap_hi - 8.0, hi)
    if b <= a:
        a, b = gap_lo + 12.0, gap_hi - 14.0
    if any(m[0].endswith(("#up", "#dn")) for m in members):
        x = (a + b) / 2.0
        return {m[0]: x for m in members}
    groups: dict[str, list[tuple[str, float, float]]] = {}
    for m in members:
        tgt = m[0].split("->", 1)[1] if "->" in m[0] else m[0]
        groups.setdefault(tgt, []).append(m)
    ordered = sorted(groups.items(),
                     key=lambda kv: (-max(float(m[1]) for m in kv[1]), kv[0]))
    n = len(ordered)
    out: dict[str, float] = {}
    for i, (_tgt, ms) in enumerate(ordered):
        x = (a + b) / 2.0 if n == 1 else a + (b - a) * (i + 0.5) / n
        for m in ms:
            out[m[0]] = x
    return out




# ---------- 走线阶段 ----------


class RouteCtx:
    """走线过程的共享状态：几何常量、产物容器与中间结果。"""

    def __init__(self, geo, pos):
        self.pos_ref = pos
        self.x0, self.pitch, self.colw = geo["x0"], geo["pitch"], geo["colw"]
        self.lane_y0 = geo["lane_y0"]
        self.TOPY = self.lane_y0 - TOPY_OFF
        self.routes = {}

        self.mem = {}
        self.long_haul = []

        self.ext_down = []
        self.ext_up = []

        self.chan = {}

        # E-ALT-4: per-edge entry point override (multi jump-in target activity:
        # incoming routes end at a FROM circle's left-edge centre, see A11/A21).
        self.entry = {}
        self.entry_node = {}
        self.entry_targets = set()
        self.entry_by_target = {}
        self.multi_jump = False
        self.cols = None


def col(ctx, nid):
    """节点所在列号。"""
    cols = getattr(ctx, "cols", None)
    if cols:
        for i, c in enumerate(cols):
            if nid in c["members"]:
                return i
        b = ctx.pos_ref.get(nid)
        if b is not None:
            cx = b["x"] + b.get("w", 0) / 2.0
            for i, c in enumerate(cols):
                if c["x0"] - 0.5 <= cx <= c["x1"] + 0.5:
                    return i
            return min(range(len(cols)),
                       key=lambda i: abs(cx - (cols[i]["x0"] + cols[i]["x1"]) / 2.0))
    return int(round((ctx.pos_ref[nid]["x"] - ctx.x0) / ctx.pitch))


def gap_lo(ctx, k):
    """第 k 列的通道左界。"""
    cols = getattr(ctx, "cols", None)
    if cols and 0 <= k < len(cols):
        return cols[k]["x1"]
    return ctx.x0 + k * ctx.pitch + ctx.colw


def gap_hi(ctx, k):
    """第 k 列的通道右界。"""
    cols = getattr(ctx, "cols", None)
    if cols:
        if 0 <= k + 1 < len(cols):
            return cols[k + 1]["x0"]
        if 0 <= k < len(cols):
            return cols[k]["x1"] + ctx.pitch
    return ctx.x0 + (k + 1) * ctx.pitch



def stage_jump_edges(ctx, loop_edges, pos):
    """跳出线：六边形右缘 → 跳出圆左缘。"""
    # ── 1) 跳出线：六边形右缘 → 跳出圆左缘（短直段，同一 y）
    for e in loop_edges:
        tid = e.get("to_id", e["t"])
        f = e["f"]
        if f in pos and tid in pos:
            a, b = pos[f], pos[tid]
            sy = a["y"] + a["h"] / 2.0
            ty = b["y"] + b["h"] / 2.0
            ctx.routes[f + "->" + tid] = [[a["x"] + a["w"], sy], [b["x"], ty]]



def _band2_ok(kf, kt, f, t, pos, nodes):
    """A forward edge spanning two sub-columns (uniform activity pitch) can use
    the ordinary in-band route when no node box sits between the source and
    target on the source/target centre rows or across the vertical transit."""
    A, B = pos[f], pos[t]
    sx = A["x"] + A["w"]
    tx = B["x"]
    sy = A["y"] + A["h"] / 2.0
    ty = B["y"] + B["h"] / 2.0
    if tx <= sx + 1.0:
        return False
    ylo, yhi = min(sy, ty), max(sy, ty)
    for nid, b in pos.items():
        if nid in (f, t) or nid.startswith(f + "_") or nid.startswith(t + "_"):
            continue
        bx0, bx1 = b["x"], b["x"] + b["w"]
        if bx1 <= sx + 0.5 or bx0 >= tx - 0.5:
            continue
        by0, by1 = b["y"], b["y"] + b["h"]
        if by0 - 2.0 < sy < by1 + 2.0 or by0 - 2.0 < ty < by1 + 2.0:
            return False
        if bx0 < min(tx, sx + 320.0) and by0 - 2.0 < yhi and by1 + 2.0 > ylo:
            return False
    return True


def stage_collect(ctx, col, edges, pos, nodes=None):
    """收集每条走线带的成员。"""
    # ── 2) 收集每条走线带的成员
    ctx.mem = {}          # k -> [(key, sy, ty)]
    ctx.long_haul = []    # (key, kf, kt, sy, ty)
    ctx.ext_down = []     # (key, kf, sy, blockid)
    ctx.ext_up = []       # (key, blockid, target)
    for e in edges:
        if e.get("loop"):
            continue
        f, t = e["f"], e["t"]
        if f not in pos or t not in pos:
            continue
        key = f + "->" + t
        kf, kt = col(ctx, f), col(ctx, t)
        sy = pos[f]["y"] + pos[f]["h"] / 2.0
        _ep = ctx.entry.get(key)
        ty = _ep[1] if _ep else (pos[t]["y"] + pos[t]["h"] / 2.0)
        if pos[f]["y"] < ctx.lane_y0:
            continue
        _adj = (kt - kf == 1) or (kt - kf == 2 and nodes is not None
                                  and _band2_ok(kf, kt, f, t, pos, nodes))
        if _adj:
            ctx.mem.setdefault(kf, []).append((key, sy, ty))
        else:
            ctx.long_haul.append((key, kf, kt, sy, ty))
            ctx.mem.setdefault(kf, []).append((key + "#up", sy, ctx.TOPY))
            ctx.mem.setdefault(kt - 1, []).append((key + "#dn", ctx.TOPY, ty))



def stage_iface_edges(ctx, col, edges, ext_edges, nodes, pos):
    """接口线：ext 边单独收集。"""
    # 2b) 接口线（layout 把 ext 边单独分出，不混在 edges 里）
    for e in ext_edges:
        f, t = e["f"], e["t"]
        if f not in pos or t not in pos:
            continue
        key = f + "->" + t
        if nodes.get(t, {}).get("type") == "ext":        # 下游：活动 → 下游块
            sy = pos[f]["y"] + pos[f]["h"] / 2.0
            kf = col(ctx, f)
            ctx.ext_down.append((key, kf, sy, t))
            ctx.mem.setdefault(kf, []).append((key + "#up", sy, ctx.TOPY))
        elif nodes.get(f, {}).get("type") == "ext":      # 上游：上游块 → 活动
            ctx.ext_up.append((key, f, t))

    for e in edges:
        if e.get("loop"):
            continue
        f, t = e["f"], e["t"]
        if f in pos and t in pos and pos[f]["y"] < ctx.lane_y0 and nodes.get(f, {}).get("type") != "ext":
            ctx.ext_up.append((f + "->" + t, f, t))



def stage_order(ctx, gap_hi, gap_lo, pos):
    """逐带定序，算每条线的通道。"""
    # ── 3) 逐带定序
    ctx.chan = {}
    for k, items in ctx.mem.items():
        def _base(k):
            return k[:-3] if k.endswith(("#up", "#dn")) else k
        sxmax = max(pos[_base(m[0]).split("->")[0]]["x"] + pos[_base(m[0]).split("->")[0]]["w"]
                    for m in items)
        exmin = min(((ctx.entry.get(_base(m[0])) or (pos[_base(m[0]).split("->")[1]]["x"],))[0])
                    for m in items)
        for key, x in _solve_gap(items, gap_lo(ctx, k), gap_hi(ctx, k),
                                 lo=sxmax + 16.0, hi=exmin - 16.0).items():
            ctx.chan[key] = x



def stage_build(ctx, pos):
    """生成第一版路径。"""
    # ── 4) 生成路径
    for k, items in ctx.mem.items():
        for key, sy, ty in items:
            if key.endswith(("#up", "#dn")):
                continue                      # 长途线的两段升降单独拼装，不在此增量追加
            x = ctx.chan[key]
            if True:
                f, t = key.split("->")
                sx = pos[f]["x"] + pos[f]["w"]
                _ep = ctx.entry.get(key)
                ex = _ep[0] if _ep else pos[t]["x"]
                ctx.routes[key] = [[sx, sy], [x, sy], [x, ty], [ex, ty]]
