"""Long tasks must not repeatedly lay out unchanged history on the UI thread."""
import time
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.tool import Result
from test_message_content_layout import qapp, window, settle, assert_body_fits  # noqa: F401


def populate(window, qapp, *, tools=12):
    view = window.transcript
    with view.restore_batch():
        for index in range(24):
            view.start_message('user' if index % 2 == 0 else 'assistant',
                               ('历史文字与布局检查。' * 35) + str(index))
    view.set_busy(True)
    current = view.start_message('assistant')
    view.start_activity(time.monotonic())
    for index in range(tools):
        current.stream.tool(ToolEvent(str(index), 'write', {'path': f'src/page{index}.html'},
                                      ToolPhase.END, Result('saved')))
    current.stream.text('当前任务的正文。\n\n')
    current.stream.flush()
    settle(qapp)
    return view, current


def test_streaming_only_invalidates_the_changed_row_and_preserves_reading_position(window, qapp, monkeypatch):
    view, current = populate(window, qapp)
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 3)
    anchor = view._reading_anchor()
    before = anchor[0].mapTo(view.viewport(), anchor[0].rect().topLeft()).y()
    old = view.messages[2]
    invalidate = Mock(wraps=old.column_layout.invalidate)
    monkeypatch.setattr(old.column_layout, 'invalidate', invalidate)
    text = '持续追加的项目说明。' * 50
    for _ in range(4):
        current.stream.text(text)
        current.stream.flush()
        qapp.processEvents()
    assert invalidate.call_count == 0
    rendered_tail = current.body.toPlainText()
    assert rendered_tail.replace('\n', '').count(text) == 4
    assert anchor[0].mapTo(view.viewport(), anchor[0].rect().topLeft()).y() == before
    assert not view.follow_bottom
    assert_body_fits(current)


def test_tool_burst_yields_to_other_controls_and_finishes_in_order(window, qapp, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QPushButton
    from codepulse.desktop.chat import desktop_stream

    _, current = populate(window, qapp, tools=0)
    stream = current.stream
    clock = SimpleNamespace(now=0.)
    monkeypatch.setattr(desktop_stream, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    original = stream._canonical_tool

    def costly(block, previous):
        original(block, previous)
        clock.now += .007

    monkeypatch.setattr(stream, '_canonical_tool', costly)
    for index in range(12):
        stream.tool(ToolEvent(f'burst-{index}', 'run', {'command': f'echo {index}'},
                              ToolPhase.END, Result(str(index))))
    stream.flush(animate=True)
    assert len(current.activity.records) == 1
    assert stream.pending() and stream.timer.isActive()
    observations = []
    button = QPushButton('Other action', window)
    button.clicked.connect(lambda: observations.append(len(current.activity.records)))
    QTimer.singleShot(0, button.click)
    qapp.processEvents()
    assert observations and observations[0] < 12
    # Explicit completion exposes every result despite the live frame budget.
    stream.flush()
    assert list(current.activity.records) == [f'burst-{i}' for i in range(12)]
    assert not stream.pending()


@pytest.mark.parametrize('delta', [55, 120])
def test_sidebar_move_reflows_history_at_the_final_reading_width_once(window, qapp, monkeypatch, delta):
    # 窗口收窄到阅读列不再触顶的区间，使 delta=55 与 120 都确实压缩阅读宽度，验证仅触发一次重排。
    window.resize(1000, 820)
    settle(qapp)
    view, current = populate(window, qapp)
    row = view.messages[2]
    widths = []
    original = row.set_width

    def reflow(width):
        widths.append(width)
        original(width)

    monkeypatch.setattr(row, 'set_width', reflow)
    window.navigation_resize._present(False, window.navigation_resize.DEFAULT_WIDTH + delta)
    window._layout_stage()
    settle(qapp)
    assert widths == [view.viewport().width()]
    for row in view.messages:
        assert row._available_width == view.viewport().width()
        assert_body_fits(row)
    assert current.body.toPlainText().strip() == '当前任务的正文。'


def test_stable_stage_geometry_and_height_only_resize_do_not_reflow_history(window, qapp, monkeypatch):
    view, _ = populate(window, qapp)
    layout_rows = Mock(wraps=view._relayout_rows)
    monkeypatch.setattr(view, '_relayout_rows', layout_rows)
    for _ in range(4):
        window._layout_stage()
    assert layout_rows.call_count == 0
    old = view.messages[2]
    invalidate = Mock(wraps=old.column_layout.invalidate)
    monkeypatch.setattr(old.column_layout, 'invalidate', invalidate)
    view.resize(view.width(), view.height() - 30)
    qapp.processEvents()
    assert invalidate.call_count == 0


def test_busy_progress_updates_local_widgets_without_invalidating_the_window(window, qapp, monkeypatch):
    view, current = populate(window, qapp)
    window.busy = True
    update = Mock(wraps=window.update)
    tick = Mock(wraps=current.activity.tick)
    monkeypatch.setattr(window, 'update', update)
    monkeypatch.setattr(current.activity, 'tick', tick)
    try:
        window._refresh_light()
        tick.assert_called_once()
        update.assert_not_called()
        assert current.activity.running and view.busy
    finally:
        window.busy = False


def test_tool_resize_keeps_state_and_only_refits_the_painted_title(window, qapp, monkeypatch):
    view, current = populate(window, qapp)
    record = next(iter(current.activity.records.values()))
    render = Mock(wraps=record._render_title)
    monkeypatch.setattr(record, '_render_title', render)
    original = record.toggle.text(), record.toggle.file_path, record.stats.text()
    window.navigation_resize._present(False, 365)
    window._layout_stage()
    settle(qapp)
    render.assert_not_called()
    assert (record.toggle.text(), record.toggle.file_path, record.stats.text()) == original
    assert record.toggle.file_rect().right() <= record.toggle.width()
    record.update_event(ToolEvent(record.tool_id, 'write', record.arguments, ToolPhase.END,
                                  Result('permission denied', is_error=True)))
    render.assert_called_once()
    assert record.failed and '失败' in record.toggle.text()


def test_scroll_fade_reuses_mask_until_edges_or_height_change(qapp, monkeypatch):
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop.chat.desktop_chat import ChatTranscript

    view = ChatTranscript()
    try:
        view.resize(700, 480)
        for index in range(30):
            row = QLabel(f'第 {index} 行内容', view.content)
            row.setFixedHeight(70)
            view.rows.addWidget(row)
        view.show()
        settle(qapp)
        view._scroll_timer.stop()
        bar = view.verticalScrollBar()
        bar.setValue(bar.maximum() // 3)
        view._update_edge_fade()
        mask = Mock(wraps=view.edge_fade.setOpacityMask)
        monkeypatch.setattr(view.edge_fade, 'setOpacityMask', mask)
        for fraction in (.4, .5, .6):
            bar.setValue(int(bar.maximum() * fraction))
            view._update_edge_fade()
        mask.assert_not_called()
        bar.setValue(bar.minimum())
        assert mask.call_count == 1
        assert view.edge_fade.opacityMask().gradient().stops()[0][1].alpha() == 255
        bar.setValue(bar.maximum())
        assert mask.call_count == 2
        assert view.edge_fade.opacityMask().gradient().stops()[-1][1].alpha() == 255
        view.resize(view.width(), view.height() - 25)
        qapp.processEvents()
        assert view._edge_fade_key[0] == view.viewport().height()
    finally:
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_solid_canvas_fades_match_mask_without_viewport_compositing(window, qapp):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QLabel

    view = window.transcript
    stripe = QLabel(view.content)
    stripe.setStyleSheet('background: #c44750')
    stripe.setFixedHeight(2400)
    view.rows.addWidget(stripe)
    settle(qapp)
    view._scroll_timer.stop()
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    qapp.processEvents()
    assert view.viewport().graphicsEffect() is None
    assert view._top_fade.isVisible() and view._bottom_fade.isVisible()
    position = view.viewport().mapTo(window, QPoint(0, 0))
    height = view.viewport().height()

    def samples():
        image = window.grab().toImage()
        ratio = image.devicePixelRatio()
        x = round((position.x() + view.viewport().width() / 2) * ratio)
        return [image.pixelColor(x, round((position.y() + y) * ratio))
                for y in (2, 12, 24, 40, height - 3, height - 13, height - 25, height - 41)]

    overlay = samples()
    # Compare with the previous alpha-mask rendering of the same content.
    # Solid themes mark viewport/content opaque; clear opaque flag only for the
    # opacity-mask reference capture so window.grab() composites over canvas.
    view._top_fade.hide()
    view._bottom_fade.hide()
    prev_vp_opaque = view.viewport().testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    prev_ct_opaque = view.content.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    view.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
    view.content.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
    view._apply_edge_fade_mask(height, True, True)
    qapp.processEvents()
    masked = samples()
    view.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, prev_vp_opaque)
    view.content.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, prev_ct_opaque)
    # Full-viewport QGraphicsOpacityEffect masks quantize their bottom stop
    # slightly differently across viewport heights and fractional DPI.
    for actual, expected in zip(overlay, masked):
        assert max(abs(a - b) for a, b in zip(actual.getRgb(), expected.getRgb())) <= 16
    view._solid_fade_key = None
    view._update_edge_fade()
    top_in_vp = (view._top_fade.mapTo(view.viewport(), QPoint()), view._top_fade.size())
    bar.setValue(bar.value() + 50)
    assert (view._top_fade.mapTo(view.viewport(), QPoint()), view._top_fade.size()) == top_in_vp
    assert view.viewport().graphicsEffect() is None
    bar.setValue(bar.minimum())
    assert not view._top_fade.isVisible() and view._bottom_fade.isVisible()
    bar.setValue(bar.maximum())
    assert view._top_fade.isVisible() and not view._bottom_fade.isVisible()


def test_background_switch_updates_fade_without_scrolling(window, qapp, tmp_path):
    from PySide6.QtGui import QColor, QPixmap
    from codepulse.desktop.theme.desktop_background_state import apply_saved_background

    view, _ = populate(window, qapp, tools=0)
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    assert view.viewport().graphicsEffect() is None
    picture = QPixmap(8, 8)
    picture.fill(QColor('white'))
    path = tmp_path / 'wallpaper.png'
    assert picture.save(str(path))
    window._settings.setValue('background_image', str(path))
    assert apply_saved_background(window)
    assert view.viewport().graphicsEffect() is None
    assert view._local_backdrop
    assert view._top_fade.isVisible() and view._bottom_fade.isVisible()
    window._settings.remove('background_image')
    assert apply_saved_background(window)
    assert view.viewport().graphicsEffect() is None
    assert view._top_fade.isVisible() and view._bottom_fade.isVisible()


@pytest.mark.parametrize('tools', [0, 12, 80])
def test_one_stream_commit_applies_geometry_and_footer_once_regardless_of_tool_count(
        window, qapp, monkeypatch, tools):
    _, current = populate(window, qapp, tools=tools)
    width = Mock(wraps=current._apply_width)
    footer = Mock(wraps=current._apply_footer)
    monkeypatch.setattr(current, '_apply_width', width)
    monkeypatch.setattr(current, '_apply_footer', footer)
    current.stream.thinking('下一步的思考内容。' * 20)
    current.stream.flush()
    width.assert_called_once_with(current._available_width)
    footer.assert_called_once()
    assert '下一步的思考内容。' in current.activity._reasoning
    assert not current._width_dirty and not current._footer_dirty
    assert current._defer_depth == 0
    settle(qapp)
    assert_body_fits(current)


@pytest.mark.parametrize('interrupted', [False, True])
def test_nested_render_batch_commits_final_state_and_recovers_after_a_producer_error(
        window, qapp, monkeypatch, interrupted):
    view, current = populate(window, qapp)
    available = view.viewport().width()
    width = Mock(wraps=current._apply_width)
    footer = Mock(wraps=current._apply_footer)
    monkeypatch.setattr(current, '_apply_width', width)
    monkeypatch.setattr(current, '_apply_footer', footer)
    with pytest.raises(RuntimeError, match='producer stopped') if interrupted else nullcontext():
        with current._render_batch():
            for offset in (-120, -60, 0):
                with current._render_batch():
                    current.set_width(available + offset)
                    current._refresh_footer()
                    current._render_text('批次内的新增正文。\n\n', live=True)
                width.assert_not_called()
                footer.assert_not_called()
            if interrupted:
                raise RuntimeError('producer stopped')
    width.assert_called_once_with(available)
    footer.assert_called_once()
    assert current._defer_depth == 0
    assert not current._width_dirty and not current._footer_dirty
    assert current.body.toPlainText().count('批次内的新增正文。') == 3
    current.set_width(available)
    assert width.call_count == 2
    settle(qapp)
    assert_body_fits(current)


def test_activity_summary_uses_one_current_projection_without_stale_tool_counts(window, qapp, monkeypatch):
    _, current = populate(window, qapp)
    activity = current.activity
    names = Mock(wraps=activity._history_tool_names)
    monkeypatch.setattr(activity, '_history_tool_names', names)
    for recovered, count in ((True, 11), (False, 12)):
        next(iter(activity.records.values()))._recovered_failure = recovered
        names.reset_mock()
        activity._refresh_summary()
        names.assert_called_once()
        assert f'{count}次操作' in activity.summary_toggle.accessibleDescription()
    activity._render_tool_event(ToolEvent('run-new', 'run', {'command': 'echo done'},
                                           ToolPhase.END, Result('done')))
    names.reset_mock()
    activity._refresh_summary()
    names.assert_called_once()
    assert '13次操作' in activity.summary_toggle.accessibleDescription()
    assert '运行了命令' in activity.activities_toggle.text()
    names.reset_mock()
    activity._refresh_activities()
    names.assert_called_once()
    assert '运行了命令' in activity.activities_toggle.text()


def test_live_footer_does_not_serialize_output_and_completion_enables_copy(window, qapp, monkeypatch):
    view, current = populate(window, qapp)
    copy = Mock(wraps=current.copy_text)
    monkeypatch.setattr(current, 'copy_text', copy)
    current.stream.text('完整保留的新增正文。' * 500)
    current.stream.flush()
    current._refresh_footer()
    copy.assert_not_called()
    assert not current.copy_button.isEnabled()
    view.set_busy(False)
    current.activity.finish()
    current._refresh_footer()
    copy.assert_not_called()
    assert current.copy_button.isEnabled()
    assert current.copy_text().count('完整保留的新增正文。') == 500


@pytest.mark.parametrize('appearance,width', [('light', 940), ('dark', 1800)])
def test_stream_batch_survives_theme_font_and_window_changes(window, qapp, appearance, width):
    view, current = populate(window, qapp)
    before = current.body.toPlainText()
    with current._render_batch():
        current._render_text('\n\n## 新内容\n\n```python\nprint("done")\n```\n\n', live=False)
        assert window._apply_settings(replace(window.preferences, theme=appearance, chat_font_size=18),
                                      changed_fields={'theme', 'chat_font_size'})
        window.resize(width, 900)
        window._layout_stage()
        current.set_width(view.viewport().width())
    settle(qapp)
    assert current.body.toPlainText().startswith(before)
    assert 'print("done")' in current.body.toPlainText()
    assert current.font_size == 18
    assert current._defer_depth == 0
    assert not current._width_dirty and not current._footer_dirty
    assert current._available_width == view.viewport().width()
    assert_body_fits(current)
