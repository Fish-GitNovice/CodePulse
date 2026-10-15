"""Right-hand dock views, the context meter and the settings dialog."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse import desktop_glass, desktop_loop, desktop_panels
from codepulse.conversation import Conversation
from codepulse.desktop_typography import FONT_FAMILY
from codepulse.preferences import Preferences
from codepulse.task import BackgroundTask, Status


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model"),
                 SimpleNamespace(name="other", model="other-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    QTest.qWait(60)
    yield client
    client.close()
    client.deleteLater()
    # 立刻冲刷延迟删除：否则窗口的 C++ 对象会在后面某个任意时刻被销毁
    # （下一轮 Qt 调用、甚至解释器退出），偶发 access violation。
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def page_texts(window, layout):
    texts = []
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if widget is not None:
            texts.extend(child.text() for child in widget.findChildren(type(window.meter.heading)))
            for label in widget.findChildren(type(window.meter.heading)):
                texts.append(label.text())
    return texts


def visible_texts(window, key):
    from PySide6.QtWidgets import QLabel

    layout = window.dock.layouts[key]
    found = []
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if widget is None:
            continue
        if isinstance(widget, QLabel):
            found.append(widget.text())
        found.extend(label.text() for label in widget.findChildren(QLabel))
    return found


# ── 右侧面板 ──────────────────────────────────────────────────

@pytest.mark.parametrize("theme_name", ["light", "dark"])
@pytest.mark.parametrize("size", [(940, 640), (1280, 820), (1660, 960)])
def test_dock_keeps_window_buttons_at_the_window_edge(window, request, theme_name, size):
    from PySide6.QtCore import QPoint, QRect

    previous_theme = desktop_glass.theme.current()
    request.addfinalizer(lambda: window.apply_theme(previous_theme))
    window.apply_theme(theme_name)
    window.resize(*size)
    QApplication.processEvents()
    buttons = (window.min_button, window.max_button, window.close_button)

    def positions():
        return [QRect(button.mapTo(window, QPoint()), button.size()) for button in buttons]

    before = positions()
    execution = window.reference_chrome.execution
    execution_action = execution.layout().itemAt(execution.layout().count() - 1).widget()
    execution_before = QRect(execution_action.mapTo(window, QPoint()), execution_action.size())
    for _ in range(2):
        window._toggle_files()
        QApplication.processEvents()
        assert positions() == before
        assert window.topbar.mapTo(window, QPoint()).x() + window.topbar.width() == window.width()
        content_top = window.topbar.height()
        if theme_name == "dark":
            assert QRect(execution_action.mapTo(window, QPoint()), execution_action.size()) == execution_before
            assert execution.mapTo(window, QPoint()).x() + execution.width() == window.width()
            content_top += execution.height()
        assert window.files_panel.mapTo(window, QPoint()).y() == content_top
        window._toggle_files()
        QApplication.processEvents()
        assert positions() == before


def test_dock_has_seven_views(window):
    assert [key for key, _ in desktop_panels.DOCK_VIEWS] == list(window.dock.keys)
    assert window.files_panel.isVisible() is False  # hidden until the dock opens
    window._toggle_files()
    QApplication.processEvents()
    assert window.files_panel.isVisible()
    assert set(window.dock.tabs) == set(window.dock.keys)


def test_switching_views_keeps_the_file_tree(window):
    window._toggle_files()
    tree = window.files
    window.dock.show_view("tasks")
    QApplication.processEvents()
    assert window.dock.current == "tasks"
    assert window.files is tree
    assert tree.parent() is not None
    window.dock.show_view("files")
    assert window.dock.stacked.currentIndex() == 0


def test_tasks_view_lists_background_tasks(window):
    manager = window.task_manager
    task = BackgroundTask(id="t1", name="审计登录", sub_agent=None, conv=Conversation(), task="检查")
    task.status = Status.RUNNING
    manager._tasks["t1"] = task
    window.dock.show_view("tasks")
    labels = visible_texts(window, "tasks")
    assert any("审计登录" in text for text in labels)
    assert any("running" in text for text in labels)


def test_tasks_view_empty_state(window):
    window.dock.show_view("tasks")
    labels = " ".join(visible_texts(window, "tasks"))
    assert "暂无后台任务" in labels


def test_skills_view_lists_catalog(window):
    window.dock.show_view("skills")
    labels = " ".join(visible_texts(window, "skills"))
    assert "/commit" in labels and "/review" in labels


def test_agents_view_lists_roles(window):
    window.dock.show_view("agents")
    labels = " ".join(visible_texts(window, "agents"))
    assert "Explore" in labels


def test_mcp_view_lists_configured_servers(window, monkeypatch):
    monkeypatch.setattr(
        desktop_glass, "configured_mcp_servers",
        lambda _project: [("weather", "stdio", ".venv/Scripts/python.exe mcp_servers/weather_server.py")],
    )
    window.mcp_summary = [("weather", "已连接 · 1 个工具")]
    window.dock.show_view("mcp")
    labels = " ".join(visible_texts(window, "mcp"))
    assert "weather" in labels and "已连接" in labels


def test_hooks_view_reports_no_rules(window):
    window.dock.show_view("hooks")
    labels = " ".join(visible_texts(window, "hooks"))
    assert "未加载" in labels


def test_rewind_view_lists_checkpoints(window, monkeypatch):
    monkeypatch.setattr(desktop_glass.threading, "Thread", _IdleThread)
    window.input.setPlainText("第一轮")
    window.send()
    window.busy = False
    window.dock.show_view("rewind")
    labels = " ".join(visible_texts(window, "rewind"))
    assert "第一轮" in labels


class _IdleThread:
    def __init__(self, *, target, daemon):
        pass

    def start(self):
        pass


def test_dock_refresh_is_safe_for_every_view(window):
    window._toggle_files()
    for key in window.dock.keys:
        window.dock.show_view(key)
        window.dock.refresh()
    QApplication.processEvents()


# ── 模型旁的上下文圆环 ────────────────────────────────────────

def test_context_ring_sits_next_to_the_model_selector(window):
    layout = window.toolbar
    widgets = [layout.itemAt(index).widget() for index in range(layout.count())]
    assert window.context_ring in widgets
    assert widgets.index(window.context_ring) < widgets.index(window.provider_menu)
    assert window.context_ring.width() == window.context_ring.height() == 22


def test_context_ring_centres_on_the_model_name(window):
    """圆心要和模型名「中心对中心」。

    模型名由 ``GlassSelector`` 用 ``AlignVCenter`` 绘制，Qt 居中用的是
    ascent+descent 的行盒；圆环若跟着行盒居中，看上去就比文字高一线
    （截图反馈过两轮）。正确的目标是**字形外接矩形**的中心——含 g/p 这类
    下伸部——所以圆环要跟着这个中心走，换模型名也要跟着重算。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QFontMetricsF

    ring, menu = window.context_ring, window.provider_menu
    assert ring.property("composerCompact")
    # 圆环和模型选择器在同一行里各自垂直居中，两边的 y 才可比。
    assert ring.parentWidget() is menu.parentWidget()

    def text_centre():
        metrics = QFontMetricsF(menu.font(), menu)
        top = menu.mapTo(window, QPoint(0, 0)).y()
        baseline = top + menu.height() / 2 + (metrics.ascent() - metrics.descent()) / 2
        glyphs = metrics.tightBoundingRect(menu.text())
        return baseline + (glyphs.top() + glyphs.bottom()) / 2

    def ring_centre():
        drawn, _stroke = ring._ring_geometry()   # 真正被画出来的那个圆
        return ring.mapTo(window, QPoint(0, 0)).y() + drawn.center().y()

    # The sign depends on the chosen font's actual glyph metrics.
    assert ring_centre() == pytest.approx(text_centre(), abs=0.5)

    # 换成带下伸部（g/p）的模型名：中心跟着字形往下走，且仍然对齐。
    flat = ring._compact_offset()
    menu.currentIndexChanged.disconnect()        # 别触发真实的模型切换
    menu.addItem("gpt-5.5", "gpt-5.5", "", "", "gpt-5.5")
    menu.setCurrentIndex(menu.count() - 1)
    assert ring._compact_offset() > flat + 0.5
    assert ring_centre() == pytest.approx(text_centre(), abs=0.5)


def test_context_ring_reports_percent_and_totals(window):
    window.conversation.add_user("你好" * 200)
    window.total_input_tokens = 3000
    window.cache_read_tokens = 1000
    window.context_window = 200_000
    window.context_ring.refresh()
    assert desktop_panels.compaction_threshold(200_000) == max(200_000 // 2, 200_000 - 33_000)
    assert window.context_ring.threshold == max(200_000 // 2, 200_000 - 33_000)
    assert 0 < window.context_ring.ratio() < 1
    assert not window.context_ring.toolTip()
    assert "上下文" in window.context_ring.accessibleDescription()


def test_context_popup_matches_the_reference_layout(window):
    window.conversation.add_user("你好" * 100)
    window.context_window = 258_000
    popup = window.context_ring.popup
    window.context_ring.show_popup()
    assert popup.isVisible()
    assert "% · " in popup.usage.text()
    assert "/ 258.0K 上下文已使用" in popup.usage.text()
    assert "\n" not in popup.usage.text()
    window.context_ring.hide_popup()
    assert not popup.isVisible()


def test_context_popup_is_an_in_window_card(window):
    popup = window.context_ring.popup
    assert popup.parentWidget() is window          # not a separate top-level window
    assert not popup.isWindow()
    assert popup.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    window.context_ring.show_popup()
    from PySide6.QtCore import QPoint

    ring_top = window.context_ring.mapTo(window, QPoint(0, 0)).y()
    assert popup.geometry().bottom() < ring_top
    assert popup.geometry().right() <= window.width()
    window.context_ring.hide_popup()


def test_context_popup_uses_crisp_regular_fonts(window):
    popup = window.context_ring.popup
    # Regular weight everywhere: synthetic bold is what smears the glyph edges.
    assert popup.usage.font().weight() == 400
    assert popup.usage.font().family() == FONT_FAMILY
    assert popup.usage.font().pixelSize() == 12


def test_context_ring_hides_cache_when_usage_disabled(window):
    window.show_usage = False
    window.context_ring.show_popup()
    assert "缓存命中" not in window.context_ring.popup.usage.text()
    window.context_ring.hide_popup()


def test_context_window_comes_from_the_provider_config(window):
    from types import SimpleNamespace as NS

    window.providers[0] = NS(name="local", model="test-model", protocol="openai", context_window=258_000)
    window.provider_index = 0
    assert window._provider_window() == 258_000
    window.context_window = window._provider_window()
    window.context_ring.show_popup()
    assert "/ 258.0K" in window.context_ring.popup.usage.text()
    window.context_ring.hide_popup()


def test_context_window_follows_the_turn(window):
    window.context_window = 128_000
    assert desktop_panels.compaction_threshold(128_000) == max(64_000, 128_000 - 33_000)


def test_sidebar_no_longer_holds_the_meter(window):
    assert not hasattr(window, "meter")


# ── 设置面板 ──────────────────────────────────────────────────

def test_settings_button_toggles_the_window(window):
    """Pressing 设置 again must close it - no need to reach 保存 / 取消."""
    button = _sidebar_settings_button(window)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    first = window._settings_dialog
    assert first is not None and first.isVisible()

    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._settings_dialog is None
    from shiboken6 import isValid
    assert not isValid(first) or not first.isVisible()

    # and it can be opened again straight away
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._settings_dialog is not None
    window._settings_dialog.close()


def test_settings_window_is_not_modal(window):
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    # Non-modal is what keeps the sidebar button clickable while it is open.
    assert not dialog.isModal()
    assert dialog.windowModality() == Qt.WindowModality.NonModal
    assert QApplication.activeModalWidget() is None
    dialog.close()
    QApplication.processEvents()
    assert window._settings_dialog is None


def test_open_settings_saves_and_applies(window, monkeypatch):
    from PySide6.QtWidgets import QDialog

    new = Preferences(provider_index=1, show_usage=False, max_iterations=9,
                      show_elapsed=False, enabled_tools=("read_file", "bash"),
                      permission_mode="acceptEdits")

    class FakeBuilder:
        def __init__(self, target):
            self.dialog = QDialog(target)

        def build(self):
            return self.dialog

        def result(self):
            return new

    monkeypatch.setattr(desktop_panels, "SettingsDialog", FakeBuilder)
    window._open_settings_now()
    assert window._settings_dialog is not None
    window._settings_dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()
    assert window._settings_dialog is None
    assert window.preferences is new
    assert window.provider_index == 1
    assert window.permission_mode == "acceptEdits"
    assert window.max_iterations == 9
    assert window.enabled_tools == {"read_file", "bash"}
    saved = desktop_panels.load_window_preferences(window.project, 2)
    assert saved.max_iterations == 9
    assert saved.enabled_tools == ("read_file", "bash")
    assert saved.permission_mode == "acceptEdits"
    # 保存成功不弹提示：状态栏回落到常规内容（用量文本 / 空），不是一句"已保存"。
    assert window.status.text() == window._usage_text()
    assert "已保存" not in window.status.text()


def test_save_failure_still_reports_in_the_status_bar(window, monkeypatch):
    """静默的只该是"成功"这一种预期结果；失败必须照旧说出来。"""
    from PySide6.QtWidgets import QDialog

    class FakeBuilder:
        def __init__(self, target):
            self.dialog = QDialog(target)

        def build(self):
            return self.dialog

        def result(self):
            return Preferences()

    def fails(*_args, **_kwargs):
        raise OSError("磁盘只读")

    monkeypatch.setattr(desktop_panels, "SettingsDialog", FakeBuilder)
    monkeypatch.setattr(desktop_panels, "save_window_preferences", fails)
    window._open_settings_now()
    window._settings_dialog.done(QDialog.DialogCode.Accepted)
    QApplication.processEvents()
    assert "保存设置失败" in window.status.text()
    assert "磁盘只读" in window.status.text()


def test_settings_background_image_can_be_chosen_saved_and_restored(window, monkeypatch, tmp_path):
    from PySide6.QtCore import QSettings
    from PySide6.QtGui import QImage, QPixmap
    from PySide6.QtWidgets import QPushButton

    picture = tmp_path / "my-wallpaper.png"
    image = QImage(120, 80, QImage.Format.Format_RGB32)
    image.fill("#357ac4")
    assert image.save(str(picture))
    window._settings = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    window.background_image_path = ""
    window.background_image_name = ""
    window._background_pixmap = QPixmap()
    window._background_cache_key = None
    window.background_fit = "fit"
    window.background_position = "center"
    monkeypatch.setattr(window, "_background_storage_dir", lambda: tmp_path / "backgrounds")
    monkeypatch.setattr(desktop_panels.QFileDialog, "getOpenFileName",
                        lambda *args: (str(picture), "图片 (*.png)"))
    def adjust(editor):
        editor.canvas.set_transform(1.6, .3, .7)
        return desktop_panels.QDialog.DialogCode.Accepted
    monkeypatch.setattr(desktop_panels.WallpaperEditor, "exec", adjust)

    def action(dialog, title):
        return next(button for button in dialog.findChildren(QPushButton)
                    if button.text() == title)

    window._open_settings_now()
    action(window._settings_dialog, "选择图片").click()
    assert window._settings_builder.result_background() == str(picture)
    fit_box = window._settings_dialog.findChild(desktop_panels.QComboBox, "wallpaperFit")
    position_box = window._settings_dialog.findChild(desktop_panels.QComboBox, "wallpaperPosition")
    assert not position_box.isEnabled()
    fit_box.setCurrentIndex(fit_box.findData("fill"))
    assert position_box.isEnabled()
    window._settings_dialog.reject()
    QApplication.processEvents()
    assert not window.background_image_path
    assert window.background_fit == "fit"

    window._open_settings_now()
    action(window._settings_dialog, "选择图片").click()
    window._settings_dialog.accept()
    QApplication.processEvents()
    stored = window.background_image_path
    assert stored and stored != str(picture)
    assert window.background_image_name == "my-wallpaper.png"
    assert window._settings.value("background_image") == stored
    assert window.background_fit == "custom"
    assert window._settings.value("background_fit") == "custom"
    assert (window.background_zoom, window.background_focus_x, window.background_focus_y) == (1.6, .3, .7)
    persisted = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    assert tuple(float(persisted.value(key)) for key in
                 ("background_zoom", "background_focus_x", "background_focus_y")) == (1.6, .3, .7)
    with monkeypatch.context() as restore_patch:
        restore_patch.setattr(desktop_glass.SilverDesktopApp, "_make_settings",
                              staticmethod(lambda: persisted))
        restored = desktop_glass.SilverDesktopApp(tmp_path)
        assert restored.background_fit == "custom"
        assert (restored.background_zoom, restored.background_focus_x, restored.background_focus_y) == (1.6, .3, .7)
        restored.close()
        restored.deleteLater()
    window._open_settings_now()
    fit_box = window._settings_dialog.findChild(desktop_panels.QComboBox, "wallpaperFit")
    position_box = window._settings_dialog.findChild(desktop_panels.QComboBox, "wallpaperPosition")
    fit_box.setCurrentIndex(fit_box.findData("fill"))
    position_box.setCurrentIndex(position_box.findData("top"))
    window._settings_dialog.accept()
    QApplication.processEvents()
    persisted = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    assert (persisted.value("background_fit"), persisted.value("background_position")) == ("fill", "top")
    assert QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat).value("background_image") == stored
    picture.unlink()
    assert not window._read_background(stored).isNull()
    assert not window._background_pixmap.isNull()

    QApplication.processEvents()
    sample = (window.width()-90, window.height()//2)
    blue_pixel = window.grab().toImage().pixelColor(*sample)
    warm = tmp_path / "warm.png"
    image.fill("#cf4936")
    assert image.save(str(warm))
    assert window._apply_background_selection(str(warm))
    QApplication.processEvents()
    warm_pixel = window.grab().toImage().pixelColor(*sample)
    assert warm_pixel.red() > blue_pixel.red() + 30
    assert blue_pixel.blue() > warm_pixel.blue() + 30

    window._open_settings_now()
    action(window._settings_dialog, "恢复透明").click()
    window._settings_dialog.accept()
    QApplication.processEvents()
    assert window._background_pixmap.isNull()
    assert not window._settings.value("background_image")


def test_closing_the_settings_window_keeps_the_old_preferences(window, monkeypatch):
    from PySide6.QtWidgets import QDialog

    class FakeBuilder:
        def __init__(self, target):
            self.dialog = QDialog(target)

        def build(self):
            return self.dialog

        def result(self):
            raise AssertionError("取消不应收集设置")

    monkeypatch.setattr(desktop_panels, "SettingsDialog", FakeBuilder)
    before = window.preferences
    window._open_settings_now()
    window._settings_dialog.done(QDialog.DialogCode.Rejected)
    QApplication.processEvents()
    assert window.preferences is before
    assert window._settings_dialog is None


def test_open_settings_defers_to_a_fresh_event_loop_turn(window, monkeypatch):
    calls = []
    monkeypatch.setattr(window, "_open_settings_now", lambda: calls.append("opened"))
    window.open_settings()
    assert calls == []                      # not opened inside the caller's stack
    QApplication.processEvents()
    assert calls == ["opened"]


def test_open_settings_reports_build_failures(window, monkeypatch):
    class Broken:
        def __init__(self, target):
            pass

        def build(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(desktop_panels, "SettingsDialog", Broken)
    window._open_settings_now()
    assert "打开设置失败" in window.status.text()


def test_open_settings_cancel_changes_nothing(window, monkeypatch):
    from PySide6.QtWidgets import QDialog

    class FakeBuilder:
        def __init__(self, target):
            self.dialog = QDialog(target)

        def build(self):
            return self.dialog

        def result(self):
            return Preferences()

    monkeypatch.setattr(desktop_panels, "SettingsDialog", FakeBuilder)
    before = window.preferences
    window._open_settings_now()
    window._settings_dialog.reject()
    QApplication.processEvents()
    assert window.preferences is before


def test_open_settings_is_blocked_while_busy(window, monkeypatch):
    called = []
    monkeypatch.setattr(desktop_panels, "SettingsDialog", lambda target: called.append(target))
    window.busy = True
    try:
        window.open_settings()
        QApplication.processEvents()
    finally:
        window.busy = False
    assert called == []
    assert "等待" in window.status.text()


def test_settings_dialog_is_populated_and_fits_on_screen(window):
    from PySide6.QtWidgets import QCheckBox, QLabel

    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    labels = [item.text() for item in dialog.findChildren(QLabel)]
    assert len(dialog.findChildren(QCheckBox)) >= 9     # 7 tools + 显示用量 + 显示耗时
    combos = dialog.findChildren(desktop_panels.QComboBox)
    # 模型 / 工具权限 / 界面主题 / 背景适配 / 背景位置 / 对话字体
    assert len(combos) == 6
    assert any(combo.objectName() == "settingsTheme" for combo in combos)
    assert len(dialog.findChildren(desktop_panels.QSpinBox)) == 1
    assert any("设置" in text for text in labels)
    assert any("模型" in text for text in labels)
    assert dialog._acrylic is False                     # opaque glass: never composites blank
    assert not dialog.isWindow()
    assert dialog.size() == window.main_stack.size()
    dialog.reject()
    QApplication.processEvents()
    assert window._settings_dialog is None


@pytest.mark.parametrize("size", [(940, 640), (1280, 820), (1660, 960)])
def test_settings_page_fills_remaining_area_at_different_sizes(window, size):
    from PySide6.QtCore import QPoint, QRect
    from PySide6.QtWidgets import QPushButton, QScrollArea
    window.resize(*size)
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    assert dialog.geometry() == window.main_stack.contentsRect()
    assert window.side.isVisible()
    assert not window.chat_panel.isVisible()
    assert len(dialog.findChildren(QScrollArea)) == 4  # 常规 / 模型 / 外观 / 工具
    for action in ("保存", "取消"):
        button = next(b for b in dialog.findChildren(QPushButton) if b.text() == action)
        assert button.isVisible()
        assert dialog.rect().contains(QRect(button.mapTo(dialog, QPoint()), button.size()))
    dialog.reject()
    QApplication.processEvents()


def test_settings_dialog_is_roomy_on_a_normal_screen(window):
    from PySide6.QtWidgets import QScrollArea

    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    assert dialog.width() >= 600 and dialog.height() >= 500
    assert len(dialog.findChildren(QScrollArea)) >= 1
    dialog.reject()
    QApplication.processEvents()


def test_settings_categories_keep_existing_controls_and_save_behavior(window):
    from PySide6.QtWidgets import QCheckBox, QComboBox, QListWidget, QSpinBox, QStackedWidget
    window._open_settings_now()
    page = window._settings_dialog
    navigation = page.findChild(QListWidget, "settingsCategories")
    contents = page.findChild(QStackedWidget, "settingsContents")
    assert [navigation.item(i).text() for i in range(navigation.count())] == ["常规", "模型", "外观", "工具"]
    page.findChild(QComboBox, "settingsProvider").setCurrentIndex(1)
    permission = page.findChild(QComboBox, "settingsPermission")
    permission.setCurrentIndex(permission.findData("acceptEdits"))
    page.findChild(QSpinBox, "settingsMaxIterations").setValue(9)
    page.findChild(QCheckBox, "settingsUsage").setChecked(False)
    navigation.setCurrentRow(2)
    assert contents.currentIndex() == 2
    assert page.findChild(QComboBox, "wallpaperFit").isVisible()
    navigation.setCurrentRow(3)
    assert contents.currentIndex() == 3
    for name in desktop_panels.BUILTIN_TOOLS:
        page.findChild(QCheckBox, f"settingsTool_{name}").setChecked(name in {"read_file", "bash"})
    navigation.setCurrentRow(0)
    assert page.findChild(QSpinBox, "settingsMaxIterations").value() == 9
    page.accept()
    QApplication.processEvents()
    assert window.provider_index == 1
    assert window.permission_mode == "acceptEdits"
    assert window.max_iterations == 9
    assert not window.show_usage
    assert window.enabled_tools == {"read_file", "bash"}
    assert window.main_stack.currentWidget() is window.chat_panel


def test_closing_settings_restores_chat_and_files_panel(window):
    window.resize(1280, 820)
    window._set_chat_mode(True)
    message = window._start_message("user", "保留当前对话")
    window._toggle_files()
    assert window.files_panel.isVisible()
    window._open_settings_now()
    assert not window.files_panel.isVisible()
    window._settings_dialog.reject()
    QApplication.processEvents()
    assert window.files_panel.isVisible()
    assert window.chat_panel.isVisible()
    assert window.transcript.messages[0] is message
    assert message.copy_text() == "保留当前对话"


def test_settings_dialog_closes_with_escape(window):
    from PySide6.QtTest import QTest

    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert window._settings_dialog is None


def test_settings_button_click_opens_the_dialog(window, monkeypatch):
    button = _sidebar_settings_button(window)
    calls = []
    monkeypatch.setattr(window, "_open_settings_now", lambda: calls.append("opened"))
    button.click()
    QApplication.processEvents()
    assert calls == ["opened"]


def test_settings_dialog_has_a_visible_close_button(window):
    from PySide6.QtWidgets import QPushButton

    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    closes = [w for w in dialog.findChildren(QPushButton) if w.text() == "×"]
    assert len(closes) == 1
    closes[0].click()
    QApplication.processEvents()
    assert window._settings_dialog is None


def _sidebar_settings_button(window):
    layout = window.side.layout()
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item.layout() is None:
            continue
        for position in range(item.layout().count()):
            widget = item.layout().itemAt(position).widget()
            if widget is not None and getattr(widget, "text", lambda: "")() == "设置":
                return widget
    raise AssertionError("侧栏找不到设置按钮")


def test_settings_button_sits_at_the_bottom_left(window):
    button = _sidebar_settings_button(window)
    layout = window.side.layout()
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item.layout() is None:
            continue
        widgets = [item.layout().itemAt(i).widget() for i in range(item.layout().count())]
        if button in widgets:
            version = next(w for w in widgets if w and "本地工作台" in getattr(w, "text", lambda: "")())
            assert widgets.index(button) < widgets.index(version)
            return
    raise AssertionError("设置按钮不在页脚里")


def test_turn_registry_honours_enabled_tools(tmp_path, monkeypatch):
    from codepulse.llm import StreamEnd, TextDelta

    captured = {}
    real_agent = desktop_loop.Agent

    class RecordingAgent(real_agent):
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)
            super().__init__(*args, **kwargs)

    class Provider:
        name = model = "offline-test"

        async def stream(self, request):
            yield TextDelta("好的")
            yield StreamEnd()

    monkeypatch.setattr(desktop_loop, "Agent", RecordingAgent)
    monkeypatch.setattr(desktop_loop, "new_provider", lambda cfg: Provider())
    worker = SimpleNamespace(
        project=tmp_path, providers=[SimpleNamespace(name="t", model="t")], provider_index=0,
        conversation=Conversation(), session_id="tools-test", messages=__import__("queue").Queue(),
        permission_mode="default", enabled_tools={"read_file", "grep"}, max_iterations=5,
        _ask_permission=lambda request: None,
        _submit_worker=lambda coro: __import__("asyncio").run(coro),
    )
    worker.conversation.add_user("你好")
    desktop_loop.TurnRunner._run_turn(worker)
    names = {item["name"] for item in worker.live_registry.definitions()}
    assert {"read_file", "grep"} <= names
    assert "bash" not in names and "write_file" not in names
    assert captured["max_iterations"] == 5


# ── 面板动作 ──────────────────────────────────────────────────

def test_insert_prompt_fills_the_input(window):
    window._insert_prompt("/commit ")
    assert window.input.toPlainText() == "/commit "


def test_clear_active_skills(window):
    window.active_skills.activate("commit", "正文")
    window._clear_active_skills()
    assert window.active_skills.names() == []


def test_show_task_detail_prints_summary(window):
    task = BackgroundTask(id="t7", name="扫描", sub_agent=None, conv=Conversation(), task="扫描依赖")
    task.status = Status.COMPLETED
    task.result = "没有发现问题"
    window.task_manager._tasks["t7"] = task
    window._show_task_detail("t7")
    text = window.transcript.toPlainText()
    assert "t7" in text and "没有发现问题" in text


def test_show_task_detail_reports_missing_task(window):
    window._show_task_detail("nope")
    assert "找不到任务" in window.status.text()


# ── 面板与宿主的边界（P2-19）───────────────────────────────────

def test_window_forwards_file_widgets_to_the_dock(window):
    """窗口上的三个文件控件其实是 dock 的；窗口只做只读转发。"""
    assert window.files is window.dock.files_tree
    assert window.file_model is window.dock.file_model
    assert window.files_proxy is window.dock.files_proxy
    window._populate_files()  # 转发出来的代理/模型是可用的
    assert window.files.model() is window.files_proxy


def test_dock_builds_without_any_host_private_methods(qapp):
    """面板只依赖注入的动作，宿主是谁、有没有那些私有方法都无所谓。"""
    from PySide6.QtWidgets import QWidget

    calls = []
    actions = desktop_panels.DockActions(
        toggle_files=lambda: calls.append("toggle"),
        open_file=lambda index: calls.append(("open", index)),
        cancel_background_task=lambda task_id: calls.append(("cancel", task_id)),
        show_task_detail=lambda task_id: calls.append(("detail", task_id)),
        clear_active_skills=lambda: calls.append("clear"),
        insert_prompt=lambda text: calls.append(("prompt", text)),
        rewind=lambda arguments: calls.append(("rewind", arguments)),
        new_chat=lambda: calls.append("new"),
        relayout=lambda: calls.append("relayout"),
    )
    host = QWidget()  # 刻意不用 SilverDesktopApp
    dock = desktop_panels.DockController(host, QWidget(), actions)
    try:
        assert dock.files_tree is not None
        assert dock.files_proxy.sourceModel() is dock.file_model
        # 宿主没有被动态挂属性：窗口的属性集不再取决于 dock 是否构造过
        for name in ("file_model", "files_proxy", "files", "dock"):
            assert not hasattr(host, name)
        # 动作是注入进来的，调用即回调宿主给的那两个
        dock.actions.toggle_files()
        dock.actions.insert_prompt("/commit ")
        assert calls == ["toggle", ("prompt", "/commit ")]
    finally:
        host.deleteLater()


def test_hovering_the_context_ring_shows_the_one_line_chip(window):
    """悬停圆环弹**一行气泡**（用户指定："鼠标放在小圈上就可以显示"）。

    内容就是 ContextPopup 的单行 usage（"0.6% · 713 / 128.0K 上下文已使用"）；
    大卡（账号·模型 / 输入输出 / 链接）属于已被去掉的侧栏服务卡。
    """
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    ring = window.context_ring
    ring.hide_popup()
    ring.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
    QApplication.processEvents()
    assert ring.popup.isVisible(), "悬停圆环没有弹一行气泡"
    assert "上下文已使用" in ring.popup.usage.text()
    assert "\n" not in ring.popup.usage.text(), "气泡必须只有一行"
    ring.leaveEvent(QEvent(QEvent.Type.Leave))
    assert not ring.popup.isVisible()
