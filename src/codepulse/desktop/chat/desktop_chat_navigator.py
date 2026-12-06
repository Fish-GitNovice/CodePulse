"""Right-edge message outline rail and turn preview hover card."""
from __future__ import annotations

import math
import re
from datetime import datetime

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QFont, QFontMetrics, QFontMetricsF, QPainter
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, paint_popup_shadow, popup_card_border
from codepulse.stream_markdown import plain_response_labels


# 2026-10-24 用户要求：导航条整体缩小并再往右靠，打开右侧面板时不能压到
# 消息正文。滚动槽的可抓取宽度可能很宽（外观设置最大 32px），但可见把手
# 固定只占最右 5px + 2px 缝隙，所以按**把手**而不是整条滚槽来定位，
# 让导航条真正贴近右缘，同时与把手留出 4px 空隙。
NAV_RAIL_WIDTH = 24
NAV_RAIL_EDGE_GAP = 4
NAV_DASH_RIGHT_INSET = 0
NAV_ITEM_GAP = 12
NAV_DASH_W = 12
NAV_DASH_H = 2
NAV_DASH_HOVER_W = 15
NAV_DASH_ACTIVE_W = 18
NAV_CARD_WIDTH = 340
NAV_CARD_PAD_X = 16
NAV_CARD_PAD_Y = 14
NAV_CARD_SECTION_GAP = 6
NAV_CARD_FOOTER_GAP = 8
NAV_CARD_RADIUS = 14
NAV_TITLE_MAX_LINES = 2
NAV_SUMMARY_MAX_LINES = 3

_FENCE_MARKER_RE = re.compile(r"^[ \t]*(?:```|~~~)[^\r\n]*$", re.MULTILINE)


def _timestamp_moment(created_at):
    if created_at is None:
        return None
    try:
        return datetime.fromtimestamp(created_at)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def format_navigator_timestamp(created_at=None, clock="") -> str:
    """Format full date and time for the message navigator hover card."""
    moment = _timestamp_moment(created_at)
    if moment is not None:
        return f"{moment.year}年{moment.month}月{moment.day}日 {moment:%H:%M}"
    if clock and clock != "--:--":
        return clock
    return "时间未记录"


def _navigation_text(message) -> str:
    """One line for the outline; user prompts can span many Markdown lines."""
    if getattr(message, "is_dehydrated", False):
        return " ".join(message.plain_text().split()) or "（空消息）"
    if message.body is None:
        return "（空消息）"
    document = message.body.document()
    key = (document, document.revision())
    cached = getattr(message, "_navigation_text_cache", None)
    if cached is None or cached[0] != key:
        text = " ".join(message.body.toPlainText().split()) or "（空消息）"
        cached = message._navigation_text_cache = (key, text)
    return cached[1]


def _prompt_preview_text(message) -> str:
    """Display text for a user prompt entry, including image-only turns."""
    text = _navigation_text(message)
    if text == "（空消息）":
        images = getattr(message, "image_thumbnails", None)
        if images:
            return f"[图片 ×{len(images)}]" if len(images) > 1 else "[图片]"
    return text


def _clean_preview_source(raw: str) -> str:
    """Flatten raw Markdown prose (used only for sealed/deferred fallback blocks)."""
    if not raw or not raw.strip():
        return ""
    from codepulse.sessions import _preview_text

    labeled = plain_response_labels(raw)
    cleaned = _preview_text(labeled)
    if cleaned:
        return cleaned
    stripped = _FENCE_MARKER_RE.sub(" ", labeled)
    return " ".join(stripped.split())


def _message_plain_text(message) -> str:
    """Cached rendered plain text for an assistant row without re-parsing."""
    if getattr(message, "is_dehydrated", False):
        raw = message.plain_text().replace("\ufffc", " ")
        text = " ".join(raw.split())
        if not text:
            md_text = getattr(message, "_dehydrated_md_text", "") or getattr(message, "_md_text", "")
            if md_text and md_text.strip():
                text = _clean_preview_source(md_text)
        return text
    if message.body is None:
        return ""
    document = message.body.document()
    key = (document, document.revision())
    cached = getattr(message, "_plain_preview_cache", None)
    if cached is None or cached[0] != key:
        raw = message.body.toPlainText().replace("\ufffc", " ")
        text = " ".join(raw.split())
        if not text:
            md_text = getattr(message, "_md_text", "")
            if md_text and md_text.strip():
                text = _clean_preview_source(md_text)
        cached = message._plain_preview_cache = (key, text)
    return cached[1]


def _turn_preview_data(turn_messages, user_message) -> tuple[str, bool, str, bool]:
    """Return ``(summary, summary_muted, timestamp, is_active)`` for one turn."""
    assistants = [m for m in turn_messages
                  if m.role == "assistant" and not getattr(m, "literal", False)]

    timestamp = ""
    user_ts = getattr(user_message, "created_at", None)
    user_clock = getattr(user_message, "clock", "")
    if _timestamp_moment(user_ts) is not None:
        timestamp = format_navigator_timestamp(user_ts)
    elif user_clock and user_clock != "--:--":
        timestamp = format_navigator_timestamp(None, user_clock)
    else:
        assistant_ts = next(
            (m.created_at for m in assistants
             if _timestamp_moment(getattr(m, "created_at", None)) is not None),
            None,
        )
        if assistant_ts is not None:
            timestamp = format_navigator_timestamp(assistant_ts)
        else:
            clock = next((getattr(m, "clock", "") for m in assistants
                          if getattr(m, "clock", "") not in {"", "--:--"}), "")
            timestamp = format_navigator_timestamp(None, clock)

    is_active = bool(
        getattr(user_message, "pending_message", None) is not None
        or any(getattr(a, "_generating", False)
               or (getattr(a, "activity", None) is not None and a.activity.running)
               for a in assistants)
    )

    for a in reversed(assistants):
        text = _message_plain_text(a)
        if text:
            return text, False, timestamp, is_active

    # Fall back to pre-tool sealed prose without triggering ensure_history_details().
    for a in reversed(assistants):
        activity = getattr(a, "activity", None)
        if activity is None:
            continue
        if getattr(activity, "_runs", None):
            prose = "\n\n".join(run.get("text", "") for run in activity._runs if run.get("text", "").strip())
            cleaned = _clean_preview_source(prose)
            if cleaned:
                return cleaned, False, timestamp, is_active
        deferred = getattr(activity, "_deferred_stream", None)
        if deferred is not None:
            notices = deferred.adapter.notices
            prose = "\n\n".join(
                block.buf for block in deferred.state.blocks
                if block.kind == "text" and block.buf.strip()
                and notices.get(block.id, block.name) not in {"meta", "error", "command"}
            )
            cleaned = _clean_preview_source(prose)
            if cleaned:
                return cleaned, False, timestamp, is_active

    for a in reversed(assistants):
        stream_err = getattr(getattr(getattr(a, "stream", None), "state", None), "error", None)
        failure_card = getattr(a, "failure_card", None)
        if stream_err or (failure_card is not None and not failure_card.isHidden()):
            card_text = ""
            if failure_card is not None and hasattr(failure_card, "details"):
                card_text = " ".join(failure_card.details.text().split())
            if card_text:
                return card_text, True, timestamp, is_active
            err_msg = ""
            if isinstance(stream_err, dict):
                err_msg = " ".join(str(stream_err.get("message") or "").split())
            return (f"请求失败：{err_msg}" if err_msg else "请求失败"), True, timestamp, is_active
        activity = getattr(a, "activity", None)
        if getattr(a, "_generating", False) or (activity is not None and activity.running):
            phase = activity.phase_label.text().strip() if activity is not None else ""
            return (phase or "正在回复…"), True, timestamp, is_active
        if activity is not None:
            summary_toggle = getattr(activity, "summary_toggle", None)
            summary_text = summary_toggle.text().strip() if summary_toggle is not None else ""
            if summary_text:
                return summary_text, True, timestamp, is_active
            notice_label = getattr(activity, "_notices_label", None)
            if notice_label is not None and notice_label.text().strip():
                return " ".join(notice_label.text().split()), True, timestamp, is_active

    if getattr(user_message, "pending_message", None) is not None:
        return "等待模型响应…", True, timestamp, is_active
    return "暂无回复", True, timestamp, is_active


def _shape_clamped_lines(text: str, font: QFont, width: int, max_lines: int) -> list[str]:
    """Wrap *text* into at most *max_lines* lines within *width*, eliding overflow."""
    from codepulse.desktop.theme.desktop_tooltip import wrap_clamped_lines
    clean = " ".join((text or "").replace("\ufffc", " ").split())
    if not clean or max_lines <= 0:
        return []
    rows, _ = wrap_clamped_lines(clean, font, max(1, int(width)), max_lines=max_lines)
    return [row for row in rows if row]


class MessageHistoryCard(QWidget):
    """Rich turn preview card shown beside the right-edge navigator."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVisible(False)
        self.setProperty("codepulseAbsoluteTypography", True)
        self.setProperty("_codepulseHideOnFontScale", True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.index = -1
        self.turn_number = 0
        self.total = 0
        self.prompt_text = ""
        self.summary_text = ""
        self.position_text = ""
        self.time_text = ""
        self.title_lines: list[str] = []
        self.summary_lines: list[str] = []
        self._summary_muted = False
        self._active = -1
        self._title_font = ui.ui_font(14, 700)
        self._summary_font = ui.ui_font(13, 500)
        self._footer_font = ui.ui_font(12, 500)
        self._layout_metrics = (0, 0, 0, 0, 0, 0, 0, 0)

    def set_preview(self, index: int, prompt: str, summary: str = "", *,
                    turn_number: int | None = None, total: int | None = None,
                    timestamp: str = "", summary_muted: bool = False,
                    active: int = -1, font=None) -> None:
        del font  # Card typography stays on the interface UI scale.
        self.index = index
        self.turn_number = turn_number if turn_number is not None else index + 1
        self.total = total if total is not None else max(1, self.turn_number)
        self.prompt_text = prompt or "（空消息）"
        self.summary_text = summary or ""
        self.position_text = f"{self.turn_number} / {self.total}"
        self.time_text = timestamp or ""
        self._summary_muted = bool(summary_muted)
        self._active = active

        self._title_font = ui.ui_font(14, 700)
        self._summary_font = ui.ui_font(13, 500)
        self._footer_font = ui.ui_font(12, 500)

        margin = POPUP_MARGIN
        pad_x = typography.ui_px(NAV_CARD_PAD_X)
        pad_y = typography.ui_px(NAV_CARD_PAD_Y)
        gap_mid = typography.ui_px(NAV_CARD_SECTION_GAP)
        gap_foot = typography.ui_px(NAV_CARD_FOOTER_GAP)
        parent = self.parentWidget()
        max_w = typography.ui_px(NAV_CARD_WIDTH)
        width = min(max_w, max(1, parent.width() - NAV_RAIL_WIDTH - 24)) if parent else max_w
        content_w = max(1, width - 2 * (margin + pad_x))

        self.title_lines = (_shape_clamped_lines(self.prompt_text, self._title_font, content_w, NAV_TITLE_MAX_LINES)
                            or ["（空消息）"])
        self.summary_lines = _shape_clamped_lines(
            self.summary_text, self._summary_font, content_w, NAV_SUMMARY_MAX_LINES)

        title_metrics = QFontMetricsF(self._title_font)
        title_line_h = max(math.ceil(title_metrics.height()), round(self._title_font.pixelSize() * 1.38))
        summary_metrics = QFontMetricsF(self._summary_font)
        summary_line_h = max(math.ceil(summary_metrics.height()), round(self._summary_font.pixelSize() * 1.44))
        footer_metrics = QFontMetricsF(self._footer_font)
        footer_h = max(math.ceil(footer_metrics.height()), round(self._footer_font.pixelSize() * 1.35))

        title_h = len(self.title_lines) * title_line_h
        summary_h = len(self.summary_lines) * summary_line_h
        body_gap = gap_mid if summary_h else 0
        surface_h = 2 * pad_y + title_h + body_gap + summary_h + gap_foot + footer_h
        self._layout_metrics = (
            pad_x, pad_y, content_w, title_line_h, summary_line_h,
            body_gap, gap_foot, footer_h,
        )
        self.setAccessibleName(
            " · ".join(part for part in (self.prompt_text, self.summary_text, self.position_text, self.time_text) if part)
        )
        self.setFixedSize(width, 2 * margin + surface_h)
        self.update()

    def set_active(self, active: int) -> None:
        self._active = active

    def show_for(self, rail_rect: QRect) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        # 卡面右缘离导航栏 8px：x 按"窗口左上角"算，减掉自带的 POPUP_MARGIN
        # 透明投影环，卡面才不会被环推离导航栏一圈。
        x = rail_rect.left() - self.width() - 8 + POPUP_MARGIN
        y = rail_rect.center().y() - self.height() // 2
        max_x = max(0, parent.width() - self.width())
        max_y = max(0, parent.height() - self.height())
        self.move(max(0, min(x, max_x)), max(0, min(y, max_y)))
        self.show()
        self.raise_()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            surface = QRectF(self.rect()).adjusted(
                POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            # 悬浮卡的影子与其他浮层同一套分层画法（paint_popup_shadow 内部已按
            # 尺寸缓存成位图，动态壁纸模式下每帧只是贴图）——同一个界面读起来
            # 必须是同一种悬浮高度。
            paint_popup_shadow(painter, surface, NAV_CARD_RADIUS)
            if not theme.paint_animation_surface(self, painter, surface, NAV_CARD_RADIUS, backdrop=True):
                theme.paint_surface(painter, surface, NAV_CARD_RADIUS, fill=theme.token_color("sheet"),
                                    border=popup_card_border())
            pad_x, pad_y, content_w, title_line_h, summary_line_h, body_gap, gap_foot, footer_h = self._layout_metrics
            if content_w <= 0:
                return
            x = surface.left() + pad_x
            y = surface.top() + pad_y

            painter.setFont(self._title_font)
            painter.setPen(theme.token_color("ink"))
            for line in self.title_lines:
                typography.draw_text_centred(
                    painter, QRectF(x, y, content_w, title_line_h), line,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                )
                y += title_line_h

            if self.summary_lines:
                y += body_gap
                painter.setFont(self._summary_font)
                painter.setPen(theme.token_color("muted" if self._summary_muted else "ink_soft"))
                for line in self.summary_lines:
                    typography.draw_text_centred(
                        painter, QRectF(x, y, content_w, summary_line_h), line,
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    )
                    y += summary_line_h

            y += gap_foot
            footer_rect = QRectF(x, y, content_w, footer_h)
            painter.setFont(self._footer_font)
            painter.setPen(theme.token_color("muted"))
            left_text = self.position_text
            right_text = self.time_text
            if left_text and right_text:
                fm = QFontMetricsF(self._footer_font)
                gap = typography.ui_px(8)
                right_w = fm.horizontalAdvance(right_text)
                avail_left = content_w - right_w - gap
                if avail_left < fm.horizontalAdvance(left_text):
                    if avail_left >= fm.horizontalAdvance("1/1"):
                        left_text = QFontMetrics(self._footer_font).elidedText(
                            left_text, Qt.TextElideMode.ElideRight, max(1, int(avail_left)))
                    else:
                        left_w = fm.horizontalAdvance(left_text)
                        right_text = QFontMetrics(self._footer_font).elidedText(
                            right_text, Qt.TextElideMode.ElideLeft, max(1, int(content_w - left_w - gap)))
            if left_text:
                typography.draw_text_centred(
                    painter, footer_rect, left_text,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                )
            if right_text:
                typography.draw_text_centred(
                    painter, footer_rect, right_text,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                )


class MessageNavigator(QWidget):
    """Right-edge outline rail: dashes, hover card, click-to-jump."""

    def __init__(self, parent=None, transcript=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._transcript = None
        self._entries = []
        self._signature = None
        self._active = -1
        self._hovered = -1
        self._rail_hovered = False
        self._spacing = NAV_ITEM_GAP
        self._card = MessageHistoryCard(parent)
        self._show_timer = QTimer(self)
        self._show_timer.setSingleShot(True)
        self._show_timer.timeout.connect(self._show_card)
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(150)
        self._live_timer.timeout.connect(self._refresh_visible_card)
        self.setVisible(False)
        if transcript is not None:
            self.bind(transcript)

    @property
    def has_entries(self) -> bool:
        return len(self._entries) >= 2

    def bind(self, transcript) -> None:
        if self._transcript is transcript:
            self.refresh()
            return
        old = self._transcript
        if old is not None:
            for signal, slot in (
                (old.navigationChanged, self.refresh),
                (old.turnPreviewChanged, self._on_turn_preview_changed),
                (old.verticalScrollBar().valueChanged, self._sync_active),
                (old.verticalScrollBar().rangeChanged, self._sync_active),
            ):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self._transcript = transcript
        transcript.navigationChanged.connect(self.refresh)
        transcript.turnPreviewChanged.connect(self._on_turn_preview_changed)
        transcript.verticalScrollBar().valueChanged.connect(self._sync_active)
        transcript.verticalScrollBar().rangeChanged.connect(self._sync_active)
        self.refresh()

    def refresh(self) -> None:
        transcript = self._transcript
        if transcript is None:
            return
        earlier_turns = getattr(transcript, "_earlier_turn_count", 0)
        hovered_msg = (self._entries[self._hovered][0]
                       if 0 <= self._hovered < len(self._entries) else None)
        was_visible = self._card.isVisible() and self._rail_hovered
        # Clarification replies answer a model prompt within an existing turn,
        # so they are excluded from the right-edge turn outline.
        messages = [message for message in transcript.messages
                    if message.role == "user"
                    and (getattr(message, "is_dehydrated", False) or message._body is not None)
                    and not getattr(message, "clarification_reply", False)]
        texts = [_prompt_preview_text(message) for message in messages]
        signature = (earlier_turns, tuple((id(message), text) for message, text in zip(messages, texts)))
        self._entries = list(zip(messages, texts))
        keep_open = False
        if signature != self._signature:
            self._signature = signature
            self._active = min(max(0, self._active), max(0, len(texts) - 1))
            if was_visible and hovered_msg is not None and hovered_msg in messages:
                self._hovered = messages.index(hovered_msg)
                keep_open = True
            else:
                self._hovered = -1
                self._hide_card()
        self._fit_rail()
        self._sync_active()
        if not self.has_entries:
            self._hide_card()
            self.hide()
            return
        parent = self.parentWidget()
        win = self.window() if parent is not None else None
        overview_ctrl = getattr(win, "overview_controller", None) if win is not None else None
        if overview_ctrl is not None and overview_ctrl.is_docked_visible():
            overview_ctrl.sync_right_reserve()
        if parent is not None and transcript.isVisible():
            if not self.isVisible():
                self.show()
            handle_right_gap = getattr(transcript, "HANDLE_RIGHT_GAP", 2)
            handle_width = getattr(transcript, "HANDLE_WIDTH", 5)
            rail_right = parent.width() - handle_right_gap - handle_width - NAV_RAIL_EDGE_GAP
            self.place(transcript.height(), rail_right)
            self.raise_()
            if keep_open:
                self._show_card()
        else:
            self._hide_card()
            self.hide()

    def _fit_rail(self) -> None:
        count = len(self._entries)
        if count < 2:
            self.setFixedSize(0, 0)
            return
        self.setFixedSize(NAV_RAIL_WIDTH, count * self._spacing)
        self.update()

    def place(self, available_height: int, right_edge: int) -> None:
        """Place the rail beside the scrollbar and center it vertically."""
        if not self.has_entries:
            return
        available = max(80, available_height)
        spacing = min(NAV_ITEM_GAP, max(4, (available - 48) // len(self._entries)))
        if spacing != self._spacing:
            self._spacing = spacing
            self.setFixedSize(NAV_RAIL_WIDTH, len(self._entries) * spacing)
        height = self.height()
        y = max(12, (available_height - height) // 2)
        x = max(0, right_edge - self.width())
        if (self.x(), self.y()) != (x, y):
            self.move(x, y)
            self.raise_()

    def _index_at(self, y: int) -> int:
        if not self._entries:
            return -1
        index = int(y // max(1, self._spacing))
        return index if 0 <= index < len(self._entries) else -1

    def _sync_active(self, *_ignored) -> None:
        transcript = self._transcript
        if transcript is None or not self._entries:
            return
        bar = transcript.verticalScrollBar()
        entries = self._entries
        if bar.maximum() > 0 and bar.value() >= bar.maximum() - 2:
            active = len(entries) - 1
        else:
            scanning = bar.value() + 12

            def top_of(index):
                try:
                    msg = entries[index][0]
                    if msg.parentWidget() is transcript.content:
                        return msg.y()
                    return msg.mapTo(transcript.content, QPoint(0, 0)).y()
                except RuntimeError:
                    return None

            # 从上次的活跃项就近扫：行顶按文档序单调不减，滚动一跳只挪几行。
            # 从头扫等于每个滚动步都把视口上方的行全部 mapTo 一遍，深会话里
            # 一秒钟就要跑几千次父链遍历。
            active = max(0, min(self._active, len(entries) - 1))
            while active + 1 < len(entries):
                top = top_of(active + 1)
                if top is None or top > scanning:
                    break
                active += 1
            while active > 0:
                top = top_of(active)
                if top is None or top <= scanning:
                    break
                active -= 1
        if active != self._active:
            self._active = active
            self._card.set_active(active)
            self.update()

    def _turn_slice(self, index: int):
        transcript = self._transcript
        if transcript is None or not (0 <= index < len(self._entries)):
            return ()
        user_msg = self._entries[index][0]
        next_user = self._entries[index + 1][0] if index + 1 < len(self._entries) else None
        rows = transcript.messages
        try:
            start = rows.index(user_msg) + 1
        except ValueError:
            return ()
        if next_user is None:
            return rows[start:]
        try:
            end = rows.index(next_user, start)
        except ValueError:
            return rows[start:]
        return rows[start:end]

    def _on_turn_preview_changed(self) -> None:
        if not (self._card.isVisible() and self._rail_hovered and 0 <= self._hovered < len(self._entries)):
            return
        transcript = self._transcript
        if transcript is not None and transcript.busy:
            if not self._live_timer.isActive():
                self._live_timer.start()
            return
        self._show_card()

    def _refresh_visible_card(self) -> None:
        if not (self._card.isVisible() and self._rail_hovered and 0 <= self._hovered < len(self._entries)):
            self._live_timer.stop()
            return
        self._show_card()

    def _show_card(self) -> None:
        if (not self._rail_hovered or not self.isVisible()
                or not 0 <= self._hovered < len(self._entries)):
            return
        transcript = self._transcript
        if transcript is None:
            return
        index = self._hovered
        message, text = self._entries[index]
        turn_rows = self._turn_slice(index)
        summary, summary_muted, timestamp, is_active = _turn_preview_data(turn_rows, message)
        earlier = max(0, int(getattr(transcript, "_earlier_turn_count", 0)))
        self._card.set_preview(
            index, text, summary,
            turn_number=earlier + index + 1,
            total=earlier + len(self._entries),
            timestamp=timestamp,
            summary_muted=summary_muted,
            active=self._active,
        )
        target = QRect(self.x(), self.y() + index * self._spacing,
                       self.width(), self._spacing)
        self._card.show_for(target)
        if is_active:
            if not self._live_timer.isActive():
                self._live_timer.start()
        else:
            self._live_timer.stop()

    def _hide_card(self) -> None:
        self._show_timer.stop()
        self._live_timer.stop()
        self._card.hide()

    def _activate(self, index: int) -> None:
        if not (0 <= index < len(self._entries)):
            return
        message, _text = self._entries[index]
        self._active = index
        self._hovered = index
        self._card.set_active(index)
        self._transcript.scroll_to_message(message)
        self._hide_card()
        self.update()

    def hideEvent(self, event):
        self._rail_hovered = False
        self._hovered = -1
        self._hide_card()
        super().hideEvent(event)

    def mouseMoveEvent(self, event):
        self._rail_hovered = True
        index = self._index_at(int(event.position().y()))
        if index != self._hovered:
            self._hovered = index
            self.setCursor(Qt.CursorShape.PointingHandCursor if index >= 0
                           else Qt.CursorShape.ArrowCursor)
            self.update()
            if self._card.isVisible() and index >= 0:
                self._show_card()
        if index < 0:
            self._hide_card()
        if index >= 0 and not self._card.isVisible() and not self._show_timer.isActive():
            self._show_timer.start(80)
        super().mouseMoveEvent(event)

    def enterEvent(self, event):
        self._rail_hovered = True
        self._hovered = self._index_at(int(event.position().y()))
        self.update()
        if self._card.isVisible() and self._hovered >= 0:
            self._show_card()
        elif self.has_entries and self._hovered >= 0:
            self._show_timer.start(80)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._rail_hovered = False
        self._hovered = -1
        self.update()
        self._hide_card()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            index = self._index_at(int(event.position().y()))
            if index >= 0:
                self._activate(index)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        if not self._entries:
            return
        ink_color = theme.token_color("ink")
        muted_color = theme.token_color("muted")
        border_color = theme.token_color("border_strong")
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            for index in range(len(self._entries)):
                middle = index * self._spacing + self._spacing / 2
                if index == self._active:
                    painter.setBrush(ink_color)
                    width = NAV_DASH_ACTIVE_W
                elif self._rail_hovered and index == self._hovered:
                    painter.setBrush(muted_color)
                    width = NAV_DASH_HOVER_W
                else:
                    painter.setBrush(border_color)
                    width = NAV_DASH_W
                # Keep the right edge fixed as a hovered dash grows leftward.
                left = self.width() - NAV_DASH_RIGHT_INSET - width
                painter.drawRoundedRect(
                    QRectF(left, middle - NAV_DASH_H / 2, width, NAV_DASH_H), 1, 1)
