# Collector 机器凭据轮换实施

## 范围与实际状态

本实施面向办公室内网。Collector 通过选品后台的私有 HTTPS API 领任务、续租和回传。Armbian 通过内网 SSH 交付机器凭据。两条连接使用不同的信任与权限，不依赖浏览器、前端或笔记本。机器授权沿用 [ADR-0055](../adr/0055-selection-machine-credentials.md)。

2026-12-07 已通过两台办公室机器之间的真实 SSH 验收私有读取、更新、回退和定时触发。Armbian 当前后台镜像没有选品 API，亦无选品机器注册配置，因此常驻轮换服务和生产凭据交付均未启用。现行 Collector 仍连接原环境，未切换凭据、重启或新增采集任务。公网路由未改动。

## 部署后待办

业务方已确认：等选品爬虫部署到办公室内网后，再配置并启用正式凭据轮换。等待期间无需人工操作，本待办也不要求提前部署或调整现行 Collector。

- [ ] 确认 Armbian 私有选品 API 可用、数据库迁移已完成，Collector 通过内网正常领任务和回传。
- [ ] 应用正式 SSH 交付、凭据目录挂载及机器注册配置。在隔离任务验证切换期间领任务和入库正常、新凭据生效后撤销旧凭据，以及失败时保留旧到期时间并发出「AI通知群」告警。
- [ ] 验收通过后启用常驻定时器，记录实际配置、下一次检查时间和验收结果。

## 正式启用前的机器、网络和权限配置

| 位置 | 配置及核对 |
| --- | --- |
| Armbian 选品后台 | 使用包含选品模块、已完成相应数据库迁移的私有实例。设置 SELECTION_WORKER_REGISTRY，例如 /var/lib/realsexy-selection/registry/workers.private.json。挂载整个 registry 目录到 API 进程，仅供读取，以便重新打开文件时看见原子替换后的版本。配置专用非管理员绑定账号与选品研究权限。 |
| Armbian 轮换进程 | 使用系统账号 selection-rotation 和同一发布版本的 Python 运行环境。上游选品 API 和轮换进程使用相同的 Redis 实例及数据库编号。轮换需要读取已完成批次，数据库授权可限定为查询。系统账号写独立的 registry 目录和运行时日志目录，API 进程须能读取新建的 0600 注册文件。在容器部署中核对两端实际数字 UID，勿依赖容器内外同名账号。 |
| Armbian 的 SSH 文件 | 私有目录 0700。单独生成 Ed25519 交付私钥，文件 0600，所有者为轮换账号。从已有受信任管理通道读取 Collector 的 Ed25519 公钥并核对指纹，按目标地址和端口写入独立 known_hosts；客户端只接受该固定主机密钥。私钥只留在 Armbian。 |
| Collector 的 SSH 授权 | 使用专用低权限交付账号，不加入 sudo 或 Docker 管理组。authorized_keys 仅添加一条受限记录，限制真实 SSH 来源、强制命令，禁止 PTY 和端口、代理、X11 转发。核对 Armbian 的 ip route get 和 Collector 的 SSH 日志，本次走的是 Armbian 的内网虚拟网卡，服务端看到的来源与物理网卡地址不同。禁止为匹配来源而将限制扩大到整个网段。 |
| Collector 凭据文件 | 交付账号可写独立目录，凭据文件 0600。要让镜像内 UID 10001 的进程直接读取 0600 文件，交付账号的数字 UID 须与容器有效 UID 或映射后宿主 UID 一致。若已有 UID 冲突，先确认合适的用户映射。凭据文件包含私有 API 根地址 api_url、auth_type=machine 和 api_key。容器以只读方式挂载整个专用目录，不挂单个文件。 |
| Collector 容器 | 与现有 Compose 一起使用 deploy/compose.credential-rotation.yaml，设置 SELECTION_CREDENTIALS_DIR 为上述专用目录。保留原来的 /data 私有队列、批次数据和诊断目录，不把任何凭据纳入业务备份。SELECTION_API_URL 必须与凭据文件 api_url 完全相同，HTTPS 证书须由 Collector 信任。保证同一 worker_id 只有一个正在领取任务的进程。 |
| 钉钉 | 在注册目录内放置 0600 的 assistance-dingtalk.private.json。配置 open_conversation_id 指向「AI通知群」，沿用内务中心机器人。若使用 app_credentials_file，填既有受保护的机器人凭据文件路径，确保轮换账号可读；文件需有 DINGTALK_APP_KEY 和 DINGTALK_APP_SECRET。Redis 供现有钉钉客户端使用。此轮只在回归测试验证告警调用，办公室测试未发送群消息。 |

Collector 上将已发布版本的 collection/credential_receiver.py 安装到仅部署管理员可改写的绝对路径。authorized_keys 使用下列形式，其中路径和来源由部署环境填入。

```text
restrict,from="<Collector 实际看到的 Armbian 源地址>",command="/usr/bin/python3 /opt/selection/credential_receiver.py /var/lib/selection-credentials/credentials.json" ssh-ed25519 <Armbian 交付公钥> selection-credential-delivery
```

接收器只能读取或原子替换该文件的机器密钥。替换前比对现行密钥摘要，拒绝陈旧写入及地址等非密钥字段的修改。临时文件、锁和原子替换都发生在凭据目录。主机标识、私有路径、具体路由和密钥指纹由运维记录在受限台账。台账只记录密钥标识和受保护存放位置，避免记录任何明文密钥、机器人密钥或带密钥的请求。

## Armbian 定时服务

单位文件在 backend/app/plugin/module_selection/deploy 下。模板预期应用路径为 /opt/realsexy-selection/backend，注册目录位于 /var/lib/realsexy-selection 下，应用 logs 目录须先建立并授予运行账号权限。真实路径不同则在实施台账登记，并通过本机的 systemd 覆盖文件调整。单位文件和覆盖文件由管理员管理，不内嵌秘密。

将以下参数置于 /etc/realsexy-selection/rotation.env，由管理员持有且权限为 0600。后台的数据库和 Redis 配置沿用当前隔离实例的受保护配置，核对 ENVIRONMENT 与发布环境一致。需要读取 /etc 下的 SSH 文件或钉钉凭据时，仅向运行账号授予必需的读取权限。

```dotenv
ENVIRONMENT=prod
SELECTION_WORKER_REGISTRY=/var/lib/realsexy-selection/registry/workers.private.json
SELECTION_COLLECTOR_CREDENTIALS=/var/lib/selection-credentials/credentials.json
SELECTION_COLLECTOR_ID=<registry-worker-id>
SELECTION_COLLECTOR_SSH_TARGET=<delivery-user>@<collector-private-host>
SELECTION_COLLECTOR_SSH_PORT=22
SELECTION_ROTATION_SSH_KEY=/etc/realsexy-selection/ssh/delivery
SELECTION_ROTATION_KNOWN_HOSTS=/etc/realsexy-selection/ssh/known_hosts
```

SELECTION_COLLECTOR_CREDENTIALS 记录 Collector 侧约定路径，实际文件由 Collector 的强制命令固定，远程请求不能选路径。初始注册包含 id、user_id、token_sha256、enabled 及带时区的 expires_at，初次授权用受保护的交付流程与 Collector 凭据对应。轮换检查在北京时间每日 02:00、08:00、14:00、20:00 执行。Persistent=true 会补一次停机期间错过的检查。到期不足 24 小时时才尝试轮换。候选凭据须在默认 10 分钟内通过一次完整的领取和已入库回传，成功后新凭据有效期为 7 天。轮换窗口须有可完成的正常短批次。没有任务或批次未完成时，轮换会回退，不会为了拿到验收证据而重跑历史批次。

正式启用之前，使用同一发布版本在私有选品实例进行一次切换验收，给隔离测试账号独立任务和凭据。先验证旧凭据可正常工作，再验证同一运行中的 Collector 用新凭据领取并完成回传、数据库已提交、旧凭据随后失效。另执行失败验收，核对旧文件、旧到期时间和群告警；记录批次编号、数据库状态和通知结果。通过后安装两份单位文件到 /etc/systemd/system/，执行 systemd-analyze verify、systemctl daemon-reload 和 systemctl enable --now selection-credential-rotation.timer，记录 systemctl list-timers 的下一次北京时间和执行结果。记录发布版本、私有路由、CA、运行账户、路径、挂载和权限、配置文件来源、任务验收结果及回滚责任人。

## 回滚与常见故障

- 正常失败由进程先恢复 Collector 旧凭据，再撤销候选登记。旧凭据的原到期时间不变，并向「AI通知群」告警。旧凭据若已自然过期，使用专用授权重新签发。
- 轮换期间 Armbian 停机，或 SSH 中断导致无法恢复时，保留注册文件旁的 .<worker-id>.rotation.private.json。此文件含原始凭据，权限为 0600，仅授权操作员能接触。恢复连接后，先用相同配置手动启动一次 service，使其识别已提交状态或恢复旧凭据。若候选已过期且 Collector 文件尚未恢复，认证可能短暂失败，立即恢复该文件和登记配对。勿手工删除日志或扩大凭据有效期。
- 停用自动轮换用 systemctl disable --now selection-credential-rotation.timer。若 service 正在执行，先等待本次完成或按上一步恢复状态，再撤掉 Collector 端对应的受限公钥条目。核对 API 注册和当前凭据文件一致。仅需移除轮换挂载时，先把仍有效的凭据通过受保护流程恢复到原凭据位置，再按发布窗口重建 Collector。不要覆盖私有队列或批次目录。

## 办公室隔离验收记录

- 两台机器沿用已登录的后台管理通道核对路由和主机指纹。Armbian 生成临时 Ed25519 密钥与独立 known_hosts；Collector 增加指向临时假凭据的强制命令授权行。
- 第一次定时执行被来源限制拒绝。比对 Armbian 出口路由和 Collector SSH 日志，确认两端看到的虚拟网卡来源后，仅修改该条临时授权的单一来源限制。
- 第二次由 Armbian 的临时 systemd timer 触发，Result=success、ExecMainStatus=0。真实内网 SSH 验证了新值可读、回退后旧值可读，以及过时写入、改 API 地址和普通 SSH 命令均被拒绝。北京时间日历表达式也已在 Armbian 校验。
- 本地选品 API 回归使用隔离数据库和测试 Redis，验证运行中的 Collector 无需重启即可正常领任务、回传和回退。真实办公室选品 API 的领任务、入库和旧凭据撤销仍待私有实例部署后验收。
- 验收结束已撤销限定授权、保留其他授权，删除临时私钥、测试凭据及主机固定配置，停止临时 timer。无常驻试验服务或额外入站监听。两端后台验收输出保存在本机 worktree 忽略的 .agent/runtime 目录中。
