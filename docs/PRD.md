# 流程专家 · 产品需求文档（PRD）

> 需求来源与追溯见 [REQUIREMENTS.md](REQUIREMENTS.md)；测什么怎么判见 [QA.md](QA.md)。
> 本文只写**产品是什么、由什么构成、遵守哪些不变量**。

| 项 | 值 |
|---|---|
| 产品 | 流程专家（process-expert），MCP 服务 + 技能包（标准 Agent Plugins 包：plugin.json + skills/ + mcp.json）|
| 版本 | 见 [CHANGELOG.md](../CHANGELOG.md) 顶部；引擎版本见 `packaging/engine.lock` |
| 一句话 | 面向企业流程的三项能力：**诊断、编写、审视**。只讲证据、不给空话 |
| 不绑定 | 不绑定任何具体流程，不绑定任何宿主平台 |

## 1. 产品定位与边界

### 1.1 它是什么

交付「**任何一条没见过的流程都能一次跑通**」的能力，不是某一条流程的成品。由此三条硬边界：

1. **引擎只认模型**：引擎不从代码里猜流程结构，结构与列数全部来自数据模型。
2. **业务词只进数据**：引擎、判据、技能正文出现业务词即判红（`scripts/lexicon.py` 是唯一词表）。
3. **结论只讲机制**：不把某条流程的数字与增量当成产品能力。

### 1.2 它不是什么

- 不是流程模板库（不内置任何流程内容）
- 不是聊天里的排版工具（成品是在线文档，不在对话里贴全文）
- 不是通用文档生成器（只产出流程文件这一种交付形态）

### 1.3 交付形态

| 项 | 规定 |
|---|---|
| 唯一交付物 | **在线文档**（1 篇流程文件 + 若干在线表） |
| 离线文档 | **不提供**（2026-12-15 用户指令删除本地文件后端，硬闸不可恢复） |
| 更新方式 | 同一篇文档就地更新，URL 与 owner 不变 |
| 版本登记 | 只在支撑文件「文件说明」页签与注册表 |

## 2. 产品结构

```
flow-expert/
├── common/                 跨平台通用核心（零宿主依赖）
│   ├── mcp-server/         17 个 MCP 工具（唯一执行面）
│   ├── app/                生成器、判据、模板、资产
│   │   ├── scripts/        出稿/校验/同步/沙箱/错题集脚本
│   │   └── assets/         模板与固定资产
│   └── skill/              技能包（模型照着做的说明书）
├── adapters/               宿主平台适配（平台私有只在这里）
│   ├── delivery/           交付后端（仅在线文档一种）
│   └── assembly/           装配与校验
├── emitters/               标准发射物生成
├── packaging/              打包、同步、锁、工具清单
├── tests/                  六套验收（package/real_world/tools_all/feishu_doc/reply_render/clean_clone）
└── docs/                   本文档体系
```

依赖方向：`common/` **不得**依赖 `adapters/`；`adapters/` 可以依赖 `common/`。反了即判红（P-5）。

### 2.1 架构决策（2026-12-16，P2 评估 → [20261216-P2-架构评估.md](20261216-P2-架构评估.md)）

**保留 MCP；把「入口」收敛为 1 个**（病根不是协议，是入口太胖 —— 17 工具 + 6 步 + 14 references + 9400 字 SKILL，
12-16 实测 244 次调用里只 8 次走 MCP，doc_build/doc_publish 0 次，模型自建隔离区造离线稿）。

| 层 | 决策 |
|---|---|
| 协议 | **保留 MCP（stdio 标准）**；不为上商店改远程（中期再说）；不做宿主专用插件 |
| 入口 | **`deliver(flow="")`：唯一主入口**——一次调用 = `prepare_status → doc_validate → figure_status → doc_publish`（它自带「无 docx 则现场出稿 + 在线发布 + 拼四段 reply_md」）→ 返回 `{ok,url,reply_md,stage,hint,steps}` |
| SKILL | 主流程只讲「`prepare_status()`（有 blocker 就报）→ `deliver()` → 把 `reply_md` 原文发出」；17 个细粒度工具**只在排障/诊断/审视时用**，不复述在主流程；目标 SKILL 字数 ~1/3 |
| 工具面 | V1：17 + `deliver` = **18 个**；V2（可选）：`FLOW_EXPERT_TOOLSET=core` 只下发 3 个（deliver/prepare_status/capabilities） |
| 分发 | 标准 **Agent Plugins** 包（plugin.json + skills/ + mcp.json）；DSH 走 mcp-manager **server row**；平台差异只在 `packaging/platform_map.py`（canonical mcpServers → 各平台） |
| 不做 | 远程 HTTPS 化；DSH 专用 Cordis 插件；为单次需求改结构常量 |

## 3. 能力：1 个交付入口 + 17 个细粒度 MCP 工具

工具是**唯一执行面**。模型不许绕过工具自己写脚本调函数。
**主流程只调 `deliver`（唯一主入口）；其余 17 个工具只在排障/诊断/审视时用（详见 §2.1）。**

| 组 | 工具 | 职责 |
|---|---|---|
| **入口** | **`deliver`** | **唯一主入口**：prepare_status→doc_validate→figure_status→doc_publish（含出稿+在线发布+拼四段回复）→ `{ok,url,reply_md,stage,hint,steps}` |
| 元 | `capabilities` | 工具面指纹、版本、后端、库路径 |
| 数据 | `doc_validate` | 四张内容表的表头与跨表勾连校验 |
| 出稿 | `doc_build` | 按七段结构生成 docx |
| 交付 | `doc_publish` | 发布到在线文档 + 程序化拼装交付回复 |
| 图 | `figure_build` / `figure_audit` / `figure_status` | 泳道图生成、图形判据、规范图就位状态 |
| 链接 | `link_check` / `link_render` | 表格版本漂移校验、引用段落渲染 |
| 回复 | `reply_render` / `set_reply_note` | 四段回复渲染、完成/待澄清内容登记 |
| 知识库 | `list_process_docs` / `read_process_doc` / `search_process_docs` / `write_process_doc` / `save_review_report` | 流程库读写与审视报告 |
| 前置 | `prepare_status` | 出稿前自检：卡在哪一步、下一步做什么 |

## 4. 流程文件正文结构（七段）

| 段 | 章节 | 说明 |
|---|---|---|
| 1 | 业务定义与适用范围 | 本流程是什么、边界在哪 |
| 2 | 关键风险控制点（KCP） | 4 列表格：活动编号/活动名称/控制要求/配套PPI |
| 3 | 业务流程设计 | 3.1 场景清单引用（仅短链接）+ 3.2 泳道图 |
| 4 | 流程角色职责 | 5 列表格 |
| 5 | L5活动说明 | 6 列表格 |
| 6 | 流程绩效指标 | 14 列表格 |
| 7 | 流程支撑文件 | 7.1 支撑文件引用（仅短链接） |

**引用段只给无序列 + 短链接**，不写概述句，不设附录章节（2026-12-14 用户要求）。

## 5. 不变量（违反即判红）

| # | 不变量 | 判据 |
|---|---|---|
| 1 | 引擎与技能正文零业务词 | `positioning_check` |
| 2 | `common/` 零宿主平台私有词 | P-5 |
| 3 | 同一件事只有一处事实源 | `docs/固化机制.md` 六条硬约束 |
| 4 | 判据条数以运行时实测为准，不写死 | S8 / AC 分母 |
| 5 | 失败必须给 `stage` / `reason` / `hint` | P-28 |
| 6 | 定稿留痕缺失不得出稿（防自欺卡点） | `spec_check` 第 19 条 |
| 7 | 交付回复四段、禁表格、主题与标题加粗 | P-57 / P-58 / P-59 |
| 8 | 只保留在线文档交付 | P-18 |
| 9 | 开发 ≠ 部署，物理分离 | P-10 / P-50 |

## 6. 验收标准映射

| AC | 内容 | 落点 |
|---|---|---|
| AC-D01~D08 | 交付形态与回复模板 | P-18 / P-57 / P-58 / P-59 |
| AC-D09~D10 | 默认给用户编辑权限；交付必须走产品工具链 | 实测核查 / 在线文档 owner |
| AC-D11 | **一条入口**：`deliver()` 一次调用走完整条交付链并返回 url + reply_md | tools_all `deliver` 用例 + 飞书实测调用序列 |
| AC-F01 | 引用段只给短链接 | P-33 / P-56 |
| AC-F02~F12 | 支撑文件格式 | 见 QA.md 矩阵（本轮补） |
| AC-C01~C03 | 内容编写规范 | 见 QA.md 矩阵（本轮补） |
| AC-E01~E03 | 流程图能力定位 | 见 QA.md 矩阵（本轮补） |
| AC-P01~P02 | 跨平台 | P-5 / P-10 |
| AC-Q01~Q03 | 问题清单与经验复用 | 见 QA.md 矩阵（本轮补） |
| AC-G01~G02 | 固化机制与 SOP 版本 | P-60（本轮补）/ SOP CHANGELOG |

## 7. 版本与兼容

- **产品版本**按语义化：修口径 → 次位 +1；加能力 → 次位 +1；重构 → 主位 +1。
- **引擎版本**单独记在 `packaging/engine.lock`，与产品版本不同步。
- **技能版本**在 `common/skill/process-expert/SKILL.md`（若设 `version`），与 CHANGELOG 同值。
- 任何改动必须：改源 → `sync_from_source.py` → 跑六套 → 全绿才定版。

## 8. 已知限制

| # | 限制 | 说明 |
|---|---|---|
| 1 | 单流程工作区 | 资产模板是某一条流程的具体内容；换流程要换模板与数据 |
| 2 | 流程图暂与主体同仓 | 功能独立、物理在位；未来可拆独立仓库（REQ-E02） |
| 3 | 无多租户 | 个人/企业模板与数据隔离为架构预留，未实现 |

## 9. 版本

| 版本 | 日期 | 变更 |
|---|---|---|
| 1.0.0 | 2026-12-15 | 首次建立 |
| 1.0.1 | 2026-12-16 | P2：新增 §2.1 架构决策（单一交付入口 deliver）；§3 改为「1 个交付入口 + 17 个细粒度工具」；AC-D11 |
