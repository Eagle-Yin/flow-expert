# -*- coding: utf-8 -*-
"""
《流程支撑文件》Excel 解析器（供 MCP 调用）
特性：
1. 表头签名强校验（逐字），不符即阻断，不生成文档
2. 纵向合并的"分组列"自动向下填充（L5 / BI页面名称 / 属性字段分类 / 业务场景）
3. 允许同名列（备注 / 备注_2），按列位而非列名映射，避免静默错配
4. 支持两版比对：输出「变更摘要」（新增 / 修改 / 删除），供人一眼确认
用法：
  python3 parse_support.py 流程支撑文件.xlsx -o support_data.json
  python3 parse_support.py 流程支撑文件.xlsx --diff 旧版.json -o support_data.json
"""
import json, re, sys, hashlib, argparse
from openpyxl import load_workbook

# ============ 表头签名（逐字来自用户定稿 Excel，禁止改字 / 改序 / 增删列）============
SIG = {
    # **2026-12-15 用户要求删掉末尾多余列**（原有两个重名的「备注」）→ 13 列
    "1、BI清单": ["序号", "L5", "BI页面名称", "属性字段分类", "属性字段名称", "属性字段说明",
                 "字段格式", "是否可编辑", "编辑方式", "是否必填", "新增/引用", "来源", "备注"],
    # **2026-12-15 用户要求删掉末尾多余列**（全空的「备注」）→ 13 列
    "2、L6清单": ["L5编号", "L5活动", "业务场景", "L6编号", "L6任务", "L6作业顺序/操作步骤描述",
                 "L6责任角色", "知会规则", "知会角色", "是否线上化", "是否AI",
                 "现状问题描述", "流程设计建议"],
    "3、业务规则": ["规则编号", "所属L5", "所属L6", "规则名称", "规则描述", "是否IT实现"],
}
# 分组列：纵向合并且需向下填充（列位从 1 开始）
GROUP_COLS = {
    "1、BI清单": [2, 3, 4],      # L5 / BI页面名称 / 属性字段分类
    "2、L6清单": [1, 2, 3],      # L5编号 / L5活动 / 业务场景
    "3、业务规则": [],
}
# 记录主键（用于 diff）
KEY_COL = {"1、BI清单": 1, "2、L6清单": 4, "3、业务规则": 1}   # 序号 / L6编号 / 规则编号

# **2026-12-15 按用户要求删两列**：归属流程文件版本 / 当前版本。
# 同时删了「文件内容说明」部分（原 SIG_CONTENT）——其内容转记到文档，不再在表里显示。
SIG_VERSION = ["归属L4名称", "流程支撑文件名称", "拟制/修订责任人",
               "拟制/修订日期", "拟制/修订说明"]
SIG_CONTENT = []

class HeaderMismatch(Exception):
    pass

def norm(s):
    return re.sub(r"\s+", "", str(s or ""))

def txt(ws, r, c):
    v = ws.cell(r, c).value
    if v is None:
        return ""
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    return str(v).strip()

def check_header(actual, expected, where):
    if len(actual) != len(expected):
        raise HeaderMismatch(f"{where} 列数不符：期望 {len(expected)} 列，实际 {len(actual)} 列")
    for i, (a, e) in enumerate(zip(actual, expected)):
        if str(a or "").strip() != e and norm(a) != norm(e):
            raise HeaderMismatch(f"{where} 第{i+1}列表头不符：期望「{e}」，实际「{a}」")

def parse_version(ws):
    """文件说明页：版本说明表 + 文件内容说明"""
    # 动态定位两张表的表头行（版本登记插入行后位置会下移，不能写死行号）
    hdr_row = next((r for r in range(1, ws.max_row + 1) if txt(ws, r, 1) == SIG_VERSION[0]), None)
    if hdr_row is None:
        raise HeaderMismatch("文件说明 未找到版本表表头（期望首列为「归属L4名称」）")
    check_header([txt(ws, hdr_row, c) for c in range(1, len(SIG_VERSION) + 1)], SIG_VERSION, "文件说明·版本表")
    # **「文件内容说明」分节已按用户要求删除**（2026-12-15）——
    # 原代码硬要求它有「文件内容说明」标题行，删了就抛 HeaderMismatch。
    # 现在改为：找得到就照旧解析，找不到视为「没有这一节」→ contents 为空，不判红。
    sec_row = next((r for r in range(hdr_row + 1, ws.max_row + 1)
                    if txt(ws, r, 1) == "文件内容说明"), None)
    versions, carry = [], {}
    for r in range(hdr_row + 1, sec_row if sec_row is not None else ws.max_row + 1):
        row = [txt(ws, r, c) for c in range(1, len(SIG_VERSION) + 1)]
        for c in (1, 2, 3):                   # 归属L4 / 归属版本 / 支撑文件名 纵向合并向下填充
            if row[c-1]:
                carry[c] = row[c-1]
            else:
                row[c-1] = carry.get(c, "")
        if not row[3]:                        # 无版本号的行视为空行
            continue
        versions.append(dict(zip(
            ["l4_name", "doc_version", "file_name", "version", "owner", "date", "note"], row)))
    # 内容说明表（分节标题下一行起）——**分节已删则跳过**，返回空 contents
    contents = []
    if sec_row is not None and SIG_CONTENT:
        chr_ = sec_row + 1
        check_header([txt(ws, chr_, 1), txt(ws, chr_, 2)], SIG_CONTENT,
                     "文件说明·内容说明表")
        for r in range(chr_ + 1, ws.max_row + 1):
            name, desc = txt(ws, r, 1), txt(ws, r, 2)
            if name:
                contents.append({"file_name": name, "purpose": desc})
    # 版本表数据行截止到「内容说明」或页尾（sec_row 可能为 None）
    return {"versions": versions, "contents": contents}

def parse_sheet(ws, name):
    ncol = len(SIG[name])
    check_header([txt(ws, 1, c) for c in range(1, ncol + 1)], SIG[name], name)
    keys = []
    seen = {}
    for h in SIG[name]:                       # 同名列自动加序号，按列位映射
        if h in seen:
            seen[h] += 1
            keys.append(f"{h}_{seen[h]}")
        else:
            seen[h] = 1
            keys.append(h)
    rows, carry = [], {}
    for r in range(2, ws.max_row + 1):
        vals = [txt(ws, r, c) for c in range(1, ncol + 1)]
        if not any(vals):
            continue
        for c in GROUP_COLS[name]:            # 合并分组列向下填充
            if vals[c-1]:
                carry[c] = vals[c-1]
            else:
                vals[c-1] = carry.get(c, "")
        rec = dict(zip(keys, vals))
        rec["_row"] = r
        rows.append(rec)
    # 主键唯一性校验（重复编号是最常见的人工误操作）
    kc = KEY_COL[name]
    seen_key, dup = set(), []
    for rec in rows:
        k = rec[keys[kc-1]]
        if not k:
            continue
        if k in seen_key:
            dup.append(f"{k}（第{rec['_row']}行）")
        seen_key.add(k)
    if dup:
        raise HeaderMismatch(f"{name} 主键重复：{', '.join(dup)}")
    return rows

def fingerprint(path, data):
    h = hashlib.md5(open(path, "rb").read()).hexdigest()[:12]
    return {"file_md5": h,
            "counts": {"BI字段": len(data["bi_list"]), "L6任务": len(data["l6_list"]),
                       "业务规则": len(data["business_rules"])}}

def diff(old, new, sheet_key, key_field):
    """按主键比对，输出可读变更摘要"""
    o = {str(x.get(key_field, "")): x for x in old.get(sheet_key, [])}
    n = {str(x.get(key_field, "")): x for x in new.get(sheet_key, [])}
    added = [k for k in n if k not in o]
    removed = [k for k in o if k not in n]
    changed = []
    for k in n:
        if k in o:
            for f, v in n[k].items():
                if f in ("_row",):
                    continue
                if str(o[k].get(f, "")) != str(v):
                    changed.append({"key": k, "field": f, "old": str(o[k].get(f, "")), "new": str(v)})
    return {"added": added, "removed": removed, "changed": changed}

def main(path, out, old_path=None):
    wb = load_workbook(path, data_only=True)
    need = list(SIG.keys()) + ["文件说明"]
    missing = [n for n in need if n not in wb.sheetnames]
    if missing:
        raise HeaderMismatch(f"缺少子表：{missing}（子表名与列序禁止改动）")
    data = {
        "meta": parse_version(wb["文件说明"]),
        "bi_list": parse_sheet(wb["1、BI清单"], "1、BI清单"),
        "l6_list": parse_sheet(wb["2、L6清单"], "2、L6清单"),
        "business_rules": parse_sheet(wb["3、业务规则"], "3、业务规则"),
    }
    data["fingerprint"] = fingerprint(path, data)
    result = {"pass": True, "fingerprint": data["fingerprint"]}
    if old_path:
        old = json.load(open(old_path, encoding="utf-8"))
        d = {"bi_list": diff(old, data, "bi_list", "序号"),
             "l6_list": diff(old, data, "l6_list", "L6编号"),
             "business_rules": diff(old, data, "business_rules", "规则编号")}
        result["diff"] = d
        result["diff_summary"] = {
            "BI字段": f"+{len(d['bi_list']['added'])} / -{len(d['bi_list']['removed'])} / 改{len(d['bi_list']['changed'])}",
            "L6任务": f"+{len(d['l6_list']['added'])} / -{len(d['l6_list']['removed'])} / 改{len(d['l6_list']['changed'])}",
            "业务规则": f"+{len(d['business_rules']['added'])} / -{len(d['business_rules']['removed'])} / 改{len(d['business_rules']['changed'])}",
        }
    json.dump(data, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False))

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("xlsx"); p.add_argument("-o", "--out", default="support_data.json")
    p.add_argument("--diff", dest="old", default=None)
    a = p.parse_args()
    try:
        main(a.xlsx, a.out, a.old)
    except HeaderMismatch as e:
        print(json.dumps({"pass": False, "block_items": [str(e)]}, ensure_ascii=False))
        sys.exit(2)
