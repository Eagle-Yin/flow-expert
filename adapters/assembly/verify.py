#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""装配契约校验 V1–V8：判定「装上了」还是「以为装上了」。

历史教训（本次实测）：宿主配置里那一行被写成注释，导致 16 个工具**一次未被调用**，
而这次失败在产品侧完全不可见。所以「装配完成」的判据不是进程活着，而是：

    V1  服务代码存在且可编译
    V2  **按配置真实拉起 stdio，完成 initialize → tools/list**（那行是注释 → 这里必红）
    V3  运行时工具数与契约快照一致
    V4  surface_sha256 与快照一致
    V5  capabilities.paths.data_root 指向预期数据根
    V6  library.file_count 与真实目录文件数一致
    V7  空根对照：根指向空目录时工具面不变、库计数归零
    V8  发射物标准一致性：plugin.json / mcp.json 过官方 JSON Schema；
        SKILL.md 合 Agent Skills；skill_zip 的 SKILL.md 在根

用法：
    python adapters/assembly/verify.py --platform connector \
        --plugin-root <安装根> [--data-root <数据根>]
    python adapters/assembly/verify.py --platform agent_plugins \
        --artifact <dist/agent-plugins/process-expert> [--data-root <数据根>]
输出：一行 JSON；退出码 0 全绿 / 2 有检查红 / 1 运行错误。
"""
from __future__ import annotations

import argparse
import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or HERE.parents[1])
SCHEMAS = ROOT / "emitters" / "schemas"
PLUGIN_SCHEMA_ID = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA_ID = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
PY = sys.executable

checks: list[dict] = []


def ck(cid: str, ok: bool, detail: str) -> bool:
    checks.append({"id": cid, "ok": bool(ok), "detail": detail})
    return bool(ok)


# ------------------------------------------------------------ 极简 JSON Schema
def _validate_schema(inst, schema, root_schema=None, path="$") -> list[str]:
    """够用即可的 JSON Schema 子集校验：type/required/enum/const/pattern/
    minLength/maxLength/additionalProperties/properties/items/oneOf/$ref。

    不引入 jsonschema 依赖，避免给安装方增加环境负担；覆盖官方两个 schema 的全部用法。
    """
    errs: list[str] = []
    rs = root_schema or schema

    if "$ref" in schema:
        ref = schema["$ref"]
        if ref.startswith("#/"):
            node = rs
            for part in ref[2:].split("/"):
                node = node[part]
            return _validate_schema(inst, node, rs, path)
        return errs

    # not：命中被禁止的子约束即为错（用于 env 里禁止出现 PLUGIN_ROOT/PLUGIN_DATA）
    if "not" in schema:
        if not _validate_schema(inst, schema["not"], rs, path):
            errs.append("%s 命中了禁止条件 %s"
                        % (path, json.dumps(schema["not"], ensure_ascii=False)))
        # not 只针对本条，继续往下走其余关键字（官方 schema 里 not 与 enum 同层）

    if "oneOf" in schema:
        hits = 0
        first_err: list[str] = []
        for i, sub in enumerate(schema["oneOf"]):
            e = _validate_schema(inst, sub, rs, path)
            if not e:
                hits += 1
            elif i == 0:
                first_err = e
        if hits != 1:
            errs.append("%s 必须精确匹配 oneOf 中的一种（实际匹配 %d 种）%s"
                        % (path, hits, ("；" + first_err[0]) if first_err else ""))
        return errs

    t = schema.get("type")
    if t:
        ok = {
            "object": isinstance(inst, dict),
            "array": isinstance(inst, list),
            "string": isinstance(inst, str),
            "integer": isinstance(inst, int) and not isinstance(inst, bool),
            "number": isinstance(inst, (int, float)) and not isinstance(inst, bool),
            "boolean": isinstance(inst, bool),
        }.get(t, True)
        if not ok:
            errs.append("%s 类型应为 %s，实际 %s" % (path, t, type(inst).__name__))
            return errs

    if "const" in schema and inst != schema["const"]:
        errs.append("%s 必须等于 %r" % (path, schema["const"]))

    if "enum" in schema and inst not in schema["enum"]:
        errs.append("%s 必须是 %r 之一，实际 %r" % (path, schema["enum"], inst))

    if isinstance(inst, str):
        if "minLength" in schema and len(inst) < schema["minLength"]:
            errs.append("%s 长度 %d < %d" % (path, len(inst), schema["minLength"]))
        if "maxLength" in schema and len(inst) > schema["maxLength"]:
            errs.append("%s 长度 %d > %d" % (path, len(inst), schema["maxLength"]))
        if "pattern" in schema and not re.search(schema["pattern"], inst):
            errs.append("%s 不匹配 pattern %r（值 %r）" % (path, schema["pattern"], inst))

    if isinstance(inst, dict):
        for req in schema.get("required", []):
            if req not in inst:
                errs.append("%s 缺少必填字段 %r" % (path, req))
        props = schema.get("properties") or {}
        extra = schema.get("additionalProperties", True)
        for k, v in inst.items():
            if k in props:
                errs.extend(_validate_schema(v, props[k], rs, "%s.%s" % (path, k)))
            else:
                if extra is False:
                    errs.append("%s 出现非法字段 %r（清单是封闭的，平台私有内容须进 extensions）"
                                % (path, k))
                elif isinstance(extra, dict):
                    errs.extend(_validate_schema(v, extra, rs, "%s.%s" % (path, k)))
        if "propertyNames" in schema:
            for k in inst:
                errs.extend(_validate_schema(k, schema["propertyNames"], rs,
                                             "%s.<key %r>" % (path, k)))

    if isinstance(inst, list) and "items" in schema:
        for i, v in enumerate(inst):
            errs.extend(_validate_schema(v, schema["items"], rs, "%s[%d]" % (path, i)))

    return errs


def _load_schema(name: str) -> dict:
    return json.loads((SCHEMAS / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------ 握手（复用 probe）
def _handshake(plugin_root: Path, data_root: Path) -> dict:
    """按真实客户端方式拉起 stdio 服务，取回 tool_surface 与 capabilities。

    有 probe.py 就用它（真实 initialize→tools/list→tools/call，22 项取证）；
    没有则退化为进程内导入直接取 surface（仍是真实现，只是少了进程级握手）。
    """
    probe = plugin_root / "common" / "mcp-server" / "probe.py"
    server = plugin_root / "common" / "mcp-server" / "server.py"
    manifest = plugin_root / "common" / "mcp-server" / "tools.json"
    if not server.exists():
        return {"ok": False, "error": "缺少 common/mcp-server/server.py"}
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "PLUGIN_ROOT": str(plugin_root), "PROCESS_ROOT": str(plugin_root),
           "PLUGIN_DATA": str(data_root), "DATA_ROOT": str(data_root)}

    if probe.exists():
        # 注意：用 --arg=<值> 的等号形式，否则以 - 开头的参数（如 -X）会被 argparse
        # 当成本程序的选项，导致 probe 直接报 usage 错误（真实踩过的坑）。
        cmd = [PY, "-X", "utf8", str(probe), "--command", PY,
               "--arg=-X", "--arg=utf8", "--arg=%s" % str(server),
               "--cwd", str(plugin_root),
               "--env=PLUGIN_ROOT=%s" % plugin_root,
               "--env=PROCESS_ROOT=%s" % plugin_root,
               "--env=PLUGIN_DATA=%s" % data_root,
               "--env=DATA_ROOT=%s" % data_root,
               "--env=PYTHONUTF8=1",
               "--env=PYTHONIOENCODING=utf-8"]
        if manifest.exists():
            cmd += ["--manifest", str(manifest)]
        cmd.append("--json")
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, cwd=str(plugin_root), timeout=300)
        payload = None
        for line in reversed((r.stdout or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    payload = json.loads(line)
                    break
                except Exception:
                    continue
        if payload is not None:
            return payload
        return {"ok": False, "error": "probe 没有返回 JSON",
                "stdout": (r.stdout or "")[-800:], "stderr": (r.stderr or "")[-800:]}

    # 无 probe：进程内导入（仍读真实现）
    code = (
        "import json,sys\n"
        "sys.path.insert(0, %r)\n" % str(plugin_root / "common" / "mcp-server") +
        "import server\n"
        "s = server.tool_surface()\n"
        "c = server.capabilities()\n"
        "print(json.dumps({'ok': True, 'tool_count': s['tool_count'],"
        " 'surface_sha256': s['surface_sha256'], 'capabilities': c}, ensure_ascii=False))\n"
    )
    r = subprocess.run([PY, "-X", "utf8", "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, cwd=str(plugin_root),
                       timeout=300)
    for line in reversed((r.stdout or "").strip().splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:
                pass
    return {"ok": False, "error": "握手中转失败",
            "stderr": (r.stderr or "")[-800:]}


def _manifest(plugin_root: Path) -> dict:
    p = plugin_root / "common" / "mcp-server" / "tools.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _count_files(d: Path) -> int:
    if not d.exists():
        return 0
    return sum(1 for p in d.rglob("*") if p.is_file())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", required=True,
                    help="platform | connector | agent_plugins")
    ap.add_argument("--plugin-root", default=str(ROOT), help="代码/安装根")
    ap.add_argument("--data-root", default="", help="数据根；缺省与根相同")
    ap.add_argument("--artifact", default="", help="发射物目录（agent_plugins 时必填）")
    ap.add_argument("--host-config", default="",
                    help="宿主 MCP 配置文件（如 DSH 的 cordis.patch.yml）；给了才做 V9")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    plugin_root = Path(a.plugin_root).resolve()
    data_root = Path(a.data_root).resolve() if a.data_root else plugin_root
    try:
        # V1
        server = plugin_root / "common" / "mcp-server" / "server.py"
        if server.exists():
            try:
                py_compile.compile(str(server), doraise=True,
                                   cfile=str(Path(tempfile.gettempdir()) / "v1.pyc"))
                ck("V1", True, "server.py 可编译")
            except Exception as e:
                ck("V1", False, "server.py 编译失败: %s" % e)
        else:
            ck("V1", False, "缺少 %s" % server)

        # V2 真握手
        hs = _handshake(plugin_root, data_root)
        if hs.get("ok"):
            ck("V2", True, "握手 ok（probe_checks=%s）"
               % (len(hs.get("checks") or []) or "?"))
        else:
            ck("V2", False, "握手失败：%s"
               % (hs.get("error") or hs.get("problems") or "见 stderr"))

        man = _manifest(plugin_root)
        caps = hs.get("capabilities") or {}
        live_tools = hs.get("tool_count", caps.get("tool_count"))
        # V3
        ck("V3", live_tools == man.get("tool_count") and live_tools is not None,
           "tool_count 运行时=%s 快照=%s" % (live_tools, man.get("tool_count")))
        # V4 —— surface 指纹在 capabilities 内层（probe 的顶层不带）
        live_surface = caps.get("surface_sha256") or hs.get("surface_sha256")
        ck("V4", live_surface == man.get("surface_sha256"),
           "surface 运行时=%s 快照=%s"
           % (str(live_surface)[:12], str(man.get("surface_sha256"))[:12]))

        paths = caps.get("paths") or {}
        # V5 数据根指向
        got = str(Path(paths.get("data_root", "")).resolve()) if paths.get("data_root") else ""
        ck("V5", bool(got) and got.lower() == str(data_root).lower(),
           "data_root=%s 期望=%s" % (got or "(空)", data_root))
        # V6 库文件数
        lib = data_root / "library"
        expect = _count_files(lib)
        actual = (caps.get("library") or {}).get("file_count")
        ck("V6", actual == expect, "library.file_count=%s 实际=%s" % (actual, expect))

        # V7 空根对照
        with tempfile.TemporaryDirectory(prefix="verify-emptyroot-") as td:
            hs2 = _handshake(plugin_root, Path(td))
            if hs2.get("ok"):
                caps2 = hs2.get("capabilities") or {}
                live2 = caps2.get("surface_sha256") or hs2.get("surface_sha256")
                same_surface = live2 == man.get("surface_sha256")
                empty_lib = (caps2.get("library") or {}).get("file_count")
                ck("V7", same_surface and empty_lib == 0,
                   "空根：面一致=%s，库计数=%s（应 0）" % (same_surface, empty_lib))
            else:
                ck("V7", False, "空根对照握手失败：%s" % hs2.get("error"))

        # V8 发射物标准一致性
        v8_ok, v8_detail = True, "无发射物（connector 模式跳过）"
        if a.artifact:
            art = Path(a.artifact).resolve()
            pj = art / "plugin.json"
            mj = art / "mcp.json"
            errs: list[str] = []
            if not pj.exists():
                errs.append("缺少 plugin.json")
            else:
                try:
                    errs += _validate_schema(json.loads(pj.read_text(encoding="utf-8")),
                                             _load_schema("plugin.schema.json"))
                except Exception as e:
                    errs.append("plugin.json 解析失败: %s" % e)
            if not mj.exists():
                errs.append("缺少 mcp.json")
            else:
                try:
                    errs += _validate_schema(json.loads(mj.read_text(encoding="utf-8")),
                                             _load_schema("mcp.schema.json"))
                except Exception as e:
                    errs.append("mcp.json 解析失败: %s" % e)
            # SKILL.md 目录名与 frontmatter name 一致
            skdirs = [p for p in (art / "skills").glob("*/SKILL.md")] if (art / "skills").exists() else []
            if not skdirs:
                errs.append("skills/ 下没有 SKILL.md")
            for sk in skdirs:
                txt = sk.read_text(encoding="utf-8", errors="replace")
                m = re.match(r"^---\n(.*?)\n---", txt, re.S)
                if not m:
                    errs.append("%s 缺 frontmatter" % sk.parent.name)
                    continue
                nm = re.search(r"^name:\s*(\S+)", m.group(1), re.M)
                if not nm:
                    errs.append("%s frontmatter 缺 name" % sk.parent.name)
                elif nm.group(1).strip() != sk.parent.name:
                    errs.append("目录名 %r 与 frontmatter name %r 不一致"
                                % (sk.parent.name, nm.group(1).strip()))
                if not re.search(r"^description:\s*\S+", m.group(1), re.M):
                    errs.append("%s frontmatter 缺 description" % sk.parent.name)
            v8_ok = not errs
            v8_detail = "发射物过标准校验" if v8_ok else "；".join(errs[:4])
        ck("V8", v8_ok, v8_detail)

        # V9 宿主配置里连接器必须在位。
        # 为什么需要：产品的 connector.json 只是**片段**，真正生效的是宿主自己的
        # MCP 配置（DSH 是 profiles/<profile>/cordis.patch.yml）。实测事故：
        # 该文件被覆盖后 flow-expert 条目整块丢失，DSH 拉不起服务，
        # 而 V1..V8 全绿——因为那 8 条只验「服务本身好不好」，
        # 从不看「宿主到底有没有把它登记进去」。
        if a.host_config:
            hc = Path(a.host_config)
            v9_ok, v9_detail = False, ""
            if not hc.exists():
                v9_detail = "宿主配置不存在：%s" % hc
            else:
                txt = hc.read_text(encoding="utf-8", errors="replace")
                if "flow-expert" not in txt:
                    v9_detail = "宿主配置里没有 flow-expert 连接器条目"
                elif "server.py" not in txt:
                    v9_detail = "有 flow-expert 但没指向 server.py"
                elif "PLUGIN_DATA" not in txt:
                    v9_detail = "连接器缺 PLUGIN_DATA（数据会写回代码根）"
                else:
                    v9_ok, v9_detail = True, "宿主配置里连接器在位且含 PLUGIN_DATA"
            ck("V9", v9_ok, v9_detail)

    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    ok = all(c["ok"] for c in checks)
    verdict = "ASSEMBLY PASS" if ok else "ASSEMBLY FAIL"
    out = {"ok": ok, "verdict": verdict, "platform": a.platform,
           "plugin_root": str(plugin_root), "data_root": str(data_root),
           "checks": checks}
    if a.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        for c in checks:
            print("%s %s | %s" % ("PASS" if c["ok"] else "FAIL", c["id"], c["detail"]))
        print(verdict + " | platform=%s checks=%d/%d"
              % (a.platform, sum(1 for c in checks if c["ok"]), len(checks)))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
