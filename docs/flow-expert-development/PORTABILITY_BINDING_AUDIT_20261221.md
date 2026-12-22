# 流程专家：跨平台与去硬编码审计（2026-12-21）

## 范围

扫描 `flow_expert_core/`、`plugins/dsh-flow-expert/`、`deploy/`、
`tools/release/` 运行时代码与配置，关键词覆盖个人绝对路径、具体模型/厂商/
固定端口、具体业务流程名词、OS平台特判。该审计针对产品路径；历史研究目录、
归档、旧候选包、测试夹具不混入产品结论。

## 结果分类

| 类别 | 审计结果 | 处理 |
|---|---|---|
| 个人绝对路径 | 运行时代码命中0 | 模板标准清单中的`C:/Users/<user>/...`已改为包内相对`flow_expert_core/assets/templates/...` |
| 固定厂商/模型/端口 | 正式入口使用`runtime_config`/`OpenAICompatibleGateway`；生产`gateways.py`不再含本地模型默认值或兼容类 | 清除正式入口、CLI帮助、审视与文档中的qwen4/8010文案；生产`Qwen4Gateway`、`DEFAULT_QWEN4_*`及顶层导出已删除；历史脚本响应测试改用仅存在于tests的显式FixtureGateway |
| 具体业务流程硬绑定 | 运行代码无`员工调动/费用报销/报销人/财务审核/部门领导审核`等分支；仅配置驱动示例`policies/organizations/finance_sod_example.json`含财务岗位示例 | 示例为可选组织策略数据，不是代码条件；通用编译器/布局/审计不读取流程专名 |
| 平台特判 | `os.name=='nt'`/`sys.platform=='darwin'`仅出现在wrapper路径、目录链接、DPAPI/Keychain等必要系统适配 | 保留；非平台分支的业务代码不按OS改变规则 |

## 本轮根除修复

1. **模型配置不再只靠环境变量**：持久化非密钥endpoint/model到
   `~/.flow-expert/config.json`，密钥由OS安全存储保护（Windows DPAPI、
   macOS Keychain、Linux secret-tool可选）。readiness、gateway默认值、
   自动质量审视统一读取；env优先，review回退model。
2. **标准模板去个人路径**：两份当前PoC模板进入
   `flow_expert_core/assets/templates/`，`standard_manifest.json`相对路径，
   baseline manifest哈希同步；运行包自包含并可验证。
3. **正式入口旧模型文案清理**：`review.py`、`cli.py`、`entry_service.py`
   的提示/文档改为“配置模型”；不改变错误码、JSON结构或质量判据。
4. **用户可见部署文档**：新增`RUNTIME_MODEL_CONFIG.md`，说明通用配置、
   安全存储、三平台安装/预检、豆包首次官方UI连接器步骤。

## 测试证据

- 审视/网关/CLI兼容回归117项全部通过：
  `research/round21/r311_portability_cleanup_regression.log`。
- `runtime_config`独立3项与OS DPAPI密文不含明文测试通过：
  `research/round21/r298_runtime_config_tests.log`。
- platform-install统一runner 21/21通过：
  `run_id=20261221T191459-round632-runtime-config`。
- Windows真机三平台安装、无env预检6/6，Hermes真实对话、豆包App自然语言
  调用、DSH原生工具validate_only见测试记录与证据文件。

## 兼容边界收敛结果

生产`flow_expert_core/gateways.py`已删除`Qwen4Gateway`、
`DEFAULT_QWEN4_ENDPOINT/MODEL`，`flow_expert_core/__init__.py`不再导出。
历史脚本响应测试的fixture endpoint/model只存在于
`tests/flow_expert_core/_gateway_fixture.py`，不进入统一发行包。
111项历史/运行回归通过（`r317_remove_qwen_gateway_regression.log`），
证明清理不破坏显式配置路径。

剩余字符串命中仅属历史/可选边界：`architecture_audit.py`旧证据字段
`qwen4_called`与`e2e_service.py`对旧回执的兼容识别、可选
`fallback_gateway.py`策略对冒充本地模型的拒绝校验，以及测试fixture。
DSH任务SOP插件的本地模型分工提示属宿主任务调度插件，不在流程专家
模型网关或发行运行包中，不计入本产品默认绑定。

## 未完成的外部验证

macOS Keychain/shell wrapper/三平台mac版仍需Mac真机验收；许可证与最终
GitHub发布需用户确认。本轮不将Windows真机结论外推到Mac。
