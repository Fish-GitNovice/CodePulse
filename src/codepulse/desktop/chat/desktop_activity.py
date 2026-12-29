"""Process activity timeline, tool records, and result cards for chat rows."""
from __future__ import annotations

import math
import time
from contextlib import nullcontext

from PySide6.QtCore import QPoint, QPointF, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QPainter, QPen, QTextBlockFormat, QTextCharFormat, QTextCursor,
)
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QTextBrowser, QVBoxLayout, QWidget,
)

from codepulse.agent_events import ToolPhase
from codepulse.turn_presentation import TurnPresentation
from codepulse.desktop.chat.desktop_batches import TurnTimeline
# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from codepulse.editstat import EDIT_TOOLS, edit_stats
from codepulse.failure_visibility import (
    recovered_tool_failures,
    resolved_nonzero_run_retries,
)
from codepulse.desktop.desktop_tools import quiet_tool_activity, shorten_display_path, tool_display, tool_row_summary
from codepulse.desktop.chat.desktop_stream import regular_process_text
from codepulse.desktop.chat.desktop_stream_widgets import PhaseBar, span_text
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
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


from codepulse.desktop.chat.desktop_chat import ChatTextBrowser, duration, short_duration


from codepulse.desktop.chat.desktop_activity_items import (
    _ROW_OPTICAL_CACHE as _ROW_OPTICAL_CACHE,
    ContentHitButton as ContentHitButton,
    _row_optical_metrics as _row_optical_metrics,
    _row_optical_center_y as _row_optical_center_y,
    RowTitle as RowTitle,
    card_label as card_label,
    ToolResultCard as ToolResultCard,
    weather_card as weather_card,
    ResultLink as ResultLink,
    SourceMark as SourceMark,
    source_mark as source_mark,
    MAX_SOURCE_ROWS as MAX_SOURCE_ROWS,
    search_card as search_card,
    aggregates_failure as aggregates_failure,
    aggregated_phrase as aggregated_phrase,
    _INTERRUPTED_CODES as _INTERRUPTED_CODES,
    _PENDING_STATUSES as _PENDING_STATUSES,
    _failure_entry as _failure_entry,
    pending_phrase as pending_phrase,
    _PULSING_TOOL_GLYPHS as _PULSING_TOOL_GLYPHS,
    _TOOL_PULSE_TIMER as _TOOL_PULSE_TIMER,
    _tick_pulsing_tool_glyphs as _tick_pulsing_tool_glyphs,
    _sync_tool_pulse_timer as _sync_tool_pulse_timer,
    ToolGlyph as ToolGlyph,
)
from codepulse.desktop.chat.desktop_activity_records import (
    ActivityDisclosure as ActivityDisclosure,
    ActivityThought as ActivityThought,
    ProcessHeader as ProcessHeader,
    ProcessSummary as ProcessSummary,
    ToolRecord as ToolRecord,
    format_read_summary as format_read_summary,
    read_scope_label as read_scope_label,
)


class ReadGroupRow(QFrame):
    """将同一文件的连续多次分段读取折叠为一行，点击可展开各段详情。"""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._records = []
        self._frozen = False
        self.setObjectName('streamToolRow')
        theme.style_widget(self, 'QFrame#streamToolRow { border:0; background:transparent; }')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # ToolGlyph(18) + spacing(2) + RowTitle.TEXT_LEFT(6) == 26，文字左对齐不变，
        # 同时给 RowTitle 悬停底框留出左侧内边距。
        layout.setSpacing(max(0, 8 - RowTitle.TEXT_LEFT))
        self.dot = ToolGlyph(self)
        layout.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.toggle = RowTitle(self)
        self.toggle.setProperty('persistentDisclosure', True)
        self.toggle.setCheckable(True)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.toggled.connect(self._on_toggled)
        layout.addWidget(self.toggle, 1, Qt.AlignmentFlag.AlignVCenter)
        self._sync_glyph_alignment()

    def _sync_glyph_alignment(self):
        toggle = getattr(self, 'toggle', None)
        if toggle is None:
            return
        height = toggle.height()
        self.dot.set_row_alignment(height, _row_optical_center_y(toggle.verb_font, height))

    def is_expanded(self) -> bool:
        return self.toggle.isChecked()

    def set_records(self, records):
        self._records = list(records)
        self._render_title()

    def freeze(self):
        if self._frozen:
            return
        self._frozen = True
        self._render_title()

    def apply_layout(self):
        self.toggle.refresh_typography()
        self._render_title()

    def _on_toggled(self, checked):
        with ui.disclosure_batch(self, anchor=self.toggle, expanding=bool(checked)):
            self._render_title()
            for record in self._records:
                record.set_grouped(True, revealed=checked)
            self.changed.emit()

    def _render_title(self):
        records = self._records
        if not records:
            return
        any_running = any(record.state in {'requested', 'start'} for record in records)
        all_requested = all(record.state == 'requested' for record in records)
        verb = '准备读取' if all_requested else ('正在读取' if any_running else '已读取')
        self.dot.set_symbol('file', 'activity_ink')
        self.dot.set_pulsing(any_running and not self._frozen)
        _, display_path, raw_path = format_read_summary(records[0].arguments)
        scopes = [scope for scope in (read_scope_label(record.arguments) for record in records) if scope]
        if scopes:
            preview = scopes[0] if len(scopes) == 1 else f'{scopes[0]} 等'
            summary = f'{display_path} · {len(records)} 个片段（{preview}）'
        else:
            summary = f'{display_path} · {len(records)} 次'
        tip_parts = []
        if raw_path and raw_path != display_path:
            tip_parts.append(raw_path)
        if len(scopes) > 1:
            tip_parts.append('、'.join(scopes))
        hover_path = '\n'.join(tip_parts)
        self.toggle.set_row_state(verb, summary, self.toggle.isChecked(), hover_path=hover_path)
        self.toggle.setAccessibleName(f'{verb} · {summary}')
        self.toggle.setAccessibleDescription('收起分段读取' if self.toggle.isChecked() else '展开分段读取')


_EXPLORE_TOOLS = frozenset({'read', 'search', 'find', 'web_search', 'web_fetch'})


class ExploreGroupRow(QFrame):
    """Codex 风格的「已探索」折叠行：将连续多次只读探索归纳为一句摘要。"""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._records = []
        self._frozen = False
        self.setObjectName('streamToolRow')
        theme.style_widget(self, 'QFrame#streamToolRow { border:0; background:transparent; }')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # ToolGlyph(18) + spacing(2) + RowTitle.TEXT_LEFT(6) == 26，文字左对齐不变，
        # 同时给 RowTitle 悬停底框留出左侧内边距。
        layout.setSpacing(max(0, 8 - RowTitle.TEXT_LEFT))
        self.dot = ToolGlyph(self)
        layout.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.toggle = RowTitle(self)
        self.toggle.setProperty('persistentDisclosure', True)
        self.toggle.setCheckable(True)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.toggled.connect(self._on_toggled)
        layout.addWidget(self.toggle, 1, Qt.AlignmentFlag.AlignVCenter)
        self._sync_glyph_alignment()

    def _sync_glyph_alignment(self):
        toggle = getattr(self, 'toggle', None)
        if toggle is None:
            return
        height = toggle.height()
        self.dot.set_row_alignment(height, _row_optical_center_y(toggle.verb_font, height))

    def is_expanded(self) -> bool:
        return self.toggle.isChecked()

    def set_records(self, records):
        self._records = list(records)
        self._render_title()

    def freeze(self):
        if self._frozen:
            return
        self._frozen = True
        self._render_title()

    def apply_layout(self):
        self.toggle.refresh_typography()
        self._render_title()

    def _on_toggled(self, checked):
        with ui.disclosure_batch(self, anchor=self.toggle, expanding=bool(checked)):
            self._render_title()
            for record in self._records:
                record.set_grouped(True, revealed=checked)
            self.changed.emit()

    def _render_title(self):
        records = self._records
        if not records:
            return
        running_records = [r for r in records if r.state in {'requested', 'start'}]
        any_running = bool(running_records)
        all_requested = all(r.state == 'requested' for r in records)
        verb = '准备探索' if all_requested else ('正在探索' if any_running else '已探索')
        has_search = any(r.name in {'search', 'find', 'web_search'} for r in records)
        self.dot.set_symbol('search' if has_search else 'file', 'activity_ink')
        self.dot.set_pulsing(any_running and not self._frozen)

        read_files = []
        search_count = 0
        find_count = 0
        web_search_count = 0
        web_fetch_count = 0
        tip_lines = []
        for rec in records:
            if rec.name == 'read':
                _, display_path, raw_path = format_read_summary(rec.arguments)
                key = (raw_path or display_path or rec.tool_id).replace('\\', '/')
                if key not in read_files:
                    read_files.append(key)
                if display_path:
                    tip_lines.append(f'读取 {display_path}')
            elif rec.name == 'search':
                search_count += 1
                s, _ = tool_row_summary(rec.name, rec.arguments)
                tip_lines.append(f'搜索 {s}' if s else '搜索文件内容')
            elif rec.name == 'find':
                find_count += 1
                s, _ = tool_row_summary(rec.name, rec.arguments)
                tip_lines.append(f'查找 {s}' if s else '查找文件')
            elif rec.name == 'web_search':
                web_search_count += 1
                s, _ = tool_row_summary(rec.name, rec.arguments)
                tip_lines.append(f'检索 {s}' if s else '搜索网页')
            elif rec.name == 'web_fetch':
                web_fetch_count += 1
                s, _ = tool_row_summary(rec.name, rec.arguments)
                tip_lines.append(f'读取网页 {s}' if s else '读取网页')

        parts = []
        if read_files:
            parts.append(f'{len(read_files)} 个文件')
        if search_count:
            parts.append(f'{search_count} 次搜索')
        if find_count:
            parts.append(f'{find_count} 次查找')
        if web_search_count:
            parts.append(f'{web_search_count} 次网页检索')
        if web_fetch_count:
            parts.append(f'{web_fetch_count} 个网页')
        summary = '、'.join(parts) if parts else f'{len(records)} 项检查'

        if any_running:
            active = running_records[-1]
            active_summary, _ = tool_row_summary(active.name, active.arguments)
            if active.name == 'read':
                _, display_path, _ = format_read_summary(active.arguments)
                active_summary = display_path or active_summary
            elif active.name in {'search', 'find'} and not active_summary:
                raw_path = str(active.arguments.get('path') or '')
                active_summary = shorten_display_path(raw_path, keep_parts=1)
            if active_summary:
                summary = f'{summary} · {active_summary}'

        hover_tip = '\n'.join(tip_lines[:8])
        if len(tip_lines) > 8:
            hover_tip += f'\n… 共 {len(tip_lines)} 项'
        self.toggle.set_row_state(verb, summary, self.toggle.isChecked(), hover_path=hover_tip)
        self.toggle.setAccessibleName(f'{verb} · {summary}')
        self.toggle.setAccessibleDescription('收起探索详情' if self.toggle.isChecked() else '展开探索详情')


class ProcessTimelineCanvas(QWidget):
    """Paints a quiet vertical timeline rail connecting consecutive process items."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tools_layout = None

    def set_tools_layout(self, layout):
        self._tools_layout = layout

    def _node_center_y(self, widget) -> float:
        top = widget.mapTo(self, QPoint(0, 0)).y()
        toggle = getattr(widget, 'toggle', None)
        if toggle is not None and toggle.isVisible():
            return float(top + toggle.y() + toggle.height() / 2.0)
        return float(top + min(26, widget.height()) / 2.0)

    def paintEvent(self, event):
        super().paintEvent(event)
        layout = self._tools_layout
        if layout is None:
            return
        segments: list[list[tuple[float, float]]] = []
        current: list[tuple[float, float]] = []
        child_segments: list[list[tuple[float, float]]] = []
        current_child: list[tuple[float, float]] = []

        for idx in range(layout.count()):
            item = layout.itemAt(idx)
            widget = item.widget() if item is not None else None
            if widget is None or widget.isHidden():
                continue
            if getattr(widget, 'in_batch', False):
                continue
            is_node = isinstance(widget, (ToolRecord, ReadGroupRow, ExploreGroupRow, ActivityThought))
            if not is_node:
                if len(current) >= 2:
                    segments.append(current)
                current = []
                if len(current_child) >= 2:
                    child_segments.append(current_child)
                current_child = []
                continue
            cy = self._node_center_y(widget)
            if getattr(widget, '_grouped', False):
                current_child.append((29.0, cy))
                continue
            if len(current_child) >= 2:
                child_segments.append(current_child)
            current_child = []
            current.append((9.0, cy))

        if len(current) >= 2:
            segments.append(current)
        if len(current_child) >= 2:
            child_segments.append(current_child)
        if not segments and not child_segments:
            return

        rail_color = QColor(theme.token_color('border'))
        rail_color.setAlpha(110 if theme.is_dark() else 145)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(rail_color, 1.0)
            painter.setPen(pen)
            for seg in segments:
                for (x, y1), (_, y2) in zip(seg, seg[1:]):
                    top_y = y1 + 10.5
                    bot_y = y2 - 10.5
                    if bot_y - top_y >= 2.0:
                        painter.drawLine(QPointF(x, top_y), QPointF(x, bot_y))
            child_color = QColor(rail_color)
            child_color.setAlpha(85 if theme.is_dark() else 115)
            painter.setPen(QPen(child_color, 1.0))
            for seg in child_segments:
                for (x, y1), (_, y2) in zip(seg, seg[1:]):
                    top_y = y1 + 9.5
                    bot_y = y2 - 9.5
                    if bot_y - top_y >= 2.0:
                        painter.drawLine(QPointF(x, top_y), QPointF(x, bot_y))



class _CollapsedOpeningView(ChatTextBrowser):
    """Exact metric twin of a sealed run browser so toggling never shifts vertical spacing."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._plain_text = ""
        self.setObjectName('collapsedOpening')
        self.setProperty("codepulseAbsoluteTypography", True)
        self.setProperty('processTopGap', 0)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setOpenExternalLinks(False)
        self.setOpenLinks(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewport().setAutoFillBackground(False)
        self.document().setDocumentMargin(0)

    def text(self) -> str:
        return self._plain_text

    def setText(self, text: str) -> None:
        self._plain_text = text or ""


class ActivityPanel(QWidget):
    changed = Signal()
    elapsedChanged = Signal(str)
    # 这些内部阶段对用户是同一件事：模型在想。统一读作「思考中」，
    # 不再把「等待模型响应」每请求一次就念一遍。
    _THINKING_STAGES = frozenset({'等待模型响应', '正在思考'})

    def __init__(self, started=None, parent=None):
        super().__init__(parent)
        self.presentation = None
        self.timeline = None
        self._notes_button = None
        self._collapsed_opening = None
        self._thinking_active = False
        self._pending_live_thinking = False
        self._need_clear_thinking_on_paint = False
        self._thinking_delay_timer = QTimer(self)
        self._thinking_delay_timer.setSingleShot(True)
        self._thinking_delay_timer.timeout.connect(self._on_thinking_delay_timeout)
        self.started = started
        self.running = started is not None
        self._finished = False
        self._paused_for_input = False
        self.suppress_header = False
        self._history_prompt = ''
        self._history_expanded = False
        self._history_choice = False
        self._seamless_tail = False
        self._retry_resolved = False
        self._outcome = "已完成"
        self._waiting_for_response = self.running
        self._request_started = None
        self._streaming_response = False
        self._response_iteration = 0
        self._response_kind = None
        self._answer_started = False
        self._text_complete = False
        self._last_stream_activity_mono = 0.0
        self._live_hint_active = False
        self._tool_progress_active = False
        self.elapsed = 0
        # 设置里的「显示耗时」开关（`Preferences.show_elapsed`）。计时口径只剩
        # 顶部这一份（运行中的「已处理 X」和收尾行的「用时 X」）；过程区内部
        # 不再各自报秒数。关掉后**展开过程区的入口必须留着**，否则工具记录点不开。
        self.show_elapsed = True
        self._records = {}
        self._waiting_tools = set()
        self._has_error_records = False
        # 「已查看 N 张图像」折叠条（逆向 WorkBuddy toolImagePreview 的本端口）。
        # 一个回合（ActivityPanel）最多一条；按 tool_id 去重，流式重放同一
        # 工具事件不会重复计数。
        self._image_strip = None
        self._image_strip_tools = set()
        # 「另有 N 项未成功 ›」：只读失败折成的一行，点开后紧贴在它正下方展开那几条记录。
        self._aggregate_row = None
        self._aggregate_box = None
        self._aggregate_layout = None
        self._read_groups = {}
        self._explore_groups = {}
        self._deferred_stream = None
        self._thought_rows = {}
        self._active_thought = None
        self.notices = {}
        self._notices_label = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 4)
        layout.setSpacing(7)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.elapsed_label = QLabel(self)
        self.elapsed_label.setObjectName('liveProcessingTime')
        self.elapsed_label.setProperty(ABSOLUTE_TEXT, True)
        self.elapsed_label.setFixedHeight(26)
        self.elapsed_label.setFont(ui.ui_font(14, 400))
        theme.style_widget(self.elapsed_label, 'QLabel { color:@muted; background:transparent; border:0; font-size:14px; }')
        self.elapsed_label.hide()
        self.header = ProcessHeader(self)
        heading = QHBoxLayout(self.header)
        # 分隔线撤掉后，底部只留 2px：再叠列间距 6px，收尾行贴回正文上方，
        # 不再像之前 12px 那样在两句之间空出一行。
        heading.setContentsMargins(0, 0, 0, 8)
        heading.setSpacing(12)
        self.phase_label = PhaseBar('', self.header)
        self.phase_label.setProperty(ABSOLUTE_TEXT, True)
        self.phase_label.show_elapsed = False
        self.phase_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.phase_label.dismissed.connect(self.changed)
        self.summary_toggle = ProcessSummary(self.header)
        self.summary_toggle.setProperty(ABSOLUTE_TEXT, True)
        self.summary_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._style_summary_toggle()
        self.summary_toggle.clicked.connect(self._toggle_history)
        self.summary_toggle.setVisible(self.running)
        heading.addWidget(self.elapsed_label)
        heading.addWidget(self.summary_toggle)
        heading.addStretch()
        layout.addWidget(self.header)
        self.apply_layout()
        self.activities_toggle = ActivityDisclosure(self)
        self.activities_toggle.label_font = ui.ui_font(14, 400, tracking=0)
        self.activities_toggle.setFont(self.activities_toggle.label_font)
        self.activities_toggle.toggled.connect(self._toggle_activities)
        self.activities_toggle.hide()
        layout.addWidget(self.activities_toggle)
        self.process_content = ProcessTimelineCanvas(self)
        process_layout = self._process_layout = QVBoxLayout(self.process_content)
        process_layout.setContentsMargins(0, 0, 0, 0)
        process_layout.setSpacing(7)
        process_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.tools = QVBoxLayout()
        self.tools.setSpacing(2)
        self.tools.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.process_content.set_tools_layout(self.tools)
        # 过程组在正文之前，内部严格按发生顺序排列：思考块、工具行、封存叙述
        # 都进同一个 `tools` 布局，读到的是「想了什么 → 做了什么 → …」。
        # 不再有顶部「思考过程」总块——思考就长在它发生的位置上。
        process_layout.addLayout(self.tools)
        self._reasoning = ""
        # 过程流里的叙述段落：工具调用前写下的正文封存成一段，与工具胶囊按
        # 发生顺序交错排列——读到的就是「文字 → 做了什么 → 文字 → …」。
        self._runs = []
        self._runs_visible_length = 0
        if self.running:
            self.phase_label.start("正在连接模型…")
        else:
            self.phase_label.show_status('')
        layout.addWidget(self.process_content)
        layout.addWidget(self.phase_label)
        self.process_content.hide()
        self.tick()

    # ── 过程区的重控件：第一次用到才建 ────────────────────────

    @property
    def records(self):
        self.ensure_history_details()
        return self._records

    def ensure_history_details(self, *, batch_limit=None):
        if self._deferred_stream is not None:
            # Keep cold archives lazy. Once opened, replay multi-step work in
            # its original order; a single legacy record needs no extra level.
            deferred = self._deferred_stream
            has_thinking = any(block.kind == 'thinking' and block.buf for block in deferred.state.blocks)
            if not deferred.deferred_tool_ids and not self.timeline and not self._records and (
                    len(deferred.native_tools) > 1 or has_thinking
                    or (deferred.native_tools and self.has_sealed_text())):
                self.timeline = TurnTimeline(self, self._history_prompt, archived=True)
            deferred.materialize_history(batch_limit=batch_limit)
            if self._deferred_stream is None:
                self._sync_turn_resolutions()

    def _turn_segments(self):
        owner = getattr(self, '_stream_owner', None)
        if owner is None:
            return (self,)
        head = owner.turn_head or owner
        sections = []
        for seg in (head, *head.turn_segments):
            activity = getattr(seg, 'activity', None)
            if activity is not None and activity not in sections:
                sections.append(activity)
        return tuple(sections) if sections else (self,)

    def _turn_attempts(self):
        attempts = []
        for activity in self._turn_segments():
            if activity._deferred_stream is not None:
                attempts.extend(activity._deferred_stream.native_tools.values())
            else:
                attempts.extend(activity._records.values())
        return tuple(attempts)

    def _sync_turn_resolutions(self):
        segments = self._turn_segments()
        if not any(seg._has_error_records for seg in segments):
            return
        turn_attempts = self._turn_attempts()
        recovered = recovered_tool_failures(turn_attempts)
        resolved_runs = resolved_nonzero_run_retries(turn_attempts)
        for seg in segments:
            if seg._deferred_stream is not None:
                if seg is not self:
                    seg._refresh_summary(not seg.process_content.isHidden())
                continue
            changed = False
            for previous in seg._records.values():
                hidden = previous.tool_id in recovered
                resolved = previous.tool_id in resolved_runs
                if previous._recovered_failure != hidden or previous._resolved_retry != resolved:
                    previous._recovered_failure = hidden
                    previous._resolved_retry = resolved
                    previous._render_title()
                    changed = True
            if changed and seg is not self:
                seg._refresh_summary(not seg.process_content.isHidden())
            if changed:
                seg._sync_read_groups()

    def _history_tool_names(self):
        """摘要只报**有效**操作。

        以前按工具名去重、不看结果，两个 `web_fetch` 全失败时摘要仍写「读取了网页」，
        而下面三行又写着「未完成」——同一屏里自相矛盾。失败的只读尝试改由
        `_trial_failures()` 收成一句计数。
        """
        if self._deferred_stream is not None:
            recovered = recovered_tool_failures(self._deferred_stream.native_tools.values())
            return [event.name for event in self._deferred_stream.native_tools.values()
                    if event.tool_id not in recovered
                    and event.phase == ToolPhase.END
                    and event.result is not None
                    and not event.result.is_error
                    and not quiet_tool_activity(event.name, event.arguments, event.phase.value,
                                               failed=False)]
        return [record.name for record in self._records.values()
                if record.state == 'end' and not record.failed and not record._recovered_failure
                and not quiet_tool_activity(record.name, record.arguments, record.state, failed=record.failed)]

    def _failure_rows(self, *, include_resolved_runs: bool = False):
        """本轮失败行的两本账：(逐条保留的, 折成计数的)，每项为 `(工具名, 错误码, 执行状态)`。

        摘要只报有效操作，但逐条保留的失败仍占一行——入口得留着，否则一个只失败了的
        回合会把过程区整块藏掉，用户再也看不到原因；不过同参数重跑已通过的 `run`
        只保留明细行用于审计，不再在折叠摘要里重复报警。
        """
        kept, folded = [], []
        turn_attempts = self._turn_attempts()
        if self._deferred_stream is not None:
            recovered = recovered_tool_failures(turn_attempts)
            resolved_runs = set() if include_resolved_runs else resolved_nonzero_run_retries(turn_attempts)
            for event in self._deferred_stream.native_tools.values():
                if (event.tool_id in recovered or event.tool_id in resolved_runs
                        or event.result is None or not event.result.is_error
                        or quiet_tool_activity(event.name, event.arguments, event.phase.value, failed=True)):
                    continue
                entry = (event.name, event.result.code, getattr(event, 'execution_status', ''))
                (folded if aggregates_failure(event) else kept).append(entry)
            return kept, folded
        resolved_runs = set() if include_resolved_runs else resolved_nonzero_run_retries(turn_attempts)
        for record in self._records.values():
            if (not record.failed or record._recovered_failure or record._quiet_activity
                    or record.tool_id in resolved_runs):
                continue
            code = record.result.code if record.result is not None else ''
            entry = (record.name, code, record.execution_status)
            (folded if record._aggregated else kept).append(entry)
        return kept, folded

    def _trial_failures(self):
        """被折成计数的只读失败（名字列表）。历史首屏还没建明细时从存档事件取。"""
        return self._failure_rows()[1]

    def _aggregated_records(self):
        # 被同参重试救回来的那些已经由 `_recovered_failure` 收走，不再计入聚合行。
        return [record for record in self._records.values()
                if record._aggregated and not record._recovered_failure and not record._quiet_activity]

    def _refresh_aggregate_row(self):
        """只读试探的普通失败不再在时间轴或末尾单列「另有 N 项未成功」，真正影响结果的问题由流式正文直接说明。"""
        if self.timeline:
            for record in self._aggregated_records():
                batch = self.timeline.by_id.get(record.tool_id)
                if batch:
                    batch.show_record(record)
            return
        records = self._aggregated_records()
        record_set = set(records)
        if self._aggregate_layout is not None:
            for idx in range(self._aggregate_layout.count() - 1, -1, -1):
                item = self._aggregate_layout.itemAt(idx)
                widget = item.widget() if item is not None else None
                if widget is not None and widget not in record_set:
                    self._aggregate_layout.removeWidget(widget)
                    if not getattr(widget, '_recovered_failure', False) and not getattr(widget, '_quiet_activity', False):
                        self.tools.addWidget(widget)
                    else:
                        widget.hide()
        # Keep incidental misses out of the legacy list, but allow a
        # failure-only disclosure to reveal the records it represents.
        only_misses = records and not any(
            not r._aggregated and not r._quiet_activity for r in self._records.values()
        )
        for record in records:
            record.set_revealed(only_misses and self._history_expanded and self._history_choice)
        if self._aggregate_row is not None:
            self._aggregate_row.hide()
        if self._aggregate_box is not None:
            self._aggregate_box.hide()

    def _toggle_aggregated(self, checked):
        records = self._aggregated_records()
        def change():
            for record in records:
                record.set_revealed(checked)
            if self._aggregate_box is not None:
                self._aggregate_box.setVisible(bool(checked and records))
        self._change_disclosure(self._aggregate_row, change)

    def _reasoning_font(self):
        owner = getattr(self, '_stream_owner', None)
        if owner is None:
            from codepulse.desktop.chat.desktop_chat import ChatMessage
            parent = self.parentWidget()
            while parent is not None and not isinstance(parent, ChatMessage):
                parent = parent.parentWidget()
            owner = parent
        return owner._body_font() if owner is not None else typography.text_font()

    def _wrap_run(self, browser, width=None):
        """Wrap one sealed process run at the exact answer-lane width so sealing never reflows lines."""
        owner = getattr(self, '_stream_owner', None)
        body_wrap = (
            owner.body.lineWrapColumnOrWidth()
            if width is None and owner is not None and owner._body is not None
            else 0
        )
        raw_width = body_wrap if body_wrap > 0 else (self.width() if width is None else width)
        target = max(100, raw_width)
        if browser.lineWrapMode() != QTextBrowser.LineWrapMode.FixedPixelWidth:
            browser.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        if browser.lineWrapColumnOrWidth() != target:
            browser.setLineWrapColumnOrWidth(target)

    def _wrap_runs(self):
        """封存段落跟随过程区宽度换行（与正文同一套规则，避免封存瞬间重折行）。"""
        owner = getattr(self, '_stream_owner', None)
        body_wrap = owner.body.lineWrapColumnOrWidth() if owner is not None and owner._body is not None else 0
        target = max(100, body_wrap if body_wrap > 0 else self.width())
        for run in self._runs:
            self._wrap_run(run["browser"], target)
        if self._collapsed_opening is not None:
            self._wrap_run(self._collapsed_opening, target)
            self._fit_collapsed_opening()

    def _toggle_history(self):
        if not self.has_details():
            return
        expanded = not self._history_expanded
        self._history_choice = True
        self._history_expanded = expanded
        owner = getattr(self, '_stream_owner', None)

        def expand_segment(panel, target):
            show = bool(target and (panel.has_own_details() or (panel.running and panel._records)))
            try:
                if show:
                    panel.ensure_history_details(batch_limit=self.HISTORY_EXPAND_BATCH)
                    if panel.running:
                        panel._sync_read_groups()
            except Exception:
                panel._history_expanded = not panel.process_content.isHidden()
                panel._sync_activities_expansion(panel._history_expanded)
                raise
            panel._history_expanded = bool(target)
            panel._sync_activities_expansion(show)
            panel.setVisible(show or panel._sync_collapsed_opening())

        def change():
            expand_segment(self, expanded)
            if owner is not None:
                for seg in owner.turn_segments:
                    if seg.activity is not None:
                        expand_segment(seg.activity, expanded)
                        seg.activity._refresh_summary()

        self._change_disclosure(self.header, change)

    def _toggle_activities(self, checked):
        self.set_activities_expanded(checked)

    def _sync_activities_expansion(self, expanded):
        # Completion and cache restoration must update the same pair of states
        # as a user click. Hiding only the content leaves a checked/down arrow.
        expanded = bool(expanded)
        if self.activities_toggle.isChecked() != expanded:
            with QSignalBlocker(self.activities_toggle):
                self.activities_toggle.setChecked(expanded)
        if self.process_content.isHidden() == expanded:
            self.process_content.setVisible(expanded)
        self._sync_bottom_margin()

    HISTORY_EXPAND_BATCH = 12

    def set_activities_expanded(self, expanded):
        expanded = bool(expanded)
        def change():
            try:
                if expanded:
                    self.ensure_history_details(batch_limit=self.HISTORY_EXPAND_BATCH)
            except Exception:
                self._sync_activities_expansion(not self.process_content.isHidden())
                raise
            if self._finished or self.timeline:
                self._history_expanded = expanded
                self.setVisible((self.has_own_details() and expanded) or self._sync_collapsed_opening())
            self._sync_activities_expansion(expanded)
        anchor = self.header if self.header.isVisible() else self
        self._change_disclosure(anchor, change)

    def _change_disclosure(self, control, change):
        transcript = self.parentWidget()
        from codepulse.desktop.chat.desktop_transcript import ChatTranscript
        while transcript is not None and not isinstance(transcript, ChatTranscript):
            transcript = transcript.parentWidget()
        # Opening a long process should leave its disclosure under the pointer,
        # rather than let the ordinary bottom-follow timer hide its beginning.
        anchor = ((control, None, control.mapTo(transcript.viewport(), QPoint()).y())
                  if transcript is not None else None)
        owner = getattr(self, '_stream_owner', None)
        changed_rows = None
        if owner is not None:
            head = owner.turn_head or owner
            changed_rows = tuple(dict.fromkeys((owner, head, *head.turn_segments)))
        with transcript.relayout_batch(anchor=anchor, changed=changed_rows) if transcript is not None else nullcontext():
            change()
            self._refresh_summary()
            # Lazy history creates nested layouts for the first time. Commit
            # their height before the outer transcript measures this row, also
            # for programmatic/cache opens that bypass nextCheckState().
            self.tools.invalidate()
            self.tools.activate()
            if self._aggregate_layout is not None:
                self._aggregate_layout.invalidate()
                self._aggregate_layout.activate()
            self._process_layout.invalidate()
            self._process_layout.activate()
            widget = self
            while widget is not None and (transcript is None or widget is not transcript.content):
                layout = widget.layout()
                if layout is not None:
                    layout.invalidate()
                    layout.activate()
                widget.updateGeometry()
                widget = widget.parentWidget()
            self.changed.emit()

    def _style_summary_toggle(self):
        body_font = self._reasoning_font()
        body_px = body_font.pixelSize() if body_font.pixelSize() > 0 else typography.ui_px(typography.BODY_SIZE)
        body_families = body_font.families() or list(typography.FONT_STACK)
        header_layout = self.header.layout() if hasattr(self, 'header') else None
        if header_layout is not None:
            header_bottom = self._timeline_vertical_pads()[0]
            margins = header_layout.contentsMargins()
            if margins.bottom() != header_bottom:
                header_layout.setContentsMargins(margins.left(), margins.top(), margins.right(), header_bottom)
        self.style_disclosure(self.summary_toggle, font_size=body_px, families=body_families)
        if self._notes_button is not None:
            self.style_disclosure(self._notes_button, font_size=body_px, families=body_families)
        if hasattr(self, 'elapsed_label'):
            elapsed_font = QFont(body_font)
            elapsed_font.setWeight(QFont.Weight.Normal)
            self.elapsed_label.setFont(elapsed_font)
            theme.style_widget(
                self.elapsed_label,
                f"QLabel {{ color:@muted; background:transparent; border:0;"
                f" font-family:{typography.font_css(body_families)}; font-size:{body_px}px; font-weight:400; }}",
            )

    @staticmethod
    def style_disclosure(button, *, font_size=None, families=None):
        size = max(12, int(font_size)) if font_size else typography.ui_px(typography.BODY_SIZE)
        from codepulse.desktop.chat.desktop_chat_code import chat_font
        font = chat_font(size, family=families)
        font.setWeight(QFont.Weight.Normal)
        button.setFont(font)
        target_h = max(26, QFontMetrics(font).height() + 6)
        button.setFixedHeight(target_h)
        theme.style_widget(button,
            "QPushButton { text-align:left; padding:2px 24px 2px 0; border:1px solid transparent;"
            " border-radius:3px; color:@muted; background:transparent;"
            f" font-family:{typography.font_css(families)}; font-size:{size}px; font-weight:400; }}"
            "QPushButton:hover { color:@ink; }"
            "QPushButton:disabled { color:@muted; }")

    def apply_layout(self):
        self._style_summary_toggle()
        self._style_collapsed_opening()
        body_font = self._reasoning_font()
        body_px = body_font.pixelSize() if body_font.pixelSize() > 0 else typography.ui_px(typography.BODY_SIZE)
        body_families = body_font.families() or list(typography.FONT_STACK)
        if self.timeline:
            self.timeline.apply_layout()
        self.header.update()
        self.layout().setSpacing(4)
        if hasattr(self, '_process_layout'):
            self._process_layout.setSpacing(4)
        phase_font = QFont(body_font)
        phase_font.setWeight(QFont.Weight.Normal)
        self.phase_label.setFont(phase_font)
        theme.style_widget(
            self.phase_label,
            f"color:@muted; font-family:{typography.font_css(body_families)};"
            f" font-size:{body_px}px; font-weight:400; background:transparent;",
        )
        for record in self._records.values():
            record.toggle.refresh_typography()
            record._render_title()
            if record._card is not None and hasattr(record._card, 'apply_theme'):
                record._card.apply_theme()
        for group in self._read_groups.values():
            group.apply_layout()
        for group in self._explore_groups.values():
            group.apply_layout()
        for thought in self._thought_rows.values():
            thought.apply_layout()
        if self._aggregate_row is not None:
            label_size = max(12, self._reasoning_font().pixelSize() - 1)
            self._aggregate_row.label_font = ui.ui_font(label_size, 500, tracking=0)
            self._aggregate_row.setFont(self._aggregate_row.label_font)
            self._aggregate_row.update()
        if hasattr(self, 'process_content'):
            self.process_content.update()
        if hasattr(self, 'activities_toggle'):
            self.activities_toggle.update()
        self._sync_bottom_margin()

    def set_show_elapsed(self, enabled) -> None:
        """设置里的「显示耗时」：只管「已处理 / 已完成，用时 N」这两句总耗时。

        过程区内部（思考块、工具行、底部的段计时）不再各自报秒数——那是
        用户明确要求删掉的；计时口径只剩顶部这一份。
        """
        enabled = bool(enabled)
        if enabled == self.show_elapsed:
            return
        self.show_elapsed = enabled
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    _POST_TEXT_THINKING_DELAY_MS = 400
    _BETWEEN_ROUNDS_THINKING_DELAY_MS = 800

    def _is_live_timeline(self) -> bool:
        return bool(self.timeline is not None and not self.timeline.archived)

    def _thinking_caption(self) -> str:
        return "正在思考" if self._is_live_timeline() else "思考中…"

    def _has_unrevealed_text(self) -> bool:
        owner = getattr(self, '_stream_owner', None)
        stream = getattr(owner, 'stream', None) if owner is not None else None
        if stream is None:
            return False
        notices = stream.adapter.notices
        for event in stream._pending_events:
            if event.get('t') == 'text.delta' and event.get('text'):
                if notices.get(event.get('itemId')) not in {'meta', 'error', 'command'}:
                    return True
        for block in stream.state.blocks:
            if block.kind != 'text' or not block.buf:
                continue
            if notices.get(block.id, block.name) in {'meta', 'error', 'command'}:
                continue
            rendered = stream.rendered.get(block.id)
            if rendered is None or len(rendered.buf) < len(block.buf):
                return True
        return False

    def _has_queued_active_tools(self) -> bool:
        owner = getattr(self, '_stream_owner', None)
        stream = getattr(owner, 'stream', None) if owner is not None else None
        if stream is None:
            return False
        for event in stream._pending_events:
            t = event.get('t')
            if t == 'tool.start' and event.get('status', 'pending') in {'pending', 'in_progress'}:
                return True
            if t == 'tool.update' and event.get('status') in {'pending', 'in_progress'}:
                return True
        for block in stream.state.blocks:
            if block.kind not in {'tool', 'tool_use'}:
                continue
            rendered = stream.rendered.get(block.id)
            if rendered != block and (block.kind == 'tool_use' or block.status in {'pending', 'in_progress'}):
                return True
        return False

    def _has_queued_tools(self) -> bool:
        if self._has_queued_active_tools():
            return True
        owner = getattr(self, '_stream_owner', None)
        stream = getattr(owner, 'stream', None) if owner is not None else None
        if stream is None:
            return False
        for event in stream._pending_events:
            if event.get('t') == 'tool.start':
                return True
        for block in stream.state.blocks:
            if block.kind in {'tool', 'tool_use'} and block.id not in self._records:
                return True
        return False

    def note_text_revealed(self) -> None:
        """Called inside StreamRenderer.flush() once all buffered text is revealed."""
        if (
            not self.running
            or self._finished
            or self._paused_for_input
            or self._waiting_tools
            or self._has_active_tools()
            or self._has_unrevealed_text()
            or self._has_queued_tools()
            or self.phase_label.retry is not None
        ):
            return
        if self._pending_live_thinking:
            self._pending_live_thinking = False
            self._set_live_thinking(True)
        elif self._is_live_timeline() and self._text_complete and not self._thinking_active:
            self._schedule_live_thinking(self._POST_TEXT_THINKING_DELAY_MS)

    def _set_live_thinking(self, active: bool) -> None:
        """Drive the single shimmer status, preferring in-place on the trailing batch."""
        self._thinking_delay_timer.stop()
        if active:
            owner = getattr(self, '_stream_owner', None)
            if (
                not self.running
                or self._finished
                or self._paused_for_input
                or self._waiting_tools
                or self._has_active_tools()
                or self._has_queued_tools()
                or self.phase_label.retry is not None
                or (owner is not None and owner.suppress_footer)
            ):
                return
            if self._is_live_timeline() and self._has_unrevealed_text():
                # Avoid flashing '正在思考' while the typewriter is still revealing
                # prose; note_text_revealed() activates it atomically once done.
                self._pending_live_thinking = True
                return
            self._pending_live_thinking = False
            was_active = self._thinking_active
            was_in_batch = bool(
                self._is_live_timeline()
                and any(b._thinking_mode for b in self.timeline.batches)
            )
            was_phase = (self.phase_label.text(), not self.phase_label.isHidden(), self.phase_label._shimmer)
            self._thinking_active = True
            in_batch = (
                self._is_live_timeline()
                and self._history_expanded
                and self.timeline.set_thinking_overlay(True)
            )
            active_thought = self._thought_rows.get(self._active_thought)
            direct_thought = bool(
                active_thought is not None
                and not active_thought.completed
                and not active_thought.isHidden()
            )
            if in_batch or direct_thought:
                self.phase_label.show_status('')
            else:
                if self._is_live_timeline():
                    self.timeline.set_thinking_overlay(False)
                caption = self._thinking_caption()
                if self.phase_label.text() != caption or self.phase_label.isHidden() or not self.phase_label._shimmer:
                    self.phase_label.start(caption)
            now_phase = (self.phase_label.text(), not self.phase_label.isHidden(), self.phase_label._shimmer)
            if not was_active or in_batch != was_in_batch or now_phase != was_phase:
                self._refresh_summary(not self.process_content.isHidden())
                self.changed.emit()
            return
        self._pending_live_thinking = False
        self._need_clear_thinking_on_paint = False
        changed = self._thinking_active
        self._thinking_active = False
        if self._is_live_timeline():
            self.timeline.set_thinking_overlay(False)
        if changed:
            if self._is_live_timeline() and self.running and not self._finished:
                show = self._history_expanded and self.has_own_details()
                self._sync_activities_expansion(show)
                want_self = bool(show or self._sync_collapsed_opening())
                if self.isHidden() == want_self:
                    self.setVisible(want_self)
            self._sync_bottom_margin()

    def _schedule_live_thinking(self, delay_ms: int) -> None:
        if not self._is_live_timeline() or not self.running or self._finished or self._paused_for_input:
            return
        if (
            self._thinking_active
            or self._waiting_tools
            or self._has_active_tools()
            or self._has_queued_tools()
            or self.phase_label.retry is not None
        ):
            return
        self._thinking_delay_timer.start(max(0, int(delay_ms)))

    def _on_thinking_delay_timeout(self) -> None:
        owner = getattr(self, '_stream_owner', None)
        if (
            not self._is_live_timeline()
            or not self.running
            or self._finished
            or self._paused_for_input
            or self._streaming_response
            or self._waiting_tools
            or self._has_active_tools()
            or self._has_queued_tools()
            or self.phase_label.retry is not None
        ):
            return
        if owner is not None and (owner.stream.pending() or owner.stream.timer.isActive()):
            self._thinking_delay_timer.start(self._POST_TEXT_THINKING_DELAY_MS)
            return
        self._set_live_thinking(True)

    def note_thinking_activity(self) -> None:
        """Model emitted thinking deltas: show the quiet bottom shimmer immediately."""
        if not self.running or self._finished or self._streaming_response:
            return
        self._set_live_thinking(True)

    def begin_task(self, prompt):
        """Production turns share the same stage projection as the SSE consumer."""
        if prompt:
            self._history_prompt = prompt
        self.presentation = TurnPresentation(prompt)
        self._pending_live_thinking = False
        self._need_clear_thinking_on_paint = False
        self._history_expanded = True
        self.timeline = TurnTimeline(self, prompt)
        self._set_live_thinking(True)

    def _show_waiting_status(self):
        if self._is_live_timeline():
            if self._thinking_active and self.running and not self._finished and not self._waiting_tools and not self._has_active_tools():
                if self._history_expanded and self.timeline.set_thinking_overlay(True):
                    self.phase_label.show_status('')
                    return
                self.timeline.set_thinking_overlay(False)
                caption = self._thinking_caption()
                if self.phase_label.text() != caption or self.phase_label.isHidden() or not self.phase_label._shimmer:
                    self.phase_label.start(caption)
            return
        if (getattr(self, '_thinking_active', False) and self.running
                and not self._finished and not self._answer_started
                and not self._waiting_tools and not (self.timeline and self.timeline.batches)
                and not self._runs):
            if self.phase_label.text() != "思考中…" or self.phase_label.isHidden():
                self.phase_label.start("思考中…")
            return
        # A disabled timer should not leave a newly submitted turn blank.
        fallback = not self.show_elapsed and not (self.timeline and self.timeline.has_content())
        self.phase_label.show_status("正在处理…" if fallback else "")

    def opening_text(self) -> str:
        """Return the first real sealed prose paragraph without mounting deferred history."""
        import re
        raw = ""
        if self._runs:
            raw = (self._runs[0].get("text") or "").strip()
        else:
            deferred = self._deferred_stream
            if deferred is not None:
                if deferred._pending_events and not deferred.replaying_history:
                    deferred._drain_pending(track_deliveries=False)
                last_tool = deferred._last_sealing_tool_index()
                for i, block in enumerate(deferred.state.blocks):
                    if (i < last_tool and block.kind == 'text' and block.buf
                            and deferred.adapter.notices.get(block.id, block.name) not in {'meta', 'error', 'command'}):
                        raw = (deferred._full_sealed_texts.get(block.id, block.buf) or "").strip()
                        break
        if not raw:
            return ""
        return re.sub(r'(\*\*|__)(.+?)\1|`([^`]+)`', lambda m: m.group(2) or m.group(3), raw)

    # Calibrated vertical paddings per body pixel size (13–18px) so CJK ink gaps
    # match symmetrically across header->batch/thought, run->batch/thought,
    # batch/thought->run, and batch/thought->body (~1.85× glyph height; 37px @14px/1.5×).
    # Tuple: (header_bottom, run_top, run_bottom, tools_bottom)
    _TIMELINE_VERTICAL_PADS = {
        13: (5, 10, 13, 2),
        14: (8, 10, 15, 2),
        15: (9, 11, 15, 3),
        16: (11, 12, 16, 4),
        17: (14, 14, 17, 6),
        18: (15, 15, 19, 7),
    }

    def _body_pixel_size(self) -> int:
        font = self._reasoning_font()
        return font.pixelSize() if font.pixelSize() > 0 else typography.ui_px(typography.BODY_SIZE)

    def _timeline_vertical_pads(self) -> tuple[int, int, int, int]:
        size = self._body_pixel_size()
        hit = self._TIMELINE_VERTICAL_PADS.get(size)
        if hit is not None:
            return hit
        scale = size / 14.0
        return (
            max(4, round(8 * scale)),
            max(8, round(10 * scale)),
            max(11, round(15 * scale)),
            max(0, round(2 * scale)),
        )

    def _run_top_pad_px(self) -> int:
        return self._timeline_vertical_pads()[1]

    def _run_top_pad(self, browser) -> int:
        return self._run_top_pad_px() if browser.property('processTopGap') else 0

    def _run_bottom_pad(self) -> int:
        return self._timeline_vertical_pads()[2]

    def _fit_collapsed_opening(self):
        view = self._collapsed_opening
        if view is None:
            return
        height = max(22, math.ceil(view.document().size().height()) + self._run_bottom_pad())
        if height != view.height():
            view.setFixedHeight(height)

    def _style_collapsed_opening(self):
        view = self._collapsed_opening
        if view is None:
            return
        font = QFont(self._reasoning_font())
        font.setWeight(QFont.Weight.Normal)
        font.setStyleName('')
        view.setFont(font)
        self._style_run(view)
        text = view.text()
        doc = view.document()
        ink = typography.text_brush(theme.color(typography.INK))
        block = QTextBlockFormat()
        block.setLineHeight(
            typography.chat_line_height(font.pixelSize()),
            QTextBlockFormat.LineHeightTypes.MinimumHeight.value,
        )
        if text and view.toPlainText() == text:
            cursor = QTextCursor(doc)
            cursor.select(QTextCursor.SelectionType.Document)
            style = QTextCharFormat()
            style.setFont(font)
            style.setForeground(ink)
            cursor.mergeCharFormat(style)
            cursor.mergeBlockFormat(block)
            regular_process_text(doc)
        else:
            view.clear()
            if text:
                cursor = view.textCursor()
                style = QTextCharFormat()
                style.setFont(font)
                style.setForeground(ink)
                cursor.setBlockFormat(block)
                cursor.insertText(text, style)
                regular_process_text(doc)
        doc.setDocumentMargin(0)
        self._wrap_run(view)
        if text and doc.firstBlock().isValid() and doc.firstBlock().layout().lineCount() == 0:
            tw = doc.textWidth()
            doc.setTextWidth(-1)
            if tw > 0:
                doc.setTextWidth(tw)
        view._paint_cache = None
        self._fit_collapsed_opening()
        view.viewport().update()

    def _owner_has_answer_body(self) -> bool:
        owner = getattr(self, '_stream_owner', None)
        if owner is None:
            return False
        head = owner.turn_head or owner
        return any(seg._has_answer_body() for seg in (head, *head.turn_segments))

    def _has_user_continuation(self) -> bool:
        """Return whether a user row (clarification reply / steering) sits between head and its continuations."""
        owner = getattr(self, '_stream_owner', None)
        if owner is None or owner.turn_head is not None or not owner.turn_segments:
            return False
        transcript = getattr(owner, 'artifact_transcript', None)
        messages = getattr(transcript, 'messages', None) if transcript is not None else None
        if not messages:
            return True
        try:
            head_idx = messages.index(owner)
            seg_indices = [messages.index(seg) for seg in owner.turn_segments if seg in messages]
        except ValueError:
            return True
        if not seg_indices:
            return False
        return any(msg.role == 'user' for msg in messages[head_idx + 1:max(seg_indices)])

    def _sync_collapsed_opening(self, *, names=None) -> bool:
        """Keep the first real opening sentence visible when collapsed unless real execution completed or answer prose is shown."""
        text = self.opening_text()
        has_continuation = self._has_user_continuation()
        completed_execution = bool(
            self._finished
            and not self._paused_for_input
            and not has_continuation
            and (names if names is not None else self._history_tool_names())
            and (self._outcome == "已完成" or self._owner_has_answer_body())
        )
        show = bool(
            not self._history_expanded
            and text
            and not self.suppress_header
            and (self._finished or self.timeline)
            and not completed_execution
        )
        if show:
            created = self._collapsed_opening is None
            if created:
                view = _CollapsedOpeningView(self)
                view.document().documentLayout().documentSizeChanged.connect(self._fit_collapsed_opening)
                self._collapsed_opening = view
                index = self.layout().indexOf(self.process_content)
                self.layout().insertWidget(index if index >= 0 else 0, view)
            if created or self._collapsed_opening.text() != text:
                self._collapsed_opening.setText(text)
                self._style_collapsed_opening()
            self._collapsed_opening.show()
        elif self._collapsed_opening is not None:
            self._collapsed_opening.hide()
        return show

    def _refresh_summary(self, expanded=False):
        names = self._history_tool_names()
        show_opening = self._sync_collapsed_opening(names=names)
        own_details = self.has_own_details(names=names)
        if self.timeline and not self.timeline.archived:
            show = self._history_expanded and own_details
            self._sync_activities_expansion(show)
            want_self = bool(show or show_opening)
            if self.isHidden() == want_self:
                self.setVisible(want_self)
        tool_count = len(names)
        count = f"{tool_count}次操作" if tool_count else ""
        details = self.has_details(names=names)
        # Late results may add details, but must never open a completed turn.
        if self._finished:
            want_self = bool((own_details and self._history_expanded) or show_opening)
            if self.isHidden() == want_self:
                self.setVisible(want_self)
        if self.suppress_header:
            if not self.elapsed_label.isHidden():
                self.elapsed_label.setVisible(False)
            if not self.summary_toggle.isHidden():
                self.summary_toggle.setVisible(False)
            if not self.header.isHidden():
                self.header.setVisible(False)
            self._refresh_activities(names=names, details=own_details)
            self._refresh_aggregate_row()
            return
        timed = self.show_elapsed and self.elapsed >= 1
        if self._outcome == "已完成":
            text = f"用时 {short_duration(self.elapsed)}" if timed else "已完成"
        else:
            text = self._outcome + (f"，用时 {short_duration(self.elapsed)}" if timed else "")
        visible = (not self._paused_for_input) and self._finished and (details or timed or self._outcome != "已完成")
        live = not self._paused_for_input and self.running and not self._finished
        live_timeline = live and self._is_live_timeline()
        interactive = False if live_timeline else (live and self.timeline is not None and details)
        if interactive:
            text = self.elapsed_label.text() if self.show_elapsed else "执行过程"
            visible = True
        toggle_dirty = (
            self.summary_toggle.expanded != self._history_expanded
            or self.summary_toggle.has_details != details
            or self.summary_toggle.always_show_chevron != details
            or self.summary_toggle.isEnabled() != details
            or self.summary_toggle.text() != text
            or (not self.summary_toggle.isHidden()) != visible
        )
        self.summary_toggle.expanded = self._history_expanded
        self.summary_toggle.has_details = details
        self.summary_toggle.always_show_chevron = details
        if self.summary_toggle.isEnabled() != details:
            self.summary_toggle.setEnabled(details)
        target_cursor = Qt.CursorShape.PointingHandCursor if details else Qt.CursorShape.ArrowCursor
        if self.summary_toggle.cursor().shape() != target_cursor:
            self.summary_toggle.setCursor(target_cursor)
        if self.summary_toggle.text() != text:
            self.summary_toggle.setText(text)
        if (not self.summary_toggle.isHidden()) != visible:
            self.summary_toggle.setVisible(visible)
        want_elapsed = bool(live and self.show_elapsed and not interactive and not live_timeline)
        elapsed_changed = (not self.elapsed_label.isHidden()) != want_elapsed
        if elapsed_changed:
            self.elapsed_label.setVisible(want_elapsed)
        want_header = bool(want_elapsed or visible)
        header_changed = (not self.header.isHidden()) != want_header
        if header_changed:
            self.header.setVisible(want_header)
        if want_header and (header_changed or elapsed_changed or toggle_dirty):
            self.header.update()
        action = "收起过程" if self._history_expanded else "展开过程"
        acc_name = text + (f"，{action}" if details else "")
        if self.summary_toggle.accessibleName() != acc_name:
            self.summary_toggle.setAccessibleName(acc_name)
        acc_desc = (f"{action} · {count}" if count else action) if details else text
        if self.summary_toggle.accessibleDescription() != acc_desc:
            self.summary_toggle.setAccessibleDescription(acc_desc)
        if visible and toggle_dirty:
            self.summary_toggle.update()
        self._sync_bottom_margin()
        self._refresh_activities(names=names, details=own_details)
        self._refresh_aggregate_row()
        self._sync_thought_axis()

    def _refresh_activities(self, *, names=None, details=None):
        if names is None:
            names = self._history_tool_names()
        if details is None:
            details = self.has_details(names=names)
        labels = {
            'run': '运行了命令', 'edit': '编辑了文件', 'write': '创建了文件',
            'read': '已读取文件', 'read_image': '查看了图像', 'generate_image': '生成了图片', 'generate_video': '生成了视频', 'search': '搜索了文件内容',
            'find': '查找了文件', 'web_search': '搜索了网页', 'web_fetch': '读取了网页',
            'get_weather': '查询了天气',
        }
        visible_names = [name for name in names if name != 'discover_tools'] or list(names)
        parts = []
        called = []
        for name in visible_names:
            if name in labels:
                part = labels[name]
                if part not in parts:
                    parts.append(part)
                continue
            label, kind = tool_display(name)
            if name.startswith('mcp__') and kind == '工具':
                target = name[5:].split('__', 1)[0] or label
            else:
                target = label
            if target not in called:
                called.append(target)
        if called:
            parts.append('调用了 ' + '、'.join(called))
        kept, folded = self._failure_rows()
        if self.has_reasoning() and not parts:
            parts.append('进行了思考')
        if self._runs and not parts:
            parts.append('查看执行过程')
        if self.notices and not parts:
            parts.append('查看运行记录')
        text = '，'.join(parts[:3])+('等' if len(parts) > 3 else '')
        # 折起来的只读失败只留一句计数：要细节就点过程区末尾那一行。
        # 一个只失败了的回合也得有入口，所以没成功操作时这句自己顶上去。
        # 未匹配到原文时没有写入，换上下文重试后也不应累计为失败项。
        pending = pending_phrase([entry for entry in kept if entry[:2] != ('edit', 'match_count')], folded)
        if pending:
            text = f'{text}，另有 {pending}' if text else f'有 {pending}'
        self.activities_toggle.setText(text)
        self.activities_toggle.setAccessibleDescription(
            '收起活动列表' if self.activities_toggle.isChecked() else '展开活动列表')
        # 顶部的「已完成，用时 …」已直接控制过程区展开/收起，不再在时间轴上方
        # 叠一行「查找了文件，已读取文件，运行了命令等」二级开关。
        self.activities_toggle.setVisible(False)

    def has_own_details(self, *, names=None):
        if self.timeline and not self.timeline.archived and self._deferred_stream is None:
            visible_reasoning = any(
                not getattr(t, '_suppress_initial', False) for t in self._thought_rows.values()
            )
            return self.timeline.has_content() or bool(self._runs or visible_reasoning)
        if names is None:
            names = self._history_tool_names()
        deferred = self._deferred_stream
        deferred_details = bool(deferred)
        if deferred is not None and deferred.native_tools and not names:
            # A cold history containing only routine operations must not expose an
            # empty disclosure, but keep any preceding commentary or reasoning.
            blocks = deferred.state.blocks
            last_tool = deferred._last_sealing_tool_index()
            deferred_details = any(block.kind == 'thinking' and block.buf
                                   or block.kind == 'text' and i < last_tool and block.buf
                                   for i, block in enumerate(blocks))
        kept, folded = self._failure_rows(include_resolved_runs=True)
        return bool(deferred_details or names or self._reasoning or self._runs or self.notices
                    or kept or folded)

    def has_details(self, *, names=None):
        if self.has_own_details(names=names):
            return True
        if self.suppress_header:
            return False
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            return any(seg.activity is not None and seg.activity.has_own_details()
                       for seg in owner.turn_segments)
        return False

    def add_notice(self, text, *, key=None):
        """Record operational notices without cluttering the process timeline with an extra drawer."""
        if not text.strip():
            return
        if key is None and text.strip() in self.notices.values():
            return
        self.notices[key if key is not None else len(self.notices)] = text.strip()
        if self._notices_label is None:
            self._notices_label = QLabel(self.process_content)
            self._notices_label.setTextFormat(Qt.TextFormat.PlainText)
            self._notices_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self._notices_label.setWordWrap(True)
            theme.style_widget(self._notices_label, 'color:@ink_soft; font-size:14px; background:transparent;')
            self._process_layout.addWidget(self._notices_label)
        self._notices_label.setText('\n'.join(self.notices.values()))
        self._notices_label.hide()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def _toggle_notes(self):
        def change():
            self._notes_button.expanded = not self._notes_button.expanded
            self._notices_label.setVisible(self._notes_button.expanded)
            self._notes_button.update()
        self._change_disclosure(self._notes_button, change)

    def seal_run(self, text, *, preview_limit=None, document=None, at=None):
        """把一段叙述封存进过程流，排在此刻已就位的工具记录之前。

        保留完整富文本，后续工具和回答接在它后面。
        """
        if not text:
            return
        browser = ChatTextBrowser(self.process_content)
        browser.setProperty("codepulseAbsoluteTypography", True)
        browser.setFrameShape(QFrame.Shape.NoFrame)
        font = self._reasoning_font()
        browser.setFont(font)
        has_visible_prior = any(
            (item := self.tools.itemAt(i)) is not None
            and item.widget() is not None
            and not item.widget().isHidden()
            for i in range(self.tools.count())
        )
        browser.setProperty('processTopGap', self._run_top_pad_px() if has_visible_prior else 0)
        self._style_run(browser)
        browser.setOpenExternalLinks(False)
        browser.setOpenLinks(False)
        browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.viewport().setAutoFillBackground(False)
        run = {"browser": browser, "button": None, "text": text}
        visible = text if preview_limit is None else text[:max(0, preview_limit-self._runs_visible_length)]
        self._runs_visible_length += len(visible)
        if len(visible) < len(text):
            button = QPushButton("查看完整过程说明", self.process_content)
            button.setObjectName("expandHistoricalCommentary")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda *_, run=run: self._expand_run(run))
            button.hide()
            run["button"] = button
        self.tools.addWidget(browser)
        if run["button"] is not None:
            self.tools.addWidget(run["button"])
        self._runs.append(run)
        if visible:
            if document is not None and len(visible) == len(text):
                document.setParent(browser)
                browser.setDocument(document)
            else:
                cursor = browser.textCursor()
                style = QTextCharFormat()
                style.setFont(font)
                style.setForeground(theme.color(typography.INK))
                block = QTextBlockFormat()
                block.setLineHeight(typography.chat_line_height(font.pixelSize()), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
                cursor.setBlockFormat(block)
                cursor.insertText(visible, style)
            browser.document().setDocumentMargin(0)
            browser.document().documentLayout().documentSizeChanged.connect(lambda *_, run=run: self._fit_run(run))
            regular_process_text(browser.document())
            browser.show()
            self._wrap_run(browser)
            self._fit_run(run)
            if run["button"] is not None:
                run["button"].show()
        else:
            browser.document().setDocumentMargin(0)
            browser.document().documentLayout().documentSizeChanged.connect(lambda *_, run=run: self._fit_run(run))
            browser.hide()
            if run["button"] is not None:
                run["button"].show()
        if self.timeline:
            self.timeline.commentary(browser, text, at=at, truncated=run["button"] is not None, button=run["button"])
            self._refresh_summary()
        else:
            self._sync_read_groups()
        self.changed.emit()

    def has_sealed_text(self):
        """Return whether this panel holds sealed prose without materializing deferred history."""
        if self._runs:
            return any(run.get("text") for run in self._runs)
        deferred = self._deferred_stream
        if deferred is not None:
            if deferred._pending_events and not deferred.replaying_history:
                deferred._drain_pending(track_deliveries=False)
            last_tool = deferred._last_sealing_tool_index()
            return any(
                i < last_tool and block.kind == 'text' and block.buf
                and deferred.adapter.notices.get(block.id, block.name) not in {'meta', 'error', 'command'}
                for i, block in enumerate(deferred.state.blocks)
            )
        return False

    def sealed_text(self):
        """过程流里所有封存段落的原始文本，按发生顺序拼接。"""
        deferred = self._deferred_stream
        if deferred is not None and not deferred.deferred_tool_ids:
            if deferred._pending_events and not deferred.replaying_history:
                deferred._drain_pending(track_deliveries=False)
            last_tool = deferred._last_sealing_tool_index()
            return "\n\n".join(
                deferred._full_sealed_texts.get(block.id, block.buf)
                for i, block in enumerate(deferred.state.blocks)
                if i < last_tool and block.kind == 'text' and block.buf
                and deferred.adapter.notices.get(block.id, block.name) not in {'meta', 'error', 'command'}
            )
        return "\n\n".join(run["text"] for run in self._runs)

    def _expand_run(self, run):
        with ui.disclosure_batch(self, anchor=run.get("button") or self):
            browser = run["browser"]
            browser.clear()
            cursor = browser.textCursor()
            font = self._reasoning_font()
            style = QTextCharFormat()
            style.setFont(font)
            style.setForeground(theme.color(typography.INK))
            block = QTextBlockFormat()
            block.setLineHeight(
                typography.chat_line_height(font.pixelSize()),
                QTextBlockFormat.LineHeightTypes.MinimumHeight.value,
            )
            cursor.setBlockFormat(block)
            cursor.insertText(run["text"], style)
            regular_process_text(browser.document())
            if run["button"] is not None:
                run["button"].setProperty("expandedRun", True)
                run["button"].hide()
            browser.show()
            self._wrap_runs()
            self._fit_run(run)
            self.changed.emit()

    def _fit_run(self, run):
        browser = run["browser"]
        # Match sealed-paragraph spacing above and below activity batches.
        height = max(22, math.ceil(browser.document().size().height())
                     + self._run_top_pad(browser) + self._run_bottom_pad())
        if height != browser.height():
            browser.setFixedHeight(height)

    def _style_run(self, browser):
        font = self._reasoning_font()
        top = self._run_top_pad(browser)
        bottom = self._run_bottom_pad()
        theme.style_widget(browser,
            f'font-family:{typography.font_css(font.families())}; '
            f'font-size:{font.pixelSize()}px; font-weight:400; '
            f'color:@ink; background:transparent; border:0; padding:{top}px 0 {bottom}px 0;')

    def add_reasoning(self, text):
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            owner.stream.thinking(text)
            if not owner._generating:
                owner.stream.flush()
            return
        self._render_reasoning(text)

    def _render_reasoning(self, text, *, block_id=None, duration_s=None):
        """追加一段模型推理，就地长在时间线里；增量插入，避免每帧全量重排。

        每个 thinking 块各占一个 ``ActivityThought``，插进 ``self.tools`` 的
        当前位置——读到的顺序就是「思考 → 工具 → 思考 → …」。在批次时间线里
        外层默认收起，点开外层后单行实时展示计时与尾行预览，点击该行可展开全文；
        历史恢复默认收起、惰性建框，展开时在有界视口内滚动阅读完整原文。
        """
        if not text:
            return
        lookup_key = block_id if block_id is not None else self._active_thought
        existing = self._thought_rows.get(lookup_key)
        catching_up = existing is not None and existing.completed
        if not catching_up:
            self.response_started('reasoning')
        self._reasoning += text
        key = lookup_key
        thought = existing
        created = thought is None
        if created:
            owner = getattr(self, '_stream_owner', None)
            if (
                self._is_live_timeline()
                and self._text_complete
                and owner is not None
                and getattr(owner, '_md_text', '').strip()
            ):
                owner.seal_before_tool()
            self.complete_active_thought()
            key = block_id if block_id is not None else object()
            thought = ActivityThought(self.process_content, font=self._reasoning_font)
            thought.changed.connect(self.changed)
            if duration_s is not None:
                thought.set_duration(duration_s)
            self._thought_rows[key] = thought
            if self.timeline:
                self.timeline.add_thought(thought)
            else:
                self.tools.addWidget(thought)
        elif duration_s is not None and thought._duration_s is None:
            thought.set_duration(duration_s)
        if not catching_up:
            self._active_thought = key
        suppressed = bool(getattr(thought, '_suppress_initial', False))
        if thought.in_batch:
            is_live = self.running and not self._finished and duration_s is None
            thought.set_streaming(is_live and not thought.completed)
            thought.append(text, live=is_live)
            if not catching_up and self.running and not self._finished:
                if not suppressed and self._history_expanded and (self.process_content.isHidden() or self.isHidden()):
                    self.process_content.show()
                    self.show()
                if (
                    self._response_kind == 'reasoning'
                    and self.phase_label.retry is None
                    and not self._tool_progress_active
                    and not self._live_hint_active
                    and not self._waiting_tools
                ):
                    if suppressed:
                        caption = self._thinking_caption()
                        if (
                            self.phase_label.text() != caption
                            or self.phase_label.isHidden()
                            or not self.phase_label._shimmer
                        ):
                            self.phase_label.start(caption)
                    else:
                        self.phase_label.show_status('')
            if created or duration_s is not None:
                if self.timeline:
                    self.timeline.refresh_thought(thought)
                self._refresh_summary(not self.process_content.isHidden())
                self.changed.emit()
            return
        if not suppressed and (not self.timeline or not getattr(thought, 'in_batch', False)):
            thought.setVisible(True)
        thought.set_streaming(self.running and not thought.completed and not suppressed)
        thought.append(text, live=self.running and not self._finished and not suppressed and not thought.isHidden())
        if self.running:
            if not suppressed and (self._history_expanded or not self.timeline):
                self.process_content.show()
                self.show()
            if (
                not suppressed
                and not self._finished
                and self._response_kind == 'reasoning'
                and self.phase_label.retry is None
                and not self._tool_progress_active
                and not self._live_hint_active
                and not self._waiting_tools
            ):
                # Active thought row already communicates thinking; avoid duplicating "思考中…".
                self.phase_label.show_status('')
            elif suppressed and not self._finished and not self._waiting_tools and self.phase_label.retry is None:
                self.phase_label.start('思考中…')
        # Public summary deltas do not change earlier operation groups.
        if not self.timeline:
            self._sync_read_groups()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def drop_thought_rows(self, block_ids):
        """Remove only the specified unsealed thought blocks (e.g. mid-turn stream retry)."""
        if not block_ids:
            return
        removed = False
        for key in list(block_ids):
            thought = self._thought_rows.pop(key, None)
            if thought is None:
                continue
            removed = True
            if self._active_thought == key:
                self._active_thought = None
            if self.timeline:
                self.timeline.remove_thought(thought)
            self.tools.removeWidget(thought)
            thought.hide()
            thought.deleteLater()
        if not removed:
            return
        self._reasoning = "".join(t.text for t in self._thought_rows.values())
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def reset_reasoning(self):
        """流式重试（Event.reset_text）时清掉已渲染的推理，避免与重试后的思考重复。"""
        if not self._reasoning:
            return
        self._reasoning = ""
        for thought in self._thought_rows.values():
            self.tools.removeWidget(thought)
            thought.hide()
            thought.deleteLater()
        self._thought_rows.clear()
        if self.timeline:
            self.timeline.clear_thoughts()
            self._refresh_summary()
        self._active_thought = None
        self.changed.emit()

    def has_reasoning(self):
        return bool(self._reasoning or self._deferred_stream is not None and any(
            block.kind == 'thinking' and block.buf for block in self._deferred_stream.state.blocks))

    def complete_active_thought(self):
        thought = self._thought_rows.get(self._active_thought)
        if thought is not None:
            thought.set_completed()
            if self.timeline and thought.in_batch:
                self.timeline.refresh_thought(thought)
        self._active_thought = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._wrap_runs()
        for run in self._runs:
            self._fit_run(run)

    _STREAM_STALL_HINT_SECONDS = 3.0
    _FIRST_RESPONSE_HINT_SECONDS = 12.0

    def tick(self):
        if self.running:
            active_thought = self._thought_rows.get(self._active_thought)
            if active_thought is not None:
                active_thought.tick()
            now = time.monotonic()
            self.elapsed = now - self.started
            if (self._request_started is not None and self._waiting_for_response
                    and now - self._request_started >= self._FIRST_RESPONSE_HINT_SECONDS
                    and not self._live_hint_active and not self._paused_for_input
                    and not self._waiting_tools and self.phase_label.retry is None
                    and not self._has_active_tools() and not self._has_queued_active_tools()
                    and not self._has_unrevealed_text()):
                owner = getattr(self, '_stream_owner', None)
                if owner is None or not owner.suppress_footer:
                    self._set_live_thinking(False)
                    self._live_hint_active = True
                    self.phase_label.start_wait('正在等待模型返回…', self._request_started)
                    self.changed.emit()
            if (
                not self._paused_for_input
                and not self._waiting_tools
                and self.phase_label.retry is None
                and not self._text_complete
                and self._response_kind == 'text'
                and self._last_stream_activity_mono > 0.0
                and self.phase_label.isHidden()
                and (now - self._last_stream_activity_mono) >= self._STREAM_STALL_HINT_SECONDS
            ):
                owner = getattr(self, '_stream_owner', None)
                if owner is None or not owner.suppress_footer:
                    self._live_hint_active = True
                    self.phase_label.start_wait("等待模型继续输出…", self._last_stream_activity_mono)
                    self.changed.emit()
        text = f"已处理 {span_text(self.elapsed)}" if self.running else self._outcome+" "+duration(self.elapsed)
        if text != self.elapsed_label.text():
            self.elapsed_label.setText(text)
            if not (self.running and self._is_live_timeline()):
                self._refresh_summary(not self.process_content.isHidden())
                self.elapsedChanged.emit(text)

    def begin_waiting(self, iteration=None):
        """A new model request (or retry) can wait again after tool output."""
        if not self.running or (iteration is not None and iteration <= self._response_iteration):
            return
        if iteration is not None:
            self._response_iteration = iteration
            owner = getattr(self, '_stream_owner', None)
            if owner is not None:
                owner.stream.adapter.close('thinking')
            self.complete_active_thought()
        self._request_started = time.monotonic()
        self._waiting_for_response = True
        self._streaming_response = False
        self._answer_started = False
        if not self._has_unrevealed_text():
            self._text_complete = False
        self._response_kind = None
        self._last_stream_activity_mono = 0.0
        self._live_hint_active = False
        self._tool_progress_active = False
        if self._is_live_timeline():
            if self._has_queued_tools():
                self._thinking_delay_timer.stop()
                return
            if not self._runs and not self.timeline.batches and not self._has_unrevealed_text():
                self._set_live_thinking(True)
            else:
                self._set_live_thinking(False)
                self._schedule_live_thinking(self._BETWEEN_ROUNDS_THINKING_DELAY_MS)
            return
        self._thinking_active = False
        self.set_phase("等待模型响应")

    def note_text_queued(self):
        """新正文已进入流缓冲：撤掉上一轮停顿或工具参数提示，避免误导。"""
        if self.running:
            self._text_complete = False
            self._pending_live_thinking = False
            self._need_clear_thinking_on_paint = True
            self._thinking_delay_timer.stop()
            self._last_stream_activity_mono = time.monotonic()
            self._tool_progress_active = False
            had_stall_hint = self._live_hint_active
            self._live_hint_active = False
            if self._is_live_timeline():
                # Let response_started('text') clear '正在思考' inside _stream_frame()
                # on the exact frame text paints, avoiding a 1-frame blank flash.
                if had_stall_hint and self.phase_label.retry is None and not self._waiting_tools:
                    self.phase_label.show_status('')
            else:
                self._set_live_thinking(False)

    def response_started(self, kind='text'):
        if self.running:
            self._request_started = None
            self._waiting_for_response = False
            self._streaming_response = not (kind == 'text' and getattr(self, '_text_complete', False))
            self._response_kind = kind
            self._last_stream_activity_mono = time.monotonic()
            self.phase_label.phase = 'model_streaming'
            if kind == 'text':
                if not self._text_complete or self._need_clear_thinking_on_paint:
                    self._set_live_thinking(False)
                elif self._thinking_delay_timer.isActive():
                    # Keep the post-text thinking delay measured after the last
                    # typewriter frame finishes rendering, not from packet arrival.
                    self._thinking_delay_timer.start(self._POST_TEXT_THINKING_DELAY_MS)
                self.complete_active_thought()
                self._answer_started = True
                if self.timeline and not self.timeline.batches and self.timeline.intro and not self.timeline.intro.isHidden():
                    self.timeline.intro.hide()
                    self._refresh_summary()
                if not self._tool_progress_active and not (self._text_complete and self._thinking_active):
                    self._live_hint_active = False
                    self.phase_label.show_status('')
            else:
                self._tool_progress_active = False
                self._live_hint_active = False
                active = self._thought_rows.get(self._active_thought)
                if active is not None and not getattr(active, '_suppress_initial', False):
                    self.phase_label.show_status('')
                else:
                    self.phase_label.start(self._thinking_caption())
            self._sync_bottom_margin()

    def note_tool_stream_progress(self):
        """模型正在流式生成工具参数分片（尚未形成可见工具行）时保持状态可见。"""
        if (
            not self.running
            or self._paused_for_input
            or self._waiting_tools
            or self._has_active_tools()
            or self._has_queued_tools()
            or self.phase_label.retry is not None
            or self._response_kind == 'tool'
        ):
            return
        owner = getattr(self, '_stream_owner', None)
        if owner is not None and owner.suppress_footer:
            return
        self._last_stream_activity_mono = time.monotonic()
        self._waiting_for_response = False
        self._tool_progress_active = True
        self._live_hint_active = True
        if self._is_live_timeline():
            self._set_live_thinking(True)
            return
        if self.timeline and self.timeline.has_content():
            if not self.phase_label.isHidden():
                self.phase_label.show_status('')
            return
        text = "正在准备下一步操作。" if self.presentation else "正在生成工具参数…"
        if text != self.phase_label.text() or self.phase_label.isHidden():
            self.phase_label.start(text)
            self.changed.emit()

    def response_text_done(self):
        """文字块已结束，后续仍需等待协议最终状态，不能提前判为成功。"""
        if self.running:
            owner = getattr(self, '_stream_owner', None)
            if owner is not None:
                owner.stream.adapter.close('thinking')
            self._text_complete = True
            self._waiting_for_response = self._streaming_response = False
            self._tool_progress_active = False
            self._live_hint_active = False
            self._response_kind = 'text'
            if self._is_live_timeline():
                if not self._has_unrevealed_text():
                    self._set_live_thinking(False)
                    self.phase_label.show_status('')
                    self._schedule_live_thinking(self._POST_TEXT_THINKING_DELAY_MS)
            else:
                self.phase_label.show_status('')
            self.changed.emit()

    def set_phase(self, phase):
        if self.phase_label.retry is not None:
            return
        if self._live_hint_active and self._waiting_for_response and phase in self._THINKING_STAGES:
            return
        if self._response_kind == 'text' and not self._waiting_for_response:
            return
        active_thought = self._thought_rows.get(self._active_thought)
        if (
            self._response_kind == 'reasoning'
            and active_thought is not None
            and not getattr(active_thought, '_suppress_initial', False)
            and not self._waiting_for_response
        ):
            return
        # 「等待模型响应」是内部阶段：每多打一次模型就翻一次这块牌，用户看到的
        # 就是同一句话反复出现。等响应、重连、想，在用户眼里都是「思考中」。
        if phase in self._THINKING_STAGES:
            if self.presentation:
                if self.presentation.waiting:
                    self.phase_label.start("等待你的授权")
                elif not self.presentation.pending:
                    self._show_waiting_status()
                else:
                    self.phase_label.show_status('')
                return
            phase = '思考中'
        if self.running and not self._streaming_response:
            text = phase+"…" if not phase.endswith(("…", "。")) else phase
            if text != self.phase_label.text() or self.phase_label.isHidden():
                if self._waiting_for_response:
                    self.phase_label.start(text)
                else:
                    self.phase_label.show_status(text)
                self.changed.emit()

    def status(self, text):
        """一句话阶段：不套 `set_phase` 的省略号和「思考中」归一。

        「正在压缩上下文」「正在停止」本身就是完整说法，`set_phase` 会再补一个
        省略号，读起来成两截。只有这一段还在跑的时候才写。
        """
        if not self.running or self.phase_label.retry is not None:
            return
        if self._live_hint_active and self._waiting_for_response and text in self._THINKING_STAGES:
            return
        if self._response_kind == 'text' and not self._waiting_for_response:
            return
        if self._is_live_timeline() and text in self._THINKING_STAGES:
            self._show_waiting_status()
            return
        if text == self.phase_label.text() and self.phase_label.isVisible():
            return
        self.phase_label.start(text)
        self.changed.emit()

    def tool_event(self, event):
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            owner.stream.tool(event)
        else:
            self._render_tool_event(event)

    def _has_active_tools(self):
        return any(
            record.state in {'pending', 'requested', 'start', 'waiting'}
            for record in self._records.values()
        )

    def _observe_tool_progress(self, event):
        progress = self.presentation if self.running else None
        if progress is not None:
            progress.observe({
                "tool_id": event.tool_id, "name": event.name, "arguments": event.arguments,
                "phase": event.phase.value, "execution_status": event.execution_status,
                "approval_status": event.approval_status,
                "result": None if event.result is None else {
                    "is_error": event.result.is_error, "code": event.result.code, "content": event.result.content,
                },
            })

    def _render_tool_event(self, event):
        self._observe_tool_progress(event)
        if event.phase == ToolPhase.START:
            for previous in self._records.values():
                if previous.tool_id != event.tool_id and previous.toggle.isChecked() and previous.state in {"end", "failed", "notice", "uncertain"} and not previous.user_toggled:
                    previous.toggle.setChecked(False)
        record = self._records.get(event.tool_id)
        if record is None:
            self.complete_active_thought()
            # Keep process_content as initial parent so tools.addWidget() does not
            # reparent the widget and clear Qt's WA_WState_ExplicitShowHide flag.
            record = ToolRecord(event, self.process_content)
            self._records[event.tool_id] = record
            if not self.timeline:
                self.tools.addWidget(record)
            record.changed.connect(self.changed)
        else:
            record.update_event(event)
            if (event.phase == ToolPhase.REQUESTED and record.state in {'pending', 'requested'}
                    and not event.approval_status):
                if not record.isHidden():
                    self.changed.emit()
                return
        if self.timeline:
            self.timeline.update(record)
        if record.state == 'waiting':
            self._waiting_tools.add(record.tool_id)
        else:
            self._waiting_tools.discard(record.tool_id)
        if record.failed:
            self._has_error_records = True
        if self.running:
            if event.phase != ToolPhase.END or not self._waiting_for_response:
                self._request_started = None
            self._set_live_thinking(False)
            self._last_stream_activity_mono = time.monotonic()
            if self.phase_label.retry is None:
                if self._waiting_tools:
                    self._waiting_for_response = False
                    self._streaming_response = False
                    self._response_kind = 'tool'
                    self._tool_progress_active = False
                    self._live_hint_active = False
                    self.phase_label.start('等待你的授权')
                elif event.phase == ToolPhase.END:
                    # Tool completion may flush from the stream buffer after
                    # begin_waiting(next_iter) already flipped the footer to
                    # waiting; never regress a waiting/retry phase back to
                    # "正在执行工具…", and leave tool phase once all tools finish.
                    if (
                        not self._waiting_for_response
                        and not self._streaming_response
                        and not self._has_active_tools()
                        and not self._has_queued_tools()
                    ):
                        self._waiting_for_response = True
                        self._response_kind = None
                        self._tool_progress_active = False
                        self._live_hint_active = False
                        self.set_phase('等待模型响应')
                else:
                    self._waiting_for_response = False
                    self._streaming_response = False
                    self._response_kind = 'tool'
                    self._tool_progress_active = False
                    self._live_hint_active = False
                    if self.timeline:
                        self.phase_label.show_status('')
                    elif self.phase_label.text() != "正在执行工具…" or self.phase_label.isHidden():
                        self.phase_label.start("正在执行工具…")
        owner = getattr(self, '_stream_owner', None)
        if owner is not None and owner.suppress_footer:
            self.phase_label.setVisible(False)
        if event.phase == ToolPhase.END and event.result is not None:
            self._sync_turn_resolutions()
        self._observe_image_views(event, record)
        if not self.timeline:
            self._sync_read_groups()
            if self.running:
                self._sync_activities_expansion(True)
                self.show()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    @staticmethod
    def _read_group_path_key(record) -> str:
        if getattr(record, 'name', None) != 'read':
            return ''
        if record.failed or record.state not in {'requested', 'start', 'end'}:
            return ''
        if record._quiet_activity or record._aggregated or record._recovered_failure:
            return ''
        raw_path = str(record.arguments.get('path') or record.arguments.get('file_path') or '').strip()
        if not raw_path:
            return ''
        return raw_path.replace('\\', '/')

    @staticmethod
    def _is_explorable_record(record) -> bool:
        if getattr(record, 'name', None) not in _EXPLORE_TOOLS:
            return False
        if record.failed or record.state not in {'requested', 'start', 'end'}:
            return False
        if record._quiet_activity or record._aggregated or record._recovered_failure:
            return False
        return True

    def _place_group(self, group, records):
        head = records[0]
        head_index = self.tools.indexOf(head)
        current_index = self.tools.indexOf(group)
        # -1 means "not in layout". In particular it is NOT the predecessor
        # of the first item. Never hide the children of an unmounted group.
        if current_index < 0 or current_index + 1 != head_index:
            if current_index >= 0:
                self.tools.removeWidget(group)
            self.tools.insertWidget(self.tools.indexOf(head), group)
        group.set_records(records)
        if any(r.user_toggled and r.toggle.isChecked() for r in records) and not group.is_expanded():
            with QSignalBlocker(group.toggle):
                group.toggle.setChecked(True)
            group.toggle.opened = True
            group._render_title()
        group.show()

    def _sync_read_groups(self):
        """将同一文件的连续 2 次及以上成功/进行中读取收成一行，并将 3 次及以上连续只读探索收成「已探索」组。"""
        if self.timeline:
            for batch in self.timeline.batches:
                batch.refresh()
            return
        runs = []
        current = []
        current_key = ''
        for idx in range(self.tools.count()):
            widget = self.tools.itemAt(idx).widget()
            if widget is None or isinstance(widget, (ReadGroupRow, ExploreGroupRow)):
                continue
            if isinstance(widget, ToolRecord):
                if widget._quiet_activity or widget._recovered_failure or (widget._aggregated and not widget.revealed):
                    continue
                key = self._read_group_path_key(widget)
                if key and key == current_key:
                    current.append(widget)
                    continue
                if len(current) >= 2:
                    runs.append(current)
                current = [widget] if key else []
                current_key = key
            else:
                if len(current) >= 2:
                    runs.append(current)
                current = []
                current_key = ''
        if len(current) >= 2:
            runs.append(current)

        active_groups = {}
        read_grouped_ids = set()
        for run in runs:
            head = run[0]
            group_id = head.tool_id
            group = self._read_groups.pop(group_id, None)
            if group is None:
                group = ReadGroupRow(self.process_content)
                group.changed.connect(self.changed)
            self._place_group(group, run)
            active_groups[group_id] = group
            expanded = group.is_expanded()
            for rec in run:
                read_grouped_ids.add(rec.tool_id)
                rec.set_grouped(True, revealed=expanded)

        for obsolete in self._read_groups.values():
            self.tools.removeWidget(obsolete)
            obsolete.hide()
            obsolete.deleteLater()
        self._read_groups = active_groups

        # 第二层：Codex 风格「已探索」折叠组（连续 3 次及以上未进入同文件读取组的只读探索）。
        explore_runs = []
        explore_current = []
        for idx in range(self.tools.count()):
            widget = self.tools.itemAt(idx).widget()
            if widget is None or isinstance(widget, ExploreGroupRow):
                continue
            if isinstance(widget, ReadGroupRow):
                if len(explore_current) >= 3:
                    explore_runs.append(explore_current)
                explore_current = []
                continue
            if isinstance(widget, ToolRecord):
                if widget.tool_id in read_grouped_ids:
                    continue
                if widget._quiet_activity or widget._recovered_failure or (widget._aggregated and not widget.revealed):
                    continue
                if self._is_explorable_record(widget):
                    explore_current.append(widget)
                    continue
                if len(explore_current) >= 3:
                    explore_runs.append(explore_current)
                explore_current = []
            else:
                if len(explore_current) >= 3:
                    explore_runs.append(explore_current)
                explore_current = []
        if len(explore_current) >= 3:
            explore_runs.append(explore_current)

        active_explore = {}
        explore_grouped_ids = set()
        for run in explore_runs:
            head = run[0]
            group_id = head.tool_id
            group = self._explore_groups.pop(group_id, None)
            if group is None:
                group = ExploreGroupRow(self.process_content)
                group.changed.connect(self.changed)
            self._place_group(group, run)
            active_explore[group_id] = group
            expanded = group.is_expanded()
            for rec in run:
                explore_grouped_ids.add(rec.tool_id)
                rec.set_grouped(True, revealed=expanded)

        for obsolete in self._explore_groups.values():
            self.tools.removeWidget(obsolete)
            obsolete.hide()
            obsolete.deleteLater()
        self._explore_groups = active_explore

        grouped_ids = read_grouped_ids | explore_grouped_ids
        for record in self._records.values():
            if record.tool_id not in grouped_ids:
                record.set_grouped(False)
        self._sync_thought_axis()
        if hasattr(self, 'process_content'):
            self.process_content.update()

    def _sync_bottom_margin(self):
        layout = self.layout()
        if layout is None:
            return
        # Keep the outer bottom margin stable at 4px so live streaming toggles
        # never shift downstream rows mid-stream. Put any extra gap between a
        # trailing visible batch row and the final answer body on `self.tools`
        # so batch->answer matches batch->sealed-run (2px + _run_top_pad_px()).
        # When directly followed by a seamless continuation segment (no user
        # row in between), collapse trailing padding so rows stay flush.
        seamless = bool(getattr(self, '_seamless_tail', False))
        bottom = 0 if seamless else 4
        margins = layout.contentsMargins()
        if margins.bottom() != bottom:
            layout.setContentsMargins(margins.left(), margins.top(), margins.right(), bottom)
        tools = getattr(self, 'tools', None)
        if tools is None:
            return
        tools_bottom = 0
        if not seamless and not self.process_content.isHidden():
            for idx in range(tools.count() - 1, -1, -1):
                item = tools.itemAt(idx)
                widget = item.widget() if item is not None else None
                if widget is None or widget.isHidden():
                    continue
                tools_bottom = self._timeline_vertical_pads()[3]
                break
        t_margins = tools.contentsMargins()
        if t_margins.bottom() != tools_bottom:
            tools.setContentsMargins(t_margins.left(), t_margins.top(), t_margins.right(), tools_bottom)

    def _sync_thought_axis(self):
        if self.timeline or not self._thought_rows:
            return
        visible_nodes = 0
        for idx in range(self.tools.count()):
            item = self.tools.itemAt(idx)
            widget = item.widget() if item is not None else None
            if widget is None or widget.isHidden():
                continue
            if isinstance(widget, (ToolRecord, ReadGroupRow, ExploreGroupRow, ActivityThought)):
                visible_nodes += 1
        standalone = visible_nodes == 1 and len(self._runs) == 0
        for thought in self._thought_rows.values():
            thought.set_standalone(standalone)

    def _observe_image_views(self, event, record):
        """图片查看类工具完成 → 并入「已查看 N 张图像」折叠条。

        采集时机对齐 WorkBuddy：END 事件（工具结果）一到达就进折叠条，
        流式中即时可见，不等回合结束。折叠条插在首个看图工具行的正后方，
        后续看图调用只往同一条里累加来源。
        """
        from codepulse.desktop.chat.desktop_image_strip import view_tool_sources
        if event.tool_id in self._image_strip_tools:
            return
        sources = view_tool_sources(event)
        if not sources:
            return
        self._image_strip_tools.add(event.tool_id)
        if self.timeline:
            self.timeline.add_images(record, sources)
            return
        strip = self._image_strip
        if strip is None:
            from codepulse.desktop.chat.desktop_image_strip import ImagePreviewStrip
            strip = ImagePreviewStrip(self)
            self._image_strip = strip
            strip.changed.connect(self.changed)
            index = self.tools.indexOf(record)
            self.tools.insertWidget(index + 1 if index >= 0 else self.tools.count(), strip)
        for source in sources:
            strip.add_source(source)
        self.changed.emit()

    def waiting(self, name):
        self._waiting_for_response = False
        self._streaming_response = False
        for record in reversed(list(self._records.values())):
            # 授权等待可能发生在 START 之前（工具事件只到 requested）或之后，
            # 两个状态都要落到 waiting，否则整行停在「准备…」而阶段行已经在等授权。
            if record.name == name and record.state in {"requested", "start"}:
                record.state = "waiting"
                self._waiting_tools.add(record.tool_id)
                record._render_title()
                if self.timeline:
                    self.timeline.update(record)
                break
        self._response_kind = "tool"
        # 授权等待有两个入口：工具事件带 approval_status 时走 _render_tool_event，
        # PermissionNeeded 走这里。两处必须是同一句话，否则用户在同一秒里看到
        # 「等待你的授权」和「等待工具授权」两种说法。也不走 set_phase：它在
        # 「上一条是文本回复」时会提前返回，把授权等待整段吞掉。
        self.phase_label.start("等待你的授权")
        self.changed.emit()

    def _completed_edited_files(self):
        """已成功落盘的编辑文件摘要 [(path, added, removed)]，按文件去重汇总。"""
        totals = {}
        order = []
        if self._deferred_stream is not None:
            for event in self._deferred_stream.native_tools.values():
                if (event.name not in EDIT_TOOLS or event.phase != ToolPhase.END
                        or event.result is None or event.result.is_error):
                    continue
                path = event.arguments.get("path") or event.arguments.get("file_path")
                if not path:
                    continue
                key = str(path)
                added, removed = edit_stats(event.name, event.arguments)
                if key not in totals:
                    totals[key] = [0, 0]
                    order.append(key)
                totals[key][0] += added
                totals[key][1] += removed
            return [(key, totals[key][0], totals[key][1]) for key in order]
        for record in self._records.values():
            if record.name in EDIT_TOOLS and record.state == "end" and not record.failed:
                path = record.arguments.get("path") or record.arguments.get("file_path")
                if not path:
                    continue
                key = str(path)
                if key not in totals:
                    totals[key] = [0, 0]
                    order.append(key)
                totals[key][0] += record.added
                totals[key][1] += record.removed
        return [(key, totals[key][0], totals[key][1]) for key in order]

    def _should_keep_open_on_finish(self, *, error="", stopped=False):
        """失败或中途停止且没有最终正文时，或默认展开过程详情时保持轨迹可见。"""
        if not self.has_own_details():
            return False
        if getattr(self.window(), "expand_activity_details", False):
            return True
        if not (error or stopped):
            return False
        owner = getattr(self, '_stream_owner', None)
        if owner is not None and owner._has_answer_body():
            return False
        return True

    def finish(self, error="", stopped=False, elapsed_seconds=None, *, needs_input=False, blocked=False,
               task_outcome=""):
        was_finished = self._finished
        self._set_live_thinking(False)
        self._finished = True
        self._paused_for_input = bool(needs_input and not error and not stopped)
        self._outcome = (
            "请求失败" if error
            else "已停止" if stopped
            else "已完成"
        )
        owner = getattr(self, '_stream_owner', None)
        if owner is not None:
            if not owner.stream.adapter.stopped:
                owner.stream.finish(
                    'error' if error else 'cancel' if stopped else 'end',
                    {'code': 'request_error', 'message': str(error)} if error else None,
                    defer_tools=not (error or stopped or needs_input or was_finished),
                )
            if (
                not was_finished
                and not self._paused_for_input
                and not owner.stream.replaying_history
                and not owner.stream.defer_history_details
                and not owner.stream._hydrating
            ):
                owner.stream.flush()
        self.running = False
        self._waiting_for_response = self._streaming_response = False
        if not was_finished and elapsed_seconds is not None:
            self.elapsed = max(0, elapsed_seconds)
        self.tick()
        self.phase_label.show_status("请求失败" if error else "已停止" if stopped else "")
        for record in self._records.values():
            if record.state in {"requested", "start", "waiting"}:
                record.state = "stopped" if stopped else "failed"
                record.failed = not stopped
                if record.failed:
                    self._has_error_records = True
                terminal_msg = "已停止，未收到执行结果" if stopped else "本轮结束，未收到执行结果"
                record._card_dirty = True
                record._card_output = terminal_msg
                record._replace_content_text("等待执行结果…", terminal_msg)
                record._render_title()
                record._sync_card()
        if self.timeline and not self.timeline.archived:
            if not self.timeline.batches and self.timeline.intro:
                self.timeline.intro.hide()
        if (not was_finished or self._retry_resolved) and not self._paused_for_input:
            self._retry_resolved = False
            keep_open = self._should_keep_open_on_finish(error=error, stopped=stopped)
            self._history_expanded = keep_open
            if keep_open and self._deferred_stream is not None:
                limit = self.HISTORY_EXPAND_BATCH if self._deferred_stream.deferred_tool_ids else None
                self.ensure_history_details(batch_limit=limit)
            self._sync_activities_expansion(keep_open)
        if not self.timeline or self.timeline.archived:
            self.setVisible((self.has_own_details() and self._history_expanded) or self._sync_collapsed_opening())
        self._refresh_summary()
        for thought in self._thought_rows.values():
            thought.set_completed()
            if not getattr(thought, '_suppress_initial', False) and (
                    not self.timeline or not getattr(thought, 'in_batch', False)):
                thought.show()
        if self.timeline:
            for batch in self.timeline.batches:
                batch.refresh()
        for record in self._records.values():
            if not record.user_toggled:
                record.toggle.setChecked(False)
        self._sync_read_groups()
        if self._image_strip is not None:
            # 对应 WorkBuddy 的 isFinished 翻转：回合结束自动收起缩略图，
            # 只留「已查看 N 张图像」标题行；用户手动展开过则尊重用户。
            self._image_strip.set_streaming(False)
        if (error or stopped) and owner is not None:
            if owner.summary_card is None:
                edited = self._completed_edited_files()
                if edited:
                    owner.add_change_summary(edited)
            owner._sync_failure_progress()
        transcript = getattr(owner, 'artifact_transcript', None) if owner is not None else None
        if transcript is not None and not transcript._restore_depth and hasattr(transcript, '_sync_row_gaps'):
            transcript._sync_row_gaps()
        self.changed.emit()

    def resume_from_input(self, started=None):
        """用户回答追问后恢复同一轮：顶部总耗时继续计时，不拆成两段。"""
        self._paused_for_input = False
        self._finished = False
        self._retry_resolved = False
        if self.timeline and not self._history_choice:
            self._history_expanded = True
        self.running = True
        self._outcome = "已完成"
        if self.phase_label.text() in {"请求失败", "已停止"}:
            self.phase_label.show_status("")
        self.started = started if started is not None else time.monotonic() - self.elapsed
        self.tick()
        self._refresh_summary(not self.process_content.isHidden())
        self.changed.emit()

    def seal(self, note=''):
        """本段被后续补充切断：收口这一段，后续内容落到下一条消息里。

        与 `finish()` 的分工是语义：`finish` 是"这一轮结束"——写 outcome、把悬空
        的工具记录判成失败、亮出通知条；`seal` 只是"这个 panel 不再接收本轮事件"。
        切段之后同一轮还在跑，用 `finish` 会把还在等结果的行写成「本轮结束，未
        收到执行结果」，那是假失败。

        不封这一段，`running` 会一直为真：`_apply_footer` 判这条消息"生成中"，
        页脚的时间/复制入口永不出现，phase 行带着切断前的最后一句（常见是
        「正在执行工具…」）停在消息末尾，`PhaseBar` 的 33ms 定时器也一直转——
        2026-11-18 用户截图里那两处状态就是这么来的。
        """
        if self._finished:
            return
        self._set_live_thinking(False)
        self.tick()                  # 定格「已处理 X」：必须在 running 翻假之前
        self._finished = True
        self._outcome = "已完成"
        self.running = False
        self._waiting_for_response = self._streaming_response = False
        self._tool_progress_active = False
        self._live_hint_active = False
        self.tick()
        self.phase_label.show_status(note)   # 空串即隐藏，shimmer 定时器同时停
        for record in self._records.values():
            record.freeze()
        for group in self._read_groups.values():
            group.freeze()
        for group in self._explore_groups.values():
            group.freeze()
        for thought in self._thought_rows.values():
            thought.set_completed()
            if not getattr(thought, '_suppress_initial', False) and (
                    not self.timeline or not getattr(thought, 'in_batch', False)):
                thought.show()
        if self._image_strip is not None:
            self._image_strip.set_streaming(False)
        self._history_expanded = False
        self._sync_activities_expansion(False)
        if self.timeline:
            for batch in self.timeline.batches:
                batch.refresh()
        self._refresh_summary()
        owner = getattr(self, '_stream_owner', None)
        transcript = getattr(owner, 'artifact_transcript', None) if owner is not None else None
        if transcript is not None and not transcript._restore_depth and hasattr(transcript, '_sync_row_gaps'):
            transcript._sync_row_gaps()
        self.changed.emit()

    def release_live_tools(self):
        """摘出还在跑的工具行（控件本体），交给下一段继续接收结果。

        不判结局、不 `freeze()`：工具可能真的还在跑。搬的是同一批控件，结果
        到达时新的一段按 `tool_id` 找到这行往上写，旧段不会多画一条空行。
        """
        live = [record for record in self._records.values() if record.state == 'start']
        for record in live:
            self._records.pop(record.tool_id, None)
            try:
                record.changed.disconnect(self.changed)
            except (RuntimeError, TypeError):
                pass
            if self.timeline:
                self.timeline.remove(record)
            self.tools.removeWidget(record)
            record.hide()
        if live:
            self._sync_read_groups()
            self._refresh_summary()
            self.changed.emit()
        return live

    def adopt_live_tools(self, records):
        """接住上一段摘下来的工具行：接着转，阶段行回到「执行工具」。"""
        pending = [record for record in records or ()
                   if record.tool_id not in self._records]
        if not pending:
            return
        for record in pending:
            record.changed.connect(self.changed)
            self._records[record.tool_id] = record
            if self.timeline:
                self.timeline.update(record)
            else:
                self.tools.addWidget(record)
                record.show()
        self._sync_read_groups()
        self.running = True
        self._finished = False
        self._waiting_for_response = False
        self._streaming_response = False
        self._response_kind = 'tool'
        self.phase_label.start('正在执行工具…')
        self.process_content.show()
        self.show()
        self._refresh_summary(True)
        self.changed.emit()

    def edited_files(self):
        """[(path, added, removed)] for this turn's edits, in call order."""
        found = []
        for record in self.records.values():
            if record.name in EDIT_TOOLS and record.state in {"end", "failed"}:
                path = record.arguments.get("path") or record.arguments.get("file_path")
                if path:
                    found.append((str(path), record.added, record.removed))
        return found

    def toPlainText(self):
        self.ensure_history_details()
        compactions = [label.text() for _, label in self.timeline.compactions] if self.timeline else []
        return "\n".join([
            self.elapsed_label.text() if self.started is not None else "",
            self._reasoning, self.sealed_text(), self.phase_label.text(), *compactions, *self.notices.values(),
            *(record.name + "\n" + record.plain_text() for record in self.records.values()),
        ])


