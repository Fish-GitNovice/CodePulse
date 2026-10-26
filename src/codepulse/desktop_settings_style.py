"""Settings palettes and native styles, following the resolved app theme."""
from __future__ import annotations

import re
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QWidget, QPushButton

from . import desktop_theme as theme

ROOT_PROPERTY = "_codepulseSettingsRoot"
# Settings and model forms share the workbench semantic palettes.
def _settings_palette(t):
    roles = {"page":"canvas", "shell":"canvas", "nav":"canvas", "panel":"canvas",
             "panel_end":"canvas", "field":"canvas", "border":"border", "soft":"hairline",
             "text":"ink", "muted":"muted", "sub":"ink_soft", "accent":"accent",
             "accent_end":"accent_strong", "focus":"focus", "selected":"selected", "hover":"hover",
             "primary_ink":"accent_ink", "preview":"sheet_alt", "preview_end":"field",
             "preview_border":"border_strong", "success":"positive", "success_bg":"positive_soft",
             "disabled":"faint", "mono":"muted", "danger":"danger"}
    return {role:t[token] for role, token in roles.items()}

LIGHT_PALETTE = _settings_palette(theme.DESIGN_TOKENS[theme.LIGHT])
DARK_PALETTE = _settings_palette(theme.DESIGN_TOKENS[theme.DARK])


def palette():
    return DARK_PALETTE if theme.is_dark() else LIGHT_PALETTE


# Compatibility names for shared controls/tests; these are the light palette.
SURFACE = LIGHT_PALETTE["page"]
NAVIGATION = LIGHT_PALETTE["nav"]
SELECTED = LIGHT_PALETTE["selected"]
HOVER = LIGHT_PALETTE["hover"]
ACCENT = LIGHT_PALETTE["accent"]


def stylesheet(p):
    sheet = """
    QWidget { background: transparent; color: @text;
        font-family: __FONT_STACK_CSS__; font-size:14px; font-weight:400; }
    QWidget#settingsPage, QWidget#settingsScrollCanvas { background: transparent; }
    QWidget[settingsTypography="true"] {
        font-family: __FONT_STACK_CSS__;
        font-size: 14px; font-weight: 400;
    }
    /* 底色由 SettingsPage.paintEvent 沿窗口外形填充：设置页铺满阅读区，
       底边就是窗口底边，样式表的矩形底色会把下方两个圆角盖成直角。 */
    QFrame#settingsShell { background: transparent; border: none; border-radius: 0; }
    QWidget#settingsNavigation {
        background: @nav; border-right: 1px solid @border;
        border-top-left-radius: 10px; border-bottom-left-radius: 10px;
    }
    QFrame#settingsWorkspaceHeader { background: transparent; border-bottom: 1px solid @soft; }
    QFrame#settingsFormGroup {
        background: transparent; border: none;
        border-radius: 0;
    }
    QFrame#settingRow { border: none; border-bottom: 1px solid @soft; border-radius: 0; }
    QLabel#settingDescription { color: @muted; font-size:13px; }
    QFrame#settingsModelItem { background: transparent; border:none; border-bottom:1px solid @border; border-radius:0; }
    QFrame#providerCard { background:transparent; border:none; border-bottom:1px solid @soft; border-radius:0; }
    QFrame#providerEditor { background:@shell; border:none; border-radius:0; }
    QWidget#providerModeTabs { background:@selected; border-radius:12px; }
    QPushButton#providerMode {
        background:transparent; border:1px solid transparent; border-radius:9px;
        color:@muted; padding:5px 14px; font-size:14px;
    }
    QPushButton#providerMode:checked { background:@panel; border:1px solid @border; color:@text; }
    QPushButton#providerMode:hover:!checked { background:@hover; }
    QFrame#providerEditor QLineEdit, QFrame#providerEditor QComboBox {
        background:@panel; color:@text; border:1px solid @border; border-radius:10px;
        padding:7px 10px; min-height:20px;
    }
    QFrame#providerEditor QComboBox QLineEdit { background:transparent; border:none; padding:0; }
    QFrame#providerEditor QLineEdit:focus { border-color:@preview_border; }
    QPushButton#providerAction, QPushButton#providerRevealKey {
        background:transparent; color:@text; border:1px solid @border;
        border-radius:9px; padding:5px 12px;
    }
    QPushButton#providerAction:hover, QPushButton#providerRevealKey:hover { background:@hover; }
    QPushButton#providerPrimary {
        background:@text; color:@shell; border:1px solid @text; border-radius:11px; padding:7px 16px;
    }
    QPushButton#providerPrimary:hover { background:@sub; }
    QPushButton#providerPrimary:disabled { background:@disabled; border-color:@disabled; color:@shell; }
    QPushButton#providerAction:disabled { color:@disabled; }
    QPushButton#providerDisclosure {
        background:transparent; border:none; color:@muted; padding:3px 0; text-align:left;
    }
    QPushButton#providerDisclosure:hover { color:@text; }
    QFrame#providerModelRow { background:transparent; border:none; border-bottom:1px solid @soft; border-radius:0; }
    QFrame#settingsPreviewPanel { background: transparent; border: none; }
    QFrame#settingsPreviewCard {
        background: @preview; border: 1px solid @preview_border; border-radius: 9px;
    }
    QFrame#settingsTip { background: @panel_end; border: 1px solid @border; border-radius: 8px; }
    QLabel#settingsModelMark {
        background: @selected; color: @accent; border-radius: 8px;
        font-size:20px; font-weight: 400;
    }
    QFrame#settingsFooter {
        background: @shell; border-top: 1px solid @border;
        border-bottom-right-radius: 12px; border-bottom-left-radius: 12px;
    }
    QLabel#settingsNavTitle { font-size:21px; font-weight: 700; color: @text; }
    QLabel#settingsHeaderContext { color: @muted; font-size:12px; }
    QLabel#settingsEyebrow {
        font-size:10px; letter-spacing: 1px; color: @muted; font-weight: 400;
    }
    QLabel#settingsPageTitle { font-size:25px; font-weight: 700; color: @text; }
    QLabel#settingsSectionTitle, QLabel#settingsPreviewTitle {
        font-size:13px; font-weight: 400; color: @muted;
    }
    QLabel#settingsNavCaption { color: @muted; font-size:12px; }
    QLineEdit#settingsSearch {
        background: @field; color: @text; border: 1px solid @border;
        border-radius: 6px; padding: 7px 10px; font-size:12px;
    }
    QLineEdit#settingsSearch:focus { background: @panel; }
    QWidget#settingsTabStrip { background: transparent; border-right: 1px solid @soft; }
    QListWidget#settingsCategories { border: none; background: transparent; outline: none; padding: 0; }
    QListWidget#settingsCategories::item {
        padding: 7px 12px; margin: 2px 0; border: 1px solid transparent;
        border-radius: 5px; color: @muted;
    }
    QListWidget#settingsCategories::item:selected {
        background: @selected; color: @accent; border: 1px solid transparent;
    }
    QListWidget#settingsCategories::item:hover:!selected { background: @hover; color: @text; }
    QListWidget#settingsCategories::item:focus { background: @hover; }
    QTabBar#appearanceTabs::tab {
        background: transparent; color: @muted; padding: 7px 12px;
        border: 1px solid @border;
    }
    QTabBar#appearanceTabs::tab:selected { background: @selected; color: @accent; }
    QPushButton {
        background: @field; border: 1px solid @border; border-radius: 6px;
        padding: 6px 12px; color: @sub;
    }
    QPushButton:hover { background: @hover; border-color: @preview_border; color: @text; }
    QPushButton:pressed { background: @selected; }
    QPushButton:focus { background: @hover; }
    QPushButton:disabled { color: @disabled; border-color: @soft; background: @soft; }
    QPushButton#settingsClose {
        background: @field; border: 1px solid @border; padding: 0;
        font-size:20px; color: @muted;
    }
    QPushButton#settingsClose:hover { background: @hover; color: @text; }
    QPushButton#settingsReset {
        background: transparent; border: none; color: @accent;
        padding: 5px 0; font-size:12px;
    }
    QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
        background: @panel; color: @text; border: 1px solid @border;
        border-radius: 6px; padding: 5px 9px; min-height: 22px;
    }
    QComboBox:hover, QSpinBox:hover { border-color: @preview_border; }
    QWidget#settingsContentColumn QComboBox {
        background:@hover; border:1px solid transparent; border-radius:10px;
        padding:5px 12px; min-height:26px;
    }
    QComboBox:focus, QSpinBox:focus { background: @field; }
    QCheckBox { color:@text; font-weight:400; spacing:7px; }
    QCheckBox::indicator { width:15px; height:15px; border:1px solid @preview_border; border-radius:3px; background:@panel; }
    QCheckBox::indicator:checked { background:@accent; border-color:@accent; image:url(__CHECK__); }
    QComboBox::drop-down { width:24px; border:none; background:transparent; }
    QComboBox::down-arrow { image:url(__ARROW_DOWN__); width:8px; height:6px; }
    QSpinBox::up-button, QSpinBox::down-button { width:20px; border:0; border-left:1px solid @border; background:transparent; }
    QSpinBox::up-arrow { image:url(__ARROW_UP__); width:8px; height:6px; }
    QSpinBox::down-arrow { image:url(__ARROW_DOWN__); width:8px; height:6px; }
    QScrollArea, QStackedWidget { background: transparent; border: none; }
    QScrollBar:vertical { background: transparent; width: 7px; margin: 0; }
    QScrollBar::handle:vertical { background: @border; border-radius: 2px; min-height: 30px; margin: 0 2px; }
    QScrollBar::handle:vertical:hover { background: @muted; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
    QScrollArea#modelFormScroll QScrollBar:vertical { width: 9px; }
    QScrollArea#modelFormScroll QScrollBar::handle:vertical { background: @muted; }
    QWidget#preferencesHeader, QFrame#preferencesFooter { background: @shell; border:0; border-bottom:1px solid @border; }
    QFrame#preferencesFooter { border-top:1px solid @border; border-bottom:0; }
    QListWidget#settingsCategories::item { border:1px solid transparent; border-radius:10px; margin:2px 0; padding:6px 10px; }
    QListWidget#settingsCategories::item:selected { background:@selected; border:1px solid transparent; color:@accent; }
    QPushButton#settingsPrimary { background:@accent; color:@primary_ink; border:1px solid @accent; padding:6px 18px; }
    QPushButton#settingsPrimary:hover { background:@accent_end; }
    QFrame#preferenceSection { border:0; border-top:1px solid @soft; }
    QFrame#typographySpecimen { background:@panel; border:1px solid @border; border-radius:14px; }
    QToolTip {
        background: @text; color: @shell; border: none; border-radius: 4px;
        padding: 6px 10px; font-size:13px;
    }
    """
    from pathlib import Path
    from .font_catalog import FONT_STACK_CSS
    assets = Path(__file__).parent / "assets"
    sheet = sheet.replace("__ARROW_DOWN__", (assets / "scroll-down.svg").as_posix())
    sheet = sheet.replace("__ARROW_UP__", (assets / "scroll-up.svg").as_posix())
    sheet = sheet.replace("__FONT_STACK_CSS__", FONT_STACK_CSS)
    sheet = sheet.replace('__CHECK__', (assets / 'field-check.svg').as_posix())
    for key in sorted(p, key=len, reverse=True):
        sheet = sheet.replace("@" + key, p[key])
    return sheet


STYLE = stylesheet(LIGHT_PALETTE)


def _is_chat_preview(widget):
    while widget is not None:
        if widget.objectName() == "appearancePreview":
            return True
        widget = widget.parentWidget()
    return False


_TOKEN_ROLES = {
    "ink": "text", "ink_soft": "sub", "muted": "muted", "faint": "mono",
    "border": "border", "border_strong": "preview_border", "hairline": "soft",
    "accent": "accent", "accent_strong": "accent_end", "accent_soft": "selected",
    "sheet": "panel", "sheet_alt": "panel_end", "field": "field",
    "hover": "hover", "selected": "selected", "focus": "focus",
    "canvas": "panel", "positive": "success", "positive_soft": "success_bg",
    "warning": "accent_end", "warning_soft": "selected",
    "danger": "danger", "danger_soft": "selected", "white": "panel",
    "page": "page", "topbar": "shell", "sidebar": "nav",
}


def adapt_sheet(template, p, *, heading=False):
    """Translate existing local field/label styles without altering chat colors."""
    text_colors = {"#202124", "#263b33", "#414a56", "#17364f", "#28425f", "#1d4a22", "#344152"}
    muted_colors = {"#626970", "#9aa3ae", "#67717e", "#515b68", "#6b7871"}
    borders = {"#d3dae2", "#c3cbd6", "#e1e5ea", "#e4e7ea", "#dadfd8", "#cdd5ca", "#dce4ed", "#e0e4ea", "#d7dde5"}
    accents = {"#356c60", "#334d6e", "#253b55", "#2f74e0", "#3b82f6", "#79afe5", "#85add4",
               "#617790", "#70849d", "#7fa8d8", "#a9bcd4", "#a9bcd4", "#8db7e1"}
    def replace(match):
        value = match.group().lower()
        if value in text_colors:
            return p["text"]
        if value in muted_colors:
            return p["muted"]
        if value in borders:
            return p["border"]
        if value in accents:
            return p["accent"]
        if value in {"#e2edfb", "#e4e8ee", "#e8efe8"}:
            return p["selected"]
        if value in {"#f1f6fc", "#eceff3", "#f2f5ef"}:
            return p["hover"]
        if value in {"#17364f", "#253b55", "#285749"}:
            return p["text"]
        if value in {"#edf2ee", "#edf1e9"}:
            return p["success_bg"]
        if value == "#42624c":
            return p["success"]
        color = QColor(value)
        if color.isValid() and color.lightness() > 210:
            return p["field"]
        return value
    translated = re.sub(r"#[0-9a-fA-F]{6}\b", replace, template)
    if not heading:
        translated = re.sub(r'font-weight\s*:\s*(?:\d+|bold|normal)', 'font-weight:400', translated)
    return re.sub(r"@([a-z_]+)",
                  lambda match: p.get(_TOKEN_ROLES.get(match.group(1), ""), theme.token(match.group(1), match.group(0))),
                  translated)


def style_combo_popups(root):
    """把 root 子树里所有下拉框的**弹出列表**也贴成当前档配色。

    闭合态由 `_combo_style()` 管，弹层不行：Qt 把弹层做成独立的顶层窗口
    （``QComboBoxPrivateContainer``），它自带一套浅色 palette，父控件的样式表
    选择器（``QComboBox QFrame`` / ``> QFrame`` 都试过）打不中它，只有直接贴在
    它自己身上的样式才生效。所以这里单独贴一次；列表项配色仍由
    ``QComboBox QAbstractItemView`` 那条规则负责（那条是能命中的）。
    """
    from PySide6.QtWidgets import QComboBox

    p = palette()
    sheet = (
        f"background: {p['field']}; border: 1px solid {p['border']}; border-radius: 8px;"
    )
    for combo in root.findChildren(QComboBox):
        combo.view().window().setStyleSheet(sheet)


def refresh_surface(root):
    """Called after app theme refresh, including system appearance changes."""
    p = palette()
    if root.property(ROOT_PROPERTY):
        root.setStyleSheet(stylesheet(p))
    for widget in (root, *root.findChildren(QWidget)):
        widget.setProperty(theme.LIGHT_ISLAND_PROPERTY, False)
        widget.setProperty("lightIsland", False)
        widget.setProperty("_codepulseLightSurface", False)
        if _is_chat_preview(widget):
            continue
        template = widget.property(theme.STYLE_TEMPLATE_PROPERTY)
        if template and not widget.property(ROOT_PROPERTY):
            widget.setStyleSheet(adapt_sheet(template, p, heading=bool(widget.property('settingsPageHeading'))))
        elif widget is not root and widget.property(ROOT_PROPERTY):
            # 嵌套的设置面（模型表单弹窗自己也带 ROOT_PROPERTY）不会走到上面那
            # 条分支——它的模板被 finish_surface 清空了。漏掉这一步，切主题后
            # 弹窗内部控件翻档了、窗框/边框还停在旧档（实测仍含旧 shell 色）。
            widget.setStyleSheet(stylesheet(p))
        widget.update()
    qp = root.palette()
    for role, key in ((QPalette.ColorRole.Text, "text"), (QPalette.ColorRole.WindowText, "text"),
                      (QPalette.ColorRole.Base, "field"), (QPalette.ColorRole.Window, "shell"),
                      (QPalette.ColorRole.PlaceholderText, "muted"),
                      (QPalette.ColorRole.Highlight, "selected"), (QPalette.ColorRole.HighlightedText, "text")):
        qp.setColor(role, QColor(p[key]))
    root.setPalette(qp)
    preview = getattr(root, "_settings_palette_changed", None)
    if callable(preview):
        preview()
    style_combo_popups(root)
    root.update()


def finish_surface(root: QWidget, *, sheet=False):
    if sheet or root.objectName() == "settingsPage":
        root.setProperty(ROOT_PROPERTY, True)
        root.setProperty(theme.STYLE_TEMPLATE_PROPERTY, None)
    for widget in (root, *root.findChildren(QWidget)):
        if _is_chat_preview(widget):
            continue
        if widget.property("settingsFontSample"):
            widget.setProperty("settingsTypography", False)
            continue
        widget.setProperty("settingsTypography", True)
        previous = widget.font()
        # Settings use one regular system face; only page headings are bold.
        from .font_catalog import FONT_STACK
        font = QFont(FONT_STACK[0])
        font.setFamilies(list(FONT_STACK))
        from .desktop_typography import apply_font_weight
        apply_font_weight(font, 700 if widget.property('settingsPageHeading') else 400)
        if previous.pixelSize() > 0:
            font.setPixelSize(previous.pixelSize())
        else:
            font.setPointSizeF(previous.pointSizeF())
        font.setStyleStrategy(QFont.StyleStrategy.PreferOutline | QFont.StyleStrategy.PreferAntialias)
        widget.setFont(font)
        if isinstance(widget, QPushButton):
            widget.setProperty("settingsControl", True)
            if widget.maximumHeight() >= 30:
                widget.setMinimumHeight(max(30, widget.minimumHeight()))
    refresh_surface(root)
