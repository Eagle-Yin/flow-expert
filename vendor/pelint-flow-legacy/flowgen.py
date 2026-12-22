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
from router15 import route_all


def canonical_name(spec: dict) -> str:
    """规范文件名：3.2-<L4 名>.png；L4 名来自 spec.meta.name。"""
    name = ((spec.get("meta") or {}).get("name") or "").strip()
    if not name:
        return "3.2.png"
    safe = name.replace("/", "_").replace("\\", "_").replace(":", "_")
    return "3.2-%s.png" % safe


def main():
    """命令行入口：flow_spec.json → out/ 下的 PNG 与 sidecar 文件。"""
    spec_p = sys.argv[1]
    outdir = sys.argv[2]
    os.makedirs(outdir, exist_ok=True)
    spec = json.load(open(spec_p, encoding="utf-8"))
    nodes, edges, loop_edges, froms, layer, pos, geo, ext_edges, groups = layout(spec)
    routes_in = {}
    for e in edges:
        if e.get("kind") == "ext" or e.get("loop"):
            continue
        routes_in[e["f"] + "->" + e["t"]] = {"kind": "flow"}
    for e in loop_edges:
        routes_in[e["f"] + "->" + e["to_id"]] = {"kind": "loop"}
    json.dump({"pos": pos, "routes": routes_in, "geo": geo}, open(os.path.join(outdir, "routes.json"), "w",
              encoding="utf-8"), ensure_ascii=False, indent=1)
    canon = route_all(pos, nodes, edges, froms, ext_edges, loop_edges, geo)
    json.dump({"routes": canon}, open(os.path.join(outdir, "avoid_routes2.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    png, routes = render(nodes, edges, loop_edges, froms, pos, geo, outdir, groups)
    json.dump({"canvas": {"w": geo["w"], "h": geo["h"]}, "pos": pos, "routes": routes,
               "nodes": {k: {kk: vv for kk, vv in v.items() if kk in ("id", "type", "lane", "label", "doc", "kcp", "band", "anchor", "target", "owner", "slot", "attach", "src_hex", "auto", "gate", "op")}
                         for k, v in nodes.items()},
               "edges": edges + loop_edges, "ext_edges": ext_edges, "froms": froms, "groups": groups,
               "geo": {"lane_y0": LANE_Y0, "lane_h": LANE_H, "lane_x0": LANE_X0,
                       "rolew": ROLEW, "x0": X0, "pitch": PITCH, "colw": COLW, "colh": COLH}},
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
