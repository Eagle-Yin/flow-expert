# -*- coding: utf-8 -*-
"""错题集机器断言：把 docs/errata.md 里可机器判定的条目变成检查，出稿前跑一遍。

每条失败都带修复动作；任一失败非零退出。只查引擎与判据文件，不查数据文件——
业务数据就该出现在数据里，一旦出现在引擎里就是污染。
"""
import os
import re
import subprocess
import sys
from pathlib import Path

# Windows GBK 控制台：子进程默认按 locale 编码写管道，父进程按 UTF-8 解码会得到 \ufffd。
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(errors="replace")
    except Exception:
        pass
SUBENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

from _paths import data_dir
PKG = Path(__file__).resolve().parents[1]
ENGINE = PKG / "scripts" / "sheet_from_template.py"
SPEC = PKG / "scripts" / "sheet_spec.py"
SHEET = PKG / "scripts" / "feishu_sync.py"
DATA_OK = {"gen_employee_move_tables.py"}          # 按流程命名的数据脚本，允许出现业务词

# 具体流程的业务词：出现在引擎里 = 把某条流程当规则
from lexicon import FLOW_WORDS  # 词表单一源：业务词只在这里维护（scripts/lexicon.py）
# 要素列名不再有硬编码单一源：SIG_SCENE["cols"] 只含「序号」「流程场景名称」两个通用列，
# 要素列名与活动列起点一律从模板第 2 行动态识别。守卫改为断言「动态识别在位 + 无硬编码起点」。

fails = []


def need(cond, code, msg, fix):
    if not cond:
        fails.append("%s %s → 修复：%s" % (code, msg, fix))


def read(p):
    return p.read_text(encoding="utf-8", errors="replace")


def check_engine():
    s = read(ENGINE)
    for w in FLOW_WORDS:
        need(w not in s, "E09", "引擎里出现业务词「%s」" % w, "把该词移入数据文件，引擎只读模型")
    need('"act_code_col"' not in s and '"上游触发业务"' not in s and '"是否跨层级"' not in s, "E07",
         "引擎里写死要素列名/活动列起点", "要素列名一律取 model['element_labels']，活动列起点动态识别 ACT_HDR")
    need('"fixedSize"' in s or "fixedSize" in s, "E01",
         "列宽没同时给 fixedSize", "widths() 里 pixelSize 与 fixedSize 同值下发")
    need("FULL_BORDER" in s, "E02", "边框没用 borderType=FULL_BORDER", "style_scene 统一下发四边细黑框")
    need(re.search(r'vAlign["\']?\s*[:=]\s*1', s) is not None, "E04",
         "没有 vAlign=1（上下居中）", "head/sub/数据格统一 vAlign 1")
    need("vAlign\": 2" not in s and "vAlign': 2" not in s, "E04",
         "仍有 vAlign=2（贴底）", "改 1")
    need("style_cells" in s, "E05", "样式没有按段下发", "用 style_cells 按 ≤8 列切段")
    need("assert not fails" in s, "E14", "自检没接进出稿闸", "build_scene 末尾 assert not fails")
    need("grid_properties" in s, "E10", "列数没从线上读，靠常量推", "按 column_count 实测再增删列")
    need('font={"bold"' in s or '"font": {"bold"' in s, "E75",
         "加粗没走 font 对象（扁平 bold 不落盘）", 'style 里写 font: {"bold": True}')
    need("key=cjk" in s, "E90", "引擎列宽用字典序 max 取窄内容当最宽", "w_name/elem_px 的 max 加 key=cjk 按显示宽度取最长")
    need('"%s-流程' not in s, "E91", "场景/支撑文件命名还带「-」分隔符", "命名改 %s流程场景清单 / %s流程支撑文件（去掉「-」）")


def check_spec():
    s = read(SPEC)
    for w in FLOW_WORDS:
        need(w not in s, "E09", "判据里出现业务词「%s」" % w, "判据只认模型")
    need('"上游触发业务"' not in s and '"是否跨层级"' not in s, "E08", "判据里写死列名", "从 model['element_labels'] 取")
    need("first_act" in s, "E08", "活动列起点写死", "first_act = 3 + len(elems)")
    need("vertical" in s, "E04", "判据没查上下居中", "补 alignment.vertical == center")
    need("bd.left" in s and "bd.bottom" in s, "E02", "判据没查四边边框", "补四边 style 判断")
    need("need_c = max" in s, "E06", "判据没查活动列逐列宽（退回等宽）", "活动列宽逐列：need_c = max(活动名, 角色) 折2行，各列不同")
    need("key=cjk" in s, "E90", "判据列宽还用字典序 max（取窄）", "need_w 的 max 加 key=cjk 按显示宽度取最长")
    need("2 * span_w" in s, "E90", "判据折行还查单行放得进（假绿）", "折行改 cjk(整值) ≤ 2×列宽")


def check_delivery():
    s = read(SHEET) if SHEET.exists() else ""
    if s:
        need("send_card" not in s and "card_title" not in s, "E17",
             "feishu_sync 还在 send_card（卡片已退役）", "交付回复走 md 四段，feishu_sync 只同步文档、不发卡片")
        need("document_id" in s or "replace" in s, "E16",
             "文档出口不像就地更新", "复用同一 document_id 全量替换内容")
        need('"-流程文件"' not in s, "E91", "文档标题还带「-」分隔符", "title 改 flow_short + 流程文件（去掉「-」）")


def check_report():
    p = data_dir("data") / "spec_report.json"
    if not p.exists():
        return
    import json
    rep = json.loads(p.read_text(encoding="utf-8"))
    # 现行判据总数从 spec_check.py 的 add() 调用次数动态推出，不写死——
    # 早先这里写死 15，与 spec_check 实际 18 条对不上，就是「分母硬编码」缺陷本身。
    sc = read(PKG / "scripts" / "spec_check.py")
    n_add = len(re.findall(r"^\s+add\(", sc, re.M))   # 只数调用语句，不含 def add 与注释
    need(rep.get("total") == n_add, "E25",
         "自检报告总条数 %s ≠ 现行判据 %d 条（过期产物）" % (rep.get("total"), n_add),
         "删掉过期报告，由现行 spec_check 重新生成")


def check_support_fill():
    """建表先清空后只回写一半，会让整页空着还回成功——建表末尾必须从源表整表回填。"""
    s = read(PKG / "scripts" / "sheet_from_template.py")
    need("def fill_from_xlsx" in s and "fill_from_xlsx(token, t" in s, "E80",
         "支撑文件建表后没从源表整表回填", "build_support 末尾调 fill_from_xlsx(token, t[, keep_template=True])")
    r = read(PKG / "scripts" / "render_docx.py")
    need("fig_spec" in r and "figs.check(" in r, "E81",
         "出稿闸没有图文对账（fig_spec）", "render_docx 里找 spec 并按 meta.name 跑 figs.check")
    need('"%s-流程' not in r, "E91", "正文超链接还带「-」分隔符", "超链接文本改 %s流程场景清单 / %s流程支撑文件（去掉「-」）")
    f = read(PKG / "scripts" / "fig_spec.py")
    need("groups" in f and "to_group" in f, "E83",
         "图文判据没验协同虚线框与指向语义", "fig_spec 里按 spec.groups / edge.to_group 断言副本成框与主责指向")
    need('".bak" in p.name' in f and "continue" in f, "E92",
         "find_spec 没跳过 .bak 备份（可能读过期流程）", "find_spec 里 .bak 文件 continue 跳过，只认 spec/ 顶层现行文件")
    ss = read(PKG / "scripts" / "sheet_spec.py")
    need('wb["流程场景清单"]' in ss and 'load_workbook(out).active' not in ss, "E87",
         "场景清单判据又用活动页签读表（假绿）", "sheet_spec.check 按页签名取页签")
    need("页签应只有" in ss, "E87", "判据不查页签数量（多余页签会漏过）", "sheet_spec.check 断言只留一张表页")
    need("def drop_tabs" in read(PKG / "scripts" / "sheet_from_template.py"), "E87",
         "建表入口不清理模板多余页签", "build_scene 复制后调 drop_tabs")
    _st = read(PKG / "scripts" / "sheet_from_template.py")
    need("A1:B1" in _st and "C1:%s1" in _st and '"序号", "流程场景名称"' in _st, "E88",
         "场景清单表头合并结构/行布局没照模板（自造 A1:B3 跨3行＋要素名落第3行＋无序号/名称子标签）",
         "build_scene 表头照模板：A1:B1 跨1行、C1:{e}1 跨1行、{s}1:{last}1 跨1行；序号/名称/要素名第2行、角色第3行")
    need('ws.cell(2, 3 + i)' in ss, "E88",
         "判据要素列名还查第3行（与模板第2行不符，跟着引擎一起漂）", "sheet_spec.check 要素列名查第2行、合并块断言 A1:B1/C1:{span}1/{act}1:{last}1")
    fs = read(PKG / "scripts" / "feishu_sync.py")
    need("场景清单格式没过" in fs, "E87", "发文档前不校验场景清单格式", "feishu_sync.main 前置跑 sheet_spec.check")
    need("卡片没发出去" not in fs and "send_card" not in fs, "E86",
         "交付末尾还因卡片没发出去 return 3（卡片已退役）", "feishu_sync 只同步文档，交付以文档同步成功为准")
    _ofc = subprocess.run([sys.executable, "-X", "utf8", str(PKG / "scripts" / "one_file_check.py")],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=SUBENV)
    need(_ofc.returncode == 0, "E86", "一个流程一份文件机检不过", "先跑 python scripts/one_file_check.py 看 FAIL 行")
    need(("require_" + "feishu") not in fs, "E85", "程序层仍引用宿主渠道闸门（应已上移到交付后端）",
         "渠道判定归 adapters/delivery；程序层零平台词")
    need("CARD_SHAPE" not in fs and "_assert_card" not in fs, "E85",
         "交付还走 send_card 卡片（应已退役）", "feishu_sync 只同步文档，交付回复走 md 四段（技能 process-expert/references/reply-template.md）")
    # E103：列宽走 docx 权威 tblGrid、对齐走 update_text_style（不再内容自适应/只改字不写对齐）
    need("col_chars" not in fs and "widths_cm" in fs, "E103",
         "apply_widths 还在按内容字符自适应算列宽（覆盖权威 WIDTHS_*）", "列宽改用 docx tblGrid 的 widths_cm 换 px，不再 col_chars")
    need("update_text_style" in fs and "fields" in fs and "w:jc" in fs, "E103",
         "patch_text 只改 text_run.content 不写 text.style.align（居中列永不落地）",
         "docx 解析读 w:jc，经 update_text_style+fields:[1] 同步到 text.style.align")
    r2 = read(PKG / "scripts" / "render_docx.py")
    need("spec_roles" in r2 and "sroles.build(_fp, L5)" in r2, "E84",
         "出稿时没按责任角色重建副本（多角色协同只能手写）", "render_docx 出稿前调 spec_roles.build(_fp, L5)")
    need("结束规则" in f and "走不到结束节点" in f, "E83",
         "图文判据没验结束规则落点", "fig_spec 从写了结束规则的活动沿边走到结束节点")
    l5 = read(PKG / "scripts" / "l5_spec.py")
    need("MARKS_DESC" in l5 and "触发/调用场景" in l5, "E89",
         "L5 判据没把结束规则改进描述、没统一触发/调用场景", "l5_spec 结束规则进 MARKS_DESC、触发标记统一【触发/调用场景】")
    need('"description"), "结束规则"' in f, "E89",
         "图文判据结束规则还查输出列（没随 L5 改描述）", "fig_spec 结束规则改查 description")
    # 第二期三根弦的守卫：判据/生成器在位，避免「判据写进设计文档但没落代码」的空转
    sk = read(PKG / "scripts" / "spec_kpi.py")
    need("def check" in sk and "risk_controls" in sk and "kpis" in sk, "E94",
         "KCP↔PPI 绑定判据不在位", "spec_kpi.check(risk_controls, kpis) 判「每 KCP ≥1 可复算 PPI」")
    need("STRICT_KPI" in sk, "E94", "KCP↔PPI 判据没有严格开关（存量会被判死）", "加 STRICT_KPI，非严格下未绑定只报提示")
    sc2 = read(PKG / "scripts" / "spec_check.py")
    need("hitl_state.json" in sc2 and "step3_confirmed" in sc2, "E95",
         "定稿留痕判据不在位", "spec_check 第 19 条读 data/hitl_state.json 断言第 3 步已确认")
    # 下游场景同源判据在位（表→图真正同源：下游场景六边形 ≡ L5【触发/调用场景】值，不靠引擎猜 label）
    need("下游场景六边形应写" in f and "缺场景六边形" in f, "E98",
         "下游场景同源判据不在位（下游场景名仍靠引擎猜 label 而非 L5 表值）",
         "fig_spec 第 12 条断言下游 ext 入边来源是 hex 且 hex label == L5【触发/调用场景】值")
    # 生成器下游同源：spec_sketch 下游须生成 结束→场景hex→下游ext 链（与上游对称）
    ssk = read(PKG / "scripts" / "spec_sketch.py")
    need('"iface": "down"' in ssk and "触发/调用场景" in ssk, "E98",
         "骨架生成器下游没生成场景 hex（下游 ext 直连 anchor，与上游不对称）",
         "spec_sketch 下游补 anchor→hex→ext，hex label 取 L5 输出列【触发/调用场景】值")
    r3 = read(PKG / "scripts" / "render_docx.py")
    # 图插槽新鲜度（部署漂移闸）：figures/3.2*.png 是出稿唯一图源，spec 改了图没重渲，
    # 交付的就一直是旧图——判据全绿也拦不住（2026-12-09 实测根因）。
    # 闸：render_docx 必须带出稿前自动刷新逻辑（_refresh_figure）；figures 图 mtime 不得旧于现行 spec。
    need("_refresh_figure" in r3, "E99",
         "出稿不自动刷新流程图插槽（figures 旧图会一直交付）",
         "render_docx 出稿前调引擎 flowgen 重渲现行 spec 并覆盖 figures/3.2*.png")
    import time as _t
    import json as _json
    # **按 meta.name 配对，不做笛卡尔积**。
    # 历史缺陷：原实现是「每个 spec × 每个 fig」两两比对，
    # figures/ 里有多个流程的图时会张冠李戴 ——
    # 实测某流程的 spec 被拿去比另一条流程的图（A 条 spec 比 B 条的 png），
    # 报「交付旧图」，而那张图根本不是这条流程的。
    # 产品代码 render_docx 一直是按 meta.name 精确对位的（第 481 行），
    # 这个判据没跟上，才出现误报。
    _figs = {}
    for _f in sorted((data_dir("figures")).glob("3.2*.png")):
        if ".bak" in _f.name:
            continue
        _figs[_f.stem] = _f                      # 键：3.2-<name>
    for _spec in sorted((PKG / "spec").glob("*.json")):
        if ".bak" in _spec.name or _spec.name.startswith(("sandbox_", "_")):
            continue
        _nm = ""
        try:
            _nm = ((_json.loads(_spec.read_text(encoding="utf-8")).get("meta") or {}).get("name") or "")
        except Exception:
            _nm = ""
        if not _nm:
            continue
        # 产品侧产物名 = "3.2-<meta.name>.png"；引擎可能带/不带「流程」后缀，
        # 与 render_docx 第 444/484 行的兜底保持一致，做一次前缀匹配。
        _fig = _figs.get("3.2-%s" % _nm)
        if _fig is None:
            for _k, _v in _figs.items():
                if _k.startswith("3.2-%s" % _nm) or _nm.startswith(_k[4:]):
                    _fig = _v
                    break
        if _fig is None:
            continue                             # 该流程还没出图 —— 不是陈旧问题
        need(_fig.stat().st_mtime >= _spec.stat().st_mtime - 1, "E99",
             "流程图 %s 比它自己的 spec %s 旧（交付旧图）" % (_fig.name, _spec.name),
             "跑 python scripts/render_docx.py 让 _refresh_figure 重渲，或引擎 flowgen 手工重渲覆盖")
    # 图-spec 对位（L6 教训机器化）：render_docx 选图必须按 spec meta.name 精确对位，
    # 不能用 glob 排序取 figs[0]——figures/ 里有多个流程的图时会张冠李戴（第四次飞书实测根因）。
    need("_fig_name" in r3 and "meta" in r3 and ".get(\"name\")" in r3, "E101",
         "出稿选图没按 spec meta.name 对位（figs[0] 会把甲流程图嵌进乙流程文件）",
         "render_docx 选图用 3.2-<meta.name>.png 精确取图，无精确匹配再前缀兜底")
    need("figs[0]" not in r3, "E101",
         "出稿选图仍用 glob 排序取第一张（多流程时张冠李戴）",
         "删掉 figs[0] 硬取，改用 meta.name 推导图名精确对位")
    need("spec_kpi" in r3 and "skpi.check" in r3, "E94",
         "KCP↔PPI 判据没接进出稿闸", "render_docx 里调 spec_kpi.check，hard 阻断 soft 提示")
    need("spec_sketch" in read(PKG / "scripts" / "sandbox_test.py") or "spec_sketch.py" in r3, "E93",
         "场景→图骨架生成器不在位", "spec_sketch.build_sketch(model, l5_rows) 从勾选矩阵推流程图骨架")
    # 弦 5 口径已于 2026-12-12 修订：骨架仍要落盘（供人机协同补边），
    # 但**不再阻断出稿**——fig_spec 的 evt 判据已改为 advise() 提示，
    # 不会再「误判阻断」。旧规矩的顾虑（继续出稿会被误判）已不成立。
    need("spec_sketch" in r3 and "advise(" in r3, "E96",
         "骨架落盘后未走「随稿提示」通道（补边提示会丢失或误阻断）",
         "render_docx 里 spec 不存在时 build_sketch 落盘骨架，advise() 登记补边提示，继续出稿")
    # 事实源一致性闸（L1 教训机器化）：守卫 fact_check.py 在位且扫全关键文档，避免「规则写进文档但没落代码」的空转
    fc = read(PKG / "scripts" / "fact_check.py")
    need("def main" in fc and "DOC_FILES" in fc, "E97",
         "事实源一致性闸不在位", "fact_check.py 动态推实态，扫描 docs/skill/README 手写判据数/版本号")
    # 迁移后架构文档从 docs/architecture-review.md 改名为仓库根 ARCHITECTURE-PRINCIPLES.md，
    # 判据要跟着走，否则永远报「漏扫」（判据自己过时了）。
    _arch_doc = "ARCHITECTURE-PRINCIPLES.md"
    need("flow-figure-mapping.md" in fc and _arch_doc in fc, "E97",
         "事实源一致性闸漏扫关键文档（skill/架构原则是漂移重灾区）",
         "DOC_FILES 覆盖 flow-figure-mapping.md 与 " + _arch_doc)
    # 出图像素探针（L5 教训机器化）：守卫 fig_pixel_check.py 在位且动态读引擎颜色，避免「图片内容验证写进 AGENTS 但没落代码」的空转
    fp = read(PKG / "scripts" / "fig_pixel_check.py")
    need("def main" in fp and "_spec_requires" in fp, "E100",
         "出图像素探针不在位", "fig_pixel_check.py 按 spec 需求断言 KCP 红框/汇合符/场景六边形真实渲染进 PNG")
    need("fg_common.py" in fp and "kcp_s" in fp, "E100",
         "像素探针硬编码颜色（会随引擎配色漂移）",
         "颜色值动态读 pelint-flow/fg_common.py 的 C 字典，不写死 #E53935 等")
    # 第三期三根弦的守卫（弦 8/9/10）：定稿贯穿 + 唯一依据前置闸 + 支撑文件内容判据在位
    hs = read(data_dir("data") / "hitl_state.json")
    for _k in ("step3_confirmed", "step4_confirmed", "step5_confirmed", "step6_confirmed", "step7_confirmed"):
        need(_k in hs, "E102", "定稿状态缺键「%s」（未贯穿四类产物）" % _k,
             "hitl_state.json 扩展 step3~step7 五键，对齐 PRD §4.1 六定稿点")
    sc3 = read(PKG / "scripts" / "spec_check.py")
    need("step4_confirmed" in sc3 and "step5_confirmed" in sc3, "E102",
         "逐步定稿判据不在位（角色/KCP/PPI/支撑文件无定稿留痕）",
         "spec_check 在 step3 基础上增 step4~7 逐步定稿判据，false 报提示、留痕不齐判红")
    need("def warn" in sc3 and "warns" in sc3, "E102",
         "提示级判据通道缺失（逐步定稿会误判阻断）",
         "spec_check 引入 warn()/warns，逐步定稿 false 走提示级不阻断")
    # E102 口径已于 2026-12-12 修订：
    # 旧规矩要求「step3 未确认即 SystemExit 阻断出稿」，这与方法论明文冲突——
    #   · 「后续阶段的提问不拒绝，只预告」
    #   · 「不许停摆等确认——假设必须留在待澄清清单，可被随时推翻」
    # 拒绝出稿让人无法开展工作。新规矩：**能出就出，问题随稿走**。
    need("step3_confirmed" in r3 and "advise(" in r3, "E102",
         "定稿确认未纳入「随稿提示」通道（口径问题会静默或阻断）",
         "render_docx 读 step3_confirmed 后走 advise() 登记，写入文档末尾质量提示，不阻断出稿")
    need("ADVISORY" in r3 and "质量提示" in r3, "E102",
         "质量提示章节缺失（校验问题无法随稿交付）",
         "render_docx 末尾输出「附：质量提示（不影响本稿可用性）」章节")
    need("parse_support.py" in sc3 and "N_BI" in sc3 and "N_RULE" in sc3, "E102",
         "支撑文件内容判据不在位（BI/规则缺口会虚挂）",
         "spec_check 读 parse_support 判「BI/L6/业务规则三页签有内容」")


def check_sandbox():
    p = PKG / "scripts" / "sandbox_test.py"
    need(p.exists(), "E19", "没有沙箱合成样本", "建 scripts/sandbox_test.py")
    if p.exists():
        s = read(p)
        # 合成样本住数据文件（fixture），脚本只读它——引擎零业务词，样本换了不用改脚本
        need("sandbox_flows.json" in s, "E19", "沙箱样本没走 fixture", "样本放 spec/sandbox_flows.json，脚本只读")
        fx = PKG / "spec" / "sandbox_flows.json"
        need(fx.exists(), "E19", "沙箱样本文件缺失", "建 spec/sandbox_flows.json")
        if fx.exists():
            t = read(fx)
            n_act = len(re.findall(r'"code":', t))
            need(n_act >= 5, "E19", "合成样本不够边界（活动 %d 个）" % n_act, "补到 ≥5 个活动、≥3 列要素")
            need(len(re.findall(r'"element_labels"', t)) >= 2, "E19",
                 "合成流程不足两条", "至少两条要素列数不同的合成流程")


def main():
    check_engine()
    check_spec()
    check_delivery()
    check_report()
    check_sandbox()
    check_support_fill()
    # 定位闸：流程专家是否还在为某一条流程做优化
    pos = subprocess.run([sys.executable, "-X", "utf8", str(PKG / "scripts" / "positioning_check.py")],
                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                         env=SUBENV)
    print(pos.stdout.strip())
    if pos.returncode != 0:
        fails.append("定位闸未过：" + pos.stdout.strip().splitlines()[-1][:80])
    if fails:
        print("ERRATA FAIL %d" % len(fails))
        for f in fails:
            print(" -", f)
        return 1
    print("ERRATA PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
