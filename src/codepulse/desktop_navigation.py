"""Project-owned chats and a global, recently opened conversation list."""
from __future__ import annotations

from collections import defaultdict
from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import QHBoxLayout, QLabel, QListWidgetItem, QPushButton, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget

from . import desktop_theme as theme, desktop_typography as typography
from .desktop_popup import HoverCard
from .desktop_project_menu import ProjectActions
from .desktop_typography import text_font
from .session.projects import ProjectRegistry
from .sessions import time_ago

PROJECT_ROLE = int(Qt.ItemDataRole.UserRole)+1
PINNED_ROLE = int(Qt.ItemDataRole.UserRole)+2
# 悬停信息卡的载荷：`(标题, 更新时间戳, 项目名)`。挂在条目上而不是让卡片回头去查，
# 是因为列表会被 `_refresh_sessions` 原地复用条目——载荷跟着条目走就不会错位。
TIP_ROLE = int(Qt.ItemDataRole.UserRole)+3

# composer 上方那条上下文条（项目 / 此计算机 / 设置）的尺寸**全部由内容算出来**，
# 不写死高度。
#
# 用户先反馈"上下有点宽了"，接着说"不用固定大小，要根据内容智能判断尺寸，自适应地
# 调整布局"。原来这里是 `setFixedHeight(39)`，而按钮写死 30、文字只有 13px——上下各
# 堆出十来像素空白，铺满整条宽度就是那"一大片空白"。写死的另一个毛病是：设置里能改
# 聊天字体，字号一变大，文字就会被挤在一条不变的高度里。
#
# 所以改成：按钮高度 = 字号行高 + 上下内边距（不低于可点下限），条高再由按钮决定。
CONTEXT_BAR_TEXT_PAD = 3      # 按钮内上下留白（每边）
CONTEXT_BAR_PAD_Y = 3         # 条内、按钮外还要留一点：芯片的圆角背景贴着条边会糊在一起
CONTEXT_BAR_MIN_BUTTON = 24   # 可点面积下限，再小就不好点了
CONTEXT_BAR_MAX_RADIUS = 18   # 顶角圆角上限，再大就成了胶囊
CONTEXT_BAR_TEXT_SIZE = 13


class ConversationDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(150, 32)

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(option.rect).adjusted(1, 1, -2, -1)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if selected or hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(164, 157, 188, 85 if selected else 40) if theme.is_dark()
                             else QColor(221, 226, 231, 140 if selected else 80))
            painter.drawRoundedRect(area, 9, 9)
        pinned = bool(index.data(PINNED_ROLE))
        painter.setPen(theme.color(typography.INK))
        painter.setFont(text_font(14))
        width = int(area.width())-18-(24 if hovered else 0)-(16 if pinned else 0)
        title = painter.fontMetrics().elidedText(index.data() or "", Qt.TextElideMode.ElideRight, max(1, width))
        painter.drawText(area.adjusted(9, 0, -9, 0), Qt.AlignmentFlag.AlignVCenter, title)
        if pinned and not hovered:
            painter.setPen(theme.color(typography.MUTED))
            painter.drawText(area.adjusted(0, 0, -9, 0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "♧")
        if hovered:
            painter.setPen(theme.color(typography.INK))
            painter.drawText(area.adjusted(0, 0, -9, 0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "⋯")
        painter.restore()


class ProjectButton(QPushButton):
    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            active = bool(self.property("projectActive"))
            if self.underMouse() or active:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(151, 143, 179, 50 if active else 30) if theme.is_dark()
                                 else QColor(225, 229, 234, 90))
                painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 8, 8)
            painter.setPen(QPen(theme.color(typography.INK), 1.3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            y = self.height()/2
            painter.drawRoundedRect(QRectF(9, y-5, 16, 12), 2, 2)
            painter.drawLine(10, int(y-7), 16, int(y-7))
            painter.drawLine(16, int(y-7), 19, int(y-5))
            painter.setFont(text_font(14))
            title = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, max(1, self.width()-55))
            painter.drawText(QRectF(35, 0, self.width()-55, self.height()), Qt.AlignmentFlag.AlignVCenter, title)
            if self.underMouse():
                painter.drawText(QRectF(self.width()-20, 0, 15, self.height()), Qt.AlignmentFlag.AlignVCenter,
                                 "⌄" if self.property("expanded") else "›")
            elif self.property("projectPinned"):
                painter.setPen(theme.color(typography.MUTED))
                painter.drawEllipse(QRectF(self.width()-18, y-3, 5, 5))
                painter.drawLine(QPointF(self.width()-15.5, y+2), QPointF(self.width()-15.5, y+7))


class ProjectDismissButton(QPushButton):
    """A separate hit target keeps clearing a chip from opening its menu.

    圆和叉的比例**按控件实际尺寸算**，不写死像素：上下文条的高度现在是内容决定的，
    字号一变按钮就跟着变，写死的 7px 内缩会在小按钮上把圆压没、在大按钮上留一圈空。
    """

    # 圆直径 / 控件短边 = 1 - 2×0.23 ≈ 0.54；叉臂 / 圆直径 = 0.125。
    _INSET_RATIO = 0.23
    _ARM_RATIO = 0.125

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#60656b" if self.underMouse() else "#8b8f93"))
            side = min(self.width(), self.height())
            inset = round(side * self._INSET_RATIO)
            circle = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
            painter.drawEllipse(circle)
            pen = max(1.0, round(circle.width() * self._ARM_RATIO * 10) / 10)
            painter.setPen(QPen(QColor("#ffffff"), pen, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            arm = circle.width() * self._ARM_RATIO
            center = circle.center()
            painter.drawLine(center+QPointF(-arm, -arm), center+QPointF(arm, arm))
            painter.drawLine(center+QPointF(arm, -arm), center+QPointF(-arm, arm))


def context_button_height() -> int:
    """上下文条里按钮的高度 = 字号行高 + 上下内边距，不低于可点下限。

    问的是**字体度量**而不是常量，所以用户在设置里把聊天字体调大之后，条会跟着长，
    不会把文字挤在一条写死的高度里。
    """
    line = QFontMetrics(text_font(CONTEXT_BAR_TEXT_SIZE)).height()
    return max(CONTEXT_BAR_MIN_BUTTON, line + CONTEXT_BAR_TEXT_PAD * 2)


class ContextBar(QWidget):
    """composer 上方的上下文条。

    **不设固定高度**：高度由布局按内容算（子控件最高的那个），顶角圆角在
    `resizeEvent` 里按**实际高度**重算，所以"条高"和"圆角"永远配得上——换个字号、
    换个 dpr 都不会出现"圆角比控件还大"或者"圆角留一圈方边"。

    圆角只在数值真的变了才重设样式表：`setStyleSheet` 自己会发 `StyleChange`，
    无条件重设就是拿事件换事件，会打转。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("projectContext")
        # **必须显式开这一位**：QSS 里的 `background` 只对"没自己接管绘制的 QWidget
        # 子类"生效——换成子类（这里是为了在 resizeEvent 里重算圆角）之后，Qt 就
        # 不再画那份背景，整条会变透明、直接透出壁纸。原来的裸 `QWidget` 是能画的，
        # 所以这个坑只有把控件升级成子类时才会冒出来。
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._radius = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.apply_radius()

    def apply_radius(self) -> None:
        radius = max(6, min(CONTEXT_BAR_MAX_RADIUS, self.height() // 2))
        if radius == self._radius:
            return
        self._radius = radius
        theme.style_widget(
            self,
            f"#projectContext {{ background:rgba(245,245,247,238); border:0; "
            f"border-top-left-radius:{radius}px; border-top-right-radius:{radius}px; }}",
            light=True)


class SidebarNavigation:
    def __init__(self, window):
        self.w = w = window
        self.project_actions = ProjectActions(self)
        self.expanded = {w.project}
        self._active_project = w.project
        self.show_all = set()
        self.entries = []
        self.project_lists = {}
        self._project_snapshot = None
        self.search_open = False
        self.search = self.utility("⌕", self.toggle_search, "搜索所有项目的会话")
        self.more = self.utility("⋯", self.open_menu, "会话操作和设置")
        w.reference_chrome._brand_row.addWidget(self.search)
        w.reference_chrome._brand_row.addWidget(self.more)
        w.new_button.clicked.disconnect()
        w.new_button.clicked.connect(self.new_chat)
        w.new_button.setProperty("sidebarNewLayout", True)
        w.sessions_box.setItemDelegate(ConversationDelegate(w.sessions_box))
        w.sessions_box.setProperty("compactConversation", True)
        # 悬停信息卡是**窗口的子控件**（不是独立弹窗）：它要能盖住侧栏右边的对话区，
        # 所以父级必须是窗口本身，而不是侧栏。鼠标穿透见 `HoverCard.__init__`。
        self.hover_card = HoverCard(w)
        self._hover_key = None
        self.bind_hover_card(w.sessions_box)
        self.context = ContextBar(w.compose_group)
        button_height = context_button_height()
        row = QHBoxLayout(self.context)
        # 上下留 `CONTEXT_BAR_PAD_Y`，条高 = 按钮高 + 2×这个值，**由布局算出来**，
        # 不设 `setFixedHeight`。字号一变，按钮变、条也跟着变。
        row.setContentsMargins(14, CONTEXT_BAR_PAD_Y, 12, CONTEXT_BAR_PAD_Y)
        row.setSpacing(14)
        self.context_project = self.utility("", self.select_project_menu, "选择当前聊天所属的项目",
                                            height=button_height)
        self.context_project.setIcon(self.context_icon("folder"))
        self.context_project.setIconSize(QSize(round(button_height * 2 / 3), round(button_height * 2 / 3)))
        self.context_project.setMinimumWidth(90)
        self.context_project.setMaximumWidth(250)
        self.project_chip = QWidget(self.context)
        self.project_chip.setObjectName("projectSelection")
        chip_row = QHBoxLayout(self.project_chip)
        chip_row.setContentsMargins(4, 0, 0, 0)
        chip_row.setSpacing(0)
        chip_row.addWidget(self.context_project)
        self.clear_project = ProjectDismissButton()
        self.clear_project.setFixedSize(button_height, button_height)
        self.clear_project.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_project.setToolTip("取消项目选择")
        self.clear_project.setAccessibleName("取消项目选择")
        self.clear_project.clicked.connect(w.clear_project_selection)
        chip_row.addWidget(self.clear_project)
        row.addWidget(self.project_chip)
        self.computer = self.utility("此计算机", lambda: w._reveal_folder(w.selected_project or w._general_project.parent.parent), "打开本机目录",
                                     height=button_height)
        self.computer.setIcon(self.context_icon("computer"))
        self.computer.setIconSize(QSize(round(button_height * 2 / 3), round(button_height * 2 / 3)))
        row.addWidget(self.computer)
        row.addStretch()
        row.addWidget(self.utility("⚙", w.open_settings, "设置", height=button_height))
        index = w.compose_layout.indexOf(w.composer)
        w.compose_layout.removeWidget(w.composer)
        self.surface = QWidget(w.compose_group)
        surface = QVBoxLayout(self.surface)
        surface.setContentsMargins(0, 0, 0, 0)
        surface.setSpacing(0)
        self.context_header = QWidget(self.surface)
        header_layout = QHBoxLayout(self.context_header)
        header_layout.setContentsMargins(14, 0, 14, 0)
        header_layout.addWidget(self.context)
        surface.addWidget(self.context_header)
        surface.addWidget(w.composer)
        # Keep the stable notification slot, without an extra blank gap under
        # the input card. This lets the card sit closer to the window bottom.
        w.compose_layout.removeWidget(w.status_slot)
        surface.addWidget(w.status_slot)
        w.compose_layout.insertWidget(index, self.surface)
        self.project_shortcut = QShortcut(QKeySequence("Ctrl+Alt+Shift+O"), w, activated=self.select_project_menu)
        self.apply()
        self.refresh(w._iter_recent_sessions())

    @staticmethod
    def context_icon(kind, color="#30343b"):
        pixmap = QPixmap(36, 36)
        pixmap.fill(Qt.GlobalColor.transparent)
        pixmap.setDevicePixelRatio(2.)
        with QPainter(pixmap) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor(color), 1.2))
            if kind == "folder":
                painter.drawRoundedRect(QRectF(1, 6, 16, 11), 2, 2)
                painter.drawLine(2, 4, 7, 4)
                painter.drawLine(7, 4, 10, 6)
            else:
                painter.drawRoundedRect(QRectF(2, 2, 14, 11), 1.5, 1.5)
                painter.drawRoundedRect(QRectF(0, 14, 18, 3), 1, 1)
        return QIcon(pixmap)

    @staticmethod
    def utility(text, callback, tooltip, height=30):
        """一个工具按钮。`height=None` 时按字号行高算，别写死。"""
        button = QPushButton(text)
        button.setFont(text_font(CONTEXT_BAR_TEXT_SIZE))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setToolTip(tooltip)
        button.setAccessibleName(tooltip)
        button.clicked.connect(callback)
        button.setFixedHeight(context_button_height() if height is None else height)
        return button

    def apply(self):
        w = self.w
        reference = w.reference_chrome
        if reference._agent_badge:
            reference._agent_badge.hide()
        for widget in (w.projects_heading, w.projects_scroll, w.sessions_heading):
            widget.show()
        for i in range(reference._project_row.count()):
            widget = reference._project_row.itemAt(i).widget()
            if widget:
                widget.show()
        side = w.side.layout()
        side.removeWidget(w.new_button)
        side.insertWidget(1, w.new_button)
        w.new_button.setText("新聊天")
        w.session_search.setVisible(self.search_open)
        w.session_search.setStyleSheet(
            f"QLineEdit {{ color:{typography.INK}; background:rgba(130,130,150,35); border:1px solid rgba(140,140,160,75); border-radius:10px; padding:0 10px; }}")
        w.sessions_box.setItemDelegate(w.sessions_box.itemDelegate() if isinstance(w.sessions_box.itemDelegate(), ConversationDelegate)
                                       else ConversationDelegate(w.sessions_box))
        w.sessions_box.setStyleSheet("QListWidget { background:transparent; border:0; padding:0; } QListWidget::item { border:0; margin:0; padding:0; }")
        w.projects_scroll.setStyleSheet("QScrollArea { background:transparent; border:0; }")
        w.projects_heading.setContentsMargins(8, 16, 0, 6)
        w.sessions_heading.setContentsMargins(8, 18, 0, 7)
        for spacer, height in reference._spacers:
            spacer.changeSize(0, 0)
        muted = typography.MUTED
        for button in (self.search, self.more):
            button.setFixedWidth(28)
            button.setStyleSheet(f"QPushButton {{ color:{muted}; border:0; border-radius:7px; background:transparent; padding:0; font-size:19px; }} QPushButton:hover {{ background:rgba(150,150,170,45); }}")
        # 圆角由 `ContextBar` 按**实际高度**算（见 `apply_radius`），这里不写死。
        self.context.apply_radius()
        for button in self.context.findChildren(QPushButton):
            theme.style_widget(button, "QPushButton { color:#2c3037; background:transparent; border:0; border-radius:6px; padding:0 4px; } QPushButton:hover { background:rgba(180,184,193,60); }", light=True)
        self.sync_context()
        self.context.show()
        self.fit_projects()

    @staticmethod
    def title(session):
        return "新聊天" if not session.message_count and session.title == "未命名会话" else " ".join(session.title.split()) or "未命名会话"

    def item(self, session, project):
        title = self.title(session)
        item = QListWidgetItem(title)
        item.setData(Qt.ItemDataRole.UserRole, session.session_id)
        item.setData(PROJECT_ROLE, str(project))
        pinned = self.is_pinned(session.session_id, project)
        item.setData(PINNED_ROLE, pinned)
        # 悬停信息交给 `HoverCard`：固定显示在行的**右侧**。
        # 原来这里挂的是原生提示，它按光标摆放、空间不够还自己翻转，落在行的右下方
        # 把下面的会话记录整条盖住（用户给的图六）。而且它铺的是完整项目路径，很长。
        item.setData(TIP_ROLE, (title, float(getattr(session, "updated_at", 0.0)),
                                self.w.project_registry.display_name(project)))
        return item

    # ── 悬停信息卡 ────────────────────────────────────────────
    def bind_hover_card(self, listing) -> None:
        """让一个会话列表的悬停驱动信息卡。

        `w.sessions_box` 和每个项目展开出来的子列表是同一个 `SessionList` 类，但是
        不同实例；两处都要绑，否则展开项目之后悬停就没有卡片了。
        """
        listing.rowHovered.connect(self._show_session_card)
        listing.hoverCleared.connect(self._hide_session_card)
        # 滚动时行会挪位置，而卡片是"钉"在锚点上的——直接收起来，而不是跟着飘。
        # 用户的要求原话就是"不要随内容滚动或布局变化而移动"。
        listing.verticalScrollBar().valueChanged.connect(self._hide_session_card)

    def _show_session_card(self, item, row_rect) -> None:
        payload = item.data(TIP_ROLE)
        if not payload:
            return
        title, updated_at, project = payload
        key = (item.data(Qt.ItemDataRole.UserRole), row_rect)
        if key == self._hover_key and self.hover_card.isVisible():
            return  # 鼠标在同一行里挪：锚点和内容都没变，不必每帧重排一次卡片
        self._hover_key = key
        self.hover_card.show_for(title, time_ago(updated_at) if updated_at else "",
                                 project, row_rect)

    def _hide_session_card(self, *_ignored) -> None:
        self._hover_key = None
        self.hover_card.hide()

    # ── 置顶 ──────────────────────────────────────────────────
    def pin_key(self, session_id, project) -> str:
        return "session_pins/" + ProjectRegistry.session_key(project) + "/" + session_id

    def is_pinned(self, session_id, project) -> bool:
        return self.w._settings.value(self.pin_key(session_id, project), False, type=bool)

    def toggle_pin(self, session_id, project) -> None:
        """切换置顶并立刻重排列表——顺序真的变了才算生效。

        此前置顶状态只写进 QSettings、没有任何地方读它，点了界面上一点变化都没有
        （见 docs/ui-component-audit.md 缺陷 3）。
        """
        pinned = not self.is_pinned(session_id, project)
        self.w._settings.setValue(self.pin_key(session_id, project), pinned)
        self.w._settings.sync()
        self.w._refresh_sessions()
        self.w._set_status("已置顶，列表已移到最前" if pinned else "已取消置顶", timeout_ms=2400)

    def refresh(self, entries):
        self.entries = entries
        self._hide_session_card()   # 条目会被原地改写，卡片上的内容可能已经过期
        self.refresh_projects()

    def refresh_projects(self):
        w = self.w
        if w.project != self._active_project:
            if w.selected_project is not None:
                self.expanded.add(w.project)
            self._active_project = w.project
        grouped = defaultdict(list)
        for session, project in self.entries:
            grouped[project].append(session)
        snapshot = []
        for project in w.project_registry.ordered_projects():
            sessions = grouped[project]
            sessions.sort(key=lambda s: (not self.is_pinned(s.session_id, project), -s.updated_at))
            visible = sessions if project in self.show_all else sessions[:5]
            snapshot.append((project, w.project_registry.display_name(project), w.project_registry.is_pinned(project),
                             w.project_registry.section(project), project in self.expanded, project in self.show_all,
                             len(sessions), tuple((s.session_id, self.title(s), self.is_pinned(s.session_id, project))
                                                  for s in visible if project in self.expanded)))
        snapshot = (theme.current(), tuple(snapshot))
        if snapshot != self._project_snapshot:
            scroll = w.projects_scroll.verticalScrollBar()
            position = scroll.value()
            updates_enabled = w.projects_scroll.updatesEnabled()
            # Keep a list replacement and its new geometry in the same frame.
            # An enclosing switch may already have disabled updates; leave that
            # state alone rather than explicitly disabling its child again.
            if updates_enabled:
                w.projects_scroll.setUpdatesEnabled(False)
            try:
                self._rebuild_projects(grouped)
                self._project_snapshot = snapshot
                for index in range(w.projects_layout.count()):
                    widget = w.projects_layout.itemAt(index).widget()
                    if widget:
                        widget.show()
                self.fit_projects()
                scroll.setValue(min(position, scroll.maximum()))
            finally:
                if updates_enabled:
                    w.projects_scroll.setUpdatesEnabled(True)
        self._sync_project_selection()
        w.project_label = w.project_buttons.get(w.selected_project)
        w.crumb_project.setText(w.project_registry.display_name(w.project) if w.selected_project else "普通聊天")
        w.crumb_project.setToolTip(str(w.selected_project) if w.selected_project else "未选择项目")
        w.project_registry.persist()
        self.sync_context()

    def _sync_project_selection(self):
        """A conversation change only changes selection, not project widgets."""
        w = self.w
        for project, button in w.project_buttons.items():
            active = project == w.project
            if bool(button.property("projectActive")) != active:
                button.setProperty("projectActive", active)
                button.update()
        for project, children in self.project_lists.items():
            target = next((children.item(index) for index in range(children.count())
                           if project == w.project and
                           children.item(index).data(Qt.ItemDataRole.UserRole) == w.session_id), None)
            if children.currentItem() is not target or (target is not None and not target.isSelected()):
                position = children.verticalScrollBar().value()
                children.clearSelection()
                children.setCurrentItem(target)
                children.verticalScrollBar().setValue(position)

    def _rebuild_projects(self, grouped):
        w = self.w
        self._hide_session_card()   # 列表要整批换掉，钉在旧行上的卡片必须先收
        self.project_lists = {}
        while w.projects_layout.count():
            widget = w.projects_layout.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        w.project_buttons = {}
        previous_section = None
        for project in w.project_registry.ordered_projects():
            section = "置顶" if w.project_registry.is_pinned(project) else w.project_registry.section(project)
            if section != previous_section and (section or previous_section):
                heading = QLabel(section or "未分区")
                heading.setTextFormat(Qt.TextFormat.PlainText)
                heading.setObjectName("projectSectionHeading")
                heading.setContentsMargins(9, 7, 0, 3)
                heading.setStyleSheet(f"color:{typography.MUTED}; font-size:12px; background:transparent;")
                w.projects_layout.addWidget(heading)
            previous_section = section
            button = ProjectButton(w.project_registry.display_name(project))
            button.setObjectName("projectButton")
            button.setProperty("projectActive", project == w.project)
            button.setProperty("expanded", project in self.expanded)
            button.setProperty("projectPinned", w.project_registry.is_pinned(project))
            button.setFixedHeight(34)
            button.setToolTip(str(project))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _=False, p=project: self.select_project(p))
            button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda pos, p=project, source=button: self.project_actions.show(p, source.mapToGlobal(pos)))
            w.projects_layout.addWidget(button)
            w.project_buttons[project] = button
            sessions = grouped[project]
            if project not in self.expanded or not sessions:
                continue
            container = QWidget()
            layout = QVBoxLayout(container)
            layout.setContentsMargins(26, 0, 0, 0)
            layout.setSpacing(1)
            children = type(w.sessions_box)()
            children.setItemDelegate(ConversationDelegate(children))
            children.setProperty("compactConversation", True)
            children.setMouseTracking(True)
            self.bind_hover_card(children)
            children.setStyleSheet(w.sessions_box.styleSheet())
            children.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            children.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            children.itemClicked.connect(w._queue_selected_session)
            children.menuRequested.connect(lambda pos, source=children: w.conversation_view._show_session_menu(pos, source=source))
            visible = sessions if project in self.show_all else sessions[:5]
            for session in visible:
                item = self.item(session, project)
                children.addItem(item)
            children.setFixedHeight(len(visible)*32+2)
            layout.addWidget(children)
            if len(sessions) > 5:
                more = self.utility("收起" if project in self.show_all else "展开显示", lambda _=False, p=project: self.toggle_all(p), "展开或收起此项目的会话")
                more.setStyleSheet(f"QPushButton {{ text-align:left; color:{typography.MUTED}; background:transparent; border:0; padding-left:9px; }}")
                layout.addWidget(more)
            w.projects_layout.addWidget(container)
            self.project_lists[project] = children

    def sync_context(self):
        selected = self.w.selected_project
        self.context_project.setText(self.w.project_registry.display_name(selected) if selected else "选择项目")
        self.context_project.setToolTip(("更改聊天项目" if selected else "选择项目")+"\nCtrl+Alt+Shift+O")
        self.context_project.setIcon(self.context_icon("folder", "#30343b" if selected else "#8b8f93"))
        # 圆角 = 按钮高的一半，跟着按钮走。写死 15px 的话，按钮一缩小圆角就比控件还大，
        # 芯片会从"圆角块"变成"胶囊"。
        chip_radius = self.context_project.height() // 2
        theme.style_widget(self.context_project,
            f"QPushButton {{ color:{'#2c3037' if selected else '#8b8f93'}; background:transparent; border:0; border-radius:{max(4, chip_radius - 6)}px; padding:0 4px; }} QPushButton:hover {{ background:rgba(180,184,193,60); }}", light=True)
        theme.style_widget(self.project_chip, f"#projectSelection {{ background:{'#e6e7e9' if selected else 'transparent'}; border:0; border-radius:{chip_radius}px; }}", light=True)
        self.clear_project.setVisible(selected is not None)

    def sync_context_visibility(self):
        """The project/computer row belongs to the unsent conversation draft."""
        w = self.w
        session_id = w.session_id or w.context_runtime.session_id
        state_key = f"chat_started/{w._project_session_key(w.project)}/{session_id}"
        started = str(w._settings.value(state_key, False)).lower() in {"true", "1"}
        has_user_message = any(
            message.role == "user" and not message.tool_results
            and bool(message.content.strip() or message.images or message.attachment_context)
            for message in w.conversation.history
        )
        if has_user_message and not started:
            # Rewind/compaction may replace history. The same session stays
            # started; a new chat gets a fresh identity and no started marker.
            started = True
            w._settings.setValue(state_key, True)
            w._settings.sync()
        visible = not started
        if self.context_header.isHidden() == visible:
            # Hide the whole header, including its layout height. Hiding only
            # the inner context widget leaves an empty strip above the input.
            self.context_header.setVisible(visible)
            self.surface.layout().invalidate()
            self.surface.layout().activate()
            self.surface.updateGeometry()
            self.w.compose_layout.invalidate()

    def fit_projects(self):
        w = self.w
        w.projects_layout.activate()
        height = w.projects_layout.sizeHint().height()+2
        w.projects_scroll.setFixedHeight(min(height, max(90, int(w.side.height()*.43))))

    def select_project(self, project):
        w = self.w
        if w.busy:
            return
        if project == w.project:
            self.expanded.symmetric_difference_update({project})
        else:
            self.expanded.add(project)
            w._set_project(project, opened=True)
        w._refresh_sessions()
        w._layout_stage()

    def toggle_all(self, project):
        self.show_all.symmetric_difference_update({project})
        self.refresh_projects()

    def new_chat(self):
        w = self.w
        if w.busy:
            return
        try:
            w.session_controller.save()
        except OSError as exc:
            w._set_status(f"无法保存当前会话：{exc}")
            return
        w.new_chat()
        try:
            w.session_controller.create_empty()
        except OSError as exc:
            w._set_status(f"无法创建新聊天：{exc}")
            return
        if w.selected_project is not None:
            self.expanded.add(w.project)
        w.project_registry.visit_session(w.project, w.session_id)
        w._set_chat_title("新聊天")
        w._remember_project_view()
        w._refresh_sessions()
        w._layout_stage()

    def toggle_search(self):
        self.search_open = not self.search_open
        self.w.session_search.setVisible(self.search_open)
        if self.search_open:
            self.w.session_search.setFocus()
        else:
            self.w.session_search.clear()

    def open_menu(self):
        w = self.w
        # 会话级动作放最前：深色档顶栏的「分享会话 / ⋯」都被隐藏了，这里（以及会话
        # 右键菜单）是重命名 / 导出 / 删除在深色档唯一还看得见的入口。
        w._topbar_menu(self.more, [
            ("重命名会话", w._rename_current_session),
            ("导出会话", lambda: w._export_current_session("markdown")),
            ("删除会话", w._delete_current_session),
            (None, None),
            ("任务目标", w._edit_goal),
            ("计划模式", w._toggle_plan_mode),
            ("反馈", w._send_feedback),
            ("设置", w.open_settings),
        ])

    def select_project_menu(self):
        w = self.w
        if w.busy:
            return
        actions = [(w.project_registry.display_name(p), lambda _=False, p=p: w._set_project(p, opened=True))
                   for p in w.project_registry.ordered_projects()]
        if w.selected_project is not None:
            actions.extend([(None, None), ("取消项目选择", w.clear_project_selection)])
        actions.append((None, None))
        actions.append(("＋ 添加项目", w.change_project))
        w._topbar_menu(self.context_project, actions)
