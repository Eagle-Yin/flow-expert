# 流程专家 Flow Expert

面向个人用户的流程设计、在线文档生成、核验与协同质检工具。支持 **DeepSeek Harness（DSH）、Hermes、飞书客户端内置“豆包工作”模块**，覆盖 **Windows 与 macOS**。

当前版本：`0.2.1`。Windows 已完成 DSH / Hermes / 飞书内置豆包工作的安装、自检与真实调用验证；macOS 发布供用户真机实测，尚未宣称 macOS 已通过。

## 一键安装（两个生态脚本）

### Windows（PowerShell）

```powershell
irm https://github.com/Eagle-Yin/flow-expert/releases/latest/download/install.ps1 -OutFile $env:TEMP\install.ps1
powershell -ExecutionPolicy Bypass -File $env:TEMP\install.ps1
```

### macOS / Linux

```sh
curl -fsSL https://github.com/Eagle-Yin/flow-expert/releases/latest/download/bootstrap.sh | sh
```

两个脚本运行后都会先让您选择宿主环境（输入数字）：

1. **飞书客户端内置“豆包工作”模块**：在线文档推荐入口。不要使用独立豆包桌面App——独立豆包可能无法连接飞书文档，导致在线文档不可用。
2. **DSH**
3. **Hermes**

随后脚本自动完成：依赖检查与引导安装 → 从 GitHub Release 下载当前版本并校验 SHA256 → 安装到流程专家自身目录 → 运行安装后自检 → 在屏幕上显示当前宿主的接入与验收引导。

非交互环境可通过环境变量指定宿主：`FLOW_EXPERT_TARGET=doubao|dsh|hermes`。

## 环境依赖

- **Python 3.10+**
- **Pillow >= 9.0**（流程图渲染）

脚本会完整检查并处理依赖：

- **Windows**：检测 `FLOW_EXPERT_PYTHON` / 本机 Python / PATH；未找到时先尝试官方 `winget` 用户级安装 `Python.Python.3.13`，失败则下载并运行 python.org 官方安装器（当前用户安装，包含 pip）。随后创建流程专家私有 venv（`~/.flow-expert/python-env`）并在其中安装 Pillow，不改动宿主主程序或全局 Python 包。
- **macOS/Linux**：优先复用已有 Python 3.10+；未找到时在 macOS 优先尝试 Homebrew 官方 `brew install python`，否则下载并打开 python.org 官方 Python 安装器，安装完成后按提示回车重试。Pillow 安装到流程专家私有 venv（`~/.flow-expert/python-env`）。
- 脚本只写流程专家自身目录（默认 `~/.flow-expert/<target>`）和临时目录；**不修改、不结束、不重启宿主主程序及其配置/凭据/技能目录/profile**。宿主接入由用户按屏幕引导在官方界面完成。
- 首次安装/重装均按“清理旧版→用当前版本重新添加”引导，不复用旧连接器、旧技能或旧会话；不会自动改动宿主内已有配置。

## 纯工具插件边界

流程专家是纯工具插件：**不含、不调用、不配置模型，不要求宿主向插件暴露模型接口或 API Key**。宿主平台自动提供的 Agent 主模型负责阅读技能与生成业务内容，并通过正式工具完成确定性校验、投影、写入与回读。

正式业务入口：

- `flow_expert_author_or_update`
- `flow_expert_sync_collaboration`
- `flow_expert_review`
- `flow_expert_finalize`

`flow_expert_status` / `flow_expert_selftest` 只做状态检查与自检。`review` 的 write 模式在当前纯工具形态下固定返回 `MODEL_GENERATION_NOT_SUPPORTED`（不调用模型、不写评论）；`finalize` 必须由真实用户/业务负责人提供确认证据。

## 在线文档与飞书授权

- 使用飞书自定义连接器时，请从 **飞书客户端内置“豆包工作”** 进入“插件·技能·连接器”，按屏幕生成的最新技能文件与 STDIO 命令重新添加并启用。
- **豆包目标**安装时会自动把当前版本技能同步到用户**下载文件夹**的 `flow-expert-skill/SKILL.md`（Windows通常为 `%USERPROFILE%\Downloads\flow-expert-skill\SKILL.md`，遵循系统下载文件夹设置；macOS 为 `~/Downloads/flow-expert-skill/SKILL.md`），每次安装/重装刷新为最新版，并在Finder/资源管理器中自动定位；这是为了飞书“上传/添加技能”的本地文件选择框可直接看到。DSH/Hermes不需要离线技能上传：DSH通过官方插件入口加载插件目录，Hermes通过官方技能入口启用本地技能目录。
- 在线文档写入依赖显式配置的飞书官方应用凭据或产品支持的用户授权运行时；开源包**不包含任何共享 App Secret、用户令牌或飞书凭据**。
- 豆包自定义连接器没有原生 OAuth 弹窗；其内置飞书协作令牌也不能转给第三方连接器。没有飞书机器人的个人 OAuth 运行时尚未交付，不冒充已支持。

## 开发与自检

```powershell
$env:PYTHONUTF8='1'; $env:PYTHONPATH='.'
python -B -m flow_expert_core.cli status
python -B -m flow_expert_core.cli selftest
```

发布与验证说明见 `docs/flow-expert-development/`。

## License

MIT License, Copyright (c) 2026 殷兵. See [LICENSE](LICENSE).

Third-party components retain their own notices; see bundled third-party license files where present. Never commit API keys, Feishu tokens or local credential files.
