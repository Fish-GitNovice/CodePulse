"""Bundled outlines and predictable text rendering at fractional scale factors."""
import pytest

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontInfo, QImage, QPainter, QRawFont
from PySide6.QtWidgets import QApplication

from codepulse import desktop_typography as typography


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


def test_bundled_medium_and_bold_resolve_without_system_install(qapp):
    families = typography.load_bundled_fonts()
    assert typography.FONT_FAMILY in families
    assert set(QFontDatabase.styles(typography.FONT_FAMILY)) >= {"Medium", "Bold"}
    font = typography.text_font()
    info = QFontInfo(font)
    assert info.family() == typography.FONT_FAMILY and info.styleName() == "Medium"
    font.setWeight(QFont.Weight.Bold)
    assert QFontInfo(font).styleName() == "Bold"
    raw = QRawFont.fromFont(font)
    assert all(raw.supportsCharacter(ord(character)) for character in "新聊天项目最近取消选择输入框CodePulse0123")
    assert typography.load_bundled_fonts() == families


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
    assert font.families()[0] == "Consolas"
    assert font.fixedPitch() and font.weight() == QFont.Weight.Normal
    assert font.styleStrategy() == typography.TEXT_STRATEGY
