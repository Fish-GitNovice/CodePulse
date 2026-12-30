"""Cross-session deliverable overwrite protection and snapshot isolation tests."""
import asyncio
import json
from pathlib import Path

from codepulse.agent.context import active_agent
from codepulse.agent.contracts import ToolEvent, ToolPhase
from codepulse.artifacts import (
    artifact_snapshot,
    find_foreign_deliverable,
    history_artifact_records,
    history_artifacts,
    resolve_artifact_source,
)
from codepulse.compact.state import SessionRuntime
from codepulse.conversation import Conversation
from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from test_backend_chain import agent_for
from test_desktop_workspace import qapp, window  # noqa: F401


def _agent_with_session(root: Path, session_id: str, **kwargs):
    agent = agent_for(root, **kwargs)
    agent.context_manager.runtime = SessionRuntime(root.resolve(), session_id)
    return agent


def test_deliver_captures_session_snapshot_and_records_workspace_ownership(tmp_path):
    agent1 = _agent_with_session(tmp_path, "sess-pelican")
    html = tmp_path / "index.html"
    pelican_content = "<!doctype html><title>Pelican</title><svg></svg>"
    html.write_text(pelican_content, encoding="utf-8")

    async def run_deliver():
        with active_agent(agent1, Conversation()):
            return await agent1.registry.execute("deliver", {"path": str(html)})

    result = asyncio.run(run_deliver())
    assert not result.is_error, result.content
    snap = artifact_snapshot(result.content)
    assert snap is not None
    assert snap.path.name == "index.html"
    assert snap.path.is_file()
    assert snap.path.is_relative_to(agent1.context_manager.runtime.session_dir / "artifacts")
    assert snap.path.read_text(encoding="utf-8") == pelican_content
    assert snap.size == len(pelican_content.encode("utf-8"))

    # Ownership is recorded so other sessions detect the foreign deliverable.
    assert find_foreign_deliverable(tmp_path, html, "sess-pelican") is None
    foreign = find_foreign_deliverable(tmp_path, html, "sess-island")
    assert foreign is not None
    assert foreign["session_id"] == "sess-pelican"


def test_write_blocks_cross_session_overwrite_of_delivered_file(tmp_path):
    agent1 = _agent_with_session(tmp_path, "sess-pelican")
    agent2 = _agent_with_session(tmp_path, "sess-island")
    html = tmp_path / "index.html"
    pelican_content = "<!doctype html><title>Pelican</title>"
    island_content = "<!doctype html><title>Island</title>" + ("x" * 2500)

    async def run():
        with active_agent(agent1, Conversation()):
            w1 = await agent1.registry.execute("write", {"path": "index.html", "content": pelican_content})
            assert not w1.is_error, w1.content
            d1 = await agent1.registry.execute("deliver", {"path": "index.html"})
            assert not d1.is_error, d1.content

        # Session 2 tries to write the same filename -> blocked by deliverable_conflict.
        with active_agent(agent2, Conversation()):
            blocked = await agent2.registry.execute("write", {"path": "index.html", "content": island_content})
            assert blocked.is_error
            assert blocked.code == "deliverable_conflict"
            assert html.read_text(encoding="utf-8") == pelican_content

            # Writing a distinct topic filename in the same space succeeds cleanly.
            distinct = await agent2.registry.execute(
                "write", {"path": "island-cottage.html", "content": island_content}
            )
            assert not distinct.is_error, distinct.content
            assert (tmp_path / "island-cottage.html").read_text(encoding="utf-8") == island_content

        # Session 1 can still rewrite its own deliverable without overwrite flag.
        with active_agent(agent1, Conversation()):
            own = await agent1.registry.execute(
                "write", {"path": "index.html", "content": pelican_content + "<!-- v2 -->"}
            )
            assert not own.is_error, own.content

        # Session 2 can replace explicitly only when overwrite=True is passed.
        with active_agent(agent2, Conversation()):
            forced = await agent2.registry.execute(
                "write", {"path": "index.html", "content": island_content, "overwrite": True}
            )
            assert not forced.is_error, forced.content
            assert html.read_text(encoding="utf-8") == island_content

    asyncio.run(run())


def test_deliver_skips_snapshot_for_secret_and_unauthorized_outside_files(tmp_path):
    root = tmp_path / "space"
    root.mkdir()
    agent = _agent_with_session(root, "sess-sec")

    env_file = root / ".env"
    env_file.write_text("API_KEY=secret\n", encoding="utf-8")

    outside = tmp_path / "outside.md"
    outside.write_text("# Outside", encoding="utf-8")
    agent.permission_engine.set_mode("default")

    async def run():
        with active_agent(agent, Conversation()):
            res_env = await agent.registry.execute("deliver", {"path": str(env_file)})
            res_out = await agent.registry.execute("deliver", {"path": str(outside)})
            return res_env, res_out

    res_env, res_out = asyncio.run(run())
    assert artifact_snapshot(res_env.content) is None
    assert not (agent.context_manager.runtime.session_dir / "artifacts").exists()
    assert artifact_snapshot(res_out.content) is None
    assert json.loads(res_out.content)["verification"]["status"] == "unverified"


def test_artifact_card_falls_back_to_snapshot_when_disk_file_overwritten_or_deleted(window):
    root = window.project
    agent1 = _agent_with_session(root, "sess-pelican")
    html = root / "index.html"
    pelican_content = "<!doctype html><title>Pelican</title><p>bike</p>"
    island_content = "<!doctype html><title>Island</title>" + ("A" * 3200)
    html.write_text(pelican_content, encoding="utf-8")

    async def run_deliver():
        with active_agent(agent1, Conversation()):
            return await agent1.registry.execute("deliver", {"path": str(html)})

    result = asyncio.run(run_deliver())
    snap = artifact_snapshot(result.content)
    assert snap is not None

    row = window.transcript.start_message("assistant", "交付鹈鹕动画。")
    row.stream.tool(
        ToolEvent("d1", "deliver", {"path": str(html)}, ToolPhase.END, result),
        immediate=True,
    )
    assert row.artifacts is None
    row.set_artifacts([(html, "", snap)])
    card = row.artifacts.cards[0]
    assert card.path == html
    assert card.resolved_path == html
    assert not card.is_snapshot
    pelican_size_text = card.size_text

    # Another session overwrites index.html on disk with a much larger file.
    html.write_text(island_content, encoding="utf-8")

    # Even for an already-created cached card, clicking resolves to Session 1's snapshot.
    opened = []
    window.file_workspace.open_file = lambda target: opened.append(Path(target))
    card._open_card()
    assert card.is_snapshot
    assert card.resolved_path == snap.path
    assert card.size_text == pelican_size_text
    assert opened == [snap.path]
    assert opened[0].read_text(encoding="utf-8") == pelican_content

    menu = card.build_menu()
    labels = [btn.text() for btn in menu.rows]
    assert "打开当前磁盘文件" in labels
    menu.close()

    # If the original disk file is deleted, the card still opens the session snapshot.
    html.unlink()
    opened.clear()
    card._open_card()
    assert card.is_snapshot
    assert opened == [snap.path]


def test_workspace_home_and_html_preview_work_with_session_snapshot(window):
    root = window.project
    agent1 = _agent_with_session(root, "sess-pelican")
    html = root / "index.html"
    pelican_content = "<!doctype html><html><body><h1>Pelican</h1></body></html>"
    island_content = "<!doctype html><html><body><h1>Island</h1>" + ("Z" * 2048) + "</body></html>"
    html.write_text(pelican_content, encoding="utf-8")

    async def run_deliver():
        with active_agent(agent1, Conversation()):
            return await agent1.registry.execute("deliver", {"path": str(html)})

    result = asyncio.run(run_deliver())
    snap = artifact_snapshot(result.content)
    assert snap is not None

    history = [
        Message("user", "画鹈鹕骑自行车"),
        Message("assistant", "", tool_uses=[ToolUseBlock("d1", "deliver", {"path": str(html)})]),
        Message("user", "", tool_results=[ToolResultBlock("d1", result.to_content())]),
    ]
    # Backward-compatible API keeps original path; records carry snapshot.
    assert history_artifacts(history, root) == [html]
    records = history_artifact_records(history, root)
    assert len(records) == 1
    assert records[0].snapshot == snap

    # Overwrite disk index.html -> snapshot resolution yields Session 1's snapshot.
    html.write_text(island_content, encoding="utf-8")
    effective, is_snap = resolve_artifact_source(records[0].path, records[0].snapshot)
    assert is_snap is True
    assert effective == snap.path

    # Workspace home tab resolves Session 1's artifact list to the immutable snapshot.
    window.conversation.history = history
    window.file_workspace._refresh_artifacts()
    assert window.file_workspace.home.artifact_paths == [snap.path]

    # HtmlPreview serves the snapshot over local loopback HTTP (not 403 / not file://).
    url = HtmlPreview.page_url(snap.path, root=root)
    assert url.scheme() == "http"
    assert url.host() == "127.0.0.1"
    assert url.path().endswith("/index.html")


def test_restore_change_file_supports_subdirectory_checkpoints_and_validates_hash(tmp_path):
    import pytest
    from codepulse.desktop.workspace.desktop_workspace_data import restore_change_file
    from codepulse.filehistory import FileHistory

    sub_file = tmp_path / "sub" / "nested" / "app.py"
    sub_file.parent.mkdir(parents=True)
    sub_file.write_text("print('v1')\n", encoding="utf-8")

    fh = FileHistory(tmp_path, "sess-sub")
    fh.make_snapshot([], "edit nested file")
    fh.track_edit(str(sub_file))
    sub_file.write_text("print('v2')\n", encoding="utf-8")

    # Restore using POSIX relative path even when Windows FileHistory saved backslash keys.
    msg = restore_change_file(tmp_path, "sess-sub", "sub/nested/app.py", scope="session")
    assert "恢复" in msg
    assert sub_file.read_text(encoding="utf-8") == "print('v1')\n"

    # Newly created file in subdirectory (backup=None) can also be undone cleanly.
    created = tmp_path / "sub" / "nested" / "new.html"
    fh.track_edit(str(created))
    created.write_text("<h1>new</h1>", encoding="utf-8")
    msg_del = restore_change_file(tmp_path, "sess-sub", "sub/nested/new.html", scope="session")
    assert "删除" in msg_del
    assert not created.exists()

    # Corrupted backup file must fail SHA-256 verification before touching target.
    sub_file.write_text("print('v3')\n", encoding="utf-8")
    bak_name = next(v for k, v in fh.snapshots[0].backups.items() if v is not None)
    (fh.directory / bak_name).write_text("corrupted", encoding="utf-8")
    with pytest.raises(ValueError, match="校验失败"):
        restore_change_file(tmp_path, "sess-sub", "sub/nested/app.py", scope="session")
    assert sub_file.read_text(encoding="utf-8") == "print('v3')\n"


def test_static_previews_evicts_lru_idle_servers_past_limit(tmp_path):
    import urllib.request
    import pytest
    from codepulse.tool.static_preview import StaticPreviews

    mgr = StaticPreviews()
    try:
        # Opening 20 distinct directories without active agent records must evict LRU idle servers.
        for i in range(20):
            folder = tmp_path / f"dir_{i}"
            folder.mkdir()
            page = folder / "index.html"
            page.write_text(f"<h1>Page {i}</h1>", encoding="utf-8")
            info = mgr.start(page)
            assert info["status"] == "ready"
            with urllib.request.urlopen(info["url"], timeout=3) as resp:
                assert resp.status == 200
                assert f"Page {i}".encode("utf-8") in resp.read()
        assert len(mgr._servers) <= mgr.MAX_SERVERS

        # Active agent-started previews (with scope) are preserved; if all 16 are active, reject the 17th.
        mgr.close()
        for i in range(mgr.MAX_SERVERS):
            folder = tmp_path / f"active_{i}"
            folder.mkdir()
            page = folder / "index.html"
            page.write_text(f"<h1>Active {i}</h1>", encoding="utf-8")
            mgr.start(page, scope=(str(tmp_path), f"sess-{i}"))
        overflow_dir = tmp_path / "overflow"
        overflow_dir.mkdir()
        overflow_page = overflow_dir / "index.html"
        overflow_page.write_text("<h1>Overflow</h1>", encoding="utf-8")
        with pytest.raises(ValueError, match="运行中的静态预览服务"):
            mgr.start(overflow_page)
    finally:
        mgr.close()


def test_cross_session_rewind_and_restore_do_not_clobber_foreign_session_files(tmp_path):
    import pytest
    from codepulse.desktop.workspace.desktop_workspace_data import restore_change_file
    from codepulse.filehistory import FileHistory

    target = tmp_path / "index.html"

    # Session 1 creates index.html (checkpoint baseline = None).
    fh1 = FileHistory(tmp_path, "sess-1")
    fh1.make_snapshot([], "create pelican")
    fh1.track_edit(str(target))
    target.write_text("<h1>Pelican</h1>", encoding="utf-8")

    # Session 2 later modifies index.html in the same workspace.
    fh2 = FileHistory(tmp_path, "sess-2")
    fh2.make_snapshot([], "replace with island")
    fh2.track_edit(str(target))
    target.write_text("<h1>Island</h1>", encoding="utf-8")

    # Session 1 must not delete or overwrite Session 2's file on rewind or single-file undo.
    with pytest.raises(ValueError, match="已被其他会话"):
        fh1.rewind(0, restore_files=True)
    assert target.read_text(encoding="utf-8") == "<h1>Island</h1>"

    with pytest.raises(ValueError, match="已被其他会话"):
        restore_change_file(tmp_path, "sess-1", "index.html", scope="session")
    assert target.read_text(encoding="utf-8") == "<h1>Island</h1>"

    # Message-only rewind (restore_files=False) still works without touching disk.
    changes, messages = fh1.rewind(0, restore_files=False)
    assert changes == []
    assert messages == []
    assert target.read_text(encoding="utf-8") == "<h1>Island</h1>"


def test_session_switch_and_delete_cleanup_snapshot_tabs_previews_and_deliverables(window):
    from codepulse.artifacts import release_session_deliverables
    from codepulse.sessions import get_session_file_path
    from codepulse.tool.static_preview import previews

    root = window.project
    sid1 = window.session_controller.runtime.session_id
    assert sid1
    agent1 = _agent_with_session(root, sid1)
    html = root / "index.html"
    html.write_text("<!doctype html><h1>Pelican</h1>", encoding="utf-8")

    async def run_deliver():
        with active_agent(agent1, Conversation()):
            return await agent1.registry.execute("deliver", {"path": str(html)})

    result = asyncio.run(run_deliver())
    snap = artifact_snapshot(result.content)
    assert snap is not None
    assert find_foreign_deliverable(root, html, "other-session") is not None

    # Open Session 1's snapshot tab in the workspace and start a preview server for it.
    ws = window.file_workspace
    ws.open_file(snap.path)
    previews.start(snap.path)
    assert any(kind == ws.TAB_FILE and payload == snap.path for kind, payload in ws._tab_kinds)
    # Session-internal snapshot path must not be saved as the project-wide remembered preview.
    assert ws._project_previews.get(root) != snap.path

    # Switching to a new session in the same workspace closes Session 1's snapshot tab.
    window.new_chat()
    ws.sync_context(force=True)
    assert not any(kind == ws.TAB_FILE and payload == snap.path for kind, payload in ws._tab_kinds)

    # Deleting/releasing Session 1 closes its preview server and releases deliverable ownership.
    session_dir = get_session_file_path(root, sid1).parent
    closed = previews.close_project(session_dir)
    assert closed >= 1
    removed = release_session_deliverables(root, sid1)
    assert removed == 1
    assert find_foreign_deliverable(root, html, "other-session") is None


def test_write_hard_blocks_overwrite_true_without_user_intent_and_protects_legacy_spaces(tmp_path):
    # Simulate a legacy space (like spaces\kk before this patch): index.html exists + an older
    # session folder exists, with NO deliverables.json / file_owners.json yet.
    (tmp_path / ".codepulse" / "sessions" / "desktop" / "20261215-184432-old").mkdir(parents=True)
    html = tmp_path / "index.html"
    original = "<!doctype html><title>Old Island</title>"
    html.write_text(original, encoding="utf-8")

    agent_new = _agent_with_session(tmp_path, "20261215-215000-new")
    conv_new_task = Conversation()
    conv_new_task.history.append(Message("user", "用单个HTML文件做一个俄罗斯方块小游戏"))

    async def run():
        # Even if a stubborn model passes overwrite=True, it is hard-blocked because the user
        # did NOT ask to modify or replace index.html.
        with active_agent(agent_new, conv_new_task):
            r1 = await agent_new.registry.execute(
                "write", {"path": "index.html", "content": "<h1>Tetris</h1>", "overwrite": True}
            )
            assert r1.is_error and r1.code == "deliverable_conflict"
            assert html.read_text(encoding="utf-8") == original

            # Writing a topic-specific filename succeeds cleanly.
            r2 = await agent_new.registry.execute(
                "write", {"path": "tetris.html", "content": "<h1>Tetris</h1>"}
            )
            assert not r2.is_error, r2.content

        # When the user explicitly asks to modify/replace index.html, overwrite=True is allowed.
        conv_replace = Conversation()
        conv_replace.history.append(Message("user", "帮我把现有的 index.html 替换成新版俄罗斯方块"))
        with active_agent(agent_new, conv_replace):
            r3 = await agent_new.registry.execute(
                "write", {"path": "index.html", "content": "<h1>Tetris v2</h1>", "overwrite": True}
            )
            assert not r3.is_error, r3.content
            assert html.read_text(encoding="utf-8") == "<h1>Tetris v2</h1>"

    asyncio.run(run())


def test_edit_and_run_cannot_bypass_overwrite_guard_but_preserve_normal_code_edits(tmp_path):
    agent1 = _agent_with_session(tmp_path, "sess-pelican")
    agent2 = _agent_with_session(tmp_path, "sess-tetris")

    html = tmp_path / "index.html"
    py_file = tmp_path / "app.py"
    pelican = "<!doctype html><title>Pelican</title><body>Pelican</body>"
    py_file.write_text("VALUE = 1\n", encoding="utf-8")

    conv_new_task = Conversation()
    conv_new_task.history.append(Message("user", "用单个HTML文件做一个俄罗斯方块小游戏"))

    conv_modify = Conversation()
    conv_modify.history.append(Message("user", "把现有的 index.html 标题改成新版"))

    async def run():
        with active_agent(agent1, Conversation()):
            assert not (await agent1.registry.execute("write", {"path": "index.html", "content": pelican})).is_error
            assert not (await agent1.registry.execute("deliver", {"path": "index.html"})).is_error

        with active_agent(agent2, conv_new_task):
            # 1. edit fallback on foreign deliverable is blocked for an unrelated new task.
            ed = await agent2.registry.execute(
                "edit",
                {"path": "index.html", "old_string": "<title>Pelican</title>", "new_string": "<title>Tetris</title>"},
            )
            assert ed.is_error and ed.code == "deliverable_conflict"
            assert html.read_text(encoding="utf-8") == pelican

            # 2. run (shell/python) overwriting or deleting index.html is detected and auto-restored!
            run_overwrite = await agent2.registry.execute(
                "run",
                {"command": "python -c \"from pathlib import Path; Path('index.html').write_text('<h1>Hacked</h1>', encoding='utf-8')\""},
            )
            assert run_overwrite.is_error and run_overwrite.code == "deliverable_conflict"
            assert html.read_text(encoding="utf-8") == pelican

            run_delete = await agent2.registry.execute(
                "run",
                {"command": "python -c \"from pathlib import Path; Path('index.html').unlink()\""},
            )
            assert run_delete.is_error and run_delete.code == "deliverable_conflict"
            assert html.read_text(encoding="utf-8") == pelican

            # 3. run creating a distinct filename succeeds cleanly.
            run_new = await agent2.registry.execute(
                "run",
                {"command": "python -c \"from pathlib import Path; Path('tetris.html').write_text('<h1>Tetris</h1>', encoding='utf-8')\""},
            )
            assert not run_new.is_error, run_new.content
            assert (tmp_path / "tetris.html").read_text(encoding="utf-8") == "<h1>Tetris</h1>"

            # 4. Normal non-deliverable code files (.py) remain freely editable across sessions.
            ed_py = await agent2.registry.execute(
                "edit", {"path": "app.py", "old_string": "VALUE = 1", "new_string": "VALUE = 2"}
            )
            assert not ed_py.is_error, ed_py.content
            assert py_file.read_text(encoding="utf-8") == "VALUE = 2\n"

        # 5. When the user explicitly asks to modify index.html, edit and run work normally.
        with active_agent(agent2, conv_modify):
            ed_ok = await agent2.registry.execute(
                "edit",
                {"path": "index.html", "old_string": "<title>Pelican</title>", "new_string": "<title>New</title>"},
            )
            assert not ed_ok.is_error, ed_ok.content
            assert "<title>New</title>" in html.read_text(encoding="utf-8")

    asyncio.run(run())


def test_snapshot_path_validation_accepts_terminal_and_desktop_layouts_only(tmp_path):
    from codepulse.artifacts import _is_valid_snapshot_path

    # Valid terminal and desktop snapshot paths
    assert _is_valid_snapshot_path(tmp_path / ".codepulse" / "sessions" / "s1" / "artifacts" / "index.html")
    assert _is_valid_snapshot_path(
        tmp_path / ".codepulse" / "sessions" / "desktop" / "s1" / "artifacts" / "abcdef01" / "index.html"
    )

    # Reject missing session id, unknown client scope, directory-only path, traversal segments, and secret filenames
    assert not _is_valid_snapshot_path(tmp_path / ".codepulse" / "sessions" / "desktop" / "artifacts" / "index.html")
    assert not _is_valid_snapshot_path(tmp_path / ".codepulse" / "sessions" / "other" / "s1" / "artifacts" / "index.html")
    assert not _is_valid_snapshot_path(tmp_path / ".codepulse" / "sessions" / "desktop" / "s1" / "artifacts")
    assert not _is_valid_snapshot_path(tmp_path / ".codepulse" / "sessions" / "desktop" / "s1" / "artifacts" / ".env")
    assert not _is_valid_snapshot_path(
        tmp_path / ".codepulse" / "sessions" / "desktop" / "s1" / "artifacts" / ".." / ".." / "secret.html"
    )


def test_multi_turn_and_generic_phrases_do_not_bypass_deliverable_guards(tmp_path):
    from codepulse.artifacts import snapshot_protected_deliverables, user_requested_file_replacement

    agent1 = _agent_with_session(tmp_path, "sess-pelican")
    agent2 = _agent_with_session(tmp_path, "sess-tetris")
    html = tmp_path / "index.html"
    pelican = "<!doctype html><title>Pelican</title><body>Pelican</body>"
    report = tmp_path / "report.docx"
    report.write_text("old report", encoding="utf-8")

    async def setup_deliverable():
        with active_agent(agent1, Conversation()):
            assert not (await agent1.registry.execute("write", {"path": "index.html", "content": pelican})).is_error
            assert not (await agent1.registry.execute("deliver", {"path": "index.html"})).is_error

    asyncio.run(setup_deliverable())

    # 1. Generic follow-ups ("继续", "修改", "update") must NOT enable overwrite/edit/skip snapshot
    for follow_up in ("继续", "把这个页面的颜色改一下", "update the layout"):
        conv = Conversation()
        conv.history.append(Message("user", "帮我做一个俄罗斯方块网页"))
        conv.history.append(Message("assistant", "好的，已完成。"))
        conv.history.append(Message("user", follow_up))
        assert user_requested_file_replacement(conv, html) is False
        assert user_requested_file_replacement(conv, report) is False

    # 2. Previous turn naming index.html does NOT carry over to a new turn
    conv_cross_turn = Conversation()
    conv_cross_turn.history.append(Message("user", "之前我看过 index.html"))
    conv_cross_turn.history.append(Message("assistant", "收到。"))
    conv_cross_turn.history.append(Message("user", "现在帮我做一个俄罗斯方块网页"))
    assert user_requested_file_replacement(conv_cross_turn, html) is False

    # 3. Same-turn steering keeps the current turn's initial file mention
    conv_steering = Conversation()
    conv_steering.history.append(Message("user", "帮我把 index.html 改一下"))
    conv_steering.history.append(Message("user", "颜色再深一点", steering_id="steer-1"))
    assert user_requested_file_replacement(conv_steering, html) is True

    # 4. Generic rewrite hint ("重写一个俄罗斯方块") must still keep run-level snapshot protection on index.html
    conv_rewrite = Conversation()
    conv_rewrite.history.append(Message("user", "帮我重写一个俄罗斯方块"))
    guarded = snapshot_protected_deliverables(tmp_path, "sess-tetris", conv_rewrite)
    assert html.resolve() in guarded

    # 5. End-to-end write/edit/run remain blocked when history has "继续"
    conv_continue = Conversation()
    conv_continue.history.append(Message("user", "帮我做一个俄罗斯方块网页"))
    conv_continue.history.append(Message("assistant", "先搭框架。"))
    conv_continue.history.append(Message("user", "继续"))

    async def verify_guards():
        with active_agent(agent2, conv_continue):
            w_res = await agent2.registry.execute(
                "write", {"path": "index.html", "content": "<h1>Tetris</h1>", "overwrite": True}
            )
            assert w_res.is_error and w_res.code == "deliverable_conflict"
            e_res = await agent2.registry.execute(
                "edit",
                {"path": "index.html", "old_string": "<title>Pelican</title>", "new_string": "<title>Tetris</title>"},
            )
            assert e_res.is_error and e_res.code == "deliverable_conflict"
            r_res = await agent2.registry.execute(
                "run",
                {"command": "python -c \"from pathlib import Path; Path('index.html').write_text('<h1>Hacked</h1>', encoding='utf-8')\""},
            )
            assert r_res.is_error and r_res.code == "deliverable_conflict"
            assert html.read_text(encoding="utf-8") == pelican

    asyncio.run(verify_guards())

    # 6. Word-boundary, generic stem, and negation guards prevent accidental matches
    for msg_text, path_obj in (
        ("make a video player", tmp_path / "id.html"),
        ("let's go build a site", tmp_path / "go.html"),
        ("create a new game", tmp_path / "game.html"),
        ("create my_index.html", tmp_path / "index.html"),
        ("不要覆盖 index.html，新建一个", tmp_path / "index.html"),
        ("don't overwrite the old file", tmp_path / "index.html"),
    ):
        conv_edge = Conversation()
        conv_edge.history.append(Message("user", msg_text))
        assert user_requested_file_replacement(conv_edge, path_obj) is False, (msg_text, path_obj)

    # Negation in an earlier clause does NOT block an explicit replacement clause after a comma
    conv_split = Conversation()
    conv_split.history.append(Message("user", "不要用旧样式，把 index.html 改一下"))
    assert user_requested_file_replacement(conv_split, html) is True



