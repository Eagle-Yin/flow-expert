# -*- coding: utf-8 -*-
"""布局：把 spec 落成坐标。

核心是 Lay 类——layout() 原本是 464 行的单个函数，按阶段拆成 15 个方法，
共享量收进实例属性。数值行为与原版逐字节一致，改动只发生在结构上。"""
import json
import re
import subprocess
import sys

from PIL import ImageFont

from fg_common import (
    COLH, COLW, DOWN_H, DOWN_W, HEXH, HEXW, HEXTIP, LANE_H, LANE_X0, LANE_Y0,
    MBW, PAD_R, PITCH, ROLEW, UP_H, UP_W, UP_X, X0, wrap_px, _topo_layer, font)


class Lay:
    """layout() 的共享状态：12 个阶段方法读它、改它。"""

    def __init__(self, spec):
        self.spec = spec
        self.H = None
        self.W = None
        self._fwd = None
        self._lastcol_r = None
        self.bp = None
        self.downs = None
        self.edges = None
        self.ext_edges = None
        self.froms = None
        self.hg = None
        self.lane_bottom = None
        self.lanes = None
        self.layer = None
        self.li = None
        self.loop_edges = None
        self.ncols = None
        self.nodes = None
        self.outs_by = None
        self.pos = None
        self.preds = None
        self.ups = None
        self.visiting = set()

    def stage_prep(self):
        """解包规格常量。"""
        self.lanes = self.spec["lanes"]
        self.li = {n: i for i, n in enumerate(self.lanes)}
        self.nodes = {n["id"]: dict(n) for n in self.spec["nodes"]}
        self.ghost_edges = [e for e in self.spec["edges"] if e.get("ghost")]
        self.edges = [e for e in self.spec["edges"] if e.get("kind") != "ext" and not e.get("ghost")]
        self.ext_edges = [e for e in self.spec["edges"] if e.get("kind") == "ext"]
        self.groups = self.spec.get("groups") or []



    def stage_split_evt(self):
        """场景/事件拆成六边形分支，evt 退役，线上零文字。"""
        # 0) 场景/事件（evt）→ 六边形分支：条件文本搬进六边形节点，evt 退役，线上零文字
        #    V1.8：接口边（kind=ext）也参与拆分——上游块→六边形、六边形→下游块，
        #    保证「上游必须经场景事件流向活动、下游必须经场景事件流入」在几何上也成立。
        for ev in [n for n in self.nodes.values() if n.get("type") == "evt"]:
            evid = ev["id"]
            outs = [e for e in self.edges if e["f"] == evid]
            ext_outs = [e for e in self.ext_edges if e["f"] == evid]
            self.preds = [e for e in self.edges if e["t"] == evid]
            ext_preds = [e for e in self.ext_edges if e["t"] == evid]
            hexes = []
            for e in outs:
                t0 = e["t"]
                hid = "HX_%s_%s" % (evid, t0)
                self.nodes[hid] = {"id": hid, "type": "hex", "lane": ev["lane"],
                              "label": e.get("label") or ev.get("label")}
                tail = {k: e[k] for k in ("loop", "from_act") if k in e}
                self.edges.append(dict({"f": hid, "t": t0}, **tail))
                self.nodes[hid]["branch"] = len(hexes)
                hexes.append(hid)
            for e in ext_outs:                       # 六边形 → 下游块（保留 ext 语义）
                hid = "HX_%s_%s" % (evid, e["t"])
                self.nodes[hid] = {"id": hid, "type": "hex", "lane": ev["lane"],
                              "label": e.get("label") or ev.get("label")}
                self.nodes[hid]["branch"] = len(hexes)
                if ev.get("exit"):
                    self.nodes[hid]["exit"] = True
                hexes.append(hid)
                e["f"] = hid
            for p in self.preds:
                for hid in hexes:
                    self.edges.append({"f": p["f"], "t": hid})
            for p in ext_preds:                      # 上游块 → 六边形（保留 ext 语义）
                p["t"] = hexes[0]
            self.edges = [e for e in self.edges if e["f"] != evid and e["t"] != evid]
            self.nodes.pop(evid)
        # 边上残留文字：并行/汇合分支的目标活动名已自明，一律清空（线上禁止文本）
        for e in self.edges:
            e.pop("label", None)
        # 外部接口的触发/调用语并入接口块文本（第二行），边上零文字
        for e in self.ext_edges:
            lab = e.pop("label", None)
            if not lab:
                continue
            key = e["t"] if self.nodes.get(e["t"], {}).get("band") == "down" else e["f"]
            if key in self.nodes:
                self.nodes[key]["label"] = self.nodes[key]["label"] + "\n· " + lab



    def stage_gate_sem(self):
        """汇合符 gate 语义自动判定（异或符·表左不表右）。

        业务评审 2026-12-08 线上实测第 1 条：多进多出需「异或符」表明流出规则，且符号只看
        汇合（左侧入边）、不看分发（右侧出边）。机算：入边混入「场景事件六边形」（hex）
        即有一路互斥场景直接汇入（另一路经活动后再汇入），两条路径二选一，是「或」汇合，
        符号标 OR；入边全部是活动（act）才是并行「与」汇合，标 AND。此阶段在
        stage_split_evt（evt→hex 拆分）之后跑，入边已是终态，直接覆写 spec 手写 gate，
        保证图面符号与实际入边语义一致（引擎自愈，判据 A48 兜底）。
        """
        for nid, n in self.nodes.items():
            if n.get("type") not in ("and", "gate"):
                continue
            ins = [e.get("f") for e in self.edges if e.get("t") == nid]
            has_hex = any(self.nodes.get(f, {}).get("type") == "hex" for f in ins)
            n["gate"] = "OR" if has_hex else "AND"

    def stage_down_scene(self):
        """下游接口必经「触发/调用场景」六边形：非 hex 直连下游块的自动补场景 hex。

        业务评审 2026-12-08 线上实测第 2 条：下游流程须先流向「触发/调用场景」事件标识，再流向
        下游块，而非从结束节点/并行汇合点直连下游块。通用机制：下游 ext（band=down）的入边
        来源非 hex 时，在「来源 → 下游块」之间补一个场景六边形（来源 → hex → 下游块），
        与「来源 → 结束节点」并列，等价于黄金样本「结束节点同源fan-out到场景 hex」的形态。

        场景名取「结束（X）」结束节点 label 括号内文字 X（与下游块 label 共现的括号内容，
        与 L5【触发/调用场景】值一致）；无匹配时兜底取下游块 label「· X后<动词>」去后缀，
        且 X 不得含冒号（「调用：」「触发：」注解不是场景名）。推导不出场景名时不动，
        留给判据 A49 报红兜底。六边形 iface=down 使正文六边形排布阶段跳过它，
        交由 stage_down_bands 就近对齐下游块。
        """
        end_scenes = []
        for n in self.nodes.values():
            if n.get("type") == "term":
                m = re.match(r"结束[（(](.+)[）)]", n.get("label", ""))
                if m:
                    end_scenes.append(m.group(1))
        for e in list(self.ext_edges):
            t, f = e["t"], e["f"]
            tnode = self.nodes.get(t)
            fnode = self.nodes.get(f)
            if not tnode or tnode.get("type") != "ext" or tnode.get("band") != "down":
                continue
            if fnode and fnode.get("type") == "hex":
                continue                       # 已合规：已经过场景六边形
            scene = None
            # 1) 结束节点括号内容与下游块 label 共现，取最长者（最具体，避免「调动」误配「调动终止」）
            cands = [x for x in end_scenes if x and x in tnode.get("label", "")]
            if cands:
                scene = max(cands, key=len)
            # 2) 兜底：下游块 label 第二行「· X后<动词>」，X 不得含冒号（调用/触发注解不是场景名）
            if not scene:
                for line in tnode.get("label", "").split("\n"):
                    line = line.strip()
                    if not line.startswith("·"):
                        continue
                    m = re.match(r"^([^：:]+?)后(触发|转入|办理|处理|归档|生效)", line[1:].strip())
                    if m and m.group(1).strip():
                        scene = m.group(1).strip()
                        break
            if not scene:
                continue
            hid = "HXD_%s" % t
            self.nodes[hid] = {"id": hid, "type": "hex",
                               "lane": fnode.get("lane") if fnode else (tnode.get("lane") or self.lanes[0]),
                               "label": scene, "iface": "down"}
            self.edges.append({"f": f, "t": hid})
            e["f"] = hid

    def stage_layers(self):
        """拓扑分层，忽略 loop 边。"""
        # 1) 拓扑分层：忽略 loop 边
        real = [e for e in self.edges if not e.get("loop")] + self.ghost_edges
        self.preds = {}
        for e in real:
            self.preds.setdefault(e["t"], []).append(e["f"])
        self.layer, visiting = {}, set()

        for n in self.nodes:
            if self.nodes[n]["type"] != "ext":
                _topo_layer(n, self.layer, self.visiting, self.preds)



    def stage_branch_cols(self):
        """同源第 k 分支顺延到基列 + k。"""
        # 1c) 六边形分支顺延：同一场景/事件的第 k 个分支放到 evt 基列 + k，
        #     使"场景①→活动→场景②"这类嵌套分支也落在相邻列，结构上消灭跨列线。
        hb = {n: self.nodes[n]["branch"] for n in self.nodes
              if self.nodes[n]["type"] == "hex" and self.nodes[n].get("branch")}
        if hb:
            for n, k in hb.items():
                ps = self.preds.get(n) or []
                if ps:
                    self.layer[n] = max(self.layer[n], 1 + max(self.layer.get(p_, 0) for p_ in ps) + k)
            self.layer.clear()
            self.visiting.clear()
            for n in self.nodes:
                if self.nodes[n]["type"] != "ext":
                    _topo_layer(n, self.layer, self.visiting, self.preds)



    def stage_exit_col(self):
        """下游触发场景推到本泳道最右一列。"""
        # 1d) 下游触发场景（exit）：推到本泳道最右一列，避免夹在并行分支中间挡住主干
        _ex = [n for n in self.nodes if self.nodes[n].get("exit")]
        if _ex:
            _lm = {}
            for n in self.nodes:
                if n in _ex or self.nodes[n]["type"] == "ext":
                    continue
                _lm[self.nodes[n]["lane"]] = max(_lm.get(self.nodes[n]["lane"], 0), self.layer[n])
            for n in _ex:
                self.layer[n] = _lm.get(self.nodes[n]["lane"], 0) + 2      # 留出一列，避开并行分支的走线带



    def stage_loops(self):
        """loop 边转 TO 连接符。"""
        # 2) loop 边 -> TO 连接符（源事件右侧一列，同泳道）
        self.loop_edges = [e for e in self.edges if e.get("loop")]
        for e in self.loop_edges:
            to_id = "TO_" + e["t"]
            self.nodes[to_id] = {"id": to_id, "type": "to", "lane": self.nodes[e["f"]]["lane"],
                            "label": e["t"], "owner": e["from_act"], "target": e["t"],
                            "src_hex": e["f"]}
            self.layer[to_id] = self.layer[e["f"]] + 1
            e["to_id"] = to_id



    def stage_jump_gate(self):
        """跳转结构 fail-closed：跳出/跳入必须一一对应。"""
        # 2b) 跳转结构 fail-closed（V1.6）：跳出/跳入必须与活动一一对应
        _out, _in = {}, {}
        for e in self.loop_edges:
            sa = e.get("from_act") or e["f"]
            if sa in _out:
                raise SystemExit("DUP_JUMPOUT: activity %s has 2 jump-outs (%s,%s)" % (sa, _out[sa], e["t"]))
            _out[sa] = e["t"]
            if e["t"] in _in:
                raise SystemExit("DUP_JUMPIN: activity %s has 2 jump-ins (%s,%s)" % (e["t"], _in[e["t"]], sa))
            _in[e["t"]] = sa
        if len(_out) != len(_in) or set(_out.values()) != set(_in.keys()):
            raise SystemExit("JUMP_NOT_BIJECTIVE: out=%s in=%s" % (_out, _in))
        if len(set(e.get("to_id") for e in self.loop_edges)) != len(self.loop_edges):
            raise SystemExit("DUP_TO_ID")

        self.froms = {}
        for e in self.loop_edges:
            self.froms.setdefault(e["t"], []).append(e["from_act"])



    def stage_coords(self):
        """落基础坐标：泳道、活动、六边形垂直居中。"""
        # 3) 坐标
        self.pos = {}
        for nid, n in self.nodes.items():
            t = n["type"]
            if t == "ext":
                continue
            cx = X0 + self.layer[nid] * PITCH
            ly = LANE_Y0 + self.li[n["lane"]] * LANE_H
            cy = ly + LANE_H / 2.0
            if t == "act":
                self.pos[nid] = dict(x=cx, y=cy - COLH / 2, w=COLW, h=COLH)
            elif t == "evt":
                self.pos[nid] = dict(x=cx, y=cy - COLH / 2, w=COLW, h=COLH)
            elif t == "term":
                self.pos[nid] = dict(x=cx + 33, y=cy - 28, w=124, h=56)
            elif t in ("gate", "and"):
                self.pos[nid] = dict(x=cx + (COLW - 56) / 2, y=cy - 28, w=56, h=56)
            elif t == "to":
                self.pos[nid] = dict(x=cx + (COLW - 54) / 2, y=cy - 27, w=54, h=54)
            # 装饰元素（文档、FROM；KCP 改为活动框红边框+浅红底色，不再占位，2026-12-08 定）
            if n.get("doc"):
                self.pos[nid + "_doc"] = dict(x=cx + 22, y=cy + COLH / 2 + 3, w=146, h=30)

        self.outs_by = {}
        for _e in self.edges:
            if not _e.get("loop"):
                self.outs_by.setdefault(_e["f"], []).append(_e)

        # 六边形分支：同列同泳道内上下并置（左顶点进、右顶点出）
        self.hg = {}
        for nid, n in self.nodes.items():
            if n["type"] == "hex":
                self.hg.setdefault((self.layer[nid], n["lane"]), []).append(nid)
        # 规范示例：六边形＝活动右邻，**中心线与该活动中心线重合**（左顶点对活动右缘中点）。
        # 故六边形以"其来源活动"为准垂直居中；同源多分支围绕该中心线等距上下并置。
        _hex_src = {}
        for _e in self.edges:
            if _e.get("loop"):
                continue
            if self.nodes.get(_e["f"], {}).get("type") == "hex":
                _hex_src.setdefault(_e["f"], []).append(_e["t"])
        _pred = {}
        for _e in self.edges:
            if _e.get("loop"):
                continue
            _h = _e["f"] if self.nodes.get(_e["f"], {}).get("type") == "hex" else None
            if _h:
                _pred.setdefault(_h, []).append(_e["t"])
        # 按"前向目标"分组：一个目标一个六边形 → 与该活动严格同中心线；多个 → 围绕中心线等距并置
        self._fwd = {}
        for nid in list(self.hg.values() and [x for v in self.hg.values() for x in v]):
            _f = [x0["t"] for x0 in (self.outs_by.get(nid) or [])
                  if x0["t"] in self.pos and self.nodes.get(x0["t"], {}).get("type") in ("act", "and")
                  and self.pos[x0["t"]]["x"] > (self.pos[nid]["x"] if nid in self.pos else X0 + self.layer[nid] * PITCH)]
            self._fwd[nid] = _f[0] if len(_f) == 1 else None
        _grp = {}
        for nid, t0 in self._fwd.items():
            if t0:
                _grp.setdefault(t0, []).append(nid)
        for (lg, ln), ids in self.hg.items():
            for nid in ids:
                cx = X0 + lg * PITCH
                cy = LANE_Y0 + self.li[ln] * LANE_H + LANE_H / 2.0
                t0 = self._fwd.get(nid)
                if t0:
                    base = self.pos[t0]["y"] + self.pos[t0]["h"] / 2.0
                    sib = _grp.get(t0, [nid])
                    i2 = sib.index(nid) if nid in sib else 0
                    off = (i2 - (len(sib) - 1) / 2.0) * (HEXH + 8)
                elif len([x for x in ids if self._fwd.get(x) is None]) >= 2:
                    # 同源多目标的兄弟六边形：目标越近（x 越小）排越上面，横段就不会压到相邻活动
                    # 目标越远→排越上面：它的横段在最上层右行，跨过中间活动头顶，不压框也不穿过别人
                    sibs = sorted([x for x in ids if self._fwd.get(x) is None],
                                  key=lambda x: -min([self.pos[t2]["x"] for t2 in
                                                      [e0["t"] for e0 in (self.outs_by.get(x) or [])] if t2 in self.pos] or [0]))
                    i2 = sibs.index(nid) if nid in sibs else 0
                    ps = [p0 for p0 in (self.preds.get(nid) or []) if p0 in self.pos]
                    base = (self.pos[ps[0]]["y"] + self.pos[ps[0]]["h"] / 2.0) if ps else cy
                    off = (i2 - (len(sibs) - 1) / 2.0) * (HEXH + 8)
                else:
                    ps = [p0 for p0 in (self.preds.get(nid) or []) if p0 in self.pos]
                    base = (self.pos[ps[0]]["y"] + self.pos[ps[0]]["h"] / 2.0) if ps else cy
                    off = 0.0
                self.pos[nid] = dict(x=cx, y=base + off - HEXH / 2.0, w=HEXW, h=HEXH)



    def stage_hex_conflict(self):
        """六边形落位冲突消解：重叠者上移一格。"""
        # 3a2) 六边形落位冲突消解：两个六边形若落在同一坐标（各自目标恰好同高同列相邻），
        #      把"目标更远"的那个上移一格——它的横段从上方越过中间活动头顶，再竖直落入目标左缘。
        _cols = {}
        for nid in list(self.pos):
            if self.nodes.get(nid, {}).get("type") == "hex" and not self.nodes[nid].get("iface"):
                _cols.setdefault((round(self.pos[nid]["x"]), round(self.pos[nid]["y"])), []).append(nid)
        for _k, _hs in _cols.items():
            if len(_hs) < 2:
                continue

            def _fx(h):
                return max([self.pos[e0["t"]]["x"] for e0 in (self.outs_by.get(h) or []) if e0["t"] in self.pos] or [0])

            # 不上下错位（破坏 A39 同中心线）。把"远目标"及其后继整链右移一列：
            # 它的六边形随之落到 目标前一列，与近目标的六边形各占一列，两者都严格同中心线。
            _hs.sort(key=lambda h: _fx(h))
            _far = _hs[-1]
            _ft = [e0["t"] for e0 in (self.outs_by.get(_far) or []) if e0["t"] in self.pos]
            if _ft:
                _t = _ft[0]
                _sh = {_t}
                _st = [_t]
                while _st:
                    _c = _st.pop()
                    for _e in self.edges:
                        if _e["f"] == _c and not _e.get("loop") and _e["t"] in self.pos                             and _e["t"] not in _sh and self.nodes.get(_e["t"], {}).get("type") != "ext":
                            _sh.add(_e["t"])
                            _st.append(_e["t"])
                for _n in _sh:
                    self.pos[_n]["x"] += PITCH
                    self.layer[_n] = self.layer[_n] + 1
                for h in _hs:
                    _ts = [e0["t"] for e0 in (self.outs_by.get(h) or []) if e0["t"] in self.pos]
                    if _ts:
                        self.pos[h]["x"] = self.pos[_ts[0]]["x"] - PITCH
                        self.layer[h] = self.layer[_ts[0]] - 1



    def stage_hex_3level(self):
        """同源六边形三级让位（V2.9）。"""
        # 3a3) 同源六边形的三级让位（V2.9，业务评审 2026-11-19 定稿）：
        #   ① 并列（同一 cy）→ ② 各对自己流入活动（A39）→ ③ 退守与流出活动同中心线；
        #   三者一律让位于"活动自身的左右上下对齐"。
        #   触发条件刻意收窄：兄弟的目标**全落在同一行 R**，且 R ≠ 流出活动所在行。
        #   此时若全留在 R，最靠左那支的线必须从流出活动跨行绕过其余兄弟与目标，且会把
        #   "一个活动分两支"读成父子链；故只留目标列最靠右者在 R（它与自己目标对齐），
        #   其余退回流出活动行（与流出活动对齐）。目标分属不同行时各对各目标，不触发。
        _sib = {}
        for _e in self.edges:
            if _e.get("loop"):
                continue
            if self.nodes.get(_e["t"], {}).get("type") == "hex" and not self.nodes[_e["t"]].get("iface"):
                _sib.setdefault(_e["f"], []).append(_e["t"])
        for _src, _hs in _sib.items():
            _hs = [h for h in _hs if h in self.pos]
            if len(_hs) < 2 or _src not in self.pos:
                continue
            _tx = {}
            for _h in _hs:
                _t = [e["t"] for e in self.edges if e["f"] == _h and not e.get("loop") and e["t"] in self.pos]
                if len(_t) == 1:
                    _tx[_h] = _t[0]
            if len(_tx) != len(_hs):
                continue
            _cy = lambda k: self.pos[k]["y"] + self.pos[k]["h"] / 2.0
            _rows = {round(_cy(v), 1) for v in _tx.values()}
            if len(_rows) != 1:
                continue                    # 目标分属不同行 → 各对各目标（②优先），不触发退守
            _R = next(iter(_rows))
            _scy = _cy(_src)
            if abs(_R - _scy) <= 1.0:
                continue                    # 目标行即流出活动行 → 并列天然成立
            # V2.10（业务评审 2026-11-20）：让位判据由"目标列最靠右者留"改为"谁打断活动直连谁让位"。
            #   六边形若落在同一行 R 上两个【直接相连】的活动之间，就把活动的左右对齐切断，必须退守；
            #   留下的应是横向区间不压任何 活动→活动 直连段的那一支（同等条件才取最靠右者）。
            _span = []
            for _e in self.edges:
                if _e.get("loop"):
                    continue
                if (self.nodes.get(_e["f"], {}).get("type") == "act"
                        and self.nodes.get(_e["t"], {}).get("type") == "act"
                        and _e["f"] in self.pos and _e["t"] in self.pos
                        and abs(_cy(_e["f"]) - _cy(_e["t"])) <= 1.0):
                    _span.append((self.pos[_e["f"]]["x"] + self.pos[_e["f"]]["w"], self.pos[_e["t"]]["x"]))

            def _breaks(_h):
                _hb, _tb = self.pos[_h], self.pos[_tx[_h]]
                _lo = min(_hb["x"], _tb["x"])
                _hi = max(_hb["x"] + _hb["w"], _tb["x"] + _tb["w"])
                return any(_lo < _b1 and _b0 < _hi for _b0, _b1 in _span)

            _clean = [h for h in _hs if not _breaks(h)]
            _keep = max(_clean or _hs, key=lambda h: self.pos[_tx[h]]["x"])
            for _h in _hs:
                if _h == _keep:
                    continue
                _old = self.pos[_h]["y"]
                self.pos[_h]["y"] = _scy - self.pos[_h]["h"] / 2.0
                _x0, _y0 = self.pos[_h]["x"], self.pos[_h]["y"]
                _hit = any(k2 != _h and _x0 < b2["x"] + b2["w"] and b2["x"] < _x0 + self.pos[_h]["w"]
                           and _y0 < b2["y"] + b2["h"] and b2["y"] < _y0 + self.pos[_h]["h"]
                           for k2, b2 in self.pos.items())
                if _hit:
                    self.pos[_h]["y"] = _old   # 退守不得压框：压上就保留并列，交给 A40/A18 判



    def stage_hex_samecol(self):
        """同源兄弟六边形同列收口（V2.11，A44）。"""
        # 3a4) 同源兄弟六边形「同列」收口（V2.11，业务评审 2026-11-20：两个六边形要上下左右对齐）：
        #   三级让位（3a3）只调 y，各六边形仍按自己目标的列落位，于是同源两支会分处两列、斜向错开
        #   （实测 EVT5：场景① 在 col16、场景② 在 col18，差 640px）。这是"上下"没对齐。
        #   规则：同源兄弟必须落在**同一列**——取其中"最靠左"的那列为准（离流出活动最近，
        #   横段最短），把其余兄弟平移到该列；它们各自的流入活动在右侧，出线一律右出，
        #   只会让横段变长，不会产生左向返回段。
        _col_sib = {}
        for _e in self.edges:
            if _e.get("loop"):
                continue
            if self.nodes.get(_e["t"], {}).get("type") == "hex" and not self.nodes[_e["t"]].get("iface"):
                _col_sib.setdefault(_e["f"], []).append(_e["t"])
        for _src, _hs in _col_sib.items():
            _hs = [h for h in _hs if h in self.pos]
            if len(_hs) < 2:
                continue
            _xs = [self.pos[h]["x"] for h in _hs]
            if max(_xs) - min(_xs) <= 1.0:
                continue                      # 已经同列，不动
            _cx = min(_xs)                    # 以最靠左为基准列
            for _h in _hs:
                if abs(self.pos[_h]["x"] - _cx) <= 1.0:
                    continue
                _old_x = self.pos[_h]["x"]
                self.pos[_h]["x"] = _cx
                self.layer[_h] = int(round((_cx - X0) / float(PITCH)))
                # 平移后压框检查：压上任何框就退回原位，交给 A40/A18 判（不制造新的重叠）
                _x0, _y0 = self.pos[_h]["x"], self.pos[_h]["y"]
                _hit = any(k2 != _h and _x0 < b2["x"] + b2["w"] and b2["x"] < _x0 + self.pos[_h]["w"]
                           and _y0 < b2["y"] + b2["h"] and b2["y"] < _y0 + self.pos[_h]["h"]
                           for k2, b2 in self.pos.items()
                           if self.nodes.get(k2, {}).get("type") != "from")
                if _hit:
                    self.pos[_h]["x"] = _old_x
                    self.layer[_h] = int(round((_old_x - X0) / float(PITCH)))



    def stage_jump_circles(self):
        """跳出圆贴来源六边形右缘。"""
        # 3b) 跳出圆落位：贴来源六边形右缘外侧 14px、与六边形同一水平中心线（短直段右出，零折线）
        #     必须在六边形分支重排之后执行，否则圆落在旧坐标上，连线被打成斜线。
        for nid, n in self.nodes.items():
            if n.get("type") != "to" or nid not in self.pos:
                continue
            src = n.get("src_hex")
            if src not in self.pos:
                cand = [h for h in self.pos if h.startswith("HX_" + str(src) + "_")
                        and h.endswith("_" + str(n.get("target")))]
                if len(cand) == 1:
                    src = cand[0]
            if src in self.pos:
                sp = self.pos[src]
                self.pos[nid]["x"] = sp["x"] + sp["w"] + 14
                self.pos[nid]["y"] = sp["y"] + sp["h"] / 2.0 - self.pos[nid]["h"] / 2.0

        for nid, aa in self.froms.items():
            a = self.pos[nid]
            for i, act in enumerate(aa):
                d = 46        # 跳入圆：贴活动左下外侧（右缘距活动左缘 10px），
                #               圆心落在活动高度的 71/84 处，短箭头水平右入＝左进；
                #               该行避开活动左上 50% 的常规入线（净距 6px），故不压线。
                y = a["y"] + a["h"] - d + 10
                self.pos["FROM_%s_%d" % (nid, i)] = dict(x=a["x"] - d - 10, y=y, w=d, h=d)
                self.nodes["FROM_%s_%d" % (nid, i)] = {"id": "FROM_%s_%d" % (nid, i), "type": "from",
                                                 "lane": self.nodes[nid]["lane"], "label": act,
                                                 "attach": nid}



    def stage_iface(self):
        """外部接口块与顶部接口带。"""
        # 4) 外部接口块
        self.ups = sorted([n for n in self.nodes.values() if n["type"] == "ext" and n["band"] == "up"],
                     key=lambda n: n["slot"])
        yy = 20
        for n in self.ups:                                    # 上游：图左上竖向排列
            self.pos[n["id"]] = dict(x=UP_X, y=yy, w=UP_W, h=UP_H)
            yy += UP_H + 10
        self.downs = sorted([n for n in self.nodes.values() if n["type"] == "ext" and n["band"] == "down"],
                       key=lambda n: n.get("slot", 0))
        # 顶部接口带（模板附图）：上游流程块 →(右)→ 场景事件六边形 →(下)→ 开始（居中于六边形正下方）
        for n in [x for x in self.nodes.values() if x["type"] == "hex" and x.get("iface") == "up"]:
            self.pos[n["id"]] = dict(x=UP_X + UP_W + 30, y=20, w=HEXW, h=HEXH)
            n["band"] = "up"
            if "S" in self.pos:
                self.pos["S"] = dict(x=self.pos[n["id"]]["x"] + (HEXW - 124) / 2.0,
                                y=20 + HEXH + 22, w=124, h=56)
                self.nodes["S"]["band"] = "up"
        self.lane_bottom = LANE_Y0 + len(self.lanes) * LANE_H
        W0 = X0 + (max(self.layer.values())) * PITCH + COLW + PAD_R
        self._lastcol_r = X0 + max(self.layer.values()) * PITCH + COLW



    def stage_down_bands(self):
        """下游块就近分带。"""
        # 5b) 下游块"就近"分带：来源泳道在下半部的块放到泳道带下方，其余仍置顶。
        #     理由：跨 12 条泳道再折回顶部＝2000–5000px 纯绕远，且必然穿越他线。
        _lane_i = {nm: i for i, nm in enumerate(self.lanes)}
        for e in self.ext_edges:                       # 场景事件六边形跟随其接口块
            for _a, _b in ((e["f"], e["t"]), (e["t"], e["f"])):
                if self.nodes.get(_a, {}).get("type") == "hex" and self.nodes.get(_b, {}).get("type") == "ext":
                    self.nodes[_a]["iface"] = self.nodes[_b].get("band")
        _hexblk = {}
        for e in self.ext_edges:
            if self.nodes.get(e["t"], {}).get("band") == "down" and self.nodes.get(e["f"], {}).get("type") == "hex":
                _hexblk[e["f"]] = e["t"]
        def _is_bottom(bid):
            for h, bb in _hexblk.items():
                if bb == bid:
                    return _lane_i.get(self.nodes.get(h, {}).get("lane"), 0) >= len(self.lanes) / 2.0
            return False
        # 下游三链纵向排列（业务评审 2026-11-18 第 5 条）：同一列左对齐、行距 96、
        # 六边形与其右侧块同水平中心线；不再横向平铺拉开
        _corr = max([b2["x"] + b2["w"] for k2, b2 in self.pos.items()] + [self._lastcol_r]) + 70.0
        _topd, _botd = list(self.downs), []
        # 下游场景六边形与其语义对应的结束节点「左对齐」（业务评审 2026-12-10 定）：
        # 场景名 = 结束节点 label 括号内文字，二者左边同一条竖线。找不到对应结束节点时
        # 退回 _corr（原横向平铺），由 A51 报红兜底。
        _end_l = {}
        for _k, _v in self.nodes.items():
            if _v.get("type") == "term":
                _m = re.match(r"结束[（(](.+)[）)]", _v.get("label", ""))
                if _m and _k in self.pos:
                    _end_l[_m.group(1)] = self.pos[_k]["x"]
        # 先落六边形（左对齐各自结束节点），再据此定「块单列 x」：
        # 块列 x = 最右六边形右缘 + 净空，保证块与最右六边形不重叠且全列对齐（A38）。
        # 若把块 x 定为「各自六边形右缘 + 60」，多个下游的结束节点左缘不同会拉散块列。
        _hex_r = []
        for h, bid in _hexblk.items():
            _hx = _end_l.get(self.nodes[h].get("label", ""), _corr)
            self.pos[h] = dict(x=_hx, y=0, w=HEXW, h=HEXH)
            _hex_r.append(_hx + HEXW)
            self.nodes[h]["band"] = "down"
        _blk_x = (max(_hex_r) + 60.0) if _hex_r else (_corr + HEXW + 130.0)
        for i2, n in enumerate(self.downs):
            self.pos[n["id"]] = dict(x=_blk_x, y=20 + i2 * 96, w=DOWN_W, h=DOWN_H)
        for h, bid in _hexblk.items():
            self.bp = self.pos[bid]
            self.pos[h]["y"] = self.bp["y"] + (self.bp["h"] - HEXH) / 2.0

        self.ncols = max(self.layer.values()) + 1
        _dright = (max([self.pos[n["id"]]["x"] + DOWN_W for n in self.downs] + [0]) + PAD_R)
        self.W = max(X0 + (self.ncols - 1) * PITCH + COLW + PAD_R, _dright)
        self.H = LANE_Y0 + len(self.lanes) * LANE_H + (DOWN_H + 90 if _botd else 70)
        for n in (self.ups + self.downs):                     # 接口块随文字行数增高
            f = font(12)
            need = len(wrap_px(n["label"], f, n["w"] if "w" in n else UP_W - 12)) * 15 + 16
            self.pos[n["id"]]["h"] = max(self.pos[n["id"]]["h"], need)



    def stage_recenter(self):
        """接口块增高后重新对中。"""
        # 9) 接口块增高后重新对中：六边形与所属块同水平中心线，开始与上游六边形同竖直中心线
        #    不重算就会出现"块长高了、六边形还停在旧高度"的错位（业务评审 2026-11-18 第 2 条）
        _pairs = []
        for e in self.ext_edges:                        # 上游是 块→六边形，下游是 六边形→块，两个方向都要对中
            if self.nodes.get(e["f"], {}).get("type") == "hex" and self.nodes.get(e["t"], {}).get("type") == "ext":
                _pairs.append((e["f"], e["t"]))
            elif self.nodes.get(e["t"], {}).get("type") == "hex" and self.nodes.get(e["f"], {}).get("type") == "ext":
                _pairs.append((e["t"], e["f"]))
        for h, b in _pairs:
            if h not in self.pos or b not in self.pos:
                continue
            self.bp, hp = self.pos[b], self.pos[h]
            hp["y"] = self.bp["y"] + (self.bp["h"] - hp["h"]) / 2.0
            if self.nodes[b].get("band") == "up":
                hp["x"] = self.bp["x"] + self.bp["w"] + 30.0
                if "S" in self.pos:
                    self.pos["S"]["x"] = hp["x"] + (hp["w"] - self.pos["S"]["w"]) / 2.0
            else:
                # 下游：块左缘保持 stage_down_bands 定的单列 x（A38 同列），
                # 六边形左对齐各自结束节点（A51），只重算六边形竖直中心线，不动块 x——
                # 否则多个下游各自的结束节点左缘不同，会把块 x 拉散、破坏同列。
                pass


    def stage_align_special(self):
        """REQ-66（2026-12-17 用户飞书实测）两条对齐：
        ① 上游触发六边形（band=up，目标是活动）→ 右缘对齐目标的「流入活动」（前驱 act）右缘；
        ② 汇合符（and）唯一流出的目标活动若没有其它流入 → 汇合符与该活动同一水平中心线（居中）。
        """
        for nid, n in self.nodes.items():
            if n.get("type") == "hex" and n.get("band") == "up" and nid in self.pos:
                tg = [e["t"] for e in self.edges if e["f"] == nid and e["t"] in self.pos
                      and self.nodes.get(e["t"], {}).get("type") == "act"]
                if not tg:
                    continue
                t0 = tg[0]
                preds = [e["f"] for e in self.edges if e["t"] == t0 and e["f"] in self.pos
                         and self.nodes.get(e["f"], {}).get("type") == "act"]
                if preds:
                    hb, pb = self.pos[nid], self.pos[preds[0]]
                    hb["x"] = pb["x"] + pb["w"] - hb["w"]      # 右缘对齐流入活动
            if n.get("type") in ("and", "gate") and nid in self.pos:
                outs = [e["t"] for e in self.edges if e["f"] == nid and e["t"] in self.pos
                        and self.nodes.get(e["t"], {}).get("type") == "act"]
                if len(outs) != 1:
                    continue
                t0 = outs[0]
                ins = [e["f"] for e in self.edges if e["t"] == t0 and e["f"] in self.pos]
                if len(ins) != 1:                              # 目标还有其它流入 → 不适用
                    continue
                gb, tb = self.pos[nid], self.pos[t0]
                gb["x"] = tb["x"] + (tb["w"] - gb["w"]) / 2.0  # 与目标同中心线



    def run(self):
        """按阶段顺序推进；返回与旧 layout() 相同的 8 元组。"""
        self.stage_prep()
        self.stage_split_evt()
        self.stage_gate_sem()
        self.stage_down_scene()
        self.stage_layers()
        self.stage_branch_cols()
        self.stage_exit_col()
        self.stage_loops()
        self.stage_jump_gate()
        self.stage_coords()
        self.stage_hex_conflict()
        self.stage_hex_3level()
        self.stage_hex_samecol()
        self.stage_jump_circles()
        self.stage_iface()
        self.stage_down_bands()
        self.stage_recenter()
        self.stage_align_special()
        geo = dict(w=self.W, h=self.H, ncols=self.ncols, lane_bottom=self.lane_bottom,
                   lanes=self.lanes, x0=X0, pitch=PITCH, colw=COLW,
                   lane_y0=LANE_Y0, lane_h=LANE_H)
        return (self.nodes, self.edges, self.loop_edges, self.froms,
                self.layer, self.pos, geo, self.ext_edges, self.groups)



def layout(spec):
    """把规格落成坐标与走线；实现分散在 Lay 的 12 个阶段方法里。"""
    return Lay(spec).run()
