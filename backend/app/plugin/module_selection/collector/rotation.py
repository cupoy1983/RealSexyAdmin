"""Independent deployment-side rotation for one Collector with managed private files."""

import argparse
import asyncio
import hashlib
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from redis.asyncio import Redis

from app.config.setting import settings
from app.core.database import async_db_session, async_engine
from app.core.logger import logger
from app.plugin.module_selection.collection.credentials import read_credentials, write_credentials
from app.plugin.module_selection.collection.spool import single_instance
from app.plugin.module_selection.research.assistance_notification import send_group_notice
from app.plugin.module_selection.research.model import ResearchRunModel

from .rotation_evidence import result_key
from .rotation_ssh import SshCredentialFile


def deadline(record: dict) -> datetime:
    value = datetime.fromisoformat(record["expires_at"])
    if value.tzinfo is None:
        raise ValueError("Rotation requires a timezone-aware expiration")
    return value


def read_private_json(path: Path) -> dict:
    if path.is_symlink() or path.stat().st_size > 65536:
        raise ValueError("Invalid private configuration file")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Invalid private configuration")
    return value


class Rotation:
    def __init__(self, registry: Path, credentials: Path, worker_id: str, remote: SshCredentialFile | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", worker_id) or registry.resolve() == credentials.resolve():
            raise ValueError("Invalid rotation target")
        self.registry, self.credentials, self.worker_id = registry, credentials, worker_id
        self.remote = remote
        private = registry if remote else credentials
        self.journal = private.with_name(f".{worker_id}.rotation.private.json")
        self.lock = registry.with_name(f".{registry.name}.rotation-lock")

    def registry_records(self) -> tuple[dict, list[dict]]:
        data = read_private_json(self.registry)
        records = data["workers"]
        if not isinstance(records, list) or len(records) > 100:
            raise ValueError("Invalid machine registry")
        return data, records

    def current_credentials(self) -> dict:
        if self.remote:
            return self.remote.read()
        raw = read_private_json(self.credentials)
        result = read_credentials(self.credentials, raw["api_url"])
        if result.get("auth_type") != "machine":
            raise ValueError("Only machine credentials may be rotated")
        return result

    def replace_credentials(self, previous: dict, value: dict) -> None:
        if self.remote:
            self.remote.replace(previous, value)
        else:
            if self.current_credentials() != previous:
                raise RuntimeError("Collector credentials changed before replacement")
            write_credentials(self.credentials, value)

    def start_candidate(self, now: datetime, valid_days: int, wait_seconds: int) -> dict:
        data, records = self.registry_records()
        matches = [record for record in records if record["id"] == self.worker_id]
        if len(matches) != 1 or len(records) >= 100:
            raise ValueError("Expected one current credential for the selected worker and space for overlap")
        old = matches[0]
        current = self.current_credentials()
        digest = hashlib.sha256(current["api_key"].encode()).hexdigest()
        if old["enabled"] is not True or old.get("rotation_id") or not secrets.compare_digest(old["token_sha256"], digest):
            raise ValueError("Collector credential does not match the enabled server record")
        if deadline(old) <= now + timedelta(seconds=wait_seconds + 30):
            raise ValueError("Too little time remaining to rotate safely")
        rotation_id = uuid4().hex
        key = "selw_" + secrets.token_urlsafe(32)
        candidate = {**old, "rotation_id": rotation_id,
                     "expires_at": (now + timedelta(seconds=wait_seconds + 60)).isoformat(),
                     "token_sha256": hashlib.sha256(key.encode()).hexdigest()}
        committed = {**old, "expires_at": (now + timedelta(days=valid_days)).isoformat(),
                     "token_sha256": candidate["token_sha256"]}
        journal = {"old": old, "candidate": candidate, "committed": committed, "previous_file": current,
                   "candidate_file": {**current, "api_key": key}}
        write_credentials(self.journal, journal)
        write_credentials(self.registry, {**data, "workers": [*records, candidate]})
        self.replace_credentials(current, journal["candidate_file"])
        return journal

    def recover_interrupted(self) -> str:
        if not self.journal.exists():
            return "none"
        journal = read_private_json(self.journal)
        old, candidate = journal["old"], journal["candidate"]
        committed = journal["committed"]
        data, records = self.registry_records()
        current = self.current_credentials()
        selected = [item for item in records if item["id"] == self.worker_id]
        if selected == [committed] and current == journal["candidate_file"]:
            # Interruption after commit, before journal cleanup.
            self.journal.unlink()
            return "rotated"
        if any(item not in (old, candidate) for item in selected) or old not in selected:
            raise RuntimeError("Registry changed outside rotation; preserve journal for manual review")
        if current == journal["candidate_file"]:
            self.replace_credentials(journal["candidate_file"], journal["previous_file"])
        elif current != journal["previous_file"]:
            raise RuntimeError("Collector credentials changed outside rotation; preserve journal")
        if candidate in records:
            write_credentials(self.registry, {**data, "workers": [item for item in records if item != candidate]})
        self.journal.unlink()
        return "rolled_back"

    def commit(self, journal: dict) -> None:
        old, candidate = journal["old"], journal["candidate"]
        data, records = self.registry_records()
        if (
            [item for item in records if item["id"] == self.worker_id] != [old, candidate]
            or self.current_credentials() != journal["candidate_file"]
        ):
            raise RuntimeError("Credential files changed before commit")
        committed = journal["committed"]
        write_credentials(self.registry, {
            **data, "workers": [committed if item == candidate else item for item in records if item != old],
        })

    async def run(self, verify, alert, *, rotate_before_hours: int = 24, valid_days: int = 7, wait_seconds: int = 600) -> str:
        if not 1 <= wait_seconds <= 1800 or not 1 <= rotate_before_hours < valid_days * 24 or not 1 <= valid_days <= 30:
            raise ValueError("Invalid rotation schedule")
        with single_instance(self.lock):
            stage = "检查上次轮换"
            try:
                recovered = self.recover_interrupted()
                if recovered == "rolled_back":
                    await alert(stage, "上次轮换中断，已回退")
                    return recovered
                if recovered == "rotated":
                    return recovered
                stage = "核对有效期"
                _, records = self.registry_records()
                current = next(item for item in records if item["id"] == self.worker_id)
                now = datetime.now(UTC)
                if deadline(current) - now > timedelta(hours=rotate_before_hours):
                    return "not_due"
                stage = "安装新凭据"
                journal = self.start_candidate(now, valid_days, wait_seconds)
                stage = "核对新凭据领任务和完整回传"
                candidate = journal["candidate"]
                async with asyncio.timeout(wait_seconds):
                    verified = await verify(candidate["rotation_id"], candidate["user_id"])
                if not verified:
                    raise RuntimeError("Candidate did not complete a batch")
                stage = "撤销旧凭据"
                self.commit(journal)
            except (Exception, asyncio.CancelledError) as error:
                failure = type(error).__name__
                try:
                    if self.recover_interrupted() == "rotated" and not isinstance(error, asyncio.CancelledError):
                        return "rotated"
                except Exception:
                    failure += "；自动回退失败，请检查私有轮换记录"
                await alert(stage, failure)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return "failed"
            # Cleanup is separate from commit. If interrupted here the next run recognizes the committed state.
            self.journal.unlink()
            return "rotated"


async def wait_for_committed_result(redis, rotation_id: str, user_id: int) -> bool:
    while True:
        proof = await redis.get(result_key(rotation_id))
        if proof is not None and proof.isdigit():
            async with async_db_session() as db:
                run = await db.get(ResearchRunModel, int(proof))
                if run and run.created_id == user_id and run.status == "completed" and run.result_hash:
                    return True
        await asyncio.sleep(2)


async def notify_rotation_failure(redis, config_path, worker_id, stage, failure):
    logger.warning(f"Collector 凭据轮换异常：{worker_id}，{stage}，{failure}")
    try:
        await send_group_notice(
            redis, read_private_json(config_path),
            f"选品 Collector 凭据轮换失败。执行端 {worker_id}，阶段：{stage}。"
            f"旧凭据有效期保持原值，请检查轮换日志。{failure}",
        )
    except Exception as error:
        logger.warning(f"Collector 凭据轮换告警未发出：{type(error).__name__}")


async def run_cli(args) -> int:
    if not Path(args.registry).is_absolute() or not Path(args.credentials).is_absolute():
        raise ValueError("Rotation requires absolute paths")
    registry = Path(args.registry)
    remote = None
    if args.ssh_target:
        if not args.ssh_key or not args.ssh_known_hosts:
            raise ValueError("Collector SSH rotation requires a dedicated key and pinned host key")
        remote = SshCredentialFile(args.ssh_target, Path(args.ssh_key), Path(args.ssh_known_hosts), args.ssh_port)
    rotation = Rotation(registry, Path(args.credentials), args.worker_id, remote=remote)
    redis = Redis.from_url(settings.REDIS_URI)
    config_path = registry.with_name("assistance-dingtalk.private.json")

    async def verify(rotation_id, user_id):
        return await wait_for_committed_result(redis, rotation_id, user_id)

    async def alert(stage, failure):
        await notify_rotation_failure(redis, config_path, args.worker_id, stage, failure)

    try:
        if not config_path.is_file():
            raise ValueError("AI通知群未配置")
        outcome = await rotation.run(
            verify, alert, rotate_before_hours=args.rotate_before_hours,
            valid_days=args.valid_days, wait_seconds=args.wait_seconds,
        )
        print(outcome)
        return 0 if outcome in {"rotated", "not_due"} else 1
    finally:
        await redis.aclose()
        await async_engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="由独立部署进程轮换 Collector 机器凭据")
    parser.add_argument("--registry", required=True)
    parser.add_argument("--credentials", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--ssh-target")
    parser.add_argument("--ssh-key")
    parser.add_argument("--ssh-known-hosts")
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument("--rotate-before-hours", type=int, default=24)
    parser.add_argument("--valid-days", type=int, default=7)
    parser.add_argument("--wait-seconds", type=int, default=600)
    args = parser.parse_args()
    try:
        raise SystemExit(asyncio.run(run_cli(args)))
    except (OSError, ValueError, RuntimeError) as error:
        logger.error(f"Collector 凭据轮换未启动：{type(error).__name__}")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
