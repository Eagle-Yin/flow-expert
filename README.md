# 流程专家（Flow Expert）

跨平台的流程文件专家：**技能（方法论）+ MCP 连接器（工具）**。装到豆包工作 / WorkBuddy / OpenCode 后，可直接做流程诊断、流程文件编写、质量审视、泳道图生成与交付。

一条流程一份文件，判据机器可算：文档结构有闸、图形走线有 53 条判据、交付有注册表。不绑定任何一家协作平台——默认本地文件系统，可选飞书适配器。

架构：**通用标准核心（`common/`，零平台私有逻辑）+ 宿主平台适配（`adapters/`）**；开发项目与部署完全分离，真实数据/产物只落在部署态 `DATA_ROOT`，不进仓库。

---

## 0. 先弄清一件事：单流程工作区

本产品**一次处理一条流程**：一个工作区 = 一份模板 + 一套数据 = 一条流程。

| | 说明 |
|---|---|
| **引擎是通用的** | 换任意一条流程，引擎、判据、技能正文都不需要改（数据驱动） |
| **工作区是单流程的** | 一个数据根里同时只放一条流程的数据与模板；换流程要换整套 |

实测边界：`assets/流程文件模版.xlsx` 的四张表是**某一条流程**的具体内容。
拿另一条流程的 spec 去渲染，会产出「图是这条、表格是那条」的稿 ——
渲染时会告警「模板里的活动与流程名不像同一条流程」，不会静默出错。

需要同时管多条流程时，给每条流程各建一个数据根。

### 关于「唯一源」

`common/app/scripts`、`common/skill`、`common/app/assets` 由 `packaging/sync_from_source.py`
从上游同步（`P-1` 锁守住，跑 `--check` 报漂移）。

**`common/mcp-server/` 不走 sync**：它是本仓库内**独立维护**的代码，
`server.py` / `reply_render.py` 等直接在这里改就是源头。

> 注意：上游 `~/.hermes/projects/flow-doc/mcp/` 下还有一份 71 行的早期原型
> `server.py`（2026-12-05 后未再动，无任何代码引用）。**它不是本产品的源**，
> 别照它改。当前实现是 `common/mcp-server/server.py`（千余行）。

## 1. 包里有什么

| 层 | 路径 | 作用 |
|---|---|---|
| 方法层 | `common/skill/process-expert/` | 诊断清单、写作工作流、质量评分、回复模板等 13 篇参考 |
| MCP 连接器 | `common/mcp-server/` | `server.py` 18 个工具（交付入口 deliver 1 + 流程库 5 + 流水线 6 + 图引擎 2 + 交付回复 2 + 前置自检 1 + 元信息 1） |
| schema | `common/schema/` | 工具入参/出参 schema 唯一事实源（指向 `tools.json`） |
| 模板 | `common/templates/` | 流程文件标准模板（指向 `common/app/assets/`） |
| 程序层 | `common/app/` | 出稿、结构校验、支撑文件、图文对账、错题集与质量自检 |
| 图引擎 | `common/engine/pelint-flow/` | spec → 泳道图 PNG + 走线数据；53 条机械审图判据（A01–A53） |
| 交付后端 | `adapters/delivery/` | `localfs`（默认）/ `feishu`（可选）；一条流程绑定一个渠道 |
| 宿主适配 | `adapters/doubao/` `adapters/workbuddy/` | 豆包/WorkBuddy 纯配置（manifest.yaml + mcp.json + 微调技能），无独立代码 |
| 同步/打包 | `packaging/` | 唯一源同步 + 哈希锁、技能 zip 构建、OpenCode 配置样例 |
| 验收 | `tests/test_package.py` | 全量 P 系列判据，含反向验证（合规必过、变异必红）；实际条数以文件里 `CHECKS` 为准，不在文档里写死 |

## 2. 快速开始

要求：Python 3.10+（Windows / macOS / Linux 均可），MCP SDK 1.2+（推荐 2.x）。

```bash
cd flow-expert
python -m pip install -r common/mcp-server/requirements.txt
python packaging/sync_from_source.py   # **必做**：从唯一源同步引擎/程序层/技能
python common/mcp-server/selftest.py   # 预检：真实 stdio 握手 + 清单比对 + 空根对照
python tests/test_package.py           # 全量验收（P 系列全部判据）
```

> **第 3 步不能省。** 仓库里的 `common/engine`、`common/app`、`common/skill` 是从
> 唯一源同步来的产物，干净 clone 的首次状态与 `packaging/engine.lock` 对不上，
> 跳过它 `test_package.py` 会在 P-1 报「锁与唯一源不一致」。

启动连接器（stdio，供宿主拉起）：

```bash
python common/mcp-server/server.py
```

HTTP 模式（自定义连接器用 URL 接入时）：

```bash
# Windows PowerShell
$env:MCP_TRANSPORT="http"; $env:MCP_PORT="8787"; python common/mcp-server/server.py
# macOS / Linux
MCP_TRANSPORT=http MCP_PORT=8787 python common/mcp-server/server.py
# 端点：http://127.0.0.1:8787/mcp
```

安装说明（同一套技能 + MCP，差异只在宿主登记方式）：

- 豆包工作 / WorkBuddy：见 [`deploy/豆包工作.md`](deploy/豆包工作.md)（上传技能 zip + 新建自定义连接器；配置样例见 `adapters/doubao/`）
- OpenCode：见 [`deploy/OpenCode.md`](deploy/OpenCode.md)（技能目录 + 一份 `opencode.json` 片段）

## 3. 18 个工具

| 组 | 工具 |
|---|---|
| **交付入口** | **`deliver`**（唯一主入口：一条调用跑完整条交付链：prepare_status→doc_validate→figure_status→doc_publish，返回 url + reply_md）|
| 流程库 | `list_process_docs` `search_process_docs` `read_process_doc` `write_process_doc` `save_review_report` |
| 流水线 | `doc_build` `doc_validate` `link_check` `link_render` `figure_status` `doc_publish` |
| 图引擎 | `figure_build` `figure_audit` |
| 交付回复 | `set_reply_note` `reply_render` |
| 前置自检 | `prepare_status` |
| 元信息 | `capabilities` |

`capabilities` 返回工具面（含 `surface_sha256`）、引擎版本、可用交付后端、库根/库文件数/库指纹、`server.py` 哈希与关键路径；宿主验收优先比对它和 `common/mcp-server/tools.json`，而不是背工具名单。

## 4. 标准流水线

1. **诊断**：读流程库现状 + 四张内容表，按 `references/diagnosis-checklist.md` 出问题清单。
2. **编写**：七段骨架写流程文件（场景清单 / 角色职责 / L5 活动 / 绩效指标 / 风险控制 / 支撑文件 / 设计图）。
3. **校验**：`doc_validate` 验结构签名；`figure_build` → `figure_audit` 验图（53 条）。
4. **交付**：`doc_publish` 绑定渠道；同一流程二次发布就地更新，注册表仍 1 条。
5. **审视**：按 `references/quality-review-rubric.md` 打分，`save_review_report` 落报告。

回复统一走 md 四段：标题＋在线文档链接 / ✅ 本次完成／修改 / ❓ 待澄清／确认 / 规范自检（见 `references/reply-template.md`），正文用裸列表不写表格，模型把工具拼好的 `reply_md` 原文照发。

## 5. 目录

```
flow-expert/
  common/                       # 通用标准核心（零平台私有逻辑，跨平台复用）
    skill/process-expert/       #   SKILL.md + references/（可打包上传）
    mcp-server/                 #   MCP 服务、stdio 探针、tools.json 工具面快照、预检
    schema/                     #   工具 schema 唯一事实源（指向 tools.json，不复制）
    templates/                  #   流程文件模板（指向 app/assets，不复制）
    app/                        #   从唯一源同步：scripts/spec/assets/data/docs
    engine/pelint-flow/         #   同步的图引擎（VERSION=3.2.0）
  adapters/                     # 平台适配
    delivery/                   #   交付后端 localfs / feishu
    doubao/                     #   豆包/WorkBuddy 纯配置（manifest.yaml + mcp.json）
    workbuddy/                  #   预留占位
  packaging/                    # sync / build_zip / gen_tools_manifest / engine.lock
  tests/                        # test_package.py + probes/
  deploy/                       # 豆包工作（=WorkBuddy）/ OpenCode / Hermes×飞书
  DESIGN.md  DESIGN-v2.md       # 架构、冲突裁决、验收判据
```

> 运行时数据/产物（`library/`、`output/`、`figures/`）不在仓库内——它们属于部署态
> `DATA_ROOT`（缺省=仓库根，向后兼容；跨平台部署时由宿主指到平台工作区），见
> DESIGN-v2.md §2。开发仓库只留模板与示例。

## 6. 数据与隐私

- 随包只有**模板与示例**：`common/app/assets/*.xlsx`、`common/app/data/*.example.json`、`spec/sandbox_*`。
- 不打包真实流程数据、已出图、飞书 token / 凭证、宿主会话记录。
- 所有产物写在数据根内（默认 `<root>/output/`、`<root>/library/`），可用 `DATA_ROOT` 独立指到平台工作区（代码根/数据根分离）。
- 飞书为可选后端，凭证只从宿主环境 / `.env` 读取，不落注册表。

## 7. 维护（唯一源）

`common/app/` 与 `common/engine/pelint-flow/` 由 `packaging/sync_from_source.py` 从唯一源同步，勿在包内手改：

```bash
python packaging/sync_from_source.py          # 同步（写 engine.lock 哈希）
python packaging/sync_from_source.py --check  # 漂移即退出码 1
python packaging/gen_tools_manifest.py --write # 工具面快照（common/mcp-server/tools.json）
python packaging/gen_tools_manifest.py --check # 注册表漂移即退出码 1
python packaging/build_skill_zip.py           # 生成 dist/process-expert-<ver>.zip
python packaging/build_skill_zip.py --check   # 校验 zip 结构（YAML 头 / references）
```

> 工具面的唯一事实源是 `common/mcp-server/server.py` 的 `@mcp.tool()` 注册表；`common/mcp-server/tools.json` 只是导出快照，供自检、验收与部署验证读取。

## 8. 已知限制

- 飞书后端需要可用的 `common/app/scripts/feishu_sync.py` 运行环境（`docx_import` 等依赖），离线环境请用 `localfs`。
- 图引擎需 PIL 渲染 PNG；无图形环境时可用 `flowaudit` 直接审已有走线数据。
- 宿主目录由 `host_paths.py` 单点解析；宿主目录不存在时自动使用包内回退，不依赖任何外部安装。

## 9. 许可

MIT，见 [`LICENSE`](LICENSE)。


引用：`common/app/scripts/__p22_nope.py`
