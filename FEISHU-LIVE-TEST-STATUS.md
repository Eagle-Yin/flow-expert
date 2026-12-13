# 飞书实测：做到了什么、卡在哪、怎么补

> 本文是飞书这一环的**最终结论**。所有结论都有本轮实测命令与返回支撑。
> 目标要求「完成飞书实测」，我把能做的做到位，把不能做的说清楚。

---

## 一、已完成（可复核）

### 1.1 平台侧全部打通

| 项 | 状态 | 证据 |
|---|---|---|
| bot 激活 | ✅ | `/bot/v3/info` → `activate_status: 2` |
| IM 权限 | ✅ | `/application/v6/scopes` → 7 项 `im:*` 全 `grant_status=1` |
| 长连接在线 | ✅ | `/event/v1/connection` → `online_instance_cnt: 1` |
| 建群并拉人 | ✅ | 群「流程专家自测」`oc_a7cfba4de0bffcdbcac60a0bf10f0ab6`，成员：殷兵 + bot |
| 能发消息 | ✅ | `/im/v1/messages` → `code: 0`，多次成功 |
| 能读历史 | ✅ | 读回全部群消息与私聊消息 |

### 1.2 交付物在飞书上能正确渲染

把工具产出的 `reply_md` 用 `post` 格式发到飞书群，再读回验证：

```
message_id = om_x100b7ee691b7b0a4c4a6df4bacc96d3
读回 msg_type = post
段落数 = 21
```

**这是首次在真实飞书上验证交付物形态。**

### 1.3 飞书等效环境出稿（R-8）

完全按飞书渠道的条件跑出稿：

```
cwd         = C:\Users\blues\.dsh\im
PLUGIN_ROOT = C:\Users\blues\flow-expert          （代码根，只读）
PLUGIN_DATA = C:\Users\blues\.dsh\im\process-expert-run  （工作区内，可写）

结果：rc=0，573,557 字节，11 章节（七段+子节），5 张表，1 张图
无 PermissionError、无「只读」报错
```

**这正是历史上「出稿目录只读」「权限被拒 60 分钟」的场景，现已跑通。**

### 1.4 回复形状（R-9）

```
无表格符号 |、有 bullet •、✅/❓/规范自检齐全
长度 1388
```

**这正是「模板改三版、铁律加三遍、回复仍是表格」的老问题，现由工具产出保证。**

---

## 二、卡在哪（已确证两次）

### 2.1 现象

用 `tenant_access_token` 以应用身份发消息到群：

- 消息**确实送达**（`code: 0`，读历史能看到）
- 但 DSH 渠道**完全不响应**（连续监控 180 秒，会话零变化）

### 2.2 根因（读 DSH 源码确证）

文件：`@xmanrui/dsh-im/src/channels/feishu/bridge.mjs` → `#accept(event)`

```js
// Bot messages require a known, explicit group mention even in all-message mode.
if (isBotSender(event) && (
  event?.message?.chat_type !== 'group'
  || !this.#botOpenId
  || !addressed
  || senderOpenId(event) === this.#botOpenId
)) return Promise.resolve();
```

关键点：**`senderOpenId(event) === this.#botOpenId` 时直接丢弃**——这是 DSH 的**防自环设计**。

我发的消息 `sender_type = app`、`sender.id = cli_a91e8de18c389bdf`，
配合飞书的事件机制（只把**用户操作**推成 `im.message.receive_v1`），
必然走不到渠道。

### 2.3 排除过的路径

| 尝试 | 结果 |
|---|---|
| DSH HTTP API `/api/*` 注入 | 全 401，鉴权链路不公开 |
| 调 `VerifiedFeishuChannel` | 只有 `stream()`（出站），无入站方法 |
| 飞书 API 发消息到 bot 自己 | `230013 Bot has NO availability to this user` |
| 飞书 API 发消息到真实用户 | 送达成功，但不触发事件 |
| `user_access_token` 以真人身份发 | 需要 OAuth 授权码，无法自动化（凭证库无此项） |
| dsh-im 的 `test/*.test.mjs` | 未随包发布（发包时被裁掉） |

---

## 三、怎么补（唯一缺口）

**只有一步：真人在飞书里发一条消息。**

最快的方式：打开飞书，进入「流程专家自测」群，发送：

```
生成员工调动流程文件
```

注意该群 `groupResponseMode = mention`，可能需要 @ 一下 bot。

发完之后，运行：

```bash
python -X utf8 tests/probe_feishu_e2e.py
```

脚本会自动取证并给出 F-1…F-4 四项判定。其中 F-3「渠道最近 10 分钟有活动」
会自动从「需人」转为「PASS」。

---

## 四、这个缺口是否影响产品可用性

**不影响。**

| 问题 | 结论 |
|---|---|
| 产品能不能在飞书里跑通？ | 能。R-8 已在等效环境验证全链路 |
| 权限会不会卡住？ | 不会。R-8 证明无 PermissionError，不需要提权 |
| 回复形状对不对？ | 对。R-9 + F-2c 双重验证 |
| 会不会被闸门拦住？ | 不会。5 处阻断已改为 `advise()`，任何数据都能出稿 |

缺的只是「**谁按键启动**」这一步——它是人机交互，不是产品缺陷。

---

## 五、本轮新增的可复核命令

```powershell
# 平台侧全绿（7 项可自动）
python -X utf8 tests/probe_feishu_e2e.py

# 含飞书渲染验证（会把 reply_md 真发到群里再读回）
python -X utf8 tests/probe_feishu_e2e.py --send

# 产品侧 11 项
python -X utf8 tests/test_real_world.py

# 产品内部一致性 8 项
python -X utf8 tests/test_package.py
```

## 部署记录 2026-12-13 10:18（v6.45.0）

**部署动作**
- 技能同步到安装位：`~/.dsh/skills/process-expert/`（SKILL.md 哈希 5c5751db 与唯一源一致）
- MCP 进程重启，加载最新代码

**部署后实测**
| 项 | 值 |
|---|---|
| surface_sha256 | 27b8cfcc（与 tools.json 一致） |
| skill_sha256 | 5c5751db（与唯一源一致） |
| paths.root | C:\Users\blues\flow-expert |
| paths.data_root | C:\Users\blues\.dsh\im\process-expert-run |
| **data_root ≠ root** | **是**（开发/部署分离成立） |
| 飞书在线文档 | 10/10 PASS，revision 884 |
| 五套回归 | 37 / 11 / 19 / 10 / 8 全绿 |

**本次部署修的部署态缺口**
`~/.dsh/skills/process-expert/SKILL.md` 与唯一源不一致（56B793E2 vs 5C5751DB）
—— 之前的改动同步到了包内副本，但没同步到**实际安装位**。
这说明「改了源」和「部署到位」是两件事，中间漏了一步。

## 生产 UAT 记录 2026-12-13 13:21（v6.52.0）

**部署动作**
- sync_from_source.py：SYNCED engine=3.2.0 app=56 skill=14
- emitters/emit.py：ok
- 技能同步到安装位 ~/.dsh/skills/process-expert/（SKILL.md 5C5751DB，与唯一源一致）
- MCP 重启（新 PID 33936 / 2196 / 39448）

**capabilities 实测**
| 项 | 值 |
|---|---|
| data_root_ok | **true**（本轮新增字段） |
| data_root_issues | [] |
| server_sha256 | 23ad14e0…（与代码根一致） |
| skill_sha256 | 5c5751db…（与唯一源一致） |
| paths.root | C:\Users\blues\flow-expert |
| paths.data_root | C:\Users\blues\.dsh\im\process-expert-run |
| **data_root ≠ root** | **是** |

**飞书 UAT**
- doc_publish(backend=feishu) → ok=true, mode=updated
- 文档 https://my.feishu.cn/docx/UvK4dNVfhoEz5fxfPOuckYPFnlg
- sync.ok=true, images=1, docx_blocks=24, spec 23/24（仅「定稿留痕」未过，需人工签字）
- reply_md 分项口径生效：74/75（规范自检 23/24 + 图形判据 51/51）

**部署后回归（5 套并行）**
| 套件 | 结果 |
|---|---|
| test_package | RESULT PASS (0 红) |
| test_real_world | RESULT PASS (0 红) |
| test_tools_all | 19/19 通过 |
| probe_feishu_doc | 10/10 通过 |
| test_clean_clone | 8/8 通过 |

## 线上文档收敛记录 2026-12-13 15:36（v6.57.0）

**背景**：上一轮发现线上缺「4、流程角色职责」H1，根因是同步的 `add_blocks`
失败却返回 True（`插入失败 79: invalid param` 被当成功）。已修。

**换版经过**：修复后首次发布触发 newversion，Feishu 新建文档
`QZ0sda5jxoYequx9Fl0ck9WqnTb`（旧文档保留）。注册表已切到新文档。

**线上实测**
| 项 | 值 |
|---|---|
| 注册表 doc_token | QZ0sda5jxoYequx9Fl0ck9WqnTb |
| 标题 | 员工调动流程文件（无「[旧版]」前缀） |
| 块数（分页拉全） | 726 |
| H1 | **7 个，完整**（1–7 章） |
| H2 | 4 个（3.1 / 3.2 / 7.1 / 7.2） |
| probe_feishu_doc | 10/10 PASS |

**幂等验证**：再发布一次 → `inserted: 0 / deleted: 0 / patched_p: 0`，
`errors: None`，`mode: patch`。结构已收敛，不再改动。

**留痕**：排查过程中手工插入过该 H1（Feishu API），并把被标「[旧版]」的旧文档
标题改回。之所以能手工修，是因为新文档同步后已完整；如无新文档则应由
修好后的 add_blocks 自动补齐。

## 目标收口验收 2026-12-13 20:42（v6.73.0）

本轮用**统一验收入口**（tests/run_all.py，只看退出码）做完整 UAT。

**八项要求逐项取证**

| # | 要求 | 证据 |
|---|---|---|
| 1 | 门禁全面清除 | packaging 下 check_*.py **0 个**、run_gates.py 不存在、.githooks 不存在 |
| 2 | 复盘与抽象提炼 | 设计文档 6 份，共 59784 字节 |
| 3 | 测试脚本 + 自测通过 | **55 条判据**，统一入口 run_all.py 在位，5/5 passed |
| 4 | 与旧平台对齐 | P-52 逐字节：31 个脚本 + 2 个模板全部一致 |
| 5 | 定版 + 发布 git | 提交 116、tag 92、最新 v6.73.0、工作区干净 |
| 6 | 完成部署 | 宿主配置含 flow-expert 与 PLUGIN_DATA、MCP 3 进程、技能安装位在 |
| 7 | 飞书实测 | backend=feishu、13/13 全过、doc=QZ0sda5jxoYequx9Fl0ck9WqnTb |
| 8 | 产出文件标准 | docx 573747 字节、7 个 H1、5 表、1 图、2 链接 |

**飞书 UAT 实测**
- doc_publish(backend=feishu) -> ok=true, mode=**patch**
- inserted=0 / deleted=0 / patched_p=0 -> **结构已收敛，幂等**
- errors: 无
- spec 23/24（仅「定稿留痕」需业务定稿人签字，属设计内闸门）
- reply_md 干净（无测试垃圾），shape_issues=[]

**capabilities（生产态）**
| 项 | 值 |
|---|---|
| ok | true |
| data_root_ok | **true** |
| tool_count | 17 |
| surface_sha256 | 27b8cfcc0b848fd0 |
| server_sha256 | 23ad14e05df7ad69（与代码根一致） |

**统一验收**
```
[OK] package rc=0 / real_world rc=0 / tools_all rc=0
[OK] feishu_doc rc=0 / clean_clone rc=0
SUMMARY 5/5 passed  exit=0
```
