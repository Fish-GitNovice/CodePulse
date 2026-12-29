"""The context meter, workspace geometry and the settings dialog."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_loop
from codepulse.desktop.shell import desktop_panels
from codepulse.conversation import Conversation
from codepulse.desktop.theme.desktop_typography import FONT_FAMILY, LATIN_FONT_FAMILY
from codepulse.preferences import Preferences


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


@pytest.mark.parametrize("theme_name", ["light", "dark"])
@pytest.mark.parametrize("size", [(940, 640), (1280, 820), (1660, 960)])
def test_workspace_keeps_window_buttons_at_the_window_edge(window, request, theme_name, size):
    from PySide6.QtCore import QPoint

    previous_theme = desktop_glass.theme.current()
    request.addfinalizer(lambda: window.apply_theme(previous_theme))
    window.apply_theme(theme_name)
    window.resize(*size)
    QApplication.processEvents()

    assert window.topbar.mapTo(window, QPoint()).x() + window.topbar.width() == window.width() - desktop_glass.MAIN_PANEL_MARGIN
    for button in (window.min_button, window.max_button, window.close_button):
        assert button.isVisible()
        assert button.mapTo(window, QPoint()).x() + button.width() <= window.width()
    # 「⌁ 已回复」状态条已删除：顶栏现在直接贴着对话区上缘。
    toggle = window.file_workspace.toggle_button
    assert toggle.parentWidget() is window.topbar
    assert toggle.mapTo(window, QPoint()).y() >= 0 and toggle.geometry().bottom() <= window.topbar.height()


# ── 模型旁的上下文圆环 ────────────────────────────────────────

def test_context_ring_sits_next_to_the_model_selector(window):
    layout = window.toolbar
    widgets = [layout.itemAt(index).widget() for index in range(layout.count())]
    assert window.context_ring in widgets
    assert widgets.index(window.context_ring) < widgets.index(window.provider_menu)
    assert window.context_ring.width() == window.context_ring.height() == desktop_panels.ContextRing.DIAMETER


def test_context_ring_centres_on_the_model_name(window):
    """圆心要和模型名「中心对中心」。

    模型名由 ``GlassSelector`` 经 ``draw_text_centred`` 绘制：它先把字形按视觉
    中心对齐（Qt 的 ``AlignVCenter`` 居中的是 ascent+descent 行盒，比字形中心
    低一线，所以整体上移了 ``visual_centre_shift``）。圆环要跟同一条中线走，
    换模型名也要跟着重算。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QFontMetricsF

    from codepulse.desktop.theme import desktop_typography as typography

    # 圆环只在对话态显示；先切进对话态，让它真的进入布局、拿到几何再量对齐。
    window._set_chat_mode(True)
    QApplication.processEvents()
    ring, menu = window.context_ring, window.provider_menu
    assert ring.property("composerCompact")
    # 圆环和模型选择器在同一行里各自垂直居中，两边的 y 才可比。
    assert ring.parentWidget() is menu.parentWidget()

    def text_centre():
        metrics = QFontMetricsF(menu.font(), menu)
        top = menu.mapTo(window, QPoint(0, 0)).y()
        baseline = top + menu.height() / 2 + (metrics.ascent() - metrics.descent()) / 2
        glyphs = metrics.tightBoundingRect(menu.text())
        return (baseline + (glyphs.top() + glyphs.bottom()) / 2
                - typography.visual_centre_shift(menu.font()))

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
    provider_cfg = window.providers[window.provider_index]
    expected_threshold = desktop_panels.compaction_threshold(200_000, getattr(provider_cfg, "max_output_tokens", None))
    assert window.context_ring.threshold == expected_threshold == 164_904
    assert 0 < window.context_ring.ratio() < 1
    assert not window.context_ring.toolTip()
    assert "上下文" in window.context_ring.accessibleDescription()


def test_context_ring_forgets_the_previous_session_on_new_chat(window, qapp):
    """新会话第一帧不能顶着上一场的用量。

    用户截图：重开一个新的会话后，输入栏模型名旁的圆环画着一圈三成的弧，
    像"还没开口就用了三成上下文"。`used` 是 `refresh` 那一刻秤好存下来的，
    而 `new_chat` 换掉的是 `app_window.conversation` 这个**对象本身**，以前
    没有任何人回头再刷一次圆环。
    """
    conversation = window.conversation
    conversation.add_user("先把列表页的卡片高度改掉。" * 40)
    conversation.update_usage(48_000, 1_200, cache_read=6_000)
    for index in range(6):
        conversation.add_assistant(f"第 {index} 段分析。" * 200)
    window.context_ring.refresh()
    assert window.context_ring.used > 0

    window.new_chat()
    qapp.processEvents()
    assert window.conversation.history == []
    assert window.context_ring.used == 0
    assert window.context_ring.ratio() == 0


def test_context_ring_meters_a_swapped_conversation_on_the_next_frame(window):
    """切项目 / 编辑后重发直接换 `conversation` 对象，不经过 `refresh`。

    这两条路径只把 `w.conversation` 指向新对象，圆环得自己发现"读数不是这一场
    的"，否则新页面继续显示上一场的百分比。
    """
    # 对话态圆环才可见；可见才有 paintEvent → `_sync_conversation` 的重称。
    window._set_chat_mode(True)
    window.conversation.add_user("上一场聊了很多。" * 300)
    window.context_ring.refresh()
    assert window.context_ring.used > 0

    window.conversation = Conversation()          # 换对象，故意不调 refresh
    window.context_ring.repaint()
    assert window.context_ring.used == 0
    assert window.context_ring.ratio() == 0


def test_context_popup_matches_the_reference_layout(window):
    window.conversation.add_user("你好" * 100)
    window.context_window = 258_000
    popup = window.context_ring.popup
    window.context_ring.show_popup()
    assert popup.isVisible()
    assert popup.usage.text().startswith("已使用 ") and "%" in popup.usage.text()
    assert "/ 258K" in popup._fraction.text()
    assert "\n" not in popup.usage.text()
    window.context_ring.hide_popup()
    assert not popup.isVisible()


def test_context_popup_is_an_in_window_card(window):
    popup = window.context_ring.popup
    assert popup.parentWidget() is window          # not a separate top-level window
    assert not popup.isWindow()
    # 卡片要接住鼠标：文字可圈选，点在卡面上不能穿透到对话区。
    assert not popup.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    window.conversation.add_user("你好")           # 空会话不弹气泡，先造一条消息
    window.context_ring.show_popup()
    from PySide6.QtCore import QPoint

    # 卡片悬在圆环**可见外沿**上方，留一条呼吸缝，不压住胶囊本身。
    rect, stroke = window.context_ring._ring_geometry()
    circle_top = window.context_ring.mapTo(window, QPoint(0, 0)).y() + rect.top() - stroke / 2
    assert popup.geometry().bottom() <= circle_top - 8, "卡片压住了圆环"
    assert popup.geometry().right() <= window.width()
    window.context_ring.hide_popup()


def test_context_popup_uses_crisp_regular_fonts(window):
    popup = window.context_ring.popup
    # 主用量使用原生 Bold，分数和说明分别保持 Medium 与 Regular。
    from PySide6.QtGui import QFont
    assert popup.usage.font().weight() == QFont.Weight.Bold
    assert popup._fraction.font().weight() == QFont.Weight.Medium
    assert popup._model_note.font().weight() == QFont.Weight.Normal
    assert popup.usage.font().families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]
    assert popup.usage.font().pixelSize() == popup.USAGE_PX == 13
    assert popup._fraction.font().pixelSize() == popup.FRACTION_PX == 12


def _body_pixel(popup):
    """取气泡本体左上角的一枚像素（内边距 7/4，避开文字与三角）。"""
    image = popup.grab().toImage()
    ratio = image.width() / max(1, popup.width())
    return image.pixelColor(int(round(3 * ratio)), int(round(8 * ratio)))


def test_context_popup_is_glass_in_the_wallpaper_theme(window, monkeypatch):
    """透明壁纸档下气泡必须跟其他浮层同一层玻璃，不能还是一块不透明灰板。

    原先 `paintEvent` 写死静态深灰：静态主题下没问题，切到动态壁纸主题后
    整窗都是半透明玻璃，只有这枚气泡是不透光的灰方块（用户截图报的"灰底"）。
    """
    from PySide6.QtGui import QColor
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_tooltip import TOOLTIP_BG

    popup = window.context_ring.popup
    window.conversation.add_user("你好")
    window.context_ring.show_popup()
    seen = {}
    real_backdrop = theme.paint_animation_backdrop

    def spy(widget, painter, rect, radius=14, *, path=None):
        seen['path'] = path
        return real_backdrop(widget, painter, rect, radius, path=path)

    monkeypatch.setattr(theme, 'animation_enabled', lambda: True)
    monkeypatch.setattr(theme, 'paint_animation_backdrop', spy)
    popup.repaint()

    assert 'path' in seen, "透明档没有走玻璃绘制路径"
    assert seen['path'] is not None and seen['path'].contains(QPointF(popup._tip_x, popup.height() - 2)), \
        "采样裁剪没覆盖小三角，三角那几像素只会剩染色、明显发灰"
    glass = _body_pixel(popup)
    assert glass.getRgb()[:3] != QColor(TOOLTIP_BG).getRgb()[:3] or glass.alpha() < 250, "气泡本体还是不透明灰板"
    # 文字跟着材质翻成墨色；白字压在浅玻璃上会看不见。
    assert theme.token_color('ink').name() in popup.usage.styleSheet()
    window.context_ring.hide_popup()


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_context_popup_keeps_the_solid_tooltip_without_the_wallpaper_theme(window, request, theme_name):
    """静态主题（浅色/深色）下气泡颜色与原生悬停提示（如「更改模型」）完全一致。"""
    from codepulse.desktop.theme import desktop_theme as theme

    previous_theme = theme.current()
    request.addfinalizer(lambda: window.apply_theme(previous_theme))
    window.apply_theme(theme_name)
    assert not theme.animation_enabled()
    popup = window.context_ring.popup
    window.conversation.add_user("你好")
    window.context_ring.show_popup()
    popup.repaint()
    colour = _body_pixel(popup)
    assert colour.getRgb()[:3] == theme.token_color("sheet").getRgb()[:3], colour.name()
    assert theme.token("ink") in popup.usage.styleSheet()
    window.context_ring.hide_popup()


def test_context_ring_hides_cache_when_usage_disabled(window):
    window.conversation.add_user("你好")
    window.total_input_tokens = 3000
    window.cache_read_tokens = 1000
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
    # 容量体现在气泡的分母上；空会话不弹气泡，所以先有一条消息再悬停。
    window.conversation.add_user("你好")
    window.context_ring.show_popup()
    assert "/ 258K" in window.context_ring.popup._fraction.text()
    window.context_ring.hide_popup()


def test_context_window_follows_the_turn(window):
    window.context_window = 128_000
    assert desktop_panels.compaction_threshold(128_000) == 92_904


@pytest.mark.parametrize('capacity,threshold',
                         [(200_000, 164_904), (300_000, 264_904), (1_000_000, 964_904)])
def test_config_is_used_by_the_meter_and_agent_threshold(window, tmp_path, capacity, threshold):
    from codepulse.config import ProviderConfig
    from codepulse.compact import ContextManager, new_session_runtime
    from codepulse.reasoning import output_budget
    from types import SimpleNamespace as NS

    window.providers[0] = ProviderConfig('dashscope', 'openai-compat', 'offline-key',
                                        'qwen3.6-flash', context_window=capacity)
    window.provider_index = 0
    window.context_window = window._provider_window()
    window.show_usage = True
    used = capacity * 182 // 1000
    window.conversation.update_usage(used)
    window.context_ring.refresh()
    ring = window.context_ring
    ring.show_popup()
    assert "已使用 18.2%" in ring.popup.usage.text()
    assert f'{desktop_panels.tokens_text(used)} / {desktop_panels.tokens_text(capacity)}' == ring.popup._fraction.text()
    manager = ContextManager(
        NS(context_window=window.context_window, _max_output_tokens=output_budget(window.providers[0])),
        new_session_runtime(tmp_path),
    )
    assert ring.threshold == manager.auto_threshold == threshold
    ring.hide_popup()


def test_sidebar_no_longer_holds_the_meter(window):
    assert not hasattr(window, "meter")


@pytest.mark.parametrize('capacity,threshold',
                         [(200_000, 164_904), (300_000, 264_904), (1_000_000, 964_904)])
def test_context_popup_marks_the_adaptive_boundary(window, capacity, threshold):
    window.context_window = capacity
    window.show_usage = True
    window.conversation.update_usage(threshold - 1)
    window.context_ring.show_popup()
    assert window.context_ring.popup._headroom.text() == '距阈值还有 1'
    window.context_ring.hide_popup()
    window.conversation.update_usage(threshold)
    window.context_ring.show_popup()
    assert f'{desktop_panels.tokens_text(threshold)} / {desktop_panels.tokens_text(capacity)}' == window.context_ring.popup._fraction.text()
    assert window.context_ring.popup._headroom.text() == '已达压缩阈值'
    window.context_ring.hide_popup()


# ── 设置面板 ──────────────────────────────────────────────────

def _sidebar_settings_button(window):
    """侧栏底部最右侧的设置按钮。"""
    return window.sidebar_navigation.settings_destination


def _open_settings_from_sidebar(window):
    button = _sidebar_settings_button(window)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()


def test_settings_button_toggles_the_window(window):
    """Pressing 设置 again must close it - no need to reach 保存 / 取消."""
    button = _sidebar_settings_button(window)
    _open_settings_from_sidebar(window)
    first = window._settings_dialog
    assert first is not None and first.isVisible()

    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert window._settings_dialog is None
    from shiboken6 import isValid
    assert not isValid(first) or not first.isVisible()

    # and it can be opened again straight away
    _open_settings_from_sidebar(window)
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


def test_changing_a_setting_persists_immediately(window):
    """即改即存：拨一下「显示用量」就落盘，不需要点保存。"""
    import json
    from PySide6.QtWidgets import QCheckBox

    window._open_settings_now()
    page = window._settings_dialog
    before = window.preferences.show_usage
    if getattr(page, "web_bridge", None) is not None:
        ack = json.loads(page.web_bridge.savePreferencesWithAck(json.dumps({"usage": not before})))
        assert ack["ok"] is True
    else:
        box = page.findChild(QCheckBox, "settingsUsage")
        assert box is not None
        box.setChecked(not before)
    QApplication.processEvents()
    assert window.preferences.show_usage is (not before)
    saved = desktop_panels.load_window_preferences(window.project, len(window.providers))
    assert saved.show_usage is (not before)
    # 保存成功不弹提示：状态栏回落到常规内容（用量文本 / 空），不是一句"已保存"。
    assert "已保存" not in window.status.text()
    page.reject()
    QApplication.processEvents()


def test_save_failure_still_reports_in_the_status_bar(window, monkeypatch):
    """静默的只该是"成功"这一种预期结果；失败必须照旧说出来。"""
    import json
    from PySide6.QtWidgets import QCheckBox

    window._open_settings_now()
    page = window._settings_dialog

    def fails(*_args, **_kwargs):
        raise OSError("磁盘只读")

    monkeypatch.setattr(desktop_panels, "save_window_preferences", fails)
    if getattr(page, "web_bridge", None) is not None:
        ack = json.loads(page.web_bridge.savePreferencesWithAck(json.dumps({"usage": not window.preferences.show_usage})))
        assert ack["ok"] is False
    else:
        box = page.findChild(QCheckBox, "settingsUsage")
        assert box is not None
        box.setChecked(not box.isChecked())
    QApplication.processEvents()
    assert "保存设置失败" in window.status.text()
    assert "磁盘只读" in window.status.text()
    page.reject()
    QApplication.processEvents()


# 背景图的「选择 → 校验 → 落盘 → 重启恢复」由 tests/test_desktop_wallpaper.py 与
# tests/test_background_state.py 覆盖；设置页改即改即存后，这里那套
# 「accept 才保存、reject 回滚」的前提已不存在，故不再保留重复用例。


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


def test_open_settings_is_available_while_busy(window):
    window.busy = True
    try:
        window.open_settings()
        QApplication.processEvents()
        dialog = window._settings_dialog
        assert dialog is not None
        assert dialog.isWindow() and dialog.isVisible()
        assert window.main_stack.currentWidget() is window.chat_panel
        assert window.busy
        window.open_settings()
        QApplication.processEvents()
        assert window._settings_dialog is None
        assert window.main_stack.currentWidget() is window.chat_panel
        assert window.busy
    finally:
        window.busy = False


def test_settings_dialog_is_populated_and_fits_on_screen(window):
    from PySide6.QtWidgets import QLabel

    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    if getattr(dialog, "web_bridge", None) is not None:
        assert getattr(dialog, "web_view", None) is not None
        assert len(dialog.web_bridge.build_initial_state()) >= 10
    else:
        labels = [item.text() for item in dialog.findChildren(QLabel)]
        assert sum(1 for text in labels if text.strip()) >= 10
    assert dialog._acrylic is False                     # opaque glass: never composites blank
    # 面板是居中的固定宽度列，不铺满整个内容区；它必须落在可用屏幕内。
    available = window.screen().availableGeometry()
    assert dialog.width() <= available.width()
    assert dialog.height() <= available.height()
    dialog.reject()
    QApplication.processEvents()
    assert window._settings_dialog is None


@pytest.mark.parametrize("size", [(940, 640), (1280, 820), (1660, 960)])
def test_settings_window_fits_over_the_chat_at_different_sizes(window, size):
    from PySide6.QtWidgets import QPushButton, QScrollArea
    from codepulse.glass.dialog import visible_dialog_area
    window.resize(*size)
    window._open_settings_now()
    QApplication.processEvents()
    dialog = window._settings_dialog
    assert dialog is not None
    assert dialog.isWindow() and visible_dialog_area(dialog).contains(dialog.frameGeometry())
    assert window.chat_panel.isVisible()
    assert window.main_stack.indexOf(dialog) == -1
    # 导航栏不再随窗口宽度自动收起（显隐只归工具栏开关），窄窗下同样可见。
    assert window.navigation_sidebar.isVisible()
    # 内部仍然即改即存，标题栏关闭按钮是新增的外壳操作。
    texts = {button.text() for button in dialog.findChildren(QPushButton)}
    assert "返回对话" not in texts
    assert "保存" not in texts and "取消" not in texts
    if getattr(dialog, "web_view", None) is None:
        assert len(dialog.findChildren(QScrollArea)) >= 1
    dialog.reject()
    QApplication.processEvents()


# 「设置页铺满右侧内容区」是旧契约：现在设置面板是居中的固定宽度列
# （见 docs/theme-settings.md 的 640 逻辑像素内容列）。铺满相关的断言已随
# settingsShell 容器一起删除，改为在 test_settings_dialog_is_populated_and_fits_on_screen
# 里校验「落在可用屏幕内」。


def test_settings_page_keeps_the_navigation_sidebar_visible(window):
    """设置页嵌在右侧内容区：左侧导航栏一直可见，关闭设置也不回写它的可见性。"""
    window.navigation_sidebar.show()
    window._open_settings_now()
    QApplication.processEvents()
    assert window._settings_dialog is not None
    assert window.navigation_sidebar.isVisible()
    # 打开设置期间用户自己收起侧栏：关闭设置不该把它又强行弹回来。
    window._toggle_sidebar()
    QApplication.processEvents()
    assert window.navigation_sidebar.is_collapsed()
    window._settings_dialog.reject()
    QApplication.processEvents()
    assert window._settings_dialog is None
    assert window.navigation_sidebar.is_collapsed()
    window._toggle_sidebar()          # 还原，别影响同一进程里的后续用例
    QApplication.processEvents()


def test_settings_dialog_is_roomy_on_a_normal_screen(window):
    from PySide6.QtWidgets import QScrollArea

    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    assert dialog.width() >= 600 and dialog.height() >= 500
    if getattr(dialog, "web_view", None) is None:
        assert len(dialog.findChildren(QScrollArea)) >= 1
    dialog.reject()
    QApplication.processEvents()


def test_settings_categories_match_the_definition_and_save_immediately(window):
    import json
    from PySide6.QtWidgets import QCheckBox, QListWidget, QStackedWidget

    from codepulse.desktop.settings.desktop_preferences_ui import CATEGORY_DEFS

    window._open_settings_now()
    page = window._settings_dialog
    if getattr(page, "web_bridge", None) is not None:
        from codepulse.desktop.settings.desktop_settings_web import WEB_CATEGORY_IDS
        for cat_id in WEB_CATEGORY_IDS:
            assert window._settings_builder.show_named_category(cat_id) is True
        before = window.preferences.show_usage
        ack = json.loads(page.web_bridge.savePreferencesWithAck(json.dumps({"usage": not before})))
        assert ack["ok"] is True
        QApplication.processEvents()
        assert window.preferences.show_usage is (not before)
    else:
        navigation = page.findChild(QListWidget, "settingsCategories")
        contents = page.findChild(QStackedWidget, "settingsContents")
        expected = [title for _name, title, _symbol in CATEGORY_DEFS]
        assert [navigation.item(i).text() for i in range(navigation.count())] == expected
        # 导航顺序就是内容栈顺序：改分类表时这条会一起红。
        for row in range(len(expected)):
            navigation.setCurrentRow(row)
            assert contents.currentIndex() == row
        # 没有「保存」按钮：改完立刻生效。
        box = page.findChild(QCheckBox, "settingsUsage")
        assert box is not None
        before = window.preferences.show_usage
        box.setChecked(not before)
        QApplication.processEvents()
        assert window.preferences.show_usage is (not before)
    page.reject()
    QApplication.processEvents()


def test_closing_settings_restores_chat(window):
    window.resize(1280, 820)
    window._set_chat_mode(True)
    message = window._start_message("user", "保留当前对话")
    window._open_settings_now()
    window._settings_dialog.reject()
    QApplication.processEvents()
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
    """侧栏底部的设置按钮必须真的调到打开设置页的那条路径。"""
    calls = []
    monkeypatch.setattr(window, "_open_settings_now", lambda: calls.append("opened"))
    _open_settings_from_sidebar(window)
    assert calls == ["opened"]


def test_settings_page_has_no_back_to_chat_button(window):
    """设置页不再提供「返回对话」按钮，用 Esc 或再次点击设置入口离开。"""
    from PySide6.QtWidgets import QPushButton

    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    backs = [w for w in dialog.findChildren(QPushButton) if w.text() == "返回对话"]
    assert not backs
    window.open_settings()
    QApplication.processEvents()
    assert window._settings_dialog is None


def test_settings_button_sits_at_the_bottom_footer(window):
    """侧栏底部悬浮栏左侧是账号胶囊（头像 + 用户名/未登录），最右侧是设置齿轮。"""
    settings_button = window.sidebar_navigation.settings_destination
    account_chip = window.sidebar_navigation.account_chip
    sidebar = window.navigation_sidebar
    footer = sidebar.account_footer
    assert footer is not None and footer.parent() is sidebar
    assert account_chip is not None
    # 悬浮栏不进侧栏布局：布局里没有它，列表视口才能一直伸到底缘。
    layout = sidebar.layout()
    layout_widgets = [layout.itemAt(index).widget() for index in range(layout.count())]
    assert footer not in [widget for widget in layout_widgets if widget is not None]
    assert settings_button.parentWidget().parentWidget() is footer
    assert account_chip.parentWidget() is settings_button.parentWidget()
    chip_row = settings_button.parentWidget()
    from codepulse.desktop.shell.desktop_account import FOOTER_ACCOUNT_HEIGHT
    from codepulse.desktop.shell.desktop_aether import FOOTER_BOTTOM_PAD, FOOTER_TOP_PAD

    chip_margins = chip_row.layout().contentsMargins()
    assert chip_margins.top() == FOOTER_TOP_PAD
    assert chip_margins.bottom() == FOOTER_BOTTOM_PAD
    assert chip_margins.top() == chip_margins.bottom() == 2
    assert chip_margins.left() == 8 and chip_margins.right() == 8
    assert account_chip.mapTo(sidebar, QPoint()).x() == 8
    assert settings_button.x() + settings_button.width() == chip_row.width() - 8
    assert account_chip.x() + account_chip.width() < settings_button.x()
    # 栏的下缘钉在侧栏底缘；整栏一块平色。
    assert footer.mapTo(sidebar, footer.rect().bottomLeft()).y() == sidebar.height() - 1
    footer_margins = footer.layout().contentsMargins()
    assert footer_margins.top() == 0 and footer_margins.bottom() == 0
    btn_top = settings_button.mapTo(sidebar, QPoint()).y()
    assert btn_top == footer.mapTo(sidebar, QPoint()).y() + chip_margins.top()
    # 底部账号胶囊与齿轮按钮等高，并留出比常规行稍高的空间给头像。
    assert account_chip.height() == FOOTER_ACCOUNT_HEIGHT
    assert settings_button.height() == account_chip.height()
    assert account_chip.height() > window.new_button.height()


def test_sidebar_account_footer_floats_without_divider(window):
    """底部设置栏不画 1px 分隔线、没有投影带，整栏一块与列表同色的平色。"""
    from codepulse.desktop.shell.desktop_aether import AccountFooter

    sidebar = window.navigation_sidebar
    footer = sidebar.account_footer
    assert isinstance(footer, AccountFooter)
    assert not hasattr(footer, "shadow_band"), "整栏一块平色，不再有渐变投影带"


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
        permission_mode="default", enabled_tools={"read", "search"}, max_iterations=5,
        _ask_permission=lambda request: None,
        _submit_worker=lambda coro: __import__("asyncio").run(coro),
    )
    worker.conversation.add_user("你好")
    desktop_loop.TurnRunner._run_turn(worker)
    names = {item["name"] for item in worker.live_registry.definitions()}
    assert {"read", "search"} <= names
    assert "run" not in names and "write" not in names
    assert captured["max_iterations"] == 5


def test_hovering_the_context_ring_does_not_open_popup_until_clicked(window):
    """悬停圆环只高亮胶囊，不自动弹卡片；点击才弹出上下文窗口明细卡。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    window.conversation.add_user("你好" * 40)
    ring = window.context_ring
    ring.hide_popup()
    ring.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
    QApplication.processEvents()
    assert not ring.popup.isVisible(), "悬停圆环不该自动弹卡片"

    _press(ring)
    _release(ring)
    QApplication.processEvents()
    assert ring.popup.isVisible(), "点击圆环应该弹出上下文明细卡"
    assert "已使用" in ring.popup.usage.text()
    ring.leaveEvent(QEvent(QEvent.Type.Leave))
    assert ring.popup.isVisible(), "指针离开圆环后弹窗应保持打开"
    ring.hide_popup()


def test_hovering_the_ring_in_a_new_task_shows_nothing(window):
    """新任务页面（还没发消息）悬停圆环：什么都不弹。

    用户截图报的就是这一下——鼠标划过输入栏，凭空冒出一句"上下文尚未使用 ·
    窗口 200.0K"。空态没有可报的用量，就不该有这枚气泡。
    """
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    ring = window.context_ring
    ring.hide_popup()
    ring.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
    QApplication.processEvents()
    assert not ring.popup.isVisible(), ring.popup.usage.text()
    assert window.input.toPlainText() == ""


def test_empty_session_shows_no_context_bubble_at_all(window):
    """还没有任何对话时，圆环整枚收起、悬停也不该弹任何气泡。

    之前空态会画一枚空轨道圈，划过还会冒一句"上下文尚未使用 · 窗口 200.0K"
    （用户截图否掉的两下）。现在空会话连圆环都不显示；这里直接调 `show_popup`
    兜住程序性路径：没有用量就什么都不弹。
    """
    window.context_window = 200_000
    window.show_usage = True
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    assert not ring.popup.isVisible(), ring.popup.usage.text()

    # 「显示用量」开关的两种档位都别弹。
    window.show_usage = False
    ring.show_popup()
    assert not ring.popup.isVisible(), ring.popup.usage.text()

    # 一有内容就回到原来的用量口径（且只有一个可见气泡）。
    window.show_usage = True
    window.conversation.add_user("你好" * 40)
    ring.show_popup()
    used = ring.popup.usage.text()
    assert ring.popup.isVisible()
    ring.hide_popup()
    assert used.startswith("已使用 ") and "%" in used, used
    assert "/" in ring.popup._fraction.text()


def _release(widget):
    """在控件中心松开左键（结算钉住的唯一入口）。"""
    from PySide6.QtGui import QMouseEvent

    centre = QPointF(widget.width() / 2, widget.height() / 2)
    QApplication.sendEvent(widget, QMouseEvent(
        QEvent.Type.MouseButtonRelease, centre, widget.mapToGlobal(centre.toPoint()),
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))


def _press(widget):
    from PySide6.QtGui import QMouseEvent

    centre = QPointF(widget.width() / 2, widget.height() / 2)
    QApplication.sendEvent(widget, QMouseEvent(
        QEvent.Type.MouseButtonPress, centre, widget.mapToGlobal(centre.toPoint()),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))


def test_clicking_the_context_ring_pins_the_card(window):
    """悬停不弹；点一下圆环打开卡片，指针移开卡片还在，再点一下收起。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    window.conversation.add_user("你好" * 40)
    ring = window.context_ring
    ring.hide_popup()
    ring.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
    assert not ring.popup.isVisible(), "悬停圆环不该直接弹出卡片"

    _press(ring)
    _release(ring)
    assert ring.is_pinned()
    assert ring.popup.isVisible()
    ring.leaveEvent(QEvent(QEvent.Type.Leave))
    assert ring.popup.isVisible(), "点击打开后指针移开，卡片不该跟着收"

    # 指针回来再走一次也不再影响它。
    ring.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
    ring.leaveEvent(QEvent(QEvent.Type.Leave))
    assert ring.popup.isVisible()

    # 再点一次收起，并撤掉全局过滤器。
    _press(ring)
    _release(ring)
    assert not ring.is_pinned()
    assert not ring.popup.isVisible()
    assert not ring._click_away


def test_pinned_context_card_closes_on_click_elsewhere(window):
    """钉住的卡片"点外面就收"——不然它会一直压着对话区。"""
    window.conversation.add_user("你好" * 40)
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    _release(ring)
    assert ring.is_pinned() and ring.popup.isVisible()

    # 点在圆环自己身上不算"外面"：先按不松，卡片得留着（否则连点两下会抖）。
    _press(ring)
    assert ring.popup.isVisible()
    ring.hide_popup()

    ring.show_popup()
    _release(ring)
    assert ring.popup.isVisible()
    _press(window.input)                      # 点输入框 = 看完了
    assert not ring.popup.isVisible()
    assert not ring.is_pinned()


def test_clicking_or_selecting_inside_the_pinned_context_card_keeps_it_open(window):
    """卡片上的读数可以圈选；在卡面按一下不能把它当「点外面」收掉。

    回归：卡片原先 `WA_TransparentForMouseEvents`，点卡面等于点下面的对话区，
    钉住态的「点外面就收」过滤器立刻收卡——用户没法选中任何一行文字复制。
    """
    window.conversation.add_user("你好" * 40)
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    _release(ring)
    popup = ring.popup
    assert ring.is_pinned() and popup.isVisible()

    selectable = Qt.TextInteractionFlag.TextSelectableByMouse
    assert popup.usage.textInteractionFlags() & selectable
    assert popup._fraction.textInteractionFlags() & selectable
    assert all(w.textInteractionFlags() & selectable
               for row in popup._row_widgets
               for w in row.findChildren(type(popup.usage)))

    _press(popup)
    assert popup.isVisible(), "点卡面就把卡片收掉了"
    assert ring.is_pinned()
    row = popup._row_widgets[0]
    _press(row)
    assert popup.isVisible(), "点明细行就把卡片收掉了"
    QTest.mouseClick(popup.usage, Qt.MouseButton.LeftButton)
    assert popup.isVisible(), "点读数文字就把卡片收掉了"
    row_label = row.findChild(type(popup.usage))
    QTest.mouseClick(row_label, Qt.MouseButton.LeftButton)
    assert popup.isVisible(), "点明细文字就把卡片收掉了"

    # 真正拖拽划选卡片里的文字：能选中且不收卡。
    from PySide6.QtGui import QMouseEvent
    start = QPointF(2, popup.usage.height() / 2)
    end = QPointF(max(10.0, popup.usage.width() - 2.0), popup.usage.height() / 2)
    QApplication.sendEvent(popup.usage, QMouseEvent(
        QEvent.Type.MouseButtonPress, start, popup.usage.mapToGlobal(start.toPoint()),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    QApplication.sendEvent(popup.usage, QMouseEvent(
        QEvent.Type.MouseMove, end, popup.usage.mapToGlobal(end.toPoint()),
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    QApplication.sendEvent(popup.usage, QMouseEvent(
        QEvent.Type.MouseButtonRelease, end, popup.usage.mapToGlobal(end.toPoint()),
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    assert popup.isVisible(), "划选文字时把卡片收掉了"
    assert popup.usage.hasSelectedText() and popup.usage.selectedText()
    ring.hide_popup()


def test_pinned_context_card_closes_on_escape(window):
    from PySide6.QtGui import QKeyEvent

    window.conversation.add_user("你好" * 40)
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    _release(ring)
    assert ring.popup.isVisible()

    QApplication.sendEvent(window.input, QKeyEvent(
        QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    assert not ring.popup.isVisible()
    assert not ring._click_away


def test_refreshing_a_visible_card_keeps_its_rows(window):
    """卡片已经显示时再刷一遍，明细行不能被挤没。

    重建行时新行还"没 show"，布局量尺寸会把它们当隐藏控件跳过，`adjustSize()`
    就把卡片压回只剩表头的高度，接着行才显示但卡片没长回去——用户截图里
    "只有『上下文窗口』和条形图，下面几行不见了"就是这个。钉住那一下正好
    走这条路径（悬停先弹出、点一下又刷新一次）。
    """
    window.conversation.add_user("你好" * 40)
    window.total_input_tokens = 5000
    window.cache_read_tokens = 3000
    ring = window.context_ring
    popup = ring.popup
    ring.hide_popup()
    ring.show_popup()
    rows = len(popup._row_widgets)
    tall = popup.height()
    assert rows >= 2, rows

    _release(ring)                      # 钉住 = 在卡片已可见时再 set_values 一次
    assert ring.is_pinned()
    assert len(popup._row_widgets) == rows
    assert all(w.isVisible() for w in popup._row_widgets), "刷新后明细行不可见"
    assert popup.height() >= tall - 1, (popup.height(), tall)
    # 明细行的下沿必须落在卡片里；被裁掉时它们会排到卡片外。
    lowest = max(w.geometry().bottom() for w in popup._row_widgets)
    assert lowest <= popup.height(), (lowest, popup.height())
    ring.hide_popup()


def test_reopening_a_session_keeps_the_cache_block(window, tmp_path):
    """重开旧会话时，卡片底部「缓存复用 / 非缓存输入」不能整块消失。

    服务端上报的输入/缓存 token 本地算不出来，原先只存在窗口内存里：关掉
    再打开同一个会话就归零，卡片只剩「已使用 X% + 四类明细」，用户看到的就是
    「下面少了一块」。现在累计用量随会话保存，恢复时要读回来。
    """
    from codepulse import sessions as sessions_module
    from codepulse.llm import Message

    with sessions_module.Writer(str(tmp_path), "counted") as writer:
        writer.append(Message(role="user", content="你好"))
        writer.save_usage((861_600, 12_000, 119_400, 3_000))

    _, restored = sessions_module.load_session(str(tmp_path), "counted")
    assert restored.usage == (861_600, 12_000, 119_400, 3_000)

    window.conversation = restored
    (
        window.total_input_tokens, window.total_output_tokens,
        window.cache_read_tokens, window.cache_write_tokens,
    ) = restored.usage
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    assert ring.popup._cache_widgets, "恢复后缓存区没有画出来"
    assert [w.isVisible() for w in ring.popup._cache_widgets] == [True, True]
    ring.hide_popup()


def test_archived_usage_never_borrows_another_chat(window, monkeypatch):
    """切会话时窗口还挂着上一个会话对象，不能把它的用量搬到新会话上。"""
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat.desktop_conversations import _archived_usage

    window.conversation.usage = (100, 10, 60, 5)
    incoming = Conversation()
    assert _archived_usage(window) == (100, 10, 60, 5)
    assert _archived_usage(window, incoming) == (0, 0, 0, 0)


def test_first_turn_records_usage_even_before_the_archive_exists(window):
    """第一轮就要把累计用量记下来。

    用量事件到达时档案往往还没建（writer 为 None），`save_usage` 只能静默
    跳过；如果只在事件上记一笔，这一轮就永久丢了——用户重开会话看到的就是
    「缓存区没了」。所以缺 writer 时先把会话存一次，再写统计。
    """
    from codepulse import sessions as sessions_module

    window.conversation.add_user("你好" * 120)
    window.total_input_tokens = 861_600
    window.total_output_tokens = 12_000
    window.cache_read_tokens = 119_400
    window.cache_write_tokens = 3_000
    # 模拟第一轮：用量到了，但档案还没建，控制器手里没有 writer。
    window.session_controller.writer = None

    window._persist_usage()

    assert window.session_controller.writer is not None
    _, restored = sessions_module.load_session(str(window.project), window.session_id)
    assert restored.usage == (861_600, 12_000, 119_400, 3_000)


def test_context_card_hides_cache_section_without_stats(window):
    """没有服务端缓存读数时，不显示缓存分割线与占位提示行。"""
    window.conversation.add_user("你好" * 200)
    window.total_input_tokens = window.cache_read_tokens = 0
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    assert not ring.popup._cache_widgets
    assert not ring.popup._cache_divider.isVisible()
    assert not ring.popup._cache_bar.isVisible()
    ring.hide_popup()


def test_context_card_shows_the_compaction_count(window):
    """标题右侧「已压缩 N 次」：压过才显示，次数直接读会话。

    图一是没压缩过的样子（只有「上下文窗口」），图二是压缩过两次的样子。
    """
    window.conversation.add_user("你好" * 40)
    ring = window.context_ring

    ring.hide_popup()
    ring.show_popup()
    assert not ring.popup._compact_pill.isVisible(), "0 次不该出现胶囊"
    assert ring.popup._compact_pill._text == ""

    window.conversation.compactions = 2
    ring.show_popup()
    pill = ring.popup._compact_pill
    assert pill.isVisible()
    assert pill._text == "已压缩 2 次"
    # 胶囊应该在标题同一行、靠右，不能把标题挤下去。
    assert abs(pill.mapTo(ring.popup, pill.rect().center()).y()
               - ring.popup._title.mapTo(ring.popup, ring.popup._title.rect().center()).y()) <= 3
    assert pill.mapTo(ring.popup, pill.rect().topLeft()).x() > ring.popup._title.geometry().right()
    ring.hide_popup()


def test_reopening_a_session_keeps_the_compaction_count(window, tmp_path):
    """重开旧会话时次数还在：它随会话旁挂统计落盘。"""
    from codepulse import sessions as sessions_module
    from codepulse.llm import Message

    with sessions_module.Writer(str(tmp_path), "compacted") as writer:
        writer.append(Message(role="user", content="你好"))
        writer.save_usage((861_600, 12_000, 119_400, 3_000))
        writer.save_compactions(3)

    _, restored = sessions_module.load_session(str(tmp_path), "compacted")
    window.conversation = restored
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    assert ring.popup._compact_pill._text == "已压缩 3 次"
    ring.hide_popup()


def test_compaction_finish_repaints_an_open_card(window):
    """压缩完成时卡片正开着，次数要当场变——不能等用户重新悬停才刷新。"""
    from codepulse.compact.manager import CompactEvent

    window.conversation.add_user("你好" * 40)
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    assert not ring.popup._compact_pill.isVisible()

    # ContextManager 在真压缩成功时累加，界面只负责显示。
    window.conversation.compactions += 1
    window._show_compact(CompactEvent("auto", "after", 120_000, 24_000))

    assert ring.popup.isVisible()
    assert ring.popup._compact_pill._text == "已压缩 1 次"
    ring.hide_popup()


def test_compaction_count_is_persisted_even_without_usage(window):
    """只有压缩次数、还没有服务端用量时也要落盘（别被「用量全 0」一并跳过）。"""
    from codepulse import sessions as sessions_module

    window.conversation.add_user("你好" * 120)
    window.conversation.compactions = 2
    window.total_input_tokens = window.cache_read_tokens = 0

    window._persist_usage()

    _, restored = sessions_module.load_session(str(window.project), window.session_id)
    assert restored.compactions == 2


def test_compaction_pill_wraps_its_text_evenly(window):
    """胶囊高度按字形高度算，不按行盒：行盒给西文下伸留的空间会让中文上下留白不均。"""
    window.conversation.add_user("你好" * 40)
    window.conversation.compactions = 12
    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    pill = ring.popup._compact_pill
    metrics, ink = pill._ink()
    assert pill._text == "已压缩 12 次"
    assert pill.height() == int(ink.height() + 0.5) + pill.PAD_Y * 2
    assert pill.height() < metrics.height() + pill.PAD_Y * 2, "又按行盒撑高了"
    ring.hide_popup()


def test_metric_swatches_sit_on_whole_pixels():
    """指标行的小色块：偶数边长 + 按物理像素取整 + 居中，放大看不能一边圆一边方。

    之前边长 9 逻辑像素，150% 缩放下是 13.5 物理像素——四条边各吃掉半颗，取整
    方向还不一致，用户放大截图看到的就是「左上角圆、右下角发方」。
    """
    from codepulse.desktop.shell.desktop_panels import _Swatch

    assert _Swatch.SIZE % 2 == 0, "奇数边长在 150% 缩放下一定落在半颗物理像素上"

    for dot in (False, True):
        swatch = _Swatch("#5B8DEF", dot=dot)
        swatch.show()
        QTest.qWait(0)
        rect = swatch._shape_rect()
        assert abs(rect.left() - (swatch.width() - rect.right())) < 1e-6, "左右留白不等"
        assert abs(rect.top() - (swatch.height() - rect.bottom())) < 1e-6, "上下留白不等"

        image = swatch.grab().toImage()
        rows = [[image.pixelColor(x, y).alpha() for x in range(image.width())]
                for y in range(image.height())]
        columns = [sum(row[x] for row in rows) for x in range(image.width())]
        lines = [sum(row) for row in rows]
        swatch.close()
        # 左右 / 上下各自的覆盖量必须镜像相等。光栅化本身带 0.2% 量级的量化
        # 噪声（实测 ≤2/255 每像素），但「半颗像素错位」是整像素级的：首末两列
        # 会差出几十个单位，所以卡 12 这条线能可靠区分。
        for source, label in ((columns, "左右"), (lines, "上下")):
            drift = max(abs(a - b) for a, b in zip(source, source[::-1]))
            assert drift <= 12, f"{label}不对称（dot={dot}，差 {drift}/255）：半颗像素错位"


def test_context_cache_breakdown_uses_single_step_uncached_input(window):
    """「未复用缓存」按最近一次请求口径统计，不把全会话累计输入和单步缓存混算。"""
    from codepulse import sessions as sessions_module
    from codepulse.agent import Event
    from codepulse.desktop import desktop_events as events
    from codepulse.desktop.shell.desktop_panels import _context_breakdown

    window.conversation.add_user("你好" * 40)
    window.context_window = 200_000

    # 1. OpenAI/DeepSeek 口径（input_includes_cache=True）：多轮累计后仅展示本步新增与缓存复用
    for step_in, cached in ((120_000, 80_000), (96_900, 93_000)):
        window.messages.put(
            events.ModelEvent(
                Event(input_tokens=step_in, output_tokens=500, cache_read=cached, input_includes_cache=True),
            )
        )
    while not window.messages.empty():
        window.conversation_view._drain()

    assert window.total_input_tokens == 216_900
    assert window.cache_read_tokens == 93_000
    assert window.last_input_tokens == 3_900
    _, cache_rows = _context_breakdown(window, 97_000, 200_000)
    assert cache_rows == [
        ("已复用缓存", 93_000, "#5B8DEF"),
        ("未复用缓存", 3_900, "#E69B5C"),
    ]
    assert window.context_ring.hit == 96

    # 持久化与重开后仍保留单步非缓存读数（且 usage 保持 4 元组兼容）
    window._persist_usage()
    _, restored = sessions_module.load_session(str(window.project), window.session_id)
    assert restored.usage == (216_900, 1_000, 93_000, 0)
    assert restored.last_input_tokens == 3_900

    # 2. Anthropic 口径（input_includes_cache=False）与冷缓存（cache_read=0 清零旧值）
    window.messages.put(
        events.ModelEvent(
            Event(input_tokens=1_200, output_tokens=300, cache_read=0, cache_write=2_000, input_includes_cache=False),
        )
    )
    while not window.messages.empty():
        window.conversation_view._drain()
    assert window.cache_read_tokens == 0
    assert window.last_input_tokens == 3_200

    # 3. 历史老档案缺少 last_input_tokens 时，不把 > 窗口容量的全会话累计 input 误显示为未复用缓存
    window.last_input_tokens = None
    window.total_input_tokens = 2_907_800
    window.cache_read_tokens = 132_200
    _, legacy_rows = _context_breakdown(window, 136_000, 200_000)
    assert legacy_rows == [
        ("已复用缓存", 132_200, "#5B8DEF"),
        ("未复用缓存", 3_800, "#E69B5C"),
    ]


def test_context_ring_arc_and_percentage_share_vertical_center(window):
    """54.0% 等百分比数字与左侧圆环在奇偶窗口高度及缩放相位下保持垂直中心对齐。"""
    from PySide6.QtCore import QPoint

    window._set_chat_mode(True)
    window.context_window = 200_000
    ring = window.context_ring
    ring.refresh(used=108_000)
    assert ring._percent_text() == "54.0%"

    dpr = float(window.devicePixelRatioF() or 1.0)
    for win_h in (820, 821):
        window.resize(1280, win_h)
        QApplication.processEvents()
        pos = ring.mapTo(window, QPoint(0, 0))
        shot = window.grab().toImage().copy(
            round(pos.x() * dpr),
            round(pos.y() * dpr),
            round(ring.width() * dpr),
            round(ring.height() * dpr),
        )
        split_x = round(22 * dpr)
        ring_ys = [
            y for y in range(shot.height())
            if any(shot.pixelColor(x, y).blue() > 120 for x in range(min(split_x, shot.width())))
        ]
        text_ys = [
            y for y in range(shot.height())
            if any(shot.pixelColor(x, y).blue() > 120 for x in range(split_x, shot.width()))
        ]
        assert ring_ys and text_ys
        ring_mid = (min(ring_ys) + max(ring_ys)) / 2.0
        text_mid = (min(text_ys) + max(text_ys)) / 2.0
        assert abs(ring_mid - text_mid) <= 0.5, (win_h, ring_ys[0], ring_ys[-1], text_ys[0], text_ys[-1])


@pytest.mark.parametrize("font_size", [14, 18])
def test_context_and_model_popups_stay_inside_stage_at_large_font_and_narrow_chat(window, monkeypatch, font_size):
    """窄对话列与大字号下，上下文卡和模型选择卡都不允许溢出到侧栏或右侧工作区。"""
    from PySide6.QtCore import QPoint, QRect
    from codepulse.config import ProviderConfig
    from codepulse.desktop.chat import desktop_model_picker
    from codepulse.desktop.chat.desktop_model_picker import HEADING_HEIGHT, ModelSettingsPopup
    from codepulse.desktop.theme import desktop_popup
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, popup_window_bounds
    from codepulse.desktop.theme.desktop_scaling import apply_font_size
    from codepulse.desktop.workspace.desktop_workspace import CHAT_MIN_WIDTH

    # 离屏 Qt 默认屏幕仅 800×600；这里模拟桌面 1920×1080，真实覆盖 1440×960 主窗内右侧放得下子菜单的分支。
    fake_screen = QRect(0, 0, 1920, 1080)
    monkeypatch.setattr(desktop_popup, "popup_screen_area", lambda _w=None: fake_screen)
    monkeypatch.setattr(desktop_model_picker, "popup_screen_area", lambda _w=None: fake_screen)

    window.providers.append(ProviderConfig(
        "flyrouter", "openai-compat", "offline-key",
        "DeepSeek-V4.1-Flash-1214-Free",
        display_name="api.flyrouter.ai",
        connection_id="flyrouter",
    ))
    window.provider_menu.add_provider(window.providers[-1])
    window.conversation.add_user("检查上下文面板和模型面板在窄对话列及大字号下是否溢出。" * 20)
    window._set_chat_mode(True)
    window.resize(1440, 960)
    window.file_workspace.set_open(True)
    window._layout_stage()
    window.workspace_splitter.moveSplitter(-100000, 1)
    window._layout_stage()
    QApplication.processEvents()
    apply_font_size(window, font_size)
    window._layout_stage()
    QApplication.processEvents()
    assert window.workspace_splitter.sizes()[0] == CHAT_MIN_WIDTH

    stage = window.stage
    stage_in_win = QRect(stage.mapTo(window, QPoint(0, 0)), stage.size())
    stage_global = QRect(stage.mapToGlobal(QPoint(0, 0)), stage.size())

    ring = window.context_ring
    ring.show_popup()
    QApplication.processEvents()
    ctx_popup = ring.popup
    assert ctx_popup.isVisible()
    assert ctx_popup.width() <= stage.width() - 16
    ctx_geo = ctx_popup.geometry()
    assert ctx_geo.left() >= stage_in_win.left() + 8, (ctx_geo, stage_in_win)
    assert ctx_geo.right() <= stage_in_win.right() - 8, (ctx_geo, stage_in_win)
    ring.hide_popup()

    menu = window.provider_menu
    menu.showPopup()
    QApplication.processEvents()
    model_popup = menu.popup
    assert model_popup is not None and model_popup.isVisible()
    card = QRect(
        model_popup.x() + POPUP_MARGIN,
        model_popup.y() + POPUP_MARGIN,
        model_popup.width() - 2 * POPUP_MARGIN,
        model_popup.height() - 2 * POPUP_MARGIN,
    )
    assert card.width() <= stage.width() - 16, (card, stage_global)
    assert card.left() >= stage_global.left() + 8, (card, stage_global)
    assert card.right() <= stage_global.right() - 8, (card, stage_global)
    expected_h = (
        2 * (POPUP_MARGIN + 4)
        + typography.ui_px(HEADING_HEIGHT)
        + 1
        + model_popup.choice_page.sizeHint().height()
    )
    assert model_popup.height() == expected_h
    model_popup.close()
    QApplication.processEvents()

    # 切回宽列并验证实时调字号 + 再次收窄都会重新收敛两个已打开的浮层。
    apply_font_size(window, 14)
    window.file_workspace.set_open(False)
    window._layout_stage()
    QApplication.processEvents()
    ring.show_popup()
    QApplication.processEvents()
    for target_size in (18, 14):
        apply_font_size(window, target_size)
        window._layout_stage()
        QApplication.processEvents()
        s_win = QRect(stage.mapTo(window, QPoint(0, 0)), stage.size())
        assert ring.popup.geometry().left() >= s_win.left() + 8
        assert ring.popup.geometry().right() <= s_win.right() - 8
    window.file_workspace.set_open(True)
    window._layout_stage()
    window.workspace_splitter.moveSplitter(-100000, 1)
    window._layout_stage()
    QApplication.processEvents()
    s_win = QRect(stage.mapTo(window, QPoint(0, 0)), stage.size())
    assert ring.popup.width() <= stage.width() - 16
    assert ring.popup.geometry().left() >= s_win.left() + 8
    assert ring.popup.geometry().right() <= s_win.right() - 8
    ring.hide_popup()

    # 验证模型子菜单：宽列保持在 stage 内，窄列放不下并排双卡时退回主窗边界且不压住父卡。
    from codepulse.desktop.chat.desktop_model_picker import ReasoningSubmenuPopup
    menu.showPopup()
    QApplication.processEvents()
    mp = menu.popup
    sub = ReasoningSubmenuPopup(mp, 0, (("low", "低"), ("high", "高")), "high")
    origin_narrow = mp._submenu_origin(sub, 0)
    sub_card_narrow = QRect(
        origin_narrow.x() + POPUP_MARGIN,
        origin_narrow.y() + POPUP_MARGIN,
        sub.width() - 2 * POPUP_MARGIN,
        sub.height() - 2 * POPUP_MARGIN,
    )
    parent_card_narrow = QRect(
        mp.x() + POPUP_MARGIN,
        mp.y() + POPUP_MARGIN,
        mp.width() - 2 * POPUP_MARGIN,
        mp.height() - 2 * POPUP_MARGIN,
    )
    win_bounds = popup_window_bounds(menu)
    assert win_bounds.contains(sub_card_narrow)
    assert sub_card_narrow.left() >= parent_card_narrow.right(), (sub_card_narrow, parent_card_narrow)
    sub.close()
    mp.close()
    QApplication.processEvents()

    # 中等对话列（右侧贴着工作区，左侧其实够放子菜单）仍优先把推理等级放在右侧。
    window.workspace_splitter.setSizes([580, max(1, window.workspace_splitter.width() - 580)])
    window._layout_stage()
    QApplication.processEvents()
    menu.showPopup()
    QApplication.processEvents()
    mp = menu.popup
    sub = ReasoningSubmenuPopup(mp, 0, (("low", "低"), ("high", "高")), "high")
    origin_mid = mp._submenu_origin(sub, 0)
    sub_card_mid = QRect(
        origin_mid.x() + POPUP_MARGIN,
        origin_mid.y() + POPUP_MARGIN,
        sub.width() - 2 * POPUP_MARGIN,
        sub.height() - 2 * POPUP_MARGIN,
    )
    parent_card_mid = QRect(
        mp.x() + POPUP_MARGIN,
        mp.y() + POPUP_MARGIN,
        mp.width() - 2 * POPUP_MARGIN,
        mp.height() - 2 * POPUP_MARGIN,
    )
    assert popup_window_bounds(menu).contains(sub_card_mid)
    assert sub_card_mid.left() >= parent_card_mid.right(), (sub_card_mid, parent_card_mid)
    sub.close()
    mp.close()
    QApplication.processEvents()

    window.file_workspace.set_open(False)
    window._layout_stage()
    QApplication.processEvents()
    menu.showPopup()
    QApplication.processEvents()
    mp = menu.popup
    sub = ReasoningSubmenuPopup(mp, 0, (("low", "低"), ("high", "高")), "high")
    origin_wide = mp._submenu_origin(sub, 0)
    sub_card_wide = QRect(
        origin_wide.x() + POPUP_MARGIN,
        origin_wide.y() + POPUP_MARGIN,
        sub.width() - 2 * POPUP_MARGIN,
        sub.height() - 2 * POPUP_MARGIN,
    )
    parent_card_wide = QRect(
        mp.x() + POPUP_MARGIN,
        mp.y() + POPUP_MARGIN,
        mp.width() - 2 * POPUP_MARGIN,
        mp.height() - 2 * POPUP_MARGIN,
    )
    wide_stage = QRect(stage.mapToGlobal(QPoint(0, 0)), stage.size())
    assert wide_stage.contains(sub_card_wide), (sub_card_wide, wide_stage)
    assert sub_card_wide.left() >= parent_card_wide.right(), (sub_card_wide, parent_card_wide)
    sub.close()
    mp.close()
    QApplication.processEvents()
    assert isinstance(mp, ModelSettingsPopup)
    apply_font_size(window, 14)



