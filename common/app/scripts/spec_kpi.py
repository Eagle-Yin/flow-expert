# -*- coding: utf-8 -*-
"""KCP↔PPI 绑定判据：每个关键风险控制点（KCP）至少绑定一个可复算的流程绩效指标（PPI）。

判据只认结构不认业务：KCP 编号、PPI 指标名/公式/数据源全部来自数据。
KCP「该配哪个 PPI」是业务判断，判据不自动配对，只验「绑了没有、绑的能不能算」：

  1. 每个 KCP 必须绑定 ≥1 个 PPI（rc.kpi 非空数组）；
  2. 绑定的每个 PPI 名必须在 kpis 里找得到，且公式（formula）与数据来源（source）非空；
  3. PPI 可以独立存在，不要求每个 PPI 都被 KCP 引用（八步 4.2：过程/结果指标可独立）。

STRICT_KPI 开关：存量风险控制清单可能还没补 kpi 字段，严格模式下未绑定判红；
非严格（默认）只报提示不阻断——避免一上来就把存量流程判死，待业务补绑后升级为阻断。
"""
import json
import sys
from pathlib import Path


STRICT_KPI = False          # 存量流程未补 kpi 字段时：False=提示不阻断，True=判红


def check(risk_controls, kpis, strict=None):
    """risk_controls: [{code, activity, kpi?[指标名], ...}]；kpis: [{name, formula, source, ...}]。
    返回失败清单。strict=None 时用模块级 STRICT_KPI。

    kpi 字段缺省（不存在或为空）＝未绑定；strict 下判红，非 strict 下报「提示」级（文案仍返回，
    但由调用方决定是否阻断——这里统一放进 fails，调用方按 strict 判断；为保持判据单一口径，
    本函数返回 (阻断级失败, 提示级失败) 两份，避免调用方二次判断。）
    """
    if strict is None:
        strict = STRICT_KPI
    hard, soft = [], []
    kpi_names = {str(k.get("name") or "").strip() for k in kpis}
    kpi_by_name = {str(k.get("name") or "").strip(): k for k in kpis}

    for rc in risk_controls:
        code = str(rc.get("code") or "").strip()
        bound = rc.get("kpi")
        # 类型错误（kpi 写成字符串等非数组）单独报 hard，不混进「未绑定」——避免文案误导业务
        if bound is not None and not isinstance(bound, list):
            hard.append("%s 的 kpi 字段应为数组（PPI 指标名列表），现为 %s，无法解析绑定" %
                        (code, type(bound).__name__))
            continue
        if not bound or not [x for x in bound if str(x).strip()]:
            (hard if strict else soft).append(
                "%s 关键风险控制点未绑定任何 PPI（每 KCP 至少 1 个可复算 PPI，八步第 4 步）" % code)
            continue
        for name in bound:
            n = str(name).strip()
            if n not in kpi_names:
                hard.append("%s 绑定的 PPI「%s」在绩效指标表里不存在" % (code, n))
                continue
            k = kpi_by_name[n]
            if not str(k.get("formula") or "").strip():
                hard.append("%s 绑定的 PPI「%s」公式为空，无法复算" % (code, n))
            if not str(k.get("source") or "").strip():
                hard.append("%s 绑定的 PPI「%s」数据来源为空，取不到数" % (code, n))
    return hard, soft


if __name__ == "__main__":
    cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")) if len(sys.argv) > 1 else {}
    hard, soft = check(cfg.get("risk_controls") or [], cfg.get("kpis") or [])
    print(json.dumps({"hard": hard, "soft": soft}, ensure_ascii=False, indent=1))
