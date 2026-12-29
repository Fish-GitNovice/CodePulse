"""Font preferences must survive Qt stylesheet polishing and streamed Markdown."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QLabel

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.agent import ToolPhase, ToolEvent
from codepulse.desktop.chat.desktop_chat import ToolRecord


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="offline", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "user-config.yaml"
    client.ensurePolished()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def text_fragments(browser):
    block = browser.document().firstBlock()
    while block.isValid():
        merged = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                fmt = fragment.charFormat()
                sig = (
                    tuple(fmt.fontFamilies()),
                    fmt.fontFixedPitch(),
                    fmt.fontWeight(),
                    fmt.fontItalic(),
                    fmt.font().pixelSize(),
                    fmt.foreground().color().rgba(),
                    fmt.fontHintingPreference(),
                    fmt.fontStyleStrategy(),
                )
                pos = fragment.position()
                length = fragment.length()
                if merged and merged[-1][0] + merged[-1][1] == pos and merged[-1][2] == sig:
                    p0, pl, s, txt, f0 = merged[-1]
                    merged[-1] = (p0, pl + length, s, txt + fragment.text(), f0)
                else:
                    merged.append((pos, length, sig, fragment.text(), fmt))
            iterator += 1
        for _, _, _, text, fmt in merged:
            if text.strip():
                yield text, fmt
        block = block.next()


def test_selected_family_survives_parent_qss_polish_and_theme_switch(window):
    # The parent specifies the default Segoe UI + Noto Sans SC stack. Local family
    # declarations must preserve a user's deliberate alternate face when Qt repolishes it.
    family = "Microsoft YaHei UI"
    preferences = replace(window.preferences, chat_font_family=family, chat_font_size=18)
    message = window._start_message("user", "输入框与正文的字体应一致")
    window._apply_appearance(preferences)
    for mode in ("light", "dark", "light"):
        window.apply_theme(mode)
        window.input.ensurePolished()
        message.body.ensurePolished()
        assert window.input.font().families()[:2] == [typography.LATIN_FONT_FAMILY, family]
        assert message.body.font().families()[:2] == [typography.LATIN_FONT_FAMILY, family]
        assert window.input.font().pixelSize() == 18
        assert message.body.font().pixelSize() == 18
        assert typography.font_css(family) in window.input.styleSheet()
        assert typography.font_css(family) in message.body.styleSheet()
        assert all(fmt.fontFamilies()[:2] == [typography.LATIN_FONT_FAMILY, family]
                   for _, fmt in text_fragments(message.body))


@pytest.mark.parametrize("family", [typography.FONT_FAMILY, "Segoe UI"])
def test_markdown_render_flags_survive_stream_deltas_without_losing_emphasis(window, family):
    preferences = replace(window.preferences, chat_font_family=family, chat_font_size=18)
    window._apply_appearance(preferences)
    message = window._start_message("assistant", "")
    message.append("正文与 **加粗文字**，以及 *斜体文字*、`inline code`。\n\n```python\nvalue = 1\n```\n")
    message.append("\n代码后的普通文字。")
    fragments = list(text_fragments(message.body))
    assert any("加粗文字" in text and fmt.fontWeight() == 700 for text, fmt in fragments)
    assert any("斜体文字" in text and fmt.fontItalic() for text, fmt in fragments)
    assert any("inline code" in text and fmt.fontFixedPitch() for text, fmt in fragments)
    for text, fmt in fragments:
        code = fmt.fontFixedPitch()
        inline_code = code and "inline code" in text
        expected = typography.text_font(18, mono=code, family=family)
        if not code and fmt.fontWeight() >= 600:
            expected = typography.emphasis_font(18, family=family)
        assert fmt.fontHintingPreference() == expected.hintingPreference()
        assert fmt.fontStyleStrategy() == expected.styleStrategy()
        assert fmt.fontFamilies() == expected.families()
        if inline_code:
            assert fmt.fontWeight() == typography.font_weight(family, mono=False)
            assert fmt.font().pixelSize() == round(18 * typography.INLINE_CODE_SCALE)
        elif code or fmt.fontWeight() < 600:
            assert fmt.fontWeight() == expected.weight()
        assert fmt.foreground().color().alpha() == 255


def test_the_card_shadow_and_conversation_fade_survive(window):
    # 空会话的问候标题（按时间问候）回来了，这里守另外两件事：
    # 输入卡不再挂模糊投影（现版是有描边的内嵌卡，见 LiquidPanel.paintEvent 的
    # composer 分支），而对话区顶部的边缘渐隐必须还在——它常被"去模糊"顺手删掉。
    assert window.findChild(QLabel, "hero") is not None
    assert window.composer.graphicsEffect() is None
    assert window.transcript.viewport().graphicsEffect() is window.transcript.edge_fade


def test_heading_and_bold_text_keep_the_body_rendering_settings(window):
    message = window._start_message('assistant',
        '建议的修复优先级\n\n**建议的修复优先级**\n\n## 建议的修复优先级')
    for mode in ('light', 'dark', 'light'):
        window.apply_theme(mode)
        fragments = list(text_fragments(message.body))
        regular = next(fmt for text, fmt in fragments if fmt.fontWeight() == typography.font_weight())
        bold = [fmt for text, fmt in fragments if fmt.fontWeight() >= 600]
        assert len(bold) >= 2
        for fmt in bold:
            assert fmt.fontFamilies() == regular.fontFamilies()
            assert fmt.fontHintingPreference() == regular.fontHintingPreference()
            assert fmt.fontStyleStrategy() == regular.fontStyleStrategy()
            assert fmt.fontLetterSpacingType() == regular.fontLetterSpacingType()
            assert fmt.fontLetterSpacing() == regular.fontLetterSpacing()


def test_tool_output_keeps_regular_monospace_under_rounded_parent_qss(window):
    record = ToolRecord(ToolEvent("font-check", "run", {"command": "echo test"}, ToolPhase.START), window)
    record.content.ensurePolished()
    font = record.content.font()
    assert font.families()[0] == typography.CODE_FONT_FAMILY
    assert "Consolas" in font.families()
    assert font.weight() == 400
    assert font.styleStrategy() == typography.text_font(14, mono=True).styleStrategy()


def test_interface_family_stays_separate_from_reading_and_code_across_refreshes(window):
    from PySide6.QtGui import QFontInfo
    from codepulse.desktop.theme.desktop_popup import refresh_popup_fonts
    from codepulse.font_catalog import UI_FONT_FAMILY
    from codepulse.glass.controls import GlassSessionPopup

    message = window._start_message('assistant', '正文 **重点** 与 `inline code`')
    nav_button = window.sidebar_navigation.settings_destination
    menu = GlassSessionPopup(window, [('打开文件夹', lambda: None)])
    try:
        for size, family, mode in [(13, 'Segoe UI', 'light'), (18, typography.FONT_FAMILY, 'dark'),
                                   (16, 'Segoe UI', 'light')]:
            window._apply_appearance(replace(window.preferences, chat_font_family=family, chat_font_size=size))
            window.apply_theme(mode)
            refresh_popup_fonts(menu)
            QApplication.processEvents()
            for widget in (window, nav_button, menu.rows[0], window.recent_heading):
                widget.ensurePolished()
                assert QFontInfo(widget.font()).family() == typography.LATIN_FONT_FAMILY
                assert widget.font().families()[:2] == [typography.LATIN_FONT_FAMILY, UI_FONT_FAMILY]
            reading = typography.font_families(family)
            assert window.input.font().families() == reading
            assert message.body.font().families() == reading
            assert window.input.font().pixelSize() == size
            fragments = list(text_fragments(message.body))
            assert all(fmt.fontFamilies() == typography.font_families(family, mono=fmt.fontFixedPitch())
                       for _, fmt in fragments)
            assert any(fmt.fontFixedPitch() for _, fmt in fragments)
            assert any(fmt.fontWeight() == 700 for _, fmt in fragments)
    finally:
        menu.close()


def test_desktop_code_never_sets_unprotected_demibold_weights(qapp):
    """Direct setWeight(DemiBold / 550..699) bypasses apply_font_weight and turns CJK Thin."""
    import ast
    from pathlib import Path

    desktop_dir = Path(typography.__file__).parents[1]
    files = [*desktop_dir.rglob('*.py'), *desktop_dir.parent.joinpath('glass').glob('*.py')]
    offenders = []
    for path in files:
        if path.name == 'desktop_typography.py':
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'setWeight'
                    and node.args):
                arg = node.args[0]
                if isinstance(arg, ast.Attribute) and arg.attr == 'DemiBold':
                    offenders.append((path.name, node.lineno, 'DemiBold'))
                elif isinstance(arg, ast.Constant) and isinstance(arg.value, int) and 550 <= arg.value < 700:
                    offenders.append((path.name, node.lineno, arg.value))
                elif (isinstance(arg, ast.Call)
                      and isinstance(arg.func, ast.Attribute)
                      and arg.func.attr == 'Weight'
                      and arg.args
                      and isinstance(arg.args[0], ast.Constant)
                      and isinstance(arg.args[0].value, int)
                      and 550 <= arg.args[0].value < 700):
                    offenders.append((path.name, node.lineno, arg.args[0].value))
    assert not offenders, f'Unprotected DemiBold/600 setWeight calls: {offenders}'


def test_context_popup_usage_avoids_thin_cjk_fallback_and_uses_ui_stack(window):
    """Regression: ContextPopup must not override apply_font_weight(600) via QSS font-weight:600."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QImage, QPainter, QTextLayout
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.shell.desktop_panels import ContextPopup
    from codepulse.font_catalog import FONT_FAMILY, LATIN_FONT_FAMILY, UI_FONT_STACK_CSS

    popup = ContextPopup(window)
    try:
        popup.set_values(
            32200, 128000, 96000, 13800,
            breakdown=[('消息', 22100, '#3b82f6', False, []), ('剩余空间', 95800, '', True, [])],
            cache_stats=[('已复用缓存', 13800, '#3b82f6'), ('未复用缓存', 17400, '#f59e0b')],
        )
        popup.ensurePolished()
        QApplication.processEvents()
        assert 'font-weight:600' not in popup.usage.styleSheet()
        assert UI_FONT_STACK_CSS in popup.usage.styleSheet()
        usage_font = popup.usage.font()
        title_font = popup._title.font()
        assert usage_font.weight() == 700

        def cjk_ink(font, text):
            image = QImage(240, 40, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            with QPainter(image) as painter:
                painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
                painter.setFont(font)
                painter.setPen(QColor('black'))
                painter.drawText(4, 0, 232, 40, Qt.AlignmentFlag.AlignVCenter, text)
            return sum(memoryview(image.constBits())[3::4])

        if FONT_FAMILY in __import__('PySide6.QtGui', fromlist=['QFontDatabase']).QFontDatabase.families():
            layout = QTextLayout(popup.usage.text(), usage_font)
            layout.beginLayout()
            line = layout.createLine()
            line.setLineWidth(300)
            layout.endLayout()
            run_families = {run.rawFont().familyName() for run in layout.glyphRuns()}
            assert run_families == {LATIN_FONT_FAMILY, FONT_FAMILY}
            assert cjk_ink(usage_font, '已使用') >= cjk_ink(title_font, '已使用') * 1.10
    finally:
        popup.deleteLater()


def test_style_usage_label_and_activity_headings_avoid_thin_cjk_fallback(window, monkeypatch):
    """Regression: style_usage_label must normalize 600 -> 700 in QSS so CJK never renders Thin."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter
    from PySide6.QtWidgets import QApplication
    from codepulse.desktop.shell import desktop_task_center as center
    from codepulse.desktop.shell.desktop_usage_kit import style_usage_label
    from codepulse.font_catalog import FONT_FAMILY

    regular = QLabel('暂无进行中的任务', window)
    demibold = QLabel('暂无进行中的任务', window)
    try:
        style_usage_label(regular, 16, 400, color='@ink')
        style_usage_label(demibold, 16, 600, color='@ink')
        regular.ensurePolished()
        demibold.ensurePolished()
        assert 'font-weight:600' not in demibold.styleSheet()
        assert 'font-weight:700' in demibold.styleSheet()
        assert demibold.font().weight() == 700

        if FONT_FAMILY in QFontDatabase.families():
            def cjk_ink(font, text):
                image = QImage(260, 40, QImage.Format.Format_ARGB32_Premultiplied)
                image.fill(Qt.GlobalColor.transparent)
                with QPainter(image) as painter:
                    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
                    painter.setFont(font)
                    painter.setPen(QColor('black'))
                    painter.drawText(4, 0, 252, 40, Qt.AlignmentFlag.AlignVCenter, text)
                return sum(memoryview(image.constBits())[3::4])

            assert cjk_ink(demibold.font(), '暂无进行中的任务') >= cjk_ink(regular.font(), '暂无进行中的任务') * 1.15
    finally:
        regular.deleteLater()
        demibold.deleteLater()

    monkeypatch.setattr(center, 'active_tasks', lambda _w: [])
    window._open_runtime()
    window._runtime_page.refresh()
    window._open_inbox()
    QApplication.processEvents()
    try:
        task_heading = next(
            lbl for lbl in window._runtime_page.findChildren(QLabel)
            if lbl.text() == '暂无进行中的任务'
        )
        inbox_title = next(
            lbl for lbl in window._inbox_page.findChildren(QLabel)
            if lbl.text() == '通知中心'
        )
        for lbl in (task_heading, inbox_title):
            lbl.ensurePolished()
            assert 'font-weight:600' not in lbl.styleSheet()
            assert lbl.font().weight() == 700
    finally:
        window._inbox_page.hide()
