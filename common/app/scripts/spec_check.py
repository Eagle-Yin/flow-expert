# -*- coding: utf-8 -*-
"""流程文件规范自检：按「质量规范 + 文件模板」逐条核，输出通过率与未通过原因。

用法：python scripts/spec_check.py [--docx <路径>]
输出一行 JSON：{"total":12,"passed":11,"rate":92,"fails":[{"item":"...","reason":"..."}]}
每条检查自带判据，不通过时 reason 写人话原因（给业务看，不写代码术语）。
"""
import json, sys, glob, os, argparse, importlib.util
from pathlib import Path
from docx import Document
from docx.oxml.ns import qn
from openpyxl import load_workbook

from _paths import data_dir
PKG = Path(__file__).resolve().parent.parent
CFG = json.loads((data_dir("data") / "doc_content.json").read_text(encoding="utf-8"))
LINKS = json.loads((data_dir("data") / "links.json").read_text(encoding="utf-8"))
_HITL_P = data_dir("data") / "hitl_state.json"
HITL = json.loads(_HITL_P.read_text(encoding="utf-8")) if _HITL_P.exists() else {}

# 支撑文件三页签数据（弦 10）：用于判「BI/L6/业务规则是否有内容」，防止缺口登记虚挂。
_sup_ps = importlib.util.spec_from_file_location("ps", PKG / "scripts" / "parse_support.py")
ps = importlib.util.module_from_spec(_sup_ps); _sup_ps.loader.exec_module(ps)
_SUP_P = PKG / "assets" / "流程支撑文件.xlsx"
if _SUP_P.exists():
    _sup_wb = load_workbook(_SUP_P, data_only=True)
    N_BI = len(ps.parse_sheet(_sup_wb["1、BI清单"], "1、BI清单"))
    N_L6 = len(ps.parse_sheet(_sup_wb["2、L6清单"], "2、L6清单"))
    N_RULE = len(ps.parse_sheet(_sup_wb["3、业务规则"], "3、业务规则"))
else:
    N_BI = N_L6 = N_RULE = 0

spec = importlib.util.spec_from_file_location("pw", PKG / "scripts" / "parse_workbook.py")
pw = importlib.util.module_from_spec(spec); spec.loader.exec_module(pw)
WB = load_workbook(PKG / "assets" / "流程文件模版.xlsx", data_only=True)
SCENE = pw.parse_scene(WB["流程场景清单"])
N_ACT = len(SCENE["activities_definition"])
N_SCENE = len(SCENE["scenes"])
N_ROLE = len(pw.parse_simple(WB["流程角色职责"], pw.SIG_ROLE,
                             ["seq", "role_name", "duties", "position", "authorization"], "流程角色职责"))
N_L5 = len(pw.parse_simple(WB["L5活动说明"], pw.SIG_L5,
                           ["code", "name", "description", "role", "input", "output"], "L5活动说明"))
N_KPI = len(pw.parse_simple(WB["流程绩效指标"], pw.SIG_KPI,
                            ["seq", "name", "definition", "purpose", "target", "role", "type", "formula",
                             "scope", "frequency", "dimension", "unit", "maturity", "source"], "流程绩效指标"))


def ptext(p):
    """段落全文：含段内超链接的文字（p.text 不含超链接里的 run）。"""
    return "".join(t.text or "" for t in p._p.iter(qn("w:t"))).strip()


def plink(d, p):
    """段落里第一个超链接的目标地址。"""
    for hl in p._p.iter(qn("w:hyperlink")):
        rel = d.part.rels.get(hl.get(qn("r:id")) or "")
        if rel is not None and getattr(rel, "target_ref", ""):
            return rel.target_ref
    return ""


def check(docx_path):
    d = Document(docx_path)
    paras = [ptext(p) for p in d.paragraphs]
    text = "\n".join(paras)
    tables = d.tables
    fails = []
    warns = []                           # 提示级：不阻断出稿，仅登记（逐步定稿未逐位、支撑文件数据缺口）
    total = [0]                          # 分母随 add() 调用次数走，不写死（AC-13）

    def add(item, ok, reason):
        total[0] += 1
        if not ok:
            fails.append({"item": item, "reason": reason})

    def warn(item, reason):
        """提示级判据：不进入 total/fails，仅登记进 warns。"""
        warns.append({"item": item, "reason": reason})

    # 1 七段结构齐全
    heads = ["1、业务定义与适用范围", "2、关键风险控制点", "3、业务流程设计",
             "4、流程角色职责", "5、L5活动说明", "6、流程绩效指标", "7、支撑文件"]
    miss = [h for h in heads if h not in text]
    add("七段结构齐全", not miss, "缺章节：%s" % "、".join(miss) if miss else "")

    # 2 章节号连续，无跳号重复
    import re
    tops = [int(m.group(1)) for m in (re.match(r"^(\d)、", x) for x in paras) if m]
    add("章节号连续", tops == [1, 2, 3, 4, 5, 6, 7], "一级章节实际为：%s" % (tops or "无"))

    # 3 第1章业务定义与适用范围都有正文
    i1 = next((k for k, x in enumerate(paras) if x.startswith("1、业务定义")), -1)
    body1 = [x for x in paras[i1 + 1:i1 + 4] if x] if i1 >= 0 else []
    add("业务定义与适用范围完整", len(body1) >= 2, "第1章正文不足两段（业务定义、适用范围各一段）")

    # 4 关键风险控制点 = 第 2 章 4 列表格（活动编号/活动名称/质量与风险控制要求/配套PPI），
    #   行数 = risk_controls 数，列名逐字匹配（2026-12-10 KCP 由 bullet 改为表格的新模板）。
    kcp_t = next((t for t in tables if [c.text.strip() for c in t.rows[0].cells] ==
                  ["活动编号", "活动名称", "质量与风险控制要求", "配套PPI"]), None)
    ok4 = (kcp_t is not None and len(kcp_t.rows) - 1 == len(CFG["risk_controls"]))
    _kcp_reason = (
        "第 2 章缺少「活动编号/活动名称/质量与风险控制要求/配套PPI」四列的关键风险控制点表格"
        if kcp_t is None else
        "关键风险控制点表格行数 %d 与风险控制点 %d 不一致" % (len(kcp_t.rows) - 1, len(CFG["risk_controls"]))
    )
    add("风险控制点完整", ok4, _kcp_reason)

    # 5 场景清单为在线表引用，不内嵌宽表
    sc_url = LINKS["files"]["流程场景清单"]["url"]
    has_ref = any(plink(d, p) == sc_url for p in d.paragraphs)
    # 3.1 与 3.2 之间若还夹着表格，说明场景清单仍是内嵌宽表
    seq, in31 = [], False
    for blk in d.iter_inner_content():
        t = getattr(blk, "text", None)
        if t is not None:
            if t.strip().startswith("3.1"): in31 = True
            elif t.strip().startswith("3.2"): in31 = False
            continue
        if in31: seq.append(len(blk.columns))
    ok5 = has_ref and not seq
    add("场景清单引用在线表", ok5,
        "" if ok5 else ("3.1 没有指向在线场景清单的链接" if not has_ref
                        else "3.1 仍内嵌 %d 列宽表，应按模板改为引用" % max(seq)))

    # 6 场景清单无图例说明（2026-12-08 定：删图例）
    in31, has_legend = False, False
    for p in d.paragraphs:
        t = ptext(p)
        if t.startswith("3.1"): in31 = True
        elif t.startswith("3.2"): in31 = False
        elif in31 and "图例" in t: has_legend = True
    add("场景清单无图例说明", not has_legend, "3.1 场景清单章节含「图例」说明段，按 2026-12-08 口径删除")

    # 7 流程图是技能生成的原图
    figs = [p for p in (data_dir("figures")).glob("3.2*") if p.suffix.lower() in (".png", ".jpg", ".jpeg")]
    add("流程图在位且为原图", bool(figs) and len(d.inline_shapes) >= 1,
        "figures/ 下没有 3.2 流程图，或文档里没有嵌入图片")

    # 8 角色职责表与模板一致
    role_t = next((t for t in tables if [c.text.strip() for c in t.rows[0].cells][:2] == ["序号", "角色名称"]), None)
    ok = role_t is not None and len(role_t.rows) - 1 == N_ROLE
    add("角色职责表与模板一致", ok,
        "找不到角色职责表，或行数 %s≠模板 %d" % (len(role_t.rows) - 1 if role_t else "无", N_ROLE))

    # 9 L5活动说明表与场景清单一致
    l5_t = next((t for t in tables if [c.text.strip() for c in t.rows[0].cells][:2] == ["编号", "活动名称"]), None)
    ok = l5_t is not None and len(l5_t.rows) - 1 == N_L5
    add("L5活动说明与场景清单一致", ok,
        "找不到 L5 活动表，或行数 %s≠场景清单 %d 项活动" % (len(l5_t.rows) - 1 if l5_t else "无", N_L5))

    # 10 活动说明输出列=输入列宽（表缺失或列不够也判红，保持 total 恒等于判据数，不因条件跳过而漂移）
    if l5_t is not None and len(l5_t.columns) >= 6:
        _ok10, _r10 = l5_t.columns[4].width == l5_t.columns[5].width, \
            "输出列宽 %d ≠ 输入列宽 %d" % (l5_t.columns[5].width, l5_t.columns[4].width)
    else:
        _ok10, _r10 = False, "找不到 L5 活动表或其列数不足 6，无法核对输出/输入列宽"
    add("活动说明输出列=输入列宽", _ok10, _r10)

    # 11 绩效指标表与模板一致
    kpi_t = next((t for t in tables if len(t.columns) == 14), None)
    ok = kpi_t is not None and len(kpi_t.rows) - 1 == N_KPI
    add("绩效指标表与模板一致", ok,
        "找不到 14 列绩效指标表，或行数 %s≠模板 %d" % (len(kpi_t.rows) - 1 if kpi_t else "无", N_KPI))

    # 12 绩效指标表列宽 = 用户手调固定的标准比例（WIDTHS_KPI，px÷47.2 反推 cm），不再按内容动态算；
    #    旧的「计算公式列==指标定义列宽」口径已随列宽固定标准废弃（两列本就不等：191 vs 179 px）。
    #    判据改为「列宽落在固定标准附近（按版心缩放后）」，列数不足也判红，保持 total 恒等于判据数。
    if kpi_t is not None and len(kpi_t.columns) == 14:
        _tw_spec = importlib.util.spec_from_file_location("tw", PKG / "scripts" / "table_widths.py")
        _tw = importlib.util.module_from_spec(_tw_spec); _tw_spec.loader.exec_module(_tw)
        _expect = _tw.px2cm(_tw.WIDTHS_KPI, _tw.LAND_CM)
        _got = [round(c.width.cm, 2) for c in kpi_t.columns]
        _ok12 = all(abs(g - e) < 0.05 for g, e in zip(_got, _expect))
        _deviated = [
            (i + 1, round(_got[i], 2), round(_expect[i], 2))
            for i in range(len(_got))
            if abs(_got[i] - _expect[i]) >= 0.05
        ]
        _r12 = "绩效指标表有 %d 列宽偏离固定标准（列号：实际/标准 cm）%s" % (
            len(_deviated),
            "；".join("第%d列 %s/%s" % d for d in _deviated[:5]),
        )
    else:
        _ok12, _r12 = False, "找不到 14 列绩效指标表，无法核对列宽标准"
    add("绩效指标列宽符合固定标准", _ok12, _r12)

    # 13 7.1 只留流程支撑文件一条链接（场景清单在 3.1，版本在文件说明页签）
    sup = LINKS["files"]["流程支撑文件"]
    ch7, inn = [], False
    for p in d.paragraphs:
        if ptext(p).startswith("7、支撑文件"):
            inn = True
            continue
        if inn:
            ch7.append(p)
    links7 = [plink(d, p) for p in ch7 if plink(d, p)]
    # 新模板有 7.2 制度支撑文件 → 第 7 章可另有一条制度文件链接（旧口径只许一条）
    _ok13 = bool(links7) and links7[0] == sup["url"] and len(links7) <= 2
    add("7.1 只留流程支撑文件", _ok13,
        "第 7 章链接为 %s，应含流程支撑文件链接（7.2 制度支撑文件可另有一条）" % (links7 or "无"))

    # 14 链接用无序列表（2026-12-08 定）
    link_paras = [p for p in d.paragraphs if plink(d, p) in (sc_url, sup["url"])]
    add("链接用无序列表", bool(link_paras) and all(ptext(p).startswith("•") for p in link_paras),
        "3.1/7.1 链接未用无序列表（• 前缀）呈现")

    # 15 适用范围不用否定式口径
    scope = CFG.get("scope", "")
    add("适用范围不用否定式", "不适用" not in scope and "不在本流程范围内" not in scope,
        "适用范围含否定式表述（如「不适用／不在本流程范围内」），按口径改为正面描述")

    # 16 文档版本号与支撑文件一致
    ver = CFG.get("doc_version", "")
    add("版本登记一致", LINKS.get("doc_version") == ver and bool(ver),
        "流程文件版本登记的 %s 与内容配置 %s 不一致" % (LINKS.get("doc_version"), ver))

    # 17 标题层级：一级/二级标题成体系，飞书才自动生成大纲（目录）。
    #    二级标题 4 个：3.1 场景清单 / 3.2 设计图 / 7.1 支撑文件 / 7.2 制度支撑文件
    #    （KCP 2026-12-10 改表格后，第 2 章不再有 2.x 二级标题，故 n2 由 6 降为 4）。
    hs = [(p.style.name if p.style is not None else "", ptext(p)) for p in d.paragraphs if ptext(p)]
    n1 = len([1 for s_, _ in hs if s_ in ("Heading 1", "标题 1", "Heading1")])
    n2 = len([1 for s_, _ in hs if s_ in ("Heading 2", "标题 2", "Heading2")])
    add("标题层级与大纲", n1 == 7 and n2 >= 4,
        "一级标题 %d 个（应为 7）、二级标题 %d 个（应 ≥4），层级不足飞书生成不了目录" % (n1, n2))

    # 18 正文不重复标题与版本行（飞书文档标题已承担）
    first = next((x for x in paras if x), "")
    add("正文不重复标题", first.startswith("1、"),
        "正文首段是「%s」，应以「1、业务定义与适用范围」开头" % first[:24])

    # 19 定稿留痕：第 3 步（定义+场景+图）必须取得用户明确确认并留痕（八步反自欺第 1 条，唯一强制卡点，阻断级）
    st3 = (HITL.get("step3_confirmed") or {}) if isinstance(HITL, dict) else {}
    ok19 = bool(HITL) and (st3.get("confirmed") is True
                           and bool(str(st3.get("confirm_by") or "").strip())
                           and bool(str(st3.get("confirmed_at") or "").strip())
                           and isinstance(st3.get("scope"), list) and bool(st3.get("scope")))
    # **理由写成人话**：用户 2026-12-14 明确「生产环境下的定稿是必须的，
    # 但我更关注的是用户能否看懂」。原本文案是
    #   「confirmed=False 确认人= 时间= 范围=」
    # —— 那是给开发看的，用户看不出「我要做什么」。
    # 现在改成：说清缺什么、找谁签、签完会怎样。
    if ok19:
        _r19 = ""
    elif not HITL:
        _r19 = "还没有定稿确认记录：业务定义、场景清单、流程图这三项需要业务定稿人确认后才能作为定稿"
    else:
        _miss = []
        if st3.get("confirmed") is not True:
            _miss.append("尚未确认")
        if not str(st3.get("confirm_by") or "").strip():
            _miss.append("缺确认人")
        if not str(st3.get("confirmed_at") or "").strip():
            _miss.append("缺确认时间")
        if not (isinstance(st3.get("scope"), list) and st3.get("scope")):
            _miss.append("缺确认范围")
        _r19 = ("业务定义、场景清单、流程图这三项还没签完（%s）；"
                "请业务定稿人确认后补齐，签完这一项即转为全通过"
                % "、".join(_miss))
    add("定稿留痕", ok19, _r19)

    # 20-23 逐步定稿：角色职责/KCP/PPI/支撑文件四类产物，在 step3 已过的基础上逐步留痕（提示级，不阻断出稿）。
    # 判据只验留痕结构完整（confirmed==true 时三字段必须齐），不验内容真伪；confirmed==false 报提示，不算红。
    # 每条判据单一 add( 调用点（三元表达式算 ok/reason），与 E25 正则计数精确对齐。
    _st4 = (HITL.get("step4_confirmed") or {}) if isinstance(HITL, dict) else {}
    _ok4 = not (_st4.get("confirmed") is True and not (bool(str(_st4.get("confirm_by") or "").strip())
                 and bool(str(_st4.get("confirmed_at") or "").strip())
                 and isinstance(_st4.get("scope"), list) and bool(_st4.get("scope"))))
    add("角色职责（RACI）定稿留痕完整", _ok4,
        "角色职责（RACI）定稿：confirmed=True 但确认人/时间/范围不齐")
    if _st4.get("confirmed") is not True:
        warn("角色职责（RACI）定稿", "尚未取得确认（step3 已过后可逐步定稿，当前未置 true）")

    _st5 = (HITL.get("step5_confirmed") or {}) if isinstance(HITL, dict) else {}
    _ok5 = not (_st5.get("confirmed") is True and not (bool(str(_st5.get("confirm_by") or "").strip())
                 and bool(str(_st5.get("confirmed_at") or "").strip())
                 and isinstance(_st5.get("scope"), list) and bool(_st5.get("scope"))))
    add("KCP 定稿留痕完整", _ok5, "KCP 定稿：confirmed=True 但确认人/时间/范围不齐")
    if _st5.get("confirmed") is not True:
        warn("KCP 定稿", "尚未取得确认（step3 已过后可逐步定稿，当前未置 true）")

    _st6 = (HITL.get("step6_confirmed") or {}) if isinstance(HITL, dict) else {}
    _ok6 = not (_st6.get("confirmed") is True and not (bool(str(_st6.get("confirm_by") or "").strip())
                 and bool(str(_st6.get("confirmed_at") or "").strip())
                 and isinstance(_st6.get("scope"), list) and bool(_st6.get("scope"))))
    add("PPI 定稿留痕完整", _ok6, "PPI 定稿：confirmed=True 但确认人/时间/范围不齐")
    if _st6.get("confirmed") is not True:
        warn("PPI 定稿", "尚未取得确认（step3 已过后可逐步定稿，当前未置 true）")

    _st7 = (HITL.get("step7_confirmed") or {}) if isinstance(HITL, dict) else {}
    _ok7 = not (_st7.get("confirmed") is True and not (bool(str(_st7.get("confirm_by") or "").strip())
                 and bool(str(_st7.get("confirmed_at") or "").strip())
                 and isinstance(_st7.get("scope"), list) and bool(_st7.get("scope"))))
    add("支撑文件（BI/L6/规则）定稿留痕完整", _ok7, "支撑文件（BI/L6/规则）定稿：confirmed=True 但确认人/时间/范围不齐")
    if _st7.get("confirmed") is not True:
        warn("支撑文件（BI/L6/规则）定稿", "尚未取得确认（step3 已过后可逐步定稿，当前未置 true）")

    # 25 支撑文件三页签内容判据（弦 10）：BI/L6/业务规则不得只留表头。
    # L6 可从定稿图+L5 推导（已有）；BI/业务规则是业务知识（数据脚本承载，见 gen_employee_move_tables.py），
    # 判据只验「三页签都有内容」，不验内容业务正确性。三页签任一为空 → 判红（支撑文件断裂即事实源不一致）。
    add("支撑文件三页签有内容", N_BI > 0 and N_L6 > 0 and N_RULE > 0,
        "支撑文件三页签内容缺失：BI 清单 %d 行、L6 清单 %d 行、业务规则 %d 行（至少一页签只留表头）"
        % (N_BI, N_L6, N_RULE))

    passed = total[0] - len(fails)
    return {"total": total[0], "passed": passed, "rate": int(round(passed * 100.0 / total[0])),
            "fails": fails, "warns": warns, "docx": os.path.basename(docx_path),
            "blocks": len(paras) + len(tables)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--docx", default="")
    a = ap.parse_args()
    path = a.docx
    if not path:
        # 出稿产物可能落在 rendered/ 也可能落在 output/（doc_build 默认写 output/）。
        # 只认 rendered/ 会造出「明明出了稿却说 rendered 下没有 docx」的假失败。
        _cands = []
        for _sub in ("rendered", "output"):
            _cands += glob.glob(str(data_dir(_sub) / "*.docx"))
        # doc_publish 出稿先写 output/.build/，只有 localfs 后端会再复制到 output/。
        # feishu 后端不复制，于是跨链路自检结果不一致：
        #   localfs → spec_check 找到 output/xxx.docx → 能自检
        #   feishu  → 只能找到 output/.build/xxx.docx（不在 glob 里）→ 报「未执行」
        # 同一份数据两条链路结论不同，这是缺陷。把 .build 也纳入扫描。
        _cands += glob.glob(str(data_dir("output") / ".build" / "*.docx"))
        cands = sorted(_cands, key=os.path.getmtime)
        if not cands:
            # 统一错误契约（D-3）：前置条件不满足时给出结构化、可机读的否定结论，
            # 不能只丢一个 error 字符串——否则上层无法区分「没产物」与「检查失败」，
            # 会退化成「0/0 通过（100%）」这类假数字。
            print(json.dumps({"ok": False, "ran": False,
                              "reason": "前置条件不满足：rendered/ 与 output/ 下都没有 docx",
                              "hint": "先出稿（doc_build 或 render_docx.py -o <路径>.docx）再自检"},
                             ensure_ascii=False))
            sys.exit(2)
        path = cands[-1]
    rep = check(path)
    (data_dir("data") / "spec_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(rep, ensure_ascii=False))
