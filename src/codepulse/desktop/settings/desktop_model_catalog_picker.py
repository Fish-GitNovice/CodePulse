"""「选择要添加的模型」多选弹窗。

「获取可用模型」拿回来的是一整份接口目录，一次只挑一个太慢；这里把候选
列成勾选清单，搜索框即时过滤，底部一次把选中的都加进模型目录。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QVBoxLayout,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, set_ui_size, ui_px
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.glass.dialog import GlassDialog
from codepulse.provider_catalog import model_selector_labels

PICKER_WIDTH = 520
PICKER_HEIGHT = 480


def _note(text, size=13, muted=True):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setProperty("preserveTypography", True)
    label.setFont(ui_font(size, 400))
    theme.style_widget(label, f"font-size:{size}px; font-weight:400; color:" + ("@muted;" if muted else "@ink;"))
    return label


class ModelPickerDialog(GlassDialog):
    """勾选式模型清单：全选/取消全选 + 搜索 + 「添加所选」。"""

    def __init__(self, parent, *, candidates, selected=(), title="选择要添加的模型", provider=""):
        super().__init__(parent, acrylic=False)
        self.setWindowTitle(title)
        self.chosen: list[str] = []
        self._candidates = [str(item) for item in candidates]
        self._selected = {str(item) for item in selected}
        self._provider = provider

        layout = QVBoxLayout(self)
        layout.setContentsMargins(ui_px(22), ui_px(18), ui_px(18), ui_px(18))
        layout.setSpacing(ui_px(12))

        header = QHBoxLayout()
        caption = QLabel(title)
        caption.setProperty("settingsPageHeading", True)
        caption.setProperty("settingsWeight", 700)
        caption.setProperty("preserveTypography", True)
        caption.setFont(ui_font(15, 700))
        theme.style_widget(caption, "color:@ink; font-size:15px; font-weight:700;")
        header.addWidget(caption)
        header.addStretch()
        close = QPushButton("×")
        close.setObjectName("settingsClose")
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_size(close, 30)
        close.setAccessibleName("关闭")
        close.clicked.connect(self.reject)
        header.addWidget(close, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        layout.addWidget(_note("勾选要添加的模型。"))

        controls = QHBoxLayout()
        controls.setSpacing(ui_px(12))
        self._search = QLineEdit()
        self._search.setObjectName("modelPickerSearch")
        self._search.setPlaceholderText("搜索模型")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._filter)
        controls.addWidget(self._search, 1)
        self._toggle_all = QPushButton("取消全选")
        self._toggle_all.setObjectName("providerLink")
        self._toggle_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_all.clicked.connect(self._toggle_everything)
        controls.addWidget(self._toggle_all)
        layout.addLayout(controls)

        self._list = QListWidget()
        self._list.setObjectName("modelPickerList")
        self._list.setFrameShape(QFrame.Shape.NoFrame)
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list.setCursor(Qt.CursorShape.PointingHandCursor)
        from codepulse.desktop.theme.desktop_ui import enable_item_view_hover
        enable_item_view_hover(self._list)
        theme.style_widget(
            self._list,
            "QListWidget { background:transparent; border:none; outline:none; }"
            "QListWidget::item { padding:7px 2px; color:@ink; }"
            "QListWidget::item:hover { background:@hover; border-radius:6px; }")
        layout.addWidget(self._list, 1)

        self._status = _note("")
        layout.addWidget(self._status)

        footer = QHBoxLayout()
        footer.setSpacing(ui_px(10))
        footer.addStretch()
        cancel = QPushButton("取消")
        cancel.setObjectName("providerAction")
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(cancel, 34)
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self._accept_button = QPushButton("添加所选")
        self._accept_button.setObjectName("providerPrimary")
        self._accept_button.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_height(self._accept_button, 34)
        self._accept_button.clicked.connect(self._accept)
        footer.addWidget(self._accept_button)
        layout.addLayout(footer)

        self._fill()
        self._list.itemChanged.connect(lambda *_: self._sync_count())
        self._search.textChanged.connect(lambda *_: self._sync_count())
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        finish_surface(self, sheet=True)
        self.set_responsive_size(PICKER_WIDTH, PICKER_HEIGHT, scale_ui_px=True,
                                 min_floor_w=300, min_floor_h=280)

    # ── 清单 ──────────────────────────────────────────────

    def _fill(self):
        # 默认全勾上：一次拿回几十个候选，用户通常只想去掉少数几个。
        for name in self._candidates:
            item = QListWidgetItem(model_selector_labels(self._provider, name)[1])
            item.setToolTip(name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self._list.addItem(item)
        self._sync_count()

    def _visible_items(self):
        return [self._list.item(row) for row in range(self._list.count())
                if not self._list.item(row).isHidden()]

    def _filter(self, text):
        needle = str(text).strip().casefold()
        for row in range(self._list.count()):
            item = self._list.item(row)
            raw = item.data(Qt.ItemDataRole.UserRole)
            item.setHidden(bool(needle) and needle not in item.text().casefold()
                           and needle not in raw.casefold())
        self._sync_count()

    def _toggle_everything(self):
        items = self._visible_items()
        target = Qt.CheckState.Unchecked if all(
            item.checkState() == Qt.CheckState.Checked for item in items) else Qt.CheckState.Checked
        for item in items:
            item.setCheckState(target)
        self._sync_count()

    def _checked(self) -> list[str]:
        return [self._list.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self._list.count())
                if self._list.item(row).checkState() == Qt.CheckState.Checked]

    def _sync_count(self):
        visible = self._visible_items()
        visible_checked = sum(1 for item in visible if item.checkState() == Qt.CheckState.Checked)
        total = self._list.count()
        chosen = len(self._checked())
        self._toggle_all.setText("取消全选" if visible_checked else "全选")
        if len(visible) == total:
            self._status.setText(f"已选 {chosen} / {total}")
        else:
            self._status.setText(f"已选 {chosen} / {total}（当前显示 {visible_checked} / {len(visible)}）")
        self._accept_button.setEnabled(bool(chosen))

    def _accept(self):
        self.chosen = self._checked()
        self.accept()

    # ── 入口 ──────────────────────────────────────────────

    @classmethod
    def pick(cls, parent, candidates, *, selected=(), title="选择要添加的模型", provider="") -> list[str]:
        """弹窗选完返回模型 ID 列表；取消返回空列表。"""
        dialog = cls(parent, candidates=candidates, selected=selected, title=title, provider=provider)
        dialog.exec()
        return list(dialog.chosen)


__all__ = ["ModelPickerDialog"]
