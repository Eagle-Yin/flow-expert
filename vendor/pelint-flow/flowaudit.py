# -*- coding: utf-8 -*-
"""企业流程图机械审图闸 —— 53 条判据（A01-A53），全部可机算。

用法：python flowaudit.py <outdir>
输出：<outdir>/audit.json；退出码 0 = 全部通过，1 = 有失败项

这个项目只做一件事：读一张流程图的走线数据，逐条判定它守不守规范，
把「看起来差不多」变成「机器跑出通过/失败」。
判据实现分散在 fa_common（几何谓词）、fa_checks_a（A01-A33）、
fa_checks_b（A34-A51），本文件只负责取事实源 + 按序调用。
"""
import json
import os
import sys

import fa_checks_a as A
import fa_checks_b as B
import fa_checks_c as C


def main():
    """读 outdir 下的走线数据，跑完 53 条判据，写 audit.json 并打印结果。

    退出码：全通过 0，任一失败 1。
    """
    outdir = sys.argv[1] if len(sys.argv) > 1 else "."
    D = json.load(open(os.path.join(outdir, "routes_all.json"), encoding="utf-8"))
    pos, routes, nodes, edges, geo = D["pos"], D["routes"], D["nodes"], D["edges"], D["geo"]
    groups = D.get("groups") or []
    ext_edges = D.get("ext_edges") or []
    W, H = D["canvas"]["w"], D["canvas"]["h"]
    lane_bottom = geo["lane_y0"] + 14 * geo["lane_h"]
    res = []

    def rec(code, ok, detail):
        """记一条判据结果；code 形如 A17，ok 为 False 时计入失败数。"""
        res.append({"code": code, "ok": bool(ok), "detail": detail})
    ctx = {"geo": geo, "nodes": nodes, "edges": edges, "routes": routes,
           "pos": pos, "rec": rec, "W": W, "H": H, "outdir": outdir,
           "lane_bottom": lane_bottom, "groups": groups, "ext_edges": ext_edges,
           "round17": bool((D.get("options") or {}).get("round17"))}

    # 判定顺序同为判据编号顺序，确保 audit.json 与 V2.11 逐字节一致
    A.check_canvas(ctx)
    A.check_legend(ctx)
    C.check_text(ctx)
    A.check_endpoint(ctx)
    A.check_semantic(ctx)
    A.check_turn(ctx)
    A.check_cross(ctx)
    A.check_link(ctx)
    A.check_top(ctx)
    A.check_jump(ctx)
    A.check_jump_pos(ctx)
    A.check_orphan(ctx)
    A.check_shortest(ctx)
    C.check_sem_a(ctx)
    C.check_sem_b(ctx)
    C.check_bend(ctx)
    B.check_up(ctx)
    B.check_struct(ctx)
    B.check_down(ctx)
    B.check_center(ctx)
    B.check_align_par(ctx)
    B.check_align_rows(ctx)
    B.check_align_col(ctx)
    B.check_hex_overlap(ctx)
    B.check_and_or(ctx)
    B.check_multi_role(ctx)
    B.check_gate_sem(ctx)
    B.check_down_event(ctx)
    B.check_down_route(ctx)
    B.check_down_align(ctx)
    B.check_up_hex_align(ctx)       # A52 REQ-66①
    B.check_gate_center(ctx)        # A53 REQ-66②
    if ctx.get("round17"):
        C.check_round17(ctx)         # UAT-R13..R23（Round17 规格启用）

    ok = sum(1 for r in res if r["ok"])
    json.dump({"pass": ok, "fail": len(res) - ok, "checks": res}, open(os.path.join(outdir, "audit.json"),
              "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for r in res:
        print(("PASS " if r["ok"] else "FAIL ") + r["code"] + " | " + r["detail"])
    print("PASS %d / FAIL %d" % (ok, len(res) - ok))
    sys.exit(0 if ok == len(res) else 1)


if __name__ == "__main__":
    main()
