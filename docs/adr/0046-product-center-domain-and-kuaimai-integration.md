# 商品中心作为独立业务域，对接快麦 ERP 商品档案并采集 1688

> 状态：已采纳（2026-11-21）；2026-11-22 就地修订决策 5 与后果段范围句、追加决策 9（同步根下拉数据源）、决策 10（类目顺序还原快麦）与决策 11（类目联动与 SKU 展开），编号不变。

## 背景

要做一个「商品／产品中心」：拉取快麦 ERP 商品与类目、发布商品到快麦、按 1688 链接采集并导入，
发布时按规则自动填基础信息以简化录入。快麦的凭据已备齐。

三个必须先说清的前提：

1. 这不是内务中心的一个 Tab，也不是电商域的子模块——它有自己的商品主数据、编码规则与发布状态机。
2. 本仓已有 `ADR-0022`（商品成本以系统 SKU 表为唯一事实来源），本域也要存成本价，
   两者关系若不写明，后人会把它当成对 `ADR-0022` 的违反而重开那条 ADR。
3. 第三方对接统一归 `backend/app/plugin/infra/integration/`（`ADR-0035`），
   旧客户端 `kuaimai_client.py` 是简化占位实现，与快麦真实协议不符，且 `ADR-0027`
   里的电商订单数据源只实例化了它、并未调用其方法。

## 决策

1. **新开「商品中心」为独立业务域**。域名 `product`，中文「商品中心」；
   三样同词：`docs/product/`、`docs/product/CONTEXT.md`、`backend/app/plugin/module_product/`；
   `domains.json` 单独登记，测试目录按 T1–T8 落在 `backend/tests/module_product/` 与
   `backend/tests/live/product/`。内务中心「快麦账号」空 Tab 保持占位不动。
2. **表前缀 `epc_`**，为 `ecommerce_product_center` 的缩写，属业务方历史命名。
   它偏离 `docs/新建模块规范.md` 的「前缀＝域简名」，故在此写明理由：
   命名沿用既有口径，不改变域边界；**`e` 不表示本域归属电商域**。
   先例是 `ADR-0004` 的 `iac_`（Internal Affairs Center 缩写，同样是缩写而非域归属）。
   本域仍是独立域，域名、目录、术语表、登记条目一律不挂电商域。
3. **成本价两套并行**：本域建成本价字段，来源是 1688 采集的最贵档价格，
   用途是发布到快麦商品档案的 `purchasePrice`；与电商域 SKU 成本主表互不引用、
   互不覆盖，本期不参与利润计算。
   > _Contradicts `ADR-0022` only if 本域成本价被当作系统商品成本的权威来源；本域明确不作权威来源，
   > 只是发布快照。此边界写在此处，避免后人重开 `ADR-0022`。_
   将来若两处需要关联，另开 ADR 讨论，不在本期臆测。
4. **第三方对接不另起炉灶**。沿用 `ADR-0035` 定的 `backend/app/plugin/infra/integration/`，
   在 `kuaimai_client.py` 原地重写，不建新子模块、不写第二条同主题 ADR。
   旧调用方 `ADR-0027` 的电商订单数据源只做了 `KuaimaiClient(redis)` 实例化，
   故保留构造签名即可；删掉 `list_shops()`、Bearer 换令牌与 Redis 缓存令牌逻辑——
   快麦凭据由邮件下发的四件套构成，`access_token` 不走换取接口。
5. **接口选型**：统一 POST 到 `https://gw.superboss.cc/router`，`method` 为公共参数，
   ASCII 排序 + HMAC_MD5 签名。**商品分类树（本域主数据）用 `erp.item.seller.cat.list.get`**，
   快麦类目字典 `item.classify.list.get` 降为辅助（本账套实测仅「成人」一条，不参与树与商品归属）；
   拉商品 `item.list.query`、编辑／停用写回 `erp.item.general.addorupdate`、判存 `item.single.get`。
   2026-11-22 只读实测：业务方口语的「商品类目」＝官方「商品分类」`seller cat` 多级树
   （`cid`/`parentCid`，100＋ 节点，含截图那棵），商品归属全在 `items[].sellerCats[].fullName`；
   `catId`／`classify{}` 大多为 null，仅作快照。两套体系不可混用：发布 `catId` 用类目 `id`，
   `sellerCids` 用分类 `cid`。客户端需补 `get_seller_cats()`。
   **官方无删除商品／下架接口**，停用以 `activeStatus=false` 落地且会连带停用所有规格。
   不走「快麦通商品中心」`kmt.api.scm.*`（那是多平台铺货导入，不是 ERP 商品档案）。
   `open.token.refresh` 一小时只允许一次，本期只实现不调用。
   2026-11-21 已用只读探针验证 `open.system.time.get`／`item.classify.list.get`／`item.list.query`
   三个 method 全部 `success=True`。
6. **发布幂等**。先落「待提交」再调快麦、回写状态；超时不盲目重试；
   用 DB 唯一约束拦「同一商品二次发布」；本地持久化快麦商品标识与主商家编码映射，
   修改走 `id`，不依赖官方未写明的「编码重复＝覆盖」行为。
7. **编码规则**。规格商家编码在主商家编码后加 `-1`、`-2`…；商品名称取 1688 标题作默认值、
   允许人工改成任意名称、不做强制精简；三档价格取最贵三档，成本价取最贵档。
   **主商家编码的前缀与自增规则由业务方在看到快麦类目清单后给出，拿到前不实现编码生成模块。**
   官方无「按前缀查最大序号」接口，自增序号须本地维护序列表。
8. **凭据只留四个必须键**：`KUAIMAI_APP_KEY`、`KUAIMAI_APP_SECRET`、
   `KUAIMAI_ACCESS_TOKEN`、`KUAIMAI_REFRESH_TOKEN`，值只放被 Git 忽略的
   `backend/env/.env.{ENVIRONMENT}`，代码只留字段名与空默认值。
   `KUAIMAI_APP_TITLE`／`KUAIMAI_COMPANY_ID` 不参与任何请求，不纳入配置。
9. **同步根下拉取快麦实时一级根**（2026-11-22 就地追加）。`GET /product/archive/remote-root-cats`
   调 `KuaimaiClient.get_seller_cats()`，只留 `parentCid=0` 的一级根（含快麦内置 `cid=-1`「未分类」），
   排除 `cid=0` 占位行，按名称排序；本地 `epc_seller_cat` 只用于页面左侧分类树展示，不作为下拉来源。
   快麦拉取失败时下拉为空并提示，不拿本地旧数据冒充实时根。
   页面布局固定为左侧分类树侧边栏 ＋ 右侧商品详情／列表。
10. **类目树顺序按快麦返回顺序还原**（2026-11-22 就地追加）。快麦 `erp.item.seller.cat.list.get`
    返回数组里同父节点的兄弟次序即快麦界面显示次序，不能用 cid（雪花 ID）排序——实测按 cid 排与快麦界面顺序不符。
    `epc_seller_cat.sort_order` 记录该下标（补链节点排在同层真实节点之后），`cat_tree` 按
    `level, sort_order, cid` 排序返回。存量行 sort_order=0，须重新同步该根后顺序生效。
    同步成功后前端把商品列表重置到第 1 页再刷新；表格区独立 flex 撑满高度、分页固定底部，避免只显示 3 行。
11. **类目联动与 SKU 展开**（2026-11-22 就地追加）。点左侧类目 → 右表只显示该类目下商品：
    `list` 带 `seller_cat_cid`，服务层按 `parent_cid` 取该类目整棵子树 cid，再经 `epc_item_seller_cat`
    关联表筛商品 id（点父类目自动带出子类目商品）。SKU 同步时已全量落库、列表接口经 `skus` 返回，
    前端用 `type="expand"` 在主商品行下方内嵌 SKU 子表，不另拉接口。编码前缀自增仍待业务方给（决策 7 未解锁）。

## 后果

- 2026-11-22 就地改判据（原「第一期只做拉商品、拉类目、新建发布、1688 导入」作废）：
  第一期做商品档案页（左商品分类树 ＋ 右商品表）、**手动按钮同步**（选一个根类目 →
  全量拉回 → 落库层按 `sellerCats[].fullName` 过滤 → 按本次范围重建本地从属副本）、
  商品**编辑与停用**写回快麦（停用即 `title="待删除"` ＋ `activeStatus=false`）、两套字典落库。
  不做定时同步（商品A3 手动按钮与之一致）、不做 `last_seen_at` 灰度保留／增量／diff 合并、
  不做多根累积副本、不做 1688 页面解析（登录墙＋反爬，另轮再定）、不做主商家编码生成与新增发布
  （编码规则待业务方给，决策 7 未解锁，不做半实现）。仍不预览、单条，不做员工／订单／库存／
  类目映射／图文详情／批量。范围外的一律不做，不自行扩展。
- 三档价格借用 `otherPrice1~3` 是本域自定义约定（官方无阶梯价字段），
  须在设计文档与本 ADR 同时留痕，否则后人无从解释。
- 1688 页面解析可行性尚未验证，须先只读核实；若有登录墙或反爬，另报方案再定，
  不自作主张换技术栈。
- 本域唯一一条 ADR 收全部设计结论；后续号段用完再向业务方要。
