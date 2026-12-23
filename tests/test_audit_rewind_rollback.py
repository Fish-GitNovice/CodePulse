"""Failure atomicity for checkpoint restores, including index publication."""
import hashlib

import pytest

from codepulse import filehistory
from codepulse.filehistory import FileHistory


@pytest.fixture
def edited(tmp_path):
    history = FileHistory(tmp_path, "atomic")
    history.make_snapshot([], "initial")
    for name, original in (("added", None), ("changed", b"old"), ("deleted", b"gone"), ("last", b"end")):
        path = tmp_path / name
        if original is not None:
            path.write_bytes(original)
        history.track_edit(name)
        if name == "deleted":
            path.unlink()
        else:
            path.write_bytes(b"intermediate")
    history.make_snapshot([], "intermediate")
    for name in ("added", "changed", "last"):
        (tmp_path / name).write_bytes(name.encode())
    return history


def check_edited(history):
    for name in ("added", "changed", "last"):
        assert (history.root / name).read_bytes() == name.encode()
    assert not (history.root / "deleted").exists()
    assert [s.label for s in history.snapshots] == ["initial", "intermediate"]
    assert history.tracked == history.snapshots[-1].backups


@pytest.mark.parametrize("failure", ["publish", "index", "staging", "cancel"])
def test_failed_rewind_reverts_changes_and_can_retry(edited, monkeypatch, failure):
    index = edited.directory / "checkpoints.json"
    index_bytes = index.read_bytes()
    backups = set(edited.directory.glob("*.bak"))
    write = filehistory.atomic_write_bytes
    stage = edited._stage_backup

    def fail_write(path, *args, **kwargs):
        if path == edited.root / "last":
            raise PermissionError("publish")
        write(path, *args, **kwargs)

    def fail_index(*args, **kwargs):
        if failure == "cancel":
            raise KeyboardInterrupt("cancel")
        raise OSError("index")

    def fail_stage(path, **kwargs):
        if path.name == "last":
            check_edited(edited)
            raise OSError("staging")
        return stage(path, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "publish":
            patch.setattr(filehistory, "atomic_write_bytes", fail_write)
        elif failure == "staging":
            patch.setattr(edited, "_stage_backup", fail_stage)
        else:
            patch.setattr(filehistory, "atomic_write", fail_index)
        with pytest.raises(KeyboardInterrupt if failure == "cancel" else OSError, match=failure):
            edited.rewind(0)
    check_edited(edited)
    check_edited(FileHistory(edited.root, edited.session_id))
    assert index.read_bytes() == index_bytes
    assert set(edited.directory.glob("*.bak")) == backups
    assert set(edited.rewind(0)[0]) == {"added", "changed", "deleted", "last"}
    assert not (edited.root / "added").exists()
    assert (edited.root / "changed").read_bytes() == b"old"
    assert (edited.root / "deleted").read_bytes() == b"gone"
    assert len(edited.snapshots) == 1


def test_secondary_failure_retains_backup_and_continues_other_restores(edited, monkeypatch):
    write = filehistory.atomic_write_bytes

    def fail(path, data, **kwargs):
        if path == edited.root / "last" or (path == edited.root / "changed" and data == b"changed"):
            raise PermissionError("locked")
        write(path, data, **kwargs)

    monkeypatch.setattr(filehistory, "atomic_write_bytes", fail)
    with pytest.raises(OSError, match="回滚失败") as error:
        edited.rewind(0)
    key = hashlib.sha256(b"changed").hexdigest() + ".bak"
    assert key in str(error.value) and (edited.directory / key).read_bytes() == b"changed"
    assert (edited.root / "added").read_bytes() == b"added"
    assert not (edited.root / "deleted").exists()
    assert len(edited.snapshots) == 2


def test_compaction_marker_can_retry_after_failed_publication(edited, monkeypatch):
    edited.snapshots[0].compacted = True
    edited.save()

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(filehistory, "atomic_write", fail)
        with pytest.raises(OSError, match="unavailable"):
            edited.mark_compacted()
    assert [s.compacted for s in edited.snapshots] == [True, False]
    edited.mark_compacted()
    assert all(s.compacted for s in FileHistory(edited.root, edited.session_id).snapshots)


def test_post_commit_stat_failure_keeps_new_index_and_files_consistent(edited, monkeypatch):
    stamp = edited._index_stamp
    calls = 0

    def flaky():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("post-commit")
        return stamp()

    monkeypatch.setattr(edited, "_index_stamp", flaky)
    edited.rewind(0)
    assert edited._index_error
    assert (edited.root / "changed").read_bytes() == b"old"
    assert len(FileHistory(edited.root, edited.session_id).snapshots) == 1
    edited.make_snapshot([], "retry")
    assert [s.label for s in edited.snapshots] == ["initial", "retry"]
