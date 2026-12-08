"""Business bridge validation stays outside the standalone crawler test suite."""
import pytest
from app.plugin.module_selection.platform_session.schema import SessionScope


def test_chinese_account_name():
    assert SessionScope(collector_id='office', platform='1688', account='采购账号-1688').account == '采购账号-1688'


@pytest.mark.parametrize('name', ['../采购', '采购/账号', '采购\\账号', '采购.账号', '采购 账号', '采购\n', '采' * 49])
def test_unsafe_account_name(name):
    with pytest.raises(ValueError):
        SessionScope(collector_id='office', platform='1688', account=name)
