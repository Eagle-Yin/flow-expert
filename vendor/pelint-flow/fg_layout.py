# -*- coding: utf-8 -*-
"""布局：把 spec 落成坐标。

核心是 Lay 类——layout() 原本是 464 行的单个函数，按阶段拆成 15 个方法，
共享量收进实例属性。数值行为与原版逐字节一致，改动只发生在结构上。"""
import json
import math
import re
import subprocess
import sys

from PIL import ImageFont

from fg_common import (
    COLH, COLW, DOWN_H, DOWN_W, EXT_FSZ, EXT_INSET, EXT_LH, HEXH, HEXW, HEXTIP,
    LANE_H, LANE_X0, LANE_Y0, MBW, PAD_R, PITCH, ROLEW, TERM_LH, UP_H, UP_W,
    UP_X, X0, wrap_px, _topo_layer, font, term_box_layout)


class Lay:
    """layout() 的共享状态：12 个阶段方法读它、改它。"""

    def __init__(self, spec):
        self.spec = spec
        self.multi_jump = False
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
        _meta = self.spec.get("meta") or {}
        self.round17 = bool(_meta.get("round17") or ((_meta.get("options") or {}).get("round17")))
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
        self._apply_layer_hints(real)

    def _apply_layer_hints(self, real):
        """Optional spec layout hint: node.min_layer pushes a node (and its
        descendants, via forward edges) to at least that column.  Nodes without
        the hint keep the exact legacy topological layout."""
        hints = {nid: int(n["min_layer"]) for nid, n in self.nodes.items()
                 if isinstance(n.get("min_layer"), (int, float)) and not isinstance(n.get("min_layer"), bool)}
        if not hints:
            return
        for nid, h in hints.items():
            if nid in self.layer:
                self.layer[nid] = max(self.layer[nid], h)
        changed = True
        for _ in range(len(self.nodes) + 1):
            if not changed:
                break
            changed = False
            for e in real:
                if e.get("loop"):
                    continue
                f, t = e["f"], e["t"]
                if f in self.layer and t in self.layer and t in self.nodes and self.layer[t] < self.layer[f] + 1:
                    self.layer[t] = self.layer[f] + 1
                    changed = True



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
            real = [e for e in self.edges if not e.get("loop")] + self.ghost_edges
            self._apply_layer_hints(real)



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
        """loop 边转 TO 连接符（支持同一活动多跳入/多跳出，E-ALT-4）。

        每条 loop 边仍是一条独立的 (来源活动 -> 目标活动) 跳转对，各得一个
        唯一 TO 圆。目标只有一条跳入时沿用旧 id ``TO_<目标>``（旧样例逐字节兼容）；
        同一目标有多条跳入时用 ``TO_<目标>_<来源活动>``，由 stage_jump_gate 做配对校验。"""
        # 2) loop 边 -> TO 连接符（源事件右侧一列，同泳道）
        self.loop_edges = [e for e in self.edges if e.get("loop")]
        _in_count = {}
        _out_count = {}
        for e in self.loop_edges:
            _in_count[e["t"]] = _in_count.get(e["t"], 0) + 1
            _sa0 = e.get("from_act") or e["f"]
            _out_count[_sa0] = _out_count.get(_sa0, 0) + 1
        # E-ALT-4 特性开关：只有出现「同活动多跳转」才启用新布局/多跳入圆排布；
        # 旧样例与单跳转图（含 13 活动 rework_loop）走旧几何，输出逐字节不变。
        self.multi_jump = (any(v > 1 for v in _in_count.values())
                           or any(v > 1 for v in _out_count.values()))
        _used_to = set()
        for e in self.loop_edges:
            _sa = e.get("from_act") or e["f"]
            if _in_count.get(e["t"], 0) == 1:
                to_id = "TO_" + e["t"]
            else:
                _base = "TO_%s_%s" % (e["t"], _sa)
                to_id = _base
                _k = 2
                while to_id in _used_to:
                    to_id = "%s_%d" % (_base, _k)
                    _k += 1
            _used_to.add(to_id)
            self.nodes[to_id] = {"id": to_id, "type": "to", "lane": self.nodes[e["f"]]["lane"],
                            "label": e["t"], "owner": _sa, "target": e["t"],
                            "src_hex": e["f"]}
            self.layer[to_id] = self.layer[e["f"]] + 1
            e["to_id"] = to_id



    def stage_jump_gate(self):
        """跳转结构 fail-closed（E-ALT-4 多跳转语义）。

        旧语义把跳转绑定为活动级 1 出 1 入双射；flow2 忠实图里 003 有 3 个退回
        来源（004/005/006）、008 有 2 个退回出口（007/005）。新语义：每条 loop 边
        是一条独立的 (来源活动 -> 目标活动) 跳转对；
          · 允许同一活动多个**不同目标**的跳出，或同一目标多个**不同来源**的跳入；
          · 每条边必须来源/目标都是活动、来源分支是真实场景六边形、owner 是来源
            分支的直接前驱活动、方向确实向后、且 (owner,target) 不重复；
          · 跳转圆与配对完整性由审计 A07/A11/A21/A23-A27 继续校验（缺 FROM/TO、
            错挂、重复、线段异常仍红）。
        旧样例（每活动最多一出一入）生成的 id/坐标与旧版完全一致。"""
        _pairs = set()
        for e in self.loop_edges:
            sa = e.get("from_act") or e["f"]
            t = e["t"]
            src = e["f"]
            if t not in self.nodes or self.nodes[t].get("type") != "act":
                raise SystemExit("JUMP_TARGET_INVALID: loop %s->%s target is not an activity" % (src, t))
            if sa not in self.nodes or self.nodes[sa].get("type") != "act":
                raise SystemExit("JUMP_OWNER_INVALID: loop %s->%s owner %s is not an activity" % (src, t, sa))
            if src not in self.nodes or self.nodes[src].get("type") != "hex":
                raise SystemExit("JUMP_SOURCE_INVALID: loop %s->%s source is not a branch hex" % (src, t))
            if sa == t:
                raise SystemExit("SELF_JUMP: activity %s cannot jump to itself" % sa)
            if self.layer.get(src, 0) <= self.layer.get(t, 0):
                raise SystemExit("JUMP_NOT_BACKWARD: %s->%s (%s -> %s) is not a backward jump" % (src, t, sa, t))
            _preds = [ed["f"] for ed in self.edges if ed.get("t") == src and not ed.get("loop")]
            if sa not in _preds:
                raise SystemExit("JUMP_OWNER_MISMATCH: loop %s->%s owner %s is not a source of %s" % (src, t, sa, src))
            if (sa, t) in _pairs:
                raise SystemExit("DUP_JUMP_PAIR: activity %s has 2 jump-outs to %s" % (sa, t))
            _pairs.add((sa, t))
        if len(set(e.get("to_id") for e in self.loop_edges)) != len(self.loop_edges):
            raise SystemExit("DUP_TO_ID")

        self.froms = {}
        for e in self.loop_edges:
            self.froms.setdefault(e["t"], []).append(e.get("from_act") or e["f"])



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
                # 终止胶囊是圆头体育场形：按真实内接几何计算可容纳的宽高，
                # 保持原列中心线；单行仍为 124×56，多行增高且不牺牲字号。
                _box = term_box_layout(str(n.get("label", "")))
                self.pos[nid] = dict(x=cx + (COLW - _box["w"]) / 2.0,
                                     y=cy - _box["h"] / 2.0,
                                     w=_box["w"], h=_box["h"])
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
        # E-ALT-4：只有「同一来源活动 + 同一目标活动」的多分支六边形才需要绕目标中心线
        # 上下并置；不同来源流向同一活动（flow2 中 005→EVT_E13→007 与 006→EVT_E17→007）
        # 各自与目标活动同中心线（A39），不再被当成兄弟叠放。
        _grp = {}
        for nid, t0 in self._fwd.items():
            if t0:
                if self.multi_jump:
                    _srcs = tuple(sorted(p0 for p0 in (self.preds.get(nid) or []) if p0 in self.pos))
                    _grp.setdefault((_srcs, t0), []).append(nid)
                else:
                    _grp.setdefault(t0, []).append(nid)
        for (lg, ln), ids in self.hg.items():
            for nid in ids:
                cx = X0 + lg * PITCH
                cy = LANE_Y0 + self.li[ln] * LANE_H + LANE_H / 2.0
                t0 = self._fwd.get(nid)
                if t0:
                    base = self.pos[t0]["y"] + self.pos[t0]["h"] / 2.0
                    if self.multi_jump:
                        _srcs = tuple(sorted(p0 for p0 in (self.preds.get(nid) or []) if p0 in self.pos))
                        sib = _grp.get((_srcs, t0), [nid])
                    else:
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



    def stage_hex_target_row_align(self):
        """Place off-row forward event hexes on their target activity row.

        A39/A42 allow a hex on its target activity row or its source activity
        row. Earlier spacing stages may distribute incoming events +/- half a
        lane around the target; repair only those non-compliant hexes and only
        when the candidate row is free of real boxes. Already-compliant legacy
        layouts remain untouched.
        """
        def cy(b):
            return b["y"] + b["h"] / 2.0

        def free(hid, bx, by, bw, bh):
            for other, b in self.pos.items():
                if other == hid:
                    continue
                if self.nodes.get(other, {}).get("type") in ("to", "from", "ext"):
                    continue
                if (bx < b["x"] + b["w"] + 2.0 and b["x"] < bx + bw + 2.0
                        and by < b["y"] + b["h"] + 2.0 and b["y"] < by + bh + 2.0):
                    return False
            return True

        for hid in sorted(k for k, v in self.nodes.items()
                          if v.get("type") == "hex" and not v.get("iface")
                          and not v.get("band") and not v.get("start_branch_event")
                          and k in self.pos):
            hb = self.pos[hid]
            outs = [e["t"] for e in self.edges
                    if e["f"] == hid and not e.get("loop") and e["t"] in self.pos
                    and self.nodes.get(e["t"], {}).get("type") in ("act", "and")
                    and self.pos[e["t"]]["x"] > hb["x"]]
            if len(outs) != 1:
                continue
            target = outs[0]
            srcs = [e["f"] for e in self.edges
                    if e["t"] == hid and not e.get("loop") and e["f"] in self.pos
                    and self.nodes.get(e["f"], {}).get("type") == "act"]
            cur = cy(hb)
            if abs(cur - cy(self.pos[target])) <= 1.0:
                continue
            if any(abs(cur - cy(self.pos[s])) <= 1.0 for s in srcs):
                continue
            candidates = [cy(self.pos[target])] + [cy(self.pos[s]) for s in srcs]
            for yc in candidates:
                ny = yc - hb["h"] / 2.0
                if free(hid, hb["x"], ny, hb["w"], hb["h"]):
                    hb["y"] = ny
                    break

    def stage_loop_hex_place(self):
        """E-ALT-4（仅 multi_jump）：仅承载 loop 返回分支的六边形（无前向目标）
        优先落到其跳转目标活动所在行（与目标同中心线）；若该行被同源兄弟/其它
        节点占用，取最近的空闲纵向位置。旧样例/单跳转图不走此阶段。"""
        _loop_only = []
        for nid, n in self.nodes.items():
            if n.get("type") != "hex" or n.get("iface") or nid not in self.pos:
                continue
            outs = [e for e in self.edges if e["f"] == nid]
            if outs and all(e.get("loop") for e in outs):
                _loop_only.append(nid)
        if not _loop_only:
            return
        if not self.multi_jump:
            _term_conflict = False
            for hid in _loop_only:
                hb = self.pos[hid]
                for tid, tn in self.nodes.items():
                    if tn.get("type") != "term" or tn.get("band") or tid not in self.pos:
                        continue
                    tb = self.pos[tid]
                    if (tb["x"] < hb["x"] + hb["w"] - 0.5 and hb["x"] < tb["x"] + tb["w"] - 0.5
                            and tb["y"] < hb["y"] + hb["h"] - 0.5 and hb["y"] < tb["y"] + tb["h"] - 0.5):
                        _term_conflict = True
                        break
                if _term_conflict:
                    break
            if not _term_conflict:
                return
            # Preserve the pre-relocation collision so jump-circle sizing still
            # reserves enough room for the terminal label.
            self._loop_hex_term_conflict = True

        def _cy(b):
            return b["y"] + b["h"] / 2.0

        def _free(nid, x, yc):
            bx, by, bw, bh = x, yc - HEXH / 2.0, HEXW, HEXH
            for other, b in self.pos.items():
                if other == nid:
                    continue
                if self.nodes.get(other, {}).get("type") in ("to", "from", "ext"):
                    continue
                if (bx < b["x"] + b["w"] + 2.0 and b["x"] < bx + bw + 2.0
                        and by < b["y"] + b["h"] + 2.0 and b["y"] < by + bh + 2.0):
                    return False
            return True

        top = LANE_Y0 + HEXH / 2.0
        bot = LANE_Y0 + len(self.lanes) * LANE_H - HEXH / 2.0

        def _col(nid):
            return int(round((self.pos[nid]["x"] - X0) / float(PITCH)))

        # 若来源活动右侧一列存在被更左列来源长途指向的节点，则本列走线带通道要留给
        # 那些长途线的下降段：loop 六边形不能拉出长竖线占满通道，改为同泳道上下让位。
        def _unsafe_band(src_act):
            k = _col(src_act)
            for u, b in self.pos.items():
                if self.nodes.get(u, {}).get("type") not in ("term", "act"):
                    continue
                if _col(u) != k + 1:
                    continue
                for ed in self.edges:
                    if ed.get("loop") or ed.get("t") != u:
                        continue
                    f = ed.get("f")
                    if f in self.pos and self.nodes.get(f, {}).get("type") == "act" and _col(f) < k:
                        return True
            return False

        for hid in _loop_only:
            e = next(e for e in self.edges if e["f"] == hid and e.get("loop"))
            tgt = e["t"]
            x = self.pos[hid]["x"]
            cur_c = _cy(self.pos[hid])
            tcy = _cy(self.pos[tgt]) if tgt in self.pos else None
            preds = [p0 for p0 in (self.preds.get(hid) or [])
                     if p0 in self.pos and self.nodes.get(p0, {}).get("type") == "act"]
            scy = _cy(self.pos[preds[0]]) if preds else None
            _src_act = preds[0] if preds else None
            if _src_act is not None and _unsafe_band(_src_act):
                # 与同泳道终止节点上下让位：终止节点靠泳道上沿、loop 六边形贴下沿。
                _term = None
                bx0 = x
                by0 = cur_c - HEXH / 2.0
                for other, b in self.pos.items():
                    if self.nodes.get(other, {}).get("type") != "term":
                        continue
                    if (bx0 < b["x"] + b["w"] + 2.0 and b["x"] < bx0 + HEXW + 2.0
                            and by0 < b["y"] + b["h"] + 2.0 and b["y"] < by0 + HEXH + 2.0):
                        _term = other
                        break
                if _term is not None:
                    _ln = self.nodes[_term]["lane"]
                    _lt = LANE_Y0 + self.li[_ln] * LANE_H
                    _lb = _lt + LANE_H
                    _ht = self.pos[_term]["h"]
                    _ty = _lt + 4.0
                    _hy = _lb - 4.0 - HEXH
                    if _hy - (_ty + _ht) < 4.0:
                        # 放不下：退回最近的空闲纵向位置
                        pass
                    else:
                        self.pos[_term]["y"] = _ty
                        self.pos[hid]["y"] = _hy
                        continue
            # 已经落在目标行/来源行且不压任何节点 -> 保持原位（确定性、最小改动）
            if ((tcy is not None and abs(cur_c - tcy) <= 1.0)
                    or (scy is not None and abs(cur_c - scy) <= 1.0)):
                if _free(hid, x, cur_c):
                    continue
            picked = None
            for yc in (tcy, scy):
                if yc is not None and _free(hid, x, yc):
                    picked = yc
                    break
            if picked is None:
                best = None
                yy = top
                while yy <= bot + 1e-6:
                    if _free(hid, x, yy):
                        ref = tcy if tcy is not None else cur_c
                        score = (round(abs(yy - ref), 3),
                                 round(abs(yy - scy), 3) if scy is not None else 0.0, round(yy, 3))
                        if best is None or score < best[0]:
                            best = (score, yy)
                    yy += 2.0
                picked = best[1] if best is not None else cur_c
            self.pos[hid]["y"] = picked - HEXH / 2.0

    def stage_term_clear(self):
        """E-ALT-4：终止节点与同列/同泳道的六边形（或其它的节点）重叠时，
        把终止节点右移到下一个无重叠的列（来源活动→终止改走长途绕行，不穿框）；
        场景事件六边形保持原位，旧样例无重叠时完全不动。"""
        if not self.multi_jump:
            return
        _terms = [nid for nid, n in self.nodes.items()
                  if n.get("type") == "term" and nid in self.pos and not n.get("band")]

        def _overlap(a, b):
            return (a["x"] < b["x"] + b["w"] - 0.5 and b["x"] < a["x"] + a["w"] - 0.5
                    and a["y"] < b["y"] + b["h"] - 0.5 and b["y"] < a["y"] + a["h"] - 0.5)

        for nid in _terms:
            for _ in range(16):
                hit = False
                for other, b in self.pos.items():
                    if other == nid or other.startswith(nid + "_"):
                        continue
                    if self.nodes.get(other, {}).get("type") in ("to", "from"):
                        continue          # 跳转圆在 stage_jump_circles 才最终落位
                    if _overlap(self.pos[nid], b):
                        hit = True
                        break
                if not hit:
                    break
                self.pos[nid]["x"] += PITCH
                self.pos[nid]["y"] = self.pos[nid]["y"]
                if nid in self.layer:
                    self.layer[nid] += 1

    def stage_jump_circles(self):
        """跳出圆贴来源六边形右缘；跳入圆贴目标活动左缘（多来源时纵向排布）。"""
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

        _has_terminate_conflict = bool(getattr(self, "_loop_hex_term_conflict", False))
        for _tid, _tn in self.nodes.items():
            if _tn.get("type") == "term" and str(_tn.get("label", "")).startswith("终止") and _tid in self.pos:
                _tb = self.pos[_tid]
                for _hid, _hn in self.nodes.items():
                    if _hn.get("type") == "hex" and _hid in self.pos:
                        _hb = self.pos[_hid]
                        if (_tb["x"] < _hb["x"] + _hb["w"] - 0.5 and _hb["x"] < _tb["x"] + _tb["w"] - 0.5
                                and _tb["y"] < _hb["y"] + _hb["h"] - 0.5 and _hb["y"] < _tb["y"] + _tb["h"] - 0.5):
                            _has_terminate_conflict = True
                            break
                if _has_terminate_conflict:
                    break
        for nid, aa in self.froms.items():
            a = self.pos[nid]
            n = len(aa)
            if n == 1:
                if self.multi_jump:
                    _d = 46.0
                    _gap = 0.0
                    _y0 = a["y"] + a["h"] - _d + 13.0
                else:
                    _d = 48 if _has_terminate_conflict else 46  # 终止块与hex冲突时才扩大单跳标注
                    _gap = 0
                    _y0 = a["y"] + a["h"] - _d + 10
            else:
                # R34 (user port principle): 跳入圆是挂活动左缘的标注，必须让出
                # 正常流入活动本体的中心线入口；多来源时全部排布在中心线以下、
                # 活动高度内（A26 圆心仍落在活动高度内），净距保持 6–16px。
                _cy = a["y"] + a["h"] / 2.0
                if any(n.get("start_branch_event") for n in self.nodes.values()):
                    _gap = 2.0
                    _d = 24.0
                    _step = _d + _gap
                    _k = -1  # all circles below centerline
                else:
                    # legacy fixtures keep historical centered multi-jump layout
                    _gap = 2.0
                    _d = min(46.0, (a["h"] - 8.0 - (n - 1) * _gap) / float(n))
                    _d = max(12.0, _d)
                    _step = _d + _gap
                    _k = (n - 1) // 2
            for i, act in enumerate(aa):
                d = _d
                if n == 1:
                    y = _y0
                elif any(n2.get("start_branch_event") for n2 in self.nodes.values()):
                    y = _cy + 6.0 + (i - _k - 1) * _step
                else:
                    y = _cy + (i - _k) * _step - _d / 2.0
                _gx = 6.0 if n > 1 else 10
                self.pos["FROM_%s_%d" % (nid, i)] = dict(x=a["x"] - d - _gx, y=y, w=d, h=d)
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
        _hex_targets = {}
        for e in self.ext_edges:
            if self.nodes.get(e["t"], {}).get("band") == "down" and self.nodes.get(e["f"], {}).get("type") == "hex":
                _hex_targets.setdefault(e["f"], []).append(e["t"])
        _hexblk = {h0: ts[-1] for h0, ts in _hex_targets.items()}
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
        _plain_ends = [(k2, v2) for k2, v2 in self.nodes.items()
                       if v2.get("type") == "term"
                       and (re.match(r"^结束[（(].+[）)]", str(v2.get("label", "")))
                            or str(v2.get("label", "")) == "结束")]
        for h, bid in _hexblk.items():
            if self.nodes.get(h, {}).get("shared_fanout"):
                # A shared event hex shows the shared event text; its A51
                # left-alignment anchor is the semantic normal end node of its
                # source activity (falling back to the diagram's end nodes).
                _srcs = [e0["f"] for e0 in self.edges if e0.get("t") == h and not e0.get("loop")]
                _cand = [self.pos[k2]["x"] for k2, v2 in _plain_ends if k2 in self.pos
                         and any(e0.get("f") in _srcs and e0.get("t") == k2 and not e0.get("loop")
                                 for e0 in self.edges)]
                if not _cand:
                    _cand = [self.pos[k2]["x"] for k2, v2 in _plain_ends if k2 in self.pos]
                _hx = min(_cand) if _cand else _corr
            else:
                _hx = _end_l.get(self.nodes[h].get("label", ""), _corr)
            self.pos[h] = dict(x=_hx, y=0, w=HEXW, h=HEXH)
            _hex_r.append(_hx + HEXW)
            self.nodes[h]["band"] = "down"
        _blk_x = (max(_hex_r) + 60.0) if _hex_r else (_corr + HEXW + 130.0)
        _down_geom = None
        if any(n.get("shared_fanout") for n in self.nodes.values()) and self.downs:
            # Shared-event fanout may have N parallel downstream blocks.  They
            # stay one left-aligned column with a uniform row pitch (A38) while
            # being compacted just enough to keep every interface block above
            # the swimlane band top (A20) with text height preserved (A10).
            _f12 = font(EXT_FSZ)
            # Readable type makes a long external flow/event label wrap to many
            # lines inside the old 186px column, which cannot stack four times
            # above the lanes.  Size the shared column to its actual measured
            # text instead of shrinking the font or spilling below the lanes.
            _text_px = max([_f12.getlength(line) for n in self.downs
                            for line in str(n.get("label", "")).split("\n")] or [0.0])
            _blk_w = max(float(DOWN_W), float(2 * int(math.ceil((_text_px + EXT_INSET) / 2.0))))
            _needs = []
            for n in self.downs:
                _lines = wrap_px(n.get("label", ""), _f12, _blk_w - EXT_INSET)
                _needs.append(len(_lines) * EXT_LH + 16.0)
            _need_max = max(_needs) if _needs else 60.0
            _N = len(self.downs)
            _top = 10.0
            _bottom = LANE_Y0 - 2.0
            # 4px still separates adjacent box borders while allowing a full
            # readable 24px/29px text stack for four parallel blocks before
            # the swimlane top. Text height is never reduced to make them fit.
            _gap_min = 4.0
            _h = max(_need_max, 60.0)
            if _N * _h + (_N - 1) * _gap_min > _bottom - _top:
                _h = (_bottom - _top - (_N - 1) * _gap_min) / float(_N)
            _h = max(_h, _need_max)
            _gap = _gap_min
            if _N > 1:
                _avail = (_bottom - _top) - _N * _h
                _gap = max(_gap_min, min(24.0, float(int(_avail / float(_N - 1)))))
            _down_geom = (_top, _h, _gap)
        for i2, n in enumerate(self.downs):
            if _down_geom is not None:
                _y = round(_down_geom[0] + i2 * (_down_geom[1] + _down_geom[2]), 2)
                self.pos[n["id"]] = dict(x=_blk_x, y=_y, w=_blk_w, h=round(_down_geom[1], 2))
            else:
                self.pos[n["id"]] = dict(x=_blk_x, y=20 + i2 * 96, w=DOWN_W, h=DOWN_H)
        for h, ts in _hex_targets.items():
            if self.nodes.get(h, {}).get("shared_fanout"):
                # Shared event fanout: one event hex synchronously feeds N parallel
                # downstream blocks; center the hex on the vertical span of its group
                # (the blocks themselves share one column with uniform row pitch).
                tps = [self.pos[t] for t in ts if t in self.pos]
                if tps:
                    cy = (min(p["y"] for p in tps) + max(p["y"] + p["h"] for p in tps)) / 2.0
                    self.pos[h]["y"] = cy - HEXH / 2.0
                continue
            bid = _hexblk.get(h)
            if bid is None or bid not in self.pos or h not in self.pos:
                continue
            self.bp = self.pos[bid]
            self.pos[h]["y"] = self.bp["y"] + (self.bp["h"] - HEXH) / 2.0

        self.ncols = max(self.layer.values()) + 1
        _dright = (max([self.pos[n["id"]]["x"] + self.pos[n["id"]]["w"] for n in self.downs] + [0]) + PAD_R)
        self.W = max(X0 + (self.ncols - 1) * PITCH + COLW + PAD_R, _dright)
        self.H = LANE_Y0 + len(self.lanes) * LANE_H + (DOWN_H + 90 if _botd else 70)
        for n in (self.ups + self.downs):                     # 接口块随文字行数增高
            f = font(EXT_FSZ)
            need = len(wrap_px(n["label"], f, self.pos[n["id"]]["w"] - EXT_INSET)) * EXT_LH + 16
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
            if self.nodes.get(h, {}).get("shared_fanout"):
                tps = [self.pos[e["t"]] for e in self.ext_edges
                       if e.get("f") == h and e.get("t") in self.pos]
                if tps:
                    cy = (min(p["y"] for p in tps) + max(p["y"] + p["h"] for p in tps)) / 2.0
                    self.pos[h]["y"] = cy - self.pos[h]["h"] / 2.0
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



    def stage_round17_layout(self):
        if not self.round17:
            return
        # R22：非带状终止节点紧跟最早来源活动下一列
        for nid, n in self.nodes.items():
            if n.get("type") != "term" or nid not in self.pos or n.get("band"):
                continue
            if nid == "S" or n.get("label") == "开始":
                continue
            preds = [e["f"] for e in self.edges if not e.get("loop") and e["t"] == nid
                     and self.nodes.get(e["f"], {}).get("type") == "act" and e["f"] in self.layer]
            if not preds:
                continue
            target_col = min(self.layer[p] for p in preds) + 1
            if self.layer.get(nid, 0) > target_col:
                self.layer[nid] = target_col
                self.pos[nid]["x"] = X0 + target_col * PITCH + (COLW - self.pos[nid]["w"]) / 2.0
        # R16/R17：流入协同组主活动的控制节点放到虚线框外、与主活动同一水平线左侧相邻
        for g in self.groups:
            members = [m for m in (g.get("members") or []) if m in self.pos]
            if not members:
                continue
            main_id = next((m for m in members if "#" not in m), None)
            if main_id is None or self.nodes.get(main_id, {}).get("type") != "act":
                continue
            main = self.pos[main_id]
            box_left = min(self.pos[m]["x"] for m in members) - 14.0
            for nid, n in self.nodes.items():
                if n.get("type") not in ("and", "gate") or nid not in self.pos:
                    continue
                outs = [e["t"] for e in self.edges if e["f"] == nid and not e.get("loop")]
                if main_id not in outs:
                    continue
                gb = self.pos[nid]
                gb["y"] = main["y"] + (main["h"] - gb["h"]) / 2.0
                gb["x"] = box_left - 10.0 - gb["w"]
                self.layer[nid] = self.layer.get(main_id, self.layer.get(nid, 0))
        # R14：上游外部流程标识与其触发事件对齐活动/标识的前一个标识右对齐
        for e in self.ext_edges:
            a, b = e.get("f"), e.get("t")
            if self.nodes.get(a, {}).get("type") == "ext" and self.nodes.get(a, {}).get("band") == "up":
                ext, h = a, b
            elif self.nodes.get(b, {}).get("type") == "ext" and self.nodes.get(b, {}).get("band") == "up":
                ext, h = b, a
            else:
                continue
            if ext not in self.pos or h not in self.pos or self.nodes.get(h, {}).get("type") != "hex":
                continue
            targets = [x["t"] for x in self.edges if not x.get("loop") and x["f"] == h
                       and self.nodes.get(x["t"], {}).get("type") == "act" and x["t"] in self.pos]
            if not targets:
                continue
            A = targets[0]
            hb = self.pos[h]
            for t0 in targets:
                preds = [x["f"] for x in self.edges if not x.get("loop") and x["t"] == t0
                         and self.nodes.get(x["f"], {}).get("type") == "act" and x["f"] in self.pos]
                hit = [p for p in preds if abs(self.pos[p]["x"] + self.pos[p]["w"] - (hb["x"] + hb["w"])) <= 1.0]
                if hit:
                    # UAT-R14：HXU 横向上对齐的是目标的前驱活动（员工本例 03），
                    # 上游外部标识应右对齐该前驱的前一个标识（本例 02），不是简单紧邻 HXU。
                    A = max(hit, key=lambda p: self.pos[p]["x"])
                    break
            ab = self.pos[A]
            cand = [x["f"] for x in self.edges if not x.get("loop") and x["t"] == A
                    and self.nodes.get(x["f"], {}).get("type") == "act" and x["f"] in self.pos
                    and self.pos[x["f"]]["x"] + self.pos[x["f"]]["w"] <= ab["x"] + 1.0]
            cand = [p for p in cand if self.pos[p]["x"] + self.pos[p]["w"] <= hb["x"] - 1.0]
            if cand:
                P = max(cand, key=lambda p: self.pos[p]["x"] + self.pos[p]["w"])
                self.pos[ext]["x"] = self.pos[P]["x"] + self.pos[P]["w"] - self.pos[ext]["w"]
            else:
                self.pos[ext]["x"] = hb["x"] - 30.0 - self.pos[ext]["w"]
        # R20：开始扇出事件分支 sibling 六边形同列（A44），放在开始右侧首列上下排布
        sids = [e["t"] for e in self.edges if not e.get("loop") and e["f"] == "S"
                and self.nodes.get(e["t"], {}).get("type") == "hex"]
        if len(sids) > 1:
            sids = sorted(set(sids), key=lambda h: (next((self.pos[e["t"]]["y"] for e in self.edges
                         if e["f"] == h and e["t"] in self.pos and self.nodes.get(e["t"], {}).get("type") == "act"), 1e9), h))
            base_x = X0 + PITCH
            for i2, h in enumerate(sids):
                if h not in self.pos:
                    continue
                if i2 == 0:
                    tgt = next((e["t"] for e in self.edges if e["f"] == h and e["t"] in self.pos
                                and self.nodes.get(e["t"], {}).get("type") == "act"), None)
                    cy = (self.pos[tgt]["y"] + self.pos[tgt]["h"] / 2.0) if tgt else (LANE_Y0 + LANE_H / 2.0)
                    self.pos[h]["y"] = cy - self.pos[h]["h"] / 2.0
                else:
                    self.pos[h]["y"] = self.pos[sids[i2 - 1]]["y"] - HEXH - 26.0
                self.pos[h]["x"] = base_x
                self.layer[h] = min(self.layer.get(h, 1), 1)
        # R21：同一目标有多个入流场景六边形时，最右（最靠近目标）的那个若与来源活动异行，
        # 可移到来源活动行（仍落在活动行，A42）——为左侧场景让出直达目标的通道，降低折角。
        tg_hex = {}
        for e in self.edges:
            if e.get("loop"):
                continue
            h, t = e.get("f"), e.get("t")
            if h in self.pos and t in self.pos and self.nodes.get(h, {}).get("type") == "hex" \
                    and not self.nodes[h].get("iface") and not self.nodes[h].get("start_split") \
                    and self.nodes.get(t, {}).get("type") == "act":
                tg_hex.setdefault(t, []).append(h)
        for t, hs in tg_hex.items():
            if len(hs) < 2:
                continue
            h = max(hs, key=lambda x: self.pos[x]["x"])
            srcs = [e["f"] for e in self.edges if not e.get("loop") and e["t"] == h
                    and self.nodes.get(e["f"], {}).get("type") == "act" and e["f"] in self.pos]
            if not srcs:
                continue
            sb = self.pos[max(srcs, key=lambda p: self.pos[p]["x"])]
            hb = self.pos[h]
            ny = sb["y"] + sb["h"] / 2.0 - hb["h"] / 2.0
            if abs((sb["y"] + sb["h"] / 2.0) - (self.pos[t]["y"] + self.pos[t]["h"] / 2.0)) <= 1.0:
                continue
            _hit = any(k2 != h and k2 != t and hb["x"] < b2["x"] + b2["w"] + 2.0
                       and b2["x"] < hb["x"] + hb["w"] + 2.0
                       and ny < b2["y"] + b2["h"] + 2.0 and b2["y"] < ny + hb["h"] + 2.0
                       for k2, b2 in self.pos.items() if self.nodes.get(k2, {}).get("type") != "ext")
            if not _hit:
                hb["y"] = ny
        # R23/R15：下游触发/调用事件与 down 外部框统一顶部单列/成对紧邻（A20/A38/A56）
        for e in self.ext_edges:
            a, b = e.get("f"), e.get("t")
            if not (self.nodes.get(a, {}).get("type") == "hex" and self.nodes.get(b, {}).get("type") == "ext"):
                continue
            if self.nodes[b].get("band") != "down" or a not in self.pos or b not in self.pos:
                continue
        # Shared-event fanout (A36) keeps the aligned column + uniform row
        # pitch + group-centred hex produced by stage_down_bands.  Exclude
        # only that group's targets/hex from the legacy 1:1 R23/R15 loop;
        # ordinary single-target downstream calls still take this path.
        _shared_targets = {
            e.get("t") for e in self.ext_edges
            if self.nodes.get(e.get("f"), {}).get("shared_fanout")
        }
        _down_ext = [
            n for n in self.downs
            if n["id"] in self.pos
            and not self.nodes[n["id"]].get("downstream")
            and n["id"] not in _shared_targets
        ]
        _down_hex = []
        for e in self.ext_edges:
            if self.nodes.get(e["f"], {}).get("type") == "hex" and self.nodes.get(e["t"], {}).get("type") == "ext" \
                    and self.nodes.get(e["t"], {}).get("band") == "down" and e["f"] in self.pos \
                    and not self.nodes.get(e["f"], {}).get("downstream") \
                    and not self.nodes.get(e["f"], {}).get("shared_fanout"):
                _down_hex.append(e["f"])
        if _down_hex:
            hx = min(self.pos[h]["x"] for h in _down_hex)
            for h in _down_hex:
                self.pos[h]["x"] = hx
            bx = hx + HEXW + 60.0
            for i2, n in enumerate(_down_ext):
                self.pos[n["id"]]["x"] = bx
                self.pos[n["id"]]["y"] = 20.0 + i2 * 96.0
                self.pos[n["id"]]["w"] = DOWN_W
            for e in self.ext_edges:
                a, b = e.get("f"), e.get("t")
                if self.nodes.get(a, {}).get("type") == "hex" and self.nodes.get(b, {}).get("type") == "ext" \
                        and self.nodes.get(b, {}).get("band") == "down" and a in self.pos and b in self.pos \
                        and not self.nodes.get(a, {}).get("shared_fanout"):
                    self.pos[a]["y"] = self.pos[b]["y"] + (self.pos[b]["h"] - self.pos[a]["h"]) / 2.0
        # R23：下游调用事件紧跟来源活动下一列；down 外部框紧邻其右侧、同中心线（就近调用）
        for e in self.ext_edges:
            a, b = e.get("f"), e.get("t")
            if self.nodes.get(a, {}).get("type") == "hex" and self.nodes.get(a, {}).get("downstream") \
                    and self.nodes.get(b, {}).get("type") == "ext" and a in self.pos and b in self.pos:
                srcs = [x["f"] for x in self.edges if not x.get("loop") and x["t"] == a
                        and self.nodes.get(x["f"], {}).get("type") == "act" and x["f"] in self.pos]
                if not srcs:
                    continue
                src = max(srcs, key=lambda p: self.pos[p]["x"])
                sb, hb, eb = self.pos[src], self.pos[a], self.pos[b]
                hb["x"] = sb["x"] + PITCH
                hb["y"] = sb["y"] + sb["h"] / 2.0 - hb["h"] / 2.0
                eb["x"] = hb["x"] + hb["w"] + 60.0
                eb["y"] = hb["y"] + hb["h"] / 2.0 - eb["h"] / 2.0
        # UAT-R20/R21：开始场景事件放到顶部带（开始上方区域），使开始→场景→003 可 2 折角直达；
        # 左侧被遮挡的同目标场景六边形也上移顶部带（如审核<5000场景→007），避免 4 折角绕行。
        _start_evt_ids = sorted(
            [nid for nid, n in self.nodes.items()
             if (n.get("start_split") or n.get("start_branch_event")) and nid in self.pos],
            # R34: far-target start branch goes on the TOP row (clean top corridor
            # out to the far activity); the near-target branch sits below and takes
            # the tight right-exit channel, so sibling routes never share verticals.
            key=lambda nid: (
                -float((self.pos.get(str(self.nodes[nid].get("branch_target") or "")) or {}).get("x", 0.0)),
                str(self.nodes[nid].get("branch_target") or self.nodes[nid].get("id") or nid),
            ),
        )
        for _idx, nid in enumerate(_start_evt_ids):
            # A44: sibling start-branch hexes share one column (vertical stack).
            self.pos[nid]["y"] = 20.0 + _idx * 110.0
            _merged_ext = any(
                self.nodes.get(e.get("f"), {}).get("type") == "ext"
                and self.nodes.get(e.get("t"), {}).get("start_branch_event")
                for e in (self.ext_edges or [])
            )
            self.pos[nid]["x"] = X0 + PITCH + (60.0 if _merged_ext else 0.0)
        # UAT-R21：有开始场景事件时，允许把开始事件放到上游触发调用事件上方，
        # 降低流向后续活动（003）的折角/距离并消除与上游→001 的交叉。
        if _start_evt_ids:
            up_hexes = [nid for nid, n in self.nodes.items()
                        if n.get("type") == "hex" and n.get("iface") == "up" and not n.get("start_branch_event") and nid in self.pos]
            if up_hexes and len(_start_evt_ids) >= 2 and any(
                    self.nodes[nid].get("start_branch_event") for nid in _start_evt_ids):
                # R34 (user final alignment principle): all trigger/scenario
                # identifiers that lead to the same activity — upstream trigger
                # hex + the start's 2 branch hexes — share ONE vertical column,
                # right-aligned; the upstream block sits left of its hex; S sits
                # above the upstream block, right-aligned with it.
                _col_x = self.pos[up_hexes[0]]["x"]
                for _idx, nid in enumerate(_start_evt_ids):
                    self.pos[nid]["x"] = _col_x
                    self.pos[nid]["y"] = 20.0 + _idx * 110.0
                for h in up_hexes:
                    self.pos[h]["x"] = _col_x
                    self.pos[h]["y"] = 240.0
                for e in self.ext_edges:
                    a, b = e.get("f"), e.get("t")
                    ext = a if self.nodes.get(a, {}).get("type") == "ext" and self.nodes.get(a, {}).get("band") == "up" else (
                        b if self.nodes.get(b, {}).get("type") == "ext" and self.nodes.get(b, {}).get("band") == "up" else None)
                    if ext and ext in self.pos:
                        # Keep the upstream block on the same horizontal centre
                        # line as its trigger hex even when a longer name wraps
                        # into more lines (A36).  For the default 56px block this
                        # still evaluates to 249.0, preserving existing layouts.
                        _hp = self.pos[up_hexes[0]]
                        self.pos[ext]["y"] = round(
                            _hp["y"] + (_hp.get("h", HEXH) - self.pos[ext].get("h", UP_H)) / 2.0, 1)
                for nid, n in self.nodes.items():
                    if n.get("type") == "term" and (nid == "S" or n.get("label") == "开始") and nid in self.pos:
                        # S above the upstream block and right-aligned with it (same right edge).
                        _exts = [self.pos[e] for e in self.pos
                                 if self.nodes.get(e, {}).get("type") == "ext"
                                 and self.nodes.get(e, {}).get("band") == "up"]
                        if _exts:
                            _ref = _exts[0]
                            self.pos[nid]["x"] = round(_ref["x"] + _ref["w"] - self.pos[nid].get("w", 124.0), 1)
                            self.pos[nid]["y"] = 29.0
        for t, tnode in self.nodes.items():
            if tnode.get("type") != "act" or t not in self.pos:
                continue
            tb = self.pos[t]
            incoming = []
            for ee in self.edges:
                if ee.get("loop") or ee.get("t") != t or ee.get("f") not in self.pos:
                    continue
                hh = ee.get("f")
                hn = self.nodes.get(hh, {})
                if hn.get("type") != "hex" or hn.get("iface") or hn.get("start_split") or hn.get("downstream"):
                    continue
                hb = self.pos[hh]
                if abs((hb["y"] + hb["h"] / 2.0) - (tb["y"] + tb["h"] / 2.0)) <= 1.0 and hb["x"] < tb["x"]:
                    incoming.append((hh, hb))
            incoming.sort(key=lambda z: z[1]["x"])
            for i, (hh, hb) in enumerate(incoming[:-1]):
                blockers = [ob for j, (_, ob) in enumerate(incoming) if j > i]
                if any(ob["x"] + ob["w"] > hb["x"] and ob["x"] < tb["x"] for ob in blockers):
                    hb["y"] = 20.0
        # R32: optional data-driven spacing anchors declared on spec nodes.
        # "even_pitch_to"/"even_pitch_from" place the element on the uniform
        # column-center pitch (same as activities 01/02/03) relative to an anchor,
        # so sibling/paired elements are evenly spaced and never squeezed together.
        for nid, n in self.nodes.items():
            if nid not in self.pos:
                continue
            p = self.pos[nid]
            gap_ref = n.get("even_gap_after_ref")
            if gap_ref and gap_ref in self.pos:
                ref = self.pos[gap_ref]
                p["x"] = round(ref["x"] + ref["w"] + float(n.get("even_gap", 130.0)), 1)
                self.W = max(self.W, int(p["x"] + p["w"] + 120))
                continue
            ref_id = n.get("even_pitch_to") or n.get("even_pitch_from")
            if not ref_id or ref_id not in self.pos:
                continue
            ref = self.pos[ref_id]
            ref_cx = ref["x"] + ref["w"] / 2.0
            if n.get("even_pitch_to"):
                p["x"] = round(ref_cx - PITCH - p["w"] / 2.0, 1)
            else:
                p["x"] = round(ref_cx + PITCH - p["w"] / 2.0, 1)
            self.W = max(self.W, int(p["x"] + p["w"] + 120))
        # R34: upstream external block merged into a start-branch trigger event:
        # keep it immediately left of that event (gap 30) and just below it, clear of S.
        for _e in self.ext_edges or []:
            _a, _b = _e.get("f"), _e.get("t")
            _na, _nb = self.nodes.get(_a, {}), self.nodes.get(_b, {})
            _ext, _hex = (None, None)
            if _na.get("type") == "ext" and _nb.get("start_branch_event"):
                _ext, _hex = _a, _b
            elif _nb.get("type") == "ext" and _na.get("start_branch_event"):
                _ext, _hex = _b, _a
            if _ext and _hex and _ext in self.pos and _hex in self.pos:
                ep, hp = self.pos[_ext], self.pos[_hex]
                ep["x"] = round(hp["x"] - ep["w"] - 30.0, 1)
                ep["y"] = round(hp["y"] + (hp["h"] - ep["h"]) / 2.0, 1)
                # keep S clear left of the upstream ext block (same centerline)
                for _sid, _sn in self.nodes.items():
                    if _sn.get("type") == "term" and (_sid == "S" or _sn.get("label") == "开始") and _sid in self.pos:
                        sp = self.pos[_sid]
                        if sp["x"] + sp["w"] > ep["x"] - 20.0:
                            sp["x"] = max(20.0, round(ep["x"] - sp["w"] - 30.0, 1))
                        sp["y"] = round(ep["y"] + (ep["h"] - sp["h"]) / 2.0, 1)
                self.W = max(self.W, int(ep["x"] + ep["w"] + 120))
        # R32 (product-level uniform spacing for ALL flows):
        # 1) downstream external block ↔ trigger hex uses the standard activity edge
        #    gap (PITCH - COLW = 130px) instead of arbitrary 30/60px;
        # 2) a convergence AND/gate feeding a single activity sits one standard
        #    center-pitch left of that activity (center-to-center = PITCH), so
        #    parallel-block → AND → next-activity gaps are equal for every flow.
        _STD_GAP = float(PITCH - COLW)
        for _e in self.ext_edges or []:
            _a, _b = _e.get("f"), _e.get("t")
            _na, _nb = self.nodes.get(_a, {}), self.nodes.get(_b, {})
            if _na.get("type") == "hex" and _nb.get("type") == "ext" and _nb.get("band") == "down" \
                    and _a in self.pos and _b in self.pos:
                # A shared event hex may feed N parallel downstream blocks.
                # Its blocks were placed in stage_down_bands as one aligned
                # column with uniform row pitch; collapsing every target onto
                # the hex centreline would overlap them (A20/A36).  The R32
                # single-target centreline rule applies only to 1:1 hex calls.
                if _na.get("shared_fanout"):
                    continue
                hp, ep = self.pos[_a], self.pos[_b]
                ep["x"] = round(hp["x"] + hp["w"] + _STD_GAP, 1)
                ep["y"] = round(hp["y"] + (hp["h"] - ep["h"]) / 2.0, 1)
                self.W = max(self.W, int(ep["x"] + ep["w"] + 120))
        for _nid, _n in self.nodes.items():
            if _n.get("type") not in ("and", "gate") or _nid not in self.pos:
                continue
            _outs = [_e.get("t") for _e in self.edges
                     if not _e.get("loop") and _e.get("f") == _nid and _e.get("t") in self.pos
                     and self.nodes.get(_e.get("t"), {}).get("type") == "act"]
            if len(_outs) != 1:
                continue
            _tp = self.pos[_outs[0]]
            _gp = self.pos[_nid]
            _nx = round(_tp["x"] + _tp["w"] / 2.0 - PITCH - _gp["w"] / 2.0, 1)
            _gp["x"] = _nx
            _gp["y"] = round(_tp["y"] + (_tp["h"] - _gp["h"]) / 2.0, 1)

    def stage_lane_localize(self):
        """R35/R34-new: 场景/事件元素就近与禁止跨泳道通用规则。

        * jump-out（流出到 TO 跳转圆）的六边形没有前向流入活动：它必须与
          来源活动同泳道、同水平中心线（同源多个则在该泳道内上下等距并置），
          从而不再跨泳道线/远离来源活动。
        """
        lane_i = {nm: i for i, nm in enumerate(self.lanes)}
        by_src: dict[str, list[str]] = {}
        for e in self.loop_edges:
            h = e.get("f")
            if h in self.pos and self.nodes.get(h, {}).get("type") == "hex":
                by_src.setdefault(str(e.get("from_act") or ""), []).append(h)
        for src, hs in by_src.items():
            sb = self.pos.get(src)
            if not sb:
                continue
            hs = sorted(set(hs))
            n = len(hs)
            cy = sb["y"] + sb["h"] / 2.0
            ends = []
            for e in self.edges:
                if e.get("loop") or e.get("f") != src:
                    continue
                t = e.get("t")
                if self.nodes.get(t, {}).get("type") == "term" and t in self.pos:
                    ends.append(t)
            lane = self.nodes.get(src, {}).get("lane")
            if ends and lane in lane_i:
                # R221 user principle: parallel elements inside one lane are evenly
                # distributed (equal top/inter/bottom spacing), never bunched to one
                # edge. If they cannot fit, shrink heights (keeping text readable)
                # before overflowing a lane line.
                top = LANE_Y0 + lane_i[lane] * LANE_H
                items = list(hs) + sorted(set(ends))
                orig = [float(self.pos[k].get("h", HEXH if k in hs else 56.0)) for k in items]
                min_gap = 4.0
                total = sum(orig)
                avail = LANE_H
                if total + (len(items) + 1) * min_gap > avail:
                    # shrink proportionally; hex floor 56, term floor min(orig,60)
                    target = avail - (len(items) + 1) * min_gap
                    # keep END/termination text height intact; compress event hexes first
                    floors = [(56.0 if k in hs else o) for k, o in zip(items, orig)]
                    scale = target / total if total else 1.0
                    newh = [max(f, o * scale) for o, f in zip(orig, floors)]
                    # if floors still overflow, share remaining space equally
                    if sum(newh) > target:
                        rem = max(0.0, target - sum(floors))
                        extra = rem / len(items) if items else 0.0
                        newh = [f + extra for f in floors]
                    orig = newh
                    total = sum(orig)
                gap = max(0.0, (avail - total) / float(len(items) + 1))
                y = top + gap
                for k, hh in zip(items, orig):
                    self.pos[k]["h"] = hh
                    self.pos[k]["y"] = y
                    y += hh + gap
            else:
                for i, h in enumerate(hs):
                    off = 0.0 if n == 1 else (i - (n - 1) / 2.0) * 90.0
                    self.pos[h]["y"] = cy + off - self.pos[h].get("h", HEXH) / 2.0
        # Align each jump-out TO circle with its jump hex (short horizontal right exit).
        for e in self.loop_edges:
            h, to = e.get("f"), e.get("to_id")
            if h in self.pos and to in self.pos:
                self.pos[to]["x"] = self.pos[h]["x"] + self.pos[h].get("w", HEXW) + 14.0
                self.pos[to]["y"] = self.pos[h]["y"] + self.pos[h].get("h", HEXH) / 2.0 - self.pos[to].get("h", 54.0) / 2.0
        # Downstream-flow call: the "暂停支付" event hex and its downstream ext
        # must sit ABOVE the swimlane diagram, above the same-source far-target
        # branch hex (e.g. the <5000 approval event), aligned on the same center x.
        for hx, hn in self.nodes.items():
            if hn.get("type") != "hex" or not hn.get("downstream") or hx not in self.pos:
                continue
            ext_t = None
            for e in self.ext_edges:
                if e.get("f") == hx and self.nodes.get(e.get("t"), {}).get("type") == "ext":
                    ext_t = e.get("t")
            if not ext_t or ext_t not in self.pos:
                continue
            srcs = [e.get("f") for e in self.edges if not e.get("loop") and e.get("t") == hx
                    and self.nodes.get(e.get("f"), {}).get("type") == "act"]
            ref = None
            best = -1.0
            for rid, rn in self.nodes.items():
                if rn.get("type") != "hex" or rid == hx or rid not in self.pos or rn.get("downstream"):
                    continue
                if not any(e.get("f") in srcs for e in self.edges if not e.get("loop") and e.get("t") == rid):
                    continue
                for e in self.edges:
                    if e.get("loop") or e.get("f") != rid:
                        continue
                    tt = self.pos.get(e.get("t"))
                    if self.nodes.get(e.get("t"), {}).get("type") == "act" and tt and tt["x"] > best:
                        best = tt["x"]; ref = rid
            if ref:
                rb = self.pos[ref]
                # R307: keep the downstream call event in the normal element
                # column (x=3740, 130px right of activity 005's right edge at
                # 3610) so left-in/right-out + equal spacing are preserved.
                # The far-target branch stays in its sibling column and close
                # to the lane band (y=240, 6px above lane top), directly below
                # the call event in the same x column.
                self.pos[hx]["x"] = rb["x"]
                self.pos[hx]["y"] = 20.0
                eb = self.pos[ext_t]
                eb["x"] = self.pos[hx]["x"] + self.pos[hx].get("w", HEXW) + 70.0
                eb["y"] = 14.0
                rb["y"] = LANE_Y0 - rb.get("h", HEXH) - 6.0
        # R308: normalise the horizontal start gap.  Upstream interface/start-
        # branch identifiers stay at the left anchor column; the whole main
        # chain is shifted left so the gap from the right edge of the upstream
        # identifiers to the first activity equals the standard element gap
        # (150px), preventing a huge leading gap compared with later links
        # (e.g. 07 inflow event -> 007).  Only applies to new-style diagrams.
        ups = [self.pos[h] for h, n in self.nodes.items()
               if h in self.pos and n.get("type") == "hex"
               and (n.get("iface") == "up" or n.get("band") == "up")]
        acts = [self.pos[h] for h, n in self.nodes.items()
                if h in self.pos and n.get("type") == "act"]
        if ups and acts:
            anchor_right = max(p["x"] + p.get("w", 170.0) for p in ups)
            first_left = min(p["x"] for p in acts)
            gap = first_left - anchor_right
            target = 150.0
            if gap > target:
                shift = round(gap - target, 1)
                for p in self.pos.values():
                    if p["x"] > anchor_right + 0.01:
                        p["x"] = round(p["x"] - shift, 1)
                self.W = int(max(p["x"] + p.get("w", 0) for p in self.pos.values()) + 120)

    def stage_top_band_close_align(self):
        """R309 (legacy/employee flow): 开始标识、上游触发流程及其触发场景、
        下游触发场景与流程块 are all top-row interface identifiers.  Per
        "element proximity" they must sit close to the upper edge of the
        swimlane band and share one horizontal centre line (left-right aligned).
        Applies to old-style models (no start_branch_event), leaving the
        already-solved new-style expense layout untouched.
        """
        if any(n.get("shared_fanout") for n in self.nodes.values()):
            # Shared-event fanout diagrams keep the upstream block/hex/start
            # stack and the downstream column produced by the stages above;
            # flattening every band node onto one top row would collapse the
            # parallel downstream blocks onto each other.
            return
        ids = []
        for nid, n in self.nodes.items():
            if nid not in self.pos:
                continue
            is_start = n.get("type") == "term" and str(n.get("label", "")).startswith("开始")
            is_band = n.get("band") in ("up", "down") and n.get("type") in ("ext", "hex")
            if is_start or is_band:
                ids.append(nid)
        if not ids:
            return
        max_h = max(float(self.pos[k].get("h", 56.0)) for k in ids)
        center_y = LANE_Y0 - 6.0 - max_h / 2.0
        for k in ids:
            p = self.pos[k]
            p["y"] = round(center_y - float(p.get("h", 56.0)) / 2.0, 1)

    def stage_collapse_simple_events(self):
        """R307 user rule: forbidden scene/event bubbles between two consecutive
        one-to-one activities.  Only a source that fans out to MORE THAN ONE
        activity (including loop/exception targets) may keep an event bubble
        after it.  For a simple A -> event -> B chain where A's only reachable
        activity target is B, wire A -> B directly and remove the bubble.
        """
        changed = True
        while changed:
            changed = False
            for hid, hn in list(self.nodes.items()):
                if hn.get("type") != "hex":
                    continue
                if any(hn.get(k) for k in ("iface", "downstream", "start", "start_branch_event")):
                    continue
                ins = [e for e in self.edges if not e.get("loop") and e.get("t") == hid]
                outs = [e for e in self.edges if not e.get("loop") and e.get("f") == hid]
                if len(ins) != 1 or len(outs) != 1:
                    continue
                a, b = ins[0].get("f"), outs[0].get("t")
                if self.nodes.get(a, {}).get("type") != "act" or self.nodes.get(b, {}).get("type") != "act" or a == b:
                    continue
                succ = set()
                for e in self.edges:
                    if e.get("f") != a:
                        continue
                    t = e.get("t")
                    tn = self.nodes.get(t, {})
                    if tn.get("type") == "act":
                        succ.add(t)
                    elif tn.get("type") == "hex":
                        for e2 in self.edges:
                            if e2.get("f") == t and self.nodes.get(e2.get("t"), {}).get("type") == "act":
                                succ.add(e2.get("t"))
                if len(succ) == 1 and b in succ:
                    self.edges = [e for e in self.edges if e.get("f") != hid and e.get("t") != hid]
                    self.nodes.pop(hid, None)
                    self.edges.append({"f": a, "t": b})
                    changed = True
                    break

    def stage_uniform_layout_norms(self):
        """2026-12-23 17:13 user feedback: fixed horizontal spacing = half an
        activity box width (COLW/2 = 95px) between adjacent element columns.

        Round17 (all formal product diagrams) uses width-aware packed columns;
        legacy/non-round17 diagnostics keep the pre-existing pitch-grid path so
        their historical expectations stay untouched.

        Column model (generic, no flow names / activity ids / coordinates):
          * group column-defining elements by horizontal interval overlap on the
            existing layout: act, evt, hex (incl. interface hexes), term, AND/gate,
            downstream ext; annotations (FROM/TO/doc) and band-up external blocks
            are anchored to their activity/hex and excluded from column widths;
          * each column's width is the max width of its members
            (act 190, hex 170, gate 56, term 124, ext 186, ...);
          * place columns left to right with a constant outer-edge gap of
            COLW/2 = 95px; the start term keeps its right edge on the role-column
            right edge (N-LAYOUT-01), so the first flow column starts 95px right
            of the role column;
          * inside a column: activities/events/terms/exts/gates are left-aligned
            to the column, upstream interface hexes right-align to the column
            right edge (A52), band-down hexes left-align with their end term
            (A51); upstream external blocks keep the existing A55 anchor relation
            (right-aligned to the previous activity, or <=60px left of its hex);
            TO/FROM/doc badges keep their existing relative anchors.
        Norm 3 (fan-out vertical alignment) stays enforced in router15.
        """
        if not self.round17:
            return self.stage_uniform_layout_norms_legacy()
        old = {k: dict(v) for k, v in self.pos.items()}
        if not old:
            return
        GAP = COLW / 2.0
        ROLE_R = float(LANE_X0 + ROLEW)

        def _node(k):
            return self.nodes.get(k) or {}

        def _typ(k):
            return _node(k).get("type")

        def _is_start(k):
            v = _node(k)
            return (_typ(k) == "term"
                    and (k == "S" or str(v.get("label") or "").startswith("开始")))

        def _in_col(k):
            t = _typ(k)
            if t in ("act", "evt", "hex", "term", "and", "gate"):
                return True
            if t == "ext":
                return str(_node(k).get("band") or "") != "up"
            return False

        def _act_sources(k):
            return [e["f"] for e in self.edges
                    if e.get("f") in old and e.get("t") == k
                    and _typ(e["f"]) == "act" and not e.get("loop")]

        def _act_targets(k):
            return [e["t"] for e in self.edges
                    if e.get("f") == k and e.get("t") in old
                    and _typ(e["t"]) == "act" and not e.get("loop")]

        # 1) cluster column-defining elements on the pre-pack horizontal spans
        items = []
        for k, b in old.items():
            if _in_col(k):
                items.append((float(b["x"]), float(b["x"]) + float(b.get("w", 0)), k))
        items.sort(key=lambda z: (z[0], z[1], z[2]))
        clusters = []
        for x0, x1, k in items:
            if clusters and x0 < clusters[-1]["x1"] - 0.5:
                c = clusters[-1]
                c["members"].append(k)
                c["x1"] = max(c["x1"], x1)
            else:
                clusters.append({"x0": x0, "x1": x1, "members": [k]})

        # 2) pack non-start columns with constant outer-edge gap = COLW/2
        new = {}
        cursor = ROLE_R + GAP
        cols = []
        for c in clusters:
            if any(_is_start(k) for k in c["members"]):
                for k in c["members"]:
                    p = dict(old[k])
                    p["x"] = round(ROLE_R - float(p.get("w", 124.0)), 3) if _is_start(k) else p["x"]
                    new[k] = p
                continue
            wmax = max(float(old[k].get("w", 0)) for k in c["members"])
            left = round(cursor, 3)
            right = round(left + wmax, 3)
            for k in c["members"]:
                p = dict(old[k])
                w = float(p.get("w", 0))
                n = _node(k)
                t = _typ(k)
                if t == "hex" and (n.get("iface") == "up" or n.get("band") == "up"):
                    p["x"] = round(right - w, 3)
                else:
                    p["x"] = left
                new[k] = p
            cols.append({"x0": left, "x1": right, "members": list(c["members"])})
            cursor = right + GAP

        # A51: a downstream interface hex is left-aligned with its matching
        # end term. A bare generic "结束" term uses its own name as the
        # implicit scene key (no parentheses are needed just for alignment).
        # Shared-event fanout uses the same semantic anchor as A51: the normal
        # end of its source activity, or the diagram's normal ends if absent.
        for k, n in self.nodes.items():
            if k not in new or _typ(k) != "hex":
                continue
            if n.get("iface") != "down" or n.get("downstream"):
                continue
            def _is_normal_end(t):
                if t not in new or _typ(t) != "term":
                    return False
                tl = str(_node(t).get("label") or "")
                return tl == "结束" or re.match(r"结束[（(](.+)[）)]", tl) is not None

            anchor_x = None
            if n.get("shared_fanout"):
                srcs = [e.get("f") for e in self.edges if e.get("t") == k and not e.get("loop")]
                cand = [t for t in old if _is_normal_end(t)
                        and any(e.get("f") in srcs and e.get("t") == t for e in self.edges)]
                if not cand:
                    cand = [t for t in old if _is_normal_end(t)]
                if cand:
                    anchor_x = min(new[t]["x"] for t in cand)
            else:
                hex_label = str(n.get("label") or "")
                for t in old:
                    if not _is_normal_end(t):
                        continue
                    term_label = str(_node(t).get("label") or "")
                    m = re.match(r"结束[（(](.+)[）)]", term_label)
                    scene = m.group(1) if m else "结束"
                    if scene == hex_label:
                        # A51 uses the left-most matching end when more than
                        # one normalized terminal has the same scene label.
                        x = new[t]["x"]
                        if anchor_x is None or x < anchor_x:
                            anchor_x = x
            if anchor_x is not None:
                delta = anchor_x - new[k]["x"]
                new[k]["x"] = anchor_x
                # A56: keep each downstream block at the fixed gap from
                # its scene hex; moving the hex alone opens that gap.
                for e in self.ext_edges:
                    b = e.get("t")
                    if (e.get("f") == k and b in new
                            and _typ(b) == "ext"
                            and _node(b).get("band") == "down"):
                        new[b]["x"] = round(new[b]["x"] + delta, 3)

        def _new_act_col_x(act):
            return new[act]["x"]

        # 3) TO / FROM jump circles and document badges: relative anchors
        for k in old:
            if k in new:
                continue
            typ = _typ(k)
            p = dict(old[k])
            if typ == "to":
                src = _node(k).get("src_hex")
                if src not in new:
                    cand = [h for h in new if str(h).startswith("HX_" + str(src) + "_")
                            and str(h).endswith("_" + str(_node(k).get("target")))]
                    src = cand[0] if len(cand) == 1 else None
                if src in new:
                    p["x"] = round(new[src]["x"] + new[src].get("w", HEXW) + 14.0, 3)
                new[k] = p
            elif typ == "from":
                att = _node(k).get("attach") or (k.split("_")[1] if "_" in k else None)
                if att in new:
                    p["x"] = new[att]["x"] + (old[k]["x"] - old[att]["x"])
                new[k] = p
            elif k.endswith("_doc") and k[:-4] in new:
                base = k[:-4]
                p["x"] = new[base]["x"] + (old[k]["x"] - old[base]["x"])
                new[k] = p

        # 4) upstream external blocks (band up): keep existing A55 anchor
        for e in self.ext_edges:
            a, b = e.get("f"), e.get("t")
            ext = a if _typ(a) == "ext" and _node(a).get("band") == "up" else (
                b if _typ(b) == "ext" and _node(b).get("band") == "up" else None)
            hx = b if ext == a else a
            if ext is None or ext not in old or hx not in new or _typ(hx) != "hex":
                continue
            p = dict(old[ext])
            hb = new[hx]
            targets = _act_targets(hx)
            if targets:
                A = targets[0]
                for t0 in targets:
                    preds = [e2["f"] for e2 in self.edges if not e2.get("loop")
                             and e2.get("t") == t0 and e2.get("f") in new
                             and _typ(e2["f"]) == "act"]
                    hit = [q for q in preds if abs(new[q]["x"] + new[q].get("w", COLW)
                                                   - (hb["x"] + hb.get("w", HEXW))) <= 1.0]
                    if hit:
                        A = max(hit, key=lambda q: new[q]["x"])
                        break
                ab = new[A]
                cand = [e2["f"] for e2 in self.edges if not e2.get("loop")
                        and e2.get("t") == A and e2.get("f") in new
                        and _typ(e2["f"]) == "act"
                        and new[e2["f"]]["x"] + new[e2["f"]].get("w", COLW) <= ab["x"] + 1.0
                        and new[e2["f"]]["x"] + new[e2["f"]].get("w", COLW) <= hb["x"] - 1.0]
                if cand:
                    P = max(cand, key=lambda q: new[q]["x"] + new[q].get("w", COLW))
                    p["x"] = round(new[P]["x"] + new[P].get("w", COLW) - float(p.get("w", UP_W)), 3)
                else:
                    old_gap = old[hx]["x"] - (old[ext]["x"] + old[ext].get("w", 0))
                    gap = old_gap if 0.0 <= old_gap <= 60.0 else 30.0
                    p["x"] = round(hb["x"] - gap - float(p.get("w", UP_W)), 3)
            else:
                old_gap = old[hx]["x"] - (old[ext]["x"] + old[ext].get("w", 0))
                gap = old_gap if 0.0 <= old_gap <= 60.0 else 30.0
                p["x"] = round(hb["x"] - gap - float(p.get("w", UP_W)), 3)
            new[ext] = p

        # 5) any remaining positioned node: keep relative offset around its
        # nearest anchor column (covers unexpected lightweight decorations).
        for k in old:
            if k in new:
                continue
            p = dict(old[k])
            # shift by the delta of the nearest packed column to the left
            best = None
            for c in cols:
                for m in c["members"]:
                    if old[m]["x"] <= old[k]["x"]:
                        d = old[k]["x"] - old[m]["x"]
                        cand = (d, new[m]["x"])
                        if best is None or cand[0] < best[0]:
                            best = cand
            if best is not None:
                p["x"] = round(best[1] + best[0], 3)
            new[k] = p

        for k in old:
            if k not in new:
                new[k] = dict(old[k])
        self.pos = new
        self.W = int(max(p["x"] + p.get("w", 0) for p in self.pos.values()) + PAD_R + 40)
        self.ncols = len(cols) + 1

    def stage_uniform_layout_norms_legacy(self):
        """Deterministic, data-agnostic layout norms post-pass.

        Norm 1 (start alignment): the start term's right edge sits on the right
        edge of the left role column (lane_x0 + rolew), for any role width.
        Norm 2 (uniform horizontal rhythm): every consecutive activity column is
        placed on one uniform pitch of UNIFORM_ACT_STEP sub-columns of PITCH.
        Event/gateway columns therefore live in the single sub-column between
        consecutive activity columns instead of silently widening some
        activity-to-activity gaps (the historical 320/640 mix).  An activity
        pitch is at least 2 sub-columns so one event/gateway element column of
        the template widths (hex 170 / gate 56) always fits between activities.
        Norm 3 (fan-out alignment) is enforced on routes in router15; here we
        only keep non-activity elements anchored to their re-spaced activities:
        event hexes follow their source activity + 1 sub-column, gates sit one
        standard PITCH left of their target activity centre, terms centre in
        their target column, upstream/downstream interface elements keep their
        existing relational alignment (up hex right-aligned to the incoming
        activity, down hex left-aligned to the matching end term, external
        blocks keep their original edge gap to the paired hex).

        Everything is derived from topology/type/relations; no flow names,
        activity ids or absolute sample coordinates are used.
        """
        old = {k: dict(v) for k, v in self.pos.items()}
        if not old:
            return

        def _col(x):
            return int(round((float(x) - X0) / float(PITCH)))

        def _node(k):
            return self.nodes.get(k) or {}

        def _typ(k):
            return _node(k).get("type")

        def _cy(b):
            return b["y"] + b["h"] / 2.0

        # --- activity columns -> uniform pitch (in sub-columns of PITCH) ---
        act_keys = [k for k in old if _typ(k) == "act"]
        if not act_keys:
            return
        old_act_cols = sorted({_col(old[k]["x"]) for k in act_keys})
        first_col = old_act_cols[0]
        old_gaps = [old_act_cols[i + 1] - old_act_cols[i]
                    for i in range(len(old_act_cols) - 1)]
        already_uniform = bool(old_gaps) and len(set(old_gaps)) == 1 and old_gaps[0] >= 1
        max_gap = max(old_gaps or [1])
        step = int(old_gaps[0]) if already_uniform else max(2, int(max_gap))
        if already_uniform:
            # Already on a single rhythm: keep the columns exactly in place
            # (minimal-change; existing uniform 320 or 640 layouts are legal).
            new_act_col = {c: c for c in old_act_cols}
        else:
            new_act_col = {c: first_col + i * step for i, c in enumerate(old_act_cols)}

        # activity node -> exact new column
        new = {}
        for k in act_keys:
            p = dict(old[k])
            p["x"] = X0 + new_act_col[_col(old[k]["x"])] * PITCH
            new[k] = p

        def _act_new_x(k):
            return new[k]["x"]

        # helpers to map an old grid column to the new uniform grid when the
        # node has no activity-relation anchor (purely relative fallback).
        def _map_grid_col(c):
            if c in new_act_col:
                return new_act_col[c]
            if c < old_act_cols[0]:
                return new_act_col[old_act_cols[0]] - (old_act_cols[0] - c) * step
            if c > old_act_cols[-1]:
                return new_act_col[old_act_cols[-1]] + (c - old_act_cols[-1]) * step
            for i in range(len(old_act_cols) - 1):
                a, b = old_act_cols[i], old_act_cols[i + 1]
                if a < c < b:
                    span = b - a
                    base = new_act_col[a]
                    tgt = new_act_col[b]
                    # integer sub-column strictly between two activity columns
                    nc = base + max(1, int(round((c - a) * (tgt - base) / float(span))))
                    return min(tgt - 1, nc)
            return new_act_col[old_act_cols[-1]]

        def _act_sources(k):
            return [e["f"] for e in self.edges
                    if e.get("f") in old and e.get("t") == k
                    and _typ(e["f"]) == "act" and not e.get("loop")]

        def _act_targets(k):
            return [e["t"] for e in self.edges
                    if e.get("f") == k and e.get("t") in old
                    and _typ(e["t"]) == "act" and not e.get("loop")]

        def _old_grid_x(k):
            return float(old[k]["x"])

        # --- terms (start / end / terminal) ---
        for k in old:
            if _typ(k) != "term":
                continue
            n = _node(k)
            p = dict(old[k])
            lab = str(n.get("label") or "")
            if k == "S" or lab.startswith("开始"):
                # Norm 1: start right edge == role column right edge.
                p["x"] = round(LANE_X0 + ROLEW - float(p.get("w", 124.0)), 3)
            else:
                off = (COLW - float(p.get("w", 124.0))) / 2.0
                old_col = int(round((old[k]["x"] - off - X0) / float(PITCH)))
                preds = _act_sources(k)
                if preds:
                    src_col = min(_col(old[x]["x"]) for x in preds)
                    new_col = new_act_col[src_col] + (old_col - src_col)
                else:
                    new_col = _map_grid_col(old_col)
                p["x"] = X0 + new_col * PITCH + off
            new[k] = p

        # --- gates / AND join symbols ---
        for k in old:
            if _typ(k) not in ("and", "gate"):
                continue
            p = dict(old[k])
            tgs = _act_targets(k)
            if tgs:
                tx = min(_act_new_x(t) for t in tgs)
                p["x"] = round(tx + COLW / 2.0 - PITCH - float(p.get("w", 56.0)) / 2.0, 3)
            else:
                # fallback: preserve generic relative offset around mapped grid
                old_col = int(round((old[k]["x"] + float(p.get("w", 56.0)) / 2.0
                                     - COLW / 2.0 - X0) / float(PITCH)))
                p["x"] = X0 + _map_grid_col(old_col) * PITCH + (COLW - float(p.get("w", 56.0))) / 2.0
            new[k] = p

        # --- regular / interface hexes ---
        def _end_term_for_hex(h):
            hn = _node(h)
            lab = str(hn.get("label") or "")
            if hn.get("shared_fanout"):
                srcs = _act_sources(h)
                cands = []
                for t in new:
                    if _typ(t) != "term":
                        continue
                    tl = str(_node(t).get("label") or "")
                    if not tl.startswith("结束"):
                        continue
                    if any(e.get("f") in srcs and e.get("t") == t and not e.get("loop")
                           for e in self.edges):
                        cands.append(t)
                if not cands:
                    cands = [t for t in new if _typ(t) == "term"
                             and str(_node(t).get("label") or "").startswith("结束")]
                return min(cands, key=lambda t: new[t]["x"]) if cands else None
            for t in new:
                if _typ(t) == "term" and lab:
                    tl = str(_node(t).get("label") or "")
                    m = re.match(r"结束[（(](.+)[）)]", tl)
                    if (m and m.group(1) == lab) or (tl == "结束" and lab == "结束"):
                        return t
            return None

        # first pass: all hexes except band-down (which may anchor to terms)
        for k in old:
            if _typ(k) != "hex":
                continue
            n = _node(k)
            if n.get("band") == "down" or n.get("iface") == "down":
                continue
            p = dict(old[k])
            if n.get("iface") == "up" or n.get("band") == "up":
                tg = _act_targets(k)
                if tg:
                    t0 = tg[0]
                    preds = [e["f"] for e in self.edges if e.get("t") == t0
                             and e.get("f") in new and _typ(e["f"]) == "act"
                             and not e.get("loop")]
                    if preds:
                        pb = new[max(preds, key=lambda q: old[q]["x"])]
                        p["x"] = round(pb["x"] + pb.get("w", COLW) - float(p.get("w", HEXW)), 3)
                    else:
                        p["x"] = X0 + _map_grid_col(_col(old[k]["x"])) * PITCH
                else:
                    p["x"] = X0 + _map_grid_col(_col(old[k]["x"])) * PITCH
            elif n.get("start_branch_event") or n.get("start_split"):
                old_col = int(round((old[k]["x"] - X0) / float(PITCH)))
                if old_col >= first_col:
                    new_col = new_act_col[old_act_cols[0]] if old_col == first_col else _map_grid_col(old_col)
                else:
                    # left of the first activity column: keep its relative slot
                    new_col = max(0, new_act_col[old_act_cols[0]] - (first_col - old_col))
                p["x"] = X0 + new_col * PITCH + (old[k]["x"] - (X0 + old_col * PITCH))
            else:
                preds = _act_sources(k)
                if preds:
                    src_cols = [_col(old[x]["x"]) for x in preds]
                    src_new = new_act_col[min(src_cols)]
                    old_col = _col(old[k]["x"])
                    delta = max(1, old_col - min(src_cols))
                    new_col = src_new + delta
                else:
                    new_col = _map_grid_col(_col(old[k]["x"]))
                p["x"] = X0 + new_col * PITCH
            new[k] = p

        # band-down hexes: left-aligned with matching end term (A51), else
        # relative to their source activity column.
        for k in old:
            if _typ(k) != "hex":
                continue
            n = _node(k)
            if not (n.get("band") == "down" or n.get("iface") == "down"):
                continue
            p = dict(old[k])
            et = _end_term_for_hex(k)
            if et is not None:
                p["x"] = new[et]["x"]
            else:
                p["x"] = X0 + _map_grid_col(_col(old[k]["x"])) * PITCH
            new[k] = p

        # --- TO / FROM jump circles and document badges: relative anchors ---
        for k in old:
            typ = _typ(k)
            if typ == "to":
                p = dict(old[k])
                src = _node(k).get("src_hex")
                if src not in new:
                    cand = [h for h in new if str(h).startswith("HX_" + str(src) + "_")
                            and str(h).endswith("_" + str(_node(k).get("target")))]
                    src = cand[0] if len(cand) == 1 else None
                if src in new:
                    p["x"] = round(new[src]["x"] + new[src].get("w", HEXW) + 14.0, 3)
                new[k] = p
            elif typ == "from":
                p = dict(old[k])
                att = _node(k).get("attach") or (k.split("_")[1] if "_" in k else None)
                if att in new:
                    p["x"] = new[att]["x"] + (old[k]["x"] - old[att]["x"])
                new[k] = p
            elif k.endswith("_doc") and k[:-4] in new:
                p = dict(old[k])
                base = k[:-4]
                p["x"] = new[base]["x"] + (old[k]["x"] - old[base]["x"])
                new[k] = p

        # --- external interface blocks ---
        # band-down ext: follow the paired hex delta (keeps edge gap / alignment).
        for e in self.ext_edges:
            a, b = e.get("f"), e.get("t")
            if _typ(a) == "hex" and _typ(b) == "ext" and b in old and a in new:
                p = dict(old[b])
                p["x"] = round(old[b]["x"] + (new[a]["x"] - old[a]["x"]), 3)
                new[b] = p
            elif _typ(b) == "hex" and _typ(a) == "ext" and a in old and b in new:
                p = dict(old[a])
                p["x"] = round(old[a]["x"] + (new[b]["x"] - old[b]["x"]), 3)
                new[a] = p
        # band-up ext: recompute the upstream anchor relation on new positions
        for e in self.ext_edges:
            a, b = e.get("f"), e.get("t")
            ext = a if _typ(a) == "ext" and _node(a).get("band") == "up" else (
                b if _typ(b) == "ext" and _node(b).get("band") == "up" else None)
            hx = b if ext == a else a
            if ext is None or hx not in new or ext not in old:
                continue
            if _typ(hx) != "hex":
                continue
            p = dict(old[ext])
            hb = new[hx]
            targets = _act_targets(hx)
            if not targets:
                p["x"] = round(old[ext]["x"] + (new[hx]["x"] - old[hx]["x"]), 3)
                new[ext] = p
                continue
            A = targets[0]
            for t0 in targets:
                preds = [e2["f"] for e2 in self.edges if not e2.get("loop")
                         and e2.get("t") == t0 and e2.get("f") in new
                         and _typ(e2["f"]) == "act"]
                hit = [q for q in preds if abs(new[q]["x"] + new[q].get("w", COLW)
                                               - (hb["x"] + hb.get("w", HEXW))) <= 1.0]
                if hit:
                    A = max(hit, key=lambda q: new[q]["x"])
                    break
            ab = new[A]
            cand = [e2["f"] for e2 in self.edges if not e2.get("loop")
                    and e2.get("t") == A and e2.get("f") in new
                    and _typ(e2["f"]) == "act"
                    and new[e2["f"]]["x"] + new[e2["f"]].get("w", COLW) <= ab["x"] + 1.0
                    and new[e2["f"]]["x"] + new[e2["f"]].get("w", COLW) <= hb["x"] - 1.0]
            if cand:
                P = max(cand, key=lambda q: new[q]["x"] + new[q].get("w", COLW))
                p["x"] = round(new[P]["x"] + new[P].get("w", COLW) - float(p.get("w", UP_W)), 3)
            else:
                p["x"] = round(hb["x"] - 30.0 - float(p.get("w", UP_W)), 3)
            new[ext] = p
        # any remaining ext: shift by nearest relation fallback (preserve grid)
        for k in old:
            if _typ(k) != "ext" or k in new:
                continue
            p = dict(old[k])
            p["x"] = old[k]["x"] + (X0 + _map_grid_col(_col(old[k]["x"])) * PITCH - (X0 + _col(old[k]["x"]) * PITCH))
            new[k] = p

        # nodes present in pos but not matched (e.g. lightweight extras): keep
        for k in old:
            if k not in new:
                new[k] = dict(old[k])

        self.pos = new
        self.W = int(max(p["x"] + p.get("w", 0) for p in self.pos.values()) + PAD_R + 40)
        self.ncols = max(self.layer.values()) + 1 if self.layer else self.ncols

    def run(self):
        """按阶段顺序推进；返回与旧 layout() 相同的 8 元组。"""
        self.stage_prep()
        self.stage_split_evt()
        self.stage_collapse_simple_events()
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
        self.stage_loop_hex_place()
        self.stage_hex_target_row_align()
        self.stage_term_clear()
        self.stage_jump_circles()
        self.stage_iface()
        self.stage_down_bands()
        self.stage_recenter()
        self.stage_align_special()
        self.stage_round17_layout()
        if any(n.get("start_branch_event") for n in self.nodes.values()):
            self.stage_lane_localize()
        else:
            self.stage_top_band_close_align()
        self.stage_uniform_layout_norms()
        # Presentation geometry: keep upstream trigger hexagons right-edge aligned
        # with their feeding activity after packing, including wider hex boxes.
        for nid, n in self.nodes.items():
            if n.get("type") == "hex" and n.get("band") == "up" and nid in self.pos:
                tg = [e["t"] for e in self.edges if e["f"] == nid and e["t"] in self.pos
                      and self.nodes.get(e["t"], {}).get("type") == "act"]
                if not tg:
                    continue
                preds = [e["f"] for e in self.edges if e["t"] == tg[0] and e["f"] in self.pos
                         and self.nodes.get(e["f"], {}).get("type") == "act"]
                if preds:
                    hb, pb = self.pos[nid], self.pos[preds[0]]
                    hb["x"] = pb["x"] + pb["w"] - hb["w"]
        # The start capsule shares the top band with upstream interface blocks.
        # Only blocks that *horizontally overlap* it constrain its vertical
        # position.  Moving it below every upstream block (even one on the far
        # right of a long diagram) pushed it through the lane header.  Keep the
        # lower edge strictly inside the top band and fail explicitly instead
        # of emitting a diagram with the start capsule crossing a lane.
        if "S" in self.pos:
            sb = self.pos["S"]
            _overlapping_up = [
                b for k, b in self.pos.items()
                if self.nodes.get(k, {}).get("type") == "ext"
                and self.nodes.get(k, {}).get("band") == "up"
                and sb["x"] < b["x"] + b["w"] and b["x"] < sb["x"] + sb["w"]
            ]
            if _overlapping_up:
                sb["y"] = max(sb["y"], max(b["y"] + b["h"] for b in _overlapping_up) + 22.0)
            if sb["y"] + sb["h"] > LANE_Y0 - 6.0:
                raise SystemExit("START_CAPSULE_BAND_OVERFLOW: start capsule cannot fit above lanes")
        # Multi-line activity names get a slightly taller box, centered on the
        # column anchor.  Three lines of 24px type need 87px (box was 84px).
        for nid, n in self.nodes.items():
            if n.get("type") != "act" or nid not in self.pos:
                continue
            b = self.pos[nid]
            lines = wrap_px(str(n.get("label", "")), font(24, True), COLW - 20)
            need = max(float(COLH), len(lines) * 29.0)
            if need > b["h"]:
                b["y"] -= (need - b["h"]) / 2.0
                b["h"] = need
        # Condition hexagons use the same readable 24px type as the rest of the
        # diagram.  Their wrapped text can need more than three lines; grow the
        # box around its existing center (never move its anchor columns) so the
        # text is drawn inside the polygon instead of spilling over its edges.
        # Short labels keep the original 170x110 geometry.
        for nid, n in self.nodes.items():
            if n.get("type") != "hex" or nid not in self.pos:
                continue
            b = self.pos[nid]
            lines = wrap_px(str(n.get("label", "")), font(24, True), HEXW - (2 * HEXTIP + 4))
            need = max(HEXH, len(lines) * 29 + 1)
            if need > b["h"]:
                b["y"] -= (need - b["h"]) / 2.0
                b["h"] = need
        geo = dict(w=self.W, h=self.H, ncols=self.ncols, lane_bottom=self.lane_bottom,
                   lanes=self.lanes, x0=X0, pitch=PITCH, colw=COLW,
                   lane_y0=LANE_Y0, lane_h=LANE_H)
        return (self.nodes, self.edges, self.loop_edges, self.froms,
                self.layer, self.pos, geo, self.ext_edges, self.groups)



def layout(spec):
    """把规格落成坐标与走线；实现分散在 Lay 的 12 个阶段方法里。"""
    return Lay(spec).run()
