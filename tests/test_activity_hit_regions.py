"""Only painted activity text may hover, show tooltips, or toggle details."""
import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QHelpEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolTip

from codepulse import desktop_theme as theme
from codepulse.desktop_chat import ActivityDisclosure, RowTitle, ToolRecord
from codepulse.desktop_tooltip import anchor_rect
from codepulse.agent import Phase, ToolEvent
from codepulse.tool import Result


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.mark.parametrize('kind', ['tool', 'thought'])
@pytest.mark.parametrize('width', [360, 900])
def test_blank_activity_space_never_hovers_opens_or_shows_tooltip(qapp, monkeypatch, kind, width):
    row = RowTitle() if kind == 'tool' else ActivityDisclosure()
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.setCheckable(True)
    if kind == 'tool':
        row.set_row('读取', 'README.md')
    else:
        row.setText('深度思考')
    row.resize(width, 28)
    row.show()
    shown, hidden = [], []
    monkeypatch.setattr(QToolTip, 'showText', lambda *args: shown.append(args))
    monkeypatch.setattr(QToolTip, 'hideText', lambda: hidden.append(True))
    previous_theme = theme.current()
    try:
        for mode in (theme.LIGHT, theme.DARK):
            theme.set_theme(mode)
            theme.refresh_widgets(row)
            qapp.processEvents()
            # Install a custom tip after responsive labels have decided
            # whether their own text needs an elision preview.
            row.setToolTip('完整路径或思考详情')
            content = row.interactive_rect()
            blank = QPoint(width-10, 14)
            assert not content.contains(blank)
            assert anchor_rect(row).width() == content.width() < width
            QApplication.sendEvent(row, QMouseEvent(QEvent.Type.MouseMove, blank,
                row.mapToGlobal(blank), Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier))
            assert not row._content_hover
            assert row.cursor().shape() == Qt.CursorShape.ArrowCursor
            shown.clear()
            QApplication.sendEvent(row, QHelpEvent(QEvent.Type.ToolTip, blank, row.mapToGlobal(blank)))
            assert not shown and hidden
            QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=blank)
            assert not row.isChecked()
            inside = content.center()
            QApplication.sendEvent(row, QHelpEvent(QEvent.Type.ToolTip, inside, row.mapToGlobal(inside)))
            assert shown[-1][3] == content
            QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=inside)
            assert row.isChecked()
            row.setChecked(False)
    finally:
        row.close()
        theme.set_theme(previous_theme)


@pytest.mark.parametrize('name, arguments', [
    ('read', {'path': 'C:/project/README.md'}),
    ('run', {'command': 'dir /b C:/project'}),
    ('find', {'pattern': 'C:/project/*'}),
])
def test_real_tool_rows_retain_noninteractive_trailing_space(qapp, name, arguments):
    record = ToolRecord(ToolEvent('hit-check', name, arguments, Phase.END, Result('done', False)))
    record.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    record.resize(1000, 80)
    record.show()
    qapp.processEvents()
    row = record.toggle
    blank = QPoint(row.width()-8, row.height()//2)
    assert row.width() > 600 and not row.hitButton(blank)
    QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=blank)
    assert not row.isChecked() and record.details.isHidden()
    record.close()


@pytest.mark.parametrize('kind', ['tool', 'thought', 'summary'])
def test_disclosure_arrows_follow_hover_and_open_state(qapp, monkeypatch, kind):
    from codepulse import desktop_ui as ui
    from codepulse.desktop_chat import ProcessSummary

    record = None
    if kind == 'tool':
        record = ToolRecord(ToolEvent('arrow', 'run', {'command': 'python --version'}, Phase.END, Result('done', False)))
        row = record.toggle
        record.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        record.resize(700, 80)
        record.show()
    else:
        row = ActivityDisclosure() if kind == 'thought' else ProcessSummary()
        row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        row.setText('思考过程' if kind == 'thought' else '已完成')
        row.resize(400, 28)
        if kind == 'summary':
            row.has_details = True
            row.setCheckable(True)
            row.toggled.connect(lambda checked: setattr(row, 'expanded', checked))
        row.show()
    qapp.processEvents()
    drawn = []
    centers = []
    original = ui.draw_chevron

    def capture(*args, **kwargs):
        drawn.append(kwargs.get('direction'))
        centers.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(ui, 'draw_chevron', capture)

    def paint():
        drawn.clear()
        centers.clear()
        row.grab()
        return list(drawn)

    try:
        row.clearFocus()
        QApplication.sendEvent(row, QEvent(QEvent.Type.Leave))
        assert paint() == []
        point = QPoint(12, row.height() // 2)
        QTest.mouseMove(row, point)
        qapp.processEvents()
        # Offscreen platforms may not generate native enter events.
        from PySide6.QtGui import QEnterEvent
        from PySide6.QtCore import QPointF
        QApplication.sendEvent(row, QEnterEvent(QPointF(point), QPointF(point), QPointF(row.mapToGlobal(point))))
        assert paint() == ['right']
        if kind == 'thought':
            assert row._text_left() == 0
            text_end = row.fontMetrics().horizontalAdvance(row._display_text())
            assert text_end < centers[0].x() < text_end + 16
            arrow = centers[0].toPoint()
            assert row.hitButton(arrow)
            assert not row.hitButton(QPoint(row.width()-5, arrow.y()))
            point = arrow
        QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=point)
        assert row.isChecked()
        # Expanding a standalone record changes its minimum height and can
        # move the header under offscreen window managers; hover it again.
        QApplication.sendEvent(row, QEnterEvent(QPointF(point), QPointF(point), QPointF(row.mapToGlobal(point))))
        assert paint() == ['down']
        if kind == 'thought':
            assert centers[0].toPoint() == point
        QApplication.sendEvent(row, QEvent(QEvent.Type.Leave))
        assert paint() == []  # Mouse focus must not leave a permanent arrow.
        if record is not None:
            assert not record.details.isHidden()
    finally:
        (record or row).close()


def test_successful_edit_counts_remain_visible_when_collapsed(qapp):
    arguments = {'path': 'file.py', 'old_string': 'before', 'new_string': 'after\nmore'}
    record = ToolRecord(ToolEvent('edit-count', 'edit', arguments, Phase.END, Result('done', False)))
    assert not record.toggle.isChecked()
    assert record.details.isHidden()
    assert not record.stats.isHidden()
    assert '+2' in record.stats.text() and '-1' in record.stats.text()
    assert '<span' not in record.stats.text()
    record.update_event(ToolEvent('edit-count', 'edit', arguments, Phase.END, Result('failed', True)))
    assert record.stats.isHidden()
    record.close()


@pytest.mark.parametrize('width', [360, 1100])
def test_edit_counts_follow_filename_instead_of_window_edge(qapp, width):
    arguments = {'path': 'notes.md', 'content': 'one\ntwo'}
    record = ToolRecord(ToolEvent('inline-count', 'write', arguments, Phase.END, Result('done', False)))
    record.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    record.resize(width, 80)
    record.show()
    qapp.processEvents()
    try:
        title, stats = record.toggle, record.stats
        assert not stats.isHidden()
        tail = title.mapTo(record, QPoint(round(title._text_layout()[-1]), 0)).x()
        stats_left = stats.mapTo(record, QPoint()).x()
        assert 8 <= stats_left - tail <= title.CHEVRON_ROOM + 10
        assert stats_left + stats.width() < width - 30
        assert not title.isChecked()
        # Long paths still give the count room and elide inside the title.
        record.update_event(ToolEvent('inline-count', 'write', dict(arguments, path='C:/project/' * 30 + 'notes.md'),
                                      Phase.END, Result('done', False)))
        qapp.processEvents()
        assert title._text_layout()[3].endswith('…')
        assert stats.geometry().right() < width
    finally:
        record.close()
