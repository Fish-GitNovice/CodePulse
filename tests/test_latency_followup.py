"""Transaction ownership, resumable journal maintenance and fenced stream costs."""
from concurrent.futures import ThreadPoolExecutor
from itertools import count
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from codepulse import checkpoint_store
from codepulse.execution import ExecutionJournal
from codepulse.llm import Message


def test_idle_journal_follows_workers_but_active_transactions_are_exclusive(tmp_path):
    journal = ExecutionJournal(tmp_path)

    def read(timeout):
        with journal.connect(timeout=timeout) as db:
            assert db.execute("PRAGMA busy_timeout").fetchone()[0] == int(1000 * timeout)
            assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
            return db

    try:
        with ThreadPoolExecutor(1) as first, ThreadPoolExecutor(1) as second:
            shared = first.submit(read, 0.25).result(timeout=5)
            assert second.submit(read, 10).result(timeout=5) is shared
            with pytest.raises(RuntimeError, match="rollback"):
                with journal.connect() as db:
                    assert db is shared
                    db.execute("INSERT INTO executions VALUES ('pending', '', '', '', '', '', '', NULL)")
                    with journal.connect() as nested:
                        assert nested is db and nested.in_transaction
                    assert first.submit(read, 0.25).result(timeout=5) is not db
                    raise RuntimeError("rollback")
            assert second.submit(read, 10).result(timeout=5) is shared
            with journal.connect() as db:
                first.submit(journal.close).result(timeout=5)
                assert db.execute("SELECT 1").fetchone()[0] == 1
            with pytest.raises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
            assert not journal._active and not journal._live_dbs
    finally:
        journal.close()


def _finish(journal, history):
    rid = journal.begin(history, {})
    journal.checkpoint(rid, history, status="answered")
    journal.prune_completed(keep=1, automatic=True)
    return rid


def _due(journal):
    with journal.connect() as db:
        db.execute("UPDATE journal_maintenance SET completed_at=0")


def _age(paths):
    old = time.time() - 90_000
    for path in paths:
        os.utime(path, (old, old))


def _single_step(monkeypatch):
    # Force a pause after each verified node or deletion, without sleeping.
    ticks = count()
    monkeypatch.setattr(checkpoint_store, "time", SimpleNamespace(
        time=time.time, perf_counter=lambda: float(next(ticks))))


def test_file_history_still_forgets_retired_branches_within_grace_period(tmp_path):
    store = checkpoint_store.MessageStore(tmp_path)
    old = store.save([{"content": "retired"}])
    live = store.save([{"content": "live"}])
    assert store.collect([live])
    assert old not in store.known and live in store.known
    assert store._path(old).exists()


def test_young_store_does_not_open_chains_or_invalidate_other_writers(tmp_path, monkeypatch):
    j = ExecutionJournal(tmp_path)
    try:
        history = [Message("user", "young")]
        _finish(j, history)
        _due(j)
        with monkeypatch.context() as mp:
            mp.setattr(j.messages, "_read", lambda *_: pytest.fail("no eligible objects"))
            rid = _finish(j, history)
        assert j._collection is None
        assert j._message_generation == 0
        assert j.get(rid)["messages"][0]["content"] == "young"
    finally:
        j.close()


def test_sliced_collection_rechecks_new_roots_and_interrupted_runs(tmp_path, monkeypatch):
    first, second = ExecutionJournal(tmp_path), ExecutionJournal(tmp_path)
    try:
        previous = [Message("user", "resurrected")]
        _finish(first, previous)
        protected = set(first.messages.directory.glob("*.json"))
        expired = [first.messages._path(first.messages._put({"orphan": i})) for i in range(3)]
        _age([*protected, *expired])
        current = [Message("user", "keep"), Message("assistant", "result")]
        _due(first)
        _single_step(monkeypatch)
        _finish(first, current)
        assert first._collection is not None and all(p.exists() for p in expired)
        active = second.begin(previous, {})
        second.checkpoint(active, previous, status="interrupted")
        for _ in range(16):
            _finish(first, current)
            if first._collection is None:
                break
        assert first._collection is None and not any(p.exists() for p in expired)
        assert all(p.exists() for p in protected)
        assert second.get(active)["messages"][0]["content"] == "resurrected"
        assert first._message_generation >= 1
        # A writer with a stale view must see invalidation on the next write.
        next_run = second.begin(previous, {})
        assert first._message_generation == second._message_generation
        assert second.get(next_run)["messages"][0]["content"] == "resurrected"
    finally:
        first.close()
        second.close()


def test_corrupt_live_parent_aborts_maintenance_before_deletion(tmp_path, monkeypatch):
    journal = ExecutionJournal(tmp_path)
    try:
        history = [Message("user", "first"), Message("assistant", "last")]
        _finish(journal, history)
        orphan = journal.messages._path(journal.messages._put({"stale": True}))
        _age([orphan])
        _due(journal)
        _single_step(monkeypatch)
        _finish(journal, history)
        parent = journal._collection.resume
        assert parent
        journal.messages._path(parent).write_text("{}", encoding="utf-8")
        _finish(journal, history)
        assert orphan.exists() and journal._collection is None
        with journal.connect() as db:
            assert tuple(db.execute("SELECT completed_at,generation FROM journal_maintenance").fetchone()) == (0, 0)
    finally:
        journal.close()


@pytest.mark.parametrize("ending", ["", "\n", "\n后续文字"])
def test_streamed_fence_never_recolours_completed_lines_or_drops_prose(ending, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row.set_width(760)
    row._generating = True
    original = row._highlight_code_blocks
    spans = []

    def highlight(ranges, **kwargs):
        spans.extend(ranges)
        original(ranges, **kwargs)

    monkeypatch.setattr(row, "_highlight_code_blocks", highlight)
    code = "return call(123)\n" * 60
    fence = chr(96) * 3
    try:
        row._append_markdown(fence + "python\n" + code, live=True)
        row._append_markdown(code, live=True)
        assert spans and spans[-1][1] == len(code) * 2
        before = list(spans)
        row._append_markdown(fence + ending, live=True)
        assert spans == before
        assert row._code_buttons[0]._code_text == (code * 2).rstrip()
        assert row.body.toPlainText().endswith(ending.strip() or "call(123)")
        assert row.body.document().findBlockByNumber(59).blockFormat().bottomMargin() == 0
    finally:
        row.deleteLater()
        app.processEvents()


def test_fence_followed_by_another_frozen_block_uses_full_markdown():
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row.set_width(760)
    row._generating = True
    fence = chr(96) * 3
    try:
        row._append_markdown(fence + "python\nx = 1\ny = 2\n", live=True)
        row._append_markdown(fence + "\n\n**next**\n\n" + fence + "js\na()\nb()\n" + fence + "\n", live=True)
        assert "next" in row.body.toPlainText()
        assert [b._code_text for b in row._code_buttons] == ["x = 1\ny = 2", "a()\nb()"]
    finally:
        row.deleteLater()
        app.processEvents()


def test_single_large_delta_colours_the_remaining_lines_on_close(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    row = ChatMessage("assistant", "")
    row.set_width(760)
    row._generating = True
    original = row._highlight_code_blocks
    spans = []

    def highlight(ranges, **kwargs):
        spans.extend(ranges)
        original(ranges, **kwargs)

    monkeypatch.setattr(row, "_highlight_code_blocks", highlight)
    fence = chr(96) * 3
    code = "return call(42)\n" * 1500
    try:
        row._append_markdown(fence + "python\n" + code, live=True)
        assert 0 < spans[0][1] < len(code)
        row._append_markdown(fence + "\n", live=True)
        assert spans == [(0, spans[0][1]), (spans[0][1], len(code))]
        assert row.body.document().lastBlock().begin().fragment().text() == "return"
        assert row._code_buttons[0]._code_text == code.rstrip()
    finally:
        row.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("seed_row", [False, True])
def test_legacy_journal_maintenance_table_migrates_generation_column(tmp_path, seed_row):
    db_path = tmp_path / ".codepulse" / "executions.sqlite3"
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE journal_maintenance ("
            "name TEXT PRIMARY KEY, completed_at REAL NOT NULL)"
        )
        if seed_row:
            db.execute("INSERT INTO journal_maintenance VALUES ('messages', 123.5)")
    journal = ExecutionJournal(tmp_path)
    try:
        with journal.connect() as db:
            columns = [row["name"] for row in db.execute("PRAGMA table_info(journal_maintenance)")]
            row = tuple(db.execute(
                "SELECT name, completed_at, generation FROM journal_maintenance WHERE name='messages'"
            ).fetchone())
        assert columns == ["name", "completed_at", "generation"]
        assert row == ("messages", 123.5 if seed_row else 0.0, 0)
    finally:
        journal.close()
