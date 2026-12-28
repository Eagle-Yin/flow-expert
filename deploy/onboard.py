# -*- coding: utf-8 -*-
"""Single-terminal interactive onboarding for Flow Expert.

One command performs install + self-test and prints only the next human action.
Flow Expert is a pure-tool plugin with no model configuration or model calls:
the host platform's automatic agent model reads the Skill and invokes tools.
No model callback or exposed model API is required from the host. For Doubao it pauses once for the official UI
custom-connector form, pastes the command via clipboard, then places the
acceptance prompt on the clipboard. No private APIs or UI automation are used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ACCEPT_PROMPT = (
    "请只使用已启用的 flow-expert 自定义连接器调用 flow_expert_selftest，"
    "然后回报 ok、version、service、通过项数及检查项。"
    "禁止使用本地电脑、终端、pwsh、python或CLI兜底，也不要写任何文件或在线文档。"
)
ACCEPT_PROMPT_GENERIC = (
    "请调用已安装的 flow-expert 工具执行 flow_expert_selftest，"
    "然后回报 ok、version、service、通过项数及检查项。不要修改任何文件或在线文档。"
)
def _check_pillow() -> bool:
    """Dependency preflight kept in the existing onboarding entry."""
    try:
        import PIL  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        print("\n[DEPENDENCY_MISSING] Pillow (PIL) is required for diagram rendering.")
        print("Install it with this Python interpreter, then rerun onboarding:")
        print(f'  "{sys.executable}" -m pip install --upgrade Pillow')
        return False


def _print_doubao_reinstall_steps(command: str, skill_path: str) -> None:
    """Fresh-reinstall guidance; prefix presence never proves connector state."""
    print("\n" + "=" * 64)
    print("[3/3] 在飞书客户端内置“豆包工作”中全新重装连接器与技能，确保使用当前最新版本")
    print("=" * 64)
    print("重要：必须使用飞书客户端内置“豆包工作”模块，不要使用独立豆包桌面App。")
    print("      独立豆包可能无法连接飞书文档，导致在线文档不可用。")
    print("说明：本机prefix存在只代表本机文件，不代表飞书内连接器/技能存在、启用或为最新版；")
    print("      请以飞书官方界面为准，不要复用旧连接器、旧技能或旧会话。")
    print("1. 打开飞书客户端 → 左侧内置“豆包工作” → 插件·技能 → 管理。")
    print("2. 先清理旧版：在“连接器”中删除/停用旧 flow-expert（若您已删除或不存在则跳过）；")
    print("   在“技能”中删除/停用旧 flow-expert（若不存在则跳过）。")
    print("3. 全新添加技能：插件·技能 → 添加 → 上传/添加技能，选择当前版本生成的文件：")
    print("   " + skill_path)
    print("   该文件已由本次安装从当前prefix同步到下载文件夹的 flow-expert-skill 目录，每次安装/重装自动刷新为最新版本。")
    print("   脚本会先校验该文件真实存在，并自动在Finder/文件资源管理器中定位选中它；")
    print("   若文件选择框未显示下载目录，macOS按 Cmd+Shift+G → 粘贴上面完整路径 → 回车；Windows可在地址栏粘贴该路径。")
    print("   这是必需步骤：只加连接器、保留旧技能或未启用当前技能，可能无法按当前规范交付在线文档。")
    print("4. 全新添加连接器：插件·技能 → 添加 → 新建自定义连接器，只填写：")
    print("   服务器名称：flow-expert")
    print("   传输类型  ：STDIO")
    print("   命令      ：" + command)
    print("   参数/环境变量：全部留空（launcher 已自动设置）")
    print("5. 保存后进入 管理 → 连接器 → 个人，确认当前 flow-expert 开关为启用；技能列表确认当前 flow-expert 已启用。")
    print("6. 在飞书内置“豆包工作”新开一个“工作”对话，按下面验收话术发送（不要旧对话）。")


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": "flow-expert-onboard",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_github_release(repo: str, version: str, expected_sha: str,
                             expected_manifest_sha: str = "") -> tuple[Path, Path]:
    """Download the release zip and its sibling R1 manifest into one temp dir.

    Immutable releases must be installed from the same public bundle that was
    built and published.  Downloading only the ZIP leaves the installer without
    its bound manifest.  The manifest name/digest come from the Release asset
    metadata (or an explicit caller pin); ambiguity or a missing digest fails
    closed.  Legacy releases without a manifest are still left to the
    installer's own contract check, which rejects any artifact carrying a
    build_id.
    """
    api_base = os.environ.get("FLOW_EXPERT_GITHUB_API_BASE", "https://api.github.com").rstrip("/")
    if not version or version == "latest":
        release_url = f"{api_base}/repos/{repo}/releases/latest"
    else:
        tag = version if version.startswith("v") else "v" + version
        release_url = f"{api_base}/repos/{repo}/releases/tags/{tag}"
    release = _fetch_json(release_url)
    tag_name = str(release.get("tag_name") or "")
    normalized = tag_name[1:] if tag_name.startswith("v") else tag_name
    assets = [x for x in (release.get("assets") or []) if isinstance(x, dict)]
    asset = next((x for x in assets if x.get("name") == f"flow-expert-{normalized}.zip"), None)
    if asset is None:
        asset = next((x for x in assets if str(x.get("name", "")).startswith("flow-expert-")
                      and str(x.get("name", "")).endswith(".zip")), None)
    if asset is None:
        raise RuntimeError("GitHub Release 中未找到 flow-expert zip 资产")
    asset_name = str(asset["name"])
    download_url = str(asset["browser_download_url"])
    sha = expected_sha.strip().lower()
    if not sha:
        digest = str(asset.get("digest") or "")
        if digest.lower().startswith("sha256:"):
            sha = digest.split(":", 1)[1].strip().lower()
    if not sha:
        sums_asset = next((x for x in assets if x.get("name") == "SHA256SUMS.txt"), None)
        if sums_asset is not None:
            req = urllib.request.Request(str(sums_asset["browser_download_url"]),
                                         headers={"User-Agent": "flow-expert-onboard"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                for line in resp.read().decode("utf-8").splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].lstrip("*") == asset_name:
                        sha = parts[0].strip().lower()
                        break
    if not sha:
        raise RuntimeError("GitHub Release 缺少可校验的 SHA256（资产digest或SHA256SUMS.txt）")
    manifests = [x for x in assets if isinstance(x.get("name"), str)
                 and re.fullmatch(r"flow-expert-[0-9A-Za-z._-]+\.artifact\.json", x["name"])]
    if len(manifests) > 1:
        raise RuntimeError("GitHub Release 包含多个 artifact.json，无法确定绑定清单")
    manifest_asset = manifests[0] if manifests else None
    pinned_manifest_sha = expected_manifest_sha.strip().lower()
    if pinned_manifest_sha and manifest_asset is None:
        raise RuntimeError("GitHub Release 缺少绑定的 artifact.json 清单")
    manifest_sha = pinned_manifest_sha
    if manifest_asset is not None and not manifest_sha:
        digest = str(manifest_asset.get("digest") or "").lower()
        if digest.startswith("sha256:"):
            manifest_sha = digest.split(":", 1)[1].strip().lower()
        if not manifest_sha:
            raise RuntimeError("GitHub Release 的 artifact.json 缺少可校验的 digest")
    temp_dir = Path(tempfile.mkdtemp(prefix="flow-expert-onboard-"))
    dest = temp_dir / asset_name

    def _download(url: str, target: Path, expected_digest: str) -> None:
        req = urllib.request.Request(url, headers={"User-Agent": "flow-expert-onboard"})
        h = hashlib.sha256()
        with urllib.request.urlopen(req, timeout=120) as resp, target.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                h.update(chunk)
        actual_digest = h.hexdigest().lower()
        if actual_digest != expected_digest:
            raise RuntimeError(f"SHA256 mismatch: expected {expected_digest} actual {actual_digest}")

    try:
        _download(download_url, dest, sha)
        if manifest_asset is not None:
            manifest_name = str(manifest_asset["name"])
            manifest_url = str(manifest_asset["browser_download_url"])
            _download(manifest_url, temp_dir / manifest_name, manifest_sha)
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return dest, temp_dir


def _copy(text: str) -> bool:
    if os.name == "nt":
        commands = [["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "[Console]::InputEncoding=[Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                    ["clip.exe"]]
    else:
        commands = [["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]]
    for cmd in commands:
        try:
            cp = subprocess.run(cmd, input=text, text=True, encoding="utf-8", timeout=8, capture_output=True)
            if cp.returncode == 0:
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _wrapper(target: str) -> Path:
    base = Path(os.environ.get("FLOW_EXPERT_PREFIX") or (Path.home() / ".flow-expert" / target))
    return base / "bin" / ("flow-expert.cmd" if os.name == "nt" else "flow-expert")


def _run(argv: list[str]) -> int:
    return subprocess.run(argv, cwd=str(ROOT), env=os.environ.copy()).returncode


def _run_install(argv: list[str]) -> tuple[int, str, Path]:
    """Capture raw installer diagnostics; the onboarding UI shows only a summary."""
    log_path = Path(tempfile.gettempdir()) / "flow-expert-onboard-install.log"
    cp = subprocess.run(argv, cwd=str(ROOT), env=os.environ.copy(), capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=300)
    log_path.write_text((cp.stdout or "") + ("\n[stderr]\n" + cp.stderr if cp.stderr else ""), encoding="utf-8")
    return cp.returncode, (cp.stdout or "") + "\n" + (cp.stderr or ""), log_path


def _install_failure_lines(text: str) -> list[str]:
    keys = ("INSTALL_FAILED", "INSTALL_HINT", "INSTALL_ROLLED_BACK", "RELEASE_", "DIAGRAM_AUDIT_NOT_READY")
    lines = [x for x in text.splitlines() if any(k in x for k in keys)]
    return lines[-6:]


def _install_success_summary(text: str) -> tuple[str, int, bool]:
    for line in text.splitlines():
        if line.startswith("INSTALL_RECEIPT "):
            try:
                d = json.loads(line[len("INSTALL_RECEIPT "):])
                return str(d.get("release_id") or "?"), int(d.get("files_verified") or 0), bool(d.get("host_modified"))
            except Exception:  # noqa: BLE001
                break
    return "?", 0, False


def _reveal_path(path: Path) -> None:
    """Best-effort reveal in Finder/Explorer; never modifies files or host apps."""
    if os.environ.get("FLOW_EXPERT_NO_REVEAL", "") in ("1", "true", "yes"):
        return
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif os.name == "nt":
            subprocess.Popen(f'explorer /select,"{path}"', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


def _wait_user(prompt: str) -> None:
    """Pause for user action; works with both terminal and curl|sh via /dev/tty."""
    try:
        if sys.stdin.isatty():
            input(prompt)
            return
        with open("/dev/tty", "r+", encoding="utf-8", errors="replace") as tty:
            tty.write(prompt)
            tty.flush()
            tty.readline()
    except Exception:  # noqa: BLE001
        return


def _downloads_dir() -> Path:
    """Resolve the user's real Downloads folder (Windows known-folder redirects supported)."""
    override = os.environ.get("FLOW_EXPERT_DOWNLOADS_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                raw, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
                resolved = os.path.expandvars(str(raw))
                if resolved:
                    return Path(resolved)
        except Exception:  # noqa: BLE001
            pass
    return Path.home() / "Downloads"


def _prepare_visible_skill(skill_file: Path, downloads_dir: Path | None = None) -> Path:
    """Expose the current Doubao upload file in the visible Downloads folder."""
    downloads = downloads_dir if downloads_dir is not None else _downloads_dir()
    target_dir = downloads / "flow-expert-skill"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "SKILL.md"
    shutil.copyfile(skill_file, target)
    if not target.is_file() or target.read_bytes() != skill_file.read_bytes():
        raise RuntimeError("下载文件夹技能文件同步校验失败")
    return target


def _print_acceptance(target: str) -> None:
    """Always visible, numbered human steps; never replaced by clipboard state."""
    line = "=" * 68
    base = Path(os.environ.get("FLOW_EXPERT_PREFIX") or (Path.home() / ".flow-expert" / target))
    prompt = ACCEPT_PROMPT if target == "doubao" else ACCEPT_PROMPT_GENERIC
    prompt_lines = ([
        "请只使用已启用的 flow-expert 自定义连接器调用 flow_expert_selftest，",
        "然后回报 ok、version、service、通过项数及检查项。",
        "禁止使用本地电脑、终端、pwsh、python或CLI兜底，",
        "也不要写任何文件或在线文档。",
    ] if target == "doubao" else [
        "请调用已安装的 flow-expert 工具执行 flow_expert_selftest，",
        "然后回报 ok、version、service、通过项数及检查项。",
        "不要修改任何文件或在线文档。",
    ])
    if target == "doubao":
        app_steps = [
            "确认当前使用的是飞书客户端内置“豆包工作”模块，不是独立豆包桌面App（独立豆包可能无法连接飞书文档，导致在线文档不可用）。",
            "在刚刚新建的“工作”对话中键入 / （斜杠），选择当前已启用的 flow-expert 连接器（不要旧对话、不要本地终端/CLI兜底）。",
            "连接器被选中后，再把下面两条分隔线之间的验收话术整段复制到输入框，按 Enter 发送。",
        ]
    elif target == "dsh":
        app_steps = [
            "安装器未修改DSH主程序或配置；如已安装旧版flow-expert，请先在DSH官方插件管理停用/移除旧版，再用当前版本的插件目录重新添加并启用：" + str(base / "plugins" / "dsh-flow-expert"),
            "您方便时由您重新加载/重新打开DSH，安装器不会修改、结束或重启DSH。",
            "在DSH新建一个对话（不要复用旧会话）；若使用已部署的正式程序，无需再次安装。",
            "把下面两条分隔线之间的验收话术整段复制到输入框，按 Enter 发送。",
        ]
    else:
        app_steps = [
            "安装器未修改Hermes主程序或配置；如已安装旧版flow-expert，请先在Hermes官方技能入口停用/移除旧版，再用当前版本技能文件重新添加并启用：" + str(base / "skills" / "flow-expert" / "SKILL.md"),
            "打开Hermes的新会话（或重新执行您平时启动Hermes的命令）；不要复用安装前已打开的旧会话。",
            "把下面两条分隔线之间的验收话术整段复制到输入框，按 Enter 发送。",
        ]
    print("\n\n" + line)
    print(f"        接下来请按下面 {len(app_steps)} 步人工验收（现在就可以操作）")
    print(line)
    for i, step in enumerate(app_steps, 1):
        print(f"  第{i}步：{step}")
    print("\n  ━━━━━━━━ 验收话术：从下一行开始全部复制 ━━━━━━━━")
    for part in prompt_lines:
        print("  " + part)
    print("  ━━━━━━━━ 验收话术：复制到这里结束 ━━━━━━━━")
    print("\n  验收通过时应看到：")
    print("    ok=true、version=0.2.1、service=flow_expert_core.cli、8/8 全过")
    if target == "doubao":
        print("    界面应显示正在使用 flow-expert；若豆包改用本地终端/CLI 兜底，不算通过。")
    print(line + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Flow Expert one-command guided onboarding (no model configuration; models are provided by the host platform)"
    )
    ap.add_argument("--target", choices=("dsh", "hermes", "doubao"), default="doubao")
    ap.add_argument("--package", help="本地 release zip（需与绑定的 artifact.json 同目录）；省略时从 GitHub Release 同时下载并校验 ZIP 与清单")
    ap.add_argument("--github-repo", default=os.environ.get("FLOW_EXPERT_GITHUB_REPO", "Eagle-Yin/flow-expert"))
    ap.add_argument("--github-version", default=os.environ.get("FLOW_EXPERT_VERSION", "latest"))
    ap.add_argument("--github-sha256", default=os.environ.get("FLOW_EXPERT_SHA256", ""))
    ap.add_argument("--github-manifest-sha256", default=os.environ.get("FLOW_EXPERT_ARTIFACT_MANIFEST_SHA256", ""),
                    help="可选的 artifact.json 固定 SHA-256；省略时使用 GitHub Release 资产 digest")
    ap.add_argument("--no-wait", action="store_true", help="print the human guide without pausing (CI/demo)")
    a = ap.parse_args(argv)
    os.environ.setdefault("PYTHONUTF8", "1")
    print("\n[1/3] 校验并安装发行包（失败自动回滚，不破坏旧版）")
    print("  纯工具插件：流程专家不配置模型、不含/不调用模型能力。")
    print("  宿主平台自动提供的模型读取Skill并调用工具；不需要宿主模型接口或配置。")
    download_dir: Path | None = None
    if a.package:
        pkg = Path(a.package).expanduser().resolve()
        is_runtime_dir = pkg.is_dir() and (pkg / "release.json").is_file()
        if not pkg.is_file() and not is_runtime_dir:
            print(f"找不到发行包（需要release zip或含release.json的已部署runtime目录）：{pkg}")
            return 2
    # Check dependencies before any network download so a missing Pillow cannot
    # leave a downloaded ZIP/manifest in a temporary directory with no installer.
    if not _check_pillow():
        return 3
    if not a.package:
        print(f"  包来源：GitHub Release repo={a.github_repo} version={a.github_version}（同时下载并校验 ZIP 与绑定清单 SHA256）")
        try:
            pkg, download_dir = _download_github_release(
                a.github_repo, a.github_version, a.github_sha256, a.github_manifest_sha256)
        except Exception as exc:  # noqa: BLE001
            print(f"GITHUB_RELEASE_FAILED {type(exc).__name__}: {exc}")
            return 2
    prefix = Path(os.environ.get("FLOW_EXPERT_PREFIX") or (Path.home() / ".flow-expert" / a.target))
    has_local_prefix = (prefix / "release.json").is_file()
    if a.target == "doubao" and has_local_prefix:
        try:
            old_release = json.loads((prefix / "release.json").read_text(encoding="utf-8")).get("release_id") or "?"
        except Exception:  # noqa: BLE001
            old_release = "?"
        print(f"  检测到本机流程专家prefix（旧release={old_release}）：仅代表本机文件存在，不代表飞书内连接器/技能存在、启用或为最新版。")
        print("  本次会更新本机prefix；安装后请在飞书官方界面按全新重装步骤删除/停用旧连接器与旧技能，再用当前版本重新添加（即使您已删除旧连接器也需全新添加）。")
        print("  若飞书正在运行并占用旧MCP进程，请先完全退出飞书或结束 flow-expert MCP子进程后再重跑；脚本不主动结束飞书。")
    try:
        rc_install, install_text, install_log = _run_install([
            sys.executable, "-B", str(ROOT / "deploy/install_flow_expert.py"),
            "--target", a.target, "--package", str(pkg), "--prefix", str(prefix)])
    finally:
        if download_dir is not None:
            shutil.rmtree(download_dir, ignore_errors=True)
    if rc_install != 0:
        print("  安装失败；旧版prefix未被破坏。")
        for line in _install_failure_lines(install_text):
            print("  " + line[:500])
        print(f"  详细安装日志：{install_log}")
        return rc_install
    release_id, files_verified, host_modified = _install_success_summary(install_text)
    print(f"  安装完成：release={release_id}，文件={files_verified}，host_modified={str(host_modified).lower()}")
    print("  安装器只写流程专家自身prefix；未修改、未重启DSH/Hermes/飞书豆包主程序。")
    print("\n[2/3] 运行安装后的自检")
    wrapper = _wrapper(a.target)
    selftest_cmd = ["cmd.exe", "/c", str(wrapper), "selftest"] if os.name == "nt" else [str(wrapper), "selftest"]
    cp = subprocess.run(selftest_cmd, capture_output=True, text=True, encoding="utf-8",
                        errors="replace", env=os.environ.copy(), timeout=120)
    try:
        result = json.loads(cp.stdout)
        checks = result.get("selftest") or []
        passed = sum(1 for x in checks if x.get("ok") is True)
        ok = bool(result.get("ok")) and cp.returncode == 0
    except Exception:  # noqa: BLE001
        ok, passed, checks = False, 0, []
    print(f"  selftest {'PASS' if ok else 'FAIL'} {passed}/{len(checks)}（version={result.get('version') if checks else '?'}）")
    if not ok:
        print(cp.stdout[-1200:] + cp.stderr[-400:])
        return cp.returncode or 4
    if a.target != "doubao":
        if a.target == "hermes":
            hermes_skill = wrapper.parent.parent / "skills" / "flow-expert" / "SKILL.md"
            if not hermes_skill.is_file():
                print(f"[ERROR] 技能文件未生成：{hermes_skill}")
                return 4
            print(f"  [已校验存在] 当前版本技能文件：{hermes_skill}")
            _reveal_path(hermes_skill)
        elif a.target == "dsh":
            dsh_plugin = wrapper.parent.parent / "plugins" / "dsh-flow-expert"
            if not (dsh_plugin / "package.json").is_file():
                print(f"[ERROR] DSH插件目录不完整：{dsh_plugin}")
                return 4
            print(f"  [已校验存在] 当前版本DSH插件目录：{dsh_plugin}")
        _print_acceptance(a.target)
        return 0
    command = str(wrapper.with_name("flow-expert-mcp.cmd" if os.name == "nt" else "flow-expert-mcp"))
    skill_file = wrapper.parent.parent / "skills" / "flow-expert" / "SKILL.md"
    if not skill_file.is_file():
        print(f"[ERROR] 技能文件未生成：{skill_file}")
        return 4
    skill_path = str(skill_file)
    try:
        visible_skill = _prepare_visible_skill(skill_file)
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 无法把技能文件同步到下载文件夹：{type(exc).__name__}: {exc}")
        return 4
    print(f"  [已校验存在] Downloads可上传技能文件：{visible_skill}")
    print(f"  [已校验存在] prefix规范技能副本：{skill_path}")
    _reveal_path(visible_skill)
    _print_doubao_reinstall_steps(command, str(visible_skill))
    copied = _copy(command)
    print("\n[复制提示] 已尝试把当前版本连接器命令放入剪贴板=" + str(copied) + "；若Ctrl+V为空，请手动复制上面显示的路径。")
    if not a.no_wait:
        _wait_user("\n完成删除/停用旧版并用当前版本重新添加、确认启用后，回终端按一次 Enter 继续…")
    print("\n" + "=" * 64)
    print("当前版本连接器已保存并启用？请到飞书客户端内置“豆包工作”新开“工作”对话（不要独立豆包、不要旧对话）。")
    # Clipboard is only a convenience; the complete steps and prompt are always printed.
    _copy(ACCEPT_PROMPT)
    _print_acceptance("doubao")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
