# 商品链接采集任务 API

## 2026-11-26：详情模板修复与页面类型边界

实测两个不同品类详情页均能通过现有登录会话正常访问。旧提取器漏读模块化页面的 `window.context.result.data`，并以首个 `h1` 取得店铺标题；价格与规格为空不能据此解释为平台未提供。修复按模块模板读取当前商品的标题、图库、价格及规格模型，先核对商品身份，排除店铺与推荐模块；未知模板保留明确缺失，不猜造规格组合。

模块化详情页可能使用规格价格区间或阶梯价格。区间两端不是两个起批阶梯，必须根据模型中的价格展示类型区分。规格价格保留到实际 SKU；阶梯价只记录真实的数量门槛。页面内嵌数据由浏览器读取，人工审阅快照去除脚本，不能作为结构化商品数据的唯一输入。

结果版本保持 `1`，新增兼容字段 `parser`、`page_type=product_detail`、`price_type`；规格区间使用 `price_range={min,max}`，不能从区间推断数量阶梯。`price_tiers` 为空且列在 `missing_fields` 中，表示未输出阶梯价；若有规格区间或实际 SKU 价格，不再同时报 `price_unavailable`。`weight_raw` 和 `weight_unit` 表示商品级重量；SKU 的重量与单位分别在各 `variants` 中，商品级重量缺失不代表每个 SKU 都没有重量。没有明确单位时保留空单位，不猜测。

真实接口复采验收：两个样本均取得商品标题、5 张主图、15 个真实 SKU。一个样本为单规格维度、规格价格区间与商品级件重；另一个为颜色／尺码两个维度、三档真实起批价及 15 条 SKU 件重。后者没有统一商品级重量，继续如实记录缺失。只替换商品执行器的解析源码层，登录服务、选品执行器及隧道服务保持原容器，保留上一镜像与部署配置用于回滚。历史任务结果不重写，调用方须用新的幂等键重提。

当前任务契约仍只接收商品详情链接。列表页另用列表适配器输出商品摘要、身份、链接与分页信息，不把列表展示字段冒充详情。本轮不新增列表任务接口，不改变商品中心的入库与发布验收规则。解析器负责采集事实和来源，商品中心负责发布完整性。

2026-11-25：业务方授权先落文档，再实现 Collector 的主动提交、状态查询和结果获取。商品中心页面、商品表写入及入库确认由另一位 agent 实现。本服务不注册 RealSexyAdmin 业务路由、不导入后台数据库，不改选品自动领取协议。

## 部署与身份

同一 Collector Compose 项目新增 `product-jobs` 服务，复用已安装 Crawlee＋Playwright 的独立运行环境和稳定版 Chrome。它从私有共享目录只读加载平台会话，使用自己的私有 SQLite 执行队列。SQLite 只记录执行和结果，不复制商品业务库。现有登录网关将 `/collector/v1/` 转给该服务；开发仍由现有 18126 SSH 转发访问，不再开新 SSH 窗口或端口。正式部署使用内网 HTTPS 网关。

商品中心后台持有独立服务凭据，使用 `Authorization: Bearer <service-key>`；不要复用平台 Cookie、用户 JWT 或选品 worker 密钥。Collector 仅保存调用方 ID 与凭据摘要，任务归属从认证结果取得，调用方不能自报别人的身份。服务凭据不得进入前端、请求日志或 Git。商品中心后台还须验证用户对任务的访问权限，不能凭浏览器传来的任务 ID 无条件转发。

## 接口（相对于网关）

| 接口 | 行为 |
|---|---|
| `GET /collector/v1/capabilities` | 当前版本、支持平台、任务状态及结果版本 |
| `POST /collector/v1/jobs` | 提交一条商品链接，立即返回任务 ID，HTTP 202；执行不占用提交请求 |
| `GET /collector/v1/jobs/{job_id}` | 查询本调用方任务的状态、时间、错误原因和结果是否可取 |
| `GET /collector/v1/jobs/{job_id}/result` | 成功任务返回标准化商品资料；未完成或非成功任务返回 HTTP 409 与状态原因 |

提交体：`{"platform":"1688","url":"https://detail.1688.com/offer/123456789.html","session_name":"default"}`。会话名必填，支持 1～48 位中文汉字、英文字母、数字、下划线和连字符，与登录服务使用相同规则。首版仅支持 1688 的指定商品链接，平台列表由 capabilities 宣告；其他平台明确拒绝，不冒充已接入。

`Idempotency-Key` 请求头必填，推荐商品中心生成 UUID。相同调用方、相同 key、相同规范化请求返回同一 job_id；同 key 换内容返回 409。不同调用方不能读到彼此任务，统一返回 404。请求大小与队列长度有限制；不接受浏览器可执行脚本、任意网络地址或任意本地文件路径。

响应统一为 `{code,msg,data}`。时间为 UTC Unix 秒，由商品中心按北京时间等用户时区显示。未知任务返回 404，缺少或失效凭据返回 401，不支持的输入返回 422，队列满返回 429。错误只返回固定原因，不回传 Cookie、请求头、原始浏览器异常或整页脚本。

这里的 HTTP 401 表示商品中心的服务凭据有问题，不是 1688 登录失效。1688 会话缺失体现在任务 state=needs_login；读取这个任务状态的 HTTP 请求仍可成功返回 200。不要将服务凭据、系统用户登录和平台会话三种状态混在一起处理。

终态任务和幂等记录保留七天，清理在后续提交时执行；商品中心应及时持久化业务结果，不能把 Collector 当作商品资料的永久主库。活跃队列上限一千条，单结果上限 1 MiB。凭据按调用方隔离；业务用户之间的权限仍由商品中心后台负责。

## 状态和执行

`queued → running → succeeded / failed / needs_login / needs_verification`。

- queued：已持久化等待执行。串行处理，限制浏览器资源。
- succeeded：有来源身份一致、可解析的商品资料；不代表字段完整或已经入商品库。
- needs_login：没有可用的指定会话，或平台要求重新登录。
- needs_verification：遇人机验证或拒绝页面，停止并保全诊断；不无限重试，不伪装成功。
- failed：网络、页面身份不一致、结构不支持或执行中断等明确失败。

所有任务先写入持久化队列；任务状态、结果与幂等键在同一 SQLite 事务中保存。服务重启后保留 queued 任务，原 running 标记 failed／process_interrupted，不自动重复抓取。一个执行队列只允许一个服务进程持有。对单任务设置总超时，失败不阻塞后续队列。服务关闭取消当前执行并保留中断原因。

needs_login／needs_verification 本轮按终态返回。完成登录或人工处理后，用新的幂等键重新提交。现有平台登录入口不是该商品任务原现场的验证码接管页，本轮不承诺原现场续跑或验证码自动处理。

任务 error_code 的处理建议：

| 原因 | 商品中心处理 |
|---|---|
| session_missing、login_required | 强制检查登录，再按需引导登录 |
| challenge | 提示站点验证／访问限制并停止自动重提，可展示诊断标识 |
| network_error、timeout | 提示连接或执行超时，不把会话直接改成失效 |
| identity_mismatch | 来源商品身份不一致，不允许导入该结果 |
| unsupported_page | 提示商品页面不可用或尚不支持解析 |
| process_interrupted | 服务中断，用户确认后以新幂等键重提 |
| internal_error | 联系运维检查，不能显示为登录失败 |

## 结果结构

结果版本 `1`，包含 `platform`、`source_id`、规范化来源 URL、实际采集时间、标题、图片、币种、价格档位、SKU 资料、重量等可取得字段，并提供 `missing_fields`、`warnings` 和字段来源。金额使用十进制字符串，未知值使用 null 或空数组，不能把缺失字段补成零。未经验证不推断三档价、销量或完整 SKU 组合。

1688 适配从实际页面的公开商品结构、白名单初始化数据或 DOM 读取字段；不把整个 window、Cookie、账号资料或整页内联脚本作为结果。请求只允许平台商品 URL，规范化商品 ID，检查跳转后的身份，不接受任意站点或私网地址。诊断保存到单独私有目录，只对外返回诊断标识，不公开截图或授权资料。

## 商品中心接入顺序

1. 用已有 `/api/v1/selection/platform-session` 系列接口检查平台会话。后台缓存过期时请求实际检查；需要登录时领取短时入口，让本人登录并校验保存。
2. 商品中心后台通过服务凭据直接调用 Collector `POST /collector/v1/jobs`，记录 job_id 与业务用户、原商品链接的归属；前端只访问商品中心自己的业务 API。
3. 轮询状态，建议由 1 秒逐步退到 5 秒。成功后获取 result，展示预览并由商品中心确认入库。
4. needs_login 显示登录入口；needs_verification 显示人工处理提示；network_error 不能当成登录失效。不得循环自动提交来突破验证码。

商品任务返回 needs_login 后，商品中心应使用登录 check 接口的 `force=true` 请求实际复查，避免沿用先前 valid 缓存；不要把旧任务的错误直接写成新的登录状态。商品任务接口不持有 worker 密钥，不会擅自越权回写登录协调状态。

本轮提供独立 Python 客户端、可直接复制的请求样例和部署配置。交付时补充真实部署地址的本机配置文件位置、接口验证结果及真实站点采集的验收范围。

## 给商品中心 agent 的连接说明

当前开发验证配置为：

| 用途 | 服务地址／调用入口 | 认证 |
|---|---|---|
| 登录状态、实际检查、领取人工登录入口 | 商品中心后台调用共享 `CollectorClient` 的会话方法；系统侧桥接见 [平台会话接口](./platform-session-api.md) | 后台持有独立 Collector 服务凭据，系统用户权限由所属中心校验 |
| 提交商品任务、查询状态、读取结果 | 当前笔记本 `http://127.0.0.1:18126/collector/v1` | 商品中心后台独立服务凭据 |
| 平台 Cookie、localStorage | 留在 Collector，不提供下载接口 | 执行器从私有只读挂载加载 |

开发任务 API 的 loopback 地址只适用于当前笔记本。Armbian 上不能照抄这个 localhost 地址；部署至 Armbian 后应把凭据配置文件里的 api_url 改为可达的 Collector HTTPS 网关，再验证证书与连接。当前没有为此开放新的公网端口或部署 Armbian 后台。

实际执行端标识由登录 capabilities 获取；本轮为 `office-validation`。登录状态接口的兼容字段是 `account`，采集任务字段是 `session_name`，两者填同一个会话名，例如 default。

已有前端登录调用封装：`frontend/web/src/api/module_selection/platform_session.ts`。登录调用顺序为 capabilities → GET 状态 → 必要时 POST check 并等待完成；需要人工登录才 POST access → 查询 operation → POST operation/{id}/entry → 打开短时入口。成功保存后重新检查状态。不要在商品中心页面调用 `/platform-session-worker/`，那是 Collector 的机器接口。

任务 SDK 位于 `backend/app/plugin/infra/crawler/product_jobs/client.py`，只依赖 httpx，不要求商品后台安装 Crawlee 或 Playwright。后台通过私有配置文件读取服务地址与密钥；本机已生成的文件位于 worktree 忽略目录 `.agent/runtime/machine/product-service-credentials.json`，不要复制进代码、前端或 Git。

```python
import os
from uuid import uuid4
from app.plugin.infra.crawler.product_jobs.client import ProductJobsClient

# 商品中心先验证当前用户有权限，再创建业务任务并固定保存该幂等键。
request_key = str(uuid4())
async with ProductJobsClient.from_file(os.environ["COLLECTOR_PRODUCT_CREDENTIALS_FILE"]) as collector:
    job = await collector.submit(
        platform="1688",
        url="https://detail.1688.com/offer/123456789.html",
        session_name="default",
        idempotency_key=request_key,
    )
    # 将 job["job_id"]、request_key、发起用户和商品链接关联存入自己的业务记录。
    status = await collector.status(job["job_id"])
    if status["state"] == "succeeded":
        product = await collector.result(job["job_id"])
        # 商品中心展示预览、检查 missing_fields，由自己的业务流程决定是否入库。
```

提交响应不确定时使用原幂等键重试，不要每次生成新键。浏览器页面只能访问商品中心自身的业务接口；商品中心后台代调 Collector。SDK 的 HTTP 错误会抛 `httpx.HTTPStatusError`，可按 response.status_code 和 response.json() 映射为用户提示，不回显整个异常或服务密钥。

提交成功示例（data 中时间为示意）：

```json
{"code":0,"msg":"success","data":{"job_id":"0123456789abcdef0123456789abcdef","platform":"1688","session_name":"default","url":"https://detail.1688.com/offer/123456789.html","state":"queued","created_at":1800000000,"updated_at":1800000000,"error_code":null,"diagnostic_id":null,"result_ready":false,"replayed":false}}
```

成功结果的 `data` 字段例如：

```json
{"result_version":1,"platform":"1688","source_id":"123456789","url":"https://detail.1688.com/offer/123456789.html","collected_at":1800000010,"title":"商品标题","images":[],"currency":"CNY","price_tiers":[],"sku":{"properties":[],"variants":[]},"weight_raw":null,"missing_fields":["images","price_tiers","sku","weight"],"warnings":["price_unavailable","sku_unavailable"],"field_sources":{"title":"dom","images":"dom","price_tiers":"page_data","sku":"page_data","currency":"platform_default"}}
```

价格字段为十进制字符串；SKU 的 `available_quantity_raw` 仅保留平台可订购提示，不当作商品中心自己的库存。`weight_raw` 未推断单位。currency 当前为平台默认 CNY，来源明确标注 platform_default。缺失字段不能导入为零；是否允许先录入不完整资料由商品中心业务规则决定。

## 本轮部署与验证

### 笔记本在办公内网和外网测试

两种网络均可继续使用同一 `Collector-外网` 保存会话及公网跳板，商品中心后台配置无需随网络切换：`api_url` 均为 `http://127.0.0.1:18126/collector/v1`。链路为笔记本后台 → 本机 SSH 转发 → 公网跳板 → 办公室 Collector 网关 → product-jobs。在办公内网时也可以保持这条链路，不必改成内网 IP。

此地址要求商品中心后台直接运行在建立隧道的同一笔记本上；若后台位于 Docker、另一台电脑或 Armbian，localhost 指向不同运行环境，不能照抄。Collector 网关目前只监听宿主机回环地址，直接访问内网 IP 的 18126 并未开放；正式内网 HTTPS 网关仍待部署。

SSH 能登录并不代表端口转发正常。连接后先以后台服务密钥调用 capabilities 验证；无密钥返回 401 是服务可达但未鉴权，连接拒绝或超时则先排查隧道。常驻命令脚本用于运维操作，SSH 端口转发本身不依赖该脚本；人工登录页面还需要单独兑换短时入口，不能用根地址的 401 判断商品任务 API 不可用。

已在同一 Collector Compose 项目增加 product-jobs 服务，借现有登录网关发布 `/collector/v1/`，没有新增宿主机或公网端口。登录服务、选品 worker 与 FRP 容器标识未变；商品任务使用独立持久化卷，平台授权只读挂载，过期授权按 needs_login 返回，清理由登录服务负责。已有任务在服务更新后仍可查询，状态和结果保留。

已验证真实 HTTP 鉴权、异步提交、幂等返回、调用方隔离、状态与结果接口、缺少会话不伪造结果，以及服务更新后的执行队列保留。独立无外网容器使用真实 Crawlee＋稳定版 Chrome 验证会话注入与内联 JSON 字段提取；合成测试不等于真实站点所有字段可得。

本轮聚焦回归测试共 37 项通过，包含只读挂载下的过期会话处理；真实 Crawlee 合成验证码页验证 needs_verification 分类、诊断快照与冷却，避免把失败回调异常误报为内部错误。隔离浏览器另验证 HTTP 403 在页面对象尚未建立时仍返回 needs_verification，并保存原因记录；此时不保证有页面截图。ADR 引用、生成物、PII 和迁移历史检查通过；未新增业务迁移，未提交或推送代码。

使用业务方此前提供的商品链接和已保存 default 会话，真实任务已完成提交 → 执行 → succeeded → GET result，取得标题与 9 张商品图片。本次实际没有提取到价格档位、SKU 和重量，均在 missing_fields／warnings 标注；不能把接口跑通描述为完整商品信息采集或三档价已验收。页面和商品入库仍未修改。

本轮不写 RealSexyAdmin 商品表，也不新增业务数据库迁移。执行数据位于 Collector 专用持久化卷，业务结果仍需商品中心持久化后纳入其商品数据库备份；没有假定未确认的外接盘路径，新结果卷尚未加入外接盘备份计划。


## 2026-11-26：详情解析修复（尚未部署验收）

取消任意首个 h1 和 document.title 的商品标题兜底；匹配当前商品的 subject、offerTitle、title 优先，og:title 作为元信息兜底。仅店铺标题的页面不能据此成功。价格及规格仅在匹配商品身份的数据范围内提取，支持该范围下 priceModel/currentPrices 和 skuModel/skuProps/skuMap 的嵌套结构；内联 JSON 保持对象范围，不再在整段脚本中分别拿第一个价格或规格字段。未知结构不猜造规格与价格。

商品数据最多额外等待八次，每次间隔半秒，然后仍进行访问、登录和验证分类。缺失价格、规格、图片的 field_sources 值为 null；任务 succeeded 的既有语义不变，仍不代表发布资料完整。

离线回归覆盖店铺标题、offerTitle、商品范围隔离、内联多商品、字段来源、延迟加载和等待上限。测试使用虚构数据，尚未完成用户提供的真实详情页对照；不能把这些回归通过当作真实页面全字段验收。本轮未增加列表页能力。
