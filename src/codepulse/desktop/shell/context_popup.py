"""Context meter details and cache breakdown popup."""
from __future__ import annotations

import math

from codepulse.token_display import compact_count as tokens_text

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPainterPath
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from codepulse.compact.budget import ContextPressure, evaluate_context_pressure
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.font_catalog import UI_FONT_STACK_CSS

from codepulse.desktop.shell.panel_controls import _CountPill, _SegmentedBar, _Swatch, window_source_label
from codepulse.desktop.shell.context_budget import _allocate_largest_remainder


class ContextPopup(QWidget):
    """上下文窗口分解浮层卡片（对标现代上下文明细视图）。

    卡片自己接住鼠标：读数可圈选复制，点在卡面上不会收起；只有点外面、
    按 Esc 或再点一次圆环才收。
    """

    RADIUS = 14
    TAIL = 0
    CARD_WIDTH = 296
    EDGE_MARGIN = 8
    TITLE_PX = 12
    USAGE_PX = 13
    FRACTION_PX = 12
    ROW_PX = 11
    COMPACT_ROW_PX = 10.5

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("_codepulseDeferredTheme", True)
        self.setProperty("_codepulseStandaloneStyle", True)
        self._style_key = None
        # 卡片是「可读、可圈选」的：鼠标事件必须落在卡面上，文字才能选中复制。
        # 以前这里设了 `WA_TransparentForMouseEvents`，点卡片的那一下会穿透到
        # 下面的对话区，钉住态的应用级过滤器把它当「点外面」直接收掉——用户
        # 看到的就是「点弹窗，弹窗消失」。
        self.setVisible(False)
        self._tip_x = 0
        self._model_note_full = ""
        self.setFixedWidth(self._target_card_width())

        root = QVBoxLayout(self)
        root.setContentsMargins(15, 12, 15, 13)
        root.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self._title = QLabel("上下文窗口", self)
        #: 标题右侧的「已压缩 N 次」；没压缩过就不显示。
        self._compact_pill = _CountPill(self)
        title_row.addWidget(self._title)
        title_row.addStretch(1)
        title_row.addWidget(self._compact_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(title_row)
        self._model_note = QLabel(self)
        self._model_note.hide()
        root.addWidget(self._model_note)

        summary = QHBoxLayout()
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setSpacing(8)
        self.usage = QLabel("", self)
        self.usage.setTextFormat(Qt.TextFormat.PlainText)
        self._fraction = QLabel("", self)
        self._fraction.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        summary.addWidget(self.usage, 1)
        summary.addWidget(self._fraction)
        root.addLayout(summary)

        self._main_bar = _SegmentedBar(self, height=7)
        root.addWidget(self._main_bar)

        budget_row = QHBoxLayout()
        self._threshold = QLabel(self)
        self._headroom = QLabel(self)
        self._headroom_tone = "muted"
        budget_row.addWidget(self._threshold)
        budget_row.addStretch(1)
        budget_row.addWidget(self._headroom)
        root.addLayout(budget_row)

        self._rows_box = QVBoxLayout()
        self._rows_box.setContentsMargins(0, 2, 0, 0)
        self._rows_box.setSpacing(5)
        root.addLayout(self._rows_box)

        self._cache_divider = QFrame(self)
        self._cache_divider.setFixedHeight(1)
        root.addWidget(self._cache_divider)

        cache_header = QHBoxLayout()
        self._cache_title = QLabel(self)
        self._cache_total = QLabel(self)
        cache_header.addWidget(self._cache_title)
        cache_header.addStretch(1)
        cache_header.addWidget(self._cache_total)
        root.addLayout(cache_header)
        self._cache_bar = _SegmentedBar(self, height=5)
        root.addWidget(self._cache_bar)

        self._cache_rows_box = QVBoxLayout()
        self._cache_rows_box.setContentsMargins(0, 2, 0, 0)
        self._cache_rows_box.setSpacing(5)
        root.addLayout(self._cache_rows_box)

        self._row_widgets: list[QWidget] = []
        self._sub_containers: list[QWidget] = []
        self._cache_widgets: list[QWidget] = []
        self._expanded_groups: set[str] = set()
        self._last_anchor: QPoint | None = None
        self._sync_ink()
        for label in (self._title, self._model_note, self.usage, self._fraction,
                      self._threshold, self._headroom, self._cache_title, self._cache_total):
            label.setTextFormat(Qt.TextFormat.PlainText)
            self._selectable(label)
        from codepulse.desktop.theme.desktop_scaling import mark_deferred_typography
        mark_deferred_typography(self)

    @staticmethod
    def _selectable(label: QLabel) -> QLabel:
        """让卡片上的读数能像普通文本一样圈选复制。"""
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _clear_box(self, box: QVBoxLayout, store: list[QWidget]) -> None:
        while store:
            w = store.pop()
            box.removeWidget(w)
            w.hide()
            w.setParent(None)
            w.deleteLater()

    @staticmethod
    def _tabular_font(size: float, weight: int = 500):
        """界面字体 + 等宽数字，与「会话统计」卡的数值列同款。"""
        font = typography.control_font(size)
        typography.apply_font_weight(font, weight)
        try:
            font.setFeature(font.Tag.fromString("tnum"), 1)
        except Exception:
            pass
        return font

    def _pct_column_width(self) -> int:
        pct_fm = QFontMetricsF(self._tabular_font(self.ROW_PX, 500))
        # 为 "100.0%" 在 Google Sans Code 等偏宽等宽/混合字体下按真实字体度量留出余量，
        # 避免右对齐百分比末尾 `%` 被固定列宽裁掉右侧几像素。
        return max(
            48,
            math.ceil(max(pct_fm.horizontalAdvance("100.0%"), pct_fm.boundingRect("100.0%").width())) + 6,
        )

    def _make_chevron(self, expanded: bool, parent: QWidget) -> QWidget:
        from codepulse.desktop.theme.desktop_ui import draw_chevron

        class _GroupChevron(QWidget):
            def __init__(self, is_open: bool, owner: QWidget):
                super().__init__(owner)
                self._open = is_open
                self.setFixedSize(12, 16)
                self.setCursor(Qt.CursorShape.PointingHandCursor)

            def set_open(self, is_open: bool) -> None:
                self._open = is_open
                self.update()

            def paintEvent(self, _event):
                with QPainter(self) as painter:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    draw_chevron(
                        painter,
                        QPointF(self.width() / 2.0, self.height() / 2.0),
                        size=2.6,
                        color=theme.token_color("muted"),
                        direction="down" if self._open else "right",
                    )

        return _GroupChevron(expanded, parent)

    def _make_metric_row(
        self,
        name: str,
        tokens: int,
        pct: float,
        colour: str,
        *,
        is_remaining: bool = False,
        dot_round: bool = False,
        show_tokens: bool = True,
        expandable: bool = False,
        expanded: bool = False,
        on_toggle=None,
        indent: int = 0,
        compact: bool = False,
    ) -> QWidget:
        if expandable:
            class _ExpandableRow(QWidget):
                def __init__(self, parent_popup):
                    super().__init__(parent_popup)
                    self._press_pos = None
                    self._on_toggle = None

                def mousePressEvent(self, event):
                    if event.button() == Qt.MouseButton.LeftButton:
                        self._press_pos = event.globalPosition().toPoint()
                        event.accept()
                        return
                    super().mousePressEvent(event)

                def mouseReleaseEvent(self, event):
                    if event.button() == Qt.MouseButton.LeftButton:
                        start = self._press_pos
                        self._press_pos = None
                        if (
                            start is not None
                            and callable(self._on_toggle)
                            and (event.globalPosition().toPoint() - start).manhattanLength() < 4
                            and not any(child.hasSelectedText() for child in self.findChildren(QLabel))
                        ):
                            self._on_toggle()
                        event.accept()
                        return
                    super().mouseReleaseEvent(event)

            row = _ExpandableRow(self)
        else:
            row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(indent, 0, 0, 0)
        layout.setSpacing(8)

        swatch_size = 8 if compact else _Swatch.SIZE
        swatch = _Swatch(
            "#323642" if (is_remaining and theme.is_dark()) else ("#E4E4E7" if is_remaining else colour),
            size=swatch_size,
            dot=dot_round,
            parent=row,
        )
        layout.addWidget(swatch, 0, Qt.AlignmentFlag.AlignVCenter)

        ink = theme.token("ink")
        muted = theme.token("muted")
        font_css = UI_FONT_STACK_CSS

        name_colour = muted
        name_size = self.COMPACT_ROW_PX if compact else self.ROW_PX
        lbl = QLabel(name, row)
        theme.apply_stylesheet(
            lbl,
            f"background:transparent; border:none; color:{name_colour}; font-size:{name_size}px;"
            f" font-weight:400; font-family:{font_css};",
        )
        self._selectable(lbl)

        chevron = None
        if expandable:
            name_wrap = QWidget(row)
            name_layout = QHBoxLayout(name_wrap)
            name_layout.setContentsMargins(0, 0, 0, 0)
            name_layout.setSpacing(4)
            name_layout.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)
            chevron = self._make_chevron(expanded, name_wrap)
            name_layout.addWidget(chevron, 0, Qt.AlignmentFlag.AlignVCenter)
            name_layout.addStretch(1)
            layout.addWidget(name_wrap, 1)
            row.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            layout.addWidget(lbl, 1)

        if show_tokens:
            tok_size = self.COMPACT_ROW_PX if compact else self.ROW_PX
            tok = QLabel(tokens_text(tokens), row)
            tok.setToolTip(f"{tokens:,} tokens")
            tok.setFont(self._tabular_font(tok_size, 400))
            tok.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            theme.apply_stylesheet(
                tok,
                f"background:transparent; border:none; color:{muted}; font-size:{tok_size}px;"
                f" font-weight:400; font-family:{font_css};",
            )
            layout.addWidget(self._selectable(tok))

        pct_size = self.COMPACT_ROW_PX if compact else self.ROW_PX
        pct_lbl = QLabel(f"{pct:.1f}%", row)
        pct_lbl.setFont(self._tabular_font(pct_size, 500))
        pct_lbl.setFixedWidth(self._pct_column_width())
        pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        theme.apply_stylesheet(
            pct_lbl,
            f"background:transparent; border:none; color:{ink}; font-size:{pct_size}px;"
            f" font-weight:500; font-family:{font_css};",
        )
        layout.addWidget(self._selectable(pct_lbl))

        if expandable:
            row._chevron = chevron
            row._on_toggle = on_toggle

            class _ChildClickFilter(QObject):
                def eventFilter(self, _watched, event):
                    etype = event.type()
                    if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                        row._press_pos = event.globalPosition().toPoint()
                    elif etype == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                        start = row._press_pos
                        row._press_pos = None
                        if (
                            start is not None
                            and callable(row._on_toggle)
                            and (event.globalPosition().toPoint() - start).manhattanLength() < 4
                            and not any(child.hasSelectedText() for child in row.findChildren(QLabel))
                        ):
                            row._on_toggle()
                    return False

            filt = _ChildClickFilter(row)
            row._click_filter = filt
            for target in row.findChildren(QWidget):
                target.installEventFilter(filt)
        return row

    def _toggle_group(self, name: str, sub_box: QWidget, chevron: QWidget | None) -> None:
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self):
            if name in self._expanded_groups:
                self._expanded_groups.remove(name)
                sub_box.hide()
                if chevron is not None and hasattr(chevron, "set_open"):
                    chevron.set_open(False)
            else:
                self._expanded_groups.add(name)
                sub_box.show()
                if chevron is not None and hasattr(chevron, "set_open"):
                    chevron.set_open(True)
            self._relayout_after_rebuild()
            if self._last_anchor is not None and self.isVisible():
                self.show_at(self._last_anchor)

    def _set_budget_detail(self, pressure: ContextPressure, show_usage: bool, auto_compact: bool) -> None:
        used, window, threshold = pressure.used, pressure.window_tokens, pressure.threshold
        self._main_bar.marker = threshold / window if not pressure.is_overflow else 0.0
        # 低占用时仅保留刻度。临近阈值才展开提示，避免和整窗剩余空间混淆。
        near_limit = threshold > 0 and used >= threshold * 0.8
        self._threshold.setVisible(near_limit)
        self._headroom.setVisible(near_limit or pressure.is_overflow)
        limit = tokens_text(threshold) if show_usage else f"{threshold / window:.1%}"
        self._threshold.setText(f"压缩阈值 {limit}")
        lines = [f"{used:,} / {window:,} tokens"] if show_usage else []
        if threshold:
            lines.append(f"压缩阈值 {threshold:,} tokens" if show_usage else self._threshold.text())
            if show_usage:
                lines.append(f"输出及安全预留 {max(0, window - threshold):,} tokens")
        self._headroom_tone = "muted"
        if pressure.is_overflow:
            excess = f" {tokens_text(pressure.overflow_tokens)}" if show_usage else ""
            detail = f"超出窗口{excess}"
            lines.append("下方分类占比按已用量计算")
            self._headroom_tone = "danger"
        elif not auto_compact:
            detail = "自动压缩已关闭"
        elif not threshold:
            detail = ""
        elif used >= threshold:
            detail = "已达压缩阈值"
            self._headroom_tone = "warning"
        else:
            gap = tokens_text(threshold - used) if show_usage else f"{(threshold - used) / window:.1%}"
            detail = f"距阈值还有 {gap}"
        self._headroom.setText(detail)
        if detail:
            if show_usage and auto_compact and used < threshold:
                lines.append(f"距阈值还有 {threshold - used:,} tokens")
            else:
                lines.append(detail)
        hint = "\n".join(lines)
        for widget in (self._fraction, self._main_bar, self._headroom, self._threshold):
            widget.setToolTip(hint)
        self._main_bar.setAccessibleDescription(hint)

    def set_values(
        self,
        used: int,
        window_tokens: int,
        threshold: int,
        hit: int,
        show_usage: bool = True,
        *,
        breakdown=None,
        cache_stats=None,
        compactions: int = 0,
        basis: str = "",
        window_source: str = "",
        previous_model: str = "",
        target_window: int = 0,
        cache_estimated: bool = False,
        auto_compact: bool = True,
    ) -> None:
        used = max(0, int(used))
        window_tokens = max(1, int(window_tokens))
        pressure = evaluate_context_pressure(used, window_tokens, threshold)
        # 次数即本会话真正生效过的压缩次数（见 ContextManager.acompact）。
        self.setFixedWidth(self._target_card_width())
        self._compact_pill.set_count(int(compactions or 0))
        source = window_source_label(window_source) if window_source else ""
        explanation = " · ".join(part for part in (basis, source) if part)
        if explanation:
            explanation += "\n上限以服务商为准"
        self._title.setToolTip(explanation)
        self._title.setAccessibleDescription(explanation)
        self._model_note_full = ""
        self._model_note.clear()
        self._model_note.setToolTip("")
        self._model_note.setVisible(bool(previous_model))
        if previous_model:
            target = f" {tokens_text(target_window)}" if show_usage and target_window else ""
            self._model_note_full = f"上次请求 {previous_model}  →  已选模型{target}"
            self._sync_model_note_elide()
            self._model_note.setToolTip(self._model_note_full)
        self._set_budget_detail(pressure, show_usage, auto_compact)
        self._sync_ink()

        if used <= 0:
            self.usage.setText("上下文尚未使用")
            self._fraction.setText(tokens_text(window_tokens) if show_usage else "")
        else:
            # 容量表百分比严格限制在 0.0%–100.0%，杜绝任何极端路径出现 >100% 数值。
            used_tenths = min(1000, round(used * 1000 / window_tokens))
            self.usage.setText(f"已使用 {used_tenths / 10:.1f}%")
            self._fraction.setText(
                f"{tokens_text(used)} / {tokens_text(window_tokens)}" if show_usage else ""
            )

        if breakdown is None:
            breakdown = [
                ("上下文消息", used, "#2563eb", False, []),
                ("剩余空间", max(0, window_tokens - used), "", True, []),
            ] if used > 0 else [("剩余空间", window_tokens, "", True, [])]

        self._clear_box(self._rows_box, self._row_widgets)
        self._clear_box(self._rows_box, self._sub_containers)
        normalised = [
            (entry[0], entry[1], entry[2], entry[3], list(entry[4]) if len(entry) > 4 else [])
            for entry in breakdown
        ]
        # 极端情况下 used > window_tokens 时隐藏「剩余空间 0 / 0.0%」，各已用分类严格归一化至 100.0%。
        visible_rows = [
            (name, tokens, colour, is_rem, children)
            for name, tokens, colour, is_rem, children in normalised
            if (not is_rem and tokens > 0) or (is_rem and not pressure.is_overflow)
        ]
        used_items = [i for i, (_, _, _, is_rem, _) in enumerate(visible_rows) if not is_rem]
        used_sum = sum(visible_rows[i][1] for i in used_items)
        if used <= 0:
            row_tenths = [1000 if visible_rows[i][3] else 0 for i in range(len(visible_rows))]
        elif pressure.is_overflow:
            used_pct_alloc = _allocate_largest_remainder(
                1000, [visible_rows[i][1] for i in used_items]
            ) if used_sum > 0 else [0] * len(used_items)
            alloc_iter = iter(used_pct_alloc)
            row_tenths = [0 if visible_rows[i][3] else next(alloc_iter) for i in range(len(visible_rows))]
        else:
            header_tenths = min(1000, round(used * 1000 / window_tokens))
            used_pct_alloc = _allocate_largest_remainder(
                header_tenths, [visible_rows[i][1] for i in used_items]
            ) if used_sum > 0 else [0] * len(used_items)
            alloc_iter = iter(used_pct_alloc)
            row_tenths = []
            for i in range(len(visible_rows)):
                if visible_rows[i][3]:
                    row_tenths.append(max(0, 1000 - header_tenths))
                else:
                    row_tenths.append(next(alloc_iter))

        seg_denom = float(used_sum if (pressure.is_overflow and used_sum > 0) else window_tokens)
        segments: list[tuple[float, QColor]] = []
        for idx, (name, tokens, colour, is_rem, children) in enumerate(visible_rows):
            pct = row_tenths[idx] / 10.0
            if not is_rem and tokens > 0 and seg_denom > 0:
                segments.append((tokens / seg_denom, QColor(colour)))
            has_children = bool(children) and not is_rem
            expanded = has_children and (name in self._expanded_groups)

            sub_box = None
            if has_children:
                sub_box = QWidget(self)
                sub_layout = QVBoxLayout(sub_box)
                sub_layout.setContentsMargins(0, 0, 0, 2)
                sub_layout.setSpacing(5)
                child_tenths = _allocate_largest_remainder(
                    row_tenths[idx], [c_tok for _, c_tok, _ in children]
                )
                for c_idx, (c_name, c_tokens, c_colour) in enumerate(children):
                    c_row = self._make_metric_row(
                        c_name,
                        c_tokens,
                        child_tenths[c_idx] / 10.0,
                        c_colour,
                        dot_round=True,
                        show_tokens=show_usage,
                        indent=14,
                        compact=True,
                    )
                    sub_layout.addWidget(c_row)
                sub_box.setVisible(expanded)

            w = self._make_metric_row(
                name,
                tokens,
                pct,
                colour,
                is_remaining=is_rem,
                show_tokens=show_usage,
                expandable=has_children,
                expanded=expanded,
            )
            if has_children and sub_box is not None:
                chevron = getattr(w, "_chevron", None)
                w._on_toggle = lambda group_name=name, box=sub_box, chev=chevron: self._toggle_group(
                    group_name, box, chev
                )

            self._rows_box.addWidget(w)
            self._row_widgets.append(w)
            if sub_box is not None:
                self._rows_box.addWidget(sub_box)
                self._sub_containers.append(sub_box)
        self._main_bar.set_segments(segments)

        self._clear_box(self._cache_rows_box, self._cache_widgets)
        total_cache_io = sum(t for _, t, _ in cache_stats) if cache_stats and show_usage else 0
        has_cache = total_cache_io > 0
        for widget in (self._cache_divider, self._cache_title, self._cache_total, self._cache_bar):
            widget.setVisible(has_cache)
        if has_cache:
            self._cache_title.setText("输入构成 · 估算" if cache_estimated else "上次请求输入")
            self._cache_total.setText(tokens_text(total_cache_io))
            self._cache_total.setToolTip(f"{total_cache_io:,} tokens · 按本次输入计算")
            c_tenths = _allocate_largest_remainder(1000, [t for _, t, _ in cache_stats])
            c_segs: list[tuple[float, QColor]] = []
            for idx, (name, tokens, colour) in enumerate(cache_stats):
                pct = c_tenths[idx] / 10.0
                if tokens > 0:
                    c_segs.append((tokens / total_cache_io, QColor(colour)))
                w = self._make_metric_row(name, tokens, pct, colour, dot_round=True, show_tokens=True)
                self._cache_rows_box.addWidget(w)
                self._cache_widgets.append(w)
            self._cache_bar.set_segments(c_segs)
        else:
            self._cache_total.clear()
            self._cache_total.setToolTip("")
            self._cache_bar.set_segments([])

        self._relayout_after_rebuild()

    def _relayout_after_rebuild(self) -> None:
        """重建行之后先让新行真正「可见」，再量卡片尺寸。"""
        for widget in (*self._row_widgets, *self._cache_widgets):
            widget.show()
        for sub_box in self._sub_containers:
            for child in sub_box.findChildren(QWidget):
                child.show()
        layout = self.layout()
        if layout is not None:
            layout.activate()
        self.adjustSize()

    def _conversation_bounds(self) -> QRect | None:
        """返回对话区域在父控件坐标系内的矩形；无独立对话区时退回父控件矩形。"""
        from codepulse.desktop.theme.desktop_popup import conversation_bounds_widget

        window = self.parentWidget()
        if window is None:
            return None
        pane = conversation_bounds_widget(window)
        if pane is not None and pane is not window:
            pane_rect = QRect(pane.mapTo(window, QPoint(0, 0)), pane.size())
            overlap = window.rect().intersected(pane_rect)
            if overlap.width() >= 120 and overlap.height() >= 120:
                return overlap
        return window.rect()

    def _target_card_width(self) -> int:
        desired = typography.ui_px(self.CARD_WIDTH)
        bounds = self._conversation_bounds()
        if bounds is None or bounds.width() <= 0:
            return desired
        avail = max(1, bounds.width() - 2 * self.EDGE_MARGIN)
        if avail >= desired:
            return desired
        # 优先按对话列可用宽度收窄，避免放大字号或拉窄聊天列时卡片溢出到侧栏/工作区。
        min_hint = self.minimumSizeHint().width() if self.layout() is not None else 0
        floor = max(1, min(desired, min_hint)) if min_hint > 0 else 1
        return min(desired, max(floor, avail))

    def _sync_model_note_elide(self) -> None:
        if not self._model_note_full:
            return
        self._model_note.setText(self._model_note.fontMetrics().elidedText(
            self._model_note_full, Qt.TextElideMode.ElideMiddle, max(1, self.width() - 32)
        ))

    def sync_width(self) -> bool:
        target = self._target_card_width()
        if self.width() == target:
            return False
        self.setFixedWidth(target)
        self._sync_model_note_elide()
        self._relayout_after_rebuild()
        return True

    def refresh_typography(self) -> None:
        self._sync_ink()
        self.sync_width()
        if self._last_anchor is not None and self.isVisible():
            self.show_at(self._last_anchor)

    def show_at(self, anchor: QPoint) -> None:
        self._last_anchor = QPoint(anchor)
        self.sync_width()
        self.adjustSize()
        self._sync_ink()
        bounds = self._conversation_bounds()
        x = anchor.x() - self.width() // 2
        y = anchor.y() - self.height() - 10
        if bounds is not None:
            pad = self.EDGE_MARGIN
            min_x = bounds.left() + pad
            max_x = bounds.right() + 1 - self.width() - pad
            x = min_x if max_x < min_x else max(min_x, min(x, max_x))
            min_y = bounds.top() + pad
            max_y = bounds.bottom() + 1 - self.height() - pad
            y = min_y if max_y < min_y else max(min_y, min(y, max_y))
        self.move(x, y)
        self._tip_x = max(11, min(self.width() - 11, anchor.x() - x))
        self.update()
        self.raise_()
        self.show()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        from codepulse.desktop.theme.desktop_scaling import sync_deferred_typography_on_show
        sync_deferred_typography_on_show(self)
        self._sync_ink()

    def _sync_ink(self) -> None:
        ink = theme.token("ink")
        muted = theme.token("muted")
        border = theme.token("border")
        headroom_color = theme.token(self._headroom_tone)
        font_css = UI_FONT_STACK_CSS
        key = (ink, muted, border, headroom_color, font_css, round(float(typography.ui_scale()), 3))
        if getattr(self, "_style_key", None) == key:
            return
        self._style_key = key

        def style(label: QLabel, size: int, weight: int, color: str) -> None:
            css_weight = typography.css_font_weight(weight)
            label.setFont(self._tabular_font(size, css_weight))
            theme.apply_stylesheet(
                label,
                f"background:transparent; border:none; color:{color}; font-size:{size}px;"
                f" font-weight:{css_weight}; font-family:{font_css};",
            )

        style(self._title, self.TITLE_PX, 500, ink)
        style(self._model_note, 11, 400, muted)
        style(self.usage, self.USAGE_PX, 700, ink)
        style(self._fraction, self.FRACTION_PX, 500, ink)
        style(self._threshold, 10, 400, muted)
        style(self._headroom, 10, 400, headroom_color)
        style(self._cache_title, 11, 500, ink)
        style(self._cache_total, 11, 500, ink)
        self._cache_divider.setStyleSheet(f"background:{border}; border:none;")
        # 胶囊的底色 / 字色在 paintEvent 里按 token 取，换主题后重画一次即可。
        self._compact_pill.update()

    def mousePressEvent(self, event):
        """卡面自己吃掉左键，空白处也不让点击穿透到下面的对话区。

        文字标签各自可圈选、会处理落在字上的按下；这里兜住标签之间的间距、
        色块和进度条。以前卡片对鼠标完全穿透，点在卡上的任何位置都会落到
        对话区，被钉住态的「点外面就收」过滤器当成外部点击。
        """
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            if theme.animation_enabled():
                path = QPainterPath()
                path.addRoundedRect(rect, self.RADIUS, self.RADIUS)
                theme.paint_animation_backdrop(self, painter, rect, self.RADIUS, path=path)
                theme.paint_surface(
                    painter, rect, self.RADIUS,
                    fill=theme.animation_surface_color(), border="border_strong",
                )
                return
            theme.paint_surface(painter, rect, self.RADIUS, fill=theme.token_color("sheet"), border="border")
