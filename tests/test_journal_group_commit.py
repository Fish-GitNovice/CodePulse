"""Regression coverage for grouped journal writes and synchronous code layout."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import sqlite3
from threading import Event
import time
from types import SimpleNamespace

import pytest

from codepulse import checkpoint_store
from codepulse.execution import ExecutionJournal, RecoveryBlocked
from codepulse.llm import Message, ToolCallComplete


@pytest.fixture
def ledger(tmp_path):
    journal = ExecutionJournal(tmp_path)
    try:
        yield journal, journal.begin([Message('user', 'start')], {})
    finally:
        journal.close()


def _queue(pool, journal, operations):
    # Hold off the first writer until its peers have actually joined the queue.
    with journal._step_lock:
        futures = [pool.submit(fn, *args) for fn, *args in operations]
        deadline = time.perf_counter() + 5
        while time.perf_counter() < deadline:
            with journal._step_ready:
                if len(journal._pending_steps) == len(futures):
                    return futures
            time.sleep(.001)
        pytest.fail('writes did not reach the queue')


@pytest.mark.parametrize('fail_commit', [False, True])
def test_group_waits_for_durable_commit_and_propagates_failure(ledger, monkeypatch, fail_commit):
    journal, rid = ledger
    entered, finish = Event(), Event()
    commits = []
    original = journal.connect

    @contextmanager
    def controlled(**kwargs):
        with original(**kwargs) as db:
            yield db
            if db.in_transaction:
                commits.append(db.execute('SELECT COUNT(*) FROM steps').fetchone()[0])
                entered.set()
                assert finish.wait(10)
                if fail_commit:
                    raise sqlite3.OperationalError('simulated commit failure')

    calls = [ToolCallComplete(str(i), 'write', {'path': str(i)}) for i in range(6)]
    with monkeypatch.context() as mp, ThreadPoolExecutor(6) as pool:
        mp.setattr(journal, 'connect', controlled)
        waiting = _queue(pool, journal, [(journal.intent, rid, c, False) for c in calls])
        try:
            assert entered.wait(5)
            assert not any(f.done() for f in waiting)
            assert journal.get(rid)['steps'] == []
        finally:
            finish.set()
        for future in waiting:
            if fail_commit:
                with pytest.raises(sqlite3.OperationalError, match='commit failure'):
                    future.result(timeout=5)
            else:
                future.result(timeout=5)
    assert commits == [6]
    assert not journal._pending_steps
    journal.close()
    steps = journal.get(rid)['steps']
    if fail_commit:
        assert not steps
        journal.intent(rid, calls[0], False)
    else:
        assert {s['tool_id'] for s in steps} == {c.tool_id for c in calls}
    with pytest.raises(RecoveryBlocked):
        journal.restore(rid)


def test_group_savepoint_isolates_duplicate_and_partial_browser_receipt(ledger):
    journal, rid = ledger
    browser = ToolCallComplete('b', 'browser', {'action': 'close'})
    other = ToolCallComplete('other', 'read', {'path': 'input'})
    journal.intent(rid, browser, False)
    with journal.connect() as db:
        db.execute("UPDATE steps SET arguments='{' WHERE tool_id='b'")
    receipt = SimpleNamespace(content='ok', is_error=False, code='ok', verification={'scope': 'browser_closed'})
    with ThreadPoolExecutor(3) as pool:
        duplicate, invalid, valid = _queue(pool, journal, [
            (journal.intent, rid, browser, False),
            (journal.complete, rid, browser, receipt),
            (journal.intent, rid, other, True),
        ])
        # 同批次并发重复 intent 现在幂等成功：既不抛唯一键错误，也不撤销同批次的写入（审计 P1-1）。
        assert duplicate.result(timeout=5) is True
        with pytest.raises(json.JSONDecodeError):
            invalid.result(timeout=5)
        assert valid.result(timeout=5) is True
    steps = journal.get(rid)['steps']
    assert [s['tool_id'] for s in steps] == ['b', 'other']
    assert all(s['status'] == 'running' and s['result'] is None for s in steps)


def test_nested_steps_follow_caller_rollback(ledger):
    journal, rid = ledger
    with pytest.raises(ValueError, match='abort'):
        with journal.connect():
            journal.intent(rid, ToolCallComplete('n', 'write', {}), False)
            assert journal.get(rid)['steps'][0]['status'] == 'running'
            raise ValueError('abort')
    assert journal.get(rid)['steps'] == []


@pytest.mark.parametrize('failure', ['retention', 'checkpoint', None])
def test_cleanup_is_isolated_and_never_unlinks_before_commit(ledger, monkeypatch, failure):
    journal, first = ledger
    journal._KEEP_COMPLETED = 1
    journal.checkpoint(first, [Message('user', 'first')], status='answered')
    history = [Message('user', 'next')]
    next_id = journal.begin(history, {})
    store = journal.messages
    old = time.time() - 90_000
    orphan = store._path(store._put({'unreachable': True}))
    os.utime(orphan, (old, old))
    with journal.connect() as db:
        db.execute("UPDATE journal_maintenance SET completed_at=0")
    original_connect = journal.connect
    original_prune = journal._prune_rows
    first_commit = []

    def prune(*args, **kwargs):
        count, rows = original_prune(*args, **kwargs)
        assert count == 1 and rows
        if failure == 'retention':
            raise ValueError('retention fault')
        return count, rows

    @contextmanager
    def observe(**kwargs):
        with original_connect(**kwargs) as db:
            yield db
            if not first_commit and db.in_transaction:
                assert orphan.exists()
                first_commit.append(db.execute("SELECT count(*) FROM executions").fetchone()[0])
                if failure == 'checkpoint':
                    raise sqlite3.OperationalError('checkpoint fault')

    with monkeypatch.context() as mp:
        mp.setattr(journal, 'connect', observe)
        mp.setattr(journal, '_prune_rows', prune)
        if failure:
            with pytest.raises((ValueError, sqlite3.OperationalError), match=failure + ' fault'):
                journal.checkpoint(next_id, history, status='answered')
        else:
            journal.checkpoint(next_id, history, status='answered')
    assert first_commit == [2 if failure == 'retention' else 1]
    assert journal.get(next_id)['status'] == ('running' if failure == 'checkpoint' else 'answered')
    if failure:
        assert orphan.exists() and journal.get(first)['status'] == 'answered'
    else:
        assert len(journal.list()) == 1
        if journal._collection is not None:
            # A slow disk can exhaust a slice even for this tiny chain.
            newer = journal.begin(history, {})
            journal.checkpoint(newer, history, status='answered')
        assert not orphan.exists()


def test_automatic_sweep_uses_fine_grained_clock_and_rechecks_roots(tmp_path, monkeypatch):
    store = checkpoint_store.MessageStore(tmp_path)
    root = store.save([{'x': i} for i in range(4)])
    spare = store._put({'old': True})
    old = time.time() - 90_000
    os.utime(store._path(spare), (old, old))
    state = checkpoint_store.CollectionProgress()
    ticks = iter([0.0, .007, .014, .021, .028, .035])
    with monkeypatch.context() as mp:
        mp.setattr(checkpoint_store, 'time', SimpleNamespace(
            time=time.time, monotonic=lambda: 0., perf_counter=lambda: next(ticks)))
        assert store.collect([root], progress=state) is None
        assert len(state.visited) == 2 and store._path(spare).is_file()
    extra = store._put({'parent': None, 'message': spare})
    for _ in range(10):
        if store.collect([root, extra], progress=state):
            break
    assert store.load(extra) == [{'old': True}]
    assert store.load(root) == [{'x': i} for i in range(4)]


@pytest.mark.parametrize('ending', ['', '\n'])
def test_new_card_matches_block_highlighting_and_layout(ending, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    app = QApplication.instance() or QApplication([])
    rows = [ChatMessage('assistant', '') for _ in range(2)]
    code = ('class Thing:\n    return call({"名字": "中文", "x": 42}) # still code\n\n' * 90
            + 'print(3.14)')
    fence = chr(96) * 3
    original = rows[1]._highlight_code_blocks

    def blocks(ranges, **kwargs):
        kwargs.pop('literal', None)
        original(ranges, **kwargs)

    monkeypatch.setattr(rows[1], '_highlight_code_blocks', blocks)

    def fragments(row):
        result = []
        block = row.body.document().firstBlock()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                f = it.fragment()
                result.append((f.position(), f.text(), f.charFormat()))
                it += 1
            block = block.next()
        return result

    try:
        for row in rows:
            row._generating = True
            row.set_width(760)
            row._append_markdown(fence + 'python\n' + code + '\n' + fence + ending, live=True)
            assert row.body.testAttribute(Qt.WidgetAttribute.WA_WState_Polished)
            assert row._code_buttons[0]._code_text == row.body.toPlainText() == code
        app.processEvents()
        app.processEvents()
        assert fragments(rows[0]) == fragments(rows[1])
        assert rows[0].body._code_cards == rows[1].body._code_cards
        assert rows[0].body.height() == rows[1].body.height()
    finally:
        for row in rows:
            row.deleteLater()
        app.processEvents()
