# 独立选品采集端：开源组件有界调研

调研日期：2026-11-21。目标：Amazon 美国站，后续卖家精灵登录网页、Mercado Libre、Ozon。

## 结论

保留现有 Python／FastAPI 后台的任务、权限、结果与批次 JSON 备份协议，优先评估执行端内部的采集引擎替换。独立服务器部署本身不需要另建一套采集管理后台。

| 项目 | 定位与可复用部分 | 对当前系统的判断 |
|---|---|---|
| Crawlee for Python | asyncio 采集引擎，统一 HTTP／Playwright、会话、持久队列与并发控制 | 优先做小样对照试验，保留现有后台协议及平台字段解析 |
| Scrapy＋Playwright | 通用抓取框架加浏览器插件 | 适合后续较多规则化站点；当前异步 worker 接入需评估调度模型成本 |
| Crawl4AI | Python 浏览器采集与内容抽取引擎，也提供自托管 API | 三者中适合列入引擎试验；不是现成电商适配器，不能据文档宣称更省内存 |
| EasySpider | 可视化设计、执行浏览器采集流程的工具，可命令行执行 | 适合人工试做流程；引入生产需要任务格式、结果协议适配，并处理 AGPL 条款 |
| Crawlab | 多语言爬虫的分布式管理与调度平台 | 与已有任务、结果后台重叠最多；当前串行小规模采集不优先引入 |

上表前两列的功能事实依据各项目下述第一手来源；选型优先级是结合本项目现状的工程推断，并非性能实测。

## 范围与证据边界

- **可确认**：本轮成功读取的官方 GitHub README、许可证与官方部署文档明确写出的能力和条件。
- **推断**：结合现有协议判断的接入位置、重复建设与维护成本。
- **未验证**：目标站真实访问、字段覆盖、登录保持、验证码处理、长期稳定性、性能和服务器运行。本轮没有安装依赖、拉取镜像或真实采集。

外部资料读取默认分支或在线文档，未固定到 commit，不将默认分支内容等同于已发布版本。官方说明只代表文档承诺，不代表本项目验收。Crawl4AI、EasySpider、Crawlab 另核对了部署与许可证资料；Crawlee 和 Scrapy 的证据见后文。

本地基线参见[选品采集设计](./selection-amazon-collection-design.md)、[类目研究任务与批次管理](./selection-research-tasks.md)。已读取 [ADR-0051：选品采集执行端独立部署及可校验备份](../adr/0051-selection-collector-deployment-and-backup.md)，状态为已采纳，其边界是后台管理任务、权限与结果，执行端领取、采集和回传，批次备份可校验。本报告不变更该决议。

## Crawl4AI

**可确认**：官方提供 Python `AsyncWebCrawler`，支持浏览器会话、持久配置、CDP、CSS／XPath 结构化抽取和动态页面操作；自托管与其商业 Cloud 服务是不同使用方式。基础抽取可不用 LLM，不能把云端托管宣传直接算作自托管能力。[官方 README](https://github.com/unclecode/crawl4ai/blob/main/README.md)

**部署**：官方自托管指南给出 Docker／Compose，明确同一镜像标签支持 `linux/amd64`、`linux/arm64`；需要配置 API token，示例分配共享内存。可确认存在 Linux ARM64 部署说明，未核验实际镜像清单、目标服务器或 Armbian 兼容性。共享内存参数不是整机内存需求或实测峰值。[官方自托管指南](https://docs.crawl4ai.com/core/self-hosting/)

**接入推断**：可在现有 worker 内作为 Python 引擎，也可由 worker 调用自托管服务；均须保留本项目商品观测和批次语义。Docker 服务另有作业队列、Webhook 与监控，若同时使用，会增加与现有任务状态的映射工作；现阶段先试库方式更聚焦。[自托管作业与接口说明](https://docs.crawl4ai.com/core/self-hosting/)

**未验证**：本轮资料未确认提供 Amazon 美国站、卖家精灵、Mercado Libre 或 Ozon 的现成生产适配器，也未确认能获得这些平台的精确销量。CDP 与登录配置能力仅说明具备实现基础，卖家精灵登录流程及当前 Edge 会话能否迁移仍需验证。[官方 README](https://github.com/unclecode/crawl4ai/blob/main/README.md)

## EasySpider

**可确认**：图形界面选择网页元素，设计循环、详情页进入等采集流程，并可独立命令行执行。属于可视化采集工具，不能仅凭商品演示认定已有目标平台适配器。[官方 README](https://github.com/NaiboWang/EasySpider/blob/master/Readme.md)

**部署**：官方编译文档区分主程序、浏览器扩展、执行阶段，列出 Linux x64 的浏览器和驱动目录；Docker 教程使用 Selenium Chrome，给出 Linux 执行程序连接远端驱动及用户目录映射的方式。因此可确认有 Linux 路径，**Linux ARM／ARM64 未确认**；不能把 Linux x64 包或 Docker 示例直接当作 ARM 支持。[官方编译说明](https://github.com/NaiboWang/EasySpider/blob/master/ElectronJS/README.md)、[官方 Docker 运行示例](https://github.com/NaiboWang/EasySpider/wiki/Docker%E8%BF%90%E8%A1%8C%E7%A4%BA%E4%BE%8B)

**接入推断**：可将人工设计的流程作为 worker 调用的外部执行程序，但还需结果转换、失败状态映射和配置版本管理。已有后台继续承担业务权限、批次历史与备份；工具内流程不能直接替代现有任务协议。适合先探索卖家精灵页面交互，尚无证据证明可以直接替换当前串行 Edge CDP 采集器。

**未验证**：README 链接登录网站教程，Docker 文档说明用户目录模式，但本轮没有验证教程、目标站登录或会话续期；四个目标站的商品／销量现成适配能力均未确认。[README](https://github.com/NaiboWang/EasySpider/blob/master/Readme.md)、[Docker 文档](https://github.com/NaiboWang/EasySpider/wiki/Docker%E8%BF%90%E8%A1%8C%E7%A4%BA%E4%BE%8B)

## Crawlab

**可确认**：官方将其定位为支持多种语言与爬虫框架的分布式管理平台。README 展示节点、爬虫文件、任务日志、结果界面，部署示例包括 master、worker 和 MongoDB；它管理采集程序，不能据此认定它自带目标电商的商品解析与销量数据源。[官方中文 README 与部署示例](https://github.com/crawlab-team/crawlab/blob/main/README-zh.md)

**部署边界**：可确认 Docker／Compose 方案；Linux 容器部署可作为候选路径，但本轮可读 README 未确认具体 Linux 发行版和 **ARM／ARM64** 支持。README 所链 Docker 细节页返回 404，安装目录跳转后的站点本轮无法读取，故未补充猜测；未核验镜像架构或数据库组合在目标设备上能否运行。[官方英文 README](https://github.com/crawlab-team/crawlab/blob/main/README.md)、[尝试读取的安装入口](https://docs.crawlab.cn/zh/guide/installation/)、[尝试读取的 Docker 页](https://docs.crawlab.cn/zh/guide/installation/docker.html)

**接入推断**：与现有任务领取、状态、日志及结果管理重复最多，还会增加独立数据库与管理界面的运维。未来需要大量异构采集程序、多节点统一运维时再评估；当前仅独立部署一个串行 worker，没有充分理由引入整套平台。平台权限与本项目权限不能视为自动互通。

## 许可证：商用与义务分别判断

以下按本轮读取的许可证原文归纳，范围限相应仓库代码；依赖、预编译浏览器、商业云服务和目标网站数据使用权不随仓库许可证自动取得。

| 项目 | 已确认许可证 | 对本项目采用方式有影响的条款 |
|---|---|---|
| Crawl4AI | Apache License 2.0 | 允许商业使用、修改和分发；再分发需附许可证、保留相关声明，修改文件需注明变更，如有 NOTICE 需按条款处理；含专利授权及终止条件，不授予商标权。[LICENSE](https://github.com/unclecode/crawl4ai/blob/main/LICENSE) |
| EasySpider | GNU AGPL v3 | 允许商用，但不是无条件闭源再开发许可。分发受覆盖作品需满足对应源码等义务；第 13 节规定，修改后支持远程网络交互的版本，须向远程交互用户显著提供免费取得对应源码的机会。[LICENSE](https://github.com/NaiboWang/EasySpider/blob/master/LICENSE) |
| Crawlab | BSD 3-Clause | 允许使用、修改与源码／二进制再分发，包括商业用途；需保留版权、条件、免责声明，二进制分发也需在随附材料中载明；未经书面许可不能用权利人或贡献者名义背书。[LICENSE](https://github.com/crawlab-team/crawlab/blob/main/LICENSE) |

Crawl4AI README 同时出现“推荐署名”和必须采用署名方式的表述，而 LICENSE 是 Apache 2.0。报告保留该文字差异，不把徽章要求当成 Apache 通用条款；采用前应核对固定版本，或明确署名满足作者要求。[README 许可证与署名节](https://github.com/unclecode/crawl4ai/blob/main/README.md#-license--attribution)

EasySpider README 的免费商用说明不消除 AGPL 义务。不能仅凭独立进程／HTTP 接口就断言现有后台必须开源或必然不受影响；需要按实际修改、组合及交付方式判断。当前仅作工具候选，不认定整套系统已经满足其许可条件。[README](https://github.com/NaiboWang/EasySpider/blob/master/Readme.md)、[LICENSE 第 5、6、13 节](https://github.com/NaiboWang/EasySpider/blob/master/LICENSE)

## 商品与销量的共同边界

**调查结论**：在本次查阅的 README、许可证与部署资料中，三者均未确认能够直接完成上述四个目标站的商品与精确销量采集。这是有限资料范围内的结论，不是断言整个项目及其生态不存在任何样例。

**本项目要求与推断**：仍需逐站实现列表／详情流程、配送地区、币种、商品标识、分页、缺失值及访问受限处理。Amazon 近期购买提示保留原文和时间范围，不能换算成精确销量；卖家精灵页面的字段也须保留其来源、日期与估算口径。浏览器或 LLM 能抽取文本，不会自动补足数据真实性和访问权限。该口径沿用[选品语境](./CONTEXT.md)与[现有采集设计](./selection-amazon-collection-design.md)。

## 资源证据与其他引擎

以下资源记录已与本地文件核对；引擎能力按官方仓库与文档核对，未执行性能对照。

- **本地旧抽样**：本轮核实 `.agent/collector-resource-probe.local`，单商品用时约 22.9 秒，Python 与 Edge 后代进程 RSS 峰值合计约 1370.7 MiB，进程数峰值 22，退出码 0。[采集设计“执行端资源抽样”](./selection-amazon-collection-design.md)已有同一证据，以及 2 个 vCPU／4 GiB、串行运行的试验起点。共享页可能重复计算，RSS 合计不是实际独占内存；Windows 旧抽样不是 Linux 基准。当前 worker 串行，每任务启动独立 Edge 临时配置，`close` 清理；Linux／ARM 未验收。
- **Crawlee for Python**：本轮建议优先试验的引擎候选。Apache 2.0，基于 asyncio，提供 HTTP／Playwright、持久 URL 队列、会话和按资源自动并发，仍需目标站适配。[官方仓库](https://github.com/apify/crawlee-python)。串行试验将 `min_concurrency`、`max_concurrency`、`desired_concurrency` 均设为 `1`。[并发配置](https://crawlee.dev/python/api/class/ConcurrencySettings)。本轮核实发布页最新为 `1.11.2`（2026-11-10），不得把默认分支未发布内容当稳定版能力。[发布页](https://github.com/apify/crawlee-python/releases)
- **Scrapy＋Playwright**：`scrapy-playwright` 为 BSD 3-Clause 插件，提供 JS 页面支持并保留 Scrapy 调度和管道。[官方仓库](https://github.com/scrapy-plugins/scrapy-playwright)。默认 Scrapy 内存统计不含独立浏览器；替代扩展依赖 `psutil`，且 Windows 不支持该扩展，不能用遗漏浏览器的统计宣称更省内存。[官方内存说明](https://scrapy-playwright.readthedocs.io/en/latest/memusage.html)
- **系统支持边界**：Playwright Python 安装页列出 Debian 12／13、Ubuntu 22.04／24.04／26.04，支持 x86-64 或 arm64；不能由此宣称任意 Armbian 或本项目 Edge 驱动已经验收。[官方安装与系统要求](https://playwright.dev/python/docs/intro)

## 后续最小验证建议

本轮只交付研究文件。下一轮如获授权实施，保留后台协议与业务解析语义，先替换执行端内部浏览器驱动／引擎，不同时引入新管理平台。对同一组 5～20 条商品比较字段完整性、失败类型、进程树内存峰值及用时；固定版本、机器、市场条件与串行配置后，再决定是否迁移。新引擎不能承诺自动降低浏览器内存占用。
