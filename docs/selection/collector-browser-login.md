# Collector 专用浏览器登录

状态：2026-11-25，业务方确认采用在 Collector 上人工登录的方案；先记录，再实现。

2026-11-25 后续确认：取消手动输入独立页面密码，改为 SSH 内签发的九十秒一次性入口，换取一小时 HttpOnly、SameSite=Strict 浏览器会话。所有控制接口和远程画面仍需验证；重启使入口和页面会话失效。下文 HTTP Basic 为首版历史，不再作为更新版的交互方式。

更新版已部署并通过实际 HTTP 验证：无会话拒绝、入口页可访问、同源一次兑换成功、跨站兑换拒绝、重复入口拒绝及远程页面 Cookie 认证。一次性入口位于 URL fragment，页面取得后立即清除，避免进入服务端访问地址；不要将入口转发给别人。页面过期后需要重新签发，不使用旧页面密码兜底。

Windows 提供 `backend/app/plugin/infra/crawler/login_deploy/open_login_windows.py`，使用 `--securecrt`、`--config`、`--session` 指定本机已保存的 SSH 会话，签发入口后自动打开默认浏览器；只读会话配置，不读取 SSH 密码。若现有本地转发不存在，则在本次 SSH 连接建立转发。需要 SecureCRT 已解锁；异常时明确报错，不自动改为无认证。Linux 也可在 SSH 内执行 `docker exec realsexy-browser-login python -m app.plugin.infra.crawler.login_access`，使用输出的短时地址。后续后台集成应使用后台身份，不复用这一临时入口作为商品任务凭据。

## 已确认的行为

Ubuntu Server 不安装完整桌面。独立登录容器使用 Xvfb、Chromium、x11vnc 和 noVNC，使用者通过 SSH 本地转发进入远程页面，在 Collector 的浏览器中自行登录。账号密码不经过后台表单、日志或 agent。远程画面不录制、不进入商品诊断备份。容器端口只绑定主机回环地址，不能新增 FRP 公网直通入口。

共用的是登录生命周期、人工接管和授权状态存储；平台登录入口、允许域名、成功判定属于站点适配。首个配置为 1688；其他平台必须补自己的适配并验收，不能因为浏览器能打开就标记为已支持。登录不等于商品字段完整，不承诺三档价或完整 SKU。

## 会话接口及隔离

授权会话使用独立 AuthSessionStore，与 GuestSessionStore 分开。作用域包含平台、账号别名、设备配置；保存 Cookie、localStorage 及显式请求的 IndexedDB，域名和 origin 按平台白名单过滤。只有站点适配确认登录后保存；超时、取消或验证不通过不替换原会话。保留期限不等于平台会话有效期，采集方每次仍需验证。

登录容器只允许一人、一个活动会话；人工确认后再次运行站点成功判定，不能仅凭点击按钮或有 Cookie 就宣告成功。退出与超时关闭浏览器；撤销删除保存状态。状态文件仅供同机独立执行端使用，不经普通任务 API 回传，不进入 Git、普通观测备份或截图。

远程页面入口通过 SSH 鉴权和本地转发保护，额外设置整个页面及 WebSocket 的 HTTP Basic 认证；认证值在 Collector 本机生成，私有保存，不放在 URL。修改状态的请求检查 Origin，拒绝跨站调用。登录容器与现有采集容器独立，资源独立限额，不修改 1Panel、FRP 或其他应用。

## 首版交付与验收

共享代码位于 `backend/app/plugin/infra/crawler/`，登录部署文件位于其 `login_deploy/`。站点配置放在业务部署目录，可挂载多个平台。首版提供独立远程登录页面和状态接口，使用 SSH 转发访问；后台菜单按钮及现有任务绑定属于后续接入，未接入时不得声称任务已自动使用登录态。

验收分三层：私有状态隔离／过期／撤销测试；本地容器合成登录页面的完整浏览器保存和恢复；Collector 启动及经 SSH 打开窗口。1688 真实登录需要使用者亲自完成，未完成前保持待验证。第三方验证码服务本轮不接入。

生产任务接入时由各模块显式构造相同作用域的 AuthSessionStore，再将 load() 返回值传给 BrowserJobOptions.storage_state。游客任务不自动升级成账号任务；账号会话不能在不同平台或不同别名间隐式共用。

## 可重复部署

从仓库根目录构建：

```sh
docker build -f backend/app/plugin/infra/crawler/login_deploy/Dockerfile -t crawler-browser-login:local .
```

在 Collector 本机准备私有配置及数据目录。配置目录内需要 `sites.json` 和 `htpasswd`，两者对容器 UID 10001 可读；数据目录对该 UID 可写。可以在安装了 `htpasswd` 的环境执行 `login_deploy/prepare.py --config <配置目录> --data <数据目录> --sites <站点配置>`，交互设置页面密码，用户名为 `operator`。该脚本拒绝覆盖已有认证文件。站点配置样例为 `backend/app/plugin/module_selection/deploy/login-sites.json`，不包含真实账号。

设置 `LOGIN_CONFIG_DIR` 和 `LOGIN_DATA_DIR` 后启动：

```sh
docker compose -f backend/app/plugin/infra/crawler/login_deploy/compose.yaml up -d --no-build
```

默认只监听 Collector 的 `127.0.0.1:18120`。在 SecureCRT 的 Collector 外网会话中增加本地端口转发：本机地址 `127.0.0.1`，本机端口 `18120`，目标地址 `127.0.0.1`，目标端口 `18120`。目标是 Collector，自身已有的跳板链路不变；不能把目标填成公网跳板的端口。也可以由 OpenSSH 对应会话使用 `-L 127.0.0.1:18120:127.0.0.1:18120`。

连接后在笔记本访问 `http://127.0.0.1:18120/`，输入页面认证，再选择平台、账号别名并开始登录。这个别名不是实际平台账号。成功后回到平台首页，必要时展开账号菜单，使站点配置中的退出登录标志可见，然后点击“校验并保存”。未检测到标志则不保存，需要检查实际页面并修订站点适配，不能删除校验来放行。

保存路径为容器内 `/data/auth/<平台>/<账号别名>.json`。业务执行端必须显式挂载对应授权目录，建议只读；不会自动出现在原采集容器中。首次真实登录前，页面、网络和平台适配均保持待验收状态。

离线验收使用 `xvfb-run -a python -m app.plugin.infra.crawler.examples.login_smoke`。此脚本只访问拦截路由提供的合成 HTTPS 页面，检查保存、Cookie／localStorage 恢复及删除，不访问真实平台。

## 本轮实施结果

2026-11-25：已完成共享授权状态存储、单活动登录生命周期、十五分钟超时、人工确认后的站点校验、撤销、独立远程页面及容器配置。共享回归共 39 项通过，Ruff、ADR 和公开内容检查通过。

Collector 已部署独立登录镜像 `crawler-browser-login:20261125`。真实 Chromium 离线测试通过保存、Cookie／localStorage 恢复及删除；远程页面测试通过未认证拒绝、认证后访问、同源 WebSocket 建连、跨站 WebSocket 拒绝和回环地址绑定。本机已通过现有 SSH 转发访问到认证入口。现有 FRP 容器标识未变化，原采集服务未重建。

1688 专用窗口启动请求已成功，等待业务方亲自登录；尚未确认实际登录成功标志和真实账号状态跨任务复用。其他平台未做实网验收。后台菜单按钮、业务任务的账号绑定和授权目录挂载尚未接入；这一状态不能表述为商品／选品任务已自动带登录态采集。

独立页面接口为 `GET /control/status` 和 `POST /control/command`；后者接收 `action`、`platform`、`account`，操作为 `start`、`confirm`、`cancel`、`revoke`。这些是 SSH 保护下的登录管理入口，不是商品采集任务接口。修改请求要求同源 JSON，整个入口由 HTTP Basic 认证保护，不能将它直接暴露为公网业务接口。

镜像验收需使用 `docker run --init`，并设置超时；Nginx 全部临时目录放在 `/tmp`，代码及静态目录对 UID 10001 可读。初次部署中发现的虚拟显示等待和非 root 目录权限问题已在部署配置修复，不通过扩大容器权限来解决。
