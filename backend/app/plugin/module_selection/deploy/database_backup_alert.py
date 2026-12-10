"""Send a database-backup failure through the existing DingTalk group integration."""

import asyncio
import sys

from app.plugin.infra.integration.dingtalk_ai_notifications import load_ai_notification_config, send_ai_group_notice


async def main() -> None:
    await send_ai_group_notice(
        None, load_ai_notification_config(required=True),
        "Armbian 数据库备份失败。本次备份没有完成加密归档或校验，请检查数据库备份服务日志和 Collector 外接盘。"
        "已校验的历史备份在归档目录中。",
    )
    print("Database backup failure notice accepted by DingTalk")


if __name__ == "__main__":
    try:
        asyncio.run(asyncio.wait_for(main(), 30))
    except Exception as error:
        print(f"Database backup failure notice rejected ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
