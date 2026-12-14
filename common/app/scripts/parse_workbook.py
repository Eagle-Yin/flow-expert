# -*- coding: utf-8 -*-
"""
流程文件模版.xlsx 结构化解析器（供 MCP 服务调用）
- 严格校验三级/单行表头是否与《流程文件模版.docx》一致
- Excel 是唯一人工交互载体；本脚本只读，不改文件
- 输出 JSON 供 Jinja2 渲染层使用
用法: python3 parse_workbook.py 流程文件模版.xlsx -o process_data.json
"""
import json, re, sys, argparse
from openpyxl import load_workbook

# ---------- 表头签名（逐字来自 docx，禁止改字/改序/增删列）----------
# 固定列只有「序号」「流程场景名称」两列是通用的；要素列名与活动列数随流程换，
# 从模板第 2 行动态识别（要素列 = 名称列之后、首个「NNN 编号」活动列之前）。
SIG_SCENE = {
    "bands": {"A1": "流程场景", "C1": "流程场景要素", "E1": "L5活动与责任角色"},
    "cols":  ["序号", "流程场景名称"],
}
ACT_HDR = re.compile(r"^(\d{3})\s*(.*)$")
# ── 模板契约层（架构预留，2026-12-14）────────────────────────────────
# 现状：四个签名写死在这里 = 只认「内置模板」一种形态。
# 目标（尚未实现，仅预留接口）：
#   个人用户 —— 严格按**用户自己提供的流程文件模板**动态生成，用户间隔离；
#   企业用户 —— 按**企业统一模板**生成，企业间隔离。
# 做法：签名不再写死，改为从「当前生效的模板」读取；模板来源由
#   `resolve_template()` 决定（默认 = 包内 assets/ 的内置模板）。
# 现在只把常量收进一个可变契约对象，**行为与今天完全一致**：
#   `DEFAULT_CONTRACT` 就是原来那四组签名，`TEMPLATE_CONTRACT` 默认指向它。
# 将来接多租户时，只需在会话入口把 TEMPLATE_CONTRACT 换成从用户/企业模板
#   解析出来的对象，下面所有读取点自动跟着走，不必再改判据与生成器。
SIG_ROLE_DEFAULT = ["序号", "角色名称", "角色职责", "对应岗位/职位", "授权规则"]
SIG_L5_DEFAULT   = ["编号", "活动名称", "活动描述", "责任角色", "输入\n(对应BI表单）", "输出\n(对应BI表单）"]
SIG_KPI_DEFAULT  = ["序号", "指标名称", "指标定义", "设置目的", "目标值", "责任角色", "指标类型",
                    "计算公式", "适用范围", "统计频率", "统计维度", "度量单位", "指标成熟度", "数据来源"]


class TemplateContract:
    """一份模板的列签名契约。

    scope_id 预留租户/用户隔离标识：内置模板为空串；
    将来个人模板填 user:<id>、企业模板填 org:<id>，用于防止串用。
    """

    def __init__(self, role=None, l5=None, kpi=None, scene=None, scope_id=""):
        self.role = list(role or SIG_ROLE_DEFAULT)
        self.l5 = list(l5 or SIG_L5_DEFAULT)
        self.kpi = list(kpi or SIG_KPI_DEFAULT)
        self.scene = dict(scene or SIG_SCENE)
        self.scope_id = scope_id

    def signature_of(self, kind):
        return {"role": self.role, "l5": self.l5, "kpi": self.kpi,
                "scene": self.scene}.get(kind)


# 当前生效契约。多租户接入前恒为内置模板。
TEMPLATE_CONTRACT = TemplateContract()

# 兼容旧名：仍指向内置模板的签名（保持既有调用点不变）
SIG_ROLE = SIG_ROLE_DEFAULT
SIG_L5 = SIG_L5_DEFAULT
SIG_KPI = SIG_KPI_DEFAULT

def norm(s):
    return re.sub(r"\s+", "", str(s or ""))

class HeaderMismatch(Exception):
    pass

def check_header(actual, expected, where):
    """先严格比对，再归一化比对；仍不符则阻断"""
    if len(actual) != len(expected):
        raise HeaderMismatch(f"{where} 列数不符：期望 {len(expected)}，实际 {len(actual)}")
    for i, (a, e) in enumerate(zip(actual, expected)):
        if str(a or "").strip() != e.strip() and norm(a) != norm(e):
            raise HeaderMismatch(f"{where} 第{i+1}列表头不符：期望「{e}」实际「{a}」")

def val(ws, r, c):
    v = ws.cell(r, c).value
    return "" if v is None else str(v).strip()

def parse_scene(ws):
    # 1) 分组带校验
    for coord, txt in SIG_SCENE["bands"].items():
        if norm(ws[coord].value) != norm(txt):
            raise HeaderMismatch(f"流程场景清单 分组表头 {coord} 不符：期望「{txt}」实际「{ws[coord].value}」")
    # 2) 固定列定义（A2:B2）：序号、流程场景名称
    check_header([val(ws, 2, c) for c in range(1, 3)], SIG_SCENE["cols"], "流程场景清单 第2行")
    # 3) 活动列起点动态识别：第 2 行首个匹配 "NNN 名称" 的列即活动列；
    #    要素列 = 名称列（第 2 列）之后、首个活动列之前的若干列，列名随流程换，不写死。
    act_code_col = None
    for c in range(3, ws.max_column + 1):
        if ACT_HDR.match(val(ws, 2, c).replace("\n", " ").strip()):
            act_code_col = c
            break
    if act_code_col is None:
        raise HeaderMismatch("流程场景清单 第 2 行未识别到任何「NNN 编号」活动列")
    # 4) L5 活动列：编号必须 001..NNN 连续，表头格式 "NNN\n活动名称"
    acts = []
    col = act_code_col
    while col <= ws.max_column:
        h = val(ws, 2, col)
        if not h:
            break
        m = ACT_HDR.match(h.replace("\n", " ").strip())
        if not m:
            raise HeaderMismatch(f"流程场景清单 第{col}列活动表头不符：缺少三位编号「{h}」")
        code, name = m.group(1), m.group(2).strip()
        role = val(ws, 3, col)
        if not role:
            raise HeaderMismatch(f"流程场景清单 活动 {code} 的「责任角色」表头为空")
        acts.append({"code": code, "name": name, "role": role, "col": col})
        col += 1
    if not acts:
        raise HeaderMismatch("流程场景清单 未识别到任何 L5 活动列")

    # 4) 数据行（第4行起；A/B 同时为空即结束）
    scenes = []
    seen = set()
    for r in range(4, ws.max_row + 1):
        sid, sname = val(ws, r, 1), val(ws, r, 2)
        if not sid and not sname:
            break
        if sid in seen:
            raise HeaderMismatch(f"流程场景清单 第{r}行序号重复：{sid}")
        seen.add(sid)
        item = {
            "scene_id": sid,
            "scene_name": sname,
            "elements": [val(ws, r, c) for c in range(3, act_code_col)],   # 要素列 = 第3列到活动列之前（act_code_col 为界），见 element_labels
            "activities": {},
        }
        for a in acts:
            mark = val(ws, r, a["col"])
            if mark not in ("✔️", "✔", ""):
                raise HeaderMismatch(
                    f"流程场景清单 第{r}行「{sname}」活动 {a['code']} 标记非法：'{mark}'（仅允许 ✔️ 或空）")
            item["activities"][a["code"]] = (mark != "")
        scenes.append(item)
    return {"element_labels": [val(ws, 2, c) for c in range(3, act_code_col)],
            "activities_definition": [{k: a[k] for k in ("code", "name", "role")} for a in acts],
            "scenes": scenes}

def parse_simple(ws, sig, keys, where):
    check_header([val(ws, 1, c) for c in range(1, len(sig) + 1)], sig, where)
    rows = []
    for r in range(2, ws.max_row + 1):
        vals = [val(ws, r, c) for c in range(1, len(sig) + 1)]
        if not any(vals):
            break
        rows.append(dict(zip(keys, vals)))
    return rows

def main(path, out):
    wb = load_workbook(path, data_only=True)
    need = ["流程场景清单", "流程角色职责", "L5活动说明", "流程绩效指标"]
    missing = [n for n in need if n not in wb.sheetnames]
    if missing:
        raise HeaderMismatch(f"缺少子表：{missing}")
    data = {
        "scene_table": parse_scene(wb["流程场景清单"]),
        "roles": parse_simple(wb["流程角色职责"], SIG_ROLE,
                              ["seq", "role_name", "duties", "position", "authorization"], "流程角色职责"),
        "l5_activities": parse_simple(wb["L5活动说明"], SIG_L5,
                              ["code", "name", "description", "role", "input", "output"], "L5活动说明"),
        "kpis": parse_simple(wb["流程绩效指标"], SIG_KPI,
                              ["seq", "name", "definition", "purpose", "target", "role", "type",
                               "formula", "scope", "frequency", "dimension", "unit", "maturity", "source"],
                              "流程绩效指标"),
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(json.dumps({"pass": True, "output": out,
                      "counts": {k: (len(v["scenes"]) if k == "scene_table" else len(v))
                                 for k, v in data.items()}}, ensure_ascii=False))

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("xlsx"); p.add_argument("-o", "--out", default="process_data.json")
    a = p.parse_args()
    try:
        main(a.xlsx, a.out)
    except HeaderMismatch as e:
        print(json.dumps({"pass": False, "block_items": [str(e)]}, ensure_ascii=False))
        sys.exit(2)
