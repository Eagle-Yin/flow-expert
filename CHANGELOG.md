# CHANGELOG

本文件记录**流程专家跨平台包**的版本；图引擎自身变更见 `engine/pelint-flow/CHANGELOG.md`。

## 产品版本（3.x）
本产品的对外版本号以**本节首条**为准（打包器从这里取版本号命名 zip 与 plugin.json）。
开发过程中的里程碑记在下一节，**不与产品版本混用**——它们是过程记录，不是发布版本。

## 3.1.0 — 2026-12-12（固化「开发≠部署」原则 + 第 11 道闸 + 修掉错图老问题）

**本版主线**：把用户反复强调但一直没落实的**开发/部署分离**固化为产品级约束，
并修正由此暴露的两个真实缺陷。

**一、原则固化（新增 `DEV-DEPLOY-SEPARATION.md`，压过其他工程文档）**

- 两个目录、两种身份：开发项目目录（**必须 Git**）／生产部署目录（**不建 Git**，位置由宿主定）。
- 判断标准：「换一台干净机器，只靠 Git 能否重建」——能归开发，不能归部署。
- **部署后不许有权限问题：出现权限问题＝产品设计错误，不是环境问题。**
- 列出 5 条违反判据 + 5 条本项目真实教训（附根因与修法）。
- Git 边界写死：Git 只针对开发项目与开发出来的产品产物，**生产实例不建库**。

**二、清掉造成「必须提权」的根源**

- 移出 `gen_employee_move_tables.py`（一次性数据脚本）：它把流程数据写进
  `assets/*.xlsx`（代码根），模型照着它做就会在部署态申请提权、报
  「沙箱不让写源表」。**这是那次误判的直接根源。**
- 移出后唯一源 `scripts/` 中「写 assets」的位置 = **0**。

**三、新增第 11 道闸 M11「开发/部署分离闸」**

- 判据：S-01 运行时写只读目录；S-02 写模板（`wb.save(TPL)` 型）；
  S-03 部署目录残留开发期脚本；S-05 `figure_status` 不许「排序取第一张」（防回归）。
- 关键实现细节：单看一行会漏检 `wb.save(TPL)`（这行不含 assets 字样），
  因此先解析「哪些模块级常量指向只读目录」，再判断写操作是否命中它们。
- 配套反向自检 R11：注入「写 assets」样例必须判红（**首版没抓到，暴露判据过窄，已修**）。
- 构建工具（`sync_skill_refs.py` 写宿主安装位）按设计豁免，逐条登记理由。

**四、修掉「插错图」的老问题（OpenCode 时代反复出现）**

- `figure_status` 原实现 `sorted(...)[0]` 取字典序第一张，同目录有多条流程的图时
  **拿到别的流程的图**（实测：活动流程「员工调动」，返回「内部荣誉评选」），
  出稿插图错、图注错，而判据全绿拦不住。
- 改为**按流程名精确匹配** `3.2-<流程名>.png`；含流程名但不唯一时明确报歧义；
  流程不存在时报「未绑定」。实测三条流程各自命中正确的图。
- M11 增加 S-05 断言，禁止退回「取第一张」写法。

**五、产品文档集独立建库**

- `projects/process-expert-v3` 建立 Git（13 文件 / 5086 行），大体积原始导出不进库。

**验收（本轮实测）**

- `run_gates.py --reverse` → **GATES PASS 15/15**（M1–M11 + R5/R9/R10/R11）
- 干净宿主验收（不提权、不用 pwsh）：6 次 MCP 工具调用零权限错误；
  代码根 209 文件指纹**跑前跑后完全一致**（证明运行时一个字节都没写代码根）
- 部署目录洁净：只有 `data/ figures/ library/ output/ spec/`，无 Git
- 运行期代码硬编码本机路径：**0**

## 3.0.3 — 2026-12-12（彻底与 Hermes 解耦：产品零宿主平台依赖）

**问题（用户实测指出）**：飞书渠道的模型申请 `danger-full-access`，理由是
「出稿引擎只认安装目录下的两张源表，本次已解析到实际路径
`C:\Users\blues\AppData\Local\hermes\projects\flow-doc\assets`，必须写回才能出稿」。
产品里仍有 154 处 `hermes` 依赖——「全程与 Hermes 无关」的原则被破坏。

**根因（两层）**：

1. **`host_paths.py` 从未进入唯一源。** 上一轮只在包内建了它，`sync_from_source.py`
   的镜像删除把它清掉了，于是 8 个脚本各自退回读 `HERMES_HOME` /
   `AppData/Local/hermes` 的老写法。
2. **一次性开发脚本混在产品里。** `errata_sweep.py`（历史语料扫描器）、
   `deploy/install_hermes.py` + `deploy/Hermes-飞书.md`（Hermes 专用部署件）
   都不是产品运行必需，却留在了仓库里，指向别人的安装路径。

**修复**：

- 在唯一源正式建立 **`host_paths.py`**：`skill_home()` 按
  `SKILL_HOME → PLUGIN_DATA → DATA_ROOT → 用户家目录` 解析；`env_candidates()`
  给出 `.env` 候选。8 个脚本（render_docx / feishu_sync / update_sheets /
  sheet_from_template / sync_skill_refs / fact_check / fig_pixel_check /
  dump_feishu_tables）全部改为走它，**代码里不再出现任何宿主平台名**。
- 移出非产品件：`errata_sweep.py`、`deploy/install_hermes.py`、`deploy/Hermes-飞书.md`
  → `archive/hermes-decouple-*`；README / DESIGN-v2 的对应入口同步清理
  （CHANGELOG 历史条目保留原样，不篡改版本历史）。
- 测试夹具解耦：`HERMES_HOME` → `SKILL_HOME`，夹具目录 `hermes/` → `host/`，
  P-5 宿主词表去掉 hermes（它现在是被禁止的词，不是允许的词）。

**顺带修掉三个真实缺陷（解耦过程中暴露）**：

- **导入期副作用**：`sheet_from_template.py` 在模块级就调在线文档 API 取 token，
  缺凭证时 `import` 直接崩。改为 `tok()` / `folder()` 按需获取，并把缺凭证
  报成可操作的人话（告诉你去哪放 `.env`，或改用 localfs）。
- **回退到不存在的路径**：`ENV_FILE` 候选全不存在时仍拿第一个去 `read_text`
  → `FileNotFoundError` 掩盖真因。改为 `None` + 明确报错。
- **沙箱测试硬依赖在线凭证**：没凭证整道门禁判红，把「换机器没配凭证」
  误报成功能坏了。改为先探测凭证，无则走**离线降级**并打印降级原因。

**验收（本轮实测）**

- `run_gates.py --reverse` → **GATES PASS 13/13**，连跑 3 次全绿
- 代码/配置中 `hermes` 残留：**0**（`packaging` `common` `adapters` `tests` `emitters`）
- `prepare_status` 实测：`ready=false, stage=hitl-gate`，
  人签阻塞明示「放行文件写入也不会通过」

## 3.0.2 — 2026-12-12（飞书实测根因修复：补 prepare_status，封死「绕过工具」路径）

**现象（飞书实测）**：发送「生成员工调动流程文件」后，模型明明拿到 16 个 MCP 工具，
却仍用 `pwsh` 直接跑 `_tools/gen_flow_tables.py` 去写源表，报
`PermissionError` 写到 `flow-expert\common\app\assets`（沙箱外只读），
并把失败归因为「需要放行写入权限」。

**根因（两层，均已证实）**：

1. **产品没有「问一句现在卡在哪」的手段。** 出稿要过人工确认闸，闸关着时
   `doc_build`/`doc_publish` 只回一句原因，模型拿不到全局状态，就自行推测；
   推测方向常常是权限，于是去找「写源表」这条看似能绕过的路。
2. **部署数据根里残留开发期脚本。** `process-expert-run/_tools/gen_flow_tables.py`
   （63 KB）是第一轮改数据时的一次性脚本，内部硬编码 `flow-doc` 开发路径、
   直接 `wb.save(assets/模板.xlsx)`——它把模型引向了错误路径。

**修复**：

- 新增第 17 个工具 **`prepare_status`**：一次返回 `ready / stage / blockers[] / next_action / checks`，
  每个阻塞项标明 `owner=human|model`。人签类阻塞明确写「放行文件写入、重启进程都不会让它通过」。
  `SKILL.md` 流水线加第 0 步「先问 prepare_status」，工具表同步（16→17）。
- 部署数据根清理：`_tools/`、`_dump/`、`fx_call.py`、`fx_direct.py` 全部移出到
  `archive/deploy-cleanup-*`；数据根只保留 `data/ figures/ library/ output/ spec/`。
- `doc_publish` 描述补「失败先读 stage/reason/hint，禁止推测」（3.0.1 已加，本次随工具面刷新生效）。

**架构实证（本轮跑过，不是推断）**：

- hitl 置确认后，`render_docx.py` 直接出稿 `ok:true`（4 场景 / 15 角色 / 15 L5 / 3 KPI），
  **全程不写 `assets/`** → 「模板只读 + 数据 JSON + 产物写数据根」的架构成立。
- 在 `workspace-write` 沙箱等效环境实测：6/6 MCP 工具调用成功、零 pwsh 绕过；
  `doc_build` 未进入文件写入阶段即被 hitl-gate 拦住，**没有 PermissionError** →
  之前的权限报错来自错误路径，不是架构缺陷。

**验收**

- `run_gates.py --reverse` → **GATES PASS 13/13**
- 工具面 `surface_sha256 = 229d7fb8c24355b8…`（17 工具）
- `prepare_status` 实测返回：`ready=false, stage=hitl-gate`，
  人签阻塞 + 模型可自修阻塞分列，`next_action` 可直接执行

## 3.0.1 — 2026-12-12（部署态修复：失败归因契约、数据根标准变量、门禁默认值）

**问题 1：交付失败被错误归因为沙箱权限（飞书实测）**

- 现象：飞书渠道回「卡点是工具的输出目录…沙箱权限下不可写」，并建议「放行写入」。实际原因是 `stage=hitl-gate`（人工确认闸未签），放行写入也解决不了。
- 根因：`doc_publish` 虽已返回 `stage/reason/hint`，但**工具描述里没写**，模型不知道要读，于是自行推测。
- 修复：
  - `doc_publish` docstring 增加「失败时先读 stage / reason / hint，禁止自行推测」，并列出 `hitl-gate` / `figure` / `structure` 三类含义与处置，明确「不要把失败归因于沙箱权限/文件只读」。
  - `SKILL.md` 交付段新增「交付失败：先读 stage，禁止猜原因」小节与处置表，明确禁止的归因写法。

**问题 2：`_paths.py` 不认标准变量 `PLUGIN_DATA`**

- 现象：`capabilities.paths.dapp` 指向 `common/app` 而非部署数据根，注册表与回复笔记会写进代码仓库。
- 根因：`_paths.py` 只读 `DATA_ROOT`，而部署配置按标准用的是 `PLUGIN_DATA`。
- 修复：数据根解析改为 `DATA_ROOT` → `PLUGIN_DATA` → 代码根，并在 `server.py` 侧保持 `PLUGIN_ROOT`/`PLUGIN_DATA` 优先。

**问题 3：`run_gates.py` 的默认数据根指错，导致 M2 汇总跑必红**

- 现象：`test_package.py` 单独跑 100% 通过，经 `run_gates.py` 调用必红（`FileNotFoundError: data/doc_content.json`）。
- 根因：`DEFAULT_DATA` 缺省回退到**仓库根**，而该处没有 `data/` 子目录；正确默认应是 `common/app`。
- 修复：`DEFAULT_DATA` 改为 `PLUGIN_DATA` → `DATA_ROOT` → `common/app`。

**验收（本轮实测）**

- `python packaging/run_gates.py --reverse` → **GATES PASS 13/13**，连跑 **5 次全绿**
- `tests/test_package.py` → `RESULT PASS (0 红)`，连跑 3 次全绿
- 新工具面快照：`surface_sha256 = 79f444de89f1fd9a…`（16 工具，`doc_publish` 描述含 `hitl-gate`）
- 飞书等效沙箱（`workspace-write`）实测：6/6 MCP 工具调用成功、零 pwsh 绕过；交付链卡点确认为 `hitl-gate`（设计上的防自欺闸，非缺陷）

## 3.0.0 — 2026-12-12（按 PRD 执行 MS0–MS4：十道门禁、标准发射物、确定性交付）

**依据**：`projects/process-expert-v3/docs/` 的定位稿 + PRD + 架构 + 实现方案 + 调研报告。
**总策略**：加固式重构——不改方法论与判据内容，只改形态、装配、确定性与门禁。

**MS0 基线固化与仓库洁净**

- 引擎移出真实数据：`common/engine/pelint-flow/员工调动流程/`（13.3 MiB、68 文件）归档到 `archive/`，引擎从 13.3 MiB → 243 KB。
- 删除临时件：`_new_router15.py`、`_tmp_new.py`、`_tmp_old_router.py`（与 `router15.py` 同哈希）。
- `tests/test_package.py` 改**独立临时目录** + 带重试清理 + 退出即清，消除 `WinError 32` 与半拷贝目录导致的污染型红灯。
- 新增 **M7 引擎洁净闸**（`packaging/check_engine_clean.py`）：引擎目录只许引擎文件，出现数据/临时件/嵌套目录即红。

**MS1 跨平台纯净化**

- 删除 `channel_guard.py`（程序层硬判宿主渠道），渠道判定**上移到交付后端**；E85 断言口径随之反转为「程序层不得出现渠道闸门」。
- `adapters/delivery/__init__.py` 改**注册表化**（`register()` / `available()` / `get_backend()`），新增后端只加一个文件，不改本文件；`localfs`、`feishu` 各自自登记。
- 宿主目录解析统一为 `host_paths.skill_home()`：优先 `SKILL_HOME`，其次由 `FLOWEXPERT_LEGACY_HOME_ENV` 指向的旧变量，再其次 `PLUGIN_ROOT`/`PROCESS_ROOT`，最后用户家目录。通用核心不再硬编码任何平台名。
- `sync_from_source.py` 增**镜像删除**语义：源里删掉的脚本，目标里同步删除（此前只增不删，导致已淘汰件长期驻留）。
- 新增 **M5 跨平台纯净闸**（`packaging/check_purity.py`）：工具面/方法层/引擎必须零平台词；平台接口实现按文件逐条登记豁免；含**反向自检**（注入平台词必须判红）。中途修正一处判据缺陷：短词（如 `dsh`）曾误命中 `spreadsheets`，改为**按词边界匹配**。

**MS2 发射器与装配契约（本次最关键的修复）**

- 新增 `emitters/`：把内核按**标准形状**发射成三种产物
  - `agent_plugins`：`plugin.json` + `skills/<name>/` + `mcp.json`（Agent Plugins 1.0.0）
  - `skill_zip`：zip，`SKILL.md` 位于根目录（WorkBuddy / 豆包纯技能上传要求）
  - `connector`：自托管宿主的 `mcp.json` 片段 + 装配说明
- 官方 JSON Schema 离线内置 `emitters/schemas/`（规范禁止加载期取 schema）。
- 新增 `adapters/assembly/verify.py`：**装配契约 V1–V8**，其中 V2 按配置真实拉起 stdio 走 initialize→tools/list，V8 校验发射物标准一致性。含极简 JSON Schema 校验器（支持 `$ref`/`oneOf`/`const`/`pattern`/`propertyNames`/`not`）。
- 反向验证 5 类注入全部判红：非法顶层字段、`name` 不合规、`mcpServers` 多余字段、`SKILL.md` 名字与目录不一致、`env` 塞保留变量。

**MS2.5 标准一致性**

- 新增 **M10 标准一致性闸**（`packaging/check_spec_conformance.py`）：`plugin.json`/`mcp.json` 过官方 schema、`SKILL.md` frontmatter 与目录名一致且有 description、技能包 `SKILL.md` 在根；3 类注入必红。

**MS3 确定性交付（修 D-1/D-2/D-3/D-4）**

- **D-1（工具自造假数字）**：旧实现 `pct = int(passed*100/total) if total else 100`，在检查跑不起来时输出 `规范自检：0/0 通过（100%）`。现改为：任一子检查未执行 → 明确报「未执行」且不给百分比；分母为 0 不给百分比；失败项为空但 `passed<total` 时报「未分类失败 N 项」。
- **D-2（数字现场重跑）**：渲染不再现场跑 `spec_check`/`flowaudit`，改读**冻结事实** `data/delivery_facts.json`（`doc_publish` 成功后一次性冻结）；事实缺失则**拒绝渲染**。
- 新增 `common/mcp-server/reply_render.py`：`render()` 为**纯函数**（无 IO/时间/随机），`shape_check()` 八条判据（四段齐全、标题带链接、裸列表、无版本号、无英文句、无工程痕迹、无禁附加语、自检数字自洽）。
- **D-3**：`spec_check.py` 的「无产物」从 `{"error":...}` 改为结构化 `{ok:false, ran:false, reason, hint}`。
- **D-4**：`figure_audit` 描述去掉写死的「49 条」（实际 51），改为不写数字的表述；工具面快照重生成（`surface 79b49cc845a25e8e`）。
- `_run()` 修：退出码 0 但脚本 JSON 报 `ok:false` 时，上层必须看到失败（此前出稿被闸门拦住会被误判成成功）。
- `doc_publish` 出稿失败时**带出上游闸门原话**（`stage` / `reason` / `hint`），例如人工确认闸会明确告知「需由业务定稿人置 step3_confirmed」。
- 新增 **M9 交付确定性闸**（`packaging/check_delivery_determinism.py`）：纯函数（代码层无 open/subprocess/datetime/random）、两次渲染同 sha256、未冻结必拒、分母 0 不给百分比、形状自检、8 类坏样本必红。

**MS4 门禁汇总**

- 新增 **M6 数字单一源闸**（`packaging/check_magic_numbers.py`）：工具描述与文档中写死的判据/工具条数必须与实跑一致；含反向自检。
- 新增 `packaging/run_gates.py`：**M1–M10 十道门禁单一入口**，`--json`、`--only`、`--reverse`；任一红退出 1。
- 新增 `tests/probes/reverse_delivery.py`：交付形状 10 类反例，必须全红。

**验收（本轮实测）**

- `python packaging/run_gates.py --reverse` → **GATES PASS 13/13**（M1–M10 + R5/R9/R10 三项反向）
- `run_gates.py` 连跑 **3 次** → 3 次 `GATES PASS 10/10`
- 装配双平台：`--platform doubao`（含发射物）与 `--platform connector` 均 **ASSEMBLY PASS 8/8**
- 端到端：真实流程 `doc_publish(rebind=true)` → `ok=true, facts_frozen=true, registry_count=1`，三次渲染 sha256 一致，`shape_check` 通过
- 功能不丢失：16 工具 / 51 判据 / 24 项自检 / 22 握手 / 13 references / 8 项 P-1…P-8 全在

## 1.1.1 — 2026-12-11（对齐 dsh 飞书机器人部署态 + spec_check 失败原因人话化）

**目标**：把重构后的「代码根/数据根分离」落到 dsh 飞书机器人的真实部署态；并关闭 1.0.4 记录的尾巴——spec_check 的 fail reason 技术化。

**部署侧（适应平台，不改平台机制）**

- `cordis.patch.yml` 的 `mcp-flow-expert`：`args` 从已失效的 `plugin/server.py` 改为 `common/mcp-server/server.py`，新增 `DATA_ROOT` 指向平台工作区 `.dsh\im\process-expert-run`（`PROCESS_ROOT` 代码根不变）。
- 数据根净化：`.dsh\im\process-expert-run\` 下旧布局 `flow-expert\app\data|figures|spec|output` 与 `library` 平移到数据根直挂（`data/` `figures/` `spec/` `output/` `library/`），删除旧代码层 `flow-expert/`；真实数据（registry V1.4、publish_note、doc_content、spec、出图）全保留，双重备份可回滚。
- `.dsh\skills\process-expert\` 同步 2 文件 `plugin/`→`common/mcp-server/` 路径，与产品技能一致。
- `.dsh\im\AGENTS.md` 补充「代码在哪、数据在哪、回复照发 reply_md」的正确认知。

**思考过程泄漏/英文漏出（平台原生开关，非改产品）**

- 根因：飞书 bot `stepPushMode: live_cot` 会把模型 reasoning（CoT）实时流进飞书原生思考面板，且 bot 无 `replyContent` 过滤配置（默认全开）。
- 修复：在 `workspaces.json`（bot-workspace-store 文档）加 `replyContents` 字段，飞书 bot 关 `narration`/`thinking`、留 `tools`。这是平台 `@xmanrui/dsh-im` 的原生按 bot 回复内容过滤机制，最终答案（`reply_md`）永不受过滤。

**spec_check 失败原因人话化（flow-doc 源一并改，同步进包）**

- `scripts/spec_check.py` 两条 fail reason 由裸技术数组改人话：KCP 缺失报「第 2 章缺少…四列的关键风险控制点表格」；列宽偏离报「绩效指标表有 N 列宽偏离固定标准（列号：实际/标准 cm）第X列 a/b…」。
- 对客回复路径本就只报未过项名（`_selfcheck_block` 已过滤 reason），本次是把开发/日志侧也改人话。

**验收**

- `python -X utf8 tests/test_package.py` → `RESULT PASS (0 红)`（P-1…P-8）。
- `python -X utf8 packaging/sync_from_source.py --check` → `LOCK PASS`。
- flow-doc 源六道门禁相关项全绿（sandbox/errata/position/fact_check）。
- 部署态握手：16 工具、`data_root` 指向 `.dsh\im\process-expert-run`、`problems=[]`。

## 1.1.0 — 2026-12-11（重构为跨平台仓库：common/ 通用核心 + adapters/ 宿主适配，开发≠部署物理分离）

**目标**：把「可安装包」升级为「跨平台仓库」——通用标准核心（`common/`）零平台私有逻辑，平台私有只进 `adapters/` 与 `deploy/`；运行时数据/产物（`library/` `output/` `figures/`）物理移出开发仓库，只留空占位与 `.gitignore`。

**目录迁移（重命名 + 路径改，非逻辑改）**

- `plugin/` → `common/mcp-server/`（`server.py` ROOT 从 `parents[1]` 改 `parents[2]`，`APP/ENGINE/SKILL` 加 `common/` 前缀，`from adapters` 改 `from adapters.delivery`）。
- `app/` → `common/app/`、`engine/` → `common/engine/`、`skill/` → `common/skill/`。
- `adapters/{__init__,localfs,feishu}.py` → `adapters/delivery/`；新建 `adapters/doubao/`（manifest.yaml + mcp.json，纯配置）、`adapters/workbuddy/`（config.yaml 占位）。
- 新建 `common/schema/`、`common/templates/`（README 指向唯一事实源，不复制实体，守铁律 #5）。
- `_paths.py` docstring 同步修复（flow-doc 源一并改），`library/output` 定位从「包根」改为「数据根级」。

**打包/验收路径对齐**

- `packaging/sync_from_source.py`、`gen_tools_manifest.py`、`build_skill_zip.py` 路径映射改 `common/`。
- `tests/test_package.py` P-1…P-8 全部路径引用改 `common/`；保留单入口，`tests/README.md` 记录 mcp/skill/唯一源/反向 分层。
- `deploy/*.md`、`README.md` 内部路径、硬编码数字（14 工具 / PASS 47）改为引运行时事实源（`tools.json` / `flowaudit` 输出），消铁律 #9 漂移。

**运行时产物分离**

- `library/`（31M 真实流程数据/版本化 spec）、`output/`、`figures/` 物理移到 `C:/Users/blues/flow-expert-data/`（未来部署态 DATA_ROOT），不删除。
- 新增 `.gitignore`（数据根/构建产物/凭证/测试临时产物）。

**验收**

- `python -X utf8 packaging/sync_from_source.py --check` → `LOCK PASS`
- `python -X utf8 common/mcp-server/selftest.py` → `ok=true`、16 工具、`problems=[]`
- `python -X utf8 tests/test_package.py` → `RESULT PASS (0 红)`（P-1…P-8）

**下轮（独立）**：对齐 dsh 外部部署配置（`cordis.patch.yml` 的 `PROCESS_ROOT` + `DATA_ROOT`、`workspaces.json`），本轮未动。

## 1.0.5 — 2026-12-11（交付回复改为裸列表、友好度优先；自检数字只报未过项名）

**问题（第二轮实测）**：四段格式已生效，但回复仍有三处不友好：① markdown 表格在飞书渲染层列宽失控（章节列挤、内容列窄）；② 模型在 `reply_md` 之后仍自由追加散文并编造「24/24 全绿」（真实 73/75）；③ 自检未过项暴露列宽数组、表头签名、step 状态等工程痕迹。

**修正（友好度优先，回复是人机交互界面）**

- `reply-template.md` + `_render_reply_md()`：✅/❓ 两段由两列/三列**表格改为裸列表**（`• 章节：内容`），章节名作行首前缀、内容占整行宽度，宿主自适应，不依赖表格列宽。
- `_selfcheck_block()`：自检未过项**只报名称**（`待补：风险控制点完整、绩效指标列宽符合固定标准`），不再报技术 `reason`（列宽数组/表头签名/step3 状态）。
- `SKILL.md` 交付段升级为**铁律**：`reply_md` 之外禁止追加任何文字，最终答案只发 `reply_md` 这一条；模型不自估「全绿」。
- `_render_reply_md()` url 只认注册表 `registry.json`（删 `data/feishu_docs.json` 副本 fallback，消除双事实源 + 修 P-5 跨平台门禁的 `feishu-in-plugin`）。
- 工具面补 `set_reply_note`/`reply_render` 两个交付工具入 README/SKILL 工具表（14→16）。

**同步与数字收敛（铁律 #9/#10 尾巴）**

- README.md / SKILL.md / deploy 文档：工具数 14→16、判据 47→51、版本 3.1.2→3.2.0。
- `tests/test_package.py` P-8：CHANGELOG 只核对当前版本段（历史条目是当时的真实数字，不重写伪造历史）。

**验收**

- `tests/test_package.py`：`RESULT PASS (0 红)`（P-1…P-8）。
- `plugin/selftest.py`：`ok=true`、16 工具、`problems=[]`。
- 端到端：`reply_render` 产出裸列表四段，无表格、无工程痕迹、自检数字 73/75 真实。

## 1.0.4 — 2026-12-11（交付回复改为程序化拼装，杜绝模型散文/thinking 泄漏）

**问题（飞书实测，两个平台同源）**：回复标题应为「《流程名》流程文件 + 在线文档短链接」，实际却混杂英文思考过程（`Now I'll write...`）、多段散文、两份文档（本地 Word + 在线）、表格不齐。根因是回复全靠模型按 prompt 自由生成，没有任何程序化硬闸——模型在长链路末端把 chain-of-thought 当正文吐、中英切换失败、自己加「本地稿已备好」这类模板没有的段，且自检数字靠模型编（实测「24/24 全绿」实为「22/24 有 2 项未过」的幻觉）。

**修正（方案 A：程序化生成回复，模型只转发不拼装）**

- `plugin/server.py` 新增 `set_reply_note(flow, completed, pending)`：模型把「本次完成／修改」「待澄清／确认」结构化写入 `data/publish_note.json`（按 flow 分键）。
- `plugin/server.py` 新增 `reply_render(flow)`：按 `references/reply-template.md` 四段确定性拼装 `reply_md`（标题＋在线文档链接／✅ 两列表格／❓ 三列表格／规范自检引用块）。
- `plugin/server.py` `doc_publish` 返回 `reply_md`（发布成功后程序拼装），模型把 `reply_md` 原文照发。
- 规范自检段改为程序化跑 `spec_check.py`（通过率）+ `flowaudit.py`（图形判据），数字真实、不写死、杜绝幻觉。
- `app/scripts/one_file_check.py` `visible_texts()` 适配按 flow 分键的新 publish_note 结构（仍兼容旧全局结构）。
- `skill/process-expert/SKILL.md` 交付段改为「回复是工具拼的不是模型拼的，把 `reply_md` 原文照发」。

**验收**

- `plugin/selftest.py`：`ok=true`、`problems=[]`、16 工具（新增 2 个）。
- `packaging/gen_tools_manifest.py --check`：`SURFACE PASS`（surface `bce0806fb8403489`，16 工具）。
- 端到端：`set_reply_note` → `reply_render` 产出四段 md，断言通过（无 thinking 泄漏、无英文、无本地稿、标题紧跟链接、自检数字 73/75 真实）。

**已知尾巴（第二阶段）**：spec_check.py 的 fail `reason` 文本仍偏技术化（列宽数组/表头签名），需人话化后再落对客回复。

## 1.0.3 — 2026-12-11（修复 MCP 工具 schema 导出为空 + 样本下游缺场景事件）

**问题（飞书 #1661）**：飞书回复标题应为「《流程名》流程文件 + 在线文档短链接」，实际却输出「docx 已重新生成并排队发送给你」的散文。根因是 MCP 工具 schema 全部导出为空 `{}`，模型拿不到 `doc_publish` 的 `url` 字段，只能脑补散文。

1. `plugin/server.py` `tool_surface()` 只认 `input_schema`/`inputSchema`，而 MCP 2.x 工具对象用 `parameters` 属性存 schema → 14 工具 schema 全部导出空。兜底补 `parameters` 属性 + pydantic/dict 归一化。
2. `plugin/server.py` `doc_publish` 描述强化：明确「返回 `url` 字段＝回复标题链接，不自编散文」。

**附带修复（selftest 红项收敛）**

- `tests/probes/sample_flow.json`：下游接口 `D1`（band=down）直连 `AND2`（and 汇合符），缺下游场景事件六边形，触发判据 A49「下游必经场景事件(hex)」报红（`AND2->D1(and)`）。补 `HXD` 节点（hex，iface=down）并拆边为 `AND2→HXD` + `HXD→D1`，对齐真实 spec `3.2-员工调动.json` 的对称形态。

**验收**

- `plugin/selftest.py`：`ok=true`、`problems=[]`（figure_bind 从 pass=50 fail=1 收敛到 pass=51 fail=0）。
- `packaging/gen_tools_manifest.py --check`：`SURFACE PASS`（surface `32f608c52c843106`，14 工具）。
- MCP stdio 协议下 `doc_publish` 暴露 5 参数（docx/flow/version/backend/rebind）+ url 指引，schema 非空。

## 1.0.2 — 2026-12-09（修复流程图规范落盘断链）

**问题（飞书实测）**：文件库缺 `figures/3.2-员工调动流程.png` 规范文件名，自检 17/18。根因是两层断链：

1. 引擎 `fg_render.py` 的 `_render_draw_labels` 误 `return png, routes`（应为 `return png`），使 `render()` 返回的 `png` 实际是 `(路径, 走线)` 元组；`flowgen.py` 下游 `os.path.basename(png)` 直接抛 `TypeError`，导致「出图后拷规范名」这一步从未成功。
2. 工具层 `figure_build` 只生成、不绑定：既没有「审计 PASS 后拷成 `3.2-<L4>.png`」这一步，`figure_status` 也只认通配，于是规范文件名既无人产出、又可能被误建成目录。

**修正**

- `engine/pelint-flow/fg_render.py`：`_render_draw_labels` 改 `return png`（删除死代码 `return png, routes`）。
- `engine/pelint-flow/flowgen.py`：新增 `canonical_name()`，出图后自动产一份 `3.2-<L4>.png`（L4 来自 `spec.meta.name`，缺失则回退 `3.2.png`）。
- `plugin/server.py` `figure_build`：flowgen 出图 → `figure_audit` 审计 `FAIL 0` → 绑规范图到 `app/figures/3.2-<L4>.png` 并落库 `library/<L4>/figures/`，返回 `bound`/`canonical_name`/`l4`/`audit_pass`/`audit_fail`。
- `plugin/server.py` `figure_status`：只把「是文件不是目录」的 `3.2*.png` 算绑定，误建目录被忽略；返回 `files` 列表。
- `plugin/probe.py`：新增 `figure_bind`/`figure_canonical` 两条可失败检查——`figure_build` 后规范文件必须真实存在且是文件。
- `library/员工调动流程/tests/test_figbind.py`：由「手工 copy preview.png 兜底」改为「断言规范文件是文件不是目录 + flowgen 必须产出规范名」两条回归，锁死此缺陷。

**清理**

- 清掉 `app/figures/`、`library/员工调动流程/figures/` 下被误建的 `3.2-员工调动流程.png/` 目录与散落的 flowgen 中间件，重新用修复后的 `figure_build` 规范落盘（`3.2-员工调动流程.png`，45/0 审计通过）。

**验收**

- `tests/test_package.py`：`RESULT PASS (0 红)`（P-1…P-8）。
- `plugin/selftest.py`：`ok=true`、22 项握手全过（新增 `figure_bind`/`figure_canonical`）。
- `test_figbind.py`：2 项回归全过。
- `figure_status`：`bound=true`，规范文件为真实文件。

## 1.0.1 — 2026-12-09（验收加固，工具面不变）

**新增**

- `plugin/tools.json` + `packaging/gen_tools_manifest.py`：工具面快照由 `plugin/server.py` 的 `@mcp.tool()` 注册表导出，`--check` 漂移即红；自检、部署验证、文档数字门禁统一读它，不再手写 14 与工具名单。
- `plugin/probe.py`：按宿主真实参数拉起 stdio，走 initialize → tools/list → tools/call；用库根、库文件数、`server.py` sha256、`surface_sha256` 做不可伪造取证，并覆盖中文往返、拒绝覆盖、相对/绝对路径穿越、落盘与清理。
- `plugin/selftest.py` 重写为四段：静态编译、清单比对、真实握手（20 项）、空根反向对照；`PROCESS_ROOT` 指到空目录时工具面必须不变、库文件数必须归零。
- `capabilities` 增补 `surface_sha256`、`package.server_sha256`、`library.file_count/fingerprint`，供宿主做任务型验收。
- `tests/test_package.py` 增 P-8：工具数、引擎版本、审图判据数与 `tools.json`/实际审计结果一致；P-4 改为正向全过 + 反向部分红 + 检查集总数一致，不再硬编码 `(45,0)`。
- `deploy/install_hermes.py`：`verify` 从真实 profile 配置读 `command/args/env` 拉起探针并与清单比对，`check`/`install` 的工具数、版本、技能文件数均改为推导值。

**修正**

- `write_process_doc` / `save_review_report` 以 `newline=""` 落盘，字节与入参一致，避免 Windows 把 `\n` 改成 `\r\n`。
- `sync_from_source.py --check` 去掉硬编码引擎版本，改由锁内版本驱动。
- 部署文档的冒烟从「你有哪些工具」改为任务型取证（库根 / 库文件数 / 面指纹 / 中文读写 / 空根对照），并写明运行时配置优先于发布目录。

**验收**

- `plugin/selftest.py`：`ok=true`、20 项握手全过、空根库计数 0。
- `tests/test_package.py`：`RESULT PASS (0 红)`（P-1…P-8）。
- 新增门禁均可注入违规判红：清单漂移、工具面不一致、空根指错、文档数字漂移。

## 1.0.0 — 2026-12-08

首个跨平台包（豆包工作 / WorkBuddy / OpenCode 同一形状：技能 + MCP 连接器）。

**新增**

- 方法层 `skill/process-expert`：定位卡 + 开工三问、14 工具表、六步流水线、md 五段回复；13 篇 references。
- MCP 连接器 `plugin/server.py`：14 个工具，兼容 MCP SDK 2.x（`MCPServer`）与 1.x（`FastMCP`）；stdio / streamable-http 双传输。
- 交付层 `adapters/`：`localfs` 默认后端 + 可选 `feishu`；`registry.json` 渠道无关，一条流程一条；换后端需显式 `rebind`。
- 打包与锁：`packaging/sync_from_source.py`（同源同步 + `engine.lock` 哈希）、`build_skill_zip.py`、`opencode.json.example`、连接器配置样例。
- 验收 `tests/test_package.py`：P-1…P-7，含反向验证（合规样本必过、变异样本必红）。
- 部署文档：`deploy/豆包工作.md`（WorkBuddy 同入口）、`deploy/OpenCode.md`。
- Hermes 飞书部署：`deploy/Hermes-飞书.md` + `deploy/install_hermes.py`（体检 / 备份 / 装技能与 MCP / 验证 / 停旧件 / 回滚；文本级改 YAML，保留注释与行尾）。

**同步与修正**

- `app/`（scripts/spec/assets/data/docs）与 `engine/pelint-flow/` 从唯一源同步；包内不再维护第二套判据。
- 修 Windows GBK/UTF-8 子进程编码：`sandbox_test.py`、`errata_check.py`、`feishu_sync.py`。
- 修版本漂移：引擎 `SPEC.md` → V3.1.0、`README.md` 44 → 四十五条判据（A01–A45）。
- 定位闸增加包内自包含回退：无宿主 profile 时使用包内 `app/skill`，`HERMES_HOME` 仅作可选回退。
- 技能引用去宿主耦合：`scene-sheet-spec.md` 改引 `references/reply-template.md`；技能/引用业务词与制度引用命中 0。

**验收**

- 四道现役门禁在包内副本全绿：`SANDBOX PASS` / `ERRATA PASS` / `POSITION PASS` / `SKILL PASS`。
- `plugin/selftest.py`：`ok=true`、14 工具、引擎版本 3.1.0。
- 合成流程：`flowgen` → `flowaudit` = `PASS 45 / FAIL 0`；反向变异 = 5 条红（A01/A05/A12/A18/A19）。
- 文档结构闸：合规 `pass:true`；删「流程绩效指标」页签 → `pass:false`、退出码 2。

---

## 开发里程碑记录（过程，非发布版本）

> 以下是本轮重构过程中的逐轮里程碑。tag 用 `v4.x`~`v6.x` 是为了标记每轮定版，
> **不改变产品版本号**。对标「定版、发布 git」的实际发布版本见上一节。

### 6.11.0 — 2026-12-12（P-14 覆盖面 31→46 脚本 + 5 个 adapters 包）

**主线**：判据的**覆盖面**比准确性更容易被忽略——范围窄了，查得再准也挡不住范围外腐烂。

- P-14 原只扫 `common/app/scripts`（31 个），漏掉引擎 11 个、连接器 4 个、adapters 5 个包
- 扩到全部：46 个脚本 + 5 个包，当前全部安全
- adapters 是包（相对 import），按包名导入；直接 import 子模块名会报错，那是调用方式不对
- 反向验证三处（引擎/连接器/adapters 各注入 import 期异常）全部正确判红并点名模块
- 顺带修判据自身 `env` 未定义的 NameError

### 6.10.0 — 2026-12-12（迁移完整性规则化：P-16）

**主线**：前三轮排查出的问题同一个病根，散落多脚本、三副面孔。不再逐个找，改为全仓规则扫。

- `fact_check` 永远「实态推不出」、`fig_pixel_check` 永远「读不到颜色常量」、
  `_refresh_figure` **静默跳过一直交付旧图**（最危险：不报错）
- 新增 P-16：扫 `tools/pelint-flow`（三种真实写法）、已改名/删除文档、旧布局路径
- 判据调两轮：只匹配 `_HOME` 时注入 `skill_home()` 版本判不出来（假绿）
- 豁免：标注「兜底/迁移前布局」的候选、注释里的历史陈述、唯一源位置、判据自身 RULES 块
- 顺带修 `spec_sketch` 的设计文档引用；全仓 46 个 py import 零失败

### 6.9.0 — 2026-12-12（交付旧图）

**主线**：图刷新路径停在迁移前，出稿一直在发旧图。

- `_refresh_figure` 与 `fig_pixel_check` 都只找 `skill_home()/tools/pelint-flow`
- 找不到时 `_refresh_figure` 打印「跳过」并继续出稿 → 实测 spec 22:23、图 22:21，交付旧图
- 改为「自脚本目录向上找到含 `common/engine/pelint-flow` 的目录」，旧布局兜底
- 重渲包内 12-10 的旧图（767047 → 804638 字节）
- P-3 纳入 `fig_pixel_check`，并解决 figures 未拷、E99 时间戳错位两处环境缺件

### 6.8.0 — 2026-12-12（fact_check 从未跑通）

- `fact_check` 内部路径停在迁移前，引擎数与版本恒为空，**永远无法通过**
- 修好后立刻抓到 `DESIGN.md:32` VERSION=3.1.4（实际 3.2.0）
- 连带修 `errata_check` 的 E97 判据：其要求的 `architecture-review.md` 已改名
- P-3 纳入 `fact_check`

### 6.7.0 — 2026-12-12（SKILL.md 承诺的四表勾连一条都没实现）

- SKILL.md 写「四表勾连由 doc_validate 的主键与表头校验兜住」，实测把 KPI 责任角色
  改成不存在的名字，`validate_structure` 照样 `pass:true`；全仓无跨表校验
- 实现 `_check_cross_tables()`：3.1 列头与 5 章 L5 编号双向齐全；6 章 KPI 角色须在 4 章角色表
- 新增 P-15 正反双向验证

### 6.6.0 — 2026-12-12（脚本 import 副作用 + 哈希锁混入运行时产物）

- 5 个脚本 import 即执行：`cmp_support`/`fill_support`/`dump_feishu_tables` 取 token、
  `validate_structure` 跑 main、`render_docx` 跑引擎
- 哈希锁把 `output/` `rendered/` `figures/` 当包装产物，跑测试就「漂移」；一并排除后 60→56 项
- 新增 P-14

### 6.5.0 — 2026-12-12（文档检查扩到全部 31 份）

- P-9 只查 9 份顶层文档，仓库有 31 份 md；技能 references 13 篇从未被扫过
- 扩展后抓到 `common/schema/README.md` 引用不存在的 `deploy/install_hermes.py`
- 判据调四轮（15→4→2→0 处误报），最后改为按整行判断才可靠

### 6.4.0 — 2026-12-12（设计文档纳入数字校验）

- `DESIGN.md` / `DESIGN-v2.md` 不在 P-8 名单里，于是写着「14 工具」「16 工具」而实际 17
- `DESIGN.md` 还写着 VERSION=3.1.4（实际 3.2.0）
- 修法：工具数与版本改为「以 capabilities / tools.json 为准」；DOC_FILES 纳入两份设计文档
- 判据收窄：带「现役/上一代/迁移前」历史标记的行是当时快照，豁免

### 6.3.0 — 2026-12-12（复盘提炼补齐：第 5 条铁律）

- `RETROSPECTIVE.md` 停在十轮前，后八轮发现一条没进
- 新增第八节：八轮靶子与战果、共同根因（验证的是「我以为的」环境）、
  **第 5 条铁律「产物必须被执行过才算存在」**
- 第七节飞书结论更新：产物级实测已完成；对话触发需真人（平台防自环，源码确证）

### 6.2.0 — 2026-12-12（发行包可真正装配 + PLUGIN_ROOT 语义）

- `agent-plugins` 包不含服务本体，`${PLUGIN_ROOT}` 指完整仓库根，但包内无一字说明
- 实测：包单独解到临时目录启动 → 找不到 server.py
- 包内加 README 写明包含/不包含什么、三步装配、解压即用请改用 connector.json
- 新增 P-13：解包后按 mcp.json 真的装配一次

### 6.1.0 — 2026-12-12（跨平台包可移植性）

- `agent-plugins/**/mcp.json` 的 `command` 写死本机绝对路径，
  同文件 `args`/`cwd` 却用 `${PLUGIN_ROOT}` 变量——自相矛盾
- 改为裸解释器名 `python`；P-12 校验包内无本机路径

### 6.0.0 — 2026-12-12（技能包统一）

- 两个打包器产出两套包名两种结构：`emit.py` 出 `*-skill-<ver>.zip`（SKILL.md 在根），
  `build_skill_zip` 出 `process-expert-<ver>.zip`（条目在 `process-expert/` 下）
- 宿主校验只认后者；版本来源一个读 CHANGELOG、一个读 `engine.lock` 的**引擎版本**
- 统一：条目都在 `process-expert/` 下、包名对齐、版本同读 CHANGELOG；新增 P-11

### 5.9.0 — 2026-12-12（README 快速开始可执行）

- 按 README 第 2 章在干净 clone 执行，第 3 步报 P-1 锁漂移
- 根因：`common/engine` 等是唯一源同步产物，首次状态与 `engine.lock` 对不上，必须先跑 sync
- README 漏了这一步；补 README / tests/README / deploy/豆包工作 三份文档
- 新增 C-7：按 README 命令序列真跑一遍

### 5.8.0 — 2026-12-12（版本库自足性）

- 只用 git 追踪的文件 + `packaging/examples` 补数据跑出稿 → `KeyError: 'placeholder'`
- 根因：示例数据 `figure` 字段是 `{file,caption}`，产品期望 `{type,path,placeholder}`，
  示例**从未被真正跑过**
- 修示例数据 + 产品侧缺字段给默认值；新增 C-6

### 5.7.0 — 2026-12-12（干净 clone 验证）

- 首次真正检验「库是否完整」，一跑就抓到 `.gitignore` 的裸 `_*.py` 规则
  误伤 `_paths.py` 与两个 `__init__.py`，3 个源码文件从未进库
- clone 下来直接 ModuleNotFoundError / ImportError
- 新增 `tests/test_clean_clone.py`（C-0..C-5）

### 5.6.0 — 2026-12-12（后端参数语义）

- `get_backend(name, root, app)` 两个参数语义从未写清；
  修 feishu 时改了第一参数，localfs 产物就落进开发仓库
- 写死语义：root=代码根、app=数据根；localfs 产物目录 `root/output` → `app/output`

### 5.5.0 — 2026-12-12（测试隔离生产状态）

- 跑 `test_real_world` 后生产注册表 URL 被写成 `<代码根>/output/`
- 根因：`doc_publish` 的 `DATA`/`DAPP` 是 import 时锁定的模块级常量
- R-9 改为独立子进程 + 临时数据根（`importlib.reload` 无效，DATA 已求值）

### 5.4.0 — 2026-12-12（飞书实测经 MCP 工具闭环）

- `get_backend` 第一参数传错，经 MCP 工具调 `doc_publish(backend=feishu)` 必然报「未安装」
- 上一轮只在独立脚本里直接调后端，绕过了 `doc_publish`，没暴露
- 修后 `ok=True`，`sync.mode=patch`，在线文档 6/6

### 5.3.0 — 2026-12-12（与基准七段对齐 + 差异白名单）

- 逐维度逐单元格核查：七段一级标题一致、四表尺寸一致、表 1/2/4 单元格差异 0
- 已知差异（图片 / 段落数 / 一张附录表 / 表 3 两处）全部经判据裁定为正确修正
- R-6 升级：硬约束七段+链接+页面节；差异白名单只允许四类

### 5.2.0 — 2026-12-12（飞书在线文档产物级验收）

- 新增 `tests/probe_feishu_doc.py`：D-1..D-6 全部走飞书 API 读回
- 标题 / revision / 500 块 / 7 标题块 / 190 表格块 / 正文完整

### 5.1.0 — 2026-12-12（feishu 后端首次跑通）

- `doc_publish` 默认走 localfs，`feishu` 后端**从未被真正调用过一次**
- 实调连环暴露：路径错位、凭证从未落到 `host_paths` 能读的位置、`_sft.TOK` 改名漏改
- 修完首次发布成功，拿到真实的在线文档链接

### 5.0.0 — 2026-12-12（发射物层：发布物长期是旧版）

- `dist/v3` 的 SKILL.md 停在 11536 字节（源已 13717），zip 停在 1.1.1 / 3.0.0
- 后果：用户装的是旧包，而所有测试全绿——发布物没人校验
- 新增 P-10，且干净 clone 下**现场生成**再校验（跳过等于没测）

### 4.9.0 — 2026-12-12（清理失效引用）

- `ARCHITECTURE-PRINCIPLES.md` 提到已删的 `check_magic_numbers.py`；
  `reverse_delivery.py` 注释称验证已删的 `check_delivery_determinism.py`
- 新增 P-9；判据调四轮才准（85 → 21 → 10 → 0 处误报）

### 4.8.0 — 2026-12-12（17 个工具全量实测）

- 宣称 17 个工具，实际只验证 8 个；另外 9 个从未实测过
- 新增 `tests/test_tools_all.py`：逐个真调一次并验证返回契约
- 流程库测试用临时根，不污染生产

### 4.7.0 — 2026-12-12（飞书实测最终结论）

- 平台侧全部打通；`reply_md` 用 post 发到飞书再读回，21 段落未失真
- app 身份发消息不触发渠道：`bridge.mjs #accept` 在 `senderOpenId === botOpenId` 时丢弃
- 6 条排除路径全部记录在 `FEISHU-LIVE-TEST-STATUS.md`

### 4.6.0 — 2026-12-12（R-11 规范自检与图形审计纳入验收）

- spec_check 与图形审计此前跑在测试体系之外，靠人工看
- 纳入后 11 项全绿；过程中修掉「`spec_check` 成功时输出里没有 `ran` 字段」的判据错误

### 4.5.0 — 2026-12-12（三个「明明做过却报没做」的缺陷）

- 图形审计读 `DATA/output/figure` 而实际在 `DATA/figures` → 永远「目录不存在」
- `spec_check` 只认 `rendered/` 不认 `output/` → 自检永远跑不起来
- 附录用 Heading 占了一级标题 → 七段结构判定失败
- 修后 spec_check 22/24 → 23/24，一级标题 8 → 7

### 4.4.0 — 2026-12-12（判据自查：从「检查存在」到「检查正确」）

- R-1/R-2/R-3/R-5/R-8 只查「出稿了、章节齐、表格数>=4」，文档内容空/错位照样绿
- 新增 `_content_ok`（5 条内容正确性校验）+ R-10 判据自检（3 种坏样本必红）

### 4.3.0 — 2026-12-12（R-6 图片判据从比尺寸升级为比内容）

- R-6 只比图片 EMU 显示尺寸，图完全换了照样报「七维一致」
- 改为 sha256 内容哈希后立刻报红；用 `figs.check` 裁定：基准把上游挂在 001 是错的
- R-6 定为：六维硬对齐，图片语义交判据裁定

### 4.2.0 — 2026-12-12（图形判据 51/51）

- 修三个自己引入的图形缺陷：A51 缺 `band:down`、A16/A17 连线交叉、A30 出度=2
- 配套修图文对账：001 的【上游流程】标记移到 018（战略调配的真正入口）

