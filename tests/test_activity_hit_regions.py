"""Only painted activity text may hover, show tooltips, or toggle details."""
import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QHelpEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolTip

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat.desktop_chat import ActivityDisclosure, RowTitle, ToolRecord
from codepulse.desktop.theme.desktop_tooltip import anchor_rect
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.tool import Result


def test_completed_activity_disclosure_stays_in_sync_after_finish(qapp):
    from codepulse.desktop.chat.desktop_chat import ActivityPanel
    panel = ActivityPanel()
    panel._render_tool_event(ToolEvent('read', 'read', {'path': 'note.txt'}, ToolPhase.END, Result('contents')))
    panel.activities_toggle.setChecked(True)
    assert not panel.process_content.isHidden()
    panel.finish(elapsed_seconds=2)
    assert panel.process_content.isHidden()
    assert not panel.activities_toggle.isChecked()
    assert panel.activities_toggle.isHidden()
    panel.summary_toggle.click()
    assert panel.activities_toggle.isChecked()
    assert not panel.process_content.isHidden()
    panel.finish(elapsed_seconds=2)
    assert panel.activities_toggle.isChecked() and not panel.process_content.isHidden()
    panel.close()
    panel.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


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
    record = ToolRecord(ToolEvent('hit-check', name, arguments, ToolPhase.END, Result('done', False)))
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


@pytest.mark.parametrize('kind', ['tool', 'edit', 'read', 'thought', 'summary'])
def test_disclosure_arrows_follow_hover_and_open_state(qapp, monkeypatch, kind):
    from codepulse.desktop.theme import desktop_ui as ui
    from codepulse.desktop.chat.desktop_chat import ProcessSummary

    record = None
    if kind in {'tool', 'edit', 'read'}:
        name, arguments = {
            'tool': ('run', {'command': 'python --version'}),
            'edit': ('edit', {'path': 'example.py', 'old_string': 'old', 'new_string': 'new'}),
            'read': ('read', {'path': 'example.py'}),
        }[kind]
        record = ToolRecord(ToolEvent('arrow', name, arguments, ToolPhase.END, Result('done', False)))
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
        assert paint() == (['down'] if kind == 'summary' else [])
        if record is not None:
            assert not record.details.isHidden()
    finally:
        (record or row).close()


def test_successful_edit_counts_remain_visible_when_collapsed(qapp):
    arguments = {'path': 'file.py', 'old_string': 'before', 'new_string': 'after\nmore'}
    record = ToolRecord(ToolEvent('edit-count', 'edit', arguments, ToolPhase.END, Result('done', False)))
    assert not record.toggle.isChecked()
    assert record.details.isHidden()
    assert not record.stats.isHidden()
    assert '+2' in record.stats.text() and '-1' in record.stats.text()
    assert '<span' not in record.stats.text()
    record.update_event(ToolEvent('edit-count', 'edit', arguments, ToolPhase.END, Result('failed', True)))
    assert record.stats.isHidden()
    record.close()


@pytest.mark.parametrize('width', [360, 1100])
def test_edit_counts_follow_filename_instead_of_window_edge(qapp, width):
    arguments = {'path': 'notes.md', 'content': 'one\ntwo'}
    record = ToolRecord(ToolEvent('inline-count', 'write', arguments, ToolPhase.END, Result('done', False)))
    record.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    record.resize(width, 80)
    record.show()
    qapp.processEvents()
    try:
        title, stats = record.toggle, record.stats
        assert not stats.isHidden()
        tail = title.mapTo(record, QPoint(round(title._text_layout()[-1]), 0)).x()
        stats_left = stats.mapTo(record, QPoint()).x()
        assert stats_left - tail == 6
        assert stats_left + stats.width() < width - 30
        assert not title.isChecked()
        # Long filenames still give the count room and elide inside the title.
        record.update_event(ToolEvent('inline-count', 'write', dict(arguments, path='C:/project/' + 'notes' * 80 + '.md'),
                                      ToolPhase.END, Result('done', False)))
        qapp.processEvents()
        assert title._text_layout()[3].endswith('…')
        assert stats.geometry().right() < width
    finally:
        record.close()


def test_edited_filename_opens_in_workspace_and_arrow_follows_counts(qapp, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QWidget
    from codepulse.desktop.theme import desktop_ui as ui

    path = tmp_path / 'src' / 'example.py'
    path.parent.mkdir()
    path.write_text('after\nmore', encoding='utf-8')
    opened = []
    host = QWidget()
    host.file_workspace = SimpleNamespace(host=SimpleNamespace(project=tmp_path), open_file=opened.append)
    args = {'path': 'src/example.py', 'old_string': 'before', 'new_string': 'after\nmore'}
    record = ToolRecord(ToolEvent('link', 'edit', args, ToolPhase.END, Result('done', False)), host)
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.resize(800, 160)
    record.resize(760, 80)
    host.show()
    qapp.processEvents()
    title = record.toggle
    arrows = []
    original = ui.draw_chevron

    def capture(painter, center, **kwargs):
        arrows.append((center, kwargs['direction']))
        return original(painter, center, **kwargs)

    monkeypatch.setattr(ui, 'draw_chevron', capture)
    try:
        assert title.verb == '已编辑' and title.arguments == 'example.py'
        assert title.file_path == 'src/example.py'
        assert title.toolTip() == 'src/example.py'
        QTest.mouseClick(title, Qt.MouseButton.LeftButton, pos=title.file_rect().center())
        assert opened == [path]
        assert not title.isChecked() and record.details.isHidden()
        title._content_hover = True
        title.grab()
        center, direction = arrows[-1]
        assert direction == 'right'
        assert record.stats.geometry().right() < center.x() < record.stats.geometry().right() + 16
        QTest.mouseClick(title, Qt.MouseButton.LeftButton, pos=center.toPoint())
        assert title.isChecked() and not record.details.isHidden()
        title._content_hover = True
        title.grab()
        assert arrows[-1][1] == 'down'
        assert opened == [path]
        # The expanded card owns the counts; its disclosure still collapses it.
        assert record.stats.isHidden()
        QTest.mouseClick(title, Qt.MouseButton.LeftButton, pos=arrows[-1][0].toPoint())
        assert not title.isChecked()
    finally:
        host.close()


def test_large_restored_edit_keeps_counts_before_expanding(qapp):
    args = {'path': 'large.py', 'content': 'line\n' * 8000}
    record = ToolRecord(ToolEvent('large-edit', 'write', args, ToolPhase.END, Result('done', False)))
    try:
        assert record.toggle.verb == '已编辑'
        assert record.stats.text() == '+8000' and not record.stats.isHidden()
        assert record.details.isHidden() and record._deferred_content is not None
    finally:
        record.close()


@pytest.mark.parametrize('mode', ['dark', 'light'])
def test_activity_row_pill_is_solid_without_border(qapp, mode):
    """悬停底框使用纯实色抬起面，不画外边框线，且在深色页底上仍清晰可辨。"""
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QImage, QPainter
    from codepulse.desktop.chat.desktop_activity_items import paint_activity_row_pill

    original = theme.current()
    theme.set_theme(mode)
    try:
        image = QImage(200, 40, QImage.Format.Format_RGB32)
        image.fill(QColor(theme.token('page')))
        painter = QPainter(image)
        paint_activity_row_pill(painter, QRectF(4, 4, 160, 30))
        painter.end()
        expected_fill = QColor(theme.token('composer_hover'))
        assert QColor(image.pixel(60, 20)) == expected_fill
        # 上下边缘同为实色底，不再出现 border_strong 描边线。
        assert QColor(image.pixel(60, 4)) == expected_fill
        assert QColor(image.pixel(60, 33)) == expected_fill
        assert QColor(image.pixel(60, 1)) == QColor(theme.token('page'))
        # 深色档旧版（hover 叠 alpha 140）在 #08090c 上只到 RGB(19,20,26)，与页底差 11；
        # 实色面本身必须与页底拉开距离，否则「底框几乎看不见」会回归。
        fill = QColor(image.pixel(60, 20))
        page = QColor(theme.token('page'))
        if mode == 'dark':
            assert abs(fill.red() - page.red()) >= 18
    finally:
        theme.set_theme(original)


def test_row_title_hover_pill_has_left_padding_without_shifting_text_alignment(qapp):
    """悬停底框左侧必须有充足内边距，同时保持工具行文字左边界与图标间距总和为 26px。"""
    from PySide6.QtGui import QColor

    original = theme.current()
    theme.set_theme(theme.DARK)
    record = ToolRecord(ToolEvent('pad-check', 'read', {'path': 'cyber-sky-striker.html', 'offset': 2388, 'limit': 92},
                                  ToolPhase.END, Result('done', False)))
    record.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    record.resize(600, 40)
    record.show()
    qapp.processEvents()
    try:
        title = record.toggle
        # ToolGlyph(18) + spacing(2) + TEXT_LEFT(6) == 26
        assert title.mapTo(record, QPoint(title._text_left(), 0)).x() == 26
        assert title._text_left() >= 6
        title._content_hover = True
        image = title.grab().toImage()
        pill_bg = QColor(theme.token('composer_hover'))
        # 左侧内边距区域（x=1..4 居中高度）均为纯悬停底色，文字不紧贴左圆角边缘。
        mid_y = title.height() // 2
        for x in range(1, title._text_left() - 1):
            assert QColor(image.pixel(x, mid_y)) == pill_bg
    finally:
        record.close()
        theme.set_theme(original)
