# ADR-0047：Alembic autogenerate 在 MySQL 下按纯表名匹配模型表

> 状态：已采纳（2026-11-26）。改的是框架文件 `backend/app/alembic/env.py` 里 `include_name`
> 一处判断，按「框架文件改动逐条留痕」的约定记录；除该判断外不动其它配置。

## 背景

2026-11-25 12:49 起，后端每次以 dev 启动都会在 `app/alembic/versions/` 产出一份
`create_table` 54 张、约 208 KB 的**全量**迁移（`062f4246c2f0` 起连续 11 份，互为首尾）。
下一次启动执行 `alembic upgrade head` 应用它时直接失败：

```
pymysql.err.OperationalError: (1050, "Table 'sys_dict_type' already exists")
```

后端在 lifespan 的 `InitializeData.init_db()` 阶段中止，服务起不来。这不是模型问题，
库里 `sys_dict_type` 本来就存在，`alembic_version` 当时停在 `e13097878b41`（已跟踪历史的 head）。

## 根因

`env.py` 的 `include_name` 负责把库里「非模型表」排除出 autogenerate 对比，原实现是：

```python
if type_ == "table":
    return parent_names["schema_qualified_table_name"] in target_metadata.tables
```

MySQL 下 `schema_qualified_table_name` 是「库名.表名」（如 `realsexy_oa.sys_dict_type`），
而 `target_metadata.tables` 的键是模型里的纯表名（`sys_dict_type`），两边永不相等。
于是反射侧**所有表**都被判成非模型表并排除，autogenerate 认为库是空的，每次生成 54 张
`create_table`；这些文件落在同一个 `versions/`，下一次启动就撞已存在的表。

`include_name` 的注释写的是「官方推荐范式：用 schema_qualified_table_name 全名匹配」，
那条范式在 SQLite 下成立（default schema 为空，全名就是表名），换到 MySQL 就不成立。

## 决策

纯表名或 schema 限定名任一命中即保留；表名先取最后一段，避免前缀：

```python
if type_ == "table":
    bare = name.rsplit(".", 1)[-1]
    qualified = parent_names.get("schema_qualified_table_name") or ""
    return bare in target_metadata.tables or qualified in target_metadata.tables
return True
```

**第一次修复没生效（同日 16:13 复测修正）**：先只把判断改成「`name` 或 `qualified` 任一命中」，
结果 15:02／15:44／15:46 又各生成一份全量迁移——说明 MySQL 下 `name` 本身也带「库名.」
前缀，`name in target_metadata.tables` 同样永远为假。加 `rsplit(".", 1)[-1]` 取纯表名后才真正生效。
代价是那次没生效时，dev 启动的 autogenerate 与 uvicorn 的文件监控形成了循环
（生成 208 KB 迁移 → 文件变化 → reload → 再次 autogenerate），把一个后端进程的 CPU 吃到
7100 秒并卡死不响应，前端请求一直挂着——这才是「一直显示正在读取」的直接原因。

保留原意：库里的非模型表（`apscheduler_jobs`、`alembic_version` 等）仍然被排除，不会生成 DROP；
模型带 schema 的写法也照样匹配。

## 后果

- dev 启动不再产出全量迁移；模型真有变更时仍按原逻辑生成**增量**并应用。
- 已生成的 11 份全量重复迁移是本地未跟踪文件，已移出 `versions/`
  （保留在 `.workbuddy/backup/alembic-full-20261126/`，需要时可取回）；不删已跟踪的
  39 份历史迁移，避免 `Can't locate revision` 让启动流程清空版本号、从根重放建表。
- 启动流程里 `__clear_unresolvable_alembic_version` 的兜底保留：它只在版本号确实解析不到时清理，
  现在不会再被这条 bug 触发。
- 以后在 SQLite 与 MySQL 之间切换、或给模型加 `schema` 时，这条判断仍然成立；新增方言若
  `schema_qualified_table_name` 形态不同，按「纯表名优先」的口径处理。

## 验证（2026-11-26）

- `node scripts/alembic-heads.mjs`：39 份迁移、两个根收成单一 head `e13097878b41`，与库内
  `alembic_version` 一致。
- `uv run main.py run --env=dev`：16:13 用最终版判断重启，启动完成、8003 监听；
  日志 `alembic upgrade head` 通过 + `未检测到模型变更，不生成迁移文件`，**没有再产出迁移**；
  `GET /openapi.json` 200，`/product/capture/session` 六个会话接口与三个采集任务接口全部注册；
  `GET /product/capture/session/capabilities`（无 token）401，8 毫秒返回，服务不再卡死。
- 15:02／15:44／15:46 三份新生成的全量迁移已移出 `versions/`（同样留在
  `.workbuddy/backup/alembic-full-20261126/`），不删已跟踪的历史迁移。
