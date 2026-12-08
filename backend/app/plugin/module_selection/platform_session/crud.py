from app.plugin.infra.crawler.session_broker import SessionBroker


class PlatformSessionCRUD(SessionBroker):
    """使用共享协调机制；保持业务控制器不直接操作 Redis 键。"""
