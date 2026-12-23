"""Left-edge message outline rail and turn preview hover card."""
from __future__ import annotations

import math
import re
from datetime import datetime

from PySide6.QtCore import QPoint, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QPainter
from PySide6.QtWidgets import QWidget

from codepulse.desktop.theme import desktop_backdrop
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, paint_popup_shadow, popup_card_border
from codepulse.stream_markdown import plain_response_labels


# 放在对话区左缘（`chat_panel` 左侧），避开左侧导航栏拖拽热区 `NavigationResizeHandle`
# （展开时占 chat_panel 最左 0..6px），同时保持克制的 24px 宽度与左对齐短横线，
# 悬停/激活时向右生长，绝不与右侧滚动条、概览面板或工作区抢占右缘。
NAV_RAIL_WIDTH = 18
NAV_RAIL_EDGE_GAP = 7
NAV_DASH_LEFT_INSET = 0
NAV_DASH_RIGHT_INSET = 0
NAV_ITEM_GAP = 12
NAV_ITEM_MIN_GAP = 5
NAV_DASH_W = 10
NAV_DASH_NEIGHBOR_W = 12
NAV_DASH_HOVER_W = 15
NAV_DASH_ACTIVE_W = 17
NAV_DASH_H = 2.0
NAV_DASH_ACTIVE_H = 2.5
NAV_CARD_WIDTH = 280
NAV_CARD_PAD_X = 12
NAV_CARD_PAD_Y = 10
NAV_CARD_SECTION_GAP = 4
NAV_CARD_FOOTER_GAP = 7
NAV_CARD_RADIUS = 12
NAV_TITLE_MAX_LINES = 2
NAV_SUMMARY_MAX_LINES = 2
NAV_CARD_GUTTER_GAP = 14
NAV_CARD_MIN_GUTTER_SURFACE = 185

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


def _history_prompt_preview_text(message) -> str:
    """Display text for an unloaded history user record."""
    text = " ".join((getattr(message, "content", "") or "").split())
    if text:
        return text
    images = getattr(message, "images", None)
    if images:
        return f"[图片 ×{len(images)}]" if len(images) > 1 else "[图片]"
    return "（空消息）"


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
                # The card splits its full summary into a heading and guidance.
                summary = failure_card.accessibleName() or failure_card.details.text()
                card_text = " ".join(summary.split())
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


def _history_turn_preview_data(history, start_idx: int, end_idx: int) -> tuple[str, bool, str, bool]:
    """Return ``(summary, summary_muted, timestamp, is_active)`` for an unloaded history turn."""
    if not history or not (0 <= start_idx < len(history)):
        return "暂无回复", True, "时间未记录", False
    from codepulse.agent.contracts import CANCELLED_NOTICE, ERROR_NOTICE

    user_rec = history[start_idx]
    upper = min(len(history), end_idx if end_idx is not None else len(history))
    assistants = [history[idx] for idx in range(start_idx + 1, upper)
                  if getattr(history[idx], "role", "") == "assistant"]

    if _timestamp_moment(getattr(user_rec, "created_at", None)) is not None:
        timestamp = format_navigator_timestamp(user_rec.created_at)
    else:
        assistant_ts = next(
            (r.created_at for r in assistants
             if _timestamp_moment(getattr(r, "created_at", None)) is not None),
            None,
        )
        timestamp = format_navigator_timestamp(assistant_ts)

    cancelled_notices = {CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}
    for rec in reversed(assistants):
        if getattr(rec, "turn_status", "") == "repair_retry":
            continue
        content = getattr(rec, "content", "") or ""
        if content and content != ERROR_NOTICE and content not in cancelled_notices:
            cleaned = _clean_preview_source(content)
            if cleaned:
                return cleaned, False, timestamp, False

    for rec in reversed(assistants):
        turn_status = getattr(rec, "turn_status", "") or ""
        turn_error = " ".join((getattr(rec, "turn_error", "") or "").split())
        content = getattr(rec, "content", "") or ""
        if turn_status == "failed" or content == ERROR_NOTICE or turn_error:
            return (f"请求失败：{turn_error}" if turn_error else "请求失败"), True, timestamp, False
        if turn_status == "cancelled" or content in cancelled_notices:
            return "本轮已取消", True, timestamp, False
        if getattr(rec, "tool_uses", None):
            return "已调用工具处理", True, timestamp, False

    return "暂无回复", True, timestamp, False


def _shape_clamped_lines(text: str, font: QFont, width: int, max_lines: int) -> list[str]:
    """Wrap *text* into at most *max_lines* lines within *width*, eliding overflow."""
    from codepulse.desktop.theme.desktop_tooltip import wrap_clamped_lines
    clean = " ".join((text or "").replace("\ufffc", " ").split())
    if not clean or max_lines <= 0:
        return []
    rows, _ = wrap_clamped_lines(clean, font, max(1, int(width)), max_lines=max_lines)
    return [row for row in rows if row]


class MessageHistoryCard(QWidget):
    """Rich turn preview card shown beside the left-edge navigator."""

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
        self._is_live = False
        self._active = -1
        self._title_font = ui.ui_font(13, 700)
        self._summary_font = ui.ui_font(12, 500)
        self._footer_font = ui.ui_font(11, 500)
        self._badge_font = ui.ui_font(10, 600)
        self._layout_metrics = (0, 0, 0, 0, 0, 0, 0, 0)

    def set_preview(self, index: int, prompt: str, summary: str = "", *,
                    turn_number: int | None = None, total: int | None = None,
                    timestamp: str = "", summary_muted: bool = False,
                    is_live: bool = False, active: int = -1, font=None,
                    max_width: int | None = None) -> None:
        del font  # Card typography stays on the interface UI scale.
        self.index = index
        self.turn_number = turn_number if turn_number is not None else index + 1
        self.total = total if total is not None else max(1, self.turn_number)
        self.prompt_text = prompt or "（空消息）"
        self.summary_text = summary or ""
        self.position_text = f"{self.turn_number} / {self.total}"
        self.time_text = timestamp or ""
        self._summary_muted = bool(summary_muted)
        self._is_live = bool(is_live)
        self._active = active

        self._title_font = ui.ui_font(13, 700)
        self._summary_font = ui.ui_font(12, 500)
        self._footer_font = ui.ui_font(11, 500)
        self._badge_font = ui.ui_font(10, 600)

        margin = POPUP_MARGIN
        pad_x = typography.ui_px(NAV_CARD_PAD_X)
        pad_y = typography.ui_px(NAV_CARD_PAD_Y)
        gap_mid = typography.ui_px(NAV_CARD_SECTION_GAP)
        gap_foot = typography.ui_px(NAV_CARD_FOOTER_GAP)
        parent = self.parentWidget()
        max_w = typography.ui_px(NAV_CARD_WIDTH)
        if max_width is not None:
            max_w = min(max_w, max(1, int(max_width)))
        width = min(max_w, max(1, parent.width() - NAV_RAIL_WIDTH - 24)) if parent else max_w
        content_w = max(1, width - 2 * (margin + pad_x))

        self.title_lines = (_shape_clamped_lines(self.prompt_text, self._title_font, content_w, NAV_TITLE_MAX_LINES)
                            or ["（空消息）"])
        self.summary_lines = _shape_clamped_lines(
            self.summary_text, self._summary_font, content_w, NAV_SUMMARY_MAX_LINES)

        title_metrics = QFontMetricsF(self._title_font)
        title_line_h = max(math.ceil(title_metrics.height()), round(self._title_font.pixelSize() * 1.35))
        summary_metrics = QFontMetricsF(self._summary_font)
        summary_line_h = max(math.ceil(summary_metrics.height()), round(self._summary_font.pixelSize() * 1.40))
        footer_metrics = QFontMetricsF(self._footer_font)
        footer_h = max(math.ceil(footer_metrics.height()), round(self._footer_font.pixelSize() * 1.32))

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
        if active != self._active:
            self._active = active
            if self.isVisible():
                self.update()

    def show_for(self, rail_rect: QRect) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        # 导航条在左侧：卡面左缘离导航栏右缘 8px，减掉自带的 POPUP_MARGIN 透明投影环，
        # 卡面视觉左缘才会稳稳落在导航栏右侧 8px 处。
        x = rail_rect.right() + 1 + 8 - POPUP_MARGIN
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

            is_current = 0 <= self.index == self._active
            if is_current:
                bar_h = max(title_line_h * 0.72, len(self.title_lines) * title_line_h - 4)
                bar_y = y + (len(self.title_lines) * title_line_h - bar_h) / 2
                accent_bar = QColor(theme.token_color("ink"))
                accent_bar.setAlpha(215)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(accent_bar)
                painter.drawRoundedRect(QRectF(surface.left() + 6, bar_y, 2.5, bar_h), 1.25, 1.25)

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

            rule_y = y + gap_foot * 0.45
            painter.setPen(theme.token_color("divider"))
            painter.drawLine(QPoint(int(x), int(round(rule_y))),
                             QPoint(int(x + content_w), int(round(rule_y))))

            y += gap_foot
            footer_rect = QRectF(x, y, content_w, footer_h)
            painter.setFont(self._footer_font)
            painter.setPen(theme.token_color("muted"))
            left_text = self.position_text
            right_text = self.time_text
            fm = QFontMetricsF(self._footer_font)
            gap = typography.ui_px(8)
            dot_reserve = typography.ui_px(11) if self._is_live else 0
            badge_text = "当前" if is_current else ""
            badge_fm = QFontMetricsF(self._badge_font)
            badge_pad_x = typography.ui_px(5)
            badge_gap = typography.ui_px(6)
            badge_w = (badge_fm.horizontalAdvance(badge_text) + 2 * badge_pad_x) if badge_text else 0
            right_w = fm.horizontalAdvance(right_text) if right_text else 0
            if left_text and right_text:
                avail_left = content_w - right_w - gap - dot_reserve - (badge_w + badge_gap if badge_text else 0)
                if avail_left < fm.horizontalAdvance(left_text):
                    if badge_text:
                        badge_text = ""
                        badge_w = 0
                        avail_left = content_w - right_w - gap - dot_reserve
                    if avail_left < fm.horizontalAdvance(left_text):
                        if avail_left >= fm.horizontalAdvance("1/1"):
                            left_text = QFontMetrics(self._footer_font).elidedText(
                                left_text, Qt.TextElideMode.ElideRight, max(1, int(avail_left)))
                        else:
                            left_w = fm.horizontalAdvance(left_text) + dot_reserve
                            right_text = QFontMetrics(self._footer_font).elidedText(
                                right_text, Qt.TextElideMode.ElideLeft, max(1, int(content_w - left_w - gap)))
            text_left_x = x
            if self._is_live:
                dot_d = typography.ui_px(6)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("live"))
                painter.drawEllipse(QRectF(x, y + (footer_h - dot_d) / 2, dot_d, dot_d))
                text_left_x += dot_reserve
            if left_text:
                painter.setFont(self._footer_font)
                painter.setPen(theme.token_color("ink_soft") if is_current else theme.token_color("muted"))
                left_rect = QRectF(text_left_x, y, max(1.0, content_w - (text_left_x - x)), footer_h)
                typography.draw_text_centred(
                    painter, left_rect, left_text,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                )
                if badge_text:
                    left_w = fm.horizontalAdvance(left_text)
                    badge_h = min(footer_h - 1, max(typography.ui_px(15), round(badge_fm.height() + 2)))
                    badge_rect = QRectF(
                        text_left_x + left_w + badge_gap,
                        y + (footer_h - badge_h) / 2,
                        badge_w,
                        badge_h,
                    )
                    theme.paint_surface(painter, badge_rect, badge_h / 2,
                                        fill=theme.token_color("hover"), border=None)
                    painter.setFont(self._badge_font)
                    painter.setPen(theme.token_color("ink_soft"))
                    typography.draw_text_centred(
                        painter, badge_rect, badge_text, Qt.AlignmentFlag.AlignCenter,
                    )
            if right_text:
                painter.setFont(self._footer_font)
                painter.setPen(theme.token_color("muted"))
                typography.draw_text_centred(
                    painter, footer_rect, right_text,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                )


class MessageNavigator(QWidget):
    """Left-edge outline rail: dashes, hover card, scrub & click-to-jump."""

    def __init__(self, parent=None, transcript=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._transcript = None
        self._entries = []
        self._entry_meta: list[tuple[int | None, int | None]] = []
        self._history_ref = None
        self._unbacked_earlier_turns = 0
        self._signature = None
        self._active = -1
        self._hovered = -1
        self._rail_hovered = False
        self._compressed = False
        self._spacing = NAV_ITEM_GAP
        self._press_y: int | None = None
        self._dragging = False
        self._visual_widths: dict[int, float] = {}
        self._card = MessageHistoryCard(parent)
        self._show_timer = QTimer(self)
        self._show_timer.setSingleShot(True)
        self._show_timer.timeout.connect(self._show_card)
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(150)
        self._live_timer.timeout.connect(self._refresh_visible_card)
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._step_animation)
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
        self._pinned_active = None
        transcript.navigationChanged.connect(self.refresh)
        transcript.turnPreviewChanged.connect(self._on_turn_preview_changed)
        transcript.verticalScrollBar().valueChanged.connect(self._sync_active)
        transcript.verticalScrollBar().rangeChanged.connect(self._sync_active)
        self.refresh()

    def _resolve_history(self, transcript):
        history = getattr(transcript, "_earlier_history", None)
        if history is not None:
            return history
        parent = self.parentWidget()
        win = self.window() if parent is not None else None
        if win is not None and getattr(win, "transcript", None) is transcript:
            conv = getattr(win, "conversation", None)
            if conv is not None:
                return getattr(conv, "history", None)
        return None

    def refresh(self) -> None:
        transcript = self._transcript
        if transcript is None:
            return
        earlier_count = max(0, int(getattr(transcript, "_earlier_count", 0)))
        earlier_turns = max(0, int(getattr(transcript, "_earlier_turn_count", 0)))
        hovered_msg = (self._entries[self._hovered][0]
                       if 0 <= self._hovered < len(self._entries) else None)
        hovered_hidx = (self._entry_meta[self._hovered][0]
                        if 0 <= self._hovered < len(self._entry_meta) else None)
        was_visible = self._card.isVisible() and self._rail_hovered

        history = self._resolve_history(transcript) if earlier_count > 0 else None
        prefix_entries: list[tuple[object | None, str]] = []
        prefix_meta: list[tuple[int | None, int | None]] = []
        unbacked_earlier_turns = 0
        if earlier_count > 0 and history is not None and len(history) >= earlier_count:
            from codepulse.desktop.chat.desktop_conversations import (
                is_clarification_reply_record,
                is_user_turn_record,
            )

            turn_indices = [
                idx for idx in range(earlier_count)
                if is_user_turn_record(history[idx]) and not is_clarification_reply_record(history, idx)
            ]
            for pos, start_idx in enumerate(turn_indices):
                end_idx = turn_indices[pos + 1] if pos + 1 < len(turn_indices) else earlier_count
                prefix_entries.append((None, _history_prompt_preview_text(history[start_idx])))
                prefix_meta.append((start_idx, end_idx))
        elif earlier_turns > 0:
            unbacked_earlier_turns = earlier_turns

        # Clarification replies answer a model prompt within an existing turn,
        # so they are excluded from the turn outline.
        messages = [message for message in transcript.messages
                    if message.role == "user"
                    and (getattr(message, "is_dehydrated", False) or message._body is not None)
                    and not getattr(message, "clarification_reply", False)]
        loaded_entries = [(message, _prompt_preview_text(message)) for message in messages]
        loaded_meta = [(getattr(message, "history_index", None), None) for message in messages]

        self._entries = prefix_entries + loaded_entries
        self._entry_meta = prefix_meta + loaded_meta
        self._history_ref = history
        self._unbacked_earlier_turns = unbacked_earlier_turns

        signature = (
            unbacked_earlier_turns,
            tuple(
                (id(msg) if msg is not None else ("h", meta[0]), text)
                for (msg, text), meta in zip(self._entries, self._entry_meta)
            ),
        )
        keep_open = False
        if signature != self._signature:
            self._signature = signature
            self._pinned_active = None
            self._active = min(max(0, self._active), max(0, len(self._entries) - 1))
            self._visual_widths.clear()
            if was_visible and hovered_msg is not None and hovered_msg in messages:
                self._hovered = len(prefix_entries) + messages.index(hovered_msg)
                keep_open = True
            elif was_visible and hovered_hidx is not None:
                matched = next(
                    (idx for idx, meta in enumerate(self._entry_meta) if meta[0] == hovered_hidx),
                    -1,
                )
                if matched >= 0:
                    self._hovered = matched
                    keep_open = True
                else:
                    self._hovered = -1
                    self._hide_card()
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
        if parent is not None and transcript.isVisible():
            if not self.isVisible():
                self.show()
            self.place(transcript.height(), NAV_RAIL_EDGE_GAP)
            self.raise_()
            if keep_open:
                self._show_card()
        else:
            self._hide_card()
            self.hide()

    def _fit_rail(self) -> None:
        count = len(self._entries)
        if count < 2:
            self._compressed = False
            self.setFixedSize(0, 0)
            return
        transcript = self._transcript
        if transcript is not None and transcript.height() > 0:
            self.place(transcript.height(), NAV_RAIL_EDGE_GAP)
        else:
            self.setFixedSize(NAV_RAIL_WIDTH, count * self._spacing)
        self.update()

    def place(self, available_height: int, left_edge: int = NAV_RAIL_EDGE_GAP) -> None:
        """Place the rail on the left edge of the stage and center it vertically."""
        if not self.has_entries:
            return
        count = len(self._entries)
        max_rail_h = max(24, available_height - 24)
        if count * NAV_ITEM_MIN_GAP <= max_rail_h:
            self._compressed = False
            spacing = min(NAV_ITEM_GAP, max(NAV_ITEM_MIN_GAP, max_rail_h // count))
            target_h = count * spacing
        else:
            self._compressed = True
            spacing = max(1, max_rail_h // count)
            target_h = max_rail_h
        if spacing != self._spacing or (self.width(), self.height()) != (NAV_RAIL_WIDTH, target_h):
            self._spacing = spacing
            self.setFixedSize(NAV_RAIL_WIDTH, target_h)
        y = max(4, (available_height - target_h) // 2)
        x = max(0, left_edge)
        if (self.x(), self.y()) != (x, y):
            self.move(x, y)
            self.raise_()
            if self._card.isVisible() and self._rail_hovered:
                self._show_card()
        self._sync_opaque_rail()

    def _dash_center_y(self, index: int) -> float:
        if not self._compressed:
            return index * self._spacing + self._spacing / 2
        return (index + 0.5) * (self.height() / max(1, len(self._entries)))

    def _index_at(self, y: int) -> int:
        count = len(self._entries)
        if not count or y < 0 or y >= self.height():
            return -1
        if not self._compressed:
            index = int(y // max(1, self._spacing))
        else:
            index = int(y * count / max(1, self.height()))
        return index if 0 <= index < count else -1

    def _visible_dash_indices(self) -> list[int]:
        count = len(self._entries)
        if not self._compressed:
            return list(range(count))
        slots = max(2, min(count, self.height() // NAV_ITEM_MIN_GAP))
        if slots >= count:
            return list(range(count))
        indices = [round(i * (count - 1) / (slots - 1)) for i in range(slots)]
        # 去重保序，同时强制保留当前活跃项与悬停项对应的真实位置。
        selected: list[int] = []
        for idx in indices:
            if not selected or selected[-1] != idx:
                selected.append(idx)
        for special in (self._active, self._hovered if self._rail_hovered else -1):
            if 0 <= special < count and special not in selected:
                special_y = self._dash_center_y(special)
                candidates = [i for i, idx in enumerate(selected) if idx != self._active]
                if candidates:
                    nearest = min(candidates, key=lambda i: abs(self._dash_center_y(selected[i]) - special_y))
                    if abs(self._dash_center_y(selected[nearest]) - special_y) < NAV_ITEM_MIN_GAP * 0.75:
                        selected[nearest] = special
                        continue
                selected.append(special)
                selected.sort()
        return selected

    def _target_width_for(self, index: int) -> float:
        if index == self._active:
            return float(NAV_DASH_ACTIVE_W)
        if self._rail_hovered and index == self._hovered:
            return float(NAV_DASH_HOVER_W)
        if (self._rail_hovered and not self._compressed
                and 0 <= self._hovered < len(self._entries)
                and abs(index - self._hovered) == 1):
            return float(NAV_DASH_NEIGHBOR_W)
        return float(NAV_DASH_W)

    def _kick_animation(self) -> None:
        if not self.isVisible():
            self._visual_widths.clear()
            return
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def _step_animation(self) -> None:
        still_moving = False

        active_keys = set(self._visual_widths)
        if 0 <= self._active < len(self._entries):
            active_keys.add(self._active)
        if self._rail_hovered and 0 <= self._hovered < len(self._entries):
            active_keys.add(self._hovered)
            if not self._compressed:
                if self._hovered - 1 >= 0:
                    active_keys.add(self._hovered - 1)
                if self._hovered + 1 < len(self._entries):
                    active_keys.add(self._hovered + 1)
        for idx in list(active_keys):
            target = self._target_width_for(idx)
            current = self._visual_widths.get(idx, float(NAV_DASH_W))
            diff = target - current
            if abs(diff) < 0.2:
                if target == float(NAV_DASH_W):
                    self._visual_widths.pop(idx, None)
                else:
                    self._visual_widths[idx] = target
            else:
                self._visual_widths[idx] = current + diff * 0.38
                still_moving = True

        if not still_moving:
            self._anim_timer.stop()
        self.update()

    def _sync_active(self, *_ignored) -> None:
        transcript = self._transcript
        if transcript is None or not self._entries:
            return
        bar = transcript.verticalScrollBar()
        entries = self._entries
        first_loaded = next((i for i, (msg, _t) in enumerate(entries) if msg is not None), len(entries))
        if first_loaded >= len(entries):
            return
        if getattr(self, "_pinning_index", None) is not None:
            if 0 <= self._pinning_index < len(entries) and entries[self._pinning_index][0] is not None:
                self._active = self._pinning_index
                return
        pinned = getattr(self, "_pinned_active", None)
        if pinned is not None:
            index, expected_scroll = pinned
            if bar.value() == expected_scroll and 0 <= index < len(entries) and entries[index][0] is not None:
                self._active = index
                return
            self._pinned_active = None
        if bar.maximum() > 0 and bar.value() >= bar.maximum() - 2:
            active = len(entries) - 1
        else:
            scanning = bar.value() + 12

            def top_of(index):
                try:
                    msg = entries[index][0]
                    if msg is None:
                        return None
                    if msg.parentWidget() is transcript.content:
                        return msg.y()
                    return msg.mapTo(transcript.content, QPoint(0, 0)).y()
                except RuntimeError:
                    return None

            # 从上次的活跃项就近扫：行顶按文档序单调不减，滚动一跳只挪几行。
            # 未加载的前置轮次位于视口上方，不参与坐标扫描。
            active = max(first_loaded, min(self._active, len(entries) - 1))
            while active + 1 < len(entries):
                top = top_of(active + 1)
                if top is None or top > scanning:
                    break
                active += 1
            while active > first_loaded:
                top = top_of(active)
                if top is None or top <= scanning:
                    break
                active -= 1
        if active != self._active:
            self._active = active
            self._card.set_active(active)
            self._kick_animation()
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

    def _gutter_card_max_width(self) -> int | None:
        """Keep the preview card inside the left reading gutter when room permits."""
        transcript = self._transcript
        parent = self.parentWidget()
        if transcript is None or parent is None or not transcript.isVisible():
            return None
        viewport = transcript.viewport()
        if viewport is None or viewport.width() <= 0:
            return None
        card_visual_left = self.x() + self.width() + 8
        conv_left = viewport.mapTo(parent, QPoint(0, 0)).x()
        avail_surface = conv_left - card_visual_left - typography.ui_px(NAV_CARD_GUTTER_GAP)
        if avail_surface < typography.ui_px(NAV_CARD_MIN_GUTTER_SURFACE):
            return None
        return avail_surface + 2 * POPUP_MARGIN

    def _show_card(self) -> None:
        if (not self._rail_hovered or not self.isVisible()
                or not 0 <= self._hovered < len(self._entries)):
            return
        transcript = self._transcript
        if transcript is None:
            return
        index = self._hovered
        message, text = self._entries[index]
        if message is not None:
            turn_rows = self._turn_slice(index)
            summary, summary_muted, timestamp, is_active = _turn_preview_data(turn_rows, message)
        else:
            start_idx, end_idx = self._entry_meta[index]
            summary, summary_muted, timestamp, is_active = _history_turn_preview_data(
                self._history_ref, start_idx if start_idx is not None else -1, end_idx,
            )
        earlier = self._unbacked_earlier_turns
        self._card.set_preview(
            index, text, summary,
            turn_number=earlier + index + 1,
            total=earlier + len(self._entries),
            timestamp=timestamp,
            summary_muted=summary_muted,
            is_live=is_active,
            active=self._active,
            max_width=self._gutter_card_max_width(),
        )
        center_y = round(self._dash_center_y(index))
        slot_h = max(NAV_ITEM_MIN_GAP, self._spacing)
        target = QRect(self.x(), self.y() + center_y - slot_h // 2,
                       self.width(), slot_h)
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

    def _activate(self, index: int, *, hide_card: bool = True, allow_load: bool = True) -> None:
        if not (0 <= index < len(self._entries)):
            return
        message, _text = self._entries[index]
        if message is not None:
            self._active = index
            self._hovered = index
            self._card.set_active(index)
            self._pinning_index = index
            try:
                self._transcript.scroll_to_message(message)
            finally:
                self._pinning_index = None
            self._pinned_active = (index, self._transcript.verticalScrollBar().value())
        elif allow_load and index < len(self._entry_meta):
            history_index, _end_idx = self._entry_meta[index]
            win = self.window()
            conv_view = getattr(win, "conversation_view", None) if win is not None else None
            if history_index is not None and conv_view is not None and hasattr(conv_view, "jump_to_history_index"):
                if conv_view.jump_to_history_index(history_index):
                    self._sync_active()
                    self._card.set_active(self._active)
        if hide_card:
            self._hide_card()
        self._kick_animation()
        self.update()

    def hideEvent(self, event):
        self._rail_hovered = False
        self._hovered = -1
        self._press_y = None
        self._dragging = False
        self._anim_timer.stop()
        self._hide_card()
        super().hideEvent(event)

    def mouseMoveEvent(self, event):
        self._rail_hovered = True
        y = int(event.position().y())
        index = self._index_at(y)
        if (event.buttons() & Qt.MouseButton.LeftButton) and self._press_y is not None:
            if not self._dragging and abs(y - self._press_y) >= 4:
                self._dragging = True
            if self._dragging and index >= 0:
                self._hovered = index
                if self._entries[index][0] is not None:
                    self._activate(index, hide_card=False, allow_load=False)
                self._show_card()
                super().mouseMoveEvent(event)
                return
        if index != self._hovered:
            self._hovered = index
            self.setCursor(Qt.CursorShape.PointingHandCursor if index >= 0
                           else Qt.CursorShape.ArrowCursor)
            self._kick_animation()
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
        self._kick_animation()
        self.update()
        if self._card.isVisible() and self._hovered >= 0:
            self._show_card()
        elif self.has_entries and self._hovered >= 0:
            self._show_timer.start(80)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._rail_hovered = False
        self._hovered = -1
        self._press_y = None
        self._dragging = False
        self._kick_animation()
        self.update()
        self._hide_card()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_y = int(event.position().y())
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            index = self._index_at(int(event.position().y()))
            was_dragging = self._dragging
            self._press_y = None
            self._dragging = False
            if was_dragging:
                if index >= 0:
                    self._activate(index, hide_card=True)
                else:
                    self._hide_card()
            elif index >= 0:
                self._activate(index, hide_card=True)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        transcript = self._transcript
        if transcript is not None:
            transcript.wheelEvent(event)
            return
        super().wheelEvent(event)

    def _wants_opaque_rail(self) -> bool:
        transcript = self._transcript
        if transcript is None:
            return False
        stage = transcript.parentWidget()
        wants = getattr(stage, "_wants_opaque_backdrop", None)
        if callable(wants) and wants():
            return True
        host = self.window()
        return bool(
            host is not None
            and getattr(host, "main_panel_frame", None) is not None
            and host.main_panel_frame.isVisible()
            and desktop_backdrop.is_solid_backdrop(host)
            and not getattr(host, "_background_fade_start", 0)
        )

    def _sync_opaque_rail(self) -> bool:
        opaque = self._wants_opaque_rail()
        if opaque != self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)
        return opaque

    def paintEvent(self, event):
        if not self._entries:
            return
        opaque = self._sync_opaque_rail()
        ink_color = theme.token_color("ink")
        hover_color = QColor(ink_color)
        hover_color.setAlpha(225)
        muted_color = theme.token_color("muted")
        idle_color = QColor(muted_color)
        idle_color.setAlpha(150 if self._rail_hovered else 105)
        neighbor_color = QColor(muted_color)
        neighbor_color.setAlpha(195)

        with QPainter(self) as painter:
            if opaque:
                painter.fillRect(event.rect(), theme.token_color("canvas"))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            for index in self._visible_dash_indices():
                middle = self._dash_center_y(index)
                is_active = index == self._active
                is_hovered = self._rail_hovered and index == self._hovered
                is_neighbor = (self._rail_hovered and not self._compressed
                               and 0 <= self._hovered < len(self._entries)
                               and abs(index - self._hovered) == 1)
                if is_active:
                    painter.setBrush(ink_color)
                    dash_h = NAV_DASH_ACTIVE_H
                elif is_hovered:
                    painter.setBrush(hover_color)
                    dash_h = NAV_DASH_ACTIVE_H
                elif is_neighbor:
                    painter.setBrush(neighbor_color)
                    dash_h = NAV_DASH_H
                else:
                    painter.setBrush(idle_color)
                    dash_h = NAV_DASH_H

                width = self._visual_widths.get(index, self._target_width_for(index))
                # 锚定在左侧，悬停与激活态统一向右生长。
                left = float(NAV_DASH_LEFT_INSET)
                radius = dash_h / 2.0
                painter.drawRoundedRect(
                    QRectF(left, middle - dash_h / 2.0, width, dash_h), radius, radius)
