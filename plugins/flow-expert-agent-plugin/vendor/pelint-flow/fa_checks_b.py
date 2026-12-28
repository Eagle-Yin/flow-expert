# -*- coding: utf-8 -*-
"""判据 A34-A51：路径、重叠、结构、对齐、语义与排布收口。

V2.9-V3.1 逐步长出来的红线，全部关于「谁压谁、谁对齐谁、语义对不对」。
"""

from fa_common import direct_pairs, hex_by_src, sibling_targets, segs




def check_up(ctx):
    """A34-A35：不同目标的流线不共线重叠、活动周边无其他要素。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A34 不同目标的流线不得共线重叠（同目标才允许重合）
    def _segs(pts):
        return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    # 兄弟场景事件（同一父六边形下的多个分支）视为"同源流出"：其起步段允许重叠
    _par_of = {}
    for _e in edges:                      # 任何"父 → 六边形"的边都记父子关系（父可能是活动）
        if _e.get("loop"):
            continue
        if nodes.get(_e["t"], {}).get("type") == "hex" and not nodes[_e["t"]].get("iface"):
            _par_of.setdefault(_e["t"], _e["f"])

    def _root(k):
        f0 = k.split("->")[0]
        return _par_of.get(f0, f0)

    a34 = []
    ks = [k for k in routes if k.split("->")[0] in pos and k.split("->")[-1] in pos]
    for i in range(len(ks)):
        for j in range(i + 1, len(ks)):
            k1, k2 = ks[i], ks[j]
            f1, t1 = k1.split("->")[0], k1.split("->")[-1]
            f2, t2 = k2.split("->")[0], k2.split("->")[-1]
            if t1 == t2:
                continue                      # 同目标：允许并鼓励重合
            if f1 == f2 or _root(k1) == _root(k2):
                continue                      # 同源分流（含兄弟场景事件）：起步段必然共线，不算违规
            for p1, q1 in _segs(routes[k1]):
                for p2, q2 in _segs(routes[k2]):
                    if abs(p1[1] - q1[1]) < 1e-6 and abs(p2[1] - q2[1]) < 1e-6 and abs(p1[1] - p2[1]) < 1e-6:
                        lo = max(min(p1[0], q1[0]), min(p2[0], q2[0]))
                        hi = min(max(p1[0], q1[0]), max(p2[0], q2[0]))
                        # 同一源六边形的兄弟分支在源右缘附近的短横段属"同源流出"，
                        # 允许重叠（业务评审 2026-11-18 原则）；只在两条线同源时才豁免
                        _same_src = k1.split("->")[0] == k2.split("->")[0]
                        if hi - lo > 1.0 and not _same_src                                 and abs(p1[1] - (geo["lane_y0"] - 24)) > 1e-6:
                            a34.append((k1, k2, "水平重叠%.0f" % (hi - lo)))
                    if abs(p1[0] - q1[0]) < 1e-6 and abs(p2[0] - q2[0]) < 1e-6 and abs(p1[0] - p2[0]) < 1e-6:
                        lo = max(min(p1[1], q1[1]), min(p2[1], q2[1]))
                        hi = min(max(p1[1], q1[1]), max(p2[1], q2[1]))
                        if hi - lo > 1.0:
                            a34.append((k1, k2, "竖直重叠%.0f" % (hi - lo)))
    rec("A34 不同目标流线不重叠", not a34, "重叠 %d 处 %s" % (len(a34), a34[:4]))

    # A35 活动周边只许跳入/跳出/场景事件：文档角标一律不得挂在活动上
    #     （KCP 已改为活动框红边框+浅红底色标识，不再是周边装饰，2026-12-08 定）
    a35 = []
    for k, v in nodes.items():
        if v.get("type") != "act":
            continue
        if v.get("doc"):
            a35.append((k, ["doc"]))
    rec("A35 活动周边无文档角标", not a35, "异常 %d %s" % (len(a35), a35[:4]))

    # 双向配对：上游是 流程块→六边形（块在 e["f"]），下游是 六边形→流程块（块在 e["t"]）
    # 旧实现只取 e["f"]，上游六边形 HXU 从未被检查过 → 假绿（U1.cy=50.5 vs HXU.cy=57.0 却报 0）
    a36 = []
    # 配对来源必须是 routes（接口边的 ext_edges 不在 nodes["edges"] 里，只出现在 routes）
    _pair = []
    for k in routes:
        f0, t0 = k.split("->")[:2]
        if nodes.get(f0, {}).get("type") == "hex" and nodes.get(t0, {}).get("type") == "ext":
            _pair.append((f0, t0))
        elif nodes.get(t0, {}).get("type") == "hex" and nodes.get(f0, {}).get("type") == "ext":
            _pair.append((t0, f0))
    _shared_done = set()
    for h, b in _pair:
        if h not in pos or b not in pos:
            continue
        if nodes.get(h, {}).get("shared_fanout"):
            # Shared event fanout: one event hex feeding N parallel downstream
            # blocks is verified as a group (not as N impossible 1:1 centerlines):
            #   * blocks share one left-aligned column, positive uniform row pitch,
            #     no overlap;
            #   * the shared hex's vertical centre == group vertical centre;
            #   * every block sits within the standard horizontal gap of the hex.
            if h in _shared_done:
                continue
            _shared_done.add(h)
            _tg = sorted({k.split("->")[-1] for k in routes if k.split("->")[0] == h
                          and nodes.get(k.split("->")[-1], {}).get("type") == "ext"
                          and nodes.get(k.split("->")[-1], {}).get("band") == "down"
                          and k.split("->")[-1] in pos},
                         key=lambda t: (pos[t]["y"], pos[t]["x"], t))
            if len(_tg) < 2:
                a36.append((h, "共享事件扇出下游不足2个"))
                continue
            _xs = {round(pos[t]["x"], 1) for t in _tg}
            _ys = [pos[t]["y"] for t in _tg]
            _gaps = {round(_ys[i + 1] - _ys[i], 1) for i in range(len(_ys) - 1)}
            _gapx = {round(pos[t]["x"] - (pos[h]["x"] + pos[h]["w"]), 1) for t in _tg}
            _hcy = pos[h]["y"] + pos[h]["h"] / 2.0
            _gcy = (min(_ys) + max(pos[t]["y"] + pos[t]["h"] for t in _tg)) / 2.0
            _overlap = any(_ys[i + 1] < _ys[i] + pos[_tg[i]]["h"] - 1.0 for i in range(len(_tg) - 1))
            if len(_xs) > 1:
                a36.append((h, "扇出下游块未同列左对齐", sorted(_xs)))
            if len(_gaps) != 1 or next(iter(_gaps)) <= 1.0 or _overlap:
                a36.append((h, "扇出下游块行距不一致或重叠", sorted(_gaps)))
            if abs(_hcy - _gcy) > 1.0:
                a36.append((h, "共享事件六边形未居中对齐下游组", round(_hcy, 1), round(_gcy, 1)))
            if any(g < -1.0 or g > 160.0 for g in _gapx):
                a36.append((h, "共享事件六边形与下游块水平间距异常", sorted(_gapx)))
            continue
        hb = pos[h]
        bp = pos[b]
        if abs((hb["y"] + hb["h"] / 2.0) - (bp["y"] + bp["h"] / 2.0)) > 1.0:
            a36.append((h, "水平中心线错位"))
        # REQ-66①（2026-12-17）：上游六边形若目标是活动（不再流入「开始」），
        # 则「开始居中于六边形正下方」不适用（改为右缘对齐其目标的流入活动，见 A52）。
        _to_s = any(k.startswith(h + "->") and nodes.get(k.split("->")[1], {}).get("type") == "term"
                    for k in routes)
        if nodes[h].get("band") == "up" and "S" in pos and _to_s:
            if abs((hb["x"] + hb["w"] / 2.0) - (pos["S"]["x"] + pos["S"]["w"] / 2.0)) > 1.0:
                a36.append((h, "开始未居中"))
    rec("A36 上下游标识居中于场景事件", not a36, "异常 %d %s" % (len(a36), a36[:4]))


def check_struct(ctx):
    """A36-A37：上下游标识居中于场景事件、开始节点零入线。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A37 开始节点入度为 0（业务评审 2026-11-18 第 1 条）：上游只能经场景事件流入活动
    a37 = []
    for k, v in nodes.items():
        if v.get("type") != "term" or "开始" not in str(v.get("label", "")):
            continue
        ins = [e["f"] for e in edges if e["t"] == k] + [kk.split("->")[0] for kk in routes if kk.endswith("->" + k)]
        if ins:
            a37.append((k, ins[:3]))
    rec("A37 开始节点零入线", not a37, "违规 %d %s" % (len(a37), a37[:3]))


def check_down(ctx):
    """A38：下游流程纵向排列，块左缘同列、行距统一。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A38 下游流程纵向排列：块左缘同列、行距统一、六边形与块同水平中心线（第 5 条）
    a38 = []
    _dn = sorted([k for k, v in nodes.items() if v.get("type") == "ext" and v.get("band") == "down"
                  and not v.get("downstream")],
                 key=lambda z: pos[z]["y"] if z in pos else 0)
    if len(_dn) >= 2:
        _xs = {round(pos[z]["x"], 1) for z in _dn if z in pos}
        if len(_xs) > 1:
            a38.append(("下游块未纵向对齐", sorted(_xs)))
        _ys = [pos[z]["y"] for z in _dn if z in pos]
        _gaps = {round(_ys[i + 1] - _ys[i], 1) for i in range(len(_ys) - 1)}
        if len(_gaps) > 1:
            a38.append(("行距不一致", sorted(_gaps)))
    rec("A38 下游纵向排列/对齐", not a38, "异常 %d %s" % (len(a38), a38[:3]))


def check_center(ctx):
    """A39：场景事件六边形与目标活动同中心线（左右对齐）。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A39 活动与场景事件六边形左右/上下对齐：六边形中心线＝其目标活动中心线
    #     （规范示例：六边形贴在活动左/右，左顶点对准活动边缘中点）。上游/下游接口带内的
    #     六边形与其接口块对齐，由 A36 判，故此处豁免 band 类六边形。
    a39 = []
    for k, v in nodes.items():
        if v.get("type") != "hex" or v.get("iface") or v.get("start_branch_event") or k not in pos:
            continue
        if v.get("band") in ("up", "down"):      # 接口带内的六边形由 A36 判与块对齐
            continue
        # UAT-R21（Round17）：顶部带内的场景标识用于折角最少的最优路径，允许不对齐目标/来源行中心线。
        if ctx.get("round17") and (pos[k]["y"] + pos[k]["h"] / 2.0) <= float(geo.get("lane_y0", 210)) - 40.0:
            continue
        _outs = [e["t"] for e in edges if e["f"] == k and not e.get("loop") and e["t"] in pos
                 and nodes.get(e["t"], {}).get("type") in ("act", "and")
                 and pos[e["t"]]["x"] > pos[k]["x"]]
        if len(_outs) != 1:
            continue
        d = abs((pos[k]["y"] + pos[k]["h"] / 2.0) - (pos[_outs[0]]["y"] + pos[_outs[0]]["h"] / 2.0))
        if d <= 1.0:
            continue
        # 退守（业务评审 2026-11-18 第 4 条）：目标与来源不同行时，允许改为与**流出活动**同中心线
        _ps = [e["f"] for e in edges if e["t"] == k and not e.get("loop") and e["f"] in pos]
        _ok_src = any(abs((pos[k]["y"] + pos[k]["h"] / 2.0)
                          - (pos[_p]["y"] + pos[_p]["h"] / 2.0)) <= 1.0 for _p in _ps)
        if not _ok_src:
            a39.append((k, _outs[0], round(d, 1)))
    rec("A39 场景事件与活动同中心线", not a39, "未对齐 %d %s" % (len(a39), a39[:4]))


def check_align_par(ctx):
    """A41：同源场景事件目标同行时必须并列。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A41 同源场景事件"并列优先"（业务评审 2026-11-19 三级让位第 1 级）：
    #   兄弟六边形的目标**全落在流出活动那一行**时，并列与对目标同时成立、没有任何冲突，
    #   此时必须全部并列（同一 cy = 流出活动 cy）。目标不在该行时交给 A42 判退守，本条不表态。
    _b41 = hex_by_src(nodes, edges, pos)
    a41 = []
    for _src, _hs0 in _b41.items():
        _hs, _tg = sibling_targets(_src, _hs0, edges, pos)
        if _hs is None:
            continue
        _cy = lambda k: pos[k]["y"] + pos[k]["h"] / 2.0
        _rows = {round(_cy(v), 1) for v in _tg.values()}
        if len(_rows) != 1 or abs(next(iter(_rows)) - _cy(_src)) > 1.0:
            continue
        _bad = [h for h in _hs if abs(_cy(h) - _cy(_src)) > 1.0]
        if _bad:
            a41.append((_src, sorted(_bad)))
    rec("A41 同源场景事件目标同行时必须并列", not a41, "异常 %d %s" % (len(a41), a41[:3]))

    # 同行「活动→活动」直连段清单（V2.10）：活动的左右对齐优先于任何六边形的落位。
    _direct = []
    for _e in edges:
        if _e.get("loop"):
            continue
        if (nodes.get(_e["f"], {}).get("type") == "act"
                and nodes.get(_e["t"], {}).get("type") == "act"
                and _e["f"] in pos and _e["t"] in pos):
            _fa, _ta = pos[_e["f"]], pos[_e["t"]]
            if abs((_fa["y"] + _fa["h"] / 2.0) - (_ta["y"] + _ta["h"] / 2.0)) <= 1.0:
                _direct.append((_e["f"], _e["t"], _fa["x"] + _fa["w"], _ta["x"],
                                (_fa["y"] + _fa["h"] / 2.0)))


def check_align_rows(ctx):
    """A42-A43：场景事件只落两行、不切断同行活动直连。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]
    _direct = direct_pairs(nodes, edges, pos)

    # A42 同源场景事件落位（业务评审 2026-11-20 修订 V2.10）：
    #   ① 每个兄弟六边形只许落在两条线上——"它流入的活动行"或"它流出活动行"；落在第三行＝凭空造行。
    #   ② 留在目标行 R 上的兄弟，不得切断 R 行上任何 活动→活动 直连段（那是"活动的左右对齐"，
    #      优先级高于并列与对目标）；切断了就必须退回流出活动行。
    _by_src = hex_by_src(nodes, edges, pos)
    a42 = []
    for _src, _hs in _by_src.items():
        _hs, _tg = sibling_targets(_src, _hs, edges, pos)
        if _hs is None:
            continue
        if any(nodes.get(h, {}).get("start_branch_event") for h in _hs):
            # R34: start-branch event hexes are vertically stacked in the start
            # column and aligned with the start event; not "third-row" scenarios.
            continue
        _scy = pos[_src]["y"] + pos[_src]["h"] / 2.0
        _cy = lambda k: pos[k]["y"] + pos[k]["h"] / 2.0
        for _h in _hs:
            if min(abs(_cy(_h) - _cy(_tg[_h])), abs(_cy(_h) - _scy)) > 1.0:
                a42.append(("第三行", _h, round(_cy(_h), 1)))
        _rows = {round(_cy(_tg[_h]), 1) for _h in _hs}
        if len(_rows) == 1 and abs(next(iter(_rows)) - _scy) > 1.0:
            _R = next(iter(_rows))
            for _h in [h for h in _hs if abs(_cy(h) - _R) <= 1.0]:
                _hb = pos[_h]
                for (_f, _t, _s0, _s1, _yc) in _direct:
                    if abs(_yc - _R) <= 1.0 and _hb["x"] < _s1 and _s0 < _hb["x"] + _hb["w"]:
                        a42.append(("切断活动直连", _h, "%s->%s" % (_f, _t)))
    rec("A42 同源场景事件只落流入/流出活动行", not a42, "异常 %d %s" % (len(a42), a42[:3]))

    # A43 六边形不得切断同行的活动直连（V2.10「活动左右上下对齐优先」的硬红线）：
    #   活动 A→活动 B 同在第 R 行且直接相连时，中间若夹一个同在第 R 行的六边形，
    #   两个活动的左右对齐就被切断——六边形必须让位（退守到流入/流出活动行）。
    a43 = []
    for _h in [k for k, v in nodes.items() if v.get("type") == "hex" and k in pos
               and not v.get("iface")]:
        _hb = pos[_h]
        _hc = _hb["y"] + _hb["h"] / 2.0
        for (_f, _t, _s0, _s1, _yc) in _direct:
            if abs(_yc - _hc) <= 1.0 and _hb["x"] < _s1 and _s0 < _hb["x"] + _hb["w"]:
                a43.append((_h, "%s->%s" % (_f, _t)))
    rec("A43 六边形不得切断同行活动直连", not a43, "切断 %d %s" % (len(a43), a43[:4]))


def check_align_col(ctx):
    """A44：同源兄弟六边形必须同列（上下对齐）。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A44 同源兄弟六边形必须同列（业务评审 2026-11-20：「两个六边形要上下左右对齐」）
    #    A39 只管 cy（左右对齐），A41/A42/A43 只管行（落哪条线、有没有切断直连），
    #    没有任何一条管 x（上下对齐）。结果是同源两支各按自己目标的列落位，斜向错开——
    #    实测 EVT5：场景① 在 col16、场景② 在 col18，x 差 640px，视觉上完全不成对。
    #    本条补上：同一流出活动流出的全部兄弟六边形，x 必须全等（≤1px）。
    _a44g = {}
    for _e in edges:
        if _e.get("loop"):
            continue
        if nodes.get(_e["t"], {}).get("type") == "hex" and not nodes[_e["t"]].get("iface"):
            _a44g.setdefault(_e["f"], []).append(_e["t"])
    a44 = []
    for _src, _hs in _a44g.items():
        _hs = [h for h in _hs if h in pos]
        if len(_hs) < 2:
            continue
        _xs = {round(pos[h]["x"], 1) for h in _hs}
        if len(_xs) > 1:
            a44.append((_src, sorted(_hs), sorted(_xs)))
    rec("A44 同源兄弟六边形必须同列(上下对齐)", not a44, "分列 %d %s" % (len(a44), a44[:2]))


def check_hex_overlap(ctx):
    """A40：六边形互不重叠。
    """
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    lane_bottom = ctx["lane_bottom"]

    # A40 六边形互不重叠：两个六边形落在同一矩形上＝视觉合成一个，属致命缺陷
    _hk = [k for k, v in nodes.items() if v.get("type") == "hex" and k in pos]
    _ov = []
    for _i in range(len(_hk)):
        for _j in range(_i + 1, len(_hk)):
            _a, _b = pos[_hk[_i]], pos[_hk[_j]]
            if _a["x"] < _b["x"] + _b["w"] and _b["x"] < _a["x"] + _a["w"]                     and _a["y"] < _b["y"] + _b["h"] and _b["y"] < _a["y"] + _a["h"]:
                _ov.append((_hk[_i], _hk[_j]))
    rec("A40 六边形互不重叠", not _ov, "重叠 %d %s" % (len(_ov), _ov[:3]))


def check_and_or(ctx):
    """A45：AND/OR 汇合符只做汇合（入度≥2），表左不表右。"""
    geo, nodes, edges, routes, pos, rec, W, H = (
        ctx["geo"], ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"],
        ctx["rec"], ctx["W"], ctx["H"])
    # A45 表左不表右（业务评审 2026-12-08 定）：AND/OR 只表示"多个活动/场景汇合通过"，入度必须≥2；
    #     "AND 后并行触发 N 个活动"直接并行流出即可，无需再添符号——入度<2 的就是多余分发符。
    a45 = []
    for k, v in nodes.items():
        if v.get("type") != "and":
            continue
        _ins = {e["f"] for e in edges if e["t"] == k}
        if len(_ins) < 2:
            a45.append((k, "入度%d" % len(_ins)))
    rec("A45 AND/OR 只做汇合(入度≥2)", not a45, "违规 %d %s" % (len(a45), a45[:3]))


def check_multi_role(ctx):
    """A46-A47：多角色协同副本/主责机算校验（业务评审 2026-12-08 第 5 条）。

    同一活动多泳道副本（auto:true、id 带 # 后缀）与主份（无 # 后缀）由 groups 框成
    虚线框；主责语义 = 实线连主份（线流入/流出主份的泳道即主责泳道），副本只由
    ghost 边分层、不画线。此处把两条数据约定升级为机算红线：
    - A46 实线误连副本（主责/配角串线）；
    - A47 虚线框成员结构错（缺主份或缺副本，主责无法标识）。
    主责「悬空」（主份完全无实线边）由 A12 孤岛兜底（A12 仅豁免 auto 副本，主份不豁免），
    故不单列影子判据。
    """
    nodes, edges, rec = ctx["nodes"], ctx["edges"], ctx["rec"]
    groups = ctx.get("groups") or []

    # A46 副本只 ghost 连：auto 副本不得成为任何实线边的端点
    auto_ids = {k for k, v in nodes.items() if v.get("auto")}
    bad46 = []
    for e in edges:
        if e.get("loop"):
            continue
        if e["f"] in auto_ids or e["t"] in auto_ids:
            bad46.append("%s->%s" % (e["f"], e["t"]))
    rec("A46 副本只ghost连(无实线)", not bad46, "违规 %d %s" % (len(bad46), bad46[:4]))

    # A47 虚线框 = 1 主份 + N 副本
    bad47 = []
    for g in groups:
        members = g.get("members") or []
        mains = [m for m in members if "#" not in m]
        copys = [m for m in members if "#" in m]
        if len(mains) != 1 or len(copys) < 1:
            bad47.append("%s 主%d副%d" % (g.get("id"), len(mains), len(copys)))
    rec("A47 虚线框=1主份+N副本", not bad47, "违规 %d %s" % (len(bad47), bad47[:4]))


def check_gate_sem(ctx):
    """A48：汇合符 gate 类型须与入边语义一致（异或符·表左不表右）。

    业务评审 2026-12-08 线上实测第 1 条：多进多出需「异或符」表明流出规则，且异或符
    「表左不表右」——符号只看汇合（左侧入边），不看分发（右侧出边，并行直接流出）。

    机算判据：一个 AND/OR 汇合符，其入边里混入了「场景事件六边形」（hex），说明
    有一条互斥场景分支直接汇入（另一分支经活动后再汇入），两条路径二选一，是「或」
    汇合——符号必须标 OR。入边全部是活动（act）的才是并行「与」汇合，标 AND。
    标错（或漏标退化默认 AND）即违规。
    """
    nodes, edges, rec = ctx["nodes"], ctx["edges"], ctx["rec"]

    bad48 = []
    for k, v in nodes.items():
        if v.get("type") not in ("and", "gate"):
            continue
        ins = [e.get("f") for e in edges if e.get("t") == k]
        # 入边里有没有 hex 场景事件（互斥分支直接汇入 = 或汇合）
        has_hex = any(nodes.get(f, {}).get("type") == "hex" for f in ins)
        if not has_hex:
            continue
        gate = (v.get("gate") or v.get("op") or "AND").strip().upper()
        if gate != "OR":
            bad48.append("%s 标%s应OR" % (k, gate))
    rec("A48 汇合符gate=入边语义(异或)", not bad48, "违规 %d %s" % (len(bad48), bad48[:4]))


def check_down_event(ctx):
    """A49：下游接口必经「触发/调用场景」事件六边形。

    业务评审 2026-12-08 线上实测第 2 条：下游流程须先流向「触发/调用场景」事件标识，
    再流向下游流程（如调动流「调动生效」→ 场景六边形 → 「异动办理服务」），
    而非从结束节点/并行汇合点直接连向下游块。

    A32 只查 routes_all.edges（不含 kind=ext 的下游接口边），故此处读 ext_edges：
    下游 ext（band=down）的入边来源必须是 hex（场景事件六边形），
    不得来自 and / act / term / evt 等。
    """
    nodes, ext_edges, rec = ctx["nodes"], ctx["ext_edges"], ctx["rec"]

    bad49 = []
    for e in ext_edges:
        tt = nodes.get(e.get("t"), {})
        if tt.get("type") != "ext" or tt.get("band") != "down":
            continue
        fs = nodes.get(e.get("f"), {})
        if fs.get("type") != "hex":
            bad49.append("%s->%s(%s)" % (e.get("f"), e.get("t"), fs.get("type")))
    rec("A49 下游必经场景事件(hex)", not bad49, "违规 %d %s" % (len(bad49), bad49[:4]))


def check_down_route(ctx):
    """A50：下游场景入线竖直段必须连续（不得绕顶绕远）。

    业务评审 2026-12-10 定：流出节点（活动/并行汇合点）流向「下游场景事件」六边形的线，
    正确走法是「右出合并一段 → 向上直行到六边形高度 → 折右进左缘」，竖直方向只许
    一段连续上升（或下降，或同高零段）。旧走线器曾「升到顶部走廊 → 横移 → 再升」，
    把竖直上升拆成两段、中间夹一段横移，多绕一道弯。判据：竖直段数量必须 ≤ 1。
    """
    geo, nodes, routes, pos, rec = ctx["geo"], ctx["nodes"], ctx["routes"], ctx["pos"], ctx["rec"]
    bad50 = []
    for key, pts in routes.items():
        f, t = key.split("->")[:2]
        if nodes.get(t, {}).get("type") != "hex" or nodes.get(t, {}).get("band") != "down":
            continue
        if f not in pos or t not in pos:
            continue
        # 数竖直段（非水平段）数量；正确走线 ≤ 1，绕顶会 ≥ 2
        n_v = 0
        for p, q in segs(pts):
            if abs(p[0] - q[0]) < 1e-6 and abs(p[1] - q[1]) > 0.6:
                n_v += 1
        if n_v > 1:
            bad50.append((key, n_v, len(pts) - 2))
    rec("A50 下游场景入线竖直段连续(不绕顶)", not bad50,
        "绕顶 %d 条 %s" % (len(bad50), bad50[:4]))


def check_down_align(ctx):
    """A51：下游场景六边形与其语义对应的结束节点「左对齐」。

    业务评审 2026-12-10 定：结束节点标识与下游流程的触发/调用场景标识二者左对齐
    （左边同一条竖线）。场景名 = 结束节点 label 括号内文字（与 stage_down_scene 推导
    同源），故用「hex.label == 结束节点括号内文字」建立对应，校验二者左缘 x 差 ≤ 1px。
    找不到对应结束节点时，布局会退回 _corr（非左对齐），A49 只查「下游入边来源是 hex」
    不查左对齐，故此处也报红——不得静默放过（2026-12-10 审视补）。
    """
    import re
    nodes, pos, rec = ctx["nodes"], ctx["pos"], ctx["rec"]
    edges = ctx.get("edges") or []
    end_left = {}
    end_terms = []
    for k, v in nodes.items():
        if v.get("type") != "term":
            continue
        term_label = v.get("label", "")
        m = re.match(r"结束[（(](.+)[）)]", term_label)
        if (m or term_label == "结束") and k in pos:
            scene = m.group(1) if m else "结束"
            x = pos[k]["x"]
            # Match the layout's deterministic choice: the left-most terminal
            # owns a scene key when several normalized ends share its label.
            if scene not in end_left or x < end_left[scene]:
                end_left[scene] = x
            end_terms.append(k)
    bad51 = []
    for k, v in nodes.items():
        if v.get("type") != "hex" or v.get("band") != "down" or k not in pos:
            continue
        if v.get("downstream"):
            continue          # Round17 R23：下游调用事件无对应终止节点，由 Round17 判据校验就近对齐
        if v.get("shared_fanout"):
            # Shared-event fanout: the hex label is the shared event text; its
            # semantic anchor is the normal end node of its source activity
            # (fallback: the diagram's normal end nodes).  Alignment is still
            # mandatory (left edges equal within 1px); no end node => red.
            _srcs = [e.get("f") for e in edges if e.get("t") == k and not e.get("loop")]
            _cand = [t for t in end_terms if t in pos
                     and any(e.get("f") in _srcs and e.get("t") == t and not e.get("loop") for e in edges)]
            if not _cand:
                _cand = [t for t in end_terms if t in pos]
            if not _cand:
                bad51.append((k, "无对应结束节点"))
                continue
            ref = min(pos[t]["x"] for t in _cand)
            if abs(pos[k]["x"] - ref) > 1.0:
                bad51.append((k, round(pos[k]["x"], 1), round(ref, 1)))
            continue
        ref = end_left.get(v.get("label", ""))
        if ref is None:
            bad51.append((k, "无对应结束节点"))
            continue
        if abs(pos[k]["x"] - ref) > 1.0:
            bad51.append((k, round(pos[k]["x"], 1), round(ref, 1)))
    rec("A51 下游场景与结束节点左对齐", not bad51,
        "错位 %d %s" % (len(bad51), bad51[:4]))


def check_up_hex_align(ctx):
    """A52 上游触发六边形对齐（REQ-66①，2026-12-17 用户实测）：
    上游六边形（band=up）目标为活动时：其右缘对齐目标的「流入活动」（前驱 act）右缘，
    且流入线自六边形右顶点竖直下落（上下对齐）→ 横平竖直。
    """
    nodes, edges, routes, pos, rec = ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"], ctx["rec"]
    bad = []
    for nid, n in nodes.items():
        if n.get("type") != "hex" or n.get("band") != "up" or nid not in pos:
            continue
        tg = [e["t"] for e in edges if e["f"] == nid and e["t"] in pos
              and nodes.get(e["t"], {}).get("type") == "act"]
        if not tg:
            continue
        t0 = tg[0]
        preds = [e["f"] for e in edges if e["t"] == t0 and e["f"] in pos
                 and nodes.get(e["f"], {}).get("type") == "act"]
        if not preds:
            continue
        hb, pb = pos[nid], pos[preds[0]]
        hx = hb["x"] + hb["w"]
        if abs(hx - (pb["x"] + pb["w"])) > 1.0:
            bad.append((nid, "右缘未对齐流入活动"))
            continue
        pts = routes.get(nid + "->" + t0) or []
        if ctx.get("round17"):
            # UAT-R13：上游触发六边形右缘先水平右出>0 再转弯，竖直段紧随其后。
            if len(pts) < 3 or abs(pts[0][0] - hx) > 1.0 \
                    or abs(pts[0][1] - (hb["y"] + hb["h"] / 2.0)) > 1.0 \
                    or abs(pts[1][1] - pts[0][1]) > 0.6 or pts[1][0] - pts[0][0] <= 0.6 \
                    or abs(pts[2][0] - pts[1][0]) > 1.0:
                bad.append((nid, "右出未先水平>0再竖直流入"))
            continue
        if not pts or abs(pts[0][0] - hx) > 1.0 or abs(pts[0][1] - (hb["y"] + hb["h"] / 2.0)) > 1.0:
            bad.append((nid, "非自右缘出"))
        elif len(pts) < 2 or abs(pts[1][0] - hx) > 1.0:
            bad.append((nid, "流入线非竖直"))
    rec("A52 上游触发六边形右对齐流入活动+竖直线", not bad, "异常 %d %s" % (len(bad), bad[:4]))


def check_gate_center(ctx):
    """A53 汇合符居中于唯一流入目标活动（REQ-66②，2026-12-17 用户实测）：
    and/gate 唯一流出目标活动且该活动无其它流入 → 汇合符与目标同水平中心线、竖直进入目标顶边。
    """
    nodes, edges, routes, pos, rec = ctx["nodes"], ctx["edges"], ctx["routes"], ctx["pos"], ctx["rec"]
    bad = []
    for nid, n in nodes.items():
        if n.get("type") not in ("and", "gate") or nid not in pos:
            continue
        outs = [e["t"] for e in edges if e["f"] == nid and e["t"] in pos
                and nodes.get(e["t"], {}).get("type") == "act"]
        if len(outs) != 1:
            continue
        t0 = outs[0]
        if ctx.get("round17") and any(t0 in (g.get("members") or []) for g in (ctx.get("groups") or [])):
            continue          # UAT-R17：流入协同组主活动的控制节点改为同行左邻水平进入（A58 判）
        ins = [e["f"] for e in edges if e["t"] == t0 and e["f"] in pos]
        if len(ins) != 1:
            continue
        gb, tb = pos[nid], pos[t0]
        gc = gb["x"] + gb["w"] / 2.0
        tc = tb["x"] + tb["w"] / 2.0
        if abs(gc - tc) > 1.0:
            bad.append((nid, "未与目标同中心线"))
            continue
        pts = routes.get(nid + "->" + t0) or []
        if len(pts) < 2 or abs(pts[0][0] - gc) > 1.0 or abs(pts[-1][0] - gc) > 1.0:
            bad.append((nid, "连接线非竖直"))
    rec("A53 汇合符居中于唯一流入目标活动", not bad, "异常 %d %s" % (len(bad), bad[:4]))
