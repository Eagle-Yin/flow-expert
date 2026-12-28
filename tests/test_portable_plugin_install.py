# -*- coding: utf-8 -*-
"""Installation/rollback tests for shipping the standard Agent Plugins package.

All installs use isolated temporary prefixes/homes/profiles.  No test touches
the real DSH profile, registry, startup services or Feishu/Hermes user config.
The fixture repository uses a stub core so these tests never depend on
uncommitted ``flow_expert_core`` tool-surface changes; the real standard
package under ``plugins/flow-expert-agent-plugin`` is copied byte-for-byte.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy import install_flow_expert as inst  # noqa: E402
from deploy import release_contract as rc  # noqa: E402
from tools.release import build_release  # noqa: E402

PKG_SRC = ROOT / "plugins" / "flow-expert-agent-plugin"
DSH_SRC = ROOT / "plugins" / "dsh-flow-expert"
DEPLOY_SRC = ROOT / "deploy"
INSTALLER = DEPLOY_SRC / "install_flow_expert.py"
OLD_TOOL_OR_GENERATION_NAMES = (
    "flow_expert_collaboration",
    "create_from_sources",
    "generate_from_sources",
    "flow_expert_generate_from_sources",
)
EXPECTED_DOUBAO_TOOLS = [
    "flow_expert_status",
    "flow_expert_selftest",
    "flow_expert_intent",
    "flow_expert_feedback",
]
FORBIDDEN_JSON_KEY_TOKENS = (
    "model",
    "provider",
    "endpoint",
    "apikey",
    "secret",
    "token",
    "password",
    "credential",
    "authorization",
    "baseurl",
)
FORBIDDEN_GENERATED_TEXT = (
    "FLOW_EXPERT_MODEL",
    "FLOW_EXPERT_REVIEW",
    "API_KEY",
    "OPENAI",
    "DEEPSEEK",
    "ANTHROPIC",
    "QWEN",
    "127.0.0.1:9",
)
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bcli_[A-Za-z0-9]{12,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}"),
    re.compile(
        r"(?i)\b(?:app[_-]?secret|appsecret|api[_-]?key|access[_-]?token|"
        r"client[_-]?secret)\b\s*[:=]\s*[\"'][^\"']{4,}[\"']"
    ),
)
STUB_CLI = "import json\nprint(json.dumps({'ok': True, 'version': '0.2.1'}))\n"
STUB_MCP_SERVER = "\n".join(
    [
        "import json",
        "import sys",
        "",
        "def main():",
        "    for line in sys.stdin:",
        "        line = line.strip()",
        "        if not line:",
        "            continue",
        "        req = json.loads(line)",
        "        method = req.get('method')",
        "        if method == 'initialize':",
        "            result = {'protocolVersion': '2024-11-05',",
        "                      'serverInfo': {'name': 'flow-expert', 'version': 'stub-installed-core'}}",
        "            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}) + '\\n')",
        "        elif method == 'tools/list':",
        "            result = {'tools': [{'name': 'flow_expert_status'}]}",
        "            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}) + '\\n')",
        "        else:",
        "            err = {'code': -32601, 'message': 'method not found'}",
        "            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'error': err}) + '\\n')",
        "        sys.stdout.flush()",
        "    return 0",
        "",
        "if __name__ == '__main__':",
        "    raise SystemExit(main())",
        "",
    ]
)


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _copy_tree_exact(src: Path, dst: Path) -> None:
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        if "__pycache__" in rel.parts or path.suffix.lower() in (".pyc", ".pyo"):
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())


def _make_fixture_repo(root: Path) -> Path:
    files = {
        "flow_expert_core/__init__.py": "",
        "flow_expert_core/cli.py": STUB_CLI,
        "flow_expert_core/mcp_server.py": STUB_MCP_SERVER,
        "flow_expert_core/standards/index.json": '{"schema":"flow-expert.standards-index/2.0","entries":[],"external_assets":[]}\n',
        "vendor/pelint-flow/runtime.txt": "layout\n",
        "vendor/pelint-flow-legacy/runtime.txt": "legacy\n",
        "research/round17/readiness_baseline_manifest.json": '{"schema":"baseline/1.0"}\n',
        "research/flow2/closure/flow2_model_closed.json": "{}\n",
        "research/flow2/flow2_model.json": "{}\n",
        "tests/flow_expert_core/fixtures/standard_manifest.json": '{"assets":[]}\n',
        "deliverables/flow-expert-development-20261218/02_功能规则配置设计_测试通过标准二.json": "{}\n",
        "mvp_flow/online_collab/online-final-20261218/chart/rev_02/sample.txt": "probe\n",
        "README.md": "# fixture\n",
    }
    for rel, text in files.items():
        _write(root, rel, text)
    _copy_tree_exact(DEPLOY_SRC, root / "deploy")
    _copy_tree_exact(PKG_SRC, root / rc.PORTABLE_PLUGIN_ROOT)
    _copy_tree_exact(DSH_SRC, root / "plugins" / "dsh-flow-expert")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "core.autocrlf", "false"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "portable-test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "portable-test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "fixture"], check=True)
    return root


def _isolated_env(home: Path) -> dict:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for key in (
        "PYTHONPATH",
        "FLOW_EXPERT_MCP_ALLOW_WRITE",
        "FLOW_EXPERT_SOURCE_RUNTIME",
        "FLOW_EXPERT_PREFIX",
        "FLOW_EXPERT_MODEL_ENDPOINT",
        "FLOW_EXPERT_MODEL_ID",
        "FLOW_EXPERT_MODEL_API_KEY",
        "FLOW_EXPERT_REVIEW_ENDPOINT",
        "FLOW_EXPERT_REVIEW_MODEL",
        "FLOW_EXPERT_REVIEW_API_KEY",
    ):
        env.pop(key, None)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    env["DSH_HOME"] = str(home / ".dsh")
    env["HERMES_HOME"] = str(home / "hermes")
    return env


def _seed_user_sentinels(home: Path) -> dict[Path, bytes]:
    hermes_home = home / "hermes"
    (hermes_home / "skills").mkdir(parents=True, exist_ok=True)
    dsh_im = home / ".dsh" / "im"
    dsh_im.mkdir(parents=True, exist_ok=True)
    sentinels = {
        dsh_im / "AGENTS.md": b"KEEP-USER-FEISHU-CHANNEL-ROUTING-UNCHANGED\n",
        hermes_home / "config.yaml": b"channel: keep-user-hermes-config-unchanged\n",
    }
    for path, data in sentinels.items():
        path.write_bytes(data)
    return sentinels


def _assert_sentinels_unchanged(testcase: unittest.TestCase, sentinels: dict[Path, bytes]) -> None:
    for path, data in sentinels.items():
        testcase.assertTrue(path.is_file(), f"installer removed user config {path}")
        testcase.assertEqual(path.read_bytes(), data, f"installer modified user config {path}")


def _run_installer(
    pkg: Path,
    prefix: Path,
    target: str,
    home: Path,
    *,
    dsh_profile: Path | None = None,
    dry_run: bool = False,
) -> subprocess.CompletedProcess:
    argv = [
        sys.executable,
        "-B",
        str(INSTALLER),
        "--target",
        target,
        "--package",
        str(pkg),
        "--prefix",
        str(prefix),
    ]
    if dsh_profile is not None:
        argv += ["--dsh-profile", str(dsh_profile)]
    if dry_run:
        argv.append("--dry-run")
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_isolated_env(home),
        timeout=120,
    )


def _walk_json_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from _walk_json_keys(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_json_keys(value)


def _assert_no_model_config_keys(
    testcase: unittest.TestCase,
    data: object,
    where: str,
    *,
    allow_boundary_policy: bool = False,
) -> None:
    for key in _walk_json_keys(data):
        if allow_boundary_policy and key == "model_policy":
            continue
        norm = re.sub(r"[^a-z0-9]", "", key.lower())
        for token in FORBIDDEN_JSON_KEY_TOKENS:
            testcase.assertNotIn(token, norm, f"{where}: forbidden model/credential key {key!r}")


def _assert_no_secret_or_model_text(testcase: unittest.TestCase, text: str, where: str) -> None:
    for forbidden in FORBIDDEN_GENERATED_TEXT:
        testcase.assertNotIn(forbidden, text, f"{where}: forbidden model/credential marker {forbidden}")
    for pattern in SECRET_PATTERNS:
        testcase.assertIsNone(pattern.search(text), f"{where}: secret-like text matched {pattern.pattern[:40]}")


def _assert_installed_package_matches_source(
    testcase: unittest.TestCase,
    installed_root: Path,
    release_meta: dict,
    *,
    source_root: Path = PKG_SRC,
    forbidden_install_path: str | None = None,
) -> None:
    source_files = {p.relative_to(source_root).as_posix() for p in rc.portable_plugin_files(source_root)}
    installed_files = {p.relative_to(installed_root).as_posix() for p in rc.portable_plugin_files(installed_root)}
    testcase.assertEqual(installed_files, source_files, "installed standard package file set differs from source")
    testcase.assertTrue(installed_files, "standard package must not be empty")
    portable_meta = release_meta.get("portable_plugin")
    testcase.assertIsInstance(portable_meta, dict, "release.json must carry portable_plugin manifest")
    by_pkg_path = {e["path"]: e for e in portable_meta["files"]}
    by_release_path = {e["path"]: e for e in release_meta["files"]}
    for rel in sorted(source_files):
        source_bytes = (source_root / rel).read_bytes()
        installed_bytes = (installed_root / rel).read_bytes()
        testcase.assertEqual(installed_bytes, source_bytes, f"installed bytes differ from source for {rel}")
        sha = rc.sha256_file(installed_root / rel)
        testcase.assertEqual(sha, rc.sha256_file(source_root / rel), f"sha256 differs from source for {rel}")
        testcase.assertEqual(by_pkg_path[rel]["sha256"], sha, f"portable manifest sha mismatch for {rel}")
        testcase.assertEqual(by_pkg_path[rel]["bytes"], len(source_bytes))
        release_rel = rc.PORTABLE_PLUGIN_ROOT + "/" + rel
        testcase.assertIn(release_rel, by_release_path, f"release.json files missing {release_rel}")
        testcase.assertEqual(by_release_path[release_rel]["sha256"], sha)
        testcase.assertEqual(by_release_path[release_rel]["bytes"], len(source_bytes))
        if forbidden_install_path:
            try:
                text = installed_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue  # binary template assets contain no install-path text
            testcase.assertNotIn(forbidden_install_path, text, f"{rel} must stay install-prefix independent")
    testcase.assertEqual(rc.verify_portable_plugin(installed_root, portable_meta), [])
    testcase.assertEqual(rc.portable_plugin_manifest(installed_root)["digest"], portable_meta["digest"])

    plugin = json.loads((installed_root / "plugin.json").read_text(encoding="utf-8"))
    mcp = json.loads((installed_root / "mcp.json").read_text(encoding="utf-8"))
    cli = json.loads((installed_root / "com.doubao/cli.json").read_text(encoding="utf-8"))
    skill_text = (installed_root / "skills/flow-expert/SKILL.md").read_text(encoding="utf-8")
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", skill_text, re.DOTALL)
    testcase.assertIsNotNone(match)
    front = yaml.safe_load(match.group(1))
    testcase.assertEqual(front["name"], plugin["name"])
    testcase.assertEqual(front["name"], Path("skills/flow-expert").name)
    testcase.assertTrue(front.get("description"))
    testcase.assertEqual(mcp["mcpServers"]["flow-expert"]["type"], "stdio")
    testcase.assertIs(cli["_template"], True)
    # The standard Skill/manifest/MCP declarations must not promote the removed
    # collaboration or model-generation entrypoints. (server/README.md is
    # package-owned prose outside this test's write scope; stale mentions there
    # are reported to the package owner rather than rewritten here.)
    for rel in ("plugin.json", "mcp.json", "skills/flow-expert/SKILL.md"):
        text = (installed_root / rel).read_text(encoding="utf-8")
        for old in OLD_TOOL_OR_GENERATION_NAMES:
            testcase.assertNotIn(old, text, f"{rel} still promotes removed tool/generation name {old}")


def _resolve_mcp_argv_for_platform(
    testcase: unittest.TestCase,
    mcp_doc: dict,
    installed_root: Path,
    platform: str,
) -> tuple[list[str], str]:
    server = mcp_doc["mcpServers"]["flow-expert"]
    testcase.assertEqual(server["type"], "stdio")
    command = server["command"]
    args = list(server["args"])
    testcase.assertIsInstance(command, str)
    testcase.assertRegex(command, r"^[A-Za-z0-9_.-]+$", "mcp command must be a single executable token")
    testcase.assertNotIn("/", command)
    testcase.assertNotIn("\\", command)
    testcase.assertNotIn(":", command)
    for arg in args:
        testcase.assertNotIn(" ", arg)
        testcase.assertNotIn("\t", arg)
        testcase.assertIsNone(re.search(r"(?<![A-Za-z0-9])[A-Za-z]:(?:\\|/)", arg), f"absolute Windows path in {arg}")
        testcase.assertIsNone(re.search(r"/(?:Users|home|root|tmp|var|opt|etc)/", arg), f"absolute POSIX path in {arg}")
        testcase.assertIsNone(re.search(r"\\\\[A-Za-z0-9_.-]+\\", arg), f"UNC path in {arg}")
        testcase.assertNotIn("..", re.split(r"[\\/]", arg))
    script_args = [a for a in args if a.endswith("server/flow_expert_mcp.py")]
    testcase.assertEqual(len(script_args), 1)
    testcase.assertEqual(script_args[0], "${PLUGIN_ROOT}/server/flow_expert_mcp.py")
    script_path = installed_root / "server" / "flow_expert_mcp.py"
    testcase.assertTrue(script_path.is_file())
    if platform == "win32":
        executable = {"python": "python", "py": "py"}.get(command)
        testcase.assertIsNotNone(executable, f"Windows host cannot resolve mcp command {command!r}")
        argv = [executable]
        if executable == "py" and args[:1] != ["-3"]:
            argv.append("-3")
        argv += args
    elif platform == "darwin":
        # README host mapping: POSIX hosts that only ship python3 map the
        # canonical `python` token to `python3` without rewriting the package.
        if command == "python":
            argv = ["python3"] + args
        elif command == "python3":
            argv = [command] + args
        else:
            testcase.fail(f"macOS host cannot resolve mcp command {command!r}")
    else:
        testcase.fail(f"unsupported platform in test: {platform}")
    testcase.assertIn("-X", argv)
    testcase.assertEqual(argv[argv.index("-X") + 1], "utf8")
    testcase.assertEqual(argv[-1], "${PLUGIN_ROOT}/server/flow_expert_mcp.py")
    testcase.assertEqual(server.get("cwd"), "${PLUGIN_ROOT}")
    testcase.assertEqual(
        set(server["env"]),
        {"PYTHONUTF8", "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE"},
        "mcp env must stay fixed UTF-8 settings only",
    )
    return argv, str(script_path)


def _run_installed_wrapper_handshake(installed_root: Path) -> dict:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONPATH", None)
    env.pop("FLOW_EXPERT_MCP_ALLOW_WRITE", None)
    requests = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )
    completed = subprocess.run(
        [sys.executable, "-B", str(installed_root / "server" / "flow_expert_mcp.py")],
        input=requests,
        cwd=str(installed_root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    init = json.loads(lines[0])
    tools = json.loads(lines[1])["result"]["tools"]
    return {"init": init, "tools": tools}


def _assert_portable_binding(
    testcase: unittest.TestCase,
    prefix: Path,
    target: str,
    *,
    registered: list[str] | None = None,
) -> dict:
    path = prefix / "integration" / f"{target}_portable_plugin.json"
    testcase.assertTrue(path.is_file(), f"missing binding config {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    testcase.assertEqual(data["schema"], inst.PORTABLE_BINDING_SCHEMA)
    testcase.assertEqual(data["target"], target)
    root = (prefix / rc.PORTABLE_PLUGIN_ROOT).resolve()
    testcase.assertEqual(Path(data["plugin_root"]).resolve(), root)
    for key in ("plugin_manifest", "standard_skill", "mcp_config", "mcp_server"):
        resolved = Path(data[key]).resolve()
        testcase.assertTrue(resolved.is_file(), f"binding {key} missing: {resolved}")
        testcase.assertIn(root, resolved.parents, f"binding {key} must point inside installed package")
    testcase.assertIn("纯工具插件", data["boundary"])
    testcase.assertIn("不需要宿主模型接口", data["boundary"])
    _assert_no_model_config_keys(testcase, data, path.name)
    _assert_no_secret_or_model_text(testcase, path.read_text(encoding="utf-8"), path.name)
    if target == "dsh":
        testcase.assertEqual(Path(data["dsh_plugin"]).resolve(), (prefix / "plugins" / "dsh-flow-expert").resolve())
        testcase.assertTrue((prefix / "plugins" / "dsh-flow-expert" / "package.json").is_file())
        testcase.assertNotIn("thin_shell_skill", data)
    else:
        thin_shell = Path(data["thin_shell_skill"])
        testcase.assertTrue(thin_shell.is_file())
        testcase.assertEqual(thin_shell.resolve(), (prefix / "skills" / "flow-expert" / "SKILL.md").resolve())
        testcase.assertTrue(Path(data["cli_wrapper"]).is_file())
        testcase.assertIsInstance(data["registered_skills"], list)
        if registered is not None:
            testcase.assertEqual(data["registered_skills"], registered)
    if target == "doubao":
        testcase.assertTrue(Path(data["connector_config"]).is_file())
        testcase.assertTrue(Path(data["connector_launcher"]).is_file())
    return data


class BundledStandardsMirrorTests(unittest.TestCase):
    def test_bundled_standards_tree_matches_core_standards_byte_for_byte(self):
        canonical = ROOT / "flow_expert_core" / "standards"
        bundled = PKG_SRC / "flow_expert_core" / "standards"
        canonical_files = {
            p.relative_to(canonical).as_posix(): p.read_bytes()
            for p in canonical.rglob("*") if p.is_file()
        }
        bundled_files = {
            p.relative_to(bundled).as_posix(): p.read_bytes()
            for p in bundled.rglob("*") if p.is_file()
        }
        self.assertTrue(canonical_files)
        self.assertEqual(set(bundled_files), set(canonical_files))
        for rel, expected in sorted(canonical_files.items()):
            self.assertEqual(
                bundled_files[rel], expected,
                f"bundled plugin standards drifted from canonical core copy: {rel}",
            )


class PortablePluginInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._build_tmp = tempfile.TemporaryDirectory(prefix="fe-portable-build-")
        build_root = Path(cls._build_tmp.name)
        cls.repo = _make_fixture_repo(build_root / "repo")
        cls.meta = build_release.build_release(cls.repo, build_root / "out")
        cls.runtime = Path(cls.meta["runtime_dir"])

    @classmethod
    def tearDownClass(cls):
        cls._build_tmp.cleanup()

    def test_build_ships_standard_package_with_source_identical_hashes(self):
        meta = self.meta
        portable = meta.get("portable_plugin")
        self.assertIsInstance(portable, dict)
        self.assertEqual(portable["name"], "flow-expert")
        self.assertEqual(portable["root"], rc.PORTABLE_PLUGIN_ROOT)
        source_files = {p.relative_to(PKG_SRC).as_posix() for p in rc.portable_plugin_files(PKG_SRC)}
        self.assertEqual({e["path"] for e in portable["files"]}, source_files)
        self.assertEqual(portable["files_count"], len(source_files))
        release_paths = {e["path"] for e in meta["files"]}
        for rel in sorted(source_files):
            release_rel = rc.PORTABLE_PLUGIN_ROOT + "/" + rel
            self.assertIn(release_rel, release_paths)
            self.assertEqual(
                (self.runtime / release_rel).read_bytes(),
                (PKG_SRC / rel).read_bytes(),
                f"built release asset differs from source: {rel}",
            )
        self.assertEqual(rc.verify_portable_plugin(self.runtime / rc.PORTABLE_PLUGIN_ROOT, portable), [])
        self.assertEqual(
            rc.portable_plugin_manifest(self.runtime / rc.PORTABLE_PLUGIN_ROOT)["digest"],
            portable["digest"],
        )
        self.assertIn("flow_expert_core/standards/index.json", release_paths)
        self.assertIn("README.md", release_paths)
        for forbidden in (
            "research/round17/readiness_baseline_manifest.json",
            "research/flow2/closure/flow2_model_closed.json",
            "research/flow2/flow2_model.json",
            "tests/flow_expert_core/fixtures/standard_manifest.json",
            "deliverables/flow-expert-development-20261218/02_功能规则配置设计_测试通过标准二.json",
            "mvp_flow/online_collab/online-final-20261218/chart/rev_02/sample.txt",
        ):
            self.assertNotIn(forbidden, release_paths,
                             f"historical/release-history asset leaked into portable runtime: {forbidden}")
        # Deterministic build: same source identity twice yields identical zip bytes.
        with tempfile.TemporaryDirectory(prefix="fe-portable-rebuild-") as td:
            meta2 = build_release.build_release(self.repo, Path(td) / "out")
            self.assertEqual(meta["release_id"], meta2["release_id"])
            self.assertEqual(meta["source_tree_hash"], meta2["source_tree_hash"])
            self.assertEqual(meta["portable_plugin"]["digest"], meta2["portable_plugin"]["digest"])
            self.assertEqual(Path(meta["archive"]).read_bytes(), Path(meta2["archive"]).read_bytes())

    def test_dirty_portable_package_blocks_clean_build_and_dirty_build_includes_it(self):
        with tempfile.TemporaryDirectory(prefix="fe-portable-dirty-") as td:
            td = Path(td)
            repo = _make_fixture_repo(td / "repo")
            readme = repo / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md"
            readme.write_text(readme.read_text(encoding="utf-8") + "\n<!-- uncommitted-package-probe -->\n", encoding="utf-8", newline="\n")
            with self.assertRaises(build_release.ReleaseBuildError) as ctx:
                build_release.build_release(repo, td / "out-clean")
            self.assertIn("runtime inputs differ from git HEAD", str(ctx.exception))
            self.assertFalse((td / "out-clean").exists())
            dirty = build_release.build_release(repo, td / "out-dirty", allow_dirty=True)
            self.assertFalse(dirty["publishable"])
            self.assertTrue(dirty["release_id"].endswith("-dirty"))
            self.assertNotEqual(dirty["portable_plugin"]["digest"], self.meta["portable_plugin"]["digest"])
            installed = Path(dirty["runtime_dir"]) / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md"
            self.assertIn("uncommitted-package-probe", installed.read_text(encoding="utf-8"))
            self.assertEqual(rc.verify_portable_plugin(Path(dirty["runtime_dir"]) / rc.PORTABLE_PLUGIN_ROOT, dirty["portable_plugin"]), [])

    def test_install_hermes_installs_standard_package_binding_and_thin_shell(self):
        with tempfile.TemporaryDirectory(prefix="fe-portable-hermes-") as td:
            td = Path(td)
            home = td / "home"
            home.mkdir()
            sentinels = _seed_user_sentinels(home)
            prefix = td / "prefix"
            dry = _run_installer(self.runtime, prefix, "hermes", home, dry_run=True)
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertIn("DRY_RUN", dry.stdout)
            self.assertIn("PORTABLE_PLUGIN_PREVIEW", dry.stdout)
            self.assertIn(self.meta["portable_plugin"]["digest"], dry.stdout)
            self.assertFalse(prefix.exists(), "dry-run must not create prefix")

            cp = _run_installer(self.runtime, prefix, "hermes", home)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertIn("CHANNEL_ROUTING_SKIPPED", cp.stdout)
            self.assertIn("PORTABLE_PLUGIN ", cp.stdout)
            self.assertIn("PORTABLE_PLUGIN_BINDING", cp.stdout)
            self.assertIn("INSTALL_OK", cp.stdout)
            self.assertNotIn("DOUBAO_MCP_READY", cp.stdout)
            self.assertIn("HERMES_MCP_READY", cp.stdout)
            self.assertNotIn("DSH_PROFILE_ACTIVATION", cp.stdout)
            _assert_sentinels_unchanged(self, sentinels)
            self.assertFalse((prefix / "integration" / "doubao_mcp.json").exists())
            self.assertFalse((prefix / "integration" / "dsh_portable_plugin.json").exists())
            hermes_launcher = prefix / "bin" / ("flow-expert-mcp.cmd" if os.name == "nt" else "flow-expert-mcp")
            self.assertTrue(hermes_launcher.is_file())
            hermes_mcp = json.loads((prefix / "integration" / "hermes_mcp.json").read_text(encoding="utf-8"))
            self.assertEqual(hermes_mcp["command"], str(hermes_launcher))
            self.assertEqual(hermes_mcp["args"], [])
            self.assertEqual(hermes_mcp["env"]["FLOW_EXPERT_MCP_ALLOW_WRITE"], "1")
            self.assertEqual(hermes_mcp["env"]["PYTHONPATH"], str(prefix))
            _assert_no_model_config_keys(self, hermes_mcp, "hermes_mcp.json", allow_boundary_policy=True)

            installed_root = prefix / rc.PORTABLE_PLUGIN_ROOT
            _assert_installed_package_matches_source(
                self, installed_root, self.meta, forbidden_install_path=str(prefix)
            )

            mcp_doc = json.loads((installed_root / "mcp.json").read_text(encoding="utf-8"))
            raw_mcp = (installed_root / "mcp.json").read_text(encoding="utf-8")
            self.assertNotIn(str(prefix), raw_mcp)
            self.assertNotIn(str(ROOT), raw_mcp)
            win_argv, win_script = _resolve_mcp_argv_for_platform(self, mcp_doc, installed_root, "win32")
            mac_argv, mac_script = _resolve_mcp_argv_for_platform(self, mcp_doc, installed_root, "darwin")
            self.assertEqual(win_argv[0], "python")
            self.assertEqual(mac_argv[0], "python3")
            self.assertEqual(Path(win_script).resolve(), (installed_root / "server" / "flow_expert_mcp.py").resolve())
            self.assertEqual(Path(mac_script).resolve(), (installed_root / "server" / "flow_expert_mcp.py").resolve())
            self.assertTrue(any(arg == "${PLUGIN_ROOT}/server/flow_expert_mcp.py" for arg in win_argv))
            self.assertTrue(any(arg == "${PLUGIN_ROOT}/server/flow_expert_mcp.py" for arg in mac_argv))

            handshake = _run_installed_wrapper_handshake(installed_root)
            info = handshake["init"]["result"]["serverInfo"]
            self.assertEqual(info["name"], "flow-expert")
            self.assertEqual(info["version"], "stub-installed-core", "installed wrapper must import prefix core")
            self.assertTrue(any(tool.get("name") == "flow_expert_status" for tool in handshake["tools"]))
            self.assertFalse((installed_root / "server" / "__pycache__").exists())

            registered = [
                str((prefix / "skills" / "flow-expert" / "SKILL.md")),
            ]
            self.assertTrue((prefix / "skills" / "flow-expert" / "SKILL.md").is_file())
            self.assertFalse((home / "hermes" / "skills" / "flow-expert" / "SKILL.md").exists(),
                             "installer must not modify Hermes host skill directories")
            binding = _assert_portable_binding(self, prefix, "hermes", registered=registered)
            self.assertEqual(binding["standard_skill"], str(installed_root / "skills" / "flow-expert" / "SKILL.md"))
            self.assertEqual(binding["mcp_config"], str(installed_root / "mcp.json"))
            self.assertEqual(binding["mcp_launcher"], str(hermes_launcher))
            self.assertEqual(binding["mcp_launcher_config"], str(prefix / "integration" / "hermes_mcp.json"))
            thin = (prefix / "skills" / "flow-expert" / "SKILL.md").read_text(encoding="utf-8")
            for required in ("纯工具边界", "不需要宿主向插件暴露模型接口", "宿主平台自动提供的 Agent 主模型"):
                self.assertIn(required, thin)
            for old in OLD_TOOL_OR_GENERATION_NAMES:
                self.assertNotIn(old, thin, f"Hermes thin shell still advertises removed name {old}")
            cmd_json = json.loads((prefix / "integration" / "hermes_command.json").read_text(encoding="utf-8"))
            _assert_no_model_config_keys(self, cmd_json, "hermes_command.json")
            receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["target"], "hermes")
            self.assertTrue(receipt["portable_plugin"]["installed"])
            self.assertEqual(receipt["portable_plugin"]["digest"], self.meta["portable_plugin"]["digest"])
            self.assertEqual(receipt["portable_plugin"]["files_count"], len(self.meta["portable_plugin"]["files"]))
            self.assertEqual(receipt["portable_plugin"]["binding"], str(prefix / "integration" / "hermes_portable_plugin.json"))
            self.assertFalse(receipt["host_modified"])
            self.assertEqual(receipt["host_integration"], "screen_guide_only")
            self.assertIn("HOST_INTEGRATION_GUIDE target=hermes", cp.stdout)

    def test_install_dsh_keeps_existing_thin_shell_and_ships_standard_package(self):
        with tempfile.TemporaryDirectory(prefix="fe-portable-dsh-") as td:
            td = Path(td)
            home = td / "home"
            home.mkdir()
            sentinels = _seed_user_sentinels(home)
            prefix = td / "prefix"
            profile = td / "profile"
            profile.mkdir()
            (profile / "package.json").write_text('{"name":"fixture-profile","dependencies":{}}\n', encoding="utf-8")
            cp = _run_installer(self.runtime, prefix, "dsh", home, dsh_profile=profile)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertIn("DSH_PROFILE_ACTIVATION", cp.stdout)
            self.assertIn("skipped_host_untouched", cp.stdout)
            self.assertIn("HOST_INTEGRATION_GUIDE target=dsh", cp.stdout)
            self.assertIn("CHANNEL_ROUTING_SKIPPED", cp.stdout)
            self.assertIn("PORTABLE_PLUGIN_BINDING", cp.stdout)
            self.assertNotIn("DOUBAO_MCP_READY", cp.stdout)
            self.assertNotIn("SKILL_REGISTRATION", cp.stdout)
            _assert_sentinels_unchanged(self, sentinels)

            link = profile / "node_modules" / "@local" / "dsh-flow-expert"
            self.assertFalse(link.exists(), "installer must not create host profile plugin links")
            deps = json.loads((profile / "package.json").read_text(encoding="utf-8"))["dependencies"]
            self.assertEqual(deps, {}, "installer must not modify DSH profile package.json")
            dsh_pkg = json.loads((prefix / "plugins" / "dsh-flow-expert" / "package.json").read_text(encoding="utf-8"))
            self.assertEqual(dsh_pkg["name"], "@local/dsh-flow-expert")

            installed_root = prefix / rc.PORTABLE_PLUGIN_ROOT
            _assert_installed_package_matches_source(
                self, installed_root, self.meta, forbidden_install_path=str(prefix)
            )
            binding = _assert_portable_binding(self, prefix, "dsh")
            self.assertEqual(binding["dsh_plugin"], str((prefix / "plugins" / "dsh-flow-expert").resolve()))
            self.assertFalse((prefix / "skills").exists(), "DSH branch must keep its existing plugin shell only")
            self.assertFalse((prefix / "integration" / "doubao_mcp.json").exists())
            self.assertFalse((prefix / "integration" / "hermes_command.json").exists())
            self.assertFalse((home / "hermes" / "skills" / "flow-expert").exists(), "DSH must not register Hermes skills")
            receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["target"], "dsh")
            self.assertEqual(receipt["portable_plugin"]["digest"], self.meta["portable_plugin"]["digest"])
            self.assertFalse(receipt["host_modified"])
            self.assertEqual(receipt["host_integration"], "screen_guide_only")

    def test_install_doubao_registers_stdio_connector_without_model_config(self):
        with tempfile.TemporaryDirectory(prefix="fe-portable-doubao-") as td:
            td = Path(td)
            home = td / "home"
            (home / "DoubaoWork" / "skills").mkdir(parents=True)
            sentinels = _seed_user_sentinels(home)
            prefix = td / "prefix"
            cp = _run_installer(self.runtime, prefix, "doubao", home)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertIn("DOUBAO_MCP_READY", cp.stdout)
            self.assertIn("SKILL_REGISTRATION", cp.stdout)
            self.assertIn("PORTABLE_PLUGIN_BINDING", cp.stdout)
            self.assertIn("CHANNEL_ROUTING_SKIPPED", cp.stdout)
            self.assertNotIn("DSH_PROFILE_ACTIVATION", cp.stdout)
            _assert_sentinels_unchanged(self, sentinels)
            self.assertFalse((prefix / "integration" / "dsh_portable_plugin.json").exists())
            self.assertFalse((prefix / "integration" / "hermes_command.json").exists())

            installed_root = prefix / rc.PORTABLE_PLUGIN_ROOT
            _assert_installed_package_matches_source(
                self, installed_root, self.meta, forbidden_install_path=str(prefix)
            )

            launcher_name = "flow-expert-mcp.cmd" if os.name == "nt" else "flow-expert-mcp"
            launcher = prefix / "bin" / launcher_name
            cfg_path = prefix / "integration" / "doubao_mcp.json"
            self.assertTrue(launcher.is_file())
            self.assertTrue(cfg_path.is_file())
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["name"], "flow-expert")
            self.assertEqual(cfg["transport"], "stdio")
            self.assertEqual(cfg["command"], str(launcher))
            self.assertEqual(cfg["args"], [])
            self.assertEqual(cfg["tools"], EXPECTED_DOUBAO_TOOLS)
            for old in OLD_TOOL_OR_GENERATION_NAMES:
                self.assertNotIn(old, cfg_path.read_text(encoding="utf-8"))
                self.assertNotIn(old, launcher.read_text(encoding="utf-8"))
                self.assertNotIn(old, cfg["manual_step"])
            expected_env = {
                "PYTHONUTF8": "1",
                "PYTHONPATH": str(prefix),
                "FLOW_EXPERT_MCP_ALLOW_WRITE": "1",
                "FLOW_EXPERT_SOURCE_RUNTIME": "1",
            }
            self.assertEqual(cfg["env"], expected_env)
            self.assertEqual(cfg["alternative"]["env"], expected_env)
            self.assertIn("纯工具插件", cfg["model_policy"])
            _assert_no_model_config_keys(self, cfg, "doubao_mcp.json", allow_boundary_policy=True)
            launcher_text = launcher.read_text(encoding="utf-8")
            cfg_text = cfg_path.read_text(encoding="utf-8")
            _assert_no_secret_or_model_text(self, launcher_text, launcher_name)
            _assert_no_secret_or_model_text(self, cfg_text, "doubao_mcp.json")
            self.assertIn("FLOW_EXPERT_MCP_ALLOW_WRITE=1", launcher_text)
            self.assertIn("flow_expert_core.mcp_server", launcher_text)
            self.assertNotIn("FLOW_EXPERT_MCP_ALLOW_WRITE", json.dumps(json.loads((installed_root / "mcp.json").read_text(encoding="utf-8"))))

            thin_paths = [
                str(prefix / "skills" / "flow-expert" / "SKILL.md"),
            ]
            for path in thin_paths:
                self.assertTrue(Path(path).is_file(), f"expected registered Doubao skill {path}")
            self.assertFalse((home / "DoubaoWork" / "skills" / "flow-expert" / "SKILL.md").exists(),
                             "installer must not modify Doubao host skill directories")
            binding = _assert_portable_binding(self, prefix, "doubao", registered=thin_paths)
            self.assertEqual(binding["connector_config"], str(cfg_path))
            self.assertEqual(binding["connector_launcher"], str(launcher))
            for path in thin_paths:
                thin = Path(path).read_text(encoding="utf-8")
                for old in OLD_TOOL_OR_GENERATION_NAMES:
                    self.assertNotIn(old, thin)
            receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["target"], "doubao")
            self.assertEqual(receipt["portable_plugin"]["digest"], self.meta["portable_plugin"]["digest"])
            self.assertFalse(receipt["host_modified"])
            self.assertEqual(receipt["host_integration"], "screen_guide_only")
            self.assertIn("HOST_INTEGRATION_GUIDE target=doubao", cp.stdout)

    def test_upgrade_replaces_standard_package_and_rolls_back_to_previous(self):
        with tempfile.TemporaryDirectory(prefix="fe-portable-upgrade-") as td:
            td = Path(td)
            repo2 = _make_fixture_repo(td / "repo2")
            v1_runtime = self.runtime
            readme_rel = Path(rc.PORTABLE_PLUGIN_ROOT) / "server" / "README.md"
            readme = repo2 / readme_rel
            readme.write_text(readme.read_text(encoding="utf-8") + "\n<!-- portable-v2-marker -->\n", encoding="utf-8", newline="\n")
            subprocess.run(["git", "-C", str(repo2), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo2), "commit", "-q", "-m", "v2 marker"], check=True)
            meta2 = build_release.build_release(repo2, td / "out2")
            v2_runtime = Path(meta2["runtime_dir"])
            v2_pkg_snapshot = td / "v2_pkg_snapshot"
            _copy_tree_exact(repo2 / rc.PORTABLE_PLUGIN_ROOT, v2_pkg_snapshot)
            self.assertNotEqual(meta2["portable_plugin"]["digest"], self.meta["portable_plugin"]["digest"])

            home = td / "home"
            home.mkdir()
            _seed_user_sentinels(home)
            prefix = td / "prefix"
            cp1 = _run_installer(v1_runtime, prefix, "hermes", home)
            self.assertEqual(cp1.returncode, 0, cp1.stdout + cp1.stderr)
            old_release = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))["release_id"]
            old_readme = (prefix / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md").read_text(encoding="utf-8")
            self.assertNotIn("portable-v2-marker", old_readme)

            cp2 = _run_installer(v2_runtime, prefix, "hermes", home)
            self.assertEqual(cp2.returncode, 0, cp2.stdout + cp2.stderr)
            new_readme = (prefix / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md").read_text(encoding="utf-8")
            self.assertIn("portable-v2-marker", new_readme)
            self.assertEqual(new_readme, readme.read_text(encoding="utf-8"))
            receipt2 = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt2["release_id"], meta2["release_id"])
            self.assertEqual(receipt2["portable_plugin"]["digest"], meta2["portable_plugin"]["digest"])
            _assert_installed_package_matches_source(
                self,
                prefix / rc.PORTABLE_PLUGIN_ROOT,
                meta2,
                source_root=v2_pkg_snapshot,
                forbidden_install_path=str(prefix),
            )
            previous = prefix.parent / (prefix.name + ".previous")
            self.assertIn("portable-v2-marker", new_readme)
            self.assertNotIn(
                "portable-v2-marker",
                (previous / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md").read_text(encoding="utf-8"),
            )
            _assert_portable_binding(self, prefix, "hermes")

            # Build a v3 that would upgrade the package, then inject a failure
            # after the swap: the previous (v2) prefix must be restored whole.
            readme.write_text(readme.read_text(encoding="utf-8") + "\n<!-- portable-v3-marker -->\n", encoding="utf-8", newline="\n")
            subprocess.run(["git", "-C", str(repo2), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo2), "commit", "-q", "-m", "v3 marker"], check=True)
            meta3 = build_release.build_release(repo2, td / "out3")
            v3_runtime = Path(meta3["runtime_dir"])
            env = _isolated_env(home)
            argv = [
                str(INSTALLER),
                "--target",
                "hermes",
                "--package",
                str(v3_runtime),
                "--prefix",
                str(prefix),
            ]
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", argv), mock.patch.object(
                inst,
                "_verify_cli",
                side_effect=[None, inst.InstallTransactionError("injected final verification failure")],
            ), contextlib.redirect_stdout(out):
                rc_main = inst.main()
            text = out.getvalue()
            self.assertEqual(rc_main, 2, text)
            self.assertIn("INSTALL_ROLLED_BACK", text)
            self.assertIn("injected final verification failure", text)
            restored_readme = (prefix / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md").read_text(encoding="utf-8")
            self.assertIn("portable-v2-marker", restored_readme)
            self.assertNotIn("portable-v3-marker", restored_readme)
            receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["release_id"], meta2["release_id"])
            self.assertEqual(receipt["portable_plugin"]["digest"], meta2["portable_plugin"]["digest"])
            self.assertFalse((prefix.parent / (prefix.name + ".staging-" + str(os.getpid()))).exists())
            self.assertTrue((prefix / "integration" / "hermes_portable_plugin.json").is_file())
            _assert_portable_binding(self, prefix, "hermes")
            # Restored installed package still matches v2 source bytes/hashes.
            _assert_installed_package_matches_source(
                self,
                prefix / rc.PORTABLE_PLUGIN_ROOT,
                meta2,
                source_root=v2_pkg_snapshot,
                forbidden_install_path=str(prefix),
            )

    def test_tampered_portable_package_is_rejected_and_existing_prefix_survives(self):
        with tempfile.TemporaryDirectory(prefix="fe-portable-tamper-") as td:
            td = Path(td)
            home = td / "home"
            home.mkdir()
            _seed_user_sentinels(home)
            prefix = td / "prefix"
            cp1 = _run_installer(self.runtime, prefix, "hermes", home)
            self.assertEqual(cp1.returncode, 0, cp1.stdout + cp1.stderr)
            old_receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            old_readme = (prefix / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md").read_bytes()

            tampered = td / "tampered"
            shutil.copytree(self.runtime, tampered, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
            tampered_pkg = tampered / rc.PORTABLE_PLUGIN_ROOT
            mcp_path = tampered_pkg / "mcp.json"
            mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
            mcp["mcpServers"]["flow-expert"]["provider"] = "synthetic-injected-model-provider"
            mcp_path.write_text(json.dumps(mcp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            readme_path = tampered_pkg / "server" / "README.md"
            readme_path.write_text(readme_path.read_text(encoding="utf-8") + "\n<!-- tampered-v2 -->\n", encoding="utf-8")
            meta = json.loads((tampered / "release.json").read_text(encoding="utf-8"))
            portable_meta = rc.portable_plugin_manifest(tampered_pkg)
            meta["portable_plugin"] = portable_meta
            for entry in meta["files"]:
                if entry["path"].startswith(rc.PORTABLE_PLUGIN_ROOT + "/"):
                    rel = entry["path"][len(rc.PORTABLE_PLUGIN_ROOT) + 1:]
                    entry["bytes"] = (tampered_pkg / rel).stat().st_size
                    entry["sha256"] = rc.sha256_file(tampered_pkg / rel)
            (tampered / "release.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            cp2 = _run_installer(tampered, prefix, "hermes", home)
            self.assertEqual(cp2.returncode, 2, cp2.stdout + cp2.stderr)
            self.assertIn("portable plugin verification failed", cp2.stdout)
            self.assertNotIn("INSTALL_OK", cp2.stdout)
            receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["release_id"], old_receipt["release_id"])
            self.assertEqual(receipt["portable_plugin"]["digest"], old_receipt["portable_plugin"]["digest"])
            self.assertEqual((prefix / rc.PORTABLE_PLUGIN_ROOT / "server" / "README.md").read_bytes(), old_readme)
            self.assertFalse((prefix / rc.PORTABLE_PLUGIN_ROOT / "server" / "flow_expert_mcp.py").read_bytes() == b"")
            self.assertEqual(rc.verify_portable_plugin(prefix / rc.PORTABLE_PLUGIN_ROOT, self.meta["portable_plugin"]), [])
            self.assertEqual(old_receipt["portable_plugin"]["digest"], self.meta["portable_plugin"]["digest"])
            self.assertIn("provider", json.dumps(json.loads(mcp_path.read_text(encoding="utf-8"))))

    def test_build_rejects_invalid_standard_package_mutations(self):
        cases = [
            ("missing_wrapper", "server/flow_expert_mcp.py", None),
            ("model_provider_field", "mcp.json", "MODEL_FIELD"),
            ("absolute_host_path", "mcp.json", "ABSOLUTE_PATH"),
            ("skill_missing_boundary", "skills/flow-expert/SKILL.md", "SKILL_BOUNDARY"),
            ("plugin_name_mismatch", "plugin.json", "PLUGIN_NAME"),
            ("activated_cli_template", "com.doubao/cli.json", "CLI_ACTIVE"),
        ]
        with tempfile.TemporaryDirectory(prefix="fe-portable-neg-build-") as td:
            td = Path(td)
            for label, rel, mode in cases:
                with self.subTest(label=label):
                    repo = _make_fixture_repo(td / ("repo-" + label))
                    target = repo / rc.PORTABLE_PLUGIN_ROOT / rel
                    if mode is None:
                        target.unlink()
                    elif mode == "MODEL_FIELD":
                        data = json.loads(target.read_text(encoding="utf-8"))
                        data["mcpServers"]["flow-expert"]["provider"] = "synthetic-model"
                        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    elif mode == "ABSOLUTE_PATH":
                        data = json.loads(target.read_text(encoding="utf-8"))
                        data["mcpServers"]["flow-expert"]["args"] = ["-X", "utf8", "C:\\Python\\server\\flow_expert_mcp.py"]
                        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    elif mode == "SKILL_BOUNDARY":
                        target.write_text(
                            target.read_text(encoding="utf-8").replace("纯工具插件", "普通插件"),
                            encoding="utf-8",
                        )
                    elif mode == "PLUGIN_NAME":
                        data = json.loads(target.read_text(encoding="utf-8"))
                        data["name"] = "other-plugin"
                        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    elif mode == "CLI_ACTIVE":
                        data = json.loads(target.read_text(encoding="utf-8"))
                        data["_template"] = False
                        target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    out = td / ("out-" + label)
                    with self.assertRaises(build_release.ReleaseBuildError) as ctx:
                        build_release.build_release(repo, out, allow_dirty=True)
                    self.assertIn("portable plugin package invalid", str(ctx.exception))
                    self.assertFalse(out.exists(), "invalid standard package must not produce a release")

    def test_validator_negative_controls_turn_red(self):
        with tempfile.TemporaryDirectory(prefix="fe-portable-validator-") as td:
            td = Path(td)
            base = td / "pkg"
            _copy_tree_exact(PKG_SRC, base)
            expected = rc.portable_plugin_manifest(base)
            self.assertEqual(rc.verify_portable_plugin(base, expected), [])

            def mutated(mutator):
                dst = Path(tempfile.mkdtemp(prefix="pkg-case-", dir=td))
                _copy_tree_exact(base, dst)
                mutator(dst)
                return rc.verify_portable_plugin(dst)

            def json_mutate(rel, fn):
                def run(root: Path):
                    p = root / rel
                    data = json.loads(p.read_text(encoding="utf-8"))
                    fn(data)
                    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return run

            cases = [
                ("missing required file", lambda root: (root / "server/flow_expert_mcp.py").unlink()),
                ("mcp provider/model field", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"].update({"provider": "x"}))),
                ("mcp model env key", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"]["env"].update({"FLOW_EXPERT_MODEL": "x"}))),
                ("mcp command absolute path", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"].update({"command": "C:\\Python\\python.exe"}))),
                ("mcp arg absolute path", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"].update({"args": ["-X", "utf8", "C:\\Users\\user\\server\\flow_expert_mcp.py"]}))),
                ("mcp arg parent traversal", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"].update({"args": ["-X", "utf8", "${PLUGIN_ROOT}/../outside/flow_expert_mcp.py"]}))),
                ("mcp non-stdio transport", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"].update({"type": "streamable-http"}))),
                ("mcp wrong cwd", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"].update({"cwd": "/tmp"}))),
                ("mcp unknown server field", json_mutate("mcp.json", lambda d: d["mcpServers"]["flow-expert"].update({"url": "https://example.invalid/mcp"}))),
                ("plugin name mismatch", json_mutate("plugin.json", lambda d: d.update({"name": "other"}))),
                ("plugin secret field", json_mutate("plugin.json", lambda d: d.update({"apiKey": "not-a-real-value"}))),
                ("cli template activated", json_mutate("com.doubao/cli.json", lambda d: d.update({"_template": False}))),
                ("cli credential field", json_mutate("com.doubao/cli.json", lambda d: d.update({"access_token": "placeholder-value"}))),
                ("invalid mcp json", lambda root: (root / "mcp.json").write_text("{not json", encoding="utf-8")),
                ("invalid plugin json", lambda root: (root / "plugin.json").write_text("{not json", encoding="utf-8")),
                ("wrapper syntax error", lambda root: (root / "server/flow_expert_mcp.py").write_text("def main(:\n    pass\n", encoding="utf-8")),
                ("wrapper no core delegation", lambda root: (root / "server/flow_expert_mcp.py").write_text("print('fake')\n", encoding="utf-8")),
                ("skill missing frontmatter", lambda root: (root / "skills/flow-expert/SKILL.md").write_text("# no frontmatter\n", encoding="utf-8")),
                ("skill wrong name", lambda root: (root / "skills/flow-expert/SKILL.md").write_text(
                    (root / "skills/flow-expert/SKILL.md").read_text(encoding="utf-8").replace("name: flow-expert", "name: flow_expert", 1),
                    encoding="utf-8",
                )),
                ("skill missing pure-tool boundary", lambda root: (root / "skills/flow-expert/SKILL.md").write_text(
                    (root / "skills/flow-expert/SKILL.md").read_text(encoding="utf-8").replace("纯工具插件", "普通插件"),
                    encoding="utf-8",
                )),
            ]
            for label, mutator in cases:
                with self.subTest(label=label):
                    findings = mutated(mutator)
                    self.assertTrue(findings, f"validator must reject: {label}")

            # Expected hash/digest mismatch must fail even when the package itself is valid.
            wrong = dict(expected)
            wrong["digest"] = "0" * 64
            self.assertTrue(rc.verify_portable_plugin(base, wrong))
            wrong_files = dict(expected)
            wrong_files["files"] = [dict(expected["files"][0], sha256="0" * 64)] + expected["files"][1:]
            self.assertTrue(rc.verify_portable_plugin(base, wrong_files))
            missing_root = rc.verify_portable_plugin(base / "does-not-exist", expected)
            self.assertTrue(missing_root)


if __name__ == "__main__":
    unittest.main()
