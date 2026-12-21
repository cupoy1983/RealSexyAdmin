# 商品中心生产部署

本文维护应用发布流程及执行记录；仅更换公网服务器时，见 [换云服务器迁移手册](../system/换云服务器迁移手册.md)。两份暂时保留，证书自动化以本文为准；后续合并为按发布、数据库、换云、证书及回滚分章的运维手册，本次执行记录独立留档。历史现场发现不表示当前仍有故障。

Armbian 和 Collector 的部署与运行默认直连。服务出站、容器实际出网和两台服务器间的内网通信，统一按[网络直连约定](../../backend/app/plugin/infra/crawler/INTEGRATION.md#网络直连约定)验收。

## 日常发布入口

### 部署前合并并推送 master

1. 在开发仓库执行 `git fetch origin`、`git status --short --branch`、`git diff`、`git diff --cached` 和 `git log --oneline origin/master..HEAD`。逐项对照本次及此前已确认待上线的需求，核对未跟踪文件、未提交修改和未推送提交。列出包含与排除的文件及原因，覆盖后端、前端、Collector 各服务、正式迁移、测试和文档。开发库自动迁移、本地合并迁移、备份、凭据和诊断文件不得混入。
2. 按文件提交全部应发布的改动。将待发布分支合入本地 `master`，与最新 `origin/master` 合并，能快进时使用 `git pull --ff-only origin master`。若已分叉，保留双方提交并解决冲突，重新核对合并结果。已经在同步的 `master` 上工作时无需额外创建合并提交。
3. 在合并结果上运行相关测试、文档与敏感信息检查，核对正式迁移链。检查 `git diff --stat origin/master...HEAD` 和工作区剩余差异，确认没有待上线的代码遗漏。取得本次推送授权后执行 `git push origin master`，不强推。
4. 比较 `git rev-parse HEAD` 与 `git ls-remote origin refs/heads/master` 的完整提交号，记录一致的提交号后再开始部署。若远端又有更新，重新合并、检查并确定版本。逐个登记各组件实际运行的版本，不能以推送成功代替上线验收。

### 按组件发布

1. 先区分改动范围：纯前端只构建前端；代码变化重新构建后台镜像；环境变量或挂载变化需重建目标容器，不能只 restart；有数据库变化才执行迁移流程。
2. 按下文「从最新 master 构建」确定本次发布的完整提交号，记录各组件的构建版本和镜像标签。禁止按改动文件清单拼装发布包，或从旧业务镜像只覆盖部分源码。
3. 后台必须同时加载生产 Compose 与有效覆盖配置，保留 Collector 凭据只读挂载、`CAPTURE_SESSION_CREDENTIALS_FILE`、内网域名映射、原网络及上传目录。位置见私有部署清单；先用同一配置集合执行 `docker compose config --quiet`，不要将可能含密钥的完整配置打印到普通日志。
4. 当前固定镜像由发布目录的启动脚本管理。后续先构建目标镜像、更新覆盖配置标签，再以同一配置集合启动。原先只加载一个 Compose 文件的 `up --build` 命令不适用于当前环境。必要的非敏感覆盖结构尚需收口到正式部署资源，完成前不能删除现有覆盖配置。
5. 迁移前运行 `node scripts/alembic-heads.mjs`，核对生产环境、当前 revision、实际字段及索引、必要数据操作；备份后在隔离恢复副本验证升级。`stamp` 仅适用于结构和必要数据操作均已核实一致的情况，不能仅因表名齐全就登记最新版本。纯前端或配置更新不重复全库恢复演练。
6. 前端使用同一冻结提交构建，将构建包解压到站点以外的暂存目录。公网服务器使用站点属主执行 `python3 docker/publish_frontend.py <解压后的 dist 目录> <OpenResty 静态站点根目录>`，脚本取自同一提交。发布和回滚均使用[静态发布脚本](../../docker/publish_frontend.py)。脚本将站点根目录和本次资源目录设为 0755，将本次静态文件设为 0644，保留旧哈希资源，从本次 index.html 重新生成 gzip，忽略包内的首页压缩副本。切换前移除线上旧 index.html.gz 和 index.html.br，再原子替换 HTML 并安装新 gzip。Brotli 请求由服务器动态压缩或回退到普通首页。发布与回滚后，分别用 curl --compressed 以及 Accept-Encoding 请求头的 identity、gzip、br 和浏览器组合值访问公网入口，核对解压后的 HTML 与本次构建一致，并确认实际引用的入口脚本和业务脚本均返回 HTTP 200。若返回 403 或 500，检查 OpenResty 工作进程对站点父目录的遍历权限、对文件的读取权限及错误日志。
7. 验收版本、健康检查、菜单、快麦只读调用、Collector 能力与会话状态，以及授权后的实际 noVNC 窗口和 WebSocket。匿名 `401／403` 只证明权限保护正常，不能替代功能验收。
8. 按「发布后清理与回滚保留」完成收尾。应用回滚恢复对应版本；数据库按兼容性与恢复演练结论处理，不能自动 downgrade 或覆盖生产新增数据。DNS 回滚只用于换云场景。

### 从最新 master 构建

发布前在每个构建端检查 `git status --short --branch`。使用干净的 `master` 工作区，保留本地改动，排除未跟踪的临时迁移、开发配置和旧构建产物。执行 `git pull --ff-only origin master`，核对 `git rev-parse HEAD` 与 `git rev-parse origin/master` 一致。以发布开始时最新的远程提交为准，同批组件使用同一提交。拉取失败或提交不一致时先解决差异，不能沿用旧目录打包。

| 组件 | 构建与部署 | 验收 |
| --- | --- | --- |
| Armbian 后端 | 在 Armbian 上的 `/mnt/disk/workspace/RealSexyAdmin` 拉取最新 `master`。在该机以仓库根目录为构建上下文，使用 `docker/backend/Dockerfile` 构建完整后端镜像，以提交号标记。按日常发布入口完成迁移检查，更新有效覆盖配置中的镜像标签，使用生产启动脚本重建目标容器。 | 比对构建镜像 ID 与运行容器的镜像 ID，核对迁移版本、健康接口和本次变更功能。 |
| 腾讯云 OpenResty 前端 | 在构建机拉取最新 `master`，进入 `frontend/web`，执行 `pnpm install --frozen-lockfile` 和 `pnpm run build`。将本次完整的 `dist/` 上传至腾讯云站点外的暂存目录，按上文第 6 步发布到 OpenResty 实际站点根目录 `/srv/RealSexyAdmin/`，发布前核对生效的 `root`。 | 核对公网首页与构建产物一致，验证不同压缩方式及页面引用的脚本。 |
| Collector 登录和采集服务 | 涉及 Collector 时，按同一提交的完整构建上下文分别构建受影响的服务镜像。Armbian 后端发布不会更新独立 Collector。 | 核对各自运行镜像和关键文件的 SHA256。登录服务同时核对 `login_service.py`、`native_login.py`，并验证原生浏览器能打开登录页。 |

曾发生登录镜像只覆盖 `login_service.py`，导致 `native_login.py` 仍沿用旧版、无法清理失效浏览器锁的情况。验收时应以目标提交中的文件和运行容器的实际内容为准。

### 发布后清理与回滚保留

每个组件只保留当前版本和一套上一版回滚资料。发布前建立一套备份，变更覆盖配置、镜像或前端入口时，在同一套备份中记录切换前状态。涉及数据库迁移时，将用于迁移验证的生产库备份作为本次发布的备份。若必须在停止写入后重新取得切换点备份，用它替换发布预检的临时副本，收尾只留一份。独立的数据库定时备份仍按其专用策略保留。

新版本通过健康检查和业务验收后，逐个核对本次替换服务的容器 ID、Compose 项目、服务名和运行状态。移除已停止且被本次发布替换的旧容器。Compose 已自动移除的记录为已清理。上一版通过保留的镜像标签、配置和数据挂载重建，无需保留停止的容器。

清理前再次核对运行容器的挂载路径、Compose 配置、当前和上一版回滚资料清单。清理已失效且未被引用的历史发布目录、旧镜像、上传包、构建产物及迁移验证副本，按实际对象逐项处理。前端保留当前和上一版入口能访问的静态资源。数据库、上传目录、Collector 账户配置与授权数据卷，以及仍在引用的配置、证书和网关属于运行依赖，清理历史发布时须排除。发布记录列出已清理对象、仍被引用的对象和保留的上一版。

系统 AI 对话和店小秘刊登主模型共用 `OPENAI_BASE_URL`、`OPENAI_MODEL` 和 `OPENAI_API_KEY`。店小秘刊登可额外配置 `OPENAI_FALLBACK_BASE_URL`、`OPENAI_FALLBACK_MODEL` 和 `OPENAI_FALLBACK_API_KEY`，在主模型连接失败或超时且重试仍失败，或主模型明确返回额度或金额上限错误时使用。使用 `gpt-6-luna` 时，聊天工厂会为带工具的 Chat Completions 请求设定 `reasoning_effort=none`。部署验收用本环境账户在聊天框开启新对话并检查流式回复。历史会话保存在当前 OA 数据库的 `agno_sessions` 表，消息在 `runs` 字段。

需要为商品刊登的 OpenAI 请求使用独立出口时，在 OA 后端的 `backend/env/.env.prod` 中设置 `OPENAI_PROXY_URL=http://proxy.example:7890`，换成后端容器可达的实际 HTTP 或 HTTPS 代理地址。留空时该请求直连。配置生效需要重启 OA 后端，系统 AI 对话、备用模型及 Collector 的网络配置各自独立。

商品刊登切换备用模型时使用 [OA 环境中的钉钉 AI 通知群配置](dingtalk-ai-notifications.md)。更新后端时核对现有钉钉应用凭据和 `DINGTALK_AI_NOTIFICATION_CONVERSATION_ID`。

## 本轮范围与已知环境

业务方确认代码验收完成，要求生产部署。Collector 已部署共享代码 `7bdd0d15`；商品中心原验收版本为 `f63d8e3f`。发布核对发现其迁移依赖缺失，商品中心以 `25fd1ae0` 补齐无 DDL 占位迁移；本轮改以该提交冻结发布包，包含此前删除无调用方详情接口的 `17d450b2`。不带入未提交文件。

业务方已确认 Armbian 与 Collector 的办公内网地址，具体地址保存在私有部署记录。Armbian 调用 Collector 走办公内网，不依赖开发笔记本或笔记本 SSH 转发。管理系统登录、1688 登录准入、三秒重采入口等既有规则不在部署时重改。

## 入口与证书

HTTPS 可走内网，但证书必须与访问地址匹配且客户端信任；不关闭证书校验。专用域名可以在内网解析到 Collector，由域名证书提供 HTTPS，无需让内网 API 绕公网。若选择直接访问私有 IP，则需部署内网 CA 并配置浏览器和后台客户端信任，不能把临时自签证书错误当作验收通过。

业务方确定人工登录入口使用现有管理域名的独立子页面，不新增域名。公网入口复用现有证书；采集任务和结果仍走两台服务器的办公内网。具体保留路由及 WebSocket 代理须检查现有站点后落实，避免覆盖管理系统路由；不能把开发回环地址直接写入生产配置。

## 发布前现场发现

- Armbian 原后端健康，运行提交为 `816cf234`，数据库版本为 `90beee8578a9`；当前库尚无电商及商品中心表。不能仅因迁移文件已并头就直接 stamp 最新版本，必须先验证缺失分支的建表迁移。
- Collector 登录网关目前只监听宿主机回环端口，Armbian 直接访问该端口失败；这属于尚未部署生产入口，不以开发笔记本隧道替代。
- 首次干净前端类型检查缺少自动导入生成声明，应先生成对应产物再检查；本机首次 Vite 构建出现进程内存分配失败，尚不认定为业务代码错误。
- 修复提交的冻结包已通过单 head 检查；重新创建独立构建目录后，生产前端构建和类型检查均通过。ARM 后端镜像基于当前生产镜像构建，逐项验证依赖满足要求且依赖清单相同。
- 已完成生产库备份，并恢复出 51 张表的隔离验证副本。首次执行副本迁移被现有应用账号的数据库权限限制阻止；仅为同一账号授予该验证库的临时权限，不调整真实生产库授权，验证结束撤销。
- 副本已升级到 `e13097878b41`，原有 50 张业务及系统表的行数均保持一致；商品中心六张 `epc_` 表已建立。此检查尚不代表生产切换或 Collector 生产链路已验收。
- 公网 OpenResty 为宿主机原生进程，并非 Docker 容器。当前 SSH 账号没有非交互 sudo，修改站点前须由业务方在该终端完成 sudo 身份验证；不绕过权限或改动 1Panel／FRPS 的原有服务。

## 实施顺序

1. 只读核对 Armbian 运行镜像、仓库提交、工作区、数据库迁移 head 与实际字段；对比已验收商品版本。未跟踪的开发自动迁移不自动带入生产。
2. 冻结提交，构建生产前端；后端在 ARM 主机原生构建，不用 x86 模拟。发布包只含提交中的文件，不包含本机凭据、开发环境、未提交代码或选品迁移。
3. 备份生产数据库、前端站点文件、后端镜像和私有配置；先在恢复副本验证迁移、菜单、角色与构建产物。未经验证不对真实库执行迁移或 stamp。
4. 配置 Collector 的可信 HTTPS 入口、API、WebSocket 和窗口授权路由。若 API 与用户浏览器入口不同，使用后台可信 browser_origin 配置，不能接收浏览器任意 origin。
5. 通过服务私有凭据接通 Armbian 后端。后台容器 localhost 是容器自身，不指向 Collector；服务密钥不进前端、Git 或普通日志。
6. 验证目标配置后部署后端与前端，只更新本次目标服务；保留现有内务、电商、FRP、1Panel 应用及数据库数据。切换后按本次联合验收清单验证并留证。

## 验收与回滚

确认生产 HTTPS 无证书错误；浏览器可领取入口并连上 noVNC；后台读 capabilities、current_product、会话状态成功；已有结果不新增采集，三秒内明确重采会实际执行，失败保留旧结果。实际发布快麦产生业务数据，应使用明确选定的验收商品，不用失败制造方式破坏生产网络。

部署失败时按已验证方案恢复镜像、站点和配置；涉及数据库结构变化时按副本恢复验收结论处理，不能仅换回旧镜像并假设数据库兼容。生产备份和回滚定位保存在私有运维记录，不在公共文档记录密钥。

## 现有域名的生产路由

人工入口领取沿用 SDK 的 `/entry`，成功兑换后由公网网关定点改写跳转到 `/collector-login/`；管理系统首页继续使用原根路径。仅代理登录页面、窗口控制与 noVNC 资源，保留原窗口授权、同源验证和 WebSocket 校验；生产采集 API 不通过该公网入口发布。

后台容器对同一域名使用容器内定点主机映射，连接 Collector 的内网 HTTPS 入口；域名仍匹配现有证书，浏览器访问同一域名时仍到公网管理站点。映射仅作用于后台容器，不更改办公 DNS 或用户电脑。

Collector 的 TLS 入口使用独立轻量代理容器，现有登录容器与执行器不重建。证书材料仅通过现有已认证 SSH 通道与面向 Collector 的临时加密封装传递，不经明文 HTTP，不进入代码仓库；同步检查域名、有效期与密钥匹配。后续公网证书续期时须同步 Collector 的证书并重新加载该代理，续期同步机制须在交付中明确，不把一次复制描述成自动续期。

生产商品执行器的授权文件和 Collector HTTPS 代理的配置、证书已归入 `~/selection-collector/`。维护证书或重建代理前，按[当前目录与挂载清单](../selection/collector-home-inventory.md#2026-12-09-商品执行器与-https-入口归并)核对宿主机路径和只读挂载；上一版也使用归并后的路径。下文证书同步附录使用单独的示例目录，启用自动同步前须按实际挂载验证切换和回退。验收人工登录入口时，从真实公网访问并核对 OpenResty 日志，同时验证入口兑换、noVNC 静态资源和 WebSocket；常见故障见[生产登录入口与黑屏排查](product-center-collector-handoff.md#生产登录入口与黑屏排查)。

本轮内网 HTTPS 已通过真实 SDK 验证，包含 capabilities 与只读会话状态查询；1688 返回已保存、有效且检查结果新鲜。后台使用已有商品中心服务凭据保持结果归属一致，凭据仅在 Armbian 私有目录保存并只读挂载。

生产切换使用固定镜像及独立 Compose 覆盖配置，保留原环境文件、上传目录、数据库与网络。维护时须使用本轮发布目录中的启动脚本，不能用旧源码目录重新构建覆盖固定版本。先停止旧后台取得切换前备份，再执行已在副本验证的迁移和菜单同步；健康检查通过后最后替换前端入口文件，旧静态资源保留以便回退。

生产快麦凭据由业务方自行填写到服务器的生产环境文件，不从开发环境自动迁移。部署方仅核对配置完整性、重启后台并执行只读接口验证，不进行商品同步或发布。

历史发布曾用增量 Git 包对齐服务器源码。该做法已停用，日常发布按本文「从最新 master 构建」执行。生产环境文件及上传目录仍保留在服务器本地。

## 本次验收（2026-11-27）

- 后台镜像与服务器 Git 发布分支均对应 `25fd1ae0`；原分支和未跟踪文件保留，生产环境文件内容在源码切换前后保持一致。
- 生产数据库已迁移到 `e13097878b41`；恢复副本验证确认原有表行数不变。商品中心八个菜单节点已建立，标题均非空。
- 生产前端入口已通过公网内容哈希比对；后台重启后健康检查正常。
- 快麦配置由业务方补齐，只读商品类目接口验证通过；未执行商品同步或发布。
- 商品中心实际运行容器可以通过办公内网 HTTPS 调用 Collector，最新结果查询及跨会话共享能力可用，已保存的 1688 会话返回有效。
- 数据库恢复验证的临时应用账号授权已撤销；临时公开传输包与 Armbian 的凭据传输材料已清理，生产备份保留。

证书续期后的自动同步尚未接入。当前 Collector 使用部署时校验过的有效证书；公网证书更新后，维护者须安全同步证书与私钥，并验证、重新加载独立 HTTPS 代理。这个运维项不能以公网证书自动续期替代。

## 证书自动续期与同步实施要求

**状态：Shell 工具已实现，生产部署与联调待完成，不表示当前已启用。** 实现及配置全部内嵌于本文附录，不在仓库保留独立脚本目录。仅使用 Bash、OpenSSL、OpenSSH、flock 和 systemd，已撤销本次 Python 实现及测试。公网负责统一签发和续期；Collector 不重复申请同一域名证书，后台继续严格校验证书。

1. 先确认现有 ACME 客户端、证书路径、密钥类型及调度任务，沿用现有续期机制，避免重复 cron 或重复签发。续期成功调用部署钩子，验证域名、有效期、证书链和公私钥匹配，再检查并 reload 公网 OpenResty。
2. 钩子通过已核验的 SSH 通道同步 Collector；公网无法直达内网时使用已有 FRP 回环 SSH 入口。使用固定主机指纹、专用受限部署密钥、固定命令与目标目录，不使用个人登录密钥，不允许任意 Shell。私钥、证书包和 API 密钥不进 Git、前端或普通日志。
3. Collector 将新证书和密钥写入同一文件系统的临时版本目录，校验后成对原子切换，执行独立 HTTPS 代理的配置检查和 reload。目录挂载须支持版本切换；若现有是单文件绑定挂载，先验证更新行为。失败恢复旧版本，不重启登录容器或采集执行器。
4. 同步需互斥、幂等、超时及有上限重试；相同证书指纹跳过重复部署。公网成功而 Collector 失败时保留公网更新，告警并重试同步，不能把两端部分成功记为整体成功。
5. 增加每日补偿检查：比对两端实际 TLS 证书指纹与到期时间，不一致时重试同步；同步失败、两端不一致或剩余不足 30 天时通知维护者。沿用现有运维告警渠道，实际接收位置记录在私有清单。
6. 验收包括部署钩子真实执行、两端可信 TLS 握手及指纹一致、后台容器正常证书校验、重复执行无变化、传输／校验失败保留旧证书、补偿任务恢复及下一次定时执行记录。不为演练反复向 CA 强制申请证书。
7. 完成后登记钩子路径、调度任务、密钥撤销方式、备份位置、最近执行结果及到期日；敏感位置仅存私有运维清单。取得实际证据后才将状态改为“已启用”。迁云时一并迁移钩子与信任配置，旧机停止调度，避免双端同时写入。

代码验证：Linux 回归覆盖真实证书链、域名、密钥匹配、原子切换、加载失败回退、实际 TLS 指纹不符回退、传输失败告警与重试恢复；不替代生产双机部署验收。补偿定时器每 6 小时执行，满足每日检查要求。

## 附录：证书运维命令与配置（仅文档内保存）

这些是首次安装或证书运维配置变更时使用的命令模板，不是每次发布都必须重装的步骤。日常发布只检查服务、定时器及 TLS 状态。脚本只在部署时从本文保存到服务器运维目录，不作为独立源码文件纳入仓库。迁云时仅迁移既有安装与私有配置，步骤见换云手册。

仅使用 Linux Bash、OpenSSL、OpenSSH、GNU coreutils、util-linux 的 flock、systemd 及现有 ACME 工具，无需 Python。**工具已实现，生产尚未安装启用。**

### 执行链路

ACME 续期成功 → `renew-hook.sh` 检查并 reload 公网 OpenResty → 受限 SSH 唤醒 Collector → `sync.sh` 拉取证书 → 验证证书链、域名、有效期和密钥 → 原子切换 → 检查及 reload HTTPS 代理 → 核对实际 TLS 指纹。失败恢复旧版本，不重启登录或采集容器。

启动后及每 6 小时补偿；同一证书且实际 TLS 一致时跳过 reload。最多重试 3 次；最终失败或有效期不足 30 天时告警。

### 安装与配置

先备份原证书、代理配置和 ACME 钩子。将下文代码块分别保存为同名文件，安装到 `/opt/realsexy-certificate-sync/`，管理员拥有、普通用户不可写。配置是可信 Bash 文件，须归执行账号拥有且组和其他用户不可写；配置、密钥、known_hosts 位于仓库外，目录 `0700`、文件 `0600`。

公网 `/etc/realsexy-certificate-export.conf` 示例：

```bash
DOMAIN=admin.example.com
CERTIFICATE=/private/tls/fullchain.pem
PRIVATE_KEY=/private/tls/privkey.pem
```

专用导出账号只允许读取目标证书，公钥配置固定命令：

```text
restrict,command="/usr/bin/bash /opt/realsexy-certificate-sync/sync.sh export /etc/realsexy-certificate-export.conf" ssh-ed25519 <专用公钥>
```

导出协议是两行 Base64，依次为完整证书链和私钥，**只能经 SSH 送给同步程序，禁止输出到终端或日志**。不解包 tar、不接收远端文件名；接收端再次校验。

Collector `/etc/realsexy-certificate-sync.conf` 示例：

```bash
DOMAIN=admin.example.com
STATE_DIR=/private/tls-sync
TLS_HOST='<Collector 内网地址>'
TLS_PORT=443
FETCH_COMMAND=(/usr/bin/ssh -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/private/known_hosts -o ConnectTimeout=15 -i /private/export-key -p '<SSH 端口>' '<导出账号>@<公网主机>' certificate-export)
CHECK_COMMAND=(/usr/bin/docker exec '<HTTPS 代理容器>' nginx -t)
RELOAD_COMMAND=(/usr/bin/docker exec '<HTTPS 代理容器>' nginx -s reload)
ALERT_COMMAND=(/private/运维告警接入程序)
# 默认系统可信 CA；内部 CA 场景才指定 CA_FILE=/private/ca.pem
```

命令使用 Bash 数组，不使用 eval。告警程序从标准输入接收 `{"event":"sync_failed"}` 等 JSON，仅含固定事件名；接入现有维护者通知渠道，不能用空程序冒充已接入。stderr／journal 记录脱敏事件。

首次安装先暂停定时器：创建 STATE_DIR，在其内部建立版本目录，安全复制当前有效证书 `fullchain.pem`、`privkey.pem`；建立**相对**链接 `current -> 版本目录名`。代理只读挂载整个 STATE_DIR，读取挂载目录下 `current/fullchain.pem` 和 `current/privkey.pem`，禁止单文件绑定挂载。确认原证书下 HTTPS 正常后执行同步；没有初始有效版本会拒绝运行。首次代理配置切换另留人工恢复方案。

将 `.service`、`.timer` 安装到 `/etc/systemd/system/`；服务须有证书目录和独立 HTTPS 容器管理权限，不给普通业务账号授予 Docker 权限。

```bash
sudo systemctl daemon-reload
sudo systemctl start certificate-sync.service
sudo systemctl enable --now certificate-sync.timer
sudo systemctl list-timers certificate-sync.timer
sudo journalctl -u certificate-sync.service --since today
```

公网 `/etc/realsexy-certificate-hook.conf` 指定 `NGINX_BIN`、`KNOWN_HOSTS`、`WAKE_KEY`、`WAKE_PORT`、`WAKE_TARGET`。唤醒密钥与导出密钥分开，目标账号固定执行 `systemctl start certificate-sync.service`，仅授予启动这一单元的权限，禁止任意 Shell 和转发。沿用现有 ACME 的 install-cert／reload hook 挂接 `renew-hook.sh`，保留原必要动作，不重复创建续期任务。

### 回退与验收

校验失败不切换；切换、配置检查、reload 或实际 TLS 指纹不符时恢复旧链接并 reload。回退失败停止本轮重试并告警。当前及上一个成功版本保留，历史版本按私有备份规则清理，不删除 `current`、`previous` 指向的目录。

Linux 回归：`bash ./test-linux.sh`（将附录中的三个 Shell 代码块保存到同一临时目录，仅供运维验证，验证后删除）。使用临时 CA、真实 OpenSSL TLS 服务和独立临时目录，不操作生产证书。上线仍须验收受限 SSH、续期钩子、实际告警接收、下一次定时执行及后台可信 TLS，不为演练反复向 CA 申请证书。

### sync.sh

```bash
#!/usr/bin/env bash
# Trusted administrator-owned Bash configuration. No Python or application venv.
set -uo pipefail
umask 077
MODE=${1:?export or sync}
CONFIG=${2:?configuration path}
[[ $MODE == export || $MODE == sync ]] || exit 2
[[ -f $CONFIG && ! -L $CONFIG ]] || exit 2
# Configuration is executable: require ownership by the caller and no group/other writes.
[[ $(stat -c %u "$CONFIG") == "$EUID" ]] || exit 2
permissions=$(stat -c %a "$CONFIG")
(( (8#$permissions & 0022) == 0 )) || exit 2
source "$CONFIG"
: "${DOMAIN:?}"
CA_OPTIONS=()
[[ -z ${CA_FILE:-} ]] || CA_OPTIONS=(-CAfile "$CA_FILE")

quiet() { timeout 60 "$@" 9>&- >/dev/null 2>&1; }
fingerprint() {
    openssl x509 -in "$1" -noout -fingerprint -sha256 2>/dev/null
}
validate() {
    local cert=$1 key=$2 work=$3
    quiet openssl x509 -in "$cert" -noout -checkhost "$DOMAIN" || return 1
    quiet openssl x509 -in "$cert" -noout -checkend 0 || return 1
    openssl x509 -in "$cert" -pubkey -noout >"$work/cert.pub" 2>/dev/null || return 1
    openssl pkey -in "$key" -pubout >"$work/key.pub" 2>/dev/null || return 1
    cmp -s "$work/cert.pub" "$work/key.pub" || return 1
    openssl x509 -in "$cert" -out "$work/leaf.pem" 2>/dev/null || return 1
    quiet openssl verify "${CA_OPTIONS[@]}" -purpose sslserver -untrusted "$cert" "$work/leaf.pem"
}
notify() {
    local event=$1
    printf 'certificate-sync: %s\n' "$event" >&2
    logger -t certificate-sync -- "$event" || :
    printf '{"event":"%s"}\n' "$event" | timeout 30 "${ALERT_COMMAND[@]}" 9>&- >/dev/null 2>&1
}
point() {
    local name=$1 target=$2
    # Relative symlink remains valid when the directory is mounted inside a container.
    ln -s -- "$(basename -- "$target")" "$STATE_DIR/$name.next" || return 1
    mv -Tf -- "$STATE_DIR/$name.next" "$STATE_DIR/$name"
}
served() {
    local expected=$1 work=$2
    timeout 15 openssl s_client -connect "$TLS_HOST:${TLS_PORT:-443}" \
        -servername "$DOMAIN" -verify_hostname "$DOMAIN" -verify_return_error \
        "${CA_OPTIONS[@]}" 9>&- </dev/null >"$work/peer.pem" 2>/dev/null || return 1
    [[ $(fingerprint "$work/peer.pem") == "$expected" ]]
}

if [[ $MODE == export ]]; then
    : "${CERTIFICATE:?}" "${PRIVATE_KEY:?}"
    work=$(mktemp -d) || exit 1
    trap 'rm -rf -- "$work"' EXIT
    # Snapshot both files before validating and exporting; receiver validates again.
    cp -- "$CERTIFICATE" "$work/fullchain.pem" || exit 1
    cp -- "$PRIVATE_KEY" "$work/privkey.pem" || exit 1
    validate "$work/fullchain.pem" "$work/privkey.pem" "$work" || exit 1
    base64 -w0 "$work/fullchain.pem" || exit 1
    printf '\n'
    base64 -w0 "$work/privkey.pem" || exit 1
    printf '\n'
    exit 0
fi

: "${STATE_DIR:?}" "${TLS_HOST:?}"
(( ${#FETCH_COMMAND[@]} > 0 && ${#CHECK_COMMAND[@]} > 0 &&
   ${#RELOAD_COMMAND[@]} > 0 && ${#ALERT_COMMAND[@]} > 0 )) || exit 2
[[ -d $STATE_DIR && ! -L $STATE_DIR ]] || exit 2
STATE_DIR=$(cd -- "$STATE_DIR" && pwd -P) || exit 2
exec 9>"$STATE_DIR/sync.lock"
flock -n 9 || exit 0
[[ -L $STATE_DIR/current && -d $STATE_DIR/current ]] || {
    notify bootstrap_required || :
    exit 1
}

attempt() (
    local candidate previous expected old_fingerprint switched=0 committed=0 preserve=0 result=updated
    previous=$(readlink -f -- "$STATE_DIR/current") || return 1
    [[ $previous == "$STATE_DIR/"* ]] || return 1
    candidate=$(mktemp -d "$STATE_DIR/version-XXXXXXXX") || return 1
    cleanup() {
        local rc=$?
        trap - EXIT
        if (( switched && ! committed )); then
            if ! point current "$previous" || ! quiet "${CHECK_COMMAND[@]}" || ! quiet "${RELOAD_COMMAND[@]}"; then
                preserve=1
                notify rollback_failed || :
                rc=32
            fi
        fi
        rm -f -- "$STATE_DIR/current.next" "$STATE_DIR/previous.next"
        if (( ! committed && ! preserve )); then rm -rf -- "$candidate"; fi
        exit "$rc"
    }
    trap cleanup EXIT
    trap 'exit 130' INT TERM HUP
    timeout 60 "${FETCH_COMMAND[@]}" 9>&- >"$candidate/payload" 2>/dev/null || return 1
    local -a payload=()
    mapfile -t payload <"$candidate/payload"
    (( ${#payload[@]} == 2 )) || return 1
    printf '%s' "${payload[0]}" | base64 -d >"$candidate/fullchain.pem" 2>/dev/null || return 1
    printf '%s' "${payload[1]}" | base64 -d >"$candidate/privkey.pem" 2>/dev/null || return 1
    rm -f -- "$candidate/payload"
    validate "$candidate/fullchain.pem" "$candidate/privkey.pem" "$candidate" || return 1
    expected=$(fingerprint "$candidate/fullchain.pem") || return 1
    old_fingerprint=$(fingerprint "$previous/fullchain.pem") || old_fingerprint=''
    if [[ $old_fingerprint == "$expected" ]] && served "$expected" "$candidate"; then
        result=unchanged
    else
        point current "$candidate" || return 1
        switched=1
        quiet "${CHECK_COMMAND[@]}" || return 1
        quiet "${RELOAD_COMMAND[@]}" || return 1
        local matched=0 count
        for count in 1 2 3 4 5; do
            if served "$expected" "$candidate"; then matched=1; break; fi
            sleep 1
        done
        (( matched )) || return 1
        point previous "$previous" || return 1
        committed=1
    fi
    if ! quiet openssl x509 -in "$candidate/fullchain.pem" -noout -checkend 2592000; then
        notify certificate_expiring || return 1
    fi
    printf 'certificate-sync: %s\n' "$result"
)

for retry in 1 2 3; do
    if attempt; then exit 0; else rc=$?; fi
    (( rc != 32 )) || exit "$rc"
    (( retry == 3 )) || sleep "$retry"
done
notify sync_failed || :
exit 1
```

### renew-hook.sh

```bash
#!/bin/sh
# Executed by the EXISTING ACME install-cert reload hook, after renewal succeeds.
set -eu
CONFIG=${1:-/etc/realsexy-certificate-hook.conf}
# Trusted administrator-owned configuration; never source user-controlled files.
. "$CONFIG"
"$NGINX_BIN" -t
"$NGINX_BIN" -s reload
# Target authorized_keys forces: systemctl start certificate-sync.service
# No arbitrary command, port forwarding, PTY, agent or X11 forwarding is allowed.
exec ssh -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes \
  -o ConnectTimeout=15 -o ServerAliveInterval=10 -o ServerAliveCountMax=2 \
  -o UserKnownHostsFile="$KNOWN_HOSTS" -i "$WAKE_KEY" \
  -p "$WAKE_PORT" "$WAKE_TARGET" certificate-sync
```

### certificate-sync.service

```ini
[Unit]
Description=Reconcile trusted TLS certificate with certificate issuer
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/bash /opt/realsexy-certificate-sync/sync.sh sync /etc/realsexy-certificate-sync.conf
TimeoutStartSec=600
NoNewPrivileges=true
PrivateTmp=true
```

### certificate-sync.timer

```ini
[Unit]
Description=Periodic certificate synchronization and renewal compensation

[Timer]
OnBootSec=3min
OnUnitActiveSec=6h
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
```

### test-linux.sh（可选验收，不安装到生产服务）

```bash
#!/usr/bin/env bash
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(mktemp -d /tmp/realsexy-cert-shell.XXXXXXXX)
cleanup() {
    if [[ -f $root/server.pid ]]; then kill "$(cat "$root/server.pid")" 2>/dev/null || :; fi
    rm -rf -- "$root"
}
trap cleanup EXIT
umask 077
mkdir "$root/state" "$root/state/initial"
port=$(shuf -i 20000-50000 -n 1)
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 \
    -subj /CN=Test-CA -keyout "$root/ca.key" -out "$root/ca.pem" >/dev/null 2>&1
printf 'subjectAltName=DNS:example.test\nextendedKeyUsage=serverAuth\n' >"$root/extensions"
for version in initial new; do
    openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=example.test \
        -keyout "$root/$version.key" -out "$root/$version.csr" >/dev/null 2>&1
    openssl x509 -req -in "$root/$version.csr" -CA "$root/ca.pem" -CAkey "$root/ca.key" \
        -CAcreateserial -days 2 -extfile "$root/extensions" -out "$root/$version.pem" >/dev/null 2>&1
done
cp "$root/initial.pem" "$root/state/initial/fullchain.pem"
cp "$root/initial.key" "$root/state/initial/privkey.pem"
ln -s initial "$root/state/current"
cat >"$root/reload.sh" <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
root=$1 port=$2
if [[ -f $root/fail ]] && cmp -s "$root/state/current/fullchain.pem" "$root/new.pem"; then exit 1; fi
if [[ -f $root/stale ]] && cmp -s "$root/state/current/fullchain.pem" "$root/new.pem"; then exit 0; fi
if [[ -f $root/server.pid ]]; then kill "$(cat "$root/server.pid")" 2>/dev/null || :; sleep 0.2; fi
openssl s_server -quiet -accept "127.0.0.1:$port" -cert "$root/state/current/fullchain.pem" \
    -key "$root/state/current/privkey.pem" -cert_chain "$root/ca.pem" </dev/null >/dev/null 2>&1 &
echo $! >"$root/server.pid"
echo reload >>"$root/reloads"
sleep 0.3
SCRIPT
printf '#!/bin/sh\ncat >>"%s/events"\n' "$root" >"$root/alert.sh"
chmod 700 "$root/alert.sh"
cat >"$root/config" <<CONFIG
DOMAIN=example.test
STATE_DIR='$root/state'
TLS_HOST=127.0.0.1
TLS_PORT=$port
CA_FILE='$root/ca.pem'
FETCH_COMMAND=(cat '$root/payload')
CHECK_COMMAND=(true)
RELOAD_COMMAND=(bash '$root/reload.sh' '$root' '$port')
ALERT_COMMAND=('$root/alert.sh')
CONFIG
cat >"$root/export" <<CONFIG
DOMAIN=example.test
CA_FILE='$root/ca.pem'
CERTIFICATE='$root/new.pem'
PRIVATE_KEY='$root/new.key'
CONFIG
sh -n "$source_dir/renew-hook.sh"
bash -n "$source_dir/sync.sh"
bash "$root/reload.sh" "$root" "$port"
bash "$source_dir/sync.sh" export "$root/export" >"$root/payload"
bash "$source_dir/sync.sh" sync "$root/config"
cmp -s "$root/new.pem" "$root/state/current/fullchain.pem"
[[ $(readlink "$root/state/previous") == initial ]]
echo 'PASS trusted TLS update and previous-version retention'
count=$(wc -l <"$root/reloads")
bash "$source_dir/sync.sh" sync "$root/config"
[[ $(wc -l <"$root/reloads") == "$count" ]]
echo 'PASS unchanged certificate skips reload'
grep -q certificate_expiring "$root/events"
echo 'PASS expiry warning reaches alert adapter'
ln -s initial "$root/state/reset"
mv -Tf "$root/state/reset" "$root/state/current"
bash "$root/reload.sh" "$root" "$port"
touch "$root/fail"
if bash "$source_dir/sync.sh" sync "$root/config"; then exit 1; fi
[[ $(readlink "$root/state/current") == initial ]]
timeout 10 openssl s_client -connect "127.0.0.1:$port" -servername example.test \
    -verify_hostname example.test -verify_return_error -CAfile "$root/ca.pem" </dev/null >/dev/null 2>&1
echo 'PASS reload failure restores old link and live TLS'
rm "$root/fail"
touch "$root/stale"
if bash "$source_dir/sync.sh" sync "$root/config"; then exit 1; fi
[[ $(readlink "$root/state/current") == initial ]]
echo 'PASS live TLS fingerprint mismatch rolls back'
rm "$root/stale"
sed 's/DOMAIN=example.test/DOMAIN=wrong.test/' "$root/config" >"$root/wrong-domain"
if bash "$source_dir/sync.sh" sync "$root/wrong-domain"; then exit 1; fi
[[ $(readlink "$root/state/current") == initial ]]
echo 'PASS wrong hostname rejected'
{ base64 -w0 "$root/new.pem"; printf '\n'; base64 -w0 "$root/initial.key"; printf '\n'; } >"$root/payload"
if bash "$source_dir/sync.sh" sync "$root/config"; then exit 1; fi
[[ $(readlink "$root/state/current") == initial ]]
echo 'PASS mismatched key rejected'
rm "$root/payload"
if bash "$source_dir/sync.sh" sync "$root/config"; then exit 1; fi
grep -q sync_failed "$root/events"
echo 'PASS transfer failure retains old certificate and alerts'
bash "$source_dir/sync.sh" export "$root/export" >"$root/payload"
bash "$source_dir/sync.sh" sync "$root/config"
cmp -s "$root/new.pem" "$root/state/current/fullchain.pem"
echo 'PASS compensation run recovers after transfer failure'
```
