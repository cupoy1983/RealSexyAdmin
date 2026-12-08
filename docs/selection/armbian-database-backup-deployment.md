# Armbian 数据库加密备份到 Collector

## 状态与范围

业务方确认每天备份，保留最近 7 天、最近 4 周、最近 3 个月的恢复点，数据库归档与采集归档分目录。失败沿用内务中心机器人发到「AI通知群」。实施文件位于 backend/app/plugin/module_selection/deploy/database-backup。实际使用的配置和验收见下文。

## 2026-12-08 实际配置与验收

- 数据源是 Armbian 上现有 MariaDB 11.8.9 的 realsexy_admin，71 张基础表均为 InnoDB。新建专用本地备份账号，权限限该库所需的 SELECT、SHOW VIEW、TRIGGER、EVENT 及 SHOW CREATE ROUTINE。其密钥只在私有文件，通过容器标准输入供导出程序使用。数据库和现有应用未重启。该库目前没有选品表，选品部署到该库后会随全库导出；若部署到另一库，需补充该库的独立备份和恢复验收。
- Collector 的 /data 经实时确认是约 1 TB 的独立 ext4 数据盘，和系统盘分离。数据库归档目录为 /data/armbian-db-backup，权限 0700，独立于 /data/selection-collector-backup。接收配置和程序在 ~/.local/state/armbian-db-backup-receive，上传上限 10 GiB，核对挂载 UUID 后才接收。私有运维回执保存了具体设备标识。首次验收的密文回读通道已关闭。
- Armbian 使用现有维护账号的 user systemd，用户驻留已验证启用。发送端、加密公钥环、SSH 私钥、固定主机公钥、只读数据库账号凭据及通知脚本集中在 ~/.local/state/armbian-db-backup。Collector 的专用 SSH 公钥仅允许实际 Armbian 单一内网出口，强制调用备份接收器，没有通用 Shell、转发或终端权限。地址、指纹、设备标识和回滚记录见本机私有运维台账。
- 使用独立 OpenPGP 公钥加密。Armbian 加密公钥环与恢复私钥环分开。恢复私钥及口令另有加密的异机托管副本，封套用本机管理员 Windows 账号的 DPAPI 保护解封密钥，已经验收能解封。备份硬盘上只有数据库密文。Windows 账号或机器更换前需迁移恢复托管材料，并重新做解封验收。
- 首份加密归档 243629 字节。Collector 写入后回读，Armbian 校验 SHA-256，将回读的同一份归档解密、解压并恢复到断网的临时 MariaDB 容器。核对 71 张基础表、1 条迁移版本记录和 10 条系统用户记录，临时容器已清理。
- 已用单独的临时失败单元模拟交付不可用，验证 systemd OnFailure 触发。通知在现有 Armbian 后端执行，复用内务中心机器人的授权，向「AI通知群」发送标注为测试的消息，钉钉 API 已确认接受。测试单位已移除；生产单位仅报告新发生的备份失败。
- 常驻部分实际安装在维护账号的 ~/.config/systemd/user，已启用 selection-db-backup.timer，下一次为北京时间 2026-12-09 04:30。失败单位为 selection-db-backup-notify.service。已启用 7 天、4 周、3 个月保留策略。恢复验收后删除了 Armbian 上临时回读密文，外接盘验证归档保留。
- 2026-12-08 选品上线后，生产库已包含 9 张选品表。升级前备份单独固定留存，升级后备份已成功并在 Collector 复核摘要。见[选品生产发布与验收](selection-production-release-2026-12-08.md)。
- Collector 家目录归整范围及保留路径见 [Collector 家目录清单](collector-home-inventory.md)。

## 生产配置清单

| 位置 | 拟配置与验收 |
| --- | --- |
| Armbian 数据库 | 先核对当前后端使用的主机、库名、引擎与表类型。使用专用只读备份账号，按现有对象授予读取表、视图、触发器等必要权限。MariaDB 导出须使用 --single-transaction、--quick、--hex-blob，按核对结果纳入视图、触发器、存储过程、事件。若存在非事务表，先确定一致性方式。账号凭据放在权限为 0600 的客户端配置文件，不能进命令参数。备份账号和日常应用账号分别管理。 |
| Armbian 备份进程 | 以独立系统用户 selection-db-backup 运行，无 root、无 Docker 管理组权限。客户端入口须可连接已确认的数据库。若数据库仅在容器网络可见，使用已批准的私有连接或受限备份执行器，不打开公网数据库端口。仅在独立 staging 目录暂存密文，明文 SQL 通过管道压缩和加密。 |
| 加密与恢复密钥 | 由恢复管理员生成 OpenPGP 加密密钥，私钥和口令分开保管在独立恢复存储，完成离线解密测试。只把经核对的公钥和指纹导入 Armbian 专用 GPG keyring，Collector 无解密钥。记录指纹、保管人、有效期和换钥后保留旧私钥的方法。切勿把唯一恢复密钥留在 Armbian 或 Collector。 |
| 内网交付 | Armbian 使用专用 SSH 密钥，固定 Collector 主机公钥，禁止交互、代理和转发。Collector 使用专用低权限账号，authorized_keys 限制实际出口 IP，强制运行接收器。Armbian 的实际出口需用路由和 Collector SSH 记录交叉确认。只开放既有内网 SSH 入口。 |
| Collector 外接盘 | 使用已验收的外接盘另建数据库专用目录，权限 0700，由接收账号可写，与原批次和诊断归档分开。接收端核对挂载点、文件系统 UUID、与系统盘分离和写权限。密文先写临时文件，校验 SHA-256 后原子归档，同名归档不会被覆盖。 |
| 钉钉通知 | 复用既有内务中心机器人，沿用 open_conversation_id 和 app_credentials_file 私有配置约定。正式配置指向「AI通知群」。通知由 Armbian 的 systemd OnFailure 触发，发送端独立于数据库连接，通知失败保留本次服务日志。通知内容只含任务和故障范围。 |
| 定时 | 建议北京时间每天 04:30。计划使用 systemd persistent timer，机器复机后补一次错过的检查。上线前在本机检查 calendar 表达式、真实运行账号、程序路径、依赖和下一次触发时间。 |

## 部署文件与私有配置

安装 backup.py 到两端 /opt/selection-db-backup，仅部署管理员可修改。Armbian 的 sender.json 包含以下键，按实际环境填写。

- dump_command 为可信管理员配置的参数列表，例如 MariaDB 客户端可读取私有配置并以一致性模式导出已核对的库。执行程序须输出 SQL 到标准输出，失败返回非零。
- gnupg_home、recipient 和 staging_directory 分别是公钥环目录、核对后的公钥指纹和密文暂存目录。两个运行目录归备份账号，权限 0700。
- ssh_target、ssh_identity、ssh_known_hosts 分别是 Collector 内网目标、Armbian 本机的专用私钥和固定主机密钥文件。私钥权限 0600。

Collector 的 receiver.json 包含 mount、uuid、directory、maximum_bytes、prune。上线前填实际容量限制，prune 先填 false。对受限公钥使用如下强制命令，路径及来源填运维台账值。

```text
restrict,from="<Armbian 实际内网出口>",command="/usr/bin/python3 /opt/selection-db-backup/backup.py receive /etc/selection-db-backup/receiver.json" ssh-ed25519 <专用交付公钥>
```

将 3 份 systemd 单位部署到 Armbian。核对实际代码路径、日志目录的写权限、notification.env 里的 ENVIRONMENT，以及 dingtalk.private.json 的访问权限。通知单元需使用包含 database_backup_alert 和既有钉钉客户端的受支持 Python 环境。如果现有 Armbian 仍采用容器运行，对通知单元配置实际受管运行环境后再启用。真实 IP、目录、UUID、账号和钥匙指纹记在受限运维台账，凭据原值不进文档。

## 首次验收、保留及回滚

1. 确认一份既有可恢复备份留存。安装后先手动运行一次备份服务，核对数据库导出和 Collector 的 verify 回执、密文大小、磁盘空间及文件名里的 SHA-256 摘要。
2. 从 Collector 取回归档，通过管理员恢复私钥解密，解压流直接导入独立的空验证库，核对库表和关键记录。选品上线后再核对类目、任务及历史商品数据。恢复只操作隔离库。
3. 用独立测试接收目录或错误的测试挂载配置触发一次失败。核对接收拒绝、主盘没有出现归档、既有备份未改，以及「AI通知群」确实收到标注为测试的失败通知。
4. 首次实机恢复通过后，才把 prune 改为 true 并启用定时器。日按北京时间最近 7 个自然日，周按当前及之前 3 个 ISO 周，月按当前及之前 2 个自然月，每个周期保留最新的一份，重叠恢复点只占一份。清理只扫描数据库专用目录中符合命名约定的归档，并在本次新归档校验成功后执行。停机导致历史窗口没有备份时，保留最新的一份作为最低恢复点。
5. 回滚时停用定时器，保留已落盘密文和恢复密钥，核对并定点撤销专用 SSH 公钥。采集归档、数据库服务和业务数据继续按原服务运行。实施记录应补上实际源库、备份目标、密钥指纹、系统单位、保留策略、通知回执和恢复抽查结果。
