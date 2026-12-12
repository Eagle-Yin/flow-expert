# schema · 工具入参/出参 schema

> 本目录只做「指向」与「说明」，**不复制** schema 实体——一处事实源铁律。

## 唯一事实源

`common/mcp-server/tools.json` 是工具面的唯一事实源：

- 由 `packaging/gen_tools_manifest.py` 从 `common/mcp-server/server.py` 的
  `@mcp.tool()` 注册表导出，`--check` 漂移即红。
- 每个工具的 `input_schema` 字段就是其 JSON Schema（`type` / `properties` /
  `title`），无需另立副本。
- 自检（`common/mcp-server/selftest.py`）、装配验证（`adapters/assembly/verify.py`）、
  文档数字自检（`tests/test_package.py` P-8）统一读它。

## 为什么不在本目录放 tools.schema.json

独立复制 schema 会制造第二个事实源，与 tools.json 漂移（铁律 #5：一处事实源，
不重复造）。若未来需要「机器可读的纯 schema 文件」，应由
`gen_tools_manifest.py` 增加 `--schema-only` 导出，而非手写。
