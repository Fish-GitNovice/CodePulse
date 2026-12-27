"""键盘快捷键速查表：分组列表 + 即时搜索。

帮助菜单和 Ctrl+/ 都落到这一个窗口。只登记桌面上真的接了线的组合——速查表
和实际行为对不上，比没有这张表更糟；新增快捷键时在 ``SECTIONS`` 里补一行即可。
"""
from __future__ import annotations

import json
import re
from typing import Any

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QKeySequence, QPainter, QPalette, QShortcut
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.settings.desktop_settings_backdrop import present_backdrop
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, paint_popup_shadow, popup_card_border
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_ui import MONO_STACK, font_css
from codepulse.glass.dialog import GlassDialog

SHORTCUTS_SETTINGS_KEY = "shortcuts/custom_json"

# 桌面上真实接线的可自定义快捷键清单（单一事实源，供设置页、主窗运行时与速查表共用）。
CUSTOMIZABLE_SHORTCUTS: tuple[dict[str, Any], ...] = (
    {"group": "常用与导航", "id": "newChat", "label": "新建对话", "keys": ["Ctrl", "N"]},
    {"group": "常用与导航", "id": "commandPalette", "label": "全局搜索与命令面板", "keys": ["Ctrl", "K"]},
    {"group": "常用与导航", "id": "openPrefs", "label": "打开偏好设置", "keys": ["Ctrl", ","]},
    {"group": "常用与导航", "id": "searchPrefs", "label": "查找 / 搜索设置", "keys": ["Ctrl", "F"]},
    {"group": "常用与导航", "id": "openShortcuts", "label": "打开键盘快捷键", "keys": ["Ctrl", "/"]},
    {"group": "常用与导航", "id": "stopGen", "label": "中断生成 / 退出查找", "keys": ["Esc"]},
    {"group": "常用与导航", "id": "toggleLeftSide", "label": "显示 / 收起项目栏", "keys": ["Ctrl", "\\"]},
    {"group": "常用与导航", "id": "toggleSide", "label": "显示 / 收起右侧栏", "keys": ["Ctrl", "B"]},
    {"group": "常用与导航", "id": "selectProject", "label": "选择最近项目", "keys": ["Ctrl", "Alt", "Shift", "O"]},
)


def shortcut_sequence_str(keys: list[str] | tuple[str, ...]) -> str:
    """Convert JS/UI key tokens into a Qt QKeySequence string."""
    parts = [str(k).strip() for k in (keys or ()) if str(k).strip()]
    return "+".join(parts)


def load_custom_shortcuts(settings) -> list[dict[str, Any]]:
    """Load saved custom shortcuts merged onto CUSTOMIZABLE_SHORTCUTS."""
    saved: list[dict[str, Any]] = []
    if settings is not None:
        try:
            raw = settings.value(SHORTCUTS_SETTINGS_KEY, "")
            if isinstance(raw, str) and raw.strip():
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    saved = [item for item in parsed if isinstance(item, dict)]
        except Exception:
            saved = []
    by_id = {str(item.get("id") or ""): item for item in saved if item.get("id")}
    result: list[dict[str, Any]] = []
    for default in CUSTOMIZABLE_SHORTCUTS:
        match = by_id.get(default["id"])
        keys = match.get("keys") if isinstance(match, dict) else None
        valid_keys = (
            [str(k).strip() for k in keys if str(k).strip()]
            if isinstance(keys, list) and keys
            else list(default["keys"])
        )
        result.append({
            "group": default["group"],
            "id": default["id"],
            "label": default["label"],
            "keys": valid_keys,
        })
    return result


def save_custom_shortcuts(settings, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and persist customizable shortcuts into QSettings."""
    by_id = {
        str(item.get("id") or ""): item
        for item in (items or ())
        if isinstance(item, dict) and item.get("id")
    }
    normalized: list[dict[str, Any]] = []
    for default in CUSTOMIZABLE_SHORTCUTS:
        match = by_id.get(default["id"])
        keys = match.get("keys") if isinstance(match, dict) else None
        valid_keys = (
            [str(k).strip() for k in keys if str(k).strip()]
            if isinstance(keys, list) and keys
            else list(default["keys"])
        )
        normalized.append({
            "group": default["group"],
            "id": default["id"],
            "label": default["label"],
            "keys": valid_keys,
        })
    if settings is not None:
        settings.setValue(SHORTCUTS_SETTINGS_KEY, json.dumps(normalized, ensure_ascii=False))
        settings.sync()
    return normalized


def shortcut_map(settings) -> dict[str, str]:
    """Return mapping ``shortcut_id -> QKeySequence string``."""
    return {item["id"]: shortcut_sequence_str(item["keys"]) for item in load_custom_shortcuts(settings)}


def apply_window_shortcuts(window) -> dict[str, str]:
    """Apply saved custom shortcuts to live desktop QShortcut instances, menus, and tooltips."""
    mapping = shortcut_map(getattr(window, "_settings", None))

    def _rebind(shortcut_obj, seq: str) -> None:
        if shortcut_obj is not None and isValid(shortcut_obj) and seq:
            shortcut_obj.setKey(QKeySequence(seq))

    _rebind(getattr(window, "shortcut_new_chat", None), mapping["newChat"])
    _rebind(getattr(window, "shortcut_command_palette", None), mapping["commandPalette"])
    _rebind(getattr(window, "shortcut_open_settings", None), mapping["openPrefs"])
    _rebind(getattr(window, "shortcut_help", None), mapping["openShortcuts"])
    _rebind(getattr(window, "shortcut_toggle_sidebar", None), mapping["toggleLeftSide"])
    _rebind(getattr(window, "shortcut_stop_gen", None), mapping["stopGen"])
    palette_dlg = getattr(window, "_command_palette", None)
    if palette_dlg is not None and isValid(palette_dlg) and hasattr(palette_dlg, "set_toggle_shortcut"):
        palette_dlg.set_toggle_shortcut(mapping["commandPalette"])
    rail = getattr(window, "left_rail", None)
    if rail is not None and isValid(rail) and hasattr(rail, "set_search_shortcut"):
        rail.set_search_shortcut(mapping["commandPalette"])
    sync_stop = getattr(window, "_sync_stop_shortcut_enabled", None)
    if callable(sync_stop):
        sync_stop()

    nav = getattr(window, "sidebar_navigation", None)
    if nav is not None:
        _rebind(getattr(nav, "project_shortcut", None), mapping["selectProject"])

    ws = getattr(window, "file_workspace", None)
    if ws is not None and isValid(ws):
        _rebind(getattr(ws, "toggle_shortcut", None), mapping["toggleSide"])
        _rebind(getattr(ws, "escape_shortcut", None), mapping["stopGen"])
        toggle_btn = getattr(ws, "toggle_button", None)
        if toggle_btn is not None and isValid(toggle_btn):
            toggle_btn.setToolTip(f"右侧栏 · {mapping['toggleSide']}")
        code_pane = getattr(ws, "code_pane", None)
        if code_pane is not None and isValid(code_pane):
            _rebind(getattr(code_pane, "find_shortcut", None), mapping["searchPrefs"])
        code_find = getattr(ws, "code_find", None)
        if code_find is not None and isValid(code_find):
            _rebind(getattr(code_find, "shortcut", None), mapping["searchPrefs"])
        for pane_attr in ("files_pane", "explorer", "tree_pane"):
            pane = getattr(ws, pane_attr, None)
            if pane is not None and isValid(pane):
                _rebind(getattr(pane, "find_shortcut", None), mapping["searchPrefs"])

    settings_dlg = getattr(window, "_settings_dialog", None)
    if settings_dlg is not None and isValid(settings_dlg):
        _rebind(getattr(settings_dlg, "_close_shortcut", None), mapping["openPrefs"])

    cached = getattr(window, "_settings_cache", None)
    if cached and cached[0] is not None and isValid(cached[0]):
        _rebind(getattr(cached[0], "_close_shortcut", None), mapping["openPrefs"])

    nav_settings_btn = getattr(window, "settings_nav_button", None)
    if nav_settings_btn is not None and isValid(nav_settings_btn):
        nav_settings_btn.setToolTip(f"设置 · {mapping['openPrefs']}")

    bar = getattr(window, "window_bar", None)
    if bar is not None and isValid(bar):
        shortcuts_dlg = getattr(bar, "_shortcuts_dialog", None)
        if shortcuts_dlg is not None and isValid(shortcuts_dlg):
            _rebind(getattr(shortcuts_dlg, "_toggle_shortcut", None), mapping["openShortcuts"])
        if getattr(bar, "new_chat_action", None) is not None:
            bar.new_chat_action.setText(f"新任务\t{mapping['newChat']}")
        if getattr(bar, "settings_action", None) is not None:
            bar.settings_action.setText(f"设置\t{mapping['openPrefs']}")
        if getattr(bar, "navigation_action", None) is not None:
            bar.navigation_action.setText(f"项目与会话栏\t{mapping['toggleLeftSide']}")
        if getattr(bar, "files_action", None) is not None:
            bar.files_action.setText(f"右侧栏\t{mapping['toggleSide']}")
        if getattr(bar, "command_palette_action", None) is not None:
            bar.command_palette_action.setText(f"搜索与命令…\t{mapping['commandPalette']}")
        if getattr(bar, "shortcuts_action", None) is not None:
            bar.shortcuts_action.setText(f"键盘快捷键\t{mapping['openShortcuts']}")

    return mapping


def sections_for_settings(settings) -> tuple[tuple[str, tuple[tuple[str, tuple[str, ...]], ...]], ...]:
    """Build ShortcutsDialog sections reflecting live custom bindings."""
    m = shortcut_map(settings)
    return (
        ("聊天", (
            ("发送消息", ("Enter",)),
            ("插入换行", ("Shift+Enter",)),
            ("调取上一条输入", ("↑",)),
            ("调取下一条输入", ("↓",)),
            ("补全斜杠命令", ("Tab",)),
            ("附加剪贴板图片", ("Ctrl+V",)),
        )),
        ("导航", (
            ("新建对话", (m["newChat"],)),
            ("全局搜索与命令面板", (m["commandPalette"],)),
            ("打开键盘快捷键", (m["openShortcuts"],)),
            ("打开设置", (m["openPrefs"],)),
            ("显示 / 收起项目栏", (m["toggleLeftSide"],)),
            ("显示 / 收起右侧栏", (m["toggleSide"],)),
            ("在右侧栏中查找", (m["searchPrefs"],)),
            ("选择最近项目", (m["selectProject"],)),
            ("中断生成 / 退出查找", (m["stopGen"],)),
        )),
        ("编辑", (
            ("撤销", ("Ctrl+Z",)),
            ("重做", ("Ctrl+Y",)),
            ("剪切", ("Ctrl+X",)),
            ("复制", ("Ctrl+C",)),
            ("粘贴", ("Ctrl+V",)),
            ("全选", ("Ctrl+A",)),
        )),
        ("内置浏览器", (
            ("聚焦地址栏", ("Ctrl+L",)),
            ("后退", ("Alt+←",)),
            ("前进", ("Alt+→",)),
            ("刷新页面", ("Ctrl+R",)),
        )),
    )


# (分组标题, ((动作, (组合键, …)), …))：保留默认静态视图常量供旧调用兼容。
SECTIONS = sections_for_settings(None)

# 搜索忽略大小写与组合键的分隔符：输入 "ctrl b" 也能命中 "Ctrl+B"。
_SEPARATORS = re.compile(r"[\s+＋]")

# 窗口内留出的透明边距，用来画卡片外的一圈柔和投影：卡片因此读起来是
# "浮在父窗口上的一层"，而不是一块平铺的白底。与弹层投影环（POPUP_MARGIN）
# 同源同值——浮层影子全项目只有一种画法（2026-11-21），窗口裁剪圆角取两者
# 之和，让渐变带在四角完整落在可见区域内（见 ShortcutsDialog 的说明）。
SHADOW_MARGIN = POPUP_MARGIN
SHEET_RADIUS = 16


def _fold(text: str) -> str:
    return _SEPARATORS.sub("", text.casefold())


class ShortcutRow(QWidget):
    """一行：左侧动作名，右侧右对齐的键位胶囊。"""

    def __init__(self, title, keys, parent=None):
        super().__init__(parent)
        self.search_text = _fold(f"{title} {' '.join(keys)}")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.title = QLabel(title)
        self.title.setObjectName("shortcutActionTitle")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self.title, 1)
        self.caps = []
        for key in keys:
            cap = QLabel(key)
            cap.setObjectName("shortcutKeyCap")
            cap.setTextFormat(Qt.TextFormat.PlainText)
            cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            row.addWidget(cap, 0, Qt.AlignmentFlag.AlignVCenter)
            self.caps.append(cap)
        self.setFixedHeight(ui_px(38))


class ShortcutSection(QWidget):
    """一个分组：标题 + 若干行；过滤后整组没有命中就整块收起。"""

    def __init__(self, title, rows, parent=None):
        super().__init__(parent)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.heading = QLabel(title)
        self.heading.setObjectName("shortcutSectionHeading")
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        # 标题的上留白挂在标题自己的内容边距上：整组隐藏时留白随之消失，
        # 不会在过滤结果里留下一段空档。
        self.heading.setContentsMargins(0, ui_px(14), 0, ui_px(4))
        column.addWidget(self.heading)
        self.rows = [ShortcutRow(name, keys, self) for name, keys in rows]
        for row in self.rows:
            column.addWidget(row)

    def apply_filter(self, query: str) -> int:
        hits = 0
        for row in self.rows:
            matched = not query or query in row.search_text
            row.setVisible(matched)
            hits += matched
        self.setVisible(bool(hits))
        return hits


class ShortcutsDialog(GlassDialog):
    """键盘快捷键速查表窗口。"""

    CARD_WIDTH = 590
    CARD_HEIGHT = 500

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("键盘快捷键")
        # 宿主存在时使用非模态 + 压暗背板（SettingsBackdrop），点击外部直接关闭。
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._backdrop = None
        parent_settings = getattr(parent, "_settings", None) if parent is not None else None
        open_seq = shortcut_map(parent_settings).get("openShortcuts", "Ctrl+/")
        self._toggle_shortcut = QShortcut(QKeySequence(open_seq), self, activated=self.reject)
        # 阴影边距与卡片圆角都跟着界面字号缩放；窗口裁剪圆角取两者之和，
        # 渐变带和卡片角的圆心因此重合，四角既不会露直角也不会切掉阴影。
        self.shadow = ui_px(SHADOW_MARGIN)
        self.sheet_radius = ui_px(SHEET_RADIUS)
        self.corner_radius = self.shadow + self.sheet_radius
        inset = self.shadow
        with hold_typography(self):
            column = QVBoxLayout(self)
            column.setContentsMargins(inset + ui_px(22), inset + ui_px(16),
                                      inset + ui_px(22), inset + ui_px(16))
            column.setSpacing(ui_px(12))
            column.addLayout(self._build_header())
            column.addWidget(self._build_search())
            column.addWidget(self._build_list(), 1)
            self.set_responsive_size(
                ui_px(self.CARD_WIDTH) + 2 * inset,
                ui_px(self.CARD_HEIGHT) + 2 * inset,
                scale_ui_px=False,
                min_floor_w=ui_px(300) + 2 * inset,
                min_floor_h=ui_px(240) + 2 * inset,
            )
            self.apply_filter("")

    def _build_header(self):
        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("键盘快捷键")
        title.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(title,
            "QLabel { background:transparent; border:none; color:@ink;"
            " font-size:15px; font-weight:700; }")
        header.addWidget(title)
        header.addStretch(1)
        self.close_button = QPushButton("×")
        self.close_button.setAccessibleName("关闭")
        self.close_button.setFixedSize(ui_px(24), ui_px(24))
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(self.close_button,
            "QPushButton { background:transparent; border:none; border-radius:6px;"
            " color:@ink; font-size:19px; padding:0; }"
            "QPushButton:hover { background:@hover; }")
        self.close_button.clicked.connect(self.reject)
        header.addWidget(self.close_button)
        return header

    def _build_search(self):
        from codepulse.desktop.shell.desktop_aether import glyph
        self.search = QLineEdit()
        self.search.setObjectName("shortcutSearch")
        self.search.setPlaceholderText("搜索快捷键")
        self.search.setAccessibleName("搜索快捷键")
        self.search.addAction(glyph("search", theme.token("faint"), self.devicePixelRatioF(), 15),
                              QLineEdit.ActionPosition.LeadingPosition)
        set_ui_height(self.search, 34)
        theme.style_widget(self.search,
            "QLineEdit { background:@field; border:1px solid transparent; border-radius:17px;"
            " color:@ink; padding:0 11px;"
            " font-size:13px; font-weight:400; }"
            "QLineEdit:focus { background:@sheet_alt; border-color:@border_strong; }")
        # QSS 的 color 会顺带写进占位符，样式表落定后再单独压回弱一档的灰。
        palette = self.search.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color("faint"))
        self.search.setPalette(palette)
        self.search.textChanged.connect(self.apply_filter)
        return self.search

    def _build_list(self):
        # 列表整块坐在比窗口低一档的纸面上：窗口（sheet）→ 列表分区（field）
        # → 键帽（selected），三层靠明度差分开，不需要再加分割线。
        self.sheet = QFrame()
        self.sheet.setObjectName("shortcutSheet")
        theme.style_widget(self.sheet,
            "QFrame#shortcutSheet { background:@field; border:1px solid @border; border-radius:12px; }")
        shell = QVBoxLayout(self.sheet)
        shell.setContentsMargins(ui_px(12), ui_px(6), ui_px(6), ui_px(8))
        shell.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("shortcutScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 列表必须能被键盘滚动：打开时焦点在搜索框里，Tab 一下就该落到列表上，
        # 然后 PageUp / PageDown / Home / End 走 QAbstractScrollArea 的原生按键。
        self.scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        theme.style_widget(self.scroll,
            "QScrollArea { background:transparent; border:none; }"
            "QWidget#shortcutContent { background:transparent; }"
            "QLabel#shortcutSectionHeading { background:transparent; border:none; color:@ink;"
            " font-size:14px; font-weight:700; }"
            "QLabel#shortcutActionTitle { background:transparent; border:none; color:@ink_soft;"
            " font-size:13px; font-weight:400; }"
            "QLabel#shortcutKeyCap { background:@selected; border:1px solid @border; border-radius:6px;"
            " color:@ink_soft; padding:2px 7px;"
            f" font-size:11px; font-weight:400; font-family:{font_css(MONO_STACK)}; }}")
        self.scroll.viewport().setAutoFillBackground(False)
        self.content = QWidget()
        self.content.setObjectName("shortcutContent")
        rows = QVBoxLayout(self.content)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        self.sections = []
        parent_settings = getattr(self.parent(), "_settings", None)
        for title, entries in sections_for_settings(parent_settings):
            section = ShortcutSection(title, entries, self.content)
            self.sections.append(section)
            rows.addWidget(section)
        self.empty = QLabel("没有匹配的快捷键")
        self.empty.setTextFormat(Qt.TextFormat.PlainText)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setContentsMargins(0, ui_px(32), 0, ui_px(32))
        theme.style_widget(self.empty,
            "QLabel { background:transparent; border:none; color:@muted;"
            " font-size:13px; font-weight:400; }")
        self.empty.hide()
        rows.addWidget(self.empty)
        rows.addStretch(1)
        self.scroll.setWidget(self.content)
        shell.addWidget(self.scroll)
        return self.sheet

    def paintEvent(self, event):
        # 自绘"卡片 + 投影"：窗口最外圈保持透明，环里走与所有弹层同一支
        # `paint_popup_shadow`，卡片本体不透明（壁纸不会把正文搅灰）。
        # 浮层影子全项目只有一种画法、一种深浅（2026-11-21）。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            inset = self.shadow
            surface = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
            paint_popup_shadow(painter, surface, self.sheet_radius)
            theme.paint_surface(painter, surface, self.sheet_radius,
                                fill=theme.token_color("sheet"),
                                border=popup_card_border())

    def apply_filter(self, text: str) -> None:
        query = _fold(text)
        hits = sum(section.apply_filter(query) for section in self.sections)
        self.empty.setVisible(hits == 0)
        self.scroll.verticalScrollBar().setValue(0)

    def wheelEvent(self, event) -> None:
        """窗口内任何位置的滚轮都滚动列表。

        列表自己只收到"落在视口上"的滚轮；指针停在搜索框（打开时正好在它上面）、
        卡片留白或行尾空白时，事件落在一个无可滚动内容的控件上，冒泡到这里就没了
        ——表现就是"速查表滚不动，得把鼠标挪到行上才行"。这里兜住兜底的一层：
        只要列表还有可滚区间，就按滚轮的格数推进。
        """
        bar = self.scroll.verticalScrollBar()
        delta = event.angleDelta().y()
        if delta and bar.maximum() > 0:
            step = max(1, bar.singleStep()) * 3
            bar.setValue(bar.value() - round(delta / 120 * step))
            event.accept()
            return
        super().wheelEvent(event)

    def _dismiss_backdrop(self) -> None:
        backdrop = self._backdrop
        self._backdrop = None
        if backdrop is not None and isValid(backdrop):
            backdrop.dismiss(id(self))

    def showEvent(self, event):
        super().showEvent(event)
        parent = self.parentWidget()
        host = parent.window() if parent is not None else None
        if host is not None and host is not self and isValid(host) and host.isVisible():
            self._backdrop = present_backdrop(self, host, reveal=True)
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def hideEvent(self, event):
        self._dismiss_backdrop()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._dismiss_backdrop()
        super().closeEvent(event)

    def done(self, result):
        self._dismiss_backdrop()
        super().done(result)

    def mousePressEvent(self, event):
        inset = self.shadow
        card = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
        if not card.contains(event.position()):
            self.reject()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        # 窗口里的 Ctrl+F 回到搜索框，和外面"查找"的直觉一致。
        if event.matches(QKeySequence.StandardKey.Find):
            self.search.setFocus(Qt.FocusReason.ShortcutFocusReason)
            self.search.selectAll()
            event.accept()
            return
        super().keyPressEvent(event)
