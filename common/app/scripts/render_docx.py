# -*- coding: utf-8 -*-
"""
按《流程文件模版.docx》固定结构生成正式流程文件（docx）
数据来源：
  assets/流程文件模版.xlsx   场景清单 / 角色职责 / L5活动 / 绩效指标
  data/doc_content.json     第1章正文、第2章风险控制、7.2制度文件等固定文本
  data/links.json           7.1 支撑文件链接与版本
用法：python3 scripts/render_docx.py -o rendered/流程文件.docx
"""
import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
import json, sys, argparse, importlib.util
import os
from pathlib import Path
from docx import Document
from docx.shared import Pt, Cm, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_ALIGN_VERTICAL
from docx.enum.section import WD_ORIENT
from docx.oxml.ns import qn

# Windows GBK 控制台：stdout 遇不可编码字符（如 ↔）会 UnicodeEncodeError 崩溃，
# 导致后续 _refresh_figure 永远跑不到。统一 UTF-8 + 降级替换，与 sandbox_test 一致。
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(errors="replace")
    except Exception:
        pass
from docx.oxml import OxmlElement

from _paths import data_dir, data_root
PKG = Path(__file__).resolve().parent.parent
CFG = json.loads((data_dir("data") / "doc_content.json").read_text(encoding="utf-8"))
LINKS = json.loads((data_dir("data") / "links.json").read_text(encoding="utf-8"))
# ─────────────────────────────────────────────────────────────
# 出稿原则：**能出就出，问题随稿走**。
# 校验不达标时不拒绝产出，而是照常出稿、并在文档末尾附「质量提示」章节，
# 逐条写明哪里不一致、按什么规则、建议怎么改。理由（方法论原文）：
#   · 「后续阶段的提问不拒绝，只预告」
#   · 「不许停摆等确认——假设必须留在待澄清清单，可被随时推翻」
# 拒绝出稿等于让人无法开展工作；文档本身才是可讨论、可修订的载体。
# ─────────────────────────────────────────────────────────────
ADVISORY: list = []          # 质量提示：不影响出稿，逐条写进文档末尾


def advise(kind: str, items) -> None:
    """登记一条质量提示。kind=环节名，items=具体问题列表。"""
    items = [str(x).strip() for x in (items or []) if str(x).strip()]
    if items:
        ADVISORY.append({"kind": kind, "items": items})


_HITL_P = data_dir("data") / "hitl_state.json"
HITL = json.loads(_HITL_P.read_text(encoding="utf-8")) if _HITL_P.exists() else {}
STREAM = CFG["l4_name"][:-2] if CFG["l4_name"].endswith("流程") else CFG["l4_name"]  # 在线表名前缀：流程名不带“流程”

# 数据自洽校验：doc_content.json 是**一条流程一份**的数据文件。
# 换流程时必须连正文（biz_definition / scope / risk_controls）一起换，
# 只改 l4_name 会产出一份**混着两条流程内容**的稿。
# 实测事故：把 l4_name 改成另一条流程、正文没动，产品照样出稿并报 ok=true，
# 结果文档标题是 A 流程、第 1 章正文写的却是 B 流程的定义 —— 判据全绿也拦不住。
# 这里做一次显式校验，把矛盾写进 ADVISORY（能出就出，但必须让评审人看到）。
_CFG_TITLE = CFG.get("doc_title") or ""
_L4 = CFG["l4_name"]
if _CFG_TITLE and _L4 and _CFG_TITLE not in _L4 and _L4 not in _CFG_TITLE:
    print("数据自洽告警：doc_title=%r 与 l4_name=%r 不一致" % (_CFG_TITLE, _L4),
          file=sys.stderr)
_BIZ = (CFG.get("biz_definition") or "").strip()
if _BIZ and _L4:
    # 正文首句通常以「<流程主体>是…」开头，取前 12 字与流程名比对，
    # 完全对不上就提示：很可能是换了 l4_name 但没换正文。
    _head = _BIZ[:12]
    _stem = _L4[:-2] if _L4.endswith("流程") else _L4
    _tokens = [w for w in (_stem[:2], _stem[:3], _stem[:4]) if w]
    if _tokens and not any(w in _head for w in _tokens):
        print("数据自洽告警：第 1 章正文开头 %r 与流程名 %r 不像同一流程"
              % (_head, _L4), file=sys.stderr)
        # 同时写进文档末尾「质量提示」—— 光打 stderr 评审人看不到。
        advise("数据自洽", [
            "第 1 章正文开头是「%s…」，与本次流程名「%s」不像同一流程。" % (_head, _L4),
            "doc_content.json 是一条流程一份的数据文件；换流程时需连正文"
            "（biz_definition / scope / risk_controls）一起换，不能只改 l4_name。",
        ])

spec = importlib.util.spec_from_file_location("pw", PKG / "scripts" / "parse_workbook.py")
pw = importlib.util.module_from_spec(spec); spec.loader.exec_module(pw)
from openpyxl import load_workbook
WB = load_workbook(PKG / "assets" / "流程文件模版.xlsx", data_only=True)
SCENE = pw.parse_scene(WB["流程场景清单"])
ROLES = pw.parse_simple(WB["流程角色职责"], pw.SIG_ROLE,
                        ["seq","role_name","duties","position","authorization"], "流程角色职责")
L5 = pw.parse_simple(WB["L5活动说明"], pw.SIG_L5,
                     ["code","name","description","role","input","output"], "L5活动说明")

_spec5 = importlib.util.spec_from_file_location("l5s", PKG / "scripts" / "l5_spec.py")
l5s = importlib.util.module_from_spec(_spec5); _spec5.loader.exec_module(l5s)
_l5_fails = l5s.check(L5, flow_name=CFG["l4_name"])
advise("L5 活动说明", _l5_fails)      # 上下游/开始结束/主辅责不合规：照出稿，末尾提示
_specf = importlib.util.spec_from_file_location("figs", PKG / "scripts" / "fig_spec.py")
figs = importlib.util.module_from_spec(_specf); _specf.loader.exec_module(figs)
_fp, _fspec = figs.find_spec(data_root(), CFG["l4_name"])
if not _fp:
    # 弦 5：spec 不存在（新流程）时，从场景清单勾选矩阵 + L5 自动推导流程图骨架，
    # 不靠人工手画 spec（PRD §九之二「能从数据推出来的必须由出稿路径自动推导」）。
    # 骨架只含泳道/活动节点/主干边/结束落点/上下游 ext；evt/and/循环/多角色副本是 L5 自然语言
    # 语义，硬解析会造出错图，须由人机协同补边。骨架落盘后即停，不做图文对账、不出稿——
    # 骨架是「补边的起点」，不是「可出稿的终稿」，继续出稿会被 fig_spec 第 4 条误判阻断。
    _ssk = importlib.util.spec_from_file_location("ssk", PKG / "scripts" / "spec_sketch.py")
    ssk = importlib.util.module_from_spec(_ssk); _ssk.loader.exec_module(ssk)
    _model = dict(SCENE); _model["flow_name"] = CFG["l4_name"]
    _sketch = ssk.build_sketch(_model, L5)
    # 骨架落在**数据根**的 spec/，绝不写代码根（见 DEV-DEPLOY-SEPARATION.md）
    _sk_spec = data_dir("spec")
    _sk_spec.mkdir(parents=True, exist_ok=True)
    _fp = _sk_spec / ("3.2-%s.json" % STREAM)
    _fp.write_text(json.dumps(_sketch, ensure_ascii=False, indent=1), encoding="utf-8")
    # 骨架只含泳道/活动/主干边，缺 evt/and/循环/多角色副本 —— 这些补齐由人机协同做。
    # **但文档照常出**：图章用当前骨架先画，其余六章完整产出，末尾提示补边。
    # 「缺边」是可以看着文档讨论的问题，不是拒绝交付的理由。
    _fspec = _sketch
    advise("3.2 流程图", [
        "流程图由场景清单 + L5 自动推导了骨架，已落盘：%s" % _fp.name,
        "骨架缺「判断分支/并行/循环/多角色协同」等语义边，图章按骨架绘制。",
        "补齐边后重出即可；不影响其余章节评审。",
    ])


# 弦 9 前置闸：下游推导（角色副本/KCP/图文对账/KCP↔PPI/支撑文件）必须以「定稿图」为唯一依据，
# 而定稿图 = find_spec 命中 + step3_confirmed 已确认。第 3 步未确认即停在角色推导之前，不推导下游。
_st3 = (HITL.get("step3_confirmed") or {}) if isinstance(HITL, dict) else {}
_step3_ok = bool(HITL) and (_st3.get("confirmed") is True
                            and bool(str(_st3.get("confirm_by") or "").strip())
                            and bool(str(_st3.get("confirmed_at") or "").strip())
                            and isinstance(_st3.get("scope"), list) and bool(_st3.get("scope")))
if not _step3_ok:
    # 定稿确认属**流程留痕**，不阻断出稿。文档照常产出，末尾提示「本稿口径待确认」。
    _why = []
    if not (_st3.get("confirmed") is True):
        _why.append("未取得确认")
    else:
        for _k, _lab in (("confirm_by", "确认人"), ("confirmed_at", "确认时间"), ("scope", "确认范围")):
            if not _st3.get(_k):
                _why.append("缺%s" % _lab)
    advise("第 3 步 定稿确认",
           ["当前稿件的「定义+场景+图」%s。" % "、".join(_why or ["状态不详"]),
            "稿件已按现有数据完整产出，可直接评审；确认后建议重出一次并留痕。"])

_sr = importlib.util.spec_from_file_location("sroles", PKG / "scripts" / "spec_roles.py")
sroles = importlib.util.module_from_spec(_sr); _sr.loader.exec_module(sroles)
sroles.build(_fp, L5)                       # 多个角色协同的活动，副本与虚线框由责任角色推出，不手点
_sk = importlib.util.spec_from_file_location("skcp", PKG / "scripts" / "spec_kcp.py")
skcp = importlib.util.module_from_spec(_sk); _sk.loader.exec_module(skcp)
skcp.build(_fp, CFG["risk_controls"])        # 关键风险控制点活动打 KCP 标记（红框浅红底），由风险清单推出
_fp, _fspec = figs.find_spec(data_root(), CFG["l4_name"])
_fig_fails = figs.check(L5, _fspec, flow_name=CFG["l4_name"], risk_controls=CFG["risk_controls"])
advise("3.2 图与活动说明对账", _fig_fails)   # 编号/泳道/标记对不上：照出稿，末尾提示
KPI = pw.parse_simple(WB["流程绩效指标"], pw.SIG_KPI,
                      ["seq","name","definition","purpose","target","role","type","formula",
                       "scope","frequency","dimension","unit","maturity","source"], "流程绩效指标")
_skpi = importlib.util.spec_from_file_location("skpi", PKG / "scripts" / "spec_kpi.py")
skpi = importlib.util.module_from_spec(_skpi); _skpi.loader.exec_module(skpi)
_kpi_hard, _kpi_soft = skpi.check(CFG["risk_controls"], KPI)
advise("KCP↔PPI 绑定", _kpi_hard)   # 每 KCP 至少 1 个可复算 PPI：照出稿，末尾提示
if _kpi_soft:                     # 存量未补 kpi 字段：提示不阻断，待业务补绑后升级为阻断
    print(json.dumps({"warn": "KCP↔PPI 绑定待补全", "items": _kpi_soft}, ensure_ascii=False))

FONT = "宋体"
def set_run(run, size=10.5, bold=False, color=None):
    run.font.size = Pt(size); run.font.bold = bold; run.font.name = FONT
    run._element.rPr.rFonts.set(qn('w:eastAsia'), FONT)
    if color: run.font.color.rgb = color

def para(doc, text, size=10.5, bold=False, align=None, space_after=4, indent=False):
    p = doc.add_paragraph()
    if align is not None: p.alignment = align
    p.paragraph_format.space_after = Pt(space_after)
    p.paragraph_format.line_spacing = 1.15
    if indent: p.paragraph_format.first_line_indent = Pt(size * 2)
    r = p.add_run(text); set_run(r, size, bold)
    return p

HSTYLE = {1: ("Heading 1", 15), 2: ("Heading 2", 12), 3: ("Heading 3", 10.5)}
def heading(doc, text, level=1):
    """用 Word 内置标题样式：导入飞书后自动成为一级/二级/三级标题块，文档大纲即目录。"""
    style, size = HSTYLE[level]
    p = doc.add_paragraph(style=style)
    p.paragraph_format.space_before = Pt(10 if level == 1 else 6)
    p.paragraph_format.space_after = Pt(4)
    r = p.add_run(text); set_run(r, size, True, RGBColor(0, 0, 0))
    return p

from docx.opc.constants import RELATIONSHIP_TYPE as RT
def hyperlink(p, url, text, size=10):
    """段内超链接：显示文字是标题，不是长网址。"""
    r_id = p.part.relate_to(url, RT.HYPERLINK, is_external=True)
    hl = OxmlElement("w:hyperlink"); hl.set(qn("r:id"), r_id)
    r = p.add_run(text); set_run(r, size, color=RGBColor(0x05, 0x63, 0xC1))
    r.font.underline = True
    p._p.remove(r._r); hl.append(r._r); p._p.append(hl)
    return p

def cell_text(cell, text, size=8.5, bold=False, center=False, shade=False, valign=None):
    cell.text = ""
    ps = str(text or "").split("\n")
    for i, seg in enumerate(ps):
        p = cell.paragraphs[0] if i == 0 else cell.add_paragraph()
        p.paragraph_format.space_after = Pt(0); p.paragraph_format.line_spacing = 1.0
        if center: p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(seg); set_run(r, size, bold)
    if valign is not None:
        # 垂直对齐：top=居上 / center=居中（python-docx WD_ALIGN_VERTICAL）
        cell.vertical_alignment = {"top": WD_ALIGN_VERTICAL.TOP,
                                   "center": WD_ALIGN_VERTICAL.CENTER,
                                   "bottom": WD_ALIGN_VERTICAL.BOTTOM}.get(valign)
    if shade:
        tcPr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement('w:shd'); shd.set(qn('w:fill'), 'D9E2F3'); tcPr.append(shd)

from docx.enum.section import WD_SECTION

# 列宽标准唯一事实源：scripts/table_widths.py（render_docx 出稿、spec_check 校验、feishu_sync 同步共用）
_spec_tw = importlib.util.spec_from_file_location("tw", PKG / "scripts" / "table_widths.py")
_tw = importlib.util.module_from_spec(_spec_tw); _spec_tw.loader.exec_module(_tw)
AVAIL_CM = _tw.AVAIL_CM
LAND_CM = _tw.LAND_CM
WIDTHS_KCP = _tw.WIDTHS_KCP
WIDTHS_ROLES = _tw.WIDTHS_ROLES
WIDTHS_L5 = _tw.WIDTHS_L5
WIDTHS_KPI = _tw.WIDTHS_KPI
_px2cm = _tw.px2cm
# 对齐标准（水平居中列集合 + 垂直对齐），与列宽同源唯一事实源 table_widths.py
CENTER_ROLES = _tw.CENTER_ROLES
CENTER_L5 = _tw.CENTER_L5
CENTER_KPI = _tw.CENTER_KPI
VALIGN_ROLES = _tw.VALIGN_ROLES
VALIGN_L5 = _tw.VALIGN_L5
VALIGN_KPI = _tw.VALIGN_KPI
VALIGN_KCP = _tw.VALIGN_KCP

def new_section(doc, landscape=False):
    sec = doc.add_section(WD_SECTION.NEW_PAGE)
    if landscape:
        sec.orientation = WD_ORIENT.LANDSCAPE
        sec.page_width, sec.page_height = Cm(29.7), Cm(21.0)
        sec.left_margin = sec.right_margin = Cm(1.8)
        sec.top_margin = sec.bottom_margin = Cm(1.6)
    else:
        sec.orientation = WD_ORIENT.PORTRAIT
        sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
        sec.left_margin = sec.right_margin = Cm(1.8)
        sec.top_margin = sec.bottom_margin = Cm(2.0)
    return sec
def fix_layout(t, widths_cm):
    """固定列宽：写 tblGrid + tblLayout=fixed，否则 Word 会按内容自动重排"""
    tblPr = t._tbl.tblPr
    layout = OxmlElement('w:tblLayout'); layout.set(qn('w:type'), 'fixed'); tblPr.append(layout)
    tblW = OxmlElement('w:tblW'); tblW.set(qn('w:w'), str(int(sum(widths_cm) * 567))); tblW.set(qn('w:type'), 'dxa')
    tblPr.append(tblW)
    grid = t._tbl.tblGrid
    for i, gc in enumerate(grid.findall(qn('w:gridCol'))):
        if i < len(widths_cm):
            gc.set(qn('w:w'), str(int(widths_cm[i] * 567)))
    for row in t.rows:
        for i, w in enumerate(widths_cm):
            if i < len(row.cells):
                row.cells[i].width = Cm(w)
def dw(s):
    """显示宽度：中文按 2、其余按 1 计。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in str(s or ""))

def auto_widths(values, cols, page_cm, min_cm=1.0, max_cm=9.5, k=0.19, pairs=()):
    """按每列最长内容分配列宽：长的列宽、短的列窄，总量锁在版心内。pairs=成对列等宽（取较长者）。"""
    raw = []
    for c in range(cols):
        m = max([max([dw(ln) for ln in (r[c] if len(r) > c else "").split("\n")] or [0])
                 for r in values] + [2])
        raw.append(min(max_cm, max(min_cm, k * m)))
    for a, b in pairs:                      # 输出=输入、计算公式=指标定义
        w = max(raw[a], raw[b])
        raw[a] = raw[b] = w
    tot = sum(raw)
    return [w * page_cm / tot for w in raw]

def table(doc, rows, cols, widths_cm=None, header_rows=1, page_cm=AVAIL_CM):
    t = doc.add_table(rows=rows, cols=cols)
    t.style = "Table Grid"; t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    if widths_cm:
        total = sum(widths_cm)
        if total > page_cm:                        # 超版心按比例缩放，避免跑版
            widths_cm = [w * page_cm / total for w in widths_cm]
        fix_layout(t, widths_cm)
    return t

doc = Document()
sec = doc.sections[0]
sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
sec.left_margin = sec.right_margin = Cm(1.8)
sec.top_margin = sec.bottom_margin = Cm(2.0)

# 正文直接从第1章开始：飞书文档标题已经是《流程名流程文件》（feishu_sync 用不带「流程」二字的流程名），不重复标题与版本行

# 1
heading(doc, "1、业务定义与适用范围")
para(doc, CFG["biz_definition"], indent=True)
para(doc, CFG["scope"], indent=True)

# 2
heading(doc, "2、关键风险控制点")
# KCP 章节用 4 列表格（活动编号/活动名称/质量与风险控制要求/配套PPI）：
# 这是用户手改固定的新模板——只改呈现格式，编写逻辑（risk_controls 的 code/activity/requirements/kpi_note）
# 与前后要素关联（KCP↔PPI 绑定、图文对账 KCP 标记）都不变。
_kh = ["活动编号", "活动名称", "质量与风险控制要求", "配套PPI"]
_kv = [_kh]
for rc in CFG["risk_controls"]:
    _reqs = "\n".join("• " + r for r in rc["requirements"])
    _kv.append([rc["code"], rc["activity"], _reqs, rc["kpi_note"]])
t = table(doc, rows=len(_kv), cols=4, widths_cm=_px2cm(WIDTHS_KCP, AVAIL_CM))
for c, h in enumerate(_kh):
    cell_text(t.cell(0, c), h, 8.5, True, True, True, valign="center")
for r in range(1, len(_kv)):
    cell_text(t.cell(r, 0), _kv[r][0], 8.5, center=True, valign=VALIGN_KCP)
    cell_text(t.cell(r, 1), _kv[r][1], 8.5, valign=VALIGN_KCP)
    cell_text(t.cell(r, 2), _kv[r][2], 8.5, valign=VALIGN_KCP)
    cell_text(t.cell(r, 3), _kv[r][3], 8.5, valign=VALIGN_KCP)

# 3
heading(doc, "3、业务流程设计")
new_section(doc, landscape=True)
heading(doc, "3.1 流程场景清单", level=2)
_sc = LINKS["files"]["流程场景清单"]
_p31 = doc.add_paragraph(); _p31.paragraph_format.space_after = Pt(4)
_p31.paragraph_format.left_indent = Pt(12)
_r = _p31.add_run("• "); set_run(_r, 10)
# 说明文字 + 链接，**两者都要**。
# 历史缺陷：这里只写了一个超链接（形如 "• <流程名>场景清单"），
# 而 support_links.render(part="3.1") 输出的是
#   「本流程共 N 个场景，按 L5 活动逐项标注是否涉及，明细见 <链接>：<备注>」
# 两条产出口径不一致：在线/回复里看得到说明，docx 正文里看不到 ——
# 评审人拿到 docx 只看到一个光秃秃的链接，不知道有几个场景、表里有什么。
if _sc.get("count"):
    _pre = _p31.add_run("本流程共 %s 个场景，按 L5 活动逐项标注是否涉及，明细见 " % _sc["count"])
    set_run(_pre, 10)
hyperlink(_p31, _sc["url"], "%s流程场景清单" % STREAM, size=10)
if _sc.get("note"):
    _post = _p31.add_run("：%s。" % str(_sc["note"]).rstrip("。"))
    set_run(_post, 10)
else:
    _post = _p31.add_run("。")
    set_run(_post, 10)

new_section(doc, landscape=True)
heading(doc, "3.2 业务流程设计图", level=2)

# 当前流程的 canonical 名（= spec meta.name），用于精确对位 spec 与图。
_spec_name = ((_fspec.get("meta") or {}).get("name") or STREAM)

def _refresh_figure():
    """出稿前用引擎把现行 spec 重渲一遍并刷新 figures 插槽（防旧图漂移）。

    教训：figures/3.2*.png 是 render 的唯一图源，引擎/spec 改了而图没重渲重拷，
    交付到飞书的就一直是旧图——判据全绿也拦不住（2026-12-09 实测根因）。
    找不到引擎或渲染失败时不阻塞出稿，保留手工插槽兼容，错误写进 stderr。
    """
    import os as _os, subprocess as _sp, shutil as _sh
    # 引擎位置按**仓库布局**找：common/engine/pelint-flow。
    # 历史缺陷：这里只找 skill_home()/tools/pelint-flow（迁移前布局），
    # 迁移后那个目录不存在，于是每次出稿都打印「figure 刷新跳过」，
    # 交付的一直是旧图——而这一步不阻塞出稿，所以没人发现。
    # 2026-12-12 实测：部署态 spec 22:23 生成，图还停在 22:21，E99 报「交付旧图」。
    _cands = []
    if _os.environ.get("PELINT_SRC"):
        _cands.append(_os.environ["PELINT_SRC"])
    # 仓库根 = 自脚本目录向上找到第一个含 common/engine/pelint-flow 的目录。
    # 不能依赖 _paths.code_root()：它在包内返回 common/app，不知道仓库根。
    _here = Path(__file__).resolve().parent
    for _up in [_here] + list(_here.parents):
        _c = _up / "common" / "engine" / "pelint-flow"
        if (_c / "flowgen.py").exists():
            _cands.append(_c)
            break
    _cands.append(Path(skill_home()) / "tools" / "pelint-flow")   # 迁移前布局（兜底）
    eng = next((c for c in _cands if (Path(c) / "flowgen.py").exists()), _cands[0])
    gen = Path(eng) / "flowgen.py"
    if not gen.exists():
        print("figure 刷新跳过：引擎不在 %s" % eng, file=sys.stderr)
        # **必须同时写进质量提示**：跳过意味着本次用的是 figures/ 里已有的图，
        # 那张图可能是上一次 spec 的旧图。历史事故（2026-12-12）：跳过只打 stderr，
        # 交付到飞书的就一直是旧图，判据全绿也拦不住——因为没人看到 stderr。
        advise("3.2 流程图时效", [
            "本次未能重渲流程图（引擎不在 %s），文档里嵌的是 figures/ 下已有的图。" % str(eng),
            "若 spec 改过，这张图可能是旧的。请先修好引擎路径再重出一次，"
            "或人工核对图上活动与 5 章表格是否一致。",
        ])
        return
    _spec_dir = data_dir("spec")
    # **只刷新当前流程的 spec**，不遍历整个 spec 目录。
    # 历史缺陷：这里 for 了一圈所有 *.json，于是出 A 流程的稿时，
    # 日志里却在刷 B 流程的图。后果有两个：
    #   1 多余工作（每次出稿把所有流程的图都重渲一遍）
    #   2 日志误导——刷新日志里出现别的流程的图名，会让人误以为当前流程串了，
    #     实际嵌图的取图逻辑（见下方 _fig_name）是对的。
    # 规范 spec 名 = "3.2-<canonical_name>.json"；取不到就退回原来的全遍历，
    # 保证新流程/命名不规范时仍能刷新（不阻塞出稿）。
    # spec 文件名与 meta.name **不一定一致**：实测某流程 meta.name 带「流程」后缀，
    # 而 spec 文件名不带（少了那两字）。
    # 所以候选名要列全：原名、去"流程"后缀名，再逐个试。
    _cand_names = []
    for _n in (_spec_name,
               _spec_name[:-2] if _spec_name.endswith("流程") else _spec_name,
               STREAM,
               STREAM[:-2] if STREAM.endswith("流程") else STREAM):
        if _n and _n not in _cand_names:
            _cand_names.append(_n)
    _want = None
    for _n in _cand_names:
        _c = _spec_dir / ("3.2-%s.json" % _n)
        if _c.exists():
            _want = _c
            break
    _spec_list = ([_want] if _want is not None
                  else sorted(_spec_dir.glob("*.json")))
    for spec_in in _spec_list:
        if ".bak" in spec_in.name or spec_in.name.startswith("sandbox_") or spec_in.name.startswith("_"):
            continue
        # 临时输出目录名带**进程号**：并发跑测试时两套进程会共用同一个数据根，
        # 用固定名 `_refresh_<spec>` 会互相覆盖、互相 rmtree（下方 finally），
        # 结果一方渲染失败或读到半成品 —— 实测并发跑五套时飞书探针报
        # 「D-0 取飞书 token 失败」，单独跑则全绿，就是这个原因。
        out_tmp = data_dir("figures") / ("_refresh_%s_%d" % (spec_in.stem, os.getpid()))
        try:
            r = _sp.run([sys.executable, str(gen), str(spec_in), str(out_tmp)],
                        capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                print("figure 刷新失败 %s: %s" % (spec_in.name, (r.stderr or "")[-200:]), file=sys.stderr)
                continue
            for png in sorted(out_tmp.glob("*.png")):
                if png.name == "preview.png":   # 引擎副产物（多 spec 会互相覆盖），不入插槽
                    continue
                # 引擎产物名取自 meta.name，可能与 spec 文件名差「流程」等后缀；
                # 按临时输出目录名对位回 spec 名后拷进 figures 插槽
                dst = data_dir("figures") / png.name.replace(out_tmp.name, spec_in.stem)
                _sh.copy2(png, dst)
                print("figure 刷新: %s <- %s" % (dst.name, spec_in.name))
        finally:
            if out_tmp.exists():
                _sh.rmtree(out_tmp, ignore_errors=True)

# 只在真出稿（作为脚本运行）时刷新图，import 时不刷。
import __main__ as _om
if getattr(_om, "__file__", "") == __file__:
    _refresh_figure()

    # 模板与流程匹配校验：assets/流程文件模版.xlsx 的四张表是**一条流程一份**的数据。
    # 实测：模板里硬编码某条流程的 18 个 L5 活动；拿另一条流程的 spec 去渲染，
    # 会产出「图是 A、表格是 B」的稿，并报出二十多条「图与活动说明对账」提示。
    # 本产品当前是**单流程工作区**：一份模板 + 一套数据 = 一条流程。
    _TMPL_L5 = L5 or []
    _TMPL_TAGS = " ".join(
        (str(x.get("name") or "") + " " + str(x.get("description") or "")[:80])
        for x in _TMPL_L5)
    _stem_t = _L4[:-2] if _L4.endswith("流程") else _L4
    _core_t = [w for w in (_stem_t[:4], _stem_t[:3], _stem_t[:2]) if len(w) >= 2]
    # 示例数据（doc_content.example.json 的「示例流程」）与模板天然不同源，
    # 那是**首次跑示例**的正常现象，不该报警 —— 否则用户第一次用就看到红字，
    # 会误以为产品坏了。只在「像真实流程名」时才校验。
    _IS_SAMPLE = ("示例" in str(_L4)) or ("example" in str(_L4).lower())
    if (not _IS_SAMPLE) and _TMPL_TAGS and _core_t \
            and not any(w in _TMPL_TAGS for w in _core_t):
        print("模板与流程告警：模板里的活动与流程名 %r 不像同一条流程" % _L4, file=sys.stderr)

FIG_DIR = data_dir("figures")
# 图名必须从「当前流程的 spec meta.name」精确对位，不能用 glob 排序取第一张——
# figures/ 里存在多个流程的图时，glob 排序取第一张会张冠李戴，把甲流程图嵌进乙流程文件
# （2026-12-10 第四次飞书实测根因：交付 docx 嵌错图，用户看到的永远是另一条流程）。
# 引擎产物名 = canonical_name = "3.2-<meta.name>.png"，据此精确取图。
_fig_name = "3.2-%s.png" % ((_fspec.get("meta") or {}).get("name") or STREAM)
fig = FIG_DIR / _fig_name
if not fig.exists():
    # 兜底：引擎产物名可能与 meta.name 差「流程」等后缀，做一次前缀匹配；仍无才回退占位
    _cand = [p for p in FIG_DIR.glob("3.2*") if p.suffix.lower() in (".png", ".jpg", ".jpeg")
             and (p.stem.startswith(fig.stem) or fig.stem.startswith(p.stem))]
    fig = _cand[0] if _cand else None
if fig and fig.exists():
    # 整幅横排、按可用版面满宽插入（29.7-2×1.8=26.1cm）：15.5cm 插在 A4 横向里，
    # 导到飞书只剩 439px，图上的活动名和箭头根本看不清。宽度必须吃满可用版面。
    doc.add_picture(str(fig), width=Cm(26.0))
    doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
else:
    # 缺 placeholder 时给默认文案，不要 KeyError——
    # 示例数据/新流程数据可能没写这个键，出稿不应因此崩。
    _ph = ((CFG.get("figure") or {}).get("placeholder")
           or "【3.2 流程图：先跑 figure_build 出图并放到 figures/3.2-<流程名>.png，重出即自动插入】")
    para(doc, _ph, size=9, align=WD_ALIGN_PARAGRAPH.CENTER)

# 4
heading(doc, "4、流程角色职责")
_rk = ["seq", "role_name", "duties", "position", "authorization"]
_rh = ["序号", "角色名称", "角色职责", "对应岗位/职位", "授权规则"]
_rv = [_rh] + [[str(x[k]) for k in _rk] for x in ROLES]
t = table(doc, rows=1 + len(ROLES), cols=5, widths_cm=_px2cm(WIDTHS_ROLES, AVAIL_CM))
for c, h in enumerate(_rh):
    cell_text(t.cell(0, c), h, 8.5, True, True, True, valign="center")
for r, x in enumerate(ROLES, start=1):
    for c, k in enumerate(_rk):
        center = (c == 0) or (c in CENTER_ROLES)
        cell_text(t.cell(r, c), x[k], 8.5, center=center, valign=VALIGN_ROLES)

# 5
heading(doc, "5、L5活动说明")
_lk = ["code", "name", "description", "role", "input", "output"]
_lh = ["编号", "活动名称", "活动描述", "责任角色", "输入\n(对应BI表单）", "输出\n(对应BI表单）"]
_lv = [_lh] + [[str(x[k]) for k in _lk] for x in L5]
t = table(doc, rows=1 + len(L5), cols=6, widths_cm=_px2cm(WIDTHS_L5, AVAIL_CM))
for c, h in enumerate(_lh):
    cell_text(t.cell(0, c), h, 8.5, True, True, True, valign="center")
for r, x in enumerate(L5, start=1):
    for c, k in enumerate(_lk):
        center = (c == 0) or (c in CENTER_L5)
        cell_text(t.cell(r, c), x[k], 8.5, center=center, valign=VALIGN_L5)

# 6
new_section(doc, landscape=True)
heading(doc, "6、流程绩效指标")
hdr = ["序号","指标名称","指标定义","设置目的","目标值","责任角色","指标类型","计算公式",
       "适用范围","统计频率","统计维度","度量单位","指标成熟度","数据来源"]
keys = ["seq","name","definition","purpose","target","role","type","formula",
        "scope","frequency","dimension","unit","maturity","source"]
_kv = [hdr] + [[str(x[k]) for k in keys] for x in KPI]
t = table(doc, rows=1 + len(KPI), cols=14,
          widths_cm=_px2cm(WIDTHS_KPI, LAND_CM), page_cm=LAND_CM)
for c, h in enumerate(hdr):
    cell_text(t.cell(0, c), h, 7.5, True, True, True, valign="center")
for r, x in enumerate(KPI, start=1):
    for c, k in enumerate(keys):
        center = (c == 0) or (c in CENTER_KPI)
        cell_text(t.cell(r, c), x[k], 7.5, center=center, valign=VALIGN_KPI)

# 7
new_section(doc)
heading(doc, "7、支撑文件")
heading(doc, "7.1 流程支撑文件", level=2)
# 7.1 只留流程支撑文件一条（版本与子表清单都在文件说明页签里，正文不重复）
_sf = LINKS["files"]["流程支撑文件"]
_p71 = doc.add_paragraph()
_p71.paragraph_format.left_indent = Pt(12)
_r = _p71.add_run("• "); set_run(_r, 10)
# 说明 + 链接 + 版本提示，**三者都要**。
# 历史缺陷（与 3.1 同一类）：这里只写了一个超链接（"• <流程名>支撑文件"），
# 而 support_links.render(part="7") 输出的是
#   「<链接>：含文件说明、BI清单、L6清单、业务规则四个子表」
#   「> 版本以「文件说明」页登记为准。」
# 两条产出口径不一致：评审人拿到 docx 只看到一个链接，
# 不知道表里有哪些子表、也不知道该以哪一页的版本为准。
if _sf.get("note"):
    _pre7 = _p71.add_run("明细见 ")
    set_run(_pre7, 10)
hyperlink(_p71, _sf["url"], "%s流程支撑文件" % STREAM, size=10)
if _sf.get("note"):
    _post7 = _p71.add_run("：%s。" % str(_sf["note"]).rstrip("。"))
    set_run(_post7, 10)
else:
    _post7 = _p71.add_run("。")
    set_run(_post7, 10)
_p71n = doc.add_paragraph()
_p71n.paragraph_format.left_indent = Pt(12)
_rn = _p71n.add_run("版本以「文件说明」页登记为准。")
set_run(_rn, 9)
heading(doc, "7.2 制度支撑文件", level=2)
for n in CFG.get("institution_files") or []:      # 按兵哥口径留空：暂时不列制度文件
    para(doc, f"· {n}", size=10)

# 质量提示章节：把校验发现的问题**写进文档**，而不是让它们变成「不出稿」。
# 位置放在正文最后，不干扰七段结构的定稿要求。
if ADVISORY:
    new_section(doc)
    # 用**加粗正文**而非一级标题：七段结构是定稿要求，
    # 附录若占用一级标题会让「一级标题应为 7 个」的判据失败。
    _ah = doc.add_paragraph()
    _ar = _ah.add_run("附：质量提示（不影响本稿可用性）")
    set_run(_ar, 12, bold=True)
    _ah.paragraph_format.space_before = Pt(6)
    _ah.paragraph_format.space_after = Pt(6)
    para(doc, "以下问题由引擎在出稿时检出。本稿已按现有数据完整产出，可直接评审；"
              "建议按提示逐条调整数据后重出一次。", indent=True)
    _rows = [["环节", "问题"]]
    for _a in ADVISORY:
        for _it in _a["items"]:
            _rows.append([_a["kind"], _it])
    _t = table(doc, rows=len(_rows), cols=2, widths_cm=[4.0, 21.0])
    for _c, _h in enumerate(("环节", "问题")):
        cell_text(_t.cell(0, _c), _h, 9, True, True, True, valign="center")
    for _r in range(1, len(_rows)):
        cell_text(_t.cell(_r, 0), _rows[_r][0], 9, valign=VALIGN_KCP)
        cell_text(_t.cell(_r, 1), _rows[_r][1], 9, valign=VALIGN_KCP)

out = sys.argv[sys.argv.index("-o") + 1] if "-o" in sys.argv else str(data_dir("rendered") / (STREAM + "流程文件.docx"))
Path(out).parent.mkdir(parents=True, exist_ok=True)
doc.save(out)
print(json.dumps({"ok": True, "output": out,
                  "counts": {"场景": len(SCENE["scenes"]), "角色": len(ROLES), "L5": len(L5), "KPI": len(KPI)},
                  "advisory_count": sum(len(a["items"]) for a in ADVISORY),
                  "advisory": ADVISORY[:8]},
                 ensure_ascii=False))
