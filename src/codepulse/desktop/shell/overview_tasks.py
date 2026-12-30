"""Quick actions, subagents and background task rows."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QSizePolicy, QWidget

from codepulse.desktop.shell.desktop_background_tasks import (
    CancelTaskDialog, short_title, status_text, _TaskStatusDot,
)
from codepulse.desktop.shell.desktop_overview_state import SubagentItem
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.glass.controls import flat_button
from codepulse.glass.surface import centered_label

from codepulse.desktop.shell.overview_primitives import (
    _MiniContextRing, _ov_font, _OVERVIEW_FONT_CSS, _PillBadge, _svg_icon, _svg_pixmap,
)


class _QuickActionRow(QWidget):
    """顶部快捷工作区行（审查 / 文件 / 终端 / 扩展）。"""

    def __init__(self, icon_name: str, title: str, on_click, *, show_chevron: bool = False, parent=None):
        super().__init__(parent)
        self._icon_name = icon_name
        self._on_click = on_click
        self._show_chevron = show_chevron
        self._hovered = False
        self.setObjectName("overviewQuickRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 30)
        theme.style_widget(
            self,
            "QWidget#overviewQuickRow { background:transparent; border-radius:15px; }"
            "QWidget#overviewQuickRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 10, 0)
        layout.setSpacing(10)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(ui_px(16), ui_px(16))
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_label = centered_label(title, "overviewQuickTitle")
        self.title_label.setFont(_ov_font(13, weight=400))
        theme.style_widget(
            self.title_label,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.title_label, 0)

        self.added_label = centered_label("", "overviewDiffAdded")
        self.added_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.added_label,
            f"color:@positive; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        self.added_label.hide()
        layout.addWidget(self.added_label, 0)

        self.removed_label = centered_label("", "overviewDiffRemoved")
        self.removed_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.removed_label,
            f"color:@danger_ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        self.removed_label.hide()
        layout.addWidget(self.removed_label, 0)

        layout.addStretch(1)

        self.meta_label = centered_label("", "overviewQuickMeta")
        self.meta_label.setFont(_ov_font(12, weight=400))
        theme.style_widget(
            self.meta_label,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent;",
        )
        self.meta_label.hide()
        layout.addWidget(self.meta_label, 0)

        self.chevron = QLabel(self)
        self.chevron.setFixedSize(ui_px(13), ui_px(13))
        self.chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chevron.setVisible(show_chevron)
        layout.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(
            self.icon_label, self.title_label, self.added_label,
            self.removed_label, self.meta_label, self.chevron,
        )
        self.sync_theme()

    def set_diff_stats(self, added: int, removed: int, *, visible: bool) -> None:
        if visible and (added > 0 or removed > 0):
            self.added_label.setText(f"+{added}")
            self.removed_label.setText(f"-{removed}")
            self.added_label.setVisible(added > 0)
            self.removed_label.setVisible(removed > 0)
        else:
            self.added_label.hide()
            self.removed_label.hide()

    def set_meta(self, text: str) -> None:
        self.meta_label.setText(text)
        self.meta_label.setVisible(bool(text))

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        sz = ui_px(16)
        icon_col = theme.token("ink" if self._hovered else "ink_soft")
        self.icon_label.setPixmap(_svg_pixmap(self._icon_name, icon_col, dpr, sz, stroke=1.2))
        if self._show_chevron:
            chev_col = theme.token("ink_soft" if self._hovered else "muted")
            self.chevron.setPixmap(_svg_pixmap("chevron_right", chev_col, dpr, ui_px(12), stroke=1.35))

    def enterEvent(self, event):
        super().enterEvent(event)
        if not self._hovered:
            self._hovered = True
            self.sync_theme()

    def mouseMoveEvent(self, event):
        if not self._hovered and self.rect().contains(event.position().toPoint()):
            self._hovered = True
            self.sync_theme()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self._hovered:
            self._hovered = False
            self.sync_theme()

    def hideEvent(self, event):
        if self._hovered:
            self._hovered = False
            self.sync_theme()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self._hovered:
                self._hovered = True
                self.sync_theme()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            if self._hovered:
                self._hovered = False
                self.sync_theme()
        return super().event(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ParentChange):
            self.sync_theme()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_click()
            event.accept()
            return
        super().mousePressEvent(event)


class _SubagentRow(QWidget):
    """子智能体单行：图标 + 标题 + 上下文占比环 + 百分比 + 模型徽标 + 悬停停止。"""

    def __init__(self, item: SubagentItem, on_open, on_stop, parent=None):
        super().__init__(parent)
        self.task_id = item.id
        self._on_open = on_open
        self._on_stop = on_stop
        self._title_raw = item.title
        self._cancellable = item.cancellable
        self.setObjectName("overviewSubagentRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QWidget#overviewSubagentRow { background:transparent; border-radius:14px; }"
            "QWidget#overviewSubagentRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(7)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(ui_px(14), ui_px(14))
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_label = centered_label("", "overviewSubagentTitle")
        self.title_label.setFont(_ov_font(13, weight=400))
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.title_label,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.title_label, 1)

        self.ring = _MiniContextRing(self)
        layout.addWidget(self.ring, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pct_label = centered_label("", "overviewSubagentPct")
        self.pct_label.setFont(_ov_font(11, weight=400))
        theme.style_widget(
            self.pct_label,
            f"color:@accent; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.pct_label, 0)

        self.model_badge = _PillBadge("", variant="model", height=18, weight=400, parent=self)
        layout.addWidget(self.model_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.stop_button = flat_button("", self._confirm_stop, "overviewSubagentStop", size=22, radius=11)
        self.stop_button.setToolTip("停止")
        stop_policy = self.stop_button.sizePolicy()
        stop_policy.setRetainSizeWhenHidden(True)
        self.stop_button.setSizePolicy(stop_policy)
        self.stop_button.hide()
        layout.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.icon_label, self.title_label, self.ring, self.pct_label, self.model_badge)

        self.update_item(item)
        self.sync_theme()

    def update_item(self, item: SubagentItem) -> None:
        self._title_raw = item.title
        self._cancellable = item.cancellable
        self.ring.set_progress(item.context_pct, running=item.running)
        if item.context_pct is not None:
            pct_text = f"{item.context_pct:.1f}%" if item.context_pct < 10.0 or item.context_pct % 1 else f"{int(round(item.context_pct))}%"
            self.pct_label.setText(pct_text)
            self.pct_label.setVisible(True)
            self.ring.setVisible(True)
        else:
            self.pct_label.hide()
            self.ring.hide()

        if item.model_label:
            self.model_badge.setText(item.model_label)
            self.model_badge.setToolTip(item.model_full or item.model_label)
            self.model_badge.setVisible(True)
        else:
            self.model_badge.hide()

        status_cn = {
            "running": "运行中",
            "queued": "排队中",
            "completed": "已完成",
            "failed": "失败",
            "cancelled": "已取消",
            "interrupted": "已中断",
        }.get(item.status, item.status)
        tip = f"{item.title}\n状态：{status_cn}"
        if item.last_activity:
            tip += f" · {item.last_activity}"
        if item.model_full:
            tip += f"\n模型：{item.model_full}"
        self.setToolTip(tip)
        self.stop_button.setVisible(self._cancellable and self.underMouse())
        self._sync_elide()
        self._sync_icon(item.status)

    def _sync_icon(self, status: str = "running") -> None:
        dpr = self.devicePixelRatioF()
        if status == "completed":
            self.icon_label.setPixmap(_svg_pixmap("check_circle", theme.token("muted"), dpr, 14, stroke=1.35))
        elif status == "failed":
            self.icon_label.setPixmap(_svg_pixmap("alert_circle", theme.token("danger_ink"), dpr, 14, stroke=1.35))
        else:
            token = "accent" if status == "running" else "muted"
            self.icon_label.setPixmap(_svg_pixmap("subagent", theme.token(token), dpr, 14, stroke=1.35))

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        self.stop_button.setIcon(_svg_icon("close", theme.token("muted"), dpr, 12))
        self.stop_button.setIconSize(QSize(12, 12))
        self.ring.update()
        self.model_badge.update()

    def _sync_elide(self) -> None:
        w = self.title_label.width() or ui_px(130)
        fm = QFontMetrics(self.title_label.font())
        self.title_label.setText(fm.elidedText(self._title_raw, Qt.TextElideMode.ElideRight, max(48, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.stop_button.setVisible(self._cancellable)

    def mouseMoveEvent(self, event):
        if self._cancellable and not self.stop_button.isVisible() and self.rect().contains(event.position().toPoint()):
            self.stop_button.setVisible(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.stop_button.hide()

    def hideEvent(self, event):
        self.stop_button.hide()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if self._cancellable and not self.stop_button.isVisible():
                self.stop_button.setVisible(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self.stop_button.hide()
        return super().event(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_open(self.task_id)
            event.accept()
            return
        super().mousePressEvent(event)

    def _confirm_stop(self) -> None:
        if not self._cancellable:
            return
        self._on_stop(self.task_id, self._title_raw)


class _OverviewBgTaskRow(QWidget):
    """概览内嵌的后台 Shell 进程行（复用 BackgroundTaskBoard 与 CancelTaskDialog）。"""

    def __init__(self, view, board, parent=None):
        super().__init__(parent)
        self.terminal_id = view.terminal_id
        self.board = board
        self._running = bool(view.running)
        self._title_raw = short_title(view)
        self.setObjectName("overviewBgRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QWidget#overviewBgRow { background:transparent; border-radius:14px; }"
            "QWidget#overviewBgRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(8)

        self.dot = _TaskStatusDot(self)
        layout.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.name = centered_label("", "overviewBgName")
        self.name.setFont(_ov_font(13, weight=400))
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.name,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.name, 1)

        self.status = centered_label("", "overviewBgStatus")
        self.status.setFont(_ov_font(11, weight=400))
        theme.style_widget(
            self.status,
            f"color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:11px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.status, 0)

        self.cancel_button = flat_button("", self._confirm_cancel, "overviewBgCancel", size=22, radius=11)
        self.cancel_button.setToolTip("取消")
        cancel_policy = self.cancel_button.sizePolicy()
        cancel_policy.setRetainSizeWhenHidden(True)
        self.cancel_button.setSizePolicy(cancel_policy)
        self.cancel_button.hide()
        layout.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.dot, self.name, self.status)

        self.update_view(view)
        self.sync_theme()

    def update_view(self, view) -> None:
        self._running = bool(view.running)
        self._title_raw = short_title(view)
        self.dot.set_status(view.status)
        self.status.setText(status_text(view).replace(" · ", " "))
        self.cancel_button.setVisible(self._running and self.board.cancel_supported and self.underMouse())
        self._sync_elide()

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        self.cancel_button.setIcon(_svg_icon("close", theme.token("muted"), dpr, 12))
        self.cancel_button.setIconSize(QSize(12, 12))
        self.dot.update()

    def _sync_elide(self) -> None:
        w = self.name.width() or ui_px(150)
        fm = QFontMetrics(self.name.font())
        self.name.setText(fm.elidedText(self._title_raw, Qt.TextElideMode.ElideRight, max(48, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.cancel_button.setVisible(self._running and self.board.cancel_supported)

    def mouseMoveEvent(self, event):
        want = self._running and self.board.cancel_supported
        if want and not self.cancel_button.isVisible() and self.rect().contains(event.position().toPoint()):
            self.cancel_button.setVisible(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.cancel_button.hide()

    def hideEvent(self, event):
        self.cancel_button.hide()
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if self._running and self.board.cancel_supported and not self.cancel_button.isVisible():
                self.cancel_button.setVisible(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self.cancel_button.hide()
        return super().event(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.board.open_detail(self.terminal_id)
            event.accept()
            return
        super().mousePressEvent(event)

    def _confirm_cancel(self) -> None:
        view = self.board.view_of(self.terminal_id)
        if view is None or not view.running:
            return
        dialog = CancelTaskDialog(self.board.window, short_title(view))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.board.cancel(self.terminal_id)
