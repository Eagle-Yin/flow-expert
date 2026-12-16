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
2. **MCP 配置** —— `~/.dsh/profiles/desktop/cordis.patch.yml` 里的 `mcp-flow-expert`：
   - `command`: `…\Python313\python.exe`，`args: [-X, utf8, C:\Users\blues\flow-expert\common\mcp-server\server.py]`
   - `env`: `PLUGIN_ROOT=C:\Users\blues\flow-expert`、`PLUGIN_DATA=C:\Users\blues\.dsh\im\process-expert-run`、`PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`
   - **只读核对**（脚本不改它）；真要改必须走 `profile-write-gate.py`（DSH profile overlay 的写入硬闸）。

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
