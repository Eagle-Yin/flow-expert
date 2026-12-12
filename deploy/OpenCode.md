# OpenCode 部署

> 目标：把流程专家作为**原生 MCP 服务 + 原生技能**接入 OpenCode（V2）。不改模型配置，模型由你自己选。

---

## 1. 安装

```bash
cd flow-expert
python -m pip install -r common/mcp-server/requirements.txt
python common/mcp-server/selftest.py      # 期望 ok:true，tool_count/surface_sha256 与 common/mcp-server/tools.json 一致
```

记下 Python 解释器的**绝对路径**（Windows 例：`C:\Users\<你>\flow-expert\.venv\Scripts\python.exe`）。

---

## 2. 装技能

OpenCode V2 自动扫描全局 `~/.config/opencode/skills`（**复数**）和项目 `.opencode/skills`；每个技能是一个含 `SKILL.md` 的目录。二选一：

**方式 A：复制进全局技能目录（推荐）**

```bash
# macOS / Linux
mkdir -p ~/.config/opencode/skills
cp -r common/skill/process-expert ~/.config/opencode/skills/process-expert

# Windows（PowerShell）
New-Item -ItemType Directory -Force "$HOME\.config\opencode\skills" | Out-Null
Copy-Item -Recurse "common\skill\process-expert" "$HOME\.config\opencode\skills\process-expert"
```

也可以直接用发布包里的技能 zip：

```bash
unzip -o dist/process-expert-3.2.0.zip -d ~/.config/opencode/skills
```

最终结构：

```
~/.config/opencode/skills/process-expert/
  SKILL.md
  references/*.md
```

**方式 B：配置里追加技能源（包内文件改动即时生效）**

在 `opencode.json(c)` 增加 `skills` 数组（数组元素是技能源根目录；相对路径按**当前工作目录**解析，建议用绝对路径）：

```jsonc
{
  "skills": ["C:/Users/<你>/flow-expert/common/skill"]
}
```

`.../flow-expert/common/skill` 下正好是 `process-expert/SKILL.md`，符合 OpenCode 的分组目录形式；技能 ID 由路径决定，为 `process-expert`。

> 技能是方法层，不装也能调 MCP 工具，但会退化成「模板填空」；建议两者都装。技能与 MCP 配置保存后热加载，无需重启。

---

## 3. 接 MCP

编辑全局 `~/.config/opencode/opencode.json`（Windows：`C:\Users\<你>\.config\opencode\opencode.json`），**保留原有配置**，合并下面一段：

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "flow_expert": {
        "type": "local",
        "command": [
          "C:/Users/<你>/flow-expert/.venv/Scripts/python.exe",
          "C:/Users/<你>/flow-expert/common/mcp-server/server.py"
        ],
        "environment": {
          "PROCESS_ROOT": "C:/Users/<你>/flow-expert",
          "PYTHONUTF8": "1",
          "PYTHONIOENCODING": "utf-8",
          "MCP_TRANSPORT": "stdio"
        }
      }
    }
  }
}
```

要点：

- 路径用 `/` 或 JSON 转义的 `\\`，别写单个 `\`。
- `command` 是**数组**；解释器与脚本各一项。
- `PROCESS_ROOT` 必须是安装根目录绝对路径（其下应有 `common/app/`、`common/engine/`）。
- 保存即热加载，不需要重启 OpenCode。

命令行等价（若你偏好 CLI）：

```bash
opencode mcp add flow_expert --global \
  --env PROCESS_ROOT=/绝对路径/flow-expert \
  --env PYTHONUTF8=1 \
  --env PYTHONIOENCODING=utf-8 \
  --env MCP_TRANSPORT=stdio \
  -- /绝对路径/python /绝对路径/flow-expert/common/mcp-server/server.py
```

> `command` 也可用配置里的 `cwd` 指定工作目录；本服务的所有路径都从 `PROCESS_ROOT` 推导，不依赖 cwd。

验证：

```bash
opencode mcp list
```

状态应为 connected。**不要只问「你有哪些工具」**（模型可能背名单）：让 agent 调 `capabilities`，核对三件事——`paths.root` 是你填的 `PROCESS_ROOT`、`library.file_count` 等于 `library/` 真实文件数、`surface_sha256` 等于 `common/mcp-server/tools.json` 的值；再让它新建一个 `library/_probe.md` 写中文并读回，磁盘出现文件才算真通。

---

## 4. 可选：HTTP 传输

多客户端共用一个进程时：

```bash
MCP_TRANSPORT=http MCP_PORT=8787 python common/mcp-server/server.py
# 远端型配置：
# { "type": "remote", "url": "http://127.0.0.1:8787/mcp" }
```

只绑 `127.0.0.1`，不要暴露到局域网。

---

## 5. 权限说明（主动披露）

- 连接器自己用 `subprocess` 调包内脚本（出稿/审图/门禁），**不需要** OpenCode 额外放开 shell 权限。
- 只有当你让 agent 在终端跑 `tests/test_package.py`、`packaging/sync_from_source.py` 时，才需要 shell 白名单允许 `python *`（或对应的绝对解释器路径）。
- 包内没有网络外呼；飞书后端是可选项，凭证由你自己提供，不写入本包。

---

## 6. 验收与排障

| 检查 | 命令 / 动作 | 通过判据 |
|---|---|---|
| 预检 | `python common/mcp-server/selftest.py` | `ok: true`，且 `tool_count`/`surface_sha256` = `common/mcp-server/tools.json` |
| 包自检 | `python tests/test_package.py` | `RESULT PASS (0 红)` |
| MCP | `/mcps` 或 `opencode mcp list` | `flow_expert` connected |
| 技能 | 新会话让 agent「加载 process-expert 技能」 | 能加载并返回定位卡/开工三问 |
| 工具面 | 让 agent 调 `capabilities` 并报库根/库文件数/指纹 | `paths.root` = `PROCESS_ROOT`；`library.file_count` = 真实文件数；`surface_sha256` = 清单 |
| 读写闭环 | 让 agent 写 `library/_probe.md` 再读回 | 磁盘出现文件；回读逐字节一致、中文不乱码 |
| 反向（无连接器） | 临时禁用 `flow_expert` 再问流程库 | 说读不到 / 无工具，而不是编清单 |
| 反向对照（空根） | 把 `PROCESS_ROOT` 指到空目录并重启 | 工具数不变，`library.file_count=0`，`paths.root`=空目录 |

> **运行时 ≠ 发布目录**：OpenCode 拉起的是 `mcp.servers.flow_expert.command` + `environment.PROCESS_ROOT`，不是仓库里的 `flow-expert/` 或 `dist/`。改了包内文件却没改这两处，验收仍读到旧代码；`opencode mcp list` 只证明登记过，不证明工具面是你以为的那份。

| 现象 | 根因 | 处置 |
|---|---|---|
| 服务起不来 / 立即退出 | 解释器无依赖，或不是绝对路径 | 用绝对路径手动跑 `common/mcp-server/selftest.py` 看报错 |
| 工具可见但读库为空 | `PROCESS_ROOT` 缺失或指错 | 指向安装根目录 |
| 中文乱码 | 未设 UTF-8 | 补 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8` |
| 技能不出现 | 目录层级不对（应 `skills/<name>/SKILL.md`，全局目录是复数 `skills`） | 按 §2 重放；或改用 `skills: [".../flow-expert/skill"]` |
| 配置不生效 | JSON 语法错误 | 用编辑器/`jsonc` 校验；保存后仍无则 `/reload` |

---

## 7. 升级

- 替换包内 `common/app/`、`common/engine/`、`common/mcp-server/`、`common/skill/` 后，重新复制技能目录（或保持 `skills` 数组指向包内 `common/skill/` 即可热加载）。
- 连接器配置无需改动（路径不变时）。
- 回滚：删掉 `mcp.servers.flow_expert` 与技能目录即可；业务数据在 `library/`、`output/`。
