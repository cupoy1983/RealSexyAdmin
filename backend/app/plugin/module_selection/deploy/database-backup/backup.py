"""Stream an encrypted MariaDB dump to a fixed Collector archive receiver."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

CHINA = timezone(timedelta(hours=8))
STAMP = "%Y%m%dT%H%M%S"
ARCHIVE = re.compile(r"(?P<stamp>[0-9]{8}T[0-9]{6})-(?P<digest>[a-f0-9]{64})\.sql\.gz\.gpg")
BLOCK = 1024 * 1024


def digest_file(path):
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


def disk_directory(config):
    mount = Path(config["mount"]).resolve(strict=True)
    directory = Path(config["directory"]).resolve(strict=True)
    if directory == mount or not directory.is_relative_to(mount):
        raise ValueError("Archive directory is outside the dedicated mount")
    uuid = subprocess.check_output(
        ["findmnt", "--mountpoint", str(mount), "--noheadings", "--output", "UUID"], text=True,
    ).strip()
    if not uuid or uuid != config["uuid"] or mount.stat().st_dev == Path("/").stat().st_dev:
        raise ValueError("Expected backup disk is unavailable")
    if directory.stat().st_dev != mount.stat().st_dev or not os.access(directory, os.W_OK):
        raise ValueError("Archive directory is on another filesystem or unwritable")
    return directory


def retention(archives, today):
    """Keep one newest archive in each of the recent day, ISO week and month buckets."""
    recent_days = {today - timedelta(days=i) for i in range(7)}
    recent_weeks = {(d.isocalendar().year, d.isocalendar().week)
                    for d in (today - timedelta(weeks=i) for i in range(4))}
    month_number = today.year * 12 + today.month - 1
    recent_months = set(range(month_number - 2, month_number + 1))
    keep, seen = set(), set()
    for stamp, path in sorted(archives, reverse=True):
        day = stamp.date()
        week = (day.isocalendar().year, day.isocalendar().week)
        month = day.year * 12 + day.month - 1
        buckets = {(group, value) for group, value, permitted in (
            ("day", day, recent_days), ("week", week, recent_weeks), ("month", month, recent_months),
        ) if value in permitted}
        if not keep or buckets - seen:
            keep.add(path)
            seen.update(buckets)
    return keep


def receive(config, return_archive=False):
    import fcntl

    # Keep an open directory descriptor so a lost mount cannot redirect the write to the OS disk.
    directory = disk_directory(config)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        device = os.fstat(descriptor).st_dev
        if device == Path("/").stat().st_dev or device != directory.stat().st_dev:
            raise ValueError("Backup disk changed while opening archive directory")
        anchored = Path("/proc/self/fd") / str(descriptor)
        with os.fdopen(os.open(anchored / ".archive.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            target = store_archive(config, anchored)
            sys.stdout.buffer.write(f"verified {target.name}\n".encode("ascii"))
            if return_archive:
                with target.open("rb") as saved:
                    shutil.copyfileobj(saved, sys.stdout.buffer, BLOCK)
    finally:
        os.close(descriptor)


def store_archive(config, directory):
    header = sys.stdin.buffer.readline(512)
    if not header.endswith(b"\n"):
        raise ValueError("Invalid archive header")
    name = header.decode("ascii").strip()
    match = ARCHIVE.fullmatch(name)
    now = datetime.now(CHINA)
    if not match or datetime.strptime(match["stamp"], STAMP).date() not in {now.date(), now.date() - timedelta(days=1)}:
        raise ValueError("Invalid archive name or delivery date")
    limit = int(config["maximum_bytes"])
    size = 0
    checksum = hashlib.sha256()
    upload = NamedTemporaryFile(dir=directory, prefix=".upload-", delete=False)
    temporary = Path(upload.name)
    try:
        with upload:
            while chunk := sys.stdin.buffer.read(BLOCK):
                size += len(chunk)
                if size > limit:
                    raise ValueError("Archive exceeds configured limit")
                checksum.update(chunk)
                upload.write(chunk)
            if not size or checksum.hexdigest() != match["digest"]:
                raise ValueError("Archive checksum mismatch")
            upload.flush()
            os.fsync(upload.fileno())
        target = directory / name
        if target.exists() or target.is_symlink():
            if target.is_symlink() or not target.is_file() or digest_file(target) != match["digest"]:
                raise ValueError("Stored archive conflicts with current delivery")
        else:
            # An existing archive is never replaced.
            os.link(temporary, target)
            fsync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)
    if config.get("prune") is True:
        archives = []
        for path in directory.iterdir():
            item = ARCHIVE.fullmatch(path.name)
            if item and path.is_file() and not path.is_symlink():
                archives.append((datetime.strptime(item["stamp"], STAMP), path))
        keep = retention(archives, now.date())
        for _, path in archives:
            if path not in keep:
                path.unlink()
        fsync_directory(directory)
    return target


def fsync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def send(config, restore_copy=None):
    recipient = config["recipient"]
    if not re.fullmatch(r"[A-Fa-f0-9]{40,64}", recipient):
        raise ValueError("Expected pinned OpenPGP recipient fingerprint")
    with NamedTemporaryFile(dir=config["staging_directory"], prefix=".encrypted-") as encrypted:
        # No SQL or compressed plaintext is written to a file.
        with ExitStack() as processes:
            dump = processes.enter_context(subprocess.Popen(config["dump_command"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
            compressed = processes.enter_context(subprocess.Popen(
                ["gzip", "-c"], stdin=dump.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ))
            dump.stdout.close()
            try:
                result = subprocess.run(
                    ["gpg", "--homedir", config["gnupg_home"], "--batch", "--no-tty", "--trust-model", "always",
                     "--recipient", recipient, "--encrypt"],
                    stdin=compressed.stdout, stdout=encrypted, stderr=subprocess.DEVNULL, check=False,
                )
            finally:
                compressed.stdout.close()
            if compressed.wait() or dump.wait() or result.returncode:
                raise RuntimeError("Dump, compression or encryption failed")
        encrypted.flush()
        name = f"{datetime.now(CHINA).strftime(STAMP)}-{digest_file(Path(encrypted.name))}.sql.gz.gpg"
        host = config["ssh_target"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+@[A-Za-z0-9][A-Za-z0-9.-]*", host):
            raise ValueError("Invalid fixed backup SSH target")
        command = [
            "ssh", "-F", "/dev/null", "-T", "-i", config["ssh_identity"], "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={config['ssh_known_hosts']}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2", host,
            "armbian-db-backup-v1-restore-test" if restore_copy else "armbian-db-backup-v1",
        ]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as ssh:
            ssh.stdin.write(name.encode("ascii") + b"\n")
            encrypted.seek(0)
            shutil.copyfileobj(encrypted, ssh.stdin, BLOCK)
            ssh.stdin.close()
            receipt = ssh.stdout.readline(512).decode("ascii").strip()
            if receipt == f"verified {name}" and restore_copy:
                with restore_copy.open("xb") as received:
                    shutil.copyfileobj(ssh.stdout, received, BLOCK)
                if digest_file(restore_copy) != ARCHIVE.fullmatch(name)["digest"]:
                    restore_copy.unlink()
                    raise RuntimeError("Returned copy failed digest verification")
            if ssh.wait() or receipt != f"verified {name}":
                raise RuntimeError("Collector did not verify the archive")
        print(f"Database backup verified: {name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("receive", "send"))
    parser.add_argument("config", type=Path)
    parser.add_argument("--restore-copy", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        if args.action == "send":
            send(config, args.restore_copy)
        else:
            command = os.environ.get("SSH_ORIGINAL_COMMAND")
            validation = command == "armbian-db-backup-v1-restore-test" and config.get("allow_restore_test") is True and not config.get("prune")
            if command != "armbian-db-backup-v1" and not validation:
                raise ValueError("Fixed SSH command required")
            receive(config, return_archive=validation)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Database backup {args.action} failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
