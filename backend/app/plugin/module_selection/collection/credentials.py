"""专用采集会话的私有凭据文件及受控刷新；不进入批次或备份。"""

import argparse
import asyncio
import getpass
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx


def read_credentials(path: Path, root: str) -> dict:
    if path.is_symlink():
        raise ValueError("凭据文件不接受符号链接")
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("auth_type") == "machine":
        key = value.get("api_key", "")
        if value.get("api_url") != root or not isinstance(key, str) or not key.startswith("selw_") or not 48 <= len(key) <= 256:
            raise ValueError("机器凭据不完整或不属于当前后台")
        return value
    if value.get("api_url") != root or not value.get("access_token") or not value.get("refresh_token"):
        raise ValueError("凭据文件不完整或不属于当前后台")
    if value.get("refresh_pending"):
        raise RuntimeError("上次凭据刷新结果不确定，请重新登录专用账号并更新凭据文件")
    return value


def write_credentials(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("凭据文件不接受符号链接")
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as handle:
            json.dump(value, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


class CollectorClient(httpx.AsyncClient):
    def __init__(self, root: str, access_token: str, credentials_file: Path | None = None, *, dev_socket: str | None = None, **kwargs):
        if dev_socket:
            from urllib.parse import urlsplit

            if urlsplit(root).hostname != "selection-dev-relay" or "transport" in kwargs:
                raise ValueError("开发套接字仅供选品专用隧道使用")
            kwargs["transport"] = httpx.AsyncHTTPTransport(uds=dev_socket)
            kwargs["trust_env"] = False
        self.root, self.credentials_file = root, credentials_file
        self.refresh_lock = asyncio.Lock()
        self.heartbeat_lock = asyncio.Lock()
        self.machine_mode = False
        if credentials_file:
            credentials = read_credentials(credentials_file, root)
            self.machine_mode = credentials.get("auth_type") == "machine"
            access_token = credentials["api_key"] if self.machine_mode else credentials["access_token"]
        endpoint = "/selection/collector/" if self.machine_mode else "/selection/research-task/"
        super().__init__(base_url=root + endpoint, headers={"Authorization": f"Bearer {access_token}"},
                         timeout=30, follow_redirects=False, **kwargs)

    async def authenticated_request(self, method, url, **kwargs):
        if self.machine_mode:
            credentials = read_credentials(self.credentials_file, self.root)
            headers = httpx.Headers(kwargs.pop("headers", None))
            headers["Authorization"] = "Bearer " + credentials["api_key"]
            return await super().request(method, url, headers=headers, **kwargs)
        sent_token = self.headers.get("Authorization")
        response = await super().request(method, url, **kwargs)
        if response.status_code != 401 or not self.credentials_file:
            return response
        async with self.refresh_lock:
            credentials = read_credentials(self.credentials_file, self.root)
            if "Bearer " + credentials["access_token"] == sent_token:
                # 刷新令牌会轮换。若网络／进程中断，禁止再次盲用旧令牌，以免触发重放撤销。
                write_credentials(self.credentials_file, {**credentials, "refresh_pending": True})
                refreshed = await super().post(self.root + "/selection/research-task/token/refresh",
                                               json={"refresh_token": credentials["refresh_token"]})
                if refreshed.status_code != 200:
                    raise RuntimeError("采集会话刷新失败，请重新登录专用账号更新凭据")
                body = refreshed.json()
                tokens = body.get("data") or {}
                if body.get("code") != 0 or not tokens.get("access_token") or not tokens.get("refresh_token"):
                    raise RuntimeError("采集会话刷新失败，请重新登录专用账号更新凭据")
                credentials = {"api_url": self.root, "access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"]}
                write_credentials(self.credentials_file, credentials)
            self.headers["Authorization"] = "Bearer " + credentials["access_token"]
        return await super().request(method, url, **kwargs)

    async def post(self, url, **kwargs):
        if str(url).endswith("/heartbeat"):
            async with self.heartbeat_lock:
                return await self.authenticated_request("POST", url, **kwargs)
        return await self.authenticated_request("POST", url, **kwargs)

    async def get(self, url, **kwargs):
        return await self.authenticated_request("GET", url, **kwargs)


def main():
    from .worker import validate_api_root

    parser = argparse.ArgumentParser(description="保存专用采集账号的登录会话，支持令牌轮换")
    parser.add_argument("--file", required=True, type=Path)
    args = parser.parse_args()
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        root = validate_api_root(
            input("后台 API 根地址：").strip(), dev_tunnel=os.environ.get("SELECTION_DEV_TUNNEL") == "1"
        )
        access = getpass.getpass("专用采集会话 access_token：").strip()
        refresh = getpass.getpass("同一会话 refresh_token：").strip()
    if not access or not refresh:
        raise ValueError("凭据不能为空")
    write_credentials(args.file, {"api_url": root, "access_token": access, "refresh_token": refresh})
    print("凭据已保存在指定私有文件，请勿与日常浏览器共用此会话。")


if __name__ == "__main__":
    main()
