"""Session log locking, visibility and durability boundaries."""
from contextlib import contextmanager

import pytest

from codepulse import sessions
from codepulse.llm import Message


def test_archive_has_one_lock_per_write_and_preserves_sync(tmp_path, monkeypatch):
    lock = sessions.file_lock
    fsync = sessions.os.fsync
    entries = []
    syncs = []
    held = False

    @contextmanager
    def tracked(path):
        nonlocal held
        assert not held
        with lock(path):
            entries.append(path)
            held = True
            try:
                yield
            finally:
                held = False

    with sessions.Writer(tmp_path) as writer:
        def track_sync(fd):
            if fd == writer._file.fileno():
                syncs.append(held)
            fsync(fd)

        monkeypatch.setattr(sessions, "file_lock", tracked)
        monkeypatch.setattr(sessions.os, "fsync", track_sync)
        question = Message("user", "question")
        writer.append(question)
        assert not syncs and b"question" in writer.path.read_bytes()
        writer.flush()
        writer.append(Message("assistant", "answer"), sync=True)
        replay = sessions._ArchiveReplay()
        writer.snapshot([question], "title", replay=replay)
        assert replay.offset == writer.path.stat().st_size
        assert entries == [writer.path] * 3
        assert syncs == [False, True, True]
    _, restored = sessions._load_jsonl(writer.path, writer.session_id, cache_write=False)
    assert [m.content for m in restored.messages()] == ["question"]


@pytest.mark.parametrize("snapshot", [False, True])
def test_failed_sync_remains_dirty_until_retry(tmp_path, monkeypatch, snapshot):
    with sessions.Writer(tmp_path) as writer:
        def fail(fd):
            raise OSError("disk sync failed")

        with monkeypatch.context() as patch:
            patch.setattr(sessions.os, "fsync", fail)
            with pytest.raises(OSError, match="disk sync failed"):
                if snapshot:
                    writer.snapshot([Message("user", "question")], "title")
                else:
                    writer.append(Message("user", "question"), sync=True)
        assert writer._dirty_sync
        writer.flush()
        assert not writer._dirty_sync
        writer.append(Message("assistant", "answer"), sync=True)
    assert len(writer.path.read_bytes().splitlines()) == 2
