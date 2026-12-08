import hashlib
import importlib.util
import io
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "app/plugin/module_selection/deploy/database-backup/backup.py"
SPEC = importlib.util.spec_from_file_location("selection_db_backup", SCRIPT)
backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup)


def test_retention_covers_recent_days_weeks_and_months_across_year_boundary():
    stamp = datetime(2026, 1, 3, 4, 30)
    archives = [(stamp - timedelta(days=offset), Path(str(offset))) for offset in range(140)]
    retained = backup.retention(archives, stamp.date())
    assert retained == {Path(str(offset)) for offset in (*range(7), 13, 20, 34)}


def test_receive_verifies_before_pruning_and_preserves_unrelated_files(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "fsync_directory", lambda directory: None)
    stamp = datetime.now(backup.CHINA).strftime(backup.STAMP)
    content = b"fixture encrypted bytes"
    digest = hashlib.sha256(content).hexdigest()
    name = f"{stamp}-{digest}.sql.gz.gpg"
    target = tmp_path / name
    older = tmp_path / f"20000101T000000-{'a' * 64}.sql.gz.gpg"
    older.write_bytes(b"previous archive")
    unrelated = tmp_path / "unrelated"
    unrelated.write_bytes(b"not a database backup")

    def receive(payload, limit=1024, prune=True):
        stream = SimpleNamespace(buffer=io.BytesIO(name.encode("ascii") + b"\n" + payload))
        monkeypatch.setattr(backup.sys, "stdin", stream)
        backup.store_archive({"maximum_bytes": limit, "prune": prune}, tmp_path)

    with pytest.raises(ValueError, match="checksum"):
        receive(content[:-1])
    with pytest.raises(ValueError, match="exceeds"):
        receive(content, limit=1)
    assert set(tmp_path.iterdir()) == {older, unrelated}
    receive(content, prune=False)
    assert older.is_file() and target.read_bytes() == content
    receive(content)
    assert set(tmp_path.iterdir()) == {target, unrelated}


def test_receiver_refuses_archive_path_outside_mount(tmp_path):
    mount = tmp_path / "mount"
    mount.mkdir()
    with pytest.raises(ValueError, match="outside"):
        backup.disk_directory({"mount": str(mount), "directory": str(tmp_path)})
