"""ToolRecord, ProcessSummary, ActivityDisclosure, and ActivityThought widgets for :mod:`desktop_activity`."""
from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush, QFont, QFontMetrics, QFontMetricsF,
    QLinearGradient, QPainter, QPen, QTextCursor,
)
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

# 行数增减估算与终端版共用（终端也要在工具行 / 回合汇总里显示 +A -D）；
# 放在独立模块避免终端为了一个纯函数把 PySide6 拖进来。
from codepulse.editstat import EDIT_TOOLS, edit_stats
from codepulse.failure_visibility import (
    failure_presentation,
    failure_state,
)
from codepulse.desktop.desktop_tools import (
    code_reason, failure_reason, quiet_tool_activity,
    tool_activity_title, tool_display, tool_icon, tool_row_summary, tool_summary,
)
from codepulse.toolnames import canonical_tool_name
from codepulse.desktop.workspace.desktop_diff import DiffStatsLabel
from codepulse.desktop.chat.desktop_stream import ReasoningMarkdown
from codepulse.desktop.theme.desktop_scaling import ABSOLUTE_TEXT
from codepulse.desktop.theme.desktop_scrollbars import ReasoningScrollBar
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme import desktop_ui as ui
from codepulse.glass.editors import (
    ChatLineEdit as ChatLineEdit,
    ChatPlainTextEdit,
    TextContextPopup as TextContextPopup,
    editors_with_selection as editors_with_selection,
    open_text_context_popup as open_text_context_popup,
)
from codepulse.desktop.chat.desktop_chat_code import (
    CODE_COLORS as CODE_COLORS,
    CODE_KEYWORDS as CODE_KEYWORDS,
    CODE_TOKEN_RE as CODE_TOKEN_RE,
    chat_font,
)
from codepulse.desktop.chat.desktop_chat_navigator import (
    NAV_CARD_WIDTH as NAV_CARD_WIDTH,
    NAV_RAIL_EDGE_GAP as NAV_RAIL_EDGE_GAP,
    NAV_SUMMARY_MAX_LINES as NAV_SUMMARY_MAX_LINES,
    MessageNavigator as MessageNavigator,
    _navigation_text as _navigation_text,
)


from codepulse.desktop.chat.desktop_chat import ChatTextBrowser


from codepulse.desktop.chat.desktop_activity_items import (
    ContentHitButton,
    _row_optical_center_y,
    _row_optical_metrics,
    RowTitle,
    weather_card,
    search_card,
    ToolGlyph,
    paint_activity_row_pill,
)

def _is_absolute_path(path: str) -> bool:
    return bool(
        path.startswith(("/", "\\\\"))
        or (len(path) >= 3 and path[1] == ":" and path[2] in ("\\", "/"))
    )


def _short_read_path(raw_path: str) -> str:
    if _is_absolute_path(raw_path):
        return raw_path.replace("\\", "/").rsplit("/", 1)[-1] or raw_path
    return raw_path


def read_scope_label(arguments: dict) -> str:
    """Format a compact line-range or mode label for a ``read`` call."""
    if not arguments:
        return ""
    if arguments.get("outline"):
        return "结构大纲"
    if arguments.get("count_rows"):
        return "行数统计"
    stat = arguments.get("stat")
    column = arguments.get("column")
    if stat and column:
        return f"{column} ({stat})"
    offset = arguments.get("offset")
    if offset is None:
        offset = arguments.get("start_line")
    limit = arguments.get("limit")
    has_offset = isinstance(offset, int) and not isinstance(offset, bool) and offset > 0
    has_limit = isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
    if not has_offset and not has_limit:
        return ""
    start = offset if has_offset else 1
    if has_limit:
        end = start + limit - 1
        return f"L{start}" if limit == 1 else f"L{start}–{end}"
    return f"L{start}+"


def format_read_summary(arguments: dict) -> tuple[str, str, str]:
    """Return ``(summary_text, display_path, raw_path)`` for a ``read`` row."""
    raw_path = str(arguments.get("path") or arguments.get("file_path") or "")
    display_path = _short_read_path(raw_path) if raw_path else ""
    scope = read_scope_label(arguments)
    if display_path and scope:
        return f"{display_path} · {scope}", display_path, raw_path
    return display_path or scope, display_path, raw_path


class ToolRecord(QFrame):
    changed = Signal()

    def __init__(self, event, parent=None):
        super().__init__(parent)
        self.tool_id, self.name = event.tool_id, canonical_tool_name(event.name)
        self.arguments = {}
        self.output = ""
        self.source_count = None
        self._deferred_content = None
        self.state = "requested"
        self.failed = False
        self.quiet_failure = False
        self._recovered_failure = False
        self._resolved_retry = False
        # 本段被插话切断时置真：结果会跟在下一条消息里，这里不再冒充「正在执行」。
        self._frozen = False
        self.result = None
        self._duration_ms = None
        self.execution_status = ''
        self._failure_reason_output = None
        self._failure_reason = ''
        # 只读尝试的失败默认不占行，折进过程区末尾的一行计数；用户点开才露出来。
        self._quiet_activity = False
        self._aggregated = False
        self.in_batch = False
        self.in_sub_group = False
        self._grouped = False
        self._group_revealed = False
        self.revealed = False
        self.user_toggled = False
        self.added = 0
        self.removed = 0
        self._stats_deferred = False
        self._card = None
        self._card_dirty = True
        self._card_output = ""
        self._formatted_args_src = None
        self._formatted_args_text = None
        self._last_run_output_src = None
        self._last_run_output_text = None
        self._last_card_signature = None
        self._last_card_sync_at = 0.0
        self._card_sync_timer = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        # ToolGlyph(18) + spacing(2) + RowTitle.TEXT_LEFT(6) == 26，文字左对齐不变，
        # 同时给 RowTitle 悬停底框留出左侧内边距。
        header.setSpacing(max(0, 8 - RowTitle.TEXT_LEFT))
        self.setObjectName('streamToolRow')
        theme.style_widget(self, 'QFrame#streamToolRow { border:0; background:transparent; }')
        # One quiet icon and sentence; details open below the chronological row.
        # 只保留一枚矢量图标：早前这里还会再叠一个 emoji（🌐/☀），
        # 两个图标并排且基线不齐，是最刺眼的一处。
        self.dot = ToolGlyph(self)
        header.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.toggle = RowTitle(self)
        self.toggle.setCheckable(True)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.toggled.connect(self._toggle)
        self.toggle.clicked.connect(self._user_toggle)
        self.toggle.fileActivated.connect(self._open_edited_file)
        header.addWidget(self.toggle, 1, Qt.AlignmentFlag.AlignVCenter)
        self._sync_glyph_alignment()
        self.stats = DiffStatsLabel()
        self.stats.setTextFormat(Qt.TextFormat.PlainText)
        theme.style_widget(self.stats, "background:transparent; border:none; color:@muted; font-size:13px;")
        self.stats.hide()
        self.toggle.set_suffix(self.stats)
        layout.addLayout(header)
        self.details = QFrame()
        self.details.setObjectName("streamToolDetail")
        theme.style_widget(self.details,
            "QFrame#streamToolDetail { background:transparent; border:0; }")
        detail = self._detail_layout = QVBoxLayout(self.details)
        detail.setContentsMargins(14, 10, 14, 10)
        detail.setSpacing(6)
        detail.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.kind = QLabel(tool_display(self.name)[1])
        if self.kind.isVisible():
            self.kind.hide()
        theme.style_widget(self.kind, "background:transparent; border:none; color:@muted; font-size:13px;")
        header.addWidget(self.kind, 0)
        header.addStretch()
        # Retain the diagnostic buffer for internal consumers, outside the UI.
        # 该缓冲区在界面中始终隐藏（展示走可读卡片），改为首次访问 `.content` 时
        # 懒创建 ChatPlainTextEdit，避免每条工具记录白建编辑器、QTextDocument 与双滚动条。
        self._content = None
        self._content_text = ""
        self._content_fixed_height = 62
        layout.addWidget(self.details)
        self.details.hide()
        self.update_event(event)

    @property
    def content(self):
        editor = self._content
        if editor is None:
            editor = ChatPlainTextEdit(self)
            editor.setReadOnly(True)
            # Cursor-based streaming must not retain an undo history for tool output.
            editor.setUndoRedoEnabled(False)
            editor.setFont(chat_font(14, mono=True))
            theme.style_widget(editor,
                "background:transparent; border:none; color:@ink_soft;"
                f" font-family:{typography.font_css(mono=True)};"
                f" font-weight:{typography.font_weight(mono=True)}; font-size:14px;")
            editor.viewport().setAutoFillBackground(False)
            editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            editor.hide()
            if self._content_text:
                editor.setPlainText(self._content_text)
            editor.setFixedHeight(self._content_fixed_height)
            self._content = editor
        return editor

    @content.setter
    def content(self, value):
        self._content = value

    def plain_text(self) -> str:
        if self._content is not None:
            return self._content.toPlainText()
        return self._content_text

    def _replace_content_text(self, old: str, new: str) -> None:
        if self._content is not None:
            self._content.setPlainText(self._content.toPlainText().replace(old, new))
        self._content_text = self._content_text.replace(old, new)
        if getattr(self, "_last_content", None) is not None:
            self._last_content = self._last_content.replace(old, new)

    def _sync_glyph_alignment(self):
        toggle = getattr(self, 'toggle', None)
        if toggle is None:
            return
        height = toggle.height()
        self.dot.set_row_alignment(height, _row_optical_center_y(toggle.verb_font, height))

    def _toggle(self, checked):
        with ui.disclosure_batch(self, anchor=self.toggle, expanding=bool(checked)):
            if checked and self._stats_deferred:
                self.added, self.removed = edit_stats(self.name, self.arguments)
                self._stats_deferred = False
            if checked and self._deferred_content is not None:
                output = self._deferred_content
                self._deferred_content = None
                # _set_content 结尾已经同步过卡片，这里不再重复构建。
                self._set_content(self._format_arguments(), output)
            else:
                self._sync_card()
            self.details.setVisible(checked)
            self._render_title()
            self.changed.emit()

    def _user_toggle(self):
        self.user_toggled = True

    def _open_edited_file(self, name):
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact, workspace_for
        workspace = workspace_for(self)
        if workspace is None:
            return
        path = Path(name).expanduser()
        if not path.is_absolute():
            path = Path(workspace.host.project) / path
        open_artifact(self, path)

    def summary(self):
        return tool_summary(self.arguments)

    def failure_reason(self):
        if not self.failed or self.state not in {'failed', 'notice', 'uncertain'}:
            return ''
        # 结果码自带一句合格的原因时用它：正文是写给模型的长句（「已按用户最新
        # 补充中止此步骤：执行被中断…」），塞进折叠行标题会把一整段话挤进去。
        short = code_reason(getattr(self.result, 'code', '') or '')
        if short:
            return short
        # Resize, hover and folding redraw the title; decode each result once.
        if self._failure_reason_output is not self.output:
            self._failure_reason_output = self.output
            self._failure_reason = failure_reason(self.output)
        return self._failure_reason

    @staticmethod
    def _arguments_are_large(arguments):
        """Stop inspecting nested arguments once their display budget is spent."""
        pending = [arguments]
        budget = 30_000
        while pending and budget > 0:
            value = pending.pop()
            if isinstance(value, str):
                budget -= len(value)
            elif isinstance(value, dict):
                budget -= len(value)
                if len(value) > 1000:
                    return True
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                budget -= len(value)
                if len(value) > 1000:
                    return True
                pending.extend(value)
            else:
                budget -= 32
        return budget <= 0

    def _format_arguments(self):
        args = self.arguments
        cached_text = getattr(self, "_formatted_args_text", None)
        if cached_text is not None and getattr(self, "_formatted_args_src", None) is args:
            return cached_text
        command = args.get("command")
        text = "$ "+str(command) if command is not None else json.dumps(args, ensure_ascii=False, indent=2) if args else "等待工具参数…"
        self._formatted_args_src = args
        self._formatted_args_text = text
        return text

    def _render_title(self):
        # Tool state changes here; RowTitle handles clipping on resize itself.
        # Rebuilding this row on every divider move repolishes all tool icons.
        activity_name = getattr(self, 'activity_name', self.name)
        symbol = tool_icon(activity_name)
        if self.in_batch:
            symbol = {'read': 'search', 'run': 'command_line', 'edit': 'tool_edit',
                      'write': 'tool_edit', 'apply_patch': 'tool_edit', 'shell': 'command_line'}.get(activity_name, symbol)
        # 只淡化已知的尝试结果。保留执行状态供详情、重试保护和最终摘要使用。
        attempt = self.failed and (self.name, getattr(self.result, 'code', '')) in {
            ('edit', 'match_count'), ('run', 'nonzero_exit'),
        }
        self.dot.set_symbol(
            symbol,
            'danger' if self.failed and not (attempt or self.quiet_failure or self._resolved_retry) else 'activity_ink',
        )
        # 执行中让图标自己呼吸，替代原来"一行蓝点 + 静态图标"的双重状态提示。
        # 被切断的段落（seal）不再呼吸：它已经交出去了，动画留在原地就是假活。
        self.dot.set_pulsing(self.state in {"requested", "start", "waiting"} and not self._frozen)
        if self.kind.isVisible():
            self.kind.hide()
        if self.in_batch and self.name in {'run', 'shell'}:
            self.toggle.set_mono_arguments(True)
        else:
            self.toggle.set_mono_arguments(False)
        reason = '' if attempt else self.failure_reason()
        title = '尝试' + tool_display(self.name)[0] if attempt else tool_activity_title(self.name, self.state, reason)
        if self.in_batch and self.state == 'end' and not self.failed:
            duration_ms = getattr(self, '_duration_ms', None)
            if self.name == 'run' and duration_ms is not None and duration_ms >= 1000:
                from codepulse.desktop.chat.desktop_stream_widgets import span_text
                title = f'已在 {span_text(duration_ms / 1000)} 内运行'
            else:
                title = {'read': '已读取', 'run': '已运行', 'edit': '已编辑', 'write': '已写入'}.get(self.name, title)
        elif self.in_batch and attempt and self.name == 'run' and self.exit_code:
            title = f'已运行 · 退出码 {self.exit_code}'
        summary, summary_hover = tool_row_summary(self.name, self.arguments)
        raw_path = str(self.arguments.get('path') or self.arguments.get('file_path') or '')
        file_path = str(self.arguments.get('path') or '') if self.name in EDIT_TOOLS else ''
        display_path = raw_path
        if self.name == 'read':
            read_summary, display_path, raw_path = format_read_summary(self.arguments)
            if read_summary:
                summary = read_summary
        hover_path = (
            raw_path
            if (file_path or (self.name in {'read', 'validate_file', 'read_media'} and raw_path and raw_path != display_path))
            else summary_hover
        )
        if file_path:
            summary = file_path.replace('\\', '/').rsplit('/', 1)[-1]
        if self.name in EDIT_TOOLS and self.state == 'end' and self.toggle.isChecked():
            title, summary, file_path, hover_path = '已编辑的文件', '', '', ''
        # Keep each operation identifiable in the timeline without opening its
        # arguments: paths, queries, commands, and locations stay in the row.
        # 动作与参数分成两段画（中间不插「·」），参数由 RowTitle 自己省略。
        if hasattr(self, 'canonical_title') and tool_display(self.name)[1] == '工具':
            title, summary = self.canonical_title, ""
            file_path, hover_path = '', ''
            if self.state in {'failed', 'notice', 'uncertain'}:
                title = {'failed': '执行失败', 'notice': '未完成', 'uncertain': '结果不确定'}[self.state] + ' · ' + title
            if reason:
                title += f' · {reason}'
        if self.quiet_failure and self.name in {'find', 'search', 'discover_tools'}:
            title = '查找提示' if self.name != 'discover_tools' else '工具选择提示'
            if self.result is not None and self.result.code == 'timeout':
                title += ' · 可缩小目录继续查找'
            # Preserve diagnostics in expandable details, not a red error banner.
        if self.exit_code and not self.failed:
            title += f" · 退出码 {self.exit_code}"
        if getattr(self, '_broad_grant', False) and '宽规则放行' not in title:
            title += ' · 宽规则放行'
        self.toggle.set_row_state(title, summary, self.toggle.isChecked(),
                                  file_path=file_path, hover_path=hover_path)
        self.toggle.setAccessibleName(title+(" · "+summary if summary else ""))
        self.toggle.setAccessibleDescription("展开操作详情" if not self.toggle.isChecked() else "收起操作详情")
        self._render_stats()
        quiet = self._recovered_failure or quiet_tool_activity(self.name, self.arguments, self.state, failed=self.failed)
        self._quiet_activity = quiet
        # 只读尝试的普通失败不单独出行：同一个失败在摘要、行、验收记录里各说一遍，
        # 只会把用户想看的结果挤下去。计数与展开入口由 ActivityPanel 统一给。
        self._aggregated = bool(
            not quiet and self.failed and self.result is not None
            and failure_presentation(self.name, self.result.code, self.execution_status) == 'aggregate')
        self._sync_visibility()

    def _sync_visibility(self):
        visible = (
            not self._quiet_activity
            and (not self._aggregated or self.revealed)
            and (not self._grouped or self._group_revealed)
        )
        if visible != (not self.isHidden()) or (
            not visible and not self.testAttribute(Qt.WidgetAttribute.WA_WState_ExplicitShowHide)
        ):
            self.setVisible(visible)

    def set_grouped(self, grouped: bool, *, revealed: bool = False) -> None:
        """由连续同文件读取分组折叠/展开，并缩进子行以体现层级。"""
        grouped = bool(grouped)
        revealed = bool(revealed) if grouped else False
        if self.in_batch:
            left, gap = (0, 2)
        else:
            left, gap = (20 if grouped else 0, 0)
        margins = self.layout().contentsMargins()
        if margins.left() != left or margins.top() != gap or margins.bottom() != gap:
            self.layout().setContentsMargins(left, gap, 0, gap)
        if grouped == self._grouped and revealed == self._group_revealed:
            return
        self._grouped = grouped
        self._group_revealed = revealed
        self._sync_visibility()

    def set_revealed(self, revealed):
        """用户点了「另有 N 项未成功」：把折起来的这几条露出来（或再收起）。"""
        revealed = bool(revealed)
        if revealed == self.revealed:
            return
        self.revealed = revealed
        self._render_title()

    def _render_stats(self):
        """Keep the line delta immediately after the edited filename."""
        if (self.state != 'end' or self.failed or (not self.added and not self.removed)
                or (self.name in EDIT_TOOLS and self.toggle.isChecked())):
            self.stats.hide()
            self.toggle.set_inline_suffix(False)
            return
        parts = []
        if self.added:
            parts.append(f'+{self.added}')
        if self.removed:
            parts.append(f'-{self.removed}')
        self.stats.setText(" ".join(parts))
        self.stats.setToolTip(f"+{self.added} / -{self.removed} 行")
        self.stats.show()
        self.toggle.set_inline_suffix(True)

    def update_event(self, event):
        if getattr(event, "duration_ms", None) is not None:
            self._duration_ms = float(event.duration_ms)
            self.toggle.setToolTip(f"执行耗时 {event.duration_ms:.0f} ms")
        prev_sig = (self.state, self.failed, self.quiet_failure, self.arguments)
        if event.arguments:
            self.arguments = event.arguments
            self._formatted_args_src = None
            self._formatted_args_text = None
        self.state = event.phase.value
        result = event.result
        self.result = result
        self.exit_code = None
        if self.name == 'run' and result is not None:
            from codepulse.turn_presentation import command_exit
            self.exit_code = command_exit(result.content)
        self.execution_status = event.execution_status
        if event.approval_status:
            if event.approval_status == 'legacy_broad_rule':
                self._broad_grant = True
            self.state = {
                'awaiting_approval': 'waiting',
                'approved': 'start',
                'allow_once': 'start',
                'allow_session': 'start',
                'allow_always': 'start',
                'reuse': 'start',
                'legacy_broad_rule': 'start',
                'denied': 'notice',
                'expired': 'notice',
                'unavailable': 'notice',
            }.get(event.approval_status, self.state)
        self.failed = result is not None and result.is_error
        self.quiet_failure = False
        if result is not None:
            self.output = result.content
            state = failure_state(result.is_error, result.code, self.execution_status, tool_name=self.name)
            self.quiet_failure = state == 'notice'
            self.state = state
            # Counting line breaks is cheap even for large files. Keep collapsed
            # historical rows identical to the live row; defer only the details.
            self._stats_deferred = False
            self.added, self.removed = edit_stats(self.name, self.arguments)
        if (self.state, self.failed, self.quiet_failure, self.arguments) != prev_sig:
            self._card_dirty = True
        output = self.output if result is not None else (self.output or "等待执行结果…")
        if not self.toggle.isChecked() and (len(output) > 30_000 or self._arguments_are_large(self.arguments)):
            # Restored tool details are collapsed. Avoid parsing and laying out
            # a huge result until the reader opens this particular record.
            self._deferred_content = output
            self._content_text = "内容较长，展开后加载"
            self._content_fixed_height = 62
            self._last_content = None
            if self._content is not None:
                self._content.setPlainText(self._content_text)
                self._content.setFixedHeight(62)
        else:
            self._deferred_content = None
            self._set_content(self._format_arguments(), output)
        self._render_title()
        if not self.isHidden() or prev_sig[0] != self.state or prev_sig[1] != self.failed:
            self.changed.emit()

    def freeze(self):
        """本段被切断：停掉"正在执行"的动效，但不给这条记录判结局。

        切断可能落在工具真还在跑的那一帧（长命令、等授权），此时它既没有结果
        也不该有结局——写成 failed 是假失败。只把脉冲停掉，标题保持原样。
        """
        if self._frozen:
            return
        self._frozen = True
        self._render_title()

    def _set_content(self, arguments, output):
        looks_json = output != "等待执行结果…" and output.lstrip().startswith("{")
        if self.name == "generate_video" and looks_json:
            try:
                data = json.loads(output)
                if isinstance(data, dict) and data.get("status") == "ok":
                    duration = data.get('duration_seconds')
                    timing = f" · {duration:g} 秒" if type(duration) in (int, float) else ""
                    output = (f"视频已保存：{data.get('path', '')}\n"
                              f"格式：{str(data.get('format', '')).upper()} · {data.get('bytes', 0) / 1_000_000:.1f} MB{timing}\n"
                              "可点击视频产物卡片预览，或打开所在文件夹。")
            except (ValueError, TypeError):
                pass
        if self.name == "generate_image" and looks_json:
            try:
                data = json.loads(output)
                if isinstance(data, dict) and data.get("status") == "ok":
                    output = (f"图片已保存：{data.get('path', '')}\n"
                              f"尺寸：{data.get('width', '')} × {data.get('height', '')}\n"
                              f"生图模型：{data.get('model', '')}\n"
                              "可在右侧文件预览中查看，并在页面中引用此素材。")
            except (ValueError, TypeError):
                pass
        if self.name == "get_weather" and looks_json:
            try:
                data = json.loads(output)
                if isinstance(data, dict) and data.get("status") == "ok":
                    output = str(data.get("地点", ""))+"\n\n"+"\n".join(
                        f"{day.get('日期', '')}  {day.get('天气', '')}  "
                        f"{day.get('最低气温°C', '—')}–{day.get('最高气温°C', '—')} °C  "
                        f"降水概率 {day.get('降水概率%', '—')}%" for day in data.get("未来7天", []) if isinstance(day, dict))
                    output += "\n\n"+"\n".join(str(item.get('url', '')) for item in data.get('sources', []) if isinstance(item, dict))
            except (ValueError, TypeError):
                pass
        if self.name in {"web_search", "web_fetch"} and looks_json:
            try:
                data = json.loads(output)
                if isinstance(data, dict) and isinstance(data.get("results"), list):
                    results = data["results"]
                    self.source_count = len(results)
                    self.kind.setText(f"{len(results)} 个来源")
                    output = f"{data.get('provider', '')} · 检索于 {data.get('retrieved_at', '')}\n\n" + "\n\n".join(
                        f"{index}. {item.get('title', '')}\n{item.get('url', '')}\n{item.get('snippet', '')}"
                        + (f"\n来源日期：{item['published_at']}" if item.get('published_at') else "")
                        for index, item in enumerate(results, 1) if isinstance(item, dict))
                    if data.get('attempts'):
                        labels = {'matched':'找到相关结果','irrelevant':'结果不相关，已过滤','empty':'无可用结果','error':'请求失败','timeout':'超时'}
                        output += '\n\n检索记录：\n'+'\n'.join(
                            f"{item.get('provider', '')} · {item.get('query', '')} · "
                            f"{labels.get(item.get('status'), item.get('status', ''))}"
                            for item in data['attempts'] if isinstance(item, dict))
                    if data.get('status') == 'insufficient_evidence':
                        output += '\n\n'+str(data.get('message', ''))
                    if data.get('sources'):
                        output += '\n\n已自动读取正文：\n'+'\n'.join(
                            f"{item.get('url', '')} · {len(str(item.get('excerpt', '')))} 字"
                            for item in data['sources'] if isinstance(item, dict))
                elif isinstance(data, dict) and "content" in data:
                    output = f"{data.get('title', '')}\n{data.get('url', '')}\n\n{data['content']}"
            except (ValueError, TypeError):
                pass
        if self.name == "run" and looks_json:
            cached_src = getattr(self, "_last_run_output_src", None)
            if cached_src is not None and output == cached_src:
                output = getattr(self, "_last_run_output_text", output)
            else:
                raw_output = output
                try:
                    shell = json.loads(output)
                    if isinstance(shell, dict) and "stdout" in shell:
                        output = str(shell.get("stdout", ""))
                        if shell.get("stderr"):
                            output += "\n"+str(shell["stderr"])
                        output += f"\n退出码：{shell.get('exit_code', '未知')}"
                except (ValueError, TypeError):
                    pass
                self._last_run_output_src = raw_output
                self._last_run_output_text = output
        content = arguments+"\n\n"+output
        if len(content) > 30_000:
            content = content[:30_000]+"\n\n[输出较长，界面显示前 30000 字符]"
        previous = getattr(self, "_last_content", None)
        height = min(180, max(62, (content.count("\n")+1)*21+6))
        self._content_text = content
        self._content_fixed_height = height
        editor = self._content if isinstance(self, ToolRecord) else self.content
        if content != previous:
            if editor is not None:
                if previous is not None and len(content) <= 30_000 and content.startswith(previous):
                    selection = editor.textCursor()
                    anchor, position = selection.anchor(), selection.position()
                    cursor = QTextCursor(editor.document())
                    cursor.movePosition(QTextCursor.MoveOperation.End)
                    cursor.insertText(content[len(previous):])
                    if anchor != position:
                        selection.setPosition(anchor)
                        selection.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
                        editor.setTextCursor(selection)
                else:
                    editor.setPlainText(content)
            self._last_content = content
        if editor is not None:
            editor.setFixedHeight(height)
        # Internal text consumers keep the result; the UI uses readable cards.
        card_output = self.output if self.output else output
        self._card_output = card_output
        sig = (
            self.name,
            getattr(self, "state", None),
            getattr(self, "failed", False),
            getattr(self, "quiet_failure", False),
            getattr(self, "arguments", None),
            card_output,
        )
        if sig != getattr(self, "_last_card_signature", None):
            self._last_card_signature = sig
            self._card_dirty = True
        self._sync_card()

    def _build_card(self, output):
        """Every operation exposes only its readable result view."""
        if self.name in {'browser', 'browser_snapshot', 'open_preview', 'start_preview'}:
            from codepulse.desktop.workspace.desktop_browser_detail import BrowserToolDetail
            card = BrowserToolDetail(self.name, self.arguments, output,
                                     failed=self.failed and not self.quiet_failure,
                                     quiet_failure=self.quiet_failure, state=self.state, parent=self.details)
            card.changed.connect(self.changed)
            return card
        if self.name in EDIT_TOOLS and not self.failed and self.state == 'end':
            from codepulse.desktop.workspace.desktop_edit_preview import FileEditPreview
            return FileEditPreview(self.name, self.arguments, self.details)
        if self.name == 'run':
            from codepulse.desktop.chat.desktop_tool_details import shell_tool_card
            return shell_tool_card(self.arguments, output, failed=self.failed and not self.quiet_failure,
                                   state=self.state, parent=self.details)
        if self.name == 'read' and not self.failed and self.state == 'end':
            from codepulse.desktop.workspace.desktop_file_preview import FileReadPreview
            card = FileReadPreview(self.arguments, output, self.details)
            card.changed.connect(self.changed)
            return card
        try:
            data = json.loads(output)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict) and not self.failed:
            if self.name == "get_weather" and data.get("status") == "ok":
                card = weather_card(data, self.details)
                if card is not None:
                    return card
            if self.name in {"web_search", "web_fetch"} and isinstance(data.get("results"), list):
                card = search_card(data, self.details)
                if card is not None:
                    return card
        from codepulse.desktop.chat.desktop_tool_details import readable_tool_card
        return readable_tool_card(self.arguments, output, failed=self.failed and not self.quiet_failure,
                                  state=self.state, parent=self.details,
                                  compact_result=self.name in {'search', 'find'})

    def _sync_card(self):
        """Build on first opening or changed data; folding keeps the reading state."""
        if not self.toggle.isChecked() or (self._card is not None and not self._card_dirty):
            return
        if self._card is not None and self.state in {"requested", "start", "waiting"}:
            now = time.monotonic()
            elapsed = now - self._last_card_sync_at
            if elapsed < 0.35:
                timer = self._card_sync_timer
                if timer is None:
                    timer = QTimer(self)
                    timer.setSingleShot(True)
                    timer.timeout.connect(self._sync_card)
                    self._card_sync_timer = timer
                if not timer.isActive():
                    timer.start(max(1, int((0.35 - elapsed) * 1000)))
                return
        if self._card_sync_timer is not None and self._card_sync_timer.isActive():
            self._card_sync_timer.stop()
        self._last_card_sync_at = time.monotonic()
        card = self._build_card(self._card_output)
        if card is not None:
            from codepulse.desktop.chat.desktop_tool_style import apply_tool_detail_style
            apply_tool_detail_style(card)
        if self._card is not None:
            self._card.hide()
            self._card.setParent(None)
            self._card.deleteLater()
            self._card = None
        if card is not None:
            self._detail_layout.insertWidget(0, card)
            self._card = card
            card.show()
        self._card_dirty = False
        has_card = card is not None
        self.layout().setAlignment(Qt.AlignmentFlag.AlignTop)
        self._detail_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        margin = 0 if has_card else 14
        self._detail_layout.setContentsMargins(margin, 0 if has_card else 10, margin, 0 if has_card else 10)
        theme.style_widget(self.details, 'QFrame#streamToolDetail { border:0; '
                           + ('background:transparent;' if has_card else
                              'background:@glass_bg; border-radius:10px;') + ' }')
        if self._content is not None:
            self._content.hide()


class ProcessSummary(ui.KeyboardFocusMixin, QPushButton):
    """收尾行：「已完成，用时 N」+ 展开箭头。过程区的展开入口就是它本身。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.expanded = False
        self.has_details = False
        self.always_show_chevron = False
        self.setFont(ui.ui_font(14, 400))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.has_details and (
                self.expanded or self.always_show_chevron
                or self.underMouse() or self.paints_keyboard_focus()):
            fm = QFontMetricsF(self.font())
            text = self.text()
            if text:
                baseline_y = self.height() / 2 + (fm.ascent() - fm.descent()) / 2
                # QPushButton 经样式表绘制的文字视觉中心比 tightBoundingRect 偏低约 1px；
                # 加 1.0px 补偿后箭头中心与中英文混排字形视觉中线齐平。
                center_y = baseline_y + fm.tightBoundingRect(text).center().y() + 1.0
            else:
                center_y = self.height() / 2 + typography.visual_centre_shift(self.font()) + 1.0
            with QPainter(self) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                highlighted = self.isEnabled() and (self.underMouse() or self.paints_keyboard_focus())
                ui.draw_chevron(painter, QPointF(self.width()-11, center_y),
                                size=3.5, color=theme.token_color("ink" if highlighted else "muted"),
                                direction="down" if self.expanded else "right")


class ProcessHeader(QWidget):
    """The persistent completion disclosure, above the collapsible turn.

    收尾行与正文之间只靠留白分隔，不再画横向分隔线：那根线把
    「已完成，用时 Xs」和紧接的回答切成两块互不相干的东西。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)


_THOUGHT_MD_PREFIX_RE = re.compile(r'^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s+)+')
_THOUGHT_MD_MARK_RE = re.compile(r'[*_`~]+')


def format_thought_duration(seconds: float) -> str:
    """Format per-thought elapsed seconds as compact Chinese duration (e.g. '1秒', '14秒', '1分5秒')."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}秒"
    minutes, rem = divmod(total, 60)
    return f"{minutes}分{rem}秒" if rem else f"{minutes}分"


def _clean_thought_line(line: str) -> str:
    cleaned = _THOUGHT_MD_PREFIX_RE.sub('', line.strip())
    cleaned = _THOUGHT_MD_MARK_RE.sub('', cleaned)
    return ' '.join(cleaned.split()).strip()


def opening_thought_preview(text: str, *, max_chars: int = 240) -> str:
    """Flatten the opening of completed reasoning into a single line that elides naturally at row width."""
    if not text:
        return ''
    parts = []
    length = 0
    for raw_line in str(text)[:max_chars * 4].splitlines():
        line = raw_line.strip()
        if not line or line.startswith(('```', '~~~', '---', '***')):
            continue
        cleaned = _clean_thought_line(line)
        if not cleaned:
            continue
        parts.append(cleaned)
        length += len(cleaned) + 1
        if length >= max_chars:
            break
    joined = ' '.join(parts)
    return joined[:max_chars] if len(joined) > max_chars else joined


def live_thought_preview(text: str, *, tail_window: int = 800, max_chars: int = 240) -> str:
    """Extract the latest active reasoning line for single-line live streaming preview."""
    if not text:
        return ''
    chunk = str(text)[-tail_window:]
    for raw_line in reversed(chunk.splitlines()):
        line = raw_line.strip()
        if not line or line.startswith(('```', '~~~', '---', '***')):
            continue
        cleaned = _clean_thought_line(line)
        if cleaned:
            return cleaned[:max_chars] if len(cleaned) > max_chars else cleaned
    return opening_thought_preview(text, max_chars=max_chars)


def summarize_thought_text(text: str, *, max_chars: int = 46) -> str:
    """Extract a crisp 1-line Codex-style heading or first clause from reasoning markdown."""
    for raw_line in str(text or '').splitlines():
        line = raw_line.strip()
        if not line or line.startswith(('```', '~~~', '---', '***')):
            continue
        cleaned = _THOUGHT_MD_PREFIX_RE.sub('', line)
        cleaned = _THOUGHT_MD_MARK_RE.sub('', cleaned)
        cleaned = ' '.join(cleaned.split()).strip('：: ')
        if not cleaned:
            continue
        # Stop at the first clear sentence boundary so the preview stays scannable.
        for sep in ('。', '；', '！', '？', '. '):
            idx = cleaned.find(sep)
            if 4 <= idx <= max_chars:
                cleaned = cleaned[:idx].strip()
                break
        if len(cleaned) > max_chars:
            cleaned = cleaned[:max_chars - 1].rstrip() + '…'
        return cleaned
    return ''


class ActivityDisclosure(ContentHitButton):
    """Single-line disclosure with optional preview and chevron after visible text."""

    CHEVRON_ROOM = 16
    PREVIEW_SEP = ' · '
    INLINE_PREVIEW_GAP = 8
    SWEEP_SECONDS = 1.8

    def __init__(self, parent=None):
        super().__init__(parent)
        self.leading_symbol = None
        # 紧跟标题的小字（这一段用了多久）。不拼进 text()：读屏和测试拿到的
        # 仍是「思考过程」这句，耗时不污染可访问名。
        self.trailing = ''
        # 思考首句摘要（与计时 trailing 分离，不污染 text() 与无耗时契约）。
        self.preview = ''
        # 批次内展开的单行思考样式：左侧柔和计时标签 + 间距 + 右侧正文色单行省略预览。
        self.inline_thought_style = False
        self._shimmer = False
        self._shimmer_started = 0.0
        self._shimmer_timer = None
        self.setCheckable(True)
        self.setProperty(ABSOLUTE_TEXT, True)
        self._lock_label_font = False
        self.setFixedHeight(26)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.label_font = chat_font(13)
        self.label_font.setWeight(QFont.Weight.Medium)
        self.label_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self.setFont(self.label_font)
        theme.style_widget(
            self,
            "QPushButton { background:transparent; border:0; padding:0; color:@muted; text-align:left;"
            f" font-family:{typography.font_css()}; font-size:13px; font-weight:500; }}",
        )
        self.ensurePolished()

    def sizeHint(self):
        hint = super().sizeHint()
        return QSize(hint.width(), max(self.height(), hint.height()))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            if (not getattr(self, "_lock_label_font", False)
                    and hasattr(self, "label_font")
                    and self.font() != self.label_font):
                self.label_font = self.font()
                self.update()

    def _text_left(self):
        # A trailing chevron leaves no leading slot. Only actual icons need one.
        return 26 if self.leading_symbol else 0

    def _display_text(self):
        room = self.width()-self._text_left()-self.CHEVRON_ROOM-4
        if self.trailing:
            room -= QFontMetrics(self.label_font).horizontalAdvance(self.trailing)+20
        return QFontMetrics(self.label_font).elidedText(self.text(), Qt.TextElideMode.ElideRight, max(0, room))

    def _preview_font(self):
        font = QFont(self.label_font)
        font.setWeight(QFont.Weight.Normal)
        return font

    def _display_preview(self, text_width: int) -> str:
        if not self.preview:
            return ''
        gap = self.INLINE_PREVIEW_GAP if self.inline_thought_style else 0
        avail = self.width() - self._text_left() - text_width - gap - self.CHEVRON_ROOM - 4
        if self.trailing:
            avail -= QFontMetrics(self.label_font).horizontalAdvance(self.trailing) + 20
        if avail <= 24:
            return ''
        source = self.preview if self.inline_thought_style else (self.PREVIEW_SEP + self.preview)
        return QFontMetrics(self._preview_font()).elidedText(
            source, Qt.TextElideMode.ElideRight, avail,
        )

    def set_trailing(self, text):
        text = text or ''
        if text != self.trailing:
            self.trailing = text
            self.update()

    def set_preview(self, text):
        text = (text or '').strip()
        if text != self.preview:
            self.preview = text
            self.update()

    def set_shimmer(self, active: bool):
        active = bool(active)
        if active == self._shimmer:
            if active and self.isVisible() and self._shimmer_timer is not None and not self._shimmer_timer.isActive():
                self._shimmer_timer.start()
            return
        self._shimmer = active
        if active:
            now = time.monotonic()
            stopped_at = getattr(self, '_shimmer_stopped_at', 0.0)
            if not getattr(self, '_shimmer_started', 0.0) or (stopped_at and (now - stopped_at) > 2.5):
                self._shimmer_started = now
            if self._shimmer_timer is None:
                self._shimmer_timer = QTimer(self)
                self._shimmer_timer.setTimerType(Qt.TimerType.CoarseTimer)
                self._shimmer_timer.setInterval(33)
                self._shimmer_timer.timeout.connect(self._tick_shimmer)
            if self.isVisible():
                self._shimmer_timer.start()
        else:
            self._shimmer_stopped_at = time.monotonic()
            if self._shimmer_timer is not None:
                self._shimmer_timer.stop()
        self.update()

    def _tick_shimmer(self):
        win = self.window()
        if win is not None and win is not self and win.isMinimized():
            return
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._shimmer and self._shimmer_timer is not None and not self._shimmer_timer.isActive():
            self._shimmer_timer.start()

    def hideEvent(self, event):
        if self._shimmer_timer is not None:
            self._shimmer_timer.stop()
        super().hideEvent(event)

    def _trailing_rect(self):
        metrics = QFontMetrics(self.label_font)
        text_w = metrics.horizontalAdvance(self._display_text())
        preview = self._display_preview(text_w)
        gap = self.INLINE_PREVIEW_GAP if (self.inline_thought_style and preview) else 0
        preview_w = (gap + QFontMetrics(self._preview_font()).horizontalAdvance(preview)) if preview else 0
        left = self._text_left() + text_w + preview_w + 20
        return QRect(left, 0, max(0, self.width()-left-self.CHEVRON_ROOM-4), self.height())

    def _content_end(self):
        metrics = QFontMetrics(self.label_font)
        text_w = metrics.horizontalAdvance(self._display_text())
        end = self._text_left() + text_w
        preview = self._display_preview(text_w)
        if preview:
            if self.inline_thought_style:
                end += self.INLINE_PREVIEW_GAP
            end += QFontMetrics(self._preview_font()).horizontalAdvance(preview)
        if self.trailing:
            end += 20+metrics.horizontalAdvance(self.trailing)
        return end

    def interactive_rect(self):
        return QRect(0, 0, min(self.width(), self._content_end()+self.CHEVRON_ROOM), self.height())

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            hover = self._content_hover or self.paints_keyboard_focus()
            if self.inline_thought_style:
                ink = theme.token_color('ink_soft' if hover else 'activity_ink')
                preview_ink = theme.token_color('ink_soft' if hover else 'activity_ink')
            else:
                idle = 'faint' if self.property('batchDisclosure') and not theme.is_dark() else 'activity_ink'
                ink = theme.token_color('ink_soft' if hover else idle)
                preview_ink = theme.token_color('activity_ink' if hover else 'faint')
            center_y = _row_optical_center_y(self.label_font, self.height())
            if hover:
                pill = self.interactive_rect().adjusted(max(0, self._text_left() - 3), 2, 2, -2).intersected(self.rect())
                if self.leading_symbol:
                    pill = self.interactive_rect().adjusted(0, 2, 2, -2).intersected(self.rect())
                if pill.width() > 4 and pill.height() > 4:
                    paint_activity_row_pill(painter, QRectF(pill))
            if self.leading_symbol == 'timeline_dot':
                painter.save()
                dot_color = theme.token_color('activity_ink' if hover else 'faint')
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(dot_color)
                painter.drawEllipse(QPointF(9.0, center_y), 2.6, 2.6)
                painter.restore()
            elif self.leading_symbol:
                from codepulse.desktop.workspace.desktop_workspace import ICONS, paint_icon
                ICONS.setdefault('thought', '<ellipse cx="12" cy="12" rx="10" ry="4" transform="rotate(45 12 12)"/><ellipse cx="12" cy="12" rx="10" ry="4" transform="rotate(-45 12 12)"/><circle cx="12" cy="12" r="1"/>')
                paint_icon(painter, self.leading_symbol, ink.name(),
                           QRectF(1.5, center_y - 7.5, 15, 15))
            show_chevron = (
                (hover or self.isChecked())
                if self.inline_thought_style
                else (self.property('persistentDisclosure') or hover or (self.property('batchDisclosure') and self.isChecked()))
            )
            if show_chevron:
                chevron_ink = theme.token_color('ink_soft' if hover else 'faint')
                ui.draw_chevron(painter, QPointF(min(self._content_end()+10, self.width()-6), center_y), size=3.0,
                                color=chevron_ink, direction="down" if self.isChecked() else "right")
            painter.setFont(self.label_font)
            text = self._display_text()
            text_w = QFontMetrics(self.label_font).horizontalAdvance(text)
            if self._shimmer and not hover and text_w > 0:
                muted_color = theme.color(typography.MUTED)
                ink_color = theme.color(typography.INK)
                band = max(24.0, float(text_w) * 0.65)
                phase = ((time.monotonic() - self._shimmer_started) / self.SWEEP_SECONDS) % 1.0
                left = self._text_left() - band + (float(text_w) + band) * phase
                gradient = QLinearGradient(left, 0.0, left + band, 0.0)
                gradient.setColorAt(0.0, muted_color)
                gradient.setColorAt(0.5, ink_color)
                gradient.setColorAt(1.0, muted_color)
                painter.setPen(QPen(QBrush(gradient), 1))
            else:
                painter.setPen(ink)
            typography.draw_text_centred(painter, QRect(self._text_left(), 0, text_w + 2, self.height()), text)
            preview = self._display_preview(text_w)
            if preview:
                pfont = self._preview_font()
                painter.setFont(pfont)
                painter.setPen(preview_ink)
                gap = self.INLINE_PREVIEW_GAP if self.inline_thought_style else 0
                p_left = self._text_left() + text_w + gap
                p_w = max(0, self.width() - p_left - self.CHEVRON_ROOM - 4)
                typography.draw_text_centred(painter, QRect(p_left, 0, p_w, self.height()), preview)
            if self.trailing:
                trailing = self._trailing_rect()
                painter.save()
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(ink)
                painter.drawEllipse(QPointF(trailing.left()-10, center_y), 1.9, 1.9)
                painter.restore()
                painter.setFont(self.label_font)
                painter.setPen(ink)
                typography.draw_text_centred(painter, trailing, self.trailing)
            # 键盘焦点不再画虚线框：那圈点线读起来像"选中了一个调试面板"，
            # 也让整块过程区看起来有边框。焦点只提亮文字颜色。


class ActivityThought(QFrame):
    """Show the active thought, then collapse it with a 1-line summary at its timeline position."""
    changed = Signal()
    # Both live and completed reasoning stay inside the same bounded viewport.
    LIVE_HEIGHT = 240

    def __init__(self, parent=None, *, font=chat_font):
        super().__init__(parent)
        self._font = font
        self.text = ""
        self.shown = ""
        self.completed = False
        self.streaming = False
        self.in_batch = False
        self._standalone = False
        self._started_at = None
        self._duration_s = None
        self._tick_timer = None
        self.browser = None
        self.markdown = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(4)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.toggle = ActivityDisclosure(self)
        self.toggle.setProperty('persistentDisclosure', True)
        # 左侧用极简时间轴圆点，让思考行与工具行的图标轴、文字左边界完全对齐，
        # 彻底消除原先「思考顶格、工具缩进 26px」的锯齿跳动。
        self.toggle.leading_symbol = 'timeline_dot'
        self.toggle.toggled.connect(self._toggle)
        self._sync_toggle_typography()
        layout.addWidget(self.toggle)
        self._sync_label()
        self.hide()

    def set_in_batch(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self.in_batch and self.toggle.inline_thought_style == enabled:
            return
        self.in_batch = enabled
        self.toggle.inline_thought_style = enabled
        if enabled:
            self.toggle.setProperty('persistentDisclosure', False)
            self.toggle.leading_symbol = 'brain'
            # Share the exact vertical rhythm of BatchDisclosure rows so header->thought
            # and thought->sealed-run match the spacing around batch rows.
            self.layout().setContentsMargins(0, 0, 0, 0)
        else:
            self.toggle.setProperty('persistentDisclosure', True)
            self.toggle.leading_symbol = None if self._standalone else 'timeline_dot'
            self.layout().setContentsMargins(0, 0 if self._standalone else 4, 0, 0 if self._standalone else 4)
        self._sync_toggle_typography()
        self._sync_label()
        self._sync_tick_timer()
        self.toggle.update()

    def set_duration(self, duration_s: float | None) -> None:
        if duration_s is None:
            return
        value = float(duration_s)
        if value <= 0:
            return
        self._duration_s = value
        self._sync_label()

    def thought_duration_seconds(self) -> float | None:
        if self.completed:
            return self._duration_s
        if self._started_at is not None:
            return max(0.0, time.monotonic() - self._started_at)
        return self._duration_s

    def _sync_tick_timer(self) -> None:
        want = bool(self.in_batch and self.streaming and not self.completed and self.isVisible())
        if want:
            if self._tick_timer is None:
                self._tick_timer = QTimer(self)
                self._tick_timer.setTimerType(Qt.TimerType.CoarseTimer)
                self._tick_timer.setInterval(500)
                self._tick_timer.timeout.connect(self.tick)
            if not self._tick_timer.isActive():
                self._tick_timer.start()
        elif self._tick_timer is not None and self._tick_timer.isActive():
            self._tick_timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        if self.in_batch:
            self._sync_label()
            self._sync_tick_timer()

    def hideEvent(self, event):
        if self._tick_timer is not None and self._tick_timer.isActive():
            self._tick_timer.stop()
        super().hideEvent(event)

    def tick(self) -> None:
        if not self.in_batch or self.completed or self._started_at is None:
            return
        win = self.window()
        if win is not None and win is not self and win.isMinimized():
            return
        if self.isVisible():
            self._sync_label()

    def _sync_toggle_typography(self):
        font = self._font() if self._font else chat_font(typography.ui_px(typography.BODY_SIZE))
        families = font.families() or list(typography.FONT_STACK)
        base_px = font.pixelSize() if font.pixelSize() > 0 else typography.ui_px(typography.BODY_SIZE)
        label_size = max(12, base_px)
        label_weight = QFont.Weight.Normal if self.in_batch else QFont.Weight.Medium
        css_weight = 400 if self.in_batch else 500
        label_font = chat_font(label_size, family=families)
        label_font.setWeight(label_weight)
        label_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self.toggle._lock_label_font = True
        self.toggle.label_font = label_font
        self.toggle.setFont(label_font)
        theme.style_widget(
            self.toggle,
            "QPushButton { background:transparent; border:0; padding:0; color:@muted; text-align:left;"
            f" font-family:{typography.font_css(families)}; font-size:{label_size}px; font-weight:{css_weight}; }}",
        )
        self.toggle.ensurePolished()
        self.toggle.label_font = label_font
        self.toggle.setFont(label_font)
        line_height = math.ceil(_row_optical_metrics(label_font)[0])
        target_h = max(24, QFontMetrics(label_font).height() + 4, line_height + 4)
        if self.toggle.height() != target_h:
            self.toggle.setFixedHeight(target_h)
        self.toggle.update()

    def _sync_label(self):
        if self.in_batch:
            if self.completed:
                if self._duration_s is not None and self._duration_s > 0:
                    label = f"思考了 {format_thought_duration(max(1.0, round(self._duration_s)))}"
                else:
                    label = "已思考"
                preview = opening_thought_preview(self.text) if not self.toggle.isChecked() else ''
            else:
                elapsed = self.thought_duration_seconds()
                if elapsed is not None and elapsed >= 1.0:
                    label = f"思考中... {format_thought_duration(elapsed)}"
                else:
                    label = "思考中..."
                preview = live_thought_preview(self.text) if not self.toggle.isChecked() else ''
            if self.toggle.text() != label:
                self.toggle.setText(label)
                self.toggle.update()
            self.toggle.set_preview(preview)
        else:
            label = "深度思考" if self.completed else "思考过程"
            if self.toggle.text() != label:
                self.toggle.setText(label)
            preview = summarize_thought_text(self.text) if self.completed and not self.toggle.isChecked() else ''
            self.toggle.set_preview(preview)
        desc = f"{len(self.text)} 字 · 点击" + ("收起思考" if self.toggle.isChecked() else "展开完整思考")
        if self.toggle.accessibleDescription() != desc:
            self.toggle.setAccessibleDescription(desc)

    def set_completed(self):
        if self.completed:
            return
        if self._duration_s is None and self._started_at is not None:
            self._duration_s = max(0.0, time.monotonic() - self._started_at)
        self.completed = True
        self.toggle.setChecked(False)
        self.set_streaming(False)
        self._sync_tick_timer()
        if self.markdown is not None:
            self.markdown.append(done=True, live=False)
            self.browser.moveCursor(QTextCursor.MoveOperation.Start)
            self.browser.verticalScrollBar().setValue(0)
        self._sync_label()
        if not self.in_batch or self.isVisible():
            self.changed.emit()

    def set_streaming(self, streaming):
        """Only live reasoning follows new output; every state stays scrollable."""
        streaming = bool(streaming)
        if streaming == self.streaming:
            self._sync_tick_timer()
            return
        self.streaming = streaming
        if streaming and not self.completed and self._started_at is None and self._duration_s is None:
            self._started_at = time.monotonic()
        self._sync_tick_timer()
        if self.browser is not None:
            self.browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._fit()

    def append(self, text, *, live=False):
        """就地追加一段思考内容（保留完整原文，展开时在有界视口内滚动阅读）。"""
        if not text:
            return
        if live and not self.completed and self._started_at is None and self._duration_s is None:
            self._started_at = time.monotonic()
        self.text += text
        self.shown += text
        if self.in_batch:
            if self.isVisible():
                self._sync_label()
                self._sync_tick_timer()
            if self.browser is not None:
                follow = self._follows_bottom()
                self.markdown.append(text, live=live)
                self._fit()
                if follow:
                    self._scroll_to_bottom()
                self.changed.emit()
            return
        self._sync_label()
        if live and not self.completed and self.browser is None:
            self.toggle.setChecked(True)
            return
        if self.browser is not None:
            follow = self._follows_bottom()
            self.markdown.append(text, live=live)
            self._fit()
            if follow:
                self._scroll_to_bottom()
        self.changed.emit()

    def _follows_bottom(self):
        bar = self.browser.verticalScrollBar()
        return bar.value() >= bar.maximum()-8

    def _scroll_to_bottom(self):
        bar = self.browser.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _toggle(self, checked):
        with ui.disclosure_batch(self, anchor=self.toggle, expanding=bool(checked)):
            if checked and self.browser is None:
                browser = self.browser = ChatTextBrowser(self)
                browser.setProperty("codepulseAbsoluteTypography", True)
                browser.setFrameShape(QFrame.Shape.NoFrame)
                browser.setFont(self._font())
                browser.setOpenLinks(False)
                browser.setOpenExternalLinks(False)
                browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
                browser.setVerticalScrollBar(ReasoningScrollBar(browser))
                browser.viewport().setAutoFillBackground(False)
                browser.document().setDocumentMargin(0)
                browser.document().documentLayout().documentSizeChanged.connect(self._fit)
                self.layout().addWidget(browser)
                self.markdown = ReasoningMarkdown(browser, self._font(), theme.color(typography.MUTED))
                self.markdown.append(self.shown, done=not self.streaming, live=self.streaming)
                self.apply_layout()
                if self.streaming:
                    self._scroll_to_bottom()
                else:
                    browser.moveCursor(QTextCursor.MoveOperation.Start)
                    browser.verticalScrollBar().setValue(0)
            if self.browser is not None:
                self.browser.setVisible(checked)
                self._fit()
            self._sync_label()
            self.changed.emit()

    def set_standalone(self, standalone: bool):
        standalone = bool(standalone)
        if standalone == self._standalone:
            return
        self._standalone = standalone
        # Hide the floating timeline dot and collapse left indent when no vertical rail exists.
        self.toggle.leading_symbol = None if standalone else 'timeline_dot'
        if standalone:
            self.layout().setContentsMargins(0, 0, 0, 0)
        else:
            self.layout().setContentsMargins(0, 4, 0, 4)
        if self.browser is not None:
            self.apply_layout()
        self.toggle.update()

    def apply_layout(self):
        font = self._font()
        self._sync_toggle_typography()
        if self.browser is not None:
            self.markdown.set_font(font)
            quote_left = 1 if self._standalone else 8
            # Align the 3px quote edge with x=0 when standalone, or the x=9 timeline axis otherwise.
            theme.style_widget(self.browser,
                "QTextBrowser { background:transparent; border:0; border-left:3px solid @border;"
                f" margin-left:{quote_left}px; padding:4px 8px 6px 14px; color:@muted;"
                f" font-family:{typography.font_css(font.families())};"
                f" font-size:{font.pixelSize()}px; font-weight:400; font-style:normal; }}")
            self.markdown.set_ink(theme.color(typography.MUTED))
            self._fit()

    def _fit(self, *_):
        if self.browser is not None:
            # +12：引用条的上下内边距（4 + 6）不进 document 高度。
            height = max(24, math.ceil(self.browser.document().size().height())+12)
            height = min(self.LIVE_HEIGHT, height)
            if height != self.browser.height():
                self.browser.setFixedHeight(height)

