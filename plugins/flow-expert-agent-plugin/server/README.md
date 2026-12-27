# Flow Expert portable Agent Plugin · 服务入口与接线说明

本目录只含一个**薄包装入口** `flow_expert_mcp.py`：它把合适的核心父目录加入 `sys.path` 后调用 `flow_expert_core.mcp_server.main()`，不实现第二套核心逻辑。所有工具语义、规则、模板、写入回读与守卫都来自同一套 `flow_expert_core`。发行用的标准插件包在插件根目录内携带 `flow_expert_core/` 与 `vendor/` 运行闭包，因此宿主只安装本插件子目录也可独立启动；这些文件与工作区运行闭包逐文件同源，由发行契约测试校验哈希。

## 包结构

```text
plugins/flow-expert-agent-plugin/
├─ plugin.json                          # Agent Plugins 1.0.0 插件清单（豆包展示信息在 extensions.com.doubao）
├─ mcp.json                             # Agent Plugins 1.0.0 MCP 声明（本地 stdio）
├─ skills/flow-expert/SKILL.md          # Agent Skills 技能说明（name 与目录一致）
├─ skills/flow-expert/references/       # 精简规则/边界摘要（只引用版本身份，不复制核心资产）
├─ com.doubao/cli.json                  # 豆包 PC CLI 连接器模板（未启用，待阶段 4 核对官方 schema）
├─ flow_expert_core/                    # 与工作区同源的运行闭包（随标准插件包提交，供独立安装）
├─ vendor/                              # 自研图引擎闭包（随标准插件包提交，供独立安装）
└─ server/
   ├─ flow_expert_mcp.py                # 薄 stdio MCP 入口 → flow_expert_core.mcp_server
   └─ README.md                         # 本说明
```

## 启动契约（跨平台，无系统绝对路径）

`mcp.json` 只声明连接，不含模型、provider、端点、密钥或鉴权头：

- `command` 是**单个可执行 token**：`python`（不含空格、路径分隔符或解释器参数）。
- `args` 独立传参：`-X utf8 ${PLUGIN_ROOT}/server/flow_expert_mcp.py`。
- `cwd` 为 `${PLUGIN_ROOT}`；`${PLUGIN_ROOT}` 由宿主解析为解压后的包根目录。
- `env` 仅设置 UTF-8 与不写字节码：`PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`PYTHONDONTWRITEBYTECODE=1`。

宿主解释器 token 映射规范（只影响启动命令，不改包内文件、不写死本机路径）：

| 平台 | `command` | `args` 首项 | 其余 args |
|---|---|---|---|
| Windows（python.org/常规安装） | `python` | `-X` | `utf8`、`${PLUGIN_ROOT}/server/flow_expert_mcp.py` |
| Windows（仅 `py` 启动器可用时） | `py` | `-3` | `-X`、`utf8`、`${PLUGIN_ROOT}/server/flow_expert_mcp.py` |
| macOS / Linux | `python3` | `-X` | `utf8`、`${PLUGIN_ROOT}/server/flow_expert_mcp.py` |

需要启动脚本的宿主可按下列规范包装（由宿主提供 `${PLUGIN_ROOT}` 与解释器环境变量，脚本内不写任何用户目录）：

- POSIX sh：`exec "${FLOW_EXPERT_PYTHON:-python3}" -X utf8 -B "$PLUGIN_ROOT/server/flow_expert_mcp.py"`
- Windows PowerShell：`& $env:FLOW_EXPERT_PYTHON -X utf8 -B (Join-Path $env:PLUGIN_ROOT 'server/flow_expert_mcp.py')`

Python 需支持 `from __future__ import annotations` 与 `X | Y` 类型标注（3.10+）；当前工作区在 Windows + Python 3.13 实测，macOS/Linux 的宿主装载属于阶段 4 真机验证项，未测不算通过。

## 挂接现有服务

1. 入口先尝试 `parents[3]`（现有工作区布局 `<root>/plugins/flow-expert-agent-plugin/` 的 `<root>/flow_expert_core`），再尝试 `parents[1]`（独立安装 `<root>/server/flow_expert_mcp.py` 的 `<root>/flow_expert_core`）。发行包已携带运行闭包；也可由宿主把核心父目录放进 `PYTHONPATH`，入口在找不到本地目录时仍尝试直接导入已安装的 `flow_expert_core`。
2. 宿主按 `mcp.json` 拉起进程后，通过标准 MCP stdio 握手（`initialize` → `tools/list` → `tools/call`）使用工具；工具名与参数 schema 以实际 `tools/list` 为准，不在本包复制第二份工具目录。
3. 工具调用最终委托给现有 `flow_expert_core.cli` / `flow_expert_core.mcp_server`，与 DSH 插件、CLI 共用同一套规则、模板、写入守卫与回执。
4. 独立发行目录布局为 `<root>/flow_expert_core/`、`<root>/vendor/` 与 `<root>/server/flow_expert_mcp.py`；本入口无需改业务逻辑，标准插件包已按该布局内置运行闭包。

## 写通道与凭据边界

- 现有 MCP 桥默认只读：真实写入/协同回写需要宿主**本地进程环境**显式设置 `FLOW_EXPERT_MCP_ALLOW_WRITE=1`（由宿主/运维在用户授权后配置，不在本包 `mcp.json` 中默认开启）。模型不能通过工具参数自行打开写开关；未开启时工具返回 `MCP_WRITE_NOT_ENABLED`，不得绕过。
- 飞书等在线访问使用飞书官方 OAuth/授权流程与宿主或本地环境管理的凭据，凭据不进入本包、`plugin.json`、`mcp.json`、`cli.json`、Skill 或日志。
- 工具请求仍保持默认 `allow_write=false` / dry-run；仅用户明确要求真实写入、目标是有证据的独立新副本且本地写通道已由授权开启时才可传 `allow_write=true`。封板必须由真实用户/业务负责人确认并携带证据，AI 不得自确认。

## 待阶段 2 及之后接线项（本包当前不假装已完成）

1. **工具面纯工具化已收敛（阶段 2切片）**：`flow_expert_core/mcp_server.py` 现只暴露 `flow_expert_status`、`flow_expert_selftest`、`flow_expert_intent`（四业务意图 author_or_update / sync_collaboration / review / finalize）与 `flow_expert_feedback`。旧 `flow_expert_collaboration`、模型自动生成 `create_from_sources` 不再作为公开能力；插件不调用模型、不需要宿主模型接口或回调，不返回 `HOST_MODEL_UNAVAILABLE`。
2. **写通道纯工具化**：现有本地环境写开关是过渡期守卫；阶段 2 按纯工具定位统一后，以核心新契约为准并回归更新本说明与 Skill（不得放宽写闸）。
3. **DiagramPort 自研图插件接线（阶段 2）**：本包不实现图算法；阶段 2 确认核心 `DiagramPort` 唯一调用既有自研流程图插件并启用完整规则集（base A01–A53 + Round17 A54–A63，动态读取版本清单），真实出图/审图/嵌入回读证据齐全。
4. **豆包 PC CLI 连接器（阶段 4）**：`com.doubao/cli.json` 仅为占位模板，字段（`install`/`auth`/`status`/`statusMatchRegex`）需按豆包官方 CLI 连接器最新 schema 核对，并解决官方分发/包安装方式（研究记录提示 Linux 仅支持包管理器安装且 CLI 扩展目前仅豆包电脑版适用）后才能启用；当前不得作为可用连接器发布。
5. **宿主真机验证（阶段 4）**：DSH、Hermes、豆包（含飞书侧）及 macOS/Linux 的真实装载、宿主自动模型读 Skill 调工具、写入回读/出图/封板证据均待逐格实测；当前仅为标准包骨架与静态/本地入口实测，不是平台验收通过。
6. **资产同源打包（阶段 4）**：标准插件包现已携带与工作区运行闭包逐文件同源的 `flow_expert_core/` 与 `vendor/`（含规范/模板/规则/图引擎资产），由 `verify_portable_plugin` 必选文件检查与发行契约测试的哈希一致性检查守卫；Windows 独立副本的 MCP 握手/工具列表/状态调用已实测，macOS/Linux 宿主仍待真机验证。
