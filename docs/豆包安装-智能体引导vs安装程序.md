# 豆包工作：智能体引导安装 vs 传统安装程序 —— 决定与设计

**2026-12-16 · 读《把开源 MCP 交给智能体去装：豆包工作场景下的零介入分发方案》(豆包给的参考方案) 后**

## 一、结论

| 方案 | 人工节点 | 稳定性 | 结论 |
|---|---|---|---|
| **智能体引导安装**（用户粘一段 prompt → 智能体探测/下载/校验/装/自检/排错 → 只剩「新建自定义连接器」手填 1 步）| **1 步**（豆包没开放写连接器的接口，压不到 0） | 高（智能体读退出码/ERR 码自助处置；截图现场生成不过期） | **主路径** |
| 传统安装程序（用户下载 exe 双点）| 3 步+（下载、点、输路径、再去豆包填表）| 中（要签名、杀软误报、跨平台三套） | 只作为**降级**：用户没有本地执行权限时 |

**为什么**：豆包「自定义连接器」没有可写入的 API（官方文档也没提供），所以**连接器那一栏永远要人手点一次**——
两种方案都躲不掉。区别只在「前面所有步骤谁干」：交给智能体，用户只剩一次照图填表；
而且失败时智能体读 `ERR=` 码能自己分叉处置（这就是「零介入」的落点：人只做机器做不了的两件事——填表、试跑）。

## 二、从豆包方案里吸收的硬要求（已对照我们现状）

| 豆包要求 | 我们的现状 | 要做的 |
|---|---|---|
| **引导层 vs 执行层分开**（引导=薄 prompt；执行=一份脚本；合并会排错成本翻倍）| `deploy_doubao.py` 一份脚本、无 prompt | 加 `guide.md` 引导 prompt（放仓库 `deploy/豆包工作引导.md`）+ 保留 `deploy_doubao.py` 当执行层 |
| **两阶段**：`--plan` 只打印要执行的命令/路径/将写的文件；`--apply` 才动手 | 现在只有 check/install/config/guide/dbx（没有 plan/apply 区分）| 加 `--plan`（dry-run 已有 `--dry-run`）+ 明确 `--apply` |
| **幂等**：同版本已装 → `STATUS=ready` 不重装 | install 会删除重拷 | 加版本判定，同则跳过 |
| **不污染**：装用户目录 `--prefix`，不要管理员；`--uninstall` 同源 | 装在 `~/DoubaoWork/skills/`（用户目录 ✓），无 uninstall | 加 `--uninstall` |
| **自举**：无 Node/Python 时不出 exit 1，出 `STATUS=need_node`+安装建议 | 我们执行层是 Python（不是 Node）→ 要检测 **Python 版本** | 加依赖检查：`STATUS=need_python` + 建议 |
| **可解释**：`ERR=` 码可穷举 + 中文原因 + 处置动作 | 无 | 加 ERR 码表（参照：`no_exec_permission` / `need_python` / `install_failed` / `path_not_in_path` / `stdout_polluted`）|
| **交接块**：STATUS/VERSION/TRANSPORT/NAME/COMMAND/ARGS/ENV/SELFCHECK 固定顺序 | 无 | 输出交接块（填 `新建自定义连接器` 的 5 个字段）|
| **截图现场生成**（存文字锚点：入口路径文字）| guide 里已有文字锚点 | 保留 |
| **安全边界五条**：tag 不指 main / SHA256 / 先 plan 后 apply / 用户目录 / 卸载同源 | 无 SHA256 | 文档写死五条 |
| **诚实盲区**：智能体无法验证连接器是否配置成功 → 给用户一句验证话术 | `guide` 里有「验收：输入流程诊断」 | 按豆包口径写成「一次性话术」|
| **产品侧四件**：stdout 只跑协议（日志走 stderr）/ 密钥不进环境变量 / bin 名短 / 启动快+`--doctor` | 见下 | 见下 |

## 三、依赖（用户要求：依赖环境检查 + 安装，尽量最少化依赖）

我们 `common/mcp-server/requirements.txt` 现有 5 项：`mcp>=1.2`, `python-docx>=1.1`, `openpyxl>=3.1`,
`pillow>=10`, `requests>=2.31`。

- **检查**：`python -V`（必须 ≥3.10？）+ 上述 5 个 importable —— `deploy_doubao.py` 已有 `check`（selftest 会 import）
- **最少化**：`requests` 可用标准库 urllib 替代（如果 server 里没直接用 requests 可去掉）；
  `pillow` 只有出图/读图相关才需要；`python-docx`/`openpyxl` 是出稿必需（不能省）。
  → 检查后在 `check` 里输出「缺哪个 → 一条 pip install 命令」，并去重（别让用户装 5 个包时才卡住）
- 未安装时**不 exit 1**：输出 `STATUS=need_deps` + `pip install -r common/mcp-server/requirements.txt`

## 四、我们的产品侧对照「四件改造」

| 项 | 我们 | 判断 |
|---|---|---|
| stdout 只跑协议 | `common/mcp-server/server.py` 有没有往 stdout print 日志？需要 grep 确认 | 待查 |
| 密钥不进环境变量 | 我们用 `.env` 的 `FEISHU_APP_ID/SECRET`（从工作区 `.env` 读） | **符合**（密钥不在豆包连接器的 env 栏）|
| bin 名短、无 scope | 我们不是 npm 包（是 python 脚本） | N/A |
| 启动快 + `--doctor` | 无 `--doctor` | 可考虑 |

## 五、下一步实施（最小改动）

1. `deploy/豆包工作引导.md` — 给用户复制的引导 prompt（第 1 段「只出计划，不要执行」）
2. `deploy_doubao.py` 加 `--plan`（已有 dry-run）/ `--uninstall` / 版本幂等 / `ERR=` 输出 / 交接块 / 依赖检查
3. 确认 `server.py` stdout 干净（日志走 stderr）
