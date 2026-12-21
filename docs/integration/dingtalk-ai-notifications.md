# 钉钉 AI 通知群配置

订单中心系统故障与授权提醒、店小秘刊登模型切换、选品的人机验证和批次异常、数据库备份失败、Collector 机器凭据轮换失败，共用 OA 的钉钉环境配置。各业务分别决定触发条件和消息内容。

在本机 `backend/env/.env.dev` 或生产 `backend/env/.env.prod` 中，保留已有的 `DINGTALK_APP_KEY` 和 `DINGTALK_APP_SECRET`，在同一处增加「AI 通知群」的会话 ID。

```dotenv
DINGTALK_AI_NOTIFICATION_CONVERSATION_ID='<现有 AI 通知群的 openConversationId>'
```

OA 后端和选品后台使用同一份 OA 环境文件。备份和轮换的独立服务也从这份文件加载应用凭据和群 ID。服务与 OA 分开安装时，可用 systemd 的 `EnvironmentFile` 加载同一个宿主机文件，并在各自的环境文件里保留业务专用设置。沿用现有私有环境文件的权限管理，凭据值留在部署环境。

修改群 ID 或应用凭据后，重启常驻后端。独立通知服务下一次启动时读取新环境。选品和刊登在群 ID 未设置时跳过通知。凭据轮换和数据库备份失败告警的独立命令需要有效配置才能执行。

## 从旧配置迁移

1. 核对旧选品或备份私有 JSON 中的 `open_conversation_id` 指向「AI 通知群」，将该值写入 OA 环境文件，并确认现有钉钉应用可以向该群发送消息。
2. 备份失败通知命令使用本次版本的服务模板，从同一环境加载，不再传旧 JSON 参数。上线前检查四类通知运行身份都能读到相同的群 ID。
3. 新版验收通过后，从这些业务的启动配置中移除旧的 `OPENAI_FALLBACK_DINGTALK_CONVERSATION_ID` 和旧私有 JSON 引用。
