"""长会话的开销必须跟"屏幕上有什么"走，而不是跟历史长度走。

四条实测成本都在这里钉住：纯色档的滚动底板、分页插入的重排范围、阅读锚点的
起点、以及分页与滚动手势的让路关系。
"""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QWidget

from codepulse.desktop.chat.desktop_chat import ChatTranscript
from test_message_content_layout import qapp, window, settle  # noqa: F401


def _fill(view, count, *, body='第 {index} 段正文。\n\n'):
    with view.restore_batch():
        for index in range(count):
            view.start_message('user' if index % 2 == 0 else 'assistant',
                               body.format(index=index) * 6)


def test_solid_theme_scrolls_over_a_cached_ground_matching_the_ancestor_paint(window, qapp):
    """纯色档也要走本地缓存底，且画出来与"透明视口重画祖先链"逐像素一致。"""
    view = window.transcript
    view.start_message('assistant', '固定的底板。\n\n' * 90)
    settle(qapp)
    view._update_edge_fade()
    viewport = view.viewport()
    assert view._local_backdrop
    assert viewport.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    origin = viewport.mapTo(window, QPoint())

    def region():
        image = window.grab().toImage()
        ratio = image.devicePixelRatio()
        return image.copy(round(origin.x() * ratio), round(origin.y() * ratio),
                          round(viewport.width() * ratio), round(viewport.height() * ratio))

    cached = region()
    view._local_backdrop = False
    viewport.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
    viewport.update()
    settle(qapp)
    ancestor = region()
    assert cached.size() == ancestor.size()
    # 抓图要真的拍到正文，否则下面的逐像素比较是空过。
    assert len({cached.pixel(x, y) for y in range(0, cached.height(), 13)
                for x in range(0, cached.width(), 17)}) > 1
    diff = 0
    for y in range(0, cached.height(), 7):
        for x in range(0, cached.width(), 11):
            left, right = cached.pixelColor(x, y), ancestor.pixelColor(x, y)
            diff = max(diff, abs(left.red() - right.red()),
                       abs(left.green() - right.green()), abs(left.blue() - right.blue()))
    assert diff <= 2, f'cached ground differs from the ancestor chain by {diff}/255'


def test_prepend_history_measures_only_the_page_it_inserted(window, qapp):
    view = window.transcript
    _fill(view, 12)
    settle(qapp)
    view._relayout_rows(changed=())  # settle the width baseline first
    before = list(view.messages)

    page = ChatTranscript(view.parentWidget())
    page.hide()
    page.setGeometry(view.geometry())
    page.apply_appearance(window._appearance_preferences)
    with page.restore_batch():
        page.start_message('user', '更早的问题')
        page.start_message('assistant', '更早的回答')
    incoming = list(page.messages)

    view.prepend_history(page)
    assert view.messages[:2] == incoming
    assert view.messages[2:] == before
    # (处理的行数, 是否全量) —— 已加载的 12 行不该再被 invalidate 一遍。
    assert view._last_reflow == (len(incoming), False)
    assert all(message._available_width == max(150, view.viewport().width()) for message in incoming)


def test_reading_anchor_starts_from_the_viewport_not_the_first_row(window, qapp):
    view = window.transcript
    _fill(view, 60)
    settle(qapp)
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    settle(qapp)
    view._reading_position = None

    touched = []
    originals = {}
    for row in view.messages:
        originals[row] = row.mapTo
        row.mapTo = (lambda row, call: lambda *args, **kwargs:
                     touched.append(row) or call(*args, **kwargs))(row, originals[row])
    try:
        anchor = view._reading_anchor()
    finally:
        for row in originals:
            del row.mapTo
    assert anchor is not None
    assert len(touched) <= 3, f'锚点扫了 {len(touched)} 行（共 {len(view.messages)} 行）'


def test_paging_waits_while_the_reader_is_scrolling(window, qapp):
    adapter = window.conversation_view
    view = window.transcript
    view.start_message('assistant', '正文。\n\n' * 20)
    settle(qapp)
    page = QWidget()
    job = {'target': view, 'conversation': window.conversation, 'page': page, 'start': 4}
    adapter._earlier_restore = job
    view.verticalScrollBar().setSliderDown(True)
    try:
        assert view.is_scrolling()
        adapter._advance_earlier_restore()
        assert adapter._earlier_restore is job, '滚动中分页不能开始造消息'
        assert adapter._earlier_timer.isActive()
    finally:
        view.verticalScrollBar().setSliderDown(False)
        adapter._earlier_timer.stop()
        adapter._earlier_restore = None
        page.deleteLater()


def test_streaming_frame_measures_the_changed_row_once(window, qapp):
    """一次流式帧只该结算一次行高；旧实现无条件跑第二遍。"""
    view = window.transcript
    _fill(view, 6)
    settle(qapp)
    # 钉住宽度基线：换宽本来就该跑两遍，这里要测的是"宽度没变"的那条路径。
    view._laid_out_width = max(150, view.viewport().width())
    row = view.messages[-1]
    calls = []
    original = row.updateGeometry
    row.updateGeometry = lambda: calls.append(1) or original()
    # 恢复批次里 `content.resize` 的同步 resizeEvent 是空转；这里照同样口径，
    # 只数这次结算本身对行的几何失效次数（旧实现无条件两遍 → 2）。
    view._restore_depth += 1
    try:
        view._relayout_rows(changed=[row])
    finally:
        view._restore_depth -= 1
        del row.updateGeometry
    assert len(calls) == 1



def test_viewport_freeze_tracks_scroll_window_incrementally(window, qapp, monkeypatch):
    """长会话滚动时，离屏行冻结只处理进出缓冲区的新增变化，不每帧全量扫描。"""
    view = window.transcript
    window._set_chat_mode(True)
    _fill(view, 40)
    settle(qapp)

    freeze_calls = []
    orig_freeze = view._freeze_live_row
    monkeypatch.setattr(view, "_freeze_live_row", lambda msg: freeze_calls.append(msg) or orig_freeze(msg))

    bar = view.verticalScrollBar()
    bar.setValue(0)
    settle(qapp)
    first_pass_calls = len(freeze_calls)
    assert first_pass_calls > 0
    assert getattr(view.messages[-2], "_live_frozen", False)
    assert not getattr(view.messages[0], "_live_frozen", False)

    # 同一视口窗口内微调滚动：不再重复遍历或冻结已冻结行
    freeze_calls.clear()
    bar.setValue(min(bar.maximum(), 10))
    qapp.processEvents()
    assert len(freeze_calls) == 0

    # 滚到底部再滚回顶部：顶部行与底部行对称解冻/冻结
    bar.setValue(bar.maximum())
    settle(qapp)
    assert not getattr(view.messages[-2], "_live_frozen", False)
    assert getattr(view.messages[0], "_live_frozen", False)
    bar.setValue(0)
    settle(qapp)
    assert not getattr(view.messages[0], "_live_frozen", False)
