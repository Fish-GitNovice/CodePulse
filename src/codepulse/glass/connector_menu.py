"""Connector rows, switches and searchable submenu."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QFrame, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_popup import popup_font, POPUP_MARGIN
from codepulse.desktop.theme.desktop_ui import elide
from .surface import label

from .control_panels import GlassPopup
from .add_menu import ADD_ROW_HEIGHT, ADD_ROW_INSET, ADD_ROW_RADIUS, _pointer_over
from .skill_menu import (
    _list_chrome_height, _owner_panel, PanelSearch, SKILL_ACTION_GAP, _skill_badge_colors,
    SKILL_BADGE_GAP, SKILL_ROW_PAD_X, SkillRow, _whole_rows_height,
)


# ── 连接器面板 ──────────────────────────────────────────────────
#
# 参考稿（WorkBuddy，2026-11-17）与技能面板同一形态：顶部搜索框、一列
# 「徽标 + 名称 + 行尾动作」的条目、底部一个管理动作。差别在行尾那枚动作是
# **可以就地翻转的开关**（连接/断开），点行本身则进配置——所以行被切成两个
# 命中区，见 `ConnectorRow._switch_rect`。
#
# 行只有一行文字：外部服务的启动命令往往很长，塞进卡里只能截成
# 「npx -y @modelcontext…」，读不出是哪个服务。完整命令留在 tooltip 里。
CONNECTOR_CARD_WIDTH = 264
CONNECTOR_CARD_MIN_WIDTH = 228
# 设计上限，真正的高度由 `fit_to_height` 按屏幕剩余高度定（见 SKILL_LIST_MAX_HEIGHT）。
# 最多展示 5 行连接器（5 * 32 + 4 * 1 = 164），超出后在列表内滚动，避免连接器过多时弹窗拉得过长。
CONNECTOR_LIST_MAX_HEIGHT = 164
CONNECTOR_ROW_GAP = 1
CONNECTOR_ROW_HEIGHT = 32
CONNECTOR_BADGE_SIZE = 16
# 行尾开关：iOS 比例（宽 ≈ 1.7 × 高）的胶囊轨 + 白钮，尺寸固定——以前那枚
# 「已启用 / 启用」文字胶囊的宽度跟着字走，中英混排时行尾参差不齐。
CONNECTOR_SWITCH_WIDTH = 30
CONNECTOR_SWITCH_HEIGHT = 18
# 右缘内缩与左侧徽标对称（徽标也压在 8px 上）。
CONNECTOR_SWITCH_INSET = 8

# 状态的文字口径：只进 tooltip / 无障碍描述，屏幕上画的是开关本身。
_CONNECTOR_STATE_TEXT = {True: "已启用", False: "已停用"}


class ConnectorRow(QPushButton):
    """一个连接器：徽标 + 名称 + 行尾开关。

    两个命中区：点行尾的开关只做启用/停用（就地翻转，面板不关）；点行其它
    位置进配置窗。把两件事压在同一个 `clicked` 上会变成"点哪儿都在切状态"，
    想改地址的人会先把服务关掉。
    """

    def __init__(self, entry, parent, *, content_width=0, on_toggle=None, on_edit=None):
        super().__init__(parent)
        # 原始条目留着：开关回调要按来源决定写哪一层配置，面板不该替调用方猜。
        self.entry = entry
        self.name = entry["name"]
        self.detail = entry.get("detail", "")
        self.origin_label = entry.get("origin_label", "")
        self.status = entry.get("status", "")
        self.enabled = bool(entry.get("enabled", True))
        self.tone = entry.get("tone", "muted")
        self.title_font = popup_font(13, 500)
        self.setFont(self.title_font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(self.name)
        self.setAccessibleDescription(self._accessible_text())
        self.setToolTip(self._tip_text())
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        set_ui_height(self, CONNECTOR_ROW_HEIGHT)
        self._content_width = content_width
        self._on_toggle = on_toggle
        self._on_edit = on_edit
        # 指针压在开关上时提亮轨道：这行有两个动作，得让人看出"这一小块"才是开关。
        self._hover_switch = False
        self.setMouseTracking(True)
        self.setFixedHeight(ui_px(CONNECTOR_ROW_HEIGHT))

    def _tip_text(self):
        if self.status:
            return self.status
        detail = self.detail.strip()
        if len(detail) > 48:
            return detail[:45].rstrip() + "..."
        return detail

    def _accessible_text(self):
        status = self.status or self.state_text()
        return " · ".join(part for part in (self.origin_label, self.detail, status) if part)

    def state_text(self):
        return _CONNECTOR_STATE_TEXT[self.enabled]

    def _switch_rect(self) -> QRectF:
        """行尾开关的矩形；绘制与命中用同一个函数，不会错位。"""
        width = ui_px(CONNECTOR_SWITCH_WIDTH)
        height = ui_px(CONNECTOR_SWITCH_HEIGHT)
        right = self.width() - ui_px(CONNECTOR_SWITCH_INSET)
        return QRectF(right - width, (self.height() - height) / 2, width, height)

    def _hover_area(self) -> QRectF:
        """悬停高亮的命中范围：比轨道四周各宽出几像素，贴边也不算走空。"""
        return self._switch_rect().adjusted(-4, -7, 4, 7)

    def enterEvent(self, event):
        # 行底与开关各自记悬停：enter/leave 只当重绘触发器，行底画不画由
        # `_pointer_over` 现算（子卡抓着指针时 underMouse() 是坏掉的，见它）。
        self.update()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        hover = self._hover_area().contains(event.position())
        if hover != self._hover_switch:
            self._hover_switch = hover
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.update()
        if self._hover_switch:
            self._hover_switch = False
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            inside_switch = self._switch_rect().contains(event.position())
            handler = self._on_toggle if inside_switch else self._on_edit
            if handler is not None:
                handler(self)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if _pointer_over(self) or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            panel = _owner_panel(self)
            if self.hasFocus() and getattr(panel, "keyboard_focus", False):
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)

            badge = ui_px(CONNECTOR_BADGE_SIZE)
            badge_y = (self.height() - badge) / 2
            foreground, background = _skill_badge_colors(self.name)
            painter.setPen(Qt.PenStyle.NoPen)
            # 停用的条目把徽标压成灰底：列表里一眼分得开"在用"和"挂着"。
            painter.setBrush(background if self.enabled else theme.token_color("hover"))
            painter.drawEllipse(QRectF(ui_px(SKILL_ROW_PAD_X), badge_y, badge, badge))
            painter.setFont(popup_font(11, 600))
            painter.setPen(foreground if self.enabled else theme.token_color("faint"))
            typography.draw_text_centred(
                painter, QRectF(ui_px(SKILL_ROW_PAD_X), badge_y, badge, badge),
                (self.name[:1] or "?").upper(),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)

            switch = self._switch_rect()
            left = ui_px(SKILL_ROW_PAD_X) + badge + ui_px(SKILL_BADGE_GAP)
            title_width = max(1.0, switch.left() - left - 10)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink" if self.enabled else "muted"))
            typography.draw_text_centred(
                painter, QRectF(left, 0, title_width, self.height()),
                elide(self.name, self.title_font, title_width))

            # 开关：iOS 式绿轨白钮，关掉是中性灰轨白钮。几何与配色都在
            # theme.paint_switch 里，改尺寸/圆角/钮径只动那一处。
            theme.paint_switch(painter, switch, self.enabled, hover=self._hover_switch)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            if self._on_edit is not None:
                self._on_edit(self)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space:
            if self._on_toggle is not None:
                self._on_toggle(self)
            event.accept()
            return
        panel = _owner_panel(self)
        if panel is not None:
            panel.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class ConnectorPanel(GlassPopup):
    """连接器面板：搜索 + 可滚动列表 + 底部「添加连接器」。

    `entries` 每项：``name`` / ``detail``（启动命令或地址）/ ``status`` /
    ``enabled`` / ``on_toggle`` / ``on_edit``。开关与编辑都走调用方给的
    回调：面板只负责画和翻转，不碰配置——写盘失败时它拿不到原因，状态还
    会停在"已启用"上。调用方按返回值调 `set_enabled` 回填真实状态。
    """

    corner_radius = 12
    on_close = None
    on_resize = None
    _close_notified = False
    keyboard_focus = False

    def __init__(self, owner, entries, width=None, *, heading="连接器", add=None,
                 on_close=None, max_list_height=None, empty_hint="", on_resize=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        self.on_resize = on_resize
        self._close_notified = False
        self.keyboard_focus = False
        self._design_list_cap = min(ui_px(CONNECTOR_LIST_MAX_HEIGHT),
                                    int(max_list_height) if max_list_height else 10**6)
        self._max_list_height = self._design_list_cap
        limit = ui_px(CONNECTOR_CARD_WIDTH)
        requested = (limit if width is None
                     else max(ui_px(CONNECTOR_CARD_MIN_WIDTH), min(int(width), limit)))
        self.setFixedWidth(requested)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        # 与技能卡同一套：纵向条常隐，行块左右对称，标题不上屏。
        self._content_width = requested - 2 * inset
        layout = QVBoxLayout(self)
        layout.setContentsMargins(inset, POPUP_MARGIN + 6, inset, POPUP_MARGIN + 6)
        layout.setSpacing(ui_px(4))

        self._heading_base = heading
        self.heading = label(heading, "muted")
        theme.style_widget(self.heading, "color:@muted; font-size:13px;")
        set_ui_height(self.heading, 20)
        self.heading.hide()
        layout.addWidget(self.heading)

        self.search = PanelSearch("搜索连接器", self)
        self.search.textChanged.connect(self.filter_rows)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setAutoFillBackground(False)
        rows_layout = QVBoxLayout(content)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        rows_layout.setSpacing(ui_px(CONNECTOR_ROW_GAP))
        self.rows = []
        for entry in entries:
            row = ConnectorRow(entry, self, content_width=self._content_width,
                               on_toggle=entry.get("on_toggle"), on_edit=entry.get("on_edit"))
            self.rows.append(row)
            rows_layout.addWidget(row)
        rows_layout.addStretch(1)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)

        self.actions = []
        if add is not None:
            if self.rows:
                layout.addSpacing(ui_px(SKILL_ACTION_GAP))
            self.actions.append(self._action("添加连接器", "add", add))
            for row in self.actions:
                layout.addWidget(row)
        self._sync_heading()
        self._sync_list_height()

    def _action(self, title, glyph, callback):
        return SkillRow(title, "", callback, self, content_width=self._content_width, glyph=glyph)

    def connector_rows(self):
        return [row for row in self.rows if isinstance(row, ConnectorRow)]

    def filter_rows(self, text):
        needle = text.strip().casefold()
        for row in self.connector_rows():
            haystack = f"{row.name} {row.detail} {row.origin_label} {row.status}".casefold()
            row.setVisible(not needle or needle in haystack)
        self._sync_list_height()

    def _sync_list_height(self):
        if not self.rows:
            self.scroll.setFixedHeight(0)
            self.scroll.setVisible(False)
        else:
            self.scroll.setVisible(True)
            visible = [row for row in self.rows if not row.isHidden()]
            heights = [row.height() for row in visible]
            gap = round(ui_px(CONNECTOR_ROW_GAP))
            natural = sum(heights) + gap * max(0, len(visible) - 1)
            floor = min(ui_px(ADD_ROW_HEIGHT), natural) if visible else ui_px(28)
            cap = max(self._max_list_height, floor)
            if natural > cap:
                # 整行窗口：连接器行是单行 38，切一半比技能行更明显。
                natural = max(_whole_rows_height(heights, gap, cap), floor)
            self.scroll.setFixedHeight(natural)
        self.layout().activate()
        # 与 SkillPanel 同一本账：卡片高度 = 布局最小值（见那处的说明）。
        self.setFixedHeight(self.layout().minimumSize().height())
        self._notify_resized()

    def fit_to_height(self, budget):
        """把整张卡片的高压进 `budget`：列表自己滚，卡片不越界。"""
        cap = int(budget) - _list_chrome_height(self)
        self._max_list_height = max(ui_px(ADD_ROW_HEIGHT),
                                    min(self._design_list_cap, cap))
        self._sync_list_height()
        return self.height()

    def min_card_height(self):
        """再压也要放得下的部分：固定开销 + 两行列表（理由见 SkillPanel 同名方法）。"""
        if not self.rows:
            return _list_chrome_height(self)
        return (_list_chrome_height(self) + ui_px(ADD_ROW_HEIGHT) * 2
                + ui_px(CONNECTOR_ROW_GAP))

    def refresh_typography(self):
        """换字号档/主题后重算一次高度账（理由见 SkillPanel 的同名方法）。"""
        changed = super().refresh_typography()
        # 构造期的 StyleChange 会挂一个延迟调用，那时滚动区可能还没建好。
        if changed and getattr(self, "scroll", None) is not None:
            self._sync_list_height()
        return changed

    def _notify_resized(self):
        notify = self.on_resize
        if notify is not None and self.isVisible():
            notify(self)

    def set_enabled(self, name, enabled, *, status=None):
        """按写盘结果回填开关：面板不自己假设写成功了。"""
        for row in self.connector_rows():
            if row.name != name:
                continue
            row.enabled = bool(enabled)
            if status is not None:
                row.status = status
            row.setToolTip(row._tip_text())
            row.setAccessibleDescription(row._accessible_text())
            row.update()
        self._sync_heading()

    def enabled_count(self):
        return sum(1 for row in self.connector_rows() if row.enabled)

    def _sync_heading(self):
        total = len(self.connector_rows())
        if not total:
            self.heading.setText(self._heading_base)
            return
        self.heading.setText(f"{self._heading_base} · {self.enabled_count()}/{total} 个已启用")

    def enabled_rows(self):
        return [row for row in [*self.rows, *self.actions]
                if not row.isHidden() and row.isEnabled()]

    def choose(self, callback):
        self.close()
        callback()

    def notify_closed(self):
        if self._close_notified:
            return
        self._close_notified = True
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.notify_closed()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        self._sync_list_height()
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in {Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Escape}:
                self.keyPressEvent(event)
                return True
            if key in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                # 回车进搜索结果里的第一条的**配置**（不是开关）：搜索的人是想
                # 找到某个服务再改它，回车直接把它停掉就太过了。
                rows = [row for row in self.connector_rows() if not row.isHidden()]
                if rows and rows[0]._on_edit is not None:
                    rows[0]._on_edit(rows[0])
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((index for index, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            if rows[target] in self.rows:
                self.scroll.ensureWidgetVisible(rows[target])
            event.accept()
            return
        super().keyPressEvent(event)
