# Collector 共享基础接口

2026-11-26：业务方确认商品中心和选品中心的 service 通过 infra 客户端调用 Collector，不让商品业务依赖选品路由。先记录本设计，再实现。

## 范围和职责

`infra/crawler/collector_client.py` 提供任务与会话操作，只有 httpx 依赖。中心负责系统用户鉴权、操作发起人隔离及业务入库，infra 负责连接和服务鉴权，Collector 保管平台凭据并运行浏览器。选品旧协调接口保留兼容，不迁移历史 Redis 操作，也不在本轮改变权限节点。

共享前缀沿用 `/collector/v1` 和现有独立 Bearer 服务凭据。任务接口不变，新增 `POST /sessions/status`、`POST /sessions/check`、`POST /sessions/access`，请求体为 platform、session_name；check 可传 force（默认 false）。GET 状态改为 POST 只是避免中文名称进入 URL，不会启动浏览器。check/access 返回 operation_id，使用 `GET /sessions/operations/{id}` 轮询，access 完成后通过 `POST /sessions/operations/{id}/entry` 一次领取短时票据。客户端根据可信配置的浏览器 origin 构造入口，Collector 不接受调用方传入任意跳转地址。

这里的“状态查询”语义为只读查询，HTTP 方法实际为 POST。服务进程重启后操作记录清空，应重新查询状态并按需申请新操作。操作本身没有跨重启幂等保证，提交超时后先查询已知 operation_id，不无条件重试人工登录。入口领取即消费，传输失败时重新申请 access。

状态查询区分 saved（本地存在未过期授权）与实际 state；saved 不等于 valid。正常成功验证缓存十二小时并持久保存；授权文件变化、过期或采集异常使其失效。具体升级规则见本文后续十二小时章节。浏览器操作串行，其他平台／会话占用窗口时返回 window_busy，不关闭他人的窗口。check/access 超时后取消，不自动重试；操作记录保留十分钟，按服务调用方隔离。人工登录仍由本人完成并点击校验保存，不自动登录、不绕过验证码。

服务鉴权不依赖浏览器 Cookie，不公开 Cookie／localStorage／profile；操作进度不携带入口票据，票据领取一次且九十秒过期。共享服务密钥仅在各中心后台使用；共用一个客户端身份时，中心必须额外维护系统用户与 operation_id 的归属，不把 Collector 的服务级隔离当作用户级权限。

## 部署与兼容

网关 sessions 路由转到登录进程，其余任务仍转 product-jobs。登录进程读取私有摘要登记文件，和任务 API 使用同一摘要校验实现，原个人浏览器入口继续使用短时票据。正式部署通过只读挂载提供登记文件；当前独立验证部署将摘要复制到登录持久化私有目录。选品已有机器轮询链路保留，不能同时把旧操作与共享操作当作同一 operation_id。

部署覆盖文件为 `backend/app/plugin/infra/crawler/login_deploy/compose.shared-api.yaml`，使用现有 PRODUCT_JOB_CLIENT_REGISTRY 配置；网关需包含 `nginx-product-jobs.conf`。登录进程默认读取 `/data/service-clients.json`，摘要更新时两个进程必须同步，服务端不存原始服务密钥。

本轮不提取业务调度、日目标、类目关键词、商品入库或市场指标。候选的后续共享项需与业务方讨论后再实施。新接口验收采用合成会话与真实 HTTP 鉴权、缓存、跨调用方隔离、入口单次领取及忙窗口测试，不以商品公开页成功证明登录有效。

## 中心 service 接入

内外网笔记本测试继续使用现有 SSH 转发：`http://127.0.0.1:18126/collector/v1`，私有配置的 api_url／api_key 和任务接口相同。页面只调用自己中心的后台 controller，service 校验本中心权限、登记操作所属系统用户，再使用以下共享方法。无需把 Collector 客户端或凭据放进前端。

```python
from app.plugin.infra.crawler.collector_client import CollectorClient

async with CollectorClient.from_file(credentials_file) as collector:
    status = await collector.session_status('1688', '采购主账号')
    # saved 仅表示授权文件存在；unknown 或过期时发起真实检查。
    operation = await collector.check_session('1688', '采购主账号', force=True)
    # 持久记录 operation_id 与系统用户归属，然后定时调用：
    progress = await collector.session_operation(operation['operation_id'])
    # 需要本人登录时调用 login_access，轮询 completed 后领取一次入口：
    access = await collector.login_access('1688', '采购主账号')
    # 等待 access 对应操作 completed，再由用户点击触发领取：
    # entry = await collector.login_entry(access['operation_id'])
    # 其中 entry['url'] 仅返给该操作的发起人，禁止记录到业务日志。
```

检查与登录不要像示例展示顺序那样无条件接连启动，需根据轮询结果分支；running 时先等待。接口错误通过 httpx.HTTPStatusError 返回，409 window_busy 表示已有浏览器操作，401 只表示服务鉴权失败。缓存命中时 check 返回 operation_id=null，直接使用 result，不轮询空标识。旧选品接口的 operation_id 和该接口不可混用。

## 实测和后续讨论项

### 2026-11-26 后续授权：诊断、识别和原子写入

业务方已确认按顺序实施两项提取，并检查原子写入。先将截图、无脚本页面、结构化原因、受限大小、私有权限与文件摘要清单统一到 infra；选品保留 task_id/run_id、阶段、ASIN 期望值等业务关联和每批去重上限，商品执行器保留 job_id 与诊断标识关联。诊断失败不得覆盖原采集错误；没有页面对象也保存原因，截图缺失必须记录。

再提取已有的页面验证标志、验证地址、明确登录跳转和 HTTP 拒绝信号。共享判定返回状态、原因和命中依据；登录成功仍必须使用站点明确成功证据。HTTP 401／403／429 只表示访问受限，不宣称账号失效或必然存在验证码；业务调用方仍决定暂停、冷却和人工处理。不同平台的字段抽取、市场校验及年龄确认保持原策略，不自动求解验证。

私有 JSON、诊断 HTML／PNG／原因与摘要清单复用同目录唯一临时文件写入再原子替换，写入前刷新文件数据；失败时保留旧文件并清理临时文件。目录父级需由部署方提供受控私有位置。本轮不引入备份框架，也不宣称单文件原子替换等于整批事务或完整掉电恢复。验证包含注入替换失败、并发临时文件、无页面诊断、快照去脚本与大小限制，以及识别优先级。

实现与核查结果：共享现场机制位于 `infra/crawler/diagnostics.py`，选品的诊断关联、次数上限、业务原因说明及恢复备份格式保持兼容。1688 使用统一的截图、页面、reason.json 与摘要清单；原始业务错误不因留证失败被覆盖。共享识别位于 `access_signals.py` 和 `amazon_access.js`：1688 登录与商品采集使用相同识别机制，Amazon 原有识别代码移入 infra 并保持既有优先级。403 的商品任务仍暂停为 needs_verification，但 error_code 为 access_denied，不冒充已发现验证码。

核查发现会话与商品结果 JSON 已使用原子替换，本次统一其他证据文件并增加 flush／fsync；Windows 目标文件短暂占用采用最多六次有限重试。SQLite 执行队列仍使用原事务机制。全套选品及相关共享回归共 184 项通过，随后对最终调整的证据写入与商品任务分支再次聚焦验证；独立无外网真实 Chrome 验证正常字段提取、验证码留证、HTTP 403 分类。登录与商品执行器已更新；选品 worker 运行镜像本轮不重建、不打断当前业务，选品源码适配随下一次正常发布生效。未提交、推送代码，未扩大备份范围。

本轮 45 项相关回归通过，覆盖真实 HTTP 服务鉴权、共享客户端、中文会话、授权撤销后的缓存失效、操作调用方隔离及入口一次领取。Collector 验证部署已完成状态查询、无保存状态检查与操作轮询；此验证没有访问真实平台，不代表平台真实登录或字段解析验收。选品旧 controller/service 继续兼容已有 Redis 协调，未强制迁移历史操作；商品中心的新 service 直接使用 CollectorClient。后续选品业务改接统一客户端时，应保持本中心的权限与操作发起者约束。

以下仅为发现，待业务方确认，不在本轮实现：

- 异常现场通用写入：`module_selection/collection/diagnostics.py` 和 `infra/crawler/product_jobs/ali1688.py` 都会写页面、截图和原因。可将安全遮罩、大小限制、私有文件权限及写入机制统一放 infra；选品 task_id/run_id 与商品 job_id 的业务关联留在调用方。
- 站点拒绝与登录识别：登录服务和采集适配分别识别验证页面。可共享已验证的站点信号与结构化判定结果；商品字段抽取和不同平台业务含义不混为通用规则，也不把 HTTP 403 直接等同账号失效。
- 备份机制：选品批次和诊断备份含业务目录与保留规则。可再抽取校验、原子写入等通用机制；备份范围、保留天数和业务恢复验收仍属于各中心。

浏览器引擎、流量冷却、快照脚本、平台授权存储已经在 infra，无需重复搬迁。类目、关键词、每日目标、手动优先级、市场证据及商品入库不建议提取。

后续部署更新：2026-11-26 的 [Amazon 任务研究](./amazon-task-investigation.md) 已将完整共享 infra 和选品采集适配部署至 worker；因此上文“本轮 worker 不重建”仅描述共享接口开发那一轮的验收状态，不代表后续 worker 仍停留旧版本。Amazon 实际仍遇到人工验证阻塞，部署完成不等于采集稳定性验收。

## 登录页当前会话名显示修正

业务方反馈开始登录后会话名显示空白。实时查询确认活动会话仍为 default-1688，服务端未清空名称；当前前端将输入框设为 disabled。修改为保留当前名称且 readOnly，仅锁定平台选择；定时状态更新不得用空值覆盖已显示名称。只读状态不打开会话候选菜单，并明确只读文字颜色。仅更新静态页面，保留部署前 HTML 回滚文件，不重启或关闭正在进行的人工登录。此修正不宣称已经证明空白显示的浏览器根因。

截图补充确认：文本框内仍为 default-1688，原 disabled 样式将文字与背景同时变灰，造成像被清空的视觉效果。在线修正以部署前 HTML 为基础只改只读交互和文字对比度，保留已有中文标题、说明及输入相关内容；没有用仓库通用页面覆盖这些部署差异。运行镜像已完成同样静态页更新并保留回滚镜像，正在进行的 1688/default-1688 登录没有关闭。代码本轮未另行提交或推送。

## 1688 新首页登录标志适配

业务方反馈商品中心得到 saved=false／unknown／unrecognized_page／fresh=true。实时检查证实浏览器已有个人账号面板，但 default-1688 授权尚未导出；fresh 仅表示检查缓存新，不表示授权有效。当前首页已无旧头像 _avatarLogo_，账号展示为可见且非空的 userName-- 链接，目标为 work.1688.com 的账号中心；旧退出菜单选择器无法覆盖新布局。

修正采用站点配置增加这一具体账号标志，保留旧退出规则；须验证新标志在未登录对照中不成立，并继续让验证码、登录跳转优先拒绝。若需重启登录组件，必须先在当前专用浏览器中用更新规则实际校验并保存授权，再更新配置并重启；不凭首页可访问或 HTTP 200 保存，不把 unknown 直接改 valid。最终通过商品中心同一服务客户端实际复查 saved 与 state。

验收结果：新首页可见且非空的账号中心用户名链接，在已登录上下文匹配，在全新游客上下文不匹配。window.userId 在游客页面也可能存在，不能单独作为登录成功证据；头像空链接可能有 DOM rect 但宽高为零，不能据 getClientRects().length 推断可见。更新站点配置前，通过新规则在当前专用浏览器实际校验并导出 default-1688；保留旧配置备份，再重启登录组件。随后使用商品中心相同 CollectorClient 与后台服务凭据强制检查并轮询，真实返回 saved=true、state=valid、reason=verified、fresh=true。未修改商品中心准入规则，未手工把 unknown 回写成 valid；不需要用户再次登录。此次为运行时站点适配配置修正，未推送新增代码。

## 频繁无法判断的现场核对

业务方反馈经常显示“暂时无法判断／网络或平台异常”。本次以商品中心同一服务凭据读取并实际检查，原状态和本次状态均明确为 saved=true、verification_required、challenge，非 unknown。登录组件存在活动的 1688/default-1688 人工窗口；当前页面 #nc_1_wrapper 与 .nc-container 可见。已保存共享诊断，人工查看截图确认真实滑块验证页及验证失败提示，非仅由隐藏 DOM 推断验证码。

现场位于登录组件私有目录 frequent-session-check，诊断标识 1cfd9a03860a450ba6ae02638b6d5a8b。保留授权文件，不解除验证码、不反复请求平台、不自动点击滑块。商品中心应将 verification_required 映射到“需要人工验证”，将 window_busy、network_error、unknown 分开；本轮未读到商品中心当前 UI 实现，不能声称已经修改其页面或已证实全部历史 unknown 都来自验证码。当前六十秒缓存与串行窗口策略未改；不能以延长缓存或回写 valid 掩盖真实验证。

## 十二小时免重复浏览器检查（业务方确认）

成功登录校验并保存后，普通状态查询和非强制检查在十二小时内复用已验证结果，不启动浏览器、不重新导航、不要求重新登录。明确 force=true 仍执行实际检查；十二小时到期仅表示需要重新检查，不直接要求登录。平台可提前使 Cookie 失效或要求验证，十二小时不是平台承诺。

授权文件记录实际 verified_at，正常缓存跨服务重启保留，并与授权文件版本绑定。授权默认及站点有效期调整到十二小时；旧文件没有验证时间时不得按当前时间伪造新验证。既有验证码与异常不得因发布新策略而被清成正常。

采集端发现登录失效、验证码、站点拒绝或网络异常时写共享私有健康记录，使该版本的正常缓存立即失效，保留各自具体原因，不把网络异常当掉线。健康记录与授权版本绑定，旧任务的迟到失败不能影响重新保存的新授权。商品执行器仍只读加载授权，健康记录使用独立共享目录。负面结果短期复用以避免反复检查；人工成功校验并保存或显式强制检查成功后，才恢复正常。各中心普通检查须 force=false；用户明确要求“强制检查”时才传 true。

补充：已记录的异常不会因为六十秒过去就自动重新打开浏览器。状态保留具体异常原因并标记 requires_attention；普通检查返回该结果，用户明确 force=true 或人工校验保存后才重新验证或恢复。异常结果的 fresh 仍表示结果时间是否较新，不与“是否需要关注”混用。

部署验收发现旧容器退出后留下 Chrome Singleton 锁，使启动错误被旧实现统称为 network_failed。已在确认锁所属旧容器不存在、无对应 Chrome 进程及无活动 socket 后，备份并清理失效锁，仅移除锁链接，保留所有 Cookie 和 profile 数据。新增检查阶段诊断，将启动、页面导航、识别和保存状态异常分开；异常时保存脱敏现场与错误类型，不把所有代码或启动错误说成平台网络故障。

### 十二小时策略交付与验收

已部署登录镜像 crawler-browser-login:session12h-20261126 与商品执行器 collector-product-jobs:session12h-20261126，两个组件共享 session-health 私有卷，授权目录在商品执行器中保持只读。站点授权 TTL 已设为 43200，保留配置、Compose 和环境回滚副本；选品 worker、FRP 及其他应用未重启。

离线实际镜像验证：模拟接近十二小时的正常授权，普通检查不创建操作、不启动浏览器，重建 SessionAPI 后仍复用；异常立即覆盖正常缓存，旧版本失败不影响新授权。共享回归 98 项通过，新增诊断分支与缓存行为又通过聚焦检查，后续以最终运行结果为准。

在线连续三次普通检查均 cached=true、operation_id=null。当前真实会话仍保存授权，但最近一次实际检查为 network_error/network_failed；部署未把它改成 valid。已有异常会持久保留 requires_attention=true，普通检查不再自动重开浏览器，用户明确强制检查或人工校验保存后才恢复验证。正常十二小时路径以隔离测试证明，不声称当前异常会话已经正常。

本次代码、集成部署定义及文档位于当前 worktree，未额外提交或推送。商品中心普通检查应传 force=false；只有用户明确要求强制检查时才传 true。单纯状态刷新使用 sessions/status，不调用实际检查。

### 单窗口与普通检查耗时核对

业务方反馈 browser_start_failed 并询问多人访问。实时确认登录容器运行 session12h 镜像，restart_count=0；最新两份诊断是 recognition／TargetClosedError，较早一份才是 browser_start／RuntimeError。当前 manager.active=null，不支持将所有失败归因为人工窗口占用。容器内存上限二 GiB，采样峰值约九百二十八 MB，memory.events 的 oom 与 oom_kill 均为零，本次没有 OOM 证据。

同一服务客户端实测 force=false 的普通检查约零点零九三秒，cached=true、operation_id=null，未启动浏览器；结果保留 unknown／check_failed。商品中心若反复长时间检查，应核对实际请求 force 值，不能未经核对断言调用方传错。force=true 显式绕过缓存执行真实检查。

人工登录单窗口与服务并发分开：查询与缓存检查不独占窗口；已存在同一会话窗口时复用，其他会话返回 window_busy，当前未实现排队。点击校验并保存会关闭窗口释放占用；只关前端标签页不等于取消远端操作，开始登录起十五分钟到期后自动关闭。十二小时缓存不占用人工窗口。用户遗忘关闭可导致另一个会话暂时无法人工登录，但不应被标成 browser_start_failed。TargetClosedError 的具体关闭原因尚未查明，不声称已根治该异常。

## TargetClosedError 修复排查

业务方明确要求修复真实会话检查错误。已有两次 recognition／TargetClosedError 的异常现场仍能正常保存首页 HTML 与截图，capture_errors 为空，主页面并未整体失效。先通过同一 NativeLoginManager.check 路径记录具体抛错栈、目标页关闭状态与浏览器连接状态，再据实际来源修复；不重放登录操作，不通过缓存代替真实强制检查验收。若源于短暂子框架替换，仅允许跳过已脱离的非主框架，真实主页面关闭与可见验证码仍必须阻断。

修复证据：原路径重现到 inspect_access 的子框架 Locator.is_visible 调用抛 TargetClosedError；同一异常记录中 page_closed=false、browser_connected=true，且异常截图和 HTML 捕获成功。新增回归在原实现稳定出现三项失败，两项真实主页面／仍连接框架错误用例保持阻断；修正后五项均通过。现在只在非主框架已脱离、主页面仍打开时，重新获取当前 frames 并只读复查一次；替换后的可见验证码仍识别，连续两次不稳定返回 page_changing，不据此认定登录有效。

会话分类对 page_changing 提前返回 unknown，不允许用页面其他用户名标志覆盖不完整的验证检查。商品执行器对该状态暂停并保留现场，同时将共享健康记录原因映射成任务接口支持的原因码，避免异常原因越过白名单导致执行器退出。全部共享回归 109 项通过。

独立修正复现的真实 NativeLoginManager.check 已返回 valid／verified，授权经实际校验后保存。已部署登录及商品执行器 framefix-20261126 镜像，保留原镜像与环境回滚点；其他应用、FRP 和选品 worker 未重启。正式 API 以 force=true 执行真实检查，操作 completed，返回 saved=true、state=valid、reason=verified、fresh=true、requires_attention=false；并非缓存命中。正常十二小时缓存策略保留。

## 普通检查自动化与六十秒旧口径核对

业务方确认普通会话查询应由系统服务处理，不需要使用者手动点检查，也不依赖 AI agent 保持在线。商品中心接入应在页面加载或采集前调用轻量 status，正常十二小时内使用缓存；确需实际检查时由 service 统一发起并轮询，验证码或登录失效再提示人工，不能每分钟强制导航平台。商品中心页面和采集前自动调用代码由该中心负责，本轮未核对其具体实现，不声称已经完成该中心自动化接入。

运行时实测 framefix 镜像的 VALID_SECONDS=43200，站点 ttl_seconds=43200；当前授权 verified_at 为北京时间 2026-11-26 15:30:48，expires_at 为次日 03:30:48，健康记录无异常。验证后约七分钟的 force=false 请求仍在零点零九四秒返回 cached=true、operation_id=null、valid/verified。该证据否定“当前正常会话六十秒后必定重开浏览器”的解释，不能用两次快速缓存命中倒推过去某次慢请求是缓存过期。

缺少慢请求当次的 operation_id／响应链路，尚不能认定那次慢的具体原因；可能性不得当作结论。十二小时及 framefix 代码已部署，后续改动尚未推送 master；仓库旧版六十秒规则不能代替当前部署事实。原先六十秒短缓存只涉及旧规则及异常结果的新鲜度，不是正常会话的十二小时有效期。

## 仓库与 Collector 发布同步

业务方要求立即同步部署。已在隔离发布检出基于 master 的 66c2a60d 发布 fc024b9d，二十个文件涵盖十二小时会话复用、健康记录、脱离框架修复、部署覆盖、站点模板及回归与接入说明；未发布选品业务页面、数据库迁移或私有配置，未新增或改号 ADR。隔离检出全部共享回归 109 项通过，ADR、生成物、PII 与迁移检查通过，GitHub docs-adr 已实测 success。

Collector 从该提交的 Git 归档构建镜像 crawler-browser-login:git-fc024b9d 与 collector-product-jobs:git-fc024b9d，均带 org.opencontainers.image.revision=fc024b9d66abbb86ceebed581e5bdc15b179bc74。Windows 默认导出会转换换行，已显式禁用归档换行转换，并逐文件核对原始 Git blob；两个镜像及在线组件的五十三个归档文件摘要均一致。实际运行镜像和 master 已同步。

部署前确认人工窗口与商品队列空闲，保留原镜像及环境回滚副本；授权、结果、共享健康记录和中文页面保持，FRP 与选品 worker 未重启。部署后真实会话仍 saved=true／valid／verified／fresh=true／requires_attention=false，checked_at 保持原先北京时间 15:30:48；连续三次普通检查 cached=true、operation_id=null，另一次测时约零点一二五秒，没有新平台导航或重新登录。此段发布记录替代本文较早“尚未推送 master”的阶段性状态。

### 选品任务复用已保存的 Amazon 会话

同时加载 `compose.platform-sessions.yaml`，在执行端私有环境配置 `SELECTION_AMAZON_SESSION_NAME=default-amazon` 后重建／重启空闲的 collector 服务。该文件只写会话名，不写账号、密码或 Cookie。默认空值保留游客采集；配置后不会在授权失效时静默退回游客。

collector 通过只读 `/auth` 挂载读取授权，通过只读 `/session-health` 读取与授权版本绑定的异常证据。授权过期／缺失返回 `login_required`；无法识别等异常返回 `session_unverified`，不直接判为掉线。采集成功不延长授权期限，失败不删除授权，登录状态不会保存到游客 Cookie 文件。配送地区仍逐批核实；需要恢复游客模式时清空该环境变量并重启空闲执行器。

## 2026-11-27：商品任务异常同步闭环验收

实查登录容器与商品执行器均有 SessionHealth，使用同一 session-health 数据卷，正常缓存为 43200 秒；旧版文档的六十秒及自动 force=true 说明不适用。回归复现了引擎直接抛出 CollectionFailure 时绕过健康上报的问题，已在适配器补齐，与返回失败对象的路径保持一致。

本机 35 项测试通过，覆盖任务终态、状态接口、非强制检查不启动浏览器、网络异常不判掉线及新授权隔离。已部署商品镜像 collector-product-jobs:session-health-20261127；部署前确认无排队或运行任务，保留旧镜像和环境回滚副本。登录服务、选品 worker、FRP 容器未重启。跨运行容器以隔离的虚构授权验证：商品适配器抛出需要验证后，登录服务 status 立即返回 verification_required／challenge，普通 check 命中异常记录且未创建浏览器任务；测试记录已清理，真实授权未改动。

商品中心收到 needs_login／needs_verification 后调用 session_status 刷新，再依据 state／reason 显示登录或验证入口；不需要 report API，也不自动 force=true。接口不变。当前修改仅在 selection worktree，未提交或推送，其他检出须读取这份实际接入文档，不能假定已同步代码。

## 2026-11-27：商品结果覆盖与历史模式

已在任务协议与 SDK submit 增加 save_mode，默认 overwrite，另可显式传 history。覆盖范围包含调用方、平台、商品 URL 和会话名。成功才替换当前结果；较早提交的迟到任务不能反向覆盖；缺失字段保留旧值并带字段采集时间。被替代结果接口返回 410／result_superseded 和 superseded_by；任务元数据、幂等键仍保留七天。成功覆盖后清理旧覆盖任务的结果 JSON、诊断标准文件；失败诊断七天兜底清理。当前有效结果、成功历史结果不被七天任务清理删除。选品独立批次和备份流程未改。历史无归属文件保留，尚未批量回收。

45 项相关测试通过，含失败保留、迟到顺序、字段补留、账号／调用方隔离、历史保留、异常到期及可选文件导出失败。已部署 collector-product-jobs:lifecycle-v2-20261127；生产 SQLite 变更前创建私有快照，旧镜像及环境回滚副本保留。镜像在无网络、无真实数据卷的临时容器内通过覆盖与幂等冒烟测试；正式 API capabilities 已返回 save_modes=[overwrite,history]、default_save_mode=overwrite。仅重建空闲商品执行器，其他三个服务与挂载语义均核对未变。首次部署验收曾因 Docker 挂载数组顺序差异断言失败，改为按目标、来源和读写属性排序比较后验收通过。

商品中心可显式传 save_mode=overwrite；不传也采用该模式。该功能处理 Collector 内结果与中转文件，不代表跨中心免采缓存、商品发布成功确认或业务库历史管理已实现。当前工作仅在 worktree，未提交推送。

### 店小秘刊登请求体上限

英文图以 Base64 随刊登资料提交。外层 HTTPS 网关和内层登录网关都要给精确路径 `location = /collector/v1/dianxiaomi/jobs` 设置 `client_max_body_size 8m;`，与 OA 和任务服务的 `LISTING_BATCH_BYTES` 一致。限制针对整批 JSON。外层复制原转发配置和请求头，内层使用仓库的 `nginx-product-jobs.conf`，保留认证头、路径改写与禁重试设置。其他接口沿用原限制。

生产外层配置位于 `~/selection-collector/production-https/nginx.conf`，同目录的 `nginx-product-jobs.conf` 由登录服务只读挂载到 `/opt/login/nginx-product-jobs.conf`。重建时核对挂载，修改前备份，两层分别执行配置检查并热加载。用 OA 服务凭据提交空 JSON 加尾随空格，不带幂等键，验证 8 MiB 到达任务服务并返回幂等键校验错误，超过 1 字节应由网关返回 413。不要用未认证大包判断转发是否正常，服务提前拒绝认证会导致网关写入中断。
