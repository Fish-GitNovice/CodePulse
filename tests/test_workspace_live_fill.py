"""分隔条快速拖动：预览区每帧都要铺满，不能留下透出桌面的空档。

Chromium 的画面由渲染进程合成，控件几何改了要等它自己再出一帧（真机几十到
上百毫秒）。60Hz 的指针每 16ms 就要一次新尺寸，逐帧真改宽必然踩满这个空窗：
面板已经变宽、页面还停在旧尺寸，多出来的那块只剩底色。拖动期间把画面冻成
一张位图、每帧只做一次绘制，这一块就永远有人画；贴图**不缩放**（拉伸会同时
变大变糊），几何停稳就把真渲染换回来。
"""
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from test_desktop_redesign import app, window, settle
from test_workspace_drag_frames import open_workspace
from codepulse.desktop.workspace import desktop_workspace_browser as browser_module
from codepulse.desktop.workspace.desktop_workspace_browser import ChromiumFreeze, LiveResizeFrame


def _sample_pixmap():
    pixmap = QPixmap(60, 40)
    pixmap.fill(QColor('#123456'))
    return pixmap


def test_freeze_replaces_the_chromium_surface_without_stretching_it(app, monkeypatch):
    owner = QWidget()
    owner.resize(300, 200)
    view = QWidget(owner)
    view.setGeometry(0, 0, 300, 200)
    owner.show()
    settle_view = QApplication.processEvents
    settle_view()
    assert view.isVisible()

    monkeypatch.setattr(browser_module, 'screen_snapshot', lambda widget: _sample_pixmap())
    freeze = ChromiumFreeze(owner, lambda: view)
    assert freeze.begin()
    # 视图**不藏**：藏了 Chromium 会停掉合成，放回来要等渲染进程恢复（页面
    # 不重排的根因）。替身只盖在上面。
    assert view.isVisible()
    frame = freeze.frame
    assert frame.isVisible() and frame.geometry() == owner.rect()

    # 面板变宽：替身跟着铺满，但画面按原尺寸贴在左上角，不许被拉长。
    owner.resize(460, 260)
    settle_view()
    assert frame.geometry() == owner.rect()
    image = frame.grab().toImage()
    ratio = image.devicePixelRatio()
    inside = image.pixelColor(int(30 * ratio), int(20 * ratio))
    assert inside == QColor('#123456')
    # 新长出来的右边是底色，不是"把图拉过去"。
    right = image.pixelColor(image.width() - int(8 * ratio), image.height() // 2)
    assert right != QColor('#123456')
    assert right.alpha() == 255

    freeze.end()
    assert frame.isHidden()
    owner.close()


def test_freeze_declines_when_the_screen_cannot_be_sampled(app, monkeypatch):
    """抓不到屏幕（离屏、最小化）时宁可不冻：返回 False，视图照旧可见。"""
    owner = QWidget()
    owner.resize(200, 120)
    view = QWidget(owner)
    view.setGeometry(0, 0, 200, 120)
    owner.show()
    QApplication.processEvents()

    monkeypatch.setattr(browser_module, 'screen_snapshot', lambda widget: None)
    freeze = ChromiumFreeze(owner, lambda: view)
    assert freeze.begin() is False
    assert not view.isHidden()
    assert freeze.frame is None
    owner.close()


def test_end_without_a_freeze_never_resurrects_a_hidden_view(app):
    """提示页（视图本来就藏着）拖动结束时不能被"还原"成弹出来。"""
    owner = QWidget()
    owner.resize(200, 120)
    view = QWidget(owner)
    view.setGeometry(0, 0, 200, 120)
    owner.show()
    view.hide()
    QApplication.processEvents()

    freeze = ChromiumFreeze(owner, lambda: view)
    freeze.end()
    assert view.isHidden()
    owner.close()


def test_freeze_hands_the_live_view_back_once_the_pointer_settles(app, monkeypatch):
    """指针一停就换回真渲染：别让一张停在起点的截图一直挂着。"""
    owner = QWidget()
    owner.resize(300, 200)
    view = QWidget(owner)
    view.setGeometry(0, 0, 300, 200)
    owner.show()
    QApplication.processEvents()

    monkeypatch.setattr(browser_module, 'screen_snapshot', lambda widget: _sample_pixmap())
    freeze = ChromiumFreeze(owner, lambda: view)
    assert freeze.begin()
    assert freeze.frame.isVisible()
    QTest.qWait(ChromiumFreeze.SETTLE_MS + 120)
    assert freeze.frame.isHidden()
    owner.close()


def test_a_long_drag_never_stays_frozen_past_the_cap(app, monkeypatch):
    """连续拖动（每帧都在改宽）也要在硬上限之后露出真渲染。"""
    owner = QWidget()
    owner.resize(300, 200)
    view = QWidget(owner)
    view.setGeometry(0, 0, 300, 200)
    owner.show()
    QApplication.processEvents()

    monkeypatch.setattr(browser_module, 'screen_snapshot', lambda widget: _sample_pixmap())
    # 停稳判断放到很远，只有硬上限能救场。
    monkeypatch.setattr(ChromiumFreeze, 'SETTLE_MS', 10000)
    monkeypatch.setattr(ChromiumFreeze, 'HAND_BACK_MS', 60)
    freeze = ChromiumFreeze(owner, lambda: view)
    assert freeze.begin()
    for step in range(4):
        owner.resize(300 + step * 20, 200)
        QApplication.processEvents()
        assert freeze.frame.isVisible()
    QTest.qWait(120)
    assert freeze.frame.isHidden()
    owner.close()


def test_live_frame_fills_its_whole_rect_even_without_a_picture(app):
    """替身自己是不透明的：没有位图时也铺底色，不许透出父窗口。"""
    frame = LiveResizeFrame(None)
    frame.resize(120, 80)
    image = frame.grab().toImage()
    # grab() 给的是设备像素（150% 缩放屏上 120×80 会变成 180×120）。
    assert (image.width(), image.height()) == (round(120 * image.devicePixelRatio()),
                                               round(80 * image.devicePixelRatio()))
    assert image.pixelColor(image.width() // 2, image.height() // 2).alpha() == 255
    assert image.pixelColor(image.width() - 3, image.height() - 3).alpha() == 255


def test_divider_drags_freeze_the_current_preview_page(window):
    splitter, workspace = open_workspace(window)

    class Stub(QWidget):
        began = 0
        ended = 0

        def begin_live_resize(self):
            self.began += 1
            return True

        def end_live_resize(self):
            self.ended += 1

    stub = Stub()
    workspace.pages.addWidget(stub)
    workspace.pages.setCurrentWidget(stub)
    splitter.begin_live_drag()
    # 只按一下、没真的改宽：不冻（避免每点一次分隔条页面闪一下）。
    assert stub.began == 0
    splitter.request_resize(splitter.sizes()[0] - 40)
    splitter.flush_resize()
    assert stub.began == 1
    # 后续帧不重复冻：每帧抓一次屏就白干了。
    splitter.request_resize(splitter.sizes()[0] - 40)
    splitter.flush_resize()
    assert stub.began == 1
    splitter.finish_live_drag()
    assert stub.ended == 1


def test_each_drag_frame_paints_before_the_commit_returns(window):
    """几何提交那一帧里就把像素画好，别留给事件队列末尾。

    窗口是半透明的：宽度已改、这块还没画的那一下，窗口合成拿到的是透明，
    透出来就是桌面（连桌面图标一起）。
    """
    splitter, workspace = open_workspace(window)
    painted = []

    class Counter(QWidget):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint:
                painted.append(watched)
            return False

    counter = Counter()
    workspace.body.installEventFilter(counter)
    splitter.begin_live_drag()
    before = len(painted)
    splitter.request_resize(splitter.sizes()[0] - 60)
    splitter.flush_resize()
    # 不 processEvents：提交那一帧里必须已经画过。
    assert len(painted) > before
    splitter.finish_live_drag()
    workspace.body.removeEventFilter(counter)


def test_fast_drag_leaves_no_unpainted_pixels_in_the_panel(window):
    splitter, workspace = open_workspace(window)
    workspace.explorer.hide()
    settle(window)
    splitter.begin_live_drag()
    for step in range(8):
        splitter.request_resize(max(420, workspace.width() - 120 - step * 45))
        splitter.flush_resize()
    image = workspace.body.grab().toImage()
    clear = 0
    for y in range(6, image.height() - 6, 9):
        for x in range(6, image.width() - 6, 9):
            if image.pixelColor(x, y).alpha() < 250:
                clear += 1
    splitter.finish_live_drag()
    assert clear == 0


def test_release_opaque_backdrop_strips_delegate_flag_on_reshow_and_resize(app):
    """委托控件可能在初始化后或重绘/显示前再次置回 WA_OpaquePaintEvent，守卫必须持续撤掉它。"""
    from codepulse.desktop.workspace.desktop_workspace_browser import release_opaque_backdrop

    host = QWidget()
    delegate = QWidget(host)
    release_opaque_backdrop(host)
    delegate.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
    QApplication.sendEvent(host, QEvent(QEvent.Type.Resize))
    assert not delegate.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    host.deleteLater()


def test_expand_transition_hooks_bracket_toggle_expanded(window):
    """展开与还原工作台时必须调用当前页的 expand 过渡冻结，防止重建期间漏出桌面。"""
    splitter, workspace = open_workspace(window)

    class ExpandStub(QWidget):
        events = []

        def begin_expand_transition(self):
            self.events.append(('begin', workspace.expanded))
            return True

        def finish_expand_transition(self):
            self.events.append(('finish', workspace.expanded))

    stub = ExpandStub()
    workspace.pages.addWidget(stub)
    workspace.pages.setCurrentWidget(stub)

    workspace.toggle_expanded()
    settle(window)
    assert stub.events == [('begin', False), ('finish', True)]

    workspace.toggle_expanded()
    settle(window)
    assert stub.events == [('begin', False), ('finish', True), ('begin', True), ('finish', False)]


def test_html_preview_defers_viewport_resizes_during_live_drag(app, monkeypatch):
    """分隔条快速拖拽期间 HtmlPreview 持住视口几何，松手后一次落位。

    拖动中**不**盖静态位图：网页里可能是 Three.js 画布或视频，冻帧会让画面停在
    起点。改为持住视图几何（每帧不重建 RHI 纹理），由 HtmlPreview 自己的不透底
    画布补上右侧多出来的一条，松手再一次 `_sync_view_geometry()`。
    """
    from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview

    monkeypatch.setattr(browser_module, 'screen_snapshot', lambda widget: _sample_pixmap())
    preview = HtmlPreview()
    preview.resize(300, 200)
    stub = QWidget(preview)
    preview.view = stub
    preview._sync_view_geometry()
    preview.show()
    QApplication.processEvents()

    assert stub.size() == preview.size()
    assert preview.begin_live_resize()
    assert preview.freeze.frame is None

    # Drag ticks widen the panel without rebuilding the embedded viewport each frame.
    for w in (360, 440, 520):
        preview.resize(w, 200)
        QApplication.processEvents()
        assert stub.width() == 300

    preview.end_live_resize()
    QApplication.processEvents()
    assert stub.width() == 520
    preview.close()
