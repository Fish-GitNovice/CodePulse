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
    row.setToolTip('完整路径或思考详情')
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
    ('read_file', {'path': 'C:/project/README.md'}),
    ('bash', {'command': 'dir /b C:/project'}),
    ('glob', {'pattern': 'C:/project/*'}),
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
