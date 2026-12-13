# 平台采集会话接口

2026-11-25，业务方授权实现。先写约定，再编码。商品中心、选品中心共用机制，控制器先由选品模块承载，基础设施不注册后台路由。

## 身份和连接

用户接口复用系统登录和现有 `module_selection:research:access` 单一权限。Collector 使用已有机器凭据；后台从认证结果取得执行端标识，不相信请求体自报身份。Cookie、localStorage、IndexedDB 留在 Collector，后台只持有状态、时间、原因和操作进度。

浏览器入口由后台可信配置 `SELECTION_SESSION_BROWSER_ORIGINS` 按执行端标识映射。生产必须 HTTPS；开发允许回环 HTTP。地址不能由前端或执行端随意回传。当前本机转发仅供开发，其他用户访问前必须配置可达的 HTTPS 网关；接口不会自动开放 FRP 或容器公网端口。

## 用户接口（路径前缀 /api/v1）

- `GET /selection/platform-session/capabilities`：列出近期在线的执行端及支持平台，供商品中心选择，不把执行端标识写死在页面。
- `GET /selection/platform-session`：参数 collector_id、platform、account；返回最后状态、检查时间、缓存是否新鲜及执行端在线状态。GET 不启动浏览器。
- `POST /selection/platform-session/check`：同一作用域请求实际检查，返回 operation_id；重复检查合并，检查缓存默认六十秒。
- `POST /selection/platform-session/access`：请求登录或人工处理入口，返回 operation_id。执行端保留当前活动窗口，不能为了处理验证码另开窗口替代原现场；不匹配的活动窗口返回忙。
- `GET /selection/platform-session/operation/{operation_id}`：仅发起用户读取操作进度；入口凭证仅短时存在、仅发起者可领取一次。没有配置浏览器入口则不创建接管操作。
- `POST /selection/platform-session/operation/{operation_id}/entry`：在操作完成后领取入口，返回 `data.secret.url`，领取后从 Redis 删除凭证。GET 操作进度不会消耗入口。

状态为 `unknown`、`not_logged_in`、`valid`、`login_required`、`verification_required`、`network_error`。过期缓存不继续声称有效。登录有效不代表商品字段完整。网络错误不能报告为登录失效。

响应沿用系统 `{code,msg,data}` 包装。状态包含 `checked_at`（UTC Unix 秒，前端按用户时区显示）、`fresh`、`online`、`generation`、`pending_operation`。原因只返回枚举，不回传页面文本或 Cookie；截图中的反复滑块失败对应 `verification_required / verification_failed`，不据此认定账号或 IP 被封。

## 执行端接口

- `POST /selection/platform-session-worker/poll`：带机器凭据，报告支持的平台和心跳，领取一个操作及租约。租约过期的人工操作不自动重放，以免再次打开窗口或重复签发入口。
- `POST /selection/platform-session-worker/result`：按操作标识和租约回报；平台和账号取原操作记录，不能换作用域。过期、重复或旧代结果不得覆盖新状态。
- `POST /selection/platform-session-worker/observation`：采集中报告状态变化，携带读取状态时获得的 generation；旧任务不能覆盖新登录／检查的状态。
- 状态回报必须携带 `observed_at`（UTC Unix 秒）；超过两分钟或向未来偏差超过三十秒的观测拒绝，避免把离线积压的旧结果标成当前有效。
- `GET /selection/platform-session-worker/state`：仅查询自身执行端的作用域，取得 generation；请求中填入其他执行端标识会被拒绝。

独立执行端由 `session_bridge` 主动轮询，支持人工窗口状态变化的回报；业务采集适配器通过 `session_client.SessionStatusClient` 读取 generation，并在实际绑定账号的采集中报告异常。不要把未登录游客采集的验证码事件报告成某个账号已失效。

SDK 的 observe 要求显式传入实际观察时刻 observed_at，不能在补传时重新取当前时间。公开商品页采集成功也不能证明登录有效，只有站点适配取得明确登录证据时才报告 valid。

检查与人工登录沿用同一 headed Chromium、语言和视口配置，均在 Collector 虚拟显示中运行，不在检查时切换成 headless 环境。

新增 `login_deploy/compose.backend.yaml` 显式启用后台协调，配置 `LOGIN_API_URL` 和只读的 `LOGIN_MACHINE_CREDENTIALS`；开发 SSH 隧道额外加载 `compose.backend-dev.yaml`，指定套接字及其组。未启用协调时，独立登录页面继续可用，后台应显示执行端不在线。

当前 access 接管的是专用平台登录窗口：已有相同账号窗口则复用，不同账号正在操作则返回 window_busy。它不冒充其他进程内的商品／Amazon 任务浏览器；原采集现场仍走任务自身的接管接口。前端不能用重新登录窗口替代原任务验证码现场。

Redis 保存协调状态，不新增业务表或迁移。协调丢失时回到 unknown，Collector 的私有授权文件保持；需要重新检查。更新使用 Redis WATCH 事务，避免并发重复领取。操作最长三分钟，租约两分钟；入口领取有效期六十秒，平台验证码等待仍受独立窗口十五分钟超时约束。协调记录二十四小时过期，已领取的入口立即删除；未领取入口即使仍在协调记录中，也不能在领取期限之后从接口取得。

## 验收边界

需测试真实 HTTP 参数解析、用户权限、执行端隔离、操作发起者隔离、检查缓存、并发领取、旧代回报拒绝、入口一次领取，以及独立执行端不导入后台／数据库依赖。合成页面验收不代表真实平台登录适配通过。已有 Amazon 任务截图接管保持原链路；本轮提供共享平台会话入口及状态回报，只有显式绑定账号的采集任务才使用授权状态。

## 商品中心接入顺序

前端调用封装位于 `frontend/web/src/api/module_selection/platform_session.ts`。先读取 capabilities 选择执行端与平台，账号字段使用别名；再读状态。fresh、online 且 state=valid 时可复用授权状态。unknown 先请求检查，不能直接要求用户重新登录；网络异常显示连接问题。检查可能合并到已有操作，shared=true 时轮询状态即可，不读取其他发起人的操作详情。

需要登录时调用 access，轮询操作直到 completed，然后在用户触发的操作中 POST entry 领取 data.secret.url 并打开。入口只能领取一次，网络结果不确定时申请新 access，不重复消费旧入口；执行端会复用匹配的现有窗口。为避免浏览器阻止弹窗，页面可以在用户点击时先打开空白页，取得入口后再跳转。该入口只用于操作 Collector 浏览器，不是 1688 的 Cookie 或系统登录令牌。

平台采集适配器复用授权状态时需要相同平台、账号别名和设备作用域，加载 AuthSessionStore 后传给 BrowserJobOptions.storage_state，并沿用 zh-CN、1280×720、headed Chromium 配置。不同账号不能隐式混用；公开商品解析成功不作为登录成功证据。

## 本轮验收结果

### 2026-12-13 平台登录改由后台发起

Armbian 后台通过 Collector 的会话 API 查询状态、发起检查、申请人工登录窗口、查询操作进度和领取一次性入口。后台保留入口发起人的校验，Collector 继续保管平台浏览器和会话数据。本地隔离登录测试已通过。

在后台配置 `SELECTION_SESSION_DIRECT_COLLECTORS`，按执行端标识指定 `credentials_file` 和 `platforms`。沿用 `SELECTION_SESSION_BROWSER_ORIGINS` 配置人工入口。服务凭据和会话文件留在各服务器的私有目录。

切换时先用实际账号作用域确认两个平台的状态与人工入口，再从平台登录服务移除旧的 `LOGIN_API_URL` 和对应旧凭据配置。保留会话目录、入口网关和选品采集执行器。切换前后分别核对现有会话与选品执行器状态。

2026-11-25：后台接口已加载到独立开发后台，Collector 协调已部署，现有采集容器与 FRP 容器标识保持。实际链路已验证执行端上线、领取与完成无保存状态检查、状态观测回报、旧代回报拒绝和跨执行端拒绝；使用专门的 api-validation 作用域并清理测试记录，没有访问真实商品。

选品既有全套 145 项通过，随后新增机器身份用例及 HTTP 接口针对验证通过；共享层 48 项通过。前端类型检查和新增文件的 ESLint／Prettier 检查通过。以上不代表 1688 真实登录或滑块验证已验收。

滑块问题当前证据：用户反馈手动验证失败，页面包含 error:muhair；容器运行且未重启。空白页对照确认同配置 Chromium 的 navigator.webdriver=true，但尚无证据证明该标志是根因。未注入隐藏标志脚本，也未安装 stealth。新增事件保全位于登录容器的 `/data/private/login-diagnostics/<diagnostic_ref>.json`，只保留资源域名、类型、状态／网络错误及时间，不保存请求体、请求头或平台凭据。此功能只能记录启用之后的现场，不能补回先前失败的网络记录。

仍需完成：商品中心页面按钮和提示接入、生产可达的 HTTPS 接管网关、1688 真实登录成功判定验收，以及基于下一次人工复现现场定位滑块失败原因。独立登录入口不能替代原任务浏览器的验证码接管。
