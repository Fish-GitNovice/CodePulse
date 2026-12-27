"""右侧栏面板轮廓：只有朝会话列的那个角是圆的。

用户截过面板左上角的直角（截图反馈："这里弄成圆角的"）。那一角是面板唯一
自由的角——右边、下边贴着窗口，靠 `window_surface_path` 的裁剪收边；左上角
正对会话栏右上角那条 16px 曲线，必须有自己的圆角。这条用例把三种角都钉住：
左上角外侧不许有描边像素，上边中段和左边中段必须有线，其余两角仍是直角。
"""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_workspace import (WORKSPACE_CORNER_RADIUS, WORKSPACE_RESIZE_GRIP,
                                         WorkspaceEdge, workspace_outline_path)


def render_outline(width=400, height=200):
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(QColor('#000000'))
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(theme.border_pen('border_strong'))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(workspace_outline_path(painter, QRectF(0, 0, width, height)))
    return image


def lightness(image, x, y):
    return QColor(image.pixel(int(x), int(y))).lightness()


def test_free_corner_is_rounded():
    image = render_outline()
    # 圆角外侧：面板左上角那一格不该有线。直角时这里正是两支线的交点。
    assert lightness(image, 1, 1) < 40
    assert lightness(image, 3, 3) < 40


def test_straight_edges_keep_their_line():
    image = render_outline()
    # 上边中段、左边中段仍然是那条 1px 线。
    assert lightness(image, 200, 0) > 60
    assert lightness(image, 0, 100) > 60
    # 另外三个角保持直角：右上角、左下角的交点处有线。
    assert lightness(image, 399, 0) > 60
    assert lightness(image, 0, 199) > 60


def test_radius_stays_inside_the_header():
    # 圆角必须明显小于标题栏高度，否则曲线会切进标签页那一行。
    assert 0 < WORKSPACE_CORNER_RADIUS <= 24


def render_edge(height=120, hovered=False, dragging=False, background='#000000'):
    """把会话列/面板之间那条 1px 分隔线单独画到一张图上。"""
    QApplication.instance() or QApplication([])
    parent = QWidget()  # 留住引用：父控件被回收会连子控件一起删掉
    edge = WorkspaceEdge(parent)
    edge._hovered = hovered
    if dragging:
        edge._drag_x = 0
    # 真实场景里它是透明浮层（露出面板底色）；不关掉自动填背景，render 会先
    # 铺一层白底，采样全成 243。
    edge.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    edge.setAutoFillBackground(False)
    edge.resize(WORKSPACE_RESIZE_GRIP, height)
    image = QImage(WORKSPACE_RESIZE_GRIP, height, QImage.Format.Format_ARGB32)
    image.fill(QColor(background))
    edge.render(image)
    return image


def test_divider_line_starts_below_the_rounded_corner(monkeypatch):
    """圆角缺口里不能再有一条竖线戳到顶——用户报的"多了条线"就是它。"""
    monkeypatch.setattr(theme, "animation_enabled", lambda: True)
    image = render_edge(height=400)
    assert lightness(image, 0, 1) < 40
    assert lightness(image, 0, WORKSPACE_CORNER_RADIUS - 4) < 40
    # 弧线下方那条分界线照旧，不能顺手把整条扯掉。
    assert lightness(image, 0, WORKSPACE_CORNER_RADIUS + 6) > 60


def test_divider_line_reaches_the_top_in_static_themes(monkeypatch):
    """静态主题（面板是直角）保持原样：线从最顶上开始。"""
    monkeypatch.setattr(theme, "animation_enabled", lambda: False)
    image = render_edge(height=400)
    assert lightness(image, 0, 1) > 60


def test_idle_divider_is_a_solid_line(monkeypatch):
    """鼠标不在上面：一根到底的实线，两端**不**淡出，颜色对齐主画布边框 `canvas_border`。

    用户原话是"鼠标没放上去的时候要的是实线条"——上到下每个像素一样亮；
    深浅两档均与左侧主画布外框保持同色（深色 #20222a、浅色 #e5e5e5），避免分隔线过亮。
    """
    monkeypatch.setattr(theme, "animation_enabled", lambda: False)
    for dark, bg in ((False, '#000000'), (True, '#000000')):
        monkeypatch.setattr(theme, "_dark", dark)
        expected = theme.token_color("canvas_border")
        image = render_edge(height=1200, hovered=False, dragging=False, background=bg)
        middle = lightness(image, 0, 600)
        assert image.pixelColor(0, 600) == expected
        assert middle == expected.lightness()
        for y in (1, 60, 600, 1198):
            assert image.pixelColor(0, y) == expected
            assert lightness(image, 0, y) == middle


def test_hovered_divider_keeps_one_shade_end_to_end(monkeypatch):
    """悬停：整条线同亮度，两端不再渐隐。

    用户截图反馈"这条白线两端变细了"——其实是 1 物理像素的线在两端淡出，读起来
    就是线头收细。分隔线亮起来时也必须从上到下每个像素一样亮，只允许整体换亮度档。
    悬停色是半透明黑，所以铺白底量"变深"。
    """
    monkeypatch.setattr(theme, "animation_enabled", lambda: False)
    monkeypatch.setattr(theme, "_dark", False)
    white = dict(background='#ffffff')
    idle_middle = lightness(render_edge(height=1200, **white), 0, 600)
    image = render_edge(height=1200, hovered=True, **white)
    middle = lightness(image, 0, 600)
    assert idle_middle < 255
    assert middle < idle_middle  # 悬停中段比静息深
    for y in (1, 2, 60, 300, 900, 1140, 1198):
        assert lightness(image, 0, y) == middle


def test_dragging_divider_is_also_uniform(monkeypatch):
    """拖动时同理：只是更亮，两端不淡出。"""
    monkeypatch.setattr(theme, "animation_enabled", lambda: False)
    monkeypatch.setattr(theme, "_dark", False)
    white = dict(background='#ffffff')
    hover = render_edge(height=1200, hovered=True, **white)
    image = render_edge(height=1200, dragging=True, **white)
    middle = lightness(image, 0, 600)
    assert middle < lightness(hover, 0, 600)  # 拖动比悬停更亮（更不透明）
    assert lightness(image, 0, 1) == middle
    assert lightness(image, 0, 1198) == middle


def test_divider_hover_clears_after_crossing_native_handle_to_conversation():
    """鼠标从分隔条向左划过 QSplitter 原生句柄进入对话区后，悬停态必须归零。

    QSplitter 即使 handleWidth == 0 也会在交界处保留 4px 的 WorkspaceHandle，
    若 WorkspaceHandle 在非拖动时把 mouseMoveEvent 转发给 WorkspaceEdge，会用
    句柄局部坐标误把 divider._hovered 置为 True，且移入对话区后收不到 divider
    的 Leave 事件导致竖线一直残留。
    """
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QHoverEvent, QMouseEvent
    from codepulse.desktop.workspace.desktop_workspace_panes import WorkspaceSplitter

    app = QApplication.instance() or QApplication([])

    class _DummySettings:
        def value(self, key, default=0, type=None):
            return default

        def setValue(self, key, value):
            pass

    class _DummyHost(QWidget):
        def __init__(self):
            super().__init__()
            self._settings = _DummySettings()

        def _schedule_compose_relayout(self):
            pass

    host = _DummyHost()
    splitter = WorkspaceSplitter(host)
    host.workspace_splitter = splitter
    left = QWidget()
    right = QWidget()
    right.host = host
    right.expanded = False
    right.divider = WorkspaceEdge(right)
    splitter.addWidget(left)
    splitter.addWidget(right)
    splitter.resize(1200, 300)
    splitter.show()
    app.processEvents()
    try:
        right.divider.setGeometry(0, 0, WORKSPACE_RESIZE_GRIP, right.height())
        right.divider.raise_()
        handle = splitter.handle(1)
        assert not right.divider._hovered

        # 1. 鼠标先进入右侧 WorkspaceEdge，再向左移上 WorkspaceHandle，最后进入左侧对话区
        QApplication.sendEvent(right.divider, QEvent(QEvent.Type.Enter))
        assert right.divider._hovered

        QApplication.sendEvent(right.divider, QEvent(QEvent.Type.Leave))
        QApplication.sendEvent(handle, QEvent(QEvent.Type.Enter))
        move_on_handle = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(1, 100),
            QPointF(handle.mapToGlobal(handle.rect().center())),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(handle, move_on_handle)
        assert right.divider._hovered

        QApplication.sendEvent(handle, QEvent(QEvent.Type.Leave))
        QApplication.sendEvent(
            handle,
            QHoverEvent(QEvent.Type.HoverLeave, QPointF(-10, 100), QPointF(-10, 100), QPointF(1, 100)),
        )
        assert not right.divider._hovered

        # 2. 窗口失焦或句柄隐藏时同样清掉悬停态
        QApplication.sendEvent(handle, QEvent(QEvent.Type.Enter))
        assert right.divider._hovered
        QApplication.sendEvent(handle, QEvent(QEvent.Type.WindowDeactivate))
        assert not right.divider._hovered
    finally:
        splitter.close()
        splitter.deleteLater()
        host.close()
        host.deleteLater()


def test_divider_hover_clears_after_drag_release_on_handle_edge_overlap():
    """在 WorkspaceHandle 与 WorkspaceEdge 重叠的接缝处拖动并松手后，移开鼠标不得残留高亮线。

    接缝右侧 2px（seam+0..seam+1）同时落在 WorkspaceHandle 与 WorkspaceEdge 的
    几何矩形内，但 WorkspaceHandle 在 Z 序上方。松手时若按矩形相交把两个标志位
    都置为 True，鼠标移开时只有 WorkspaceHandle 会收到 Leave，被遮挡的
    WorkspaceEdge 的 `_edge_hovered` 会永久卡在 True。
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from codepulse.desktop.workspace.desktop_workspace_panes import WorkspaceSplitter

    app = QApplication.instance() or QApplication([])

    class _DummySettings:
        def value(self, key, default=0, type=None):
            return default

        def setValue(self, key, value):
            pass

    class _DummyHost(QWidget):
        def __init__(self):
            super().__init__()
            self._settings = _DummySettings()

        def _schedule_compose_relayout(self):
            pass

    host = _DummyHost()
    splitter = WorkspaceSplitter(host)
    splitter.setParent(host)
    host.workspace_splitter = splitter
    left = QWidget()
    right = QWidget()
    right.host = host
    right.expanded = False
    right.divider = WorkspaceEdge(right)
    splitter.addWidget(left)
    splitter.addWidget(right)
    host.resize(1200, 400)
    splitter.setGeometry(0, 0, 1200, 400)
    host.show()
    # Other offscreen windows may cover the synthetic cursor in a batched run.
    host.raise_()
    host.activateWindow()
    splitter.reflow()
    app.processEvents()
    try:
        right.divider.setGeometry(0, 0, WORKSPACE_RESIZE_GRIP, right.height())
        right.divider.raise_()
        win = host.windowHandle()
        assert win is not None

        def pt(dx_from_seam: int, y: int = 200) -> QPoint:
            return splitter.mapTo(host, QPoint(right.x() + dx_from_seam, y))

        # 场景 1：在重叠区 seam+0 按下、左拖、松手，再向左移入对话区
        QTest.mouseMove(win, pt(-40))
        app.processEvents()
        QTest.mouseMove(win, pt(0))
        app.processEvents()
        assert right.divider._handle_hovered and not right.divider._edge_hovered

        QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt(0))
        app.processEvents()
        drag_pos = pt(-20)
        QTest.mouseMove(win, drag_pos)
        app.processEvents()
        QTest.qWait(25)
        app.processEvents()
        QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, drag_pos)
        app.processEvents()
        assert right.divider._handle_hovered and not right.divider._edge_hovered

        QTest.mouseMove(win, pt(-50))
        app.processEvents()
        assert not right.divider._edge_hovered
        assert not right.divider._handle_hovered
        assert not right.divider._hovered

        # 场景 2：在重叠区 seam+0 拖动松手后，直接向右跳入右侧面板
        QTest.mouseMove(win, pt(0))
        app.processEvents()
        QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt(0))
        app.processEvents()
        drag_pos2 = pt(-16)
        QTest.mouseMove(win, drag_pos2)
        app.processEvents()
        QTest.qWait(25)
        app.processEvents()
        QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, drag_pos2)
        app.processEvents()
        assert right.divider._handle_hovered and not right.divider._edge_hovered

        QTest.mouseMove(win, pt(60))
        app.processEvents()
        assert not right.divider._edge_hovered
        assert not right.divider._handle_hovered
        assert not right.divider._hovered

        # 场景 3：在未被遮挡的 WorkspaceEdge（seam+4）拖动松手后移开同样清零
        QTest.mouseMove(win, pt(4))
        app.processEvents()
        assert right.divider._edge_hovered and not right.divider._handle_hovered
        QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt(4))
        app.processEvents()
        drag_pos3 = pt(-12)
        QTest.mouseMove(win, drag_pos3)
        app.processEvents()
        QTest.qWait(25)
        app.processEvents()
        QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, drag_pos3)
        app.processEvents()
        assert right.divider._edge_hovered and not right.divider._handle_hovered

        QTest.mouseMove(win, pt(-50))
        app.processEvents()
        assert not right.divider._hovered
    finally:
        splitter.close()
        splitter.deleteLater()
        host.close()
        host.deleteLater()
