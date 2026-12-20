"""右侧工作台标签页里的子智能体详情视图（与 BackgroundTaskDetail 同构）。"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from codepulse.desktop.shell.desktop_background_tasks import CancelTaskDialog
from codepulse.desktop.shell.desktop_overview_state import format_elapsed_mmss
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scrollbars import RevealPlainTextEdit
from codepulse.desktop.theme.desktop_typography import control_font, workspace_mono_font
from codepulse.font_catalog import WORKSPACE_MONO_FONT_STACK_CSS
from codepulse.glass.controls import flat_button
from codepulse.glass.surface import label

_STATUS_TEXT = {
    "running": "运行中",
    "queued": "排队中",
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
    "interrupted": "已中断",
}


class SubagentDetail(QWidget):
    """右侧标签页里的子智能体详情：状态/模型/上下文用量 + 任务与产出文本。"""

    def __init__(self, workspace, task_id: str):
        super().__init__(workspace)
        self.workspace = workspace
        self.task_id = task_id
        self.store = getattr(workspace.host, "overview_store", None)
        self._last_body = None
        self.setObjectName("subagentDetail")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(8)
        self.title = label("子智能体", "subagentDetailTitle")
        self.title.setFont(control_font(14))
        theme.style_widget(self.title, "color:@ink; font-size:14px; font-weight:700; background:transparent;")
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.title, 1)

        self.status = label("", "subagentDetailStatus")
        self.status.setFont(control_font(12))
        theme.style_widget(self.status, "color:@muted; font-size:12px; background:transparent;")
        header.addWidget(self.status, 0)

        self.copy_button = flat_button("", self.copy_output, "subagentDetailCopy", size=24, radius=12)
        self.copy_button.setToolTip("复制内容")
        self.copy_button.setAccessibleName("复制子智能体详情")
        header.addWidget(self.copy_button, 0)

        self.stop_button = QPushButton("停止任务")
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setFont(control_font(12))
        self.stop_button.setToolTip("停止任务")
        theme.style_widget(
            self.stop_button,
            "QPushButton { background:transparent; border:1px solid @border; border-radius:7px;"
            " padding:2px 9px 4px 9px; color:@danger_ink; font-size:12px; }"
            "QPushButton:hover { background:@danger_soft; border-color:@danger; }"
            "QPushButton:disabled { color:@faint; border-color:@line; }",
        )
        self.stop_button.clicked.connect(self._confirm_stop)
        header.addWidget(self.stop_button, 0)
        layout.addLayout(header)

        self.meta_label = label("", "subagentDetailMeta")
        self.meta_label.setWordWrap(True)
        self.meta_label.setFont(control_font(12))
        theme.style_widget(
            self.meta_label,
            "QLabel#subagentDetailMeta { background:@wash; color:@ink_soft; border:1px solid @line;"
            " border-radius:8px; padding:8px 10px; font-size:12px; }",
        )
        layout.addWidget(self.meta_label)

        self.output = RevealPlainTextEdit()
        self.output.setObjectName("subagentDetailOutput")
        self.output.setReadOnly(True)
        from codepulse.desktop.workspace.desktop_workspace import _make_viewport_transparent
        _make_viewport_transparent(self.output)
        self.output.setFont(workspace_mono_font(13))
        self.output.setPlaceholderText("子智能体正在执行，产出将在此显示…")
        theme.style_widget(
            self.output,
            "QPlainTextEdit#subagentDetailOutput { background:@code_bg; color:@code_ink;"
            f" border:1px solid @code_border; border-radius:10px; padding:10px 12px;"
            f" font-family:{WORKSPACE_MONO_FONT_STACK_CSS}; font-size:13px; font-weight:400; }}",
        )
        layout.addWidget(self.output, 1)

        if hasattr(workspace, "sync_scrollbars"):
            workspace.sync_scrollbars()
        self._sync_icons()
        if self.store is not None:
            self.store.add_listener(self.refresh)
        self.destroyed.connect(self._detach)
        self.refresh()

    def sync_theme(self) -> None:
        theme.refresh_widgets(self)
        self._sync_icons()

    def _detach(self, *_) -> None:
        if self.store is not None:
            self.store.remove_listener(self.refresh)

    def _sync_icons(self) -> None:
        from codepulse.desktop.workspace.desktop_workspace import icon
        dpr = self.devicePixelRatioF()
        self.copy_button.setIcon(icon("copy", theme.token("muted"), dpr, 14))
        self.copy_button.setIconSize(QSize(14, 14))

    def refresh(self) -> None:
        snap = self.store.subagent_snapshot(self.task_id) if self.store is not None else None
        if snap is None:
            self.status.setText("已移除")
            self.stop_button.setVisible(False)
            return
        self.title.setText(snap.display_title)
        st = _STATUS_TEXT.get(snap.status, snap.status)
        dur = format_elapsed_mmss(snap.duration())
        self.status.setText(f"{st} {dur}")
        self.stop_button.setVisible(snap.cancellable)
        self.stop_button.setEnabled(snap.cancellable)

        meta_parts = []
        if snap.subagent_type:
            meta_parts.append(f"角色：{snap.subagent_type}")
        if snap.model_name:
            meta_parts.append(f"模型：{snap.model_name}")
        if snap.context_pct is not None:
            if snap.context_window > 0 and snap.context_used > snap.context_window:
                overflow = snap.context_used - snap.context_window
                meta_parts.append(f"上下文：已超窗 +{overflow:,}（{snap.context_used:,} / {snap.context_window:,}）")
            else:
                meta_parts.append(f"上下文：{snap.context_pct:.1f}%（{snap.context_used:,} / {snap.context_window:,}）")
        meta_parts.append(f"工具调用：{snap.tool_count} 次")
        if snap.last_activity:
            meta_parts.append(f"最近活动：{snap.last_activity}")
        if snap.input_tokens or snap.output_tokens:
            meta_parts.append(f"用量：输入 {snap.input_tokens:,} / 输出 {snap.output_tokens:,}")
        self.meta_label.setText("   |   ".join(meta_parts))

        sections = []
        if snap.task:
            sections.append(f"[任务指令]\n{snap.task.strip()}")
        if snap.result:
            sections.append(f"[执行结果]\n{snap.result.strip()}")
        if snap.error:
            sections.append(f"[错误信息]\n{snap.error.strip()}")
        body = "\n\n".join(sections)
        if body != self._last_body:
            self._last_body = body
            self.output.setPlainText(body)

    def copy_output(self) -> None:
        QApplication.clipboard().setText(self.output.toPlainText())
        host = getattr(self.workspace, "host", None)
        if host is not None and hasattr(host, "_set_status"):
            host._set_status("已复制子智能体详情", timeout_ms=1800)

    def _confirm_stop(self) -> None:
        if self.store is None:
            return
        snap = self.store.subagent_snapshot(self.task_id)
        if snap is None or not snap.cancellable:
            return
        dialog = CancelTaskDialog(self.workspace.host, f"子智能体：{snap.display_title}")
        dialog.setWindowTitle("停止子智能体？")
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.store.stop_subagent(self.task_id)


__all__ = ["SubagentDetail"]
