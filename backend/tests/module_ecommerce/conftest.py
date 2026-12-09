"""电商 cost 子模块 A 类测试 fixture。

靠全局 conftest 的 sqlite + 假 Redis；DB 测试用 `asyncio.run(scenario())` + `async_db_session()`，
**全程不 commit**，退出即回滚，互不污染。A 类库由 create_all 建表、无迁移种子，故字典用 _helpers.seed_cost_dict
插、自营归集 tag 由 ensure_self_tag 兜底。共享helpers在 _helpers.py（测试目录非包，不用相对导入）。
"""

import pytest

from app.core.base_schema import AuthSchema, CoreUserSchema


@pytest.fixture
def ec_auth() -> AuthSchema:
    """超管 auth：CRUDBase 的 Permission 对 is_superuser 直接放行，测试不受数据权限过滤干扰。"""
    return AuthSchema(user=CoreUserSchema(id=1, username="admin", is_superuser=True))