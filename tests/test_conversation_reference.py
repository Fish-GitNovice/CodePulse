"""Reference conversation: readable type, chronological tools and compact bubbles."""
import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QFont, QImage, QRegion
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.agent import ToolEvent, ToolPhase
from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript
from codepulse.desktop.chat.desktop_chat_widgets import MessageAction
from codepulse.preferences import Preferences
from codepulse.tool import Result


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(params=['light', 'dark'])
def row(app, request):
    before = theme.current()
    theme.set_theme(request.param)
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    layout = QVBoxLayout(host)
    reply = ChatMessage('assistant', '')
    reply.apply_appearance(Preferences(theme=request.param))
    layout.addWidget(reply)
    layout.addStretch()
    host.resize(680, 700)
    host.show()
    reply.set_width(640)
    yield reply
    host.close()
    host.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    theme.set_theme(before)


def test_completion_click_only_toggles_process_and_keeps_reply_visible(row, app):
    row.append('先检查 **项目文件**。')
    row.stream.tool(ToolEvent('edit', 'edit', {'path': 'app.py'}, ToolPhase.END,
                              Result('updated', False)), immediate=True)
    row.append('然后运行检查。')
    row.stream.tool(ToolEvent('run', 'run', {'command': 'python -m pytest'}, ToolPhase.END,
                              Result('passed', False)), immediate=True)
    row.append('所有检查已通过。')
    row.activity.finish(elapsed_seconds=8)
    app.processEvents()
    activity = row.activity
    assert activity.summary_toggle.isVisible()
    assert row.body.isVisible() and row.footer_slot.isVisible()
    assert activity.summary_toggle.text() == '用时 8s'
    # Visible activity labels already describe the group without a duplicate tip.
    assert not activity.activities_toggle.toolTip()
    assert activity.process_content.isHidden()
    activity.summary_toggle.click()
    assert [run['browser'].toPlainText() for run in activity._runs] == ['先检查 项目文件。', '然后运行检查。']
    first, second = activity._runs
    edit, run = activity.records.values()
    assert activity.tools.indexOf(first['browser']) < activity.tools.indexOf(edit)
    assert activity.tools.indexOf(edit) < activity.tools.indexOf(second['browser']) < activity.tools.indexOf(run)
    assert edit.toggle.verb == '已编辑' and edit.summary() == 'app.py'
    assert run.toggle.verb == '已运行' and run.summary() == 'python -m pytest'
    assert activity.activities_toggle.isHidden()
    assert activity.process_content.isVisible()
    for expanded in (False, True):
        activity.summary_toggle.click()
        app.processEvents()
        assert activity.process_content.isVisible() == expanded
        assert not edit.toggle.isChecked() and not run.toggle.isChecked()
        assert all(item['browser'].isVisible() == expanded for item in activity._runs)
        assert edit.isVisible() == expanded and run.isVisible() == expanded
        assert row.body.isVisible()
    row.copy_button.click()
    assert QApplication.clipboard().text() == '先检查 项目文件。\n\n然后运行检查。\n\n所有检查已通过。'
    assert row.time_label.isVisible() and row.heading.isHidden()
    assert row.copy_button.revealed
    assert not hasattr(row, 'more_button') and not hasattr(row, 'model_label')
    run.toggle.click()
    assert run.details.isVisible()
    activity.summary_toggle.click()
    assert not run.details.isVisible() and row.body.isVisible()
    activity.summary_toggle.click()
    assert run.details.isVisible() and row.body.isVisible()


def test_font_and_theme_changes_keep_process_commentary_at_regular_weight(row, app):
    row.append('常规正文与 **强调文字**。')
    row.stream.tool(ToolEvent('read', 'read_image', {'path': 'ref.png'}, ToolPhase.END,
                              Result('ok', False)), immediate=True)
    row.append('最后一段。')
    row.activity.finish()
    for size, mode in ((18, 'dark'), (14, 'light')):
        theme.set_theme(mode)
        row.apply_appearance(Preferences(theme=mode, chat_font_size=size))
        app.processEvents()
        document = row.activity._runs[0]['browser'].document()
        fragments = []
        block = document.begin()
        while block.isValid():
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    fragments.append((fragment.text(), fragment.charFormat()))
                iterator += 1
            block = block.next()
        assert any('强调文字' in text and fmt.fontWeight() == 400 for text, fmt in fragments)
        assert any('常规正文' in text and fmt.fontWeight() == 400 for text, fmt in fragments)
        assert all(fmt.foreground().color() == theme.color(typography.INK) for _, fmt in fragments)
        assert all(fmt.font().pixelSize() == size for _, fmt in fragments)


def test_single_line_bubble_has_reference_scale_and_edit_action(row, app):
    user = ChatMessage('user', '')
    row.parentWidget().layout().insertWidget(0, user)
    user.apply_appearance(Preferences(theme=theme.current()))
    user.append('你好', 'user')
    user.set_width(640)
    app.processEvents()
    assert user.body.font().pixelSize() == Preferences().chat_font_size
    assert user.body.font().weight() == QFont.Weight.Normal
    assert user.body.font().families()[:2] == [typography.LATIN_FONT_FAMILY, typography.FONT_FAMILY]
    assert 30 <= user.user_bubble.height() <= 38
    assert user.time_label.isVisible() and user.copy_button.revealed
    # 撤回/编辑常驻页脚（时间 → 复制 → 撤回 → 编辑），用户消息的右键菜单已经关掉。
    assert user.recall_button.isVisible() and user.recall_button.revealed
    assert user.recall_button.toolTip() == '撤回消息'
    assert user.edit_button.isVisible() and user.edit_button.revealed
    assert user.edit_button.toolTip() == '编辑消息'
    assert user.body.suppress_context_menu
    footer = user.footer.layout()
    order = [footer.itemAt(index).widget() for index in range(footer.count())]
    assert (order.index(user.time_label) < order.index(user.copy_button)
            < order.index(user.recall_button) < order.index(user.edit_button))
    requested = []
    user.editRequested.connect(requested.append)
    user.edit_button.click()
    assert requested == [user]
    recalled = []
    user.recallRequested.connect(recalled.append)
    user.recall_button.click()
    assert recalled == [user]


def test_message_action_hover_paints_circular_backdrop(app, monkeypatch):
    before = theme.current()
    try:
        theme.set_theme('dark')
        button = MessageAction('recall')
        monkeypatch.setattr(button, 'underMouse', lambda: True)
        image = QImage(button.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        button.render(image, QPoint(), QRegion(button.rect()), QWidget.RenderFlag(0))
        w, h = image.width(), image.height()
        # (2, 2) 落在旧圆角矩形内，但严格落在内切圆外。
        for x, y in ((2, 2), (w - 3, 2), (2, h - 3), (w - 3, h - 3)):
            assert image.pixelColor(x, y).alpha() == 0
        expected = theme.token_color('hover')
        for x, y in ((w // 2, 2), (w // 2, h - 3), (2, h // 2), (w - 3, h // 2)):
            pixel = image.pixelColor(x, y)
            assert pixel.alpha() == expected.alpha()
            assert (pixel.red(), pixel.green(), pixel.blue()) == (
                expected.red(), expected.green(), expected.blue()
            )
    finally:
        theme.set_theme(before)


def test_transcript_keeps_breathing_room_above_composer(app):
    transcript = ChatTranscript()
    margins = transcript.rows.contentsMargins()
    assert margins.top() == ChatTranscript.TOP_MARGIN == 40
    assert margins.bottom() == ChatTranscript.BOTTOM_MARGIN == 32
    assert margins.bottom() >= 28
