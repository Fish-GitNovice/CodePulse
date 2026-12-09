"""Behavioral and geometry checks for the black/white desktop workbench."""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QListWidget, QLineEdit, QPushButton, QComboBox, QLabel, QStackedWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_preferences_ui import category_row
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.settings.desktop_settings_widgets import SettingRow, SettingsSwitch
from codepulse.desktop.shell.desktop_aether import StarterButton
from codepulse.conversation import Conversation
from codepulse.sessions import save_session


@pytest.fixture(scope="module")
def app():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(providers=[
        SimpleNamespace(name="local", model="a-model-with-a-very-long-name-for-layout-checks")]))
    w = desktop_glass.SilverDesktopApp(tmp_path)
    w.show()
    QTest.qWait(50)
    yield w
    popup = QApplication.activePopupWidget()
    if popup:
        popup.close()
    w.close()
    w.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def settle(window):
    QApplication.processEvents()
    window._layout_stage()
    QTest.qWait(30)


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("size", [(940, 640), (1280, 820), (1660, 960)])
def test_composer_lifts_in_empty_state_and_controls_stay_inside_bounds(window, mode, size):
    window.apply_theme(mode)
    window.resize(*size)
    settle(window)
    empty = window.composer.mapTo(window.stage, QPoint())
    empty_width = window.composer.width()
    # 空会话：输入卡抬到窗口中部的参考位置，不再贴着底边。
    assert empty.y() < window.stage.height() * .62
    window._set_chat_mode(True)
    settle(window)
    chat = window.composer.mapTo(window.stage, QPoint())
    # 进入对话后输入卡回到窗口底部。封顶值换档（空会话 780 → 对话 900），
    # 所以左缘可能跟着平移最多 (900-780)/2；两张卡各自居中，左右留白相等。
    lane = window.stage.width()
    assert abs(empty.x() - (lane - empty.x() - empty_width)) <= 1, "空会话输入卡必须居中"
    assert abs(chat.x() - (lane - chat.x() - window.composer.width())) <= 1, "对话态输入卡必须居中"
    assert chat.y() > empty.y()
    for control in (window.add_button, window.permission_menu, window.provider_menu, window.send_controls):
        origin = control.mapTo(window.composer, QPoint())
        assert origin.x() >= 0
        assert origin.x() + control.width() <= window.composer.width()
        assert origin.y() + control.height() <= window.composer.height()
    window.input.setPlainText("第一行\n第二行\n第三行\n第四行")
    settle(window)
    assert window.composer.mapTo(window.stage, QPoint()).y() < chat.y()
    assert window.compose_group.geometry().bottom() < window.stage.height()
    bottom_gap = window.stage.height() - (window.compose_group.geometry().bottom() + 1)
    assert bottom_gap == desktop_glass.COMPOSER_BOTTOM_MARGIN
    assert window.window_resize.BORDER < bottom_gap < 24


def test_composer_toolbar_matches_the_bare_reference_look(window):
    """参考图一：工具栏是裸图标 + 灰后缀，不再铺灰胶囊底。

    模型和推理等级共用一个入口；旧输出详略控件不再占用工具栏。
    发送键启用时是淡蓝圆。
    """
    assert not window.add_button.property("lightIsland")
    assert window.permission_menu.property("composerFlat")
    assert window.provider_menu.property("composerFlat")
    assert window.provider_menu.reasoning_selector is window.reasoning_menu
    assert window.capability_menu.isHidden()
    assert window.reasoning_menu.isHidden()

    window.input.setPlainText("检查一下这个模块")
    settle(window)
    assert window.send_button.isEnabled()
    image = window.send_button.grab().toImage()
    dpr = image.devicePixelRatio()
    sample = image.pixelColor(round(window.send_button.width() / 2 * dpr), round(6 * dpr))
    from codepulse.glass.controls import send_fill
    expected = send_fill()
    assert abs(sample.red() - expected.red()) <= 12 and abs(sample.blue() - expected.blue()) <= 12, (
        f"发送键底色应匹配就绪主色 {expected.name()}，实际 {sample.name()}"
    )


def test_status_toast_is_a_white_card_at_the_top_of_the_chat_pane(window):
    window.apply_theme(theme.LIGHT)
    settle(window)
    toast = window.status_toast
    text = "项目已移除，2 条聊天记录已删除，项目文件夹保留"
    toast.show_message(text, timeout=5000)
    QApplication.processEvents()

    panel_origin = window.main_panel.mapTo(window, QPoint())
    assert toast.tone_for(text) == "positive"
    assert toast._tone == "positive"
    # 水平居中锚在整个窗口（对齐 WorkBuddy），不是被侧栏挤偏的会话栏中心。
    assert abs(toast.geometry().center().x() - window.width() // 2) <= 1
    card_top = toast.geometry().top() + toast.SHADOW_PAD
    assert panel_origin.y() < card_top <= panel_origin.y() + 16
    assert toast.geometry().bottom() < panel_origin.y() + window.main_panel.height() // 2

    image = toast.grab().toImage()
    ratio = image.devicePixelRatio()

    def pixel(x, y):
        return image.pixelColor(round(x * ratio), round(y * ratio))

    card = pixel(toast.width() // 2, toast.SHADOW_PAD + 4)
    assert min(card.red(), card.green(), card.blue()) >= 245, card.name()
    icon = pixel(toast.SHADOW_PAD + 17, toast.SHADOW_PAD + toast.CARD_HEIGHT // 2 - 6)
    assert icon.green() > icon.red() and icon.green() > icon.blue(), icon.name()


def test_empty_state_shows_greeting_above_the_composer(window):
    # 三张起步卡没有被加回来；空会话是「问候语 + 输入卡」。
    assert window.welcome.isVisible()
    assert window.welcome.findChildren(StarterButton) == []
    hero = window.findChild(QLabel, "hero")
    assert hero is not None and hero.isVisible()
    assert hero.text() == "让我们向未知前行"
    # 占位文案就是一句招呼；2026-11-16 用户把「今天帮你做些什么？ / 调用技能与指令」换掉。
    assert window.input.placeholderText() == "有什么我可以帮你的吗？"
    assert hero.mapTo(window.stage, QPoint()).y() < window.composer.mapTo(window.stage, QPoint()).y()
    composer = window.composer.mapTo(window.stage, QPoint())
    picker = window.workspace_picker
    assert picker.x() == composer.x() + 12
    assert picker.geometry().bottom() < composer.y()
    assert composer.y() - picker.geometry().bottom() <= 5
    assert window.welcome.geometry().bottom() < picker.y()
    assert window.input.isVisible() and window.composer.isVisible()

    window._set_chat_mode(True)
    settle(window)
    assert not window.welcome.isVisible()
    assert not hero.isVisible()


def test_greeting_has_no_subpixel_color_fringes(window):
    """26px 问候语必须是灰阶抗锯齿，不能带 ClearType 的蓝橙彩边。

    Windows 的 DirectWrite 对 drawText 一律走次像素渲染，Qt 6.12 里
    `NoSubpixelAntialias` 并不生效，所以问候语改走字形轮廓填充。这里直接量
    像素：抗锯齿像素应当落在「背景 → 墨色」的直线上，色相偏离的就是彩边。
    """
    window.apply_theme(theme.LIGHT)
    settle(window)
    hero = window.findChild(QLabel, "hero")
    assert isinstance(hero, desktop_glass.OutlineLabel)

    image = window.grab().toImage()
    ratio = image.devicePixelRatio() or 1.0
    origin = hero.mapTo(window, QPoint(0, 0))
    crop = image.copy(QRect(round(origin.x() * ratio), round(origin.y() * ratio),
                            round(hero.width() * ratio), round(hero.height() * ratio)))
    crop = crop.convertToFormat(QImage.Format.Format_RGB32)

    background = crop.pixelColor(0, 0)
    bg = (background.red(), background.green(), background.blue())
    ink = min(((crop.pixelColor(x, y).red(), crop.pixelColor(x, y).green(), crop.pixelColor(x, y).blue())
               for y in range(crop.height()) for x in range(crop.width())), key=sum)
    span = sum(bg) / 3 - sum(ink) / 3
    assert span > 60, "问候语没画出来"

    total = fringed = 0
    for y in range(crop.height()):
        for x in range(crop.width()):
            color = crop.pixelColor(x, y)
            point = (color.red(), color.green(), color.blue())
            average = sum(point) / 3
            if average > sum(bg) / 3 - 8:      # 背景与几乎透明的边缘不算
                continue
            total += 1
            blend = max(0.0, min(1.0, (sum(bg) / 3 - average) / span))
            expected = [bg[i] + (ink[i] - bg[i]) * blend for i in range(3)]
            if max(abs(point[i] - expected[i]) for i in range(3)) > 24:
                fringed += 1

    assert total > 200
    assert fringed / total < .02, f"问候语带彩边：{fringed}/{total}"


def test_projects_and_recent_chats_have_independent_navigation(window):
    nav = window.sidebar_navigation
    assert window.navigation_sidebar.isVisible()
    # 「空间总览」按钮与空间工作区页已删除：侧栏空间树是唯一空间入口。
    assert not hasattr(nav, "project_destination")
    assert not hasattr(window, "library_page")
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert not window.navigation_sidebar.isVisible()
    QTest.mouseClick(window.side_toggle, Qt.MouseButton.LeftButton)
    settle(window)
    assert not hasattr(window, "session_search")
    assert not hasattr(nav, "header_search")
    QTest.mouseClick(window.new_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.main_stack.currentWidget() is window.chat_panel
    assert window.navigation_sidebar.isVisible()


def test_settings_search_filters_actual_options_and_closing_keeps_the_choice(window):
    original = window.preferences.theme
    window._open_settings_now()
    page = window._settings_dialog
    assert page is not None
    categories = page.findChild(QListWidget, "settingsCategories")
    search = page.findChild(QLineEdit, "settingsSearch")
    search.setText("run")
    settle(window)
    assert categories.currentRow() == category_row("tools")
    visible = [row for row in page.findChildren(SettingRow) if row.isVisible()]
    assert len(visible) == 1 and visible[0].control.objectName() == "settingsTool_run"
    search.setText("definitely-no-setting")
    settle(window)
    assert not any(row.isVisible() for row in page.findChildren(SettingRow))
    search.clear()
    categories.setCurrentRow(category_row("general"))
    settle(window)
    from theme_actions import choose_theme
    assert page.findChild(QComboBox, "settingsTheme") is None
    other = theme.DARK if original == theme.LIGHT else theme.LIGHT
    choose_theme(window, other)
    settle(window)
    assert theme.current() == other
    QTest.keyClick(page, Qt.Key.Key_Escape)
    settle(window)
    # 即改即存：Esc 只关页，不回滚——主题停在刚选的那一档。
    assert window._settings_dialog is None and theme.current() == other


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_narrow_settings_forms_and_footer_stay_reachable(window, mode):
    window.apply_theme(mode)
    window.resize(940, 640)
    window._open_settings_now()
    settle(window)
    page = window._settings_dialog
    assert page is not None
    categories = page.findChild(QListWidget, "settingsCategories")
    for index in range(categories.count()):
        categories.setCurrentRow(index)
        settle(window)
        for row in page.findChildren(SettingRow):
            if not row.isVisible():
                continue
            assert row.control.geometry().right() <= row.width()
        # 设置项即改即存：页脚那排「保存 / 取消」和「返回对话」都已删除。
        assert page.findChild(QPushButton, "settingsPrimary") is None, "保存按钮又回来了"
        assert page.findChild(QPushButton, "preferencesBack") is None, "返回对话按钮又回来了"


def test_tool_selection_cannot_silently_enable_a_disabled_tool_on_save(window):
    window._open_settings_now()
    page = window._settings_dialog
    assert page is not None
    page.findChild(QListWidget, 'settingsCategories').setCurrentRow(category_row('tools'))
    switches = [box for box in page.findChildren(SettingsSwitch)
                if box.objectName().startswith("settingsTool_")]
    read_box = next(box for box in switches if box.objectName() == "settingsTool_read")
    for box in switches:
        if box is not read_box:
            box.setChecked(False)
    remaining = [box for box in switches if box.isChecked()]
    assert len(remaining) == 1 and remaining[0] is read_box and not remaining[0].isEnabled()
    assert window._settings_builder.result().enabled_tools == ("read",)


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_menu_keyboard_selection_and_theme_readability(window, mode):
    window.apply_theme(mode)
    window.activateWindow()
    window.input.setFocus()
    QTest.qWait(30)
    selector = window.permission_menu
    selector.showPopup()
    QTest.qWait(30)
    popup = selector.popup
    assert popup is not None
    # 窗口顶部那一圈是透明投影环（宽度随 `POPUP_MARGIN` 变），写死坐标会量到影子
    # 或边框上。这里按像素自己找卡面上沿：中轴线上第一个不透明的行就是卡片内沿。
    image = popup.grab().toImage()
    column = popup.width() // 2
    card_top = next(y for y in range(image.height()) if image.pixelColor(column, y).alpha() == 255)
    sample = image.pixelColor(column, card_top + 3)
    assert abs(sample.lightness() - QColor(theme.token("sheet")).lightness()) < 12
    focused = QApplication.focusWidget()
    QTest.keyClick(focused or popup, Qt.Key.Key_Space)
    confirmation = selector.confirmation_dialog
    assert confirmation is not None
    confirmation.acknowledgement.setChecked(True)
    confirmation.allow_button.click()
    settle(window)
    assert selector.currentData() == "bypassPermissions"


def _ink_margins(widget):
    """Return the left/right margins of painted (non-background) pixels."""
    image = widget.grab().toImage()
    points = [
        (x, y)
        for y in range(image.height())
        for x in range(image.width())
        if image.pixelColor(x, y).alpha() > 0
        and image.pixelColor(x, y).lightness() < 210
    ]
    assert points, "选择器没有画出内容"
    xs = [point[0] for point in points]
    scale = image.devicePixelRatio() or 1
    return min(xs) / scale, (image.width() - 1 - max(xs)) / scale


def test_composer_permission_chip_centres_icon_and_label(app):
    """短标签不再贴左：图标 + 文字作为一个整体在胶囊里居中。"""
    from codepulse.glass.controls import GlassSelector

    selector = GlassSelector("工具权限")
    selector.setProperty("composerFlat", True)
    selector.setProperty("hideArrow", True)
    selector.addItem("完全访问", "bypassPermissions", icon="permission-full")
    selector.resize(selector.sizeHint())
    original = theme.current()
    try:
        theme.set_theme(theme.LIGHT)
        left, right = _ink_margins(selector)
    finally:
        theme.set_theme(original)
        selector.deleteLater()
    assert abs(left - right) <= 2.5, f"图标/文字偏了：左 {left}px，右 {right}px"


def test_model_reasoning_chip_centres_model_suffix_and_arrow(app):
    """模型名 + 推理档位 + 箭头要作为一个整体左右对称。"""
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector
    from codepulse.glass.controls import GlassSelector

    provider = ModelReasoningSelector()
    provider.addItem("gpt-5.6-sol", "local")
    provider.setCurrentIndex(0)
    level = GlassSelector("推理等级")
    level.addItem("均匀", "medium")
    level.setCurrentIndex(0)
    provider.bind_reasoning(level)
    provider.resize(provider.sizeHint())
    original = theme.current()
    try:
        theme.set_theme(theme.LIGHT)
        left, right = _ink_margins(provider)
    finally:
        theme.set_theme(original)
        provider.deleteLater()
    assert abs(left - right) <= 2.5, f"模型名/推理档位偏了：左 {left}px，右 {right}px"


def test_workspace_narrow_window_keeps_library_independent(window, tmp_path):
    path = tmp_path / "sample.py"
    path.write_text("print('hello')\n", encoding="utf-8")
    window.resize(940, 640)
    window.file_workspace.set_open(True)
    settle(window)
    # 导航栏的显隐与宽度只跟用户手势、工具栏开关走（见 desktop_navigation_resize）：
    # 窄窗口打开文件工作区不再自动折叠，聊天列被压窄是可以接受的代价。
    sidebar = window.navigation_sidebar
    assert sidebar.isVisible()
    assert sidebar.width() == 258
    assert window.file_workspace.isVisible()
    assert window.stage.width() > 0
    window.file_workspace.open_file(path)
    QTest.qWait(150)
    assert window.file_workspace.active_path == path
    narrow_stage = window.stage.width()
    window.file_workspace.set_open(False)
    settle(window)
    assert sidebar.isVisible() and sidebar.width() == 258
    assert window.stage.width() > narrow_stage


def test_failed_settings_save_keeps_the_draft_open(window, monkeypatch):
    from codepulse.desktop.shell import desktop_panels
    window._open_settings_now()
    page = window._settings_dialog
    from codepulse.desktop.settings.desktop_settings_widgets import FontSizeChoice
    count = page.findChild(FontSizeChoice, "appearance_chat_font_size")
    count.setValue(18)
    monkeypatch.setattr(desktop_panels, "save_window_preferences", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    page.accept()
    settle(window)
    assert window._settings_dialog is page
    assert count.value() == 18
    feedback = page.findChild(QLabel, "settingsFeedback")
    assert "disk full" in feedback.text()


def test_opening_history_from_sidebar_replaces_the_stage_reference(window):
    for index in range(2):
        conv = Conversation()
        conv.add_user(f"task {index}")
        conv.add_assistant(f"reply {index}")
        save_session(str(window.project), f"sample-{index}", conv, title=f"Session {index}")
    window._refresh_sessions()
    settle(window)
    item = window.sessions_box.item(0)
    window._open_selected_session(item)
    for _ in range(100):
        settle(window)
        if window.main_stack.currentWidget() is window.chat_panel:
            break
    assert window.main_stack.currentWidget() is window.chat_panel
    assert window.stage.transcript is window.transcript
    assert "reply" in window.transcript.toPlainText()


def test_appearance_text_remains_readable_after_both_theme_transitions(window):
    from PySide6.QtWidgets import QLabel
    from theme_actions import choose_theme
    window._open_settings_now()
    page = window._settings_dialog
    categories = page.findChild(QListWidget, "settingsCategories")
    for cat_name, expected_texts in (
        ("general", {"通用", "能力档位、发送方式与运行偏好", "默认能力模式"}),
        ("appearance", {"外观", "主题模式、排版字体、玻璃质感与对话展示", "字号大小"}),
    ):
        categories.setCurrentRow(category_row(cat_name))
        for mode in (theme.DARK, theme.LIGHT):
            choose_theme(window, mode)
            settle(window)
            labels = [label for label in page.findChildren(QLabel)
                      if label.isVisible() and label.text() in expected_texts]
            assert len(labels) >= 3
            for label in labels:
                ink = label.palette().color(label.foregroundRole())
                def luminance(color):
                    parts = [color.redF(), color.greenF(), color.blueF()]
                    parts = [x/12.92 if x <= .04045 else ((x+.055)/1.055)**2.4 for x in parts]
                    return sum(a*b for a,b in zip(parts, (.2126, .7152, .0722)))
                a, b = sorted([luminance(ink), luminance(QColor(theme.token("canvas")))])
                assert (b+.05)/(a+.05) >= 4.5, (label.text(), ink.name(), mode)


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("size", [(940, 640), (1880, 1000)])
def test_all_settings_categories_keep_a_centered_readable_column(window, mode, size):
    from codepulse.desktop.settings.desktop_settings_widgets import CenteredSettingsPage
    window.apply_theme(mode)
    window.resize(*size)
    window._open_settings_now()
    settle(window)
    page = window._settings_dialog
    categories = page.findChild(QListWidget, "settingsCategories")
    stack = page.findChild(QStackedWidget, "settingsContents")
    column_spans = []
    for index in range(categories.count()):
        categories.setCurrentRow(index)
        settle(window)
        scroll = stack.currentWidget()
        assert isinstance(scroll, CenteredSettingsPage)
        column = scroll.content
        left = column.mapTo(scroll.viewport(), QPoint()).x()
        right = scroll.viewport().width() - left - column.width()
        assert abs(left - right) <= 1
        assert 0 < column.width() <= 640
        column_spans.append((column.mapTo(page, QPoint()).x(), column.width()))
        assert scroll.horizontalScrollBar().maximum() == 0
        for row in column.findChildren(SettingRow):
            if row.isVisible():
                assert row.control.geometry().right() < row.width()
        assert page.findChild(QPushButton, "preferencesBack") is None
    assert len(set(column_spans)) == 1


def test_legacy_system_theme_follows_system_without_a_settings_selector(window, monkeypatch):
    from theme_actions import choose_theme
    resolved = {"mode": theme.LIGHT}
    original = theme.resolve
    monkeypatch.setattr(theme, "resolve", lambda name, **kwargs:
                        resolved["mode"] if name == theme.SYSTEM else original(name, **kwargs))
    window._open_settings_now()
    settle(window)
    page = window._settings_dialog
    assert page.findChild(QComboBox, "settingsTheme") is None
    choose_theme(window, theme.SYSTEM)
    settle(window)
    assert theme.current() == theme.LIGHT
    assert window.preferences.theme == theme.SYSTEM
    resolved["mode"] = theme.DARK
    window._on_system_scheme_changed()
    settle(window)
    assert theme.current() == theme.DARK
    assert window.preferences.theme == theme.SYSTEM
    page.accept()
    settle(window)
    assert window.preferences.theme == theme.SYSTEM
    window._open_settings_now()
    settle(window)
    assert window._settings_dialog.findChild(QComboBox, "settingsTheme") is None
    assert window.theme_toggle.accessibleName() == '切换为浅色'



@pytest.mark.parametrize("kind,failed,enabled,opens", [
    ("deliver", False, True, True),
    ("read", False, True, False), ("write", False, True, False),
    ("deliver", True, True, False),
    ("deliver", False, False, False),
])
def test_artifact_panel_uses_real_successful_outputs(window, kind, failed, enabled, opens):
    from codepulse.agent import ToolPhase, ToolEvent
    from codepulse.tool import Result
    path = window.project / "output.txt"
    path.write_text("actual output", encoding="utf-8")
    window.preferences.auto_expand_artifacts = enabled
    panel = window.file_workspace
    panel.set_open(False)
    panel.present_tool_output(ToolEvent("call", kind, {"path": "output.txt"}, ToolPhase.END,
                                       Result("done", is_error=failed)))
    settle(window)
    assert panel.isVisible() is opens
    if opens:
        assert panel.active_path == path
        panel.findChild(QPushButton, "artifactClose").click()
        settle(window)
        assert not panel.isVisible()


def test_running_turn_defers_the_workspace_auto_expand(window):
    """运行中交付：右栏要等本轮结束再展开。

    运行中就把成品面板顶开，读起来是「结果已经出来了」，可对话页脚还挂着
    「正在准备工具调用…」——两处说法互相打脸。
    """
    from codepulse.agent import ToolPhase, ToolEvent
    from codepulse.tool import Result
    path = (window.project / "page.html").resolve()
    path.write_text("<html></html>", encoding="utf-8")
    window.preferences.auto_expand_artifacts = True
    panel = window.file_workspace
    panel.set_open(False)
    window.busy = True
    try:
        panel.present_tool_output(ToolEvent("d", "deliver", {"path": "page.html"}, ToolPhase.END,
                                           Result("done")))
        settle(window)
        assert not panel.isVisible()
        assert panel._pending_output == path
    finally:
        window.busy = False
    # 收尾走的是对话区那条路径（`Transcript.set_busy(False)`），不是直接调面板。
    window.transcript.set_busy(False)
    settle(window)
    assert panel.isVisible()
    assert panel.active_path == path


def test_artifact_copy_preserves_actual_file(window):
    path = window.project / "output.txt"
    path.write_text("输出内容\nline 2", encoding="utf-8")
    panel = window.file_workspace
    panel.open_file(path)
    for _ in range(60):
        QTest.qWait(20)
        if panel.text.toPlainText():
            break
    panel.copy_artifact.click()
    assert QApplication.clipboard().text() == "输出内容\nline 2"
    assert path.read_text(encoding="utf-8") == "输出内容\nline 2"


def test_user_bubble_contrast_survives_theme_switch(window):
    window._set_chat_mode(True)
    window._start_message("user", "这是用户消息", "你")
    row = window.transcript.messages[-1]
    for mode in (theme.DARK, theme.LIGHT, theme.DARK):
        window.apply_theme(mode)
        settle(window)
        fragment = row.body.document().firstBlock().begin().fragment()
        # Both existing text and its bubble follow live theme changes.
        assert fragment.charFormat().foreground().color().name() == theme.color(typography.INK).name()
        bubble = row.user_bubble.grab().toImage()
        assert bubble.pixelColor(bubble.width() // 2, 3).name() == theme.tokens()['user_bg']
        assert row.column.width() < window.transcript.viewport().width()
