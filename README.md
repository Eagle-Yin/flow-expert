# 流程专家（Flow Expert）· 流程文件编写 / 协同刷新 / 逐章质检

**当前版本：v0.2.1-r9-fix1（2026-12-21）**  
面向个人本地部署的 **DeepSeek Harness（DSH）**、**Hermes**，并暂时仅向 **豆包工作 APP** 提供。

流程专家读取你提供的制度、初稿流程文件与修改意见，生成可追溯的流程文件、流程支撑表（BI/L6/业务规则/指标等）与流程场景清单；默认以**用户提供文件及初稿流程文件为第一优先依据**。支持 dry-run、在线协同、逐章质检评论、文档所有权回读与显式人工封板。

## 一键部署（复制这一行给智能体）

默认目标 DSH：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/Eagle-Yin/flow-expert/main/install.ps1?v=0.2.1-20261221-r9-fix1 | iex"
```

目标 Hermes（暂时更换环境变量即可，无需改脚本）：

```powershell
$env:FLOW_EXPERT_TARGET='hermes'; powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/Eagle-Yin/flow-expert/main/install.ps1?v=0.2.1-20261221-r9-fix1 | iex"
```

目标豆包工作 APP（当前仅支持工作 APP）：

```powershell
$env:FLOW_EXPERT_TARGET='doubao'; powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/Eagle-Yin/flow-expert/main/install.ps1?v=0.2.1-20261221-r9-fix1 | iex"
```

## 智能体自动执行说明（无需你手工编辑文件）

把上面对应平台的一行命令发给智能体。命令会自动：

1. 从 GitHub Release 下载公开安装包 `dsh-flow-expert-0.2.1-20261221-r9-fix1-public.zip`
2. 校验固定 SHA-256：`17fb3884f51bd0ffeb453f0b2a3a367b3c6a2b96597f9da93ee9f36c357d3099`
3. 解压到临时目录并调用对应平台的正式安装脚本
4. 安装到 `~/.flow-expert/<平台>`，输出 `[FLOW_EXPERT_OK]`

若本机缺少 Python 3.10+ 或 Pillow，安装器会停止并给出明确安装指引；通常只需让智能体执行给出的安装命令后重跑原一行命令。**除平台自身要求外无需手工编辑配置；如必须手工操作，只做安装器明确提示的那一步。**

DSH 安装会更新 profile 依赖链接；新开/重载会话后生效。安装器不自动终止当前 DSH 进程；如平台提示需重启，先完成安装器检查再按提示操作。

## 运行配置（由智能体/环境变量管理，不写入仓库）

- `FLOW_EXPERT_WORKSPACE`：工作目录
- `FLOW_EXPERT_PYTHON`：Python 解释器
- 飞书凭据：`FLOW_EXPERT_ENV_FILE` 或本机既有凭据文件（绝不提交到 GitHub）
- 测试床：`author_or_update` 必须显式提供已验证的新副本 config；默认 dry-run、零写入
- 本地质检模型：OpenAI 兼容端点，默认 `http://127.0.0.1:8010/v1`，可配置覆盖

## v0.2.1-r9-fix1 主要交付能力

- 以用户制度与初稿为第一依据的结构化模型：员工调动 11 活动 / 4 场景；费用报销 9 活动 / 3 场景
- 业务定义为真实业务含义；空定义硬闸 `DEFINITION_REQUIRED`，不再沿用模板旧正文
- 模板旧样例内容与合并安全覆盖/清理；场景多余空白列真实收缩
- 文件说明责任人取当前用户称呼，不再写“流程专家”
- BI 内部生成标记不进入可见列，旧模型加载时迁移清理
- 文档所有权先回读；已是当前用户则幂等通过，非用户才转移
- 正式写后自动逐章质检；评论跨 job 状态按副本保存；重评替换旧评论，活跃评论保持 7 条
- 交付门禁：QualityGuard、SchemaGuard、真实回读、失败 fail-closed

## 验证与限制

- 核心全量回归：901 tests OK；场景/质量负例可失败且通过
- 真实隔离副本验证：员工 11 活动 4 场景 / 费用 9 活动 3 场景均完成正式写入、回读、所有权与质检评论
- 本仓库公开包仅包含运行必需代码、部署脚本、DSH 插件、vendor 与许可；不包含内部交付归档、测试凭据或真实测试床 token
- 真实飞书写操作必须经正式入口在独立新副本进行；不得用内部脚本直接修改模板/生产成品
- 豆包仅面向工作 APP；不承诺其他豆包入口

旧版 MCP 实现文档保留在 [docs/README-v1-MCP.md](docs/README-v1-MCP.md)。许可证见 [LICENSE](LICENSE)，安全说明见 [SECURITY.md](SECURITY.md)。
