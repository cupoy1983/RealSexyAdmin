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

## 追加：A 类测试布局期也在产迁移（2026-11-27 修正）

`include_name` 修好之后仍会出全量迁移，第二个源头是**测试**，不是 dev 启动：

- 现象：跑一次 `pytest`（任何带 `TestClient` 的用例），`versions/` 就多一份 207 KB、
  `create_table` 54 张的迁移；连续两次跑出两份互为上下游，`alembic heads` 被顶成垃圾版本，
  随后 dev 后端一重启就在 `upgrade head` 撞 `1050 Table 'sys_dict_type' already exists`。
- 根因：`tests/conftest.py` 的 `_test_lifespan` 直接调 `InitializeData().init_db()`，而
  `ENVIRONMENT` 仍是 `dev`，于是走到 `__autogen_migration`。测试的布局库是 conftest 自己那份
  SQLite 连接，alembic 的 `env.py` 另建引擎，两者不总指向同一份库；autogenerate 把
  「空库 vs 全部模型」当漂移，写出全量 `create_table`。
- 修法（框架文件未动）：`_test_lifespan` 里把 `settings.ENVIRONMENT` 临时置成 `prod` 再调
  `init_db()`，`finally` 还原；`prod` 分支不做自动迁移，只 `upgrade head`。
- 验证（2026-11-27 00:23）：同一份用例连跑，`versions/` 稳定在 40 份、`alembic heads` 单一
  `e13097878b41`、`alembic_version` 未被污染；`tests/module_product/test_capture_session.py`
  10 项通过。
- 已移出的三份垃圾（`e93531a46549`、`abafffafde0a`、`c5425f3d3cae`）留在
  `/tmp/alembic_junk_1127/`，不进库。
- `tests/test_migrations.py` 的「守卫一：布局期不得产出迁移文件」就是抓这个的；它此前一直
  是绿的，是因为守卫自身会删掉它那一次产出的文件，只有**跨用例**的泄漏才留得下来。

## 2026-11-27：`10bbe3495354` 改空壳，修复迁移链断点

- 现象：`9e98edb6b57c`（给 `epc_seller_cat` 加 `sort_order`）的 `down_revision` 指向 `10bbe3495354`，但该文件从未进 git，生产 `alembic upgrade head` 报 `Can't locate revision identified by '10bbe3495354'`。
- 该文件本身是开发库 autogenerate 误生成的重复迁移：`add_column('distribution_order_type')` 在 `2026_10_28_0138_78ead9f1f211` 已添加，原样提交会在 MySQL 上 `Duplicate column name`；其余 `alter_column` 只改注释。
- 处理：保留 `revision`/`down_revision`，`upgrade()`/`downgrade()` 改为空实现并提交；不提交自动生成的整份 DDL。
- 验证：`node scripts/alembic-heads.mjs` 通过（39 份迁移、2 个根、单一 head `e13097878b41`）。
