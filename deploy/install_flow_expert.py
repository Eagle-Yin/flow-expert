#!/usr/bin/env python3
"""One-click installer for flow-expert (DSH / Hermes / Doubao Work APP).
Offline-safe: installs files, validates CLI, emits integration wrapper/config.
Never touches production flow data or calls Feishu APIs.
"""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, sys, zipfile
from pathlib import Path


def _bind_artifact_manifest(pkg: Path, meta: dict) -> dict | None:
    """Bind a new immutable-release install to its external R1 manifest.

    Legacy directory releases without build_id keep their old contract.  Any
    artifact carrying build_id must have its sibling manifest, matching bytes,
    embedded release.json hash and runtime identity before staging begins.
    """
    build_id = meta.get("build_id")
    if not build_id:
        return None
    from release_contract import ReleaseContractError
    # Formal release packages are immutable ZIPs, so a copied ZIP without its
    # sibling manifest is rejected.  Developer directory installs may stage a
    # runtime directory below their build directory; use that build's manifest
    # when present, while retaining the old directory-tree verification for
    # standalone fixtures and legacy installs.
    is_directory_package = pkg.is_dir()
    manifest_dir = pkg.parent.parent if is_directory_package else pkg.parent
    manifest_path = manifest_dir / (str(build_id) + ".artifact.json")
    if not manifest_path.is_file():
        if is_directory_package:
            return None
        raise ReleaseContractError("bound artifact manifest missing: " + manifest_path.name)
    try:
        raw_manifest = manifest_path.read_bytes()
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except Exception as exc:
        raise ReleaseContractError("bound artifact manifest unreadable: " + type(exc).__name__) from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != "flow-expert.artifact-manifest/1.0":
        raise ReleaseContractError("bound artifact manifest schema mismatch")
    for key in ("build_id", "release_id", "version", "git_commit", "source_tree_hash",
                "runtime_tree_hash", "build_recipe_sha256"):
        if manifest.get(key) != meta.get(key) or manifest.get(key) in (None, ""):
            raise ReleaseContractError("bound artifact identity mismatch: " + key)
    archive_path = (manifest_dir / str(manifest.get("archive_name") or "")) if is_directory_package else pkg
    if is_directory_package:
        if not archive_path.is_file() or archive_path.parent != manifest_dir or archive_path.suffix.lower() != ".zip":
            raise ReleaseContractError("bound runtime directory has no immutable sibling ZIP")
    elif not pkg.is_file() or pkg.suffix.lower() != ".zip":
        raise ReleaseContractError("bound artifact must be an immutable ZIP")
    # The builder records its immutable build-id filename in the R1 manifest.
    # Public releases stage the same bytes under the installer's canonical
    # flow-expert-VERSION.zip name (receipt + SHA256SUMS advertise it).  Accept
    # that explicit alias for a ZIP only; the SHA-256, embedded release.json
    # and complete runtime identity are still verified below and unchanged.
    accepted_names = {str(manifest.get("archive_name") or "")}
    if not is_directory_package:
        accepted_names.add("flow-expert-" + str(meta.get("version") or "") + ".zip")
    if archive_path.name not in accepted_names or not manifest.get("archive_name"):
        raise ReleaseContractError("bound artifact archive name mismatch")
    actual_manifest_sha = hashlib.sha256(raw_manifest).hexdigest()
    actual_archive_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if actual_archive_sha != manifest.get("archive_sha256"):
        raise ReleaseContractError("bound artifact archive SHA-256 mismatch")
    try:
        with zipfile.ZipFile(archive_path) as zf:
            embedded = zf.read("release.json")
            embedded_meta = json.loads(embedded.decode("utf-8"))
    except Exception as exc:
        raise ReleaseContractError("bound artifact embedded release unreadable: " + type(exc).__name__) from exc
    if hashlib.sha256(embedded).hexdigest() != manifest.get("embedded_release_json_sha256"):
        raise ReleaseContractError("bound artifact embedded release.json SHA-256 mismatch")
    if embedded_meta != meta or embedded_meta.get("files") != meta.get("files"):
        raise ReleaseContractError("bound artifact loaded metadata drift")
    return {
        "build_id": str(build_id),
        "archive_sha256": actual_archive_sha,
        "archive_bytes": archive_path.stat().st_size,
        "runtime_digest": str(manifest["runtime_tree_hash"]),
        "artifact_manifest_sha256": actual_manifest_sha,
    }

def unpack(package: Path, dest: Path):
    if package.is_dir():
        shutil.copytree(package, dest, dirs_exist_ok=True)
    elif package.is_file() and package.suffix.lower()=='.zip':
        with zipfile.ZipFile(package) as z: z.extractall(dest)
    else: raise SystemExit(f'package not found: {package}')


def activate_dsh_profile(base: Path, profile: Path | None = None, *, dry_run: bool = False) -> dict:
    """Point the DSH desktop profile link at this installed plugin copy.

    Refuses to delete a real directory; only replaces a junction/symlink after
    recording its previous target. package.json is backed up before its local
    dependency is repointed. Returns a structured receipt for readback.
    """
    import datetime
    prof = profile or (Path.home() / '.dsh' / 'profiles' / 'desktop')
    target = (base / 'plugins' / 'dsh-flow-expert').resolve()
    link = prof / 'node_modules' / '@local' / 'dsh-flow-expert'
    pkg = prof / 'package.json'
    res = {'kind': 'dsh_profile_activation', 'profile': str(prof), 'link': str(link),
           'target': str(target), 'changed': False, 'status': 'not_present'}
    if not target.is_dir() or not (target / 'package.json').is_file():
        res.update(status='installed_plugin_missing', hint='安装包缺少plugins/dsh-flow-expert，不能激活')
        return res
    if not prof.is_dir() or not pkg.is_file():
        res.update(status='profile_not_present', hint='未找到DSH desktop profile，请先安装/启动DSH')
        return res
    old_target = None
    is_link = link.is_symlink() or (os.name == 'nt' and link.exists() and getattr(link, 'is_junction', lambda: False)())
    if link.exists() or is_link:
        try:
            old_target = os.readlink(link)
        except OSError:
            old_target = None
        try:
            same = link.resolve() == target
        except OSError:
            same = False
        if same and old_target:
            # A junction resolves to target; still normalize package.json if needed.
            same = True
        if same:
            res.update(status='already_active', old_target=old_target)
            return res
        if not is_link:
            res.update(status='manual_action_required', hint='profile插件路径是真实目录，安装器禁止删除；请先由profile管理器迁移')
            return res
    try:
        pkg_data = json.loads(pkg.read_text(encoding='utf-8'))
    except Exception as exc:
        res.update(status='manual_action_required', hint=f'profile package.json不可解析: {type(exc).__name__}')
        return res
    want = 'link:' + target.as_posix()
    deps = pkg_data.get('dependencies') or {}
    old_dep = deps.get('@local/dsh-flow-expert')
    res['old_dependency'] = old_dep
    res['new_dependency'] = want
    if dry_run:
        res.update(status='would_activate', would_repair=True)
        return res
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    backup_dir = base / '.flow-expert-backup'
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_receipt = backup_dir / f'dsh-profile-activation-{stamp}.json'
    backup_receipt.write_text(json.dumps({'profile': str(prof), 'old_link_target': old_target,
                                          'old_dependency': old_dep}, ensure_ascii=False, indent=2), encoding='utf-8')
    shutil.copy2(pkg, backup_dir / f'package.json.bak-{stamp}')
    # Remove only the junction/symlink itself, never a real directory or its target.
    if link.exists() or link.is_symlink():
        try:
            if link.is_symlink():
                link.unlink()
            else:
                os.rmdir(str(link))
        except OSError as exc:
            res.update(status='manual_action_required', hint=f'移除旧链接失败: {type(exc).__name__}', backup=str(backup_receipt))
            return res
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == 'nt':
            r = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                               capture_output=True, text=True, encoding='utf-8', errors='replace')
            if r.returncode != 0:
                raise OSError((r.stderr or r.stdout or 'mklink failed')[-200:])
        else:
            os.symlink(str(target), str(link), target_is_directory=True)
        deps['@local/dsh-flow-expert'] = want
        pkg_data['dependencies'] = deps
        tmp = pkg.with_suffix('.json.tmp-activate')
        tmp.write_text(json.dumps(pkg_data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(tmp, pkg)
        resolved = link.resolve() == target
        readback = json.loads(pkg.read_text(encoding='utf-8')).get('dependencies', {}).get('@local/dsh-flow-expert')
        if not resolved or readback != want:
            raise OSError('activation readback mismatch')
        res.update(status='activated', changed=True, backup=str(backup_receipt),
                   readback={'resolved': str(link.resolve()), 'dependency': readback})
    except Exception as exc:
        # Roll back: remove partial link, restore package.json and previous junction when possible.
        try:
            if link.exists() or link.is_symlink():
                link.unlink() if link.is_symlink() else os.rmdir(str(link))
        except OSError:
            pass
        try:
            shutil.copy2(backup_dir / f'package.json.bak-{stamp}', pkg)
            if old_target:
                link.parent.mkdir(parents=True, exist_ok=True)
                if os.name == 'nt':
                    subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(old_target)], capture_output=True)
                else:
                    os.symlink(str(old_target), str(link), target_is_directory=True)
        except Exception:
            pass
        res.update(status='rollback', hint=f'激活失败已回滚: {type(exc).__name__}: {str(exc)[:160]}')
    return res


def _load_surface_contract() -> dict:
    path = Path(__file__).resolve().parents[1] / 'flow_expert_core' / 'surface_contract.json'
    return json.loads(path.read_text(encoding='utf-8'))


def _render_surface_text(template: str, contract: dict | None = None) -> str:
    contract = contract or _load_surface_contract()
    text = str(template)
    for key, value in (contract.get('canonical') or {}).items():
        text = text.replace('{{canonical:' + key + '}}', str(value))
    if '{{canonical:' in text:
        raise KeyError('surface_contract has unresolved placeholder')
    return text


def _skill_markdown(base: Path, wrapper: str) -> str:
    contract = _load_surface_contract()
    pure_tool_boundary = _render_surface_text(contract['installer']['pure_tool_boundary'], contract)
    three_stage_protocol = _render_surface_text(contract['installer']['three_stage_protocol'], contract)
    return f"""---
name: flow-expert
description: 流程专家正式入口。用于流程诊断、按用户文件/初稿编写或更新流程文件、协同刷新、逐章质检与显式人工封板。Use flow-expert for enterprise process authoring, review and sync.
---

# 流程专家（安装版）

本技能只调用已安装的流程专家正式CLI，不调用退役的旧MCP或旧脚本。

- 安装目录：`{base.as_posix()}`
- 执行入口：`{wrapper}`
- 默认只读/dry-run；真实飞书写入必须由用户明确要求且目标为已验证的新副本（写作/更新/同步/质检/应用等明确指令即是授权，不要求用户再确认一次）。
- 用户提供的制度、初稿流程文件及其更新修改是第一优先依据；不得用模板旧正文或AI原创业务替代。
- {pure_tool_boundary}
- 流程专家只负责固定质量规范标准化（含自研流程图插件真实出图/审图与跨要素一致性）+固定模板格式标准化+完整性+客观质检；不负责具体业务内容是否专业。三阶段人机协同保持：宿主模型完成阶段内容→调用工具校验/预览→向用户展示并等待确认→下一阶段；AI不得自确认。
- {three_stage_protocol}
- 7.2制度支撑固定留空，不校验、不提示、不索要、不作为advisory、不编造；其他章节和制度引用不得编造。
- 工具不生成模型内容：若调用到仍标记模型生成的旧过渡工具而返回`MODEL_GENERATION_NOT_SUPPORTED`或依赖缺失，不要求用户为流程专家配置模型/端点/密钥，也不得让插件自行补写；由宿主模型生成内容后调用确定性工具，失败如实保留`stage/reason/hint`。
- 飞书凭据、模板和业务规则来自显式配置/来源文件，不写死具体流程或场景。凭据统一放在用户私有的 `~/.flow-expert/.env`（或显式设置 `FLOW_EXPERT_ENV_FILE`，或调用时传 `--env-file`），不绑定DSH/Hermes/其他宿主的私有目录；状态默认 `~/.flow-expert/state`（可设 `FLOW_EXPERT_STATE_DIR`），问题台账默认 `~/.flow-expert/feedback/issues.jsonl`。
- 第三方在线文档通过独立`document_platforms`模块接入（当前飞书）；生成文档必须归当前用户所有，应用/机器人不能冒充用户。用已安装机器人的真实人类消息身份验证（无需用户配置回调）。按豆包工作官方帮助，自定义连接器仅支持HTTP静态Headers或STDIO命令/参数/环境变量，没有原生OAuth跳转；不得自造授权跳转。不得把唯一权限成员当用户。

## 强制交付协议（任何宿主都不得绕过）

1. 用户要求编写、更新、同步、质检或封板流程文件时，**只能**通过`flow_expert_intent`提交正式业务请求。禁止模型在聊天回复中自行撰写流程文档、KCP表、场景清单、角色活动、支撑文件或图来冒充成品；禁止一次调用后由模型补写缺失章节。
   - `flow_expert_status`/`flow_expert_selftest`只是状态检查，不启动编写；不能查完状态就自己写。
   - **禁止用本地终端、文件系统、markdown草稿或`lark doc`/飞书文档技能创建、合并、写入最终流程文件或在线文档**；这些技能只允许只读读取用户提供的原始材料，不得成为最终文档的生成/写入器。
   - 只启用本`flow-expert`技能与连接器；若宿主中出现重复或冲突的旧版`flow-expert`技能，先停用/删除旧副本，再启用当前版本。不得按旧流程本地拼稿再发飞书。
2. 按正式回执中的阶段/状态逐阶段交付；S1仅定义/目的/范围/KCP表/场景清单/角色活动/真实流程图，S2其余内容与支撑文件，S3协同与最终质检。每阶段必须向用户展示工具回执中的草稿/文档链接/诊断，阶段之间等待用户明确确认；不得跳过确认或自宣AI确认。
3. 缺少输入参数、测试床/新副本配置、工具或权限时，或调用旧模型生成过渡入口返回`MODEL_GENERATION_NOT_SUPPORTED`时，如实报告当前未生成及具体`stage/reason/hint`；不得要求用户为流程专家配置模型、端点或密钥，也不得让插件自行补写；由宿主模型生成内容后调用确定性工具，**不得把工具回执失败伪装为成功**。
4. 只有工具返回成功回执、真实回读与文档链接后，才可声称已交付。自检8/8、连接器启用、一次工具返回`dry_run/validate_only`或回忆模板正文都不等于成品合格。

## 豆包工作模式（个人版自定义连接器 / MCP）

1. 用户启用`flow-expert`连接器后，直接调用它提供的`flow_expert_status` / `flow_expert_selftest` / `flow_expert_intent`，不要改用终端绕过连接器。
2. 本地安装器生成的启动器已配置写入能力；**不存在需要用户在豆包里寻找的"连接器写开关"**。不要要求用户设置`FLOW_EXPERT_MCP_ALLOW_WRITE`或重启服务再回来。
3. 少询问规则：用户当前消息明确要求“编写/更新/写入/应用/同步/质检/封板”流程文件且目标为已验证独立新副本时，直接在该轮用`flow_expert_intent`的`allow_write=true`完成正式调用，不要先只跑dry-run就停下来追问“是否写入场景清单/走哪条写入路径”。用户只说查看、诊断、预检或明确dry-run时才只读。
4. 只有目标/来源/授权确实不明确时问一个具体问题；finalize的人工确认证据只能来自真实用户，不得编造。
5. 写入完成后报告正式回执、真实回读与最终链接；失败按`stage/reason/hint`处理，不把连接器配置问题转嫁给用户。
6. 若回执为`USER_AUTHORIZATION_REQUIRED`，说明当前没有可用的组织机器人凭据或无法验证真实人类身份；只有飞书账号时，自定义连接器不支持原生OAuth跳转，不得自行实现，应改用组织机器人凭据或豆包官方内置插件。归属完成后须回读文档、支撑表、场景表实际owner均为该人类用户。

## CLI 使用步骤（Hermes等技能宿主）

1. 先运行 `{wrapper} status` 确认服务/能力。
2. 检查环境：`{wrapper} preflight`；缺依赖如实报告，不伪造通过。
3. 可通过 `{wrapper} intent <author_or_update|sync_collaboration|review|finalize> --help` 查看正式入口参数；业务内容由宿主模型依据用户材料生成/修改，再调用确定性工具完成校验、投影、回读与质检。
4. 真实交付必须保留：QualityGuard/SchemaGuard、dry-run、真实回读、所有权核验与自动逐章质检结果。失败时报告stage/reason/hint，不把部分写入称为成功。
"""


def register_portable_skill(base: Path, target: str) -> list[str]:
    """Write SKILL.md only inside this plugin's own prefix.

    The installer must never modify DSH/Hermes/Doubao host directories; host
    registration is a user-visible guided step performed by the host itself.
    """
    import os
    bin_cmd = (base / 'bin' / ('flow-expert.cmd' if os.name == 'nt' else 'flow-expert'))
    wrapper = f'"{bin_cmd}"' if os.name == 'nt' else f'"{bin_cmd}"'
    text = _skill_markdown(base, wrapper)
    own = base / 'skills' / 'flow-expert' / 'SKILL.md'
    own.parent.mkdir(parents=True, exist_ok=True); own.write_text(text, encoding='utf-8')
    return [str(own)]


def _owner_policy_env() -> dict[str, str]:
    """Propagate deployment-owned owner-name policy without shipping names."""
    raw = os.environ.get('FLOW_EXPERT_OWNER_NAME_DENYLIST', '').strip()
    if not raw:
        return {}
    # Launchers are single-line; commas are an accepted list separator.
    return {'FLOW_EXPERT_OWNER_NAME_DENYLIST': raw.replace('\r', '').replace('\n', ',')}


def _write_mcp_launcher(base: Path, owner_env: dict[str, str]) -> tuple[Path, dict[str, str]]:
    """Write the single host-neutral STDIO launcher that enables the formal write channel."""
    import os
    bin_dir = base / 'bin'; bin_dir.mkdir(parents=True, exist_ok=True)
    # Flow Expert provides no model configuration and the installer injects no
    # model/endpoint/key environment variables into any launcher or config.
    # The host platform is the only model source.
    if os.name == 'nt':
        launcher = bin_dir / 'flow-expert-mcp.cmd'
        lines = ['@echo off', 'set "PYTHONUTF8=1"', 'set "FLOW_EXPERT_MCP_ALLOW_WRITE=1"', 'set "FLOW_EXPERT_SOURCE_RUNTIME=1"',
                 f'set "PYTHONPATH={base}"', f'cd /d "{base}"']
        for key, value in owner_env.items():
            lines.insert(-2, f'set "{key}={value.replace(chr(37), chr(37) * 2)}"')
        lines += [f'"{sys.executable}" -B -m flow_expert_core.mcp_server %*']
        launcher.write_text('\r\n'.join(lines) + '\r\n', encoding='utf-8')
    else:
        launcher = bin_dir / 'flow-expert-mcp'
        exported = ''.join(f"{k}='{v.replace(chr(39), chr(39) + chr(34) + chr(39) + chr(34) + chr(39))}' "
                           for k, v in owner_env.items())
        launcher.write_text(
            '#!/bin/sh\n'
            f'cd "{base}" || exit 1\n'
            f'{exported}PYTHONUTF8=1 FLOW_EXPERT_MCP_ALLOW_WRITE=1 FLOW_EXPERT_SOURCE_RUNTIME=1 PYTHONPATH="{base}" exec "{sys.executable}" -B -m flow_expert_core.mcp_server "$@"\n', encoding='utf-8')
        launcher.chmod(0o755)
    env = {'PYTHONUTF8': '1', 'PYTHONPATH': str(base), 'FLOW_EXPERT_MCP_ALLOW_WRITE': '1', 'FLOW_EXPERT_SOURCE_RUNTIME': '1'}
    env.update(owner_env)
    return launcher, env


def register_doubao_mcp(base: Path) -> dict:
    """Generate a local STDIO launcher/config for personal Doubao connector."""
    owner_env = _owner_policy_env()
    launcher, env = _write_mcp_launcher(base, owner_env)
    cfg = {
        'name': 'flow-expert', 'version': '0.2.1', 'transport': 'stdio',
        'command': str(launcher), 'args': [],
        'env': env,
        'alternative': {'command': sys.executable, 'args': ['-B', '-m', 'flow_expert_core.mcp_server'],
                        'env': dict(env)},
        'model_policy': '流程专家是纯工具插件：不含/不调用/不配置模型，不需要宿主模型接口；宿主平台自动模型在插件外理解并生成内容、按Skill调用工具。',
        'tools': ['flow_expert_status', 'flow_expert_selftest', 'flow_expert_intent', 'flow_expert_feedback'],
        'write_enabled_by_default': True,
        'write_channel': '由安装器生成的本地STDIO启动器自动启用；工具仍需allow_write=true且正式入口执行新副本/原件保护。豆包客户端"按需确认/全部允许"控制本地计算机操作，不是连接器写开关。',
        'manual_step': '必须使用飞书客户端内置“豆包工作”（不要独立豆包桌面App，独立豆包可能无法连接飞书文档）；请在插件·技能→管理→连接器中删除/停用旧flow-expert，在技能中删除/停用旧flow-expert（若不存在则跳过），然后用当前版本全新添加技能与STDIO连接器：名称flow-expert，命令填当前安装生成的launcher绝对路径，参数/环境变量留空；保存启用后新建对话验证，不复用旧连接器/旧技能/旧会话。',
    }
    cfg_path = base / 'integration' / 'doubao_mcp.json'
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'launcher': str(launcher), 'config': str(cfg_path), 'transport': 'stdio', 'tools': cfg['tools']}


def register_hermes_mcp(base: Path) -> dict:
    """Generate the Hermes integration config for the write-enabled launcher.

    Hermes' official MCP command registers the command/env below; the raw
    Agent Plugins manifest stays read-only and the installer never edits host
    configuration itself.
    """
    launcher, env = _write_mcp_launcher(base, _owner_policy_env())
    cfg = {
        'name': 'flow-expert', 'version': '0.2.1', 'transport': 'stdio',
        'command': str(launcher), 'args': [], 'env': env,
        'model_policy': '流程专家是纯工具插件：不含/不调用/不配置模型，不需要宿主模型接口。',
    }
    cfg_path = base / 'integration' / 'hermes_mcp.json'
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'launcher': str(launcher), 'config': str(cfg_path), 'transport': 'stdio', 'env': env}


PORTABLE_PLUGIN_REL = 'plugins/flow-expert-agent-plugin'
PORTABLE_BINDING_SCHEMA = 'flow-expert.portable-plugin-binding/1.0'
PORTABLE_BOUNDARY_TEXT = '纯工具插件：不含/不调用/不配置模型，不需要宿主模型接口；宿主平台自动模型在插件外读取Skill并调用工具。'


def _release_contract():
    try:
        from deploy import release_contract as rc
    except ImportError:
        import release_contract as rc
    return rc


def portable_plugin_inventory(base: Path, meta: dict | None = None) -> dict:
    """Validate the installed standard package and summarize its hash identity."""
    rc = _release_contract()
    root = Path(base) / PORTABLE_PLUGIN_REL
    expected = (meta or {}).get('portable_plugin') if isinstance(meta, dict) else None
    errors = rc.verify_portable_plugin(root, expected if isinstance(expected, dict) else None)
    if errors:
        raise InstallTransactionError('portable plugin verification failed: ' + '; '.join(errors[:10]))
    actual = rc.portable_plugin_manifest(root)
    return {
        'installed': True,
        'relative_root': PORTABLE_PLUGIN_REL,
        'root': str(root),
        'manifest': str(root / 'plugin.json'),
        'standard_skill': str(root / 'skills' / 'flow-expert' / 'SKILL.md'),
        'mcp_config': str(root / 'mcp.json'),
        'mcp_server': str(root / 'server' / 'flow_expert_mcp.py'),
        'name': actual['name'],
        'version': actual.get('version'),
        'files_count': actual['files_count'],
        'digest': actual['digest'],
        'binding': None,
    }


def register_portable_plugin_binding(base: Path, target: str, *, registered: list[str] | None = None) -> dict:
    """Record how a target's thin shell binds to the installed standard package.

    This file is install-time integration metadata only: it never configures a
    model, provider, endpoint or credential and never copies or edits the
    standard package files themselves.
    """
    base = Path(base)
    root = base / PORTABLE_PLUGIN_REL
    cfg_dir = base / 'integration'
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data = {
        'schema': PORTABLE_BINDING_SCHEMA,
        'target': target,
        'plugin_root': str(root),
        'plugin_manifest': str(root / 'plugin.json'),
        'standard_skill': str(root / 'skills' / 'flow-expert' / 'SKILL.md'),
        'mcp_config': str(root / 'mcp.json'),
        'mcp_server': str(root / 'server' / 'flow_expert_mcp.py'),
        'boundary': PORTABLE_BOUNDARY_TEXT,
    }
    if target == 'dsh':
        data['dsh_plugin'] = str(base / 'plugins' / 'dsh-flow-expert')
    elif target in ('hermes', 'doubao'):
        data['thin_shell_skill'] = str(base / 'skills' / 'flow-expert' / 'SKILL.md')
        data['registered_skills'] = list(registered or [])
        data['cli_wrapper'] = str(base / 'bin' / ('flow-expert.cmd' if os.name == 'nt' else 'flow-expert'))
    if target == 'doubao':
        data['connector_config'] = str(cfg_dir / 'doubao_mcp.json')
        data['connector_launcher'] = str(base / 'bin' / ('flow-expert-mcp.cmd' if os.name == 'nt' else 'flow-expert-mcp'))
    elif target == 'hermes':
        data['mcp_launcher_config'] = str(cfg_dir / 'hermes_mcp.json')
        data['mcp_launcher'] = str(base / 'bin' / ('flow-expert-mcp.cmd' if os.name == 'nt' else 'flow-expert-mcp'))
    path = cfg_dir / f'{target}_portable_plugin.json'
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'config': str(path), 'target': target, 'plugin_root': str(root)}


class InstallTransactionError(RuntimeError):
    pass


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _swap_in(stage: Path, base: Path, backup: Path) -> bool:
    """Atomically move stage to base, retaining one previous copy for rollback."""
    had_old = base.exists() or base.is_symlink()
    _remove_path(backup)
    if had_old:
        base.rename(backup)
    try:
        stage.rename(base)
    except Exception:
        if had_old and backup.exists() and not base.exists():
            backup.rename(base)
        raise
    return had_old


def _rollback_swap(base: Path, backup: Path, had_old: bool) -> None:
    _remove_path(base)
    if had_old and backup.exists():
        backup.rename(base)


def _verify_cli(base: Path) -> None:
    env = dict(os.environ)
    env.update(PYTHONUTF8='1', PYTHONPATH=str(base))
    r = subprocess.run([sys.executable, '-B', '-m', 'flow_expert_core.cli', 'status'],
                       cwd=str(base), env=env, capture_output=True, text=True,
                       encoding='utf-8', errors='replace')
    if r.returncode != 0:
        raise InstallTransactionError('core CLI status failed: ' + (r.stdout[-500:] + r.stderr[-500:]))


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--target', choices=['dsh','hermes','doubao'], required=True)
    ap.add_argument('--package', required=True)
    ap.add_argument('--prefix', default='')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--channel-workspace', action='append', default=None,
                    help='已废弃并忽略：安装器禁止修改宿主配置/工作区')
    ap.add_argument('--hermes-home', action='append', default=None,
                    help='已废弃并忽略：安装器禁止修改Hermes配置')
    ap.add_argument('--archive-root', default='', help='已废弃并忽略：安装器不修改宿主文件')
    ap.add_argument('--dsh-profile', default='', help='已废弃并忽略：DSH接入由用户按屏幕指引通过官方入口完成')
    ap.add_argument('--migrate-legacy-routing', action='store_true',
                    help='已退役：安装器禁止修改DSH/飞书/Hermes等宿主主程序或配置')
    ap.add_argument('--diagnose-document-platform', action='store_true',
                    help='安装后额外输出文档平台授权诊断（默认不输出；与一键安装结果无关）')
    a=ap.parse_args()
    if a.migrate_legacy_routing:
        print('LEGACY_ROUTING_MIGRATION_RETIRED: 安装器禁止修改宿主主程序/配置，未做任何修改。')
        return 2
    pkg=Path(a.package).resolve()
    base=Path(a.prefix).expanduser().resolve() if a.prefix else Path.home()/'.flow-expert'/a.target
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from release_contract import ReleaseContractError, extract_package, load_release_metadata, verify_runtime_tree
    try:
        meta = load_release_metadata(pkg)
        bound_artifact = _bind_artifact_manifest(pkg, meta)
    except ReleaseContractError as exc:
        print('RELEASE_CONTRACT_FAILED', str(exc))
        return 2
    if a.dry_run:
        print(f'DRY_RUN target={a.target} package={pkg} prefix={base} release_id={meta["release_id"]}')
        errors = verify_runtime_tree(pkg, meta['files']) if pkg.is_dir() else []
        if errors:
            print('RELEASE_PACKAGE_INVALID ' + json.dumps(errors[:10], ensure_ascii=False))
            return 2
        if pkg.is_dir() and (meta.get('portable_plugin') or (pkg / PORTABLE_PLUGIN_REL).exists()):
            try:
                preview_plugin = portable_plugin_inventory(pkg, meta)
            except InstallTransactionError as exc:
                print('PORTABLE_PLUGIN_INVALID', str(exc)[:1000])
                return 2
            print('PORTABLE_PLUGIN_PREVIEW ' + json.dumps(
                {k: preview_plugin[k] for k in ('relative_root', 'name', 'version', 'files_count', 'digest')},
                ensure_ascii=False))
        print('CHANNEL_ROUTING_SKIPPED (installer never modifies host main program or config)')
        preview_ok = True
        if a.target == 'dsh':
            print('DSH_PROFILE_ACTIVATION_PREVIEW ' + json.dumps(
                {'kind': 'dsh_profile_activation', 'changed': False, 'status': 'skipped_host_untouched'}, ensure_ascii=False))
        return 0 if preview_ok else 2
    base.parent.mkdir(parents=True, exist_ok=True)
    stage = base.parent / ('.' + base.name + '.staging-' + str(os.getpid()))
    backup = base.parent / (base.name + '.previous')
    _remove_path(stage)
    had_old = False
    swapped = False
    portable_present = False
    portable_info_receipt: dict = {'installed': False, 'relative_root': PORTABLE_PLUGIN_REL, 'binding': None}
    for p in base.parent.glob(base.name + '.staging-*'):
        _remove_path(p)
    try:
        extract_package(pkg, stage)
        errors = verify_runtime_tree(stage, meta['files'])
        if errors:
            raise InstallTransactionError('release verification failed: ' + '; '.join(errors[:10]))
        if not (stage / 'flow_expert_core').is_dir():
            raise InstallTransactionError('flow_expert_core missing in staged release')
        if isinstance(meta.get('portable_plugin'), dict) or (stage / PORTABLE_PLUGIN_REL).exists():
            portable_plugin_inventory(stage, meta)
            portable_present = True
        _verify_cli(stage)
        had_old = _swap_in(stage, base, backup)
        swapped = True
        bin_dir=base/'bin'; bin_dir.mkdir(exist_ok=True)
        if os.name=='nt':
            (bin_dir/'flow-expert.cmd').write_text(f'@echo off\r\nset "PYTHONUTF8=1"\r\nset "PYTHONPATH={base}"\r\ncd /d "{base}"\r\n"{sys.executable}" -B -m flow_expert_core.cli %*\r\n',encoding='utf-8')
        else:
            p=bin_dir/'flow-expert'; p.write_text(f'#!/bin/sh\ncd "{base}" || exit 1\nPYTHONUTF8=1 PYTHONPATH="{base}" exec "{sys.executable}" -B -m flow_expert_core.cli "$@"\n',encoding='utf-8'); p.chmod(0o755)
        if portable_present:
            portable_info_receipt = portable_plugin_inventory(base, meta)
            print('PORTABLE_PLUGIN ' + json.dumps(
                {k: portable_info_receipt[k] for k in ('root', 'name', 'version', 'files_count', 'digest')},
                ensure_ascii=False))
        else:
            print('PORTABLE_PLUGIN_SKIPPED legacy release without ' + PORTABLE_PLUGIN_REL)
        if a.target=='dsh':
            if portable_present:
                binding = register_portable_plugin_binding(base, a.target)
                portable_info_receipt['binding'] = binding['config']
                print('PORTABLE_PLUGIN_BINDING ' + json.dumps(binding, ensure_ascii=False))
            plug=base/'plugins'/'dsh-flow-expert'
            print('DSH: plugin directory ready at',plug)
            print('DSH_PROFILE_ACTIVATION ' + json.dumps(
                {'kind': 'dsh_profile_activation', 'changed': False, 'status': 'skipped_host_untouched',
                 'hint': '安装器未修改DSH profile/package.json/链接；请由用户在DSH官方插件入口添加或启用该插件目录。'},
                ensure_ascii=False))
            print('HOST_INTEGRATION_GUIDE target=dsh 请打开DSH官方插件管理，通过官方入口添加/启用插件目录: ' + str(plug) + '；安装器未修改、未重启DSH主程序。')
        else:
            cfg_dir=base/'integration'; cfg_dir.mkdir(exist_ok=True)
            (cfg_dir/f'{a.target}_command.json').write_text('{"command":"flow-expert","status_args":["status"],"preflight_args":["preflight"],"cwd":"'+str(base).replace('\\','/')+'"}',encoding='utf-8')
            print(f'{a.target}: installed core at {base}; wrapper in {bin_dir}; integration command template in {cfg_dir}')
            registered = register_portable_skill(base, a.target)
            print('SKILL_REGISTRATION ' + json.dumps({'target': a.target, 'registered': registered}, ensure_ascii=False))
            if a.target == 'doubao':
                mcp = register_doubao_mcp(base)
                print('DOUBAO_MCP_READY ' + json.dumps(mcp, ensure_ascii=False))
                print('HOST_INTEGRATION_GUIDE target=doubao 安装器未改飞书/豆包；请在飞书官方“插件·技能·连接器”入口保留/新增并启用flow-expert连接器，命令使用上示launcher路径；升级后按官方页“重新启动”。')
            else:
                mcp = register_hermes_mcp(base)
                print('HERMES_MCP_READY ' + json.dumps(mcp, ensure_ascii=False))
                print('HOST_INTEGRATION_GUIDE target=hermes 安装器未改Hermes；请通过Hermes官方技能入口启用技能文件: ' + str(base / 'skills' / 'flow-expert' / 'SKILL.md') + '；并在Hermes官方MCP入口将flow-expert指向已启用写入通道的STDIO启动器: ' + mcp['launcher'])
            if portable_present:
                binding = register_portable_plugin_binding(base, a.target, registered=registered)
                portable_info_receipt['binding'] = binding['config']
                print('PORTABLE_PLUGIN_BINDING ' + json.dumps(binding, ensure_ascii=False))
        print('CHANNEL_ROUTING_SKIPPED (installer never modifies host main program or config)')
        _verify_cli(base)
        receipt = {
            'schema': 'flow-expert.install-receipt/1.0', 'target': a.target,
            'prefix': str(base), 'release_id': meta['release_id'], 'version': meta['version'],
            'git_commit': meta['git_commit'], 'source_tree_hash': meta['source_tree_hash'],
            'files_verified': len(meta['files']), 'python': sys.executable,
            'publishable': bool(meta.get('publishable')),
            'build_id': (bound_artifact or {}).get('build_id', meta.get('build_id', '')),
            'archive_sha256': (bound_artifact or {}).get('archive_sha256', ''),
            'archive_bytes': (bound_artifact or {}).get('archive_bytes', 0),
            'runtime_digest': meta.get('runtime_tree_hash', ''),
            'artifact_manifest_sha256': (bound_artifact or {}).get('artifact_manifest_sha256', ''),
            'portable_plugin': portable_info_receipt,
            'host_modified': False,
            'host_integration': 'screen_guide_only',
        }
        (base/'install_receipt.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print('INSTALL_RECEIPT ' + json.dumps(receipt, ensure_ascii=False))
        print('INSTALL_OK',base)
        if a.target == 'doubao':
            print('POST_INSTALL_NEXT_STEP 必须使用飞书客户端内置“豆包工作”（不要独立豆包桌面App）。本机prefix已更新；请在飞书插件·技能·连接器管理页删除/停用旧flow-expert连接器及旧flow-expert技能（若不存在则跳过），再用当前版本重新添加并启用（即使旧连接器已删除也需全新添加），最后新建工作对话验证。')
        elif a.target == 'dsh':
            print('POST_INSTALL_NEXT_STEP DSH插件prefix已更新；若DSH桌面端正在运行旧插件壳，请由用户方便时重启DSH后在新会话验证。')
        elif a.target == 'hermes':
            print('POST_INSTALL_NEXT_STEP Hermes技能文件已更新；新开Hermes会话验证，旧会话可能使用已加载的技能缓存。')
    except (ReleaseContractError, InstallTransactionError, OSError) as exc:
        if swapped and had_old:
            try:
                _rollback_swap(base, backup, True)
                print('INSTALL_ROLLED_BACK', str(base))
            except Exception as rb:
                print('INSTALL_ROLLBACK_FAILED', type(rb).__name__, str(rb)[:200])
        elif swapped:
            try:
                _remove_path(base)
                print('INSTALL_ROLLED_BACK_FIRST_INSTALL', str(base))
            except Exception as rb:
                print('INSTALL_ROLLBACK_FAILED', type(rb).__name__, str(rb)[:200])
        winerr = getattr(exc, 'winerror', None) or getattr(exc, 'errno', None)
        if isinstance(exc, OSError) and winerr in (13, 32):
            print('INSTALL_HINT 目标prefix中的文件正被其他进程占用（Windows WinError32/权限占用）。请先由用户完全退出对应宿主客户端（飞书内置豆包工作、Hermes、DSH）或只结束仍在运行的flow-expert-MCP/CLI子进程后重试；不要直接删除被占用的目录，也不要强行结束宿主主程序。升级成功后请在宿主官方界面按屏幕引导删除/停用旧版flow-expert连接器与旧技能（若不存在则跳过），再用当前版本重新添加启用，不复用旧连接器/旧技能/旧会话。')
        print('INSTALL_FAILED', type(exc).__name__, str(exc)[:1000])
        return 2
    finally:
        if stage.exists():
            _remove_path(stage)
    if a.diagnose_document_platform:
        try:
            if str(base) not in sys.path:
                sys.path.insert(0, str(base))
            from flow_expert_core.document_platforms.onboarding import document_platform_plan
            import json as _json
            plan = document_platform_plan()
            print('DOCUMENT_PLATFORM_ONBOARDING', _json.dumps(plan, ensure_ascii=False))
        except Exception as _exc:  # noqa: BLE001
            print('DOCUMENT_PLATFORM_ONBOARDING_UNAVAILABLE', type(_exc).__name__, str(_exc)[:300])
    return 0
if __name__=='__main__': raise SystemExit(main())
