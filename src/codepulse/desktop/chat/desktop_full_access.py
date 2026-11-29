"""Explicit acknowledgement before enabling full access from the composer."""
from PySide6.QtCore import QEvent, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QCheckBox, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.settings.desktop_settings_backdrop import paint_surface_tint
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import control_font, ui_px
from codepulse.glass.dialog import GlassDialog, responsive_dialog_width, visible_dialog_area
from codepulse.glass.surface import ASSETS_DIR, permission_icon


class _FullAccessBackdrop(QWidget):
    """跟随主窗圆角廓形的半透明确认遮罩。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("fullAccessBackdrop")
        theme.style_widget(self, "background:transparent; border:0;")

    def paintEvent(self, event):
        paint_surface_tint(self, QColor(0, 0, 0, 50))


class FullAccessDialog(GlassDialog):
    corner_radius = 24
    native_border = False

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("fullAccessConfirmation")
        self.setWindowTitle("确认允许完全访问？")
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._shade = _FullAccessBackdrop(parent)
        self._shade.hide()
        parent.installEventFilter(self)
        self.finished.connect(self._clear_backdrop)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(16)
        heading = QHBoxLayout()
        heading.setSpacing(12)
        warning_badge = QFrame()
        warning_badge.setFixedSize(36, 36)
        theme.style_widget(
            warning_badge,
            "QFrame { background:rgba(223, 52, 75, 0.14); border:1px solid rgba(223, 52, 75, 0.25); border-radius:10px; }",
        )
        badge_layout = QHBoxLayout(warning_badge)
        badge_layout.setContentsMargins(0, 0, 0, 0)
        warning = QLabel()
        warning.setAlignment(Qt.AlignmentFlag.AlignCenter)
        warning.setPixmap(permission_icon("permission-warning", "#e5485d", 20, self.devicePixelRatioF()))
        badge_layout.addWidget(warning)
        heading.addWidget(warning_badge)
        title = self._label("确认允许完全访问？", 17)
        theme.style_widget(title,
            "color:@ink; font-size:17px; font-weight:700; background:transparent; border:none;")
        heading.addWidget(title)
        heading.addStretch()
        self.close_button = QPushButton("×")
        self.close_button.setAccessibleName("关闭")
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFixedSize(ui_px(28), ui_px(28))
        theme.style_widget(self.close_button,
            "QPushButton { background:transparent; border:none; border-radius:8px; color:@muted; font-size:20px; padding:0; }"
            "QPushButton:hover { background:@hover; color:@ink; }")
        self.close_button.clicked.connect(self.reject)
        heading.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(heading)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(16)
        body.addWidget(self._label(
            "开启完全访问后，将减少确认步骤并直接操作您的电脑；获准的命令以当前系统账号运行，不是系统级隔离。"
            "请谨慎操作，包括以下内容：", 13, "ink_soft"))
        capabilities = QFrame()
        capabilities.setObjectName("fullAccessCapabilities")
        theme.style_widget(capabilities,
            "QFrame#fullAccessCapabilities { background:@field; border:1px solid @border; border-radius:14px; }")
        rows = QVBoxLayout(capabilities)
        rows.setContentsMargins(16, 14, 16, 14)
        rows.setSpacing(12)
        from codepulse.desktop.workspace.desktop_workspace import icon_pixmap
        items = (
            ("folder", "文件操作", "读取、创建、修改、上传或删除此计算机任意位置的文件"),
            ("terminal", "终端命令", "运行命令、安装软件和更改系统设置"),
            ("browser", "访问互联网", "访问网站、发送数据并使用已启用的连接器"),
        )
        for idx, (kind, name, description) in enumerate(items):
            if idx > 0:
                divider = QFrame()
                divider.setFixedHeight(1)
                theme.style_widget(divider, "background:@border; border:none;")
                rows.addWidget(divider)
            row = QHBoxLayout()
            row.setSpacing(12)
            icon_box = QFrame()
            icon_box.setFixedSize(32, 32)
            theme.style_widget(
                icon_box,
                "QFrame { background:@sheet; border:1px solid @border; border-radius:8px; }",
            )
            icon_box_layout = QHBoxLayout(icon_box)
            icon_box_layout.setContentsMargins(0, 0, 0, 0)
            icon = QLabel()
            icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon.setPixmap(icon_pixmap(kind, theme.token("ink_soft"), self.devicePixelRatioF(), 16))
            icon_box_layout.addWidget(icon)
            row.addWidget(icon_box, 0, Qt.AlignmentFlag.AlignVCenter)
            text = QVBoxLayout()
            text.setSpacing(3)
            name_label = self._label(name, 14)
            theme.style_widget(name_label, "color:@ink; font-size:14px; font-weight:600; background:transparent; border:none;")
            text.addWidget(name_label)
            text.addWidget(self._label(description, 12, "muted"))
            row.addLayout(text, 1)
            rows.addLayout(row)
        body.addWidget(capabilities)

        self.acknowledgement = QCheckBox("我已了解风险，并对自己的数据安全负责")
        self.acknowledgement.setCursor(Qt.CursorShape.PointingHandCursor)
        self.acknowledgement.setFont(control_font(13))
        theme.style_widget(self.acknowledgement,
            "QCheckBox { color:@ink; font-size:13px; font-weight:400; spacing:10px; background:transparent; padding:2px 0; }"
            "QCheckBox::indicator { width:17px; height:17px; background:@sheet; border:1.5px solid @border_strong; border-radius:5px; }"
            "QCheckBox::indicator:hover { border-color:#e5485d; }"
            "QCheckBox::indicator:checked { background:#df4052; border:1.5px solid #df4052;"
            f' image:url("{(ASSETS_DIR / "field-check.svg").as_posix()}"); }}')
        body.addWidget(self.acknowledgement)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addStretch()
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setMinimumSize(76, 36)
        theme.style_widget(self.cancel_button,
            "QPushButton { background:transparent; color:@ink; font-size:13px; font-weight:500; border:1px solid @border; border-radius:10px; padding:0 16px; }"
            "QPushButton:hover { background:@hover; }")
        self.cancel_button.clicked.connect(self.reject)
        actions.addWidget(self.cancel_button)
        self.allow_button = QPushButton("允许完全访问")
        self.allow_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.allow_button.setMinimumHeight(36)
        self.allow_button.setEnabled(False)
        theme.style_widget(self.allow_button,
            "QPushButton { background:#df4052; color:#ffffff; font-size:13px; font-weight:500; border:none; border-radius:10px; padding:0 18px; }"
            "QPushButton:hover { background:#e84c5e; }"
            "QPushButton:disabled { background:rgba(223, 64, 82, 0.35); color:rgba(255, 255, 255, 0.55); }")
        self.allow_button.clicked.connect(self.accept)
        self.acknowledgement.toggled.connect(self.allow_button.setEnabled)
        actions.addWidget(self.allow_button)
        body.addLayout(actions)
        layout.addLayout(body)
        self.refresh_typography()

    def refresh_typography(self):
        self.close_button.setFixedSize(ui_px(26), ui_px(26))
        self._fit_typography()
        # Qt commits stylesheet size hints on the next layout request. Refit
        # once after that commit so shrinking also removes the previous height.
        QTimer.singleShot(0, self, self._fit_typography)

    def _apply_responsive_geometry(self, *, center: bool = False):
        self._fit_typography()
        if center and self.isVisible():
            area = visible_dialog_area(self)
            if area is not None:
                self.move(area.center() - self.rect().center())

    def _fit_typography(self):
        width = responsive_dialog_width(self, ui_px(520), min_floor=ui_px(260))
        self.layout().invalidate()
        self.layout().activate()
        self.setFixedWidth(width)
        # Wrapped labels need a height measured at the final width. adjustSize()
        # can retain the previous wider size hint when the live scale shrinks.
        self.resize(width, self.layout().totalHeightForWidth(width))

    def _label(self, text, size, color="ink"):
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setFont(control_font(size))
        theme.style_widget(label, f"color:@{color}; font-size:{size}px; font-weight:400; background:transparent; border:none;")
        return label

    def accept(self):
        if self.acknowledgement.isChecked():
            super().accept()

    def showEvent(self, event):
        self._shade.setGeometry(self.parentWidget().rect())
        self._shade.show()
        self._shade.raise_()
        super().showEvent(event)
        area = visible_dialog_area(self)
        if area is not None:
            self.move(area.center()-self.rect().center())
        self.cancel_button.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, watched, event):
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize:
            self._shade.setGeometry(watched.rect())
        return super().eventFilter(watched, event)

    def _clear_backdrop(self, *_):
        self.parentWidget().removeEventFilter(self)
        self._shade.hide()
        self._shade.deleteLater()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(theme.token_color("border"))
            painter.setBrush(theme.token_color("sheet"))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
                                    self.corner_radius, self.corner_radius)
