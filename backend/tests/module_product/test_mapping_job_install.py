"""任务安装先明确目标环境，不通过默认开发配置误连数据库。"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.plugin.module_product.scripts.install_mapping_daily_job import require_environment

SCRIPT = Path(__file__).parents[2] / "app/plugin/module_product/scripts/install_mapping_daily_job.py"


@pytest.mark.parametrize("environment", ["dev", "prod"])
def test_explicit_environment_is_accepted_without_mutation(environment):
    values = {"ENVIRONMENT": environment}
    assert require_environment(values) == environment
    assert values == {"ENVIRONMENT": environment}


@pytest.mark.parametrize("values", [{}, {"ENVIRONMENT": ""}, {"ENVIRONMENT": "production"}, {"ENVIRONMENT": "DEV"}])
def test_missing_or_invalid_environment_is_rejected(values):
    with pytest.raises(RuntimeError, match="显式设置 ENVIRONMENT"):
        require_environment(values)


def test_import_does_not_load_settings_or_guess_environment():
    environment = {key: value for key, value in os.environ.items() if key != "ENVIRONMENT"}
    code = """import os, runpy, sys
runpy.run_path(sys.argv[1], run_name='job_install_probe')
assert 'ENVIRONMENT' not in os.environ
assert 'app.config.setting' not in sys.modules
assert 'app.core.database' not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", code, str(SCRIPT)], env=environment, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


def test_direct_execution_without_environment_refuses_before_install():
    environment = {key: value for key, value in os.environ.items() if key != "ENVIRONMENT"}
    environment["PYTHONUTF8"] = "1"
    result = subprocess.run([sys.executable, str(SCRIPT)], env=environment, capture_output=True, timeout=10)
    assert result.returncode != 0
    assert "未执行任务安装" in result.stderr.decode("utf-8")
    assert b"Traceback" not in result.stderr
