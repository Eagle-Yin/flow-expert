#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M10 标准一致性闸：发射物必须符合 Agent Plugins 1.0.0 与 Agent Skills 规范。

为什么单独设一道闸（而不是并入装配校验）：
    装配校验（V8）验的是「这一次装上的东西」，需要真实进程与数据根；
    本闸验的是「发射器产出的形状」，纯静态、无副作用、可在 CI 里对每个产物跑。
    两者失败含义不同：V8 红 = 这次装配的包有问题；M10 红 = 发射器本身有问题。

判据：
    S-01 plugin.json 过官方 schema（清单封闭，10 个字段）
    S-02 mcp.json 过官方 schema（服务条目为封闭联合）
    S-03 每个 skills/<dir>/SKILL.md 的 frontmatter name 等于目录名
    S-04 SKILL.md 必须有 description
    S-05 技能包 zip 解压后 SKILL.md 在**根目录**
    S-06 plugin.json 的 name/version/description/license 齐全
    S-07 未在 mcp.json 的 env 里塞 PLUGIN_ROOT/PLUGIN_DATA（规范保留变量）
    S-08 平台私有内容只出现在 extensions（反例：顶层自定义字段）

用法：
    python packaging/check_spec_conformance.py --artifact dist/v3
    python packaging/check_spec_conformance.py --artifact dist/v3 --self-test
输出：一行 JSON；退出码 0 全绿 / 2 有违规 / 1 运行错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
SCHEMAS = ROOT / "emitters" / "schemas"
sys.path.insert(0, str(ROOT / "adapters" / "assembly"))


def _load(name: str) -> dict:
    return json.loads((SCHEMAS / name).read_text(encoding="utf-8"))


def _schema_validate(inst, schema, rs=None, path="$") -> list[str]:
    """复用装配校验里的 JSON Schema 子集校验器（同源，避免两套口径漂移）。"""
    try:
        import verify as V  # adapters/assembly/verify.py
    except Exception:
        return ["无法载入装配校验器 verify.py"]
    return V._validate_schema(inst, schema, rs, path)


def _frontmatter(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    d = {}
    for line in m.group(1).splitlines():
        mm = re.match(r"^([A-Za-z0-9_\-]+):\s*(.*)$", line)
        if mm:
            d[mm.group(1)] = mm.group(2).strip()
    return d


def check(artifact_root: Path) -> tuple[list[str], dict]:
    issues: list[str] = []
    info: dict = {}

    pj_root = artifact_root / "agent-plugins" / "process-expert"
    if not pj_root.exists():
        # 允许直接指向插件目录
        if (artifact_root / "plugin.json").exists():
            pj_root = artifact_root
        else:
            return ["S-00 找不到 agent-plugins/<name>/ 或 plugin.json"], info

    # S-01
    pj = pj_root / "plugin.json"
    if not pj.exists():
        issues.append("S-01 缺少 plugin.json")
    else:
        try:
            data = json.loads(pj.read_text(encoding="utf-8"))
            issues += ["S-01 " + e for e in _schema_validate(data, _load("plugin.schema.json"))]
            # S-06
            for f in ("name", "version", "description", "license"):
                if not data.get(f):
                    issues.append("S-06 plugin.json 缺 %s" % f)
            info["plugin"] = {"name": data.get("name"), "version": data.get("version"),
                              "license": data.get("license"),
                              "top_keys": sorted(data.keys())}
            # S-08 平台私有只能在 extensions
            allowed = {"$schema", "name", "version", "description", "author", "homepage",
                       "repository", "license", "keywords", "extensions"}
            extra = set(data) - allowed
            if extra:
                issues.append("S-08 顶层出现非规范字段 %s（平台私有内容须进 extensions）"
                              % sorted(extra))
        except Exception as e:
            issues.append("S-01 plugin.json 解析失败: %s" % e)

    # S-02 / S-07
    mj = pj_root / "mcp.json"
    if not mj.exists():
        issues.append("S-02 缺少 mcp.json")
    else:
        try:
            mdata = json.loads(mj.read_text(encoding="utf-8"))
            issues += ["S-02 " + e for e in _schema_validate(mdata, _load("mcp.schema.json"))]
            for key, srv in (mdata.get("mcpServers") or {}).items():
                env = srv.get("env") or {}
                bad = [k for k in env if k in ("PLUGIN_ROOT", "PLUGIN_DATA")]
                if bad:
                    issues.append("S-07 %s 的 env 含保留变量 %s" % (key, bad))
                cmd = srv.get("command", "")
                if "${" in cmd:
                    issues.append("S-07 %s 的 command 含占位符（规范禁止在 command 内展开）" % key)
            info["mcp"] = {"servers": sorted((mdata.get("mcpServers") or {}).keys())}
        except Exception as e:
            issues.append("S-02 mcp.json 解析失败: %s" % e)

    # S-03 / S-04
    sk_root = pj_root / "skills"
    skills = sorted(p for p in sk_root.glob("*/SKILL.md")) if sk_root.exists() else []
    if not skills:
        issues.append("S-03 skills/ 下没有 SKILL.md")
    for sk in skills:
        fm = _frontmatter(sk.read_text(encoding="utf-8", errors="replace"))
        nm = fm.get("name", "")
        if nm != sk.parent.name:
            issues.append("S-03 目录名 %r 与 frontmatter name %r 不一致" % (sk.parent.name, nm))
        if not fm.get("description"):
            issues.append("S-04 %s 缺 description" % sk.parent.name)
        if nm and not re.fullmatch(r"[a-z0-9]+([-][a-z0-9]+)*", nm):
            issues.append("S-03 name %r 不合规（须小写字母/数字/连字符）" % nm)
        if nm and len(nm) > 64:
            issues.append("S-03 name %r 超 64 字符" % nm)
    info["skills"] = [p.parent.name for p in skills]

    # S-05 技能包 zip
    zips = sorted((artifact_root / "skill").glob("*.zip")) if (artifact_root / "skill").exists() else []
    if zips:
        with zipfile.ZipFile(zips[0]) as z:
            names = z.namelist()
        if "SKILL.md" not in names:
            issues.append("S-05 技能包 zip 的 SKILL.md 不在根目录（头部：%s）" % names[:3])
        info["skill_zip"] = {"zip": zips[0].name, "entries": len(names),
                             "skill_at_root": "SKILL.md" in names}
    else:
        issues.append("S-05 没有技能包 zip")

    return issues, info


def self_test(artifact_root: Path) -> int:
    """反向验证：注入 3 类违规，必须全部判红。"""
    import shutil
    results = []
    src = artifact_root / "agent-plugins" / "process-expert"
    if not src.exists():
        print("SELF-TEST SKIP | 没有发射物可测")
        return 2

    def case(name, mutate) -> bool:
        with tempfile.TemporaryDirectory(prefix="m10-") as td:
            # 还原真实布局：<td>/agent-plugins/process-expert
            dst = Path(td) / "agent-plugins" / "process-expert"
            dst.parent.mkdir(parents=True)
            shutil.copytree(src, dst)
            mutate(dst)
            iss, _ = check(Path(td))
            # 只看 S- 开头的实质违规（S-05 因无 zip 会红，属预期）
            real = [i for i in iss if not i.startswith("S-00") and "S-05" not in i]
            return bool(real)

    def m1(d):
        p = d / "plugin.json"; j = json.loads(p.read_text(encoding="utf-8"))
        j["doubaoConfig"] = {}
        p.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")

    def m2(d):
        p = d / "plugin.json"; j = json.loads(p.read_text(encoding="utf-8"))
        j["name"] = "Process_Expert"
        p.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")

    def m3(d):
        p = d / "mcp.json"; j = json.loads(p.read_text(encoding="utf-8"))
        j["mcpServers"]["flow-expert"]["env"]["PLUGIN_ROOT"] = "/x"
        p.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")

    for nm, fn in (("非法顶层字段", m1), ("name 不合规", m2), ("env 含保留变量", m3)):
        caught = case(nm, fn)
        results.append(caught)
        print("  [%s] %s" % (nm, "判红 OK" if caught else "未判红 FAIL"))
    ok = all(results)
    print(("SELF-TEST PASS" if ok else "SELF-TEST FAIL") + " | 3 类注入%s全部判红"
          % ("" if ok else "未"))
    return 0 if ok else 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--artifact", default=str(ROOT / "dist" / "v3"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    art = Path(a.artifact).resolve()

    if a.self_test:
        return self_test(art)

    try:
        issues, info = check(art)
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    ok = not issues
    verdict = "CONFORMANCE PASS" if ok else "CONFORMANCE FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues[:30]:
            print("FAIL " + it)
        print("%s | artifact=%s" % (verdict, art))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
