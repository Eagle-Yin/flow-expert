"""场景清单格式自检（所有流程通用）——导出在线表后逐条核对格式，不通过即拒绝交付。

用法：python scripts/sheet_spec.py <spreadsheet_token>
被 sheet_from_template.build_scene() 在写完数据与样式后自动调用。
"""
import json
import os
import sys
import time
import urllib.request

import openpyxl

sys.path.insert(0, os.path.dirname(__file__))

TITLE_GRAY = "FFDEE0E3"      # 第一、二行（组名 / 活动编号名称）
SUB_GRAY = "FFF8F9FA"        # 第三行（要素列名 / 责任角色）
LINE_PX = 13                 # 一个汉字约占的像素（线上实测）
CW = 13.0 / 9.0              # 1 汉字 ≈ 1.44 列宽字（13px/汉字 ÷ 9px/列宽字）；判据把读回的列宽字折算成汉字比较


def _api(path, body, token, method="GET"):
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + path,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + token,
                                          "Content-Type": "application/json"}, method=method)
    return json.load(urllib.request.urlopen(req, timeout=90))


def export_xlsx(sheet_token, out, tenant):
    """把在线表导出成 xlsx（格式的唯一可读回通道：样式没有读接口）。"""
    ticket = _api("/drive/v1/export_tasks", {"file_extension": "xlsx", "token": sheet_token, "type": "sheet"}, tenant,
                  "POST")["data"]["ticket"]
    for _ in range(15):
        got = (_api("/drive/v1/export_tasks/%s?token=%s" % (ticket, sheet_token), None, tenant).get("data") or {}).get("result") or {}
        if got.get("file_token"):
            req = urllib.request.Request("https://open.feishu.cn/open-apis/drive/v1/export_tasks/file/%s/download"
                                         % got["file_token"], headers={"Authorization": "Bearer " + tenant})
            with open(out, "wb") as fh:
                fh.write(urllib.request.urlopen(req, timeout=120).read())
            return out
        time.sleep(3)
    raise RuntimeError("导出超时：%s" % sheet_token)


def cjk(x):
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in str(x or "")) / 2.0


def check(sheet_token, model, tenant, out_path=None):
    """返回失败清单；空列表＝全过。模型与生成端同源，保证判据不漂；不认识任何具体流程。"""
    # 导出是异步快照：刚写完就导，偶尔导到「表头还没落盘」的空表。空表重导，不当成格式错误。
    out = out_path or os.path.join(os.path.dirname(__file__), "..", "cache_spec.xlsx")
    for _ in range(3):
        out = export_xlsx(sheet_token, out, tenant)
        wb = openpyxl.load_workbook(out)
        ws = wb["流程场景清单"] if "流程场景清单" in wb.sheetnames else wb.active
        if ws["A1"].value:
            break
        time.sleep(2)
    elems = model["element_labels"]
    acts = model["activities_definition"]
    scene = model
    last = 2 + len(elems) + len(acts)
    fails = []

    # 0 页签：一个流程一份文件，只留「流程场景清单」一张表页；模板复制带来的多余页签必须删掉
    names = openpyxl.load_workbook(out).sheetnames
    if len(names) != 1 or names[0] != "流程场景清单":
        fails.append("页签应只有「流程场景清单」一张，实际 %d 个：%s" % (len(names), "／".join(names)))
    if ws.freeze_panes is not None:
        fails.append("场景清单表仍有冻结 %s（兵哥 2026-12-08 定：取消冻结）" % ws.freeze_panes)

    def need(cond, msg):
        if not cond:
            fails.append(msg)

    # 1 组名行 + 列名行（照模板）：组名在第 1 行、序号/名称/要素名/活动名在第 2 行、角色在第 3 行
    need(ws["A1"].value == "流程场景", "A1 组名不是「流程场景」")
    need(ws["A2"].value == "序号", "A2 不是「序号」")
    need(ws["B2"].value == "流程场景名称", "B2 不是「流程场景名称」")
    need(ws["C1"].value == "流程场景要素", "C1 组名不是「流程场景要素」")
    act_first_i = 3 + len(elems)
    need(ws.cell(1, act_first_i).value == "L5活动与责任角色",
         "第 %d 列组名不是「L5活动与责任角色」" % act_first_i)
    for i, lab in enumerate(elems):
        got = ws.cell(2, 3 + i).value          # 要素列名在第 2 行（模板 C2:D2）
        need((got or "").replace("\n", "") == lab.replace("\n", ""),
             "第 %d 个要素列缺列名/不符：期望「%s」实际「%s」" % (i + 1, lab, got))

    # 2 合并块照模板：三组组头各在第 1 行跨其列、序号/名称/要素列各跨 2-3 行、活动组头跨 1 行
    m = {str(r) for r in ws.merged_cells.ranges}
    span = openpyxl.utils.get_column_letter(2 + len(elems))
    act_first = openpyxl.utils.get_column_letter(3 + len(elems))
    last_l = openpyxl.utils.get_column_letter(last)
    for rg in ("A1:B1", "C1:%s1" % span, "%s1:%s1" % (act_first, last_l), "A2:A3", "B2:B3"):
        need(rg in m, "缺合并块 %s" % rg)
    for ei in range(len(elems)):
        ci = openpyxl.utils.get_column_letter(3 + ei)
        need("%s2:%s3" % (ci, ci) in m, "缺要素列名合并块 %s2:%s3" % (ci, ci))
    # 要素同值的相邻场景必须纵向合并
    for ei in range(len(elems)):
        col = 3 + ei
        i = 0
        while i < len(scene["scenes"]):
            j = i
            while (j + 1 < len(scene["scenes"])
                   and scene["scenes"][j + 1]["elements"][ei] == scene["scenes"][i]["elements"][ei]):
                j += 1
            if j > i:
                rg = "%s%d:%s%d" % (openpyxl.utils.get_column_letter(col), 4 + i,
                                    openpyxl.utils.get_column_letter(col), 4 + j)
                need(rg in m, "要素同值未合并 %s" % rg)
            i = j + 1

    # 合并区只有左上格带样式，被覆盖的格子跳过
    anchor, covered = set(), set()
    for rg in ws.merged_cells.ranges:
        for r in range(rg.min_row, rg.max_row + 1):
            for c in range(rg.min_col, rg.max_col + 1):
                (anchor if (r, c) == (rg.min_row, rg.min_col) else covered).add((r, c))

    def wx(c):
        return ws.column_dimensions[openpyxl.utils.get_column_letter(c)].width or 0

    span_w = {(rg.min_row, rg.min_col): sum(wx(c2) for c2 in range(rg.min_col, rg.max_col + 1))
              for rg in ws.merged_cells.ranges}

    # 3 底色只用模板三色：组名行与列名行灰、角色行浅灰、数据白；1/2 行加粗
    for c in range(1, last + 1):
        for rr, want, label in ((1, TITLE_GRAY, "模板灰"), (2, TITLE_GRAY, "模板灰"), (3, SUB_GRAY, "模板浅灰")):
            if (rr, c) in covered:
                continue
            need(ws.cell(rr, c).fill.fgColor.rgb == want, "第%d行 %d 列底色不是%s" % (rr, c, label))
        need(ws.cell(4, c).fill.fill_type in (None, "none"), "第4行 %d 列被额外上了底色" % c)
        for rr in (1, 2):
            if (rr, c) in covered:
                continue
            need(bool(ws.cell(rr, c).font.bold), "第%d行 %d 列未加粗（组名与列名/活动名必须加粗）" % (rr, c))

    # 4 对齐：全表居中，场景名称靠左；全表折行；每一格（含空格）都要有边框
    for r in range(1, 4 + len(scene["scenes"])):
        for c in range(1, last + 1):
            cell = ws.cell(r, c)
            if (r, c) in covered:
                continue
            want = "left" if (c == 2 and r >= 4) else "center"
            need((cell.alignment.horizontal or "") == want, "%s%d 对齐应为 %s" % (
                openpyxl.utils.get_column_letter(c), r, want))
            need((cell.alignment.vertical or "") == "center", "%s%d 未上下居中" % (
                openpyxl.utils.get_column_letter(c), r))
            bd = cell.border
            need(all(side.style for side in (bd.left, bd.right, bd.top, bd.bottom)),
                 "%s%d 缺边框（模板每格四边细黑框，空格也要有）" % (
                     openpyxl.utils.get_column_letter(c), r))
            # 折行靠自动 wrap（列宽按 2 行定、值里不插 \n）：wrap 开关接口改不动，
            # 所以判据盯的是「整个值放得进 2 行宽」，即 cjk(值) ≤ 2×列宽
            need(cjk(str(cell.value or "")) * CW <= 2 * span_w.get((r, c), wx(c)) + 0.4,
                 "%s%d 内容「%s」宽 %.0f 字，放不进 2 行（列宽 %.1f 字 ×2，会溢出折成 3 行）"
                 % (openpyxl.utils.get_column_letter(c), r, cell.value, cjk(str(cell.value or "")),
                    span_w.get((r, c), wx(c))))

    # 5 列宽：名称列与要素列按「内容折行封顶 2 行」定宽且不许多留；活动列各列按自己的活动名＋角色名各自最小化（各列不同）
    def need_w(c, text, label):
        need_c = -(-cjk(text) // 2) * CW      # 折 2 行后最长那行占的列宽字（1 汉字=1.44 列宽字）
        w = wx(c)
        need(w >= need_c + 1, "%s 列宽 %.1f 字，装不下「%s」折 2 行（需 %.0f 字）" % (label, w, text, need_c + 1))
        need(w <= need_c + 6, "%s 列宽 %.1f 字，超出「%s」折 2 行所需 %.0f 字，未按内容最小化"
             % (label, w, text, need_c + 1))

    need_w(2, max(["流程场景名称"] + [s_["scene_name"] for s_ in scene["scenes"]], key=cjk), "B 场景名称列")
    for ei, lab in enumerate(elems):
        need_w(3 + ei, max([lab] + [s_["elements"][ei] for s_ in scene["scenes"]], key=cjk), "要素列 %d（%s）" % (ei + 1, lab))
    first_act = 3 + len(elems)
    for i, a in enumerate(acts):
        col = first_act + i
        # 活动列宽取「活动名折 2 行」与「角色名折 2 行」中较长者，各列不同、各自最小化
        need_c = max(-(-cjk(a["code"] + " " + a["name"]) // 2), -(-cjk(a["role"]) // 2)) * CW
        need(wx(col) >= need_c + 1, "活动列 %d 列宽 %.1f 字，装不下折 2 行（需 %.0f 字）"
             % (col, wx(col), need_c + 1))
        need(wx(col) <= need_c + 6, "活动列 %d 列宽 %.1f 字，超出折 2 行所需 %.0f，未按内容最小化"
             % (col, wx(col), need_c + 1))
    return fails


def main():
    from sheet_from_template import SCENE, TOK, LINKS
    sheet = sys.argv[1] if len(sys.argv) > 1 else LINKS["sheets"]["流程场景清单"]["token"]
    fails = check(sheet, SCENE, TOK)
    print(json.dumps({"fails": fails, "count": len(fails)}, ensure_ascii=False, indent=1))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
