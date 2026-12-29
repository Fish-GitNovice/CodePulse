"""Confirmation dialog shown when reverting a user turn that modified workspace files."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import control_font, ui_px
from codepulse.glass.dialog import GlassDialog, ModalScrim, responsive_dialog_width, visible_dialog_area
from codepulse.glass.surface import ASSETS_DIR

ROW_HEIGHT = 22
ROW_GAP = 4
MAX_VISIBLE_ROWS = 5


class UndoConfirmDialog(GlassDialog):
    """「确认撤回」弹窗：展示受影响文件及增删行数，可选是否同时还原文件更改。

    面与边不自己画，交给 `GlassDialog.paintEvent`（走 `theme.paint_surface`）：
    那条线宽恒为 1 个**物理**像素、整格压在形状内侧。早先这里按逻辑半像素内缩
    自己描边，150% 缩放下线宽是 1.5 个物理像素、跨两格抗锯齿，读起来"边有点糊、
    有点粗"。
    """

    corner_radius = 20
    native_border = False

    def __init__(self, parent, files: list[tuple[str, int, int]]):
        super().__init__(parent)
        self.setObjectName("undoConfirmDialog")
        self.setWindowTitle("确认撤回")
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._files = list(files)
        self._scrim = None
        self.finished.connect(self._release_scrim)

        QShortcut(QKeySequence("Esc"), self, activated=self.reject)
        QShortcut(QKeySequence("Return"), self, activated=self.accept)
        QShortcut(QKeySequence("Enter"), self, activated=self.accept)

        dark = theme.is_dark()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 18, 18)
        layout.setSpacing(0)

        # 标题行
        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 0)
        heading.setSpacing(8)
        title = self._label("确认撤回", 15)
        theme.style_widget(title, "color:@ink; font-size:15px; font-weight:500; background:transparent; border:none;")
        heading.addWidget(title)
        heading.addStretch()
        self.close_button = QPushButton()
        self.close_button.setAccessibleName("关闭")
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFixedSize(ui_px(24), ui_px(24))
        from PySide6.QtCore import QSize
        from codepulse.desktop.workspace.desktop_workspace import icon as _ws_icon
        self.close_button.setIcon(_ws_icon("close", theme.token("muted"), self.devicePixelRatioF(), size=14))
        self.close_button.setIconSize(QSize(14, 14))
        theme.style_widget(
            self.close_button,
            "QPushButton { background:transparent; border:none; border-radius:12px; padding:0; }"
            "QPushButton:hover { background:@hover; }",
        )
        self.close_button.clicked.connect(self.reject)
        heading.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(heading)
        layout.addSpacing(10)

        layout.addWidget(self._label("确认此撤销操作将做出以下更改：", 12.5, "muted"))
        layout.addSpacing(16)

        # 复选框
        self.restore_checkbox = QCheckBox("还原文件更改")
        self.restore_checkbox.setChecked(True)
        self._restore_requested = True
        self.restore_checkbox.toggled.connect(self._remember_restore)
        self.restore_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.restore_checkbox.setFont(control_font(12.5))
        accent = theme.token("accent")
        theme.style_widget(
            self.restore_checkbox,
            "QCheckBox { color:@ink; font-size:12.5px; font-weight:500; spacing:8px; background:transparent; }"
            "QCheckBox::indicator { width:14px; height:14px; background:@sheet; border:1px solid @border_strong; border-radius:4px; }"
            f"QCheckBox::indicator:hover {{ border-color:{accent}; }}"
            f"QCheckBox::indicator:checked {{ background:{accent}; border:1px solid {accent};"
            f' image:url("{(ASSETS_DIR / "field-check.svg").as_posix()}"); }}',
        )
        layout.addWidget(self.restore_checkbox)
        layout.addSpacing(8)

        # 文件列表卡片
        card = QFrame(self)
        card.setObjectName("undoFileCard")
        theme.style_widget(card, "QFrame#undoFileCard { background:transparent; border:none; }")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        self._list_scroll = QScrollArea(card)
        self._list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._list_scroll.setWidgetResizable(True)
        self._list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_scroll.viewport().setAutoFillBackground(False)
        theme.style_widget(self._list_scroll, "QScrollArea { background:transparent; border:none; }")

        list_container = QWidget()
        list_container.setAutoFillBackground(False)
        rows_layout = QVBoxLayout(list_container)
        rows_layout.setContentsMargins(0, 2, 0, 2)
        rows_layout.setSpacing(ROW_GAP)

        add_color = "#4ade80" if dark else "#16a34a"
        del_color = "#f87171" if dark else "#dc2626"
        from codepulse.desktop.workspace.desktop_workspace import icon_pixmap
        dpr = self.devicePixelRatioF() or 1.0
        for rel_path, added, removed in self._files:
            row = QWidget(list_container)
            row.setFixedHeight(ROW_HEIGHT)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(6)

            icon_lbl = QLabel(row)
            icon_lbl.setFixedSize(14, 14)
            icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon_lbl.setPixmap(icon_pixmap("file", theme.token("muted"), dpr, 13))
            row_layout.addWidget(icon_lbl)

            name_lbl = self._label(Path(rel_path).name or rel_path, 12, "ink")
            name_lbl.setWordWrap(False)
            name_lbl.setToolTip(rel_path)
            row_layout.addWidget(name_lbl)

            if not added and not removed:
                row_layout.addWidget(self._label("文件状态或换行有变化", 11, "muted"))
            for value, colour, sign in ((added, add_color, "+"), (removed, del_color, "-")):
                if value > 0:
                    stat = QLabel(f"{sign}{value}", row)
                    stat.setFont(control_font(11))
                    stat.setStyleSheet(f"background:transparent; border:none; color:{colour}; font-size:11px; font-weight:400;")
                    row_layout.addWidget(stat)
            row_layout.addStretch(1)
            rows_layout.addWidget(row)

        self._list_scroll.setWidget(list_container)
        visible = max(1, min(len(self._files), MAX_VISIBLE_ROWS))
        self._list_scroll.setFixedHeight(visible * ROW_HEIGHT + (visible - 1) * ROW_GAP + 4)
        card_layout.addWidget(self._list_scroll)
        self.restore_checkbox.toggled.connect(card.setEnabled)
        self.restore_checkbox.toggled.connect(lambda on: card.setGraphicsEffect(None) if on else None)
        self._card = card
        layout.addWidget(card)
        layout.addSpacing(18)

        # 按钮
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)
        actions.addStretch()

        self.cancel_button = QPushButton("取消")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setFixedHeight(30)
        theme.style_widget(
            self.cancel_button,
            "QPushButton { background:transparent; color:@ink_soft; font-size:12.5px; font-weight:500; border:none; border-radius:15px; padding:0 14px 3px 14px; }"
            "QPushButton:hover { background:@hover; color:@ink; }",
        )
        self.cancel_button.clicked.connect(self.reject)
        actions.addWidget(self.cancel_button)

        self.confirm_button = QPushButton("确认 ↵")
        self.confirm_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_button.setFixedHeight(30)
        theme.style_widget(
            self.confirm_button,
            "QPushButton { background:@accent; color:@accent_ink; font-size:12.5px; font-weight:500; border:none; border-radius:15px; padding:0 16px 3px 16px; }"
            "QPushButton:hover { background:@accent_strong; }",
        )
        self.confirm_button.clicked.connect(self.accept)
        actions.addWidget(self.confirm_button)
        layout.addLayout(actions)

        self._fit_geometry()

    def _remember_restore(self, checked: bool):
        self._restore_requested = checked

    def restore_files(self) -> bool:
        # WA_DeleteOnClose destroys child widgets before exec() returns.
        return self._restore_requested

    def _fit_geometry(self):
        width = responsive_dialog_width(self, ui_px(380), min_floor=ui_px(280))
        self.layout().invalidate()
        self.layout().activate()
        self.setFixedWidth(width)
        self.resize(width, self.layout().totalHeightForWidth(width))

    def _label(self, text: str, size: float, color: str = "ink") -> QLabel:
        lbl = QLabel(text)
        lbl.setTextFormat(Qt.TextFormat.PlainText)
        lbl.setWordWrap(True)
        lbl.setFont(control_font(size))
        theme.style_widget(lbl, f"color:@{color}; font-size:{size}px; font-weight:400; background:transparent; border:none;")
        return lbl

    def showEvent(self, event):
        if self._scrim is None:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            self._scrim = ModalScrim.attach(host, alpha=56)
        super().showEvent(event)
        area = visible_dialog_area(self)
        if area is not None:
            self.move(area.center() - self.rect().center())
        self.confirm_button.setFocus(Qt.FocusReason.PopupFocusReason)

    def _release_scrim(self, *_):
        if self._scrim is not None:
            self._scrim.release()
            self._scrim = None
