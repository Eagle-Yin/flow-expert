# 独立部署与开源说明

> 本目录（`pelint-flow`）是一套**可独立部署**的流程图设计与机算审图引擎。
> 它**零反向依赖**上层产品（不 import 流程专家的 `common/app`、`common/mcp-server`、`adapters`），
> 只依赖 Python 标准库 + Pillow。可以单独拷出去用、单独发版、单独开源。

## 1. 定位

与流程专家主体定位一致：**跨平台、开源向**。

- 平台无关：纯 Python + Pillow，不依赖任何宿主平台 SDK。
- 许可：MIT（见 `LICENSE`）。
- 职责边界：只负责「图的规范与机算审图」，不负责流程内容的编写与交付。

## 2. 独立部署三步

```bash
# 1) 依赖
pip install -r requirements.txt       # 实际只需 Pillow

# 2) 出图：flow_spec.json -> out/ 下的 PNG 与 sidecar
python flowgen.py <flow_spec.json 路径> out/

# 3) 审图：53 条判据，全绿才算过
python flowaudit.py out/
```

`flowaudit.py` 输出 `PASS n / FAIL m`，退出码 0 才算通过。

## 3. 与其他模块的关系

| 关系 | 说明 |
|---|---|
| 上游（谁调它） | 流程专家的 `common/app/scripts/render_docx.py` 在出稿前自动调 `flowgen` 重渲现行 spec |
| 反向依赖 | **无**。引擎不 import 上层任何模块，拷出去照样能跑 |
| 物理位置 | 现在就在流程专家仓库内 `common/engine/pelint-flow/`（2026-12-15 用户确认：不剥离，保持功能独立） |
| 未来 | 若要拆成独立仓库，只需把本目录整体移出；因零反向依赖，无需改代码 |

## 4. 独立管理维护

本目录自带完整运维档案，改它与改主产品**互不影响**：

| 文件 | 作用 |
|---|---|
| `SKILL.md` | 技能说明书（怎么用、做了什么、产出什么） |
| `SPEC.md` | 53 条判据的规范正文与「判据 → 实例」对照表 |
| `CHANGELOG.md` | 引擎自己的版本日志（与产品版本的 CHANGELOG 分开） |
| `VERSION` | 引擎版本号（当前见文件内容） |
| `LICENSE` | MIT |
| `README.md` | 面向使用者的快速上手 |

**改引擎必须**：升 `VERSION` + 追加 `CHANGELOG.md` + 同步 `SPEC.md` 的判据条数与版本行。
这三处由 `packaging/` 的锁定机制与 `fact_check.py` 校验同值。

## 5. 开源发布需补的（本文件建立时盘点）

| 项 | 状态 |
|---|---|
| `LICENSE`（MIT） | 已有 |
| `requirements.txt` | 本文件同目录，已补 |
| `README.md`（快速上手） | 已有 |
| `SPEC.md`（规范正文） | 已有 |
| 独立可运行验证 | **已验证**：零反向依赖、只依赖 Pillow |
| 样例数据 | 需确认 `samples/` 是否随包发布 |

> 结论：引擎已达「可独立部署」条件；是否公开发布由用户决定。
