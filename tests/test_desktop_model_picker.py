"""Single-popup navigation, model changes and persisted reasoning effort."""
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QEnterEvent, QImage, QPainter, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.config import Config, ProviderConfig
from test_desktop_redesign import app, settle  # noqa: F401


@pytest.fixture
def client(app, monkeypatch, tmp_path):
    providers = [ProviderConfig("deepseek", "openai-compat", "offline-key", "deepseek-v4-pro"),
                 ProviderConfig("openai", "openai", "offline-key", "gpt-5.1"),
                 ProviderConfig("plain", "openai-compat", "offline-key", "gpt-4o")]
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


def open_effort(client):
    client.activateWindow()
    QTest.qWait(40)
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    original_geometry = root.geometry()
    QTest.mouseClick(root.rows[1], Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert root.isVisible()
    assert root.choice_page is not None and root.choice_page.isVisible()
    assert client.provider_menu.popup is root
    assert root.choice_page.window() is root
    assert QApplication.activePopupWidget() is root
    assert not root.main_page.isVisible()
    assert root.geometry().bottomRight() == original_geometry.bottomRight()
    assert root.width() == original_geometry.width()
    return root, root.choice_page


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_dated_model_keeps_a_short_title_and_distinct_release_choices(client, mode, monkeypatch):
    from dataclasses import replace
    from codepulse.desktop.chat import desktop_model_picker as picker

    raw = 'deepseek-v4.1-flash-1017'
    first = replace(client.providers[0], model=raw)
    client.providers = [first, replace(first, name='new-release', model='deepseek-v4.1-flash-1024'),
                        replace(first, name='alias', model_label='我的主模型')]
    client._rebuild_provider_menu()
    client._sync_reasoning_picker()
    client.apply_theme(mode)
    selector = client.provider_menu
    assert selector.text() == 'DeepSeek-V4.1-Flash'
    assert selector.full_title() == 'DeepSeek-V4.1-Flash-1017'
    assert raw not in selector.toolTip() and raw in selector.accessibleName()
    assert selector.full_title() in selector.accessibleName()
    assert selector.toolTip() == '更改模型'
    assert selector.level_text() == 'High'
    assert client._effective_provider_config(client.providers[0]).model == raw

    painted = []
    class RecordingPainter(QPainter):
        def drawText(self, *args):
            if len(args) == 3:
                painted.append(args[2])
            return super().drawText(*args)
    monkeypatch.setattr(picker, 'QPainter', RecordingPainter)
    selector.set_compact(False)
    selector.setFixedWidth(280)
    selector.grab()
    assert 'DeepSeek-V4.1-Flash' in painted and raw not in painted

    selector.showPopup()
    root = selector.popup
    root.open_choices(root.rows[0])
    rows = root.choice_page.rows
    assert [row.text() for row in rows] == ['DeepSeek-V4.1-Flash-1017', 'DeepSeek-V4.1-Flash-1024', '我的主模型']
    assert rows[2].icon_name.endswith('/deepseek')
    QTest.mouseClick(rows[1], Qt.MouseButton.LeftButton)
    assert client.provider_index == 1
    assert client._effective_provider_config(client.providers[1]).model == 'deepseek-v4.1-flash-1024'
    assert selector.full_title() == 'DeepSeek-V4.1-Flash-1024'
    assert '1024' in selector.accessibleName()
    assert selector.toolTip() == '更改模型'
    selector.set_compact(True)
    assert selector.toolTip() == '更改模型：DeepSeek-V4.1-Flash · High'
    selector.set_compact(False)
    assert selector.toolTip() == '更改模型'
    # The same presentation is restored after a settings/workspace refresh.
    client._rebuild_provider_menu()
    selector.setCurrentIndex(2)
    assert selector.text() == '我的主模型'
    assert selector._icon.endswith('/deepseek')


@pytest.mark.parametrize("mode", [theme.LIGHT, theme.DARK])
def test_in_place_effort_menu_selects_max_and_updates_the_combined_entry(client, mode):
    client.apply_theme(mode)
    assert client.provider_menu.level_text() == "High"
    root, choice_page = open_effort(client)
    assert [row.text() for row in root.rows] == ["模型", "推理等级"]
    assert [row.text() for row in choice_page.rows] == ["Low", "High", "Max"]
    assert choice_page.rows[1].checked
    QTest.mouseClick(choice_page.rows[2], Qt.MouseButton.LeftButton)
    settle(client)
    assert client.provider_menu.popup is None
    assert client.provider_menu.level_text() == "Max"
    assert client.preferences.reasoning_level == "max"
    assert client.capability_mode == "balanced"
    cfg = client._effective_provider_config(client.providers[0])
    assert cfg.params["reasoning_effort"] == "max"
    assert client.providers[0].params == {}


@pytest.mark.parametrize('width', [85, 320])
def test_narrow_picker_keeps_the_model_name_visible(app, monkeypatch, width):
    from codepulse.desktop.chat import desktop_model_picker as picker
    from codepulse.glass.controls import GlassSelector
    selector = picker.ModelReasoningSelector()
    selector.addItem('qwen3.8-max-0902', 'qwen')
    effort = GlassSelector('effort')
    effort.addItem('Max', 'max')
    selector.bind_reasoning(effort)
    selector.setFixedSize(width, 32)
    selector.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    drawn = []

    class RecordingPainter(QPainter):
        def drawText(self, *args):
            if len(args) == 3:
                drawn.append(args[2])
            return super().drawText(*args)

    monkeypatch.setattr(picker, 'QPainter', RecordingPainter)
    try:
        selector.show()
        selector.grab()
        assert any(text.startswith('qw') for text in drawn)
        assert ('Max' in drawn) == (width == 320)
        assert selector.level_text() == 'Max'
        assert 'Max' in selector.accessibleName()
    finally:
        selector.close()
        selector.deleteLater()
        effort.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_model_choice_page_switches_model_and_uses_its_supported_effort_levels(client):
    client.reasoning_menu.setCurrentIndex(2)
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    root.open_choices(root.rows[0])
    QApplication.processEvents()
    assert [row.text() for row in root.choice_page.rows] == ['DeepSeek-V4-Pro', 'GPT-5.1', 'GPT-4o']
    QTest.mouseClick(root.choice_page.rows[1], Qt.MouseButton.LeftButton)
    settle(client)
    assert client.provider_index == 1
    assert client.provider_menu.text() == "GPT-5.1"
    assert client.provider_menu.level_text() == "High"
    assert [item[0] for item in client.reasoning_menu.items] == ["Low", "High"]
    assert client.preferences.reasoning_level == "max"
    client.provider_menu.setCurrentIndex(0)
    assert client.provider_menu.level_text() == "Max"


def test_explicit_off_disables_effort_picker_without_erasing_saved_preference(client):
    from dataclasses import replace
    client.preferences.reasoning_level = 'max'
    client.providers[0] = replace(client.providers[0], thinking=False)
    client._sync_reasoning_picker()
    assert not client.reasoning_menu.isEnabled()
    assert client.provider_menu.level_text() == 'Off'
    cfg = client._effective_provider_config(client.providers[0])
    assert cfg.thinking is False
    client.provider_menu.showPopup()
    popup = client.provider_menu.popup
    assert not popup.rows[1].isEnabled()
    popup.close()
    assert client.preferences.reasoning_level == 'max'
    client.providers[0] = replace(client.providers[0], thinking=None)
    client._sync_reasoning_picker()
    assert client.reasoning_menu.isEnabled() and client.provider_menu.level_text() == 'Max'


def test_keyboard_can_open_choose_and_back_out_of_choice_pages(client):
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    QApplication.processEvents()
    QTest.keyClick(root.rows[0], Qt.Key.Key_Down)
    QTest.keyClick(root.rows[1], Qt.Key.Key_Right)
    child = root.choice_page
    assert child is not None
    QTest.keyClick(child.rows[1], Qt.Key.Key_Escape)
    assert root.choice_page is None and root.isVisible()
    assert root.main_page.isVisible()
    assert client.provider_menu.popup is root
    assert QApplication.activePopupWidget() is root
    QTest.keyClick(root.rows[1], Qt.Key.Key_Right)
    child = root.choice_page
    QTest.keyClick(child.rows[1], Qt.Key.Key_End)
    QTest.keyClick(child.rows[2], Qt.Key.Key_Return)
    assert client.preferences.reasoning_level == "max"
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
    child.choose(2)
    assert client.preferences.reasoning_level == ""
    client.busy = False


def test_unsupported_model_does_not_offer_or_send_fake_effort_controls(client):
    client.provider_menu.setCurrentIndex(2)
    assert client.provider_menu.level_text() == ""
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    assert not root.rows[1].isEnabled()
    root.open_choices(root.rows[1])
    assert root.choice_page is None
    assert client._effective_provider_config(client.providers[2]) is client.providers[2]


def test_clicking_the_model_chip_closed_drops_the_hover_fill(app, monkeypatch):
    from codepulse.desktop.chat.desktop_model_picker import ModelReasoningSelector

    chip = ModelReasoningSelector()
    # offscreen 平台不跟踪鼠标位置，underMouse() 恒为真；收起后的静止态只能显式声明。
    monkeypatch.setattr(chip, "underMouse", lambda: False)
    try:
        chip.addItem("qwen3.6-flash", "qwen")
        chip.resize(chip.sizeHint())
        chip.show()
        app.processEvents()
        QApplication.sendEvent(chip, QEnterEvent(
            QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
        app.processEvents()

        def sample():
            image = QImage(chip.width(), chip.height(),
                           QImage.Format.Format_ARGB32_Premultiplied)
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

    from codepulse.config import ProviderConfig
    from codepulse.desktop.theme.desktop_ui import elide

    long_name = "anthropic-claude-3-5-sonnet-20241022-thinking-preview"
    client.providers = list(client.providers) + [
        replace(client.providers[0], name="long", model=long_name)]
    client._rebuild_provider_menu()
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    root.open_choices(root.rows[0])
    QApplication.processEvents()
    page = root.choice_page
    row = page.rows[-1]
    assert row.text() == 'Anthropic-Claude-3-5-Sonnet-20241022-Thinking-Preview'
    assert not row.toolTip()
    assert row.width() <= page.width(), "行宽应跟随弹层，而不是被模型名撑开"
    text_width = row.width() - 10 - row.LOGO - row.LOGO_GAP - 42
    shown = elide(row.text(), row.label_font, text_width)
    assert shown != row.text() and shown.endswith("…")
    root.close()


def _ink_pixels(image, width):
    """数一数图标区域里真正画上去的像素，用来区分「有标识」和「空着」。"""
    return sum(1 for x in range(width) for y in range(image.height())
               if image.pixelColor(x, y).alpha() > 20)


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
    monkeypatch.setattr(picker, "permission_icon",
                        lambda name, *args, **kwargs: drawn.append(name) or QPixmap(1, 1))

    root, effort_page = open_effort(client)
    assert not effort_page.show_logo
    # 打开弹层时胶囊自己会重绘一次（它上面确实有品牌标识），只数行内画的。
    drawn.clear()
    for row in effort_page.rows:
        _render(row)
    assert drawn == [], "推理等级行不该画品牌标识"

    root.show_main_page()
    root.open_choices(root.rows[0])
    QApplication.processEvents()
    assert root.choice_page.show_logo
    drawn.clear()
    for row in root.choice_page.rows:
        _render(row)
    assert drawn, "模型清单仍要保留品牌标识"


def test_model_choice_rows_carry_the_brand_mark(client):
    """展开的模型清单每一行都带品牌标识，和胶囊上那枚是同一个来源。"""
    client.provider_menu.showPopup()
    root = client.provider_menu.popup
    root.open_choices(root.rows[0])
    QApplication.processEvents()
    row = root.choice_page.rows[0]
    assert row.text() == 'DeepSeek-V4-Pro'
    assert row.icon_name.endswith('/deepseek'), "行图标应与胶囊一致地按模型名解析"

    image = QImage(row.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    row.render(painter, QPoint())
    painter.end()
    assert _ink_pixels(image, 10 + row.LOGO) > 20, "logo 区域应画出图形，而不是留白"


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
    model = QStringListModel(['qwen3.6-flash', 'acme-private-v1'], choices)
    assert delegate.icon_for(model.index(0, 0)).endswith('/qwen')
    assert delegate.icon_for(model.index(1, 0)) == 'model-logos/generic'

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
    """gpt-5.1 只有低/高：偏好里的“最高”被降档时必须解释清楚。"""
    client.reasoning_menu.setCurrentIndex(2)
    client.provider_menu.setCurrentIndex(1)
    settle(client)
    assert client.provider_menu.level_text() == "High"
    assert "不支持" in client.reasoning_menu.toolTip()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize('model', ['qwen3.8-max-0902', 'qwen3.8-omni-flash'])
def test_reasoning_labels_stay_consistent_across_models_with_distinct_api_values(client, mode, model):
    client.apply_theme(mode)
    client.providers.append(ProviderConfig('qwen', 'openai-compat', 'offline',
                                           model, provider='dashscope'))
    client.provider_menu.addItem(model, 'qwen')
    client.provider_menu.setCurrentIndex(3)
    root, choices = open_effort(client)
    assert [row.text() for row in choices.rows] == ['Low', 'High', 'Max']
    root.close()
    for index, (title, key, api_value) in enumerate([
        ('Low', 'low', 'low'), ('High', 'high', 'medium'), ('Max', 'max', 'xhigh'),
    ]):
        client.reasoning_menu.setCurrentIndex(index)
        assert client.provider_menu.level_text() == title
        assert client.preferences.reasoning_level == key
        assert client._effective_provider_config(client.providers[3]).params['reasoning_effort'] == api_value
        client.provider_menu.setCurrentIndex(0)
        assert client.provider_menu.level_text() == title
        assert [item[0] for item in client.reasoning_menu.items] == ['Low', 'High', 'Max']
        assert client._effective_provider_config(client.providers[0]).params['reasoning_effort'] == key
        client.provider_menu.setCurrentIndex(3)
        assert client.provider_menu.level_text() == title
    assert client.providers[0].params == client.providers[3].params == {}
