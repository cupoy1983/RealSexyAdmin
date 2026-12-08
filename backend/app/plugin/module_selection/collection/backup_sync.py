"""将新增完整批次归档到已挂载的备份存储；不包含私有执行队列或凭据。"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from .backup import MAX_FILE_BYTES, create_backup
from .spool import single_instance


def sync_backups(source: Path, destination: Path, state_dir: Path) -> int:
    source, destination = source.resolve(), destination.resolve()
    if source == destination or source in destination.parents:
        raise ValueError("备份目的地必须位于批次目录之外")
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_file = state_dir / "backup-state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    count = 0
    for batch in sorted(source.glob("*.json")):
        if batch.is_symlink() or not re.fullmatch(r"[A-Za-z0-9_-]+\.json", batch.name) or batch.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("批次类型、名称或大小无效")
        content = batch.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        previous = state.get(batch.name)
        if previous:
            if previous["sha256"] != digest:
                raise ValueError("已备份的不可变批次发生变化，请人工核对")
            if (destination / previous["archive"]).is_file():
                continue
        # 每个归档只含一个批次，避免累计结果超过归档总量限制；崩溃最多留下重复归档。
        with tempfile.TemporaryDirectory(prefix="selection-backup-") as staging:
            (Path(staging) / batch.name).write_bytes(content)
            archive = create_backup(Path(staging), destination)
        state[batch.name] = {"sha256": digest, "archive": archive.name}
        temporary = state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        os.replace(temporary, state_file)
        count += 1
    return count


async def run(args):
    with single_instance(args.state_dir):
        while True:
            try:
                count = await asyncio.to_thread(sync_backups, args.source, args.destination, args.state_dir)
                print(f"批次备份完成并通过清单校验：新增 {count} 个归档", flush=True)
            except (OSError, ValueError, shutil.Error):
                print("批次备份失败，原批次保留；请检查备份挂载、权限及文件完整性", flush=True)
                if args.once:
                    return 1
            else:
                if args.once:
                    return 0
            await asyncio.sleep(args.interval)


def main():
    parser = argparse.ArgumentParser(description="完整采集批次增量归档至挂载存储")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=21600, choices=range(60, 604801), metavar="60..604800")
    parser.add_argument("--once", action="store_true")
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
