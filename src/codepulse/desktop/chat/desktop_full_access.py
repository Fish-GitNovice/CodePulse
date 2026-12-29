"""Compact confirmation dialog before enabling full access from the composer."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import control_font, set_ui_height, ui_px
from codepulse.glass.dialog import GlassDialog, ModalScrim, responsive_dialog_width, visible_dialog_area
from codepulse.glass.surface import ASSETS_DIR, permission_icon

DIALOG_WIDTH = 460


def confirm_access_change(parent, *, full_access=True, disable_sandbox=False, scheduled=False):
    dialog = FullAccessDialog(parent, full_access=full_access, disable_sandbox=disable_sandbox, scheduled=scheduled)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


class FullAccessDialog(GlassDialog):
    """「确认允许完全访问？」极简紧凑确认窗。"""

    corner_radius = 20
    native_border = False

    def __init__(self, parent, *, full_access=True, disable_sandbox=False, scheduled=False):
        super().__init__(parent)
        self.setObjectName("fullAccessConfirmation")
        changes = []
        if full_access:
            changes.append("允许完全访问")
        if disable_sandbox:
            changes.append("关闭命令沙箱")
        heading = "确认" + "并".join(changes) + "？"
        self.setWindowTitle(heading)
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._scrim = None
        self.finished.connect(self._release_scrim)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(0)

        # ── Header ────────────────────────────────────────────────────
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(12)

        warning_badge = QFrame()
        warning_badge.setObjectName("fullAccessWarningBadge")
        warning_badge.setFixedSize(36, 36)
        theme.style_widget(
            warning_badge,
            "QFrame#fullAccessWarningBadge { background:rgba(223, 52, 75, 0.14);"
            " border:1px solid rgba(223, 52, 75, 0.25); border-radius:10px; }",
        )
        badge_layout = QHBoxLayout(warning_badge)
        badge_layout.setContentsMargins(0, 0, 0, 0)
        warning = QLabel()
        warning.setAlignment(Qt.AlignmentFlag.AlignCenter)
        warning.setPixmap(permission_icon("permission-warning", "#e5485d", 20, self.devicePixelRatioF()))
        badge_layout.addWidget(warning)
        header.addWidget(warning_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        title = self._label(heading, 17, "ink", weight=700)
        header.addWidget(title, 1, Qt.AlignmentFlag.AlignVCenter)

        self.close_button = QPushButton("×")
        self.close_button.setAccessibleName("关闭")
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFixedSize(ui_px(26), ui_px(26))
        theme.style_widget(
            self.close_button,
            "QPushButton { background:transparent; border:none; border-radius:8px;"
            " color:@muted; font-size:19px; padding:0; }"
            "QPushButton:hover { background:@hover; color:@ink; }",
        )
        self.close_button.clicked.connect(self.reject)
        header.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header)
        layout.addSpacing(14)

        # ── Concise Body Copy ─────────────────────────────────────────
        detail = "定时任务将按此权限在后台运行。" if scheduled else ""
        if full_access:
            detail += "开启完全访问后，助手可减少确认步骤，直接读写文件、执行终端命令及访问互联网。"
        if disable_sandbox:
            detail += "关闭命令沙箱后，子进程将失去沙箱提供的额外限制。"
        body = self._label(detail + "命令以当前系统账号运行。仅在信任当前任务时继续。", 13, "ink_soft")
        layout.addWidget(body)
        layout.addSpacing(16)

        divider = QFrame(self)
        divider.setFixedHeight(1)
        theme.style_widget(divider, "background:@divider; border:none;")
        layout.addWidget(divider)
        layout.addSpacing(14)

        # ── Consent Checkbox ──────────────────────────────────────────
        self.acknowledgement = QCheckBox("我已了解风险，并愿意继续")
        self.acknowledgement.setCursor(Qt.CursorShape.PointingHandCursor)
        self.acknowledgement.setFont(control_font(13))
        theme.style_widget(
            self.acknowledgement,
            "QCheckBox { color:@ink; font-size:13px; font-weight:500; spacing:9px; background:transparent; padding:2px 0; }"
            "QCheckBox::indicator { width:16px; height:16px; background:@sheet; border:1.5px solid @border_strong; border-radius:4px; }"
            "QCheckBox::indicator:hover { border-color:#df4052; }"
            "QCheckBox::indicator:checked { background:#df4052; border:1.5px solid #df4052;"
            f' image:url("{(ASSETS_DIR / "field-check.svg").as_posix()}"); }}',
        )
        layout.addWidget(self.acknowledgement, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addSpacing(18)

        # ── Footer Actions ────────────────────────────────────────────
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        actions.addStretch(1)

        self.cancel_button = QPushButton("取消")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setMinimumWidth(ui_px(72))
        set_ui_height(self.cancel_button, 32)
        theme.style_widget(
            self.cancel_button,
            "QPushButton { background:transparent; color:@ink; font-size:13px; font-weight:500;"
            " border:1px solid @border_strong; border-radius:10px; padding:0 16px 2px 16px; }"
            "QPushButton:hover { background:@hover; }",
        )
        self.cancel_button.clicked.connect(self.reject)
        actions.addWidget(self.cancel_button)

        self.allow_button = QPushButton("确认变更" if disable_sandbox else "允许完全访问")
        self.allow_button.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self.allow_button, 32)
        self.allow_button.setEnabled(False)
        theme.style_widget(
            self.allow_button,
            "QPushButton { background:#df4052; color:#ffffff; font-size:13px; font-weight:500;"
            " border:none; border-radius:10px; padding:0 18px 2px 18px; }"
            "QPushButton:hover { background:#e84c5e; }"
            "QPushButton:disabled { background:rgba(223, 64, 82, 0.35); color:rgba(255, 255, 255, 0.55); }",
        )
        self.allow_button.clicked.connect(self.accept)
        self.acknowledgement.toggled.connect(self.allow_button.setEnabled)
        actions.addWidget(self.allow_button)
        layout.addLayout(actions)

        self.refresh_typography()

    def refresh_typography(self):
        self.close_button.setFixedSize(ui_px(26), ui_px(26))
        self._fit_typography()
        QTimer.singleShot(0, self, self._fit_typography)

    def _apply_responsive_geometry(self, *, center: bool = False):
        self._fit_typography()
        if center and self.isVisible():
            area = visible_dialog_area(self)
            if area is not None:
                self.move(area.center() - self.rect().center())

    def _fit_typography(self):
        width = responsive_dialog_width(self, ui_px(DIALOG_WIDTH), min_floor=ui_px(280))
        self.layout().invalidate()
        self.layout().activate()
        self.setFixedWidth(width)
        self.resize(width, self.layout().totalHeightForWidth(width))
        if self.isVisible():
            area = visible_dialog_area(self)
            if area is not None:
                self.move(area.center() - self.rect().center())

    def _label(self, text: str, size: int, color: str = "ink", *, weight: int = 400) -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setFont(control_font(size))
        theme.style_widget(
            label,
            f"color:@{color}; font-size:{size}px; font-weight:{weight}; background:transparent; border:none;",
        )
        return label

    def accept(self):
        if self.acknowledgement.isChecked():
            super().accept()

    def showEvent(self, event):
        if self._scrim is None:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            self._scrim = ModalScrim.attach(host, alpha=50)
        super().showEvent(event)
        area = visible_dialog_area(self)
        if area is not None:
            self.move(area.center() - self.rect().center())
        self.cancel_button.setFocus(Qt.FocusReason.PopupFocusReason)

    def _release_scrim(self, *_):
        if self._scrim is not None:
            self._scrim.release()
            self._scrim = None
