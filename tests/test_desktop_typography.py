"""Bundled outlines and predictable text rendering at fractional scale factors."""
import pytest

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontInfo, QImage, QPainter, QRawFont
from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_typography as typography
from codepulse.font_catalog import BUNDLED_FAMILY, CODE_FONT_FAMILY, FONT_FAMILY, LATIN_FONT_FAMILY


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


def test_bundled_medium_and_bold_resolve_without_system_install(qapp):
    families = typography.load_bundled_fonts()
    assert BUNDLED_FAMILY in families
    assert LATIN_FONT_FAMILY in families
    assert CODE_FONT_FAMILY in families
    assert set(QFontDatabase.styles(BUNDLED_FAMILY)) >= {"Medium", "Bold"}
    assert set(QFontDatabase.styles(LATIN_FONT_FAMILY)) >= {"Regular", "Medium", "SemiBold", "Bold"}
    assert set(QFontDatabase.styles(CODE_FONT_FAMILY)) >= {"Regular", "Medium", "Bold"}
    font = typography.text_font(family=BUNDLED_FAMILY)
    info = QFontInfo(font)
    assert info.family() == BUNDLED_FAMILY and info.styleName() == "Medium"
    assert font.families()[:2] == [BUNDLED_FAMILY, LATIN_FONT_FAMILY]
    font.setWeight(QFont.Weight.Bold)
    assert QFontInfo(font).styleName() == "Bold"
    rounded_raw = QRawFont.fromFont(font)
    assert all(rounded_raw.supportsCharacter(ord(character)) for character in "帧率1440×900 38.3 FPS")
    code_font = typography.text_font(family=BUNDLED_FAMILY, mono=True)
    assert QFontInfo(code_font).family() == CODE_FONT_FAMILY
    cjk_font = QFont(BUNDLED_FAMILY)
    cjk_font.setWeight(QFont.Weight.Medium)
    cjk_raw = QRawFont.fromFont(cjk_font)
    assert all(cjk_raw.supportsCharacter(ord(character)) for character in "新任务项目最近取消选择输入框")
    assert typography.load_bundled_fonts() == families


def test_default_reading_face_uses_clear_native_sans(qapp):
    from codepulse.desktop.theme.desktop_ui import UI_STACK, ui_font

    assert FONT_FAMILY == "Noto Sans SC"
    assert LATIN_FONT_FAMILY == "Inter"
    assert typography.LIGHT_INK == "#1a1c1f"
    assert typography.LIGHT_STRONG_INK == typography.LIGHT_INK
    assert UI_STACK[:2] == (LATIN_FONT_FAMILY, FONT_FAMILY)
    assert typography.text_font(14).families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]
    assert ui_font(14).families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]
    assert QFontInfo(typography.control_font(14)).styleName() == "Medium"
    assert typography.control_font(14).families() == ui_font(14).families()
    if LATIN_FONT_FAMILY in QFontDatabase.families():
        assert QFontInfo(typography.text_font(14)).family() == LATIN_FONT_FAMILY
        assert QFontInfo(typography.emphasis_font(14)).styleName() == "Bold"


def test_sidebar_uses_bundled_medium_without_changing_reading_fonts(qapp):
    from codepulse.desktop.theme.desktop_ui import navigation_font, ui_font

    normal = navigation_font(13)
    selected = navigation_font(13, 700)
    assert QFontInfo(normal).family() == LATIN_FONT_FAMILY
    assert normal.families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]
    assert QFontInfo(normal).styleName() == 'Medium'
    assert QFontInfo(selected).styleName() == 'Bold'
    assert normal.pixelSize() == selected.pixelSize() == typography.ui_px(13)
    assert ui_font(13).families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]
    assert typography.text_font(13).families()[:2] == [LATIN_FONT_FAMILY, FONT_FAMILY]


def test_default_chat_keeps_mixed_text_in_one_face_and_preserves_ui_and_code_fonts(qapp):
    from PySide6.QtGui import QTextLayout
    from codepulse.desktop.theme.desktop_ui import display_font, mono_font, navigation_font, ui_font

    def families_for(text, font):
        layout = QTextLayout(text, font)
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(600)
        layout.endLayout()
        return {run.rawFont().familyName() for run in layout.glyphRuns()}

    for size in (13, 16, 18):
        for factory in (typography.text_font, typography.emphasis_font):
            font = factory(size, family=FONT_FAMILY)
            if FONT_FAMILY in QFontDatabase.families() and LATIN_FONT_FAMILY in QFontDatabase.families():
                assert families_for("实测帧率 1440×900 共 339 发 38.3 FPS", font) == {LATIN_FONT_FAMILY, FONT_FAMILY}
            rounded = factory(size, family=BUNDLED_FAMILY)
            assert families_for("实测帧率 1440×900 共 339 发 38.3 FPS", rounded) == {BUNDLED_FAMILY}
            assert typography.font_families(font.families()) == font.families()
    for font in (
        typography.text_font(14),
        typography.control_font(14),
        typography.emphasis_font(14),
        ui_font(14),
        display_font(20),
        navigation_font(13),
    ):
        assert families_for("Java Web 3.2.0", font) == {LATIN_FONT_FAMILY}
    for font in (
        typography.text_font(14, mono=True),
        typography.workspace_mono_font(14),
        mono_font(12),
    ):
        assert families_for("Java Web 3.2.0", font) == {CODE_FONT_FAMILY}
    if FONT_FAMILY in QFontDatabase.families():
        for font in (
            typography.text_font(14),
            typography.control_font(14),
            typography.emphasis_font(14),
            typography.workspace_mono_font(14),
            ui_font(14),
            navigation_font(13),
        ):
            assert families_for("图书管理系统", font) == {FONT_FAMILY}


@pytest.mark.parametrize('ratio', [1., 1.25, 1.5, 2.])
@pytest.mark.parametrize('backdrop,ink', [('#f2f2f2', '#181818'), ('#1b1b1b', '#dedede')])
def test_sidebar_text_keeps_greyscale_edges_on_opaque_surfaces(qapp, ratio, backdrop, ink):
    from codepulse.desktop.theme.desktop_ui import navigation_font

    image = QImage(round(340 * ratio), round(42 * ratio), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    background = QColor(backdrop)
    image.fill(background)
    with QPainter(image) as painter:
        painter.setFont(navigation_font(13))
        painter.setPen(QColor(ink))
        typography.draw_sidebar_text(painter, QRectF(5, 3, 320, 36), '上传文件到 GitHub · 最近会话')
    glyphs = [image.pixelColor(x, y) for y in range(image.height()) for x in range(image.width())
              if image.pixelColor(x, y) != background]
    assert glyphs
    assert all(color.red() == color.green() == color.blue() for color in glyphs)
    assert any(0 < abs(color.red() - background.red()) < 100 for color in glyphs)


@pytest.mark.parametrize('family', [FONT_FAMILY, BUNDLED_FAMILY, 'Segoe UI'])
def test_emphasis_keeps_body_family_spacing_and_raster_settings(qapp, family):
    normal = typography.text_font(18, family=family)
    bold = typography.emphasis_font(18, family=family)
    assert normal.families() == bold.families()
    assert QFontInfo(normal).family() == QFontInfo(bold).family()
    assert normal.pixelSize() == bold.pixelSize()
    assert normal.hintingPreference() == bold.hintingPreference()
    assert normal.styleStrategy() == bold.styleStrategy()
    assert normal.letterSpacingType() == bold.letterSpacingType()
    assert normal.letterSpacing() == bold.letterSpacing()
    assert normal.kerning() == bold.kerning()
    assert QFontInfo(bold).weight() > QFontInfo(normal).weight()


@pytest.mark.parametrize('ratio', [1., 1.25, 1.5])
def test_selected_weight_actually_paints_more_ink_instead_of_thin(qapp, ratio):
    from codepulse.desktop.theme.desktop_ui import ui_font

    if FONT_FAMILY not in QFontDatabase.families():
        pytest.skip('Reference family is not installed on this host')
    ink = []
    for weight in (400, 500, 600, 700):
        font = ui_font(14, weight, tracking=0)
        assert QFontInfo(font).styleName() in {'Regular', 'Medium', 'SemiBold', 'Bold'}
        image = QImage(round(500*ratio), round(44*ratio), QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(ratio)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            painter.setFont(font)
            painter.setPen(QColor('black'))
            painter.drawText(5, 0, 490, 44, Qt.AlignmentFlag.AlignVCenter,
                             'deepseek-r1-distill-llama-70b 15 选择模型')
        ink.append(sum(image.pixelColor(x, y).alpha()
                       for y in range(image.height()) for x in range(image.width())))
    # Google Sans Code resolves native Regular/Medium/SemiBold/Bold while CJK falls
    # back to bundled Medium/Bold, so ink increases monotonically without Thin regressions.
    assert ink[1] >= ink[0]
    assert ink[2] > ink[1] * 1.05 and ink[3] >= ink[2]


def test_desktop_styles_only_request_real_native_weights(qapp):
    import ast
    import re
    from pathlib import Path

    if FONT_FAMILY not in QFontDatabase.families():
        pytest.skip('Reference family is not installed on this host')
    # Regular remains valid for code, terminal and explicit reading alternates.
    weights = {400, *(int(QFontDatabase.weight(FONT_FAMILY, style))
                      for style in QFontDatabase.styles(FONT_FAMILY))}
    # 桌面模块已按职责分组，扫描要从包根递归，不能只看 typography 自己所在的目录。
    desktop_dir = Path(typography.__file__).parents[1]
    files = [*desktop_dir.rglob('*.py'), *desktop_dir.parent.joinpath('glass').glob('*.py')]
    unsupported = []
    for path in files:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        docs = {id(node.value) for node in ast.walk(tree)
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                # 排除 WebEngine HTML/CSS 的 @font-face 字重范围声明（如 font-weight: 100 900），仅拦截 Qt 单值字重
                unsupported.extend((path.name, value) for value in re.findall(r'font-weight\s*:\s*(\d+)\b(?!\s+\d)', node.value)
                                   if int(value) not in weights)
    assert not unsupported, f'CSS weights can resolve to thin variable faces: {unsupported}'


@pytest.mark.parametrize("ratio", [1., 1.25, 1.5, 2.])
def test_text_renders_antialiased_outlines_at_target_pixel_ratio(qapp, ratio):
    font = typography.text_font(16)
    assert font.styleStrategy() & QFont.StyleStrategy.PreferAntialias
    assert font.styleStrategy() & QFont.StyleStrategy.NoSubpixelAntialias
    assert font.styleStrategy() & QFont.StyleStrategy.PreferOutline
    assert not font.styleStrategy() & QFont.StyleStrategy.NoAntialias
    assert font.hintingPreference() == QFont.HintingPreference.PreferFullHinting
    image = QImage(round(400*ratio), round(52*ratio), QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    # Match the application's translucent backing store. DirectWrite may use
    # LCD subpixels on an opaque QImage even when NoSubpixelAntialias is asked.
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(font)
        painter.setPen(QColor("black"))
        painter.drawText(5, 0, 390, 52, Qt.AlignmentFlag.AlignVCenter, "圆润清晰的中文与 CodePulse 123")
    colors = [image.pixelColor(x, y) for y in range(image.height()) for x in range(image.width())]
    assert any(color.alpha() > 235 for color in colors)
    assert any(20 < color.alpha() < 235 for color in colors)
    assert all(color.red() == color.green() == color.blue() for color in colors)


def test_code_keeps_regular_monospace_and_same_rendering_strategy(qapp):
    font = typography.text_font(16, mono=True)
    assert font.families()[0] == CODE_FONT_FAMILY
    assert "Consolas" in font.families()
    assert font.fixedPitch() and font.weight() == QFont.Weight.Normal
    assert font.styleStrategy() == typography.TEXT_STRATEGY


def test_tool_titles_match_selected_size_for_live_and_new_rows(qapp):
    from codepulse.desktop.chat.desktop_chat import RowTitle
    from codepulse.desktop.theme.desktop_scaling import apply_font_size

    title = RowTitle()
    title.set_row('read', 'C:/项目/说明.md')
    try:
        for size in (13, 14, 16, 18, 14):
            expected_size = max(12, size)
            apply_font_size(title, size)
            new_title = RowTitle()
            try:
                for row in (title, new_title):
                    row.ensurePolished()
                    qapp.processEvents()
                    assert row.verb_font.pixelSize() == expected_size
                    assert row.argument_font.pixelSize() == expected_size
                    assert row.font().pixelSize() == expected_size
                    assert row.verb_font.weight() == QFont.Weight.Normal
                    assert row.argument_font.weight() == QFont.Weight.Normal
                    assert row.height() >= row.fontMetrics().height() + 2
            finally:
                new_title.deleteLater()
    finally:
        apply_font_size(title, typography.BODY_SIZE)
        title.deleteLater()


@pytest.mark.parametrize('size', [13, 15, 18])
def test_tool_latin_glyphs_use_compact_ui_text(qapp, size):
    from codepulse.desktop.chat.desktop_chat import ChatMessage, RowTitle
    from codepulse.desktop.theme.desktop_scaling import apply_font_size
    from codepulse.preferences import Preferences

    message = ChatMessage('assistant', '')
    apply_font_size(message, size)
    message.apply_appearance(Preferences(chat_font_size=size))
    message.append('- `RiskGuard-面试学习指南.md`')
    title = RowTitle()
    title.set_row('read', 'C:/项目/RiskGuard-面试学习指南.md')
    expected_tool_size = max(12, size)
    try:
        fragment = message.body.document().find('RiskGuard').charFormat()
        assert fragment.fontFixedPitch()
        body_font = fragment.font()
        assert body_font.families()[0] == CODE_FONT_FAMILY
        for tool_font in (title.verb_font, title.argument_font):
            assert not tool_font.fixedPitch()
            assert QFontInfo(tool_font).family() == QFontInfo(typography.text_font(expected_tool_size, scaled=False)).family()
            assert tool_font.pixelSize() == expected_tool_size
            assert body_font.pixelSize() == round(size * typography.INLINE_CODE_SCALE)
            assert body_font.weight() == typography.font_weight()
            assert tool_font.styleStrategy() == body_font.styleStrategy()
            assert tool_font.letterSpacing() == 100
            assert QFontInfo(tool_font).family() == LATIN_FONT_FAMILY
    finally:
        apply_font_size(message, typography.BODY_SIZE)
        title.deleteLater()
        message.deleteLater()


@pytest.mark.parametrize('family', [FONT_FAMILY, BUNDLED_FAMILY, 'Segoe UI'])
def test_activity_titles_follow_their_message_body_font(qapp, family):
    from PySide6.QtGui import QFontMetricsF
    from codepulse.agent import ToolPhase, ToolEvent
    from codepulse.desktop.chat.desktop_chat import ChatMessage
    from codepulse.preferences import Preferences
    from codepulse.tool import Result

    message = ChatMessage('assistant', '')
    try:
        # The application UI scale deliberately differs from this message.
        message.apply_appearance(Preferences(chat_font_size=18, chat_font_family=family))
        event = ToolEvent('font', 'read', {'path': 'ai_service.py'}, ToolPhase.END, Result('ok', False))
        message.stream.tool(event, immediate=True)
        message.append('function calling LangGraph Agent')
        record = message.activity.records['font']
        for size, chosen in [(18, family), (13, FONT_FAMILY), (17, family)]:
            message.apply_appearance(Preferences(chat_font_size=size, chat_font_family=chosen))
            qapp.processEvents()
            body_font = message.body.document().find('function').charFormat().font()
            expected_size = max(12, size)
            assert record.toggle.verb_font.weight() == QFont.Weight.Normal
            assert record.toggle.argument_font.weight() == QFont.Weight.Normal
            for title_font in (record.toggle.verb_font, record.toggle.argument_font):
                expected_font = typography.text_font(expected_size, family=chosen, scaled=False)
                expected_font.setWeight(title_font.weight())
                assert title_font.families() == body_font.families()
                assert title_font.pixelSize() == expected_size
                assert body_font.pixelSize() == size
                assert QFontMetricsF(title_font).horizontalAdvance('function calling LangGraph Agent') == pytest.approx(
                    QFontMetricsF(expected_font).horizontalAdvance('function calling LangGraph Agent'))
    finally:
        message.deleteLater()


def test_ui_px_scales_a_design_value_exactly_once(qapp):
    """`ui_px` 是唯一的缩放口径：设计尺寸乘以当前倍率，一次到位。

    重构把散落各处的 `* scale` / `round(size*1.4)` 收成一个函数。这条断言钉住它的
    数学定义——基准字号下是恒等映射（设计尺寸就是像素尺寸），换到其它字号时严格
    等于 `round(设计值 × 倍率)`，不做二次取整、也不再叠加别的系数。
    """
    typography.set_ui_font_size(typography.BODY_SIZE)
    for value in (11, 13, 18, 24, 38):
        assert typography.ui_px(value) == value, f"{value} 在基准字号下不该被改动"
    try:
        for size in (13, 15, 17, 18):
            typography.set_ui_font_size(size)
            scale = size / typography.BODY_SIZE
            for value in (11, 13, 24, 38):
                assert typography.ui_px(value) == max(1, round(value * scale))
    finally:
        typography.set_ui_font_size(typography.BODY_SIZE)


def test_ui_px_does_not_compound_when_a_control_is_remeasured(qapp):
    """控件高度记的是**设计值**，字号变化后从设计值重算，不叠乘两次。

    曾经的写法把 `ui_px` 的结果再喂回 `ui_px`（换字号时按当前像素高度重设），
    高字号下 34px 的按钮会被放大两次。`set_ui_height` 因此把设计高度存进控件属性，
    重贴时只读这一个值。
    """
    from PySide6.QtWidgets import QWidget

    widget = QWidget()
    typography.set_ui_font_size(typography.BODY_SIZE)
    typography.set_ui_height(widget, 34)
    assert widget.property("_typographyControlHeight") == 34
    assert widget.minimumHeight() == widget.maximumHeight() == 34
    try:
        typography.set_ui_font_size(18)
        typography.set_ui_height(widget, widget.property("_typographyControlHeight"))
        expected = max(1, round(34 * 18 / typography.BODY_SIZE))
        assert widget.minimumHeight() == widget.maximumHeight() == expected
        assert widget.minimumHeight() != round(expected * 18 / typography.BODY_SIZE), "高度被叠乘了两次"
    finally:
        typography.set_ui_font_size(typography.BODY_SIZE)
        typography.set_ui_height(widget, widget.property("_typographyControlHeight"))
        assert widget.minimumHeight() == 34
        widget.deleteLater()


def test_ui_px_keeps_zero_and_a_one_pixel_floor_inside_the_clamped_range(qapp):
    """边界：0 保持 0（无边距不该被撑成 1px），最小值不归零，字号被夹在 13–18。"""
    typography.set_ui_font_size(typography.BODY_SIZE)
    assert typography.ui_px(0) == 0
    try:
        typography.set_ui_font_size(13)
        assert typography.ui_px(1) == 1
        typography.set_ui_font_size(4)  # 低于下限 → 夹到 13
        assert typography.ui_scale() == 13 / typography.BODY_SIZE
        typography.set_ui_font_size(96)  # 高于上限 → 夹到 18
        assert typography.ui_scale() == 18 / typography.BODY_SIZE
        assert typography.ui_px(1) >= 1
    finally:
        typography.set_ui_font_size(typography.BODY_SIZE)
