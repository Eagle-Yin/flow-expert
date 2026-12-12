"""L5 活动说明的规则判据：输入/输出必须用固定标记写清上下游与开始/结束，多角色必须分主辅责。

判据与生成端同源（同读 assets/流程文件模版.xlsx 的 L5 活动说明），
render_docx.py 出稿前调用，不通过即不出稿——规则写在文档里没人看得住，写进闸里才守得住。

标记口径（五类，白名单之外一律判红）：
  输入：【开始事件】【上游流程】【触发/调用场景】
  输出：【触发/调用场景】【下游流程】
  描述：【结束规则】——写在哪个活动，哪个活动就是结束节点；允许多个活动并列结束。
"""
import re

MARKS_IN = ("开始事件", "上游流程", "触发/调用场景")
MARKS_OUT = ("触发/调用场景", "下游流程")
MARKS_DESC = ("结束规则",)
WHITELIST = set(MARKS_IN + MARKS_OUT + MARKS_DESC)
PAIR_IN = ("上游流程", "触发/调用场景")        # 一个出现另一个必须出现
PAIR_OUT = ("触发/调用场景", "下游流程")
MAIN = ("主责", "牵头", "统筹")
SUB = ("配合", "协同", "辅助")


def marks(text):
    return re.findall(r"【([^】]+)】", str(text or ""))


def vals(text, mark):
    """取某个标记后面的值（到下一个标记或行尾），用于判自指与出口位置。"""
    out = []
    for m in re.finditer(r"【%s】([^【\n]*)" % re.escape(mark), str(text or "")):
        out.append(m.group(1).strip(" ：:。.1）)2）)3）)4）)"))
    return [v for v in out if v]


def check(rows, flow_name=None):
    """rows: [{code,name,description,role,input,output}, ...]，按编号升序。返回失败清单。

    flow_name：本流程名称（L4 名）。给了才做自指检查——上下游写成本流程自己，
    等于流程图里画箭头指向自己，看不出任何外部接口。
    """
    fails = []
    for x in rows:
        code, role = str(x["code"]), str(x["role"] or "")
        ins, outs, descs = marks(x["input"]), marks(x["output"]), marks(x["description"])
        for m in ins + outs + descs:
            if m not in WHITELIST:
                fails.append("%s 输入/输出/描述出现未定义标记【%s】" % (code, m))
        if not str(x["input"] or "").strip():
            fails.append("%s 输入为空" % code)
        if not str(x["output"] or "").strip():
            fails.append("%s 输出为空" % code)
        for pair, half, side in ((PAIR_IN, ins, "输入"), (PAIR_OUT, outs, "输出")):
            have = [m for m in pair if m in half]
            if len(have) == 1:
                fails.append("%s %s只有【%s】，缺【%s】" % (code, side, have[0], pair[1 - pair.index(have[0])]))
        if "/" in role:
            d = str(x["description"] or "")
            if "共同负责" in d:
                pass                     # 共同负责：不分主辅，只要求各角色职责分开写
            elif not any(k in d for k in MAIN):
                fails.append("%s 多角色（%s）未写明主责方（主责/牵头/统筹），也没声明共同负责" % (code, role))
            elif not any(k in d for k in SUB):
                fails.append("%s 多角色（%s）未写明协同方职责（配合/协同/辅助）" % (code, role))
    if rows:
        first = rows[0]
        if "开始事件" not in marks(first["input"]):
            fails.append("%s 是首个活动，输入缺【开始事件】" % first["code"])
        # 结束节点：写在描述里的【结束规则】定位结束节点，允许多个活动并列结束
        enders = [x for x in rows if "结束规则" in marks(x["description"])]
        if not enders:
            fails.append("没有任何活动在描述里写【结束规则】，结束节点无法定位")
        ender_codes = {str(x["code"]) for x in enders}
        for x in enders:
            for m in ("触发/调用场景", "下游流程"):
                if m not in marks(x["output"]):
                    fails.append("%s 是结束节点（描述有【结束规则】），输出缺【%s】" % (x["code"], m))
        # 下游流程＝本流程的出口：只有结束节点能挂下游，中途挂下游等于一个活动两条出口
        for x in rows:
            if vals(x["output"], "下游流程") and str(x["code"]) not in ender_codes:
                fails.append("%s 输出写了【下游流程】，但它不是结束节点（描述无【结束规则】）——下游流程只能出现在流程出口"
                             % x["code"])
        # 一个上游流程的触发/调用场景只能流向一个活动：同一对（上游流程, 触发/调用场景）不得出现在两个活动
        seen = {}
        for x in rows:
            for u, t in zip(vals(x["input"], "上游流程"), vals(x["input"], "触发/调用场景")):
                key = (u, t)
                if key in seen:
                    fails.append("%s 与 %s 重复声明上游「%s」+触发/调用场景「%s」，一个上游触发场景只能流向一个活动"
                                 % (x["code"], seen[key], u, t))
                else:
                    seen[key] = x["code"]
        # 自指：上下游写成自己，等于图里箭头指向自己，外部接口一个都看不出来
        if flow_name:
            for x in rows:
                for side, key, mark in (("输入", "input", "上游流程"), ("输出", "output", "下游流程")):
                    for v in vals(x[key], mark):
                        if v == flow_name or (min(len(v), len(flow_name)) >= 4 and (v in flow_name or flow_name in v)):
                            fails.append("%s %s【%s】写成「%s」＝本流程自己；上下游必须是本流程之外的流程"
                                         % (x["code"], side, mark, v))
    return fails
