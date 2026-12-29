"""Runtime pruning and external desktop.ini removal sync for registered spaces."""
from __future__ import annotations

import os
import shutil
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QSettings
from PySide6.QtWidgets import QApplication

from codepulse.conversation import Conversation
from codepulse.desktop import desktop_glass
from codepulse.session import projects as projects_mod
from codepulse.session.projects import ProjectRegistry, ProjectView
from codepulse.sessions import save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="offline", context_window=200_000)]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    root = tmp_path / "home-space"
    root.mkdir()
    client = desktop_glass.SilverDesktopApp(root)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _make_ini(path):
    settings = QSettings(str(path), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    return settings


def _bump_ini(path, mutate):
    """Simulate an external writer updating desktop.ini with a distinct mtime_ns."""
    before = path.stat().st_mtime_ns if path.exists() else 0
    writer = _make_ini(path)
    mutate(writer)
    writer.sync()
    del writer
    # Ensure mtime_ns changes even on coarse filesystem timestamp updates.
    after = path.stat().st_mtime_ns
    if after <= before:
        os.utime(path, ns=(before + 1_000_000, before + 1_000_000))


def test_prune_missing_mutates_in_place_without_blacklisting(tmp_path):
    ini = tmp_path / "desktop.ini"
    space_a = tmp_path / "space-a"
    space_b = tmp_path / "space-b"
    space_a.mkdir()
    space_b.mkdir()
    settings = _make_ini(ini)
    settings.setValue("projects/paths", [str(space_a), str(space_b)])
    settings.sync()

    registry = ProjectRegistry(settings, space_a)
    alias = registry.paths
    registry.views[space_b] = ProjectView(Conversation(), "s1", "title")

    shutil.rmtree(space_b)
    pruned = registry.prune_missing()

    assert pruned == [space_b.resolve()]
    assert registry.paths is alias
    assert registry.paths == [space_a.resolve()]
    assert space_b.resolve() not in registry.views
    assert not registry.is_removed(space_b)

    # Recreating/restoring the folder allows re-adding it cleanly.
    space_b.mkdir()
    registry.add(space_b)
    assert space_b.resolve() in registry.paths
    assert not registry.is_removed(space_b)


def test_prune_missing_keeps_protected_and_transient_os_error_paths(tmp_path, monkeypatch):
    ini = tmp_path / "desktop.ini"
    space_a = tmp_path / "space-a"
    space_b = tmp_path / "space-b"
    space_c = tmp_path / "space-c"
    for p in (space_a, space_b, space_c):
        p.mkdir()
    settings = _make_ini(ini)
    registry = ProjectRegistry(settings, space_a)
    registry.add(space_b)
    registry.add(space_c)
    registry.persist(sync=True)

    shutil.rmtree(space_b)
    real_stat = os.stat

    def flaky_stat(target, *args, **kwargs):
        if str(target).casefold().endswith(str(space_c).casefold()):
            raise PermissionError("temporary network denial")
        return real_stat(target, *args, **kwargs)

    monkeypatch.setattr(projects_mod.os, "stat", flaky_stat)
    pruned = registry.prune_missing(keep=[space_b])
    assert pruned == []
    assert registry.paths == [space_a.resolve(), space_b.resolve(), space_c.resolve()]

    # Once protection is lifted, space_b is pruned while space_c remains safe.
    pruned = registry.prune_missing()
    assert pruned == [space_b.resolve()]
    assert registry.paths == [space_a.resolve(), space_c.resolve()]


def test_external_ini_removal_syncs_without_clobbering_local_or_concurrent_adds(tmp_path):
    ini = tmp_path / "desktop.ini"
    space_a = tmp_path / "space-a"
    space_b = tmp_path / "space-b"
    space_local = tmp_path / "space-local"
    space_other = tmp_path / "space-other"
    for p in (space_a, space_b, space_local, space_other):
        p.mkdir()

    settings = _make_ini(ini)
    settings.setValue("projects/paths", [str(space_a), str(space_b)])
    settings.sync()

    registry = ProjectRegistry(settings, space_a)
    # Add locally without flushing yet.
    registry.add(space_local)

    # Another window removes space_b and adds space_other on disk.
    _bump_ini(ini, lambda w: w.setValue("projects/paths", [str(space_a), str(space_other)]))

    pruned = registry.prune_missing()
    assert pruned == [space_b.resolve()]
    assert registry.paths == [space_a.resolve(), space_local.resolve()]
    assert not registry.is_removed(space_b)

    # When no local dirty change exists, pure external removal does not rewrite
    # projects/paths and therefore preserves the other window's space_other.
    registry.persist(sync=True)
    registry2 = ProjectRegistry(_make_ini(ini), space_a)
    _bump_ini(
        ini,
        lambda w: (
            w.setValue("projects/paths", [str(space_a), str(space_other)]),
            w.setValue("projects/removed", [str(space_local.resolve())]),
        ),
    )
    pruned2 = registry2.prune_missing()
    assert pruned2 == [space_local.resolve()]
    assert registry2.is_removed(space_local)
    assert registry2.persist(sync=False) is False
    on_disk = _make_ini(ini).value("projects/paths", [])
    assert str(space_other) in (on_disk if isinstance(on_disk, list) else [on_disk])


def test_persist_handles_single_item_qsettings_string_without_redundant_write(tmp_path):
    ini = tmp_path / "desktop.ini"
    space_a = tmp_path / "space-a"
    space_a.mkdir()
    escaped = str(space_a.resolve()).replace("\\", "\\\\")
    ini.write_text(f"[projects]\npaths={escaped}\n", encoding="utf-8")

    settings = _make_ini(ini)
    raw = settings.value("projects/paths", [])
    assert isinstance(raw, str)
    registry = ProjectRegistry(settings, space_a)
    assert registry.persist(sync=False) is False


def test_sidebar_prunes_deleted_space_immediately_on_refresh(window, tmp_path):
    peer = tmp_path / "temp-test-space"
    peer.mkdir()
    conv = Conversation()
    conv.add_user("临时测试会话")
    save_session(str(peer), "temp-chat", conv, title="临时测试")

    window.project_registry.add(peer)
    window.sidebar_navigation.expanded.add(peer.resolve())
    window.sidebar_navigation.show_all.add(peer.resolve())
    window._refresh_sessions()
    QApplication.processEvents()

    assert peer.resolve() in window.project_paths
    assert peer.resolve() in window.project_buttons
    assert "2" in window.projects_heading.text()

    shutil.rmtree(peer)
    window._refresh_sessions()
    QApplication.processEvents()

    assert peer.resolve() not in window.project_paths
    assert peer.resolve() not in window.project_buttons
    assert peer.resolve() not in window.sidebar_navigation.expanded
    assert peer.resolve() not in window.sidebar_navigation.show_all
    assert peer.resolve() not in window.conversation_view._project_metas_cache
    assert window.projects_heading.text() == "空间 (1)"
    assert not window.project_registry.is_removed(peer)

    # Flushed setting no longer contains the deleted space.
    window._settings.sync()
    saved = window._settings.value("projects/paths", [])
    saved_list = [saved] if isinstance(saved, str) else list(saved or [])
    assert str(peer.resolve()) not in saved_list


def test_window_activate_prunes_externally_deleted_space_and_throttles(window, tmp_path, monkeypatch):
    peer = tmp_path / "explorer-deleted"
    peer.mkdir()
    window.project_registry.add(peer)
    window._refresh_sessions()
    assert peer.resolve() in window.project_buttons

    shutil.rmtree(peer)
    # Reset throttle clock to test deterministic activation reconciliation.
    window._project_switch._last_activate_reconcile = 0.0
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowActivate))
    QApplication.processEvents()
    assert peer.resolve() not in window.project_paths
    assert peer.resolve() not in window.project_buttons

    # Immediate second activation is throttled without redundant pruning scans.
    calls = []
    real_prune = window.project_registry.prune_missing

    def spy_prune(**kwargs):
        calls.append(kwargs)
        return real_prune(**kwargs)

    monkeypatch.setattr(window.project_registry, "prune_missing", spy_prune)
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowActivate))
    assert calls == []

    # After interval elapses, activation checks again.
    window._project_switch._last_activate_reconcile = time.monotonic() - 2.0
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowActivate))
    assert len(calls) == 1


def test_busy_space_is_protected_until_turn_finishes(window, tmp_path):
    active = window.project
    peer = tmp_path / "other-running"
    peer.mkdir()
    window.project_registry.add(peer)
    window._refresh_sessions()

    shutil.rmtree(peer)
    fake_run = SimpleNamespace(running=True, controller=SimpleNamespace(project=peer.resolve()))
    window.session_runs.runs[("bg", "1")] = fake_run
    try:
        window._refresh_sessions()
        assert peer.resolve() in window.project_paths
        assert active in window.project_paths

        fake_run.running = False
        window._refresh_sessions()
        assert peer.resolve() not in window.project_paths
    finally:
        window.session_runs.runs.pop(("bg", "1"), None)


def test_deleted_idle_active_space_keeps_transcript_and_never_recreates_on_switch(window, tmp_path):
    doomed = tmp_path / "doomed-active"
    doomed.mkdir()
    window._set_project(doomed, opened=True, silent=True)
    window.conversation.add_user("删掉这个目录")
    window.conversation.add_assistant("已删除，你仍可查看本次结果。")
    window.total_input_tokens = 123
    window.session_id = "ephemeral-sid"
    window.session_controller.session_id = "ephemeral-sid"
    window._flush_persistence()
    window.session_controller.close()
    assert window.session_controller.writer is None
    window._refresh_sessions()
    assert doomed.resolve() in window.project_paths
    # Let the sidebar's background meta-warm worker finish reading doomed's archive before simulating external removal.
    view = window.conversation_view
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        QApplication.processEvents()
        with view._meta_warm_lock:
            idle = not view._meta_warm_active and not view._meta_warm_pending
        if idle:
            break
        time.sleep(0.01)

    shutil.rmtree(doomed)
    window._refresh_sessions()
    assert doomed.resolve() not in window.project_paths
    assert doomed.resolve() not in window.project_buttons
    # Transcript stays visible while the user reads the reply.
    assert window.project == doomed.resolve()
    assert len(window.conversation.history) == 2

    # Switching away, persisting usage, and clicking new task never recreate doomed/.
    window._persist_usage()
    assert not doomed.exists()
    window.clear_project_selection(restore_view=False)
    assert window.project == window._general_project
    assert not doomed.exists()


def test_new_chat_on_deleted_active_space_switches_to_general_without_recreating(window, tmp_path):
    doomed = tmp_path / "doomed-new-chat"
    doomed.mkdir()
    window._set_project(doomed, opened=True, silent=True)
    window.session_controller.close()
    shutil.rmtree(doomed)
    window._refresh_sessions()
    assert doomed.resolve() not in window.project_paths

    window.sidebar_navigation.new_chat()
    assert window.project == window._general_project
    assert not doomed.exists()


def test_stale_project_click_and_pickers_reconcile_missing_spaces(window, tmp_path):
    peer = tmp_path / "stale-picker"
    peer.mkdir()
    window.project_registry.add(peer)
    window._refresh_sessions()
    shutil.rmtree(peer)

    entries = window._workspace_entries()
    assert all(path != peer.resolve() for path, _ in entries)
    assert peer.resolve() not in window.project_paths

    peer2 = tmp_path / "stale-click"
    peer2.mkdir()
    window.project_registry.add(peer2)
    window._refresh_sessions()
    shutil.rmtree(peer2)
    window._set_project(peer2, opened=True)
    assert peer2.resolve() not in window.project_paths
    assert peer2.resolve() not in window.project_buttons
