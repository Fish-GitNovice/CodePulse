"""外观页的上下加减按钮，以及"滑动不再卡顿"的两条守卫。

覆盖三件事：
1. **位置与结构** —— 每个尺寸滑动条右侧都有一对步进按钮，夹在滑动条和数值标签之间；
2. **交互契约** —— 单击走一步、长按连发、到边界禁用且不越界，
   且步进器与滑动条共用同一个落点（滑动条 / 数值标签 / 草稿三者永远一致）；
3. **性能契约** —— 拖动期间不重排对话区那棵长文本树，松手后补一次完整落账；
   非字体字段（玻璃层、滚动条）的改动不碰任何一条消息的字体。
"""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QSlider

from codepulse import desktop_chat, desktop_glass, desktop_panels, desktop_theme as theme
from codepulse.preferences import Preferences, save_preferences

SIZE_FIELDS = ("glass_opacity", "bubble_opacity", "chat_font_size", "scrollbar_width")
BOUNDS = {
    "glass_opacity": (0, 80, 40),
    "bubble_opacity": (0, 100, 50),
    "chat_font_size": (12, 24, 14),
    "scrollbar_width": (10, 32, 10),
}
FONT_FIELDS = {"chat_font_size", "chat_font_family"}


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="offline", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    project = tmp_path / "stepper"
    project.mkdir(parents=True, exist_ok=True)
    save_preferences(desktop_panels.preferences_path(project), Preferences(theme=theme.LIGHT))
    client = desktop_glass.SilverDesktopApp(project)
    client.user_config_path = tmp_path / "unused-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.show()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    theme.set_theme(theme.LIGHT)


@pytest.fixture
def recorded(monkeypatch):
    """记录每条消息收到的 `apply_appearance(preferences, fields)`。

    预览样例卡（设置页里那两条）也会被记下来——它们是**独立的两个短消息**，
    不是对话区那棵长文本树，用 `transcript_calls()` 分开看。
    """
    calls = []
    original = desktop_chat.ChatMessage.apply_appearance

    def recording(self, preferences, fields=None):
        calls.append((self, fields))
        return original(self, preferences, fields)

    monkeypatch.setattr(desktop_chat.ChatMessage, "apply_appearance", recording)
    return calls


def transcript_calls(window, recorded):
    """只保留对话区里的消息——性能账要算的就是这棵 O(消息数) 的树。"""
    messages = set(window.transcript.messages)
    return [(message, fields) for message, fields in recorded if message in messages]


def open_settings(window):
    window._open_settings_now()
    QApplication.processEvents()
    page = window._settings_dialog
    assert page is not None
    return page


def builder_of(window):
    """草稿（`_appearance`）挂在 builder 上，不在页面控件上。"""
    builder = window._settings_builder
    assert builder is not None
    return builder


def slider_of(page, field):
    slider = page.findChild(QSlider, f"appearance_{field}")
    assert slider is not None, f"找不到 {field} 的滑动条"
    return slider


def steppers_of(page, field):
    increase = page.findChild(desktop_panels.StepButton, f"appearance_{field}_increase")
    decrease = page.findChild(desktop_panels.StepButton, f"appearance_{field}_decrease")
    assert increase is not None and decrease is not None, f"{field} 缺步进按钮"
    return increase, decrease


def value_label_of(page, field):
    """数值标签是滑动条那一行的最后一个控件。"""
    layout = slider_of(page, field).parentWidget().layout()
    last = layout.itemAt(layout.count() - 1).widget()
    assert isinstance(last, QLabel)
    return last


def press(button):
    """模拟"按住"。

    不用 `QTest.mousePress`：它要求控件真的可见，而设置页在离屏窗口里跑测试时
    未必满足。直接置按下态 + 发 `pressed` 与真实鼠标路径等价，而且 `isDown()`
    这个"是否按住"的判据也一致——预览的轻重两档正是靠它判定的。
    """
    button.setDown(True)
    button.pressed.emit()


def release(button):
    button.setDown(False)
    button.released.emit()


def reset_button(page):
    return next(b for b in page.findChildren(QPushButton) if b.text() == "恢复默认外观")


# ── 位置与结构 ──────────────────────────────────────────────────

@pytest.mark.parametrize("field", SIZE_FIELDS)
def test_every_size_slider_has_a_stepper_between_the_slider_and_its_value(window, field):
    """步进器紧贴滑动条右侧、在数值标签之前——三种调节方式手感连续。"""
    page = open_settings(window)
    slider = slider_of(page, field)
    increase, decrease = steppers_of(page, field)
    label = value_label_of(page, field)

    controls = slider.parentWidget()
    assert controls is label.parentWidget()
    layout = controls.layout()
    assert isinstance(layout, QHBoxLayout)
    assert [layout.itemAt(i).widget() for i in range(layout.count())] == [
        slider, increase.parentWidget(), label,
    ]

    # 参考图的排布：上枚增大、下枚减小，共用一颗胶囊。
    stack = increase.parentWidget().layout()
    assert [stack.itemAt(i).widget() for i in range(stack.count())] == [increase, decrease]
    assert (increase.step, decrease.step) == (1, -1)

    # 两个按钮都得接上处理器，不能是"画得出来点不动"。
    assert increase.receivers("2pressed()") >= 1
    assert decrease.receivers("2pressed()") >= 1


def test_steppers_carry_an_accessible_name_and_a_hint_about_holding(window):
    page = open_settings(window)
    increase, decrease = steppers_of(page, "chat_font_size")
    assert increase.accessibleName() == "对话文字大小 增大"
    assert decrease.accessibleName() == "对话文字大小 减小"
    assert "长按" in increase.toolTip() and "长按" in decrease.toolTip()


# ── 单击微调 ────────────────────────────────────────────────────

@pytest.mark.parametrize("field", SIZE_FIELDS)
def test_a_single_click_steps_exactly_one_unit(window, field):
    page = open_settings(window)
    slider = slider_of(page, field)
    increase, decrease = steppers_of(page, field)
    label = value_label_of(page, field)
    start = slider.value()

    press(increase)
    release(increase)
    assert slider.value() == start + 1
    assert getattr(builder_of(window)._appearance, field) == start + 1
    assert label.text() == f"{start + 1}{'%' if field.endswith('opacity') else 'px'}"
    assert getattr(window._appearance_preferences, field) == start + 1

    press(decrease)
    release(decrease)
    assert slider.value() == start
    assert getattr(window._appearance_preferences, field) == start


def test_stepper_moves_in_the_same_direction_as_the_slider_for_a_bottom_anchored_range(window):
    """滚动条宽度下限是 10：点一下"增大"要变 11，而不是被钳回下限。"""
    page = open_settings(window)
    slider = slider_of(page, "scrollbar_width")
    increase, _ = steppers_of(page, "scrollbar_width")
    assert slider.value() == 10
    press(increase)
    release(increase)
    assert slider.value() == 11


# ── 长按连续调节 ────────────────────────────────────────────────

def test_holding_a_stepper_repeats_and_release_stops_the_timer(window):
    """按下即走一步并挂上连发定时器；松手就摘掉，不会再自己动。"""
    page = open_settings(window)
    slider = slider_of(page, "bubble_opacity")
    increase, _ = steppers_of(page, "bubble_opacity")
    start = slider.value()

    press(increase)
    assert slider.value() == start + 1              # 单击 = 一步，不靠 clicked
    assert increase._repeat.isActive()
    assert increase._repeat.interval() == desktop_panels.STEP_HOLD_DELAY_MS  # 先等"长按判定延时"

    increase._repeat_step()                          # 首次连发 → 换成连发节奏
    assert slider.value() == start + 2
    assert increase._repeat.interval() == desktop_panels.STEP_HOLD_INTERVAL_MS

    for _ in range(3):
        increase._repeat_step()
    assert slider.value() == start + 5

    release(increase)
    assert not increase._repeat.isActive()


def test_a_long_hold_speeds_up_without_coarsening_the_step(window):
    """提速只压缩间隔，步长始终是 1——长按不能牺牲"精确"。"""
    page = open_settings(window)
    slider = slider_of(page, "bubble_opacity")
    increase, _ = steppers_of(page, "bubble_opacity")
    start = slider.value()

    press(increase)
    for _ in range(desktop_panels.STEP_HOLD_FAST_TICKS):
        increase._repeat_step()
    assert increase._repeat.interval() == desktop_panels.STEP_HOLD_FAST_MS
    release(increase)
    # 每一次滴答都恰好走一步，提速前后一致。
    assert slider.value() == start + 1 + desktop_panels.STEP_HOLD_FAST_TICKS


def test_a_real_hold_keeps_firing_and_release_stops_it(window, qapp):
    """真等一次：400ms 后开始连发；松手之后不再自己走。"""
    page = open_settings(window)
    slider = slider_of(page, "bubble_opacity")
    increase, _ = steppers_of(page, "bubble_opacity")
    start = slider.value()

    press(increase)
    QTest.qWait(desktop_panels.STEP_HOLD_DELAY_MS + 3 * desktop_panels.STEP_HOLD_INTERVAL_MS)
    held = slider.value()
    assert held > start + 1, "长按 400ms 后应至少连发一次"

    release(increase)
    QTest.qWait(desktop_panels.STEP_HOLD_DELAY_MS + 3 * desktop_panels.STEP_HOLD_INTERVAL_MS)
    assert slider.value() == held, "松手后不该再连发"


# ── 边界限制 ────────────────────────────────────────────────────

@pytest.mark.parametrize("field", SIZE_FIELDS)
def test_steppers_disable_themselves_at_the_range_edges(window, field):
    page = open_settings(window)
    low, high, _ = BOUNDS[field]
    slider = slider_of(page, field)
    increase, decrease = steppers_of(page, field)

    slider.setValue(high)
    QApplication.processEvents()
    assert slider.value() == high
    assert not increase.isEnabled(), "到上限后「增大」必须点不动"
    assert decrease.isEnabled()

    press(increase)
    release(increase)
    assert slider.value() == high, "按到边界不能越界"
    assert not increase._repeat.isActive()

    slider.setValue(low)
    QApplication.processEvents()
    assert slider.value() == low
    assert increase.isEnabled()
    assert not decrease.isEnabled()

    press(decrease)
    release(decrease)
    assert slider.value() == low


def test_a_default_at_the_lower_edge_starts_with_decrease_disabled(window):
    """滚动条宽度默认就是下限 10：打开设置页时「减小」就该是灰的。"""
    page = open_settings(window)
    _, decrease = steppers_of(page, "scrollbar_width")
    assert slider_of(page, "scrollbar_width").value() == 10
    assert not decrease.isEnabled()


def test_an_external_commit_to_the_edge_also_greys_out_the_stepper(window, qapp):
    """别的窗口把值顶到边界时，这一侧的按钮也要跟着变灰，不只是本页自己改的时候。"""
    page = open_settings(window)
    slider = slider_of(page, "chat_font_size")
    increase, decrease = steppers_of(page, "chat_font_size")
    assert increase.isEnabled()

    settings = QSettings(window._settings.fileName(), window._settings.format())
    settings.setValue("preferences/chat_font_size", 24)
    settings.sync()
    window._sync_appearance()
    qapp.processEvents()

    assert slider.value() == 24
    assert not increase.isEnabled()
    assert decrease.isEnabled()


def test_reset_appearance_refreshes_the_edge_state(window):
    page = open_settings(window)
    slider = slider_of(page, "chat_font_size")
    increase, decrease = steppers_of(page, "chat_font_size")

    slider.setValue(24)
    QApplication.processEvents()
    assert not increase.isEnabled()

    reset_button(page).click()
    QApplication.processEvents()
    assert slider.value() == BOUNDS["chat_font_size"][2]
    assert increase.isEnabled() and decrease.isEnabled()


# ── 两条路径同一个落点 ──────────────────────────────────────────

def test_stepper_and_slider_share_one_write_path(window):
    """滑动条、数值标签、草稿三者永远一致，谁改都一样。"""
    page = open_settings(window)
    slider = slider_of(page, "glass_opacity")
    increase, decrease = steppers_of(page, "glass_opacity")
    label = value_label_of(page, "glass_opacity")

    for _ in range(3):
        press(increase)
        release(increase)
    assert (slider.value(), label.text(), builder_of(window)._appearance.glass_opacity) == (43, "43%", 43)
    assert window._appearance_preferences.glass_opacity == 43

    slider.setValue(7)
    QApplication.processEvents()
    assert (label.text(), builder_of(window)._appearance.glass_opacity) == ("7%", 7)
    assert decrease.isEnabled()


# ── 性能契约 ────────────────────────────────────────────────────

def test_a_drag_skips_the_transcript_but_keeps_every_tick_immediate(window, recorded, qapp):
    """拖动期间跳过对话区的长文本树，但每一格都当场生效——不留一帧滞后。"""
    message = window._start_message("assistant", "**加粗**和 `代码`，再加一段正文。")
    message.append("第二段。")
    qapp.processEvents()
    page = open_settings(window)
    slider = slider_of(page, "chat_font_size")

    recorded.clear()
    slider.setSliderDown(True)
    for size in (15, 16, 17, 18, 19, 20):
        slider.setValue(size)
        # 每调一格就核对一次：窗口状态和草稿都不能落后于手指。
        assert window._appearance_preferences.chat_font_size == size
        assert builder_of(window)._appearance.chat_font_size == size
    assert not transcript_calls(window, recorded), "拖动期间不该重排对话区"

    slider.setSliderDown(False)          # 松手 → 当场补一次完整落账
    QApplication.processEvents()
    assert transcript_calls(window, recorded), "松手后必须补一次完整落账"
    assert message.body.font().pixelSize() == 20


def test_each_drag_tick_reaches_the_window_without_coalescing(window, monkeypatch, qapp):
    """不做定时器合流：每一格都立刻推给窗口，手感不留延迟。"""
    page = open_settings(window)
    slider = slider_of(page, "bubble_opacity")
    applied = []
    original = window._apply_appearance

    def counting(preferences, fields=None, *, live=False):
        applied.append((preferences.bubble_opacity, live))
        return original(preferences, fields, live=live)

    monkeypatch.setattr(window, "_apply_appearance", counting)

    slider.setSliderDown(True)
    for value in range(40, 50):
        slider.setValue(value)
    assert [value for value, _ in applied] == list(range(40, 50))
    assert all(live for _, live in applied), "拖动期间必须走轻量档"
    assert window._appearance_preferences.bubble_opacity == 49

    applied.clear()
    slider.setSliderDown(False)
    QApplication.processEvents()
    assert applied and not applied[-1][1], "松手那次必须是完整落账"


def test_a_live_scrollbar_drag_still_restyles_the_container(window):
    """容器那部分是常量级小活，没有"看不见就不做"的道理——拖动中就要生效。"""
    page = open_settings(window)
    slider = slider_of(page, "scrollbar_width")

    slider.setSliderDown(True)
    for width in (16, 20, 22):
        slider.setValue(width)
        assert f"width:{width}px" in window.transcript.verticalScrollBar().styleSheet()
    slider.setSliderDown(False)
    assert window._appearance_preferences.scrollbar_width == 22


def test_glass_and_scrollbar_changes_never_touch_message_fonts(window, recorded, qapp):
    """按字段裁剪：跟消息无关的调节不该顺带重排每条消息的富文本。"""
    window._start_message("assistant", "一段正文。")
    qapp.processEvents()
    page = open_settings(window)

    recorded.clear()
    slider_of(page, "glass_opacity").setValue(70)
    QApplication.processEvents()
    assert not transcript_calls(window, recorded), "玻璃层不透明度跟消息无关"
    assert window._appearance_preferences.glass_opacity == 70

    recorded.clear()
    slider_of(page, "scrollbar_width").setValue(24)
    QApplication.processEvents()
    assert not transcript_calls(window, recorded), "滚动条宽度只影响容器"
    assert "width:24px" in window.transcript.verticalScrollBar().styleSheet()

    recorded.clear()
    slider_of(page, "bubble_opacity").setValue(30)
    QApplication.processEvents()
    landed = transcript_calls(window, recorded)
    assert landed, "气泡不透明度要落到每条消息的气泡上"
    assert all(not (fields or set()) & FONT_FIELDS for _, fields in landed)
    assert all("bubble_opacity" in (fields or set()) for _, fields in landed)


def test_a_font_change_still_reaches_every_message_in_the_transcript(window, qapp):
    """按字段裁剪不能把该做的事裁掉——字体类改动必须逐条落到消息上。"""
    first = window._start_message("assistant", "第一条。")
    second = window._start_message("assistant", "第二条。")
    qapp.processEvents()
    page = open_settings(window)
    slider_of(page, "chat_font_size").setValue(21)
    QApplication.processEvents()
    for message in (first, second):
        assert message.body.font().pixelSize() == 21
        assert message.body.document().begin().blockFormat().lineHeight() == 31


def test_message_fonts_survive_the_commit(window, qapp):
    """收尾的完整落账不能被裁剪逻辑吃掉——提交后每条消息都得是新字号。"""
    first = window._start_message("assistant", "第一条。")
    qapp.processEvents()
    page = open_settings(window)
    slider_of(page, "chat_font_size").setValue(21)
    QApplication.processEvents()
    page.accept()
    QApplication.processEvents()

    assert window.preferences.chat_font_size == 21
    assert first.body.font().pixelSize() == 21


def test_closing_the_settings_page_releases_the_preview(window, qapp):
    """关掉设置页后：预览回调被摘掉，界面回到已提交值，不再被草稿牵着走。"""
    page = open_settings(window)
    slider = slider_of(page, "glass_opacity")
    slider.setSliderDown(True)
    slider.setValue(78)
    assert window._appearance_preferences.glass_opacity == 78

    page.reject()
    QApplication.processEvents()
    assert window._settings_builder is None
    assert window._appearance_preferences.glass_opacity == window.preferences.glass_opacity

    # 回调已摘：没有挂载回调的 builder 推不出任何东西。
    builder = desktop_panels.SettingsDialog(window)
    assert builder._preview_flush is None
    builder._stop_preview()
    before = window._appearance_preferences.glass_opacity
    builder._flush_preview_now()
    assert window._appearance_preferences.glass_opacity == before
