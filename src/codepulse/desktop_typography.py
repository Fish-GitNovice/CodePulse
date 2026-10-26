"""Shared native typography; translucent paint must never fade the text.

文字颜色在这里「按主题在运行时可换」：`set_dark()` 直接改写 `INK` / `MUTED` /
`ERROR` 三个模块属性。**调用方必须 `from . import desktop_typography as typography`
之后用 `typography.INK` 取值**——写成 `from .desktop_typography import INK` 的话，
名字在导入那一刻就绑死了，切主题看不到任何变化（这正是一开始"theme 字段落了盘却
没人读"的翻版）。

字族同理，但**只有一个来源**：`FONT_STACK`。界面上任何要写字体名的地方（样式表、
QFont、偏好默认值、设置里的下拉）都从这里取，别就地再写一份字面量——否则换字体时
总会漏掉几处，表现为"局部没变"。
"""
from pathlib import Path
from functools import lru_cache

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication

from .font_catalog import BODY_SIZE, FONT_FAMILY, FONT_STACK, FONT_STACK_CSS, UI_SIZE, font_css, font_families, font_weight

# The rounded family is bundled with its SIL OFL license. Medium (500) keeps
# small CJK strokes substantial; Bold (700) is a separate native face.
TEXT_STRATEGY = (QFont.StyleStrategy.PreferOutline | QFont.StyleStrategy.PreferAntialias
                 | QFont.StyleStrategy.NoSubpixelAntialias)

CHAT_LETTER_SPACING = 100.
CHAT_LINE_HEIGHT_RATIO = 1.65
CHAT_PARAGRAPH_GAP = 10
_ui_font_size = BODY_SIZE
_font_bases = {}


def ui_scale():
    return _ui_font_size / BODY_SIZE


def ui_px(value):
    """Scale a design-space font or control measurement, exactly once."""
    return max(1, round(value * ui_scale())) if value else 0


def set_ui_height(widget, height):
    """Keep a control's design height for live changes and new popups alike."""
    widget.setProperty("_typographyControlHeight", height)
    widget.setFixedHeight(ui_px(height))


def set_ui_font_size(size):
    global _ui_font_size
    _ui_font_size = max(12, min(24, int(size)))
    _font_bases.clear()


def remember_font(font, size):
    _font_bases[font.key()] = size
    return font


def font_base(font, fallback=None):
    return _font_bases.get(font.key(), fallback)


def chat_line_height(size):
    return round(size * CHAT_LINE_HEIGHT_RATIO)

LIGHT_INK = "#202124"
LIGHT_MUTED = "#626970"
LIGHT_ERROR = "#b4233b"
DARK_INK = "#e7e9ea"
DARK_MUTED = "#a5acb4"
DARK_ERROR = "#ff9a8c"

INK = LIGHT_INK
MUTED = LIGHT_MUTED
ERROR = LIGHT_ERROR


def set_dark(is_dark: bool) -> None:
    """主题切换时改写三个文本色常量。"""
    global INK, MUTED, ERROR
    INK = DARK_INK if is_dark else LIGHT_INK
    MUTED = DARK_MUTED if is_dark else LIGHT_MUTED
    ERROR = DARK_ERROR if is_dark else LIGHT_ERROR


def user_font_dir(user_dir: str | Path | None = None) -> Path:
    """用户字体目录：`~/.codepulse/fonts/`。"""
    return Path(user_dir) if user_dir is not None else Path.home() / ".codepulse" / "fonts"


_USER_FONTS_LOADED: list[str] | None = None
_BUNDLED_FONTS_LOADED: list[str] | None = None


@lru_cache(maxsize=128)
def _native_weight_style(family, weight, italic):
    styles = [(int(QFontDatabase.weight(family, style)), style)
              for style in QFontDatabase.styles(family)
              if QFontDatabase.italic(family, style) == italic]
    if not styles:
        return None
    return min(styles, key=lambda item: (abs(item[0]-weight), -item[0]))


def apply_font_weight(font: QFont, weight: int) -> QFont:
    """Pin a real face: Windows variable fonts can paint an inferred 600 as Thin."""
    base = font_base(font)
    font.setStyleName('')
    font.setWeight(QFont.Weight(weight))
    if QGuiApplication.instance() is not None and font.families():
        native = _native_weight_style(font.families()[0], int(weight), font.italic())
        if native:
            actual, name = native
            font.setWeight(QFont.Weight(actual))
            font.setStyleName(name)
    return remember_font(font, base) if base is not None else font


def configure_high_dpi():
    """Preserve native 125%/150% scale factors before creating QApplication."""
    if QGuiApplication.instance() is None:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)


def load_bundled_fonts() -> list[str]:
    global _BUNDLED_FONTS_LOADED
    if QGuiApplication.instance() is None:
        return []
    if _BUNDLED_FONTS_LOADED is None:
        families = []
        for path in sorted((Path(__file__).parent / "assets" / "fonts").glob("*.ttf")):
            font_id = QFontDatabase.addApplicationFont(str(path))
            if font_id >= 0:
                families.extend(QFontDatabase.applicationFontFamilies(font_id))
        _BUNDLED_FONTS_LOADED = list(dict.fromkeys(families))
        _native_weight_style.cache_clear()
    return list(_BUNDLED_FONTS_LOADED)


def load_user_fonts(user_dir: str | Path | None = None) -> list[str]:
    """把用户字体目录里的 .ttf/.otf 注册进 Qt，返回加载到的字族名。

    同时加载随客户端分发的 OFL 圆体；可选的用户字体仍留在用户目录。
    必须在 QApplication 之后调用；提前调用不注册，也不缓存失败结果。

    进程内只跑一次：重复 `addApplicationFont` 会在 Qt 的字体库里堆重复条目。
    """
    global _USER_FONTS_LOADED
    if QGuiApplication.instance() is None:
        return []
    bundled = load_bundled_fonts()
    if _USER_FONTS_LOADED is not None:
        return list(dict.fromkeys([*bundled, *_USER_FONTS_LOADED]))
    directory = user_font_dir(user_dir)
    families: list[str] = []
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if path.suffix.lower() not in {".ttf", ".otf", ".ttc"}:
                continue
            font_id = QFontDatabase.addApplicationFont(str(path))
            if font_id >= 0:
                families.extend(QFontDatabase.applicationFontFamilies(font_id))
    _USER_FONTS_LOADED = families
    _native_weight_style.cache_clear()
    return list(dict.fromkeys([*bundled, *families]))


def text_font(size=BODY_SIZE, *, mono=False, family=None, scaled=True):
    # Controls constructed outside main() must resolve the same bundled face.
    load_bundled_fonts()
    font = QFont("Consolas" if mono else family or FONT_FAMILY)
    font.setFamilies(font_families(family, mono=mono))
    font.setPixelSize(ui_px(size) if scaled else round(size))
    font.setWeight(QFont.Weight(font_weight(family, mono=mono)))
    # Request fitted glyph outlines at the actual screen DPI. Keep normal
    # antialiasing: disabling it makes small Chinese characters jagged.
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    # Grayscale AA avoids coloured LCD fringes on translucent wallpaper layers.
    # Render vector outlines directly at the target DPR, without a blurred copy.
    font.setStyleStrategy(TEXT_STRATEGY)
    font.setKerning(True)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, CHAT_LETTER_SPACING)
    font.setFixedPitch(mono)
    return remember_font(font, size) if scaled else font


def emphasis_font(size=BODY_SIZE, *, family=None, scaled=True):
    """Use the same family and raster settings as body text, with a native bold face."""
    font = text_font(size, family=family, scaled=scaled)
    return apply_font_weight(font, QFont.Weight.Bold)
