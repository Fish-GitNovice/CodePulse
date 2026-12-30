"""Scrollable chat transcript viewport, ground backdrop, and staged page loader."""
from __future__ import annotations

import math
import time
import weakref
from bisect import bisect_left
from shiboken6 import isValid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush, QColor, QLinearGradient, QPainter, QPixmap, QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QLayout, QPlainTextEdit, QScrollArea, QTextBrowser, QVBoxLayout, QWidget,
)

# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from codepulse.desktop.theme.desktop_scaling import controller as scaling_controller
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar, reveal_scrollbar_style
from codepulse.desktop.theme import desktop_backdrop
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.chat import desktop_scrim
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.glass.editors import (
    ChatLineEdit as ChatLineEdit,
    TextContextPopup as TextContextPopup,
    editors_with_selection as editors_with_selection,
    open_text_context_popup as open_text_context_popup,
)
from codepulse.desktop.chat.desktop_chat_code import (
    CODE_COLORS as CODE_COLORS,
    CODE_KEYWORDS as CODE_KEYWORDS,
    CODE_TOKEN_RE as CODE_TOKEN_RE,
)
from codepulse.desktop.chat.desktop_chat_navigator import (
    NAV_CARD_WIDTH as NAV_CARD_WIDTH,
    NAV_RAIL_EDGE_GAP as NAV_RAIL_EDGE_GAP,
    NAV_SUMMARY_MAX_LINES as NAV_SUMMARY_MAX_LINES,
    MessageNavigator as MessageNavigator,
    _navigation_text as _navigation_text,
)


from codepulse.desktop.chat.desktop_chat import (
    ChatMessage, ChatTextBrowser, MESSAGE_APPEARANCE_FIELDS, message_appearance_signature,
)


class TranscriptStage(QWidget):
    """对话区舞台：消息列表的父级，阅读栏薄纱画在这一层。

    `ChatTranscript` 自己收不到 `paintEvent`——它整块都被视口盖住，Qt 会跳过被
    不透明子级完全覆盖的绘制（见 `desktop_scrim.paint_reading_lane`）。舞台先画
    底板，子级再把消息画上去，壁纸在正文两侧照常透出。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.transcript = None
        self.composer = None

    def _wants_opaque_backdrop(self) -> bool:
        transcript = self.transcript
        if transcript is None:
            return False
        host = transcript.window()
        frame = getattr(host, 'main_panel_frame', None)
        return bool(
            frame is not None
            and frame.isVisible()
            and desktop_backdrop.is_solid_backdrop(host)
            and not getattr(host, '_background_fade_start', 0)
        )

    def sync_opaque_backdrop(self):
        opaque = self._wants_opaque_backdrop()
        if opaque != self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)
            self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_opaque_backdrop()

    def paintEvent(self, event):
        opaque = self._wants_opaque_backdrop()
        was_opaque = self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        if opaque != was_opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)
            self.update()
        if opaque:
            dirty = event.rect()
            if dirty.isEmpty():
                return
            with QPainter(self) as painter:
                painter.fillRect(dirty, theme.token_color('canvas'))
                self.paint_ground(painter)
            return
        if was_opaque and self.transcript is not None:
            dirty = event.rect()
            if not dirty.isEmpty():
                with QPainter(self) as painter:
                    painter.setClipRect(dirty)
                    paint_transcript_ground(self.transcript, self, painter)
                return
        super().paintEvent(event)
        with QPainter(self) as painter:
            self.paint_ground(painter)

    def paint_ground(self, painter):
        transcript = self.transcript
        if transcript is not None and transcript.isVisible():
            desktop_scrim.paint_reading_lane(transcript, painter)
        if self.composer is not None and self.composer.isVisible():
            origin = self.composer.mapTo(self, QPoint())
            self.composer.paint_composer_glow(painter, QRect(origin, self.composer.size()))


def _composer_origin_in(composer: QWidget, target: QWidget, stage: QWidget | None = None) -> QPoint:
    """Return ``composer``'s top-left corner in ``target``'s local coordinates.

    ``QWidget.mapTo(parent, pos)`` requires ``parent`` to be an ancestor of
    ``composer``. ``TranscriptViewport`` and ``_TranscriptContent`` are siblings
    under ``stage``, so calling ``composer.mapTo(target, QPoint())`` returns
    top-level window coordinates and paints a shifted ghost glow across the
    chat area. Map through the common ancestor ``stage`` instead.
    """
    if (stage is not None and stage.isAncestorOf(composer)
            and (target is stage or stage.isAncestorOf(target))):
        return composer.mapTo(stage, QPoint()) - target.mapTo(stage, QPoint())
    return target.mapFromGlobal(composer.mapToGlobal(QPoint()))


def paint_transcript_ground(transcript, target, painter):
    """Reproduce the fixed backdrop locally, without repainting the window tree."""
    from codepulse.glass.surface import paint_panel_surface
    panel = transcript.window().main_panel
    stage = transcript.parentWidget()
    painter.save()
    painter.fillRect(QRectF(0, 0, target.width() + 1, target.height() + 1), theme.token_color('canvas'))
    origin = target.mapTo(panel, QPoint())
    painter.translate(-origin)
    paint_panel_surface(panel, painter, 'mainGlass', divider=False)
    painter.translate(stage.mapTo(panel, QPoint()))
    stage.paint_ground(painter)
    painter.restore()


class TranscriptViewport(QWidget):
    _ground = None
    _ground_key = None
    _ground_rev = 0

    def supports_ground(self):
        transcript = self.parentWidget()
        return (getattr(transcript.window(), 'main_panel', None) is not None
                and isinstance(transcript.parentWidget(), TranscriptStage))

    def invalidate_ground(self):
        self._ground_key = None
        self._ground_rev += 1
        self.update()
        transcript = self.parentWidget()
        for attr in ("_top_fade", "_bottom_fade"):
            fade = getattr(transcript, attr, None)
            if fade is not None:
                fade._band_key = None
                if fade.isVisible():
                    fade.update()

    def _signature(self):
        transcript = self.parentWidget()
        host = transcript.window()
        stage = transcript.parentWidget()
        origin = self.mapTo(host, QPoint())
        composer = stage.composer
        return (self.width(), self.height(), self.devicePixelRatioF(), origin.x(), origin.y(),
                composer.geometry().getRect() if composer is not None else None,
                desktop_backdrop.backdrop_signature(host))

    def ground(self):
        key = self._signature()
        if key != self._ground_key or self._ground is None:
            ratio = self.devicePixelRatioF()
            # Ceil physical pixels so fractional DPI (e.g. 150%) never leaves a
            # 1px unpainted column/row at the right/bottom edge of the viewport.
            target_w = max(1, math.ceil(self.width() * ratio))
            target_h = max(1, math.ceil(self.height() * ratio))
            image = self._ground
            if (image is None or image.width() != target_w or image.height() != target_h
                    or image.devicePixelRatio() != ratio):
                image = QPixmap(target_w, target_h)
                image.setDevicePixelRatio(ratio)
            with QPainter(image) as painter:
                paint_transcript_ground(self.parentWidget(), self, painter)
            self._ground = image
            self._ground_rev += 1
            # Painting may have committed the new wallpaper composition key.
            self._ground_key = self._signature()
        return self._ground

    def hideEvent(self, event):
        self._ground = self._ground_key = None
        super().hideEvent(event)

    def paintEvent(self, event):
        transcript = self.parentWidget()
        if getattr(transcript, '_local_backdrop', False):
            host = transcript.window()
            solid = desktop_backdrop.is_solid_backdrop(host)
            if (desktop_backdrop.is_lightweight_mode(host)
                    or (solid and not getattr(host, '_background_fade_start', 0))):
                # 轻量外壳或纯色模式无需分配/采样视口级 ground QPixmap，直接绘制纯色底与输入辉光。
                dirty = event.rect()
                if dirty.isEmpty():
                    return
                with QPainter(self) as painter:
                    canvas = theme.token_color('canvas')
                    for rect in event.region():
                        painter.fillRect(rect, canvas)
                    stage = transcript.parentWidget()
                    composer = getattr(stage, 'composer', None)
                    if composer is not None and composer.isVisible():
                        origin = _composer_origin_in(composer, self, stage)
                        glow_rect = QRect(origin, composer.size()).adjusted(-18, -18, 18, 18)
                        if glow_rect.intersects(dirty):
                            painter.setClipRegion(event.region())
                            composer.paint_composer_glow(painter, QRect(origin, composer.size()))
                return
            dirty = event.rect()
            if dirty.isEmpty():
                return
            ground = self.ground()
            ratio = ground.devicePixelRatioF() or 1.0
            with QPainter(self) as painter:
                src = QRectF(dirty.x() * ratio, dirty.y() * ratio,
                             dirty.width() * ratio, dirty.height() * ratio)
                painter.drawPixmap(QRectF(dirty), ground, src)
        else:
            super().paintEvent(event)


class TranscriptEdgeFade(QWidget):
    """Fade against the fixed ground using a small band, without rasterizing chat."""

    def __init__(self, parent, *, bottom=False, viewport=None, transcript=None):
        super().__init__(parent)
        self.bottom = bottom
        self._viewport = viewport
        self._transcript = transcript
        self._band_key = None
        self._band = None
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

    def paintEvent(self, event):
        color = theme.token_color('canvas')
        clear = QColor(color)
        clear.setAlpha(0)
        # Keep the same full-viewport gradient coordinates as the opacity-mask
        # fallback. Normalising to a short band changes Qt's gradient lookup
        # quantisation, making its bottom edge visibly darker on dark wallpaper.
        parent = self.parentWidget()
        vp = self._viewport if self._viewport is not None else parent
        transcript = self._transcript if self._transcript is not None else (vp.parentWidget() if vp is not None else None)
        height = max(1, vp.height() if vp is not None else 1)
        y_in_vp = self.mapTo(vp, QPoint(0, 0)).y() if vp is not None else self.y()
        band = min(28., height / 3)
        gradient = QLinearGradient(0, -y_in_vp, 0, height - y_in_vp)
        gradient.setColorAt(0, clear if self.bottom else color)
        gradient.setColorAt(band / height, clear)
        gradient.setColorAt(1 - band / height, clear)
        gradient.setColorAt(1, color if self.bottom else clear)
        with QPainter(self) as painter:
            if getattr(transcript, '_local_backdrop', False):
                host = transcript.window()
                solid = desktop_backdrop.is_solid_backdrop(host)
                stage = transcript.parentWidget()
                composer = getattr(stage, 'composer', None) if stage is not None else None
                glow_overlaps = False
                if solid and composer is not None and composer.isVisible() and vp is not None:
                    composer_top_in_vp = _composer_origin_in(composer, vp, stage).y()
                    glow_overlaps = composer_top_in_vp - 18 < y_in_vp + self.height()
                if (desktop_backdrop.is_lightweight_mode(host)
                        or (solid and (getattr(transcript, '_live_resize', False) or not glow_overlaps))):
                    painter.fillRect(event.rect(), gradient)
                    return
                # Only these two 28px strips need alpha compositing. The message
                # viewport itself stays opaque and avoids a full-window repaint.
                ground = vp.ground()
                ratio = self.devicePixelRatioF()
                key = (ground.cacheKey(), getattr(vp, '_ground_rev', 0),
                       y_in_vp, self.width(), self.height(), ratio, self.bottom)
                if key != self._band_key:
                    target_w = max(1, math.ceil(self.width() * ratio))
                    target_h = max(1, math.ceil(self.height() * ratio))
                    image = self._band
                    if (image is None or image.width() != target_w or image.height() != target_h
                            or image.devicePixelRatio() != ratio):
                        image = QPixmap(target_w, target_h)
                        image.setDevicePixelRatio(ratio)
                    image.fill(Qt.GlobalColor.transparent)
                    with QPainter(image) as layer:
                        layer.drawPixmap(0, -y_in_vp, ground)
                        layer.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                        layer.fillRect(QRectF(0, 0, self.width() + 1, self.height() + 1), gradient)
                    self._band_key, self._band = key, image
                painter.drawPixmap(0, 0, self._band)
            else:
                painter.fillRect(event.rect(), gradient)


class _TranscriptContent(QWidget):
    """Scrollable message list host; paints opaquely on solid themes to avoid viewport clears."""

    def __init__(self, transcript):
        super().__init__()
        self._transcript = transcript

    def childEvent(self, event):
        super().childEvent(event)
        if event.type() == QEvent.Type.ChildAdded:
            child = event.child()
            transcript = self._transcript
            top = getattr(transcript, '_top_fade', None)
            bottom = getattr(transcript, '_bottom_fade', None)
            if child is not top and child is not bottom:
                if top is not None and top.parentWidget() is self:
                    top.raise_()
                if bottom is not None and bottom.parentWidget() is self:
                    bottom.raise_()

    def paintEvent(self, event):
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent):
            dirty = event.rect()
            if dirty.isEmpty():
                return
            canvas = theme.token_color('canvas')
            with QPainter(self) as painter:
                for rect in event.region():
                    painter.fillRect(rect, canvas)
                stage = self._transcript.parentWidget()
                composer = getattr(stage, 'composer', None)
                if composer is not None and composer.isVisible():
                    origin = _composer_origin_in(composer, self, stage)
                    glow_rect = QRect(origin, composer.size()).adjusted(-18, -18, 18, 18)
                    if glow_rect.intersects(dirty):
                        painter.setClipRegion(event.region())
                        composer.paint_composer_glow(painter, QRect(origin, composer.size()))
            return
        super().paintEvent(event)


class ChatTranscript(QScrollArea):
    SCROLL_GAP = 16
    _stream_batch = False
    _batch_scroll_dirty = False
    _batch_preview_dirty = False
    _syncing_appearance = False
    _local_backdrop = False
    _opaque_content = False
    _prepared_laid_out_width = None
    artifact_root = None
    _resolved_artifact_root_cache = None
    _scrollbar_width = None
    _pending_scroll_message = None
    _wheel_scroll = None
    editRequested = Signal(object)
    recallRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)
    retryRequested = Signal(object)
    failureStateChanged = Signal(bool)
    loadEarlierRequested = Signal()
    # The left-edge message navigator follows user prompts only. This fires
    # when that set changes, not for every streamed assistant token.
    navigationChanged = Signal()
    # Emitted when a turn's assistant preview or timestamp may have updated;
    # the navigator ignores it unless the hover card is currently open.
    turnPreviewChanged = Signal()

    # 可见把手固定这个宽度：跟参考界面一样，是一条贴着窗口右缘的细灰线，
    # 不是一条能看出厚度的"轨道"。把手右沿与滚动条右缘（即窗口右缘）之间
    # 留这条缝，圆角不至于顶到窗口边框上。
    HANDLE_WIDTH = RevealScrollBar.HANDLE_WIDTH
    HANDLE_RIGHT_GAP = RevealScrollBar.HANDLE_RIGHT_GAP

    @staticmethod
    def _scrollbar_style(width: int) -> str:
        return reveal_scrollbar_style(width)

    def set_reading_inset(self, left: int, right: int) -> None:
        """Place the message viewport inside a wider scroll area.

        The application stretches the scroll area to the stage edge so the
        scrollbar lives against the window edge, while these viewport margins
        keep the text column aligned with the centered composer.
        """
        inset = (max(0, int(left)), max(0, int(right)))
        # Qt defers hidden-widget resize events. Equal margins still need to
        # relayout the scroll area when the welcome screen changes its width.
        if inset == self._reading_inset and self.isVisible():
            return
        self._reading_inset = inset
        self.setViewportMargins(inset[0], 0, inset[1], 0)
        if getattr(self, '_top_fade', None) is not None and not self._restore_depth:
            self._update_edge_fade()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.messages = []
        self._browser_pool: list[ChatTextBrowser] = []
        self._browser_pool_limit = 24
        self.appearance = None
        self.current = None
        self.busy = False
        self.auto_scroll_enabled = True
        self.follow_bottom = True
        self._restore_depth = 0
        self._pending_failure_notify: bool | None = None
        self._restore_preserve_scroll = False
        self._laid_out_width = None
        self._last_scroll_value = 0
        self._user_scroll_up = False
        self._drag_scrolling = False
        self._freeze_scroll_hydrated = False
        # 分隔条拖动期间的过渡态：只排可见行，松手再全量收口（见 begin_live_resize）。
        self._live_resize = False
        self._live_stale = False
        self._has_frozen_live_rows = False
        self._freeze_keep_window = None
        self._freeze_sync_timer = QTimer(self)
        self._freeze_sync_timer.setSingleShot(True)
        self._freeze_sync_timer.setInterval(80)
        self._freeze_sync_timer.timeout.connect(self._flush_deferred_freeze_sync)
        self._relayout_slice_queue = []
        self._relayout_slice_width = None
        self._relayout_slice_timer = QTimer(self)
        self._relayout_slice_timer.setSingleShot(True)
        self._relayout_slice_timer.setInterval(0)
        self._relayout_slice_timer.timeout.connect(self._drain_relayout_slice)
        self._prewarm_slice_queue = []
        self._prewarm_slice_timer = QTimer(self)
        self._prewarm_slice_timer.setSingleShot(True)
        self._prewarm_slice_timer.setInterval(16)
        self._prewarm_slice_timer.timeout.connect(self._drain_prewarm_slice)
        self._reading_position = None
        self._reading_inset = None
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.timeout.connect(self._scroll_bottom)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.set_reading_inset(0, self.SCROLL_GAP)
        # 常驻透明滚动槽：无论是否出现滚动内容，气泡可用宽度都保持不变。
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        # 把手默认隐身，悬停淡入、移开淡出（RevealScrollBar）。
        self.setVerticalScrollBar(RevealScrollBar(self, thumb_length_scale=1.1))
        theme.style_widget(self.verticalScrollBar(), self._scrollbar_style(10))
        self._local_backdrop = False
        self.setViewport(TranscriptViewport(self))
        self.viewport().setAutoFillBackground(False)
        self.edge_fade = None
        self._edge_fade_key = None
        self._solid_fade_key = None
        self.content = _TranscriptContent(self)
        self.content.setProperty('_codepulseDeferredTheme', True)
        self_ref = weakref.ref(self)
        self.content._typography_visible_children = lambda ref=self_ref: (
            list(t._visible_messages()) if (t := ref()) is not None else []
        )
        # Keep edge fades as children of `self.content` pinned to the viewport's
        # top/bottom edges instead of siblings overlapping `self.viewport()`.
        # Sibling overlays make Qt's backing-store scroll-blit bail out to a
        # full-viewport repaint; parenting to `content` preserves true scroll-blit
        # on solid themes while keeping both edge fades continuously visible.
        self._top_fade = TranscriptEdgeFade(self.content, viewport=self.viewport(), transcript=self)
        self._bottom_fade = TranscriptEdgeFade(self.content, bottom=True, viewport=self.viewport(), transcript=self)
        self._appearance_slice_queue = None
        self._appearance_clean_key = None
        self._appearance_slice_timer = QTimer(self)
        self._appearance_slice_timer.setSingleShot(True)
        self._appearance_slice_timer.setInterval(0)
        self._appearance_slice_timer.timeout.connect(self._run_appearance_slice)
        self.rows = QVBoxLayout(self.content)
        self.rows.setContentsMargins(0, self.TOP_MARGIN, 0, self.BOTTOM_MARGIN)
        self.rows.setSpacing(0)
        self.rows.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.rows.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._earlier_count = 0
        self._earlier_turn_count = 0
        self._earlier_history = None
        self._earlier_scheduled = False
        self.setWidget(self.content)
        self.content.setAutoFillBackground(False)
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)
        self.verticalScrollBar().rangeChanged.connect(self._schedule_scroll)
        from codepulse.desktop.chat.desktop_chat_scroll import TranscriptWheelScroll
        self._wheel_scroll = TranscriptWheelScroll(self)
        self._apply_layout()

    def _sync_edge_fade_positions(self) -> None:
        vp = self.viewport()
        height = max(1, vp.height())
        width = vp.width()
        band = round(min(28, height / 3))
        scroll_y = -self.content.y()
        if self._top_fade.isVisible():
            rect = QRect(0, scroll_y, width, band)
            if self._top_fade.geometry() != rect:
                self._top_fade.setGeometry(rect)
        if self._bottom_fade.isVisible():
            rect = QRect(0, scroll_y + height - band, width, band)
            if self._bottom_fade.geometry() != rect:
                self._bottom_fade.setGeometry(rect)

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        self._sync_edge_fade_positions()
        if not (self._opaque_content and dy and dx == 0):
            return
        # When scrolling downward (dy < 0, content moves up), the subtle bottom
        # composer glow painted into the bottom 18px of the viewport would shift
        # upward with the blitted pixels unless that narrow strip is refreshed.
        stage = self.parentWidget()
        composer = getattr(stage, 'composer', None)
        if composer is None or not composer.isVisible():
            return
        vp = self.viewport()
        vp_h, vp_w = vp.height(), vp.width()
        if vp_h <= 20 or vp_w <= 0:
            return
        composer_top = _composer_origin_in(composer, vp, stage).y()
        if composer_top - 18 >= vp_h:
            return
        scroll_y = -self.content.y()
        glow_h = min(vp_h, max(18, vp_h - (composer_top - 18)))
        if dy < 0:
            y0 = max(0, vp_h - glow_h + dy)
            self.content.update(0, scroll_y + y0, vp_w, vp_h - y0)
        else:
            self.content.update(0, scroll_y + max(0, vp_h - glow_h), vp_w, glow_h)

    ROW_SPACING = 14
    TOP_MARGIN = 40
    # 滚到底部时给末条消息（含流式未显示页脚的末行）留出足够呼吸感，
    # 同时完整避开输入卡上缘 18px 柔光区与 28px 底部淡出带。
    BOTTOM_MARGIN = 32

    def _apply_layout(self):
        self.rows.setContentsMargins(0, self.TOP_MARGIN, 0, self.BOTTOM_MARGIN)
        self.rows.setSpacing(0)
        self._sync_row_gaps()

    @staticmethod
    def _ends_with_open_activity(message) -> bool:
        act = getattr(message, 'activity', None)
        if act is None or act.process_content.isHidden():
            return False
        if (
            getattr(message, 'summary_card', None) is not None
            or hasattr(message, 'failure_card')
            or (getattr(message, 'clarification_prompt', None) is not None and not message.clarification_prompt.isHidden())
            or (getattr(message, 'artifacts', None) is not None and not message.artifacts.isHidden())
            or not message.footer_slot.isHidden()
        ):
            return False
        if message._body is not None and not message._body.isHidden():
            return False
        if message.is_dehydrated and message._dehydrated_body_visible:
            return False
        return True

    @staticmethod
    def _ends_with_collapsed_header(message) -> bool:
        act = getattr(message, 'activity', None)
        if act is None or not act.process_content.isHidden() or act.header.isHidden():
            return False
        if act._collapsed_opening is not None and not act._collapsed_opening.isHidden():
            return False
        if (
            getattr(message, 'summary_card', None) is not None
            or hasattr(message, 'failure_card')
            or (getattr(message, 'clarification_prompt', None) is not None and not message.clarification_prompt.isHidden())
            or (getattr(message, 'artifacts', None) is not None and not message.artifacts.isHidden())
            or not message.footer_slot.isHidden()
        ):
            return False
        if message._body is not None and not message._body.isHidden():
            return False
        if message.is_dehydrated and message._dehydrated_body_visible:
            return False
        return True

    @staticmethod
    def _is_visually_empty_continuation(message) -> bool:
        if message.role != 'assistant' or message.turn_head is None:
            return False
        act = getattr(message, 'activity', None)
        if act is not None and (
            not act.header.isHidden()
            or not act.process_content.isHidden()
            or not act.phase_label.isHidden()
            or (act._collapsed_opening is not None and not act._collapsed_opening.isHidden())
        ):
            return False
        if (
            getattr(message, 'summary_card', None) is not None
            or hasattr(message, 'failure_card')
            or (getattr(message, 'clarification_prompt', None) is not None and not message.clarification_prompt.isHidden())
            or (getattr(message, 'artifacts', None) is not None and not message.artifacts.isHidden())
            or not message.footer_slot.isHidden()
        ):
            return False
        if message._body is not None and not message._body.isHidden():
            return False
        if message.is_dehydrated and message._dehydrated_body_visible:
            return False
        return True

    def _sync_row_gaps(self) -> bool:
        """Keep 14px between independent rows while keeping seamless retry continuations flush."""
        changed = False
        prev = None
        for msg in self.messages:
            if not isValid(msg) or (
                msg.isHidden() and msg.testAttribute(Qt.WidgetAttribute.WA_WState_ExplicitShowHide)
            ):
                act = getattr(msg, 'activity', None) if isValid(msg) else None
                if act is not None and getattr(act, '_seamless_tail', False):
                    act._seamless_tail = False
                    act._sync_bottom_margin()
                    changed = True
                continue
            if self._is_visually_empty_continuation(msg):
                act = getattr(msg, 'activity', None)
                if act is not None and getattr(act, '_seamless_tail', False):
                    act._seamless_tail = False
                    act._sync_bottom_margin()
                    changed = True
                if getattr(msg, '_row_top_gap', None) != 0:
                    msg._row_top_gap = 0
                    margins = msg.row_layout.contentsMargins()
                    if (margins.left(), margins.top(), margins.right(), margins.bottom()) != (0, 0, 0, 0):
                        msg.row_layout.setContentsMargins(0, 0, 0, 0)
                    changed = True
                continue
            gap = 0
            seamless_prev = False
            if prev is not None:
                same_turn = (
                    msg.role == 'assistant'
                    and prev.role == 'assistant'
                    and msg.turn_head is not None
                    and (prev.turn_head or prev) is msg.turn_head
                )
                if same_turn and self._ends_with_open_activity(prev) and msg.activity is not None and not msg.activity.process_content.isHidden():
                    gap = 2
                    seamless_prev = True
                elif same_turn and self._ends_with_collapsed_header(prev) and (msg.activity is None or msg.activity.process_content.isHidden()):
                    gap = 6
                else:
                    gap = self.ROW_SPACING
            prev_act = getattr(prev, 'activity', None) if prev is not None else None
            if prev_act is not None and getattr(prev_act, '_seamless_tail', False) != seamless_prev:
                prev_act._seamless_tail = seamless_prev
                prev_act._sync_bottom_margin()
                changed = True
            if getattr(msg, '_row_top_gap', None) != gap:
                msg._row_top_gap = gap
                margins = msg.row_layout.contentsMargins()
                if (margins.left(), margins.top(), margins.right(), margins.bottom()) != (0, gap, 0, 0):
                    msg.row_layout.setContentsMargins(0, gap, 0, 0)
                changed = True
            prev = msg
        if prev is not None:
            prev_act = getattr(prev, 'activity', None)
            if prev_act is not None and getattr(prev_act, '_seamless_tail', False):
                prev_act._seamless_tail = False
                prev_act._sync_bottom_margin()
                changed = True
        return changed

    def _scroll_changed(self, value):
        if self._restore_depth:
            self._last_scroll_value = value
            return
        self._reading_position = None
        self._pending_scroll_message = None
        wheel = getattr(self, '_wheel_scroll', None)
        leaving_bottom = (
            (wheel is not None and wheel.applying and wheel.target < wheel.start)
            or getattr(self, '_user_scroll_up', False)
            or (self.verticalScrollBar().isSliderDown() and value < getattr(self, '_last_scroll_value', value))
        )
        self._last_scroll_value = value
        downward_wheel = (wheel is not None and wheel.applying
                          and wheel.target >= wheel.start)
        # Early easing frames can still be inside the 24px bottom tolerance.
        # A streamed token must not pull an upward gesture back to the bottom,
        # nor may a downward wheel frame cancel an active bottom-follow stream.
        self.follow_bottom = (
            (value >= self.verticalScrollBar().maximum() - 24 or (downward_wheel and self.follow_bottom))
            and not leaving_bottom
        )
        if (self._live_resize or self._relayout_slice_queue) and any(
            getattr(m, '_live_frozen', False) for m in self._visible_messages()
        ):
            self._relayout_rows(changed=(), transient=True)
        self._sync_viewport_freeze()
        hovered_targets = self._visible_messages()
        for message in hovered_targets:
            body = getattr(message, '_body', None)
            if body is not None and getattr(body, '_hover_link', None) is not None:
                body.sync_hover_from_cursor()
            if getattr(message, '_hovered_code', -1) >= 0:
                message._sync_code_hover_from_cursor()
        self._sync_visible_appearance()
        self._update_edge_fade()
        self._check_earlier_history()

    def _check_earlier_history(self):
        bar = self.verticalScrollBar()
        if (self._restore_depth or not self.isVisible() or not self._earlier_count
                or self._earlier_scheduled or self.follow_bottom and bar.maximum() > 0
                or bar.value() > max(600, 2 * self.viewport().height())):
            return
        self._earlier_scheduled = True
        QTimer.singleShot(0, self, self._request_earlier_history)

    def is_scrolling(self) -> bool:
        """用户手正放在滚动上（滚轮缓动中、拖住滚动条或拖选外缘自动滚动）。

        历史分页要按这个让路：造一条消息约 20ms，正好落在读者往上滚的那几帧里，
        表现就是"滑到顶部附近卡一下"。
        """
        wheel = getattr(self, '_wheel_scroll', None)
        return (
            self.verticalScrollBar().isSliderDown()
            or bool(getattr(self, '_drag_scrolling', False))
            or (wheel is not None and wheel.timer.isActive())
        )

    def _request_earlier_history(self):
        self._earlier_scheduled = False
        if self.isVisible() and self._earlier_count:
            self.loadEarlierRequested.emit()

    def event(self, event):
        if event.type() == QEvent.Type.Wheel:
            point = event.position().toPoint()
            if self.rect().contains(point) and not self.viewport().geometry().contains(point):
                # Reading insets belong to the frame, outside Qt's viewport
                # event remapping. Use the same native wheel path there, while
                # leaving child editors and nested result scrollers alone.
                self.wheelEvent(event)
                return event.isAccepted()
        return super().event(event)

    def wheelEvent(self, event):
        self._pending_scroll_message = None
        self._user_scroll_up = (
            (event.angleDelta().y() > 0 or event.pixelDelta().y() > 0)
            and not (event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        )
        try:
            if not self._wheel_scroll.wheel(event):
                super().wheelEvent(event)
            else:
                event.accept()
        finally:
            self._user_scroll_up = False
        if event.angleDelta().y() > 0 or event.pixelDelta().y() > 0:
            self._check_earlier_history()

    def _sync_visible_appearance(self, *, smooth=False, slicer=None):
        if self.appearance is None or self._restore_depth or self._syncing_appearance:
            return
        if slicer is None and theme.is_restyle_active():
            return
        signature = message_appearance_signature(self.appearance)
        scale = typography.ui_scale()
        clean_key = (signature, scale)
        if not smooth and self._appearance_slice_queue is None and self._appearance_clean_key == clean_key:
            return
        visible = list(self._visible_messages())
        pending = [
            message for message in visible
            if smooth or not (
                getattr(message, '_synced_appearance_key', None) == clean_key
                and getattr(message, '_appearance_signature', None) == signature
            )
        ]
        if not pending:
            if not smooth and self._appearance_slice_queue is None and len(visible) >= len(self.messages):
                self._appearance_clean_key = clean_key
            return
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        self._syncing_appearance = True
        self._restore_depth += 1
        try:
            scaling = scaling_controller()
            # 进行中的一轮里，当前流式消息往往是最长的那条：逐条重贴照旧同步会
            # 把事件循环又独占十几到几十毫秒（见 `theme.refresh_widgets` 的
            # `yield_ms`）。主题切换期间（调用方传 smooth）逐条之间也 tick 一下
            # 切片阀——那把阀是整条重贴链（窗口 → 消息）共用的 8ms 节拍。
            yield_ms = 4 if smooth else None
            changed = False
            for message in pending:
                if self._apply_message_appearance(
                        message, self.appearance, None, scale=scale, scaling=scaling,
                        signature=signature, full=True, yield_ms=yield_ms):
                    self._commit_row_geometry(message)
                    changed = True
                    if slicer is not None:
                        slicer.tick()
            if changed:
                self.rows.invalidate()
                self.rows.activate()
                self._sync_content_size()
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                self.follow_bottom = following
            if not smooth and self._appearance_slice_queue is None and len(visible) >= len(self.messages):
                self._appearance_clean_key = clean_key
        finally:
            self._restore_depth -= 1
            self._syncing_appearance = False

    def _visible_messages(self):
        # Rows are laid out in message order. Read current geometry rather than
        # maintaining a second index that can go stale after streaming/reflow.
        top = self.verticalScrollBar().value()
        bottom = top + self.viewport().height()
        first = bisect_left(self.messages, top, key=lambda message: message.y() + message.height())
        for index in range(first, len(self.messages)):
            message = self.messages[index]
            if message.y() > bottom:
                break
            yield message

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_visible_appearance()
        self._check_earlier_history()

    def paintEvent(self, event):
        if getattr(self, '_local_backdrop', False):
            dirty = event.rect()
            if dirty.isEmpty():
                return
            host = self.window()
            solid = desktop_backdrop.is_solid_backdrop(host)
            if (desktop_backdrop.is_lightweight_mode(host)
                    or (solid and not getattr(host, '_background_fade_start', 0))):
                with QPainter(self.viewport()) as painter:
                    canvas = theme.token_color('canvas')
                    for rect in event.region():
                        painter.fillRect(rect, canvas)
                    stage = self.parentWidget()
                    composer = getattr(stage, 'composer', None)
                    if composer is not None and composer.isVisible():
                        origin = _composer_origin_in(composer, self.viewport(), stage)
                        glow_rect = QRect(origin, composer.size()).adjusted(-18, -18, 18, 18)
                        if glow_rect.intersects(dirty):
                            painter.setClipRegion(event.region())
                            composer.paint_composer_glow(painter, QRect(origin, composer.size()))
                return
            ground = self.viewport().ground()
            ratio = ground.devicePixelRatioF() or 1.0
            with QPainter(self.viewport()) as painter:
                src = QRectF(dirty.x() * ratio, dirty.y() * ratio,
                             dirty.width() * ratio, dirty.height() * ratio)
                painter.drawPixmap(QRectF(dirty), ground, src)
        else:
            super().paintEvent(event)

    def _ensure_edge_fade(self):
        if self.edge_fade is None or self.viewport().graphicsEffect() is not self.edge_fade:
            self.edge_fade = QGraphicsOpacityEffect(self.viewport())
            self.edge_fade.setOpacity(1.)
            self.viewport().setGraphicsEffect(self.edge_fade)
            self._edge_fade_key = None
        return self.edge_fade

    def _detach_edge_fade(self):
        if self.edge_fade is not None or self.viewport().graphicsEffect() is not None:
            self.viewport().setGraphicsEffect(None)
            self.edge_fade = None
            self._edge_fade_key = None

    def _apply_edge_fade_mask(self, height, top, bottom):
        effect = self._ensure_edge_fade()
        effect.setEnabled(top or bottom)
        if not (top or bottom):
            return
        key = (height, top, bottom)
        if key == self._edge_fade_key:
            return
        # Keep the middle fully opaque, including in a short viewport.
        band = min(28., height/3)
        mask = QLinearGradient(0, 0, 0, height)
        mask.setColorAt(0, Qt.GlobalColor.transparent if top else Qt.GlobalColor.black)
        mask.setColorAt(band/height, Qt.GlobalColor.black)
        mask.setColorAt(1-band/height, Qt.GlobalColor.black)
        mask.setColorAt(1, Qt.GlobalColor.transparent if bottom else Qt.GlobalColor.black)
        effect.setOpacityMask(QBrush(mask))
        self._edge_fade_key = key

    def _update_edge_fade(self):
        """Fade only edges with hidden content, leaving the wallpaper visible."""
        stage = self.parentWidget()
        if isinstance(stage, TranscriptStage):
            stage.sync_opaque_backdrop()
        bar = self.verticalScrollBar()
        height = max(1, self.viewport().height())
        top = bar.value() > bar.minimum()
        bottom = bar.value() < bar.maximum()
        host = self.window()
        solid = (getattr(host, 'main_panel', None) is not None
                 and desktop_backdrop.is_solid_backdrop(host))
        # 纯色档也要用本地缓存底：透明视口每滚动一像素，暴露出来的那一条都要
        # 从主面板玻璃（路径 + 圆角）到阅读栏薄纱、输入卡辉光整条链重画一遍，
        # 单帧 10–20ms。缓存底把这一条变成一次 `drawPixmap`，位块传输也回来了。
        # 纯色档的薄纱渐变本就为空（`reading_lane_stops` 无壁纸返回 None），
        # 所以两种档位画出来是同一张图。
        local = self.viewport().supports_ground()
        if local != self._local_backdrop:
            self._local_backdrop = local
            self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, local)
            self.viewport().update()
        opaque_content = bool(
            local
            and solid
            and not getattr(host, '_background_fade_start', 0)
        )
        if opaque_content != self._opaque_content:
            self._opaque_content = opaque_content
            self.content.setAutoFillBackground(opaque_content)
            self.content.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque_content)
            self.content.update()
        # Both wallpaper and solid themes paint their own fixed ground. Only
        # standalone transcripts retain the original viewport opacity mask.
        overlays = solid or local
        if overlays:
            # Any attached QGraphicsEffect (even disabled) makes Qt's occlusion
            # culler treat the viewport as non-opaque and repaint ancestors.
            self._detach_edge_fade()
        else:
            self._apply_edge_fade_mask(height, top, bottom)
        solid_key = (
            overlays, local, top, bottom, self.viewport().geometry(),
            self._live_resize,
            desktop_backdrop.backdrop_signature(host) if getattr(host, 'main_panel', None) is not None else theme.current(),
        )
        if solid_key != self._solid_fade_key:
            vp = self.viewport()
            scroll_y = -self.content.y()
            band = round(min(28, height / 3))
            for overlay, visible, y in ((self._top_fade, top, 0),
                                         (self._bottom_fade, bottom, height - band)):
                show_overlay = overlays and visible
                if show_overlay:
                    overlay.setGeometry(0, scroll_y + y, vp.width(), band)
                overlay.setVisible(show_overlay)
                if show_overlay:
                    overlay.raise_()
                    overlay.update()
            self._solid_fade_key = solid_key
        else:
            self._sync_edge_fade_positions()

    def _schedule_scroll(self, *_):
        if self._restore_depth:
            return
        if self._stream_batch:
            self._batch_scroll_dirty = True
            return
        self._update_edge_fade()
        if not getattr(self, "auto_scroll_enabled", True):
            self.follow_bottom = False
            return
        if self.follow_bottom and not self._scroll_timer.isActive():
            self._scroll_timer.start(0)

    def _emit_turn_preview(self):
        if self._restore_depth != 0:
            return
        if self._stream_batch:
            self._batch_preview_dirty = True
            return
        self.turnPreviewChanged.emit()

    def end_stream_batch(self):
        if self._batch_scroll_dirty:
            self._batch_scroll_dirty = False
            self._schedule_scroll()
        if self._batch_preview_dirty:
            self._batch_preview_dirty = False
            self._emit_turn_preview()

    def follow_latest(self):
        """Follow the newest message, including after an asynchronous page swap."""
        self._wheel_scroll.stop()
        if not getattr(self, "auto_scroll_enabled", True):
            self.follow_bottom = False
            self._scroll_timer.stop()
            self._update_edge_fade()
            return
        self.follow_bottom = True
        self._scroll_timer.stop()
        self._update_edge_fade()
        # Let a pending layout settle before asking for the new maximum.  The
        # timer call is also what streaming uses, so it stays correct while a
        # response is still growing.
        self._scroll_timer.start(0)

    def _scroll_bottom(self):
        if self.follow_bottom and getattr(self, "auto_scroll_enabled", True):
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def _relayout_rows(self, *, force=False, changed=None, adopt_width=False, transient=False):
        """Commit wrapped row heights and the scroll range before painting.

        A QTextBrowser can update its document height immediately while its
        parent QLayouts still have a posted LayoutRequest. Letting that state
        paint exposes the old content height, then a second scroll correction.

        The second pass exists for **width changes**: rich documents rewrap and
        grow during the first pass, so their hints must settle once more. A
        row-local change (one streaming token, one inserted history page) does
        not rewrap anything, so it is measured once — running both passes
        unconditionally doubled the cost of every streamed frame.

        `transient` is the divider-drag frame: the width is an in-between value
        that will change again within 16ms, so only the rows inside the viewport
        are rewrapped (one pass). Offscreen rows keep their old heights and the
        width is **not** recorded as laid out — `end_live_resize` runs the full
        two-pass settle when the pointer is released.
        """
        available_width = max(150, self.viewport().width())
        if force and not transient:
            self._cancel_deferred_relayout()
        if transient and not force:
            passes = 1
        else:
            passes = 2 if (force or available_width != self._laid_out_width) else 1
        for pass_index in range(passes):
            available = max(150, self.viewport().width())
            reflow_all = force or available != self._laid_out_width
            if reflow_all:
                # A width change can grow rich documents during the first
                # pass; settle all those row hints in the second pass too.
                changed = None
            # A streaming frame changes one row. Invalidating every historical
            # column twice per token makes cost grow with the whole transcript.
            # A real width change still reflows every row, including offscreen
            # ones, so scroll ranges and reading anchors remain exact.
            if transient and not force:
                reflow_all = False
                self._live_stale = True
                targets = list(self._visible_messages())
                for message in targets:
                    self._unfreeze_live_row(message)
                self._release_offscreen_widths(targets, available)
            elif not force and not reflow_all and not adopt_width and changed is not None:
                self._cancel_deferred_relayout()
                targets = changed
                for message in targets:
                    self._unfreeze_live_row(message)
            else:
                self._cancel_deferred_relayout()
                self._unfreeze_all_live_rows()
                targets = self.messages if reflow_all or changed is None else changed
            gaps_changed = pass_index == 0 and self._sync_row_gaps()
            check_settle = pass_index == 0 and passes > 1
            before_min = self.rows.minimumSize() if check_settle else None
            before_content = self.content.size() if check_settle else None
            before_heights = tuple(m.height() for m in targets) if check_settle else ()
            any_row_changed = gaps_changed
            rows_was_enabled = len(targets) > 1 and self.rows.isEnabled()
            if rows_was_enabled:
                self.rows.setEnabled(False)
            try:
                for message in targets:
                    if getattr(message, "is_dehydrated", False):
                        if (self._restore_depth > 0
                                and not getattr(message, "_live_frozen", False)):
                            message.ensure_hydrated(self._acquire_browser)
                            if self.appearance is not None:
                                self._apply_message_appearance(message, self.appearance, None, full=True)
                        else:
                            continue
                    # Older rows arrive from an offscreen page with its own viewport
                    # width. Reflow them even when this viewport has not resized.
                    row_changed = reflow_all or adopt_width or message._available_width != available
                    if row_changed:
                        any_row_changed = True
                        message.set_width(available)
                    elif transient and not force:
                        continue
                    self._commit_row_geometry(message)
            finally:
                if rows_was_enabled:
                    self.rows.setEnabled(True)
            # Perf probe: how much of the transcript this call re-measured.
            self._last_reflow = (len(targets), reflow_all)
            if not transient:
                # 过渡宽度不当真：记下来会让松手那次以为"宽度已经排好了"，
                # 于是跳过全量重排，离屏行永远停在旧宽度。
                self._laid_out_width = available
            force = False
            if any_row_changed or not transient or not self._laid_out_width:
                self.rows.invalidate()
                self.rows.activate()
            self._sync_content_size()
            # `self.rows.activate()` 刚给每一行落了新宽度，只会给子行投递异步
            # LayoutRequest；拖动帧随后会同步 `repaint()`，必须当场激活右对齐
            # 用户行的 `row_layout`，气泡才不会停在旧的偏右坐标被视口裁掉。
            if any_row_changed or not transient:
                local_only = changed is not None and not reflow_all and not adopt_width
                row_targets = targets if (transient or local_only) else self._visible_messages()
                for message in row_targets:
                    if message.role == "user" and message.row_layout.isEnabled():
                        message.row_layout.activate()
            if check_settle:
                after_width = max(150, self.viewport().width())
                after_heights = tuple(m.height() for m in targets)
                if (after_width == available
                        and after_heights == before_heights
                        and self.rows.minimumSize() == before_min
                        and self.content.size() == before_content):
                    break

    def _sync_content_size(self) -> None:
        minimum = self.rows.minimumSize()
        target_size = QSize(max(self.viewport().width(), minimum.width()),
                            max(self.viewport().height(), minimum.height()))
        if self.content.size() != target_size:
            self.content.resize(target_size)
            self.rows.activate()

    def _freeze_live_row(self, message):
        if getattr(message, '_live_frozen', False):
            return
        height = message.height() if message.height() > 0 else message.sizeHint().height()
        column = message.column
        message._frozen_col_min_w = column.minimumWidth()
        if column.minimumWidth() > 0:
            column.setMinimumWidth(0)
        bubble = message.user_bubble
        message._frozen_bubble_min_w = bubble.minimumWidth() if bubble is not None else 0
        if bubble is not None and bubble.minimumWidth() > 0:
            bubble.setMinimumWidth(0)
        message.row_layout.setEnabled(False)
        message.column_layout.setEnabled(False)
        if bubble is not None:
            bubble.layout().setEnabled(False)
        message.setFixedHeight(max(1, height))
        message._live_frozen = True
        self._has_frozen_live_rows = True

    def _acquire_browser(self) -> ChatTextBrowser:
        while self._browser_pool:
            browser = self._browser_pool.pop()
            if isValid(browser):
                return browser
        return ChatTextBrowser()

    def _release_browser(self, browser: ChatTextBrowser) -> None:
        if browser is None or not isValid(browser):
            return
        browser.hide()
        if len(self._browser_pool) >= self._browser_pool_limit:
            browser.setParent(None)
            browser.deleteLater()
            return
        browser.clear()
        doc = browser.document()
        doc.setModified(False)
        doc.setTextWidth(-1)
        browser._inline_codes = ()
        browser._code_cards = ()
        browser._natural_width_cache = None
        browser._last_reflow_width = None
        browser._hover_link = None
        browser._hovered_code = -1
        browser._owner_message_ref = None
        browser._cards_sig_cache = None
        browser._paint_cache = None
        browser._prefix_layer = None
        browser.setMinimumHeight(0)
        browser.setMaximumHeight(16777215)
        browser.setParent(None)
        self._browser_pool.append(browser)

    def release_idle_buffers(self) -> None:
        """Drop transient offscreen browser pool and backdrop pixmaps while parked."""
        while self._browser_pool:
            browser = self._browser_pool.pop()
            if isValid(browser):
                browser.hide()
                browser.setParent(None)
                browser.deleteLater()
        vp = self.viewport()
        if vp is not None and hasattr(vp, "_ground"):
            vp._ground = None
            vp._ground_key = None
        for attr in ("_top_fade", "_bottom_fade"):
            fade = getattr(self, attr, None)
            if fade is not None and hasattr(fade, "_band"):
                fade._band = None
                fade._band_key = None

    def dispose_resources(self) -> None:
        """Stop background timers, clear transient pools/references, and schedule deletion."""
        for attr in (
            "_freeze_sync_timer",
            "_relayout_slice_timer",
            "_prewarm_slice_timer",
            "_scroll_timer",
            "_appearance_slice_timer",
        ):
            timer = getattr(self, attr, None)
            if timer is not None and isValid(timer):
                timer.stop()
        wheel = getattr(self, "_wheel_scroll", None)
        if wheel is not None and hasattr(wheel, "timer") and isValid(wheel.timer):
            wheel.timer.stop()
        self._relayout_slice_queue.clear()
        self._prewarm_slice_queue.clear()
        self._appearance_slice_queue = None
        self._earlier_history = None
        if hasattr(self, "_session_file_history"):
            self._session_file_history = None
        self.release_idle_buffers()
        self.hide()
        self.setParent(None)
        self.deleteLater()

    def virtualization_stats(self) -> dict[str, int]:
        total = len(self.messages)
        dehydrated = sum(1 for m in self.messages if getattr(m, "is_dehydrated", False))
        return {
            "total_rows": total,
            "hydrated_rows": total - dehydrated,
            "dehydrated_rows": dehydrated,
            "pool_size": len(self._browser_pool),
        }

    def _unfreeze_live_row(self, message):
        was_dehydrated = bool(getattr(message, "is_dehydrated", False))
        if was_dehydrated:
            message.ensure_hydrated(self._acquire_browser)
            if self.appearance is not None:
                sig = message_appearance_signature(self.appearance)
                if getattr(message, "_appearance_signature", None) != sig:
                    scale = typography.ui_scale()
                    scaling = scaling_controller()
                    if (getattr(message, "_row_style_signature", None) == sig
                            and message.font_size == self.appearance.chat_font_size
                            and message.font_family == self.appearance.chat_font_family
                            and (scaling is None or getattr(message, "_typography_scale", scale) == scale)):
                        message.stream_animation = getattr(self.appearance, "stream_animation", True)
                        message._show_elapsed = self.appearance.show_elapsed
                        if message.activity is not None:
                            message.activity.set_show_elapsed(message._show_elapsed)
                        message._appearance_signature = sig
                        message._synced_appearance_key = (sig, scale)
                    else:
                        self._apply_message_appearance(
                            message, self.appearance, None, scale=scale, scaling=scaling, signature=sig, full=True
                        )
        if not getattr(message, '_live_frozen', False):
            return
        message._live_frozen = False
        message.setMinimumHeight(0)
        message.setMaximumHeight(16777215)
        col_min_w = getattr(message, '_frozen_col_min_w', None)
        if col_min_w is not None:
            delattr(message, '_frozen_col_min_w')
            if col_min_w > 0 and message.column.maximumWidth() >= col_min_w:
                message.column.setMinimumWidth(col_min_w)
        bubble = message.user_bubble
        bubble_min_w = getattr(message, '_frozen_bubble_min_w', None)
        if bubble_min_w is not None:
            delattr(message, '_frozen_bubble_min_w')
            if bubble is not None and bubble_min_w > 0 and bubble.maximumWidth() >= bubble_min_w:
                bubble.setMinimumWidth(bubble_min_w)
        if bubble is not None:
            bubble.layout().setEnabled(True)
        message.column_layout.setEnabled(True)
        message.row_layout.setEnabled(True)
        if was_dehydrated and message.column.minimumWidth() == 0 and message._available_width > 0:
            message.set_width(self._laid_out_width or message._available_width)

    def _unfreeze_all_live_rows(self):
        self._freeze_keep_window = None
        if not self._has_frozen_live_rows:
            return
        remaining_frozen = False
        for message in self.messages:
            if getattr(message, "is_dehydrated", False):
                if getattr(message, "_live_frozen", False):
                    remaining_frozen = True
                continue
            if getattr(message, '_live_frozen', False):
                self._unfreeze_live_row(message)
        self._has_frozen_live_rows = remaining_frozen

    def _release_offscreen_widths(self, visible, available):
        """过渡宽度下，别让离屏行把内容区撑宽或被 content.resize 逐条重排。

        离屏行在拖动中不换行（见 `begin_live_resize`）。若不锁住它们的内部布局并
        放开最小宽度，内容区每次改宽都会沿 `rows` 级联触发全部历史行（及内部
        `ChatTextBrowser`、代码块覆层、应用级事件过滤器）的缩放与布局计算；
        把离屏行临时定高并冻结内部布局，仅保留外层高度供滚动条计高，松手那次
        `_unfreeze_all_live_rows` + 全量 `set_width` 再统一收口。
        """
        shown = {id(message) for message in visible}
        for message in self.messages:
            if id(message) in shown:
                continue
            self._freeze_live_row(message)

    def _flush_deferred_freeze_sync(self):
        if self.is_scrolling():
            self._freeze_sync_timer.start()
            return
        self._sync_viewport_freeze(_allow_defer=False)

    def _sync_viewport_freeze(self, *, _allow_defer: bool = True, _incremental_buffer: bool = True):
        """Freeze offscreen message layouts far from the reading viewport to keep scrolling/streaming O(1)."""
        if (self._restore_depth or self._live_resize or self._relayout_slice_queue
                or len(self.messages) <= 28):
            return
        vp_h = self.viewport().height()
        if vp_h <= 0:
            return
        top = self.verticalScrollBar().value()
        bottom = top + vp_h
        first = bisect_left(self.messages, top, key=lambda message: message.y() + message.height())
        last = first
        count = len(self.messages)
        while last < count and self.messages[last].y() <= bottom:
            last += 1
        keep_lo = max(0, first - 8)
        keep_hi = min(count, last + 8)
        available = max(150, self.viewport().width())
        cur = self.current
        cur_id = id(cur) if cur is not None else 0
        key = (keep_lo, keep_hi, available, count, cur_id)
        prev = self._freeze_keep_window
        if prev == key and not getattr(self, "_freeze_scroll_hydrated", False):
            return
        # While active wheel easing or scrollbar dragging is in progress, hydrate
        # visible entering rows immediately so scrolled messages never appear blank,
        # while deferring offscreen buffer hydration and dehydration until idle.
        if _allow_defer and self.is_scrolling():
            self._prewarm_slice_timer.stop()
            needs_relayout = False
            following = self.follow_bottom
            anchor = None if following else self._reading_anchor()
            scaling = scaling_controller()
            if scaling is not None:
                scaling.hold()
            self._restore_depth += 1
            try:
                for idx in range(first, last):
                    message = self.messages[idx]
                    if getattr(message, "is_dehydrated", False) or (
                        getattr(message, "_live_frozen", False) and message._available_width != available
                    ):
                        self._unfreeze_live_row(message)
                        if message._available_width != available:
                            message.set_width(available)
                        self._commit_row_geometry(message)
                        needs_relayout = True
                        self._freeze_scroll_hydrated = True
                if needs_relayout:
                    self.rows.activate()
                    self._sync_content_size()
                    if following:
                        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                    else:
                        self._restore_reading_anchor(anchor)
                        # Hydration/unfreeze changes row widths from pre-hydration defaults;
                        # clear cached anchor so the next resize reads settled geometry.
                        self._reading_position = None
                    self.follow_bottom = following
            finally:
                self._restore_depth -= 1
                if scaling is not None:
                    scaling.release()
            if not needs_relayout or (keep_lo, keep_hi) != (first, last):
                self._freeze_sync_timer.start()
            return
        self._freeze_scroll_hydrated = False
        self._prewarm_slice_queue.clear()
        self._prewarm_slice_timer.stop()
        # 只有视口内的行必须当场重建，否则读者会看到半屏空白。视口外那圈
        # 缓冲行改为逐片预热：单行重建实测 7–10ms（cProfile：markdown 解析只占
        # ~2ms，其余是 `QTextBrowser` 重建 + `insertWidget` 进布局 + `show()` 的
        # Qt 侧开销），一帧里补十几行就是 60–90ms 的顿挫。
        immediate_lo = max(keep_lo, first)
        immediate_hi = min(keep_hi, last)
        prewarm = []
        needs_relayout = False
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        scaling = scaling_controller()
        if scaling is not None:
            scaling.hold()
        self._restore_depth += 1
        try:
            if prev is not None and prev[2] == available and prev[3] == count and prev[4] == cur_id:
                prev_lo, prev_hi = prev[0], prev[1]
                for idx in range(count):
                    if keep_lo <= idx < keep_hi:
                        continue
                    message = self.messages[idx]
                    if (not getattr(message, 'is_dehydrated', False)
                            and message is not cur and not message._generating
                            and message._available_width > 0 and message.height() > 0
                            and message.can_dehydrate()):
                        self._freeze_live_row(message)
                        if not message.dehydrate(self._release_browser):
                            self._unfreeze_live_row(message)
                for idx in range(keep_lo, keep_hi):
                    message = self.messages[idx]
                    if not (getattr(message, '_live_frozen', False) or getattr(message, 'is_dehydrated', False)):
                        continue
                    if immediate_lo <= idx < immediate_hi or message is cur or message._generating or not _incremental_buffer:
                        self._unfreeze_live_row(message)
                        if message._available_width != available:
                            message.set_width(available)
                        self._commit_row_geometry(message)
                        needs_relayout = True
                    elif idx < prev_lo or idx >= prev_hi or getattr(message, 'is_dehydrated', False):
                        prewarm.append(message)
            else:
                for idx, message in enumerate(self.messages):
                    if keep_lo <= idx < keep_hi or message is cur or message._generating:
                        if not (getattr(message, '_live_frozen', False) or getattr(message, 'is_dehydrated', False)):
                            continue
                        if immediate_lo <= idx < immediate_hi or message is cur or message._generating or not _incremental_buffer:
                            self._unfreeze_live_row(message)
                            if message._available_width != available:
                                message.set_width(available)
                            self._commit_row_geometry(message)
                            needs_relayout = True
                        else:
                            prewarm.append(message)
                    elif (message._available_width > 0 and message.height() > 0
                          and message.can_dehydrate()):
                        self._freeze_live_row(message)
                        if not message.dehydrate(self._release_browser):
                            self._unfreeze_live_row(message)
            if needs_relayout:
                self.rows.activate()
                self._sync_content_size()
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                    self._reading_position = None
                self.follow_bottom = following
        finally:
            self._restore_depth -= 1
            if scaling is not None:
                scaling.release()
        self._freeze_keep_window = key
        if prewarm:
            self._prewarm_slice_queue = prewarm
            self._prewarm_slice_timer.start()

    def _drain_prewarm_slice(self) -> None:
        if not self._prewarm_slice_queue:
            return
        if self._restore_depth or self._live_resize or self.is_scrolling():
            self._prewarm_slice_timer.start(16)
            return
        available = max(150, self.viewport().width())
        msg_set = set(self.messages)
        batch = []
        while self._prewarm_slice_queue and len(batch) < 1:
            msg = self._prewarm_slice_queue.pop(0)
            if msg in msg_set and (getattr(msg, "_live_frozen", False) or getattr(msg, "is_dehydrated", False)):
                batch.append(msg)
        if batch:
            following = self.follow_bottom
            anchor = None if following else self._reading_anchor()
            self._restore_depth += 1
            scaling = scaling_controller()
            if scaling is not None:
                scaling.hold()
            try:
                for message in batch:
                    msg_updates = message.updatesEnabled()
                    if msg_updates:
                        message.setUpdatesEnabled(False)
                    try:
                        self._unfreeze_live_row(message)
                        if message._available_width != available:
                            message.set_width(available)
                        self._commit_row_geometry(message)
                    finally:
                        if msg_updates:
                            message.setUpdatesEnabled(True)
                self.rows.activate()
                self._sync_content_size()
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                    self._reading_position = None
                self.follow_bottom = following
            finally:
                if scaling is not None:
                    scaling.release()
                self._restore_depth -= 1
        if self._prewarm_slice_queue:
            # 一次一行、隔一帧再补：预热的是视口外的行，晚几帧看不出来，
            # 但连着补会让每一帧都被单行 7–10ms 的重建占满。
            self._prewarm_slice_timer.start(16)

    @staticmethod
    def _is_inner_scrollable(browser) -> bool:
        """Whether a child text widget scrolls independently inside a capped viewport.

        Its ``cursorRect().y()`` shifts as its own scrollbar moves; anchoring the
        outer transcript to such a cursor turns inner downward auto-scroll
        (for example, live reasoning) into outer upward scrolling.
        """
        bar = browser.verticalScrollBar()
        return (browser.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                or (bar is not None and (bar.maximum() > bar.minimum() or bar.value() != 0)))

    def _reading_anchor(self):
        """Keep the visible text, rather than a stale pixel scroll value."""
        if self._reading_position is not None:
            reference, position, offset = self._reading_position
            widget = reference()
            if (widget is not None and isValid(widget) and widget.isVisible()
                    and (position is None or not self._is_inner_scrollable(widget))):
                return widget, position, offset
            self._reading_position = None
        # Rows are ordered by y, so the first row that intersects the viewport
        # is a bisect away. Scanning from `messages[0]` mapped every historical
        # row into the viewport on each relayout — the same O(history) walk
        # `_visible_messages()` already replaced.
        viewport_top = self.verticalScrollBar().value()
        first = bisect_left(self.messages, viewport_top,
                            key=lambda message: message.y() + message.height())
        for message in self.messages[first:]:
            top = message.mapTo(self.viewport(), QPoint()).y()
            if getattr(message, "is_dehydrated", False) or message._body is None:
                browsers = []
            elif message.activity is None or message.activity.process_content.isHidden():
                browsers = [message.body] if message.body.isVisible() else []
            else:
                browsers = message.findChildren(QTextBrowser) + message.findChildren(QPlainTextEdit)
                browsers = [browser for browser in browsers
                            if browser.isVisible() and not self._is_inner_scrollable(browser)]
                browsers.sort(key=lambda browser: browser.viewport().mapTo(self.viewport(), QPoint()).y())
            for browser in browsers:
                if self._is_inner_scrollable(browser):
                    continue
                origin = browser.viewport().mapTo(self.viewport(), QPoint()).y()
                if origin + browser.viewport().height() <= 0:
                    continue
                if origin > 0 and top < 0:
                    # The viewport top sits in non-document rows above this
                    # browser (such as tool records or live reasoning). Anchor
                    # the message row instead of jumping to a lower browser.
                    break
                cursor = browser.cursorForPosition(QPoint(0, max(0, -origin)))
                offset = origin + browser.cursorRect(cursor).y()
                self._reading_position = weakref.ref(browser), cursor.position(), offset
                return browser, cursor.position(), offset
            if top + message.height() > 0:
                self._reading_position = weakref.ref(message), None, top
                return message, None, top
        return None

    def _restore_reading_anchor(self, anchor):
        if anchor is None:
            return
        widget, position, offset = anchor
        if not isValid(widget) or not widget.isVisible():
            if self._reading_position is not None and self._reading_position[0]() is widget:
                self._reading_position = None
            return
        if position is None:
            y = widget.mapTo(self.content, QPoint()).y()
        else:
            if self._is_inner_scrollable(widget):
                if self._reading_position is not None and self._reading_position[0]() is widget:
                    self._reading_position = None
                return
            cursor = QTextCursor(widget.document())
            cursor.setPosition(min(position, widget.document().characterCount()-1))
            y = widget.viewport().mapTo(self.content, QPoint()).y() + widget.cursorRect(cursor).y()
        bar = self.verticalScrollBar()
        target = max(bar.minimum(), min(bar.maximum(), round(y - offset)))
        prev = bar.value()
        if prev != target:
            wheel = getattr(self, '_wheel_scroll', None)
            if wheel is not None and wheel.timer.isActive():
                was_applying = wheel.applying
                wheel.applying = True
                try:
                    bar.setValue(target)
                    wheel.adjust_by(target - prev)
                finally:
                    wheel.applying = was_applying
            else:
                bar.setValue(target)

    @staticmethod
    def _commit_row_geometry(message):
        # Rich documents can grow during the inner width/layout pass; invalidate
        # cached QWidgetItem hints from the column outward before repaint.
        if message.user_bubble is not None:
            message.user_bubble.layout().activate()
        message.column_layout.invalidate()
        message.column_layout.activate()
        if not message.footer_slot.isHidden():
            message.footer_slot.layout().activate()
            message.footer.layout().activate()
        message.column.updateGeometry()
        message.row_layout.invalidate()
        message.row_layout.activate()
        message.updateGeometry()

    def _cancel_deferred_relayout(self):
        self._relayout_slice_timer.stop()
        if self._relayout_slice_queue:
            queued = list(self._relayout_slice_queue)
            self._relayout_slice_queue.clear()
            for message in queued:
                self._unfreeze_live_row(message)
        else:
            self._relayout_slice_queue.clear()
        self._relayout_slice_width = None

    def _schedule_deferred_relayout(self, available):
        self._relayout_slice_timer.stop()
        self._relayout_slice_width = available
        self._relayout_slice_queue = [
            m for m in reversed(self.messages)
            if not getattr(m, 'is_dehydrated', False)
            and (getattr(m, '_live_frozen', False) or m._available_width != available)
        ]
        if self._relayout_slice_queue:
            self._relayout_slice_timer.start()
        else:
            self._unfreeze_all_live_rows()
            self._laid_out_width = available

    def _drain_relayout_slice(self):
        if not self._relayout_slice_queue:
            self._relayout_slice_width = None
            return
        if self._restore_depth or self._live_resize:
            self._relayout_slice_timer.start(16)
            return
        available = max(150, self.viewport().width())
        if self._relayout_slice_width != available:
            self._schedule_deferred_relayout(available)
            return
        msg_set = set(self.messages)
        batch = []
        while self._relayout_slice_queue and len(batch) < 16:
            msg = self._relayout_slice_queue.pop(0)
            if msg in msg_set:
                self._unfreeze_live_row(msg)
                batch.append(msg)
        if batch:
            following = self.follow_bottom
            anchor = None if following else self._reading_anchor()
            updates = self.updatesEnabled()
            if updates:
                self.setUpdatesEnabled(False)
            self._restore_depth += 1
            try:
                self._sync_row_gaps()
                rows_was_enabled = len(batch) > 1 and self.rows.isEnabled()
                if rows_was_enabled:
                    self.rows.setEnabled(False)
                try:
                    for message in batch:
                        if message._available_width != available:
                            message.set_width(available)
                        self._commit_row_geometry(message)
                finally:
                    if rows_was_enabled:
                        self.rows.setEnabled(True)
                self.rows.invalidate()
                self.rows.activate()
                minimum = self.rows.minimumSize()
                target_size = QSize(max(self.viewport().width(), minimum.width()),
                                    max(self.viewport().height(), minimum.height()))
                if self.content.size() != target_size:
                    self.content.resize(target_size)
                    self.rows.activate()
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                self.follow_bottom = following
            finally:
                self._restore_depth -= 1
                self._update_edge_fade()
                if updates:
                    self.setUpdatesEnabled(True)
        if self._relayout_slice_queue:
            self._relayout_slice_timer.start()
        else:
            self._unfreeze_all_live_rows()
            self._laid_out_width = available
            self._relayout_slice_width = None
            self._sync_viewport_freeze(_allow_defer=False)

    @contextmanager
    def relayout_batch(self, *, anchor=None, changed=None, defer_offscreen=False):
        """Publish a container resize with wrapped content and scroll together."""
        if self._restore_depth:
            yield
            return
        explicit_anchor = anchor is not None
        following = self.follow_bottom and not explicit_anchor
        if not explicit_anchor:
            anchor = None if following else self._reading_anchor()
        else:
            self._reading_position = None
        # 拖动只改几何，分隔条会在本批布局完成后统一绘制。逐帧开关
        # setUpdatesEnabled 会遍历整棵消息树，包括已经冻结的离屏行。
        drag_frame = self._live_resize and not explicit_anchor and changed == ()
        suspend_updates = not drag_frame and self.updatesEnabled()
        self._scroll_timer.stop()
        if suspend_updates:
            self.setUpdatesEnabled(False)
        self._restore_depth += 1
        resizable = self.widgetResizable()
        restored_resizable = False
        if resizable:
            self.setWidgetResizable(False)
        try:
            yield
        finally:
            try:
                available = max(150, self.viewport().width())
                defer_now = (
                    defer_offscreen
                    and not self._live_resize
                    and not explicit_anchor
                    and changed is None
                    and len(self.messages) > 64
                    and (available != self._laid_out_width or self._has_frozen_live_rows)
                )
                transient = (self._live_resize and not explicit_anchor) or defer_now
                self._relayout_rows(force=explicit_anchor and changed is None, changed=changed,
                                    transient=transient)
                if transient:
                    if any(getattr(m, '_live_frozen', False) or m._available_width != available
                           for m in self._visible_messages()):
                        self._relayout_rows(changed=(), transient=True)
                if defer_now:
                    self._live_stale = False
                    self._schedule_deferred_relayout(available)
                # Re-enable widgetResizable BEFORE committing scroll position so
                # QScrollArea applies sizeHint()-driven content height while updates
                # remain paused and bar.maximum()/anchor offsets match final geometry.
                if resizable:
                    self.setWidgetResizable(True)
                    restored_resizable = True
                if changed:
                    for message in changed:
                        if isValid(message) and not getattr(message, 'is_dehydrated', False):
                            if message.row_layout.isEnabled():
                                message.row_layout.activate()
                            if message.column_layout.isEnabled():
                                message.column_layout.activate()
                if self.isVisible():
                    for _ in range(4):
                        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                self.follow_bottom = following
            finally:
                if resizable and not restored_resizable:
                    self.setWidgetResizable(True)
                self._restore_depth -= 1
                self._update_edge_fade()
                if suspend_updates:
                    self.setUpdatesEnabled(True)

    @contextmanager
    def restore_batch(self, *, preserve_scroll=False):
        """Show restored history only after its geometry and scroll position settle.

        Streaming updates keep their ordinary deferred scrolling. A history
        replacement, however, must not paint its empty rows or first messages
        before the complete conversation has been laid out at the bottom.
        Nested callers can include the surrounding chat-mode geometry change.
        """
        outermost = self._restore_depth == 0
        updates_enabled = self.updatesEnabled()
        bar = self.verticalScrollBar()
        old_value, old_maximum = bar.value(), bar.maximum()
        # 一批几十条消息会各触发一轮 Polish/StyleChange，排版控制器逐事件缩放
        # 几乎全是白跑（见 TypographyController.hold）。同步批量构树期间也暂摘
        # 应用级 tooltip 与主窗过滤器，避免几十万次 C++→Python 事件空转；收尾
        # 全部挂回并对整页补一遍排版。
        scaling = scaling_controller()
        tooltip_mod = None
        host_window = None
        if outermost:
            self._restore_preserve_scroll = bool(preserve_scroll)
            if scaling is not None:
                scaling.hold()
            from codepulse.desktop.theme import desktop_tooltip as tooltip_mod
            tooltip_mod.suspend_tooltip_filter()
            candidate_win = self.window()
            if candidate_win is not None and callable(getattr(candidate_win, "suspend_app_filter", None)):
                host_window = candidate_win
                host_window.suspend_app_filter()
            self._scroll_timer.stop()
            # A page switch may already have suspended the parent stage.
            # Do not turn that inherited state into an explicit disable on
            # this page: enabling the stage would then leave it blank.
            if updates_enabled:
                self.setUpdatesEnabled(False)
        self._restore_depth += 1
        try:
            yield
        finally:
            try:
                if outermost:
                    self.follow_bottom = not preserve_scroll
                    count = len(self.messages)
                    target_width = max(150, self.viewport().width())
                    appearance = self.appearance
                    sig = message_appearance_signature(appearance) if appearance is not None else None
                    if not preserve_scroll and count > 28:
                        tail_start = max(0, count - 30)
                        for idx, message in enumerate(self.messages):
                            if idx >= tail_start or message is self.current:
                                if getattr(message, "is_dehydrated", False):
                                    message.ensure_hydrated(self._acquire_browser)
                                    if appearance is not None and getattr(message, "_appearance_signature", None) != sig:
                                        self._apply_message_appearance(message, appearance, None, signature=sig, full=True)
                            elif getattr(message, "is_dehydrated", False):
                                est_h = message._estimate_dehydrated_height(target_width)
                                message._dehydrated_height = est_h
                                message._available_width = target_width
                                message._frozen_col_min_w = message.column.minimumWidth()
                                if message.column.minimumWidth() > 0:
                                    message.column.setMinimumWidth(0)
                                message._frozen_bubble_min_w = (
                                    message.user_bubble.minimumWidth() if message.user_bubble is not None else 0
                                )
                                if message.user_bubble is not None and message.user_bubble.minimumWidth() > 0:
                                    message.user_bubble.setMinimumWidth(0)
                                message.row_layout.setEnabled(False)
                                message.column_layout.setEnabled(False)
                                if message.user_bubble is not None:
                                    message.user_bubble.layout().setEnabled(False)
                                message.setFixedHeight(est_h)
                                message._live_frozen = True
                                self._has_frozen_live_rows = True
                    else:
                        for message in self.messages:
                            if getattr(message, "is_dehydrated", False):
                                message.ensure_hydrated(self._acquire_browser)
                                if appearance is not None and getattr(message, "_appearance_signature", None) != sig:
                                    self._apply_message_appearance(message, appearance, None, signature=sig, full=True)
                    # The viewport probe scaled and measured the rows in this
                    # same slice. A scaling hold also sets busy, so busy alone
                    # cannot tell us whether a second pass is needed.
                    prepared_width = self._prepared_laid_out_width
                    self._prepared_laid_out_width = None
                    prepared = (
                        not preserve_scroll
                        and prepared_width == target_width == self._laid_out_width
                        and all(m._available_width == target_width and not m.isHidden()
                                for m in self.messages)
                    )
                    if scaling is not None and not prepared:
                        for message in self.messages:
                            if not getattr(message, "is_dehydrated", False):
                                scaling.refresh_subtree(message, fonts=True)
                    # QLayout normally posts the show for newly added children.
                    # Make them participate in this synchronous layout pass.
                    for message in self.messages:
                        message.show()
                    # Showing the vertical scrollbar can reduce the available
                    # width. Reflow once more at that final viewport width unless
                    # _iter_prepare_history already laid out this exact page width.
                    if not prepared or prepared_width != max(150, self.viewport().width()):
                        self._relayout_rows(force=True)
                    if preserve_scroll:
                        bar.setValue(max(0, old_value + bar.maximum() - old_maximum))
                    else:
                        self._scroll_bottom()
                    # 宽度定下来之后才放开逐条重算：上面的 `set_width` 会经信号
                    # 回流到邻居的 `_refresh_content_width`，早放开就会把刚省下的
                    # 那几百次重算又还回来。
                    for message in self.messages:
                        message.defer_width = False
            finally:
                self._restore_depth -= 1
                if outermost:
                    self._restore_preserve_scroll = False
                    try:
                        self._update_edge_fade()
                        self._sync_viewport_freeze(_allow_defer=False, _incremental_buffer=False)
                    finally:
                        if scaling is not None:
                            scaling.release()
                        if host_window is not None:
                            host_window.resume_app_filter()
                        if tooltip_mod is not None:
                            tooltip_mod.resume_tooltip_filter()
                        if updates_enabled:
                            self.setUpdatesEnabled(True)
                    self.navigationChanged.emit()
                    self.failureStateChanged.emit(False)

    def start_message(self, role, text="", heading=None, supersede=True, continuation=False, turn_head=None, **metadata):
        return self._create_message_row(
            role,
            text,
            heading=heading,
            supersede=supersede,
            continuation=continuation,
            turn_head=turn_head,
            stage=None,
            **metadata,
        )

    def _create_message_row(
        self,
        role,
        text="",
        heading=None,
        supersede=True,
        continuation=False,
        turn_head=None,
        stage=None,
        **metadata,
    ):
        # 所有"一条 assistant 消息接替上一条"的路径都在这里汇合：失败重发、重放、
        # Codex 新回合。如果属于同一连续回合（`continuation=True`），则保留上一段作为
        # 同一回合的一部分（只隐藏上一段的页脚，不封成「已完成」）。
        previous = stage.current if stage is not None else self.current
        if (supersede and not continuation and role == 'assistant'
                and not metadata.get('historical') and not metadata.get('literal')
                and previous is not None
                and previous.role == 'assistant'
                and previous.activity is not None and previous.activity.running):
            previous.seal_activity()
        default_defer = (
            self._restore_depth > 0
            and not self._restore_preserve_scroll
            and stage is None
        )
        defer_body = bool(metadata.pop("defer_body", default_defer))
        scaling = scaling_controller() if (stage is None and self._restore_depth == 0) else None
        hold_scaling = bool(scaling is not None and not getattr(scaling, "_holds", 0))
        message = None
        if hold_scaling:
            scaling.hold()
        try:
            message = ChatMessage(role, heading, self.content,
                                  appearance=self.appearance,
                                  browser_factory=self._acquire_browser if self._browser_pool else None,
                                  defer_body=defer_body, **metadata)
            if stage is not None:
                message.hide()
            if continuation and role == 'assistant':
                head = turn_head if turn_head is not None else (
                    (previous.turn_head or previous) if previous is not None and previous.role == 'assistant' else None)
                if head is not None and head is not message:
                    message.turn_head = head
                    head.turn_segments.append(message)
                    if previous is not None and previous.role == 'assistant':
                        previous.suppress_footer = True
                        previous._refresh_footer()
            message.artifact_transcript = self
            root = getattr(self, 'artifact_root', None) if (self._restore_depth > 0 or stage is not None) else None
            owner = self
            while root is None and owner is not None:
                root = getattr(owner, 'project', None)
                owner = owner.parentWidget()
            raw_root = str(root or Path.cwd())
            cached_root = getattr(self, '_resolved_artifact_root_cache', None)
            if cached_root is not None and cached_root[0] == raw_root:
                message.artifact_root = cached_root[1]
            else:
                resolved_root = Path(raw_root).resolve()
                self._resolved_artifact_root_cache = (raw_root, resolved_root)
                message.artifact_root = resolved_root
            if self.busy and role == "assistant" and not message._historical and not message.literal:
                message.set_generating(True)
            # 恢复批次/预构建页里的行不必逐条重算宽度：提交时会对页算一次。
            message.defer_width = self._restore_depth > 0 or stage is not None
            message.editRequested.connect(self.editRequested)
            message.recallRequested.connect(self.recallRequested)
            message.undoRequested.connect(self.undoRequested)
            message.diffRequested.connect(self.diffRequested)
            message.retryRequested.connect(self.retryRequested)
            message.refresh_edit_action(self.busy)
            if stage is not None:
                stage.messages.append(message)
                stage.current = message
                if self.appearance is not None:
                    message.apply_appearance(self.appearance)
                message.append(text)
                return message
            # 外观先落、宽度再落、正文后写：`apply_appearance` 的完整档会遍历整份文档
            # 重新上色（`_recolor_text`），先落外观再设宽度并写入正文，避免先按默认宽
            # 排版进布局再重排一遍。
            if self.appearance is not None:
                message.apply_appearance(self.appearance)
        finally:
            if hold_scaling:
                scaling.release(message, fonts=True)
        if self.appearance is None or self._restore_depth > 0:
            self._appearance_clean_key = None
        self._freeze_keep_window = None
        if not message.defer_width:
            message.set_width(max(150, self.viewport().width()))
        message.append(text)
        self.messages.append(message)
        self.current = message
        self.rows.addWidget(message)
        self._sync_row_gaps()
        message.changed.connect(self._schedule_scroll)
        if role == 'user':
            self.follow_bottom = True
        self._schedule_scroll()
        if role == 'user' and self._restore_depth == 0:
            self.navigationChanged.emit()
        elif self._restore_depth == 0:
            self.turnPreviewChanged.emit()
        if not message.literal and message.pending_message is None and self._restore_depth == 0:
            self.failureStateChanged.emit(False)
        return message

    def start_pending_message(self, text, *, created_at=None, images=None, files=None, pending=None):
        """把刚提交、模型还没读到的补充追加到对话末尾。

        它已经是对话的一部分（按提交时间排在最后），所以走普通用户气泡；但
        `current` 必须留在仍在输出的助手行上——抢走 `current` 会让工具事件在气泡
        下方另起一段，把正在写的回复从中间劈开。
        """
        streaming = self.current
        row = self.start_message('user', text, created_at=created_at, suppress_footer=True)
        self.current = streaming
        row.pending_message = pending
        if images:
            row.set_images(images)
        if files:
            row.set_files(files)
        row.refresh_edit_action(self.busy)
        if self._restore_depth == 0:
            self.turnPreviewChanged.emit()
        return row

    def start_message_before(self, anchor, role, text="", **kwargs):
        """把新行插在 `anchor` 之前——本轮回复要落在还没读到的补充之上。"""
        updates = self.updatesEnabled()
        if updates:
            self.setUpdatesEnabled(False)
        try:
            row = self.start_message(role, text, **kwargs)
            if anchor not in self.messages:
                return row
            self.messages.remove(row)
            self.messages.insert(self.messages.index(anchor), row)
            self.rows.removeWidget(row)
            self.rows.insertWidget(self.rows.indexOf(anchor), row)
            self.current = row
            row.show()
            self._sync_row_gaps()
            self._schedule_scroll()
        finally:
            if updates:
                self.setUpdatesEnabled(True)
        if self._restore_depth == 0:
            self.turnPreviewChanged.emit()
        return row

    def _last_history_message(self):
        for m in reversed(self.messages):
            if not getattr(m, 'literal', False) and getattr(m, 'pending_message', None) is None:
                return m
        return None

    def remove_message(self, message):
        """摘掉一条没有进入历史的行（撤回或被策略拦截的补充）。"""
        if message not in self.messages:
            return
        if message.turn_head is not None and message in message.turn_head.turn_segments:
            message.turn_head.turn_segments.remove(message)
        self.messages.remove(message)
        self.rows.removeWidget(message)
        message.hide()
        message.deleteLater()
        if self.current is message:
            self.current = self.messages[-1] if self.messages else None
        self._sync_row_gaps()
        self._freeze_keep_window = None
        self._schedule_scroll()
        if message.role == 'user':
            self.navigationChanged.emit()
        elif self._restore_depth == 0:
            self.turnPreviewChanged.emit()
        if self._restore_depth == 0:
            self.failureStateChanged.emit(False)

    def _cancel_appearance_slice(self):
        self._appearance_slice_timer.stop()
        self._appearance_slice_queue = None

    def _apply_message_appearance(self, message, preferences, fields, *, scale=None, scaling=None,
                                  signature=None, full=False, yield_ms=None):
        if not isValid(message):
            return False
        if getattr(message, "is_dehydrated", False):
            message.apply_appearance(preferences, fields)
            return False
        scale = typography.ui_scale() if scale is None else scale
        scaling = scaling_controller() if scaling is None else scaling
        signature = message_appearance_signature(preferences) if signature is None else signature
        previous_sig = getattr(message, '_appearance_signature', None)
        needs_scale = scaling is not None and getattr(message, '_typography_scale', scale) != scale
        needs_msg = previous_sig != signature
        sync_key = (signature, scale)
        if not needs_scale and not needs_msg:
            message._synced_appearance_key = sync_key
            return False
        if needs_scale:
            scaling.sync_deferred_subtree(message, message._typography_scale)
            message._typography_scale = scale
        if needs_msg:
            row_style_current = getattr(message, "_row_style_signature", None) == signature
            theme_changed = (
                (previous_sig is None and full and not row_style_current)
                or (
                    previous_sig is not None
                    and (previous_sig[0] != signature[0] or previous_sig[-2:] != signature[-2:])
                )
            )
            if theme_changed:
                theme.refresh_widgets(message, yield_ms=yield_ms)
            apply_fields = fields
            if apply_fields is None and (previous_sig is not None or row_style_current):
                font_changed = (message.font_size != preferences.chat_font_size
                                or message.font_family != preferences.chat_font_family)
                sync_fields = set()
                if theme_changed:
                    sync_fields.add('theme')
                if font_changed:
                    sync_fields.update(('chat_font_size', 'chat_font_family'))
                apply_fields = sync_fields
            if scaling is not None:
                scaling.hold()
            try:
                message.apply_appearance(preferences, apply_fields)
            finally:
                if scaling is not None:
                    scaling.release()
        if (getattr(message, '_appearance_signature', None) == signature
                and getattr(message, '_typography_scale', scale) == scale):
            message._synced_appearance_key = sync_key
        return True

    def _apply_messages_held(self, messages, preferences, fields):
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        scale = typography.ui_scale()
        scaling = scaling_controller()
        signature = message_appearance_signature(preferences)
        full = fields is None
        changed = False
        self._restore_depth += 1
        try:
            for message in messages:
                if self._apply_message_appearance(
                        message, preferences, fields, scale=scale, scaling=scaling,
                        signature=signature, full=full):
                    self._commit_row_geometry(message)
                    changed = True
            if changed:
                self.rows.invalidate()
                self.rows.activate()
                self._sync_content_size()
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                self.follow_bottom = following
        finally:
            self._restore_depth -= 1

    def _run_appearance_slice(self):
        queued = self._appearance_slice_queue
        if not queued:
            return
        preferences, fields, pending, index = queued
        signature = message_appearance_signature(preferences)
        scale = typography.ui_scale()
        scaling = scaling_controller()
        full = fields is None
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        start = time.perf_counter()
        processed = 0
        self._restore_depth += 1
        try:
            while index < len(pending):
                message = pending[index]
                index += 1
                if not self._apply_message_appearance(
                        message, preferences, fields, scale=scale, scaling=scaling,
                        signature=signature, full=full):
                    continue
                self._commit_row_geometry(message)
                processed += 1
                if processed and (time.perf_counter() - start) * 1000 >= 8.0:
                    break
            if processed:
                self.rows.invalidate()
                self.rows.activate()
                self._sync_content_size()
                if following:
                    self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                else:
                    self._restore_reading_anchor(anchor)
                self.follow_bottom = following
        finally:
            self._restore_depth -= 1
        if index < len(pending):
            self._appearance_slice_queue = (preferences, fields, pending, index)
            self._appearance_slice_timer.start(0)
        else:
            self._appearance_slice_queue = None
            self._appearance_clean_key = (signature, scale)
            self._schedule_scroll()

    def apply_appearance(self, preferences, fields=None, *, live=False, smooth=False,
                         slicer=None):
        """`fields` 见 :meth:`ChatMessage.apply_appearance`。

        只有"消息真的会变"的字段才值得遍历消息树（每条消息都要重排一次富文本，
        消息一多就是 O(消息数 × 文档长度)）；像玻璃层不透明度这种只影响容器本身的
        调节，遍历一遍纯属白跑。

        `live=True` 是"用户正按着调节控件"的中间态：容器部分（滚动条、边距）照常
        当场生效——那是常量级的；但逐条重排消息整块跳过，留到松手后的完整落账。
        拖动时设置页正盖在对话区上，这些重排本来就看不见。

        `smooth=True` 把逐条消息的重贴也切成 ~8ms 的小片（见
        `theme.refresh_widgets`）：主题切换时窗口上还盖着旧帧遮罩、圆环和忙线
        还在跑，逐条重贴不能独占事件循环把它们堵死。`slicer` 是调用方
        （apply_theme）递进来的切片阀，让"窗口重贴 → 消息落账"这条接力全程共用
        一把 8ms 的刀；没传就自己造一个。默认 False 是同步全量。
        """
        previous = getattr(self, '_message_appearance', self.appearance)
        self.appearance = preferences
        full = fields is None or bool(fields & {"theme", "wallpaper_effects_enabled"})
        touches_messages = fields is None or bool(fields & MESSAGE_APPEARANCE_FIELDS)
        pending_offscreen = bool(self._appearance_slice_queue)
        if live or touches_messages:
            self._cancel_appearance_slice()
            self._appearance_clean_key = None
        self._freeze_keep_window = None
        self.viewport().invalidate_ground()
        if full:
            self._apply_layout()
        width = preferences.scrollbar_width
        if self._scrollbar_width != width:
            self._scrollbar_width = width
            theme.style_widget(self.verticalScrollBar(), self._scrollbar_style(width))
        if live:
            # 拖动中：容器已经跟着变了，消息树留给松手后的那次完整落账。
            self._schedule_scroll()
            return
        if touches_messages:
            self._message_appearance = preferences
            fonts_changed = previous is None or any(
                getattr(previous, name) != getattr(preferences, name)
                for name in ('chat_font_size', 'chat_font_family'))
            if fonts_changed or pending_offscreen or fields is not None and not full:
                msg_fields = None if full else fields
                top = self.window()
                if not self.messages:
                    self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                elif (top is not None and not top.isVisible()) or len(self.messages) <= 4:
                    # 少量消息或无头测试：直接同步落完，即时可读且没有额外定时器开销。
                    self._apply_messages_held(self.messages, preferences, msg_fields)
                    self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                elif self.isVisible():
                    visible = list(self._visible_messages())
                    self._apply_messages_held(visible, preferences, msg_fields)
                    visible_set = set(visible)
                    remaining = [m for m in self.messages if m not in visible_set]
                    if len(remaining) <= 4:
                        self._apply_messages_held(remaining, preferences, msg_fields)
                        self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                    elif remaining:
                        self._appearance_slice_queue = (preferences, msg_fields, remaining, 0)
                        self._appearance_slice_timer.start(0)
                    else:
                        self._appearance_clean_key = (message_appearance_signature(preferences), typography.ui_scale())
                else:
                    # 对话区被设置页盖住时不再在点击那一帧同步重排整段长对话：
                    # 改成 8ms 分片在事件循环空闲时补齐，切回对话时 showEvent 优先补可见行。
                    self._appearance_slice_queue = (preferences, msg_fields, list(self.messages), 0)
                    self._appearance_slice_timer.start(0)
            else:
                if slicer is None and smooth:
                    slicer = theme.ThemeSlicer(4)
                self._sync_visible_appearance(smooth=smooth, slicer=slicer)
        self._schedule_scroll()

    def notify_failure_state(self, *, reset_dismissed: bool = False):
        if self._restore_depth == 0:
            self._pending_failure_notify = None
            self.failureStateChanged.emit(bool(reset_dismissed))
        else:
            self._pending_failure_notify = bool(self._pending_failure_notify) or bool(reset_dismissed)

    def set_busy(self, busy):
        self.busy = busy
        self._freeze_keep_window = None
        for message in self.messages:
            if getattr(message, "is_dehydrated", False):
                if message.edit_button is not None:
                    message.refresh_edit_action(busy)
                continue
            if not busy:
                if message.activity is not None and message.activity.running:
                    message.activity.finish()
                message.set_generating(False)
            elif (message is self.current and message.role == "assistant"
                  and not message._historical and not message.literal):
                message.set_generating(True)
            if message.edit_button is not None:
                message.refresh_edit_action(busy)
        if not busy:
            # 成品的另一处落点：右栏的自动展开也等这一轮结束。挂在 `set_busy`
            # 上是把所有收尾路径（原生回合、Codex 传输、失败）一次盖住。
            self.reveal_workspace_output()
        if self._restore_depth == 0:
            self.turnPreviewChanged.emit()
            self.failureStateChanged.emit(False)

    def reveal_workspace_output(self):
        """本轮结束：右栏把运行中攒下的自动展开落到实处。"""
        from codepulse.desktop.workspace.desktop_artifacts import workspace_for
        workspace = workspace_for(self)
        if workspace is not None:
            workspace.reveal_pending_output()

    def append_text(self, text, tag="assistant"):
        if self.current is None or (tag == 'assistant' and self.current.literal):
            self.start_message("assistant")
        self.current.append(text, tag)
        if not self._stream_batch and not self.current._generating:
            self.current.stream.flush()
        self._emit_turn_preview()

    def start_activity(self, started, *, continuation=False, prompt=None):
        self.current.stream.feed(self.current.stream.adapter.start(started))
        activity = self.current.add_activity(started)
        if continuation or self.current.turn_head is not None:
            head_msg = self.current.turn_head
            head = head_msg.activity if head_msg is not None else None
            head_prompt = (
                head._history_prompt if (head is not None and head._history_prompt)
                else (prompt if prompt is not None else '')
            )
            should_use_timeline = bool(
                head is not None and (
                    head.presentation is not None
                    or head.timeline is not None
                    or bool(head._history_prompt)
                    or prompt is not None
                )
            )
            if should_use_timeline:
                activity.begin_task(head_prompt)
                if head.presentation is not None:
                    activity.presentation = head.presentation
                else:
                    head.presentation = activity.presentation
                if head_msg is not None:
                    prior_timelines = [
                        seg.activity.timeline
                        for seg in (head_msg, *head_msg.turn_segments)
                        if seg is not self.current
                        and seg.activity is not None
                        and seg.activity.timeline is not None
                    ]
                    for prior_tl in reversed(prior_timelines):
                        if prior_tl.updates.last_visible is not None:
                            activity.timeline.updates.last_visible = prior_tl.updates.last_visible
                            activity.timeline.updates._last_finding = prior_tl.updates._last_finding
                            break
            activity.suppress_header = True
            activity._refresh_summary(not activity.process_content.isHidden())
        elif prompt is not None:
            activity.begin_task(prompt)
        self._sync_row_gaps()
        self._schedule_scroll()
        self._emit_turn_preview()

    def activity(self):
        return self.current.activity if self.current is not None else None

    def tool_event(self, event):
        _dispatch_tool_event(self, event, immediate=not self._stream_batch)
        self._schedule_scroll()
        self._emit_turn_preview()

    def reasoning(self, text):
        """模型推理增量 → 当前回合过程区的"思考过程"栏。"""
        if self.current is None or self.current.role != "assistant" or self.current.literal:
            self.start_message("assistant")
        self.current.stream.thinking(text)
        if not self._stream_batch and not self.current._generating:
            self.current.stream.flush()
        self._schedule_scroll()
        self._emit_turn_preview()

    def clear(self):
        self._cancel_deferred_relayout()
        self._prewarm_slice_queue.clear()
        self._prewarm_slice_timer.stop()
        self._cancel_appearance_slice()
        self._appearance_clean_key = None
        self._freeze_keep_window = None
        self._wheel_scroll.stop()
        self._scroll_timer.stop()
        self._reading_position = None
        self._pending_scroll_message = None
        for message in self.messages:
            if not getattr(message, "is_dehydrated", False):
                message.dehydrate(self._release_browser)
            self.rows.removeWidget(message)
            message.hide()
            message.deleteLater()
        self.messages.clear()
        self._earlier_turn_count = 0
        self._earlier_history = None
        self.set_earlier_count(0)
        self.current = None
        self.follow_bottom = True
        self._update_edge_fade()
        self.navigationChanged.emit()
        self.failureStateChanged.emit(False)

    def set_earlier_count(self, count, *, earlier_turns=None, history=None):
        self._earlier_count = max(0, count)
        if self._earlier_count <= 0:
            self._earlier_history = None
        elif history is not None:
            self._earlier_history = history
        turns_changed = False
        if earlier_turns is not None:
            turns = max(0, int(earlier_turns))
            turns_changed = turns != self._earlier_turn_count
            self._earlier_turn_count = turns
        QTimer.singleShot(0, self, self._check_earlier_history)
        if turns_changed and self._restore_depth == 0:
            self.navigationChanged.emit()

    def prepend_history(self, prefix, *, replace_leading=0):
        """Insert only the new older rows; retain the current page and reader."""
        bar = self.verticalScrollBar()
        value, maximum, following = bar.value(), bar.maximum(), self.follow_bottom
        anchor = None if following else self._reading_anchor()
        prepared = (getattr(prefix, 'prepared_width', None) == max(150, self.viewport().width())
                    and prefix.appearance == self.appearance)
        # 每条行的 `setParent` 要 ~30ms，几乎全在重挂载引发的逐控件
        # Polish/StyleChange 上（一页 40 条 ≈ 1.2s）。字号缩放控制器与全局
        # tooltip/app 过滤器在此期间挂起，收尾再统一同步。
        self._appearance_clean_key = None
        self._freeze_keep_window = None
        scaling = scaling_controller()
        if scaling is not None:
            scaling.hold()
        from codepulse.desktop.theme import desktop_tooltip as tooltip_mod
        tooltip_mod.suspend_tooltip_filter()
        candidate_win = self.window()
        host_window = (
            candidate_win
            if candidate_win is not None and callable(getattr(candidate_win, "suspend_app_filter", None))
            else None
        )
        if host_window is not None:
            host_window.suspend_app_filter()
        self._restore_depth += 1
        self.setUpdatesEnabled(False)
        content_updates = self.content.updatesEnabled()
        if content_updates:
            self.content.setUpdatesEnabled(False)
        rows_was_enabled = self.rows.isEnabled()
        if rows_was_enabled:
            self.rows.setEnabled(False)
        try:
            for message in self.messages[:replace_leading]:
                self.rows.removeWidget(message)
                message.hide()
                message.deleteLater()
            del self.messages[:replace_leading]
            former_first = self.messages[0] if self.messages else None
            old_gap = former_first._row_top_gap if former_first is not None else 0
            incoming = list(prefix.messages)
            for index, message in enumerate(incoming):
                message.defer_width = False
                if message.parentWidget() is not self.content:
                    prefix.rows.removeWidget(message)
                    for signal, old, new in (
                        (message.editRequested, prefix.editRequested, self.editRequested),
                        (message.recallRequested, prefix.recallRequested, self.recallRequested),
                        (message.undoRequested, prefix.undoRequested, self.undoRequested),
                        (message.diffRequested, prefix.diffRequested, self.diffRequested),
                        (message.retryRequested, prefix.retryRequested, self.retryRequested),
                        (message.changed, prefix._schedule_scroll, self._schedule_scroll),
                    ):
                        signal.disconnect(old)
                        signal.connect(new)
                    message.setParent(self.content)
                    message.artifact_transcript = self
                else:
                    message.changed.connect(self._schedule_scroll)
                    message.artifact_transcript = self
                self.rows.insertWidget(index, message)
                message.show()
            self.messages[:0] = incoming
            if self.current not in self.messages:
                self.current = self.messages[-1] if self.messages else None
            self._sync_row_gaps()
            prefix.messages.clear()
            prefix.current = None
            if rows_was_enabled:
                self.rows.setEnabled(True)
                rows_was_enabled = False
            # Only the inserted page needs measuring. The already-loaded rows
            # keep valid height hints, and this runs while the reader is still
            # scrolling upward — re-invalidating hundreds of them here is what
            # made paging cost grow with history length.
            # Only the outer margin can change on the first retained row.
            # Keep its measured document width and any frozen content intact.
            if former_first is not None and former_first._row_top_gap != old_gap:
                if getattr(former_first, "_live_frozen", False):
                    delta = former_first._row_top_gap - old_gap
                    former_first.setFixedHeight(max(1, former_first.height() + delta))
                else:
                    former_first.row_layout.activate()
                    former_first.updateGeometry()
            self._relayout_rows(changed=incoming, adopt_width=not prepared)
            # The first retained row gains an internal gap. The total height
            # delta includes that gap, while the row's own origin does not.
            if following:
                bar.setValue(bar.maximum())
            elif anchor is not None and isValid(anchor[0]) and anchor[0].isVisible():
                self._restore_reading_anchor(anchor)
            else:
                bar.setValue(value + bar.maximum() - maximum)
            self.follow_bottom = following
        finally:
            if rows_was_enabled:
                self.rows.setEnabled(True)
            if content_updates:
                self.content.setUpdatesEnabled(True)
            self._restore_depth -= 1
            if host_window is not None:
                host_window.resume_app_filter()
            tooltip_mod.resume_tooltip_filter()
            if scaling is not None:
                scaling.release(None if prepared else self.content)
            self.setUpdatesEnabled(True)
        self._sync_visible_appearance()
        self._update_edge_fade()

        if any(message.role == 'user' for message in incoming):
            # The navigator indexes user prompts only. A page of replies leaves
            # that list identical, so rebuilding it just walks the transcript.
            self.navigationChanged.emit()
        self._check_earlier_history()

    def toPlainText(self):
        return "\n".join(
            (("你" if message.role == "user" else "CodePulse") if message._heading is None else message._heading.text())
            + "\n"
            + (message.activity.toPlainText() + "\n" if message.activity else "")
            + message.plain_text()
            for message in self.messages
        )

    def scroll_to_message(self, message) -> None:
        """Jump to one row without falling back to the live bottom.

        The left-edge navigator is a reading aid: picking an old prompt must
        leave ``follow_bottom`` off, otherwise the next streamed token would
        yank the reader away from the turn they just chose.
        """
        if message not in self.messages:
            return
        self._wheel_scroll.stop()
        self._pending_scroll_message = message
        self._scroll_timer.stop()
        self.follow_bottom = False
        self._reading_position = None
        self._scroll_to_message_now(message)
        # A freshly restored page may still be committing wrapped row heights.
        # Re-apply once after the posted layout so the target lands on screen.
        QTimer.singleShot(0, self, self._apply_pending_message_scroll)

    def _apply_pending_message_scroll(self) -> None:
        message = self._pending_scroll_message
        self._pending_scroll_message = None
        if message is None or message not in self.messages or self.follow_bottom:
            return
        self._scroll_to_message_now(message)

    def _scroll_to_message_now(self, message) -> None:
        inset = 10
        self._unfreeze_live_row(message)
        if self._laid_out_width and message._available_width != self._laid_out_width:
            message.set_width(self._laid_out_width)
            self._commit_row_geometry(message)
        self.rows.activate()
        self._sync_content_size()
        self._restore_depth += 1
        try:
            top = message.mapTo(self.content, QPoint(0, 0)).y()
            bar = self.verticalScrollBar()
            bar.setValue(max(0, min(bar.maximum(), top - inset)))
        finally:
            self._restore_depth -= 1
        self.follow_bottom = False
        self._sync_viewport_freeze(_allow_defer=False)
        self._restore_depth += 1
        try:
            self.rows.activate()
            self._sync_content_size()
            settled_top = message.mapTo(self.content, QPoint(0, 0)).y()
            bar = self.verticalScrollBar()
            target_val = max(0, min(bar.maximum(), settled_top - inset))
            if bar.value() != target_val:
                bar.setValue(target_val)
            # Remember the requested row even when the current page clamps
            # its offset. A real scroll clears this anchor in _scroll_changed.
            self._reading_position = weakref.ref(message), None, inset
        finally:
            self._restore_depth -= 1
        self._sync_visible_appearance()
        self._update_edge_fade()

    def resizeEvent(self, event):
        if self._restore_depth:
            # 批量恢复期间宽度由 `restore_batch` 收尾统一算。这里逐条重算会被
            # 批次内部的每次 `content.resize()` 触发一次——实测恢复一页 48 条
            # 会在这一条路径上白算 288 次 `set_width`。
            super().resizeEvent(event)
            return
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        self._scroll_timer.stop()
        self._restore_depth += 1
        try:
            super().resizeEvent(event)
            # 拖动分隔条期间宽度是过渡态：只排视口里看得见的行，离屏行留给
            # `end_live_resize` 那一次全量收口。
            transient = self._live_resize and self.viewport().width() > 1
            self._relayout_rows(changed=(), transient=transient)
            if following:
                self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
            else:
                self._restore_reading_anchor(anchor)
            if transient:
                available = max(150, self.viewport().width())
                if any(getattr(m, '_live_frozen', False) or m._available_width != available
                       for m in self._visible_messages()):
                    self._relayout_rows(changed=(), transient=True)
                    if following:
                        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
                    else:
                        self._restore_reading_anchor(anchor)
            self.follow_bottom = following
        finally:
            self._restore_depth -= 1
        if not self._live_resize and not self._relayout_slice_queue:
            self._sync_viewport_freeze(_allow_defer=False)
        self._sync_visible_appearance()
        self._update_edge_fade()

    def begin_live_resize(self) -> None:
        """分隔条拖动开始：宽度逐帧真变，但只排视口里看得见的行。

        一次真实的宽度变化要给整份已加载历史换行（40 条富文本消息实测 20~30ms），
        拖动中每帧都做，面板就会落后指针一整帧以上——用户要的是"拖的时候界面
        就在动"，所以过渡宽度只保证**看得见的部分**是对的：视口外的行留着旧
        高度，等 `end_live_resize` 一次算准。
        """
        self._live_resize = True

    def end_live_resize(self) -> None:
        """分隔条拖动结束：全量重排一次，把过渡态留下的旧几何收干净。"""
        if not self._live_resize:
            return
        self._cancel_deferred_relayout()
        self._live_resize = False
        for message in self.messages:
            if getattr(message, "is_dehydrated", False):
                continue
            doc = message.body.document()
            if getattr(doc, '_codepulse_live_resize', False):
                doc._codepulse_live_resize = False
                message.body._last_reflow_width = None
        self._unfreeze_all_live_rows()
        if self._local_backdrop:
            self.viewport().invalidate_ground()
        self._update_edge_fade()
        if not self._live_stale:
            return
        self._live_stale = False
        if self.viewport().width() <= 1:
            # 面板被收起、面页还没露出来：没有可用宽度可排，等下一次真正拿到
            # 宽度的 resizeEvent 自己全量收口。
            self._laid_out_width = None
            return
        following = self.follow_bottom
        anchor = None if following else self._reading_anchor()
        self._scroll_timer.stop()
        self._restore_depth += 1
        try:
            self._relayout_rows(force=True)
            if following:
                self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
            else:
                self._restore_reading_anchor(anchor)
            self.follow_bottom = following
        finally:
            self._restore_depth -= 1
        self._update_edge_fade()


@runtime_checkable
class TranscriptBuilder(Protocol):
    """Shared structural contract for ``ChatTranscript`` and offscreen staged pages."""

    messages: list[Any]
    current: Any
    busy: bool
    appearance: Any

    def clear(self) -> None: ...

    def set_earlier_count(self, count: int, *, earlier_turns: int | None = None, history: Any = None) -> None: ...

    def activity(self) -> Any: ...

    def tool_event(self, event: Any) -> None: ...

    def start_message(
        self,
        role: str,
        text: str = "",
        heading: Any = None,
        supersede: bool = True,
        continuation: bool = False,
        turn_head: Any = None,
        **metadata: Any,
    ) -> Any: ...

    def deleteLater(self) -> None: ...


def _dispatch_tool_event(page: TranscriptBuilder, event: Any, *, immediate: bool) -> None:
    if page.current is None or page.current.role != "assistant" or page.current.literal:
        page.start_message("assistant")
    target = page.current
    head = target.turn_head or target
    for segment in (head, *head.turn_segments):
        if (segment.activity is not None and event.tool_id in segment.activity._records) or (
                hasattr(segment, 'stream') and event.tool_id in segment.stream.native_tools):
            target = segment
            break
    target.stream.tool(event, immediate=immediate and not target._generating)
    if target is not page.current and page.current.activity is not None and target.activity is not None:
        if not any(r.state in {'requested', 'start', 'waiting'}
                   for seg in (head, *head.turn_segments)
                   if seg.activity is not None for r in seg.activity._records.values()):
            page.current.activity.begin_waiting()


class _StagedTranscriptPage:
    """Offscreen page builder sharing the target transcript's content parent (no setParent repolish)."""

    def __init__(self, target: ChatTranscript):
        self._target = target
        self.messages = []
        self.current = None
        self.busy = target.busy
        self.appearance = target.appearance

    def clear(self):
        for message in self.messages:
            message.hide()
            message.deleteLater()
        self.messages.clear()
        self.current = None

    def set_earlier_count(self, count, *, earlier_turns=None, history=None):
        """No-op during offscreen staging; the caller updates the host banner on prepend."""

    def activity(self):
        return self.current.activity if self.current is not None else None

    def tool_event(self, event):
        _dispatch_tool_event(self, event, immediate=True)

    def start_message(self, role, text="", heading=None, supersede=True, continuation=False, turn_head=None, **metadata):
        return self._target._create_message_row(
            role,
            text,
            heading=heading,
            supersede=supersede,
            continuation=continuation,
            turn_head=turn_head,
            stage=self,
            **metadata,
        )

    def deleteLater(self):
        self.clear()

