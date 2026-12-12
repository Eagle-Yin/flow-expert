# -*- coding: utf-8 -*-
"""定位卡词表的唯一来源：业务词只用来给更具体的修复提示，不当唯一防线。

引擎与判据里出现业务词即判红，但"业务词"无法穷举，所以真正的防线是：
引擎只操作机制（列数、合并、样式、标记），业务事实一律来自数据文件；
每条新流程都用合成数据跑一遍沙箱，合成数据里刻意换成完全不同的业务词。
词表放这里一处，errata_check 与 positioning_check 都从这里取，不许各写一份。

引用类业务词（制度名/公司名/文件名）同属业务数据：技能正文不许出现任何
具体制度名、公司名、或中文开头的文档文件名——它们只许住在数据文件。
"""
import re

FLOW_WORDS = ("员工", "调动", "社保", "HRBP", "岗位空缺", "福利", "薪酬",
              "转岗", "晋升", "入离职", "荣誉", "招聘", "合同", "考勤", "报销")

# 书名号里允许的占位词（不是具体业务名，不判红）
_REF_PLACEHOLDER = {"流程名", "上游流程", "下游流程", "首活动名", "主责角色",
                    "流程场景名称", "流程活动与责任角色"}
# 制度类文件特征词：书名号里出现即视为具体制度名
_REF_FEATURE = ("制度", "管理办法", "规定", "规范", "手册", "办法", "方案", "指南", "标准")


def hits(text):
    """返回命中的业务词列表；空列表＝干净。"""
    return [w for w in FLOW_WORDS if w in (text or "")]


def ref_hits(text):
    """返回引用类业务词（制度名/公司名/文件名）命中；空列表＝干净。"""
    text = text or ""
    out = []
    # 1. 书名号里的实义制度名：《》里含制度特征词、非占位、非泛指
    for m in re.finditer(r"《([^《》]{2,40})》", text):
        g = m.group(1).strip()
        if "××" in g or g in _REF_PLACEHOLDER:
            continue
        if any(f in g for f in _REF_FEATURE):
            out.append(m.group(0))
    # 2. 具体文件名：中文开头 + 制度原文类后缀（docx/pptx/pdf；模板 xlsx 属引擎输入，不判红）
    for m in re.finditer(r"[\u4e00-\u9fa5][\u4e00-\u9fa5（）()0-9A-Za-z]{1,30}\.(docx|pptx|pdf)", text):
        out.append(m.group(0))
    return out
