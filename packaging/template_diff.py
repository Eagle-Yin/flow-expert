# -*- coding: utf-8 -*-
"""REQ-77 支撑表「模板为唯一源」差量自检 template_diff（S1）。

用法: python packaging/template_diff.py <sheet_token>
读：数据根 assets/流程支撑文件.xlsx + 线上该 sheet 的 values / DV / public 权限
输出：逐项 PASS/FAIL（V6 六项 + DV 违规值），末行 TEMPLATE_DIFF PASS n / FAIL m
"""
import os
import sys

sys.path.insert(0, r"C:\Users\blues\flow-expert\common\app\scripts")
import sheet_from_template as sft  # noqa: E402

DR = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or r"C:\Users\blues\.dsh\im\process-expert-run"
XLSX = os.path.join(DR, "assets", "流程支撑文件.xlsx")
from openpyxl import load_workbook  # noqa: E402
from openpyxl.utils import range_boundaries as rb  # noqa: E402


def vals(token, sid, rng):
    r = sft.api("/sheets/v2/spreadsheets/%s/values/%s!%s" % (token, sid, rng), token=sft.tok())
    return ((r.get("data") or {}).get("valueRange") or {}).get("values") or []


def main(token):
    res = []
    rec = lambda c, ok, d: res.append((c, bool(ok), str(d)[:160]))
    t = sft.tabs(token)
    wb = load_workbook(XLSX)
    sid = {k: v["sheet_id"] for k, v in t.items()}

    # ① 编辑权限
    p = sft.api("/drive/v1/permissions/%s/public?type=sheet" % token, token=sft.tok())
    lse = ((p.get("data") or {}).get("permission_public") or {}).get("link_share_entity")
    rec("①编辑权限（public link_share_entity 可编辑）", lse in ("tenant_editable", "anyone_editable"), "link_share_entity=%s" % lse)

    # ② 文件说明：B 列页签名称 / 日期格式 / 说明文
    ws = wb["文件说明"]
    shu = vals(token, sid["文件说明"], "A1:E5")
    bcol = [str((r + [""] * 5)[1]).strip() for r in shu[1:4]]
    rec("②a 文件说明 B 列含 1、2、3 页签名称", bcol == ["1、BI清单", "2、L6清单", "3、业务规则"], bcol)
    dd = [str((r + [""] * 5)[3]).strip() for r in shu[1:4]]
    import re as _re
    rec("②b 日期格式（yyyy-mm-dd 或 yyyy/mm/dd）", all(_re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$", x) for x in dd if x), dd)
    dd2 = [str((r + [""] * 5)[4]).strip() for r in shu[1:4]]
    rec("②c 说明文不是沟通确认（不含待确认/请确认/核验等词）", all(x and not any(k in x for k in ("待确认", "请确认", "须业务核验", "待核验")) for x in dd2), [x[:24] for x in dd2])

    # ③ BI 的 L5 与 L6 清单的 L5 活动一致
    l6 = vals(token, sid["2、L6清单"], "A1:T25")
    l5 = {}
    for r in l6[1:]:
        r = (r + [""] * 20)
        code = str(r[0]).strip(); nm = str(r[1]).strip()
        if code: l5[code] = nm
    bi = vals(token, sid["1、BI清单"], "A1:M35")
    bad = []
    _last = ""
    for r in bi[1:]:
        r = (r + [""] * 13)
        v = ("" if len(r) < 2 or r[1] is None else str(r[1])).strip()
        if not v:
            v = _last          # 合并格只有锚点有值 → 向下填充
        else:
            _last = v
        if not v: continue
        parts = v.replace("/", " ").split(None, 1)
        if len(parts) == 2 and parts[0] in l5 and l5[parts[0]] == parts[1]:
            continue
        bad.append(v)
    rec("③ BI 的 L5 均在 L6 清单 L5 活动内（编号+名称）", not bad, "bad=%s" % bad[:6])

    # ④ L6 的 L/M 列（流程设计建议/备注）无内容（空列不凑字）
    l6v = vals(token, sid["2、L6清单"], "A1:T25")
    nonempty = [(i + 1, l6v[i][11:14]) for i in range(1, len(l6v)) if any(str(x).strip() for x in (l6v[i][11:14] if len(l6v[i]) > 11 else []) if x)]
    rec("④ L6 的 L/M 列为空（不硬凑）", not nonempty, "nonempty=%s" % nonempty[:4])

    # ⑤ 业务规则不出现不存在的活动编号（如 019）
    rules = vals(token, sid["3、业务规则"], "A1:F15")
    codes = set(l5)
    badr = []
    for r in rules[1:]:
        r = (r + [""] * 6)
        refs = _re.findall(r"\b(\d{3})\b", str(r[1]))
        for x in refs:
            if x not in codes: badr.append((r[0], x))
    l6codes = set(str((r + [""] * 20)[3]).strip() for r in l6[1:] if str((r + [""] * 20)[3]).strip())
    for r in rules[1:]:
        r = (r + [""] * 6)
        for x in _re.findall(r"\b\d{3}-\d{2}\b", str(r[2])):
            if x not in l6codes: badr.append((r[0], x))
    rec("⑤ 业务规则的 L5/L6 编号都存在", not badr, "bad=%s" % badr[:8])

    # ⑥ DV 值全在选项内
    from openpyxl.utils import get_column_letter as gl, column_index_from_string as ci
    viol = []
    for nm, s in t.items():
        gp = s.get("grid_properties") or {}
        r = sft.api("/sheets/v2/spreadsheets/%s/dataValidation?range=%s!A1:%s%d" % (token, s["sheet_id"], gl(gp.get("column_count") or 20), gp.get("row_count") or 50), token=sft.tok())
        dvs = (r.get("data") or {}).get("dataValidations") or []
        vv = vals(token, s["sheet_id"], "A1:T60")
        for dv in dvs:
            opts = dv.get("conditionValues") or []
            if dv.get("dataValidationType") != "list":
                continue
            for rg in dv.get("ranges") or []:
                c1, r1, c2, r2 = rb(rg.split("!")[-1])
                for rr in range(r1, min(r2, len(vv)) + 1):
                    row = vv[rr - 1] if rr - 1 < len(vv) else []
                    for cc in range(c1, c2 + 1):
                        v = str(row[cc - 1]).strip() if cc - 1 < len(row) and row[cc - 1] is not None else ""
                        if v and v not in opts: viol.append((nm, rg.split("!")[-1], v))
    rec("⑥ 所有 DV 单元格的值都在选项内", not viol, "viol=%d %s" % (len(viol), viol[:5]))

    for c, ok, d in res:
        print(("PASS " if ok else "FAIL ") + c + " | " + d)
    np = sum(1 for _, ok, _ in res if ok)
    print("TEMPLATE_DIFF PASS %d / FAIL %d" % (np, len(res) - np))
    return 0 if np == len(res) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "LublsJPithXEUBtvfXocFIQOn5d"))
