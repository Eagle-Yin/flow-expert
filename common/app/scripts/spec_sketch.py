# -*- coding: utf-8 -*-
"""场景→图骨架推导：从场景清单勾选矩阵 + L5 活动说明，自动生成流程图 spec 骨架。

设计边界（docs/phase2-design.md 弦 5）：勾选矩阵只给「哪些活动」与「活动列顺序」，不给
判断分支（evt）、并行汇合（and）、循环、多角色副本这些语义——它们在 L5 的自然语言里。
所以 build_sketch 只推导**骨架**：

  lanes        = L5 责任角色切分去重（保序）
  act 节点     = 活动编号 + 名称，落在主责（角色串第一个）泳道
  S/E term     = 开始落在首活动泳道；结束按【结束规则】定位
  主干边       = 按活动列顺序串 S → 001 → … → E
  上游/下游 ext = L5【上游流程】/【下游流程】值 → ext + hex 落点

不生成 evt/and/循环/多角色副本——硬解析自然语言会造出错的图；这些由骨架之后的人机协同补边。
所有推导出的节点/边带 "sketch": true，便于与手写 spec 区分。
"""
import json
import re


def _roles(cell):
    return [x.strip() for x in re.split(r"[/、,，]", str(cell or "")) if x.strip()]


def _vals(text, mark):
    return [m.group(1).strip(" ：:。.，,；;") for m in
            re.finditer(r"【%s】([^【\n]*)" % re.escape(mark), str(text or ""))]


def _end_scene(l5_rows, enders):
    """结束场景名：取【结束规则】里的括号内容（最长匹配），兜底取描述里的「结束后」动词短语。"""
    names = []
    for r in l5_rows:
        if str(r.get("code") or "").strip() not in enders:
            continue
        m = re.search(r"结束[（(]([^）)]+)[）)]", str(r.get("description") or ""))
        if m and m.group(1).strip():
            names.append(m.group(1).strip())
            continue
        d = str(r.get("description") or "")
        tail = re.search(r"·\s*([^。\n]*后[^。\n]*)", d)
        names.append(tail.group(1).strip() if tail else "结束")
    return names[0] if names else "结束"


def build_sketch(model, l5_rows):
    """model: parse_workbook.parse_scene() 返回（含 activities_definition/scenes）；
    l5_rows: [{code,name,role,description,input,output}]。
    返回流程图 spec 骨架（结构对齐 spec/3.2-*.json：meta/lanes/nodes/edges/groups）。"""
    act_def = model.get("activities_definition") or []
    lanes = []
    for a in act_def:
        for role in _roles(a.get("role")):
            if role not in lanes:
                lanes.append(role)

    nodes, edges = [], []
    ids = {}                          # code -> 主责节点 id
    first_lane = None
    for a in act_def:
        code = str(a.get("code") or "").strip()
        name = str(a.get("name") or "").strip()
        roles = _roles(a.get("role"))
        lane = roles[0] if roles else (lanes[0] if lanes else "")
        if first_lane is None:
            first_lane = lane
        nodes.append({"id": code, "type": "act", "lane": lane,
                      "label": "%s %s" % (code, name), "sketch": True})
        ids[code] = code

    # 开始节点落在首活动泳道
    nodes.insert(0, {"id": "S", "type": "term", "lane": first_lane or "", "label": "开始", "sketch": True})

    # 活动列顺序（主干边据此串联）
    order = [str(a.get("code") or "").strip() for a in act_def]

    # 结束节点：写了【结束规则】的活动 -> 结束 term（多结束则各接一条）；
    # 一条【结束规则】都没写时，兜底补一个通用「结束」term 落在末活动泳道，
    # 保证主干边与下游 ext 的 anchor 永远指向真实存在的节点（骨架结构不损坏）。
    enders = [str(r.get("code") or "").strip() for r in l5_rows
              if _vals(r.get("description"), "结束规则")]
    scene = _end_scene(l5_rows, enders) if enders else "结束"
    for i, ecode in enumerate(enders):
        eid = "E" if i == 0 else "E%d" % (i + 1)
        lane = ids.get(ecode) and next((n["lane"] for n in nodes if n.get("id") == ecode), first_lane)
        nodes.append({"id": eid, "type": "term", "lane": lane or first_lane or "",
                      "label": "结束（%s）" % scene, "sketch": True})
    if not enders:
        # 兜底：唯一结束节点 E，落在末活动泳道
        last_lane = first_lane
        if order:
            last_code = order[-1]
            last_lane = next((n["lane"] for n in nodes if n.get("id") == last_code), first_lane)
        nodes.append({"id": "E", "type": "term", "lane": last_lane or "",
                      "label": "结束", "sketch": True})

    # 主干边：S → 活动列顺序 → 结束
    prev = "S"
    for code in order:
        edges.append({"f": prev, "t": code, "sketch": True})
        prev = code
    # 主干最后一个活动接结束（多结束时：各结束活动各自接自己的 term；无结束规则时接兜底 E）
    if enders:
        for ecode in enders:
            eid = "E" if enders[0] == ecode else "E%d" % (enders.index(ecode) + 1)
            edges.append({"f": ecode, "t": eid, "sketch": True})
    elif order:
        edges.append({"f": order[-1], "t": "E", "sketch": True})

    # 上游 ext + hex：声明【上游流程】的活动前插 ext/hex 流入
    ext_n = 0
    for r in l5_rows:
        ups = _vals(r.get("input"), "上游流程")
        if not ups:
            continue
        code = str(r.get("code") or "").strip()
        up = str(ups[0])
        ext_n += 1
        uid = "U%d" % ext_n
        hid = "HXU%d" % ext_n
        lane = ids.get(code) and next((n["lane"] for n in nodes if n.get("id") == code), first_lane)
        nodes.append({"id": uid, "type": "ext", "band": "up", "slot": 0,
                      "label": up, "sketch": True})
        nodes.append({"id": hid, "type": "hex", "lane": lane or first_lane or "",
                      "label": up, "iface": "up", "sketch": True})
        edges.append({"f": uid, "t": hid, "kind": "ext", "label": "触发：%s" % up, "sketch": True})
        edges.append({"f": hid, "t": code, "up_evt": True, "sketch": True})

    # 下游 ext + 场景 hex：结束活动声明的【下游流程】 -> 场景六边形 -> down ext
    # 与上游对称（上游是 ext -> hex -> 活动）；场景名取自 L5 输出列【触发/调用场景】值，
    # 不靠引擎猜 label 字符串（表→图真正同源）。
    dcount = 0
    for r in l5_rows:
        downs = _vals(r.get("output"), "下游流程")
        if not downs:
            continue
        code = str(r.get("code") or "").strip()
        down = str(downs[0])
        scene = (_vals(r.get("output"), "触发/调用场景") or [down])[0]
        dcount += 1
        did = "D%d" % dcount
        hid = "HXD%d" % dcount
        anchor = "E"
        if enders and code in enders:
            anchor = "E" if enders[0] == code else "E%d" % (enders.index(code) + 1)
        lane = ids.get(code) and next((n["lane"] for n in nodes if n.get("id") == code), first_lane)
        nodes.append({"id": hid, "type": "hex", "lane": lane or first_lane or "",
                      "label": scene, "iface": "down", "sketch": True})
        nodes.append({"id": did, "type": "ext", "band": "down", "anchor": anchor,
                      "label": down, "sketch": True})
        edges.append({"f": anchor, "t": hid, "sketch": True})
        edges.append({"f": hid, "t": did, "kind": "ext", "label": "调用：%s" % down, "sketch": True})

    return {
        "meta": {"name": model.get("flow_name") or "合成流程", "doc": "骨架推导", "version": "V0"},
        "lanes": lanes,
        "nodes": nodes,
        "edges": edges,
        "groups": [],
    }


if __name__ == "__main__":
    import sys
    from pathlib import Path
    m = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    l5 = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    print(json.dumps(build_sketch(m, l5), ensure_ascii=False, indent=1))
