#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从用户问题清单提炼经验教训（流程专家）。

设计见 `docs/QA复用机制.md` §四②。做三件事：

1. **按 tag 聚类**：哪些主题反复出现 → 说明这一类最容易出问题
2. **推荐转判据**：同一 tag 出现 ≥ N 次，建议把它固化进 errata.md + errata_check.py
   （文字提醒靠不住，判据才拦得住）
3. **生成提炼报告**：供人确认后落库

**不改任何文件，只出建议**。固化要人确认——自动改写判据风险太大。

用法：
  python qa_distill.py                    # 出提炼报告
  python qa_distill.py --threshold 3      # 同 tag 达 3 条才建议转判据
  python qa_distill.py --selftest
"""
import argparse
import sys
from collections import Counter, defaultdict

try:
    from qa_log import _read_all
except Exception:
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    from qa_log import _read_all


def distill(rows, threshold=2):
    """返回 (tag 计数, 建议转判据的 tag 列表, 按 tag 分组的教训)。"""
    tagc = Counter()
    by_tag = defaultdict(list)
    for r in rows:
        for t in (r.get("tags") or []):
            tagc[t] += 1
            by_tag[t].append(r)
    suggest = [(t, n) for t, n in tagc.most_common() if n >= threshold]
    return tagc, suggest, by_tag


def cmd_report(a) -> int:
    rows = _read_all()
    if not rows:
        print("清单为空。先记录再提炼：qa_log.py add --asked ... --lesson ...")
        return 0
    tagc, suggest, by_tag = distill(rows, a.threshold)

    print("# 用户问题清单 · 提炼报告")
    print()
    print("共 %d 条记录，%d 个 tag。" % (len(rows), len(tagc)))
    print()
    print("## 一、高频主题（最容易出问题的方向）")
    print()
    if not tagc:
        print("（记录未打 tag，无法聚类）")
    for t, n in tagc.most_common(a.top):
        print("- **%s** — %d 条" % (t, n))
        for r in by_tag[t][:3]:
            print("  - %s %s" % (r.get("id"), (r.get("lesson") or "")[:70]))
    print()
    print("## 二、建议转成判据（tag ≥ %d 条）" % a.threshold)
    print()
    if not suggest:
        print("暂无。条目还少，先继续记录。")
    else:
        print("**文字提醒靠不住，判据才拦得住。以下建议固化：**")
        print()
        for t, n in suggest:
            print("- `%s`（%d 条）→ 加进 `docs/errata.md` 并写 `errata_check.py` 断言，"
                  "带一条必红反向用例" % (t, n))
    print()
    print("## 三、待人工确认")
    print()
    print("固化动作**不由本脚本自动执行**：改判据影响面大，须人确认后再落。")
    return 0


def cmd_selftest(a) -> int:
    """用合成数据验证提炼逻辑（不碰真实清单）。"""
    fake = [
        {"id": "QA-9001", "tags": ["日期", "excel"], "lesson": "A"},
        {"id": "QA-9002", "tags": ["日期"], "lesson": "B"},
        {"id": "QA-9003", "tags": ["日期", "格式"], "lesson": "C"},
    ]
    tagc, suggest, by_tag = distill(fake, threshold=2)
    problems = []
    if tagc.get("日期") != 3:
        problems.append("聚类计数错：%s" % dict(tagc))
    if ("日期", 3) not in suggest:
        problems.append("应建议「日期」转判据：%s" % suggest)
    if len(by_tag.get("日期") or []) != 3:
        problems.append("分组错")
    _, sug2, _ = distill(fake, threshold=4)
    if sug2:
        problems.append("threshold=4 仍给出建议：%s" % sug2)
    if problems:
        print("FAIL %s" % "；".join(problems))
        return 1
    print("SELFTEST PASS 聚类=%s 建议=%s（threshold=4 时无建议，反向正确）"
          % (dict(tagc), suggest))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=int, default=2)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    return cmd_selftest(a) if a.selftest else cmd_report(a)


if __name__ == "__main__":
    sys.exit(main())
