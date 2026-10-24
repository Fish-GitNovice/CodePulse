"""Project-owned chats and a global, recently opened conversation list."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QCursor, QColor, QFontMetrics, QIcon, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import QHBoxLayout, QLabel, QListWidgetItem, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget, QTabBar, QFrame, QLayout

from . import desktop_theme as theme, desktop_typography as typography
from .desktop_popup import HoverCard
from .desktop_project_menu import ProjectActions
from .desktop_session_cache import session_key
from .desktop_typography import text_font
from .desktop_ui import elide, ui_font
from .glass.chrome import SessionList
from .session.projects import ProjectRegistry
from .sessions import time_ago

PROJECT_ROLE = int(Qt.ItemDataRole.UserRole)+1
PINNED_ROLE = int(Qt.ItemDataRole.UserRole)+2
# 悬停信息卡的载荷：`(标题, 更新时间戳, 项目名)`。挂在条目上而不是让卡片回头去查，
# 是因为列表会被 `_refresh_sessions` 原地复用条目——载荷跟着条目走就不会错位。
TIP_ROLE = int(Qt.ItemDataRole.UserRole)+3


def is_empty_task(session):
    """Only unnamed, message-free tasks share the space's new-task entry."""
    return session.message_count == 0 and session.title in {"未命名会话", "新任务"}


class ConversationDelegate(QStyledItemDelegate):
    """会话行：完整的圆角背景、缩进标题，以及清晰的三点操作入口。

    当前会话和悬停行都显示操作入口；三个圆点独立绘制，不依赖字体字形。

    项目树里挂在项目下面的子列表是**紧凑档**（`compactConversation`）：项目名
    已经写在父行上，副标题再重复一遍只是噪音，所以只留一行标题、行高压到 30。
    """

    ROW_HEIGHT = 52
    COMPACT_ROW_HEIGHT = 30

    @staticmethod
    def _compact(option) -> bool:
        widget = getattr(option, "widget", None)
        return bool(widget is not None and widget.property("compactConversation"))

    def sizeHint(self, option, index):
        return QSize(150, self.COMPACT_ROW_HEIGHT if self._compact(option) else self.ROW_HEIGHT)

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        compact = self._compact(option)
        area = (QRectF(option.rect).adjusted(1, 1, -1, -1) if compact
                else QRectF(option.rect).adjusted(1, 3, -2, -3))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        pinned = bool(index.data(PINNED_ROLE))
        if selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("selected"))
            painter.drawRoundedRect(area, 12, 12)
        elif hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("hover"))
            painter.drawRoundedRect(area, 12, 12)

        ink = theme.token_color("ink" if selected else "ink_soft")
        if selected:
            ink = theme.token_color("ink")
        title_font = ui_font(13 if compact else 14, 500, tracking=0)
        painter.setFont(title_font)
        painter.setPen(ink)
        # Indent the title, while keeping the task's rounded surface as wide as
        # its project row. Indenting the whole list cuts off its left side.
        left = area.left() + (32 if compact else 12)
        show_menu = hovered or selected
        reserve = 36 if compact or show_menu else 12
        if pinned:
            painter.setBrush(theme.token_color("accent"))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QPointF(area.left() + 5.5, area.center().y()), 2.0, 2.0)
        title = elide(index.data() or "", title_font, max(1, area.width() - (left - area.left()) - reserve))
        top = area.top() + (1 if compact else 4)
        painter.drawText(QRectF(left, top, area.width() - (left - area.left()) - reserve, area.height() if compact else 23),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, title)
        payload = index.data(TIP_ROLE)
        if payload and not compact:
            _, updated, project = payload
            detail_font = ui_font(12)
            painter.setFont(detail_font)
            painter.setPen(theme.token_color("muted"))
            detail = elide(f"{project}  ·  {time_ago(updated) if updated else '刚刚'}", detail_font, area.width() - 25)
            painter.drawText(QRectF(left, area.top()+28, area.width()-25, 19), Qt.AlignmentFlag.AlignVCenter, detail)
        if show_menu:
            # Paint real dots at the display's DPR. The font's ellipsis glyph
            # can be almost invisible at the sidebar's compact text size.
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("ink_soft"))
            center = QPointF(area.right()-17, area.center().y())
            for offset in (-4.5, 0, 4.5):
                painter.drawEllipse(center + QPointF(offset, 0), 1.25, 1.25)
        painter.restore()


class SidebarNavigation:
    def __init__(self, window):
        self.w = w = window
        self.project_actions = ProjectActions(self)
        self.expanded = {w.project}
        self.collapsed_projects = set()
        self._active_project = w.project
        self.show_all = set()
        self.entries = []
        self.project_lists = {}
        self.project_groups = {}
        self._project_snapshot = None
        self._project_refresh_timer = QTimer(w)
        self._project_refresh_timer.setSingleShot(True)
        self._project_refresh_timer.setInterval(32)
        self._project_refresh_timer.timeout.connect(self._flush_project_refresh)
        self._visible_sessions = 0
        self._hover_key = None
        self._hover_target = None
        self._hover_hide_timer = QTimer(w)
        self._hover_hide_timer.setSingleShot(True)
        self._hover_hide_timer.timeout.connect(self._hide_session_card)
        self.hover_card = HoverCard(w)
        self.hover_card.activated.connect(self._activate_hovered_session)
        self.hover_card.entered.connect(self._hover_hide_timer.stop)
        self.hover_card.left.connect(self._hide_session_card)
        self.bind_hover_card(w.sessions_box)
        w.sessions_box.setItemDelegate(ConversationDelegate(w.sessions_box))
        w.new_button.clicked.disconnect()
        w.new_button.clicked.connect(self.new_chat)
        from .desktop_aether import build_navigation
        build_navigation(self)
        self.project_shortcut = QShortcut(QKeySequence("Ctrl+Alt+Shift+O"), w, activated=self.select_project_menu)
        self.apply()
        self.refresh(w._iter_recent_sessions())

    @staticmethod
    def utility(text, callback, tooltip, height=30):
        item = QPushButton(text)
        item.setFont(ui_font(14))
        item.setFixedHeight(height or 30)
        item.setToolTip(tooltip)
        item.clicked.connect(callback)
        return item

    def apply(self):
        w = self.w
        theme.style_widget(w.sessions_box,
            "QListWidget { background:transparent; border:none; padding:0; }"
            "QListWidget::item { border:none; padding:0; margin:0; }")
        theme.style_widget(self.scope,
            "QTabBar::tab { padding:8px 16px; color:@muted; border-bottom:2px solid transparent; }"
            "QTabBar::tab:selected { color:@ink; border-bottom-color:@ink; }"
            "QTabBar::tab:hover { background:@hover; }")
        from .desktop_aether import refresh_navigation
        refresh_navigation(self)

    @staticmethod
    def title(session):
        return "新任务" if not session.message_count and session.title == "未命名会话" else " ".join(session.title.split()) or "未命名会话"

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
                                self.w.project_registry.display_name(project),
                                str(getattr(session, "preview", "") or "")))
        return item

    # ── 悬停信息卡 ────────────────────────────────────────────
    def bind_hover_card(self, listing) -> None:
        """让一个会话列表的悬停驱动信息卡。

        `w.sessions_box` 和每个项目展开出来的子列表是同一个 `SessionList` 类，但是
        不同实例；两处都要绑，否则展开项目之后悬停就没有卡片了。
        """
        scroll = getattr(self.w, "navigation_scroll", None)
        if scroll is not None:
            scroll.forward_wheel_from(listing.viewport())
        listing.rowHovered.connect(self._show_session_card)
        listing.hoverCleared.connect(self._request_hide_session_card)
        # 滚动时行会挪位置，而卡片是"钉"在锚点上的——直接收起来，而不是跟着飘。
        # 用户的要求原话就是"不要随内容滚动或布局变化而移动"。
        listing.verticalScrollBar().valueChanged.connect(self._hide_session_card)

    def _show_session_card(self, item, row_rect) -> None:
        payload = item.data(TIP_ROLE)
        if not payload:
            return
        title, updated_at, project = payload[:3]
        preview = payload[3] if len(payload) > 3 else ""
        key = (item.data(Qt.ItemDataRole.UserRole), row_rect)
        if key == self._hover_key and self.hover_card.isVisible():
            return  # 鼠标在同一行里挪：锚点和内容都没变，不必每帧重排一次卡片
        self._hover_key = key
        self._hover_target = (item.data(PROJECT_ROLE), item.data(Qt.ItemDataRole.UserRole),
                              title)
        self._hover_hide_timer.stop()
        self.hover_card.show_for(title, time_ago(updated_at) if updated_at else "",
                                 project, row_rect, preview)

    def _request_hide_session_card(self, *_ignored) -> None:
        """Keep the card alive while the pointer crosses the row-to-card gap."""
        if not self.hover_card.isVisible():
            self._hide_session_card()
            return
        cursor = QCursor.pos()
        card = QRect(self.hover_card.mapToGlobal(QPoint(0, 0)), self.hover_card.size())
        anchor = self._hover_key[1] if self._hover_key else QRect()
        anchor_global = QRect(self.w.mapToGlobal(anchor.topLeft()), anchor.size())
        bridge = QRect(anchor_global.right(), min(anchor_global.top(), card.top()),
                       max(1, card.left() - anchor_global.right() + 8),
                       max(anchor_global.height(), card.height()))
        if card.adjusted(-8, -8, 8, 8).contains(cursor) or bridge.contains(cursor):
            if not self._hover_hide_timer.isActive():
                self._hover_hide_timer.start(220)
            return
        self._hide_session_card()

    def _hide_session_card(self, *_ignored) -> None:
        self._hover_hide_timer.stop()
        self._hover_key = None
        self._hover_target = None
        self.hover_card.hide()

    def _activate_hovered_session(self) -> None:
        target, self._hover_target = self._hover_target, None
        self._hover_hide_timer.stop()
        self.hover_card.hide()
        if target is None:
            return
        project, session_id, title = target
        if not project or not session_id:
            return
        w = self.w
        follow = lambda: w.transcript.follow_latest()
        if w.project == Path(project) and w.session_id == session_id:
            follow()
            return
        w.conversation_view._request_session_open(
            Path(project), session_id, title=title, from_sidebar=True,
            on_opened=follow)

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
            if w.selected_project is not None and w.project not in self.collapsed_projects:
                self.expanded.add(w.project)
            self._active_project = w.project
        grouped = defaultdict(list)
        for session, project in self.entries:
            grouped[project].append(session)
        snapshot = self._projects_state(grouped)
        if snapshot != self._project_snapshot:
            if self._project_transitions_running():
                # Keep the widgets being animated alive. Coalesce incoming
                # metadata changes and apply the newest entries once idle.
                self._project_refresh_timer.start()
                self._sync_project_selection()
                return
            self._project_refresh_timer.stop()
            tree = w.project_tree_scroll
            bar = w.navigation_scroll.verticalScrollBar()
            position = bar.value()
            updates_enabled = tree.updatesEnabled()
            if updates_enabled:
                tree.setUpdatesEnabled(False)
            try:
                self._rebuild_projects(grouped)
                self._project_snapshot = snapshot
                self.fit_projects()
                bar.setValue(min(position, bar.maximum()))
            finally:
                if updates_enabled:
                    tree.setUpdatesEnabled(True)
        self._sync_project_selection()
        # 标题记的是**空间（项目）数量**，不是会话数（会话数在每行末尾）。默认
        # 工作区是内置空间，不计入——它只是会话的兜底去处。折叠箭头由
        # SectionHeading 自己画，不进文本；计数在这里即时刷新。
        spaces = len([project for project in w.project_buttons
                      if project != w.project_registry.general_project])
        w.projects_heading.setText(f"空间 ({spaces})" if spaces else "空间")
        w.projects_heading.setToolTip(
            f"{spaces} 个空间" + (f" · 当前列出 {self._visible_sessions} 个会话"
                                  if self._visible_sessions else ""))
        w.project_label = w.project_buttons.get(w.selected_project)
        w.project_registry.persist()

    def _project_transitions_running(self):
        reveals = [self.w.spaces_reveal, self.w.recent_reveal]
        for group in self.project_groups.values():
            reveals.extend((group.reveal, group.session_body.reveal))
        return any(reveal.animation.state() == reveal.animation.State.Running for reveal in reveals)

    def _flush_project_refresh(self):
        if self._project_transitions_running():
            self._project_refresh_timer.start()
        else:
            self.refresh_projects()

    def _projects_state(self, grouped):
        """Include the default workspace in the same invalidation as projects."""
        w = self.w
        snapshot = []
        projects = w.project_registry.ordered_projects()
        general = w.project_registry.general_project
        if general is not None and (grouped.get(general) or w.project == general):
            projects.insert(0, general)
        for project in projects:
            sessions = grouped[project]
            sessions.sort(key=lambda s: (not self.is_pinned(s.session_id, project), -s.updated_at))
            visible = sessions if project in self.show_all else sessions[:5]
            title = '默认工作区' if project == general else w.project_registry.display_name(project)
            snapshot.append((project, title, w.project_registry.is_pinned(project),
                             w.project_registry.section(project), project in self.expanded, project in self.show_all,
                             len(sessions), tuple((s.session_id, self.title(s), self.is_pinned(s.session_id, project))
                                                  for s in visible if project in self.expanded)))
        return theme.current(), tuple(snapshot)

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
        """重建侧栏空间树。

        空间导航只有这一处：一行一个空间，展开后会话就排在下面（参考界面的结构）。
        原「空间工作区」总览页（一屏大卡片）与其平铺列表已删除。
        """
        w = self.w
        self._hide_session_card()
        self._clear_layout(w.project_tree_layout)
        self.project_lists = {}
        self.project_groups = {}
        w.project_buttons = {}
        self._visible_sessions = sum(len(sessions) for sessions in grouped.values())
        # The built-in workspace always precedes user project sections.
        general = w.project_registry.general_project
        if general is not None and (grouped.get(general) or w.project == general):
            self._project_row(general, grouped.get(general, []), title="默认工作区", symbol="project")
        groups = {}
        for project in w.project_registry.ordered_projects():
            section = "置顶" if w.project_registry.is_pinned(project) else w.project_registry.section(project)
            groups.setdefault(section, []).append(project)
        for section, projects in groups.items():
            if section:
                w.project_tree_layout.addWidget(self._tree_heading(section))
            for project in projects:
                self._project_row(project, grouped[project])
        w.project_tree_layout.addStretch(1)
        # 刚建出来的控件带 WA_WState_Hidden：不 show() 的话布局把它们当空项跳过，
        # 树的高度会算成 0，滚动区永远不出滚动条。老版本也是靠这一手。
        for index in range(w.project_tree_layout.count()):
            widget = w.project_tree_layout.itemAt(index).widget()
            if widget is not None:
                widget.show()
        # 树的真实高度要当场定下来：`widgetResizable` 的滚动区只在自身尺寸变化时
        # 重算内容高度，而刷新项目时滚动区并没变——不把最小高度写上，内容再高
        # 也会被压进视口，滚动条永远是 0，恢复滚动位置也就无从谈起。
        self._sync_project_tree_height(immediate=True)

    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            widget = layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    @staticmethod
    def _tree_heading(section):
        heading = QLabel(section)
        heading.setObjectName("treeSectionHeading")
        theme.style_widget(heading,
            "QLabel { color:@faint; font-size:11px; font-weight:700; letter-spacing:.6px;"
            " background:transparent; padding:8px 0 2px 8px; }")
        return heading

    def _project_row(self, project, sessions, *, title=None, symbol="folder"):
        """项目行 +（展开时）它下面的会话子列表。"""
        from .desktop_aether import ProjectRow
        w = self.w
        row = ProjectRow(title or w.project_registry.display_name(project), len(sessions),
                         expanded=project in self.expanded, symbol=symbol)
        row.setProperty("projectActive", project == w.project)
        row.setProperty("projectPinned", w.project_registry.is_pinned(project))
        row.setToolTip(str(project))
        row.clicked.connect(lambda _=False, p=project: self.select_project(p, toggle=True))
        if project in w.project_registry.paths:
            row.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            row.customContextMenuRequested.connect(
                lambda pos, p=project, source=row: self.project_actions.show(p, source.mapToGlobal(pos)))
        w.project_tree_layout.addWidget(row)
        w.project_buttons[project] = row
        if project in self.expanded and sessions:
            w.project_tree_layout.addWidget(self._session_group(project, sessions))

    def _session_group(self, project, sessions):
        """展开项目下的会话：背景铺满行，只将标题缩进一个层级。"""
        w = self.w
        container = QWidget()
        # 固定高度：树里剩下的空间留给末尾的 stretch，否则容器会被撑高、
        # 会话列表被挤到中间去（第一版就是这个样子）。
        container.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(container)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        # The delegate supplies the text indent; the list itself shares the
        # project's full width so selection and hover backgrounds stay whole.
        layout.setContentsMargins(0, 0, 0, 4)
        layout.setSpacing(0)
        children = SessionList()
        children.setObjectName("sessionList")
        children.setProperty("compactConversation", True)
        children.setItemDelegate(ConversationDelegate(children))
        children.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        children.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.bind_hover_card(children)
        children.itemClicked.connect(w._queue_selected_session)
        children.menuRequested.connect(
            lambda pos, source=children: w.conversation_view._show_session_menu(pos, source=source))
        visible = sessions if project in self.show_all else sessions[:5]
        for session in visible:
            children.addItem(self.item(session, project))
        children.setFixedHeight(len(visible) * ConversationDelegate.COMPACT_ROW_HEIGHT + 2)
        # Clip only the conversation rows while “展开全部” changes their height;
        # the action below them stays visible and follows the moving edge.
        body = QWidget()
        body.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        body_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        body_layout.addWidget(children)
        layout.addWidget(body)
        container.session_body = body
        container.more_button = None
        if len(sessions) > 5:
            more = self.utility("收起" if project in self.show_all else "展开全部",
                                lambda _=False, p=project: self.toggle_all(p),
                                "展开或收起此项目的会话")
            more.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(more,
                "QPushButton { text-align:left; color:@muted; background:transparent; border:0;"
                " padding:0 0 0 8px; font-size:12px; }"
                "QPushButton:hover { color:@accent; }")
            layout.addWidget(more)
            container.more_button = more
        self.project_lists[project] = children
        self.project_groups[project] = container
        container.session_signature = self._session_signature(project, sessions)
        from .desktop_navigation_animation import HeightDisclosure
        container.reveal = HeightDisclosure(container)
        container.reveal.set_expanded(True, layout.sizeHint().height())
        container.reveal.changed.connect(self._sync_project_tree_height)
        body.reveal = HeightDisclosure(body)
        body.reveal.set_expanded(True, children.height())
        body.reveal.changed.connect(lambda: self._fit_session_group(project, container))
        body.reveal.animation.finished.connect(lambda: self._finish_session_reveal(project, container))
        return container

    def _fit_session_group(self, project, group):
        if self.project_groups.get(project) is not group:
            return
        group.reveal.set_expanded(project in self.expanded, group.layout().sizeHint().height())

    def _finish_session_reveal(self, project, group):
        if self.project_groups.get(project) is group and project not in self.show_all:
            children = self.project_lists[project]
            while children.count() > 5:
                children.takeItem(children.count() - 1)
            children.setFixedHeight(children.count() * ConversationDelegate.COMPACT_ROW_HEIGHT + 2)
            self._fit_session_group(project, group)

    def _session_signature(self, project, sessions):
        visible = sessions if project in self.show_all else sessions[:5]
        return (project in self.show_all, len(sessions),
                tuple((s.session_id, self.title(s), self.is_pinned(s.session_id, project)) for s in visible))

    def _toggle_project(self, project):
        """Expand only this group; keep other rows, selections and widgets alive."""
        w = self.w
        self._hide_session_card()
        self.expanded.symmetric_difference_update({project})
        expanded = project in self.expanded
        if expanded:
            self.collapsed_projects.discard(project)
        else:
            self.collapsed_projects.add(project)
        row = w.project_buttons[project]
        row.setProperty('expanded', expanded)
        row.update()
        grouped = defaultdict(list)
        for session, owner in self.entries:
            grouped[owner].append(session)
        snapshot = self._projects_state(grouped)
        sessions = grouped[project]
        group = self.project_groups.get(project)
        if expanded and sessions and (group is None or group.session_signature != self._session_signature(project, sessions)):
            if group is not None:
                w.project_tree_layout.removeWidget(group)
                group.hide()
                group.deleteLater()
            group = self._session_group(project, sessions)
            group.reveal.set_expanded(False, group.layout().sizeHint().height())
            w.project_tree_layout.insertWidget(w.project_tree_layout.indexOf(row)+1, group)
        if group is not None:
            group.reveal.set_expanded(expanded and bool(sessions), group.layout().sizeHint().height(), animate=True)
        self._project_snapshot = snapshot
        bar = w.navigation_scroll.verticalScrollBar()
        position = bar.value()
        self._sync_project_tree_height()
        bar.setValue(min(position, bar.maximum()))
        self._sync_project_selection()

    def _sync_project_tree_height(self, *, immediate=False):
        w = self.w
        content = w.project_tree_scroll.widget()
        height = w.project_tree_layout.sizeHint().height()
        if content.minimumHeight() != height:
            content.setMinimumHeight(height)
        if immediate:
            w.project_tree_layout.activate()
        self.fit_projects()

    def fit_projects(self, *, animate=False):
        w = self.w
        has_projects = bool(w.project_buttons)
        # 尊重「空间」标题的折叠态：收起时布局重排不得把树重新亮出来。
        w.spaces_reveal.set_expanded(has_projects and w.projects_heading.isChecked(),
                                     w.project_tree_scroll.widget().minimumHeight(), animate=animate)
        self.empty.setVisible(not has_projects)
        self.empty.setText("还没有空间\n点右上角 ＋ 添加一个目录。")

    def select_project(self, project, *, toggle=False):
        """Sidebar rows only disclose groups; explicit project actions may switch."""
        w = self.w
        if toggle:
            self._toggle_project(project)
            return
        if w.busy:
            return
        self.collapsed_projects.discard(project)
        self.expanded.add(project)
        switched = project != w.project
        if switched:
            # `_set_project` 已经把空间上次的会话、草稿恢复回来了。这里再调一次
            # `new_chat()` 会把它顶掉，凭空多落一条空任务——用户看到的就是
            # "每切一次空间就多一个「新任务」"。
            if project == w._general_project:
                w.clear_project_selection()
            else:
                w._set_project(project, opened=True)
            if w.project != project:
                return
        self.scope.setCurrentIndex(0)
        w._show_chat()
        if w.session_id is None and getattr(w, "_project_restore_done", True):
            # 这个空间没有可恢复的会话：按「新任务」同一套规则来——优先复用
            # 已有的空任务（连带它的草稿），没有才把当前这张空白页就地落盘。
            # 还原还在后台读大档案时（`_project_restore_done` 仍为 False）
            # 不要抢先落一条空任务，否则档案一落地就多出一条"新任务"。
            self.new_chat()
        w.file_workspace.sync_visibility()
        self.refresh_projects()

    def toggle_all(self, project):
        self._hide_session_card()
        self.show_all.symmetric_difference_update({project})
        grouped = defaultdict(list)
        for session, owner in self.entries:
            grouped[owner].append(session)
        snapshot = self._projects_state(grouped)
        group = self.project_groups.get(project)
        if group is None:
            self.refresh_projects()
            return
        self._project_snapshot = snapshot
        children = self.project_lists[project]
        sessions = grouped[project]
        if project in self.show_all:
            for session in sessions[children.count():]:
                children.addItem(self.item(session, project))
            children.setFixedHeight(len(sessions) * ConversationDelegate.COMPACT_ROW_HEIGHT + 2)
        count = len(sessions) if project in self.show_all else min(5, len(sessions))
        if group.more_button is not None:
            group.more_button.setText('收起' if project in self.show_all else '展开全部')
        group.session_signature = self._session_signature(project, sessions)
        group.session_body.reveal.set_expanded(
            True, count * ConversationDelegate.COMPACT_ROW_HEIGHT + 2, animate=True)
        if group.session_body.reveal.animation.state() != group.session_body.reveal.animation.State.Running:
            self._finish_session_reveal(project, group)
        self._sync_project_selection()

    def new_chat(self):
        w = self.w
        if w.busy:
            return
        try:
            w.session_controller.save()
        except OSError as exc:
            w._set_status(f"无法保存当前会话：{exc}")
            return
        w._close_settings_page()
        w._show_chat()
        view = w.conversation_view
        if w.session_id and not w.conversation.history:
            # Keep the binding, unsent text and attachments when New Task is
            # pressed again. Also supersede any queued sidebar navigation.
            view.cancel_pending_navigation()
            w.input.setFocus()
            return
        unsaved_draft = not w.session_id and (w.input.toPlainText() or w._attached_files or w._attached_images)
        reusable = None if unsaved_draft else next(
            (session for session, project in w._iter_recent_sessions()
             if project == w.project and is_empty_task(session)), None)
        if reusable is not None:
            view._request_session_open(
                w.project, reusable.session_id, title=self.title(reusable),
                from_sidebar=True, announce=False)
            return
        if w.conversation.history:
            w.new_chat()
        else:
            # The initial, unsaved task can already contain a composer draft.
            # Materialize it in place instead of resetting its page and input.
            view.cancel_pending_navigation()
            view._activate_page(w.conversation, session_key(w.project, None))
        try:
            w.session_controller.create_empty()
        except OSError as exc:
            w._set_status(f"无法创建新任务：{exc}")
            return
        if w.selected_project is not None:
            self.expanded.add(w.project)
        w.project_registry.visit_session(w.project, w.session_id)
        w._set_chat_title("新任务")
        w._remember_project_view()
        w._refresh_sessions()
        w._layout_stage()
        w.input.setFocus()

    def select_project_menu(self):
        w = self.w
        if w.busy:
            return
        actions = [(w.project_registry.display_name(p), lambda _=False, p=p: w._set_project(p, opened=True))
                   for p in w.project_registry.ordered_projects()]
        if w.selected_project is not None:
            actions.extend([(None, None), ("取消空间选择", w.clear_project_selection)])
        actions.append((None, None))
        actions.append(("＋ 添加空间", w.change_project))
        # 顶栏项目面包屑已删除：键盘入口改为锚在侧栏「空间」标题的 ＋ 上。
        w._topbar_menu(self.add_project, actions)
