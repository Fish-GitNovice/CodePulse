"""Native chat rows with inline elapsed time and observable tool activity."""
from __future__ import annotations

import math
import re
import time
import weakref
from contextlib import contextmanager
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QTextBlockFormat, QTextCharFormat,
    QTextCursor, QTextFormat, QTextOption,
)
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QTextBrowser, QVBoxLayout, QWidget,
)

from codepulse.agent_events import ToolPhase
# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from codepulse.desktop.workspace.desktop_tables import reflow_tables
from codepulse.desktop.theme.desktop_scrollbars import (
    ReasoningScrollBar as ReasoningScrollBar,
    RevealScrollBar as RevealScrollBar,
    reveal_scrollbar_style as reveal_scrollbar_style,
)
from codepulse.desktop.chat.desktop_stream import (
    ReasoningMarkdown as ReasoningMarkdown,
    StreamRenderer,
    regular_process_text,
)
from codepulse.desktop.chat.desktop_stream_widgets import (
    PhaseBar as PhaseBar,
    TurnFailureCard,
)
from codepulse.stream_markdown import plain_response_labels
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, UI_SIZE
from codepulse.glass.editors import (
    ChatLineEdit as ChatLineEdit,
    ChatPlainTextEdit as ChatPlainTextEdit,
    TextContextPopup as TextContextPopup,
    editors_with_selection as editors_with_selection,
    open_text_context_popup as open_text_context_popup,
    set_clipboard_text,
    show_text_context_popup as show_text_context_popup,
)
from codepulse.desktop.chat.desktop_chat_code import (
    CODE_COLORS as CODE_COLORS,
    CODE_KEYWORDS as CODE_KEYWORDS,
    CODE_TOKEN_RE as CODE_TOKEN_RE,
    CodeCardMixin, chat_font, original_prose_text,
)
from codepulse.desktop.chat.desktop_chat_navigator import (
    NAV_CARD_WIDTH as NAV_CARD_WIDTH,
    NAV_RAIL_EDGE_GAP as NAV_RAIL_EDGE_GAP,
    NAV_SUMMARY_MAX_LINES as NAV_SUMMARY_MAX_LINES,
    MessageNavigator as MessageNavigator,
    _navigation_text as _navigation_text,
    _timestamp_moment,
)


from codepulse.desktop.chat.desktop_chat_widgets import (
    _ACTION_ICON_CACHE as _ACTION_ICON_CACHE,
    _CACHED_BROWSER_REFS as _CACHED_BROWSER_REFS,
    _EDIT_PENCIL_SVG as _EDIT_PENCIL_SVG,
    _MAX_CACHED_BROWSERS as _MAX_CACHED_BROWSERS,
    MESSAGE_APPEARANCE_FIELDS as MESSAGE_APPEARANCE_FIELDS,
    USER_BUBBLE_MARGINS as USER_BUBBLE_MARGINS,
    ChatTextBrowser,
    ImageThumbnail,
    MessageAction,
    MessageSurface as MessageSurface,
    TurnSummaryCard,
    UserBubble,
    _paint_inline_pill_slice as _paint_inline_pill_slice,
    _pill_fill_path as _pill_fill_path,
    _pill_stroke_path as _pill_stroke_path,
    _render_action_icon_pixmap as _render_action_icon_pixmap,
    duration as duration,
    message_appearance_signature,
    message_clock,
    open_workspace_link as open_workspace_link,
    short_duration as short_duration,
    summary_button as summary_button,
)


def natural_text_width(browser):
    """Measure formatted content without reflowing the visible document."""
    document = browser.document()
    key = (document.revision(), document.defaultFont().toString(), document.documentMargin())
    cached = getattr(browser, "_natural_width_cache", None)
    if cached is None or cached[0] != key:
        measured = document.clone()
        measured.setTextWidth(-1)
        width = math.ceil(measured.idealWidth())
        browser._natural_width_cache = (key, width)
    return browser._natural_width_cache[1]



from codepulse.desktop.chat.desktop_activity import (
    MAX_SOURCE_ROWS as MAX_SOURCE_ROWS,
    ActivityDisclosure as ActivityDisclosure,
    ActivityPanel as ActivityPanel,
    ActivityThought as ActivityThought,
    ContentHitButton as ContentHitButton,
    ProcessHeader as ProcessHeader,
    ProcessSummary as ProcessSummary,
    ResultLink as ResultLink,
    RowTitle as RowTitle,
    SourceMark as SourceMark,
    ToolGlyph as ToolGlyph,
    ToolRecord as ToolRecord,
    ToolResultCard as ToolResultCard,
    _INTERRUPTED_CODES as _INTERRUPTED_CODES,
    _PENDING_STATUSES as _PENDING_STATUSES,
    _PULSING_TOOL_GLYPHS as _PULSING_TOOL_GLYPHS,
    _ROW_OPTICAL_CACHE as _ROW_OPTICAL_CACHE,
    _TOOL_PULSE_TIMER as _TOOL_PULSE_TIMER,
    _failure_entry as _failure_entry,
    _row_optical_center_y as _row_optical_center_y,
    _row_optical_metrics as _row_optical_metrics,
    _sync_tool_pulse_timer as _sync_tool_pulse_timer,
    _tick_pulsing_tool_glyphs as _tick_pulsing_tool_glyphs,
    aggregated_phrase as aggregated_phrase,
    aggregates_failure as aggregates_failure,
    card_label as card_label,
    pending_phrase as pending_phrase,
    search_card as search_card,
    source_mark as source_mark,
    tool_display as tool_display,
    weather_card as weather_card,
)



class _ClarificationTextView(ChatTextBrowser):
    """Zero-margin selectable view for ask_user prompts and quoted reply context."""

    def __init__(self, parent=None, *, backdrop: str = "canvas", suppress_context_menu: bool = False):
        super().__init__(parent)
        self._plain_text = ""
        self._rendered_text = None
        self._bottom_pad = 0
        self.marker_backdrop = backdrop
        self.suppress_context_menu = suppress_context_menu
        self.setProperty("codepulseAbsoluteTypography", True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setOpenExternalLinks(False)
        self.setOpenLinks(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        self.setMinimumWidth(0)
        self.setMinimumHeight(0)
        self.setMaximumHeight(16777215)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.viewport().setAutoFillBackground(False)
        self.document().setDocumentMargin(0)

    def text(self) -> str:
        return self._plain_text

    def set_content(
        self,
        text: str,
        *,
        font: QFont,
        color: str,
        line_height: int,
        bottom_pad: int = 0,
    ) -> None:
        self._plain_text = text or ""
        self._bottom_pad = bottom_pad
        self.setFont(font)
        sheet = (
            f"font-family:{typography.font_css(font.families())};"
            f" font-weight:{typography.css_font_weight(font.weight())};"
            f" font-size:{font.pixelSize()}px; color:{color};"
            " background:transparent; border:none; padding:0px;"
        )
        if self.styleSheet() != sheet:
            self.setStyleSheet(sheet)
        doc = self.document()
        block_fmt = QTextBlockFormat()
        block_fmt.setAlignment(Qt.AlignmentFlag.AlignLeft)
        block_fmt.setLineHeight(line_height, QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        body_fmt = QTextCharFormat()
        body_fmt.setFont(font)
        body_fmt.setForeground(typography.text_brush(QColor(color)))
        if self._rendered_text == self._plain_text and not doc.isEmpty():
            cursor = QTextCursor(doc)
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.mergeCharFormat(body_fmt)
            cursor.mergeBlockFormat(block_fmt)
        else:
            self.clear()
            if self._plain_text:
                cursor = self.textCursor()
                cursor.setBlockFormat(block_fmt)
                cursor.insertText(self._plain_text, body_fmt)
            self._rendered_text = self._plain_text
        doc.setDocumentMargin(0)
        if self._plain_text and doc.firstBlock().isValid() and doc.firstBlock().layout().lineCount() == 0:
            tw = doc.textWidth()
            doc.setTextWidth(-1)
            if tw > 0:
                doc.setTextWidth(tw)
        self._paint_cache = None
        self.fit_height()
        self.viewport().update()

    def set_wrap_width(self, width: int) -> None:
        target = max(1, int(width))
        if self.lineWrapMode() != QTextBrowser.LineWrapMode.FixedPixelWidth:
            self.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        if self.lineWrapColumnOrWidth() != target:
            self.setLineWrapColumnOrWidth(target)
        self.fit_height()

    def fit_height(self) -> None:
        height = max(18, math.ceil(self.document().size().height()) + self._bottom_pad)
        if height != self.height():
            self.setFixedHeight(height)


class ChatMessage(CodeCardMixin, QWidget):
    changed = Signal()
    editRequested = Signal(object)
    recallRequested = Signal(object)
    undoRequested = Signal()
    diffRequested = Signal(object)
    retryRequested = Signal(object)

    # 流式动效开关（设置里的「流式显示动效」）：默认开，窗口 `_restore_preferences`
    # 之后由 `apply_appearance` 覆盖。放在类属性上，构造完还没落外观的行也安全。
    stream_animation = True

    def __init__(self, role, heading, parent=None, *, created_at=None, history_index=None, historical=False,
                 literal=False, appearance=None, suppress_footer=False, clarification_reply=False,
                 with_recall=True, browser_factory=None, defer_body=False):
        super().__init__(parent)
        self.role = role
        self._typography_scale = typography.ui_scale()
        # 行级 QSS 必须赶在子控件之前落下。`apply_appearance` 里的那一笔写在构造
        # 之后，等于让 9 个已经各自带样式表的子控件再整树重解析一次——实测
        # 3.9 ms/条，而在空行上写同一份 STYLE 只要 0.15 ms。差别不是样式表多大，
        # 而是「已经有自己 QSS 的子控件要重新 polish」。
        # 指纹记下来，随后的 `apply_appearance` 就不会再写第二遍（换主题时指纹
        # 变化，仍会照常重写）。
        if appearance is not None:
            from codepulse.glass.surface import STYLE
            theme.style_widget(self, STYLE)
            self._row_style_signature = message_appearance_signature(appearance)
        self._init_message_state(
            created_at=created_at,
            heading=heading,
            history_index=history_index,
            historical=historical,
            literal=literal,
            suppress_footer=suppress_footer,
            clarification_reply=clarification_reply,
            defer_body=defer_body,
        )
        if appearance is not None and not defer_body:
            # A new row has no document, tools or attachments to restyle.
            # Construct those widgets at the requested size the first time.
            self.font_size = appearance.chat_font_size
            self.font_family = appearance.chat_font_family
            self._show_elapsed = appearance.show_elapsed
            self.stream_animation = getattr(appearance, 'stream_animation', True)
            self._appearance_signature = self._row_style_signature
        self._build_message_shell(role=role, browser_factory=browser_factory, defer_body=defer_body, with_recall=with_recall)

    def _init_message_state(
        self,
        *,
        created_at,
        heading,
        history_index,
        historical: bool,
        literal: bool,
        suppress_footer: bool,
        clarification_reply: bool,
        defer_body: bool,
    ) -> None:
        """初始化消息行状态字段、时间戳与渲染/折叠缓存槽位。"""
        self._historical = historical
        self._generating = False
        # 执行中插话与外层「发起新一轮」的用户消息是同一种消息：同样的右对齐
        # 气泡、同样的页脚。它只是先落进对话、稍后才被模型读到。
        self.pending_message = None
        # Command output and notices must keep literal columns, so they skip
        # Markdown rendering even though they share this row type.
        self.literal = literal
        self.history_index = history_index
        # Streaming Markdown run: raw text plus the document range it occupies.
        self._md_text = ""
        self._sealed_md_sources = []
        self._md_start = None
        self._md_end = None
        self._markdown_stream = None
        self._plain_labels = None
        # 项目内相对路径的落点：token -> (href, 问过磁盘的时刻)。见
        # `CodeCardMixin._relative_link`。
        self._link_cache = {}
        # 代码块范围扫描的续扫点与结果，按文档（正文 / 每帧的 scratch 文档）分槽。
        self._code_ranges_scan = {}
        self._code_ranges_cache = {}
        # 生成中根框架已经留出底部内边距（避免每穿过一次围栏边界就重排全文）。
        self._code_bottom_inset = False
        # 行内代码芯片的扫描进度（冻结前缀 + 活尾）。
        self._inline_scan = None
        self._inline_code_prefix_scan = None
        self._framed_prefix_cache = None
        self._sealed_fence_cache = None
        self._live_fence_memo = None
        self._live_fence_scan = None
        # 代码卡片几何（按排版键失效）。
        self._card_cache = None
        self._md_pending = False
        self._full_body_text = None
        self._pending_seal_text = None
        self.body_expand_button = None
        if created_at is not None:
            self.created_at = created_at if _timestamp_moment(created_at) is not None else None
            self.clock = message_clock(created_at, heading, historical=historical)
        else:
            clock_match = re.search(r"\b(?:[01]\d|2[0-3]):[0-5]\d\b", heading or "")
            if clock_match:
                self.created_at = None
                self.clock = clock_match.group()
            elif historical:
                self.created_at = None
                self.clock = "--:--"
            else:
                self.created_at = time.time()
                self.clock = message_clock(self.created_at, heading, historical=False)
        self.activity = None
        self.turn_head = None
        self.turn_segments = []
        self._row_top_gap = 0
        self.suppress_footer = bool(suppress_footer)
        self.clarification_reply = bool(clarification_reply)
        self.clarification_prompt = None
        self._clarification_prompt_text = ""
        self.clarification_quote = None
        self._clarification_quote_text = ""
        self.summary_card = None
        self.artifacts = None
        # 本轮还在跑时收到的交付物先记账（路径, 标注），收尾再建卡：卡片是这条
        # 回复的落点，运行中就摆出来会让人以为任务已经结束。
        self._deferred_artifacts = []
        self._deferred_artifact_snapshots = {}
        self._deferred_artifact_summaries = {}
        self.artifact_root = Path.cwd()
        self._show_elapsed = True
        self._available_width = 0
        # 恢复历史时置位：`ChatTranscript.restore_batch` 结束时会对整页做一次
        # 完整宽度计算，中途每次 `changed` 都重算一遍纯属浪费（实测恢复一页
        # 48 条会白算 500 多次 `set_width`）。
        self.defer_width = False
        self.font_size = BODY_SIZE
        self.font_family = typography.FONT_FAMILY
        self.image_strip = None
        self.image_thumbnails = []
        self._image_columns = 0
        self.file_strip = None
        self.file_cards = []
        self._file_row_signature = None
        self._heading = None
        self._body = None
        self._dehydrated = bool(defer_body)
        self._dehydrated_height = 0
        self._dehydrated_plain = ""
        self._dehydrated_md_text = ""
        self._dehydrated_body_visible = False
        self._has_styled_plain = False
        self._code_buttons = []
        self._hovered_code = -1
        # 「输入中」浮标只在流式生成未闭合代码块时显示，历史行与用户行按需再建。
        self._pending_code = None
        # Rich-text edits emit synchronous size/resized and activity signals.
        # One render batch collects their width, footer, height and overlay
        # requests, then commits against the final content and reading width.
        self._defer_depth = 0
        self._width_dirty = False
        self._footer_dirty = False
        self._body_fit_dirty = False
        self._overlays_dirty = False

    def _build_message_shell(self, *, role: str, browser_factory, defer_body: bool, with_recall: bool) -> None:
        """构建消息行外框、正文容器（含用户气泡）与底部操作页脚。"""
        row = QHBoxLayout(self)
        self.row_layout = row
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.column = QWidget(self)
        self.column_layout = QVBoxLayout(self.column)
        margins = (0, 0, 0, 0) if role == "user" else (8, 10, 8, 8)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(6)
        self.column_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.user_bubble = UserBubble(self.column) if role == "user" else None
        if defer_body:
            if self.user_bubble is not None:
                bubble_layout = QVBoxLayout(self.user_bubble)
                bubble_layout.setContentsMargins(*USER_BUBBLE_MARGINS)
                self.column_layout.addWidget(self.user_bubble, 0, Qt.AlignmentFlag.AlignRight)
            self.column.hide()
        else:
            browser = (browser_factory() if callable(browser_factory)
                       else ChatTextBrowser(self.user_bubble or self.column))
            self._configure_body_browser(browser)
            if self.user_bubble is not None:
                bubble_layout = QVBoxLayout(self.user_bubble)
                bubble_layout.setContentsMargins(*USER_BUBBLE_MARGINS)
                bubble_layout.addWidget(browser)
                # 普通气泡按内容收缩；列宽可能由日期页脚撑开，气泡仍贴右边缘。
                self.column_layout.addWidget(self.user_bubble, 0, Qt.AlignmentFlag.AlignRight)
            else:
                self.column_layout.addWidget(browser)
            browser.hide()
        self._build_footer(role=role, with_recall=with_recall)
        self.column_layout.addWidget(self.footer_slot)
        row.addWidget(self.column)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._apply_layout()
        self.stream = StreamRenderer(self)

    def _build_footer(self, *, role: str, with_recall: bool) -> None:
        """构建消息行底部时间戳与复制/撤回/编辑按钮栏。"""
        self.footer_slot = QWidget(self.column)
        typography.set_ui_height(self.footer_slot, 28)
        slot = QVBoxLayout(self.footer_slot)
        slot.setContentsMargins(0, 0, 0, 0)
        self.footer = QWidget(self.footer_slot)
        footer = QHBoxLayout(self.footer)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(4)
        self.time_label = QLabel(self.clock, self.footer)
        self.time_label.setTextFormat(Qt.TextFormat.PlainText)
        self.time_label.setFont(ui.ui_font(12))
        policy = self.time_label.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.time_label.setSizePolicy(policy)
        theme.style_widget(
            self.time_label,
            "QLabel { color:@muted; font-size:12px; background:transparent; border:none; }",
        )
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "")
        if role == "user":
            footer.addStretch()
        footer.setSpacing(0 if role == "user" else 8)
        if role == "user":
            footer.addWidget(self.time_label)
            footer.addSpacing(2)
        self.copy_button = MessageAction("copy", self.footer)
        self.copy_button.clicked.connect(self._copy)
        footer.addWidget(self.copy_button)
        self.recall_button = None
        self.edit_button = None
        if role == "user":
            # 撤回/编辑都常驻页脚（时间 → 复制 → 撤回 → 编辑）：↩ 整条撤回该轮，
            # 铅笔才是改回草稿的编辑。用户消息的右键菜单已关掉，这是唯一入口。
            if with_recall:
                self.recall_button = MessageAction("recall", self.footer)
                self.recall_button.clicked.connect(lambda: self.recallRequested.emit(self))
                footer.addWidget(self.recall_button)
            self.edit_button = MessageAction("edit", self.footer)
            self.edit_button.clicked.connect(lambda: self.editRequested.emit(self))
            footer.addWidget(self.edit_button)
        # 未读取的执行中补充：模型读到之前还能整条撤回。
        self.withdraw_button = None
        if role != "user":
            footer.addWidget(self.time_label)
            footer.addStretch()
        slot.addWidget(self.footer)
        self.footer.show()

    @property
    def body(self):
        if self._body is None:
            self.ensure_hydrated()
        return self._body

    @body.setter
    def body(self, widget):
        self._body = widget

    @property
    def is_dehydrated(self) -> bool:
        return bool(self._dehydrated and self._body is None)

    def plain_text(self) -> str:
        if self._body is None:
            return self._dehydrated_plain
        return original_prose_text(self._body)

    def _has_body_text(self) -> bool:
        if self._body is None:
            return bool(self._dehydrated_md_text or self._dehydrated_plain)
        return not self._body.document().isEmpty()

    def _estimate_dehydrated_height(self, available: int) -> int:
        text = self._dehydrated_plain or self._dehydrated_md_text
        lane_w = max(
            140,
            (int(available * 0.60) - 36) if self.role == "user" else (available - 16),
        )
        chars_per_line = max(16, int(lane_w // max(7.0, self.font_size * 0.58)))
        lines = text.splitlines() if text else [""]
        wrapped_lines = sum(max(1, (len(line) + chars_per_line - 1) // chars_per_line) for line in lines)
        line_h = max(20, int(self.font_size * 1.45))
        height = wrapped_lines * line_h + 24 + 28
        if self.activity is not None:
            height += 32
        if self.file_strip is not None:
            height += max(36, len(self.file_cards) * 38)
        if self.image_strip is not None:
            height += 96
        if self._clarification_prompt_text:
            height += max(28, len(self._clarification_prompt_text.splitlines()) * line_h + 10)
        if self._clarification_quote_text:
            height += max(24, len(self._clarification_quote_text.splitlines()) * line_h + 8)
        return max(58, height)

    def _configure_body_browser(self, browser: ChatTextBrowser) -> None:
        self._body = browser
        browser._owner_message_ref = weakref.ref(self)
        browser.marker_backdrop = "user_bg" if self.role == "user" else "canvas"
        browser.suppress_context_menu = self.role == "user"
        browser.setFrameShape(QFrame.Shape.NoFrame)
        browser.setOpenExternalLinks(False)
        browser.setOpenLinks(False)
        browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        browser.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        browser.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        browser.setMinimumWidth(0)
        browser.setMaximumHeight(16777215)
        browser.setMinimumHeight(0)
        browser.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        browser.viewport().setAutoFillBackground(False)
        browser.document().setDocumentMargin(0)
        browser.document().setIndentWidth(typography.list_indent_width(self.font_size))
        browser.setFont(self._body_font())
        browser.setProperty("codepulseAbsoluteTypography", True)
        self._sync_body_stylesheet()
        cursor = browser.textCursor()
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(
            typography.chat_line_height(self.font_size),
            QTextBlockFormat.LineHeightTypes.MinimumHeight.value,
        )
        cursor.setBlockFormat(block)
        browser.setTextCursor(cursor)
        browser.document().documentLayout().documentSizeChanged.connect(self._fit_body)
        browser.document().documentLayout().documentSizeChanged.connect(self._refresh_code_overlays)
        browser.resized.connect(self._refresh_code_overlays)
        browser.viewport().setMouseTracking(True)
        browser.viewport().installEventFilter(self)

    def can_dehydrate(self) -> bool:
        if self._body is None or self._generating:
            return False
        if self._available_width <= 0 or self.height() <= 0:
            return False
        if (self.pending_message is not None or self.turn_head is not None or self.turn_segments
                or self.body_expand_button is not None or self._sealed_md_sources
                or self.clarification_prompt is not None or self.clarification_quote is not None
                or self._clarification_prompt_text or self._clarification_quote_text):
            return False
        if self.activity is not None and self.activity.running:
            return False
        if self._body.textCursor().hasSelection():
            return False
        if self.activity is not None:
            for run in self.activity._runs:
                if run["browser"].textCursor().hasSelection():
                    return False
            for thought in self.activity._thought_rows.values():
                if thought.browser is not None and thought.browser.textCursor().hasSelection():
                    return False
            for record in self.activity._records.values():
                content = getattr(record, "_content", None)
                if content is not None and content.textCursor().hasSelection():
                    return False
        if (self.literal or self.role == "user") and not self._md_text and not self._has_styled_plain:
            return True
        return bool(self._md_text or self._body.document().isEmpty())

    def dehydrate(self, release_browser=None) -> bool:
        if not self.can_dehydrate():
            return False
        browser = self._body
        if browser is None:
            return False
        self._dehydrated_height = max(1, self.height())
        self._dehydrated_plain = original_prose_text(browser)
        self._dehydrated_md_text = self._md_text
        self._dehydrated_body_visible = not browser.isHidden()
        self._dehydrated = True
        try:
            browser.document().documentLayout().documentSizeChanged.disconnect(self._fit_body)
        except (RuntimeError, TypeError):
            pass
        try:
            browser.document().documentLayout().documentSizeChanged.disconnect(self._refresh_code_overlays)
        except (RuntimeError, TypeError):
            pass
        try:
            browser.resized.disconnect(self._refresh_code_overlays)
        except (RuntimeError, TypeError):
            pass
        try:
            browser.viewport().removeEventFilter(self)
        except RuntimeError:
            pass
        host_layout = self.user_bubble.layout() if self.user_bubble is not None else self.column_layout
        host_layout.removeWidget(browser)
        for btn in self._code_buttons:
            btn.removeEventFilter(self)
            btn.hide()
            btn.setParent(None)
            btn.deleteLater()
        self._code_buttons.clear()
        self._hovered_code = -1
        if self._pending_code is not None:
            self._pending_code.removeEventFilter(self)
            self._pending_code.hide()
            self._pending_code.setParent(None)
            self._pending_code.deleteLater()
            self._pending_code = None
        self._code_ranges_scan.clear()
        self._code_ranges_cache.clear()
        self._inline_scan = None
        self._inline_code_prefix_scan = None
        self._framed_prefix_cache = None
        self._sealed_fence_cache = None
        self._live_fence_memo = None
        self._live_fence_scan = None
        self._card_cache = None
        self._inline_codes_cache = None
        self._pad_code_key = None
        self._framed_blocks_cache = None
        self._link_cache.clear()
        self._cancel_live_markdown_timer()
        self._cancel_live_link_poll()
        deferred_tokens = getattr(self, '_deferred_relative_tokens', None)
        if deferred_tokens is not None:
            deferred_tokens.clear()
        unannotated_tokens = getattr(self, '_unannotated_relative_tokens', None)
        if unannotated_tokens is not None:
            unannotated_tokens.clear()
        self._plain_labels = None
        self._markdown_stream = None
        self._md_start = None
        self._md_end = None
        self._overlay_key = None
        self._navigation_text_cache = None
        self._plain_preview_cache = None
        self._body = None
        self.column.hide()
        if callable(release_browser):
            release_browser(browser)
        else:
            browser.hide()
            browser.setParent(None)
            browser.deleteLater()
        return True

    def ensure_hydrated(self, acquire_browser=None):
        if self._body is not None:
            return self._body
        if acquire_browser is None:
            transcript = getattr(self, "artifact_transcript", None)
            acquire_browser = getattr(transcript, "_acquire_browser", None)
        browser = acquire_browser() if callable(acquire_browser) else ChatTextBrowser()
        self._dehydrated = False
        self._configure_body_browser(browser)
        if self.user_bubble is not None:
            self.user_bubble.layout().addWidget(browser)
        else:
            slot = self._tail_slot()
            if self.summary_card is not None:
                summary_idx = self.column_layout.indexOf(self.summary_card)
                if summary_idx >= 0:
                    slot = min(slot, summary_idx)
            self.column_layout.insertWidget(min(slot, self.column_layout.count()), browser)
        raw_md = self._dehydrated_md_text
        raw_plain = self._dehydrated_plain
        was_visible = self._dehydrated_body_visible
        self._dehydrated_md_text = ""
        self._dehydrated_body_visible = False
        self._has_styled_plain = False
        self._md_text = ""
        self._markdown_stream = None
        self._md_start = None
        self._md_end = None
        self._plain_labels = None
        self.column.show()
        if was_visible and raw_md:
            self._overlay_key = None
            with self._render_batch():
                self._append_markdown(raw_md, done=True)
                browser.show()
                self._body_fit_dirty = True
                self._overlays_dirty = True
                if self._available_width > 0:
                    self._width_dirty = True
        elif was_visible and raw_plain and (self.literal or self.role == "user"):
            with self._render_batch():
                self._append_plain(raw_plain, self.role)
                browser.show()
                self._body_fit_dirty = True
                if self._available_width > 0:
                    self._width_dirty = True
        else:
            browser.hide()
        self._dehydrated_plain = ""
        mounted_extra = False
        if self._clarification_prompt_text:
            self._mount_clarification_prompt()
            mounted_extra = True
        if self._clarification_quote_text:
            self._mount_clarification_quote()
            mounted_extra = True
        if mounted_extra and self._available_width > 0:
            self.set_width(self._available_width)
        return browser

    @property
    def heading(self):
        """按需构造隐藏的行标题标签：常态永远隐藏，避免每条历史行白建 QLabel 与跑一次 QSS。"""
        label = self._heading
        if label is None:
            label = QLabel("你" if self.role == "user" else "CodePulse", self.column)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setProperty("_typographyBaseSize", 12.0)
            label.setFont(ui.ui_font(12, 500))
            theme.style_widget(label, "QLabel { color:@muted; font-size:12px; padding:2px 0; }")
            label.setAlignment(Qt.AlignmentFlag.AlignLeft)
            label.hide()
            insert_at = 0 if self.activity is None else self.column_layout.indexOf(self.activity.header) + 1
            self.column_layout.insertWidget(insert_at, label)
            label.ensurePolished()
            self._heading = label
        return label

    def _ensure_pending_code(self):
        label = self._pending_code
        if label is None:
            label = QLabel('输入中', self.body.viewport())
            theme.style_widget(label, 'background:transparent; color:@muted; font-size:13px;')
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            label.hide()
            self._pending_code = label
        return label

    def _apply_layout(self):
        margins = (0, 0, 0, 0)
        self.column_layout.setContentsMargins(*margins)
        self.column_layout.setSpacing(6)
        self._refresh_footer()
        self.row_layout.setAlignment(Qt.AlignmentFlag.AlignTop | (
            Qt.AlignmentFlag.AlignRight if self.role == "user" else Qt.AlignmentFlag.AlignLeft))
        if self.user_bubble:
            self.user_bubble.layout().setContentsMargins(*USER_BUBBLE_MARGINS)
            self.user_bubble.update()
        if self.activity:
            self.activity.apply_layout()

    def refresh_edit_action(self, _busy):
        """页脚的撤回/编辑入口：未读取的补充随时可改回草稿；历史行在本轮进行中也开着。

        以前按 `busy` 整体禁用——用户正聊着，刚发的那句下面就点不动了。运行中
        点下去由窗口负责先停下本轮、等停稳再执行（`_defer_message_action`），
        所以这里不再看 `busy`，只看这行有没有可操作的历史记录。
        """
        if self.edit_button is None:
            return
        enabled = (
            self.pending_message is not None
            or (not self.suppress_footer and self.history_index is not None)
        )
        if self.recall_button is not None:
            self.recall_button.setEnabled(enabled)
        self.edit_button.setEnabled(enabled)

    def offer_withdraw(self, callback):
        """未读取的执行中补充：页脚多一个「撤回」，模型读过后再收走。"""
        if self.withdraw_button is not None:
            return
        button = QPushButton("撤回", self.footer)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setAccessibleName("撤回这条补充")
        button.setToolTip("撤回补充")
        button.setFont(ui.ui_font(12))
        theme.style_widget(button, "QPushButton {background:transparent; border:none;"
                                   " color:@muted; font-size:12px; padding:0 6px 2px 6px;}"
                                   "QPushButton:hover {color:@ink;}")
        button.clicked.connect(callback)
        layout = self.footer.layout()
        layout.insertWidget(max(0, layout.indexOf(self.time_label)), button)
        self.withdraw_button = button
        self._refresh_footer()
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def clear_withdraw(self):
        button = self.withdraw_button
        self.withdraw_button = None
        if button is None:
            return
        self.footer.layout().removeWidget(button)
        button.hide()
        button.deleteLater()
        self._refresh_footer()
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)

    def set_images(self, images):
        if not images:
            return
        from codepulse.desktop.chat.desktop_attachments import image_pixmap, preview_image
        self.image_strip = QWidget()
        layout = QGridLayout(self.image_strip)
        layout.setContentsMargins(0, 0, 0, 2)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop | (
            Qt.AlignmentFlag.AlignRight if self.role == "user" else Qt.AlignmentFlag.AlignLeft))
        for image in images:
            thumbnail = ImageThumbnail(image_pixmap(image))
            thumbnail.setToolTip(image.name)
            thumbnail.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(thumbnail, "border:none; padding:0; background:transparent;")
            thumbnail.clicked.connect(lambda _checked=False, image=image: preview_image(image, self))
            self.image_thumbnails.append(thumbnail)
            layout.addWidget(thumbnail, 0, len(self.image_thumbnails)-1)
        self.column_layout.insertWidget(0, self.image_strip)
        if self.user_bubble is not None:
            self.user_bubble.setVisible(self._has_body_text() or self.file_strip is not None)
        if self._available_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def set_files(self, paths):
        paths = [str(p).strip() for p in (paths or ()) if str(p).strip()]
        if not paths:
            return
        from codepulse.desktop.chat.desktop_attachments import SentFileChip
        if self.file_strip is not None:
            host_layout = self.user_bubble.layout() if self.user_bubble is not None else self.column_layout
            host_layout.removeWidget(self.file_strip)
            self.file_strip.deleteLater()
            self.file_strip = None
            self.file_cards = []
            self._file_row_signature = None
        host = self.user_bubble if self.user_bubble is not None else self.column
        self.file_strip = QWidget(host)
        self.file_strip.setStyleSheet("background:transparent; border:none;")
        layout = QVBoxLayout(self.file_strip)
        has_text = self._has_body_text()
        layout.setContentsMargins(0, 7, 0, 4 if has_text else 7)
        layout.setSpacing(6)
        for raw_path in paths:
            chip = SentFileChip(Path(raw_path), parent=self.file_strip)
            self.file_cards.append(chip)
        if self.user_bubble is not None:
            bubble_layout = self.user_bubble.layout()
            bubble_layout.setSpacing(6)
            bubble_layout.insertWidget(0, self.file_strip)
            self.user_bubble.setProperty("hasFileStrip", True)
            self.user_bubble.setVisible(True)
            if self._body is not None:
                self.body.setVisible(has_text)
            else:
                self._dehydrated_body_visible = has_text
            self.user_bubble.update()
        else:
            insert_at = 1 if self.image_strip is not None else 0
            self.column_layout.insertWidget(insert_at, self.file_strip)
        self._reflow_files(max(1, (self._available_width or 420) - 32))
        if self._available_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _style_clarification_prompt(self) -> None:
        view = self.clarification_prompt
        if view is None:
            return
        view.set_content(
            self._clarification_prompt_text,
            font=self._body_font(),
            color=theme.token_color("muted").name(),
            line_height=typography.chat_line_height(self.font_size),
            bottom_pad=2,
        )

    def _mount_clarification_prompt(self) -> None:
        if self.role != "assistant" or not self._clarification_prompt_text:
            return
        if self.clarification_prompt is None:
            view = _ClarificationTextView(self.column, backdrop="canvas", suppress_context_menu=False)
            view.setObjectName("clarificationPrompt")
            view._owner_message_ref = weakref.ref(self)
            view.document().documentLayout().documentSizeChanged.connect(view.fit_height)
            self.clarification_prompt = view
            self.column_layout.insertWidget(self._tail_slot(), view)
        self._style_clarification_prompt()
        body_wrap = self.body.lineWrapColumnOrWidth() if self._body is not None else 0
        if body_wrap > 0:
            self.clarification_prompt.set_wrap_width(body_wrap)
        self.clarification_prompt.show()

    def set_clarification_prompt(self, text: str) -> None:
        """Render the assistant's structured ``ask_user`` question below process/body."""
        if self.role != "assistant":
            return
        cleaned = (text or "").strip()
        if not cleaned:
            self._clarification_prompt_text = ""
            if self.clarification_prompt is not None:
                self.clarification_prompt.hide()
            return
        self._clarification_prompt_text = cleaned
        if self.is_dehydrated:
            return
        self._mount_clarification_prompt()
        if self._available_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _style_clarification_quote(self) -> None:
        view = self.clarification_quote
        if view is None:
            return
        view.set_content(
            self._clarification_quote_text,
            font=self._body_font(),
            color=theme.token_color("muted").name(),
            line_height=typography.chat_line_height(self.font_size),
            bottom_pad=0,
        )

    def _mount_clarification_quote(self) -> None:
        if self.role != "user" or self.user_bubble is None or not self._clarification_quote_text:
            return
        if self.clarification_quote is None:
            view = _ClarificationTextView(self.user_bubble, backdrop="user_bg", suppress_context_menu=True)
            view.setObjectName("clarificationQuote")
            view._owner_message_ref = weakref.ref(self)
            view.document().documentLayout().documentSizeChanged.connect(view.fit_height)
            self.clarification_quote = view
            bubble_layout = self.user_bubble.layout()
            bubble_layout.setSpacing(8)
            body_idx = bubble_layout.indexOf(self._body) if self._body is not None else -1
            if body_idx >= 0:
                bubble_layout.insertWidget(body_idx, view)
            else:
                bubble_layout.addWidget(view)
        self._style_clarification_quote()
        body_wrap = self.body.lineWrapColumnOrWidth() if self._body is not None else 0
        if body_wrap > 0:
            self.clarification_quote.set_wrap_width(body_wrap)
        self.clarification_quote.show()

    def set_clarification_quote(self, text: str) -> None:
        """Render the muted question quote above a clarification reply inside UserBubble."""
        if self.role != "user" or self.user_bubble is None:
            return
        cleaned = (text or "").strip()
        if not cleaned:
            self._clarification_quote_text = ""
            if self.clarification_quote is not None:
                self.clarification_quote.hide()
            return
        self._clarification_quote_text = cleaned
        if self.is_dehydrated:
            return
        self._mount_clarification_quote()
        if self._available_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _body_font(self):
        return chat_font(self.font_size, family=self.font_family)

    def _ink(self) -> str:
        """正文墨色：浅色档近黑、深色档近白——始终与主题底色相反。

        只有这一个来源。气泡底框去掉以后，用户消息和助手消息的正文必须是同一个
        取色口径，否则切主题时两条消息会一深一浅。
        """
        return theme.color(typography.INK).name()

    def _body_stylesheet(self) -> str:
        return (
            f"font-family:{typography.font_css(self.font_family)};"
            f" font-weight:{typography.font_weight(self.font_family)};"
            f" font-size:{self.font_size}px; color:{self._ink()};"
            " background:transparent; border:none;"
        )

    def _sync_body_stylesheet(self) -> None:
        """样式表有变化才下发。

        构造时已经按同一份字号/字族设过一次，`apply_appearance` 紧接着又设一遍
        同样的字符串——Qt 收到相同的样式表仍会重排整个文档。恢复一页 48 条时这条
        路径要走 48 次，白付一次文档级重排。
        """
        sheet = self._body_stylesheet()
        if self.body.styleSheet() != sheet:
            self.body.setStyleSheet(sheet)

    def _recolor_text(self):
        """Move every rendered text colour to the current theme.

        Markdown fragments carry explicit foregrounds (plain ink, syntax
        tokens, muted meta, error lines). They do **not** follow the body
        stylesheet after a theme switch, so an assistant reply rendered in
        dark mode used to stay nearly white on the light canvas. Re-map both
        palettes' known text colours to the current one, preserving emphasis
        and syntax colours.
        """
        mapping = {}
        for literal, dark_value in theme._TEXT_DARK.items():
            target = dark_value if theme.is_dark() else literal
            mapping[literal.lower()] = target
            mapping[dark_value.lower()] = target
        mapping[typography.LIGHT_INK] = typography.INK
        mapping[typography.DARK_INK] = typography.INK
        mapping[typography.LIGHT_STRONG_INK] = typography.INK
        mapping[typography.DARK_STRONG_INK] = typography.INK
        mapping[typography.LIGHT_MUTED] = typography.MUTED
        mapping[typography.DARK_MUTED] = typography.MUTED
        mapping[typography.LIGHT_ERROR] = typography.ERROR
        mapping[typography.DARK_ERROR] = typography.ERROR
        for name in ("inline_code", "inline_code_accent", "code_ink", "code_comment",
                     "code_key", "code_string", "code_number", "code_keyword",
                     "code_method", "code_type", "link"):
            for mode in (theme.LIGHT, theme.DARK):
                mapping[theme.DESIGN_TOKENS[mode][name]] = theme.token(name)
        mapping["#e1e8f3"] = theme.token("code_ink")
        # QTextDocument keeps literal colours. Include animation colours when
        # restoring the original theme as well as when entering animation mode.
        for name in ('ink', 'ink_soft', 'muted', 'activity_ink', 'code_ink', 'inline_code', 'inline_code_accent'):
            for palette in theme.all_palettes():
                if name not in palette:
                    continue
                target = (self._ink() if name == 'ink' else
                          theme.color(typography.MUTED).name() if name in {'muted', 'activity_ink'}
                          else theme.token(name))
                mapping[palette[name]] = target
        mapping[typography.LIGHT_INK] = mapping[typography.DARK_INK] = self._ink()
        mapping[typography.LIGHT_STRONG_INK] = mapping[typography.DARK_STRONG_INK] = self._ink()
        mapping[typography.LIGHT_MUTED] = mapping[typography.DARK_MUTED] = theme.color(typography.MUTED).name()
        neutral_inks = {
            typography.LIGHT_INK, typography.DARK_INK,
            typography.LIGHT_STRONG_INK, typography.DARK_STRONG_INK,
        }
        strong_ink = theme.color(typography.STRONG_INK).name().lower()
        if self.role == "user":
            # 用户消息使用主题正文墨色。整份映射
            # 压到当前主题墨色上：旧版本按 user_ink 渲染的 #ffffff / #111827
            # 也一并收进来，历史会话切主题后不会留一片白字或黑字。
            ink = self._ink()
            mapping = {key: ink for key in mapping}
            mapping.update({"#ffffff": ink, "#111827": ink})

        browsers = [self.body]
        if self.activity is not None:
            browsers += [run["browser"] for run in self.activity._runs]
            if self.activity._collapsed_opening is not None:
                browsers.append(self.activity._collapsed_opening)
        for browser in browsers:
            document = browser.document()
            replacements = []
            markers = []
            marker_ink = QColor(self._ink())
            block = document.begin()
            while block.isValid():
                # Native list numbers/bullets use the block's character format,
                # not the text fragments recolored below. Keep its font/gutter.
                if block.textList() is not None and block.charFormat().foreground().color() != marker_ink:
                    markers.append(block.position())
                in_quote = bool(block.blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel))
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid():
                        frag_fmt = fragment.charFormat()
                        current = frag_fmt.foreground().color().name().lower()
                        if (self.role != "user" and not in_quote
                                and not frag_fmt.fontFixedPitch() and not frag_fmt.isAnchor()
                                and frag_fmt.fontWeight() >= 600 and current in neutral_inks):
                            target = strong_ink
                        else:
                            target = mapping.get(current)
                        if target and target.lower() != current:
                            replacements.append((fragment.position(), fragment.length(), target))
                    iterator += 1
                block = block.next()
            if not replacements and not markers:
                continue
            cursor = browser.textCursor()
            position, anchor = cursor.position(), cursor.anchor()
            merge = QTextCursor(document)
            merge.beginEditBlock()
            try:
                marker_style = QTextCharFormat()
                marker_style.setForeground(marker_ink)
                for start in markers:
                    merge.setPosition(start)
                    merge.mergeBlockCharFormat(marker_style)
                for start, length, target in replacements:
                    merge.setPosition(start)
                    merge.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
                    style = QTextCharFormat()
                    style.setForeground(typography.text_brush(QColor(target)))
                    merge.mergeCharFormat(style)
            finally:
                merge.endEditBlock()
            cursor.setPosition(anchor)
            cursor.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
            browser.setTextCursor(cursor)

    def apply_appearance(self, preferences, fields=None):
        """把一份外观落到这条消息上。

        `fields` = 本次**真正改动**的外观字段（`None` / 含 `theme` = 全部重来）。
        以前无条件走完整路径：布局 + 字号重排——于是"拖玻璃不透明度"这种跟消息
        毫不相干的调节，也会把每条消息的富文本重排一遍，这才是滑动卡顿的根。
        现在分档：只有字体类字段才碰文本，其余直接返回。
        """
        if self.is_dehydrated:
            if (self.font_size != preferences.chat_font_size
                    or self.font_family != preferences.chat_font_family):
                self._stale_activity_typography = True
            self.font_size = preferences.chat_font_size
            self.font_family = preferences.chat_font_family
            self._appearance_signature = None
            self._synced_appearance_key = None
            self.stream_animation = getattr(preferences, 'stream_animation', True)
            self._show_elapsed = preferences.show_elapsed
            if self.activity is not None:
                self.activity.set_show_elapsed(self._show_elapsed)
            return
        previous_signature = getattr(self, '_appearance_signature', None)
        signature = message_appearance_signature(preferences)
        if getattr(self, '_appearance_signature', None) == signature:
            return
        self._appearance_signature = signature
        # 「流式显示动效」不属于外观排版，但它必须在下面那些 early-return 之前
        # 落到消息上：StreamRenderer 每帧都读它决定要不要逐字揭示。
        self.stream_animation = getattr(preferences, 'stream_animation', True)
        full = (fields is None or bool(fields & {"theme", "wallpaper_effects_enabled"})
                or previous_signature is None or previous_signature[0] != signature[0]
                or previous_signature[-2:] != signature[-2:])
        fonts = fields is None or bool(fields & {"chat_font_size", "chat_font_family"})
        if full:
            # 整套 QSS 挂在**行**上，而不是上提到内容区。
            # 试过把样式表提到 ChatTranscript.content 一层（消息行继承），
            # 像素完全一致，但实测只快 3%——收益不会凭空出现，只是从"事后
            # 重解析"挪到了"子控件创建时解析"。为它去改主题刷新边界
            # （refresh_widgets 会把窗口模板重新注入子控件）不划算。
            # 见 docs/desktop-perf-notes.md 第三、四节。
            from codepulse.glass.surface import STYLE
            # 构造时就带着同一份外观的行已经写过一次（见 `__init__`），
            # 这里只补布局与换色，别再让整棵子树重解析一遍样式。
            if getattr(self, '_row_style_signature', None) != signature:
                theme.style_widget(self, STYLE)
                self._row_style_signature = signature
            self._apply_layout()
            # 已有富文本片段带显式前景色；必须逐段换色，样式表本身不会
            # 改写它们。否则深色档渲染的回复切回浅色后仍是浅墨。
            # 用户消息走同一条路径，目标色是当前主题墨色（见 `_recolor_text`）。
            self._sync_body_stylesheet()
            self._recolor_text()
            self.body.viewport().update()
            for card in self.file_cards:
                card.refresh_theme()
            self._style_clarification_prompt()
            self._style_clarification_quote()
        self._show_elapsed = preferences.show_elapsed
        if self.activity is not None:
            self.activity.set_show_elapsed(self._show_elapsed)
        if not fonts:
            return
        stale_activity = bool(getattr(self, "_stale_activity_typography", False))
        if (self.font_size == preferences.chat_font_size
                and self.font_family == preferences.chat_font_family
                and not stale_activity):
            return
        self._stale_activity_typography = False
        self.font_size = preferences.chat_font_size
        self.font_family = preferences.chat_font_family
        with self._render_batch():
            self.body.setFont(self._body_font())
            self._sync_body_stylesheet()
            cursor = QTextCursor(self.body.document())
            cursor.select(QTextCursor.SelectionType.Document)
            style = QTextCharFormat()
            style.setProperty(QTextFormat.Property.FontPixelSize, self.font_size)
            cursor.mergeCharFormat(style)
            # Keep code spans monospace and existing bold/italic/error colours.
            self._normalize_text_fonts(0, self.body.document().characterCount()-1)
            self.body.document().setIndentWidth(typography.list_indent_width(self.font_size))
            if self._md_start is not None:
                end_pos = self.body.document().characterCount()-1
                self._format_markdown_blocks(self.body.document(), 0, end_pos)
                self._apply_inline_code_margins(self.body.document(), 0, end_pos)
                self._style_markdown(0, end_pos)
            else:
                cursor.select(QTextCursor.SelectionType.Document)
                line = QTextBlockFormat()
                line.setLineHeight(typography.chat_line_height(self.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
                cursor.mergeBlockFormat(line)
            if self.activity is not None:
                for record in self.activity._records.values():
                    record.toggle.refresh_typography()
                for group in self.activity._read_groups.values():
                    group.apply_layout()
                for group in self.activity._explore_groups.values():
                    group.apply_layout()
                for thought in self.activity._thought_rows.values():
                    thought.apply_layout()
                for run in self.activity._runs:
                    browser = run["browser"]
                    browser.setFont(self._body_font())
                    self.activity._style_run(browser)
                    document = browser.document()
                    doc_end = document.characterCount()-1
                    self._normalize_text_fonts(0, doc_end, document=document)
                    self._format_markdown_blocks(document, 0, doc_end)
                    self._apply_inline_code_margins(document, 0, doc_end)
                    regular_process_text(document)
                    self.activity._fit_run(run)
                self.activity._style_summary_toggle()
                self.activity._style_collapsed_opening()
                self.activity._sync_bottom_margin()
            self._style_clarification_prompt()
            self._style_clarification_quote()
        if self._available_width:
            self.set_width(self._available_width)
        self._fit_body()

    def _has_own_copyable_text(self):
        if self._full_body_text is not None:
            # Preview text is kept intact for copy. Do not format the entire
            # hidden message on each footer visibility check.
            return bool(self._full_body_text)
        if self.activity is not None and self.activity.has_sealed_text():
            return True
        if self.is_dehydrated:
            return bool(self._dehydrated_plain)
        return not self.body.document().isEmpty() and bool(self.body.toPlainText())

    def _is_copyable(self):
        if self._has_own_copyable_text():
            return True
        card = getattr(self, 'failure_card', None)
        if card is not None and card.copy_text:
            return True
        if self.turn_head is not None:
            earlier = [self.turn_head, *self.turn_head.turn_segments]
            return any(seg._has_own_copyable_text() for seg in earlier if seg is not self)
        return False

    def _own_copy_text(self):
        if self._full_body_text is not None:
            body_text = (plain_response_labels(self._full_body_text)
                         if self.role == 'assistant' else self._full_body_text)
        else:
            body_text = self.plain_text()
        parts = [self.activity.sealed_text() if self.activity else "", body_text]
        return "\n\n".join(part for part in parts if part)

    def copy_text(self):
        own = self._own_copy_text()
        if own:
            return own
        if self.turn_head is not None:
            # 尾段还没写出文字时，回溯同一回合早先段落已流出的文本，保证复制按钮可用。
            earlier = [self.turn_head, *self.turn_head.turn_segments]
            parts = [seg._own_copy_text() for seg in earlier if seg is not self]
            combined = "\n\n".join(part for part in parts if part)
            if combined:
                return combined
        card = getattr(self, 'failure_card', None)
        return card.copy_text if card is not None else ""

    def set_body_preview(self, full_text):
        """Keep a long historical answer available without laying it out on open."""
        self._full_body_text = full_text
        if self.body_expand_button is None:
            button = QPushButton("查看全文", self.column)
            button.setObjectName("expandHistoricalMessage")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            theme.style_widget(button, "QPushButton { border:0; color:#397bb6; text-align:left; padding:4px 0; background:transparent; }")
            button.clicked.connect(self.expand_body)
            body_widget = self.user_bubble if self.user_bubble is not None else self.body
            self.column_layout.insertWidget(self.column_layout.indexOf(body_widget)+1, button)
            self.body_expand_button = button
        self._refresh_footer()
        self.changed.emit()

    def expand_body(self):
        if self._full_body_text is None:
            return
        with ui.disclosure_batch(self, anchor=self.body_expand_button or self):
            if self.activity is not None:
                self.activity.ensure_history_details()
            full_text = self._full_body_text
            self.reset_body()
            # Publish the completed document once, without first importing
            # and laying out the same content as an unfinished delta.
            with self._render_batch():
                if self.role == 'assistant' and not self.literal:
                    self.stream.feed(self.stream.adapter.delta('text', full_text))
                else:
                    self.append(full_text)
                self.stream.finish()
            self._full_body_text = full_text
            if self.body_expand_button is not None:
                self.body_expand_button.hide()
            self.changed.emit()

    def _copy(self):
        text = self.copy_text()
        if text:
            set_clipboard_text(text)
            self.copy_button.confirm_copy()

    def _refresh_footer(self, *_):
        if self._defer_depth:
            self._footer_dirty = True
            return
        self._apply_footer()

    def _apply_footer(self):
        # 过程区还在跑，这一行就还在产出——两个标志必须同步：`seal()` / `finish()`
        # 都是先落 `running=False` 再走 `set_generating(False)`，所以"被切走的一段"
        # 不会单独卡在 running 上。别把这里改成只认 `_generating`：那会让直接操作
        # 过程区的路径（授权后继续、重试回放）看不见阶段行。
        generating = self.role == "assistant" and (
            self._generating or (self.activity is not None and self.activity.running))
        if self.role == "assistant" and self.suppress_footer:
            self.footer.setVisible(False)
            self.footer_slot.setVisible(False)
            if self.activity is not None:
                self.activity.phase_label.setVisible(False)
            return
        if self.role == "user" and self.suppress_footer:
            policy = self.time_label.sizePolicy()
            if policy.retainSizeWhenHidden():
                policy.setRetainSizeWhenHidden(False)
                self.time_label.setSizePolicy(policy)
            self.time_label.setVisible(False)
            self.copy_button.setVisible(False)
            self.copy_button.set_revealed(False)
            if self.recall_button is not None:
                self.recall_button.setVisible(False)
                self.recall_button.set_revealed(False)
            if self.edit_button is not None:
                self.edit_button.setVisible(False)
                self.edit_button.set_revealed(False)
            has_withdraw = self.withdraw_button is not None
            self.footer.setVisible(has_withdraw)
            self.footer_slot.setVisible(has_withdraw)
            if has_withdraw:
                self.withdraw_button.setVisible(True)
            return
        if (self.role == "assistant" and self.activity is not None
                and (self.activity._paused_for_input or self.activity._outcome == "已停止")
                and self._full_body_text is None):
            body_empty = (
                (not self._dehydrated_plain.strip())
                if self.is_dehydrated
                else (self.body.document().isEmpty() or not self.body.toPlainText().strip())
            )
            if body_empty:
                self.footer.setVisible(False)
                self.footer_slot.setVisible(False)
                self.activity.phase_label.setVisible(False)
                return
        policy = self.time_label.sizePolicy()
        if not policy.retainSizeWhenHidden():
            policy.setRetainSizeWhenHidden(True)
            self.time_label.setSizePolicy(policy)
        self.footer_slot.setVisible(True)
        self.time_label.setText(self.clock)
        self.time_label.setToolTip("时间未记录" if self.clock == "--:--" else "")
        # 时间和复制入口都是消息的一部分，不再要求悬停或键盘聚焦。
        self.time_label.setVisible(True)
        self.copy_button.setVisible(True)
        self.copy_button.set_revealed(True)
        if self.recall_button is not None:
            self.recall_button.setVisible(True)
            self.recall_button.set_revealed(True)
        if self.edit_button is not None:
            self.edit_button.setVisible(True)
            self.edit_button.set_revealed(True)
        # Keep footer_slot's height, but reveal its contents only at turn end.
        # A theme change, timestamp sync or a retry must not reveal them early.
        self.footer.setVisible(not generating)
        if self.activity is not None:
            show_phase = (
                self.activity._response_kind != 'text'
                or bool(getattr(self.activity, '_live_hint_active', False))
                or bool(getattr(self.activity, '_thinking_active', False))
            )
            self.activity.phase_label.setVisible(
                generating and show_phase and bool(self.activity.phase_label.text())
            )
        # Updating a footer must not construct the hidden process just to ask
        # whether its Copy action should be enabled.
        # Live output cannot be copied yet. Avoid serializing the growing
        # document just to keep this action disabled; completion computes the
        # current content again, including deferred history and sealed runs.
        copyable = not generating and self._is_copyable()
        self.copy_button.setEnabled(copyable)

    def set_generating(self, generating):
        if self._generating != generating:
            self._generating = generating
            if not generating and not self.suppress_footer and hasattr(self, 'stream'):
                if self.activity is None or not self.activity.running:
                    self.stream.finish()
            if not generating and not self.suppress_footer:
                # 这一轮已经过去：现在才把运行中收到的成品摆出来。
                self.reveal_artifacts()
            self._refresh_footer()
            if not generating:
                if self._body is not None:
                    self._body._prefix_layer = None
                # 生成中根框架的底部内边距是“留住了就不再收回”的，收尾时必须按
                # 最终内容再算一次，否则代码块收尾的那几帧会让卡片超出浏览器。
                self._cancel_live_markdown_timer()
                flush_links = getattr(self, '_flush_deferred_links', None)
                if callable(flush_links):
                    flush_links()
                self._overlay_key = None
                self._refresh_code_overlays()

    def seal_activity(self, note=''):
        """这一行被切到后续消息里：封段 + 退出生成态，一步到位。

        两个动作必须成对：只关 `_generating` 会留下过程区继续 `running`（页脚收
        不回来、phase 行继续转）；只封段不关 `_generating` 则这一行仍算在打字。
        """
        if self.activity is not None:
            self.activity.seal(note)
        self.set_generating(False)

    def is_blank(self):
        """既没正文、也没过程记录的空壳——只可能是切段临时起的那一段。"""
        if self._md_text.strip() or self._dehydrated_md_text.strip() or self.plain_text().strip():
            return False
        if (self.pending_message is not None
                or getattr(self, 'image_strip', None) is not None
                or getattr(self, 'file_strip', None) is not None
                or bool(self._clarification_prompt_text)
                or bool(self._clarification_quote_text)):
            return False
        if self.activity is None:
            return True
        return (not self.activity._records and not self.activity._thought_rows
                and not self.activity.notices and not self.activity.has_sealed_text())

    def release_live_tools(self):
        """切段：把还在跑的工具行摘下来（交给下一段接着收结果）。

        摘完还要把这几条工具块从本段的流状态里摘掉：流对象下一次 flush 看见
        「已渲染过的工具块」还会照常调 `_render_tool_event`，旧面板会重新长出一
        条同名记录——页面上就是两行同 id 的工具，上面那行永远不结束。
        """
        if self.activity is None:
            return []
        live = self.activity.release_live_tools()
        if live:
            self._detach_stream_block({record.tool_id for record in live})
        return live

    def _detach_stream_block(self, tool_ids):
        """把指定工具的事件块从本段流里摘掉（切段搬走工具行时用）。"""
        stream = getattr(self, 'stream', None)
        state = getattr(stream, 'state', None)
        if state is None or not getattr(state, 'blocks', None):
            return
        def belongs(block):
            return any(block.id == tool_id or block.id.startswith(f'tool:{tool_id}:')
                       or block.id.startswith(f'{tool_id}:') for tool_id in tool_ids)
        kept = [block for block in state.blocks if not belongs(block)]
        if len(kept) == len(state.blocks):
            return
        from dataclasses import replace
        stream.state = replace(state, blocks=kept)
        for block in state.blocks:
            if belongs(block):
                stream.rendered.pop(block.id, None)
                stream.native_tools.pop(block.id, None)

    def adopt_live_tools(self, records):
        """接住上一段摘下来的工具行，这一段从「执行工具」接着走。"""
        if not records:
            return
        activity = self.add_activity()
        activity._stream_owner = self
        activity.adopt_live_tools(records)

    def set_timestamp(self, created_at):
        self.created_at = created_at if _timestamp_moment(created_at) is not None else None
        self.clock = message_clock(created_at, historical=True)
        self._refresh_footer()
        if self._available_width:
            self.set_width(self._available_width)
        transcript = getattr(self, 'artifact_transcript', None)
        if transcript is not None and transcript._restore_depth == 0:
            transcript.turnPreviewChanged.emit()

    def render_presentation(self, state):
        if state.phase == 'error':
            self.show_failure(state.error or {'code': 'request_error', 'message': '请求失败'})
        # Plans remain internal progress metadata, including restored history.
        # Do not insert a task checklist into the conversation.
        if self.activity is not None:
            bar = self.activity.phase_label
            # Existing provider phase descriptions remain available, while
            # the canonical pipeline drives the same native phase component.
            if state.phase == 'streaming' and self.activity._response_kind not in {'text', 'reasoning', 'tool'}:
                if self.activity._is_live_timeline():
                    pass  # Live TurnTimeline owns its single shimmer status ('正在思考').
                elif self.activity.presentation and state.agent_phase in {"preparing", "model_requesting", "model_streaming"}:
                    self.activity.set_phase("等待模型响应")
                elif state.agent_phase != "model_streaming":
                    bar.set_phase(state.agent_phase)
            if state.phase == 'streaming' and state.error:
                bar.show_status('连接错误 · 等待重试：'+state.error['message'])
            elif not self.activity.running:
                bar.set_phase('idle')
        self.context_usage = state.usage
        if state.title:
            self.setAccessibleName(state.title)

    def _has_answer_body(self):
        return bool(
            self._md_text.strip()
            or self._dehydrated_md_text.strip()
            or self.plain_text().strip()
            or (self._full_body_text and self._full_body_text.strip())
        )

    def _sync_failure_progress(self):
        if not hasattr(self, 'failure_card'):
            return
        head = self.turn_head or self
        segments = [head, *head.turn_segments]
        completed_ops = 0
        edited_paths = set()
        has_context = False
        for seg in segments:
            if seg._has_answer_body():
                has_context = True
            act = seg.activity
            if act is None:
                continue
            completed_ops += len(act._history_tool_names())
            for path, _added, _removed in act._completed_edited_files():
                edited_paths.add(path)
        parts = []
        if completed_ops:
            parts.append(f'已完成 {completed_ops} 次操作')
        if edited_paths:
            parts.append(f'修改了 {len(edited_paths)} 个文件')
        prefix = '，'.join(parts)
        self.failure_card.set_progress(prefix, has_progress=bool(parts or has_context))
        transcript = getattr(self, 'artifact_transcript', None)
        if transcript is not None and hasattr(transcript, 'notify_failure_state'):
            transcript.notify_failure_state()

    def show_failure(self, error):
        if not hasattr(self, 'failure_card'):
            self.failure_card = TurnFailureCard(self.column)
            self.column_layout.insertWidget(self.column_layout.indexOf(self.footer_slot), self.failure_card)
            self.failure_card.changed.connect(self._refresh_content_width)
            self.failure_card.retryRequested.connect(lambda: self.retryRequested.emit(self))
        self.failure_card.set_error(error)
        self._sync_failure_progress()
        self._refresh_footer()
        transcript = getattr(self, 'artifact_transcript', None)
        if transcript is not None and not transcript._restore_depth and hasattr(transcript, '_sync_row_gaps'):
            transcript._sync_row_gaps()
        if transcript is not None and hasattr(transcript, 'notify_failure_state'):
            transcript.notify_failure_state(reset_dismissed=True)

    def clear_failure(self):
        """Remove the failure card when resuming mid-turn while preserving prior completed steps."""
        card = getattr(self, 'failure_card', None)
        if card is not None:
            self.column_layout.removeWidget(card)
            card.hide()
            card.deleteLater()
            delattr(self, 'failure_card')
        self._refresh_footer()
        transcript = getattr(self, 'artifact_transcript', None)
        if transcript is not None and not transcript._restore_depth and hasattr(transcript, '_sync_row_gaps'):
            transcript._sync_row_gaps()
        if transcript is not None and hasattr(transcript, 'notify_failure_state'):
            transcript.notify_failure_state()
        self.changed.emit()

    def set_width(self, available):
        if self.is_dehydrated:
            return
        self._available_width = available
        if self._defer_depth:
            self._width_dirty = True
            return
        self._apply_width(available)

    def _apply_width(self, available):
        top_gap = int(getattr(self, '_row_top_gap', 0) or 0)
        margins = self.row_layout.contentsMargins()
        if (margins.left(), margins.top(), margins.right(), margins.bottom()) != (0, top_gap, 0, 0):
            self.row_layout.setContentsMargins(0, top_gap, 0, 0)
        # The row spans the composer; the content column only takes what it
        # needs. Keep long user bubbles narrower while retaining right alignment.
        available = max(1, available)
        user_limit = max(1, int(available * .60))
        column_margins = self.column_layout.contentsMargins()
        padding = column_margins.left()+column_margins.right()
        if self.user_bubble is not None:
            bubble_margins = self.user_bubble.layout().contentsMargins()
            padding += bubble_margins.left()+bubble_margins.right()
        # Assistant columns always occupy the full reading lane (`available`), so
        # measuring natural/button/footer widths only matters for user bubbles.
        if self.role == "user":
            footer_visible = not self.footer_slot.isHidden()
            footer_min_w = (max(self.footer.minimumSizeHint().width(), self.footer.sizeHint().width())
                            if footer_visible else 0)
            limit = min(available, max(user_limit, footer_min_w))
            natural_w = 0 if self._generating else natural_text_width(self.body)
            quote_natural_w = 0
            if (self.clarification_quote is not None
                    and not self.clarification_quote.isHidden()
                    and self._clarification_quote_text):
                quote_natural_w = natural_text_width(self.clarification_quote)
                natural_w = max(natural_w, quote_natural_w)
            width = limit if self._generating else max(40, natural_w + padding)
            other_column_min = 0
            if self.activity is not None:
                act_w = self._activity_width() + column_margins.left() + column_margins.right()
                width = max(width, act_w)
                other_column_min = max(other_column_min, act_w)
                if self.activity.has_reasoning():
                    width = limit
                    other_column_min = limit
            if self.summary_card is not None:
                card_w = self.summary_card.sizeHint().width()
                width = max(width, card_w)
                other_column_min = max(other_column_min, card_w)
            for button in self._code_buttons:
                if not button.isHidden():
                    btn_w = button.sizeHint().width() + 60 + padding
                    width = max(width, btn_w)
                    other_column_min = max(other_column_min, btn_w)
            # 页脚常驻日期后可能比短消息本身更宽。页脚只决定列的可用宽度，
            # 不能把用户气泡一起撑大，否则短句两侧会留下不对称的空白。
            content_width = width
            file_strip_min = 0
            if self.file_strip is not None and self.file_cards:
                # 文件标签嵌在用户气泡顶部，按气泡可用宽度流式换行并自然撑开气泡。
                bubble_max = max(user_limit, min(available, 420))
                _, strip_inner_w = self._plan_file_rows(max(1, bubble_max - padding))
                file_strip_min = strip_inner_w + padding
                content_width = max(content_width, file_strip_min)
                width = max(width, content_width)
            if self.image_strip is not None:
                count = len(self.image_thumbnails)
                img_w = (count * ImageThumbnail.SIZE + max(0, count - 1) * 8
                         + column_margins.left() + column_margins.right())
                width = max(width, img_w)
                other_column_min = max(other_column_min, img_w)
            if not self.footer_slot.isHidden():
                ftr_w = self.footer.sizeHint().width()
                width = max(width, ftr_w)
                other_column_min = max(other_column_min, ftr_w)
            effective_limit = (max(limit, min(available, 420))
                               if (self.file_strip is not None and self.file_cards) else limit)
            width = min(effective_limit, width)
            bubble_limit = effective_limit if (self.file_strip is not None and self.file_cards) else user_limit
            bubble_width = (min(content_width, width, bubble_limit)
                            if self.user_bubble is not None else width)
        else:
            width = available
            bubble_width = width
        if self.body.lineWrapMode() != QTextBrowser.LineWrapMode.FixedPixelWidth:
            self.body.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        wrap_width = max(1, bubble_width-padding)
        transcript = getattr(self, 'artifact_transcript', None)
        live_resize = bool(getattr(transcript, '_live_resize', False))
        doc = self.body.document()
        if live_resize:
            doc._codepulse_live_resize = True
        else:
            if getattr(doc, '_codepulse_live_resize', False):
                doc._codepulse_live_resize = False
                self.body._last_reflow_width = None
        if self.body.lineWrapColumnOrWidth() != wrap_width:
            self.body.setLineWrapColumnOrWidth(wrap_width)
        if self.clarification_quote is not None and not self.clarification_quote.isHidden():
            self.clarification_quote.set_wrap_width(wrap_width)
        # 折行后按实际最长行收紧用户气泡，避免行尾容不下下一个字/词而留下额外右侧留白。
        if (self.role == "user" and self.user_bubble is not None
                and not self._generating and not doc.isEmpty()
                and natural_w > wrap_width):
            fitted_wrap = max(1, min(wrap_width, math.ceil(doc.idealWidth())))
            if self.clarification_quote is not None and not self.clarification_quote.isHidden():
                fitted_wrap = max(
                    fitted_wrap,
                    min(wrap_width, math.ceil(self.clarification_quote.document().idealWidth())),
                )
            if fitted_wrap < wrap_width:
                fitted_bubble = min(bubble_width, max(40, file_strip_min, fitted_wrap + padding))
                if fitted_bubble < bubble_width:
                    bubble_width = fitted_bubble
                    wrap_width = max(1, bubble_width - padding)
                    if self.body.lineWrapColumnOrWidth() != wrap_width:
                        self.body.setLineWrapColumnOrWidth(wrap_width)
                    if self.clarification_quote is not None and not self.clarification_quote.isHidden():
                        self.clarification_quote.set_wrap_width(wrap_width)
                    width = min(effective_limit, max(bubble_width, other_column_min))
        if self.clarification_prompt is not None and not self.clarification_prompt.isHidden():
            self.clarification_prompt.set_wrap_width(wrap_width)
        if not live_resize and self.body._last_reflow_width != wrap_width:
            self.body._last_reflow_width = wrap_width
            reflow_tables(doc, wrap_width, self.body.font())
        if (
            self.role != "user"
            and self.image_strip is None
            and not (self.file_strip is not None and self.file_cards)
            and (self.column.minimumWidth(), self.column.maximumWidth()) == (width, width)
        ):
            self._fit_body()
            return
        col_enabled = self.column_layout.isEnabled()
        row_enabled = self.row_layout.isEnabled()
        if col_enabled:
            self.column_layout.setEnabled(False)
        if row_enabled:
            self.row_layout.setEnabled(False)
        try:
            if (self.column.minimumWidth(), self.column.maximumWidth()) != (width, width):
                self.column.setFixedWidth(width)
            if self.user_bubble is not None:
                target_bubble = max(1, bubble_width)
                if (self.user_bubble.minimumWidth(), self.user_bubble.maximumWidth()) != (target_bubble, target_bubble):
                    self.user_bubble.setFixedWidth(target_bubble)
                if self.clarification_quote is not None and not self.clarification_quote.isHidden():
                    self.clarification_quote.set_wrap_width(wrap_width)
            if self.image_strip is not None:
                self._reflow_images(max(1, width - column_margins.left() - column_margins.right()))
            if self.file_strip is not None and self.file_cards:
                strip_w = (max(1, bubble_width - padding) if self.user_bubble is not None
                           else max(1, width - column_margins.left() - column_margins.right()))
                self._reflow_files(strip_w)
            self._fit_body()
        finally:
            if col_enabled:
                self.column_layout.setEnabled(True)
            if row_enabled:
                self.row_layout.setEnabled(True)


    def _reflow_images(self, width):
        total = len(self.image_thumbnails)
        columns = max(1, min(total, (width + 8) // (ImageThumbnail.SIZE + 8)))
        if columns == self._image_columns and getattr(self, "_image_count_laid_out", None) == total:
            return
        layout = self.image_strip.layout()
        for thumbnail in self.image_thumbnails:
            layout.removeWidget(thumbnail)
        last_row = (total - 1) // columns if total else 0
        last_count = total - last_row * columns
        for index, thumbnail in enumerate(self.image_thumbnails):
            row = index // columns
            col = index % columns
            if self.role == "user" and row == last_row and 0 < last_count < columns:
                col += columns - last_count
            layout.addWidget(thumbnail, row, col)
        self._image_columns = columns
        self._image_count_laid_out = total
        layout.invalidate()

    def _plan_file_rows(self, width):
        gap = 6
        rows = []
        current = []
        cur_w = 0
        widest = 0
        for card in self.file_cards:
            cw = card.sizeHint().width()
            if current and cur_w + gap + cw > width:
                rows.append(current)
                widest = max(widest, cur_w)
                current = [card]
                cur_w = cw
            else:
                cur_w = cw if not current else cur_w + gap + cw
                current.append(card)
        if current:
            rows.append(current)
            widest = max(widest, cur_w)
        return rows, widest

    def _reflow_files(self, width):
        rows, _ = self._plan_file_rows(width)
        signature = tuple(len(r) for r in rows)
        if signature == self._file_row_signature:
            return
        layout = self.file_strip.layout()
        # 先把所有 chip 从旧行布局摘下来，再释放空行容器，避免 deleteLater 误伤 chip。
        for card in self.file_cards:
            card.setParent(self.file_strip)
        while layout.count():
            item = layout.takeAt(0)
            sub = item.layout()
            if sub is not None:
                while sub.count():
                    sub.takeAt(0)
                sub.deleteLater()
        for row_cards in rows:
            row_layout = QHBoxLayout()
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(6)
            for card in row_cards:
                row_layout.addWidget(card, 0, Qt.AlignmentFlag.AlignVCenter)
            row_layout.addStretch(1)
            layout.addLayout(row_layout)
        self._file_row_signature = signature
        layout.invalidate()

    def _activity_width(self):
        activity = self.activity
        width = activity.header.sizeHint().width() if not activity.header.isHidden() else 0
        for widget in (activity.elapsed_label, activity.summary_toggle, activity.phase_label):
            if not widget.isHidden():
                width = max(width, widget.sizeHint().width())
        if not activity.process_content.isHidden():
            if not activity.phase_label.isHidden():
                width = max(width, activity.phase_label.sizeHint().width())
            for thought in activity._thought_rows.values():
                if thought.isHidden():
                    continue
                width = max(width, thought.toggle.fontMetrics().horizontalAdvance(thought.toggle.text())+30)
                browser = thought.browser
                if browser is not None and not browser.isHidden():
                    width = max(width, natural_text_width(browser)+4)
            # 直接看惰性控件本身：没建出来就是没内容，别为了量宽度把它们造出来。
            for browser in [run["browser"] for run in activity._runs]:
                if browser is not None and not browser.isHidden():
                    width = max(width, natural_text_width(browser)+4)
            for record in activity._records.values():
                width = max(width, record.toggle.sizeHint().width()+record.stats.sizeHint().width()+6)
                if not record.details.isHidden():
                    if record._content is not None:
                        width = max(width, natural_text_width(record._content)+24)
                    elif record._card is not None:
                        width = max(width, record._card.sizeHint().width()+24)
        return width

    def _refresh_content_width(self, *_):
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def _fit_body(self, *_):
        if self._defer_depth or getattr(self, "_in_md_append", False):
            self._body_fit_dirty = True
            return
        if self.user_bubble is not None and (self.image_strip is not None or self.file_strip is not None):
            has_text = not self.body.document().isEmpty()
            has_files = self.file_strip is not None and bool(self.file_cards)
            self.user_bubble.setVisible(has_text or has_files)
            if has_files:
                self.body.setVisible(has_text)
                self.file_strip.layout().setContentsMargins(0, 7, 0, 4 if has_text else 7)
        pad = 4
        height = max(20, math.ceil(self.body.document().size().height()) + pad)
        if height != self.body.height():
            self.body.setFixedHeight(height)
            self.changed.emit()

    @contextmanager
    def _stream_frame(self):
        """Commit document, nested layouts and scroll as one visible frame."""
        from codepulse.desktop.chat.desktop_transcript import ChatTranscript

        transcript = self.parentWidget()
        while transcript is not None and not isinstance(transcript, ChatTranscript):
            transcript = transcript.parentWidget()
        # A staged prefix shares the visible transcript's parent but has no
        # place in its layout until prepend_history publishes it.
        if transcript is None or transcript._restore_depth or (self.defer_width and self.isHidden()):
            yield
            return
        following = transcript.follow_bottom
        bar = transcript.verticalScrollBar()
        vp_bottom = bar.value() + transcript.viewport().height()
        strictly_below = (not following) and self.height() > 0 and self.y() > vp_bottom
        anchor = None if (following or strictly_below) else transcript._reading_anchor()
        sealed_runs = len(self.activity._runs) if self.activity is not None else 0
        prev_body_h = self.body.height()
        prev_body_vis = self.body.isVisible()
        prev_footer_vis = self.footer_slot.isVisible()
        prev_act_vis = self.activity.isVisible() if self.activity is not None else False
        prev_act_hint = self.activity.sizeHint().height() if self.activity is not None else 0
        prev_summary = self.summary_card is not None
        prev_failure = hasattr(self, 'failure_card')
        geom_changed = True
        transcript._scroll_timer.stop()
        transcript._restore_depth += 1
        try:
            yield
        finally:
            try:
                if self.activity is not None:
                    self.activity.tools.activate()
                    self.activity.process_content.layout().activate()
                    self.activity.layout().activate()
                act_vis = self.activity.isVisible() if self.activity is not None else False
                act_hint = self.activity.sizeHint().height() if self.activity is not None else 0
                act_runs = len(self.activity._runs) if self.activity is not None else 0
                geom_changed = (
                    self.body.height() != prev_body_h
                    or self.body.isVisible() != prev_body_vis
                    or self.footer_slot.isVisible() != prev_footer_vis
                    or act_vis != prev_act_vis
                    or act_hint != prev_act_hint
                    or act_runs != sealed_runs
                    or (self.summary_card is not None) != prev_summary
                    or hasattr(self, 'failure_card') != prev_failure
                    or self._width_dirty
                    or self._footer_dirty
                )
                if geom_changed:
                    self.column_layout.activate()
                    self.row_layout.activate()
                    transcript._relayout_rows(changed=(self,))
                    if following:
                        bar = transcript.verticalScrollBar()
                        bar.setValue(bar.maximum())
                    else:
                        # A preamble moves to a sealed process browser at a tool
                        # boundary. Follow its cloned text, not the cleared body.
                        if (anchor is not None and anchor[0] is self.body and self.activity is not None
                                and act_runs > sealed_runs):
                            browser = self.activity._runs[sealed_runs]['browser']
                            anchor = browser, anchor[1], anchor[2]
                            transcript._reading_position = weakref.ref(browser), anchor[1], anchor[2]
                        transcript._restore_reading_anchor(anchor)
                transcript.follow_bottom = following
            finally:
                transcript._restore_depth -= 1
                if geom_changed:
                    transcript._update_edge_fade()
                if transcript._restore_depth == 0 and getattr(transcript, '_pending_failure_notify', None) is not None:
                    reset = transcript._pending_failure_notify
                    transcript._pending_failure_notify = None
                    transcript.failureStateChanged.emit(reset)

    @contextmanager
    def _render_batch(self):
        """Commit nested content changes once, using their final state.

        Width and footer requests can arrive through any child signal. Keep
        them pending until the outer batch finishes, then measure document
        height and overlays after the final footer and reading width exist.
        Cleanup also runs if the producer raises; no timer or stale snapshot
        is involved in publishing the partially received content.
        """
        self._defer_depth += 1
        try:
            yield
        finally:
            try:
                if self._defer_depth == 1:
                    if self._footer_dirty:
                        self._footer_dirty = False
                        self._apply_footer()
                    if self._width_dirty:
                        self._width_dirty = False
                        self._apply_width(self._available_width)
            finally:
                self._defer_depth -= 1
            if self._defer_depth == 0:
                if self._body_fit_dirty:
                    self._body_fit_dirty = False
                    self._fit_body()
                if self._overlays_dirty:
                    self._overlays_dirty = False
                    self._refresh_code_overlays()

    def append(self, text, tag="assistant"):
        if not text:
            return
        if self._body is None and self._dehydrated:
            if (not self.stream.replaying_history and not self.stream.defer_history_details
                    and not self.stream.state.blocks):
                if not self.literal and tag == 'assistant' and self.role == 'assistant':
                    if self.activity is not None:
                        self.activity._text_complete = False
                    self._dehydrated_md_text += text
                    self._dehydrated_plain += text
                    self._dehydrated_body_visible = True
                    return
                if (self.literal or self.role == "user") and tag in ("user", "assistant"):
                    self._dehydrated_plain += text
                    self._dehydrated_body_visible = True
                    return
            self.ensure_hydrated()
        if not self.literal and tag == 'assistant' and self.role == 'assistant':
            if self.activity is not None:
                self.activity._text_complete = False
            self.stream.text(text)
            return
        if not self.literal and self.role == 'assistant':
            self.stream.notice(text, tag)
            return
        if self.role == 'assistant' and hasattr(self, 'stream'):
            self.stream.feed(self.stream.adapter.close('text'), immediate=True)
        self._append_plain(text, tag)
        self.body.show()
        if self._available_width:
            self.set_width(self._available_width)
        self._fit_body()
        self._refresh_footer()
        self.changed.emit()

    def _render_text(self, text, *, done=False, live=False, force_live_rich=False):
        if self.activity is not None and text:
            self.activity.response_started()
        with self._render_batch():
            self._append_markdown(text, done=done, live=live, force_live_rich=force_live_rich)
        self.body.show()

    def reset_body(self, *, keep_stream=False):
        """Drop the rendered text and the Markdown run it belonged to."""
        self.body.clear()
        self._full_body_text = None
        self._pending_seal_text = None
        self._md_text = ""
        self._cancel_live_markdown_timer()
        self._cancel_live_link_poll()
        deferred_tokens = getattr(self, '_deferred_relative_tokens', None)
        if deferred_tokens is not None:
            deferred_tokens.clear()
        unannotated_tokens = getattr(self, '_unannotated_relative_tokens', None)
        if unannotated_tokens is not None:
            unannotated_tokens.clear()
        self._plain_labels = None
        # 文档内容已换，任何按位置记住的扫描结果都失效了。
        self._code_ranges_scan.clear()
        self._code_ranges_cache.clear()
        self._inline_scan = None
        self._inline_code_prefix_scan = None
        self._framed_prefix_cache = None
        self._sealed_fence_cache = None
        self._live_fence_memo = None
        self._live_fence_scan = None
        self._code_bottom_inset = False
        self._sealed_md_sources.clear()
        self._md_start = None
        self._md_end = None
        self._markdown_stream = None
        self._md_pending = False
        self._has_styled_plain = False
        if self._pending_code is not None:
            self._pending_code.hide()
        if not keep_stream and hasattr(self, 'stream'):
            self.stream.reset()
        for button in self._code_buttons:
            button.hide()
        self.body._inline_codes = ()
        self.body._code_cards = ()

    def _cursor_at_end(self, *, right=False):
        cursor = self.body.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft)
        block.setLineHeight(typography.chat_line_height(self.font_size), QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
        cursor.setBlockFormat(block)
        return cursor

    def _append_plain(self, text, tag):
        # Appending nothing must not end the Markdown run. A `command` / `error`
        # block is flushed again when its `done` flag flips, and that second
        # flush carries an empty delta; tearing the run down there orphaned the
        # reply's pending tail, leaving the model's `**bold**`, `##` and `- `
        # markers on screen as literal characters.
        if not text:
            return
        # Notices and command output keep literal columns, so they end any
        # Markdown run that was streaming above them.
        if self._md_text:
            self._sealed_md_sources.append(self._md_text)
        self._md_text = ""
        self._cancel_live_markdown_timer()
        self._plain_labels = None
        self._inline_scan = None
        self._md_start = None
        self._md_end = None
        self._markdown_stream = None
        cursor = self._cursor_at_end()
        style = QTextCharFormat()
        if tag == "command":
            self._has_styled_plain = True
            style.setFont(chat_font(UI_SIZE, mono=True))
            style.setForeground(theme.color(typography.INK))
        elif tag == "meta":
            self._has_styled_plain = True
            style.setFont(chat_font(UI_SIZE))
            # 与 `add_notice` 同一档：历史回放里的旁注也是内容，不是行元数据。
            style.setForeground(theme.token_color("ink_soft"))
        else:
            style.setFont(self._body_font())
            style.setForeground(theme.color(typography.INK))
        cursor.insertText(text, style)
        self.body.setTextCursor(cursor)

    def _plain_stream_format(self, *, code=False):
        style = QTextCharFormat()
        style.setFont(chat_font(self.font_size, mono=code, family=self.font_family))
        # 用户消息里代码片段也跟随主题墨色：底框已经去掉，code_ink 是给
        # 代码卡片（自带深/浅底）用的，压在画布上反而与正文对不齐。
        if code and self.role != "user":
            style.setForeground(theme.token_color("code_ink"))
        else:
            style.setForeground(theme.color(typography.INK))
        style.setFontFixedPitch(code)
        return style

    def seal_before_tool(self, *, at=None):
        if self._body is None and self._dehydrated:
            if not (self._dehydrated_plain or self._dehydrated_md_text).strip():
                return
            self.ensure_hydrated()
        pending_full = getattr(self, '_pending_seal_text', None)
        self._pending_seal_text = None
        if not self.body.toPlainText().strip() and not (pending_full and pending_full.strip()):
            return
        self._append_markdown("", done=True)
        document = self.body.document().clone()
        text = self.body.toPlainText()
        if pending_full and len(pending_full) > len(text):
            from codepulse.history_window import ASSISTANT_PREVIEW_CHARS
            if len(pending_full) > ASSISTANT_PREVIEW_CHARS:
                panel = self.add_activity()
                panel.seal_run(pending_full, preview_limit=panel._runs_visible_length + ASSISTANT_PREVIEW_CHARS, at=at)
            else:
                self.add_activity().seal_run(text, document=document, at=at)
        else:
            self.add_activity().seal_run(text, document=document, at=at)
        self.reset_body(keep_stream=True)
        self.body.hide()

    def add_activity(self, started=None):
        if self.activity is None:
            from codepulse.desktop.theme.desktop_scaling import controller as scaling_controller

            scaling = scaling_controller()
            hold_scaling = bool(scaling is not None and not getattr(scaling, "_holds", 0))
            if hold_scaling:
                scaling.hold()
            try:
                self.activity = ActivityPanel(started, self.column)
                self.activity._stream_owner = self
                self.activity.set_show_elapsed(self._show_elapsed)
                self.activity.changed.connect(self._refresh_content_width)
                self.activity.changed.connect(self._refresh_footer)
                self.activity.elapsedChanged.connect(self._refresh_footer)
                self.activity.elapsedChanged.connect(self._refresh_content_width)
                # Live elapsed time and completion controls sit above the reply;
                # the phase spinner stays in its stable footer slot.
                self.activity.layout().removeWidget(self.activity.header)
                self.column_layout.insertWidget(0, self.activity.header)
                self.activity.layout().removeWidget(self.activity.phase_label)
                self.footer_slot.layout().addWidget(self.activity.phase_label)
                self.activity._refresh_summary(not self.activity.process_content.isHidden())
                self.column_layout.insertWidget(1, self.activity)
                self.activity.hide()
            finally:
                if hold_scaling:
                    scaling.release(None)
                    for widget in (
                        getattr(self.activity, "header", None),
                        self.activity,
                        getattr(self.activity, "phase_label", None),
                    ):
                        if widget is not None:
                            scaling.refresh_subtree(widget, fonts=True)
            self._refresh_footer()
            if self._available_width and not self.defer_width:
                self.set_width(self._available_width)
        return self.activity

    def _artifact_slot(self):
        """产物卡片排在回复正文之后、失败卡片与页脚之前：成果是这条回复的落点。"""
        if hasattr(self, 'failure_card'):
            index = self.column_layout.indexOf(self.failure_card)
            if index >= 0:
                return index
        return self.column_layout.indexOf(self.footer_slot)

    def _artifact_panel(self):
        """产物区惰性建：没有交付物连容器都不建。"""
        if self.artifacts is None:
            from codepulse.desktop.workspace.desktop_artifacts import ArtifactPanel
            self.artifacts = ArtifactPanel(self.column)
            self.artifacts.root = self.artifact_root
            # 产物是用户要的成果，排在正文之后（对话最后），不插在回复上方。
            self.column_layout.insertWidget(self._artifact_slot(), self.artifacts)
            self.artifacts.changed.connect(self.changed)
        return self.artifacts

    def _tail_slot(self):
        """正文之后的普通尾卡（已编辑 N 个文件）落在产物卡片之前。"""
        if self.artifacts is not None and self.column_layout.indexOf(self.artifacts) >= 0:
            return self.column_layout.indexOf(self.artifacts)
        return self._artifact_slot()

    def _defer_artifact(self, path, note='', snapshot=None, summary=''):
        """本轮还在跑：交付物先记账，收尾时一次落屏。

        卡片落在页脚正上方，是这条回复的「落点」。运行中就把它建出来，用户
        看到的画面是「正文结束 → 成品卡片 → 正在准备工具调用…」——成品像是
        已经定稿，底下却还挂着进行中的阶段行，分不清任务到底跑完没有。
        """
        if snapshot is not None:
            self._deferred_artifact_snapshots[path] = snapshot
        if summary:
            self._deferred_artifact_summaries[path] = summary
        for index, (known, old_note) in enumerate(self._deferred_artifacts):
            if known == path:
                self._deferred_artifacts[index] = (known, note or old_note)
                return
        self._deferred_artifacts.append((path, note))

    def note_artifact(self, path, note=''):
        """后续校验只更新已有产物（卡片或待建条目），绝不新造一个。

        返回是否命中：命中说明这条路径确实由本行交付过。
        """
        if self.artifacts is not None and path in self.artifacts.paths:
            self.artifacts.add_path(path, note, root=self.artifact_root)
            return True
        for index, (known, old_note) in enumerate(self._deferred_artifacts):
            if known == path:
                self._deferred_artifacts[index] = (known, note or old_note)
                return True
        return False

    def reveal_artifacts(self):
        """本轮结束：把攒下的交付物一次性建卡。

        正常结束、被用户停止、出错都算「这一轮过去了」——文件确实交付过，
        这时不亮卡片，用户就再也找不到入口了。
        """
        entries, self._deferred_artifacts = self._deferred_artifacts, []
        snapshots, self._deferred_artifact_snapshots = self._deferred_artifact_snapshots, {}
        summaries, self._deferred_artifact_summaries = self._deferred_artifact_summaries, {}
        if not entries:
            return
        panel = self._artifact_panel()
        panel.show()
        for path, note in entries:
            panel.add_path(
                path, note, snapshot=snapshots.get(path),
                summary=summaries.get(path, ''), root=self.artifact_root,
            )
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()

    def observe_artifact(self, event):
        from codepulse.artifacts import validation_updates
        from codepulse.desktop.workspace.desktop_artifacts import (
            artifact_note, event_artifact, event_artifact_snapshot, event_artifact_summary,
        )
        if self.role == 'assistant' and event.phase == ToolPhase.END and event.result is not None:
            updates = validation_updates(event.name, event.arguments, event.result.content, self.artifact_root)
            for update in updates:
                owner = getattr(self, 'artifact_transcript', None)
                for row in reversed(owner.messages if owner is not None else [self]):
                    if row.note_artifact(*update):
                        break
            if updates:
                return
        path = event_artifact(event, self.artifact_root)
        if self.role != 'assistant' or path is None:
            return
        snapshot = event_artifact_snapshot(event)
        summary = event_artifact_summary(event)
        if self._generating:
            # 本轮的成品要等这一轮说完再出现，见 `reveal_artifacts`。
            self._defer_artifact(path, artifact_note(event), snapshot=snapshot, summary=summary)
            return
        self._artifact_panel().add_path(
            path, artifact_note(event), snapshot=snapshot, summary=summary, root=self.artifact_root,
        )

    def set_artifacts(self, entries):
        """用已存下的 (路径, 标注[, 快照[, 简介]]) 重建产物区。

        定时任务的历史执行没有实时事件流：路径是跟着执行记录一起存下来的，
        但卡片必须是同一个组件，用户在这两处看到的东西才一致。
        """
        from codepulse.artifacts import resolve_artifact_source
        normalized = []
        for item in entries:
            if len(item) >= 4:
                path, note, snapshot, summary = Path(item[0]), item[1], item[2], item[3]
            elif len(item) >= 3:
                path, note, snapshot, summary = Path(item[0]), item[1], item[2], ''
            else:
                path, note, snapshot, summary = Path(item[0]), item[1], None, ''
            effective, _ = resolve_artifact_source(path, snapshot)
            if effective.is_file():
                normalized.append((path, note, snapshot, summary))
        if self.artifacts is not None:
            self.artifacts.reset()
        if not normalized:
            if self.artifacts is not None:
                self.artifacts.hide()
            return
        self._artifact_panel().show()
        for path, note, snapshot, summary in normalized:
            self.artifacts.add_path(path, note, snapshot=snapshot, summary=summary, root=self.artifact_root)

    def _capture_turn_summary_snapshot(self, card, files):
        from codepulse.desktop.workspace.desktop_workspace_data import read_change_text

        card.turn_unreadable = set()
        host = self.window()
        history = getattr(host, "file_history", None)
        snapshots = list(getattr(history, "snapshots", ())) if history is not None else []
        if snapshots:
            card.checkpoint_index = len(snapshots) - 1
            card.turn_backups = dict(getattr(snapshots[-1], "backups", None) or {})
        project = getattr(host, "project", None)
        if not project:
            return
        root = Path(project).resolve()
        after = {}
        for name, _added, _removed in files or ():
            raw = str(name or "")
            if not raw:
                continue
            candidate = Path(raw)
            rel_key = raw
            try:
                resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
                if resolved.is_relative_to(root):
                    rel_key = str(resolved.relative_to(root))
                    target = resolved
                else:
                    target = root / raw
            except (OSError, ValueError):
                target = root / raw
            if rel_key in after:
                continue
            try:
                if not target.is_relative_to(root) or target.resolve() != target:
                    raise ValueError("路径超出工作区")
                after[rel_key] = read_change_text(target)
            except FileNotFoundError:
                after[rel_key] = None
            except (OSError, ValueError):
                card.turn_unreadable.add(rel_key)
        card.turn_after = after

    def _emit_undo_card(self, card):
        transcript = getattr(self, "artifact_transcript", None)
        if transcript is not None:
            transcript._requested_undo_card = card
        self.undoRequested.emit()

    def _emit_diff_card(self, card, files):
        transcript = getattr(self, "artifact_transcript", None)
        if transcript is not None:
            transcript._requested_diff_card = card
        self.diffRequested.emit(files)

    def add_change_summary(self, files):
        """Append the post-turn 已编辑 N 个文件 card below the answer."""
        card = TurnSummaryCard(files, self.column)
        self._capture_turn_summary_snapshot(card, files)
        card.changed.connect(self.changed)
        card.undoRequested.connect(lambda c=card: self._emit_undo_card(c))
        card.diffRequested.connect(lambda f, c=card: self._emit_diff_card(c, f))
        self.column_layout.insertWidget(self._tail_slot(), card)
        self.summary_card = card
        card.show()
        if self._available_width and not self.defer_width:
            self.set_width(self._available_width)
        self.changed.emit()
        return card




_TRANSCRIPT_EXPORTS = frozenset({
    "ChatTranscript",
    "TranscriptBuilder",
    "TranscriptEdgeFade",
    "TranscriptStage",
    "TranscriptViewport",
    "_StagedTranscriptPage",
    "paint_transcript_ground",
})


def __getattr__(name: str):
    if name in _TRANSCRIPT_EXPORTS:
        from codepulse.desktop.chat import desktop_transcript

        return getattr(desktop_transcript, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
