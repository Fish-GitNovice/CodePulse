"""Artifact, plan and tool rows for the overview."""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QWidget

from codepulse.desktop.shell.desktop_overview_state import (
    ArtifactItem, classify_tool_call, format_tool_duration, PlanStepItem, tool_category_label,
    ToolCallItem,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.glass.surface import centered_label

from codepulse.desktop.shell.overview_primitives import _ov_font, _OVERVIEW_FONT_CSS, _PLAN_ICON_OPTICAL_DY
from codepulse.desktop.shell.overview_progress import _StepIndicator, _TimelineRailDot


class _ArtifactItemRow(QWidget):
    """概览内嵌的会话产物行：按格式显示彩色文件图标 + 文件名，左键工作台预览，右键打开目录/复制路径。"""

    def __init__(self, item: ArtifactItem, on_open, parent=None):
        super().__init__(parent)
        self.artifact_path = item.path
        self._on_open = on_open
        self._name_raw = item.name
        self._menu = None
        self.setObjectName("overviewArtifactRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QWidget#overviewArtifactRow { background:transparent; border-radius:14px; }"
            "QWidget#overviewArtifactRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 10, 0)
        layout.setSpacing(10)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(ui_px(16), ui_px(16))
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.name_label = centered_label("", "overviewArtifactName")
        self.name_label.setFont(_ov_font(13, weight=400))
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.name_label,
            f"color:@ink; font-family:{_OVERVIEW_FONT_CSS}; font-size:13px; font-weight:400; background:transparent;",
        )
        layout.addWidget(self.name_label, 1)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.icon_label, self.name_label)

        self.update_item(item)
        self.sync_theme()

    def update_item(self, item: ArtifactItem) -> None:
        path_changed = item.path != self.artifact_path
        self.artifact_path = item.path
        self._name_raw = item.name
        self.setToolTip(item.rel_path or item.path)
        self._sync_elide()
        if path_changed:
            self.sync_theme()

    def sync_theme(self) -> None:
        dpr = self.devicePixelRatioF()
        from codepulse.desktop.workspace.desktop_artifacts import artifact_icon
        from codepulse.desktop.workspace.desktop_workspace_panes import icon_pixmap
        kind = artifact_icon(self.artifact_path)
        self.icon_label.setPixmap(icon_pixmap(kind, theme.token("muted"), dpr, 15))

    def _sync_elide(self) -> None:
        w = self.name_label.width() or ui_px(180)
        fm = QFontMetrics(self.name_label.font())
        self.name_label.setText(fm.elidedText(self._name_raw, Qt.TextElideMode.ElideRight, max(60, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def _close_menu(self) -> None:
        from codepulse.desktop.theme.desktop_popup import popup_open
        if popup_open(self._menu):
            self._menu.close()
        self._menu = None

    def _show_context_menu(self, global_pos: QPoint) -> None:
        from pathlib import Path
        from PySide6.QtWidgets import QApplication
        from codepulse.desktop.theme.desktop_popup import MENU_ROW_STYLE
        from codepulse.desktop.theme.desktop_tooltip import anchored_position
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact_folder
        from codepulse.desktop.workspace.desktop_workspace import icon
        from codepulse.glass.controls import GlassSessionPopup

        self._close_menu()
        target = Path(self.artifact_path)
        actions = [
            ("打开文件夹", lambda: open_artifact_folder(self, target)),
            ("复制文件路径", lambda: QApplication.clipboard().setText(str(target))),
        ]
        icons = [
            ("overviewArtifactOpenFolder", "打开文件夹", "folder_open"),
            ("overviewArtifactCopyPath", "复制文件路径", "copy"),
        ]
        menu = GlassSessionPopup(self, actions, width=156, compact=True)
        menu.setObjectName("overviewArtifactMenu")
        hover_only_style = (
            MENU_ROW_STYLE
            .replace("QPushButton:hover, QPushButton:focus", "QPushButton:hover")
            .replace("padding: 0 12px;", "padding: 0 8px;")
            + "QPushButton { font-size:13px; border-radius:6px; }\n"
        )
        for row, (obj_name, label, icon_kind) in zip(menu.rows, icons):
            row.setObjectName(obj_name)
            row.setAccessibleName(label)
            theme.style_widget(row, hover_only_style)
            row.setIcon(icon(icon_kind, theme.token("ink"), self.devicePixelRatioF(), 15))
            row.setIconSize(QSize(15, 15))
        anchor = QRect(global_pos, QSize(1, 1))
        screen = QApplication.screenAt(global_pos) or QApplication.primaryScreen()
        menu.move(anchored_position(menu.size(), anchor, "below", align="start",
                                    gap=4 - POPUP_MARGIN, bounds=screen.availableGeometry()))
        self._menu = menu
        menu.show()

    def hideEvent(self, event):
        self._close_menu()
        super().hideEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_open(self.artifact_path)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self._show_context_menu(gpos)
            event.accept()
            return
        super().mousePressEvent(event)


class _PlanStepRow(QFrame):
    """任务进度步骤行：单行清爽省略，进行中自带柔和圆角条与左侧细强调竖标。"""

    def __init__(self, step: PlanStepItem, parent=None):
        super().__init__(parent)
        self.setObjectName("overviewPlanStep")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._status = ""
        self._title_raw = step.title
        set_ui_height(self, 28)
        theme.style_widget(
            self,
            "QFrame#overviewPlanStep { background:transparent; border-radius:8px; }"
            'QFrame#overviewPlanStep[active="true"] { background:@hover; }',
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(8)

        self.indicator = _StepIndicator(self)
        self.indicator.set_optical_offset(_PLAN_ICON_OPTICAL_DY)
        layout.addWidget(self.indicator, 0, Qt.AlignmentFlag.AlignVCenter)

        self.text_label = centered_label("", "overviewPlanText")
        self.text_label.setFont(_ov_font(12, weight=400))
        self.text_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(
            self.text_label,
            f"QLabel#overviewPlanText {{ color:@muted; font-family:{_OVERVIEW_FONT_CSS}; font-size:12px; font-weight:400; background:transparent; }}"
            'QLabel#overviewPlanText[active="true"] { color:@ink; font-weight:500; }',
        )
        layout.addWidget(self.text_label, 1)
        self.update_step(step)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._status == "in_progress":
            with QPainter(self) as p:
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                bar_col = theme.token_color("link") if theme.is_dark() else theme.token_color("accent")
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(bar_col)
                h = max(10.0, float(self.height()) - 14.0)
                p.drawRoundedRect(QRectF(2.0, (self.height() - h) / 2.0, 2.0, h), 1.0, 1.0)

    def _sync_elide(self) -> None:
        w = self.text_label.width() or ui_px(195)
        fm = QFontMetrics(self.text_label.font())
        self.text_label.setText(fm.elidedText(self._title_raw, Qt.TextElideMode.ElideRight, max(60, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()

    def update_step(self, step: PlanStepItem, phase: float = 0.0, *, running: bool = False) -> None:
        self._title_raw = step.title
        self.setToolTip(step.title)
        self.indicator.set_status(step.status, phase, running=running)
        if self._status != step.status:
            self._status = step.status
            is_act = step.status == "in_progress"
            self.setProperty("active", is_act)
            self.text_label.setProperty("active", is_act)
            self.text_label.setFont(_ov_font(12, weight=500 if is_act else 400))
            for w in (self, self.text_label):
                w.style().unpolish(w)
                w.style().polish(w)
            self.update()
        self._sync_elide()


_TOOL_STATUS_META: dict[str, tuple[str, str]] = {
    "error": ("失败", "danger_ink"),
    "denied": ("拒绝", "warning"),
    "notice": ("注意", "warning"),
    "stopped": ("停止", "muted"),
}

_TOOL_STATUS_TOOLTIP: dict[str, str] = {
    "ok": "已完成",
    "running": "执行中",
    "error": "执行失败",
    "denied": "已拒绝",
    "notice": "已恢复/提示",
    "stopped": "已停止",
}


class _ToolCallRow(QWidget):
    """工具调用时间线单行：语义分类图标 + 纯净目标文本 + 重名目录提示 + 耗时/状态右标签。"""
    _font_metrics_cache: tuple[str, QFontMetrics] | None = None

    def __init__(self, item: ToolCallItem, parent=None):
        super().__init__(parent)
        self.tool_id = item.tool_id
        self._name_raw = item.name
        self._summary_raw = item.summary
        self._detail_raw = getattr(item, "detail", "") or ""
        self._dup_hint = ""
        self._category = classify_tool_call(item.name)
        self._dur_tone = "faint"
        self.setObjectName("overviewToolRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        set_ui_height(self, 26)
        theme.style_widget(
            self,
            "QWidget#overviewToolRow { background:transparent; border-radius:6px; }"
            "QWidget#overviewToolRow:hover { background:@hover; }",
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 7, 0)
        layout.setSpacing(6)

        self.rail = _TimelineRailDot(self)
        layout.addWidget(self.rail, 0)

        self.name_label = centered_label("", "overviewToolName")
        self.name_label.setObjectName("overviewToolName")
        self.name_label.set_selectable(True)
        self.name_label.setFont(_ov_font(12, weight=400))
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.name_label, 1)

        self.hint_label = centered_label("", "overviewToolHint")
        self.hint_label.setObjectName("overviewToolHint")
        self.hint_label.setFont(_ov_font(11, weight=400))
        self.hint_label.hide()
        layout.addWidget(self.hint_label, 0)

        self.dur_label = centered_label("", "overviewToolDur")
        self.dur_label.setObjectName("overviewToolDur")
        self.dur_label.setFont(_ov_font(11, weight=400))
        layout.addWidget(self.dur_label, 0)

    def update_item(
        self,
        item: ToolCallItem,
        *,
        has_prev: bool,
        has_next: bool,
        now: float,
        dup_hint: str = "",
        phase: float = 0.0,
    ) -> None:
        self.tool_id = item.tool_id
        self._name_raw = item.name
        self._summary_raw = item.summary
        self._detail_raw = getattr(item, "detail", "") or ""
        self._dup_hint = dup_hint
        self._category = classify_tool_call(item.name)
        self.rail.set_state(
            item.status,
            has_prev=has_prev,
            has_next=has_next,
            category=self._category,
            phase=phase,
        )

        dur = format_tool_duration(
            item.duration_ms,
            started_at=item.started_at,
            running=(item.status == "running"),
            now=now,
        )
        cat_label = tool_category_label(self._category)
        if dur:
            meta_text = dur
            meta_tone = "muted"
        elif item.status in _TOOL_STATUS_META:
            meta_text, meta_tone = _TOOL_STATUS_META[item.status]
        elif item.status == "running":
            meta_text, meta_tone = "执行中", "link" if theme.is_dark() else "accent"
        else:
            meta_text, meta_tone = cat_label, "faint"
        self.dur_label.setText(meta_text)
        if self._dur_tone != meta_tone:
            self._dur_tone = meta_tone
            self.dur_label.setProperty("tone", meta_tone)
            self.dur_label.style().unpolish(self.dur_label)
            self.dur_label.style().polish(self.dur_label)

        if dup_hint:
            self.hint_label.setText(f"{dup_hint} ·")
            self.hint_label.setMaximumWidth(ui_px(84))
            self.hint_label.show()
        else:
            self.hint_label.hide()

        primary_target = self._detail_raw or self._summary_raw or item.name
        head = f"{cat_label} · {primary_target}" if primary_target else f"{cat_label} ({item.name})"
        st_text = _TOOL_STATUS_TOOLTIP.get(item.status, item.status)
        meta_parts = [f"状态：{st_text}"]
        if dur:
            meta_parts.append(f"耗时：{dur}")
        if self._category == "other" and item.name:
            meta_parts.append(f"工具：{item.name}")
        elif self._detail_raw and self._summary_raw and self._summary_raw not in self._detail_raw:
            head = f"{cat_label} · {self._summary_raw}"
            meta_parts.insert(0, self._detail_raw)
        self.setToolTip(head + "\n" + " · ".join(meta_parts))
        self._sync_elide()

    @classmethod
    def _metrics_for(cls, font: QFont) -> QFontMetrics:
        key = font.key()
        cached = cls._font_metrics_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        fm = QFontMetrics(font)
        cls._font_metrics_cache = (key, fm)
        return fm

    def _sync_elide(self) -> None:
        text = self._summary_raw or tool_category_label(self._category) if self._category != "other" else (self._summary_raw or self._name_raw)
        self.name_label.set_copy_source(text)
        w = self.name_label.width() or ui_px(160)
        fm = self._metrics_for(self.name_label.font())
        self.name_label.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, max(48, w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_elide()
