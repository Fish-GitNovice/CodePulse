"""「已查看 N 张图像」折叠条：触发时机、来源判定与展开/收起行为。

行为契约逆向自 WorkBuddy 5.11.3 的 toolImagePreview 方案（实现见
``desktop_image_strip`` 模块注释），回归口径：

- 图片查看类工具的 END 事件到达即出现（流式即时，不等回合结束）；
- 失败/取消的看图调用、非看图工具、START 阶段不进折叠条；
- 结果自带 ImageBlock 优先，否则回退参数路径（扩展名白名单）；
- 同一回合多个看图调用合并为一条折叠条，计数为来源总数；
- 流式中默认展开，``ActivityPanel.finish()`` 后自动收起；
  用户手动切换过则以用户为准；
- 同一工具事件的重复投递不重复计数。
"""
from __future__ import annotations

import base64
import time

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ChatTranscript
from codepulse.desktop.chat import desktop_image_strip
from codepulse.desktop.chat.desktop_image_strip import (
    ImagePreviewStrip, ImageThumb, ImageViewSource, view_tool_sources,
)
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.llm import ImageBlock
from codepulse.tool import Result


PNG_1PX = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def transcript(qapp):
    view = ChatTranscript()
    view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    view.resize(520, 420)
    view.start_message("assistant")
    view.start_activity(time.monotonic())
    view.show()
    qapp.processEvents()
    yield view
    view.close()
    view.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def image_result(name='book.jpeg', error=False):
    return Result(f'已读取图片 {name}', error, 'ok' if not error else 'invalid_image',
                  image=ImageBlock('image/png', base64.b64encode(PNG_1PX).decode('ascii'), name))


def wait_decoded(qapp, source, timeout=5.0):
    """路径来源的解码在工作线程里跑：泵事件直到画面就绪或超时。"""
    deadline = time.monotonic() + timeout
    while source.pixmap() is None and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)


def view_event(tool_id='view-1', name='read_image', phase=ToolPhase.END,
               path='book.jpeg', result=None, arguments=None):
    arguments = arguments if arguments is not None else {'path': path}
    return ToolEvent(tool_id, name, arguments, phase, result if result is not None else image_result())


# ── 来源判定（对应 collectObservedImageSources + resolveObservedImageSource）──


def test_non_view_tool_and_non_end_phase_are_ignored():
    assert view_tool_sources(ToolEvent('t', 'read', {'path': 'a.png'}, ToolPhase.END,
                                       Result('内容'))) == []
    assert view_tool_sources(view_event(phase=ToolPhase.REQUESTED)) == []
    assert view_tool_sources(view_event(phase=ToolPhase.START)) == []


def test_failed_view_does_not_count_as_viewed():
    event = view_event(result=image_result(error=True))
    assert view_tool_sources(event) == []
    assert view_tool_sources(ToolEvent('t', 'read_image', {'path': 'a.png'},
                                       ToolPhase.END, None)) == []


def test_embedded_image_block_wins_over_path():
    event = view_event()
    sources = view_tool_sources(event)
    assert len(sources) == 1
    assert sources[0].image is not None and sources[0].path is None
    assert sources[0].label == 'book.jpeg'


@pytest.mark.parametrize('name', ['read_image', 'read_document_image', 'review_ui', 'terminal_screenshot'])
def test_all_view_tools_collect(name):
    event = ToolEvent('t', name, {'path': 'shot.png'}, ToolPhase.END, Result('ok'))
    sources = view_tool_sources(event)
    assert len(sources) == 1 and sources[0].path.endswith('shot.png')


def test_path_fallback_rejects_non_image_suffix():
    event = ToolEvent('t', 'review_ui', {'path': 'notes.txt'}, ToolPhase.END, Result('ok'))
    assert view_tool_sources(event) == []


def test_remote_and_data_urls_are_not_treated_as_local_files():
    event = ToolEvent('t', 'review_ui', {'path': 'https://x/y.png'}, ToolPhase.END, Result('ok'))
    assert view_tool_sources(event) == []


def test_mcp_tool_collects_embedded_image_but_ignores_path_only_or_errors():
    with_img = ToolEvent('t1', 'mcp__vision__snap', {'path': 'ignored.png'}, ToolPhase.END,
                         image_result())
    sources = view_tool_sources(with_img)
    assert len(sources) == 1
    assert sources[0].image is not None
    assert sources[0].label == 'book.jpeg'

    text_only = ToolEvent('t2', 'mcp__fs__stat', {'path': 'shot.png'}, ToolPhase.END, Result('ok'))
    assert view_tool_sources(text_only) == []

    errored = ToolEvent('t3', 'mcp__vision__snap', {}, ToolPhase.END, image_result(error=True))
    assert view_tool_sources(errored) == []


def test_mcp_decoded_image_renders_non_null_pixmap_in_strip(transcript):
    import base64
    from io import BytesIO
    from PIL import Image
    from codepulse.mcp.client import _decode_mcp_image

    buf = BytesIO()
    Image.new('RGB', (16, 16), color=(20, 120, 220)).save(buf, format='PNG')
    block, _ = _decode_mcp_image(
        {'type': 'image', 'data': base64.b64encode(buf.getvalue()).decode('ascii'), 'mimeType': 'image/png'},
        'srv_snap',
    )
    assert block is not None
    activity = transcript.activity()
    activity._render_tool_event(
        ToolEvent('mcp-1', 'mcp__srv__snap', {}, ToolPhase.END, Result('ok', image=block))
    )
    strip = activity._image_strip
    assert strip is not None
    assert len(strip.sources) == 1
    assert strip.sources[0].pixmap() is not None


# ── 触发时机与合并（对应 transformToolImagePreviewUnits 的合并口径）──


def test_batched_images_use_one_disclosure_and_open_in_place(transcript, qapp):
    panel = transcript.activity()
    panel.begin_task('对照这两张图片')
    panel._render_tool_event(view_event(tool_id='a', path='a.png'))
    panel._render_tool_event(view_event(tool_id='b', path='b.png'))
    panel._render_tool_event(ToolEvent('r', 'read', {'path': 'info.txt'}, ToolPhase.END, Result('ok')))
    qapp.processEvents()
    images, files = panel.timeline.batches
    assert images.button.text() == '已查看 2 张图像'
    assert images.images.isHidden() and images.images.toggle.isHidden()
    images.button.click()
    assert images.images.isVisible() and images.images.grid.isVisible()
    assert len(images.images.sources) == 2 and files.records[0].isHidden()
    images.button.click()
    assert images.images.isHidden() and files.button.isVisible()


def test_strip_appears_on_tool_end_not_on_start(transcript):
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='view-1', phase=ToolPhase.START))
    assert activity._image_strip is None
    activity._render_tool_event(view_event(tool_id='view-1', phase=ToolPhase.END))
    strip = activity._image_strip
    assert strip is not None and strip.isVisible()
    assert strip.toggle.text() == '已查看 1 张图像'
    # 流式中默认展开（对应 WorkBuddy useState(!isFinished)）。
    assert strip._expanded and strip.grid.isVisible()


def test_streaming_views_merge_into_one_strip_with_total_count(transcript):
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='view-1'))
    activity._render_tool_event(view_event(tool_id='view-2', path='second.png'))
    strip = activity._image_strip
    assert strip.toggle.text() == '已查看 2 张图像'
    # 折叠条插在首个看图工具行的正后方。
    index = activity.tools.indexOf(activity._records['view-1'])
    assert activity.tools.itemAt(index + 1).widget() is strip


def test_duplicate_delivery_does_not_double_count(transcript):
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='view-1'))
    activity._render_tool_event(view_event(tool_id='view-1'))
    assert activity._image_strip.toggle.text() == '已查看 1 张图像'


def test_stream_pipeline_path_renders_strip(transcript, qapp):
    """与现有流式输出机制兼容：走 StreamAdapter → reducer → flush 的真实管线。

    对应线上路径 ActivityPanel.tool_event → StreamRenderer.tool（native_tools
    保存带 ImageBlock 的原生结果）→ _canonical_tool 合成 END 事件 → 折叠条。
    """
    from PySide6.QtTest import QTest
    activity = transcript.activity()
    activity.tool_event(view_event(tool_id='view-1'))  # START 阶段
    QTest.qWait(80)
    activity.tool_event(view_event(tool_id='view-1', phase=ToolPhase.END))  # END 到达
    QTest.qWait(120)
    strip = activity._image_strip
    assert strip is not None and strip.toggle.text() == '已查看 1 张图像'
    assert strip._expanded  # 流式中即时可见并默认展开


def test_failed_view_is_not_listed(transcript):
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='bad-1', result=image_result(error=True)))
    assert activity._image_strip is None


def test_inline_grid_caps_at_four_with_more_overlay(transcript, tmp_path):
    activity = transcript.activity()
    for index in range(6):
        path = tmp_path / f'p{index}.png'
        path.write_bytes(PNG_1PX)
        activity._render_tool_event(view_event(tool_id=f'view-{index}',
                                               path=str(path), result=Result('ok')))
    strip = activity._image_strip
    assert strip.toggle.text() == '已查看 6 张图像'
    thumbs = [strip.row.itemAt(i).widget() for i in range(strip.row.count())
              if strip.row.itemAt(i).widget() is not None]
    # 展开的网格同样先只显示 4 张（对应 WorkBuddy 的 k1=4 + viewAll 覆层）。
    assert len(thumbs) == 4
    assert thumbs[-1].more_count == 2
    thumbs[-1].click()  # 「查看全部」浮层点击展开全部
    thumbs = [strip.row.itemAt(i).widget() for i in range(strip.row.count())
              if strip.row.itemAt(i).widget() is not None]
    assert len(thumbs) == 6 and all(t.more_count == 0 for t in thumbs)
    # 收起再展开回到内联上限（show_all 状态随折叠重置）。
    strip.set_expanded(False)
    strip.set_expanded(True)
    thumbs = [strip.row.itemAt(i).widget() for i in range(strip.row.count())
              if strip.row.itemAt(i).widget() is not None]
    assert len(thumbs) == 4 and thumbs[-1].more_count == 2


def _white_ink_box(thumb):
    """缩略图渲染一遍，取白色墨迹（覆层文字）的外接盒；无墨迹返回 None。"""
    dpr = thumb.devicePixelRatioF() or 1.0
    canvas = QPixmap(round(thumb.width() * dpr), round(thumb.height() * dpr))
    canvas.setDevicePixelRatio(dpr)
    canvas.fill(Qt.GlobalColor.transparent)
    thumb.render(canvas, renderFlags=QWidget.RenderFlag.DrawChildren)
    image = canvas.toImage()
    left = top = None
    right = bottom = -1
    for y in range(image.height()):
        for x in range(image.width()):
            pixel = image.pixelColor(x, y)
            if pixel.alpha() > 0 and pixel.red() > 200 and pixel.green() > 200 and pixel.blue() > 200:
                left = x if left is None else min(left, x)
                top = y if top is None else min(top, y)
                right = max(right, x)
                bottom = max(bottom, y)
    if left is None:
        return None
    return left, top, right, bottom, image.width(), image.height()


def test_view_all_overlay_drops_the_count(qapp):
    """覆层只画「查看全部」：不再有 +N 计数，文字单行竖直居中。"""
    source = ImageViewSource(label='a.png')
    source._pixmap = QPixmap(4, 4)  # 纯黑底图，避免占位文字干扰墨迹判定
    source._pixmap.fill(QColor(0, 0, 0))
    thumb = ImageThumb(source)
    thumb.more_count = 5
    box = _white_ink_box(thumb)
    assert box is not None
    left, top, right, bottom, width, height = box
    # 单行：墨迹高度只有一行字（原来是「+N」+「查看全部」两行，高度近两倍）。
    assert bottom - top + 1 <= ui_px(20)
    # 居中：整块字落在中段，原实现里「+N」占据了上半部分。
    assert top >= height * 0.28 and bottom <= height * 0.72
    assert abs((top + bottom) / 2 - height / 2) <= 2.5
    assert left > 0 and right < width - 1


# ── 展开/收起（对应 isFinished 翻转 + 用户切换优先）──


def test_finish_collapses_strip_unless_user_toggled(transcript):
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='view-1'))
    strip = activity._image_strip
    activity.finish()
    assert not strip._expanded and strip.grid.isHidden()
    # 折叠条自身仍在（过程区收起与否不影响它自己的可见标记）。
    assert not strip.isHidden() and strip.toggle.text() == '已查看 1 张图像'


def test_user_choice_survives_finish(transcript):
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='view-1'))
    strip = activity._image_strip
    strip.toggle.setChecked(False)  # 用户收起
    assert strip.user_toggled
    strip.toggle.setChecked(True)   # 用户展开
    activity.finish()
    assert strip._expanded and not strip.grid.isHidden()


def test_history_style_end_collapses_immediately(transcript):
    """历史回放路径：记录渲染时 running 已为 False，落屏即收起。"""
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='view-1'))
    strip = activity._image_strip
    activity.running = False
    activity.finish()
    assert not strip._expanded


# ── 缩略图与灯箱（对应 tool.image.preview 渲染事件）──


def test_thumbnail_click_opens_lightbox(transcript, qapp, monkeypatch):
    opened = []
    monkeypatch.setattr(desktop_image_strip, 'preview_image',
                        lambda block, parent: opened.append(block))
    activity = transcript.activity()
    activity._render_tool_event(view_event(tool_id='view-1'))
    strip = activity._image_strip
    thumb = strip.row.itemAt(0).widget()
    thumb.click()
    qapp.processEvents()
    assert len(opened) == 1 and opened[0].data  # 传入的是 base64 数据


def test_path_source_opens_lightbox_from_disk(transcript, qapp, monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(desktop_image_strip, 'preview_image',
                        lambda block, parent: opened.append(block))
    path = tmp_path / 'shot.png'
    path.write_bytes(PNG_1PX)
    activity = transcript.activity()
    activity._render_tool_event(ToolEvent('t', 'review_ui', {'path': str(path)},
                                          ToolPhase.END, Result('ok')))
    thumb = activity._image_strip.row.itemAt(0).widget()
    wait_decoded(qapp, thumb.source)  # 解码已挪到工作线程，等它就绪
    assert thumb.source.pixmap() is not None
    thumb.click()
    qapp.processEvents()
    assert len(opened) == 1


def test_missing_file_shows_placeholder(transcript, qapp):
    activity = transcript.activity()
    activity._render_tool_event(ToolEvent('t', 'review_ui', {'path': 'Z:/gone/none.png'},
                                          ToolPhase.END, Result('ok')))
    thumb = activity._image_strip.row.itemAt(0).widget()
    assert thumb.source.pixmap() is None
    assert thumb.source.block() is None  # 灯箱入口安全降级


def test_source_pixmap_is_cached(transcript, tmp_path):
    # base64 来源就地解码并缓存同一对象；路径来源的缓存行为由
    # test_path_source_opens_lightbox_from_disk 覆盖（异步解码后仍命中）。
    source = ImageViewSource(label='a.png', image=ImageBlock(
        'image/png', base64.b64encode(PNG_1PX).decode('ascii'), 'a.png'))
    first = source.pixmap()
    assert first is not None
    assert first is source.pixmap()


def test_saved_session_with_mcp_image_replays_into_strip(qapp, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from codepulse import sessions
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat.desktop_conversations import DesktopConversationView
    from codepulse.llm import Message, ToolResultBlock, ToolUseBlock

    monkeypatch.setenv('CODEPULSE_HOME', str(tmp_path / 'home'))
    project = tmp_path / 'proj'
    project.mkdir()

    block = ImageBlock('image/png', base64.b64encode(PNG_1PX).decode('ascii'), 'mcp_cap.png')
    conv = Conversation.from_messages([
        Message(role='user', content='截个图'),
        Message(role='assistant', content='', tool_uses=[ToolUseBlock('mcp-call-1', 'mcp__vision__snap', {})]),
        Message(role='user', content='', tool_results=[ToolResultBlock('mcp-call-1', '已截图', False, image=block)]),
        Message(role='assistant', content='完成'),
    ])
    sid = sessions.new_session_id()
    sessions.save_session(str(project), sid, conv)

    _meta, loaded = sessions.load_session(str(project), sid)
    view = ChatTranscript()
    view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    fake_win = SimpleNamespace(
        transcript=view,
        conversation=loaded,
        show_thinking=True,
        skills_registry=SimpleNamespace(is_read_only=lambda _name: False),
        _last_stats_key=None,
        _finish_turn=lambda *a, **k: None,
        _set_status=lambda *a, **k: None,
    )
    mgr = DesktopConversationView.__new__(DesktopConversationView)
    mgr.window = fake_win
    mgr._closed = False
    try:
        mgr._build_conversation()
        qapp.processEvents()
        for msg in view.messages:
            if msg.activity is not None:
                msg.activity.ensure_history_details()
        qapp.processEvents()
        panels = view.findChildren(ImagePreviewStrip)
        assert len(panels) == 1
        assert len(panels[0].sources) == 1
        assert panels[0].sources[0].label == 'mcp_cap.png'
        assert panels[0].sources[0].pixmap() is not None
    finally:
        view.close()
        view.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
