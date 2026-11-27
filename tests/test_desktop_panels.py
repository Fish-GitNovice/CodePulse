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

    assert window.topbar.mapTo(window, QPoint()).x() + window.topbar.width() == window.width()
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
    assert window.context_ring.width() == window.context_ring.height() == 22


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
    assert desktop_panels.compaction_threshold(200_000) == 175_000
    assert window.context_ring.threshold == 175_000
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
    window.conversation.add_user("你好")           # 空会话不弹气泡，先造一条消息
    window.context_ring.show_popup()
    from PySide6.QtCore import QPoint

    # 气泡贴的是圆环**可见外沿**（折叠态圆环在控件里内缩），三角尖端压在圈顶
    # 1px 上；断言用可见外沿而不是控件矩形，否则会把"尖端悬空 9px"当成正确行为。
    rect, stroke = window.context_ring._ring_geometry()
    circle_top = window.context_ring.mapTo(window, QPoint(0, 0)).y() + rect.top() - stroke / 2
    assert abs(popup.geometry().bottom() - circle_top) <= 2, "三角尖端没有贴住圆环"
    assert popup.geometry().right() <= window.width()
    window.context_ring.hide_popup()


def test_context_popup_uses_crisp_regular_fonts(window):
    popup = window.context_ring.popup
    # 正文不能是粗体（合成加粗会把小字号笔画糊掉）；具体是 400 还是 500 由
    # 字体族的字重策略决定，不在这里钉死。
    from PySide6.QtGui import QFont
    assert popup.usage.font().weight() < QFont.Weight.Bold
    assert popup.usage.font().families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]
    assert popup.usage.font().pixelSize() == 12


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
    from PySide6.QtGui import QColor
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.theme.desktop_tooltip import TOOLTIP_BG, TOOLTIP_FG

    previous_theme = theme.current()
    request.addfinalizer(lambda: window.apply_theme(previous_theme))
    window.apply_theme(theme_name)
    assert not theme.animation_enabled()
    popup = window.context_ring.popup
    window.conversation.add_user("你好")
    window.context_ring.show_popup()
    popup.repaint()
    colour = _body_pixel(popup)
    assert colour.getRgb()[:3] == QColor(TOOLTIP_BG).getRgb()[:3], colour.name()
    assert TOOLTIP_FG in popup.usage.styleSheet()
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
    assert "/ 258.0K" in window.context_ring.popup.usage.text()
    window.context_ring.hide_popup()


def test_context_window_follows_the_turn(window):
    window.context_window = 128_000
    assert desktop_panels.compaction_threshold(128_000) == max(64_000, 128_000 - 33_000)


@pytest.mark.parametrize('capacity,threshold',
                         [(200_000, 175_000), (300_000, 262_500), (1_000_000, 875_000)])
def test_config_is_used_by_the_meter_and_agent_threshold(window, tmp_path, capacity, threshold):
    from codepulse.config import ProviderConfig
    from codepulse.compact import ContextManager, new_session_runtime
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
    assert f'18.2% · {used/1000:.1f}K / {capacity/1000:.1f}K' in ring.popup.usage.text()
    manager = ContextManager(NS(context_window=window.context_window), new_session_runtime(tmp_path))
    assert ring.threshold == manager.auto_threshold == threshold
    ring.hide_popup()


def test_sidebar_no_longer_holds_the_meter(window):
    assert not hasattr(window, "meter")


@pytest.mark.parametrize('capacity,threshold',
                         [(200_000, 175_000), (300_000, 262_500), (1_000_000, 875_000)])
def test_context_popup_marks_the_adaptive_boundary(window, capacity, threshold):
    window.context_window = capacity
    window.show_usage = True
    window.conversation.update_usage(threshold - 1)
    window.context_ring.show_popup()
    assert '已达压缩阈值' not in window.context_ring.popup.usage.text()
    window.context_ring.hide_popup()
    window.conversation.update_usage(threshold)
    window.context_ring.show_popup()
    assert f'{threshold/1000:.1f}K / {capacity/1000:.1f}K' in window.context_ring.popup.usage.text()
    assert '已达压缩阈值' in window.context_ring.popup.usage.text()
    window.context_ring.hide_popup()


# ── 设置面板 ──────────────────────────────────────────────────

def test_settings_button_toggles_the_window(window):
    """Pressing 设置 again must close it - no need to reach 保存 / 取消.

    侧栏底部现在是账号胶囊，「设置」在账号面板里；再点一次仍要能关掉设置页。
    """
    chip = _sidebar_account_chip(window)
    _open_settings_from_account_menu(window)
    first = window._settings_dialog
    assert first is not None and first.isVisible()

    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    popup = chip.popup
    assert popup is not None
    popup.rows["设置"].click()
    QApplication.processEvents()
    assert window._settings_dialog is None
    from shiboken6 import isValid
    assert not isValid(first) or not first.isVisible()

    # and it can be opened again straight away
    _open_settings_from_account_menu(window)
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
    from PySide6.QtWidgets import QCheckBox

    window._open_settings_now()
    page = window._settings_dialog
    box = page.findChild(QCheckBox, "settingsUsage")
    assert box is not None
    before = window.preferences.show_usage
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
    from PySide6.QtWidgets import QCheckBox

    window._open_settings_now()
    page = window._settings_dialog
    box = page.findChild(QCheckBox, "settingsUsage")
    assert box is not None

    def fails(*_args, **_kwargs):
        raise OSError("磁盘只读")

    monkeypatch.setattr(desktop_panels, "save_window_preferences", fails)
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
    assert window.navigation_sidebar.isHidden()
    window._settings_dialog.reject()
    QApplication.processEvents()
    assert window._settings_dialog is None
    assert window.navigation_sidebar.isHidden()
    window._toggle_sidebar()          # 还原，别影响同一进程里的后续用例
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


def test_settings_categories_match_the_definition_and_save_immediately(window):
    from PySide6.QtWidgets import QListWidget, QStackedWidget

    from codepulse.desktop.settings.desktop_preferences_ui import CATEGORY_DEFS

    window._open_settings_now()
    page = window._settings_dialog
    navigation = page.findChild(QListWidget, "settingsCategories")
    contents = page.findChild(QStackedWidget, "settingsContents")
    expected = [title for _name, title, _symbol in CATEGORY_DEFS]
    assert [navigation.item(i).text() for i in range(navigation.count())] == expected
    # 导航顺序就是内容栈顺序：改分类表时这条会一起红。
    for row in range(len(expected)):
        navigation.setCurrentRow(row)
        assert contents.currentIndex() == row
    # 没有「保存」按钮：改完立刻生效。
    from PySide6.QtWidgets import QCheckBox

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
    """账号面板里的「设置」必须真的调到打开设置页的那条路径。"""
    calls = []
    monkeypatch.setattr(window, "_open_settings_now", lambda: calls.append("opened"))
    _open_settings_from_account_menu(window)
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


def _sidebar_account_chip(window):
    """侧栏底部的账号胶囊；账号面板里的「设置」才是设置页的入口。"""
    return window.sidebar_navigation.account_chip


def _open_settings_from_account_menu(window):
    chip = _sidebar_account_chip(window)
    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    popup = chip.popup
    assert popup is not None, "点账号胶囊应当弹出账号面板"
    popup.rows["设置"].click()
    QApplication.processEvents()


def test_account_chip_sits_at_the_bottom_left(window):
    """账号胶囊住在悬浮账号栏里：栏钉在侧栏底缘，列表从栏背后穿过。

    2026-11-03 参考界面的分层感：栏不再占布局里的一行（旧设计是「分隔线 +
    胶囊行」拼在列表下方），而是铺在滚动区上方的覆盖层——栏顶永远压着一条
    被裁掉一半的会话行。整栏一块平色（同日用户定稿去掉渐变投影带），胶囊
    上下的留白仍须相等（2026-11-02 用户报过「底色上下留白不一样」）。
    """
    button = _sidebar_account_chip(window)
    sidebar = window.navigation_sidebar
    footer = sidebar.account_footer
    assert footer is not None and footer.parent() is sidebar
    # 悬浮栏不进侧栏布局：布局里没有它，列表视口才能一直伸到底缘。
    layout = sidebar.layout()
    layout_widgets = [layout.itemAt(index).widget() for index in range(layout.count())]
    assert footer not in [widget for widget in layout_widgets if widget is not None]
    assert button.parentWidget().parentWidget() is footer
    chip_row = button.parentWidget()
    chip_margins = chip_row.layout().contentsMargins()
    assert chip_margins.top() == chip_margins.bottom()
    # 扩大后的底色左右各留 8，内部头像与文字自行留白。
    assert chip_margins.left() == 8 and chip_margins.right() == 8
    assert button.mapTo(sidebar, QPoint()).x() == 8
    assert button.width() == chip_row.width() - 8 - 8
    # 栏的下缘钉在侧栏底缘；整栏一块平色，胶囊直接落在表面里。
    assert footer.mapTo(sidebar, footer.rect().bottomLeft()).y() == sidebar.height() - 1
    footer_margins = footer.layout().contentsMargins()
    assert footer_margins.top() == 0 and footer_margins.bottom() == 0
    chip_top = button.mapTo(sidebar, QPoint()).y()
    assert chip_top == footer.mapTo(sidebar, QPoint()).y() + chip_margins.top()


def test_sidebar_account_footer_floats_without_divider(window):
    """底部账号栏不画 1px 分隔线、没有投影带，整栏一块与列表同色的平色。

    2026-11-01 用户要求「以线为边缘，然后把线弄长点」；2026-11-03 参考界面
    （用户截图）改成悬浮层，同日用户定稿「把分层统一颜色」——渐变投影带
    在 150% 缩放下横穿栏的中部、把颜色劈成两半，整栏回到一块平色；随后再按
    参考截图把表面从抬高一档的 `sheet` 换成与列表同色的 `sidebar`。侧栏里
    不再有任何 `_Rule`——分隔线只属于弹层。
    """
    from codepulse.desktop.shell.desktop_account import AccountFooter, _Rule

    sidebar = window.navigation_sidebar
    assert sidebar.findChildren(_Rule) == [], "侧栏底部不再画分隔线"
    footer = sidebar.account_footer
    assert isinstance(footer, AccountFooter)
    assert not hasattr(footer, "shadow_band"), "2026-11-03 用户定稿：整栏一块平色，不再有渐变投影带"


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


def test_hovering_the_context_ring_shows_the_one_line_popup(window):
    """悬停圆环弹**一行气泡**（用户指定："鼠标放在小圈上就可以显示"）。

    内容就是 ContextPopup 的单行 usage（"0.6% · 713 / 128.0K 上下文已使用"）；
    大卡（账号·模型 / 输入输出 / 链接）属于已被去掉的侧栏服务卡。
    """
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    window.conversation.add_user("你好" * 40)
    ring = window.context_ring
    ring.hide_popup()
    ring.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
    QApplication.processEvents()
    assert ring.popup.isVisible(), "悬停圆环没有弹一行气泡"
    assert "上下文已使用" in ring.popup.usage.text()
    assert "\n" not in ring.popup.usage.text(), "气泡必须只有一行"
    ring.leaveEvent(QEvent(QEvent.Type.Leave))
    assert not ring.popup.isVisible()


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
    """还没有任何对话时，悬停圆环不该弹任何气泡（用户截图否掉的那一下）。

    之前空态会给一句"上下文尚未使用 · 窗口 200.0K"——新任务页面上既没有上下文
    可言，也没有人会为了看一个常量去悬停，气泡只是在鼠标划过输入栏时凭空冒出来。
    空态连气泡都不弹；圆环留在原位（隐掉会让模型名横向跳动）。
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
    assert "% · " in used and "上下文已使用" in used, used
