# Collector 家目录清单

2026-12-08 通过隐藏 SSH 清点家目录顶层的 114 个可见条目。移动前核对 Docker 当前和已停止容器的绑定路径、Compose 元数据、系统及用户服务、定时任务和运行进程。整理期间没有重启容器或服务。

## 原地保留

| 家目录下的路径 | 实际用途 |
| --- | --- |
| selection-collector/releases/20261124-office-validation | 运行中选品 Collector 所挂载的源码、私有转发目录，以及采集备份服务工作目录。 |
| collector-production-https | 运行中的 HTTPS 代理配置和证书挂载。 |
| collector-browser-login | 商品执行器及浏览器正在挂载的配置，也有历史容器的状态引用。 |
| collector-browser-chinese | 运行中浏览器挂载的持久状态。 |
| collector-product-jobs | 运行中商品执行器挂载的客户端配置。 |
| collector-browser-ab-*、collector-browser-stable-fresh | 已停止的浏览器对照容器仍引用其中状态。 |
| collector-assistance29 | 复核仍检测到引用，保留原路。 |
| 系统隐藏目录 | 保留原路径。 |

## 下次部署时归并浏览器目录

业务方确认在 Collector 浏览器下次重新部署时归并目录。计划将运行用的浏览器配置和状态迁入现有的 ~/selection-collector/browser/，把已退役的浏览器对照目录归入 ~/collector-archive/。

- 切换前核对所有引用，包括商品执行器对浏览器共享配置的挂载，以及已停止容器和旧版本回滚的引用。备份原配置、持久状态和可恢复的挂载配置。
- 在同一次部署中更新受影响的挂载。共享配置只有在各使用方都已切换后才迁出原路径。
- 验证浏览器登录入口、已保存会话和商品执行器读取配置正常。保留可回滚的旧路径，验收通过并确认无剩余引用后，再将退役目录归档。此次只登记待办。

## 已归整和可清理候选

家目录下的 collector-archive 权限为 0700。首轮移动 67 项。复核补移 17 个 amazonbuildpart 和 amazonfinalpart 上传分片，本轮再归整 17 项，涵盖旧回滚包、测试目录和退役归档，累计移动 101 项，无删除。move-ledger-20261208.jsonl 逐项记录原位置与新位置。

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
