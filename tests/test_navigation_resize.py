"""Pointer gestures on the left navigation edge, including hidden recovery."""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.desktop.shell.desktop_activity_rail import RAIL_WIDTH
from codepulse.desktop.shell.desktop_navigation_resize import NavigationResizeHandle


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_glass, 'load', lambda _: SimpleNamespace(
        providers=[SimpleNamespace(name='local', model='test-model')]))
    widget = desktop_glass.SilverDesktopApp(tmp_path)
    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    widget.resize(1420, 900)
    widget.show()
    qapp.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def press(window):
    handle = window.navigation_resize
    center = handle.rect().center()
    origin = handle.mapToGlobal(center)
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
    assert handle.dragging
    return origin


def pointer(window, origin, delta, *, release=False):
    handle = window.navigation_resize
    point = QPointF(origin) + QPointF(delta, 0)
    event = QMouseEvent(QEvent.Type.MouseButtonRelease if release else QEvent.Type.MouseMove,
                        QPointF(handle.mapFromGlobal(point.toPoint())), point,
                        Qt.MouseButton.LeftButton if release else Qt.MouseButton.NoButton,
                        Qt.MouseButton.NoButton if release else Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(handle, event)
    QApplication.processEvents()


def drag(window, delta):
    pointer(window, press(window), delta, release=True)


def set_width(window, width):
    window.navigation_resize.expanded_width = width
    window.navigation_sidebar.setFixedWidth(width)
    window._set_sidebar_visible(True)
    QApplication.processEvents()


def test_default_width_live_resize_maximum_and_layout_alignment(window, qapp):
    side = window.navigation_sidebar
    handle = window.navigation_resize
    assert side.width() == handle.DEFAULT_WIDTH == 258
    size = window.size()
    start = press(window)
    pointer(window, start, 70)
    QTest.qWait(25)
    qapp.processEvents()
    assert side.width() == 328
    assert window.right_column.x() == side.x() + side.width()
    pointer(window, start, 800)
    QTest.qWait(25)
    assert side.width() == handle.MAX_WIDTH == 400
    pointer(window, start, 800, release=True)
    assert side.width() == handle.expanded_width == 400
    assert window.size() == size
    assert window.right_column.x() == side.x() + side.width()
    # Toolbar toggles retain the chosen width, and the default is session local.
    window._toggle_sidebar()
    assert side.is_collapsed() and side.isVisible() and window.left_rail.isVisible() and handle.isVisible()
    assert side.width() == RAIL_WIDTH
    assert handle.x() == RAIL_WIDTH - 1
    window._toggle_sidebar()
    assert not side.is_collapsed() and side.width() == 400


@pytest.mark.parametrize('width', [350, 400])
def test_wide_panel_shrinks_to_default_before_starting_the_close_pull(window, width):
    set_width(window, width)
    origin = press(window)
    pointer(window, origin, -40)
    assert window.navigation_sidebar.isVisible()
    assert window.navigation_sidebar.width() == width - 40
    to_default = width - NavigationResizeHandle.DEFAULT_WIDTH
    pointer(window, origin, -to_default)
    assert window.navigation_sidebar.isVisible()
    assert window.navigation_sidebar.width() == NavigationResizeHandle.DEFAULT_WIDTH
    pointer(window, origin, -to_default, release=True)
    assert window.navigation_resize.expanded_width == NavigationResizeHandle.DEFAULT_WIDTH


def test_widening_can_reverse_to_default_during_the_same_drag(window):
    origin = press(window)
    for delta, width in ((70, 328), (142, 400), (70, 328), (0, 258)):
        pointer(window, origin, delta)
        assert window.navigation_sidebar.isVisible()
        assert window.navigation_sidebar.width() == width
    pointer(window, origin, 0, release=True)
    assert window.navigation_resize.expanded_width == 258


@pytest.mark.parametrize('width', [258, 400])
@pytest.mark.parametrize('past_half', [-.25, 0, .25])
def test_closing_requires_shrinking_to_default_then_strictly_more_than_half(window, width, past_half):
    set_width(window, width)
    minimum = NavigationResizeHandle.DEFAULT_WIDTH
    drag(window, -(width - minimum + minimum / 2 + past_half))
    assert window.navigation_sidebar.is_collapsed() == (past_half > 0)
    assert window._settings.value('navigation/collapsed', False, type=bool) == (past_half > 0)
    assert not window.navigation_resize.dragging
    assert window.navigation_sidebar.width() == (RAIL_WIDTH if past_half > 0 else minimum)
    assert window.navigation_resize.expanded_width == minimum


@pytest.mark.parametrize('width', [258, 400])
@pytest.mark.parametrize('past_half', [-.25, 0, .25])
def test_reopening_requires_more_than_half_and_restores_previous_width(window, width, past_half):
    set_width(window, width)
    window._toggle_sidebar()
    drag(window, width // 2 + past_half)
    assert window.navigation_sidebar.is_collapsed() == (past_half <= 0)
    assert window.navigation_resize.expanded_width == width
    assert window.navigation_sidebar.width() == (RAIL_WIDTH if past_half <= 0 else width)
    assert window._settings.value('navigation/collapsed', False, type=bool) == (past_half <= 0)


@pytest.mark.parametrize('closed', [False, True])
def test_reversing_before_release_preserves_visibility(window, closed):
    if closed:
        window._toggle_sidebar()
    origin = press(window)
    pointer(window, origin, 200 if closed else -200)
    QTest.qWait(25)
    # A preview never commits the visibility preference.
    assert window._settings.value('navigation/collapsed', False, type=bool) == closed
    window._layout_stage()
    pointer(window, origin, 20 if closed else -20, release=True)
    assert window.navigation_sidebar.is_collapsed() == closed
    assert window.navigation_sidebar.width() == (RAIL_WIDTH if closed else 258)


@pytest.mark.parametrize('closed', [False, True])
def test_escape_and_lost_mouse_grab_restore_the_start_state(window, closed):
    set_width(window, 350)
    if closed:
        window._toggle_sidebar()
    for escape in (True, False):
        origin = press(window)
        pointer(window, origin, 240 if closed else -240)
        QTest.qWait(25)
        if escape:
            QTest.keyClick(window.navigation_resize, Qt.Key.Key_Escape)
        else:
            QApplication.sendEvent(window.navigation_resize, QEvent(QEvent.Type.UngrabMouse))
        assert not window.navigation_resize.dragging
        assert window.navigation_sidebar.is_collapsed() == closed
        assert window.navigation_sidebar.width() == (RAIL_WIDTH if closed else 350)


def test_explicit_pull_open_makes_room_and_manual_collapse_stays_closed(window, qapp):
    set_width(window, 400)
    window._toggle_sidebar()
    window.resize(1000, 800)
    window.file_workspace.set_open(True)
    qapp.processEvents()
    assert window.navigation_sidebar.is_collapsed()
    drag(window, 210)
    qapp.processEvents()
    window._layout_stage()
    assert not window.navigation_sidebar.is_collapsed()
    assert window.file_workspace.isHidden()
    assert window.navigation_sidebar.width() == 400
    drag(window, -272)
    window.resize(1600, 900)
    qapp.processEvents()
    window._layout_stage()
    assert window.navigation_sidebar.is_collapsed()


def test_resizing_navigation_does_not_grow_a_small_window(window, qapp):
    window.resize(940, 740)
    qapp.processEvents()
    size = window.size()
    drag(window, 142)
    assert window.navigation_sidebar.width() == 400
    assert window.size() == size
    assert window.compose_group.geometry().right() <= window.stage.width()


@pytest.mark.parametrize('width', [258, 400])
@pytest.mark.parametrize('closed', [False, True])
def test_window_changes_do_not_toggle_or_resize_navigation(window, qapp, width, closed):
    set_width(window, width)
    if closed:
        window._toggle_sidebar()
    before = window._settings.value('navigation/collapsed', False, type=bool)
    for size, workspace_open in ((1000, True), (1600, True), (940, False), (1420, False)):
        window.resize(size, 800)
        window.file_workspace.set_open(workspace_open)
        QTest.qWait(30)
        qapp.processEvents()
        window._layout_stage()
        assert window.navigation_sidebar.is_collapsed() == closed
        assert window.navigation_sidebar.width() == (RAIL_WIDTH if closed else width)
        assert window.navigation_resize.expanded_width == width
        assert window._settings.value('navigation/collapsed', False, type=bool) == before


def test_failed_close_does_not_change_the_next_close_or_reopen_threshold(window):
    set_width(window, 400)
    drag(window, -142)
    for delta, closed in ((-128, False), (-129, False), (-130, True),
                          (128, True), (129, True), (130, False)):
        drag(window, delta)
        assert window.navigation_sidebar.is_collapsed() == closed
        assert window.navigation_sidebar.width() == (RAIL_WIDTH if closed else 258)
        assert window.navigation_resize.expanded_width == 258


@pytest.mark.parametrize('width', [350, 399])
def test_close_pull_begins_at_default_width_for_any_starting_width(window, width):
    set_width(window, width)
    origin = press(window)
    limit = width - 258
    for delta, closed in ((-limit - 129, False), (-limit - 129.25, True)):
        pointer(window, origin, delta)
        assert window.navigation_sidebar.is_collapsed() == closed
        assert window.navigation_sidebar.width() == (RAIL_WIDTH if closed else 258)
    pointer(window, origin, -limit - 129.25, release=True)
    for amount, closed in ((129, True), (129.25, False)):
        drag(window, amount)
        assert window.navigation_sidebar.is_collapsed() == closed
        assert window.navigation_sidebar.width() == (RAIL_WIDTH if closed else 258)
        assert window.navigation_resize.expanded_width == 258


@pytest.mark.parametrize('width', [258, 400])
@pytest.mark.parametrize('closed', [False, True])
@pytest.mark.parametrize('past_half', [-.25, 0, .25])
def test_held_pointer_keeps_panel_still_until_half_then_snaps(window, width, closed, past_half):
    set_width(window, width)
    if closed:
        window._toggle_sidebar()
    origin = press(window)
    minimum = NavigationResizeHandle.DEFAULT_WIDTH
    amount = (width / 2 if closed else width - minimum + minimum / 2) + past_half
    delta = amount if closed else -amount
    pointer(window, origin, delta)
    # The switch belongs to the mouse move, not a timer or the release event.
    expected_closed = (not closed) if past_half > 0 else closed
    assert window.navigation_sidebar.is_collapsed() == expected_closed
    expected_width = RAIL_WIDTH if expected_closed else (width if closed else minimum)
    assert window.navigation_sidebar.width() == expected_width
    QTest.qWait(25)
    assert window.navigation_sidebar.is_collapsed() == expected_closed
    assert window.navigation_sidebar.width() == expected_width
    assert window.navigation_resize.dragging
    pointer(window, origin, delta, release=True)
    assert window.navigation_sidebar.is_collapsed() == expected_closed
    assert window.navigation_sidebar.width() == expected_width


@pytest.mark.parametrize('closed', [False, True])
def test_held_drag_uses_a_fresh_half_width_threshold_when_reversing(window, closed):
    set_width(window, 258)
    if closed:
        window._toggle_sidebar()
    origin = press(window)
    direction = 1 if closed else -1
    pointer(window, origin, direction * 130)
    assert window.navigation_sidebar.is_collapsed() == (not closed)
    # Continue well beyond the boundary, like the right workspace's snap.
    farthest = 200 if closed else 500
    pointer(window, origin, direction * farthest)
    assert window.navigation_sidebar.is_collapsed() == (not closed)
    # Reverse relative to the farthest held pointer, rather than retracing
    # the whole trip or flipping back at the original snap point.
    pointer(window, origin, direction * (farthest - 128.75))
    assert window.navigation_sidebar.is_collapsed() == (not closed)
    pointer(window, origin, direction * (farthest - 129))
    assert window.navigation_sidebar.is_collapsed() == (not closed)
    pointer(window, origin, direction * (farthest - 129.25))
    assert window.navigation_sidebar.is_collapsed() == closed
    pointer(window, origin, direction * (farthest - 129.25), release=True)
    assert window.navigation_sidebar.is_collapsed() == closed
    assert window.navigation_sidebar.width() == (RAIL_WIDTH if closed else 258)


def test_reopened_panel_waits_for_pointer_to_rejoin_its_edge_before_resizing(window):
    set_width(window, 258)
    window._toggle_sidebar()
    origin = press(window)
    pointer(window, origin, 130)
    assert not window.navigation_sidebar.is_collapsed()
    assert window.navigation_sidebar.width() == 258
    pointer(window, origin, 180)
    assert window.navigation_sidebar.width() == 258
    pointer(window, origin, 200)
    assert window.navigation_sidebar.width() == 258
    # Once the pointer has caught up to the expanded edge (from RAIL_WIDTH - 1 = 49), widening resumes.
    pointer(window, origin, 240)
    assert window.navigation_sidebar.width() > 258
    pointer(window, origin, 240, release=True)


def test_reopened_wide_panel_resizes_normally_after_pointer_rejoins(window):
    set_width(window, 400)
    window._toggle_sidebar()
    origin = press(window)
    pointer(window, origin, 201)
    assert not window.navigation_sidebar.is_collapsed()
    # Before catching up, reversing does not close a wider-than-default panel.
    pointer(window, origin, 0)
    assert not window.navigation_sidebar.is_collapsed()
    assert window.navigation_sidebar.width() == 400
    edge = window.navigation_sidebar.mapToGlobal(QPoint(400, 0)).x()
    rejoin = edge + NavigationResizeHandle.HIT_WIDTH / 2 - 1 - origin.x()
    for delta, width in ((rejoin, 400), (rejoin - 40, 360), (rejoin - 142, 258),
                         (rejoin - 271, 258)):
        pointer(window, origin, delta)
        assert not window.navigation_sidebar.is_collapsed()
        assert window.navigation_sidebar.width() == width
    pointer(window, origin, rejoin - 271.25, release=True)
    assert window.navigation_sidebar.is_collapsed()
    assert window.navigation_resize.expanded_width == 258


@pytest.mark.parametrize('closed', [False, True])
def test_toolbar_toggle_during_preview_uses_the_original_state(window, closed):
    if closed:
        window._toggle_sidebar()
    pointer(window, press(window), 200 if closed else -200)
    QTest.qWait(25)
    window._toggle_sidebar()
    assert not window.navigation_resize.dragging
    assert window.navigation_sidebar.is_collapsed() == (not closed)
    assert window.navigation_sidebar.width() == (RAIL_WIDTH if not closed else 258)
