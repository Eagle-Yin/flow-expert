# -*- coding: utf-8 -*-
"""Authoring guidance (UAT-R11 / 以终为始).

Before a flow file is authored/projected, the formal author entry receives a
deterministic guidance pack generated from the user's quality standard assets
(quality-standard.md + quality-rules.json + quality-review-rubric.md) plus the
Round17 UAT writing checklists (UAT-R01..R24).  The same guidance is returned,
persisted with the job and snapshotted (with SHA-256) so tests and operators can
prove it was produced BEFORE the author/model output.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from .quality_standard import QUALITY_STANDARD_VERSION, quality_assets_fingerprint, render_quality_context

__all__ = [
    "AUTHORING_GUIDANCE_SCHEMA",
    "UAT_WRITING_CHECKLIST",
    "build_authoring_guidance",
    "preflight_author_model",
    "write_guidance_snapshot",
]

AUTHORING_GUIDANCE_SCHEMA = "flow.expert.authoring-guidance/1.0"

UAT_WRITING_CHECKLIST: tuple[dict[str, str], ...] = (
    {"id": "UAT-R01", "topic": "引文短链接", "requirement": "3.1 流程场景清单、7.1 流程支撑文件引用段只用无序列「• 」+短链接（显示文本为「{流程名}流程场景清单」/「{流程名}流程支撑文件」，URL 指向当前在线副本）；禁止裸 URL/「流程场景清单：」前缀整行、概述句、重复表格、附录。"},
    {"id": "UAT-R02", "topic": "表格格式一致", "requirement": "第4章角色职责、第5章L5活动说明、第6章绩效指标三张表每个数据行的字体/字号/粗斜体/颜色/对齐/换行/段距必须与第一数据行一致，表头可保持原样。"},
    {"id": "UAT-R03", "topic": "无浅红底", "requirement": "绩效指标表不得出现浅红色行/底色；数据行统一默认浅色/无底色，表头可保留模板色。"},
    {"id": "UAT-R04", "topic": "KCP去模板说明", "requirement": "正式流程文件不得保留模板说明/编写说明（如「模板说明，正式文件删除：…」整段）；模型/投影器在生成时过滤，KCP 等章节逐段检查。"},
    {"id": "UAT-R05", "topic": "文件说明E列", "requirement": "支撑表「文件说明」E列宽加倍（60→120）且自动折行。"},
    {"id": "UAT-R06", "topic": "BI清单", "requirement": "支撑表「1、BI清单」L5 活动按流程活动顺序（两位活动编号 01,02,…）排列、同一活动/页面的字段连续、删除空白行并重编序号；按 L5 顺序与输入输出表证单书设计字段：字段分类/名称/说明/格式/是否可编辑/编辑方式（含下拉须给出合法非空选项）/是否必填/新增或引用/来源等实质完整、非空非占位，备注无内容可空不硬凑。"},
    {"id": "UAT-R07", "topic": "L6清单", "requirement": "支撑表「2、L6清单」每个 L5 至少 1 条 L6 且可按需多条；L6 编号为「两位L5编号-两位顺序号」（如 01-01、01-02），组内从 01 起连续、唯一、不跳号；任务名与作业步骤描述具体可执行、不得照抄或近逐字复制 L5 名称/描述；责任角色在角色表且属于对应 L5 活动角色；是否线上化/是否AI只取是/否；现状问题描述/流程设计建议/备注无内容留空不硬凑；同一 L5 组多行时 A/B/C 三列按 L5 组纵向合并、仅首行留值，单行组不合并，D–N 不合并；删除空白行。"},
    {"id": "UAT-R08", "topic": "业务规则表", "requirement": "支撑表「3、业务规则」锁定首行（frozen_row_count=1）、C列与B列等宽、E列宽翻倍、删除空白行；每条规则基于制度+L5+KCP+L6提炼稳定且具体到字段/业务判断的明确逻辑：名称明确、所属L5/L6引用有效且归属匹配、适用活动非空有效、描述体现可执行逻辑：条件→判断→动作或明确计算公式/阈值/控制约束（不得复述流程步骤、喊口号或照抄 L5 描述），是否IT实现取是/否，来源可追溯。"},
    {"id": "UAT-R09", "topic": "评论@用户（已被取代 superseded）", "requirement": "【已被 2026-12-23 用户最新指令取代(superseded)；旧呈现位置停用】原「质检评价只在文档右侧评论/回复呈现并真实 @ 当前用户，不得在文档末尾静态罗列」不再执行；现行=纯工具静态评价，仅在最终回复「质检情况」给出单条总评（唯一一条总评；不写文档正文/末尾、不写右侧逐章评论/批注、不写平台评论、不@、不拆多条评价/多条回复）。"},
    {"id": "UAT-R10", "topic": "依据规范", "requirement": "质检必须依据用户《流程文件质量管理参考规范》全文+唯一规则库（quality-standard.md+quality-rules.json+rubric）+确定性事实（QualityGuard/章节一致性），不得脱离规范自由发挥或编造依据；内部检索可用规则ID，但面向用户的评价正文不写 Q-*/R-* 等规则编码（如 Q-SJ-*、Q-*、R-*，不得出现编码引用），要引用规范中的实质要求与章节证据；仅对有问题需改进的章节给出依据与原因分析，符合要求的直接给结论。"},
    {"id": "UAT-R11", "topic": "编写前注入规范", "requirement": "本 guidance 在作者/编写模型生成之前注入（以终为始），生成/闭合时按检查清单自检后再产出。"},
    {"id": "UAT-R12", "topic": "专业简练·静态单条总评", "requirement": "现行(2026-12-23)：纯工具静态质检只出一条总评（不逐章多条评论/多条回复）；总评一句给整体结论+问题范围（有未校验对象须说明本阶段范围符合、后续尚未校验）；只展开有问题需改进的章节（分点）：问题（引用规范实质要求，不出现Q-*/R-*编码）→原因/风险/影响→可执行修改建议；其余合规章节合并一句结论，7.2不评价不提示；专业简练、说人话、有针对性，约50-100字为参考不硬凑，问题多不得为长度删项或截断、超上限结构化报错不静默截断；不得覆盖规则结论或伪称通过。"},
    {"id": "UAT-R13", "topic": "流程图左进右出", "requirement": "任何有流出的非结束要素必须从右边缘流出一段非零水平距离后再转弯，不得零长度贴边竖走；同时保持左进。"},
    {"id": "UAT-R14", "topic": "上游流程就近", "requirement": "上游流程外部标识就近定位：与触发/调用事件横向对齐活动的前一个标识右对齐，不得远放左侧。"},
    {"id": "UAT-R15", "topic": "下游流程就近", "requirement": "非结束节点触发/调用下游流程时，外部下游标识按 R14 镜像规则紧邻调用点（默认与后一个活动/标识右对齐）。"},
    {"id": "UAT-R16", "topic": "协同框纯净", "requirement": "AND/OR 等控制节点禁止混入协同活动虚线框；框内仅允许流程活动要素。"},
    {"id": "UAT-R17", "topic": "AND与协同活动对齐", "requirement": "AND 与目标协同活动左右对齐（同一水平流，AND 在框外左侧，右出进入主活动左缘），不得上下叠放跨框。"},
    {"id": "UAT-R18", "topic": "协同流入对齐", "requirement": "流入协同活动：区分主责/协同则实线流入主责活动左缘；不区分则居中对齐虚线框。"},
    {"id": "UAT-R19", "topic": "协同编号唯一", "requirement": "协同组只在虚线框左上角显示一次活动编号，框内成员不得重复挂编号；普通活动编号保持框外左上角。"},
    {"id": "UAT-R20", "topic": "开始事件分流", "requirement": "开始事件不得直接扇出到多个活动；多条去向时开始只流向一个事件/场景标识，再由该标识分流。"},
    {"id": "UAT-R21", "topic": "最短最优路径", "requirement": "路由综合最优（交叉数、折角数、总长度综合），不仅曼哈顿最短；禁止4折角方案胜出，例：开始事件可放上游触发事件上方、场景标识可放图上方减少折角。"},
    {"id": "UAT-R22", "topic": "事件紧跟", "requirement": "由某活动流出的事件/场景/终止等默认紧跟该活动列之后（下一列）并与其他流出标识对齐，不得远距离放置。"},
        {"id": "UAT-R23", "topic": "下游转移语义", "requirement": "转移到下游流程必须走「下游触发/调用事件 + 下游流程外部框」，不得直接以终止节点结束；例如暂缓执行并移交下游处理的活动，应经下游触发/调用事件指向下游流程外部框。"},
    {"id": "UAT-R24", "topic": "既有规范保持", "requirement": "保持 KCP 红框浅红底/非KCP白底黑框、横平竖直不交叉不压线、同流向对齐、SOD、活动名/角色/上下游/终点语义、pelint-flow 53条审图等既有规范；除满足 R13..R23 的必要变更外不得回退。"},
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


_GUIDANCE_HEAD = """\
你是企业流程文件编写/修订专家。在动笔编写或闭合任何流程文件（FlowModel/文档/支撑表/流程图）之前，
必须先逐条遵守以下由用户《流程文件质量管理参考规范》（UAT-R10）与 Round17 UAT 规则（UAT-R01..R24）生成的写作与自检要求，
做到「以终为始」：先按规范写，再按检查清单自检，最后才产出。

目标流程：{flow_title}（{process_code}）
规范版本：{standard_version}
资产指纹：combined={combined} standard={std} rules={rules} rubric={rubric}
"""


def build_authoring_guidance(*, flow_title: str = "", process_code: str = "",
                             include_standard_full: bool = True) -> dict[str, Any]:
    """Build the deterministic pre-authoring guidance pack + prompt."""
    fp = quality_assets_fingerprint()
    quality = render_quality_context(include_standard_full=include_standard_full,
                                     rule_context="编写前检查清单：请先按 UAT-R01..R24 与质量规范自检后再产出。")
    head = _GUIDANCE_HEAD.format(
        flow_title=flow_title or "（未指定流程）", process_code=process_code or "（未指定编号）",
        standard_version=QUALITY_STANDARD_VERSION, combined=fp["combined_sha256"][:16],
        std=fp["standard_sha256"][:16], rules=fp["rules_sha256"][:16], rubric=fp["rubric_sha256"][:16],
    )
    topics = [
        "业务定义（业务本质/内涵+专业描述+本流程差异化内容+目的/边界，禁止空话；属加种差等仅作参考，不强制固定句式）",
        "流程八要素齐全（业务定义/场景+L5/流程图/角色职责/KCP/PPI/L6&BI&业务规则/制度类子节按排除规则）",
        "流程图规则（UAT-R13..R24：左进右出、右出线非零、上下游就近标注、协同框纯净/对齐/编号、开始事件分流、最短最优路径、事件紧跟、下游触发事件、既有规范保持）",
        "角色职责（唯一命名、职责描述+可授权岗位+授权规则、SOD不相容分离，表格数据行格式一致）",
        "场景清单（MECE、活动矩阵勾选、R-SCENE-005 ✔每活动格独立居中/禁止跨列合并/仅同列相邻同内容可合并/版式不回退、3.1 仅无序列+短链接）",
        "L5活动（动宾命名、价值产出、五段：触发/动作/完成标准/判定条件/时限、输入输出、无模板说明）",
        "KCP与PPI（R-CONTENT-004/R-CONTENT-009：每个KCP至少1个有效PPI关联，ppi_refs指向存在PPI或配套PPI说明明确关联，双向可追溯、不得空/悬空；PPI公式/目标/来源齐全）",
        "支撑表（R-SHEET-004 BI按L5顺序实质字段完整且下拉有选项；R-SHEET-005 L6两位层级编号/可多L6/不照抄/角色一致/A-B-C按L5组合并；R-SHEET-006 业务规则条件→判断→动作或公式阈值控制、归属与适用活动有效；R-SHEET-007 文件说明责任人=当前用户在线文档账号显示名三行同一真实责任人、禁占位角色词昵称机器人名；文件说明E列宽120折行）",
        "QA现行口径（纯工具静态唯一一条总评：依据规范+唯一规则库+确定性事实；仅展开有问题章节、合规合并结论、7.2不评、无Q/R编码、50-100字参考不硬凑且问题多不截断；R-QA-001/002旧多章评论口径停止，R-QA-003/004保留并适配；本guidance先于编写 UAT-R11）",
    ]
    checklist_text = "\n".join(f"- [{c['id']}] {c['topic']}：{c['requirement']}" for c in UAT_WRITING_CHECKLIST)
    prompt = (
        head
        + "\n【写作要点】\n" + "\n".join(f"{i + 1}. {t}" for i, t in enumerate(topics))
        + "\n\n【必须遵守的固定检查清单（UAT-R01..R24）】\n" + checklist_text
        + "\n\n【固定质量检查（QualityGuard / 产品规则层）】\n"
          "- R-CONTENT-003：排除子节固定留空，不编写/不校验/不提示/不索要/不编造。\n"
          "- R-DOC-001 / UAT-R01：3.1/7.1 引文只给无序列+短链接，不写概述句、不重复表、不设附录。\n"
          "- Q-SJ-01：角色职责三列（职责描述、可授权岗位/职位、授权规则）缺一不可，不得为空或占位。\n"
          "- Q-SJ-05：流程文件八要素齐全（业务定义、L5场景清单+活动说明、流程图、角色职责、支撑三表、KCP、PPI；制度支撑子节按 R-CONTENT-003 固定留空）。\n"
          "- Q-SJ-11：支撑文件含 BI 清单、L6 任务、业务规则三表；沿用模板副本表头与 DV 只填内容，DV 取值须在选项内。\n"
          "- R-CONTENT-008B：多角色责任角色用「/」分隔且与角色引用顺序一致；主辅责/共同负责语义须与流程图及活动说明一致。\n"
          "- R-CONTENT-004 / R-CONTENT-009：每个 KCP 至少关联 1 个有效 PPI（ppi_refs 指向存在的 PPI 或配套 PPI 说明明确关联，PPI↔KCP 双向且同活动；空/悬空引用必红，不得静默留空）；PPI/KPI 定义、计算公式、目标值、责任角色、数据来源齐全；PPI↔KCP↔指标同源可追溯。\n"
          "- R-SCENE-005：场景清单调用编排 ✔ 在每个活动列数据单元格内独立存在并水平+垂直居中，禁止任何跨活动列合并/仅锚点留值；仅同列相邻且内容相同的文本可纵向合并（只留左上值），表头分组/元信息/模板结构合并按模板保留；自动换行/行高列宽/边框/样式等版式不回退。\n"
          "- R-SHEET-004：BI 清单每项页面名称/字段分类/字段名称/字段说明/字段格式/是否可编辑/编辑方式/是否必填/新增或引用/来源均须实质非空非占位，备注无内容可空；编辑方式含「下拉」必须在 extras.options/option_values 提供非空有效选项。\n"
          "- R-SHEET-005：L6 每个 L5 至少 1 条且可多条；编号严格为两位L5编号-两位顺序号（如 01-01）且在组内从 01 起连续、唯一、按 L5 顺序排列；任务名/作业步骤非空非占位且不得照抄或近逐字复制所属 L5 名称/描述；L6 责任角色须在角色表且属于对应活动角色集合；L/M/N 无内容留空不硬凑。\n"
          "- R-SHEET-006：业务规则名称/描述非空非占位、描述须体现可执行逻辑（条件→判断→动作，或明确计算公式/阈值/控制约束；不得纯口号、纯流程步骤复述或照抄 L5 描述）；所属 L5/L6 引用有效且归属匹配，适用活动非空有效；是否IT实现取是/否。\n"
          "- R-SHEET-007：文件说明「拟制/修订责任人」C2:C4 三行必须写同一真实责任人=当前用户在线文档账号显示名；禁用「用户/流程专家/助手/AI/系统/测试用户」、机器人应用名、昵称/自拟称呼、空串/占位；无法解析真实账号时阻断/NeedsReview，不得静默回退。\n"
          "- R-QA-003 / R-QA-004（现行）：纯工具静态质检只回复一条总评，不写文档正文或评论、不调用模型；总评依据规范+唯一规则库+规则事实；只对有问题的章节展开问题/规范实质要求/原因风险/可执行建议，其余合规一句结论、7.2不评价；不出现 Q/R 编码；约50-100字精炼不硬凑、多问题不删/截断、不覆盖规则结论或伪称通过；R-QA-001/002 旧逐章多评论口径已停止(superseded)。\n"
          "- 结构与引用硬规则由 QualityGuard 机检（编号/角色/空白/引用/SOD/场景矩阵等），必须在生成时自检通过。\n"
          "- 不得编造制度、法规、来源、数据；没有依据的内容标注待确认并列入待澄清，不得臆写。\n"
        + "\n\n" + quality
    )
    short_len = len("12345678")
    gid = "AG-" + fp["combined_sha256"][:12] + "-" + _sha256_text(flow_title + "|" + process_code)[:short_len]
    body = {
        "schema": AUTHORING_GUIDANCE_SCHEMA,
        "guidance_id": gid,
        "flow_title": flow_title,
        "process_code": process_code,
        "standard_version": QUALITY_STANDARD_VERSION,
        "asset_fingerprint": fp,
        "sections": topics,
        "checklist": [dict(c) for c in UAT_WRITING_CHECKLIST],
        "prompt": prompt,
        "prompt_sha256": _sha256_text(prompt),
        "guidance_sha256": _sha256_text(json.dumps({
            "guidance_id": gid, "flow_title": flow_title, "process_code": process_code,
            "prompt_sha256": _sha256_text(prompt), "asset_combined": fp["combined_sha256"],
        }, ensure_ascii=False, sort_keys=True)),
    }
    return body


def write_guidance_snapshot(guidance: Mapping[str, Any], state_dir: str | Path) -> dict[str, Any]:
    """Persist the guidance prompt before authoring output (immutable by hash)."""
    root = Path(state_dir) / "authoring"
    root.mkdir(parents=True, exist_ok=True)
    h = str(guidance.get("guidance_sha256") or "")
    text = str(guidance.get("prompt") or "")
    prompt_path = root / f"{h[:16]}.prompt.md"
    meta_path = root / f"{h[:16]}.json"
    if not prompt_path.is_file():
        prompt_path.write_text(text, encoding="utf-8", newline="\n")
    if not meta_path.is_file():
        meta = {k: v for k, v in guidance.items() if k != "prompt"}
        meta["prompt_path"] = str(prompt_path)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {"guidance_sha256": h, "prompt_path": str(prompt_path), "meta_path": str(meta_path),
            "prompt_sha256": _sha256_text(text), "prompt_exists": prompt_path.is_file()}


def _model_text_blob(model: Any) -> list[tuple[str, str]]:
    """Collect (location, text) pairs from common FlowModel shapes for preflight."""
    out: list[tuple[str, str]] = []

    def add(loc: str, val: Any) -> None:
        if isinstance(val, str) and val.strip():
            out.append((loc, val))
        elif isinstance(val, Mapping):
            for k, v in val.items():
                if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                    out.append((f"{loc}.{k}", str(v)))
        elif isinstance(val, (list, tuple)):
            for i, v in enumerate(val):
                add(f"{loc}[{i}]", v)

    for attr in ("definition", "definition_analysis", "scope", "scope_detail", "objectives_value",
                 "kcps", "activities", "roles", "scenarios", "metrics", "ppis", "business_rules", "l6_tasks"):
        if hasattr(model, attr):
            add(attr, getattr(model, attr))
    if not out:
        try:
            data = model.to_dict() if hasattr(model, "to_dict") else (model if isinstance(model, Mapping) else {})
            for k in ("definition", "definition_analysis", "kcps", "activities", "roles"):
                if isinstance(data, Mapping) and k in data:
                    add(k, data[k])
        except Exception:  # noqa: BLE001
            pass
    return out


def preflight_author_model(model: Any) -> dict[str, Any]:
    """Machine-checkable preflight of an author model against Round17 checklists."""
    blob = _model_text_blob(model)
    text_all = "\n".join(t for _, t in blob)
    checks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    tmpl_hits = [(loc, t[:80]) for loc, t in blob if ("模板说明" in t or "正式文件删除" in t)]
    checks.append({"id": "UAT-R04", "name": "KCP/正文无模板说明占位", "ok": not tmpl_hits})
    for loc, snip in tmpl_hits[:5]:
        warnings.append({"rule": "UAT-R04", "location": loc, "message": "发现模板说明/正式文件删除占位，必须在投影/生成时过滤", "excerpt": snip})
    raw_url_hits = [(loc, t[:120]) for loc, t in blob if ("https://" in t or "http://" in t)]
    checks.append({"id": "UAT-R01", "name": "模型文本不含裸URL/引用段概述", "ok": not raw_url_hits})
    for loc, snip in raw_url_hits[:5]:
        warnings.append({"rule": "UAT-R01", "location": loc, "message": "模型文本含长URL；3.1/7.1 引用段应由投影写为无序列+短链接，不写裸URL/概述句", "excerpt": snip})
    def_text = str(getattr(model, "definition", "") or "")
    if not def_text:
        def_text = str(getattr(getattr(model, "process", None), "definition", "") or "")
    if not def_text:
        try:
            def_text = str((model.to_dict() if hasattr(model, "to_dict") else {}).get("definition") or "")
        except Exception:  # noqa: BLE001
            def_text = ""
    if def_text:
        has_purpose = any(k in def_text for k in ("目的", "为了", "保障", "确保", "支撑", "提升", "规范"))
        has_scope = any(k in def_text for k in (
            "适用于", "适用范围", "不适用", "不包括", "边界",
            "不管理", "不覆盖", "不替代", "不涉及", "限于", "仅适用", "仅覆盖"))
        checks.append({"id": "Q-SJ-06", "name": "业务定义含目的/边界要素", "ok": bool(has_purpose and has_scope)})
        if not (has_purpose and has_scope):
            warnings.append({"rule": "Q-SJ-06", "location": "definition", "message": "业务定义需补齐业务本质/内涵、专业描述与目的/边界（禁止空话；不强制固定句式）"})
    else:
        checks.append({"id": "Q-SJ-06", "name": "业务定义含实质业务含义（不得为空）", "ok": False,
                       "note": "模型缺少业务定义；禁止以模板旧正文或通用空话交付，必须从用户来源/初稿恢复真实定义"})
    ids = [c["id"] for c in UAT_WRITING_CHECKLIST]
    checks.append({"id": "GUIDANCE-COVERAGE", "name": "UAT-R01..R24 检查清单齐全", "ok": ids == [f"UAT-R{i:02d}" for i in range(1, 25)]})
    if "提升管理水平" in text_all and "面向各体系" in text_all:
            warnings.append({"rule": "Q-SJ-06", "location": "definition", "message": "疑似空话式定义（提升管理水平），需重写为业务本质/内涵+目的+边界的专业描述（不强制固定句式）"})
    # R-CONTENT-005 is MANUAL/MODEL: surface only non-blocking advisory evidence
    # about authorization wording / operation-step phrasing; never a hard fail.
    if hasattr(model, "roles"):
        try:
            from .role_ops import analyze_role_responsibilities
            advice = analyze_role_responsibilities(model)
            for item in advice.get("advisories") or []:
                warnings.append({
                    "rule": "R-CONTENT-005", "location": f"roles[{item.get('role', '')}]",
                    "message": str(item.get("message") or ""), "advisory": True,
                    "kind": item.get("kind"),
                })
        except Exception:  # noqa: BLE001 - preflight advisory must not break authoring
            pass
    return {"ok": all(c["ok"] is not False for c in checks), "checked_count": len(checks),
            "checks": checks, "warnings": warnings}
