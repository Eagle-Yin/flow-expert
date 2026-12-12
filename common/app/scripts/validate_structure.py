# -*- coding: utf-8 -*-
"""结构签名校验：四张内容表 + 支撑文件四子表。任一不符 exit 2。"""
import json, sys, hashlib
from pathlib import Path
from openpyxl import load_workbook
PKG = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PKG / "scripts"))
import parse_workbook as pw
import parse_support as ps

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
