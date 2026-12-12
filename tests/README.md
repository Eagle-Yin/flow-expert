# tests · 验收分层

入口：`python -X utf8 tests/test_package.py`（任一红退出码 1；可选参数只跑某条，如 `P-4`）。

## 分层（按验证对象，均落在 `test_package.py` 的 P-1…P-8）

| 层 | 对应检查 | 验证什么 |
|---|---|---|
| MCP 层 | P-2（连接器预检）、P-5（无宿主私有词/无飞书硬依赖）、P-6（二次发布就地更新） | 工具面、schema 指纹、跨平台纯净性、交付后端 |
| 技能/方法层 | P-3（四道门禁）、P-7（技能副本一致） | 技能正文与 references 的判据一致、副本不漂移 |
| 唯一源/文档 | P-1（锁）、P-8（文档数字） | 与 flow-doc 源同步一致、文档数字不漂移 |
| 反向验证 | P-4（正过反红） | 正向样本过、反向变异红 |

## 约定

- 测试只读写 `tests/.tmp_run/`，不污染 `common/app/`、`common/engine/` 唯一源。
- `tests/probes/` 放测试夹具（如 `sample_flow.json`），不入包。
- 运行时临时产物（`.tmp_*`）已被 `.gitignore` 排除。

> 说明：用户目标结构 `tests/{mcp,skill-scenarios}` 的分层语义已通过上表在
> `test_package.py` 内体现（按 P 编号分组）；未物理拆目录是为了保持单一
> 入口与单一事实源，避免拆出两套跑法各自漂移。
