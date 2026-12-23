# Flow Expert formal entry (`@local/dsh-flow-expert`)

纯工具插件：注册正式业务工具，薄封装 `python -m flow_expert_core.cli intent <intent> --request-json ...`，由宿主平台的主模型按用户意图调用。插件**不配置、不调用、不代理任何模型**，不探测宿主模型、不读取模型配置/密钥/环境变量、不接受模型回调或模型端口。

能力口径唯一事实源：`flow_expert_core/surface_contract.json`（MCP、DSH 插件、可移植 SKILL 与安装版 SKILL 共用；`tests/flow_expert_core/test_surface_contract_sync.py` 做漂移与必红变异校验）。

| 工具 | 说明 |
|---|---|
| `flow_expert_author_or_update` | 加载调用方直接提供的 FlowModel（`model_path` 文件或 `model_content` 内容） → QualityGuard → projector/schema guard → dry-run 或（显式 `allow_write` + 新副本 config）写 support/scene/doc 四表 |
| `flow_expert_sync_collaboration` | 抓取线上快照并与本地基线/意图提示比对；无变化返回独立 no-op 回执；hint 冲突返回 HINT_CONFLICT；显式 `allow_write=true` 时真实回写测试副本（ChangeSet→FlowModel/投影→SchemaGuard→写入回读→ChangeLog/回滚/回放/并发保护/幂等） |
| `flow_expert_review` | 默认 `read_only` 复用既有逐章质检证据、实时只读回读评论区并校验回复（确定性，不调用模型、不写评论）；`write` 模式需要模型生成逐章评价，纯工具插件不调用模型，返回结构化不可用 `MODEL_GENERATION_NOT_SUPPORTED` 且零写入；真实消息送达由 delivery 模块提供 `message_id` 回读 |
| `flow_expert_finalize` | 人工确认闸（用户/业务负责人）；无确认/AI 自确认 blocked 零写入；合法确认且证据齐全时真实 resolve active 评论→不可变 FinalSnapshot→仅快照入库知识库→冻结，幂等重放 |
| `flow_expert_feedback` | 产品问题收集/登记/查询/同步（仅问题台账或指定问题文档，不触碰流程成品） |

## 三阶段人机协同（纯工具，仅经 `flow_expert_author_or_update` 的 request 字段）

不新增工具。宿主模型（插件外）负责生成/修改业务内容，插件只做确定性校验、规范化投影、状态落盘、确认闸与质检事实输出。请求字段：

| 字段 | 说明 |
|---|---|
| `request.stage` | `1` / `2` / `3`（也接受 `stage1`/`stage2`/`stage3`）。声明后进入三阶段路径；缺失/非法结构化失败 |
| `request.action` | `submit`（默认，提交本阶段调用方内容）或 `confirm`（记录当前阶段真实用户确认） |
| `request.workflow_id` | 流程标识（缺省用 `process_code`）；三阶段状态落盘于 `state_dir/collaboration` |
| `request.testbed_config` | 同一新副本 config（含 `doc.token`、`template_hash_before/template_hash_after`、`copy_proof` 或新副本证明）；也可用 `online_document` 显式绑定。每阶段绑定必须与阶段1一致 |
| `request.content` / `model_content` | 阶段1：四部分初稿（`business_definition`、`scenario_list`、`activity_descriptions`、`flowchart`；不提供非空支撑内容，支撑由工具以空白结构化模板挂载）；阶段2：非支撑补全（`roles`、`kcps`、`ppis`、`metrics` 可省由完整 PPI 投影）及写入流程支撑工作簿的BI/L6/业务规则支撑模型内容（`l6_tasks`、`business_rules`、`bi_items`，含文件说明/格式化）、可选更新 `flowchart.flow_nodes/flow_edges`；阶段3可放 `support_files` 或单独传 `request.support_files` |
| `request.support_files` | 阶段3调用方提供的流程支撑文件内容（非空、非占位）；缺失/空壳结构化失败；当前代码只做非空/占位检查与不透明归档（保存内容哈希并原样落盘状态），不做支撑文件结构校验 |
| `request.confirmation` 或 `confirm_by`/`confirm_evidence`/`confirm_role` | 阶段确认/最终封板证据；确认人须为真实用户/业务负责人（`user` 或 `business_owner`），缺证据/无效角色/AI/助手/流程专家/自动确认一律拒绝，零写入 |

流程与闸门（同一套最终规则，只按阶段对象范围检查）：

1. **阶段1**：`stage=1` + 四部分初稿（只写当前流程的业务定义/范围、L5活动含责任角色列、场景清单含场景责任角色与活动列、真实流程图、3.1/7.1当前副本链接；挂载空白结构化支撑，不提供非空支撑内容，不保留旧模板业务内容或旧支撑数据）→ 结构完整性 + 最终规则范围检查（`R-COLLAB-004/005/007`、`R-CONTENT-006`、`R-SCENE-002/003`、`R-FLOW-009` 等；依赖未生成对象的规则标 `deferred`，`deferred_as_pass=false`、`final_quality_pass=false`，绝不记为 PASS）→ 返回 `status=awaiting_user_confirmation`。未确认直接 `stage=2` 返回结构化 `blocked`（`STAGE_CONFIRMATION_REQUIRED`），零阶段2写入/零在线写入。
2. **确认**：`stage=1` + `action=confirm` + 人工确认字段（或在下一阶段请求内联 `confirmation`）；确认绑定阶段、版本与内容哈希。AI 自确认/无效证据拒绝。
3. **阶段2**：`stage=2` + 非支撑补全及支撑工作簿的BI/L6/业务规则与文件说明写入/格式化（角色/KCP/KPI、刷新场景角色、重出图替换）→ 最终规则范围内检查（除模板 DV 类 `R-TPL-005` 可标 deferred 外全部 active；deferred 仍不算 PASS）→ `awaiting_user_confirmation`；未确认 `stage=3` 返回结构化 `blocked`，零阶段3写入。
4. **阶段3**：`stage=3` + `support_files`（非空/非占位；可选 `model_content` 最终 FlowModel，否则由已确认阶段2记录确定性装配；工具只做非空/占位检查与不透明归档，不做支撑文件结构校验）→ **最终全量 QualityGuard**，active 违规必须为 `0` 且 `deferred_count` 必须为 `0`，最终阶段携带 `deferred`/`deferred_rules`/`scope_not_generated` 直接 `FINAL_STAGE_DEFERRED_NOT_ALLOWED` → `awaiting_user_confirmation`。
5. **封板**：仅真实用户/业务负责人通过 `flow_expert_finalize` 提供有效 `confirm_by`/`confirm_role`/`confirm_evidence`，且封板前重跑最终全量质检 0 违规、无 deferred、记录哈希与最终模型一致时才执行；AI 自确认、无效证据、未完成阶段3一律 `blocked` 零在线写入；合法确认重放幂等（`already_finalized`，零写入）。

边界：三阶段 `submit` 可做范围校验/规范化投影/确认闸/状态落盘；`mode=apply` 且 `allow_write=true` 时绑定已证明独立新副本执行在线写入并读回：阶段1只写当前流程的四部分初稿及其业务定义/范围、L5活动（含责任角色列）、场景清单（含场景责任角色与活动列）、真实流程图，并把3.1/7.1引用链接重绑到当前副本；同时挂载空白结构化支撑（独立支撑工作簿保留页签/标题/表头/格式，数据区为空，不提供非空支撑内容；不保留旧模板业务内容或旧支撑数据）。阶段2仅在阶段1经真实用户/业务负责人确认后写非支撑内容（角色/KCP/KPI并刷新场景角色、重出图替换），并写支撑工作簿的BI/L6/业务规则及文件说明/格式化；保留阶段1已写的当前流程内容；失败结构化返回且不保存成功状态，未确认/只读/旧副本/跨副本拒绝零写入。流程图门禁 fail-closed：所有正式 `apply` 在任何在线写入前经既有自研流程图插件/`DiagramPort` 使用引擎当前完整规则集（base A01–A53 加 Round17 A54–A63）真实生成、审图通过并嵌入回读，未通过即零在线写入。阶段3要求调用方提供非空、非占位support_files；工具只做非空/占位检查与不透明归档，不做支撑文件结构校验；最终全量质检active违规0且deferred_count为0才可等待真实确认封板；finalize仅在真实用户/业务负责人提供有效确认证据时执行，AI不得自确认。纯工具：插件始终不调用模型；`review` 写模式固定返回 `MODEL_GENERATION_NOT_SUPPORTED` 且零写入；任何路径不接受/不写入模型配置。

## 纯工具边界

- 流程专家插件**不含任何模型能力**：没有模型选择、端点、API Key、模型环境变量、模型回调、模型端口或宿主模型桥；插件内零模型调用。
- 插件是纯工具：不需要宿主向插件暴露模型接口，不要求用户配置模型，也不读取/保存宿主模型凭据。
- 宿主模型在插件外理解用户意图、生成业务内容并调用这些工具；工具只接收已完成的 FlowModel/内容或结构化操作请求，执行规范校验、模板投影、在线写入/回读与确定性规则质检。
- 需要模型生成的能力（如 `flow_expert_review` 写模式的逐章评价）明确返回结构化不可用 `MODEL_GENERATION_NOT_SUPPORTED`，不伪造模型内容或评论，也不存在任何隐式模型调用；不注册模型自动生成工具。
- 请求体（含 `request` 嵌套对象）中若出现 `model`、`model_endpoint`、`model_api_key`、`review_endpoint`、`review_model`、`review_api_key` 等模型配置字段会被硬拒（`MODEL_CONFIG_FIELD_REJECTED`），零启动、零效果。
- 校验/投影/写入/回滚/协同刷新/封板/反馈/只读审视等确定性工具正常可用。

## 边界

- 默认只读/dry-run；`allow_write` 默认 `false`，不会因为模型自然语言声称“已确认”而启用。
- 工具调用不会自动发送飞书/企微用户消息；只有显式调用产品 delivery 模块且平台返回真实 `message_id` 时才视为已送达，否则 `delivered=false`。
- 不绕过入口直接调用飞书写接口；旧 `flow_mvp_*` 工具保留但仅诊断，不能作为正式 PoC 通过证据。
- 限制：`author_or_update` 仍需调用方提供已验证的新副本 config（新建文件夹/复制/图示嵌入由产品适配器与图服务提供）；真实在线样式的列宽/行高无 GET，使用模板基线+写入证据+人工 UAT 目视；评论平台无删除 API，替换采用新建+resolve 旧。
- 输出中的凭据与 doc/support/scene token 已脱敏；真实凭据仅从环境变量或显式 env 文件读取。

手工验证：`python -m flow_expert_core.cli selftest`；各意图 CLI 示例见仓库 `research/dev_round6/cli_report.md`。
