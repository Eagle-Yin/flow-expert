"""按 L5 责任角色补齐多角色协同副本：责任角色含「/」的活动，在每个角色泳道各放一份，
同一编号的多份副本归入一个虚线框；副本不画线，只为排版从主份的前驱接一条 ghost 边。

引擎不认识任何具体流程：编号、角色、泳道全部来自数据（L5 行 + spec.lanes）。
每跑一次先清掉上一轮自动生成的副本/框/ghost 边，再按当前数据重建，所以可重复执行。
"""
import json
import shutil
import sys
import time
from pathlib import Path


def _roles(r):
    return [x.strip() for x in str(r.get("role") or "").replace("、", "/").split("/") if x.strip()]


def _layers(nodes, edges):
    """沿主干边算层级：副本要从「上一层」的前驱接线，接回路线会把副本甩到右边老远。"""
    layer = {n["id"]: 0 for n in nodes}
    es = [(e["f"], e["t"]) for e in edges
          if not e.get("ghost") and not e.get("loop") and e.get("kind") != "ext"]
    for _ in range(len(nodes) + 2):
        moved = False
        for f, t in es:
            if layer[f] + 1 > layer[t]:
                layer[t] = layer[f] + 1
                moved = True
        if not moved:
            break
    return layer


def build(spec_path, rows, write=True):
    spec_path = Path(spec_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    lanes = spec.get("lanes") or []

    # 清掉上一轮自动生成的产物（只认自己打的标记，不碰数据里手写的节点）
    auto_ids = {n["id"] for n in spec["nodes"] if n.get("auto")}
    spec["nodes"] = [n for n in spec["nodes"] if not n.get("auto")]
    spec["edges"] = [e for e in spec["edges"] if not e.get("ghost")]
    spec["groups"] = [g for g in (spec.get("groups") or []) if g.get("id") not in {a.split("#")[0] + "G" for a in auto_ids}]

    acts = {str(n.get("label", "")).split()[0]: n for n in spec["nodes"] if n.get("type") == "act"}
    made = []
    for r in rows:
        code = str(r.get("code") or "").strip()
        node = acts.get(code)
        roles = _roles(r)
        if not node or len(roles) < 2:
            continue
        missing = [x for x in roles if x not in lanes]
        if missing:
            raise SystemExit("泳道里没有角色 %s（%s 活动），先在 spec.lanes 补泳道再出图" % ("/".join(missing), code))
        lay = _layers(spec["nodes"], spec["edges"])
        preds = [e["f"] for e in spec["edges"] if e["t"] == node["id"] and not e.get("ghost")]
        preds = [p for p in preds if lay.get(p) == lay.get(node["id"], 0) - 1] or preds[:1]
        members = [node["id"]]
        for i, role in enumerate(roles[1:], start=2):
            nid = "%s#%d" % (code, i)
            spec["nodes"].append({"id": nid, "type": "act", "lane": role,
                                  "label": node["label"], "auto": True})
            members.append(nid)
            for p in preds:
                spec["edges"].append({"f": p, "t": nid, "ghost": True})
        spec["groups"].append({"id": "%sG" % code, "members": members})
        made.append((code, roles))

    if write:
        shutil.copy(spec_path, spec_path.with_suffix(".json.bak-roles-%s" % time.strftime("%H%M%S")))
        spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    return made
