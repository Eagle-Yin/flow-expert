# templates · 流程文件标准模板

> 本目录只做「指向」与「说明」，**不复制**模板实体——一处事实源铁律。

## 唯一事实源

模板实体在 `common/app/assets/`（由 `packaging/sync_from_source.py` 从
flow-doc 源的 `assets/` 同步，锁进 `engine.lock` 的 `app.files`）：

- `流程文件模版.xlsx` —— 流程文件七段结构模板
- `流程支撑文件.xlsx` —— 支撑文件模板

## 为什么不在本目录放 xlsx

模板随事实源同步、随 `engine.lock` 校验漂移。独立复制一份会与
`common/app/assets/` 漂移（铁律 #5）。需要引用模板时，统一走
`code_root()/assets/<name>`，不直接硬编码本目录。
