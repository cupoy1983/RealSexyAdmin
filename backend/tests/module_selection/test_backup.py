import hashlib
import io
import json
import tarfile

import pytest

from app.plugin.module_selection.collection.backup import create_backup, restore_backup, verify_backup


def test_backup_roundtrip_preserves_success_and_failure(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    expected = {"batch-a.json": b'{"status":"completed"}', "batch-b.json": b'{"status":"failed"}'}
    for name, content in expected.items():
        (source / name).write_bytes(content)
    (source / "unfinished.tmp").write_text("partial")
    archive = create_backup(source, tmp_path / "backups")
    assert len(verify_backup(archive)["files"]) == 2
    destination = tmp_path / "restored"
    assert restore_backup(archive, destination) == 2
    assert {path.name: path.read_bytes() for path in destination.iterdir()} == expected


def test_invalid_json_is_not_published_as_backup(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "bad.json").write_text("{broken")
    with pytest.raises(ValueError):
        create_backup(source, tmp_path / "backups")
    assert list((tmp_path / "backups").iterdir()) == []


def test_restore_protects_existing_destination(tmp_path):
    destination = tmp_path / "existing"
    destination.mkdir()
    (destination / "keep.json").write_text("{}")
    with pytest.raises(ValueError, match="恢复目录"):
        restore_backup(tmp_path / "absent.tar.gz", destination)
    assert (destination / "keep.json").read_text() == "{}"


def test_backup_destination_must_be_outside_source(tmp_path):
    with pytest.raises(ValueError, match="采集目录之外"):
        create_backup(tmp_path, tmp_path / "nested")


def make_archive(path, name, content, expected_hash):
    manifest = {"format_version": 1, "files": [{"path": name, "size": len(content), "sha256": expected_hash}]}
    with tarfile.open(path, "w:gz") as archive:
        for entry_name, data in ((name, content), ("manifest.json", json.dumps(manifest).encode())):
            info = tarfile.TarInfo(entry_name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def test_corruption_leaves_no_restored_directory(tmp_path):
    path = tmp_path / "bad.tar.gz"
    make_archive(path, "batches/a.json", b"{}", "0" * 64)
    destination = tmp_path / "restored"
    with pytest.raises(ValueError, match="校验失败"):
        restore_backup(path, destination)
    assert not destination.exists()


def test_path_traversal_is_rejected(tmp_path):
    path = tmp_path / "bad.tar.gz"
    make_archive(path, "../outside.json", b"{}", hashlib.sha256(b"{}").hexdigest())
    with pytest.raises(ValueError, match="路径"):
        restore_backup(path, tmp_path / "restored")
    assert not (tmp_path / "outside.json").exists()


def test_symlink_is_rejected(tmp_path):
    path = tmp_path / "bad.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        data = b'{"format_version":1,"files":[]}'
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("batches/link.json")
        link.type = tarfile.SYMTYPE
        link.linkname = "../target"
        archive.addfile(link)
    with pytest.raises(ValueError, match="链接"):
        verify_backup(path)
