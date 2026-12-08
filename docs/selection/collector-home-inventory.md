# Collector 家目录清单

2026-12-08 通过隐藏 SSH 清点家目录顶层的 114 个可见条目。移动前核对 Docker 当前和已停止容器的绑定路径、Compose 元数据、系统及用户服务、定时任务和运行进程。整理期间没有重启容器或服务。

## 原地保留

| 家目录下的路径 | 实际用途 |
| --- | --- |
| selection-collector/releases/20261124-office-validation | 运行中选品 Collector 所挂载的源码、私有转发目录，以及采集备份服务工作目录。 |
| collector-production-https | 运行中的 HTTPS 代理配置和证书挂载。 |
| selection-collector/browser/config | 商品执行器及浏览器共享配置，旧目录已归档。 |
| selection-collector/browser/state | 运行中浏览器挂载的持久状态，旧目录已归档。 |
| collector-product-jobs | 运行中商品执行器挂载的客户端配置。 |
| collector-browser-ab-*、collector-browser-stable-fresh | 已停止的浏览器对照容器仍引用其中状态。 |
| collector-assistance29 | 复核仍检测到引用，保留原路。 |
| 系统隐藏目录 | 保留原路径。 |

## 浏览器目录归并

2026-12-08 生产部署已将浏览器运行配置和状态迁入 ~/selection-collector/browser/。两套旧目录归入 ~/collector-archive/browser-before-selection-0cc52735/。

- 切换前核对所有引用，包括商品执行器对浏览器共享配置的挂载，以及已停止容器和旧版本回滚的引用。备份原配置、持久状态和可恢复的挂载配置。
- 在同一次部署中更新受影响的挂载。共享配置只有在各使用方都已切换后才迁出原路径。
- 验证浏览器登录入口、已保存会话和商品执行器读取配置正常。保留可回滚的旧路径，验收通过并确认无剩余引用后，再将退役目录归档。本次已执行目录切换和服务核验。

## 已归整和可清理候选

家目录下的 collector-archive 权限为 0700。首轮移动 67 项。复核补移 17 个 amazonbuildpart 和 amazonfinalpart 上传分片，本轮再归整 17 项，涵盖旧回滚包、测试目录和退役归档，其后归档两套旧浏览器路径，累计移动 103 项，无删除。move-ledger-20261208.jsonl 逐项记录原位置与新位置。

| 位置 | 数量与处置 |
| --- | --- |
| collector-archive/transfer-fragments | 73 个已结束上传的分片。已无运行引用，是优先清理候选。 |
| collector-archive/old-logs | 1 份旧浏览器安装日志。已无运行引用，可按日志留存需要清理。 |
| collector-archive/test-builds | 9 个测试构建或只读对照目录，无运行引用。 |
| collector-archive/rollback-releases | 13 份历史发布、恢复和回滚材料。跟踪发布目录及其 JSON 指针一起归档。 |
| collector-archive/retired-data | 1 份旧采集环境退役数据包。 |
| collector-archive/installers | 4 份安装包和源码传输包，含约 513 MiB 的旧采集镜像包。留作离线重装材料，版本退役后可再清理。 |

历史回滚材料中的路径可能是绝对路径。使用旧脚本回滚前，按照移动清单先把对应目录和指针文件恢复到原路径。

数据库收件配置集中在 ~/.local/state/armbian-db-backup-receive，数据库加密归档集中在 /data/armbian-db-backup。原采集归档路径 /data/selection-collector-backup 独立保留。
