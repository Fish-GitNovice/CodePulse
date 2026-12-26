"""Project-owned chats and a global, recently opened conversation list."""
from __future__ import annotations

from collections import defaultdict
import time
from pathlib import Path
from typing import NamedTuple
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QCursor, QFontMetricsF, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import QListWidget, QListWidgetItem, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget, QLayout
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_popup import (
    CARD_GAP,
    CARD_GUTTER_GAP,
    CARD_MIN_GUTTER_SURFACE,
    POPUP_MARGIN,
    HoverCard,
)
from codepulse.desktop.shell.desktop_project_menu import ProjectActions
from codepulse.desktop.chat.desktop_session_cache import session_key
from codepulse.desktop.theme.desktop_spinner import PERIOD as SPIN_PERIOD, paint_spinner
from codepulse.desktop.theme.desktop_ui import navigation_font, ui_font
from codepulse.font_catalog import NAVIGATION_FONT_STACK
from codepulse.glass.chrome import SessionList
from codepulse.session.projects import ProjectRegistry
from codepulse.sessions import time_ago

PROJECT_ROLE = int(Qt.ItemDataRole.UserRole)+1
PINNED_ROLE = int(Qt.ItemDataRole.UserRole)+2
# 悬停信息卡的载荷：`(标题, 更新时间戳, 项目名)`。挂在条目上而不是让卡片回头去查，
# 是因为列表会被 `_refresh_sessions` 原地复用条目——载荷跟着条目走就不会错位。
TIP_ROLE = int(Qt.ItemDataRole.UserRole)+3
# 该会话有正在执行的轮次（后台运行也标）。`_refresh_sessions` 每次原地刷写，
# 最近列表的行尾指示只看这个角色，不回头查运行注册表。
RUNNING_ROLE = int(Qt.ItemDataRole.UserRole)+4
# 分区标题（「空间」「最近」）的文字左缘与上方「新建任务」图标左缘齐平（侧栏内容左缘 + 10）。
HEADING_TEXT_INSET = 10


class _ProjectState(NamedTuple):
    """侧栏一行的渲染指纹：任一项变了才重建空间树。

    用具名元组而不是裸元组：展开/收起要就地改 `expanded`（`_toggle_project`），
    裸元组只能按下标切片重拼；字段一变，切片就会静默改错位置——`len(sessions)`
    被写成 `False`，快照永远对不上，每次刷新都重建整棵树。
    """
    path: Path
    title: str
    expanded: bool
    show_all: bool
    count: int
    sessions: tuple


def is_empty_task(session):
    """Only unnamed, message-free tasks share the space's new-task entry."""
    return session.message_count == 0 and session.title in {"未命名会话", "新任务"}


class ConversationDelegate(QStyledItemDelegate):
    """会话行：完整的圆角背景、缩进标题，以及清晰的三点操作入口。

    当前会话和悬停行都显示操作入口；三个圆点独立绘制，不依赖字体字形。

    项目树里挂在项目下面的子列表是**紧凑档**（`compactConversation`）：项目名
    已经写在父行上，副标题不再重复，只保留一行标题。
    """

    ROW_HEIGHT = 52
    # At the user's 15px preference and 150% display scale, 32 design pixels
    # become 51 physical pixels, matching the reference list's baseline rhythm.
    COMPACT_ROW_HEIGHT = theme.SIDEBAR_ROW_HEIGHT
    # 行尾「运行中」标记是一个 0.8s 一圈的 conic 环（画法见 desktop_spinner）：
    # 33ms 一拍（30fps）对一枚 12px 的小环足够顺滑；每拍只重绘标记那一小块
    # 矩形，不碰标题和列表。壁纸播放时它叠加在每秒 30 次的全窗重绘之上，
    # 60fps 的唤醒在这里纯属浪费。
    SPIN_INTERVAL = 33
    SPIN_SIZE = 12
    # 行尾「⋯」圆形操作按钮直径，与空间行 ProjectRow.ACTION_SIZE 保持一致。
    ACTION_SIZE = 22

    def __init__(self, parent=None):
        super().__init__(parent)
        self._font_key = None
        self._spin_started = time.monotonic()
        self._running_rows = []
        self._spin_timer = QTimer(self)
        self._spin_timer.setInterval(self.SPIN_INTERVAL)
        self._spin_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._spin_timer.timeout.connect(self._spin)
        if parent is not None and parent.property('runningIndicator'):
            parent.installEventFilter(self)
            model = parent.model()
            model.dataChanged.connect(self._running_data_changed)
            for signal in (model.rowsInserted, model.rowsRemoved, model.rowsMoved,
                           model.modelReset, model.layoutChanged):
                signal.connect(self._sync_running_indicator)
            self._sync_running_indicator()

    def _running_data_changed(self, _first, _last, roles):
        if not roles or RUNNING_ROLE in roles:
            self._sync_running_indicator()

    def _sync_running_indicator(self, *_):
        listing = self.parent()
        # Model teardown can emit rowsRemoved after the parent has already
        # become a plain QWidget wrapper. Never query that dying list.
        if not isinstance(listing, QListWidget) or not isValid(listing):
            self._running_rows = []
            self._spin_timer.stop()
            return
        self._running_rows = [row for row in range(listing.count())
                              if listing.item(row).data(RUNNING_ROLE)]
        if self._running_rows and listing.isVisible():
            if not self._spin_timer.isActive():
                self._spin_started = time.monotonic()
                self._spin_timer.start()
        else:
            self._spin_timer.stop()

    def eventFilter(self, watched, event):
        if watched is self.parent() and event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            self._sync_running_indicator()
        return super().eventFilter(watched, event)

    def _spin(self):
        listing = self.parent()
        if not isinstance(listing, QListWidget) or not isValid(listing):
            self._sync_running_indicator()
            return
        # Only repaint the small trailing marker of running rows. No session
        # refresh, layout work or repaint of the spaces tree on each tick.
        # 环只有 12px 宽（中心在 right-17）：19px 宽的窄条足够容纳它和抗锯齿
        # 边缘，不必把整个行高的 29px 条都刷掉。
        for row in self._running_rows:
            item = listing.item(row)
            if item is not None:
                rect = listing.visualItemRect(item)
                listing.viewport().update(QRect(rect.right() - 26, rect.top(), 19, rect.height()))

    def _shows_running(self, index):
        listing = self.parent()
        return bool(listing is not None and listing.property('runningIndicator') and index.data(RUNNING_ROLE))

    def theme_has_running_rows(self) -> bool:
        return bool(self._running_rows)

    def theme_spin_phase(self, now: float) -> float:
        return (now - self._spin_started) / SPIN_PERIOD % 1.0

    def menu_rect(self, rect, index):
        """Share the painted menu position with SessionList's hit testing."""
        compact = bool(self.parent().property('compactConversation'))
        # 紧凑档的命中区跟着胶囊走（上下也内缩 1px），菜单点才不会落在
        # 行与行之间的缝上。
        area = (theme.sidebar_row_area(rect) if compact
                else QRectF(rect).adjusted(1, 3, -2, -3))
        right = area.right() - (24 if self._shows_running(index) else 0)
        return QRectF(right - 34, area.top(), 34, area.height())

    def menu_button_rect(self, rect, index) -> QRectF:
        """行尾「⋯」圆形按钮的绘制、悬停与点击热区。"""
        target = self.menu_rect(rect, index)
        diameter = min(float(typography.ui_px(self.ACTION_SIZE)), max(16.0, target.height() - 4.0))
        center = target.center()
        return QRectF(center.x() - diameter / 2.0, center.y() - diameter / 2.0, diameter, diameter)

    def _prepare_fonts(self, compact):
        key = (compact, typography.ui_scale(), NAVIGATION_FONT_STACK)
        if key != self._font_key:
            title_size = typography.SIDEBAR_TITLE_SIZE if compact else 14
            # 会话标题在常态与选中态统一使用原生 Medium(500)：
            # CJK 回退字体 Resource Han Rounded CN 仅打包 500/700 两档，请求 400 会落回 500，
            # 而前置西文字体 Inter 同时具备 400 与 500；此前 400→500 的字重切换只会让英文/数字
            # 变粗变宽、中文纹丝不动，导致混排标题（如「你知道aa榜测试…」）在点击切换时横向跳动
            # 并偏移右侧渐隐边界。统一为 500 既避免 13px 圆体 Bold(700) 笔画过粗粘连，也让中英文
            # 字重协调、与空间行/悬浮卡一致，选中层级通过柔和胶囊底色与文字亮度区分。
            self._title_font = navigation_font(title_size, 500)
            self._title_strong_font = self._title_font
            self._detail_font = navigation_font(10 if compact else 12, 400)
            self._title_metrics = QFontMetricsF(self._title_font)
            self._title_strong_metrics = self._title_metrics
            self._detail_metrics = QFontMetricsF(self._detail_font)
            self._font_key = key

    @staticmethod
    def _compact(option) -> bool:
        widget = getattr(option, "widget", None)
        return bool(widget is not None and widget.property("compactConversation"))

    @staticmethod
    def stamp_text(updated) -> str:
        """行尾相对时间：紧凑档贴边显示，去掉单位间的空格（「3分钟前」）。

        文案是**在 paint 里现算**的，所以它只会和最近一次重绘时刻一致；
        空闲列表由 `SidebarNavigation.refresh_stamps` 定时重绘来推进。
        """
        if not updated:
            return ""
        return time_ago(updated).replace(" ", "")

    def sizeHint(self, option, index):
        return QSize(150, typography.ui_px(self.COMPACT_ROW_HEIGHT if self._compact(option) else self.ROW_HEIGHT))

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        compact = self._compact(option)
        self._prepare_fonts(compact)
        # 紧凑档的胶囊在行内上下各内缩 1px（`theme.sidebar_row_area`），
        # 相邻两行之间才留得出 2px 的缝——参考图里每一行都是各自独立的圆角
        # 卡片，不是连成一片。左右各留 1px，免得相邻行圆角贴在一起。
        area = (theme.sidebar_row_area(option.rect) if compact
                else QRectF(option.rect).adjusted(1, 3, -2, -3))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        pinned = bool(index.data(PINNED_ROLE))
        show_running = self._shows_running(index)
        if selected or hovered:
            theme.paint_sidebar_row_background(painter, area, selected=selected)

        ink = theme.token_color("session_title" if compact else "ink_soft")
        if selected:
            ink = theme.token_color("ink")
        title_font = self._title_strong_font if selected else self._title_font
        title_metrics = self._title_strong_metrics if selected else self._title_metrics
        painter.setFont(title_font)
        painter.setPen(ink)
        # 缩进：紧凑档（空间下的会话）和空间名左缘（`ProjectRow.TEXT_LEFT` = 31）及
        # 顶部「新建任务」文字对齐。`area` 比行本身多缩了 1px，所以这里取 30。
        left = area.left() + (30 if compact else 12)
        inset = option.widget.property("titleInset") if option.widget is not None else None
        if inset is not None:
            left = QRectF(option.rect).left() + float(inset)
        heading_aligned = inset is not None
        # 三点操作入口只跟悬停走：参考图里选中的行右侧只有时间，没有菜单点。
        show_menu = hovered
        # 右侧相对时间：参考图把"7分钟前"贴在行尾，标题再长也只在它左边省略。
        payload = index.data(TIP_ROLE)
        updated = payload[1] if payload else 0
        stamp = self.stamp_text(updated)
        if show_running:
            # The dot replaces the timestamp; reserve room for its hover menu
            # too, so moving the pointer does not shift or truncate the title.
            reserve = 60
        elif compact and stamp:
            stamp_width = self._detail_metrics.horizontalAdvance(stamp)
            # 时间和菜单共用右侧区域，切换时保持标题宽度不变。
            stamp_right = area.right() - 8
            # 小号时间完整显示；标题紧邻它左侧渐隐，仅留紧凑呼吸缝（约 8px）。
            reserve = round(area.right() - stamp_right + stamp_width) + typography.ui_px(8)
        else:
            reserve = 36 if compact or show_menu else 12
        top = area.top() + (0 if compact else typography.ui_px(4))
        title_rect = QRectF(left, top, max(0, area.width() - (left - area.left()) - reserve),
                            area.height() if compact else typography.ui_px(23))
        # 置顶标记留在标题前；运行标记仅在「最近」列表的行尾绘制，空间子列表不画加载环。默认缩进（36）里
        # 那块留白够画点；和分区标题齐平的列表标题贴着左缘，点跟着退到 6，免得压字。
        dot_center = QPointF(area.left() + (6 if heading_aligned else (16 if compact else 5.5)),
                             title_rect.center().y())
        if show_running:
            # 运行中：行尾一枚 0.8s 一圈的白色 conic 环（样式见 desktop_spinner），
            # 位置和「3分钟前」重叠——有状态时不占时间的位置，直接把它顶掉。
            size = self.SPIN_SIZE
            center = QPointF(area.right() - 17, title_rect.center().y())
            paint_spinner(painter,
                          QRectF(center.x() - size/2, center.y() - size/2, size, size),
                          theme.token_color("ink"),
                          (time.monotonic() - self._spin_started)/SPIN_PERIOD % 1.,
                          thickness=1.3)
        if pinned and not show_running:
            painter.setBrush(theme.token_color("accent"))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(dot_center, 2.0, 2.0)
        # Status dots disable the outline; restore the text pen before the title.
        painter.setPen(ink)
        title_width = title_rect.width()
        title = index.data() or ""
        painter.save()
        painter.setClipRect(title_rect, Qt.ClipOperation.IntersectClip)
        if not compact:
            title = title_metrics.elidedText(title, Qt.TextElideMode.ElideRight, round(title_width))
        # A transparent text layer preserves hinting and the actual row fill,
        # while avoiding Windows LCD colour fringes on the opaque sidebar.
        typography.draw_sidebar_text(
            painter, title_rect, title,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine,
            fade_width=typography.ui_px(16) if compact and title_metrics.horizontalAdvance(title) > title_width else 0)
        painter.restore()
        if compact and stamp and not show_menu and not show_running:
            painter.setFont(self._detail_font)
            painter.setPen(theme.token_color("session_meta"))
            typography.draw_sidebar_text(
                painter, QRectF(stamp_right - stamp_width, area.top(), stamp_width, area.height()),
                stamp, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        if payload and not compact:
            updated_at, project = payload[1], payload[2]
            painter.setFont(self._detail_font)
            painter.setPen(theme.token_color("muted"))
            detail = self._detail_metrics.elidedText(
                f"{project}  ·  {time_ago(updated_at) if updated_at else '刚刚'}", Qt.TextElideMode.ElideRight,
                max(1, round(area.width() - 25)))
            typography.draw_sidebar_text(
                painter, QRectF(left, area.top()+typography.ui_px(28), area.width()-25, typography.ui_px(19)),
                detail)
        if show_menu:
            # Paint real dots at the display's DPR. The font's ellipsis glyph
            # can be almost invisible at the sidebar's compact text size.
            widget = getattr(option, "widget", None)
            menu_hovered = bool(widget is not None and getattr(widget, "_menu_hover_row", -1) == index.row())
            menu_pressed = bool(menu_hovered and getattr(widget, "_menu_pressed_row", -1) == index.row())
            button_rect = self.menu_button_rect(option.rect, index)
            if menu_hovered or menu_pressed:
                theme.paint_sidebar_action_hover(painter, button_rect, pressed=menu_pressed)
            painter.setPen(Qt.PenStyle.NoPen)
            dot_token = "ink" if (menu_hovered or menu_pressed) else ("session_meta" if compact else "ink_soft")
            painter.setBrush(theme.token_color(dot_token))
            center = button_rect.center()
            for offset in (-4.5, 0, 4.5):
                painter.drawEllipse(center + QPointF(offset, 0), 1.25, 1.25)
        painter.restore()


class SidebarNavigation:
    # 「查看更多」折叠（参考界面同款）：最近区默认只列这么多条、空间树默认只
    # 列这么多行，余下的收进一行「查看更多 (N)」，点开看全部、再点「收起」
    # 折回。状态记进设置，重开应用保持。
    RECENT_VISIBLE = 30
    SPACES_VISIBLE = 5

    def __init__(self, window, *, refresh_entries: bool = True):
        self.w = w = window
        self.project_actions = ProjectActions(self)
        self.expanded = set()
        self.collapsed_projects = set()
        self._active_project = w.project
        self.show_all = set()
        settings = getattr(w, "_settings", None)
        # 空间树的展开态记进设置（与 recent/spacesShowAll 同一套口径）。旧版
        # 这里无条件 `self.expanded = {w.project}`：每次启动都把当前空间撑开，
        # 用户关闭前收起的动作白收（用户 2026-11-19 报的回归）。现在启动一律
        # 读记录——没有记录就收起，不再替用户做主（"首次启动撑开"的种子也
        # 删了：老用户在旧版下收起过但没落盘，会被种子误当成首次启动）。
        saved = settings.value("navigation/expandedProjects") \
            if settings is not None else None
        self.expanded = set()
        if saved is not None:
            if isinstance(saved, str):
                saved = [saved]
            for raw in saved or []:
                try:
                    self.expanded.add(Path(raw).resolve())
                except OSError:
                    continue
        self.recent_show_all = bool(settings.value("navigation/recentShowAll", False, type=bool)) \
            if settings is not None else False
        self.spaces_show_all = bool(settings.value("navigation/spacesShowAll", False, type=bool)) \
            if settings is not None else False
        self._all_entries = []
        self.entries = []
        self.search_query = ""
        self.project_lists = {}
        self.project_groups = {}
        self._project_snapshot = None
        self._project_refresh_timer = QTimer(w)
        self._project_refresh_timer.setSingleShot(True)
        self._project_refresh_timer.setInterval(32)
        self._project_refresh_timer.timeout.connect(self._flush_project_refresh)
        self._visible_sessions = 0
        # 用户最后点过的那个列表：高亮只留在一处，程序性打开会话时也先回到它。
        self._selection_owner = None
        self._hover_key = None
        self._hover_target = None
        self._hover_hide_timer = QTimer(w)
        self._hover_hide_timer.setSingleShot(True)
        self._hover_hide_timer.timeout.connect(self._hide_session_card)
        self.hover_card = HoverCard(w)
        self.hover_card.activated.connect(self._activate_hovered_session)
        self.hover_card.entered.connect(self._hover_hide_timer.stop)
        self.hover_card.left.connect(self._hide_session_card)
        # 行尾的相对时间是在 paint 里算的，空闲列表不会自己重画——不主动 tick，
        # 「刚刚」会一直挂到下次鼠标划过。20s 重绘一次就够（分钟级粒度）。
        self._stamp_timer = QTimer(w)
        self._stamp_timer.setInterval(20_000)
        self._stamp_timer.timeout.connect(self.refresh_stamps)
        self.bind_listing(w.sessions_box)
        w.sessions_box.setItemDelegate(ConversationDelegate(w.sessions_box))
        w.new_button.clicked.disconnect()
        w.new_button.clicked.connect(self.new_chat)
        from codepulse.desktop.shell.desktop_aether import build_navigation
        build_navigation(self)
        self.project_shortcut = QShortcut(QKeySequence("Ctrl+Alt+Shift+O"), w, activated=self.select_project_menu)
        self.apply()
        if refresh_entries:
            self.refresh(w._iter_recent_sessions())
            self.mark_active_session()
        self._stamp_timer.start()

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
        from codepulse.desktop.shell.desktop_aether import refresh_navigation
        refresh_navigation(self)

    def refresh_typography(self):
        """Reflow existing rows without reloading sessions or losing selection."""
        from codepulse.desktop.shell.desktop_aether import HeadingRow
        for heading in self.w.navigation_sidebar.findChildren(HeadingRow):
            heading.setFixedHeight(typography.ui_px(26))
        listings = [self.w.sessions_box, self.w.recent_box, *self.project_lists.values()]
        for listing in listings:
            listing.doItemsLayout()
            if listing is not self.w.sessions_box:
                listing.setFixedHeight(listing.count() * typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2)
            listing.updateGeometry()
            listing.viewport().update()
        recent = self.w.recent_box
        recent.reveal_extent = recent.count() * typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2
        self.w.recent_reveal.set_expanded(bool(recent.count()) and self.w.recent_heading.isChecked(), recent.reveal_extent)
        for project, group in self.project_groups.items():
            body = getattr(group, "session_body", None)
            if body is not None and hasattr(body, "reveal"):
                body.reveal.set_expanded(True, self.project_lists[project].height())
            self._fit_session_group(project, group)
        self._sync_project_tree_height()
        nav_scroll = getattr(self.w, "navigation_scroll", None)
        if nav_scroll is not None and hasattr(nav_scroll, "_update_edge_fade"):
            nav_scroll._update_edge_fade()

    @staticmethod
    def title(session):
        return "新任务" if not session.message_count and session.title == "未命名会话" else " ".join(session.title.split()) or "未命名会话"

    def _tip_payload(self, session, project) -> tuple:
        title = self.title(session)
        return (
            title,
            float(getattr(session, "updated_at", 0.0)),
            self.w.project_registry.display_name(project),
            str(getattr(session, "preview", "") or ""),
        )

    def sync_listing_tips(self, listing, sessions_by_key: dict[tuple, object]) -> None:
        """在不重建列表行控件的前提下，原地同步时间戳与摘要元数据。"""
        if listing is None:
            return
        touched = False
        for row in range(listing.count()):
            item = listing.item(row)
            sid = item.data(Qt.ItemDataRole.UserRole)
            stored = item.data(PROJECT_ROLE)
            project = Path(str(stored)) if stored else self.w.project
            session = sessions_by_key.get((project, sid))
            if session is None:
                continue
            tip = self._tip_payload(session, project)
            if item.data(TIP_ROLE) != tip:
                item.setData(TIP_ROLE, tip)
                touched = True
        if touched:
            listing.viewport().update()

    def item(self, session, project):
        title = self.title(session)
        item = QListWidgetItem(title)
        item.setData(Qt.ItemDataRole.UserRole, session.session_id)
        item.setData(PROJECT_ROLE, str(project))
        pinned = self.is_pinned(session.session_id, project)
        item.setData(PINNED_ROLE, pinned)
        runs = getattr(self.w, "session_runs", None)
        run = runs.find(project, session.session_id) if runs is not None else None
        item.setData(RUNNING_ROLE, bool(run is not None and run.running))
        # 悬停信息交给 `HoverCard`：固定显示在行的**右侧**。
        # 原来这里挂的是原生提示，它按光标摆放、空间不够还自己翻转，落在行的右下方
        # 把下面的会话记录整条盖住（用户给的图六）。而且它铺的是完整项目路径，很长。
        item.setData(TIP_ROLE, self._tip_payload(session, project))
        return item

    # ── 会话列表 ──────────────────────────────────────────────
    def bind_listing(self, listing) -> None:
        """把一个会话列表接到侧栏上：共享滚轮、悬停卡，以及"点哪亮哪"的选中。

        `w.sessions_box`、「最近」区和每个项目展开出来的子列表是同一个
        `SessionList` 类，但是不同实例；三处都要绑，否则展开项目之后悬停就没有
        卡片，点进来的那一行也不会通知别处让出高亮。
        """
        scroll = getattr(self.w, "navigation_scroll", None)
        if scroll is not None:
            scroll.forward_wheel_from(listing.viewport())
        listing.rowHovered.connect(self._show_session_card)
        listing.hoverCleared.connect(self._request_hide_session_card)
        # 滚动时行会挪位置，而卡片是"钉"在锚点上的——直接收起来，而不是跟着飘。
        # 用户的要求原话就是"不要随内容滚动或布局变化而移动"。
        listing.verticalScrollBar().valueChanged.connect(self._hide_session_card)
        # 选中只跟用户的点击走：点了这一行，别处列表里的旧高亮就收掉。
        listing.itemClicked.connect(
            lambda _item, source=listing: self._activate_listing(source))

    def _activate_listing(self, source) -> None:
        """记下用户点的是哪个列表，并把别处的旧高亮收掉。"""
        self._selection_owner = source
        self.clear_session_selections(keep=source)

    def session_listings(self):
        """侧栏里所有会话列表：遗留列表、「最近」区、每个展开空间的子列表。"""
        w = self.w
        return [w.sessions_box, getattr(w, "recent_box", None), *self.project_lists.values()]

    def refresh_stamps(self) -> None:
        """重画行尾的相对时间。

        时间文案由 delegate 在 paint 时算，所以只动视口、不动模型——选择和滚动都
        不受影响；分钟粒度上 20s 一次足够，代价只有一次可见行的重绘。
        """
        for listing in self.session_listings():
            if listing is not None:
                listing.viewport().update()

    def clear_session_selections(self, keep=None) -> None:
        """只留 `keep` 那一行的底色，其余会话列表的旧选中一并收掉。

        此前「最近」和空间树会互相点亮同一条会话——点上面下面跟着亮、点下面
        上面跟着亮，两处同时出现底色。现在选中只属于被点的那一行。
        """
        for listing in self.session_listings():
            if listing is None or listing is keep:
                continue
            with QSignalBlocker(listing):
                listing.clearSelection()
                listing.setCurrentRow(-1)

    @staticmethod
    def _session_row(listing, project, session_id):
        """列表里（空间, 会话）对应的那一行；没有就返回 None。"""
        if listing is None or not session_id:
            return None
        for row in range(listing.count()):
            item = listing.item(row)
            if item.data(Qt.ItemDataRole.UserRole) != session_id:
                continue
            stored = item.data(PROJECT_ROLE)
            if stored is None or Path(str(stored)) == Path(project):
                return item
        return None

    def _highlight_order(self):
        """没有点击记录时，先试哪个列表。

        `w.sessions_box` 不上屏（侧栏改成空间树 + 「最近」之后它只是数据源），
        把高亮点在那里等于没点——用户看到的还是"没选中"。所以按"界面上真能
        看见"的顺序来：最近区 → 当前空间的会话列表 → 其余。
        """
        w = self.w
        ordered = []
        for listing in (getattr(w, "recent_box", None), self.project_lists.get(w.project),
                        w.sessions_box, *self.project_lists.values()):
            if listing is not None and all(listing is not seen for seen in ordered):
                ordered.append(listing)
        visible = [listing for listing in ordered if listing.isVisible()]
        return visible + [listing for listing in ordered
                          if not any(listing is seen for seen in visible)]

    def mark_active_session(self) -> None:
        """把侧栏高亮对到「现在正在看的那条会话」上。

        高亮原来只来自点击，于是程序性打开之后一条亮的都没有：`/resume`、
        启动时恢复上次会话、切空间恢复会话、以及列表刷新把点击留下的选中连同
        被移动/重建的行一起丢掉——用户看不出自己正在看哪条（反馈原话：
        「我打开了会话，但是左面板却没有显示」）。

        仍然只亮一处：优先用户最后点过的那个列表（`_selection_owner`），
        那里没有这一行（例如被「只看前 5 条」截断）才依次往别处找。
        """
        w = self.w
        project = w.project
        session_id = getattr(w, "session_id", None)
        listings = [listing for listing in self.session_listings() if listing is not None]
        chosen = None
        if session_id:
            # 身份比较：项目树重建后 `_selection_owner` 可能指向已销毁的旧列表，
            # 拿它做 `==` 会碰到 C++ 对象已删除。
            owner = self._selection_owner
            keep_owner = owner if any(owner is listing for listing in listings) else None
            ordered = ([keep_owner] if keep_owner is not None else []) + [
                listing for listing in self._highlight_order() if listing is not keep_owner]
            for listing in ordered:
                item = self._session_row(listing, project, session_id)
                if item is not None:
                    chosen = (listing, item)
                    break
        for listing in listings:
            if chosen is not None and listing is chosen[0]:
                continue
            if listing.currentItem() is None and not listing.selectedItems():
                continue
            self._set_current_row(listing, None)
        if chosen is None:
            self._selection_owner = None
            return
        listing, item = chosen
        self._selection_owner = listing
        self._set_current_row(listing, item)

    @staticmethod
    def _set_current_row(listing, item) -> None:
        """改选中但不让它把列表滚走——刷新之后位置必须原样。"""
        bar = listing.verticalScrollBar()
        position = bar.value()
        with QSignalBlocker(listing):
            if item is None:
                listing.clearSelection()
                listing.setCurrentRow(-1)
            else:
                listing.setCurrentItem(item)
        bar.setValue(position)

    def _gutter_card_max_width(self, anchor: QRect) -> int | None:
        """Keep the session hover card inside the left reading gutter when room permits."""
        w = self.w
        main_stack = getattr(w, "main_stack", None)
        chat_panel = getattr(w, "chat_panel", None)
        if (main_stack is not None and chat_panel is not None
                and main_stack.currentWidget() is not chat_panel):
            return None
        conv_left = None
        transcript = getattr(w, "transcript", None)
        if getattr(w, "showing_chat", False) and transcript is not None and transcript.isVisible():
            viewport = transcript.viewport()
            if viewport is not None and viewport.width() > 0:
                conv_left = viewport.mapTo(w, QPoint(0, 0)).x()
        if conv_left is None:
            composer = getattr(w, "compose_group", None)
            if composer is not None and composer.isVisible() and composer.width() > 0:
                conv_left = composer.mapTo(w, QPoint(0, 0)).x()
        if conv_left is None:
            return None
        card_visual_left = anchor.right() + 1 + CARD_GAP
        avail_surface = conv_left - card_visual_left - CARD_GUTTER_GAP
        if avail_surface < CARD_MIN_GUTTER_SURFACE:
            return None
        return avail_surface + 2 * POPUP_MARGIN

    def _show_session_card(self, item, row_rect) -> None:
        payload = item.data(TIP_ROLE)
        if not payload:
            return
        title, updated_at, project = payload[:3]
        preview = payload[3] if len(payload) > 3 else ""
        max_width = self._gutter_card_max_width(row_rect)
        key = (item.data(Qt.ItemDataRole.UserRole), row_rect, max_width)
        if key == self._hover_key and self.hover_card.isVisible():
            return  # 鼠标在同一行里挪：锚点、可用宽度和内容都没变，不必每帧重排一次卡片
        self._hover_key = key
        self._hover_target = (item.data(PROJECT_ROLE), item.data(Qt.ItemDataRole.UserRole),
                              title)
        self._hover_hide_timer.stop()
        self.hover_card.show_for(title, time_ago(updated_at) if updated_at else "",
                                 project, row_rect, preview, max_width=max_width)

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

    def forget_session(self, session_id, project) -> None:
        """会话被删除：顺手抹掉它的置顶开关，别让同名 ID 继承旧状态。"""
        self.w._settings.remove(self.pin_key(session_id, project))
        QTimer.singleShot(0, self.w._settings.sync)

    def toggle_pin(self, session_id, project) -> None:
        """切换置顶并立刻重排列表——顺序真的变了才算生效。

        此前置顶状态只写进 QSettings、没有任何地方读它，点了界面上一点变化都没有
        （见 docs/ui-component-audit.md 缺陷 3）。
        """
        pinned = not self.is_pinned(session_id, project)
        self.w._settings.setValue(self.pin_key(session_id, project), pinned)
        self.w._refresh_sessions()
        self.w._set_status("已置顶，列表已移到最前" if pinned else "已取消置顶", timeout_ms=2400)
        QTimer.singleShot(0, self.w._settings.sync)

    def matches_query(self, session, project, query: str | None = None) -> bool:
        q = (self.search_query if query is None else str(query or "")).strip().casefold()
        if not q:
            return True
        if q in self.title(session).casefold():
            return True
        preview = str(getattr(session, "preview", "") or "")
        if preview and q in preview.casefold():
            return True
        name = self.w.project_registry.display_name(project)
        return q in name.casefold()

    def filter_entries(self, entries) -> list:
        if not self.search_query:
            return list(entries)
        return [(s, p) for s, p in entries if self.matches_query(s, p, self.search_query)]

    def set_search_query(self, text: str) -> None:
        query = (text or "").strip().casefold()
        if query == self.search_query:
            return
        self.search_query = query
        self.entries = self.filter_entries(self._all_entries)
        self._project_snapshot = None
        recent = getattr(self.w, "recent_box", None)
        if recent is not None:
            recent.recent_signature = None
        self._hide_session_card()
        self.refresh_projects()
        view = getattr(self.w, "conversation_view", None)
        if view is not None and hasattr(view, "_render_recent_section"):
            view._render_recent_section(self.entries)
        self.mark_active_session()

    def open_first_search_match(self) -> None:
        if not self.entries:
            return
        session, project = self.entries[0]
        self.w.conversation_view._request_session_open(
            project, session.session_id, title=self.title(session), from_sidebar=True,
        )

    def _is_project_expanded(self, project, has_sessions: bool = True) -> bool:
        if self.search_query and has_sessions:
            return True
        return project in self.expanded

    def _is_project_show_all(self, project) -> bool:
        return bool(self.search_query) or project in self.show_all

    def refresh(self, entries):
        self._all_entries = list(entries)
        self.entries = self.filter_entries(self._all_entries)
        self._hide_session_card()   # 条目会被原地改写，卡片上的内容可能已经过期
        self.refresh_projects()

    def refresh_projects(self):
        w = self.w
        # 只记账、不动展开态：切空间（含从「最近」区点别的空间的会话）不该顺手
        # 展开目标空间。展开只认两个来源——项目行的手势与显式切空间的动作
        # （`select_project` / `new_chat_in_project` / `new_chat`）。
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
                return
            self._project_refresh_timer.stop()
            tree = w.project_tree_scroll
            bar = w.navigation_scroll.verticalScrollBar()
            position = bar.value()
            updates_enabled = tree.updatesEnabled()
            if updates_enabled:
                tree.setUpdatesEnabled(False)
            try:
                if not self._update_projects_in_place(grouped, snapshot):
                    self._rebuild_projects(grouped)
                self._project_snapshot = snapshot
                self.fit_projects()
                bar.setValue(min(position, bar.maximum()))
            finally:
                if updates_enabled:
                    tree.setUpdatesEnabled(True)
        else:
            for project, listing in self.project_lists.items():
                sessions_by_key = {(project, s.session_id): s for s in grouped.get(project, ())}
                self.sync_listing_tips(listing, sessions_by_key)
        # 标题记的是**空间（项目）数量**，不是会话数（会话数在每行末尾）。默认
        # 工作区是内置空间，不计入——它只是会话的兜底去处。折叠箭头由
        # SectionHeading 自己画，不进文本；计数在这里即时刷新。计数从注册表
        # 取而不是数可见行：空间树折叠后（查看更多），藏起来的行不在
        # `project_buttons` 里，但总数照旧要报。
        spaces = len([project for project in w.project_registry.ordered_projects()
                      if project != w.project_registry.general_project])
        w.projects_heading.setText(f"空间 ({spaces})" if spaces else "空间")
        w.project_label = w.project_buttons.get(w.selected_project)
        if w.project_registry.persist(sync=False):
            QTimer.singleShot(0, w._settings.sync)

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
        query = self.search_query
        projects = w.project_registry.ordered_projects()
        if query:
            projects = [
                p for p in projects
                if grouped.get(p) or query in w.project_registry.display_name(p).casefold()
            ]
        general = w.project_registry.general_project
        if general is not None:
            include_general = (
                bool(grouped.get(general)) or query in "默认工作区".casefold()
                if query else bool(grouped.get(general) or w.project == general)
            )
            if include_general:
                projects.insert(0, general)
        for project in projects:
            sessions = grouped[project]
            sessions.sort(key=lambda s: (not self.is_pinned(s.session_id, project), -s.updated_at))
            show_all = self._is_project_show_all(project)
            visible = sessions if show_all else sessions[:5]
            title = '默认工作区' if project == general else w.project_registry.display_name(project)
            snapshot.append(_ProjectState(
                project, title, self._is_project_expanded(project, bool(sessions)), show_all, len(sessions),
                tuple((s.session_id, self.title(s), self.is_pinned(s.session_id, project))
                      for s in visible)))
        return (theme.current(), query), tuple(snapshot)

    def _can_update_projects_in_place(self, prev_snapshot, new_snapshot) -> bool:
        if prev_snapshot is None or prev_snapshot[0] != new_snapshot[0]:
            return False
        prev_states, new_states = prev_snapshot[1], new_snapshot[1]
        if len(prev_states) != len(new_states):
            return False
        w = self.w
        ordered = w.project_registry.ordered_projects()
        if (
            not self.spaces_show_all
            and len(ordered) > self.SPACES_VISIBLE
            and w.project in ordered
            and w.project not in w.project_buttons
        ):
            return False
        for old_st, new_st in zip(prev_states, new_states):
            if (
                old_st.path != new_st.path
                or old_st.title != new_st.title
                or old_st.expanded != new_st.expanded
                or old_st.show_all != new_st.show_all
                or (old_st.count > 0) != (new_st.count > 0)
                or (old_st.count > 5) != (new_st.count > 5)
            ):
                return False
            if new_st.path not in w.project_buttons:
                if old_st != new_st:
                    return False
                continue
            if new_st.count > 0 and (
                new_st.path not in self.project_groups or new_st.path not in self.project_lists
            ):
                return False
        return True

    def _update_projects_in_place(self, grouped, snapshot) -> bool:
        if not self._can_update_projects_in_place(self._project_snapshot, snapshot):
            return False
        w = self.w
        general = w.project_registry.general_project
        self._visible_sessions = sum(len(sessions) for sessions in grouped.values())
        for old_st, new_st in zip(self._project_snapshot[1], snapshot[1]):
            project = new_st.path
            if old_st == new_st:
                if new_st.count > 0 and project in self.project_lists:
                    listing = self.project_lists[project]
                    sessions_by_key = {(project, s.session_id): s for s in grouped.get(project, ())}
                    self.sync_listing_tips(listing, sessions_by_key)
                continue
            row = w.project_buttons[project]
            row.count = new_st.count
            new_session = project != general
            row.setAccessibleName(
                f"{new_st.title}，{new_st.count} 条会话" if not new_session
                else f"{new_st.title}，{new_st.count} 条会话，行尾可新建会话或打开空间菜单"
            )
            if new_st.count > 0:
                sessions = grouped[project]
                visible = sessions if self._is_project_show_all(project) else sessions[:5]
                listing = self.project_lists[project]
                group = self.project_groups[project]
                runs = getattr(w, "session_runs", None)
                visible_ids = [session.session_id for session in visible]
                existing_ids = [listing.item(i).data(Qt.ItemDataRole.UserRole) for i in range(listing.count())]
                if existing_ids == visible_ids:
                    for row_idx, session in enumerate(visible):
                        item = listing.item(row_idx)
                        item.setText(self.title(session))
                        item.setData(PINNED_ROLE, self.is_pinned(session.session_id, project))
                        run = runs.find(project, session.session_id) if runs is not None else None
                        item.setData(RUNNING_ROLE, bool(run is not None and run.running))
                        item.setData(TIP_ROLE, self._tip_payload(session, project))
                    listing.viewport().update()
                else:
                    selected_item = listing.currentItem() if listing.selectedItems() else None
                    selected_id = (
                        selected_item.data(Qt.ItemDataRole.UserRole)
                        if selected_item is not None else None
                    )
                    with QSignalBlocker(listing):
                        listing.clear()
                        for session in visible:
                            item = self.item(session, project)
                            listing.addItem(item)
                            if selected_id and session.session_id == selected_id:
                                listing.setCurrentItem(item)
                target_h = len(visible) * typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2
                if listing.height() != target_h:
                    listing.setFixedHeight(target_h)
                group.session_signature = self._session_signature(project, sessions)
                group.session_body.reveal.set_expanded(True, listing.height())
                group.reveal.set_expanded(
                    self._is_project_expanded(project, True), group.layout().sizeHint().height(),
                )
        self._sync_project_tree_height(immediate=True)
        return True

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
        # The built-in workspace always precedes user projects.
        query = self.search_query
        general = w.project_registry.general_project
        if general is not None:
            include_general = (
                bool(grouped.get(general)) or query in "默认工作区".casefold()
                if query else bool(grouped.get(general) or w.project == general)
            )
            if include_general:
                self._project_row(general, grouped.get(general, []), title="默认工作区", symbol="project")
        # 空间树折叠：默认工作区不计入限额、始终可见；用户空间超过
        # SPACES_VISIBLE 个时只列前 5 个，余下的收进「查看更多 (N)」，
        # 点开看全部、再点「收起」折回（参考界面同款）。标题上的计数
        # 始终是空间总数，不随折叠变。
        projects = w.project_registry.ordered_projects()
        if query:
            projects = [
                p for p in projects
                if grouped.get(p) or query in w.project_registry.display_name(p).casefold()
            ]
        overflow = 0 if query else (len(projects) - self.SPACES_VISIBLE)
        if overflow > 0 and not self.spaces_show_all:
            active_user_project = w.project in projects
            projects = projects[:self.SPACES_VISIBLE]
            if active_user_project and w.project not in projects:
                # 当前空间被折掉的话，正在看的上下文（高亮、会话子列表）就
                # 消失了：把它顶进可见列表的最后一格，隐掉排第五的那个。
                # 默认工作区已单列在上方，不应再插进普通空间列表。
                projects[-1] = w.project
        for project in projects:
            self._project_row(project, grouped[project])
        if overflow > 0:
            from codepulse.desktop.shell.desktop_aether import SidebarMoreButton
            more = SidebarMoreButton("收起" if self.spaces_show_all else f"查看更多 ({overflow})")
            more.clicked.connect(lambda _=False: self.toggle_spaces_show_all())
            more.setObjectName('spacesMoreRow')
            w.project_tree_layout.addWidget(more)
        w.project_tree_layout.addStretch(1)
        # 刚建出来的控件带 WA_WState_Hidden：不 show() 的话布局把它们当空项跳过，
        # 树的高度会算成 0，滚动区永远不出滚动条。老版本也是靠这一手。
        for index in range(w.project_tree_layout.count()):
            widget = w.project_tree_layout.itemAt(index).widget()
            if widget is not None:
                if not hasattr(widget, 'reveal') or widget.reveal.expanded:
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

    def _project_row(self, project, sessions, *, title=None, symbol="folder"):
        """项目行 +（展开时）它下面的会话子列表。"""
        from codepulse.desktop.shell.desktop_aether import ProjectRow
        w = self.w
        general = w.project_registry.general_project
        # 默认工作区不给行尾「+」：它本身就是新会话的兜底去处，再放一枚等于把
        # 「新任务」重复一遍（用户指出这一枚多余）。用户空间保留——那是"切到
        # 那个空间开一张空白页"的唯一行内入口。
        is_expanded = self._is_project_expanded(project, bool(sessions))
        row = ProjectRow(title or w.project_registry.display_name(project), len(sessions),
                         expanded=is_expanded, symbol=symbol,
                         new_session=project != general)
        row.project = project
        row.clicked.connect(lambda _=False, p=project: self.select_project(p, toggle=True))
        row.newSessionRequested.connect(lambda p=project: self.new_chat_in_project(p))
        if project in w.project_registry.paths:
            row.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            row.customContextMenuRequested.connect(
                lambda pos, p=project, source=row: self.project_actions.show(p, source.mapToGlobal(pos)))
            # 行尾「⋯」和右键是同一份菜单（参考图把入口摆到了行内）。
            row.setProperty("menuAction", True)
            row.menuRequested.connect(
                lambda point, p=project, source=row: self.project_actions.show(
                    p, source.mapToGlobal(point.toPoint())))
        w.project_tree_layout.addWidget(row)
        w.project_buttons[project] = row
        if sessions:
            # Prepare the small preview during metadata refresh, before a click
            # starts the animation. Closed spaces retain their five cached rows.
            group = self._session_group(project, sessions)
            group.reveal.set_expanded(is_expanded, group.layout().sizeHint().height())
            w.project_tree_layout.addWidget(group)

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
        self.bind_listing(children)
        children.itemClicked.connect(w._queue_selected_session)
        children.menuRequested.connect(
            lambda pos, source=children: w.conversation_view._show_session_menu(pos, source=source))
        show_all = self._is_project_show_all(project)
        visible = sessions if show_all else sessions[:5]
        for session in visible:
            children.addItem(self.item(session, project))
        children.setFixedHeight(len(visible) * typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2)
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
        if len(sessions) > 5 and not self.search_query:
            from codepulse.desktop.shell.desktop_aether import ProjectRow, SidebarMoreButton
            # 与上面缩进的会话标题左缘（ProjectRow.TEXT_LEFT = 36）对齐，而不是贴在
            # 空间图标左外侧的 8px；同时沿用 SidebarMoreButton，保持字栈与灰阶渲染一致。
            more = SidebarMoreButton(
                "收起" if project in self.show_all else "展开全部",
                left=ProjectRow.TEXT_LEFT,
            )
            more.clicked.connect(lambda _=False, p=project: self.toggle_all(p))
            layout.addWidget(more)
            container.more_button = more
        self.project_lists[project] = children
        self.project_groups[project] = container
        container.session_signature = self._session_signature(project, sessions)
        from codepulse.desktop.shell.desktop_navigation_animation import HeightDisclosure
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
        group.reveal.set_expanded(
            self._is_project_expanded(project, True), group.layout().sizeHint().height(),
        )

    def _finish_session_reveal(self, project, group):
        if self.project_groups.get(project) is group and not self._is_project_show_all(project):
            children = self.project_lists[project]
            while children.count() > 5:
                children.takeItem(children.count() - 1)
            children.setFixedHeight(children.count() * typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2)
            self._fit_session_group(project, group)

    def _session_signature(self, project, sessions):
        visible = sessions if project in self.show_all else sessions[:5]
        return (project in self.show_all, len(sessions),
                tuple((s.session_id, self.title(s), self.is_pinned(s.session_id, project)) for s in visible))

    def save_expanded(self):
        """把空间树展开态写进设置；closeEvent 也会调，兜住程序性展开/收起。"""
        settings = getattr(self.w, "_settings", None)
        if settings is None:
            return
        settings.setValue("navigation/expandedProjects",
                          [str(path) for path in self.expanded])

    def _toggle_project(self, project):
        """Expand only this group; keep other rows, selections and widgets alive."""
        w = self.w
        self._hide_session_card()
        self.expanded.symmetric_difference_update({project})
        self.save_expanded()
        expanded = project in self.expanded
        if expanded:
            self.collapsed_projects.discard(project)
        else:
            self.collapsed_projects.add(project)
        row = w.project_buttons[project]
        row.setProperty('expanded', expanded)
        row.update()
        # Metadata refresh already prepares the conversation rows, including
        # closed spaces. A disclosure click only changes their visibility: do
        # not sort every session or resolve project paths before its first frame.
        group = self.project_groups.get(project)
        if group is not None:
            group.reveal.set_expanded(expanded, group.layout().sizeHint().height(), animate=True)
        if self._project_snapshot is not None:
            # Preserve the last rendered metadata, so an update queued during
            # the animation still invalidates it when the animation finishes.
            appearance, projects = self._project_snapshot
            self._project_snapshot = appearance, tuple(
                state._replace(expanded=expanded) if state.path == project else state
                for state in projects)
        bar = w.navigation_scroll.verticalScrollBar()
        position = bar.value()
        self._sync_project_tree_height()
        bar.setValue(min(position, bar.maximum()))

    def _sync_project_tree_height(self, *, immediate=False):
        w = self.w
        content = w.project_tree_scroll.widget()
        height = w.project_tree_layout.sizeHint().height()
        if content.minimumHeight() != height:
            content.setMinimumHeight(height)
        if immediate:
            w.project_tree_layout.activate()
        clip = getattr(w, "spaces_clip", None)
        if clip is not None:
            clip.set_extent(height)
        self.fit_projects()

    def fit_projects(self, *, animate=False):
        w = self.w
        has_projects = bool(w.project_buttons)
        clip = getattr(w, "spaces_clip", None)
        extent = (clip.extent if clip is not None
                  else w.project_tree_scroll.widget().minimumHeight())
        # 尊重「空间」标题的折叠态：收起时布局重排不得把树重新亮出来。
        w.spaces_reveal.set_expanded(has_projects and (bool(self.search_query) or w.projects_heading.isChecked()),
                                     extent, animate=animate)
        self.empty.setVisible(not has_projects)
        self.empty.setText(
            "未找到匹配的空间或会话" if self.search_query else "还没有空间\n点右上角 ＋ 添加一个目录。"
        )

    def select_project(self, project, *, toggle=False):
        """Sidebar rows only disclose groups; explicit project actions may switch."""
        w = self.w
        if toggle:
            self._toggle_project(project)
            return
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
        self.sync_listing_tips(children, {(project, s.session_id): s for s in sessions})
        if project in self.show_all:
            for session in sessions[children.count():]:
                children.addItem(self.item(session, project))
            children.setFixedHeight(len(sessions) * typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2)
        count = len(sessions) if project in self.show_all else min(5, len(sessions))
        if group.more_button is not None:
            group.more_button.setText('收起' if project in self.show_all else '展开全部')
        group.session_signature = self._session_signature(project, sessions)
        group.session_body.reveal.set_expanded(
            True, count * typography.ui_px(ConversationDelegate.COMPACT_ROW_HEIGHT) + 2, animate=True)
        if group.session_body.reveal.animation.state() != group.session_body.reveal.animation.State.Running:
            self._finish_session_reveal(project, group)

    def toggle_recent_show_all(self):
        """最近区「查看更多 / 收起」：截断显示与全量之间切换，状态记进设置。"""
        self._hide_session_card()
        self.recent_show_all = not self.recent_show_all
        settings = getattr(self.w, "_settings", None)
        if settings is not None:
            settings.setValue("navigation/recentShowAll", self.recent_show_all)
        # 签名里含展开态，置空强制下一轮刷新重建行。
        self.w.recent_box.recent_signature = None
        self.w.conversation_view._refresh_sessions()

    def toggle_spaces_show_all(self):
        """空间树「查看更多 / 收起」：截断显示与全量之间切换，状态记进设置。"""
        self._hide_session_card()
        self.spaces_show_all = not self.spaces_show_all
        settings = getattr(self.w, "_settings", None)
        if settings is not None:
            settings.setValue("navigation/spacesShowAll", self.spaces_show_all)
        self._project_snapshot = None
        self.refresh_projects()

    def sync_recent_more_row(self):
        """「查看更多」行的可见性与文案：跟着会话数、展开态与标题折叠态走。

        由会话刷新与「最近」标题的折叠开关共同调用；行本身在 build_navigation
        里建，本函数是它唯一的驱动方。折叠判断用标题的**勾选态**而不是
        `isVisible()`——启动路径上首次会话刷新发生在窗口上屏之前，那时
        什么都是不可见的，拿它判断会把行错误地藏到下次刷新为止。
        """
        w = self.w
        more = getattr(w, "recent_more", None)
        if more is None:
            return
        overflow = 0 if self.search_query else (len(self.entries) - self.RECENT_VISIBLE)
        visible = bool(w.recent_heading.isChecked() and overflow > 0)
        more.setVisible(visible)
        if overflow > 0:
            more.setText("收起" if self.recent_show_all else f"查看更多 ({overflow})")

    def sync_recent_empty(self):
        """「最近」空态提示：无会话且标题处于展开态时显示。"""
        empty = getattr(self.w, "recent_empty", None)
        if empty is None:
            return
        empty.setText("未找到匹配的会话" if self.search_query else "还没有最近会话")
        empty.setVisible(not self.entries and (bool(self.search_query) or self.w.recent_heading.isChecked()))

    def new_chat_in_project(self, project):
        """空间行尾的「+」：切到这个空间，停在一条空白会话上。

        与 ``select_project`` 的差别只有一处：后者会把这个空间上次的会话恢复
        回来，而「+」要的是没有对话的那一页。切空间本身仍走 ``_set_project``，
        模型配置、技能、文件面板都跟着换过去。
        """
        w = self.w
        self._hide_session_card()
        if project != w.project:
            if project == w._general_project:
                w.clear_project_selection(restore_view=False)
            else:
                w._set_project(project, opened=True, restore_view=False)
            if w.project != project:
                return
        # 空间刚恢复出来的会话（大档案还在后台分片加载）要先放弃，
        # 否则空白页会被晚一步的还原顶掉。
        w.conversation_view.cancel_pending_navigation()
        self.new_chat()
        self.refresh_projects()

    def new_chat(self):
        w = self.w
        if w.project != w._general_project and not w.project.is_dir():
            w.clear_project_selection(restore_view=False)
            if w.project != w._general_project:
                return
        # 空白页没有"当前会话"可指了，先把各列表里上一次点击的高亮收掉。
        self.clear_session_selections()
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
            w._cancel_message_edit()
            view.cancel_pending_navigation()
            self.mark_active_session()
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
        w._set_chat_title("新任务")
        w._remember_project_view()
        w._refresh_sessions()
        w._layout_stage()
        w.input.setFocus()

    def select_project_menu(self):
        w = self.w
        reconcile = getattr(w, "_reconcile_projects", None)
        if callable(reconcile) and reconcile():
            QTimer.singleShot(0, w, w._refresh_sessions)
        actions = [(w.project_registry.display_name(p), lambda _=False, p=p: w._set_project(p, opened=True))
                   for p in w.project_registry.ordered_projects()]
        if w.selected_project is not None:
            actions.extend([(None, None), ("取消空间选择", w.clear_project_selection)])
        actions.append((None, None))
        actions.append(("＋ 添加空间", w.change_project))
        # 顶栏项目面包屑已删除：键盘入口改为锚在侧栏「空间」标题的 ＋ 上。
        w._topbar_menu(self.add_project, actions)
