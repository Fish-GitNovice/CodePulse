"""Content-sized chat messages and alignment with the actual input card."""

from dataclasses import replace
from math import ceil, floor
from types import SimpleNamespace
import time

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QTextCursor, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.chat.desktop_attachments import encode_image


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.resize(1280, 820)
    client.show()
    assert client._apply_settings(replace(client.preferences, theme="dark"), changed_fields={"theme"})
    client._set_chat_mode(True)
    settle(qapp)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def settle(qapp):
    """Let posted widget/layout events settle without forcing message dimensions."""
    for _ in range(3):
        qapp.processEvents()
    QTest.qWait(25)
    qapp.processEvents()


def right_edge(widget, window):
    return widget.mapTo(window, QPoint(0, 0)).x() + widget.width()


def visual_lines(browser):
    total = 0
    block = browser.document().begin()
    while block.isValid():
        total += block.layout().lineCount()
        block = block.next()
    return total


def assert_body_fits(message):
    body = message.body
    assert body.horizontalScrollBar().maximum() == 0
    assert body.document().size().width() <= body.viewport().width() + 2
    assert body.document().size().height() <= body.viewport().height() + 2


def test_short_user_and_model_messages_shrink_to_their_content(window, qapp):
    user = window._start_message("user", "你好")
    model = window._start_message("assistant", "你好，很高兴见到你。")
    settle(qapp)

    available = window.transcript.viewport().width()
    assert user.user_bubble.width() < available * .5
    assert model.column.width() == available
    assert model.column.width() > user.user_bubble.width()
    assert_body_fits(user)
    assert_body_fits(model)


@pytest.mark.parametrize("window_width", [940, 1280, 1920])
@pytest.mark.parametrize("font_size", [14, 18])
def test_long_user_bubble_uses_at_most_sixty_percent_of_the_conversation(
    window, qapp, window_width, font_size
):
    window.resize(window_width, 900)
    window.navigation_sidebar.setFixedWidth(round(window.width() * .4))
    assert window._apply_settings(replace(window.preferences, chat_font_size=font_size),
                                  changed_fields={"chat_font_size"})
    user = window._start_message("user", "帮我生成一只活泼的小狗在黄昏的海滩上奔跑，镜头低角度跟随拍摄。" * 12)
    model = window._start_message("assistant", "正在处理。")
    settle(qapp)

    available = window.transcript.viewport().width()
    max_bubble = max(1, int(available * .6))
    assert available * .5 <= user.user_bubble.width() <= max_bubble
    assert abs(right_edge(user.user_bubble, window) - right_edge(window.composer, window)) <= 2
    assert visual_lines(user.body) > 1
    assert model.column.width() == available
    assert_body_fits(user)

    window.resize(1100 if window_width > 1100 else 1600, 900)
    settle(qapp)
    resized_available = window.transcript.viewport().width()
    assert resized_available * .5 <= user.user_bubble.width() <= max(1, int(resized_available * .6))
    assert abs(right_edge(user.user_bubble, window) - right_edge(window.composer, window)) <= 2
    assert_body_fits(user)


@pytest.mark.parametrize('text', ['你能做些什么', '这个东西适合进公开仓吗？', '可以了吗？', 'Hello!', '你好'])
def test_short_user_bubble_has_equal_visible_padding(window, qapp, text):
    assert window._apply_settings(
        replace(window.preferences, chat_font_size=18), changed_fields={"chat_font_size"}
    )
    user = window._start_message("user", text)
    settle(qapp)

    image = user.body.viewport().grab().toImage()
    ink = [x for y in range(image.height()) for x in range(image.width())
           if min(image.pixelColor(x, y).getRgb()[:3]) > 225]
    assert ink
    origin = user.body.viewport().mapTo(user.user_bubble, QPoint()).x()
    scale = image.devicePixelRatio()
    left = origin+min(ink)/scale
    right = user.user_bubble.width()-origin-(max(ink)+1)/scale
    # Closing CJK punctuation has a full advance but half-width ink. Keeping
    # that advance avoids clipping/wrapping it at the end of a user bubble.
    assert abs(left-right) <= user.font_size / 2 + 2, (left, right)
    assert_body_fits(user)


@pytest.mark.parametrize('text', [
    '为什么右侧面板的画面怎么一直都是在上面的，你跟我说实话是不是项目的问题',
    'Please check why the preview panel on the right stays at the top instead of filling the full height',
])
def test_wrapped_user_bubble_has_equal_visible_padding(window, qapp, text):
    window.resize(1180, 900)
    window.navigation_sidebar.setFixedWidth(round(window.width() * .35))
    user = window._start_message("user", text)
    settle(qapp)

    assert visual_lines(user.body) >= 2
    image = user.body.viewport().grab().toImage()
    ink = [x for y in range(image.height()) for x in range(image.width())
           if min(image.pixelColor(x, y).getRgb()[:3]) > 225]
    assert ink
    origin = user.body.viewport().mapTo(user.user_bubble, QPoint()).x()
    scale = image.devicePixelRatio()
    left = origin + min(ink) / scale
    right = user.user_bubble.width() - origin - (max(ink) + 1) / scale
    assert abs(left - right) <= user.font_size / 2 + 2, (left, right)
    assert abs(right_edge(user.user_bubble, window) - right_edge(window.composer, window)) <= 2
    assert_body_fits(user)


def test_collapsed_activity_does_not_force_a_short_model_reply_to_full_width(window, qapp):
    model = window._start_message("assistant", "已完成。")
    activity = model.add_activity()
    activity.finish()
    settle(qapp)

    assert activity.process_content.isHidden()
    assert model.column.width() == window.transcript.viewport().width()
    assert_body_fits(model)


@pytest.mark.parametrize("window_width", [940, 1280, 1920])
@pytest.mark.parametrize("sidebar_fraction", [.16, .20, .40])
def test_user_message_right_edge_tracks_input_card_at_responsive_sizes(
    window, qapp, window_width, sidebar_fraction
):
    window.resize(window_width, 900)
    window.navigation_sidebar.setFixedWidth(round(window.width() * sidebar_fraction))
    user = window._start_message("user", "请检查这个布局。")
    model = window._start_message("assistant", "这是需要换行的较长回复，" * 100)
    settle(qapp)

    card_edge = right_edge(window.composer, window)
    bubble_edge = right_edge(user.user_bubble, window)
    assert abs(bubble_edge - card_edge) <= 2
    assert abs(right_edge(model.column, window) - card_edge) <= 2
    assert model.column.width() <= window.composer.width() + 2
    assert visual_lines(model.body) > 1
    assert_body_fits(user)
    assert_body_fits(model)


@pytest.mark.parametrize("window_width", [940, 1280, 1920])
@pytest.mark.parametrize("scrollbar_width", [6, 10, 16])
def test_messages_track_input_edges_through_workspace_toggles_and_resizes(
    window, qapp, window_width, scrollbar_width
):
    window.resize(window_width, 900)
    assert window._apply_settings(
        replace(window.preferences, scrollbar_width=scrollbar_width),
        changed_fields={"scrollbar_width"},
    )
    user = window._start_message("user", "请检查右侧面板开关后的对齐。")
    model = window._start_message("assistant", "对话与输入框需要保持同一条边界。\n\n" * 30)

    def assert_aligned():
        settle(qapp)
        card_left = window.composer.mapTo(window, QPoint()).x()
        card_right = right_edge(window.composer, window)
        assert abs(model.column.mapTo(window, QPoint()).x() - card_left) <= 2
        assert abs(right_edge(model.column, window) - card_right) <= 2
        assert abs(right_edge(user.user_bubble, window) - card_right) <= 2
        bar_left = window.transcript.verticalScrollBar().mapTo(window, QPoint()).x()
        assert bar_left - card_right >= window.transcript.SCROLL_GAP
        assert_body_fits(model)

    assert_aligned()
    for _ in range(2):
        window.file_workspace.set_open(True)
        assert_aligned()
        splitter = window.workspace_splitter
        for fraction in (.42, .62):
            splitter.moveSplitter(round(splitter.width() * fraction), 1)
            assert_aligned()
        window.file_workspace.set_open(False)
        assert_aligned()

    window.file_workspace.set_open(True)
    for width in (940, 1920, window_width):
        window.resize(width, 900)
        assert_aligned()


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_streamed_content_grows_then_wraps_without_exceeding_chat_width(window, qapp, role):
    message = window._start_message(role, "你好")
    settle(qapp)
    initial_width = message.column.width()
    initial_height = message.body.height()

    message.append("，这是逐步追加的内容。" * 5)
    settle(qapp)
    grown_width = message.column.width()
    assert grown_width > initial_width if role == "user" else grown_width == initial_width

    tail = "abcdefghijklmnopqrstuvwxyz0123456789" * 80
    message.append(tail)
    settle(qapp)
    assert message.column.width() >= grown_width
    assert message.column.width() <= window.composer.width() + 2
    assert message.body.height() > initial_height
    assert visual_lines(message.body) > 1
    assert message.body.toPlainText().endswith(tail)
    assert_body_fits(message)


@pytest.mark.parametrize("source", [
    "**这是一段粗体内容。** " * 45,
    "```python\n" + ("print('长代码行_" + "x" * 180 + "')\n") * 4 + "```",
    "https://example.com/" + "segment" * 180,
])
def test_rich_text_and_unbroken_tokens_remain_inside_the_message(window, qapp, source):
    window.resize(940, 820)
    window.navigation_sidebar.setFixedWidth(round(window.width() * .40))
    model = window._start_message("assistant", source)
    settle(qapp)

    assert model.column.width() <= window.composer.width() + 2
    assert visual_lines(model.body) > 1
    assert_body_fits(model)


@pytest.mark.parametrize("text", ["图", ""])
def test_image_thumbnail_sits_above_the_compact_user_bubble(window, qapp, text):
    image = QImage(300, 180, QImage.Format.Format_RGB32)
    image.fill(QColor("#427da5"))
    user = window._start_message("user", text)
    user.set_images([encode_image(image, "layout.png")])
    settle(qapp)

    assert user.user_bubble.width() < window.transcript.viewport().width() * .5
    thumbnails = user.image_strip.findChildren(QPushButton)
    assert len(thumbnails) == 1
    assert user.image_strip.parentWidget() is user.column
    point = thumbnails[0].mapTo(user.column, QPoint(0, 0))
    assert point.x() >= 0
    assert abs(right_edge(thumbnails[0], window) - right_edge(window.composer, window)) <= 2
    if text:
        assert point.y() + thumbnails[0].height() < user.user_bubble.y()
        assert abs(right_edge(user.user_bubble, window) - right_edge(window.composer, window)) <= 2
        assert_body_fits(user)
    else:
        assert user.user_bubble.isHidden()


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_theme_padding_and_large_fonts_reflow_existing_messages(window, qapp, appearance):
    user = window._start_message("user", "窄窗口中，文字也应该保持完整。" * 12)
    model = window._start_message("assistant", "**字形和换行都需要随设置更新。** " * 15)
    window.resize(940, 820)
    window.navigation_sidebar.setFixedWidth(round(window.width()*.4))
    assert window._apply_settings(replace(window.preferences, theme=appearance), changed_fields={"theme"})
    settle(qapp)
    ink = user.body.document().firstBlock().begin().fragment().charFormat().foreground().color()
    assert ink == QColor(typography.INK)
    assert_body_fits(user)
    assert_body_fits(model)
    assert window._apply_settings(replace(window.preferences, chat_font_size=18), changed_fields={"chat_font_size"})
    settle(qapp)
    assert abs(right_edge(user.user_bubble, window)-right_edge(window.composer, window)) <= 2
    assert_body_fits(user)
    assert_body_fits(model)


def test_running_activity_reflows_when_phase_content_changes(window, qapp):
    model = window._start_message("assistant", "正在处理。")
    activity = model.add_activity(time.monotonic())
    settle(qapp)
    initial_width = model.column.width()
    activity.set_phase("正在检查项目文件并同步新的布局设置")
    settle(qapp)
    assert model.column.width() == initial_width
    assert model.column.width() <= window.composer.width()
    activity.finish(elapsed_seconds=9)
    settle(qapp)
    assert model.column.width() == window.transcript.viewport().width()
    assert_body_fits(model)


def test_multiple_thumbnails_wrap_when_the_window_narrows(window, qapp):
    image = QImage(80, 60, QImage.Format.Format_RGB32)
    image.fill(QColor("#427da5"))
    user = window._start_message("user", "这些图片请一起检查。")
    user.set_images([encode_image(image, f"layout-{index}.png") for index in range(12)])
    window.resize(940, 820)
    window.navigation_sidebar.setFixedWidth(round(window.width()*.4))
    settle(qapp)
    thumbnails = user.image_strip.findChildren(QPushButton)
    assert len(thumbnails) == 12
    assert len({thumbnail.y() for thumbnail in thumbnails}) > 1
    for thumbnail in thumbnails:
        point = thumbnail.mapTo(user.column, QPoint(0, 0))
        assert point.x() >= 0
        assert point.x()+thumbnail.width() <= user.column.width()
        assert point.y()+thumbnail.height() < user.user_bubble.y()
    assert user.column.width() < window.composer.width()
    assert abs(right_edge(user.user_bubble, window)-right_edge(window.composer, window)) <= 2
    assert_body_fits(user)


@pytest.mark.parametrize("code", ["x\ny\nz\nw", "value = '"+"x"*160+"'\n"+"x = 1\n"*3])
def test_code_copy_overlay_tracks_the_full_width_viewport(window, qapp, code):
    model = window._start_message("assistant", "```python\n"+code+"\n```")
    settle(qapp)
    for window_width in (1920, 940):
        window.resize(window_width, 820)
        window.navigation_sidebar.setFixedWidth(round(window.width()*.4))
        settle(qapp)
        buttons = [button for button in model._code_buttons if not button.isHidden()]
        assert len(buttons) == 1
        button = buttons[0]
        assert 0 <= button.x() < model.body.viewport().width()
        assert button.x()+button.width() <= model.body.viewport().width()
        cards = model.body._code_cards
        assert all(rect.right() <= model.body.viewport().width() for rect in cards)
        assert abs(cards[0].width() - (model.body.viewport().width()-4)) <= 2
        assert_body_fits(model)
    button.click()
    settle(qapp)
    assert button.x()+button.width() <= model.body.viewport().width()
    assert button.copied


@pytest.mark.parametrize("streamed", [False, True])
def test_markdown_keeps_heading_levels_and_list_gutters(window, qapp, streamed):
    source = (
        "这是一段导语，保持普通正文。\n\n"
        "## 目录与主要模块\n\n### 后端\n\n"
        "路径：`backend`\n\n"
        "- `backend/run.py`\n  - 启动入口\n  - 开启服务\n"
        "- `backend/app/main.py`\n\n"
        "## 检查顺序\n\n1. 安装依赖\n2. 启动服务\n\n最后一段正文。"
    )
    row = window._start_message("assistant")
    if streamed:
        for offset in range(0, len(source), 23):
            row.append(source[offset:offset+23])
    else:
        row.append(source)
    settle(qapp)
    document = row.body.document()
    expected = QTextDocument()
    expected.setMarkdown(row._with_hard_breaks(source))
    assert document.toPlainText() == expected.toPlainText()
    headings, depths = {}, {}
    block = document.firstBlock()
    while block.isValid():
        if block.blockFormat().headingLevel():
            headings[block.text()] = block.blockFormat().headingLevel()
        if block.textList():
            depths[block.text()] = block.textList().format().indent()
            marker_font = block.charFormat().font().resolve(document.defaultFont())
            assert block.begin().fragment().charFormat().fontWordSpacing() == 0
            if block.text() in {"backend/run.py", "backend/app/main.py", "启动入口", "开启服务"}:
                assert QFontMetricsF(marker_font).horizontalAdvance(" ") >= 8
        block = block.next()
    assert headings == {"目录与主要模块": 2, "后端": 3, "检查顺序": 2}
    assert depths == {"backend/run.py": 1, "启动入口": 2, "开启服务": 2,
                      "backend/app/main.py": 1, "安装依赖": 1, "启动服务": 1}
    assert row._md_text == source
    assert_body_fits(row)


def test_painted_list_bullet_leaves_a_clear_gap_before_inline_code(window, qapp):
    row = window._start_message("assistant", "- `backend/run.py`\n- `backend/app/main.py`")
    row.body.setStyleSheet(row.body.styleSheet()+" background:#000000;")
    settle(qapp)
    rect = row.body.inline_code_rects()[0]
    pixmap = row.body.viewport().grab()
    pixels = pixmap.toImage()
    scale = pixmap.devicePixelRatio()
    rightmost = -1
    for x in range(max(0, round((rect.left()-30)*scale)), round(rect.left()*scale)):
        for y in range(max(0, round((rect.top()-3)*scale)), min(pixels.height(), round((rect.bottom()+3)*scale))):
            color = pixels.pixelColor(x, y)
            if color.red() > 220 and color.green() > 220 and color.blue() > 220:
                rightmost = max(rightmost, x)
    assert rightmost >= 0, "The actual painted marker must be visible"
    assert rect.left()-(rightmost+1)/scale >= 4, "The bullet must not touch the code background"


@pytest.mark.parametrize("appearance", ["dark", "light"])
def test_heading_spacing_scales_with_font_and_keeps_code_header(window, qapp, appearance):
    source = "## 章节标题\n\n### 小节标题\n\n正文段落。\n\n```python\nx = 1\ny = 2\nz = 3\nw = 4\n```"
    row = window._start_message("assistant", source)
    assert window._apply_settings(replace(window.preferences, theme=appearance, chat_font_size=18),
                                  changed_fields={"theme", "chat_font_size"})
    settle(qapp)
    heading_sizes = []
    block = row.body.document().firstBlock()
    while block.isValid():
        if block.blockFormat().headingLevel():
            font = block.begin().fragment().charFormat().font().resolve(row.body.document().defaultFont())
            heading_sizes.append(font.pixelSize())
            assert block.blockFormat().lineHeight() > font.pixelSize()
            assert block.blockFormat().bottomMargin() > 0
        if block.text() == "x = 1":
            assert block.blockFormat().topMargin() == 12
        block = block.next()
    assert heading_sizes[0] > heading_sizes[1] > 18
    assert_body_fits(row)


@pytest.mark.parametrize("font_size", [14, 18])
def test_paragraph_gap_and_heading_lift_stay_readable(window, qapp, font_size):
    """段落要分得开、标题要"起块"，两者都是相对行距的比例。

    评审类回复常是六七个"粗体句首 + 长段"的块：段间距一旦和行间余量同档，
    整篇就连成一坨，读者找不到落点；标题上方若不超过段间距，标题会被读成
    上一段的结尾，层级只剩"字号大一点"这一条线索。14px 下的实测量级是
    行间 9 / 段间 16 / 标题上 24 / 标题下 10。
    """
    source = "第一段正文。\n\n第二段正文。\n\n## 章节标题\n\n第三段正文。\n\n第四段正文。"
    assert window._apply_settings(replace(window.preferences, chat_font_size=font_size),
                                  changed_fields={"chat_font_size"})
    row = window._start_message("assistant", source)
    settle(qapp)

    document = row.body.document()
    layout = document.documentLayout()
    blocks = []
    block = document.firstBlock()
    while block.isValid():
        if block.text():
            blocks.append(block)
        block = block.next()
    assert len(blocks) == 5
    rects = [layout.blockBoundingRect(block) for block in blocks]
    gaps = [rects[index+1].top() - (rects[index].top() + rects[index].height())
            for index in range(len(rects)-1)]
    # gaps: 段→段、段→标题、标题→段、段→段
    leading = blocks[0].blockFormat().lineHeight() - font_size
    assert leading > 0
    assert gaps[0] > leading * 1.3, f"段间距 {gaps[0]} 与行间余量 {leading} 太接近，段落分不开"
    assert gaps[1] > gaps[0], f"标题上距 {gaps[1]} 没超过段间距 {gaps[0]}，标题会读成上一段的结尾"
    assert gaps[2] < gaps[0], f"标题下距 {gaps[2]} 不该大于段间距 {gaps[0]}，标题属于下一段"
    # 三条比例来自 `desktop_typography`，缩回旧值（10/8/6）时上面两条会翻红。
    assert blocks[0].blockFormat().bottomMargin() == round(font_size * typography.CHAT_PARAGRAPH_GAP_RATIO)
    heading = blocks[2].blockFormat()
    assert heading.topMargin() == round(font_size * typography.CHAT_HEADING_LIFT_RATIO)
    assert heading.bottomMargin() == round(font_size * typography.CHAT_HEADING_DROP_RATIO)
    assert_body_fits(row)


def _chip_texts(row):
    document = row.body.document()
    chips = []
    for begin, end in row.body._inline_codes:
        cursor = QTextCursor(document)
        cursor.setPosition(begin)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        chips.append(cursor.selectedText())
    return chips


def test_code_heading_after_a_fence_keeps_the_card_and_whole_chips(window, qapp):
    """整行都是 code span 的标题不能并进上一个代码块，也不能碎成多个芯片。"""
    source = (
        "#### `tools_of(name)`\n\n"
        "获取指定服务提供的全部工具：\n\n"
        "```python\n"
        'manager.tools_of("server_name")\n'
        "disconnect(name)\n"
        "```\n\n"
        "#### `disconnect(name)`\n\n"
        "断开指定服务。"
    )
    row = window._start_message("assistant", source)
    settle(qapp)
    assert len(row.body._code_cards) == 1
    assert _chip_texts(row) == ["tools_of(name)", "disconnect(name)"]
    assert len(row.body.inline_code_rects()) == 2
    assert_body_fits(row)


def test_single_line_fence_is_a_chip_instead_of_a_card(window, qapp):
    """一行示例不值得配「语言 + 复制」的卡片，按行内代码渲染。"""
    source = (
        "获取指定服务提供的全部工具：\n\n"
        "```python\n"
        'manager.tools_of("server_name")\n'
        "```\n"
    )
    row = window._start_message("assistant", source)
    settle(qapp)
    assert row.body._code_cards == []
    assert not any(not button.isHidden() for button in row._code_buttons)
    assert _chip_texts(row) == ['manager.tools_of("server_name")']
    assert len(row.body.inline_code_rects()) == 1
    assert_body_fits(row)


def test_prose_inline_code_pills_paint_and_respect_tight_neighbors(window, qapp):
    """行内代码芯片在正文与紧邻标点之间不裁切相邻字符，同时正确绘制底框。"""
    source = "可用了。`figma` 服务，紧邻：调用`context7`接口与(`tight`)。"
    row = window._start_message("assistant", source)
    settle(qapp)
    document = row.body.document()
    assert len(row.body._inline_codes) == 3
    pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
    for begin, end in row.body._inline_codes:
        block = document.findBlock(begin)
        layout = block.layout()
        rects = row.body._inline_code_span_rects(
            begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
        )
        unclamped = row.body._inline_code_span_rects(
            begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=False
        )
        assert len(rects) == 1
        origin_x = document.documentLayout().blockBoundingRect(block).left()
        first = begin - block.position()
        last = end - block.position()
        line = layout.lineAt(0)
        text = block.text()[first:last]
        if text in {"context7", "tight"}:
            # 紧邻汉字或括号通过边界让位留出真实空间，底框左右对称且不压盖相邻字形。
            body_font = QFont(document.defaultFont())
            body_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0)
            body_metrics = QFontMetricsF(body_font)
            prev_ch = block.text()[first - 1]
            next_ch = block.text()[last]
            prev_ink_right = origin_x + line.cursorToX(first - 1)[0] + body_metrics.tightBoundingRect(prev_ch).right()
            next_ink_left = origin_x + line.cursorToX(last)[0] + body_metrics.tightBoundingRect(next_ch).left()
            assert rects[0].left() >= prev_ink_right + 0.5
            assert rects[0].right() <= next_ink_left - 0.5
            assert rects[0].left() == pytest.approx(unclamped[0].left(), abs=0.2)
            assert rects[0].right() == pytest.approx(unclamped[0].right(), abs=0.2)
    capture = row.body.viewport().grab().toImage()
    scale = capture.devicePixelRatio()
    background = capture.pixelColor(1, 1)
    first_pill = row.body._inline_code_span_rects(
        *row.body._inline_codes[0], pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
    )[0]
    assert capture.pixelColor(round((first_pill.left() + 2) * scale),
                              round((first_pill.top() + 2) * scale)) != background
    assert_body_fits(row)


def test_wrapped_inline_code_pills_leave_split_edges_open(window, qapp):
    """跨行折断的单个行内代码胶囊只在起止外侧收口，折断处保持敞开衔接。"""
    source = (
        "把分享链接发我 ("
        "`https://www.figma.com/design/example-long-token-segment/preview`"
        " 或 `file/...`)。"
    )
    row = window._start_message("assistant", source)
    row.set_width(360)
    settle(qapp)
    begin, end = row.body._inline_codes[0]
    pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
    rects = row.body._inline_code_span_rects(
        begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
    )
    assert len(rects) >= 2
    capture = row.body.viewport().grab().toImage()
    scale = capture.devicePixelRatio()
    # First slice's right cut edge keeps interior fill color rather than closing a border line.
    first_slice, second_slice = rects[0], rects[-1]
    mid_y_1 = round(first_slice.center().y() * scale)
    interior_1 = capture.pixelColor(round((first_slice.right() - 2.5) * scale), mid_y_1)
    right_cut_1 = capture.pixelColor(round((first_slice.right() - 0.6) * scale), mid_y_1)
    assert right_cut_1 == interior_1
    # Second slice starts at the left wrap edge with glyphs right beside x=0;
    # sample the lower fill band (clear of glyph ink) to verify no left border closes it.
    clear_y_2 = round((second_slice.bottom() - 2.0) * scale)
    interior_2 = capture.pixelColor(round((second_slice.left() + 2.5) * scale), clear_y_2)
    left_cut_2 = capture.pixelColor(round((second_slice.left() + 0.5) * scale), clear_y_2)
    assert left_cut_2 == interior_2
    assert_body_fits(row)


def test_line_leading_complete_code_pill_keeps_closed_left_border(window, qapp):
    """行首完整的单行代码芯片（无折行）左右两边都应完整闭合，不被视口左缘裁出缺口。"""
    source = '```text\n"C:\\Users\\admin\\AppData\\Roaming\\npm\\figma-developer-mcp.cmd" --stdio\n```\n'
    row = window._start_message("assistant", source)
    row.set_width(720)
    settle(qapp)
    assert len(row.body._inline_codes) == 1
    begin, end = row.body._inline_codes[0]
    pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
    rects = row.body._inline_code_span_rects(
        begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
    )
    assert len(rects) == 1
    pill = rects[0]
    assert pill.left() >= 0.0
    capture = row.body.viewport().grab().toImage()
    scale = capture.devicePixelRatio()
    mid_y = round(pill.center().y() * scale)
    # Dark mode uses a borderless rounded fill. The caps are closed when both
    # sides reach the fill at mid-height and curve away at the top and bottom.
    left_x = ceil(pill.left() * scale - 1e-4)
    right_x = floor(pill.right() * scale + 1e-4) - 1
    top_y = ceil(pill.top() * scale - 1e-4)
    bottom_y = floor(pill.bottom() * scale + 1e-4) - 1
    interior = capture.pixelColor(left_x + max(2, round(3.0 * scale)), mid_y)
    assert 0 <= left_x < right_x < capture.width()
    for edge in (left_x, right_x):
        assert capture.pixelColor(edge, mid_y) == interior
        assert capture.pixelColor(edge, top_y) != interior
        assert capture.pixelColor(edge, bottom_y) != interior
    assert_body_fits(row)


def test_inline_code_pill_keeps_symmetric_clearance_before_cjk_punctuation(window, qapp):
    """行内代码芯片后紧跟全角中文标点（，；：！）时，右侧仍保留清晰内边距且不碰标点字形。"""
    source = (
        "点下方卡片里的 `island-house.html`，或测试 `a`：`x`！\n\n"
        "请确认多行折行中的 `alpha_token_one` 与 `beta_token_two` 上下芯片不贴连。"
    )
    row = window._start_message("assistant", source)
    row.set_width(240)
    settle(qapp)

    document = row.body.document()
    document.documentLayout()
    checked = 0
    stacked_tops_bottoms = []
    pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
    for begin, end in row.body._inline_codes:
        cursor = QTextCursor(document)
        cursor.setPosition(begin)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        text = cursor.selectedText()
        block = document.findBlock(begin)
        block_text = block.text()
        end_in_block = end - block.position()
        next_ch = block_text[end_in_block] if end_in_block < len(block_text) else ""
        tight = row.body._inline_code_span_rects(begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True)
        unclamped = row.body._inline_code_span_rects(begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=False)
        assert tight and unclamped
        if text in {"island-house.html", "a", "x"} and next_ch in "，：！":
            checked += 1
            lost_right = unclamped[-1].right() - tight[-1].right()
            right_pad = pad_x - lost_right
            assert right_pad >= 1.2, f"{text!r} before {next_ch!r} pinched right_pad={right_pad:.2f}"
        if text in {"alpha_token_one", "beta_token_two"}:
            stacked_tops_bottoms.append((tight[0].top(), tight[-1].bottom()))
    assert checked == 3
    if len(stacked_tops_bottoms) == 2 and stacked_tops_bottoms[1][0] > stacked_tops_bottoms[0][1] - 4.0:
        assert stacked_tops_bottoms[1][0] - stacked_tops_bottoms[0][1] >= 1.5
    assert_body_fits(row)


def test_inline_code_pills_share_uniform_height_regardless_of_glyph_shape(window, qapp):
    """同一行内不同字形（无下伸、有下伸、纯小写短词、含下划线）的胶囊底框高度与上下沿必须完全一致。"""
    source = "支持 `beta`、`dense`、`gamma`、`a`、`Ag_`、`dashscope-2-2` 模式。"
    row = window._start_message("assistant", source)
    row.set_width(720)
    settle(qapp)
    assert len(row.body._inline_codes) == 6
    pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
    pills = [
        row.body._inline_code_span_rects(
            begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
        )[0]
        for begin, end in row.body._inline_codes
    ]
    ref = pills[0]
    for pill in pills[1:]:
        assert pill.top() == pytest.approx(ref.top(), abs=1e-4)
        assert pill.bottom() == pytest.approx(ref.bottom(), abs=1e-4)
        assert pill.height() == pytest.approx(ref.height(), abs=1e-4)
    assert_body_fits(row)


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_inline_code_pills_center_align_with_cjk_and_keep_symmetric_padding(window, qapp, mode):
    """列表圆点、行内代码胶囊与同行汉字中心对中心，且紧邻顿号/汉字时左右留白对称无裁压。"""
    before_prefs = window.preferences
    window._apply_appearance(replace(before_prefs, theme=mode, chat_font_size=16))
    window.apply_theme(mode)
    try:
        source = "- `beta`、`dense`、`gamma`三个测试数据目录"
        row = window._start_message("assistant", source)
        row.set_width(720)
        settle(qapp)
        assert len(row.body._inline_codes) == 3
        pad_x, pad_y = row.body.INLINE_PILL_PROSE_PAD
        pills = []
        for begin, end in row.body._inline_codes:
            tight = row.body._inline_code_span_rects(
                begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=True
            )[0]
            unclamped = row.body._inline_code_span_rects(
                begin, end, pad_x=pad_x, pad_y=pad_y, uniform_height=True, clamp_tight=False
            )[0]
            assert tight.left() == pytest.approx(unclamped.left(), abs=0.1)
            assert tight.right() == pytest.approx(unclamped.right(), abs=0.1)
            pills.append(tight)

        capture = row.body.viewport().grab().toImage()
        scale = capture.devicePixelRatio()
        pw, ph = capture.width(), capture.height()

        def is_ink(color):
            if color.alpha() <= 120:
                return False
            luma = color.red() * 0.299 + color.green() * 0.587 + color.blue() * 0.114
            return (luma > 120) if mode == "dark" else (luma < 140)

        bullet_x1 = max(1, int(pills[0].left() * scale) - 2)
        bullet_ys = [y for y in range(ph) if any(is_ink(capture.pixelColor(x, y)) for x in range(0, bullet_x1))]
        cjk_x0 = int(pills[-1].right() * scale) + 3
        cjk_ys = [y for y in range(ph) if any(is_ink(capture.pixelColor(x, y)) for x in range(cjk_x0, min(pw, cjk_x0 + int(160 * scale))))]
        assert bullet_ys and cjk_ys
        bullet_mid = (min(bullet_ys) + max(bullet_ys)) / 2.0
        cjk_mid = (min(cjk_ys) + max(cjk_ys)) / 2.0
        assert abs(bullet_mid - cjk_mid) <= max(1.5, scale), f"bullet_mid={bullet_mid} vs cjk_mid={cjk_mid}"

        for idx, pill in enumerate(pills):
            px0 = round(pill.left() * scale)
            px1 = round(pill.right() * scale) - 1
            py0 = round(pill.top() * scale)
            py1 = round(pill.bottom() * scale) - 1
            pill_mid = (py0 + py1) / 2.0
            assert abs(pill_mid - cjk_mid) <= max(1.5, scale), f"pill {idx} mid={pill_mid} vs cjk_mid={cjk_mid}"
            inks = [(x, y) for x in range(px0, px1 + 1) for y in range(py0, py1 + 1) if is_ink(capture.pixelColor(x, y))]
            assert inks
            pad_l = min(x for x, _ in inks) - px0
            pad_r = px1 - max(x for x, _ in inks)
            assert pad_l >= round(4.0 * scale) and pad_r >= round(4.0 * scale), f"pill {idx} pinched: padL={pad_l}, padR={pad_r}"
            assert abs(pad_l - pad_r) <= max(2, round(1.5 * scale)), f"pill {idx} asymmetric: padL={pad_l}, padR={pad_r}"
        assert_body_fits(row)
    finally:
        window._apply_appearance(before_prefs)
        window.apply_theme(before_prefs.theme)
