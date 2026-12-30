"""Code cards fill the message column and keep their copy affordance."""

from dataclasses import replace
from time import monotonic
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop import desktop_glass
from codepulse.history_window import (
    ASSISTANT_PREVIEW_CHARS,
    FENCE_OVERSHOOT_CHARS,
    fence_safe_cut,
)
from codepulse.preferences import Preferences


SHORT_CODE = "x = 1\ny = 2\nz = 3\nprint(x)"
LONG_CODE = (
    "result = calculate_total(" + ", ".join(f"value_{index}" for index in range(30)) + ")\n"
    "count = len(result)\n"
    "print(count)\n"
    "return result"
)
# 只服务于下面的"宽 → 窄必须重新折行"断言：首行要长到窄列比宽列多折出两行以上。
# 之前这里复用 LONG_CODE，两档宽度恰好折成 4 行和 5 行（余量约 0.05 行），字体度量
# 动一点点，断言就会在没有任何回归的情况下翻红。
REFLOW_CODE = (
    # 长行要足够长：输入卡封顶收到 680 后，宽/窄两档的卡片宽度只差约 60px，
    # 短长行在两档里会折出同样的行数，"窄列必须多折行"的前置断言就失效了。
    "result = calculate_total(" + ", ".join(f"value_{index}" for index in range(150)) + ")\n"
    "count = len(result)\n"
    "print(count)"
)
CHECK_RESULTS = ('查重拦截(相同ISBN)  → OK\n'
                 '归还借书(ID=33)    → OK\n'
                 '删除有借阅的图书   → OK (返回"存在借阅记录，无法删除"，图书和原有借阅记录均保留)\n'
                 '编辑图书不重置库存 → OK (可借2册保持2册)')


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
    client.resize(1440, 880)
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
    for _ in range(3):
        qapp.processEvents()
    QTest.qWait(25)
    qapp.processEvents()


def fenced(code, lang="python"):
    return f"```{lang}\n{code}\n```"


def cards_and_buttons(message):
    cards = message.body._code_cards
    buttons = [button for button in message._code_buttons if not button.isHidden()]
    assert len(cards) == len(buttons)
    for card, button in zip(cards, buttons):
        assert card.left() >= 0
        assert card.right() <= message.body.viewport().width() + 1
        assert button.x() >= card.left()
        assert button.x() + button.width() <= card.right() + 1
        assert button.y() >= card.top()
        assert button.y() + button.height() <= card.bottom() + 1
    return cards, buttons


def assert_text_fits(message):
    body = message.body
    assert body.horizontalScrollBar().maximum() == 0
    assert body.document().size().width() <= body.viewport().width() + 2
    assert body.document().size().height() <= body.viewport().height() + 2


def right_edge(widget, ancestor):
    return widget.mapTo(ancestor, QPoint(0, 0)).x() + widget.width()


@pytest.mark.parametrize('language', ['', 'text', 'console'])
@pytest.mark.parametrize('palette', ['light', 'dark'])
@pytest.mark.parametrize('streamed', [False, True])
@pytest.mark.parametrize('prefix', ['', '检查结果如下。\n\n'])
def test_result_card_has_balanced_vertical_padding(qapp, language, palette, streamed, prefix):
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.desktop.chat.desktop_transcript import ChatTranscript
    from PySide6.QtGui import QTextCursor

    before = theme.current()
    theme.set_theme(palette)
    message = ChatMessage('assistant', '')
    message.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    message.set_width(1360)
    message.apply_appearance(replace(Preferences(), chat_font_size=18))
    message.show()
    try:
        source = prefix + fenced(CHECK_RESULTS, language)
        if streamed:
            message.set_generating(True)
            # Exercise native pending text and the subsequent fence closure.
            message.append(source[:-3])
            message.stream.flush()
            settle(qapp)
            pending, = message.body._code_cards
            pending_geometry = pending.getRect()
            message.append(source[-3:])
        else:
            message.append(source)
        message.stream.finish()
        message.stream.flush()
        message.set_generating(False)
        settle(qapp)
        cards, buttons = cards_and_buttons(message)
        card, = cards
        button, = buttons
        assert abs(card.width() - (message.body.viewport().width() - 4)) <= 2
        assert card.bottom() < message.body.viewport().height()
        assert message.body.document().rootFrame().frameFormat().topMargin() == (0 if prefix else 12)
        assert not button.revealed
        if streamed:
            assert all(abs(a - b) <= 2 for a, b in zip(pending_geometry, card.getRect()))
        document = message.body.document()
        begin, finish, _ = message._framed_code_blocks()[0]
        first = QTextCursor(document)
        first.setPosition(begin)
        tail = QTextCursor(document)
        tail.setPosition(finish - 1)
        first_line = message.body.cursorRect(first)
        last_line = message.body.cursorRect(tail)
        top_gap = first_line.top() - card.top()
        bottom_gap = card.bottom() - (last_line.top() + last_line.height())
        assert abs(top_gap - bottom_gap) <= 1
        assert 10 <= top_gap <= 12
        block = document.findBlock(begin)
        colours = set()
        while block.isValid() and block.position() < finish:
            iterator = block.begin()
            while not iterator.atEnd():
                colours.add(iterator.fragment().charFormat().foreground().color().name())
                iterator += 1
            block = block.next()
        assert len(colours) >= 3
        message._set_hovered_code(0)
        assert button.revealed
        message._copy_code_block(button)
        assert qapp.clipboard().text().strip() == CHECK_RESULTS
        wide_width = card.width()
        wide_lines = laid_out_line_count(message)
        message.set_width(400)
        # A standalone row has no transcript to commit its nested Qt layouts.
        ChatTranscript._commit_row_geometry(message)
        settle(qapp)
        narrow, = cards_and_buttons(message)[0]
        assert message.body.viewport().width() == 400
        assert narrow.width() < wide_width
        assert laid_out_line_count(message) > wide_lines
        assert narrow.height() > card.height()
        assert_text_fits(message)
    finally:
        message.close()
        message.deleteLater()
        theme.set_theme(before)


def test_short_code_card_fills_the_message_column(window, qapp):
    text = "这段正文需要正常换行，下面的代码框也应当与消息列同宽。" * 12
    message = window._start_message("assistant", text + "\n\n" + fenced(SHORT_CODE))
    settle(qapp)

    cards, buttons = cards_and_buttons(message)
    assert len(cards) == 1
    assert message.body.viewport().width() > window.composer.width() * .75
    assert abs(cards[0].width() - (message.body.viewport().width()-4)) <= 2
    assert not hasattr(buttons[0], "_language_label")
    assert_text_fits(message)


def test_each_code_card_uses_the_same_full_width(window, qapp):
    message = window._start_message(
        "assistant", fenced(SHORT_CODE) + "\n\n第二段包含较长的代码。\n\n" + fenced(LONG_CODE)
    )
    settle(qapp)

    cards, _ = cards_and_buttons(message)
    assert len(cards) == 2
    assert abs(cards[0].width() - cards[1].width()) <= 2
    assert cards[0].bottom() < cards[1].top()
    assert_text_fits(message)


def test_code_copy_icon_only_appears_for_the_hovered_card(window, qapp):
    from PySide6.QtGui import QMouseEvent

    message = window._start_message(
        "assistant", fenced(SHORT_CODE) + "\n\n中间正文。\n\n" + fenced(LONG_CODE)
    )
    settle(qapp)
    cards, buttons = cards_and_buttons(message)
    assert len(buttons) == 2
    assert not any(button.revealed for button in buttons)
    assert message.body.viewport().hasMouseTracking()

    def move_to(point):
        event = QMouseEvent(
            QEvent.Type.MouseMove, QPointF(point),
            QPointF(message.body.viewport().mapToGlobal(point)),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(message.body.viewport(), event)
        settle(qapp)

    move_to(cards[0].center())
    assert buttons[0].revealed
    assert not buttons[1].revealed

    move_to(cards[1].center())
    assert not buttons[0].revealed
    assert buttons[1].revealed

    move_to(QPointF(0, cards[1].center().y()))
    assert not any(button.revealed for button in buttons)


def test_code_card_uses_a_white_surface_and_reference_syntax_colours(window, qapp):
    from codepulse.desktop.theme import desktop_theme

    assert window._apply_settings(
        replace(window.preferences, theme="light"), changed_fields={"theme"}
    )
    message = window._start_message(
        "assistant",
        "```json\n"
        "{\n"
        "  \"confirmation_id\": \"abc\",\n"
        "  \"lab_id\": 1\n"
        "}\n"
        "```",
    )
    settle(qapp)

    assert desktop_theme.token("code_bg") == "#f6f7f8"
    assert desktop_theme.token("code_bg") != desktop_theme.token("canvas")
    cards, _ = cards_and_buttons(message)
    assert len(cards) == 1
    assert cards[0].top() >= 0
    colours = {}
    block = message.body.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            key = fragment.text().strip()
            if key in {"\"confirmation_id\"", "\"abc\"", "1"}:
                colours[key] = fragment.charFormat().foreground().color().name()
            iterator += 1
        block = block.next()
    assert colours["\"confirmation_id\""] == desktop_theme.token("code_key")
    assert colours["\"abc\""] == desktop_theme.token("code_string")
    assert colours["1"] == desktop_theme.token("code_number")


def test_message_starting_with_inline_code_keeps_normal_top_padding(window, qapp):
    message = window._start_message(
        "assistant", "`pip install codepulse` 之后再看下面的示例。\n\n" + fenced(SHORT_CODE)
    )
    settle(qapp)
    assert message.body.document().rootFrame().frameFormat().topMargin() == 0
    assert_text_fits(message)


def test_copy_buttons_copy_only_their_own_card_and_remain_inside_it(window, qapp):
    message = window._start_message(
        "assistant", fenced(SHORT_CODE) + "\n\n下面是一段独立代码。\n\n" + fenced(LONG_CODE)
    )
    settle(qapp)
    _, buttons = cards_and_buttons(message)
    assert len(buttons) == 2

    for button, expected in zip(buttons, (SHORT_CODE, LONG_CODE)):
        button.click()
        settle(qapp)
        assert QApplication.clipboard().text().strip() == expected.strip()
        assert button.copied
        assert button.toolTip() == "已复制"
        cards_and_buttons(message)


def test_long_code_wraps_without_losing_text_and_can_scroll_vertically(window, qapp):
    source = "\n".join(f"row_{index} = '" + "x" * 150 + "'" for index in range(40))
    message = window._start_message("assistant", fenced(source))
    window.resize(940, 820)
    settle(qapp)

    cards, buttons = cards_and_buttons(message)
    assert len(cards) == 1
    assert buttons[0]._code_text.strip() == source
    document = message.body.document()
    block = document.firstBlock()
    visual_lines = 0
    while block.isValid():
        visual_lines += block.layout().lineCount()
        block = block.next()
    assert visual_lines > len(source.splitlines())
    assert window.transcript.verticalScrollBar().maximum() > 0
    assert cards[0].height() > window.transcript.viewport().height()
    assert_text_fits(message)


def test_restored_preview_keeps_the_card_of_a_long_fenced_answer(window, qapp):
    """回归：历史恢复的预览不许把「完整的代码」的框切丢。

    真实场景：一条远超预览预算的 ```java 回复，按字符数硬切时预览里的
    围栏不再闭合——`_framed_ranges()` 匹配不到闭合围栏，代码卡片连同
    复制按钮一起消失（用户反馈的丢框，见 history_window.fence_safe_cut）。
    """
    code = "\n".join(
        f'        books.put("{index:013d}", new Book("{index:013d}", "书 {index}"));'
        for index in range(260)
    )
    tail = "补充说明：" + "需要单元测试或者打包镜像的话再告诉我。" * 500
    full = "好的，这是书架服务的完整实现。\n\n" + fenced(code, "java") + "\n\n" + tail
    assert len(code) > ASSISTANT_PREVIEW_CHARS
    assert len(full) > ASSISTANT_PREVIEW_CHARS + FENCE_OVERSHOOT_CHARS

    cut = fence_safe_cut(full, ASSISTANT_PREVIEW_CHARS)
    assert ASSISTANT_PREVIEW_CHARS < cut < len(full)    # 切点被顺到围栏里，没到消息末尾

    # 与 _build_conversation 同一路径：先开一条空助手消息，再逐段 append 安全切片
    message = window._start_message("assistant", "", historical=True)
    message.append(full[:cut])
    settle(qapp)

    cards, buttons = cards_and_buttons(message)
    assert len(cards) == 1
    assert buttons[0]._code_text.strip() == code.strip()   # 框里是完整代码，不是半截

    # 剩下的尾巴仍然走「查看全文」：展开后卡片与复制按钮都要回来
    message.set_body_preview(full)
    settle(qapp)
    assert message.body_expand_button is not None
    assert not message.body_expand_button.isHidden()
    message.expand_body()
    settle(qapp)
    cards, buttons = cards_and_buttons(message)
    assert len(cards) == 1
    assert buttons[0]._code_text.strip() == code.strip()

    # 对照：按字符数硬切（修复前的行为）会让围栏失闭合，卡片直接消失
    naive = window._start_message("assistant", full[:ASSISTANT_PREVIEW_CHARS])
    settle(qapp)
    assert len(naive.body._code_cards) == 1  # Unclosed fences now retain their streaming card.


def test_restoring_a_huge_code_answer_does_not_storm_the_document(window, qapp, monkeypatch):
    """回归：超长 ```java 回复的重建不许把 GUI 线程卡成「无响应」。

    真实场景：图书馆管理系统那条会话，整块代码随预览落屏（fence_safe_cut
    把切点顺到闭合围栏）。修复前每次格式合并都会让 documentSizeChanged
    同步触发整份文档重排 + 每个代码块重丈量，一次 append 放大成 355 次
    全量遍历、约 6 秒的 GUI 阻塞——快速来回点会话就是「无响应」。
    现在逐 run 的样式合并改在草稿文档上完成，围栏内只记脏标记。
    """
    code = "\n".join(
        f'        shelf.add(new Book("{index:013d}"));' for index in range(480)
    )
    full = "好的，这是完整的实现。\n\n" + fenced(code, "java") + "\n\n补充说明：这是尾巴。"
    cut = fence_safe_cut(full, ASSISTANT_PREVIEW_CHARS)
    # 前提：整块代码确实在预览里落屏（否则这个回归就白测了）。
    assert ASSISTANT_PREVIEW_CHARS < cut <= ASSISTANT_PREVIEW_CHARS + FENCE_OVERSHOOT_CHARS

    from codepulse.desktop.chat import desktop_chat

    full_passes = []
    original = desktop_chat.ChatMessage._refresh_code_overlays

    def counting(self, *args):
        if not getattr(self, "_defer_depth", 0):
            full_passes.append(1)
        return original(self, *args)

    monkeypatch.setattr(desktop_chat.ChatMessage, "_refresh_code_overlays", counting)

    message = window._start_message("assistant", "", historical=True)
    started = monotonic()
    message.append(full[:cut])
    settle(qapp)
    elapsed = monotonic() - started
    print(f"\n[long code append] elapsed={elapsed:.3f}s full_passes={len(full_passes)}")

    # 修复前这里是数百次全量遍历、几秒钟；现在只留个位数。
    assert len(full_passes) <= 20, f"{len(full_passes)} full overlay passes"
    assert elapsed < 2.5, f"one code answer took {elapsed:.2f}s to append"

    # 观感不许退化：卡片、复制按钮、语法色、折行都还在。
    cards, buttons = cards_and_buttons(message)
    assert len(cards) == 1
    assert buttons[0]._code_text.strip() == code.strip()
    colours = set()
    block = message.body.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            colour = iterator.fragment().charFormat().foreground()
            if colour.style() != Qt.BrushStyle.NoBrush and colour.color().isValid():
                colours.add(colour.color().name())
            iterator += 1
        block = block.next()
    assert len(colours) >= 3, f"syntax colours missing: {colours}"


def test_code_card_recalculates_height_when_chat_font_size_changes(window, qapp):
    message = window._start_message(
        "assistant", "周围正文比较长，保持消息列足够宽。" * 30 + "\n\n" + fenced(SHORT_CODE)
    )
    settle(qapp)
    initial = cards_and_buttons(message)[0][0]
    initial_width, initial_height = initial.width(), initial.height()
    original_size = window.preferences.chat_font_size
    assert window._apply_settings(
        replace(window.preferences, chat_font_size=18), changed_fields={"chat_font_size"}
    )
    settle(qapp)
    enlarged = cards_and_buttons(message)[0][0]
    assert abs(enlarged.width() - initial_width) <= 2
    assert enlarged.height() > initial_height
    assert window._apply_settings(
        replace(window.preferences, chat_font_size=original_size), changed_fields={"chat_font_size"}
    )
    settle(qapp)
    restored = cards_and_buttons(message)[0][0]
    assert abs(restored.width() - initial_width) <= 2
    assert abs(restored.height() - initial_height) <= 2
    assert_text_fits(message)


def laid_out_line_count(message):
    """正文文档里实际排版出来的行数（折行后），用于判断是否真的重新换行。"""
    block = message.body.document().firstBlock()
    total = 0
    while block.isValid():
        layout = block.layout()
        total += layout.lineCount() if layout is not None else 0
        block = block.next()
    return total


def test_wide_and_narrow_layouts_keep_cards_full_width(window, qapp):
    message = window._start_message(
        "assistant", fenced(SHORT_CODE) + "\n\n第二段代码要随窗口换行。\n\n" + fenced(REFLOW_CODE)
    )
    window.resize(1920, 880)
    settle(qapp)
    wide_cards, _ = cards_and_buttons(message)
    short_width, long_width = (card.width() for card in wide_cards)
    assert abs(short_width - long_width) <= 2
    long_height = wide_cards[1].height()
    wide_lines = laid_out_line_count(message)

    window.resize(940, 820)
    settle(qapp)
    narrow_cards, _ = cards_and_buttons(message)
    assert abs(narrow_cards[0].width() - narrow_cards[1].width()) <= 2
    assert narrow_cards[0].width() < short_width
    narrow_lines = laid_out_line_count(message)
    # 先确认真的多折了行，再看高度：只断言高度时，"两档都没折"和"折得一样多"
    # 是同一种表现，报错信息也指不出原因。
    assert narrow_lines > wide_lines, (
        f"窄列 {narrow_cards[0].width()}px 没有比宽列 {short_width}px 多折行："
        f"{wide_lines} 行 → {narrow_lines} 行"
    )
    assert narrow_cards[1].height() > long_height, (
        f"代码卡片没有随折行变高：{long_height}px（{wide_lines} 行）"
        f" → {narrow_cards[1].height()}px（{narrow_lines} 行）"
    )
    assert_text_fits(message)


def test_transcript_scroll_keeps_card_and_copy_button_attached_to_the_message(window, qapp):
    source = "前面的正文需要多行展示。\n\n" * 50 + fenced(SHORT_CODE)
    message = window._start_message("assistant", source)
    settle(qapp)
    window.transcript.follow_bottom = False
    scrollbar = window.transcript.verticalScrollBar()
    assert scrollbar.maximum() > 100
    scrollbar.setValue(0)
    settle(qapp)
    cards, buttons = cards_and_buttons(message)
    card_geometry = cards[0].getRect()
    button_geometry = buttons[0].geometry()
    original_top = message.body.mapTo(window, QPoint(0, 0)).y()

    scrollbar.setValue(scrollbar.maximum() // 2)
    settle(qapp)
    cards, buttons = cards_and_buttons(message)
    assert cards[0].getRect() == card_geometry
    assert buttons[0].geometry() == button_geometry
    assert original_top - message.body.mapTo(window, QPoint(0, 0)).y() == scrollbar.value()


def test_transcript_scrollbar_uses_a_thin_transparent_handle(window, qapp):
    from codepulse.desktop.chat.desktop_chat import RevealScrollBar

    bar = window.transcript.verticalScrollBar()
    assert isinstance(bar, RevealScrollBar)
    style = bar.styleSheet()
    assert "width:10px" in style
    # 10px 槽中把手占 7px，右侧仍留 2px。
    assert "margin:0 2px 0 1px" in style
    assert "border-radius:3px" in style
    assert "min-height:28px" in style
    assert "background:transparent" in style
    # 把手的显形由 RevealScrollBar 自绘，QSS 底色必须是透明的。
    assert "QScrollBar::handle:vertical { background:transparent" in style
    rect = bar.handle_rect()
    assert rect.width() == 7
    assert bar.width() - rect.right() - 1 == 2


def test_transcript_scrollbar_reveals_only_while_hovered(window, qapp):
    from codepulse.desktop.chat.desktop_chat import RevealScrollBar

    bar = window.transcript.verticalScrollBar()
    assert isinstance(bar, RevealScrollBar)
    assert bar.reveal_target() == 0.0
    bar._hovered = True
    bar.sync_reveal()
    QTest.qWait(bar.FADE_MS + 80)
    assert bar._reveal > 0.99
    bar._hovered = False
    bar.sync_reveal()
    QTest.qWait(bar.FADE_MS + 80)
    assert bar._reveal < 0.01


def test_transcript_scrollbar_darkens_when_the_handle_is_hovered(window, qapp):
    """色档与左侧栏一致：显形是 scrollbar，压到把手上再深一档 scrollbar_hover。"""
    from codepulse.desktop.chat.desktop_chat import RevealScrollBar

    bar = window.transcript.verticalScrollBar()
    assert isinstance(bar, RevealScrollBar)
    # A real document owns this range; the scroll area resets a manually
    # assigned range while processing its pending layout events.
    window._start_message('assistant', '\n\n'.join(f'会话内容 {index}' for index in range(80)))
    settle(qapp)
    assert bar.maximum() > 0
    assert bar.ink_token() == "scrollbar"
    bar.sync_handle_hover(bar.handle_rect().center())
    assert bar._handle_hovered
    assert bar.ink_token() == "scrollbar_hover"
    # 只在槽里、没压到把手：回到常规档。
    bar.sync_handle_hover(QPoint(0, bar.handle_rect().center().y()))
    assert not bar._handle_hovered
    assert bar.ink_token() == "scrollbar"


@pytest.mark.parametrize("window_width", [940, 1280, 1920])
@pytest.mark.parametrize("scrollbar_width", [6, 10, 16])
def test_scrollbar_gutter_does_not_change_composer_alignment(window, qapp, window_width, scrollbar_width):
    assert window._apply_settings(replace(window.preferences, scrollbar_width=scrollbar_width),
                                  changed_fields={"scrollbar_width"})
    window.resize(window_width, 880)
    user = window._start_message("user", "请检查边缘对齐。")
    message = window._start_message("assistant", fenced(LONG_CODE))
    settle(qapp)

    composer_right = right_edge(window.composer, window)
    bar = window.transcript.verticalScrollBar()
    scrollbar_left = bar.mapTo(window, QPoint(0, 0)).x()
    # 留白取 max(25, 滚动条宽度)：滚动条比 25 宽时卡片右缘正好落在槽位左缘上，
    # 既不越过正文，也不再额外留 14px 净空（那会把两侧留白抬到 42/46）。
    assert scrollbar_left - composer_right >= 0
    from codepulse.desktop.shell.desktop_window_shape import MAIN_PANEL_MARGIN

    stage_right = window.stage.mapTo(window, QPoint(0, 0)).x() + window.stage.width()
    assert abs(scrollbar_left + bar.width() - stage_right) <= 1
    assert abs(scrollbar_left + bar.width() - (window.width() - MAIN_PANEL_MARGIN)) <= 1
    assert abs(right_edge(user.user_bubble, window) - composer_right) <= 2
    for card in cards_and_buttons(message)[0]:
        card_right = message.body.viewport().mapTo(window, QPoint(0, 0)).x() + card.right()
        assert scrollbar_left - card_right >= 0


def test_smaller_default_font_applies_without_overwriting_theme(window, qapp):
    user = window._start_message("user", "新的聊天字号。")
    message = window._start_message("assistant", fenced(SHORT_CODE))
    settle(qapp)

    # 默认字号跟着 `font_catalog.BODY_SIZE` 走（现在是 14），这里不再钉死具体数字：
    # 要锁的是"默认字号能落到消息与输入框上，且没顺手把主题改回浅色"。
    default_size = Preferences().chat_font_size
    assert window.preferences.chat_font_size == default_size
    assert user.body.font().pixelSize() == default_size
    assert message.body.font().pixelSize() == default_size
    assert window.input.font().pixelSize() == default_size
    assert window.preferences.theme == "dark"
    assert window._settings.value("preferences/theme") == "dark"
