"""交互式启动采集端，不持久保存登录凭据。"""

import argparse
import asyncio
import contextlib
import getpass
import os
import sys
import warnings
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx

from . import worker
from .browser import find_edge
from .credentials import CollectorClient, read_credentials

BACKEND_DIR = Path(__file__).resolve().parents[4]
DEFAULT_DATA_DIR = BACKEND_DIR.parent / ".agent" / "selection-collector"
DEFAULT_API_URL = "http://127.0.0.1:8002/api/v1"


class Tee:
    def __init__(self, terminal, log):
        self.terminal, self.log = terminal, log

    def write(self, text):
        self.terminal.write(text)
        self.log.write(text)
        self.flush()
        return len(text)

    def flush(self):
        self.terminal.flush()
        self.log.flush()


async def check_connection(root: str, token: str):
    file = os.environ.get("SELECTION_CREDENTIALS_FILE")
    client = CollectorClient(root, token, Path(file)) if file else httpx.AsyncClient(
        base_url=root + "/selection/research-task/", headers={"Authorization": f"Bearer {token}"},
        timeout=15, follow_redirects=False,
    )
    async with client:
        response = await client.get("list", params={"page_no": 1, "page_size": 1})
        response.raise_for_status()
        if response.json().get("code") != 0:
            raise RuntimeError("后台未接受连接，请检查账号权限和登录状态")


async def launch(args, root: str, token: str) -> int:
    root = worker.validate_api_root(root)
    browser = Path(args.browser or find_edge())
    if not browser.is_file():
        raise ValueError("找不到浏览器程序，请检查安装或 --browser 参数")
    if not token.strip() and not os.environ.get("SELECTION_CREDENTIALS_FILE"):
        raise ValueError("访问令牌不能为空")
    await check_connection(root, token)
    print("后台连接和选品访问权限检查通过。")
    if args.check:
        print("仅检查连接，本次未领取任务或打开浏览器。")
        return 0
    args.browser = str(browser)
    args.output_dir = str(Path(args.output_dir).expanduser().resolve())
    logs_dir = Path(args.logs_dir).expanduser().resolve()
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"collector-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:8]}.log"
    print(f"本地批次 JSON：{args.output_dir}")
    print(f"本次运行日志：{log_path}")
    print("任务与执行结果回传后台数据库，可在前台查看；JSON 先在采集端落盘。")
    print("模式：执行至多一个任务" if args.once else "模式：持续等待任务，按 Ctrl+C 停止")
    keys = {"SELECTION_API_URL": root, "SELECTION_ACCESS_TOKEN": token}
    previous = {key: os.environ.get(key) for key in keys}
    try:
        os.environ.update(keys)
        with log_path.open("x", encoding="utf-8") as log, contextlib.redirect_stdout(Tee(sys.stdout, log)):
            print(f"开始时间：{datetime.now().isoformat(timespec='seconds')}")
            code = await worker.run(args)
            print("本次执行结束，请到前台查看批次状态。")
            return code
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def parser():
    result = argparse.ArgumentParser(description="选品采集端交互式启动")
    result.add_argument("--api-url")
    result.add_argument("--browser")
    result.add_argument("--output-dir", default=str(DEFAULT_DATA_DIR / "batches"))
    result.add_argument("--logs-dir", default=str(DEFAULT_DATA_DIR / "logs"))
    result.add_argument("--state-dir", default=str(DEFAULT_DATA_DIR / "private"))
    result.add_argument("--poll-seconds", type=int, default=10, choices=range(5, 301), metavar="5..300")
    result.add_argument("--check", action="store_true", help="仅检查连接和浏览器，不领取任务")
    mode = result.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--continuous", action="store_true")
    return result


def main() -> int:
    args = parser().parse_args()
    try:
        print("选品采集端启动")
        default_url = os.environ.get("SELECTION_API_URL") or DEFAULT_API_URL
        root = args.api_url or input(f"后台 API 地址，回车使用 {default_url}：").strip() or default_url
        root = worker.validate_api_root(root)
        if not args.once and not args.continuous and not args.check:
            choice = input("1＝只执行一个任务（默认），2＝持续等待新任务：").strip() or "1"
            if choice not in {"1", "2"}:
                raise ValueError("请选择 1 或 2")
            args.once = choice == "1"
        credentials_file = os.environ.get("SELECTION_CREDENTIALS_FILE")
        if not os.environ.get("SELECTION_ACCESS_TOKEN") and not credentials_file:
            print("登录前台后，F12 → 应用 → 本地存储或会话存储，复制 access_token。")
            print("在下面隐藏输入令牌，仅用于本次进程，不写入配置文件或日志。")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = (read_credentials(Path(credentials_file), root)["access_token"] if credentials_file else
                     os.environ.get("SELECTION_ACCESS_TOKEN") or getpass.getpass("访问令牌："))
        token = token.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return asyncio.run(launch(args, root, token))
    except KeyboardInterrupt:
        print("采集端已停止，已保存的本地批次继续保留。")
        return 130
    except (EOFError, ValueError, OSError, RuntimeError, httpx.HTTPError, getpass.GetPassWarning) as error:
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            message = {401: "登录令牌已失效，请重新登录后复制新的 access_token",
                       403: "该账号没有选品访问权限",
                       404: "后台 API 地址不正确，请包含 /api/v1"}.get(status, f"后台返回 HTTP {status}")
        elif isinstance(error, httpx.HTTPError):
            message = "无法连接后台，请确认管理后台已启动且地址可访问"
        elif isinstance(error, EOFError):
            message = "未取得输入，请在交互式窗口运行启动脚本"
        elif isinstance(error, getpass.GetPassWarning):
            message = "当前窗口无法隐藏输入，请双击启动脚本，在独立命令行窗口中输入令牌"
        else:
            message = str(error)
        print(f"启动或执行失败：{message}。已有本地批次继续保留。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
