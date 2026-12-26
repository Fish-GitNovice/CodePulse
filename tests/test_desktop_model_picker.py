"""Single-level model list popup with cascading reasoning-effort submenu."""
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QEnterEvent, QImage, QPainter, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.config import Config, ProviderConfig
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from test_desktop_redesign import app, settle  # noqa: F401


@pytest.fixture
def client(app, monkeypatch, tmp_path):
    providers = [
        ProviderConfig("deepseek", "openai-compat", "offline-key", "deepseek-v4-pro"),
        ProviderConfig("openai", "openai", "offline-key", "gpt-5.1"),
        ProviderConfig("plain", "openai-compat", "offline-key", "gpt-4o"),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _: Config(providers=providers))
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / "unused-config.yaml"
    window.show()
    window.activateWindow()
    settle(window)
    yield window
    window.close()
    window.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def open_effort(client, model_index=None):
    client.activateWindow()
    QTest.qWait(40)
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    idx = client.provider_index if model_index is None else model_index
    opened = root.open_submenu(idx)
    QApplication.processEvents()
    assert opened and root.isVisible()
    submenu = root.submenu
    assert submenu is not None and submenu.isVisible()
    assert client.provider_menu.popup is root
    assert QApplication.activePopupWidget() is submenu
    return root, submenu


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_dated_model_keeps_a_short_title_and_distinct_release_choices(client, mode, monkeypatch):
    from dataclasses import replace
    from codepulse.desktop.chat import desktop_model_picker as picker

    raw = "deepseek-v4.1-flash-1017"
    first = replace(client.providers[0], model=raw)
    client.providers = [
        first,
        replace(first, name="new-release", model="deepseek-v4.1-flash-1024"),
        replace(first, name="alias", model_label="我的主模型"),
    ]
    client._rebuild_provider_menu()
    client._sync_reasoning_picker()
    client.apply_theme(mode)
    selector = client.provider_menu
    assert selector.text() == "DeepSeek-V4.1-Flash"
    assert selector.full_title() == "DeepSeek-V4.1-Flash-1017"
    assert raw not in selector.toolTip() and raw in selector.accessibleName()
    assert selector.full_title() in selector.accessibleName()
    assert selector.toolTip() == "更改模型"
    assert selector.level_text() == "High"
    assert client._effective_provider_config(client.providers[0]).model == raw

    painted = []

    class RecordingPainter(QPainter):
        def drawText(self, *args):
            if len(args) == 3:
                painted.append(args[2])
            return super().drawText(*args)

    monkeypatch.setattr(picker, "QPainter", RecordingPainter)
    selector.set_compact(False)
    selector.setFixedWidth(280)
    selector.grab()
    assert "DeepSeek-V4.1-Flash" in painted and raw not in painted

    selector.showPopup()
    root = selector.popup
    rows = root.rows
    assert [row.text() for row in rows] == ["DeepSeek-V4.1-Flash-1017", "DeepSeek-V4.1-Flash-1024", "我的主模型"]
    assert rows[2].icon_name.endswith("/deepseek")
    QTest.mouseClick(rows[1], Qt.MouseButton.LeftButton)
    assert client.provider_index == 1
    assert client._effective_provider_config(client.providers[1]).model == "deepseek-v4.1-flash-1024"
    assert selector.full_title() == "DeepSeek-V4.1-Flash-1024"
    assert "1024" in selector.accessibleName()
    assert selector.toolTip() == "更改模型"
    selector.set_compact(True)
    assert selector.toolTip() == "更改模型"
    assert "High" in selector.accessibleName()
    selector.set_compact(False)
    assert selector.toolTip() == "更改模型"
    # The same presentation is restored after a settings/workspace refresh.
    client._rebuild_provider_menu()
    selector.setCurrentIndex(2)
    assert selector.text() == "我的主模型"
    assert selector._icon.endswith("/deepseek")


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_cascading_effort_submenu_selects_max_and_updates_the_combined_entry(client, mode):
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    client.apply_theme(mode)
    assert client.provider_menu.level_text() == "High"
    root, submenu = open_effort(client)
    assert [row.text() for row in root.rows] == ["DeepSeek-V4-Pro", "GPT-5.1", "GPT-4o"]
    assert [row.text() for row in submenu.rows] == ["Low", "High", "Max"]
    assert submenu.rows[1].checked

    # 子卡贴在主卡左侧或右侧，绝不重叠压在主卡卡面上。
    root_left = root.x() + POPUP_MARGIN
    root_right = root.x() + root.width() - POPUP_MARGIN
    sub_left = submenu.x() + POPUP_MARGIN
    sub_right = submenu.x() + submenu.width() - POPUP_MARGIN
    assert sub_left >= root_right or sub_right <= root_left

    QTest.mouseClick(submenu.rows[2], Qt.MouseButton.LeftButton)
    settle(client)
    assert client.provider_menu.popup is None
    assert client.provider_menu.level_text() == "Max"
    assert client.preferences.reasoning_level == "max"
    assert client.capability_mode == "balanced"
    cfg = client._effective_provider_config(client.providers[0])
    assert cfg.params["reasoning_effort"] == "max"
    assert client.providers[0].params == {}


def test_hovering_another_model_opens_its_reasoning_submenu_and_applies_both(client):
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    # 悬停第二个模型（GPT-5.1）：侧边子卡展示它支持的 Low / High。
    root.on_row_hovered(1)
    QApplication.processEvents()
    submenu = root.submenu
    assert submenu is not None and submenu.isVisible()
    assert [row.text() for row in submenu.rows] == ["Low", "High"]

    QTest.mouseClick(submenu.rows[0], Qt.MouseButton.LeftButton)
    settle(client)
    assert client.provider_menu.popup is None
    assert client.provider_index == 1
    assert client.provider_menu.text() == "GPT-5.1"
    assert client.provider_menu.level_text() == "Low"
    assert client.preferences.reasoning_level == "low"


def test_hovering_reasoning_submenu_row_paints_hover_fill(client):
    """鼠标移入推理等级子卡各行时，必须稳定点亮悬停底色并在移出后消退。"""
    from PySide6.QtGui import QMouseEvent

    root, submenu = open_effort(client, model_index=0)
    target = submenu.rows[0]
    QApplication.processEvents()

    def sample_corner(row):
        image = _render(row)
        return image.pixelColor(6, row.height() // 2)

    assert sample_corner(target).alpha() == 0
    global_pos = QPointF(target.mapToGlobal(target.rect().center()))
    local_pos = QPointF(submenu.mapFromGlobal(global_pos.toPoint()))
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        local_pos,
        global_pos,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(submenu, move)
    QApplication.processEvents()
    assert submenu.hovered_index == 0
    assert sample_corner(target).alpha() > 0, "悬停到推理等级行时应画出底色"

    submenu.set_hovered(None)
    QApplication.processEvents()
    assert sample_corner(target).alpha() == 0
    root.close()


def test_hovering_row_brightens_text_color_relative_to_resting_row(client):
    """未选中的静止行字体偏柔（ink_soft），悬停或选中行提亮为 ink。"""
    from codepulse.desktop.chat import desktop_model_picker as picker

    client.apply_theme(theme.DARK)
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    row = root.rows[1]  # 非当前选中行

    captured = []

    class RecordingPainter(QPainter):
        def drawText(self, *args):
            if len(args) == 3 and args[2] == row.text():
                captured.append(self.pen().color().name())
            return super().drawText(*args)

    orig_painter = picker.QPainter
    picker.QPainter = RecordingPainter
    try:
        _render(row)
        root.on_row_hovered(1)
        QApplication.processEvents()
        captured_after_hover_start = len(captured)
        _render(row)
    finally:
        picker.QPainter = orig_painter
        root.close()

    assert captured[0] == theme.token("ink_soft")
    assert captured[captured_after_hover_start:] == [theme.token("ink")]


def test_hovering_unsupported_model_closes_open_submenu(client):
    root, submenu = open_effort(client, model_index=0)
    assert submenu.isVisible()
    root.on_row_hovered(2)  # GPT-4o 不支持推理调节
    QApplication.processEvents()
    assert root.submenu is None
    assert root.isVisible()
    root.close()


def test_clicking_main_card_while_submenu_is_open_selects_model(client):
    root, submenu = open_effort(client, model_index=0)
    target = root.rows[1]
    pos = target.mapTo(root, target.rect().center())
    QTest.mouseClick(root.windowHandle(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pos)
    settle(client)
    assert client.provider_menu.popup is None
    assert client.provider_index == 1
    assert client.provider_menu.text() == "GPT-5.1"


@pytest.mark.parametrize("width", [85, 320])
def test_narrow_picker_keeps_the_model_name_visible(app, monkeypatch, width):
    from codepulse.desktop.chat import desktop_model_picker as picker
    from codepulse.glass.controls import GlassSelector

    selector = picker.ModelReasoningSelector()
    selector.addItem("qwen3.8-max-0902", "qwen")
    effort = GlassSelector("effort")
    effort.addItem("Max", "max")
    selector.bind_reasoning(effort)
    selector.setFixedSize(width, 32)
    selector.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    drawn = []

    class RecordingPainter(QPainter):
        def drawText(self, *args):
            if len(args) == 3:
                drawn.append(args[2])
            return super().drawText(*args)

    monkeypatch.setattr(picker, "QPainter", RecordingPainter)
    try:
        selector.show()
        selector.grab()
        assert any(text.startswith("qw") for text in drawn)
        assert ("Max" in drawn) == (width == 320)
        assert selector.level_text() == "Max"
        assert "Max" in selector.accessibleName()
    finally:
        selector.close()
        selector.deleteLater()
        effort.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_model_choice_page_switches_model_and_uses_its_supported_effort_levels(client):
    from codepulse.desktop.chat.desktop_model_selection import model_key

    client.reasoning_menu.setCurrentIndex(2)  # DeepSeek-V4-Pro -> Max
    assert client.preferences.reasoning_levels[model_key(client.providers[0])] == "max"
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    assert [row.text() for row in root.rows] == ["DeepSeek-V4-Pro", "GPT-5.1", "GPT-4o"]
    QTest.mouseClick(root.rows[1], Qt.MouseButton.LeftButton)
    settle(client)
    assert client.provider_index == 1
    assert client.provider_menu.text() == "GPT-5.1"
    # 切换模型时保持各自独立的推理等级，未显式选择时不显示虚构的 "Default" 档位。
    assert client.provider_menu.level_text() == ""
    assert client.provider_menu.reasoning_info(1)[0] == ""
    assert [item[0] for item in client.reasoning_menu.items] == ["Low", "High"]
    client.reasoning_menu.setCurrentIndex(0)  # GPT-5.1 -> Low
    assert client.provider_menu.level_text() == "Low"
    client.provider_menu.setCurrentIndex(0)
    assert client.provider_menu.level_text() == "Max"
    client.provider_menu.setCurrentIndex(1)
    assert client.provider_menu.level_text() == "Low"


def test_reasoning_picker_tooltip_warns_when_api_effort_differs_from_ui_label(client):
    client.providers = [
        ProviderConfig("OpenAI", "openai", "unused", "gpt-6"),
    ]
    client._rebuild_provider_menu()
    client.provider_menu.setCurrentIndex(0)
    client.reasoning_menu.setCurrentIndex(0)  # Low -> API medium
    settle(client)
    assert "medium" in client.reasoning_menu.toolTip()
    root, submenu = open_effort(client, model_index=0)
    assert "medium" in submenu.rows[0].toolTip()
    assert submenu.rows[1].toolTip() == ""
    root.close()


def test_model_reasoning_levels_are_independent_across_models_and_restarts(client):
    """每个模型的推理等级独立存储：改一个不会连带改变其他模型，且重启后仍各自保留。"""
    root, submenu = open_effort(client, model_index=0)
    QTest.mouseClick(submenu.rows[0], Qt.MouseButton.LeftButton)  # DeepSeek-V4-Pro -> Low
    settle(client)

    root, submenu = open_effort(client, model_index=1)
    QTest.mouseClick(submenu.rows[1], Qt.MouseButton.LeftButton)  # GPT-5.1 -> High
    settle(client)

    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    assert client.provider_menu.reasoning_info(0)[0] == "Low"
    assert client.provider_menu.reasoning_info(1)[0] == "High"
    root.close()

    restored = desktop_glass.SilverDesktopApp(client.project)
    try:
        assert restored.provider_menu.reasoning_info(0)[0] == "Low"
        assert restored.provider_menu.reasoning_info(1)[0] == "High"
        assert restored.provider_menu.level_text() == "High"
        restored.provider_menu.setCurrentIndex(0)
        assert restored.provider_menu.level_text() == "Low"
    finally:
        restored.close()
        restored.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_explicit_off_disables_effort_picker_without_erasing_saved_preference(client):
    from dataclasses import replace

    client.preferences.reasoning_level = "max"
    client.providers[0] = replace(client.providers[0], thinking=False)
    client._sync_reasoning_picker()
    assert not client.reasoning_menu.isEnabled()
    assert client.provider_menu.level_text() == "Off"
    cfg = client._effective_provider_config(client.providers[0])
    assert cfg.thinking is False
    client.provider_menu.showPopup()
    popup = client.provider_menu.popup
    assert not popup.open_submenu(0)
    assert popup.submenu is None
    popup.close()
    assert client.preferences.reasoning_level == "max"
    client.providers[0] = replace(client.providers[0], thinking=None)
    client._sync_reasoning_picker()
    assert client.reasoning_menu.isEnabled() and client.provider_menu.level_text() == "Max"


def test_keyboard_can_open_choose_and_back_out_of_reasoning_submenu(client):
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    QTest.keyClick(root.rows[0], Qt.Key.Key_Right)
    submenu = root.submenu
    assert submenu is not None and submenu.isVisible()
    QTest.keyClick(submenu.rows[1], Qt.Key.Key_Left)
    assert root.submenu is None and root.isVisible()
    assert client.provider_menu.popup is root
    assert QApplication.activePopupWidget() is root

    QTest.keyClick(root.rows[0], Qt.Key.Key_Right)
    submenu = root.submenu
    assert submenu is not None
    QTest.keyClick(submenu.rows[1], Qt.Key.Key_End)
    QTest.keyClick(submenu.rows[2], Qt.Key.Key_Return)
    assert client.preferences.reasoning_level == "max"
    assert client.provider_menu.popup is None

    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QTest.keyClick(root.rows[0], Qt.Key.Key_Escape)
    assert client.provider_menu.popup is None


def test_disabling_the_entry_closes_the_popup_and_blocks_a_late_choice(client):
    root, child = open_effort(client)
    client.busy = True
    client.provider_menu.setEnabled(False)
    assert client.provider_menu.popup is None
    assert not root.isVisible() and not child.isVisible()
    child.choose("max")
    assert client.preferences.reasoning_level == ""
    client.busy = False


def test_unsupported_model_does_not_offer_or_send_fake_effort_controls(client):
    client.provider_menu.setCurrentIndex(2)
    assert client.provider_menu.level_text() == ""
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    assert not root.open_submenu(2)
    assert root.submenu is None
    root.close()
    assert client._effective_provider_config(client.providers[2]) is client.providers[2]


def test_clicking_the_model_chip_closed_drops_the_hover_fill(app, monkeypatch):
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector

    chip = ModelReasoningSelector()
    monkeypatch.setattr(chip, "underMouse", lambda: False)
    try:
        chip.addItem("qwen3.6-flash", "qwen")
        chip.resize(chip.sizeHint())
        chip.show()
        app.processEvents()
        QApplication.sendEvent(chip, QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
        app.processEvents()

        def sample():
            image = QImage(chip.width(), chip.height(), QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            chip.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
            painter.end()
            return image.pixelColor(chip.width() // 2, 3)

        chip.showPopup()
        app.processEvents()
        assert chip.popup is not None
        QTest.mouseClick(chip, Qt.MouseButton.LeftButton, pos=chip.rect().center())
        app.processEvents()
        assert chip.popup is None
        assert sample().alpha() == 0, "收起弹窗后不应留下悬停/聚焦灰底"
    finally:
        chip.close()


def test_long_model_name_elides_instead_of_widening_the_popup(client):
    """一个超长模型名不该把行撑得比弹层还宽——那样 elide 永不生效，末行被硬切。"""
    from dataclasses import replace
    from codepulse.desktop.chat.desktop_model_picker import ROW_RIGHT_RESERVE
    from codepulse.desktop.theme.desktop_ui import elide

    long_name = "anthropic-claude-3-5-sonnet-20241022-thinking-preview-extended-context-20261231"
    client.providers = list(client.providers) + [
        replace(client.providers[0], name="long", model=long_name)
    ]
    client._rebuild_provider_menu()
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    page = root.choice_page
    row = page.rows[-1]
    assert row.text() == "Anthropic-Claude-3-5-Sonnet-20241022-Thinking-Preview-Extended-Context-20261231"
    assert not row.toolTip()
    assert row.width() <= page.width(), "行宽应跟随弹层，而不是被模型名撑开"
    # 绘制时 inside_stroke_rect 左右各收 2px，文本预算要扣掉这 4px。
    text_width = row.width() - 14 - row.LOGO - row.LOGO_GAP - ROW_RIGHT_RESERVE
    shown = elide(row.text(), row.label_font, text_width)
    assert shown != row.text() and shown.endswith("…")
    root.close()


def _ink_pixels(image, width):
    """数一数图标区域里真正画上去的像素，用来区分「有标识」和「空着」。"""
    return sum(
        1
        for x in range(width)
        for y in range(image.height())
        if image.pixelColor(x, y).alpha() > 20
    )


def _render(widget):
    """把控件单独画到透明底图上，供像素/调用断言使用。"""
    image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    widget.render(painter, QPoint())
    painter.end()
    return image


def test_only_the_model_page_draws_brand_marks(client, monkeypatch):
    """推理等级不是模型：Low/High/Max 行不画图案（否则会落回通用芯片图）。"""
    from PySide6.QtGui import QPixmap
    from codepulse.desktop.chat import desktop_model_picker as picker

    drawn = []
    monkeypatch.setattr(
        picker,
        "permission_icon",
        lambda name, *args, **kwargs: drawn.append(name) or QPixmap(1, 1),
    )

    root, submenu = open_effort(client)
    drawn.clear()
    for row in submenu.rows:
        _render(row)
    assert drawn == [], "推理等级子卡不该画品牌标识"

    drawn.clear()
    for row in root.rows:
        _render(row)
    assert drawn, "模型清单仍要保留品牌标识"
    root.close()


def test_model_choice_rows_carry_the_brand_mark(client):
    """展开的模型清单每一行都带品牌标识，和胶囊上那枚是同一个来源。"""
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    row = root.rows[0]
    assert row.text() == "DeepSeek-V4-Pro"
    assert row.icon_name.endswith("/deepseek"), "行图标应与胶囊一致地按模型名解析"

    image = _render(row)
    logo_left = 10
    logo_pixels = sum(
        1
        for x in range(logo_left, logo_left + row.LOGO)
        for y in range(image.height())
        if image.pixelColor(x, y).alpha() > 20
    )
    assert logo_pixels > 20, "logo 区域应画出图形，而不是留白"
    root.close()


def test_large_catalog_delegate_carries_the_same_brand_mark(app):
    """>80 个模型走 view 分支，委托绘制的行不能少了品牌标识。"""
    from PySide6.QtCore import QStringListModel
    from PySide6.QtWidgets import QStyleOptionViewItem
    from codepulse.desktop.chat.desktop_model_picker import _ModelChoiceDelegate

    class _Choices(QWidget):
        class _Selector:
            def currentIndex(self):
                return -1

        selector = _Selector()

    choices = _Choices()
    delegate = _ModelChoiceDelegate(choices, choices)
    model = QStringListModel(["qwen3.6-flash", "acme-private-v1"], choices)
    assert delegate.icon_for(model.index(0, 0)).endswith("/qwen")
    assert delegate.icon_for(model.index(1, 0)) == "model-logos/generic"

    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 240, 30)
    image = QImage(240, 30, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    delegate.paint(painter, option, model.index(0, 0))
    painter.end()
    assert _ink_pixels(image, 10 + delegate.LOGO) > 20
    choices.deleteLater()


def test_reasoning_choice_survives_reopening_without_changing_verbosity(client):
    client.reasoning_menu.setCurrentIndex(0)
    restored = desktop_glass.SilverDesktopApp(client.project)
    try:
        assert restored.preferences.reasoning_level == "low"
        assert restored.provider_menu.level_text() == "Low"
        assert restored.capability_mode == "balanced"
    finally:
        restored.close()
        restored.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_switching_effort_while_busy_is_saved_for_the_next_turn(client):
    """运行中改档位不能被丢掉：偏好要落盘，界面与实际发送保持一致。"""
    client.busy = True
    client.reasoning_menu.setCurrentIndex(2)
    settle(client)
    assert client.preferences.reasoning_level == "max"
    assert client.provider_menu.level_text() == "Max"
    assert client._provider_sync_pending is True


def test_unsupported_level_is_reported_instead_of_silently_downgraded(client):
    """gpt-5.1 只有低/高：其自身保存的“最高”被降档时必须解释清楚。"""
    from codepulse.desktop.chat.desktop_model_selection import model_key

    client.preferences.reasoning_levels[model_key(client.providers[1])] = "max"
    client.provider_menu.setCurrentIndex(1)
    settle(client)
    assert client.provider_menu.level_text() == "High"
    assert "不支持" in client.reasoning_menu.toolTip()


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize("model", ["qwen3.8-max-0902", "qwen3.8-omni-flash"])
def test_reasoning_labels_stay_consistent_across_models_with_distinct_api_values(client, mode, model):
    client.apply_theme(mode)
    client.providers.append(ProviderConfig("qwen", "openai-compat", "offline", model, provider="dashscope"))
    client.provider_menu.addItem(model, "qwen")
    client.provider_menu.setCurrentIndex(0)
    client.reasoning_menu.setCurrentIndex(0)  # DeepSeek-V4-Pro 固定为 Low
    client.provider_menu.setCurrentIndex(3)
    root, submenu = open_effort(client, model_index=3)
    assert [row.text() for row in submenu.rows] == ["Low", "High", "Max"]
    root.close()
    for index, (title, key, api_value) in enumerate([
        ("Low", "low", "low"),
        ("High", "high", "medium"),
        ("Max", "max", "xhigh"),
    ]):
        client.reasoning_menu.setCurrentIndex(index)
        assert client.provider_menu.level_text() == title
        assert client.preferences.reasoning_level == key
        assert client._effective_provider_config(client.providers[3]).params["reasoning_effort"] == api_value
        client.provider_menu.setCurrentIndex(0)
        assert client.provider_menu.level_text() == "Low"
        assert client._effective_provider_config(client.providers[0]).params["reasoning_effort"] == "low"
        client.provider_menu.setCurrentIndex(3)
        assert client.provider_menu.level_text() == title
    assert client.providers[0].params == client.providers[3].params == {}


def _send_global_mouse_move(target: QWidget, global_pos: QPoint) -> None:
    from PySide6.QtGui import QMouseEvent

    local = QPointF(target.mapFromGlobal(global_pos))
    event = QMouseEvent(
        QEvent.Type.MouseMove,
        local,
        QPointF(global_pos),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(target, event)


def test_moving_mouse_away_closes_reasoning_submenu_without_flickering_across_gap(client):
    from codepulse.desktop.chat.desktop_model_picker import SUBMENU_HOVER_CLOSE_MS, _card_global_rect

    root, submenu = open_effort(client, model_index=0)
    try:
        # 1. Cross the gap between root row and submenu quickly -> submenu stays open.
        root_rect = _card_global_rect(root)
        sub_rect = _card_global_rect(submenu)
        if sub_rect.left() >= root_rect.right():
            card_gap = sub_rect.left() - (root_rect.right() + 1)
            gap_pos = QPoint((root_rect.right() + sub_rect.left()) // 2, sub_rect.center().y())
        else:
            card_gap = root_rect.left() - (sub_rect.right() + 1)
            gap_pos = QPoint((sub_rect.right() + root_rect.left()) // 2, sub_rect.center().y())
        assert 1 <= card_gap <= 4
        _send_global_mouse_move(submenu, gap_pos)
        _send_global_mouse_move(submenu, sub_rect.center())
        QTest.qWait(SUBMENU_HOVER_CLOSE_MS + 40)
        QApplication.processEvents()
        assert root.submenu is submenu and submenu.isVisible()

        # 2. Move mouse completely away outside both cards -> submenu closes, parent stays open.
        outside_pos = root_rect.topLeft() - QPoint(40, 20)
        _send_global_mouse_move(submenu, outside_pos)
        QTest.qWait(SUBMENU_HOVER_CLOSE_MS + 40)
        QApplication.processEvents()
        assert root.submenu is None
        assert root.hovered_index is None
        assert root.isVisible()
        assert QApplication.activePopupWidget() is root

        # 3. Hovering a model row again re-opens submenu; moving onto "模型" header closes it again.
        row0 = root.rows[0]
        row0_global = row0.mapToGlobal(row0.rect().center())
        _send_global_mouse_move(root, row0_global)
        root.on_row_hovered(0)
        QApplication.processEvents()
        submenu2 = root.submenu
        assert submenu2 is not None and submenu2.isVisible()

        header_pos = QPoint(root_rect.center().x(), root_rect.top() + 10)
        _send_global_mouse_move(submenu2, header_pos)
        QTest.qWait(SUBMENU_HOVER_CLOSE_MS + 40)
        QApplication.processEvents()
        assert root.submenu is None
        assert root.hovered_index is None
        assert root.isVisible()
    finally:
        if root.isVisible():
            root.close()


def test_model_popup_and_submenu_never_exceed_window_or_screen(client):
    """非最大化窗口下，模型主卡和推理等级子卡都必须留在主窗口与屏幕范围内。"""
    from codepulse.desktop.chat.desktop_model_picker import _card_global_rect

    client.setGeometry(40, 40, 740, 480)
    settle(client)
    screen = client.screen().availableGeometry()
    win_rect = client.geometry()

    client.provider_menu.showPopup()
    QApplication.processEvents()
    root = client.provider_menu.popup
    try:
        assert screen.contains(root.frameGeometry())
        assert win_rect.contains(_card_global_rect(root))

        # 悬停最底行时，推理等级子卡既不准超出主窗口右缘/下缘，也不准超出屏幕。
        last_idx = len(root.rows) - 2  # DeepSeek-V4-Pro / GPT-5.1
        assert root.open_submenu(last_idx)
        QApplication.processEvents()
        sub = root.submenu
        assert sub is not None
        assert screen.contains(sub.frameGeometry())
        assert win_rect.contains(_card_global_rect(sub))
    finally:
        if root.isVisible():
            root.close()


# ── 按连接分组的模型清单 ──────────────────────────────────────────────

def _grouped_selector():
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector

    providers = [
        ProviderConfig(
            "dashscope-2", "openai-compat", "offline-key", "deepseek-v4.1-flash-1214",
            base_url="https://dashscope.example/v1", display_name="百炼", connection_id="dashscope",
        ),
        ProviderConfig(
            "maas", "openai-compat", "offline-key", "deepseek-v4.1-flash-1214",
            base_url="https://maas.example/v1", display_name="蚂蚁数科", connection_id="maas",
        ),
        ProviderConfig(
            "moonshot", "openai-compat", "offline-key", "kimi-k3",
            base_url="https://moonshot.example/v1", display_name="Kimi", connection_id="moonshot",
        ),
        ProviderConfig(
            "zhipu", "openai-compat", "offline-key", "glm-5.3-flash",
            base_url="https://zhipu.example/v1", display_name="智谱", connection_id="zhipu",
        ),
        ProviderConfig(
            "magpie", "openai-compat", "magpie-codepulse", "raccoon/sn-deepseek-v4-1-flash-1214",
            base_url="http://127.0.0.1:3425/v1", display_name="Magpie",
        ),
    ]
    selector = ModelReasoningSelector()
    for provider in providers:
        selector.add_provider(provider)
    selector.setCurrentIndex(0)
    return selector


def test_model_menu_groups_models_by_connection(app):
    """多连接时按 display_name 分组：连接名作为小标题放在每组模型上方（上下结构）。"""
    from codepulse.desktop.chat.desktop_model_picker import (
        GROUP_HEADER_HEIGHT,
        LIST_MAX_HEIGHT,
        ModelSettingsPopup,
    )
    from codepulse.desktop.theme.desktop_popup import POPUP_ROW_HEIGHT
    from codepulse.desktop.theme.desktop_typography import ui_px

    selector = _grouped_selector()
    popup = ModelSettingsPopup(selector)
    try:
        page = popup.choice_page
        headers = page.group_headers
        assert [header.label for header in headers] == ["百炼", "蚂蚁数科", "Kimi", "智谱", "Magpie"]
        assert [header.active for header in headers] == [True, False, False, False, False]
        assert [widget.text for widget in page.header_widgets] == [
            "百炼", "蚂蚁数科", "Kimi", "智谱", "Magpie",
        ]
        assert [row.text() for row in popup.rows] == [
            "DeepSeek-V4.1-Flash-1214",
            "DeepSeek-V4.1-Flash-1214",
            "Kimi-K3",
            "GLM-5.3-Flash",
            "Sn-DeepSeek-V4-1-Flash-1214",
        ]
        # 连接名只挂在每组首行上方，后续行不重复。
        assert page.group_meta == [
            ("百炼", True),
            ("蚂蚁数科", False),
            ("Kimi", False),
            ("智谱", False),
            ("Magpie", False),
        ]
        # 组首行上方的小标题控件在布局里排在对应行之前。
        layout = page.scroll.widget().layout()
        order = [layout.itemAt(i).widget() for i in range(layout.count())]
        assert order[0] is page.header_widgets[0] and order[1] is popup.rows[0]
        assert order[2] is page.header_widgets[1] and order[3] is popup.rows[1]
        assert popup.rows[0].accessibleName() == "百炼 · DeepSeek-V4.1-Flash-1214"
        assert popup.rows[1].accessibleName() == "蚂蚁数科 · DeepSeek-V4.1-Flash-1214"
        # 网关渠道前缀（sn-deepseek…）也应识别为 DeepSeek 品牌，而不是退回通用芯片。
        assert popup.rows[4].icon_name.endswith("/deepseek")
        expected = min(
            ui_px(LIST_MAX_HEIGHT),
            len(popup.rows) * ui_px(POPUP_ROW_HEIGHT)
            + len(page.header_widgets) * ui_px(GROUP_HEADER_HEIGHT),
        )
        assert page.scroll.height() == expected
        selector.refresh_summary()
        assert "百炼 · DeepSeek-V4.1-Flash-1214" in selector.accessibleName()
    finally:
        popup.close()
        selector.deleteLater()


def test_grouped_model_menu_keeps_rows_wide_and_headers_compact(app):
    """上下结构：模型行从最左侧起排（不再被连接名栏挤窄），小标题行保持紧凑。"""
    from codepulse.desktop.chat.desktop_model_picker import (
        GROUP_HEADER_HEIGHT,
        LIST_MAX_HEIGHT,
        ModelSettingsPopup,
        ROW_LOGO,
    )
    from codepulse.desktop.theme.desktop_popup import POPUP_ROW_HEIGHT
    from codepulse.desktop.theme.desktop_typography import ui_px

    selector = _grouped_selector()
    popup = ModelSettingsPopup(selector)
    try:
        page = popup.choice_page
        widest = popup.rows[4]
        assert widest.text() == "Sn-DeepSeek-V4-1-Flash-1214"
        from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
        from codepulse.desktop.theme.desktop_ui import elide
        content = popup.width() - 2 * (POPUP_MARGIN + 4) - 4
        budget = content - 10 - widest.LOGO - widest.LOGO_GAP - 26
        assert elide(widest.text(), widest.label_font, budget) == widest.text(), "最长模型名应完整显示，不再被连接名栏挤掉"
        assert ui_px(GROUP_HEADER_HEIGHT) <= ui_px(20), "小标题行应比模型行明显矮，避免卡片再次被拉长"
        # 行内不再预留连接名栏：logo 直接贴在行左侧内边距后。
        row = popup.rows[0]
        image = _render(row)
        logo_left = 10
        logo_pixels = sum(
            1
            for x in range(logo_left, logo_left + ROW_LOGO)
            for y in range(image.height())
            if image.pixelColor(x, y).alpha() > 20
        )
        assert logo_pixels > 20
        expected = min(
            ui_px(LIST_MAX_HEIGHT),
            len(page.rows) * ui_px(POPUP_ROW_HEIGHT)
            + len(page.header_widgets) * ui_px(GROUP_HEADER_HEIGHT),
        )
        assert page.scroll.height() == expected
    finally:
        popup.close()
        selector.deleteLater()


def test_model_menu_stays_flat_for_a_single_connection(app):
    """只有一个连接时不画分组标题，保持原来的平铺清单。"""
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector, ModelSettingsPopup

    selector = ModelReasoningSelector()
    for model in ("kimi-k2", "kimi-k3"):
        selector.add_provider(ProviderConfig(
            "moonshot", "openai-compat", "offline-key", model,
            base_url="https://moonshot.example/v1", display_name="Kimi", connection_id="moonshot",
        ))
    popup = ModelSettingsPopup(selector)
    try:
        assert popup.choice_page.group_headers == []
        assert [row.text() for row in popup.rows] == ["Kimi-K2", "Kimi-K3"]
    finally:
        popup.close()
        selector.deleteLater()


def test_model_menu_height_caps_when_many_groups_overflow(app):
    """分组标题也计入高度；连接很多时封顶并交给滚动条。"""
    from codepulse.desktop.chat.desktop_model_picker import (
        LIST_MAX_HEIGHT,
        ModelReasoningSelector,
        ModelSettingsPopup,
    )
    from codepulse.desktop.theme.desktop_typography import ui_px

    selector = ModelReasoningSelector()
    for index in range(12):
        selector.add_provider(ProviderConfig(
            f"conn-{index}", "openai-compat", "offline-key", f"acme-model-{index}",
            base_url=f"https://acme{index}.example/v1", display_name=f"连接 {index}", connection_id=f"conn-{index}",
        ))
    popup = ModelSettingsPopup(selector)
    try:
        assert len(popup.choice_page.group_headers) == 12
        assert len(popup.choice_page.header_widgets) == 12
        assert popup.choice_page.scroll.height() == ui_px(LIST_MAX_HEIGHT)
    finally:
        popup.close()
        selector.deleteLater()


@pytest.mark.parametrize("count", [14, 90])
@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_model_menu_uses_project_reveal_scrollbar_in_both_list_branches(app, count, mode):
    """模型下拉清单在普通与大列表两条分支均复用项目细滚动条，悬浮覆盖且不挤占行宽。"""
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector, ModelSettingsPopup
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar

    previous_theme = theme.current()
    theme.set_theme(mode)
    selector = ModelReasoningSelector()
    for index in range(count):
        selector.add_provider(ProviderConfig(
            f"conn-{index}", "openai-compat", "offline-key", f"deepseek-v4.1-flash-{index}",
            base_url=f"https://acme{index}.example/v1", display_name=f"连接 {index}", connection_id=f"conn-{index}",
        ))
    selector.setCurrentIndex(0)
    popup = ModelSettingsPopup(selector)
    popup.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        popup.show()
        app.processEvents()
        scroll = popup.choice_page.scroll
        scroll._scrollbar_overlay.sync()
        bar = scroll.verticalScrollBar()
        assert isinstance(bar, RevealScrollBar)
        assert bar.isVisible() and bar.maximum() > 0
        assert bar.width() == RevealScrollBar.HANDLE_WIDTH + 2
        assert bar.handle_rect().width() == RevealScrollBar.HANDLE_WIDTH
        assert scroll.viewport().width() == scroll.contentsRect().width()
    finally:
        popup.close()
        selector.deleteLater()
        theme.set_theme(previous_theme)


def test_model_menu_reveal_scrollbar_responds_to_hover_while_submenu_is_open(client):
    """推理等级子菜单展开期间，指针移到主卡右侧滚动槽仍能淡入细滚动条，移开后收回。"""
    from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar

    client.providers = [
        ProviderConfig(
            f"conn-{index}", "openai-compat", "offline-key", "deepseek-v4-pro",
            base_url=f"https://acme{index}.example/v1", display_name=f"连接 {index}", connection_id=f"conn-{index}",
        )
        for index in range(14)
    ]
    client._rebuild_provider_menu()
    client._sync_reasoning_picker()
    root, submenu = open_effort(client, model_index=0)
    try:
        scroll = root.choice_page.scroll
        scroll._scrollbar_overlay.sync()
        bar = scroll.verticalScrollBar()
        assert isinstance(bar, RevealScrollBar)
        assert bar.isVisible() and bar.maximum() > 0
        assert bar.reveal_target() == 0.0

        bar_global = bar.mapToGlobal(bar.rect().center())
        _send_global_mouse_move(submenu, bar_global)
        QApplication.processEvents()
        assert bar.reveal_target() == 1.0

        row_global = root.rows[0].mapToGlobal(QPoint(20, root.rows[0].height() // 2))
        _send_global_mouse_move(submenu, row_global)
        QApplication.processEvents()
        assert bar.reveal_target() == 0.0
    finally:
        if root.isVisible():
            root.close()
