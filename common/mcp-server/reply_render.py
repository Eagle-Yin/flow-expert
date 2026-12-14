#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交付回复的**纯函数**渲染与形状自检（MS3 确定性交付）。

为什么单独成一个模块：
    旧实现里 `_render_reply_md` 会现场 subprocess 跑 spec_check/flowaudit 取数字，
    于是「同一个输入」可能渲染出不同结果，且检查跑不起来时会退化成
    `规范自检：0/0 通过（100%）`——工具自己造了一个假数字（缺陷 D-1/D-2）。
    本模块把渲染收成纯函数：入参只有「已冻结的事实 + 回复笔记 + 注册表快照」，
    **不读盘、不跑脚本、不看时间、不用随机**，因此同输入必同输出（可断言 sha256）。

契约：
    render(facts, note, registry_entry, template) -> str
    shape_check(md, facts) -> list[issue]        # 空列表 = 合格
"""
from __future__ import annotations

import re

# 四段回复的固定段标（唯一事实源，同时供 shape_check 使用）
SEC_TITLE = "流程文件"
SEC_DONE = "✅ 本次完成／修改"
SEC_PENDING = "❓ 待澄清／确认"
SEC_SELFCHECK = "规范自检："

# 禁止在正文出现的追加句（错题集 E32/E85 沉淀）
FORBIDDEN_PHRASES = [
    "本地稿", "排队发送", "已重新生成", "已备好", "已重新排入",
    "本地 Word", "本地Word",
]

# 工程痕迹：脚本名、列宽数组、step 状态、绝对路径
_ENG_HINTS = [
    re.compile(r"[\w\-]+\.py\b"),
    re.compile(r"\[\s*\d+(?:\s*,\s*\d+)+\s*\]"),
    re.compile(r"\bstep\d\b", re.I),
    re.compile(r"[A-Za-z]:\\"),
]
_ENGLISH_SENTENCE = re.compile(r"(?:[A-Za-z]{2,}[ ,.]){6,}")
_VERSION_TAG = re.compile(r"\bV\d+\.\d+")


def _as_text(x) -> str:
    return ("" if x is None else str(x)).strip()


def render(facts: dict, note: dict, registry_entry: dict, flow: str) -> str:
    """纯函数渲染四段交付回复。

    facts: {"spec": {...}, "figure": {...}} —— 已冻结的实跑事实
    note:  {"completed": [...], "pending": [...]}
    registry_entry: {"url": "...", ...}
    """
    url = _as_text((registry_entry or {}).get("url"))
    lines = ["《%s》%s [打开在线文档](%s)" % (flow, SEC_TITLE, url), ""]

    lines.append(SEC_DONE)
    _done_items = []
    for item in (note.get("completed") or note.get("summary") or []):
        if isinstance(item, dict):
            ch, ct = _as_text(item.get("chapter")), _as_text(item.get("content"))
        else:
            ch, ct = "", _as_text(item)
        if not ch and not ct:
            continue
        head = ("%s：" % ch) if ch else ""
        _done_items.append("• %s%s" % (head, ct.replace("\n", " ")))
    # **不能留空段**：note 里没有完成项时（比如刚清过 publish_note、
    # 或本次只是重新发布而没有实质改动），如果只写段标不写内容，
    # 用户会看到一个空标题，R-9 也会判「不是 bullet 列表」。
    # 实测过：清空 publish_note 后 reply_md 的第 3 行是段标、第 4 行直接空行。
    if not _done_items:
        _done_items = ["• 本次已按现有数据重新产出流程文件并完成交付"]
    lines.extend(_done_items)
    lines.append("")

    lines.append(SEC_PENDING)
    for item in (note.get("pending") or []):
        if isinstance(item, dict):
            ch = _as_text(item.get("chapter"))
            cl = _as_text(item.get("clarify"))
            cf = _as_text(item.get("confirm"))
        else:
            ch, cl, cf = "", _as_text(item), ""
        if not ch and not cl and not cf:
            continue
        head = ("%s：" % ch) if ch else ""
        # **确认类事项必须有六要素**（用户明确要求）：
        #   ①确认内容（交付件）②确认标准 ③确认时长 ④注意事项
        #   ⑤下一步（确认会如何）⑥不确认会如何
        # 只写一句话「需确认：xxx」时，用户不知道要签什么、签完怎样、不签又怎样。
        # 六要素放在 item["details"] 里（dict），有就展开成子条目，没有退回一句话。
        det = item.get("details") if isinstance(item, dict) else None
        if isinstance(det, dict) and any(det.get(k) for k in
                                         ("deliverable", "standard", "window",
                                          "cautions", "if_confirmed", "if_not_confirmed")):
            if ch:
                lines.append("• %s" % ch)
            else:
                lines.append("• **以下事项需要您确认**")
            _dl = det.get("deliverable")
            if _dl:
                _items = _dl if isinstance(_dl, (list, tuple)) else [_dl]
                lines.append("  · **确认内容（交付件）**：")
                for _x in _items:
                    lines.append("    - %s" % _as_text(_x).replace("\n", " "))
            if det.get("standard"):
                lines.append("  · **确认标准**：%s" % _as_text(det["standard"]).replace("\n", " "))
            if det.get("window"):
                lines.append("  · **确认时长**：%s" % _as_text(det["window"]).replace("\n", " "))
            _ca = det.get("cautions")
            if _ca:
                _citems = _ca if isinstance(_ca, (list, tuple)) else [_ca]
                lines.append("  · **注意事项**：")
                for _x in _citems:
                    lines.append("    - %s" % _as_text(_x).replace("\n", " "))
            if det.get("if_confirmed"):
                lines.append("  · **确认后**：%s" % _as_text(det["if_confirmed"]).replace("\n", " "))
            if det.get("if_not_confirmed"):
                lines.append("  · **不确认**：%s" % _as_text(det["if_not_confirmed"]).replace("\n", " "))
            continue
        parts = []
        if cl:
            parts.append("需澄清：%s" % cl)
        if cf:
            parts.append("需确认：%s" % cf)
        body = "；".join(parts) if parts else (cl or cf)
        lines.append("• %s%s" % (head, body.replace("\n", " ")))
    lines.append("")

    lines.append(_selfcheck_line(facts))
    return "\n".join(lines)


def _selfcheck_line(facts: dict) -> str:
    """按冻结事实生成规范自检行。

    铁律：
      - 任一子检查**未执行/失败** → 明确报「未跑」并判为不合格，**绝不**给百分比；
      - 分母为 0 → 不给百分比（D-1 的根因就是 `if total else 100`）；
      - 失败项为空但 passed<total → 报「未分类失败 N 项」，不留空。
    """
    spec = facts.get("spec") or {}
    fig = facts.get("figure") or {}

    not_run = []
    if not spec.get("ran", bool(spec.get("total"))):
        not_run.append("规范自检")
    if not fig.get("ran", bool(fig.get("pass") is not None)):
        not_run.append("图形判据")

    total = int(spec.get("total") or 0)
    passed = int(spec.get("passed") or 0)
    fails = [f for f in (spec.get("fails") or [])
             if _as_text((f or {}).get("item") if isinstance(f, dict) else f)]
    fpass = fig.get("pass")
    ftotal = (int(fpass or 0) + int(fig.get("fail") or 0)) if fpass is not None else 0

    if not_run:
        return ("%s未执行（%s 未跑）🔴 不能判定"
                % (SEC_SELFCHECK, "、".join(not_run)))

    grand_total = total + ftotal
    grand_pass = passed + int(fpass or 0)
    if grand_total <= 0:
        return "%s未执行（检查集为空）🔴 不能判定" % SEC_SELFCHECK

    ok = (grand_pass == grand_total) and not fails
    pct = int(grand_pass * 100 / grand_total)
    icon = "🟢" if ok else "🔴"
    if ok:
        tail = "全部符合"
    else:
        names = []
        for f in fails[:4]:
            names.append(_as_text(f.get("item") if isinstance(f, dict) else f))
        if grand_pass < grand_total and not names:
            names.append("未分类失败 %d 项" % (grand_total - grand_pass))
        if ftotal and int(fig.get("fail") or 0) > 0:
            names.append("图形判据 %d/%d" % (int(fpass or 0), ftotal))
        tail = "待补：" + "、".join(names)
    # 分母是**两套判据合并**（流程文件规范自检 + 图形判据）。
    # 历史困惑：doc_publish 的 sync.spec 报 23/24，而这里的回复写 74/75
    # —— 两个数字都对，只是口径不同（24 是规范自检，51 是图形判据）。
    # 同一条回复里出现两个不同的百分比会让人以为哪边错了，
    # 所以合并口径时**必须把分项写出来**。
    if ftotal:
        basis = "（规范自检 %d/%d + 图形判据 %d/%d）" % (
            passed, total, int(fpass or 0), ftotal)
    else:
        basis = ""
    return "%s%d/%d 通过（%d%%）%s%s %s" % (
        SEC_SELFCHECK, grand_pass, grand_total, pct, basis, icon, tail)


def shape_check(md: str, facts: dict | None = None) -> list[str]:
    """判断回复形状是否合格；返回问题列表（空 = 合格）。全部可机算。"""
    issues: list[str] = []
    if not isinstance(md, str) or not md.strip():
        return ["S0 回复为空"]
    lines = md.splitlines()

    # S1 四段齐全
    for sec in (SEC_DONE, SEC_PENDING, SEC_SELFCHECK):
        if sec not in md:
            issues.append("S1 缺段：%s" % sec)

    # S2 标题行含流程名与链接，且紧跟
    head = lines[0] if lines else ""
    if not (SEC_TITLE in head and "[打开在线文档](" in head):
        issues.append("S2 首行必须是《流程名》流程文件 + 在线文档链接")

    # S3 无 markdown 表格
    if re.search(r"^\s*\|.*\|\s*$", md, re.M) or "|---" in md:
        issues.append("S3 出现了表格（正文应为裸列表）")

    # S4 无版本号
    if _VERSION_TAG.search(md):
        issues.append("S4 出现版本号（版本只登记在支撑文件与注册表）")

    # S5 无英文句子
    if _ENGLISH_SENTENCE.search(md):
        issues.append("S5 出现英文句子（思考过程泄漏）")

    # S6 无工程痕迹
    for pat in _ENG_HINTS:
        m = pat.search(md)
        if m:
            issues.append("S6 出现工程痕迹：%r" % m.group(0))
            break

    # S7 无禁附加语
    for ph in FORBIDDEN_PHRASES:
        if ph in md:
            issues.append("S7 出现禁附加语：%s" % ph)
            break

    # S8 自检行不得出现「0/0」或「未执行却给百分比」
    m = re.search(r"规范自检：(\d+)/(\d+) 通过（(\d+)%）", md)
    if m:
        a, b, pct = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if b == 0:
            issues.append("S8 自检分母为 0 却给了百分比（D-1 复现）")
        elif a > b:
            issues.append("S8 自检通过数大于总数")
        elif (a * 100 // b) != pct:
            issues.append("S8 自检百分比与分子分母不一致（%d/%d→%d%%）" % (a, b, pct))

    return issues
