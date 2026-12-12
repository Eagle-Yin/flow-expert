# pelint-flow · 流程图设计与机算审图（51 条判据）

给企业流程文件里的「流程设计图」用的一套**可机算**规范与审图器：规范说清图该长什么样，审图器把每一条变成能跑出结果的判据。

## 为什么需要它

流程图最常见的病不是画错，而是「看起来差不多」：六边形差半个行高、两条线只差 6px、回退用一根反向箭头代替跳出/跳入。这类问题人眼看不出、评审时说不清、改一版又退回去。本工具把这 51 条变成机器判定，改完就能立刻知道过没过。

## 两条命令

```bash
# 1) 生成：从 flow_spec.json 出图（可选，已有图则跳过）
python flowgen.py samples/员工调动V1.1/flow_spec.json out/

# 2) 审图：对一张已生成的图跑 51 条判据
python flowaudit.py samples/员工调动V1.1
```

通过时最后一行是 `PASS 51 / FAIL 0`，退出码 0；任一判据失败则逐条列出违规对象并返回退出码 1。

## 输入是什么

审图器只吃两个文件，放在同一个目录里：

| 文件 | 内容 |
|---|---|
| `routes_all.json` | 画布尺寸、每个节点的 `x/y/w/h`、每条连线的折点序列 |
| `labels.json` | 文字标签与锚点（无标签时写 `[]`） |

这两个文件由任何绘图流程产出即可，不限于本仓库的 `flowgen.py`——Excel、Visio 导出、自己写的绘制器都行，只要能给出上述结构。

## 51 条判据的分布

| 组 | 编号 | 管什么 |
|---|---|---|
| 版面 | A01–A03 | 画布越界、同列同宽、同行同高、节距整数倍 |
| 走线 | A04–A06、A16–A19、A22、A29、A33、A34 | 零反向、零穿框、转折对齐、零交叉、零斜段、最短路径、折线最小化 |
| 图例与形状 | A07–A15 | 禁五边形、线上零文字、条件入六边形、字号随框高 |
| 跳转 | A21、A23–A28 | 跳出/跳入圆形、一一对应、双射、前置后置 |
| 结构 | A20、A30–A32、A35–A38 | 接口置顶、场景事件出度恒 1、上下游经场景事件 |
| 对齐与排布 | A39–A45 | 场景事件与活动同中心线、同源兄弟并列优先、只落流入/流出活动行、**六边形不得切断同行活动直连**、**同源兄弟六边形必须同列（上下对齐）**、**AND/OR 只做汇合（入度≥2）** |
| 多角色协同 | A46–A47 | **副本只 ghost 连（无实线）**、**虚线框 = 1 主份 + N 副本** |
| 符号语义 | A48–A51 | **汇合符 gate 与入边语义一致（异或·表左不表右）**、**下游必经场景事件六边形**、**下游场景入线竖直段连续（不绕顶）**、**下游场景与结束节点左对齐** |

`SPEC.md` 是规范全文，含每条判据的定义、为什么这么定、以及一张「判据 → 本图实例」的对照表，改图时按它反查。

## 关于字体

默认用 Windows 的微软雅黑。其他平台设置环境变量：

```bash
export PELINT_FONT=/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc
export PELINT_FONT_BOLD=/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc
```

## 代码结构

两个入口脚本各自按职责拆成模块，对外命令不变：

```
flowaudit.py          入口：rec 闭包 + 51 条判据的编排
fa_common.py          共用工具：几何、六边形、IO 度、偏移计算
fa_checks_a.py        判据族 A01–A29（版面、走线、图例、跳转）
fa_checks_b.py        判据族 A34–A51（事件通道、对齐排布、汇合与协同语义）
fa_checks_c.py        判据族 A10、A30–A33（文字溢出、场景事件出度、折线最小化）

flowgen.py            入口：命令行 + 布局/渲染编排
fg_common.py          共用工具：坐标、字体、色板
fg_layout.py          Lay 上下文 + 8 个布局阶段
fg_render.py          _render_setup + 6 个绘制函数
r15_base.py           走线基座：RouteCtx、几何工具、建图与初步走线
router15.py           走线主流程：让位、纠偏、route_all 编排
```

判据的执行顺序按源码物理块位置，不是编号顺序——`A40` 在 `A44` 之后（后来追加），这一点影响 `audit.json` 里 `checks` 数组的顺序。改动时别按编号重排。

## 依赖

Python 3.9+。`flowaudit.py` 纯标准库，无需任何第三方包。

`flowgen.py` 出图需要 Pillow，并且**依赖同目录的 `router15.py`、`r15_base.py`、`fg_common.py`、`fg_layout.py`、`fg_render.py`**（纯标准库）。缺任何一个 `flowgen.py` 直接 `ModuleNotFoundError`——只打包入口脚本会让「审图能跑、出图跑不了」，自检时必须两条命令都跑一遍：

```bash
pip install -r requirements.txt
python flowaudit.py samples/员工调动V1.1   # 必须 PASS 51 / FAIL 0，exit 0
python flowgen.py samples/员工调动V1.1/flow_spec.json out/   # 必须 exit 0 并产出 PNG
```

## 自检与反向探针

固化完成的最低证据是三条都成立：

| 检查 | 期望 |
|---|---|
| `python flowaudit.py samples/员工调动V1.1` | `PASS 51 / FAIL 0`，exit 0 |
| 反向造错：把 `HX_EVT5_020` 的 `y` 改为 `2183`（落回 `012` 行、横插在 `012→020` 直连段内） | `FAIL A43 … 切断 1`，exit 1 |
| 反向造错：把 `HX_EVT5_020` 的 `y` 改为 `2178`（cy 差 5px） | `FAIL A42 … 第三行`，exit 1 |

造错时把 `routes_all.json` 与 `labels.json` **一起**复制到 scratch 目录再改副本；只复制前者会得到 `FileNotFoundError`，看起来像「判据没触发」，实际是探针没跑起来。

## 许可

MIT，见 `LICENSE`。
