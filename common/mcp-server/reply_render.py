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
# **纯文本段标**（跨平台口径，用户 2026-12-14 定）：
# 微信只发纯文本（item_list: {type:1, text_item}），md 的 **加粗**、- 列表、表格
# 全部会塌成裸字并露出星号。所以模板整体改用「纯文本 + 层级字符 + 全角缩进」，
# 所有渠道同一份，不靠渠道侧降级，也不需要两套输出各自验证。
SEC_DONE = "**✅ 新增／修改内容**"
SEC_PENDING = "**❓ 需澄清／确认内容**"
SEC_SELFCHECK = "**质检情况：格式自检 "   # 用户 2026-12-15：自检部分改成备注+无序列表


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


_OVERVIEW_MAX = 200          # 用户 2026-12-17：每部分概述 200 字以内


def _chap_label(ch: str) -> str:
    """「1、业务定义与适用范围」→「业务定义与适用范围」（去掉章号前缀，用于短概述）。"""
    s = re.sub(r"^\s*\d+(?:\.\d+)*\s*[、.．:：]?\s*", "", str(ch or "")).strip()
    return s or str(ch or "").strip()


def _cap_overview(s: str, limit: int = _OVERVIEW_MAX) -> str:
    """概述硬上限：>200 字时在标点处截断并加「…」。"""
    s = (s or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit - 1]
    for p in ("；", "。", "，"):
        i = cut.rfind(p)
        if i >= int(limit * 0.6):
            return cut[:i + 1] + "…"
    return cut + "…"


def render(facts: dict, note: dict, registry_entry: dict, flow: str) -> str:
    """纯函数渲染交付回复（2026-12-17 用户定稿口径：三部分各**一段概述**，不按章节罗列）。

    ① 标题 + 在线文档链接
    ② 新增／修改内容：completed 各项并成**一段**概述（不列章节、不列点）
    ③ 需澄清／确认内容：pending 各项并成**一段**概述（没有就不显示这一段）
    ④ 质检情况：有批注结果取批注（一段概述 + 数字），无批注回退格式自检（一段）
    渲染：md、跨平台；段间空一行；**禁用表格**。
    """
    url = _as_text((registry_entry or {}).get("url"))
    lines = ["**《%s》%s** [打开在线文档](%s)" % (flow, SEC_TITLE, url), ""]

    # ---- ② 新增／修改内容：一段概述（不按章节罗列）----
    _done = _overview_done(note.get("completed") or note.get("summary") or [])
    if _done:
        lines.append(SEC_DONE)
        lines.append(_done)
        lines.append("")

    # ---- ③ 需澄清／确认内容：一段概述（动态显示，空则不显示）----
    _pend = _overview_pending(note.get("pending") or [])
    if _pend:
        lines.append(SEC_PENDING)
        lines.append(_pend)
        lines.append("")

    # ---- ④ 质检情况（一段）----
    lines.append(_selfcheck_line(facts))

    # **去掉连续空行**：动态显示后，空段不输出内容但 lines.append("") 还在，
    # 于是会出现两个连续空行（实测）。这里归一化：最多留一个空行。
    _out, _blank = [], False
    for _ln in lines:
        if not _ln.strip():
            if _blank:
                continue
            _blank = True
        else:
            _blank = False
        _out.append(_ln)
    while _out and not _out[-1].strip():
        _out.pop()
    return "\n".join(_out)


def _overview_done(items) -> str:
    """完成/修改项 → 一段**概述**（≤200 字，2026-12-17 用户：不要流水账、要格式）：
    只报「更新了哪些章」，不再把各章正文拼成长串。"""
    chaps = []
    for it in items:
        if isinstance(it, dict):
            ch = _as_text(it.get("chapter"))
            if ch and ch not in chaps:
                chaps.append(ch)
    if chaps:
        labels = "、".join(_chap_label(c) for c in chaps)
        return _cap_overview("**本次更新 %d 章**：%s；内容已按最新口径重写或更新。" % (len(chaps), labels))
    # 无 chapter 的自由文本 → 拼接后截到 200 字以内
    parts = []
    for it in items:
        ct = _as_text(it.get("content") if isinstance(it, dict) else it).replace("\n", " ").strip()
        ct = ct.rstrip("。；; ")
        if ct and ct not in parts:
            parts.append(ct)
    return _cap_overview(("；".join(parts) + "。") if parts else "")


def _overview_pending(raw) -> str:
    """待澄清/确认项 → 一段**概述**（≤200 字）：只报「需澄清 N 条、需确认 M 条 + 涉及哪些章」。"""
    cl, cf, chaps = [], [], []
    for ch, rows in _collect_pending(raw):
        # 只把「数字编号开头」的当章（如 1、… / 3.1 …）；advisory 的「第 3 步 定稿确认」不是章，不进概述
        if ch and ch not in chaps and re.match(r"^\s*\d", str(ch)):
            chaps.append(ch)
        for r in rows:
            if r.startswith("需澄清："):
                t = r[len("需澄清："):].strip().rstrip("。；; ")
                if t and t not in cl:
                    cl.append(t)
            elif r.startswith("需确认："):
                t = r[len("需确认："):].strip().rstrip("。；; ")
                if t and t not in cf:
                    cf.append(t)
            else:
                t = r.strip().rstrip("。；; ")
                if t and t not in cl:
                    cl.append(t)
    if not cl and not cf:
        return ""
    bits = []
    if cl:
        bits.append("需澄清 %d 条" % len(cl))
    if cf:
        bits.append("需确认 %d 条" % len(cf))
    labels = "、".join(_chap_label(c) for c in chaps) if chaps else "全篇"
    return _cap_overview("**%s**，涉及 %d 章：%s；请逐项确认后定稿。" % ("、".join(bits), len(chaps), labels))


def _group_by_chapter(items):
    """把完成项按章节聚合 -> [(章节, [内容...])]，保持首次出现顺序。"""
    order, bucket = [], {}
    for it in items:
        if isinstance(it, dict):
            ch = _as_text(it.get("chapter"))
            ct = _as_text(it.get("content"))
        else:
            ch, ct = "", _as_text(it)
        ct = ct.replace("\n", " ").strip()
        if not ct:
            continue
        if ch not in bucket:
            bucket[ch] = []
            order.append(ch)
        bucket[ch].append(ct)
    return [(ch, bucket[ch]) for ch in order if bucket.get(ch)]


def _collect_pending(raw):
    """把待澄清项统一成 [(章节, [行...])]。

    一行一件事，**按章节罗列**。来源可以是：
      人在对话中要求的 / 直接动手改后 AI 调整的 / AI 建议的 /
      不清楚不确认的 / 检查出前后歧义需调整的。

    **不要在这里展开「确认标准 / 注意事项 / 确认后 / 不确认」这类长文本**。
    用户 2026-12-14 明确：那是「我对用户说的确认请求」的格式，
    **不是流程专家产品交付回复的格式**。产品回复只按章节罗列问题本身，
    一句话说清「哪个章节、什么问题、需要用户做什么」即可。
    """
    order, bucket = [], {}
    for it in raw:
        if not isinstance(it, dict):
            ch, cl, cf = "", _as_text(it), ""
        else:
            ch = _as_text(it.get("chapter"))
            cl = _as_text(it.get("clarify"))
            cf = _as_text(it.get("confirm"))
        rows = []
        if cl:
            rows.append("需澄清：%s" % cl.replace("\n", " "))
        if cf:
            rows.append("需确认：%s" % cf.replace("\n", " "))
        if not rows:
            continue
        if ch not in bucket:
            bucket[ch] = []
            order.append(ch)
        bucket[ch].extend(rows)
    return [(ch, bucket[ch]) for ch in order if bucket.get(ch)]


def _quality_line(q: dict) -> str:
    """④ 质检情况（M4）—— **取批注结果**，一段概述（2026-12-17 用户要求：不按章节罗列）。

    数字只来自冻结事实 facts["quality"]（批注 state 里的 comment_id 才算发出）；
    没发全判 🔴 并写明几章未发出；不编造。逐章评价与建议只在在线文档的批注里看。
    """
    rows = q.get("rows") or []
    total = int(q.get("total") or len(rows))
    ok = int(q.get("annotated") or 0)
    icon = "🟢" if (total > 0 and ok == total) else "🔴"
    head = "**质检情况：逐章质检批注 %d/%d 章** %s" % (ok, total, icon)
    msg = ("各章质检评价与修改建议已以批注形式发到在线文档对应章节，"
           "请对照批注修改或在批注中提出意见，定稿批准后统一封板（完成全部批注）。")
    if total > 0 and ok < total:
        msg += "有 %d 章批注未发出，请稍后重试。" % (total - ok)
    return head + " " + msg


def _selfcheck_line(facts: dict) -> str:
    """④ 格式自检 —— **只针对格式、文件数量等，不针对具体内容**。

    用户 2026-12-14 明确口径：这一段回答的是「文件形态对不对」，
    不是「内容写得好不好」。内容问题走「待澄清」，不在这里扣分。

    判的是三件事：
      1 七段一级标题齐不齐、表几张、图几张（结构/数量）
      2 3.1 / 7.1 的引用是否只有链接（无概述句、无附录）
      3 图形判据（走线/编号这类**格式**约束）

    铁律：任一子检查**未执行** → 明确报「未跑」并判不合格，**绝不**给百分比。
    """
    # M4：有批注结果时，「质检情况」取批注结果；没有逐章质检批注（quality_items）才回退格式自检。
    q = facts.get("quality") or {}
    if q.get("ran") and (q.get("rows") or []):
        return _quality_line(q)

    spec = facts.get("spec") or {}
    fig = facts.get("figure") or {}
    fmt = facts.get("format") or {}

    not_run = []
    if not spec.get("ran", bool(spec.get("total"))):
        not_run.append("格式自检")
    if not fig.get("ran", bool(fig.get("pass") is not None)):
        not_run.append("图形判据")

    total = int(spec.get("total") or 0)
    passed = int(spec.get("passed") or 0)
    # **定稿留痕类不属于格式自检**（用户 2026-12-14 口径）：
    # spec_check 24 条里 19-23 是流程问题（定稿留痕/RACI/KCP/PPI/支撑文件留痕），
    # 它们该出现在「❓ 需澄清／确认内容」段，不是格式自检的扣分项。
    # 历史缺陷：全算进来，于是末尾挂「🔴 待补：定稿留痕」，
    # 而待澄清段已经说过一遍 —— 用户看到两处重复。
    _HITL = ("定稿留痕", "RACI", "KCP 定稿", "PPI 定稿", "支撑文件（BI/L6/规则）定稿")
    _raw_fails = [f for f in (spec.get("fails") or [])
                  if _as_text((f or {}).get("item") if isinstance(f, dict) else f)]
    fails = []
    for _f in _raw_fails:
        _nm = _as_text(_f.get("item") if isinstance(_f, dict) else _f)
        if any(_k in _nm for _k in _HITL):
            continue
        fails.append(_f)
    _hitl_n = len(_raw_fails) - len(fails)
    # 分母同步扣掉这 5 条，否则百分比永远差着
    total = max(0, total - (5 if total >= 24 else 0))
    passed = max(0, passed - ((5 if int(spec.get("total") or 0) >= 24 else 0) - _hitl_n))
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
        tail = "格式全部符合"
    else:
        names = []
        for f in fails[:4]:
            names.append(_as_text(f.get("item") if isinstance(f, dict) else f))
        if grand_pass < grand_total and not names:
            names.append("未分类失败 %d 项" % (grand_total - grand_pass))
        if ftotal and int(fig.get("fail") or 0) > 0:
            names.append("图形判据 %d/%d" % (int(fpass or 0), ftotal))
        tail = "待补：" + "、".join(names)
    # 分项口径必须写出来：两个数字都对，只是口径不同
    # （格式自检是流程文件结构，图形判据是走线/编号）。
    if ftotal:
        basis = "（格式自检 %d/%d + 图形判据 %d/%d）" % (
            passed, total, int(fpass or 0), ftotal)
    else:
        basis = ""
    # 附带一句形态事实：七段/表/图数量，便于用户一眼核对
    shape = ""
    try:
        _h, _t, _i = fmt.get("heads"), fmt.get("tables"), fmt.get("images")
        if _h is not None:
            shape = " · 七段 %s 个一级标题 / %s 张表 / %s 张图" % (_h, _t, _i)
    except Exception:
        shape = ""
    # 2026-12-17 用户要求：质检情况也是「一段概述」——一行结论 + 口径 + 形态事实（同一段）。
    _head = "**质检情况：格式自检 %d/%d 通过（%d%%）** %s %s" % (
        grand_pass, grand_total, pct, icon, tail)
    _items = []
    if ftotal:
        _items.append("格式自检 %d/%d · 图形判据 %d/%d" % (
            passed, total, int(fpass or 0), ftotal))
    else:
        _items.append("格式自检 %d/%d" % (passed, total))
    if shape:
        _items.append(shape.lstrip(" ·"))
    return _head + " " + "；".join(_items) + "。"


def shape_check(md: str, facts: dict | None = None) -> list[str]:
    """判断回复形状是否合格；返回问题列表（空 = 合格）。全部可机算。"""
    issues: list[str] = []
    if not isinstance(md, str) or not md.strip():
        return ["S0 回复为空"]
    lines = md.splitlines()

    # **S1 四段齐全 → 改为「非空段才要求出现」**（用户 2026-12-15 定「动态显示」）：
    # 没有完成/修改内容，对应的章节连段标都不显示。
    # 所以不能再要求两个段标都在 —— 否则「内容为空」这种合法状态会被判红。
    # 仍要求：**至少有一段有内容**，且自检段必须在（它永远有）。
    if "**质检情况：" not in md:
        issues.append("S1 缺质检情况段：**质检情况：")
    # **两段都空是合法状态**：用户 2026-12-15 要求「没有完成/修改内容，
    # 对应的章节就不需要显示」——那么「既没改动、也没待澄清」时两段都不显示，
    # 只剩标题与自检，这是对的，不该判红。
    # （早先我还加了一条「至少有一段有内容」，那是把「动态显示」理解成「必须非空」，
    # 又变相要求必须有内容，与用户要求相反。已去掉。）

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
    # **口径跟着文案走**：用户 2026-12-15 把自检段从「规范自检：…」单行
    # 改为「**质检情况：格式自检 X/Y 通过（Z%）** + 无序列表」。
    # 正则不自然后全国会漏检（S8 就变成永不判红）。
    # 同时接受新旧两种写法，避免历史产物误报。
    m = (re.search(r"格式自检\s*(\d+)/(\d+) 通过（(\d+)%）", md)
         or re.search(r"规范自检：(\d+)/(\d+) 通过（(\d+)%）", md))
    if m:
        a, b, pct = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if b == 0:
            issues.append("S8 自检分母为 0 却给了百分比（D-1 复现）")
        elif a > b:
            issues.append("S8 自检通过数大于总数")
        elif (a * 100 // b) != pct:
            issues.append("S8 自检百分比与分子分母不一致（%d/%d→%d%%）" % (a, b, pct))


    # S9 正文不得出现「概述句」（用户 2026-12-14 要求删干净）
    #    3.1/7.1 只许「无序列 + 短链接」，不许再写「本流程共 N 个场景…」「明细见…：含…子表」
    for _ph in ("按 L5 活动逐项标注", "明细见", "含文件说明、BI清单", "版本以「文件说明」页登记为准"):
        if _ph in md:
            issues.append("S9 出现概述句：%s" % _ph)
            break

    # S10 两段概述各 ≤200 字（用户 2026-12-17：概述要短、不要流水账）
    _ls = [l.strip() for l in lines]
    for _h in (SEC_DONE, SEC_PENDING):
        if _h in _ls:
            _i = _ls.index(_h) + 1
            _body = []
            while _i < len(lines) and lines[_i].strip():
                _body.append(lines[_i].strip())
                _i += 1
            _txt = " ".join(_body).strip()
            if len(_txt) > _OVERVIEW_MAX:
                issues.append("S10 概述超过 200 字（%s 段 %d 字）" % (_h.strip("*✅❓ "), len(_txt)))

    return issues
