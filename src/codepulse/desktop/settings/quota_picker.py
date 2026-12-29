"""Local, searchable chooser for provider-reported quota values."""
from __future__ import annotations

import re
from typing import Any

from PySide6.QtCore import QModelIndex, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QButtonGroup, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px


def quota_button(text: str, *, role: str = "normal") -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    set_ui_height(button, 32)
    bg, fg, border, hover = {
        "primary": ("#96baff", "#0e1b32", "#96baff", "#b0cdff"),
        "danger": ("transparent", "#ffa2a2", "#503039", "#3a2229"),
        "normal": ("#1c2029", "#dce0ea", "#343a48", "#292f3b"),
        "tab": ("transparent", "#aeb7c8", "transparent", "#242935"),
    }[role]
    theme.style_widget(
        button,
        f"QPushButton {{background:{bg};color:{fg};border:1px solid {border};"
        f"border-radius:{ui_px(8)}px;padding:0 {ui_px(11)}px;font-size:12px;font-weight:700;}}"
        f"QPushButton:hover {{background:{hover};}}"
        "QPushButton:checked {color:#c0d7ff;background:#22334f;border-color:#345583;}"
        "QPushButton:focus {border-color:#729fea;}"
        "QPushButton:pressed {background:#384d72;color:white;}"
        "QPushButton:disabled {background:#20242d;color:#778195;border-color:#292e38;}",
        light=True,
    )
    return button


def _label(text: str, color: str = "#aab4c7") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    theme.style_widget(label, f"color:{color};font-size:12px;background:transparent;", light=True)
    label.setWordWrap(True)
    return label


def matches_model(candidate: dict[str, Any], model: str) -> bool:
    meta = candidate.get("meta") or {}
    full_name = model.strip().casefold()
    target = full_name.rsplit("/", 1)[-1]
    if not target:
        return False
    models = meta.get("models") or []
    if models:
        for name in models:
            offered = name.strip().casefold()
            if "/" in full_name and "/" in offered:
                if offered == full_name:
                    return True
            elif offered.rsplit("/", 1)[-1] == target:
                return True
        return False
    text = str(meta.get("scope") or candidate.get("label") or "").casefold()
    if re.search(r"不适用|不支持|不含|除外|排除|仅限其他|\b(?:not|except|excludes?|excluding)\b", text):
        return False
    names = {full_name, target}
    return any(re.search(r"(?<![a-z0-9_./-])" + re.escape(name) + r"(?![a-z0-9_./-])", text) for name in names)


def category(candidate: dict[str, Any]) -> str:
    text = " ".join(str(candidate.get(k) or "") for k in ("jsonPath", "label", "kind")).casefold()
    if re.search(r"api[_-]?key|密钥|(?:^|[.\s])keys?(?:[.\s]|$)|limit_?remaining", text):
        return "密钥"
    if re.search(r"voucher|coupon|plan|pack|套餐|券|资源包|赠送|gift", text):
        return "套餐与券"
    if (candidate.get("meta") or {}).get("models") or candidate.get("unit") in {"tokens", "calls", "percent"}:
        return "套餐与券"
    if re.search(r"账户|账号|现金|总余额|cash|wallet|account|totalbalance|available_balance", text):
        return "账户"
    if candidate.get("kind") in {"total", "balance", "cash"}:
        return "账户"
    return "其他"


def quick_choices(records: list[dict[str, Any]], model: str) -> list[dict[str, Any]]:
    """One representative per scope. Aggregates remain available in the full list."""
    if records and all(c.get("sourceKind") == "scnet_table" for c in records):
        return records[:4]
    choices: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in records:
        if candidate.get("mode") == "sum":
            continue
        kind = category(candidate)
        if kind in seen:
            continue
        if kind == "套餐与券" and model and (candidate.get("meta") or {}).get("models") and not matches_model(candidate, model):
            continue
        choices.append(candidate)
        seen.add(kind)
    return choices[:3] or records[:3]


def rank_candidate(candidate: dict[str, Any], model: str) -> tuple[bool, ...]:
    meta = candidate.get("meta") or {}
    return (
        candidate.get("mode") == "sum",
        not matches_model(candidate, model),
        not meta.get("inUse"),
        not candidate.get("replayable"),
        candidate.get("mode") != "match",
        not bool(re.search(r"remain|available|balance|left|可用|剩余", str(candidate.get("key")), re.I)),
    )


def candidate_description(candidate: dict[str, Any]) -> str:
    meta = candidate.get("meta") or {}
    parts = [str(meta.get("scope") or ""), ", ".join(meta.get("models") or [])]
    if meta.get("idValue"):
        parts.append(f"尾号 {str(meta['idValue'])[-6:]}")
    if meta.get("expireTime"):
        parts.append(f"到期 {meta['expireTime']}")
    if meta.get("statusText"):
        parts.append(str(meta["statusText"]))
    return " · ".join(dict.fromkeys(filter(None, parts)))


_PATHS = {
    "wallet": "M19 8H5a2 2 0 0 1 0-4h12v4M3 6v12a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-8a2 2 0 0 0-2-2M21 12h-5a2 2 0 0 0 0 4h5",
    "key": "M13 5a5 5 0 1 1 1 8L7 20H3v-4l8-7a5 5 0 0 1 2-4M16 8h.1",
    "voucher": "M3 5h18v5a2 2 0 0 0 0 4v5H3v-5a2 2 0 0 0 0-4ZM15 5v2m0 4v2m0 4v2",
    "stack": "m3 7 9-4 9 4-9 4ZM3 12l9 4 9-4M3 17l9 4 9-4",
    "search": "M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 1 1 13 0ZM15.5 15.5 21 21",
    "close": "m6 6 12 12M6 18 18 6",
    "check": "m5 12 4 4 10-10",
    "edit": "m15 5 4 4M4 20l5-1L21 7l-4-4L5 15z",
    "refresh": "M20 10a8 8 0 0 0-14-4L4 9m0-5v5h5m-5 5a8 8 0 0 0 14 4l2-3m0 5v-5h-5",
}


def _glyph(name: str, color: str, size: int = 18) -> QIcon:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{_PATHS[name]}" stroke="{color}" stroke-width="1.75" fill="none" '
           'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    image = QPixmap(size * 2, size * 2)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    image.setDevicePixelRatio(2)
    return QIcon(image)


def _row_content(c: dict[str, Any], model: str) -> tuple[str, str, str, str]:
    meta = c.get("meta") or {}
    label = str(c.get("label") or "额度")
    title = str(meta.get("scope") or label)
    kind = category(c)
    icon = {"密钥": "key", "套餐与券": "voucher"}.get(kind, "wallet")
    if c.get("sourceKind") == "scnet_table":
        record = c["quotaRecords"][c["selectedRecord"]]
        desc = f"共 {record['total']:,}"
        if record["expiry"]:
            desc += f" · {record['expiry']} 到期"
        return title, desc, "模型匹配" if matches_model(c, model) else "快照", "voucher"
    if c.get("mode") == "sum":
        return label, "请核对适用范围", "合计", "stack"
    if kind == "密钥" and title in {"余额", "额度"}:
        title = "密钥剩余额度"
    if title == "现金":
        title = "现金余额"
    sub = []
    if matches_model(c, model):
        sub.append("模型匹配")
    elif meta.get("models"):
        sub.append(meta["models"][0])
    if meta.get("idValue"):
        sub.append(f"尾号 {str(meta['idValue'])[-6:]}")
    elif meta.get("expireTime"):
        sub.append(f"{meta['expireTime']} 到期")
    elif not sub:
        sub.append({"账户": "账户资金", "密钥": "密钥限额", "套餐与券": "套餐权益"}.get(kind, "控制台额度"))
    if not c.get("replayable") and meta.get("inUse"):
        sub.append("仅快照")
    state = "使用中" if meta.get("inUse") else ("可刷新" if c.get("replayable") else "快照")
    return title, "  ·  ".join(sub), state, icon


class _RecordDelegate(QStyledItemDelegate):
    """Keep amounts aligned across rows, with full descriptions available on hover."""

    def __init__(self, parent: QListWidget) -> None:
        super().__init__(parent)
        self.icons = {name: _glyph(name, color) for name, color in (
            ("voucher", "#b4a3ff"), ("wallet", "#75d7b6"), ("key", "#84baff"),
            ("stack", "#eac383"), ("check", "#111a29"),
        )}

    def sizeHint(self, option, index: QModelIndex) -> QSize:
        return QSize(ui_px(100), ui_px(65))

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        title, subtitle, state, icon, amount = index.data(Qt.ItemDataRole.UserRole)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = option.rect.adjusted(1, 3, -2, -3)
        painter.setPen(QColor("#669cf8" if selected else "#323741" if hover else "#22262f"))
        painter.setBrush(QColor("#19283f" if selected else "#1e222c" if hover else "#171a21"))
        painter.drawRoundedRect(rect, 10, 10)
        x, y = rect.left() + 12, rect.top()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor({"voucher": "#2c2643", "wallet": "#183530", "key": "#20324a", "stack": "#392f20"}[icon]))
        painter.drawRoundedRect(x, y + 14, 30, 30, 8, 8)
        self.icons[icon].paint(painter, x + 6, y + 20, 18, 18)
        x += 41
        right = rect.right() - 13
        if selected:
            painter.setBrush(QColor("#92baff"))
            painter.drawEllipse(x - 25, y + 34, 15, 15)
            self.icons["check"].paint(painter, x - 24, y + 35, 13, 13)
        font = option.font
        font.setPixelSize(15)
        font.setBold(True)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        amount = metrics.elidedText(amount, Qt.TextElideMode.ElideRight, (right - x) // 2)
        amount_x = right - metrics.horizontalAdvance(amount)
        painter.setPen(QColor("#f3f6fc"))
        painter.drawText(amount_x, y + 25, amount)
        font.setPixelSize(13)
        painter.setFont(font)
        painter.drawText(x, y + 24, QFontMetrics(font).elidedText(title, Qt.TextElideMode.ElideRight, max(0, amount_x - x - 8)))
        font.setPixelSize(11)
        font.setBold(False)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        badge_x = right - metrics.horizontalAdvance(state)
        painter.setPen(QColor("#a6b2c6" if selected else "#99a3b6"))
        painter.drawText(x, y + 44, metrics.elidedText(subtitle, Qt.TextElideMode.ElideRight, max(0, badge_x - x - 10)))
        painter.setPen(QColor({"使用中": "#70dfb5", "合计": "#efbf72", "快照": "#efbf72"}.get(state, "#a0adc2")))
        painter.drawText(badge_x, y + 44, state)
        painter.restore()


class QuotaPicker(QWidget):
    selected = Signal(object)
    manualRequested = Signal()

    def __init__(self, model: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.model = model
        self.records: list[dict[str, Any]] = []
        self.visible_records: list[dict[str, Any]] = []
        self._search_text: list[str] = []
        self.setObjectName("quotaPicker")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        theme.style_widget(
            self,
            f"#quotaPicker {{background:#101217;border:1px solid #323946;border-radius:{ui_px(15)}px;}}"
            "QLineEdit {background:#181b22;color:#f1f4fa;border:1px solid #2c313c;"
            f"border-radius:{ui_px(8)}px;padding:{ui_px(8)}px {ui_px(10)}px;font-size:13px;selection-background-color:#315580;}}"
            "QLineEdit:focus{border-color:#779fe6;}"
            "QListWidget {background:transparent;border:none;outline:none;}"
            "QScrollBar:vertical {background:transparent;width:8px;margin:2px 0;padding:0;border:none;}"
            "QScrollBar::handle:vertical {background:#414a5b;border-radius:3px;min-height:26px;margin:0 1px;border:none;}"
            "QScrollBar::handle:vertical:hover {background:#59647a;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {height:0;border:none;}"
            "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical {background:transparent;}",
            light=True,
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(ui_px(20), ui_px(19), ui_px(20), ui_px(18))
        layout.setSpacing(ui_px(10))
        heading = QHBoxLayout()
        title = _label("选择额度")
        theme.style_widget(title, "font-size:16px;font-weight:700;color:#f1f4fa;background:transparent;", light=True)
        heading.addWidget(title, 1)
        self.cancel = quota_button("", role="tab")
        self.cancel.setFixedWidth(ui_px(34))
        self.cancel.setIcon(_glyph("close", "#b2bed0"))
        self.cancel.setAccessibleName("收起额度选择")
        self.cancel.setToolTip("收起")
        heading.addWidget(self.cancel)
        layout.addLayout(heading)
        self._partial = False
        self.context = _label(f"模型   {model}" if model else "当前提供商未指定模型", "#9eaec7")
        self.context.setMaximumHeight(ui_px(38))
        self.context.setMinimumWidth(1)
        self.context.setToolTip(model)
        layout.addWidget(self.context)
        self.search = QLineEdit()
        self.search.setAccessibleName("搜索额度")
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索模型、券名、尾号或金额")
        self.search.addAction(_glyph("search", "#8998b1"), QLineEdit.ActionPosition.LeadingPosition).setEnabled(False)
        layout.addWidget(self.search)
        segment = QWidget()
        segment.setObjectName("quotaTabs")
        theme.style_widget(segment, f"#quotaTabs {{ background:#1a1d25; border-radius:{ui_px(9)}px; }}", light=True)
        tabs = QHBoxLayout(segment)
        tabs.setContentsMargins(ui_px(3), ui_px(3), ui_px(3), ui_px(3))
        tabs.setSpacing(ui_px(2))
        self.group = QButtonGroup(self)
        for name in ("全部", "账户", "密钥", "套餐与券"):
            tab = quota_button(name, role="tab")
            tab.setCheckable(True)
            self.group.addButton(tab)
            tab.setChecked(name == "全部")
            tabs.addWidget(tab, 1)
        self.segment = segment
        layout.addWidget(segment)
        self.summary = _label("")
        tools = QHBoxLayout()
        tools.addWidget(self.summary, 1)
        self.matched = quota_button("只看匹配", role="tab")
        set_ui_height(self.matched, 26)
        self.matched.setCheckable(True)
        self.matched.toggled.connect(self._filter_changed)
        tools.addWidget(self.matched)
        layout.addLayout(tools)
        self.expand = quota_button("查看全部", role="tab")
        self.expand.setCheckable(True)
        self.expand.toggled.connect(self._filter_changed)
        self.empty = _label("", "#a3afc3")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setMinimumHeight(ui_px(68))
        self.empty.hide()
        layout.addWidget(self.empty, 1)
        self.list = QListWidget()
        self.list.setAccessibleName("可选额度")
        self.list.setMouseTracking(True)
        self.list.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        self.list.setItemDelegate(_RecordDelegate(self.list))
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list.setMinimumHeight(ui_px(68))
        self.list.setUniformItemSizes(True)
        self.list.setTextElideMode(Qt.TextElideMode.ElideRight)
        layout.addWidget(self.list, 1)
        layout.addWidget(self.expand)
        divider = QWidget()
        divider.setFixedHeight(1)
        theme.style_widget(divider, "background:#2a2e37;", light=True)
        layout.addWidget(divider)
        self.manual_space = QWidget()
        self.manual_space.hide()
        layout.addWidget(self.manual_space, 1)
        self.help = _label("")
        self.help.setMaximumHeight(ui_px(76))
        layout.addWidget(self.help)
        self.manual = quota_button("返回列表")
        self.manual.setIcon(_glyph("edit", "#b2bed0"))
        set_ui_height(self.manual, 39)
        self.manual.setCheckable(True)
        self.manual.hide()
        self.manual_title = _label("录入当前额度", "#e2e8f3")
        self.manual_title.hide()
        layout.insertWidget(layout.indexOf(self.manual_space), self.manual_title)
        self.input = QLineEdit()
        self.input.setPlaceholderText("例如 ¥21.93、$10、1.2M tok、120 次")
        self.input.setAccessibleName("手动额度")
        self.input.setMaxLength(72)
        self.input.hide()
        layout.insertWidget(layout.indexOf(self.manual_space), self.input)
        self.error = _label("", "#ffa1a1")
        self.error.hide()
        layout.insertWidget(layout.indexOf(self.manual_space), self.error)
        self.save = quota_button("确认使用", role="primary")
        set_ui_height(self.save, 39)
        self.save.setEnabled(False)
        actions = QHBoxLayout()
        actions.addWidget(self.manual)
        actions.addWidget(self.save, 1)
        layout.addLayout(actions)
        self.search.textChanged.connect(self._filter_changed)
        self.group.buttonClicked.connect(self._filter_changed)
        self.list.currentRowChanged.connect(self._picked)
        self.manual.toggled.connect(self._manual_changed)
        self.cancel.clicked.connect(self.hide)

    def reset(self) -> None:
        self.populate([])
        self.expand.setChecked(False)
        self.search.clear()
        self.matched.setChecked(False)
        self.group.buttons()[0].setChecked(True)

    def populate(self, candidates: list[dict[str, Any]]) -> None:
        self.manual.setChecked(False)
        self.input.clear()
        self._partial = any(c.get("partialResults") for c in candidates)
        self.context.setText("仅显示部分结果，请在控制台缩小范围后重试" if self._partial else f"模型   {self.model}")
        self.records = sorted(candidates, key=lambda c: rank_candidate(c, self.model))
        self._search_text = [
            " ".join((candidate_description(c), str(c.get("headline")), str(c.get("label")),
                      str(c.get("jsonPath") or ""), category(c))).casefold()
            for c in self.records
        ]
        self._filter_changed()
        if not self.expand.isChecked() and not self._partial:
            current = [c for c in self.records if (c.get("meta") or {}).get("inUse")
                       and c["meta"].get("models") and matches_model(c, self.model) and c.get("mode") != "sum"]
            if len(current) == 1 and current[0] in self.visible_records:
                self.list.setCurrentRow(self.visible_records.index(current[0]))

    def _filter_changed(self, *args: Any) -> None:
        expanded = self.expand.isChecked()
        terms = self.search.text().casefold().split()
        current_filter = self.group.checkedButton().text()
        self.visible_records = [
            c for c, text in zip(self.records, self._search_text)
            if (current_filter == "全部" or category(c) == current_filter) and all(term in text for term in terms)
            and (not self.matched.isChecked() or matches_model(c, self.model))
        ]
        if not expanded:
            self.visible_records = quick_choices(self.records, self.model)
        self._sync_mode()
        self.list.blockSignals(True)
        self.list.clear()
        match_count = 0
        for c in self.visible_records:
            match_count += int(matches_model(c, self.model))
            title, desc, badge, icon = _row_content(c, self.model)
            if not expanded and badge == "可刷新":
                badge = ""
            amount = str(c.get("headline") or "")
            item = QListWidgetItem(f"{title}  {amount}  {desc}  {badge}")
            item.setData(Qt.ItemDataRole.UserRole, [title, desc, badge, icon, amount])
            item.setToolTip(item.text() + "\n" + candidate_description(c))
            self.list.addItem(item)
        self.list.setCurrentRow(-1)
        self.list.blockSignals(False)
        self.list.scrollToTop()
        count = len(self.visible_records)
        if count:
            self.summary.setText(f"{count} 项额度   ·   {match_count} 项匹配模型" if self.model else f"{count} 项额度")
        elif not self.records:
            self.summary.setText("请打开费用、密钥或套餐页面，再点击「重新识别」。")
        elif self.matched.isChecked():
            self.summary.setText("暂无匹配，取消「只看匹配」可查看其他额度。")
        elif current_filter == "密钥":
            self.summary.setText("没有匹配的密钥额度。请在控制台核对密钥限额。")
        else:
            self.summary.setText("未找到匹配项，请切换分类或清空搜索。")
        if not self.manual.isChecked():
            self.empty.setVisible(not count)
            self.list.setVisible(bool(count))
            if not count:
                self.empty.setText(self.summary.text())
                self.summary.setText("没有可选额度")
            self._picked(-1)

    def _sync_mode(self) -> None:
        manual = self.manual.isChecked()
        expanded = self.expand.isChecked() and not manual
        self.manual_space.setVisible(manual)
        self.manual_title.setVisible(manual)
        self.input.setVisible(manual)
        self.manual.setVisible(manual)
        self.list.setVisible(not manual and bool(self.visible_records))
        self.empty.setVisible(not manual and not self.visible_records)
        self.summary.setVisible(expanded)
        self.search.setVisible(expanded)
        self.segment.setVisible(expanded)
        self.matched.setVisible(expanded and bool(self.model))
        self.expand.setVisible(not manual and (expanded or len(self.records) > len(self.visible_records)))
        action = "查看已识别的" if self._partial else "查看全部"
        self.expand.setText("返回常用额度" if expanded else f"{action} {len(self.records)} 项 ›")
        self.context.setVisible(not manual and (self._partial or bool(self.model)))
        self.fit_panel()

    def fit_panel(self) -> None:
        """Keep the confirmation button close to the list, scrolling only the records."""
        height = ui_px(310) if self.manual.isChecked() else (
            ui_px(714) if self.expand.isChecked() else ui_px(247) + max(1, len(self.visible_records)) * ui_px(65)
        )
        area = self.parentWidget()
        if area is not None:
            height = min(height, max(ui_px(260), area.height() - ui_px(32)))
        self.setMaximumHeight(height)
        self.setMinimumHeight(min(height, ui_px(410) if self.expand.isChecked() else ui_px(270)))

    def _manual_changed(self, on: bool) -> None:
        self._sync_mode()
        self.list.setCurrentRow(-1)
        self._picked(-1)
        if on:
            self.input.setFocus()
            self.manualRequested.emit()

    def _picked(self, row: int) -> None:
        self.error.hide()
        self.save.setEnabled(False)
        self.save.setText("确认使用")
        self.help.setText("点选一项，确认后会显示在额度面板。" if self.visible_records else "也可从「更多」手动录入。")
        self.help.setToolTip("")
        self.selected.emit(self.visible_records[row] if 0 <= row < len(self.visible_records) else None)
