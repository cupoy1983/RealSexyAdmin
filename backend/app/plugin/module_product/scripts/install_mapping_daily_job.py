"""幂等安装 1688 映射日更任务；默认北京时间每日 03:00。"""
import asyncio
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[4]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

JOB_CODE = "product_1688_mapping_daily"
JOB_CRON = "0 0 3 * * ?"
JOB_FUNC = '''def handler(**kwargs):
    from app.plugin.module_product.mapping.jobs import run_daily_sync
    return run_daily_sync()
'''


def require_environment(environ=None):
    """安装必须显式指定目标环境，且在加载 Settings 前完成校验。"""
    value = (os.environ if environ is None else environ).get("ENVIRONMENT")
    if value not in {"dev", "prod"}:
        raise RuntimeError("请显式设置 ENVIRONMENT=dev 或 ENVIRONMENT=prod，未执行任务安装")
    return value


async def install():
    require_environment()
    from sqlalchemy import select

    from app.config.setting import settings
    from app.core.database import async_db_session
    from app.modules.task.cronjob.node.model import NodeModel

    if not settings.SCHEDULER_ALLOW_CODE_EXEC:
        raise RuntimeError("当前系统禁止代码块任务，请按部署约定配置任务执行能力；未修改安全配置")
    async with async_db_session() as db, db.begin():
        node = await db.scalar(select(NodeModel).where(NodeModel.code == JOB_CODE))
        if node is None:
            node = NodeModel(code=JOB_CODE, name="1688 映射每日同步", trigger="cron", trigger_args=JOB_CRON,
                             func=JOB_FUNC, jobstore="default", executor="threadpool", coalesce=True,
                             max_instances=1, status=0, description="北京时间每日 03:00 同步完整映射，失败保留旧副本；采集只读本地")
            db.add(node)
        elif node.is_deleted:
            raise RuntimeError("同编码任务已删除，请在任务管理中明确恢复，未静默启用")
        else:
            node.func = JOB_FUNC
        await db.flush()
        result = {"id": node.id, "code": node.code, "cron": node.trigger_args, "status": node.status}
    return result


async def main():
    require_environment()
    from app.core.base_model import MappedBase
    from app.core.database import async_engine
    from app.utils.import_util import ImportUtil

    ImportUtil.find_models(MappedBase)
    try:
        print(await install())
    finally:
        await async_engine.dispose()


if __name__ == "__main__":
    try:
        require_environment()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    asyncio.run(main())
