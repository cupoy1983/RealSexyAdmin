"""Send a database-backup failure through the existing DingTalk group integration."""

import asyncio
import json
import sys
from pathlib import Path

from app.plugin.module_selection.research.assistance_notification import send_group_notice


async def main() -> None:
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    await send_group_notice(
        None, config,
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
