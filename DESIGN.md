# 流程专家 · 跨平台包设计（v1.0）

> 状态：设计定稿（待实现）｜日期：2026-12-08｜依据：`PRD.md` v2.0.0、`qa.md`、`test-scripts.md`、现役 `projects/flow-doc/`、`tools/pelint-flow/`、上一代 `deliverables/process-expert-doubao/`。
> 本文只记「决定与理由」。判据细节不复制，避免双源漂移；引用 PRD 编号即可。
>
> **注意：本文件为 v1 定稿，其中路径（`plugin/`、`app/`、`skill/`、`engine/`）为迁移前布局。**
> 迁移后布局见 [`DESIGN-v2.md`](DESIGN-v2.md)（跨平台仓库架构重构，`common/` + `adapters/`）。

---

## 1. 一句话目标

把现役 Hermes/飞书绑定的「流程专家」，做成**一份技能 + 一个 MCP 服务**的可安装包：同一套判据、同一套生成器、同一套沙箱，换宿主只换安装方式，不换逻辑。

## 1.5 工作区粒度：单流程（设计约束）

**决策**：一个数据根只装一条流程（一份模板 + 一套数据 + 一张图 + 一条注册表条目）。

**理由**：模板 `assets/流程文件模版.xlsx` 的四张表本身就是业务流程的载体，
不是空壳格式。把多条流程塞进一个数据根，会出现「图是甲、表是乙」的错配，
而这在产出物里极难自查——评审人只会看到一份看起来完整的错稿。

**代价**：想同时管多条流程，要各建一个数据根。

**守卫**：`render_docx` 在真出稿时校验「流程名词干是否出现在模板活动里」，
不匹配就告警。这是 2026-12-13 实测第二条流程时补上的——
此前没有这道校验，错配会静默发生。

## 2. 平台事实（已核实，不是推测）

| 平台 | 扩展形态 | 证据 |
|---|---|---|
| 豆包工作 / WorkBuddy | 技能（上传 `SKILL.md` 目录或 zip，YAML 的 name/description）+ 自定义连接器（STDIO 或 HTTP，填运行命令/参数/环境变量）+ 可选「工作伙伴」包装 | `deliverables/process-expert-doubao/部署手册.md` §1、§3；豆包官方文档（2026-11-02 / 11-06） |
| OpenCode | 技能目录（`SKILL.md` + `references/`）+ `opencode.json` 里配 MCP（local/remote） | 本机 `.config/opencode/opencode.json` 现状 |
| 任意 MCP 客户端 | `server.py` 走 stdio，或 `MCP_TRANSPORT=http` 走 streamable-http | `plugin/server.py` 双传输已实现并实测 |

**结论：豆包工作与 WorkBuddy 是同一入口，不是两个平台。** 交付物因此只需两种安装说明（豆包 / OpenCode），通用 MCP 客户端自动覆盖。

## 3. 两条血统，各取什么

| 血统 | 有什么 | 取什么 | 不取什么 |
|---|---|---|---|
| 上一代 `process-expert-doubao`（2026-11） | 跨平台部署已实测：skill zip、STDIO 连接器、5→20 个流程库工具、`verify_connector.py`、部署手册 | 部署形态、连接器字段与三个坑、流程库 5 工具、`MCP_TRANSPORT` 双传输 | 旧的 12 段模板与旧判据；与现役 47 判据冲突的方法层内容 |
| 现役 `projects/flow-doc` + `tools/pelint-flow`（2026-12） | 49 判据引擎 v3.1.4、docx 生成器、6 个 flow-doc 工具、四道提交前自检、合成沙箱、错题集 91 条、定位闸 | 全部判据与生成器、四道质量自检、沙箱与反向验证、references 方法层 | 对 Hermes 渠道/飞书注册表的硬编码；对宿主插件的依赖 |

**铁律：现役 `flow-doc` 仍是唯一事实源。** 跨平台包不手写第二份判据，由 `packaging/sync_from_source.py` 从唯一源同步并写 `engine.lock`（版本+哈希），同步后校验 `VERSION`（以 `engine.lock` 实际值为准，不在此写死）、`fa_checks_b.py` 含 A49。

## 4. 目标架构（四层，依赖单向）

```
┌─────────────────────────────────────────────┐
│ skill/process-expert  方法层（模型读）        │  SKILL.md + references/（诊断/编写/审视/九阶段）
├─────────────────────────────────────────────┤
│ plugin/server.py      接口层（MCP）        │  stdio / http；只做参数校验与调度（工具数见 tools.json）
├─────────────────────────────────────────────┤
│ app/                  程序层（判据+生成器）    │  从 flow-doc 同步：scripts/ spec/ assets/ data/
│ engine/pelint-flow    图形层（47 判据）       │  从 tools/pelint-flow 同步
├─────────────────────────────────────────────┤
│ adapters/             交付层（可插拔）        │  localfs（默认）/ feishu（可选）
└─────────────────────────────────────────────┘
```

- **方法层**决定「怎么想」，**程序层**决定「过不过」，**接口层**只转发，**交付层**决定「发到哪」。
- 模型永远不直接改生成器；与现役 `SKILL.md` 的分工一致。

## 5. 工具面（14 个，超集，不丢能力）

| 组 | 工具 | 来源 |
|---|---|---|
| 流程库 | `list_process_docs` `search_process_docs` `read_process_doc` `write_process_doc` `save_review_report` | 上一代 5 工具，保留 |
| 出稿流水线 | `doc_build` `doc_validate` `link_check` `link_render` `figure_status` `doc_publish` | 现役 6 工具，保留 |
| 图形引擎 | `figure_build`（flowgen）`figure_audit`（flowaudit，回 `pass/fail` 两整数） | 现役引擎，补成工具 |
| 元信息 | `capabilities`（返回工具清单/版本/后端，替代一切写死数字，AC-17） | 新增 |

`selftest` 不做成工具，做成 CLI（`python plugin/selftest.py`），因为连接器拉起时要能在没有会话的情况下判绿。

## 6. 交付层：默认本地，飞书可选

**问题**：现役把「生产只在飞书」写成最高原则（PRD G-1 / AC-10 / AC-11），与「跨平台可安装」直接冲突；且这正是搬到豆包就失能的根因。

**决策**：把「渠道独占」抽象为「**一条流程绑定一个记账渠道**」（bound channel）。

| 现役 | 跨平台包 |
|---|---|
| 非飞书渠道 `channel_guard` 直接拒绝 | `doc_publish(backend=...)`：`localfs` 默认，`feishu` 可选；**同一流程一旦登记渠道，换渠道需显式 `rebind` 并留痕** |
| 飞书是唯一交付物 | 交付物 = 文档（docx）+ 注册表条目；飞书只是其中一种「在线化」后端 |
| 注册表 `data/feishu_docs.json` | `data/registry.json`（渠道无关）；飞书后端另存 `doc_token` |
| 卡片交付 | **md 五段交付**（现役 2026-12-07 已改，卡片退役）——保留现役写法 |

这样保留了 G-1 的**本意**（防止一条流程两处生产导致双源漂移），去掉了「只许飞书」的平台绑定。

## 7. 文档冲突的裁定（用户已授权）

| 冲突 | 裁定 | 理由 |
|---|---|---|
| PRD/handoff 说「五工具」，实测 6 个 | 以 6 个为准，工具数一律由 `capabilities` 返回 | PRD §1.5 已自认，AC-17 |
| `spec_check` 分母 15/18 | 以 `add()` 实测为准，不写死 | AC-13 |
| 引擎 44 vs 45 判据；`SPEC.md` 仍 V2.12 | 以 `fa_checks_a/b/c.py` + `flowaudit` 实测为准；修 `SPEC.md` 到 3.1.2（补 §21 多角色协同 A46/A47） | AC-22/AC-24，QA G3 |
| 卡片交付 vs md 五段 | 保留现役 **md 五段**，删除一切卡片断言 | 2026-12-07 定，卡片已退役 |
| 诊断 12 段 vs 七段骨架 | 以现役七段（AC-1）为准 | 结构焊在生成器里 |
| 「生产只在飞书」vs 跨平台 | 见 §6，改「绑定单一渠道」 | 保留本意、去掉绑定 |

## 8. 包布局

```
flow-expert/
  README.md  DESIGN.md  LICENSE  CHANGELOG.md
  skill/process-expert/{SKILL.md,references/}
  plugin/{server.py,selftest.py,连接器配置.json,连接器配置.example.json,requirements.txt}
  adapters/{__init__.py,localfs.py,feishu.py}
  app/                  # 从 flow-doc 同步（scripts/spec/assets/data 模板）
  engine/pelint-flow/   # 从 tools/pelint-flow 同步
  packaging/{sync_from_source.py,build_skill_zip.py,engine.lock,opencode.json.example}
  tests/{test_package.py,probes/}   # 反向验证探针
  deploy/{豆包工作.md,OpenCode.md}
```

**随包发布 vs 留在本地**：模板 `assets/*.xlsx` 随包；真实流程数据（`data/doc_content.json`、`data/feishu_docs.json`、`data/links.json`、已出图）**不随包**，包内只放 `data/*.example.json` 与 `spec/sandbox_*`。

## 9. 验收（本包自己的判据，先落盘）

| 编号 | 判据 | 落点 |
|---|---|---|
| P-1 | `engine.lock` 的 VERSION/哈希与唯一源一致（版本号以 lock 实际值为准，不在此写死）、`fa_checks_b` 含 A49 | `packaging/sync_from_source.py --check` |
| P-2 | `python plugin/selftest.py` 退 0，且能从 `server.py` 解析出的工具名 ≥14 | `tests/test_package.py` |
| P-3 | 四道质量自检在包内 `app/` 上全绿 | `tests/test_package.py` |
| P-4 | 反向验证：删一个必红变异、改一个合规样本，`figure_audit` / `doc_validate` 必须判红 | `tests/probes/` |
| P-5 | 运行时层（`plugin/`、`adapters/`、`skill/`）`grep` 宿主插件名为 0；`feishu` 只允许出现在 `adapters/feishu.py` 与 `app/scripts/feishu_sync.py`，`plugin/` 内零飞书字眼 | `tests/test_package.py` |
| P-6 | 同一流程第二次 `doc_publish` 是就地更新（localfs 覆盖同名、feishu `mode=patch`），注册表仍只 1 条 | `tests/test_package.py` |
| P-7 | `skill/process-expert` 与包内 `app/skill` 逐文件哈希一致（同步闸） | `tests/test_package.py` + `packaging/sync_from_source.py --check` |

P-3 在 `tests/.tmp_run/app` 的包内副本上跑，技能侧装到 `tests/.tmp_run/hermes/...`（临时 home 仍在包内）；自检脚本对 `HERMES_HOME` 只做**可选回退**——宿主目录不存在时，定位闸自动落到包内 `app/skill`，因此安装后无需外部 Hermes profile 也能跑闸。`app/scripts` 中几个运维/自检脚本仍保留 `HERMES_HOME` 变量名以兼容源码仓库，不构成必需依赖。

## 10. 迁移与回滚

- 不动现役 `projects/flow-doc/` 的语义；已修 Windows GBK 子进程编码与 `SPEC.md`/`README.md` 版本漂移（3.1.3 / 49 条）。
- 包由同步脚本生成，可随时 `--check` 对比；不同步即报警，不静默。
- 回滚点：同步前 `*.bak-auto-<ts>`；`dist/` 每次重建清空。

## 11. 明确不做

- 不做 BPMN/仿真/流程挖掘（PRD §5.1）。
- 不在包里重建第二套判据。
- 不把飞书凭证打进包。
- 不为任何一条具体流程写死业务词（定位闸 P-5 守）。
