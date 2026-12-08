"""不可变异常现场独立备份；不改变业务批次归档格式。"""

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path

ALLOWED = {"metadata.json", "reason.md", "page.html", "page.png"}
MAX_BYTES = 12 * 1024 * 1024
CASE_PATH = re.compile(r"task-\d+/run-\d+/\d{8}T\d{6}-[a-f0-9]{12}")


def verify_case(directory: Path):
    manifest_path = directory / "manifest.json"
    if directory.is_symlink() or manifest_path.is_symlink():
        raise ValueError("异常现场不允许符号链接")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("format_version") != 1 or not isinstance(manifest.get("files"), list):
        raise ValueError("异常现场清单格式无效")
    files, total = set(), 0
    for entry in manifest["files"]:
        name = entry.get("path")
        if name not in ALLOWED or name in files:
            raise ValueError("异常现场文件路径无效")
        files.add(name)
        path = directory / name
        size = entry.get("size")
        digest = entry.get("sha256")
        if path.is_symlink() or not path.is_file() or type(size) is not int or not 0 <= size <= MAX_BYTES:
            raise ValueError("异常现场文件类型或大小无效")
        total += size
        if total > MAX_BYTES or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("异常现场总量或摘要无效")
        if path.stat().st_size != size or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("异常现场校验失败")
    if not {"metadata.json", "reason.md"} <= files or {p.name for p in directory.iterdir()} != files | {"manifest.json"}:
        raise ValueError("异常现场内容与清单不一致")
    return manifest


def restore_case(source: Path, destination: Path):
    verify_case(source)
    if destination.exists() or destination.is_symlink():
        raise ValueError("恢复目录必须不存在，避免覆盖已有现场")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="selection-diagnostic-", dir=destination.parent) as temporary:
        staging = Path(temporary) / "case"
        shutil.copytree(source, staging)
        verify_case(staging)
        staging.rename(destination)
    return destination


def sync_diagnostics(source: Path, destination: Path):
    if source.is_symlink() or destination.is_symlink():
        raise ValueError("诊断备份目录不允许符号链接")
    source, destination = source.resolve(), destination.resolve()
    if source == destination or source in destination.parents or destination in source.parents:
        raise ValueError("诊断备份源与目标必须分离")
    if not source.exists():
        return 0
    count = 0
    for manifest in sorted(source.glob("task-*/run-*/*/manifest.json")):
        directory = manifest.parent
        relative = directory.relative_to(source)
        if not CASE_PATH.fullmatch(relative.as_posix()) or any(part.is_symlink() for part in (directory, directory.parent, directory.parent.parent)):
            raise ValueError("诊断目录路径无效")
        verify_case(directory)
        target = destination / relative
        if any(part.is_symlink() for part in (target, target.parent, target.parent.parent)):
            raise ValueError("诊断目标不允许符号链接")
        if target.exists():
            verify_case(target)
            if (target / "manifest.json").read_bytes() != manifest.read_bytes():
                raise ValueError("同一异常现场的备份发生变化，禁止覆盖")
            continue
        restore_case(directory, target)
        count += 1
    return count


def main():
    parser = argparse.ArgumentParser(description="异常现场增量校验备份")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    print(f"异常现场备份并校验完成：新增 {sync_diagnostics(args.source, args.destination)} 份", flush=True)


if __name__ == "__main__":
    main()
