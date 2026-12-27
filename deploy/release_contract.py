"""Shared release manifest contract for the builder and platform installers."""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

SCHEMA = "flow-expert.release/1.0"

PORTABLE_PLUGIN_ROOT = "plugins/flow-expert-agent-plugin"
PORTABLE_PLUGIN_NAME = "flow-expert"
PORTABLE_PLUGIN_PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
PORTABLE_PLUGIN_MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
PORTABLE_PLUGIN_REQUIRED_FILES = (
    "plugin.json",
    "mcp.json",
    "skills/flow-expert/SKILL.md",
    "skills/flow-expert/references/standards-and-boundaries.md",
    "com.doubao/cli.json",
    "server/flow_expert_mcp.py",
    "server/README.md",
    "flow_expert_core/__init__.py",
    "flow_expert_core/mcp_server.py",
    "flow_expert_core/surface_contract.json",
    "vendor/pelint-flow/flowgen.py",
    "vendor/pelint-flow/flowaudit.py",
)
PORTABLE_PLUGIN_ALLOWED_MCP_ENV_KEYS = frozenset(
    {"PYTHONUTF8", "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE"}
)
_FORBIDDEN_JSON_KEY_TOKENS = (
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
_COMMAND_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_ABS_WINDOWS_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:(?:\\|/(?!/))")
_ABS_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_$}<>])/(?:Users|home|root|tmp|var|opt|etc)/")
_ABS_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9_.$-]+")


class ReleaseContractError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def portable_plugin_files(pkg_root: Path) -> list[Path]:
    """Return package files in a stable order, ignoring bytecode caches."""
    root = Path(pkg_root).resolve()
    files: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if "__pycache__" in rel.parts or p.suffix.lower() in (".pyc", ".pyo"):
            continue
        files.append(p)
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def portable_plugin_manifest(pkg_root: Path) -> dict[str, Any]:
    """Build the hash-locked standard-package manifest stored in release.json."""
    root = Path(pkg_root).resolve()
    entries: list[dict[str, Any]] = []
    digest = hashlib.sha256()
    for p in portable_plugin_files(root):
        rel = p.relative_to(root).as_posix()
        sha = sha256_file(p)
        entries.append({"path": rel, "bytes": p.stat().st_size, "sha256": sha})
        digest.update((rel + "\0" + sha + "\n").encode("utf-8"))
    version = None
    manifest_path = root / "plugin.json"
    if manifest_path.is_file():
        try:
            version = json.loads(manifest_path.read_text(encoding="utf-8")).get("version")
        except Exception:  # noqa: BLE001 - validity is reported by verify_portable_plugin
            version = None
    return {
        "name": PORTABLE_PLUGIN_NAME,
        "version": version,
        "root": PORTABLE_PLUGIN_ROOT,
        "files_count": len(entries),
        "digest": digest.hexdigest(),
        "files": entries,
    }


def _walk_forbidden_json_keys(obj: Any, where: str, findings: list[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            norm = re.sub(r"[^a-z0-9]", "", str(key).lower())
            for token in _FORBIDDEN_JSON_KEY_TOKENS:
                if token in norm:
                    findings.append(f"{where}: forbidden model/credential key {key!r}")
            _walk_forbidden_json_keys(value, f"{where}.{key}", findings)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            _walk_forbidden_json_keys(value, f"{where}[{index}]", findings)


def _load_plugin_json(root: Path, rel: str, findings: list[str]) -> Any:
    path = root / rel
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - reported as validation finding
        findings.append(f"{rel}: invalid JSON ({type(exc).__name__})")
        return None
    _walk_forbidden_json_keys(data, rel, findings)
    return data


def verify_portable_plugin(pkg_root: Path, expected: dict[str, Any] | None = None) -> list[str]:
    """Validate the installed standard plugin package without any network/model access.

    Checks the required file set, manifest/Skill/MCP JSON contracts, local-only
    stdio command portability (no host absolute paths), and when ``expected`` is
    given, verifies the package hash manifest is identical to the build source.
    """
    findings: list[str] = []
    root = Path(pkg_root)
    if not root.is_dir():
        return [f"portable_plugin_missing:{PORTABLE_PLUGIN_ROOT}"]
    for rel in PORTABLE_PLUGIN_REQUIRED_FILES:
        path = root / rel
        if path.is_symlink():
            findings.append(f"portable_plugin_symlink:{rel}")
        elif not path.is_file():
            findings.append(f"portable_plugin_missing_file:{rel}")
    for p in root.rglob("*"):
        if p.is_symlink():
            findings.append("portable_plugin_symlink:" + p.relative_to(root).as_posix())

    plugin = _load_plugin_json(root, "plugin.json", findings)
    if isinstance(plugin, dict):
        if plugin.get("$schema") != PORTABLE_PLUGIN_PLUGIN_SCHEMA:
            findings.append("plugin.json:schema_mismatch")
        if plugin.get("name") != PORTABLE_PLUGIN_NAME:
            findings.append("plugin.json:name_mismatch")
        version = plugin.get("version")
        if not isinstance(version, str) or not re.match(r"^[0-9]+\.[0-9]+\.[0-9]+", version):
            findings.append("plugin.json:version_missing_or_invalid")
    elif plugin is not None:
        findings.append("plugin.json:top_level_must_be_object")

    mcp = _load_plugin_json(root, "mcp.json", findings)
    if isinstance(mcp, dict):
        if mcp.get("$schema") != PORTABLE_PLUGIN_MCP_SCHEMA:
            findings.append("mcp.json:schema_mismatch")
        servers = mcp.get("mcpServers")
        if not isinstance(servers, dict) or set(servers) != {PORTABLE_PLUGIN_NAME}:
            findings.append("mcp.json:servers_must_declare_only_flow-expert")
        else:
            server = servers.get(PORTABLE_PLUGIN_NAME)
            if not isinstance(server, dict):
                findings.append("mcp.json:server_entry_must_be_object")
            else:
                extra = sorted(set(server) - {"type", "command", "args", "env", "cwd"})
                if extra:
                    findings.append(f"mcp.json:unexpected_server_fields:{extra}")
                if server.get("type") != "stdio":
                    findings.append("mcp.json:transport_must_be_stdio")
                command = server.get("command")
                if not isinstance(command, str) or not _COMMAND_TOKEN_RE.match(command):
                    findings.append("mcp.json:command_must_be_single_executable_token")
                args = server.get("args")
                if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
                    findings.append("mcp.json:args_must_be_non_empty_string_list")
                else:
                    for arg in args:
                        if any(ch in arg for ch in ("\n", "\r", "\0")):
                            findings.append("mcp.json:arg_contains_control_character")
                        if (
                            _ABS_WINDOWS_PATH_RE.search(arg)
                            or _ABS_POSIX_PATH_RE.search(arg)
                            or _ABS_UNC_PATH_RE.search(arg)
                        ):
                            findings.append(f"mcp.json:arg_is_absolute_host_path:{arg}")
                        if arg.startswith(("/", "\\")) or ".." in re.split(r"[\\/]", arg):
                            findings.append(f"mcp.json:arg_escapes_or_roots_package:{arg}")
                    script_args = [a for a in args if a.endswith("server/flow_expert_mcp.py")]
                    if len(script_args) != 1:
                        findings.append("mcp.json:must_reference_package_local_wrapper_once")
                    else:
                        script = script_args[0]
                        rel = (
                            script[len("${PLUGIN_ROOT}/"):]
                            if script.startswith("${PLUGIN_ROOT}/")
                            else script[2:]
                            if script.startswith("./")
                            else ""
                        )
                        if rel != "server/flow_expert_mcp.py" or not (root / rel).is_file():
                            findings.append("mcp.json:wrapper_must_resolve_inside_package")
                env = server.get("env")
                if not isinstance(env, dict) or set(env) != set(PORTABLE_PLUGIN_ALLOWED_MCP_ENV_KEYS):
                    findings.append("mcp.json:env_must_be_fixed_utf8_settings_only")
                elif not all(isinstance(v, str) for v in env.values()):
                    findings.append("mcp.json:env_values_must_be_strings")
                if server.get("cwd") not in ("${PLUGIN_ROOT}", "./"):
                    findings.append("mcp.json:cwd_must_be_plugin_root")
    elif mcp is not None:
        findings.append("mcp.json:top_level_must_be_object")

    cli = _load_plugin_json(root, "com.doubao/cli.json", findings)
    if isinstance(cli, dict) and cli.get("_template") is not True:
        findings.append("com.doubao/cli.json:must_remain_inactive_template")
    elif cli is not None and not isinstance(cli, dict):
        findings.append("com.doubao/cli.json:top_level_must_be_object")

    skill_path = root / "skills/flow-expert/SKILL.md"
    if skill_path.is_file():
        skill = skill_path.read_text(encoding="utf-8")
        match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", skill, re.DOTALL)
        if not match:
            findings.append("SKILL.md:missing_yaml_frontmatter")
        else:
            front, body = match.group(1), match.group(2)
            if not re.search(r"(?m)^name:\s*flow-expert\s*$", front):
                findings.append("SKILL.md:frontmatter_name_must_equal_flow-expert")
            if not re.search(r"(?m)^description:\s*\S", front):
                findings.append("SKILL.md:frontmatter_description_missing")
            for phrase in ("纯工具插件", "不拥有、不调用、不配置模型", "宿主模型"):
                if phrase not in body:
                    findings.append(f"SKILL.md:missing_pure_tool_boundary:{phrase}")

    wrapper = root / "server/flow_expert_mcp.py"
    if wrapper.is_file():
        source = wrapper.read_text(encoding="utf-8")
        if "mcp_server.main()" not in source:
            findings.append("server/flow_expert_mcp.py:must_delegate_to_core_mcp_server")
        try:
            compile(source, "server/flow_expert_mcp.py", "exec")
        except SyntaxError as exc:
            findings.append(f"server/flow_expert_mcp.py:syntax_error:{exc.msg}")

    try:
        actual = portable_plugin_manifest(root)
    except OSError as exc:
        findings.append(f"portable_plugin_unreadable:{type(exc).__name__}")
        return findings
    if expected is not None:
        if not isinstance(expected, dict):
            findings.append("portable_plugin:release_manifest_entry_invalid")
        else:
            if expected.get("root") != PORTABLE_PLUGIN_ROOT:
                findings.append("portable_plugin:release_manifest_root_mismatch")
            if expected.get("name") != actual["name"]:
                findings.append("portable_plugin:release_manifest_name_mismatch")
            if expected.get("digest") != actual["digest"]:
                findings.append("portable_plugin:release_digest_mismatch")
            if expected.get("files") != actual["files"]:
                findings.append("portable_plugin:release_file_hashes_mismatch")
            if isinstance(plugin, dict) and expected.get("version") not in (None, plugin.get("version")):
                findings.append("portable_plugin:release_version_mismatch")
    return findings


def validate_metadata(meta: Any) -> dict[str, Any]:
    if not isinstance(meta, dict) or meta.get("schema") != SCHEMA:
        raise ReleaseContractError("release.json schema mismatch")
    for key in ("release_id", "version", "git_commit", "source_tree_hash"):
        if not isinstance(meta.get(key), str) or not meta.get(key):
            raise ReleaseContractError(f"release.json missing {key}")
    files = meta.get("files")
    if not isinstance(files, list) or not files:
        raise ReleaseContractError("release.json files manifest missing/empty")
    seen: set[str] = set()
    for e in files:
        if not isinstance(e, dict) or not isinstance(e.get("path"), str) or not isinstance(e.get("sha256"), str) or not isinstance(e.get("bytes"), int):
            raise ReleaseContractError("invalid file entry in release.json")
        rel = e["path"]
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts or rel in seen:
            raise ReleaseContractError("unsafe/duplicate manifest path: " + rel)
        seen.add(rel)
    return meta


def load_release_metadata(package: Path) -> dict[str, Any]:
    package = Path(package)
    if package.is_dir():
        p = package / "release.json"
        if not p.is_file():
            raise ReleaseContractError("release.json missing in package directory")
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ReleaseContractError("release.json unreadable: " + str(exc)) from None
        return validate_metadata(meta)
    if package.is_file() and package.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(package) as z:
                if "release.json" not in z.namelist():
                    raise ReleaseContractError("release.json missing in package archive")
                meta = json.loads(z.read("release.json").decode("utf-8"))
        except ReleaseContractError:
            raise
        except Exception as exc:
            raise ReleaseContractError("package archive unreadable: " + str(exc)) from None
        return validate_metadata(meta)
    raise ReleaseContractError(f"package not found: {package}")


def verify_runtime_tree(root: Path, manifest: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    expected = {e["path"]: e for e in manifest}
    actual: set[str] = set()
    root = Path(root).resolve()
    for p in root.rglob("*"):
        if not p.is_file() or p.name == "release.json":
            continue
        if "__pycache__" in p.relative_to(root).parts or p.suffix.lower() in (".pyc", ".pyo"):
            continue
        rel = str(p.relative_to(root)).replace("\\", "/")
        actual.add(rel)
        if rel not in expected:
            errors.append("unexpected:" + rel)
            continue
        e = expected[rel]
        if p.stat().st_size != e["bytes"] or sha256_file(p) != e["sha256"]:
            errors.append("hash_mismatch:" + rel)
    for rel in sorted(set(expected) - actual):
        errors.append("missing:" + rel)
    return errors


def extract_package(package: Path, dest: Path) -> None:
    """Extract a directory/zip into a fresh directory, rejecting traversal."""
    import shutil
    package = Path(package)
    dest = Path(dest)
    if dest.exists():
        raise ReleaseContractError(f"staging destination already exists: {dest}")
    if package.is_dir():
        shutil.copytree(package, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
        return
    if not (package.is_file() and package.suffix.lower() == ".zip"):
        raise ReleaseContractError(f"package not found: {package}")
    dest.mkdir(parents=True)
    with zipfile.ZipFile(package) as z:
        for info in z.infolist():
            rel = info.filename.replace("\\", "/")
            p = Path(rel)
            if p.is_absolute() or ".." in p.parts:
                raise ReleaseContractError("unsafe archive member: " + info.filename)
            target = (dest / rel).resolve()
            if dest.resolve() not in target.parents and target != dest.resolve():
                raise ReleaseContractError("archive member escapes destination: " + info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
