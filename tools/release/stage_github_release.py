# -*- coding: utf-8 -*-
"""Offline staging of a pinned GitHub Release candidate (never uploads/pushes).

The archive is renamed to the stable release asset name and its SHA256 is
pinned in a standalone bootstrap asset. Keeping the pinned bootstrap outside
the archive avoids the self-referential hash cycle.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def stage(zip_path: Path, out: Path, version: str, repo: str, tag: str) -> dict:
    zip_path = zip_path.resolve()
    out = out.resolve()
    if out.exists() and any(out.iterdir()):
        raise ValueError("staging output must not exist or must be empty")
    meta = json.loads((ROOT / "deploy/release_contract.py").read_text(encoding="utf-8")) if False else None
    # Read release.json directly from the zip without extracting.
    import zipfile
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        rel_name = next((n for n in names if n.endswith("release.json")), None)
        if rel_name is None:
            raise ValueError("package release.json missing")
        rel = json.loads(zf.read(rel_name).decode("utf-8"))
        # Verify extracted archive entries exactly match signed manifest paths.
        manifest_paths = {f["path"] for f in rel["files"]}
        actual_paths = {n[len(rel_name.rsplit("release.json", 1)[0]):] for n in names
                        if not n.endswith("/") and not n.endswith("release.json")}
        if actual_paths != manifest_paths:
            raise ValueError("archive entries differ from release.json manifest")
    if not rel.get("publishable") or rel.get("publication_blockers"):
        raise ValueError("package is not publishable: " + repr(rel.get("publication_blockers")))
    out.mkdir(parents=True, exist_ok=True)
    asset_name = f"flow-expert-{version}.zip"
    asset = out / asset_name
    shutil.copy2(zip_path, asset)
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    template = (ROOT / "deploy/bootstrap.sh").read_text(encoding="utf-8")
    base_url = f"https://github.com/{repo}/releases/download/{tag}"
    template = template.replace("VERSION=${FLOW_EXPERT_VERSION:-0.2.1}", f"VERSION=${{FLOW_EXPERT_VERSION:-{version}}}", 1)
    template = template.replace("SHA256=${FLOW_EXPERT_SHA256:-}", f"SHA256=${{FLOW_EXPERT_SHA256:-{digest}}}", 1)
    template = template.replace("URL=${FLOW_EXPERT_PACKAGE_URL:-\"https://github.com/Eagle-Yin/flow-expert/releases/download/v${VERSION}/${ASSET}\"}",
                                f"URL=${{FLOW_EXPERT_PACKAGE_URL:-\"{base_url}/{asset_name}\"}}", 1)
    if digest not in template or base_url not in template:
        raise ValueError("bootstrap pinning replacement failed")
    boot = out / "bootstrap.sh"
    boot.write_text(template, encoding="utf-8", newline="\n")
    windows_script = out / "install.ps1"
    win_template = (ROOT / "deploy/install.ps1").read_text(encoding="utf-8-sig")
    win_template = win_template.replace('[string]$Repo = "Eagle-Yin/flow-expert"', f'[string]$Repo = "{repo}"', 1)
    windows_script.write_bytes(b"\xef\xbb\xbf" + win_template.replace("\r\n", "\n").encode("utf-8"))
    (out / "SHA256SUMS.txt").write_text(f"{digest}  {asset_name}\n", encoding="utf-8")
    notes = "\n".join([
        f"# 流程专家 Flow Expert {tag}", "",
        "> Windows已实测；macOS按用户要求发布供真机实测，不代表macOS已验证通过。", "",
        "## 资产", f"- `{asset_name}`: sha256 `{digest}`",
        "- `bootstrap.sh`: 已固定上述SHA的独立macOS/Linux一键安装脚本", "",
        "- `install.ps1`: Windows唯一一键入口（安装前先选宿主；自动检查/引导Python与Pillow、下载本Release并校验SHA256）", "",
        "## 状态", "- Windows: DSH/Hermes/豆包真实安装、无env预检与调用已验证。",
        "- macOS/Linux: 待用户真机验收（发布此版本的目的即供macOS实测）。", "",
        "## 使用（两个生态脚本，运行后先选择宿主）",
        "- 宿主选择：`1` 飞书客户端内置“豆包工作”（在线文档推荐；不要独立豆包桌面App） / `2` DSH / `3` Hermes。",
        "- macOS / Linux：", f"  `curl -fsSL {base_url}/bootstrap.sh | sh`",
        "- Windows PowerShell：",
        "  `" + f"irm {base_url}/install.ps1 -OutFile $env:TEMP\\install.ps1; powershell -ExecutionPolicy Bypass -File $env:TEMP\\install.ps1`",
        "- 缺少Python 3.10+或Pillow时自动引导安装：Windows使用winget或python.org官方安装器并建流程专家私有venv；macOS使用Homebrew或python.org官方安装器，Pillow装入私有venv。",
        "- 部署脚本只写流程专家自身目录和临时目录，不修改、不结束、不重启DSH/Hermes/飞书豆包主程序；宿主接入按屏幕引导在官方界面完成。", "",
        f"源发布: `{rel.get('release_id')}` / git `{rel.get('git_commit')}`。",
    ]) + "\n"
    (out / "release-notes.md").write_text(notes, encoding="utf-8")
    receipt = {"schema": "flow-expert.github-release-staging/1.0", "repo": repo, "tag": tag,
               "prerelease": True, "asset": asset_name, "sha256": digest, "size": asset.stat().st_size,
               "scripts": ["install.ps1", "bootstrap.sh"],
               "release_id": rel.get("release_id"), "git_commit": rel.get("git_commit"),
               "source_tree_hash": rel.get("source_tree_hash"), "pushed": False, "tag_created": False}
    (out / "staging-receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return receipt


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Stage pinned release assets offline (never pushes)")
    ap.add_argument("--zip", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--version", default="0.2.1")
    ap.add_argument("--repo", required=True, help="owner/name (not contacted or verified)")
    ap.add_argument("--tag", required=True)
    a = ap.parse_args(argv)
    try:
        r = stage(Path(a.zip), Path(a.out), a.version, a.repo, a.tag)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, **r}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
