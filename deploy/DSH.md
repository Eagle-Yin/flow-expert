# 在 DSH 上部署流程专家（一键）

**2026-12-16** —— DSH 是首选测试宿主（先 DSH，hermes 后补做跨平台验证）。

## 一键

```bash
python packaging/deploy_dsh.py
```

默认 = `plan → apply → verify`（一条命令做完）：

| 步骤 | 干什么 |
|---|---|
| `plan` | 只读：技能源、DSH 安装位、差异、DSH MCP 配置是否对 |
| `apply` | 备份旧安装位（`~/.dsh/skills/process-expert.bak-<时间>`）→ 复制最新技能 → 校验 sha 一致 |
| `verify` | 安装位==唯一源（P-38）、DSH MCP 配置、工具数 17、selftest |

子命令：`plan` / `apply` / `verify` / `uninstall`。

## DSH 侧两件事

1. **技能安装位** `~/.dsh/skills/process-expert/` —— 必须与唯一源 `common/skill/process-expert/` 逐字节一致（P-38 判据）。
2. **MCP 配置** —— `~/.dsh/profiles/desktop/cordis.patch.yml` 里的
   **`mcp-server-flow-expert`（`@deepseek-ai/dsh-mcp-manager/server` 的 server row）**：
   - 这是 DSH「插件·连接器」页能列出来的标准形态（Connectors 页只列 mcp-manager 的 server row）。
   - 之前那条 `mcp-flow-expert`（`@deepseek-ai/dsh-mcp-client` 裸 insert 行）能跑但**连接器列表不显示** → 已换成 server row。
   - `config.serverName: flow-expert` / `transport: stdio` /
     `command: …\Python313\python.exe` / `args: [-X, utf8, C:\Users\blues\flow-expert\common\mcp-server\server.py]` /
     `env: PLUGIN_ROOT / PLUGIN_DATA / PYTHONUTF8 / PYTHONIOENCODING / MCP_TRANSPORT`
   - 这份 config 是**标准 `mcpServers` 定义**（`packaging/platform_map.py` 的 `canonical()`）的 DSH 映射（`dsh_row()`）。
   - **只读核对**（脚本不改它）；真要改必须走 `profile-write-gate.py`（DSH profile overlay 的写入硬闸）+ 先录沙箱证据
     （`sandbox_ledger.py record --target dsh:connector-row:flow-expert`）。

## 本轮实测（2026-12-16 14:24）

```
PLAN: 技能源 15 文件 / 安装位存在 / 差异=不一致
备份旧安装位 -> ~/.dsh/skills/process-expert.bak-20261216-142410
sha 一致=True  files=15
STATUS=ready  version=3.1.0
verify: 安装位==唯一源 PASS / DSH MCP 配置 PASS / 工具面 17 个 / selftest rc=0
RESULT PASS
```

## 之后

- 实测通过后再做 hermes 的跨平台部署（本轮不动 hermes）。
