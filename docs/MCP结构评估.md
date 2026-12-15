# MCP 结构评估（2026-12-15，答用户问）

> 用户问：「当前产品需求和架构下，是否仍然是 mcp 结构？保持 mcp 结构是否必要？」

## 一、现状：仍然是 MCP 结构

| 事实 | 证据 |
|---|---|
| 工具面 = `common/mcp-server/server.py`，17 个 `@_MCPServer.tool` 装饰器 | grep 数 17；`common/mcp-server/tools.json` 的 tool_count=17 |
| 双版本兼容：mcp>=2 用 `MCPServer`，mcp<2 用 `FastMCP` | server.py 顶部 try/except |
| 两种传输：STDIO（推荐）与 HTTP（`MCP_TRANSPORT` 环境变量） | server.py + deploy/豆包工作.md §3 |
| 工具面指纹 `surface_sha256` 与 tools.json 对齐（capabilities 能自证） | `common/mcp-server/selftest.py` |
| 真正干活的逻辑在 `common/app/scripts/*`（纯函数/CLI），server.py 只是薄包装 | 各 script 可独立 `python xxx.py` 跑；MCP 工具里 subprocess/import 调它们 |

## 二、结论：**保持 MCP 结构是必要的**（这一版不改）

三条理由：

1. **跨平台入口靠它**。豆包工作 (WorkBuddy)、飞书、DSH 这些客户端统一用
   「MCP 连接器 + 技能」两件套接入 —— 「技能管方法，连接器管工具」。
   没有 MCP 就没有统一的工具注册/发现方式，每个平台各写一套适配，就回到「两套走法」。
2. **「产品与宿主解耦」**。core scripts 不 import 任何宿主 SDK；MCP 是唯一的协议边界。
   换宿主只换客户端配置（3 个字段：command / args / PROCESS_ROOT），不换代码。
3. **可验证**。`selftest.py` 有真实 stdio 握手 + 反向对照（空根 → 工具面不变、库文件数归零），
   能证明「客户端接到的就是这份代码」。没有这层协议，这个判据就立不住。

**但 MCP 只是「壳」**：`common/app/scripts/` 的 CLI 可以直接用（诊断、出稿、出图都行）。
所以「不破坏现有功能与架构」的前提下加豆包自动部署，是写
**`packaging/deploy_doubao.py`**（预检 → 装技能 → 出连接器配置 → 打印剩余手工步），
而不是改掉 MCP。

## 三、什么时候才该去掉 MCP

- 若将来只服务单一宿主、且宿主自己提供了别的插件协议，而 MCP 的连接器体验成为负担 → 再议。
- 目前 3 个宿主（DSH / 豆包工作 / 飞书）都在用 MCP 入口 → **不动**。
