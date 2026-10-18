"""Settings palettes and native styles, following the resolved app theme."""
from __future__ import annotations

import re
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QWidget, QPushButton

from . import desktop_theme as theme

ROOT_PROPERTY = "_codepulseSettingsRoot"
LIGHT_PALETTE = {
    "page": "#eeedf5", "shell": "#fbfaff", "nav": "#f2effa", "panel": "#ffffff",
    "panel_end": "#faf9fd", "field": "#f3f1f9", "border": "#ddd8e9",
    "soft": "#e7e2ef", "text": "#29243b", "muted": "#80788f", "sub": "#625b73",
    "accent": "#7c61cc", "accent_end": "#9c7cd7", "selected": "#ece5fb",
    "hover": "#f2edf9", "primary_ink": "#ffffff", "preview": "#e9e0f4",
    "preview_end": "#dcd5eb", "preview_border": "#cbb9e1",
    "success": "#38765e", "success_bg": "#eaf3ee", "disabled": "#aaa3b5",
}
DARK_PALETTE = {
    "page": "#0b0c17", "shell": "#171927", "nav": "#191a2b", "panel": "#212333",
    "panel_end": "#1b1d2c", "field": "#2c2d40", "border": "#34364a",
    "soft": "#2c2e40", "text": "#f5f3ff", "muted": "#9196ac", "sub": "#bbbdd0",
    "accent": "#a79aff", "accent_end": "#d6a4ff", "selected": "#302a49",
    "hover": "#282638", "primary_ink": "#160e2c", "preview": "#342b52",
    "preview_end": "#212237", "preview_border": "#4c3b70",
    "success": "#7dd6ae", "success_bg": "#243a39", "disabled": "#66677d",
}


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
    QWidget { background: transparent; color: @text; }
    QWidget[settingsTypography="true"] { font-family: "Microsoft YaHei UI"; font-size: 13px; font-weight: 400; }
    QFrame#settingsShell { background: @shell; border: 1px solid @border; border-radius: 18px; }
    QWidget#settingsNavigation { background: @nav; border-right: 1px solid @border; border-top-left-radius: 18px; border-bottom-left-radius: 18px; }
    QFrame#settingsWorkspaceHeader { background: transparent; border-bottom: 1px solid @soft; }
    QFrame#settingsFormGroup, QFrame#settingsToolTile, QFrame#settingsModelItem {
        background: qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 @panel,stop:1 @panel_end);
        border: 1px solid @border; border-radius: 13px;
    }
    QFrame#settingsModelItem[activeProvider="true"] { border: 1px solid @accent; }
    QFrame#settingsPreviewPanel { background: transparent; border: none; }
    QFrame#settingsPreviewCard {
        background: qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 @preview,stop:1 @preview_end);
        border: 1px solid @preview_border; border-radius: 15px;
    }
    QFrame#settingsTip { background: @panel_end; border: 1px solid @border; border-radius: 12px; }
    QLabel#settingsModelMark { background: @selected; color: @accent; border-radius: 10px; font-size: 19px; font-weight: 600; }
    QFrame#settingsFooter { background: @shell; border-top: 1px solid @border; border-bottom-right-radius: 18px; }
    QLabel#settingsNavTitle { font-size: 17px; font-weight: 600; color: @text; }
    QLabel#settingsHeaderContext { color: @muted; font-size: 11px; }
    QLabel#settingsEyebrow { font-size: 10px; letter-spacing: 1px; color: @accent; font-weight: 600; }
    QLabel#settingsPageTitle { font-size: 25px; font-weight: 600; color: @text; }
    QLabel#settingsSectionTitle, QLabel#settingsPreviewTitle { font-size: 13px; font-weight: 600; color: @text; }
    QLabel#settingsNavCaption { color: @muted; font-size: 11px; }
    QLineEdit#settingsSearch { background: @field; color: @text; border: 1px solid @border; border-radius: 8px; padding: 7px 10px; font-size: 11px; }
    QLineEdit#settingsSearch:focus { border-color: @accent; }
    QListWidget#settingsCategories { border: none; background: transparent; outline: none; padding: 0; }
    QListWidget#settingsCategories::item { padding: 10px 12px; margin: 3px 0; border: 1px solid transparent; border-left: 3px solid transparent; border-radius: 9px; color: @muted; }
    QListWidget#settingsCategories::item:selected { background: @selected; color: @text; border: 1px solid @preview_border; border-left: 3px solid @accent; }
    QListWidget#settingsCategories::item:hover:!selected { background: @hover; color: @text; }
    QTabBar#appearanceTabs::tab { background: @panel; color: @muted; padding: 7px 12px; border: 1px solid @border; }
    QTabBar#appearanceTabs::tab:selected { background: @selected; color: @accent; border-color: @accent; }
    QPushButton { background: @field; border: 1px solid @border; border-radius: 8px; padding: 6px 12px; color: @sub; }
    QPushButton:hover { background: @hover; border-color: @accent; }
    QPushButton:pressed { background: @selected; }
    QPushButton:focus { border-color: @accent; }
    QPushButton:disabled { color: @disabled; border-color: @soft; }
    QPushButton#settingsClose { background: @field; border: 1px solid @border; padding: 0; font-size: 20px; color: @muted; }
    QPushButton#settingsClose:hover { background: @hover; color: @text; }
    QPushButton#settingsReset { background: transparent; border: none; color: @accent; padding: 5px 0; font-size: 11px; }
    QScrollArea, QStackedWidget { background: transparent; border: none; }
    QScrollBar:vertical { background: transparent; width: 7px; margin: 0; }
    QScrollBar::handle:vertical { background: @border; border-radius: 3px; min-height: 30px; margin: 0 1px; }
    QScrollBar::handle:vertical:hover { background: @muted; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
    QScrollArea#modelFormScroll QScrollBar:vertical { width: 9px; }
    QScrollArea#modelFormScroll QScrollBar::handle:vertical { background: @muted; }
    """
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


def adapt_sheet(template, p):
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
    return re.sub(r"#[0-9a-fA-F]{6}\b", replace, template)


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
            widget.setStyleSheet(adapt_sheet(template, p))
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
    from PySide6.QtWidgets import QListWidget
    from .desktop_settings_widgets import category_icon
    categories = root.findChild(QListWidget, "settingsCategories")
    if categories is not None:
        for index in range(categories.count()):
            categories.item(index).setIcon(category_icon(index, p["accent"] if index == categories.currentRow() else p["muted"]))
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
        widget.setProperty("settingsTypography", True)
        previous = widget.font()
        font = QFont("Microsoft YaHei UI")
        if previous.pixelSize() > 0:
            font.setPixelSize(previous.pixelSize())
        else:
            font.setPointSizeF(previous.pointSizeF())
        font.setStyleStrategy(QFont.StyleStrategy.PreferOutline | QFont.StyleStrategy.PreferAntialias)
        widget.setFont(font)
        if isinstance(widget, QPushButton):
            widget.setProperty("settingsControl", True)
            if widget.maximumHeight() >= 30:
                widget.setMinimumHeight(30)
    refresh_surface(root)
