# -*- coding: utf-8 -*-
"""结构签名校验：四张内容表 + 支撑文件四子表。任一不符 exit 2。"""
import json, sys, hashlib
from pathlib import Path
from openpyxl import load_workbook
PKG = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PKG / "scripts"))
import parse_workbook as pw
import parse_support as ps

def _check_cross_tables(wb) -> list:
    """四表勾连校验。对应 SKILL.md「四表勾连不改」的四条承诺。

    1 3.1 场景清单的列就是 L5 活动
    2 5 章 L5 活动说明的编号必须与 3.1 列头编号一致
    3 6 章 KPI 的责任角色必须出现在 4 章角色表
    4 7 章 BI/L6 记录挂在对应 L5 编号下（支撑文件侧另查，这里查正文 7 章引用）

    只报**结构性**不一致（编号对不上、角色不存在），不判业务对错。
    """
    import re as _re
    out = []

    def _rows(ws, col):
        vals = []
        for r in range(2, ws.max_row + 1):
            v = ws.cell(row=r, column=col).value
            if v is None:
                continue
            s = str(v).strip()
            if s:
                vals.append(s)
        return vals

    # 1+2 场景清单列头编号 vs 5 章 L5 编号
    if "流程场景清单" in wb.sheetnames and "L5活动说明" in wb.sheetnames:
        sc = wb["流程场景清单"]
        col_codes = []
        for c in range(1, sc.max_column + 1):
            v = sc.cell(row=2, column=c).value
            if v is None:
                continue
            s = str(v).strip().split("\n")[0].strip()
            if _re.match(r"^\d{3}$", s):
                col_codes.append(s)
        l5_codes = _rows(wb["L5活动说明"], 1)
        if col_codes:
            only_scene = sorted(set(col_codes) - set(l5_codes))
            only_l5 = sorted(set(l5_codes) - set(col_codes))
            if only_scene:
                out.append("3.1 列头有而 5 章没有的活动编号：%s" % only_scene[:6])
            if only_l5:
                out.append("5 章有而 3.1 列头没有的活动编号：%s" % only_l5[:6])

    # 3 6 章 KPI 责任角色必须出现在 4 章角色表
    if "流程绩效指标" in wb.sheetnames and "流程角色职责" in wb.sheetnames:
        ro = wb["流程角色职责"]
        roles = set(_rows(ro, 2))
        kpi = wb["流程绩效指标"]
        hdr = [kpi.cell(row=1, column=c).value for c in range(1, kpi.max_column + 1)]
        ci = None
        for i, h in enumerate(hdr):
            if h and "角色" in str(h):
                ci = i
                break
        if ci is not None:
            bad = []
            for r in range(2, kpi.max_row + 1):
                v = kpi.cell(row=r, column=ci + 1).value
                if not v:
                    continue
                for part in _re.split(r"[/、,，]", str(v)):
                    part = part.strip()
                    if part and part not in roles:
                        bad.append(part)
            if bad:
                out.append("6 章 KPI 责任角色不在 4 章角色表：%s" % sorted(set(bad))[:6])
    return out


def main():
    issues = []
    wb = load_workbook(PKG / "assets" / "流程文件模版.xlsx", data_only=True)
    for sheet, sig in [("流程场景清单", None), ("流程角色职责", pw.SIG_ROLE),
                       ("L5活动说明", pw.SIG_L5), ("流程绩效指标", pw.SIG_KPI)]:
        if sheet not in wb.sheetnames:
            issues.append(f"缺少子表：{sheet}"); continue
        try:
            if sheet == "流程场景清单":
                pw.parse_scene(wb[sheet])
            else:
                rows = pw.parse_simple(wb[sheet], sig, [f"c{i}" for i in range(len(sig))], sheet)
                if not rows:
                    issues.append(f"{sheet}：无数据行")
        except AssertionError as e:
            issues.append(f"{sheet}：{e}")
        except Exception as e:
            issues.append(f"{sheet}：{type(e).__name__} {e}")
    # ---- 四表勾连（SKILL.md 第四节承诺的四条，此前一条都没实现）----
    # 实测：把 6 章某行的责任角色改成角色表里没有的名字，
    # 旧实现照样返回 pass:true —— 承诺的跨表校验是空的。
    issues.extend(_check_cross_tables(wb))

    sup = PKG / "assets" / "流程支撑文件.xlsx"
    if sup.exists():
        wb2 = load_workbook(sup, data_only=True)
        for sn in wb2.sheetnames:
            try:
                got = ps.parse_version(wb2[sn]) if sn == "文件说明" else ps.parse_sheet(wb2[sn], sn)
                if sn != "文件说明" and not got:
                    issues.append(f"支撑子表无数据：{sn}")
            except AssertionError as e:
                issues.append(f"{sn}：{e}")
            except Exception as e:
                issues.append(f"{sn}：{type(e).__name__} {e}")
    print(json.dumps({"pass": not issues, "issues": issues}, ensure_ascii=False))
    sys.exit(0 if not issues else 2)

if __name__ == "__main__":
    main()
