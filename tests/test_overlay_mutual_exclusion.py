"""Regression tests for top-level overlay dimming, rail exclusivity, and modal mutual exclusion."""
from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from codepulse.desktop.chat.desktop_attachments import encode_image, preview_image
from codepulse.desktop.settings.desktop_permission_trust import PermissionConfigDialog
from codepulse.desktop.settings.desktop_settings_backdrop import SettingsBackdrop
from codepulse.desktop.shell.desktop_background_tasks import CancelTaskDialog
from codepulse.desktop.shell.desktop_command_palette import PaletteItem
from codepulse.glass.dialog import ModalScrim
from codepulse.permission.rule import RuleSet
from test_desktop_redesign import app, settle, window  # noqa: F401


def _complete_backdrop(backdrop: SettingsBackdrop) -> None:
    backdrop.animation.setCurrentTime(backdrop.animation.duration())
    QApplication.processEvents()


def _checked_rail_buttons(window) -> list[str]:
    rail = window.left_rail
    mapping = (
        ("chat", rail.chat_button),
        ("search", rail.search_button),
        ("inbox", rail.inbox_button),
        ("runtime", rail.runtime_button),
        ("schedules", rail.schedules_button),
        ("plugins", rail.plugins_button),
        ("usage", rail.usage_button),
    )
    return [name for name, btn in mapping if btn.isChecked()]


def test_command_palette_over_inbox_dims_host_and_keeps_single_rail_highlight(window):
    """Opening Search over Inbox dims the background, highlights only Search, and dismisses on outside click."""
    rail = window.left_rail
    QTest.mouseClick(rail.inbox_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.active_destination() == "chat"
    assert window._inbox_page.isVisible()
    assert _checked_rail_buttons(window) == ["inbox"]

    # Open Command Palette from the left rail while on Inbox.
    QTest.mouseClick(rail.search_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    dlg = window._command_palette
    assert dlg is not None and dlg.isVisible()

    # Only Search may be highlighted on the left activity rail (never Search + Inbox simultaneously).
    assert _checked_rail_buttons(window) == ["search"]

    # Host window must be dimmed by a full-window SettingsBackdrop.
    backdrop = getattr(window, "_settings_backdrop", None)
    assert isinstance(backdrop, SettingsBackdrop) and backdrop.isVisible()
    assert backdrop.geometry() == window.rect()
    _complete_backdrop(backdrop)
    assert backdrop.progress == 1.0

    # Spotlight positioning is preserved (top-biased instead of overridden to vertical center).
    host_frame = window.frameGeometry()
    expected_top = host_frame.top() + max(48, int(host_frame.height() * 0.14)) - dlg.shadow
    assert abs(dlg.y() - expected_top) <= 20

    # Clicking anywhere outside on the dimmed backdrop closes Command Palette cleanly
    # and restores the underlying chat highlight.
    outside_pt = QPoint(window.width() - 12, window.height() - 12)
    assert window.childAt(outside_pt) is backdrop
    QTest.mouseClick(backdrop, Qt.MouseButton.LeftButton, pos=outside_pt)
    QApplication.processEvents()
    assert not dlg.isVisible()
    assert not window.is_command_palette_open()
    assert not window._inbox_page.isVisible()
    assert _checked_rail_buttons(window) == ["chat"]

    _complete_backdrop(backdrop)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    assert getattr(window, "_settings_backdrop", None) is None


def test_command_palette_reopens_notifications_over_chat(window):
    """Choosing notifications from Search replaces the palette, preserving chat."""
    window._open_inbox()
    settle(window)
    assert window.active_destination() == "chat"
    assert window._inbox_page.isVisible()

    window._open_command_palette()
    QApplication.processEvents()
    dlg = window._command_palette
    assert dlg is not None and dlg.isVisible()

    dlg._execute_item(PaletteItem(kind="action", title="通知中心", action_id="open_inbox"))
    dlg.accept()
    settle(window)
    assert window.active_destination() == "chat"
    assert window._inbox_page.isVisible()
    assert window.main_stack.currentWidget() is window.chat_panel


def test_shortcuts_dialog_attaches_backdrop_and_dismisses_on_outside_click(window):
    """ShortcutsDialog dims the host window and dismisses cleanly when clicking outside."""
    window.window_bar.shortcuts()
    QApplication.processEvents()
    dlg = getattr(window.window_bar, "_shortcuts_dialog", None)
    assert dlg is not None and dlg.isVisible()

    backdrop = getattr(window, "_settings_backdrop", None)
    assert isinstance(backdrop, SettingsBackdrop) and backdrop.isVisible()
    _complete_backdrop(backdrop)
    assert backdrop.progress == 1.0

    outside_pt = QPoint(12, window.height() - 12)
    QTest.mouseClick(backdrop, Qt.MouseButton.LeftButton, pos=outside_pt)
    QApplication.processEvents()
    assert (not isValid(dlg)) or (not dlg.isVisible())
    _complete_backdrop(backdrop)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    assert getattr(window, "_settings_backdrop", None) is None


def test_top_level_overlays_are_mutually_exclusive(window):
    """Command Palette, Shortcuts, CreateProject, ImageLightbox, and destination switches never stack."""
    # 1. CommandPalette -> ShortcutsDialog closes CommandPalette.
    window._open_command_palette()
    QApplication.processEvents()
    palette = window._command_palette
    assert palette is not None and palette.isVisible()

    window.window_bar.shortcuts()
    QApplication.processEvents()
    shortcuts = window.window_bar._shortcuts_dialog
    assert shortcuts is not None and shortcuts.isVisible()
    assert not palette.isVisible()

    # 2. ShortcutsDialog -> CommandPalette closes ShortcutsDialog.
    window._open_command_palette()
    QApplication.processEvents()
    assert palette.isVisible()
    assert (not isValid(shortcuts)) or (not shortcuts.isVisible())

    # 3. CommandPalette -> CreateProjectDialog closes CommandPalette.
    create_dlg = window.open_create_project_dialog()
    QApplication.processEvents()
    assert create_dlg is not None and create_dlg.isVisible()
    assert not palette.isVisible()
    create_dlg.reject()
    QApplication.processEvents()

    # 4. ImageLightbox -> CommandPalette dismisses ImageLightbox.
    img = QImage(320, 240, QImage.Format.Format_RGB32)
    img.fill(QColor("#336699"))
    box = preview_image(encode_image(img, "demo.png"), window)
    QApplication.processEvents()
    assert box is not None and box.isVisible()
    assert getattr(window, "_image_lightbox", None) is box

    window._open_command_palette()
    QApplication.processEvents()
    assert palette.isVisible()
    assert getattr(window, "_image_lightbox", None) is None

    # 5. Switching to Inbox while CommandPalette is open closes CommandPalette.
    window._open_inbox()
    settle(window)
    assert not palette.isVisible()
    assert window.active_destination() == "chat"
    assert window._inbox_page.isVisible()
    assert _checked_rail_buttons(window) == ["inbox"]


def test_cancel_task_and_permission_config_dialogs_attach_modal_scrim(window):
    """Modal confirmation dialogs over SilverDesktopApp attach and cleanly release ModalScrim."""
    # CancelTaskDialog
    cancel_dlg = CancelTaskDialog(window, "后台任务测试")
    cancel_dlg.show()
    QApplication.processEvents()
    try:
        scrims = window.findChildren(ModalScrim)
        assert len(scrims) == 1
        assert scrims[0].geometry() == window.rect()
    finally:
        cancel_dlg.reject()
        QTest.qWait(220)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
    assert window.findChildren(ModalScrim) == []

    # PermissionConfigDialog
    rules = RuleSet(window.project)
    fake_policy = SimpleNamespace(
        scope="project",
        path=window.project / ".codepulse" / "permissions.yaml",
        pending=True,
        fingerprint="abc123",
        summary="allow: Bash(pytest)",
        rules=(),
        extra_dirs=(),
        trusted=False,
    )
    perm_dlg = PermissionConfigDialog(window, rules, fake_policy)
    perm_dlg.show()
    QApplication.processEvents()
    try:
        scrims = window.findChildren(ModalScrim)
        assert len(scrims) == 1
        assert scrims[0].geometry() == window.rect()
    finally:
        perm_dlg.reject()
        QTest.qWait(220)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()
    assert window.findChildren(ModalScrim) == []


def test_tui_modal_actions_do_not_stack_over_existing_modal():
    """TUI sibling ModalScreen entry points refuse to stack when screen_stack already has a modal."""
    from codepulse.tui.app import CodePulseApp

    pushed: list[object] = []

    fake_app = SimpleNamespace(
        screen_stack=[object(), object()],  # base screen + an already-open modal screen
        screen=object(),
        stream_task=None,
        _opening_history=False,
        providers=[SimpleNamespace(name="demo", model="demo-model")],
        current_provider_index=0,
        preferences=SimpleNamespace(
            show_usage=True,
            theme="dark",
            max_iterations=10,
            show_elapsed=True,
            enabled_tools=(),
            permission_mode="default",
            show_thinking=True,
            stream_animation=True,
        ),
        team_mgr=None,
        task_mgr=None,
        cwd=".",
        push_screen=lambda *args, **kwargs: pushed.append(args),
    )

    CodePulseApp.action_open_teams(fake_app)
    CodePulseApp.action_open_settings(fake_app)
    CodePulseApp.action_open_history(fake_app)
    assert pushed == []
