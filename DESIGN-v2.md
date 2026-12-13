# 流程专家 · 跨平台仓库架构重构设计（v2）

> 状态：设计定稿（待执行）｜日期：2026-12-11
> 依据：用户拍板的架构定位（通用标准核心 + 豆包适配，短期豆包先行、长期 workbuddy 等跨平台）+ 现役 `DESIGN.md` v1.0 + `flow-doc/AGENTS.md`（唯一事实源铁律）。
> 本文是「目标架构 + 迁移映射 + 验收判据」的锚点，执行前先读它，跑偏即回查。

---

## 0. 一句话目标

把 `flow-expert` 从「一个可安装包」升级为「**跨平台仓库**」：`common/`（通用标准核心，零平台私有逻辑）＋ `adapters/`（宿主平台适配，豆包先行）＋ `tests/`（验收），并确保 **开发项目 ≠ 实际部署** 两件事物理分离。

## 1. 三条不变式（用户反复强调，违者判红）

1. **跨平台、开源**：`common/` 核心与 `skill/` 方法层**零平台私有词**（`feishu`/`豆包`/`doubao`/`workbuddy`/`hermes`/`dsh` 均不得出现在核心）。平台相关只许进 `adapters/` 与 `deploy/`。
2. **开发 ≠ 部署**：`flow-expert` 是**开发仓库**（git，改这里）；部署是「把它的一份安装副本放进某平台工作区」，二者物理分离。仓库内不放真实流程数据、不放运行时产物、不放凭证。
3. **flow-doc 仍是唯一事实源**：引擎（`engine/pelint-flow/`）、判据、技能方法（`skill/`）、程序层脚本（`app/scripts`）仍由 `packaging/sync_from_source.py` 从 flow-doc 同步，禁止在包内手改第二份。

## 2. 目标目录结构

```
flow-expert/                       # 跨平台仓库（开发态，git）
├── common/                        # ★ 通用标准核心（跨平台复用，零平台私有逻辑）
│   ├── mcp-server/                # 标准独立 MCP Server（现 plugin/ 迁移来）
│   │   ├── server.py              #   MCP 服务（stdio/http；工具数以 capabilities 返回为准）
│   │   ├── probe.py               #   stdio 探针
│   │   ├── selftest.py            #   预检 CLI
│   │   ├── tools.json             #   工具面快照（schema 导出）
│   │   └── requirements.txt
│   ├── schema/                    # ★ 工具入参出参 schema（唯一事实源）
│   │   └── tools.schema.json      #   从 server.py 注册表导出的权威 schema
│   ├── templates/                 # ★ 流程文件标准模板
│   │   └── 流程文件模版.xlsx       #   从 app/assets/ 归集（唯一源 flow-doc）
│   ├── skill/                     # 基准通用 SKILL（无平台私有逻辑）
│   │   └── SKILL.md + references/
│   ├── app/                       # 程序层（同步自 flow-doc：scripts/spec/assets/data/docs）
│   └── engine/                    # 图形层（同步自 flow-doc：pelint-flow）
├── adapters/                      # ★ 宿主平台 + 交付后端 两个维度，分开
│   ├── delivery/                  #   交付后端（「发到哪」，代码级）
│   │   ├── localfs.py
│   │   └── feishu.py
│   └── doubao/                    #   宿主平台适配（「装到哪」，纯配置，无代码）
│       ├── manifest.yaml          #   豆包技能清单
│       ├── mcp.json               #   豆包连接器配置样例（STDIO）
│       └── skills/                #   微调版 SKILL（如需适配豆包触发习惯）
│   └── workbuddy/                 #   预留（后续接入）
│       └── config.yaml
├── tests/
│   ├── mcp/                       # MCP 工具测试
│   └── skill-scenarios/           # 场景测试用例
├── packaging/                     # 同步/打包（不变，仍指向 flow-doc 唯一源）
├── deploy/                        # 各宿主安装说明（豆包/OpenCode）
├── docs/                          # 设计文档（DESIGN.md 迁入，或保留根 README 索引）
├── README.md
└── LICENSE
```

**运行时数据/产物（数据根，不进仓库、不进 git）**：`library/`、`output/`、`figures/`、`rendered/`、`data/` 在部署态落到平台工作区（`DATA_ROOT`），开发仓库只留 example/沙箱样本。

## 3. 目录迁移映射（现 → 目标）

| 现路径 | 目标路径 | 说明 |
|---|---|---|
| `plugin/` | `common/mcp-server/` | MCP 服务整体迁移（server.py/probe.py/selftest.py/tools.json/requirements.txt/连接器配置*.json） |
| `plugin/tools.json` | `common/mcp-server/tools.json` + `common/schema/tools.schema.json` | schema 独立为事实源，tools.json 仍作为导出快照 |
| `app/assets/*.xlsx` | `common/templates/` | 流程文件模板集中（仍同步自 flow-doc） |
| `skill/process-expert/` | `common/skill/` | 基准通用技能（无平台私有逻辑） |
| `app/` | `common/app/` | 程序层（同步） |
| `engine/` | `common/engine/` | 图形层（同步） |
| `adapters/__init__.py` + `localfs.py` + `feishu.py` | `adapters/delivery/` | 交付后端维度（`get_backend`/`bind`/`read_registry` 迁入 `delivery/__init__.py`） |
| （新建） | `adapters/doubao/` + `adapters/workbuddy/` | 宿主平台维度（纯配置） |
| `tests/` | `tests/`（拆 `mcp/` + `skill-scenarios/`） | 验收分层 |
| `figures/` `library/` `output/` | 移出仓库 → 部署态 `DATA_ROOT` | 运行时数据/产物，不进 git |
| `deploy/` | `deploy/`（不变） | 安装说明 |
| `dist/` | 保留（构建产物，git-ignored） | — |

## 4. 关键兼容性约束（迁移时不得破坏）

- **验收全绿**是硬门槛：迁移后 `tests/test_package.py` 必须仍 `RESULT PASS (0 红)`。
  （判据条数以文件里 `CHECKS` 为准，不在文档里写死编号范围。）
- **P-5 跨平台纯净**：`common/` 与 `skill/` 不得出现具体宿主平台名（由功能自检守）。
- **`sync_from_source.py` 的路径映射要同步改**：它现在把 flow-doc 同步到 `app/`、`engine/`、`skill/`，迁移后要同步到 `common/app/`、`common/engine/`、`common/skill/`。
- **`plugin/server.py` 的路径假设要同步改**：`ROOT`（=代码根）与 `DATA`（=数据根）的推导，从「`parents[1]`=包根」改为「`parents[1]`=仓库根，`common/mcp-server/` 上两级」。
- **dsh 部署配置（`cordis.patch.yml`、`workspaces.json`）指向的 `plugin/server.py` 路径要改**到 `common/mcp-server/server.py`（但这属于「部署」侧，与开发仓库分离——本轮只改开发仓库，部署配置单列）。

## 5. 豆包适配形态（已核实，无独立代码）

豆包工作 / WorkBuddy = 同一入口，扩展形态为「上传技能 zip + 自定义 STDIO 连接器」两件套（`DESIGN.md` §2 已核实）。故 `adapters/doubao/` 只放：
- `manifest.yaml`（技能清单：name/description）
- `mcp.json`（连接器样例：command + args + env）
- `skills/`（微调版 SKILL，仅当豆包触发习惯需微调时；基准仍引 `common/skill/`）

**无代码**。`adapters/workbuddy/` 预留 `config.yaml`，不实现。

## 6. hermes/dsh 定位（仅测试渠道）

任何第三方宿主（不仅是豆包/OpenCode）都通过**同一份标准发射物 + 装配契约**接入，`deploy/` 只放「怎么装」的说明，不放任何宿主专用代码。

## 7. 执行顺序（本轮）

1. 建 `common/` 骨架，迁移 `plugin/` → `common/mcp-server/`（含改 server.py 的 ROOT/DATA 推导、requirements、selftest）。
2. 迁移 `skill/` → `common/skill/`、`app/` → `common/app/`、`engine/` → `common/engine/`。
3. 拆 `adapters/` → `adapters/delivery/`（迁 `__init__.py`/`localfs`/`feishu`）+ 新建 `adapters/doubao/`、`adapters/workbuddy/`（纯配置占位）。
4. 建 `common/schema/`（schema 事实源指向）+ `common/templates/`（模板指向）——**决策变更**：不复制实体，只放 README 指向唯一事实源，避免第二事实源漂移（铁律 #5）。
5. 改 `packaging/sync_from_source.py` 与 `gen_tools_manifest.py`、`build_skill_zip.py` 的路径映射到 `common/`。
6. 迁 `tests/`——**决策变更**：保留 `test_package.py` 单入口（已按 mcp/skill/唯一源/反向 分层），加 `tests/README.md` 记录分层语义，不物理拆 `mcp/`+`skill-scenarios/` 两目录（拆出两套跑法各自漂移，违背单一入口）。
7. 移 `figures/library/output` 出仓库到 `flow-expert-data/`（保留 `.gitignore` 与空占位）。
8. 更新 `README.md`、`DESIGN.md`（索引到 v2）、`deploy/*.md` 内部路径。
9. 全量验收：`sync_from_source.py --check`、`selftest.py`、`test_package.py` 全绿。

> 步骤 4、6 与原始设计（`common/schema`、`common/templates`、`tests/{mcp,skill-scenarios}`）
> 存在执行偏差，已在上述标注「决策变更」并如实记录，避免文档漂移。

## 8. 验收判据（迁移完成的硬标准）

- [x] `common/` 内 grep `feishu|豆包|doubao|workbuddy|hermes|dsh` = 0（P-5）
- [x] `sync_from_source.py` 同步后，`common/app`、`common/engine`、`common/skill` 与 flow-doc 一致，`--check` 通过
- [x] `python common/mcp-server/selftest.py` 全绿（工具数与 surface_sha256 均对 `tools.json`）
- [x] `python tests/test_package.py` → `RESULT PASS (0 红)`
- [x] `DATA_ROOT` 语义不变（数据根可独立指到平台工作区）
- [x] 开发仓库内无真实流程数据/产物/凭证（`library/output/figures` 只剩空占位）

## 9. 风险与回滚

- **迁移是重命名+路径改，非逻辑改**，风险低；每步先 `git add` 留检查点，跑坏可回滚。
- `sync_from_source.py` 路径映射改动若错，会同步到错误目录 → 先改脚本、`--check` 校验锁，再全量同步。
- `server.py` 的 ROOT/DATA 推导改动最敏感（影响全部工具路径），改完必跑 selftest + test_package。
- 部署侧（cordis.patch.yml 等）**本轮不动**，待开发仓库迁移完成、全绿后，单独一轮对齐部署路径。
