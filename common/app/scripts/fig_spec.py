# -*- coding: utf-8 -*-
"""图 ↔ 文对账：流程图节点与 L5 活动说明的标记必须互相找得到对方。

为什么要有这一条：图上画的是给人看的，活动说明写的是给系统读的，两边各自成立、合起来矛盾，
出稿时谁也发现不了——某流程的图上画着下游「异动办理服务」并带一个内网 IP，而活动说明里
末段只写【结束规则】，图文互相打脸且把内网地址带进了对外文档。

判据只认结构不认业务：编号、泳道、四类标记的字面值、敏感信息，全部可由数据推出。
"""
import json
import re

SENSITIVE = (r"\b\d{1,3}(?:\.\d{1,3}){3}\b",      # IP
             r"(?<!\d)1[3-9]\d{9}(?!\d)",          # 手机号
             r"[\w.+-]+@[\w-]+\.[\w.]+")            # 邮箱


def vals(text, mark):
    """取某个标记后面的值（到下一个标记或行尾）。"""
    return [m.group(1).strip(" ：:。.，,；;") for m in
            re.finditer(r"【%s】([^【\n]*)" % re.escape(mark), str(text or ""))]


def _roles(cell):
    return [x.strip() for x in re.split(r"[/、,，]", str(cell or "")) if x.strip()]


def check(l5_rows, spec, flow_name=None, risk_controls=None):
    """l5_rows: [{code,name,role,input,output}]；spec: 流程图 JSON。返回失败清单。
    risk_controls: [{code,activity,...}] 关键风险控制点；给了才做 KCP 标记对账。"""
    fails = []
    nodes, edges = spec.get("nodes", []), spec.get("edges", [])
    labels = [n.get("label") or "" for n in nodes]
    texts = labels + [e.get("label") or "" for e in edges]
    blob = "\n".join(texts)
    acts = [n for n in nodes if n.get("type") == "act"]

    by_code, multi = {}, {}
    for n in acts:
        m = re.match(r"\s*(\d{2,4})", n.get("label") or "")
        if m:
            by_code.setdefault(m.group(1), n)
            multi.setdefault(m.group(1), []).append(n)
    codes = [str(r["code"]).strip() for r in l5_rows]

    # 1 每条活动都在图上，且编号与名称一致
    for r in l5_rows:
        code, name = str(r["code"]).strip(), str(r["name"]).strip()
        n = by_code.get(code)
        if not n:
            fails.append("%s「%s」图上没有对应活动节点（节点名须以编号开头）" % (code, name))
            continue
        if name not in (n.get("label") or ""):
            fails.append("%s 图上写的是「%s」，活动说明写的是「%s」" % (code, n["label"], name))
        # 2 泳道必须落在该活动的责任角色里（多角色允许画在主责那条泳道或各画一条）
        lane = (n.get("lane") or "").strip()
        roles = _roles(r.get("role"))
        if lane and roles and lane not in roles:
            fails.append("%s 画在「%s」泳道，责任角色是「%s」" % (code, lane, "/".join(roles)))

    # 3 图上不许有活动说明里没有的活动
    for code, n in by_code.items():
        if code not in codes:
            fails.append("图上%s「%s」在活动说明里没有对应条目" % (code, n.get("label")))

    # 4 四类标记都要在图上有落点
    for v in {v for r in l5_rows for v in vals(r.get("input"), "上游流程")}:
        if v not in blob:
            fails.append("【上游流程】%s 图上没有对应标识" % v)
    for v in {v for r in l5_rows for v in vals(r.get("output"), "下游流程")}:
        if v not in blob:
            fails.append("【下游流程】%s 图上没有对应标识" % v)
    for v in {v for r in l5_rows for k in ("input", "output") for v in vals(r.get(k), "触发/调用场景")}:
        if v not in blob:
            fails.append("【触发/调用场景】%s 图上没有对应事件" % v)
    has_end = any(vals(r.get("description"), "结束规则") for r in l5_rows)
    ends = [n for n in nodes if n.get("type") == "term" and "结束" in (n.get("label") or "")]
    if has_end and not ends:
        fails.append("活动说明有【结束规则】，图上没有结束节点")

    # 5 图上的外部流程矩形必须有出处（活动说明里的上游或下游）
    sourced = {v for r in l5_rows for k in ("input", "output") for m in ("上游流程", "下游流程")
               for v in vals(r.get(k), m)}
    for n in nodes:
        if n.get("type") != "ext":
            continue
        name = re.split(r"[\n·]", (n.get("label") or "").strip())[0].strip()
        if name and not any(name in s or s in name for s in sourced):
            fails.append("图上的外部流程「%s」在活动说明里没有【上游流程】/【下游流程】出处" % name)

    # 7 多角色协同：一个活动画了多份副本，就必须被同一个虚线框框住，每份落在该活动的责任角色泳道
    gmemb = {m: g.get("id") for g in (spec.get("groups") or []) for m in (g.get("members") or [])}
    role_of = {str(r["code"]).strip(): _roles(r.get("role")) for r in l5_rows}
    for code, ns in multi.items():
        if len(ns) < 2:
            continue
        gid = gmemb.get(ns[0]["id"])
        if not gid or any(gmemb.get(n["id"]) != gid for n in ns):
            fails.append("%s 画了 %d 份副本（多角色协同），但没有用同一个虚线框框住" % (code, len(ns)))
        roles = role_of.get(code) or []
        for n in ns:
            lane = (n.get("lane") or "").strip()
            if roles and lane and lane not in roles:
                fails.append("%s 的副本画在「%s」泳道，责任角色里没有这个角色" % (code, lane))

    # 8 入口指向：指向某一份＝该角色主责（必须是责任角色串里最前那个）；箭头指向框＝不分主辅（说明须写共同负责）
    desc_of = {str(r["code"]).strip(): str(r.get("description") or "") for r in l5_rows}
    for e in spec.get("edges") or []:
        if e.get("ghost"):          # ghost 边只参与分层，图上不画线，也就谈不上指向
            continue
        tgt = e.get("t")
        code = next((c for c, ns in multi.items() if any(n["id"] == tgt for n in ns)), None)
        if not code or len(multi[code]) < 2:
            continue
        roles = role_of.get(code) or []
        if e.get("to_group"):
            if "共同负责" not in desc_of.get(code, ""):
                fails.append("%s 箭头指向虚线框（表示不分主辅），活动说明没有声明「共同负责」" % code)
            continue
        lane = next((n.get("lane") for n in multi[code] if n["id"] == tgt), "")
        if roles and lane and lane != roles[0]:
            fails.append("%s 入口箭头指向「%s」泳道，主责应是最前面的角色「%s」" % (code, lane, roles[0]))

    # 9 结束规则：写了【结束规则】的活动必须能沿连线走到图上结束节点（多个活动写同一规则＝并行汇入同一结束）
    enders = [str(r["code"]).strip() for r in l5_rows if vals(r.get("description"), "结束规则")]
    if enders:
        terms = {n["id"] for n in nodes if n.get("type") == "term" and "结束" in (n.get("label") or "")}
        out = {}
        for e in spec.get("edges") or []:
            out.setdefault(e["f"], []).append(e["t"])
        for code in enders:
            start = by_code.get(code, {}).get("id")
            seen, stack, ok = set(), [start] if start else [], False
            while stack:
                nid = stack.pop()
                if nid in terms:
                    ok = True
                    break
                for t2 in out.get(nid, []):
                    if t2 not in seen:
                        seen.add(t2)
                        stack.append(t2)
            if start and not ok:
                fails.append("%s 写了【结束规则】，但图上从它走不到结束节点" % code)

    # 10 上游落点：声明了【上游流程】的活动，图上必须有一条箭头从该上游（或它带出的场景事件）流进这个活动
    for r in l5_rows:
        ups_v = vals(r.get("input"), "上游流程")
        ups_v = ups_v if isinstance(ups_v, list) else ([ups_v] if ups_v else [])
        if not ups_v:
            continue
        up = str(ups_v[0])
        code = str(r["code"]).strip()
        aid = (by_code.get(code) or {}).get("id")
        ups = [n["id"] for n in nodes if n.get("type") in ("ext", "hex", "evt") and up in (n.get("label") or "")]
        if not aid or not ups:
            continue
        nb = {}
        for e in spec.get("edges") or []:
            if not e.get("ghost"):
                nb.setdefault(e["f"], []).append(e["t"])
        seen, stack, ok = set(), list(ups), False
        while stack and not ok:
            nid = stack.pop(0)
            if nid == aid:
                ok = True
                break
            if len(seen) > 40:
                break
            for t2 in nb.get(nid, []):
                if t2 not in seen:
                    seen.add(t2)
                    stack.append(t2)
        if not ok:
            fails.append("%s 声明了【上游流程】%s，图上没有从它流进该活动的箭头" % (code, up))

    # 6 图上不许出现内网地址、手机号、邮箱
    for t in texts:
        for pat in SENSITIVE:
            if re.search(pat, t):
                fails.append("图上出现敏感信息：%s" % t.replace("\n", " ")[:40])
                break

    # 11 KCP 标记对账：风险控制清单里的活动，图上对应节点必须带 kcp 标记（否则渲染不出红框浅红底）
    if risk_controls:
        # 11a KCP 引用一致性：KCP 表的编号/名称以「流程活动说明（L5）」为准。
        #      KCP 表是活动说明的派生产物，其 code/activity 必须能在 L5 里逐字找到；
        #      L5 是唯一事实源，KCP 表手改写出别的名字（如 012 写成别的活动名）即判红。
        l5_by_code = {str(r["code"]).strip(): str(r["name"]).strip() for r in l5_rows}
        kcp_codes = set()
        for r in risk_controls:
            code = str(r.get("code") or "").strip()
            kcp_codes.add(code)
            activity = str(r.get("activity") or "").strip()
            if code not in l5_by_code:
                fails.append("KCP 表编号 %s 在活动说明（L5）里不存在（KCP 编号须以 L5 为准）" % code)
                continue
            if activity and activity != l5_by_code[code]:
                fails.append("KCP 表编号 %s 的活动名是「%s」，活动说明（L5）写的是「%s」（KCP 名称须以 L5 为准）"
                             % (code, activity, l5_by_code[code]))
        for code in kcp_codes:
            n = by_code.get(code)
            if not n:
                continue                        # 活动缺失已由第 1 条报，不重复
            if not n.get("kcp"):
                fails.append("%s 是关键风险控制点，图上活动没打 KCP 标记（红框浅红底）" % code)

    # 12 下游场景同源：声明【下游流程】的活动，其【触发/调用场景】值必须作为场景六边形
    #    出现在图上，且该六边形流向对应的下游流程块（数据来自 L5 表，不靠引擎猜 label）。
    #    判据只认结构：下游 ext（band=down）的入边来源必须是 hex，且 hex label == L5 值。
    hex_label = {n["id"]: (n.get("label") or "") for n in nodes if n.get("type") == "hex"}
    down_ext = [n for n in nodes if n.get("type") == "ext" and n.get("band") == "down"]
    down_ext_ids = {n["id"] for n in down_ext}
    ext_name_of = {n["id"]: re.split(r"[\n·]", (n.get("label") or "").strip())[0].strip()
                   for n in down_ext}
    # 下游 ext 的入边来源 hex（spec 同源形态：anchor -> hex -> ext）
    down_scene_hex = {}
    for e in spec.get("edges") or []:
        if e.get("t") in down_ext_ids:
            fnode = next((n for n in nodes if n.get("id") == e.get("f")), None)
            if fnode and fnode.get("type") == "hex":
                down_scene_hex[e["t"]] = hex_label.get(e["f"], "")
    for r in l5_rows:
        downs = vals(r.get("output"), "下游流程")
        if not downs:
            continue
        down = str(downs[0])
        scene_expect = (vals(r.get("output"), "触发/调用场景") or [""])[0]
        # 找到 label 含 down 名的下游 ext 节点
        hit = next((did for did, nm in ext_name_of.items() if down in nm or nm in down), None)
        if not hit:
            continue                        # 下游块缺失已由第 4/5 条报，不重复
        if scene_expect and hit in down_scene_hex:
            if down_scene_hex[hit] != scene_expect:
                fails.append("%s 声明【下游流程】%s，下游场景六边形应写「%s」，图上写的是「%s」"
                             % (str(r["code"]).strip(), down, scene_expect, down_scene_hex[hit]))
        elif scene_expect and hit not in down_scene_hex:
            # 声明了场景名但图上没有场景六边形（直接 anchor -> ext）
            fails.append("%s 声明【下游流程】%s 与【触发/调用场景】%s，图上缺场景六边形（应 结束→场景→下游，不可直连）"
                         % (str(r["code"]).strip(), down, scene_expect))
    return fails


def find_spec(pkg, flow_name):
    """按 meta.name 找流程图 JSON；找不到返回 None。

    只认 spec/ 顶层现行文件；`.bak-*` 备份与子目录一律跳过——
    备份里 meta.name 与现行文件相同，一旦被读到就是拿过期流程画出错图。
    """
    for p in sorted((pkg / "spec").glob("*.json")):
        if ".bak" in p.name:
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (d.get("meta") or {}).get("name") == flow_name:
            return p, d
    return None, None
