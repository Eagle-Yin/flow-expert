"""Deployment-time document-platform onboarding diagnosis.

Never prints secrets or raw open_ids. Separates two user situations:
* organization bot/app credentials available;
* only a personal Feishu account is available.
"""
from __future__ import annotations
import os
from pathlib import Path
from typing import Any, Mapping

from ..feishu_online import load_env_file
from . import default_credentials_file, get_document_platform


def _default_env(env_file: str | Path | None = None) -> Path | None:
    return default_credentials_file(env_file=env_file)


def document_platform_plan(*, env_file: str | Path | None = None,
                           store_path: str | Path | None = None,
                           adapter: Any = None,
                           env: Mapping[str, str] | None = None) -> dict[str, Any]:
    ef = _default_env(env_file)
    vals = load_env_file(ef) if ef and ef.is_file() else {}
    if env:
        vals = {**vals, **dict(env)}
    has_bot_credentials = bool(str(vals.get("FEISHU_APP_ID") or "").strip()
                               and str(vals.get("FEISHU_APP_SECRET") or "").strip())
    # A confidential app OAuth session alone is not a bot credential. For a
    # personal user without any Feishu app, distribution requires a public
    # OAuth client/broker approved by Feishu or a published app installed by
    # their organization. This repository ships no shared App Secret.
    public_client = bool(str(vals.get("FLOW_EXPERT_FEISHU_PUBLIC_CLIENT_ID") or "").strip())
    platform = get_document_platform("feishu", env_file=ef, store_path=store_path, env=env)
    oauth = platform.authorization_status()
    human_verified = False
    human_source = "not_checked"
    if adapter is not None:
        try:
            uid, human_source = platform.resolve_current_user(adapter)
            human_verified = bool(uid)
        except Exception:  # noqa: BLE001
            human_source = "verification_failed"
    if has_bot_credentials:
        recommended = "organization_bot"
        ready = human_verified
        user_action = ("无需额外授权：已通过机器人真实人类消息验证当前用户" if ready else
                       "请由管理员确认飞书应用已启用文档/云盘/表格权限，并让当前用户在机器人会话发送一条消息以验证身份")
        detail = "已有飞书应用凭据；产品创建文档后自动把文档、支撑表、场景表所有者转给真实用户并回读。"
    elif oauth.get("authorized"):
        recommended = "personal_account_oauth"
        ready = False
        user_action = "用户OAuth登录已存在，但当前版本仍需接入user_access_token文档适配器后才能代表个人直接写入"
        detail = "已有用户授权会话，不应退回机器人身份；个人账号运行时适配器尚待完成。"
    else:
        recommended = "personal_user_oauth_required"
        ready = False
        user_action = "无飞书机器人也可使用：首次由流程专家授权助手打开飞书官方OAuth页，用飞书App账号同意一次；不要建立机器人，也不要自行实现豆包连接器OAuth弹窗。"
        detail = "个人用户目标路径：产品托管飞书OAuth应用/Broker + user token运行时。当前尚未交付，故ready=false；官方确认豆包自定义STDIO连接器没有原生OAuth弹窗。"
    return {
        "schema": "flow-expert.document-platform-onboarding/1.0", "provider": "feishu",
        "permission_request_upfront": True,
        "required_permissions": [
            {"scope": "docx:document", "purpose": "创建并管理流程文档及表格附件", "required": True},
            {"scope": "drive:drive", "purpose": "在云盘指定目录创建独立副本并核验所有权", "required": True},
            {"scope": "sheets:spreadsheet", "purpose": "创建或更新流程支撑表、场景清单", "required": True},
            {"scope": "offline_access", "purpose": "授权到期后自动续期，避免反复要求用户登录", "required": True},
        ],
        "permission_scope_note": "仅在首次使用个人用户OAuth模式时申请；不申请通讯录、消息发送、审批等无关权限。",
        "bot_credentials_present": has_bot_credentials,
        "oauth_session_authorized": bool(oauth.get("authorized")),
        "public_oauth_client_configured": public_client,
        "human_identity_verified": human_verified, "human_identity_source": human_source,
        "recommended_mode": recommended, "ready": ready,
        "user_action": user_action, "detail": detail,
        "personal_account_mode_runtime_ready": False,
        "future_providers": ["tencent-docs (planned, not implemented)"],
    }
