# -*- coding: utf-8 -*-
"""宿主平台 + 交付后端 两个维度的适配层。

delivery/  交付后端（「发到哪」）：localfs（默认）/ feishu（可选在线文档）。
doubao/    宿主平台适配（「装到哪」）：纯配置（manifest.yaml/mcp.json/skills），无代码。
workbuddy/ 预留占位（后续接入），暂不实现。

平台私有逻辑只许出现在本目录及 deploy/；common/ 核心零平台私有词（P-5 自检项）。
"""
