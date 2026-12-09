"""Regression tests for bugs fixed during the CodePulse full-project audit."""
from __future__ import annotations

import asyncio
import json
import os
import re
from types import SimpleNamespace

import httpx
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.agent.agent_worktree import run_in_worktree
from codepulse.agent.repair_guard import RepairGuard
from codepulse.media.comfyui_presets import prepare_memory, profile_settings
from codepulse.compact.manager import ContextManager
from codepulse.compact.recovery import build_recovery_attachment
from codepulse.compact.state import RecoveryState
from codepulse.config import ConfigError, ProviderConfig
from codepulse.conversation import Conversation
from codepulse.desktop.chat.desktop_clarification import ClarificationCard
from codepulse.desktop.chat.desktop_image_strip import ImageThumb, ImageViewSource
from codepulse.desktop.settings.desktop_mcp_settings import McpToolsSection
from codepulse.desktop.settings.desktop_model_catalog_picker import ModelPickerDialog
from codepulse.desktop.settings.desktop_provider_editor import ProviderEditor
from codepulse.desktop.settings.desktop_settings_style import (
    DARK_PALETTE,
    LIGHT_PALETTE,
    _TOKEN_ROLES,
    stylesheet,
)
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.settings.desktop_wallpaper_picker import build_wallpaper_section
from codepulse.desktop.shell.desktop_navigation_resize import NavigationResizeHandle
from codepulse.desktop.shell.desktop_shortcuts import ShortcutsDialog
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.glass import PromptEdit
from codepulse.glass.controls import ConnectorPanel, SkillPanel, _owner_panel
from codepulse.llm import StreamEnd, TextDelta
from codepulse.permission import PermissionEngine
from codepulse.permission.persist import forget_local_directory
from codepulse.sessions import export_session, new_session_id, save_session
from codepulse.skills import ActiveSkills, Catalog as SkillCatalog, Skill, SkillMeta, SkillSource
from codepulse.skills.executor import Executor as SkillExecutor
from codepulse.tool import new_default_registry
from codepulse.worktree.setup import MAX_INCLUDE_FILES, _copy_included_ignored


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


def test_settings_palette_and_token_roles_resolve_all_tokens():
    for palette in (LIGHT_PALETTE, DARK_PALETTE):
        rendered = stylesheet(palette)
        assert not re.search(r"@[a-z_]+", rendered), "Unresolved @token left in stylesheet"
    assert _TOKEN_ROLES["warning"] == "warning"
    assert _TOKEN_ROLES["warning_soft"] == "warning_soft"
    assert _TOKEN_ROLES["danger_soft"] == "danger_bg"
    assert _TOKEN_ROLES["accent_soft"] == "accent_soft"


def test_settings_switch_dark_theme_uses_theme_text_knob(qapp, monkeypatch):
    from codepulse.desktop.settings import desktop_settings_widgets as widgets

    dark_palette = dict(DARK_PALETTE, page="#101010", text="#e8e8e8", border="#444444")
    monkeypatch.setattr(widgets, "palette", lambda: dark_palette)
    switch = SettingsSwitch()
    switch.setChecked(False)
    switch.show()
    QApplication.processEvents()
    image = switch.grab().toImage()
    # Unchecked knob center around x=11, y=13 should match theme text rather than hardcoded #ffffff.
    sample = image.pixelColor(round(11 * image.devicePixelRatio()), round(13 * image.devicePixelRatio()))
    assert abs(sample.red() - QColor("#e8e8e8").red()) <= 8
    switch.close()


def test_wallpaper_apply_failure_rolls_back_all_transform_fields(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QVBoxLayout

    from codepulse.desktop.settings import desktop_wallpaper_picker as wp

    picture = QPixmap(32, 32)
    picture.fill(QColor("#224466"))
    chosen = tmp_path / "picked.png"
    assert picture.save(str(chosen), "PNG")
    monkeypatch.setattr(wp.QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(chosen), ""))

    host = QWidget()
    layout = QVBoxLayout(host)

    def option(_parent, _title, widget, *_a, **_k):
        if isinstance(widget, QWidget):
            layout.addWidget(widget)
        return widget

    builder = SimpleNamespace(
        _background_selection="old.png",
        _background_fit="tile",
        _background_position="top-left",
        _background_zoom=1.75,
        _background_focus_x=0.25,
        _background_focus_y=0.75,
        _background_ready=lambda: False,
    )
    window = SimpleNamespace(background_image_path="old.png", _refresh_appearance_panel=lambda: None)
    build_wallpaper_section(
        layout,
        option=option,
        window=window,
        builder=builder,
        commit=lambda: False,
    )
    pick_btn = host.findChild(QWidget, "settingsWallpaperPick")
    assert pick_btn is not None
    pick_btn.click()
    assert builder._background_selection == "old.png"
    assert builder._background_fit == "tile"
    assert builder._background_position == "top-left"
    assert builder._background_zoom == 1.75
    assert (builder._background_focus_x, builder._background_focus_y) == (0.25, 0.75)
    host.close()


def test_mcp_set_enabled_notifies_with_save_success_prefix(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QVBoxLayout

    notices = []
    monkeypatch.setattr("codepulse.desktop.settings.desktop_mcp_settings.set_mcp_server_enabled", lambda *_a, **_k: True)
    host = QWidget()
    layout = QVBoxLayout(host)
    section = McpToolsSection(
        app_window=SimpleNamespace(project=str(tmp_path), user_config_path=tmp_path / "u.yaml",
                                   mcp_trust_path=tmp_path / "t.yaml"),
        page_layout=layout,
        make_section=lambda *_a, **_k: QWidget(),
        register_row=lambda *_a, **_k: None,
        rows_list=[],
        sections_list=[],
        notify=notices.append,
    )
    monkeypatch.setattr(section, "refresh", lambda: None)
    section.set_enabled({"name": "echo", "origin": "project"}, True)
    assert notices and notices[0].startswith("保存成功")
    host.close()


def test_model_picker_syncs_count_and_respects_filter_scope(qapp):
    dialog = ModelPickerDialog(None, candidates=["alpha-1", "alpha-2", "beta-1"])
    assert "3 / 3" in dialog._status.text()
    dialog._list.item(0).setCheckState(Qt.CheckState.Unchecked)
    assert "2 / 3" in dialog._status.text()
    dialog._list.item(0).setCheckState(Qt.CheckState.Checked)
    assert "3 / 3" in dialog._status.text()
    dialog._search.setText("beta")
    # Even when only 1 item is visible while 3 are checked total, denominator never falls below checked.
    assert "3 / 3" in dialog._status.text()
    assert "1 / 1" in dialog._status.text()
    dialog._search.setText("")
    for row in range(dialog._list.count()):
        dialog._list.item(row).setCheckState(Qt.CheckState.Unchecked)
    assert "0 / 3" in dialog._status.text()
    assert not dialog._accept_button.isEnabled()
    dialog.reject()
    dialog.deleteLater()


def test_provider_editor_token_limit_caps_excessive_values():
    assert ProviderEditor._token_limit("1000000", "上下文窗口") == 1_000_000
    with pytest.raises(ConfigError, match="不能超过"):
        ProviderEditor._token_limit("999999999999999", "上下文窗口")


def test_navigation_resize_preserves_qwidget_window_method(qapp):
    host = QWidget()
    host.navigation_sidebar = QWidget(host)
    host.window_bar = None
    handle = NavigationResizeHandle(host)
    assert handle.window() is host
    assert handle.host_window is host
    host.close()


def test_shortcuts_dialog_does_not_double_scale_fonts(qapp):
    previous = typography._ui_font_size
    try:
        typography.set_ui_font_size(18)
        dialog = ShortcutsDialog()
        match = re.search(r"font-size:\s*(\d+)px", dialog.search.styleSheet())
        assert match is not None
        assert int(match.group(1)) == typography.ui_px(13)
        dialog.close()
        dialog.deleteLater()
    finally:
        typography.set_ui_font_size(previous)


def test_image_thumb_clips_overlay_inside_rounded_frame(qapp):
    source = ImageViewSource(label="wide.png")
    source._pixmap = QPixmap(80, 20)
    source._pixmap.fill(QColor("#102030"))
    thumb = ImageThumb(source)
    thumb.more_count = 2
    dpr = thumb.devicePixelRatioF() or 1.0
    pm = QPixmap(round(thumb.width() * dpr), round(thumb.height() * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    thumb.render(pm, renderFlags=QWidget.RenderFlag.DrawChildren)
    img = pm.toImage()
    assert img.pixelColor(0, 0).alpha() == 0
    assert img.pixelColor(img.width() - 1, img.height() - 1).alpha() == 0
    thumb.deleteLater()


def test_clarification_card_ignores_update_submit_after_dispose(qapp):
    host = QWidget()
    host.stage = host
    host.input = PromptEdit(host)
    conv = Conversation()
    conv.add_assistant("question")
    host.conversation = conv
    host.session_controller = SimpleNamespace(identity="sess-1")
    question = SimpleNamespace(
        question="选择方案",
        missing_information="",
        reason="",
        options=[{"label": "A", "description": "", "value": "a"}],
    )
    card = ClarificationCard(host, question)
    card.submit_button.setEnabled(False)
    host.input.setPlainText("custom")
    card.dispose()
    card.submit_button.setEnabled(False)
    card.update_submit()
    assert not card.submit_button.isEnabled()
    host.close()


def test_prompt_edit_history_recall_respects_edge_and_cursor(qapp):
    box = PromptEdit()
    box.history = ["first\nsecond"]
    box.setPlainText("line1\nline2\nline3")
    cursor = box.textCursor()
    cursor.setPosition(len("line1\nli"))
    box.setTextCursor(cursor)
    QTest.keyClick(box, Qt.Key.Key_Up)
    # In the middle of a multiline draft, Up moves cursor instead of overwriting draft from history.
    assert box.toPlainText() == "line1\nline2\nline3"

    box.setPlainText("")
    QTest.keyClick(box, Qt.Key.Key_Up)
    assert box.toPlainText() == "first\nsecond"
    assert box.textCursor().position() == len("first\nsecond")
    box.deleteLater()


def test_skill_and_connector_panels_resolve_owning_panel_for_keyboard(qapp):
    skills = SkillPanel(None, [
        {"name": "alpha", "detail": "first", "callback": lambda *_: True},
        {"name": "beta", "detail": "second", "callback": lambda *_: True},
    ], 500)
    skills.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    skills.show()
    QApplication.processEvents()
    assert _owner_panel(skills.rows[0]) is skills
    skills.rows[0].setFocus()
    QTest.keyClick(skills.rows[0], Qt.Key.Key_Down)
    assert skills.keyboard_focus is True
    assert skills.rows[1].hasFocus()
    skills.close()

    connectors = ConnectorPanel(None, [
        {"name": "one", "detail": "stdio", "status": "已信任", "enabled": True, "tone": "muted",
         "origin": "project", "on_toggle": None, "on_edit": None},
        {"name": "two", "detail": "stdio", "status": "已信任", "enabled": True, "tone": "muted",
         "origin": "project", "on_toggle": None, "on_edit": None},
    ], 420)
    connectors.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    connectors.show()
    QApplication.processEvents()
    assert _owner_panel(connectors.rows[0]) is connectors
    connectors.rows[0].setFocus()
    QTest.keyClick(connectors.rows[0], Qt.Key.Key_Down)
    assert connectors.keyboard_focus is True
    assert connectors.rows[1].hasFocus()
    connectors.close()


@pytest.mark.skipif(os.name != "nt", reason="DPAPI only runs on Windows")
def test_dpapi_protection_frees_allocated_buffers():
    from codepulse.account.crypto import _WindowsDpapi

    dpapi = _WindowsDpapi()
    freed = []
    real_free = dpapi._kernel32.LocalFree

    def tracked_free(ptr):
        freed.append(ptr)
        return real_free(ptr)

    dpapi._kernel32.LocalFree = tracked_free
    sealed = dpapi.protect(b"audit-secret")
    opened = dpapi.unprotect(sealed)
    assert opened == b"audit-secret"
    assert len(freed) == 2 and all(freed)


def test_permission_engine_run_with_env_checks_scope(tmp_path):
    outside = tmp_path.parent / "outside-target.txt"
    engine = PermissionEngine(tmp_path, mode="acceptEdits", user_dir=tmp_path / "user")
    without_env = engine.check("run", {"command": f"rm {outside}"})
    with_env = engine.check("run", {"command": f"rm {outside}", "env": {"FOO": "1"}})
    assert with_env.effect == without_env.effect
    assert with_env.code == without_env.code


def test_forget_local_directory_is_idempotent_when_key_missing(tmp_path):
    target = forget_local_directory(tmp_path, str(tmp_path / "extra"))
    assert str(tmp_path) in str(target)


def test_worktree_setup_matches_patterns_before_capping_ignored_files(tmp_path, monkeypatch):
    (tmp_path / ".worktreeinclude").write_text(".env\n", encoding="utf-8")
    (tmp_path / ".env").write_text("KEY=val\n", encoding="utf-8")
    ignored = [f"node_modules/pkg-{i}.js" for i in range(MAX_INCLUDE_FILES + 5)] + [".env"]

    async def fake_list(_root, *, limit=MAX_INCLUDE_FILES):
        return ignored[:limit] if limit is not None else ignored

    monkeypatch.setattr("codepulse.worktree.setup.list_ignored_files", fake_list)
    dest = tmp_path / "wt"
    dest.mkdir()
    asyncio.run(_copy_included_ignored(tmp_path, dest, ()))
    assert (dest / ".env").read_text(encoding="utf-8") == "KEY=val\n"


def test_export_session_json_valid_with_quoted_secret(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    sid = new_session_id()
    conv = Conversation()
    conv.add_user('api_key=sk-1234567890"quoted"extra')
    save_session(str(project), sid, conv, title="quoted")
    out = tmp_path / "out.json"
    export_session(str(project), sid, out, format="json")
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert "sk-1234567890" not in json.dumps(doc, ensure_ascii=False)
    assert "export_note" in doc


def test_recovery_attachment_redacts_secrets():
    state = RecoveryState()
    state.record_file(".env.example", "OPENAI_API_KEY=sk-1234567890abcdefghijklmnop\n")
    attachment = build_recovery_attachment(state, [])
    assert "sk-1234567890abcdefghijklmnop" not in attachment
    assert "[redacted]" in attachment


def test_skill_executor_fork_full_calls_request_summary(tmp_path, monkeypatch):
    calls = []

    async def fake_request_summary(self, messages):
        calls.append(messages)
        return "summarized"

    monkeypatch.setattr(ContextManager, "request_summary", fake_request_summary)

    class Provider:
        name = model = "offline"
        context_window = 100_000

        async def stream(self, request):
            yield TextDelta("ok")
            yield StreamEnd()

    conv = Conversation()
    conv.add_user("hello context")
    executor = SkillExecutor(
        SkillCatalog(),
        ActiveSkills(),
        new_default_registry(tmp_path),
        None,
        lambda: "system",
        permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u"),
        provider_factory=lambda _cfg: Provider(),
    )
    ui = SimpleNamespace(
        lock_input=lambda: None,
        unlock_input=lambda: None,
        cwd=lambda: str(tmp_path),
        recent_messages=lambda n: conv.messages()[-n:],
        append_assistant_message=lambda _text: asyncio.sleep(0),
    )
    skill = Skill(SkillMeta("demo", "d", mode="fork", fork_context="full"), "run", str(tmp_path), SkillSource.USER)
    asyncio.run(executor._run_fork(ui, skill, ""))
    assert len(calls) == 1 and isinstance(calls[0], list) and calls[0][0].content == "hello context"


@pytest.mark.parametrize("media", ["video", "视频"])
def test_comfyui_prepare_memory_checks_both_video_labels(monkeypatch, media):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {"ram_free": 30 * 2**30}})
        if request.url.path == "/queue":
            return httpx.Response(200, json={"queue_running": [], "queue_pending": []})
        return httpx.Response(200)

    async def no_sleep(_):
        pass

    monkeypatch.setattr("codepulse.media.comfyui_presets.asyncio.sleep", no_sleep)

    async def run():
        async with httpx.AsyncClient(base_url="http://comfy", transport=httpx.MockTransport(handler)) as client:
            await prepare_memory(client, profile_settings("video"), media=media)

    asyncio.run(run())
    assert "/free" in calls


def test_repair_guard_applies_prefix_in_multi_file_goal(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("def ok(): pass\n", encoding="utf-8")
    (src / "b.py").write_text("def other(): pass\n", encoding="utf-8")
    guard = RepairGuard("修复 src/ 下的 a.py 里的 foo 函数，以及 b.py 里的 other 函数。", str(tmp_path))
    assert any(target.path == (src / "a.py").resolve() and target.name == "foo" for target in guard._state)
    guard.observe((str(src / "a.py"), "def ok(): pass\n"))
    guard.observe((str(src / "b.py"), "def other(): pass\n"))
    block = guard.block()
    assert block is not None and block.code == "missing_repair_target" and "foo" in block.content


def test_agent_worktree_does_not_wrap_cancelled_error(tmp_path):
    class FakeManager:
        async def auto_cleanup(self, _name):
            return SimpleNamespace(kept=True, path=str(tmp_path), branch="wt-branch")

    class CancellingAgent:
        async def run_to_completion(self, _conv, _task, _events):
            raise asyncio.CancelledError()

    worktree = SimpleNamespace(path=str(tmp_path))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_in_worktree(FakeManager(), "wt", worktree, CancellingAgent(), Conversation(), "task"))


def test_tightened_appearance_and_image_bounds():
    from codepulse.font_catalog import CHAT_FONT_BOUNDS
    from codepulse.media.image_generation import MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, MIN_IMAGE_SIDE, validate_size
    from codepulse.preferences import APPEARANCE_BOUNDS, preferences_from_mapping

    assert CHAT_FONT_BOUNDS == (13, 18)
    assert APPEARANCE_BOUNDS["chat_font_size"] == (13, 18)
    assert APPEARANCE_BOUNDS["scrollbar_width"] == (6, 16)
    clamped_high = preferences_from_mapping({"chat_font_size": 99, "scrollbar_width": 99}, provider_count=1)
    clamped_low = preferences_from_mapping({"chat_font_size": 4, "scrollbar_width": 1}, provider_count=1)
    assert (clamped_high.chat_font_size, clamped_high.scrollbar_width) == (18, 16)
    assert (clamped_low.chat_font_size, clamped_low.scrollbar_width) == (13, 6)

    assert (MIN_IMAGE_SIDE, MAX_IMAGE_SIDE, MAX_IMAGE_PIXELS) == (64, 4096, 40_000_000)
    validate_size("1024x1024")
    for bad in ("32x32", "9999x9999", "5000x1024"):
        with pytest.raises(ConfigError):
            validate_size(bad)


def test_tightened_comfyui_defaults_and_limits():
    from codepulse.media.comfyui_presets import DEFAULT_SERVER, MAX_STEPS, generation_parameters
    from codepulse.media.comfyui_video import MAX_TIMEOUT, validate_settings

    assert DEFAULT_SERVER == "http://127.0.0.1:8188"
    assert MAX_STEPS == 200
    assert profile_settings("video")["timeout"] == 2400
    assert MAX_TIMEOUT == 2700

    with pytest.raises(ConfigError):
        generation_parameters({"profile": "comfy_best", "preset": "best"}, "image", steps=201)

    with pytest.raises(ConfigError):
        validate_settings(
            {
                "base_url": "http://127.0.0.1:8188",
                "timeout": 3600,
                "workflow": {"9": {"class_type": "SaveVideo", "inputs": {}}},
                "bindings": {"prompt": "9.text"},
                "output_node": "9",
            },
            require_ready=True,
        )


def test_provider_editor_rejects_max_output_exceeding_context_window(qapp):
    parent = QWidget()
    cfg = ProviderConfig(
        name="custom-1",
        protocol="openai-compat",
        api_key="offline-key",
        model="custom-model",
        base_url="http://127.0.0.1:8000",
        context_window=64_000,
        max_output_tokens=128_000,
    )
    editor = ProviderEditor(parent, existing=[cfg], editing=[cfg], on_save=lambda _: None, on_cancel=lambda: None)
    try:
        with pytest.raises(ConfigError, match="输出上限.*不能大于上下文窗口"):
            editor.collect_all()
    finally:
        editor.panel.close()
        parent.close()


def test_settings_preserves_plan_permission_and_uses_forward_search(qapp, monkeypatch, tmp_path):
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QLineEdit, QListWidget
    from codepulse.desktop import desktop_glass
    from codepulse.glass.dialog import ModalScrim
    from codepulse.desktop.chat.desktop_full_access import FullAccessDialog
    from codepulse.desktop.settings.desktop_settings_widgets import SettingRow

    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.show()
    qapp.processEvents()
    QTest.qWait(60)
    try:
        win._persist_preferences(permission_mode="plan")
        win._open_settings_now()
        page = win._settings_dialog
        sw = page.findChildren(SettingsSwitch)[0]
        sw.toggle()
        qapp.processEvents()
        assert win.preferences.permission_mode == "plan"

        search = page.findChild(QLineEdit, "settingsSearch")
        nav = page.findChild(QListWidget, "settingsCategories")
        search.setText("通z")
        qapp.processEvents()
        assert not any(row.isVisible() for row in page.findChildren(SettingRow))
        search.setText("模型")
        qapp.processEvents()
        assert nav.currentItem().text() == "模型"

        full_access = FullAccessDialog(win)
        try:
            # 遮罩改为 showEvent 时才挂（ModalScrim 需要宿主已可见）。
            full_access.show()
            qapp.processEvents()
            assert isinstance(full_access._scrim, ModalScrim)
        finally:
            full_access.close()
            full_access.deleteLater()
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_skill_executor_rejects_modified_project_skill_on_hot_reload(tmp_path):
    from codepulse.skills import trust as skill_trust

    skill_dir = tmp_path / ".codepulse" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: demo\ndescription: d\n---\ninitial body\n", encoding="utf-8")

    trust_path = tmp_path / "trust.yaml"
    skill = Skill(SkillMeta("demo", "d"), "initial body\n", str(skill_dir), SkillSource.PROJECT)
    skill_trust.remember_trust(trust_path, str(tmp_path), "demo", skill_trust.skill_fingerprint(skill))

    # Simulate hot edit after trust approval without re-approving.
    skill_md.write_text("---\nname: demo\ndescription: d\n---\ntampered body\n", encoding="utf-8")
    catalog = SkillCatalog()
    catalog.trust_path = trust_path
    catalog.work_dir = tmp_path
    catalog.register(skill)

    seen: list[tuple[str, str]] = []
    ui = SimpleNamespace(
        add_system_message=lambda msg, level="info": seen.append((level, msg)),
        error=lambda msg: seen.append(("error", msg)),
        cwd=lambda: str(tmp_path),
    )
    executor = SkillExecutor(catalog, ActiveSkills(), new_default_registry(tmp_path), None, lambda: "system")
    asyncio.run(executor.execute(ui, "demo", ""))
    assert any(level == "error" and "指纹不一致" in msg for level, msg in seen)


def test_agent_tool_honors_runtime_worktree_isolation(tmp_path):
    from codepulse.agent.agent_tool import AgentTool, SubAgentHost
    from codepulse.subagent import load_catalog as load_subagent_catalog
    from codepulse.task import Manager

    host = SubAgentHost(
        provider=SimpleNamespace(name="p", model="m", context_window=100_000),
        registry=new_default_registry(tmp_path),
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "u"),
        permission_prompt=None,
        version="test",
        cwd=str(tmp_path),
        system_prompt="sys",
    )
    catalog = load_subagent_catalog(tmp_path)
    tool = AgentTool(catalog, Manager(), lambda: host, worktree_mgr=None)
    result = asyncio.run(
        tool.execute(
            {
                "prompt": "inspect",
                "description": "worktree isolation check",
                "subagent_type": "general-purpose",
                "isolation": "worktree",
            }
        )
    )
    assert result.is_error and result.code == "worktree_unavailable"


def test_cli_help_version_and_unknown_flag(capsys):
    import sys
    from codepulse import cli

    old_argv = sys.argv
    try:
        sys.argv = ["codepulse", "--help"]
        cli.main()
        out = capsys.readouterr().out
        assert "用法：codepulse" in out and "--help" in out

        sys.argv = ["codepulse", "--version"]
        cli.main()
        assert capsys.readouterr().out.strip()

        sys.argv = ["codepulse", "--unknown-flag-xyz"]
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
    finally:
        sys.argv = old_argv


def test_tui_light_theme_teams_guard_and_provider_close(monkeypatch, tmp_path):
    from dataclasses import replace
    from codepulse.tui.app import CodePulseApp
    from codepulse.tui.teams import TeamsScreen

    closed: list[str] = []

    class FakeProvider:
        def __init__(self, config):
            self.name = config.name
            self.model = config.model
            self.context_window = 10000

        async def close(self):
            closed.append(self.model)

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", FakeProvider)
        providers = [
            ProviderConfig("one", "openai", "unused", "model-a"),
            ProviderConfig("two", "openai", "unused", "model-b"),
        ]
        app = CodePulseApp(providers, registry=new_default_registry(tmp_path), preferences_path=str(tmp_path / "p.yaml"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter")
            await pilot.pause()

            # Light theme keeps dark text on light background instead of white-on-light.
            app.preferences = replace(app.preferences, theme="light")
            app._apply_theme()
            assert app.screen.styles.color is not None
            assert app.screen.styles.background is not None
            assert str(app.screen.styles.color.hex).lower() == "#1f2328"
            assert str(app.screen.styles.background.hex).lower() == "#f6f8fa"

            # Guard against duplicate TeamsScreen pushes.
            app.action_open_teams()
            app.action_open_teams()
            await pilot.pause()
            assert sum(1 for s in app.screen_stack if isinstance(s, TeamsScreen)) == 1
            await pilot.press("escape")
            await pilot.pause()

            # Switching provider closes previous provider client.
            app._setup_provider(1)
            await pilot.pause()
            assert "model-a" in closed

    asyncio.run(check())


def test_automation_home_follows_codepulse_home_and_store_rejects_bad_spec(monkeypatch, tmp_path):
    from codepulse.automation.paths import automation_home
    from codepulse.automation.store import Store

    monkeypatch.delenv("CODEPULSE_AUTOMATION_HOME", raising=False)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "cp_home"))
    assert automation_home() == (tmp_path / "cp_home" / "automation").resolve()

    store = Store(tmp_path / "auto_db")
    with store.connect() as db:
        db.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?)",
            ("bad-1", str(tmp_path), "[]", "active", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
    with pytest.raises(ValueError, match="任务配置格式不正确"):
        store.get("bad-1")


def test_legacy_session_meta_and_mailbox_tolerate_corrupt_fields(tmp_path):
    from codepulse.sessions import _listed_legacy_meta
    from codepulse.team.mailbox import FileMailbox, MailMessage

    legacy = tmp_path / "legacy.json"
    legacy.write_text(
        json.dumps({"id": None, "title": None, "updated_at": "NaN", "model": None, "messages": []}),
        encoding="utf-8",
    )
    stat = legacy.stat()
    meta = _listed_legacy_meta(legacy, (stat.st_mtime_ns, stat.st_size, 0))
    assert meta.session_id == "legacy"
    assert meta.title == "未命名会话"
    assert meta.updated_at == 0.0
    assert meta.model == ""

    box = FileMailbox(tmp_path, "alice")
    box.path.parent.mkdir(parents=True, exist_ok=True)
    box.path.write_text("{corrupt-json", encoding="utf-8")
    assert box.read() == []
    msg = MailMessage.from_dict({"from": "lead"})
    assert msg.sender == "lead" and msg.text == ""


def test_glob_redos_guards_and_worktree_slug_and_mcp_null_content(tmp_path):
    import subprocess
    import time as _time
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient
    from codepulse.permission.matcher import match_path
    from codepulse.tool.search import matches as search_matches
    from codepulse.worktree.manager import Manager as WorktreeManager
    from codepulse.worktree.slug import validate_slug

    t0 = _time.monotonic()
    evil_perm_pattern = "**/" * 12 + "needle.py"
    assert not match_path(evil_perm_pattern, "/".join(["seg"] * 30) + "/other.py")
    assert not search_matches("/".join(["seg"] * 30) + "/other.py", "**/" * 12 + "needle.py")
    assert (_time.monotonic() - t0) < 0.5

    for bad in ("a..b", "topic.lock", "team/sub.lock"):
        with pytest.raises(ValueError):
            validate_slug(bad)

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    mgr = WorktreeManager(tmp_path)
    with pytest.raises(ValueError, match="无效的基线"):
        asyncio.run(mgr.create("safe-name", base_ref="--orphan"))

    class NullContentTransport:
        async def request(self, _payload):
            return {"content": None, "isError": False}

        async def close(self):
            pass

    client = MCPClient(MCPServerConfig("fake", "stdio", command="echo"))
    client.transport = NullContentTransport()
    res = asyncio.run(client.call_tool("ping", {}))
    assert not res.is_error


def test_skill_and_connector_rows_handle_both_navigation_and_activation_keys(qapp):
    activated: list[str] = []
    toggled: list[bool] = []
    skills = SkillPanel(None, [
        {"name": "alpha", "detail": "first", "callback": lambda *_: (activated.append("alpha"), True)[1]},
    ], 500)
    skills.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    skills.show()
    QApplication.processEvents()
    skills.rows[0].setFocus()
    QTest.keyClick(skills.rows[0], Qt.Key.Key_Return)
    assert activated == ["alpha"]
    skills.close()

    connectors = ConnectorPanel(None, [
        {"name": "one", "detail": "stdio", "status": "已信任", "enabled": True, "tone": "muted",
         "origin": "project", "on_toggle": lambda v: toggled.append(v), "on_edit": None},
    ], 420)
    connectors.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    connectors.show()
    QApplication.processEvents()
    connectors.rows[0].setFocus()
    QTest.keyClick(connectors.rows[0], Qt.Key.Key_Space)
    assert toggled == [connectors.rows[0]]
    connectors.close()


def test_prewarm_web_engine_keeps_profile_alive_across_gc(qapp):
    import gc
    from PySide6.QtCore import QEvent
    from codepulse.desktop.workspace import desktop_workspace_browser as browser

    browser.discard_prewarmed_view()
    qapp.processEvents()
    browser.prewarm_web_engine()
    if browser._prewarmed is None:
        pytest.skip("QtWebEngine is not available")
    gc.collect()
    view = browser.take_prewarmed_view()
    assert view is not None
    profile = getattr(view, "_owned_profile", None) or view.page().profile()
    assert profile is not None
    host = QWidget()
    view.setParent(host)
    if hasattr(view, "_owned_profile"):
        del view._owned_profile
    gc.collect()
    assert view.page().profile() is profile
    view.close()
    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_text_context_popup_supports_return_activation_and_preserves_owner_focus(qapp):
    from codepulse.glass.editors import TextContextPopup

    editor = PromptEdit()
    editor.resize(260, 80)
    editor.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    editor.show()
    called = []
    popup = TextContextPopup(editor, [("复制", "Ctrl+C", lambda: called.append("copy"), True)])
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    assert popup.trigger is None
    popup.show()
    qapp.processEvents()
    popup.rows[0].setFocus()
    QTest.keyClick(popup.rows[0], Qt.Key.Key_Return)
    qapp.processEvents()
    assert called == ["copy"]
    editor.close()


def test_chat_browser_shift_drag_over_link_and_table_paint_cache_hit(qapp):
    from PySide6.QtGui import QTextCursor
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    row = ChatMessage("assistant", "")
    row.append("打开 https://example.com/path/to/page 查看后面的文字。\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n")
    row.stream.finish()
    row.set_width(520)
    row.resize(520, 240)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        br = row.body
        doc = br.document()
        p_start = QTextCursor(doc)
        p_start.setPosition(0)
        br.setTextCursor(p_start)
        link_pos = doc.toPlainText().index("example.com")
        c_link = QTextCursor(doc)
        c_link.setPosition(link_pos)
        pt_link = br.cursorRect(c_link).center()
        end_pos = doc.toPlainText().index("文字") + 2
        c_end = QTextCursor(doc)
        c_end.setPosition(end_pos)
        pt_end = br.cursorRect(c_end).center()

        QTest.mousePress(br.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pt_link)
        QTest.mouseMove(br.viewport(), pt_end)
        QTest.mouseRelease(br.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pt_end)
        qapp.processEvents()
        assert "查看后面的文字" in br.textCursor().selectedText()

        c_clear = QTextCursor(doc)
        c_clear.clearSelection()
        br.setTextCursor(c_clear)
        qapp.processEvents()
        first = br._cached_browser_pixmap()
        second = br._cached_browser_pixmap()
        assert first is not None and second is first
    finally:
        row.close()


def test_summary_card_rehydration_keeps_body_above_summary_and_finishes_activity_cards(qapp):
    from codepulse.agent import ToolEvent, ToolPhase
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    row = ChatMessage("assistant", "")
    row.append("这是正文内容，不应跑到编辑总结卡下面。")
    row.stream.finish()
    row.add_change_summary([("foo.py", 3, 1)])
    row.set_width(520)
    row.resize(520, 220)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        assert row.dehydrate() is True
        row.ensure_hydrated()
        body_idx = row.column_layout.indexOf(row.body)
        card_idx = row.column_layout.indexOf(row.summary_card)
        assert 0 <= body_idx < card_idx

        panel = row.add_activity()
        panel.seal_run("第一段过程说明较长会被部分截断", preview_limit=6)
        assert panel._runs[0]["button"] is not None
        assert not panel._runs[0]["button"].isHidden()

        panel._render_tool_event(ToolEvent(tool_id="run-1", name="run", phase=ToolPhase.START, arguments={"command": "echo hi"}))
        rec = panel.records["run-1"]
        rec.user_toggled = True
        rec.toggle.setChecked(True)
        panel.finish(stopped=True)
        assert "等待执行结果…" not in rec._card_output
        assert "已停止" in rec._card_output
    finally:
        row.close()


def test_transcript_small_upward_touchpad_wheel_clears_follow_bottom(qapp):
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent
    from codepulse.desktop.chat.desktop_transcript import ChatTranscript

    transcript = ChatTranscript()
    transcript.resize(540, 260)
    for i in range(8):
        m = transcript.start_message("assistant", f"第 {i} 条较长的测试消息。\n" * 4)
        m.stream.finish()
    transcript.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        transcript.show()
        qapp.processEvents()
        bar = transcript.verticalScrollBar()
        bar.setValue(bar.maximum())
        transcript.follow_bottom = True
        event = QWheelEvent(
            QPointF(100, 100),
            QPointF(100, 100),
            QPoint(0, 8),
            QPoint(0, 8),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate,
            False,
        )
        transcript.wheelEvent(event)
        qapp.processEvents()
        assert transcript.follow_bottom is False
    finally:
        transcript.close()


def test_turn_summary_card_wraps_actions_cleanly_without_clipping_at_narrow_widths(qapp):
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    msg = ChatMessage("assistant", "完成变更")
    msg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    msg.show()
    card = msg.add_change_summary([("src/a.py", 124, 18), ("src/b.py", 10, 2)])
    changed_events = []
    card.changed.connect(lambda: changed_events.append(card.height()))
    try:
        msg.set_width(600)
        qapp.processEvents()
        wide_h = card.height()
        assert wide_h >= card.minimumSizeHint().height()
        assert card.diff_button.mapTo(card, card.diff_button.rect().topRight()).x() + 1 <= card.width()

        msg.set_width(300)
        qapp.processEvents()
        assert changed_events
        assert card._compact_rows is True
        assert card.height() > wide_h
        assert card.height() >= card.minimumSizeHint().height()
        diff_right = card.diff_button.mapTo(card, card.diff_button.rect().topRight()).x() + 1
        undo_top = card.undo_button.mapTo(card, card.undo_button.rect().topLeft()).y()
        assert diff_right <= card.width()
        assert undo_top >= card.heading.geometry().bottom()
    finally:
        msg.close()
        msg.deleteLater()


def test_activity_width_does_not_materialize_collapsed_history_records(qapp):
    from codepulse.agent.contracts import ToolEvent, ToolPhase
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    msg = ChatMessage("assistant", "")
    msg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    msg.stream.begin_history()
    msg.stream.tool(ToolEvent("t-1", "read_file", {"path": "a.py"}, ToolPhase.REQUESTED), immediate=True)
    msg.stream.tool(ToolEvent("t-1", "read_file", {"path": "a.py"}, ToolPhase.END, None, "ok"), immediate=True)
    msg.stream.text("已读取文件。")
    msg.stream.replaying_history = False
    msg.stream.flush()
    msg.activity.finish(elapsed_seconds=5)
    msg.show()
    qapp.processEvents()
    try:
        assert msg.activity is not None
        assert msg.activity._deferred_stream is msg.stream
        assert len(msg.activity._records) == 0
        width = msg._activity_width()
        assert width > 0
        assert len(msg.activity._records) == 0
    finally:
        msg.close()
        msg.deleteLater()


def test_compact_chat_vertical_rhythm_bounds():
    from codepulse.desktop.theme import desktop_typography as typography

    assert typography.CHAT_LINE_HEIGHT_RATIO <= 1.45
    assert typography.CHAT_PARAGRAPH_GAP_RATIO <= 0.65
    assert typography.CHAT_LIST_ITEM_GAP_RATIO <= 0.35
    assert (
        typography.CHAT_HEADING_SUB_LIFT_RATIO
        > typography.CHAT_PARAGRAPH_GAP_RATIO
        > typography.CHAT_LIST_ITEM_GAP_RATIO
        > typography.CHAT_HEADING_DROP_RATIO
    )
    assert typography.CHAT_LIST_ITEM_GAP_RATIO > typography.CHAT_NESTED_LIST_GAP_RATIO




