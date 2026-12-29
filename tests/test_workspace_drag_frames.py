"""Workspace geometry stays centered, bounded and fully painted during resizing."""
from dataclasses import replace

from test_desktop_redesign import app, window, settle  # noqa: F401
import pytest

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QMouseEvent, QPainter, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTabBar, QWidget

from test_desktop_redesign import settle
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_theme as theme


def open_workspace(window):
    window.resize(1600, 960)
    window.file_workspace.set_open(True)
    settle(window)
    return window.workspace_splitter, window.file_workspace


def shrinkable_workspace(window):
    """打开面板并从默认的"对半分"再放宽 240px。

    这些用例验证的是**逐帧提交几何**本身，不是在 `WORKSPACE_MIN_WIDTH` 上
    试探（下限另有 test_panel_can_be_dragged_down_to_the_narrow_floor）。先
    放宽再缩，位移表保持原样。
    """
    splitter, workspace = open_workspace(window)
    splitter.moveSplitter(splitter.sizes()[0] - 240, 1)
    return splitter, workspace


def pointer_move(edge, point):
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(edge.mapFromGlobal(point)), QPointF(point),
                        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(edge, event)


def drag_frame(edge, point):
    """一次指针移动 + 等够一帧：合并窗口里的那次几何提交必须已经发生。"""
    pointer_move(edge, point)
    QTest.qWait(25)
    QApplication.processEvents()


def test_pointer_burst_commits_one_final_width_per_frame(window, monkeypatch):
    splitter, workspace = shrinkable_workspace(window)
    initial = splitter.sizes()[0]
    moves = []
    original = splitter.moveSplitter

    def moved(position, index):
        moves.append(position)
        original(position, index)

    monkeypatch.setattr(splitter, 'moveSplitter', moved)
    for offset in range(1, 97):
        splitter.request_resize(initial + offset)
    assert splitter.sizes()[0] == initial
    assert not moves
    QTest.qWait(60)
    assert moves == [initial + 96]
    assert splitter.sizes()[0] == initial + 96
    assert splitter.preferred_width == workspace.width()


def test_stationary_drag_does_not_delay_the_next_frame(window):
    splitter, _ = open_workspace(window)
    splitter.begin_live_drag()
    try:
        floor, _ = splitter.drag_range()
        splitter.request_resize(floor)
        splitter.flush_resize()
        last_move = splitter._last_flush_at
        splitter.request_resize(floor - 10)
        splitter.flush_resize()
        splitter.flush_resize()
        assert splitter._last_flush_at == last_move
    finally:
        splitter.finish_live_drag()


def test_drag_reuses_frame_timer_until_idle_and_stops_on_release(window):
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    timer = splitter._resize_timer
    try:
        splitter.request_resize(initial - 20)
        splitter._resize_tick()
        assert timer.isActive() and not timer.isSingleShot()
        assert timer.interval() == splitter._FRAME_MS
        assert splitter.sizes()[0] == initial - 20
        for offset in (40, 60, 80):
            splitter.request_resize(initial - offset)
        splitter._resize_tick()
        assert splitter.sizes()[0] == initial - 80
        assert timer.isActive()
        splitter._resize_tick()
        assert not timer.isActive()
        splitter.request_resize(initial - 100)
        assert timer.isActive()
    finally:
        QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    assert splitter.sizes()[0] == initial - 100
    assert not timer.isActive()


def test_drag_paints_only_visible_part_of_long_reply(window, monkeypatch):
    splitter, _ = open_workspace(window)
    window._set_chat_mode(True)
    window._start_message('assistant', '这段回复需要滚动才能读完。' * 210)
    settle(window)
    transcript = window.transcript
    body = transcript.messages[-1].body
    assert body.height() > transcript.viewport().height()
    assert body._cached_browser_pixmap() is not None
    heights = []
    paint = body._paint_layers_onto

    def record(painter, rect, **kwargs):
        heights.append(rect.height())
        return paint(painter, rect, **kwargs)

    monkeypatch.setattr(body, '_paint_layers_onto', record)
    splitter.begin_live_drag()
    try:
        splitter.request_resize(splitter.sizes()[0] - 80)
        splitter.flush_resize()
        assert heights and max(heights) <= transcript.viewport().height() + 2
        assert body._cached_browser_pixmap() is None
    finally:
        splitter.finish_live_drag()
    assert body._cached_browser_pixmap() is not None


@pytest.mark.parametrize('diff', [False, True])
def test_gutter_measures_visible_blocks_once_after_wrap_and_scroll(app, monkeypatch, diff):
    from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceCode

    editor = WorkspaceCode()
    try:
        editor.set_diff_bands(diff)
        editor.resize(370, 480)
        editor.setPlainText(('长行 ' * 42 + '\nshort\n') * 60)
        editor.show()
        app.processEvents()
        editor.verticalScrollBar().setValue(1)
        app.processEvents()
        height = editor.viewport().height()
        expected = []
        block = editor.firstVisibleBlock()
        while block.isValid():
            rect = editor.blockBoundingGeometry(block).translated(editor.contentOffset())
            if rect.top() > height:
                break
            expected.append((block.blockNumber(), rect.top(), rect.bottom()))
            block = block.next()
        assert len(expected) > 2 and expected[0][1] < 0
        calls = []
        measure = editor.blockBoundingRect

        def counted(block):
            calls.append(block.blockNumber())
            return measure(block)

        monkeypatch.setattr(editor, 'blockBoundingRect', counted)
        actual = [(b.blockNumber(), y, end) for b, y, end in editor.visible_block_spans(0, height)]
        assert actual == expected
        assert calls == [number for number, _, _ in expected]
    finally:
        editor.close()
        editor.deleteLater()


def test_snap_to_expanded_exits_preview_resize_mode(window, tmp_path):
    splitter, workspace = open_workspace(window)
    path = tmp_path / 'example.py'
    path.write_text('print(123)', encoding='utf-8')
    workspace.open_file(path)
    settle(window)
    splitter.begin_live_drag()
    try:
        splitter.request_resize(splitter.sizes()[0] - 80)
        splitter.flush_resize()
        assert workspace.text._live_resize
        workspace.toggle_expanded()
    finally:
        splitter.finish_live_drag()
    assert not workspace._live_resizing
    assert not workspace.text._live_resize


def test_every_drag_frame_resizes_the_panel_for_real(window, monkeypatch):
    """拖动期间面板**逐帧**真的改宽度，不是松手才落位。

    2026-11-16 那版把拖动改成"铺一张快照、松手才落位"，用户录屏否掉了：快照
    只平移像素，面板内容和会话文字都不跟随，看起来就是"拖动中界面没反应"。
    这里的断言是几何本身：每移动一段指针，分栏尺寸、面板宽度和面板内的标签栏
    位置都必须**当场**跟着走，松手只是把最后一个落点补上。
    """
    splitter, workspace = shrinkable_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    initial_edge = workspace.mapTo(window, QPoint(0, 0)).x()
    origin = edge.mapToGlobal(edge.rect().center())
    committed = []
    original = splitter.moveSplitter
    monkeypatch.setattr(splitter, 'moveSplitter',
                        lambda position, index: (committed.append(position),
                                                 original(position, index)))
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    for delta in (20, 60, 120, 80):
        drag_frame(edge, origin + QPoint(delta, 0))
        assert splitter.sizes()[0] == initial + delta
        # 面板本体（不是快照）当场就跟着走：宽度与左缘都对得上分栏尺寸。
        assert splitter.sizes()[1] == workspace.width()
        assert workspace.mapTo(window, QPoint(0, 0)).x() == initial_edge + delta
        assert edge.drag_target() == initial + delta
    # 松手：最后一个落点原样保留，不多跳一格。
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    assert splitter.sizes()[0] == initial + 80
    assert workspace.mapTo(window, QPoint(0, 0)).x() == initial_edge + 80
    assert edge.drag_target() is None
    # 每一段指针位移都真的动过面板（逐帧提交，而不是最后才动一次）。
    assert committed == [initial + 20, initial + 60, initial + 120, initial + 80]
    settle(window)
    assert window.transcript.geometry().right() == window.stage.width() - 1


def test_drag_rewraps_only_the_visible_rows_until_release(window):
    """拖动中只给看得见的行换行，松手那一次把离屏行一起收口。

    全量换行（40 条富文本）实测 20~30ms，一帧 16.7ms——逐帧全量做，指针就被
    拖着走不动。过渡态只保证视口内正确；松手后**每一行**都必须落在最终宽度上，
    且滚动范围能覆盖完整内容。
    """
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    origin = edge.mapToGlobal(edge.rect().center())
    transcript = window.transcript
    window._set_chat_mode(True)
    settle(window)
    with transcript.restore_batch():
        for index in range(24):
            window._start_message('assistant', f'第 {index} 条：' + ('随宽度换行的正文。' * 40))
    transcript.verticalScrollBar().setValue(0)
    settle(window)
    rows = list(transcript.messages)
    assert len(rows) > 6

    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    drag_frame(edge, origin + QPoint(-120, 0))
    assert splitter.sizes()[0] == initial - 120
    measured, reflow_all = transcript._last_reflow
    assert reflow_all is False
    assert 0 < measured < len(rows)
    visible_width = max(150, transcript.viewport().width())
    assert all(row._available_width == visible_width
               for row in transcript._visible_messages())

    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    final_width = max(150, transcript.viewport().width())
    assert [row._available_width for row in rows] == [final_width] * len(rows)
    assert transcript._laid_out_width == final_width
    # 收口后的滚动范围覆盖整份内容，内容不会因为过渡态被截短。
    assert transcript.verticalScrollBar().maximum() > 0
    assert transcript.content.height() >= transcript.rows.minimumSize().height()


def test_release_writes_the_dragged_width_once(window, monkeypatch):
    """宽度只在松手时落盘：拖动中每帧写 QSettings 没有意义，还会拖慢关键路径。"""
    splitter, workspace = shrinkable_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    origin = edge.mapToGlobal(edge.rect().center())
    writes = []
    original = splitter.remember_width
    monkeypatch.setattr(splitter, 'remember_width',
                        lambda width: (writes.append(int(width)), original(width))[1])
    stored = splitter.host._settings.value("workspace/width", 0)
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    for delta in (30, 70, 110):
        drag_frame(edge, origin + QPoint(delta, 0))
    assert splitter.sizes()[0] == initial + 110
    assert not writes
    assert splitter.host._settings.value("workspace/width", 0) == stored
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    assert writes == [splitter.sizes()[1]]
    assert splitter.host._settings.value("workspace/width", 0) == splitter.sizes()[1]
    assert splitter.preferred_width == splitter.sizes()[1]


@pytest.mark.parametrize('action', ['hide', 'expand', 'expand_restore', 'ungrab', 'window_resize'])
def test_pending_drag_cannot_move_a_closed_or_snapped_panel(window, action):
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    splitter.request_resize(splitter.sizes()[0] + 90)
    if action == 'hide':
        workspace.set_open(False)
    elif action in ('expand', 'expand_restore'):
        workspace.toggle_expanded()
        if action == 'expand_restore':
            workspace.toggle_expanded()
    elif action == 'window_resize':
        window.resize(window.width() + 100, window.height())
    else:
        QApplication.sendEvent(edge, QEvent(QEvent.Type.UngrabMouse))
    QApplication.processEvents()
    expected = splitter.sizes()
    QTest.qWait(60)
    assert splitter.sizes() == expected
    assert splitter._pending_position is None


def test_window_deactivation_commits_last_drag_and_releases_mouse(window):
    splitter, workspace = shrinkable_workspace(window)
    edge = workspace.divider
    initial = splitter.sizes()[0]
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    splitter.request_resize(initial + 60)
    QApplication.sendEvent(window, QEvent(QEvent.Type.WindowDeactivate))
    assert splitter.sizes()[0] == initial + 60
    assert splitter._pending_position is None
    assert QWidget.mouseGrabber() is not edge


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_maximized_workspace_paints_full_edges_and_restores_rounded_corners(window, mode):
    _, workspace = open_workspace(window)
    window.apply_theme(mode)
    window.showMaximized()
    settle(window)
    assert workspace.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    for delta in (20, -50, 100, -120):
        splitter = window.workspace_splitter
        splitter.moveSplitter(splitter.sizes()[0] + delta, 1)
        settle(window)
        image = QImage(workspace.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            workspace.render(painter, QPoint(), QRegion(), QWidget.RenderFlag(0))
        for x in (0, image.width() - 1):
            assert all(image.pixelColor(x, y).alpha() == 255 for y in range(image.height()))
    window.showNormal()
    settle(window)
    assert not workspace.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_browser_address_row_is_compact_in_normal_and_focused_states(window, mode):
    _, workspace = open_workspace(window)
    workspace.open_in_browser()
    window.apply_theme(mode)
    browser = workspace.browser_page
    bar = browser.findChild(QWidget, 'workspaceBrowserBar')
    settle(window)
    assert browser.url.height() == typography.ui_px(30)
    assert bar.height() <= max(browser.url.height(), browser.back_button.height()) + 12
    before = bar.height()
    browser.url.setFocus()
    browser.url.setText('https://example.com/a-long-path')
    browser.url.selectAll()
    settle(window)
    assert bar.height() == before
    # 文字选区走 `text_selection`（2026-11-16 拆出来的 token），不再用 `selected`。
    assert browser.url.palette().highlight().color() == theme.token_color('text_selection')


def center_y(widget, rect=None):
    area = widget.rect() if rect is None else rect
    return widget.mapToGlobal(area.topLeft()).y() + area.height() / 2


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('size', [13, 14, 16, 18])
def test_headers_and_toolbar_controls_share_vertical_centers_at_every_font_size(window, mode, size):
    _, workspace = open_workspace(window)
    window._set_chat_mode(True)
    workspace.open_in_browser()
    workspace.tabs.setTabText(0, 'DeepSeek 浏览器')
    workspace.new_tab()
    original = window.preferences
    try:
        window._preview_appearance(replace(original, theme=mode, ui_font_size=size),
                                   {'theme', 'ui_font_size'})
        settle(window)
        assert theme.current() == mode
        assert typography.ui_px(14) == size
        baseline = center_y(window.topbar)
        sidebar_header = window.findChild(QWidget, 'sidebarHeader')
        for header in (window.topbar, sidebar_header, workspace.header):
            assert header.height() == typography.ui_px(36)
            assert abs(center_y(header) - baseline) <= 1
        assert abs(center_y(window.chat_title) - baseline) <= 1
        for control in (workspace.open_button, workspace.expand_button, workspace.close_panel):
            assert abs(center_y(control) - baseline) <= 1
        for index in range(workspace.tabs.count()):
            rect = workspace.tabs.tabRect(index)
            assert abs(center_y(workspace.tabs, rect) - baseline) <= 1
            assert workspace.tabs.tabAt(rect.center()) == index
            close = workspace.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if close is not None:
                assert abs(center_y(close) - baseline) <= 1
        workspace.open_in_browser()
        settle(window)
        assert theme.current() == mode
        assert typography.ui_px(14) == size
        browser = workspace.browser_page
        bar = browser.findChild(QWidget, 'workspaceBrowserBar')
        for control in (browser.back_button, browser.forward_button, browser.url, browser.reload_button):
            assert control.isVisible()
            assert abs(center_y(control) - center_y(bar)) <= 1
        assert browser.url.height() >= browser.url.fontMetrics().height()
        # File preview has its own title row and must obey the same centering rule.
        path = window.project / 'header.txt'
        path.write_text('标题对齐检查', encoding='utf-8')
        workspace.open_file(path)
        settle(window)
        assert typography.ui_px(14) == size
        for control in (workspace.viewer_name, workspace.viewer_refresh_button, workspace.attach_button, workspace.save_button, workspace.more_button):
            if control.isVisible():
                assert abs(center_y(control) - center_y(workspace.viewer_bar)) <= 1
        assert workspace.viewer_name.height() >= workspace.viewer_name.fontMetrics().height()
    finally:
        window._appearance_controller.cancel(window)
        settle(window)


def test_drag_syncs_chat_layout_in_same_frame_without_window_remask(window, monkeypatch):
    """拖动提交那一帧里对话列与输入卡同步落位，且不触发整窗重新遮罩。"""
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    window._set_chat_mode(True)
    settle(window)
    for index in range(3):
        window._start_message('user', f'所以对深圳来说，密集管控核心就这两天。{index}')
        window._start_message('assistant', 'DeepSeek（深度求索）是一家中国 AI 公司。\n\n' + ('随宽度换行的正文。' * 12))
    settle(window)

    window_masks = []
    frame_masks = []
    orig_win_mask = window.window_resize.setMask
    orig_frame_mask = window.main_panel_frame.setMask
    monkeypatch.setattr(window.window_resize, 'setMask',
                        lambda region: (window_masks.append(region), orig_win_mask(region)))
    monkeypatch.setattr(window.main_panel_frame, 'setMask',
                        lambda region: (frame_masks.append(region), orig_frame_mask(region)))

    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    splitter.request_resize(splitter.sizes()[0] - 140)
    splitter.flush_resize()
    assert window.transcript.width() == window.stage.width()
    assert not window._compose_relayout.isActive()
    assert not window_masks
    assert not frame_masks
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    settle(window)


def test_drag_releases_offscreen_user_bubble_widths(window):
    """挤窄会话列时，离屏的用户长气泡不能把内容区撑出视口并裁掉右缘。"""
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    transcript = window.transcript
    window._set_chat_mode(True)
    settle(window)
    with transcript.restore_batch():
        for index in range(8):
            window._start_message('user', f'所以对深圳来说，最直接影响市民出行的密集管控是这一周左右。第 {index} 条')
            window._start_message('assistant', '回答正文：' + ('随宽度换行的正文。' * 30))
    settle(window)
    transcript.verticalScrollBar().setValue(transcript.verticalScrollBar().maximum())
    QApplication.processEvents()

    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    splitter.request_resize(splitter.sizes()[0] - 320)
    splitter.flush_resize()
    QApplication.processEvents()
    assert transcript.content.width() <= transcript.viewport().width()
    assert transcript.rows.minimumSize().width() <= transcript.viewport().width()

    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    final_width = max(150, transcript.viewport().width())
    assert [row._available_width for row in transcript.messages] == [final_width] * len(transcript.messages)


def test_document_preview_skips_redundant_frame_reflows_and_full_doc_bounds_during_drag(window, monkeypatch, tmp_path):
    """Markdown 预览拖动中不重复重设表格格式，也不调用会触发全篇重排的 frameBoundingRect。"""
    from PySide6.QtGui import QTextTable
    from codepulse.desktop.chat import desktop_markdown
    from test_desktop_workspace import wait_until

    md_path = tmp_path / 'report.md'
    fence = '```'
    md_path.write_text(
        '# Report\n\n'
        '| # | A | B | C |\n|---|---|---|---|\n| 1 | foo | bar | baz |\n\n'
        f'{fence}python\nx = 1\ny = 2\n{fence}\n',
        encoding='utf-8',
    )
    splitter, workspace = open_workspace(window)
    workspace.open_file(md_path)
    doc_preview = workspace.document_preview
    wait_until(lambda: workspace.pages.currentWidget() is doc_preview)
    QApplication.processEvents()

    frame_calls = []
    orig_refresh = desktop_markdown.refresh_markdown_frames
    monkeypatch.setattr(desktop_markdown, 'refresh_markdown_frames',
                        lambda *a, **kw: (frame_calls.append(1), orig_refresh(*a, **kw))[1])

    table_sets = []
    orig_set_format = QTextTable.setFormat
    monkeypatch.setattr(QTextTable, 'setFormat',
                        lambda self, fmt: (table_sets.append(1), orig_set_format(self, fmt))[1])

    # Unchanged width/style must not rewrite table formats.
    desktop_markdown.refresh_markdown_frames(doc_preview.document().rootFrame(), avail_width=500.0)
    assert not table_sets
    frame_calls.clear()

    # Dragging the divider puts DocumentPreview into live resize and avoids frameBoundingRect.
    layout = doc_preview.document().documentLayout()
    bounds_calls = []
    orig_fbr = layout.frameBoundingRect
    monkeypatch.setattr(layout, 'frameBoundingRect',
                        lambda f: (bounds_calls.append(f), orig_fbr(f))[1])

    edge = workspace.divider
    origin = edge.mapToGlobal(edge.rect().center())
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    drag_frame(edge, origin + QPoint(-80, 0))
    assert doc_preview._live_resize is True
    assert not frame_calls
    assert not bounds_calls

    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    assert doc_preview._live_resize is False
    assert frame_calls


def test_navigation_resize_engages_live_resize_for_transcript_and_workspace(window):
    """左侧栏拖动同样把对话区与右侧文档页切入 live_resize，松手后恢复。"""
    from test_desktop_workspace import wait_until

    _, workspace = open_workspace(window)
    doc_path = window.project / 'note.md'
    doc_path.write_text('# Title\n\nBody text.', encoding='utf-8')
    workspace.open_file(doc_path)
    wait_until(lambda: workspace.pages.currentWidget() is workspace.document_preview)
    QApplication.processEvents()

    handle = window.navigation_resize
    origin = handle.mapToGlobal(handle.rect().center())
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center())
    assert window.transcript._live_resize is True
    assert workspace.document_preview._live_resize is True

    pointer_move(handle, origin + QPoint(40, 0))
    QApplication.processEvents()
    assert window.navigation_sidebar.width() == handle.DEFAULT_WIDTH + 40

    QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center())
    assert window.transcript._live_resize is False
    assert workspace.document_preview._live_resize is False


def test_live_drag_keeps_unchanged_height_rows_and_footers_inside_viewport(window):
    """拖动帧里即使行高没变，内容区、用户气泡与页脚也不能停在旧宽度被视口右缘裁掉。"""
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    transcript = window.transcript
    window._set_chat_mode(True)
    settle(window)
    splitter.moveSplitter(800, 1)
    settle(window)

    window._start_message('user', '你好，帮我看一下这个面板')
    window._start_message('assistant', '收到！这条回复只有一行，高度在拖动中不会变化。')
    window._start_message('user', '所以对深圳来说，最直接影响市民出行的密集管控是这一周左右，我们来回拖一下右侧面板看看')
    window._start_message('assistant', '普通正文测试，用来验证来回拖动右侧面板时不会在视口右缘出现裁切。' * 4)
    settle(window)

    initial = splitter.sizes()[0]
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    for delta in (-100, -220, -340, -180, -40):
        splitter.request_resize(initial + delta)
        splitter.flush_resize()
        vp_w = transcript.viewport().width()
        assert transcript.content.width() <= vp_w
        for message in transcript._visible_messages():
            assert message.width() <= vp_w
            assert message.column.geometry().right() < vp_w
            if message.role == 'user':
                assert message.column.geometry().right() == message.width() - 1
                if not message.footer_slot.isHidden():
                    assert message.footer.geometry().right() < message.footer_slot.width()
                    if message.edit_button is not None:
                        assert message.edit_button.geometry().right() < message.footer.width()
            else:
                assert message.body.width() <= message.column.width()
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    settle(window)


def test_live_drag_unfreezes_rows_that_scroll_into_view_while_widening(window):
    """拖动变宽导致行高缩短、上方离屏行露进视口时，必须当帧解冻到当前宽度。"""
    splitter, workspace = open_workspace(window)
    edge = workspace.divider
    transcript = window.transcript
    window._set_chat_mode(True)
    settle(window)
    with transcript.restore_batch():
        for index in range(18):
            window._start_message('user', f'第 {index} 条短消息')
            window._start_message('assistant', f'第 {index} 条回复：' + ('随宽度换行的长文本。' * 22))
    settle(window)

    initial = splitter.sizes()[0]
    QTest.mousePress(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    # 先挤窄把上方行冻住，再拉宽让行高变矮、把原本离屏的上方行带进视口。
    splitter.request_resize(initial - 220)
    splitter.flush_resize()
    splitter.request_resize(initial + 260)
    splitter.flush_resize()
    vp_w = transcript.viewport().width()
    expected = max(150, vp_w)
    for message in transcript._visible_messages():
        assert not getattr(message, '_live_frozen', False)
        assert message._available_width == expected
        assert message.column.geometry().right() < vp_w
        if message.role == 'user':
            assert message.column.geometry().right() == message.width() - 1
    QTest.mouseRelease(edge, Qt.MouseButton.LeftButton, pos=edge.rect().center())
    settle(window)


