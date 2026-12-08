"""采集批次的校验归档与恢复。"""

import argparse
import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024


def _read_manifest(archive: tarfile.TarFile) -> dict:
    members = archive.getmembers()
    names = [member.name for member in members]
    if len(names) != len(set(names)) or "manifest.json" not in names:
        raise ValueError("备份清单缺失或存在重复文件")
    if any(not member.isfile() or member.size > MAX_FILE_BYTES for member in members):
        raise ValueError("备份含链接、特殊文件或超大文件")
    if sum(member.size for member in members) > MAX_ARCHIVE_BYTES:
        raise ValueError("备份展开体积超过上限")
    manifest = json.load(archive.extractfile("manifest.json"))
    if not isinstance(manifest, dict) or manifest.get("format_version") != 1 or not isinstance(manifest.get("files"), list):
        raise ValueError("备份清单格式不支持")
    expected = {"manifest.json"}
    for entry in manifest["files"]:
        if not isinstance(entry, dict):
            raise ValueError("备份清单条目无效")
        name = entry.get("path", "")
        if not isinstance(name, str) or not re.fullmatch(r"batches/[A-Za-z0-9_-]+\.json", name) or name in expected:
            raise ValueError("备份路径无效或重复")
        digest = entry.get("sha256", "")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("备份校验码无效")
        if type(entry.get("size")) is not int or entry["size"] < 0:
            raise ValueError("备份文件大小无效")
        expected.add(name)
    if set(names) != expected:
        raise ValueError("备份内容与清单不一致")
    return manifest


def _verified_files(archive: tarfile.TarFile, manifest: dict):
    for entry in manifest["files"]:
        content = archive.extractfile(entry["path"]).read(MAX_FILE_BYTES + 1)
        if len(content) != entry["size"] or hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError("备份文件校验失败")
        json.loads(content)
        yield entry["path"], content


def verify_backup(path: Path) -> dict:
    with tarfile.open(path, "r:gz") as archive:
        manifest = _read_manifest(archive)
        for _ in _verified_files(archive, manifest):
            pass
        return manifest


def create_backup(source: Path, destination: Path) -> Path:
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if source == destination or source in destination.parents:
        raise ValueError("备份目录须位于采集目录之外")
    files = sorted(source.glob("*.json"))
    if not files:
        raise ValueError("没有可备份的完整批次")
    destination.mkdir(parents=True, exist_ok=True)
    final = destination / f"selection-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex}.tar.gz"
    temporary = final.with_suffix(".tmp")
    manifest = {"format_version": 1, "created_at": datetime.now(UTC).isoformat(), "files": []}
    total = 0
    try:
        with tarfile.open(temporary, "w:gz") as archive:
            for path in files:
                if path.is_symlink() or not re.fullmatch(r"[A-Za-z0-9_-]+\.json", path.name):
                    raise ValueError("采集批次文件名或类型不支持")
                with path.open("rb") as handle:
                    content = handle.read(MAX_FILE_BYTES + 1)
                total += len(content)
                if len(content) > MAX_FILE_BYTES or total > MAX_ARCHIVE_BYTES:
                    raise ValueError("批次备份体积超过上限，请分批归档")
                json.loads(content)
                name = f"batches/{path.name}"
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
                manifest["files"].append({"path": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})
            content = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
            info = tarfile.TarInfo("manifest.json")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        verify_backup(temporary)
        os.replace(temporary, final)
    finally:
        temporary.unlink(missing_ok=True)
    return final


def restore_backup(path: Path, destination: Path) -> int:
    destination = destination.resolve()
    if destination.exists():
        raise ValueError("恢复目录必须尚未存在，以保护已有数据")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="selection-restore-", dir=destination.parent) as temporary:
        staging = Path(temporary) / "batches"
        staging.mkdir()
        with tarfile.open(path, "r:gz") as archive:
            manifest = _read_manifest(archive)
            for name, content in _verified_files(archive, manifest):
                (staging / Path(name).name).write_bytes(content)
        staging.rename(destination)
    return len(manifest["files"])


def main() -> None:
    parser = argparse.ArgumentParser(description="采集批次备份、校验与恢复")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--source", type=Path, default=Path("static/upload/selection"))
    create.add_argument("--destination", type=Path, required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("archive", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "create":
        print(create_backup(args.source, args.destination))
    elif args.command == "verify":
        print(f"校验通过，批次 {len(verify_backup(args.archive)['files'])}")
    else:
        print(f"恢复完成，批次 {restore_backup(args.archive, args.destination)}")


if __name__ == "__main__":
    main()
