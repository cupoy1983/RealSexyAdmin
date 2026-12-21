# 订单中心对接产品库

订单中心通过 [query_service.py](../../backend/app/plugin/module_product/library/query_service.py) 使用产品库。所有调用复用调用方的 SQLAlchemy AsyncSession，不提交事务。订单中心负责创建快麦档案、店铺商品匹配、建立采购映射和执行代发。无需查询店小秘发布记录。

## 采购前必须复查

批量查询用于展示和预匹配。生成采购指令时，在同一短事务内重新检查编码、商品状态和规格状态。异步执行时，实际执行方也要在发送前重新检查。不要缓存放行结果。查询未命中、抛异常或不允许采购时暂停该商品，保留其他商品独立处理。历史订单保留原编码，内部记录使用稳定的 product_id 和 product_sku_id。

```python
from app.plugin.module_product.library import query_service as library

# db 已由订单中心打开事务
product = await library.require_purchase_sku(db, order_sku_code)
sku = next(s for s in product["skus"] if s["product_sku_id"] == product["matched_sku_id"])
# 此处再检查货源、采购映射、价格、库存等订单条件。
# 按 product["product_code"] 和 sku["sku_code"] 使用当前编码。
```

require_purchase_sku 对商品及其规格加行锁，直到调用方提交或回滚。找不到编码、商品删除或停用、规格停用、改码未核验时抛 CustomException。不要捕获异常后继续采购。订单中心仍需自行判断是否需要补齐 specId，以及快麦档案和采购映射是否就绪。

| code_sync_status | 含义 | 改码对采购的限制 |
|---|---|---|
| not_linked | 尚未标记快麦关联 | 不因改码拦截，仍需完成订单侧检查 |
| pending | 待核验，包括存量有关联商品和已改码商品 | 全商品暂停 |
| failed | 快麦回读不一致或同步异常 | 全商品暂停 |
| synced | 转档成功或改码核验通过 | 解除改码限制 |

产品库保存新编码时保留原归属。已关联商品先提交 pending，在产品库列表点击“同步至快麦”或“重试同步”。接口为 POST /product/library/products/{identifier}/sync-codes，需要商品档案更新权限。按快麦系统 ID 读取，保留其他规格，只有需要时才写入。按商品 ID、规格 ID 和目标编码核对后，同步档案、来源关联、映射副本及状态。任务中断仍保持暂停。存在多个目标、多个货源共用档案、关联不明时先人工核对。

## 查询和补充

```python
product = await library.get_by_product_code(db, product_code)
product = await library.get_by_sku_code(db, sku_code)
products = await library.get_by_product_codes(db, product_codes)
matches = await library.get_by_sku_codes(db, sku_codes)

entry = dict(
    product_sku_id=sku["product_sku_id"],
    source_id=product["source_id"],
    source_sku_id=sku["source_sku_id"],
    source_spec_id=confirmed_spec_id,
)
saved_id = await library.fill_source_spec_id(db, **entry)
saved_by_sku_id = await library.batch_fill_source_spec_ids(db, [entry])
```

四个查询均支持 lock=True。精确匹配原始字符串，单查未命中返回 None，批查按传入编码返回字典，未命中的值也是 None。使用规格编码查询时仍返回全部规格，只有 matched_sku_id 对应的规格是本次命中项。商品查询的 auto_purchase_allowed 不代表每条规格都允许采购。

| 返回字段 | 说明 |
|---|---|
| product_id、product_code、title、images、weight_kg | 商品主键、当前主编码、名称、图片、重量 |
| category_code、category_path | 系统类目及从根到叶子的 id、code、name 数组，无法还原时为空数组 |
| source_id、source_url | 1688 商品 ID 与规范链接 |
| historical_match、matched_sku_id | 是否通过旧码命中，以及规格主键，按主编码查时后者为空 |
| is_active、is_deleted、code_sync_status、code_sync_error、auto_purchase_allowed | 有效性、删除标志、同步状态、错误提示和本次查询的放行标志 |
| skus[] | 每项含 product_sku_id、sku_code、sku_name、source_spec_name、source_sku_id、source_spec_id、original_price、weight_kg、image_url、is_active |

外部 ID 按字符串处理。价格为人民币，重量为千克，内部返回 Decimal 或 None，不能把缺值当零。原始价优先取首次保留的规格正价，不读人工维护成本。规格价为 0 或为空时，取同一商品快照中最高的有效阶梯单价，不按起订量排序。1688 采集返回后，规格自身无有效价格且没有有效阶梯价时，立即显示缺价规格并保留重新采集入口。缺价规格不能直接入库。删除缺价规格后只核对保留项。已有独立正价的规格无需阶梯价。历史商品仍无有效正价时按缺价处理。产品库明细、转入快麦、订单查询和店小秘从产品库取价共用此规则。新入库的规格同步写入该成本，历史数据在读取时计算，保留原始快照。回填需要同时核对本地规格主键、1688 商品 ID 和 SKU ID。相同值幂等，冲突抛 CustomException，批量回填整批回滚。单次返回保存的 specId，批次返回规格主键到 specId 的字典。

## 表结构

正式迁移版本为 epcidentity01。迁移前备份，暂停产品库写入，核查存量编码冲突。迁移包括软删除数据，不会重新取号。可回填现存编码和从来源关联中能确定归属的旧码。已被覆盖且没有来源记录的更早编码无法推断，必须从历史订单或备份核实后补录。降级会移除新增表和字段，需另存新增历史和回填数据。

### epc_captured_product

| 字段 | 类型与约束 |
|---|---|
| id、sequence | INT 主键、INT 类目流水 |
| code、source_id | VARCHAR(80)、VARCHAR(32)，各自唯一 |
| source_url、title、category_code | VARCHAR(160)、VARCHAR(256)、VARCHAR(64)，类目与流水号联合唯一 |
| snapshot、is_deleted | JSON 原采集资料与兼容展示数据、BOOLEAN |
| category_path、is_active | JSON 可空、BOOLEAN 默认真 |
| code_sync_status、code_sync_error | VARCHAR(16) 默认 not_linked、VARCHAR(256) 可空 |

### epc_captured_product_sku

| 字段 | 类型与约束 |
|---|---|
| id、product_id | BIGINT 主键、INT 商品外键及索引 |
| sku_code | VARCHAR(100) 唯一 |
| source_sku_id、source_spec_id | VARCHAR(64)、VARCHAR(128)，可空，各自与 product_id 联合唯一 |
| source_spec_name、sku_name | VARCHAR(1000)、VARCHAR(256) |
| image_url、weight_kg、original_price | TEXT、DECIMAL(12,4)、DECIMAL(18,4)，均可空 |
| sort_order、is_active | INT、BOOLEAN 默认真 |
| created_time、updated_time | DATETIME，创建及更新时刻 |

### epc_product_code_owner

| 字段 | 类型与约束 |
|---|---|
| owner_type | VARCHAR(16)，`library` 表示采集产品库，`kuaimai` 表示快麦档案 |
| code | VARCHAR(100)，与 `owner_type` 组成主键。同一归属类型内，商品和 SKU 的新旧码共享唯一空间 |
| product_id | BIGINT。产品库使用 `epc_captured_product.id`，快麦使用 `epc_item.sys_item_id` |
| sku_id | BIGINT，可空。产品库使用 `epc_captured_product_sku.id`，快麦使用 `epc_item_sku.sys_sku_id`，空值表示商品主编码 |

改码通常只追加归属，停用和软删除不释放。2026-12-21 按 ADR-0046 决策 22 对产品库 COLLECT- 旧前缀执行一次性清理。当前值从商品表和规格表读取。epc_1688_source.sku_links 保存 product_sku_id、source_sku_id、spec_id、sku_outer_id 和可用的 sys_sku_id，epc_1688_mapping.payload 继续保存快麦映射副本。订单中心无需直接更新这些表。

快麦档案同步按系统商品和规格 ID 识别改码，保留旧码并登记新码。快麦档案是本地镜像，删除后重新同步可能产生新的本地主键，历史归属仍沿用快麦系统 ID。规格缺少系统 ID 时，等后续同步拿到该 ID 再登记；发现旧码属于其他快麦商品或规格时，同步停止并保留此前归属。

订单来源为快麦时，可调用 `get_kuaimai_by_product_code` 或 `get_kuaimai_by_sku_code`。接口读快麦归属和当前档案，返回快麦系统 ID、本地档案 ID、当前编码和 `historical_match`；无对应档案时返回 `None`。原产品库查询和 `require_purchase_sku` 继续使用 `library` 归属。历史编码查询命中后，采购仍须检查对应的货源和采购状态。
