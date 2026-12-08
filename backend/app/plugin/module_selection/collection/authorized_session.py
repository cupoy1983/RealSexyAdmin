"""Read-only use of a platform session explicitly selected for collection."""
import os
import re
from pathlib import Path

from app.plugin.infra.crawler.auth_session import AuthSessionStore
from app.plugin.infra.crawler.login_service import DEVICE
from app.plugin.infra.crawler.session_health import SessionHealth

from .service import CollectionBlocked


class AuthorizedCollectionSession:
    def __init__(self, directory, name, health_directory):
        if not re.fullmatch(r'[a-zA-Z0-9_\u3400-\u4dbf\u4e00-\u9fff-]{1,48}', name):
            raise ValueError('Invalid Amazon collection session name')
        self.store = AuthSessionStore(Path(directory) / 'amazon' / (name + '.json'),
            scope=f'amazon:{name}:{DEVICE}', allowed_domains={'amazon.com', 'www.amazon.com'})
        self.health = SessionHealth(health_directory)

    def load(self):
        record = self.store.load_record(discard_expired=False)
        if not record:
            raise CollectionBlocked('login_required', '配置的 Amazon 授权缺失或过期，请在登录服务保存')
        state, metadata = record
        observation = self.health.read(self.store.scope, metadata['version'])
        if observation:
            reason = observation['reason']
            code = reason if reason in {'captcha', 'human_verification', 'access_denied', 'login_required'} else 'session_unverified'
            raise CollectionBlocked(code, '配置的 Amazon 会话需要在登录服务确认，采集已停止')
        return state

    def save(self, state):
        # Only the login service may verify and extend platform authorization.
        pass

    def discard(self):
        # A collection failure must never delete another service's authorization.
        pass


def configured_session():
    name = os.environ.get('SELECTION_AMAZON_SESSION_NAME', '').strip()
    if not name:
        return None
    return AuthorizedCollectionSession(
        os.environ.get('SELECTION_AUTH_DIR', '/data/platform-auth'), name,
        os.environ.get('COLLECTOR_SESSION_HEALTH_DIR', '/session-health'))
