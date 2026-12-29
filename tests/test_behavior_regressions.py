"""CodePulse 行为复查，使用临时项目和本地替身，断言用户操作后应保留的状态。"""

import asyncio
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
import test_desktop_clarification as base
from docx import Document
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog
from test_chat_links import build, fragments
from test_desktop_clarification import finish, suspend
from test_desktop_clarification import settle as settle_card
from test_desktop_glass import qapp, window  # noqa: F401
from test_web_server import Event, TestClient, _make_state, create_app

from codepulse import sessions
from codepulse.automation.store import Store
from codepulse.conversation import Conversation
from codepulse.desktop.chat import desktop_document_attachments as imp
from codepulse.desktop.chat.desktop_clarification import _DismissButton
from codepulse.desktop.chat.desktop_pending_messages import PendingMessage
from codepulse.desktop.chat.desktop_undo_dialog import UndoConfirmDialog
from codepulse.desktop.shell import desktop_inbox as ib
from codepulse.desktop.shell.desktop_command_palette import search_desktop_messages
from codepulse.filehistory import FileHistory
from codepulse.session.lease import SessionLease
from codepulse.task.manager import Manager, task_detail
from codepulse.task.tools import TaskGetTool


def begin(w, original="问题一"):
    c = Conversation()
    c.add_user(original)
    c.add_assistant("回答一")
    sessions.save_session(str(w.project), "a1", c)
    w.conversation_view._request_session_open(w.project, "a1", title="one", from_sidebar=True)
    end = time.monotonic() + 5
    while time.monotonic() < end and not w.transcript.messages:
        QApplication.processEvents()
        time.sleep(0.015)
    assert w.session_id == "a1" and len(w.conversation.history) == 2
    return w.transcript.messages[0]


def settle(w):
    end = time.monotonic() + 4
    while w._edit_probe_job is not None and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)
    QApplication.processEvents()
    assert not w._edit_probe_job


@pytest.mark.parametrize("case", ["empty", "crlf", "late", "edit"])
def test_recall(window, monkeypatch, case):
    w = window
    user = begin(w)
    path = Path(w.project) / "one.txt"
    if case != "empty":
        path.write_bytes(b"alpha\r\n")
    h = FileHistory(w.project, "a1")
    h.make_snapshot([], "问题一")
    h.track_edit("one.txt")
    w.file_history = h
    path.write_bytes({"crlf": b"alpha\n", "empty": b""}.get(case, b"v2\n"))
    saved = []

    def choose(d):
        if case == "late" and saved:
            return QDialog.DialogCode.Rejected
        saved.append(str(d._files))
        d.restore_checkbox.setChecked(True)
        if case == "late":
            path.write_bytes(b"HUMAN EDIT AFTER PREVIEW\n")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(UndoConfirmDialog, "exec", choose)
    monkeypatch.setattr(w, "_confirm", lambda *args, **kw: saved.append(args[1]) or (case != "late" or len(saved) == 1))
    w.input.setPlainText("unsent beta")
    w._attached_files = {"draft.txt": "NOT SENT"}
    if case == "edit":
        user.edit_button.click()
    else:
        user.recall_button.click()
    settle(w)

    if case == "late":
        assert len(w.conversation.history) == 2
        assert len(sessions.load_session(str(w.project), "a1")[1].history) == 2
        assert path.read_bytes() == b"HUMAN EDIT AFTER PREVIEW\n", "再次写入后，应重新确认再回滚"
    elif case == "edit":
        assert w.input.toPlainText() == "问题一" and not w._attached_files
        assert w._pending_prompt_queue[0].kind == "held"
        retained = [(w.input.toPlainText(), w._attached_files), (w._edit_draft, (w._edit_attachments or ({}, {}))[0])]
        retained.extend((msg.text, msg.files) for msg in w._pending_prompt_queue)
        assert ("unsent beta", {"draft.txt": "NOT SENT"}) in retained
    else:
        assert not any("没有文件改动" in prompt for prompt in saved)
        if case == "empty":
            assert not path.exists()
        else:
            assert path.read_bytes() == b"alpha\r\n"


def test_staged(window, monkeypatch):
    w = window
    user = begin(w)
    w._pending_prompt_queue.extend([PendingMessage("unsent X", kind="held"), PendingMessage("unsent Y")])
    w._sync_pending_messages()
    prompts = []
    monkeypatch.setattr(w, "_confirm", lambda *args, **kw: prompts.append(args[1]) or True)
    user.recall_button.click()
    settle(w)

    assert [m.text for m in w._pending_prompt_queue] == ["unsent X", "unsent Y"]


def test_failed_save(window, monkeypatch):
    w = window
    user = begin(w)
    monkeypatch.setattr(w, "_confirm", lambda *args, **kw: True)

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(sessions.Writer, "_write_locked", fail)
    notices = []
    monkeypatch.setattr(w, "_set_status", lambda *args, **kwargs: notices.append(args[0]))
    user.recall_button.click()
    settle(w)
    QTest.qWait(120)

    assert len(w.conversation.history) == len(sessions.load_session(str(w.project), "a1")[1].history) == 2
    assert any(("失败" in v or "未保存" in v) for v in notices)


@pytest.mark.parametrize("case", ["normal", "edit", "switch", "hidden_edit", "hidden_session"])
def test_doc(window, monkeypatch, case):
    w = window
    user = begin(w)
    started, release = threading.Event(), threading.Event()
    path = Path(w.project) / "facts.docx"
    d = Document()
    d.add_paragraph("important")
    d.save(path)
    real = imp.read_document

    def slow(path, cancelled):
        started.set()
        release.wait(30)
        res = real(path, cancelled)
        return res

    monkeypatch.setattr(imp, "read_document", slow)

    def wait(f):
        stop = time.monotonic() + 12
        while not f() and time.monotonic() < stop:
            QApplication.processEvents()
            time.sleep(0.02)
        assert f()

    try:
        w.input.setPlainText("unsent draft")
        w._add_files([path])
        wait(started.is_set)
        if case in {"edit", "hidden_edit"}:
            user.edit_button.click()
            settle(w)
            if case == "hidden_edit":
                release.set()
                wait(lambda: not w._document_imports.jobs)
                assert not w._attached_files
            w.cancel_edit_button.click()
        if case in {"switch", "hidden_session"}:
            c = Conversation()
            c.add_user("second session")
            sessions.save_session(str(w.project), "second", c)
            w.conversation_view._request_session_open(w.project, "second", title="second", from_sidebar=True)
            wait(
                lambda: (
                    w.session_id == "second"
                    and w.conversation.history
                    and w.conversation.history[0].content == "second session"
                )
            )
            if case == "hidden_session":
                release.set()
                wait(lambda: not w._document_imports.jobs)
                assert not w._attached_files
            w.conversation_view._request_session_open(w.project, "a1", title="one", from_sidebar=True)
            wait(
                lambda: (
                    w.session_id == "a1" and w.conversation.history and w.conversation.history[0].content == "问题一"
                )
            )
        release.set()
        wait(lambda: not w._document_imports.jobs)
        assert w.input.toPlainText() == "unsent draft"
        assert not w._document_imports.pending_paths()
        assert list(w._attached_files.values()) == ["important"]
    finally:
        release.set()


@pytest.mark.parametrize("action", ["skip", "reopen", "control"])
def test_batch(window, monkeypatch, action):
    q2 = dict(
        question="保存到哪里？",
        missing_information="存储",
        reason="保存资料",
        options=[dict(label="数据库（推荐）", value="database"), dict(label="本地", value="local")],
    )
    monkeypatch.setattr(base, "QUESTION", {"questions": [base.QUESTION, q2]})
    c = suspend(window, monkeypatch)
    settle_card(c)
    c.option_buttons[2].click()
    c.submit_button.click()
    QApplication.processEvents()
    assert c.current_index == 1
    if action == "skip":
        c.skip_button.click()
    else:
        c.other.click()
        c.other_input.setText("仅保存到本机")
        if action == "reopen":
            button = c.findChild(_DismissButton)
            button.click()
            window._clarification_reopen.click()
            c = window._clarification_card
            settle_card(c)
            assert c.current_index == 1 and c.other_input.text() == "仅保存到本机" and c._answers[0]["choice"] == 2
            return
        c.submit_button.click()
    m = window.conversation.history[-1]
    finish(window)
    if action == "control":
        assert "仅保存到本机" in m.attachment_context
    assert "GUI" in m.attachment_context, "第二题的跳过不应被解读为忽略第一题"


class Agent:
    async def run_to_completion(self, conv, task, events):
        if not task:
            raise RuntimeError("second task failed")
        return "v1 verification passed"


@pytest.mark.asyncio
async def test_previous_result(tmp_path):
    m = Manager(storage_dir=tmp_path)
    i = await m.launch(Agent(), Conversation(), "builder", "test v1")
    await m.wait_all()
    m.get(i).usage.input = 42
    m.get(i).tool_count = 3
    await m.send_message("builder", "test v2")
    await m.wait_all()
    current = json.loads((await TaskGetTool(m).execute(dict(task_id=i))).content)
    assert current["status"] == "failed" and current["task"] == "test v2"
    assert not current["result"]
    assert current["input_tokens"] == 42 and current["tool_count"] == 3
    assert m.get(i).previous_runs[0]["result"] == "v1 verification passed"
    restored = task_detail(Manager(storage_dir=tmp_path).get(i))
    assert restored["status"] == "failed"
    assert not restored["result"] and "second task failed" in restored["error"]


@pytest.mark.asyncio
async def test_registration(tmp_path):
    m = Manager(max_retained=1, storage_dir=tmp_path)
    i = await m.launch(Agent(), Conversation(), "first", "test v1")
    await m.wait_all()
    with patch("codepulse.task.manager.atomic_write", side_effect=OSError("disk full")), pytest.raises(OSError):
        await m.launch(Agent(), Conversation(), "second", "test v2")

    assert m.get(i).result == "v1 verification passed"
    assert Manager(storage_dir=tmp_path).get(i).result == "v1 verification passed"
    second = await m.launch(Agent(), Conversation(), "second", "test v2")
    await m.wait_all()
    assert not m.get(i) and m.get(second)
    assert len(list(tmp_path.glob("task_*.json"))) == 1


def test_lease(tmp_path):
    p = str(tmp_path)
    for name in ("real1", "real2"):
        c = Conversation()
        c.add_user(name)
        c.add_assistant("done")
        sessions.save_session(p, name, c)
        f = sessions.get_session_file_path(p, name)
        os.utime(f, (time.time() - 200, time.time() - 200))
    lease = SessionLease.acquire(p, "empty", client="desktop", run_id="r1")
    lease.release()
    count = sessions.prune_old_sessions(p, max_sessions=2)

    assert count == 0 and {s.session_id for s in sessions.list_sessions(p)} == {"real1", "real2"}


@pytest.mark.parametrize("name,size", [("short", 100), ("long", 180000)])
def test_search(tmp_path, name, size):
    prev = sessions.current_client()
    sessions.set_client("desktop")
    try:
        c = Conversation()
        word = "广州探针" + name
        c.add_user(word)
        c.add_assistant("好的")
        for _i in range(10):
            c.add_user("下一段")
            c.add_assistant("中" * (size // 10))
        sessions.save_session(str(tmp_path), name, c, title="旧名" + name)
        sessions.rename_session(str(tmp_path), name, "正式名称" + name)
        f = sessions.get_session_file_path(str(tmp_path), name)
        m, c2 = sessions.load_session(str(tmp_path), name)
        assert m.title == "正式名称" + name and len(c2.history) == 22
        if name == "long":
            assert max(map(len, f.read_bytes().splitlines())) > 512 * 1024
        assert [(item.session_id, item.title) for item in search_desktop_messages([(tmp_path, "demo")], word)] == [
            (name, m.title)
        ]
    finally:
        sessions.set_client(prev)


@pytest.mark.parametrize("scenario", ["all", "title", "alert"])
def test_inbox(window, monkeypatch, tmp_path, scenario):
    home = tmp_path / "isolated"
    monkeypatch.setattr(ib, "automation_home", lambda: home)
    store = Store(home)
    p = window.project.resolve()
    store.put("my-task", p, dict(name="每周检查", trigger="interval"))
    for i in range(18):
        task = store.get("my-task", p)
        r = store.begin(task)
        store.finish(r, "failed" if i == 0 else "completed", f"任务{i}执行结果")
    store.put("my-task", p, dict(name="每日提醒", trigger="interval"))
    page = ib.InboxPage(window)

    assert len(ib.collect_inbox_items(window)) == 18
    assert ib.automation_counts(p) == {"error": 1, "schedule": 17}
    if scenario == "title":
        assert ib.collect_inbox_items(window)[0].title == store.runs(p)[0]["name"]
        return
    if scenario == "alert":
        assert ib.inbox_badge_tone(window) == "danger"
        return
    page._clear_btn.click()
    assert not ib.unseen_automation_runs(None, limit=200)


def test_categories(window, monkeypatch, tmp_path):
    home = tmp_path / "isolated"
    monkeypatch.setattr(ib, "automation_home", lambda: home)
    store = Store(home)
    p = window.project.resolve()
    store.put("task", p, dict(name="计划执行", trigger="interval"))
    page = ib.InboxPage(window)
    expected = {
        "completed": "schedule",
        "failed": "error",
        "missed": "error",
        "timeout": "error",
        "partial": "error",
        "needs_attention": "waiting",
        "interrupted": "error",
        "skipped": "skipped",
        "unknown": "error",
    }
    for status, kind in expected.items():
        r = store.begin(store.get("task", p))
        store.finish(r, status, "执行结果为" + status)
        (item,) = ib.collect_inbox_items(window)
        assert item.kind == kind
        tone = {"waiting": "warning", "error": "danger"}.get(kind, "accent")
        assert ib.inbox_badge_tone(window) == ib.automation_badge_tone(window, p) == tone
        page._set_filter("done")
        rows = [row.item for row in page.findChildren(ib._InboxRow) if not row.isHidden()]
        assert (item in rows) == (status == "completed")
        page._clear_btn.click()
        assert bool(ib.unseen_automation_runs()) == (kind == "waiting")
        ib.mark_automation_runs_seen([r])


@pytest.mark.parametrize("stream", [False, True])
def test_hitbox(tmp_path, stream):
    (tmp_path / "notes.txt").write_text("hello")
    errors = []
    for pre in ("报告见 ", "🚀报告见 ", "🚀🚀报告见 "):
        row = build(pre + "notes.txt ，详细内容见 https://example.com/page。", streamed=stream, root=tmp_path)
        QTest.qWait(150)
        QApplication.processEvents()
        actual = [k for k, f in fragments(row, "") if f.isAnchor()]
        if actual != ["notes.txt", "https://example.com/page"]:
            errors.append((pre, actual))
        row.close()
        row.deleteLater()
    assert errors == []


def test_web_title(tmp_path):
    started, ready = threading.Event(), threading.Event()

    class Fake:
        def __init__(self, c):
            self.conversation = c

        async def run_turn(self, _mode):
            started.set()
            await asyncio.to_thread(ready.wait, 8)
            self.conversation.add_assistant("答复二")
            yield Event(text="答复二")
            yield Event(done=True, outcome="completed")

    def builder(_project, conversation=None, **kw):
        return Fake(conversation), lambda: None

    state = _make_state(tmp_path, service_builder=builder)
    p = str((tmp_path / "demo_proj").resolve())
    c = Conversation()
    c.add_user("原始问题")
    c.add_assistant("第一次回复")
    sessions.save_session(p, "alpha", c, model="demo-m", provider="demo-p")
    auth = {"Authorization": "Bearer test-token-123"}
    with TestClient(create_app(state)) as client, ThreadPoolExecutor(1) as pool:
        url = "/api/sessions/alpha"
        resp = client.patch(url, json={"project": p, "title": "用户改名"}, headers=auth)
        assert resp.status_code == 200
        titles = []

        def read(phase):
            res = client.get(url, params=dict(project=p), headers=auth).json()
            titles.append(res["session"]["title"])
            assert res["running"] == (phase == "during")
            meta = client.get("/api/sessions", params=dict(project=p), headers=auth).json()["sessions"][0]
            for field in ("title", "model", "provider"):
                assert res["session"][field] == meta[field]
            assert meta["model"] == "demo-m" and meta["provider"] == "demo-p"

        read("before")
        pending = pool.submit(client.post, url + "/messages", json=dict(project=p, prompt="第二次提问"), headers=auth)
        try:
            assert started.wait(4)
            read("during")
        finally:
            ready.set()
        assert pending.result(timeout=8).status_code == 200
        read("after")
        assert titles == ["用户改名"] * 3


@pytest.mark.parametrize("restore", [True, False])
def test_modal_checkbox_survives_real_dialog_accept(window, restore):
    from PySide6.QtCore import QTimer

    dialog = UndoConfirmDialog(window, [("empty.txt", 0, 0)])
    dialog.restore_checkbox.setChecked(restore)
    QTimer.singleShot(0, dialog, dialog.confirm_button.click)
    assert dialog.exec() == QDialog.DialogCode.Accepted
    assert dialog.restore_files() == restore


@pytest.mark.parametrize("failure", ["before", "after"])
def test_failed_rewind_restores_archive_files_and_index(window, monkeypatch, failure):
    w = window
    user = begin(w)
    path = Path(w.project) / "report.md"
    path.write_bytes(b"before")
    history = FileHistory(w.project, "a1")
    history.make_snapshot([], "first")
    history.track_edit("report.md")
    path.write_bytes(b"middle")
    history.make_snapshot(w.conversation.messages(), "second")
    history.track_edit("report.md")
    path.write_bytes(b"latest")
    w.file_history = history
    w.input.setPlainText("my draft")
    archive = sessions.get_session_file_path(w.project, "a1")
    prior = archive.read_bytes()
    original = sessions.Writer._write_locked

    def fail(writer, record, *args, **kwargs):
        if failure == "after":
            original(writer, record, *args, **kwargs)
        raise OSError("disk full")

    from PySide6.QtCore import QTimer

    execute = UndoConfirmDialog.exec

    def confirm(dialog):
        QTimer.singleShot(0, dialog, dialog.confirm_button.click)
        return execute(dialog)

    monkeypatch.setattr(UndoConfirmDialog, "exec", confirm)
    with monkeypatch.context() as patch_writer:
        patch_writer.setattr(sessions.Writer, "_write_locked", fail)
        user.recall_button.click()
        settle(w)
    assert len(w.conversation.history) == 2
    assert w.input.toPlainText() == "my draft"
    assert archive.read_bytes() == prior
    assert path.read_bytes() == b"latest"
    assert len(FileHistory(w.project, "a1").snapshots) == 2
    assert "撤回失败" in w.status.text()
    user.recall_button.click()
    settle(w)
    assert not w.conversation.history and not sessions.load_session(str(w.project), "a1")[1].history
    assert path.read_bytes() == b"before"
    assert len(FileHistory(w.project, "a1").snapshots) == 1


def test_rewind_invalidates_entire_preview_even_when_mtime_did_not_change(tmp_path):
    history = FileHistory(tmp_path, "review")
    paths = [tmp_path / name for name in ("a.txt", "b.txt")]
    history.make_snapshot([], "start")
    for path in paths:
        path.write_bytes(b"before")
        history.track_edit(path.name)
        path.write_bytes(b"change")
    preview = history.preview_rewind(0)
    stamp = paths[1].stat()
    paths[1].write_bytes(b"manual")
    os.utime(paths[1], ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with pytest.raises(ValueError, match="已变化"):
        history.rewind(preview)
    assert [p.read_bytes() for p in paths] == [b"change", b"manual"]
    history.make_snapshot([], "another")
    with pytest.raises(ValueError, match="检查点"):
        history.rewind(preview)


def test_inbox_does_not_mark_new_notice_and_shows_older_failures(window, monkeypatch, tmp_path):
    home = tmp_path / "isolated"
    monkeypatch.setattr(ib, "automation_home", lambda: home)
    store = Store(home)
    p = window.project.resolve()
    store.put("job", p, dict(name="example", trigger="interval"))

    def add(status):
        r = store.begin(store.get("job", p))
        store.finish(r, status, status)
        return r

    first = add("timeout")
    pending = add("needs_attention")
    for _ in range(33):
        add("completed")
    page = ib.InboxPage(window)
    page.refresh()

    def rows():
        return [row.item for row in page.findChildren(ib._InboxRow) if not row.isHidden()]

    assert len(rows()) == 30
    assert any(r.key == "auto:" + first for r in rows())
    page._load_more()
    assert len(rows()) == 35
    page._set_filter("error")
    assert [r.key for r in rows()] == ["auto:" + first]
    mark = ib.mark_automation_runs_seen
    late = []

    def arrive(ids):
        late.append(add("failed"))
        return mark(ids)

    monkeypatch.setattr(ib, "mark_automation_runs_seen", arrive)
    page._clear_btn.click()
    assert {r["id"] for r in ib.unseen_automation_runs()} == {pending, *late}


def test_search_follows_compaction_and_never_resurrects_old_live_messages(tmp_path):
    previous = sessions.set_client("desktop")
    try:
        c = Conversation()
        c.add_user("retired keyword")
        sessions.save_session(str(tmp_path), "case", c)
        new = Conversation()
        new.add_user("surviving keyword")
        new.add_assistant("文" * 180000)
        with sessions.Writer(tmp_path, "case") as writer:
            writer.replace_all(new.messages())
        assert not search_desktop_messages([(tmp_path, "demo")], "retired")
        hits = search_desktop_messages([(tmp_path, "demo")], "surviving", max_file_bytes=1024)
        assert len(hits) == 1 and not hits.partial
        assert not search_desktop_messages(
            [(tmp_path, "demo")], "surviving", live_session=(tmp_path, "case", "live", [("你", "fresh")])
        )
    finally:
        sessions.set_client(previous)


@pytest.mark.asyncio
async def test_resume_failure_preserves_committed_run(tmp_path):
    manager = Manager(storage_dir=tmp_path)
    key = await manager.launch(Agent(), Conversation(), "worker", "old")
    await manager.wait_all()
    old = manager.get(key)
    with patch("codepulse.task.manager.atomic_write", side_effect=OSError("disk full")), pytest.raises(OSError):
        await manager.send_message("worker", "new")
    assert manager.get(key) is old
    assert manager.snapshot(key).result == old.result and manager.snapshot(key).status == str(old.status)
    assert old.task == "old" and old.result == "v1 verification passed"
    assert not old.previous_runs and not old.conv.history
    assert Manager(storage_dir=tmp_path).get(key).task == "old"
