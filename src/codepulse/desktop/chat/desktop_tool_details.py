"""Readable tool details without exposing diagnostic payloads in the UI."""
import json

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QPlainTextEdit, QVBoxLayout

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.desktop.chat.desktop_chat import ChatPlainTextEdit
from codepulse.font_catalog import TERMINAL_FONT_STACK, TERMINAL_FONT_STACK_CSS
from codepulse.desktop.chat.desktop_tool_style import DETAIL_FONT_SIZE


SHELL_FONT_SIZE = DETAIL_FONT_SIZE


LABELS = {
    'query': '搜索内容', 'city': '城市', 'province': '省份', 'url': '网址',
    'command': '命令', 'path': '文件', 'file_path': '文件', 'pattern': '搜索内容',
    'content': '内容', 'message': '说明', 'error': '错误', 'detail': '详情',
    'status': '状态', 'stdout': '标准输出', 'stderr': '错误输出', 'exit_code': '退出码',
    'title': '标题', 'results': '结果', 'sources': '来源', 'provider': '服务',
    'description': '说明', 'name': '名称', 'timeout': '超时时间', 'limit': '数量上限',
    'shell': 'Shell', 'cwd': '工作目录', 'timed_out': '执行超时', 'timeout_seconds': '超时秒数',
    'env': '本次环境变量', 'expected_exit_codes': '可接受的退出码', 'exit_code_accepted': '退出码符合预期',
    'output_complete': '输出已完整结束', 'output_truncated': '输出已截断', 'output_note': '输出说明',
    'cleanup_complete': '进程清理已完成',
}


def label(text, *, muted=False):
    widget = QLabel(str(text))
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    widget.setFont(text_font(typography.BODY_SIZE, mono=True))
    theme.style_widget(widget, 'QLabel { background:transparent; border:0; color:'
                       + ('@muted' if muted else '@ink_soft') + '; '
                       f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400; }}')
    return widget


def value_text(value):
    if isinstance(value, bool):
        return '是' if value else '否'
    if value is None:
        return '未设置'
    if isinstance(value, dict):
        return f'{len(value)} 项设置'
    if isinstance(value, (list, tuple)):
        if len(value) <= 6 and all(isinstance(item, (str, int, float)) for item in value):
            return '、'.join(map(str, value))[:500]
        return f'共 {len(value)} 项'
    text = str(value)
    return text[:500] + ('…' if len(text) > 500 else '')


def fields(layout, values, *, arguments=False):
    grid = QGridLayout()
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(8)
    for row, (key, value) in enumerate(list(values.items())[:12]):
        grid.addWidget(label(LABELS.get(key, str(key).replace('_', ' ')), muted=True), row, 0,
                       Qt.AlignmentFlag.AlignTop)
        if arguments and key in {'content', 'old_text', 'new_text', 'old_string', 'new_string'} and len(str(value)) > 180:
            value = f'共 {len(str(value))} 字'
        grid.addWidget(label(value_text(value)), row, 1)
    grid.setColumnStretch(1, 1)
    layout.addLayout(grid)


def failure_explanation(output):
    """Keep command stderr and test summaries instead of hiding them as JSON."""
    try:
        data, _ = json.JSONDecoder().raw_decode(output.strip())
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        if 'exit_code' in data:
            status = (f"命令超过 {data.get('timeout_seconds', '?')} 秒，"
                      + ('进程清理尚未确认完成。' if data.get('cleanup_complete') is False else '已终止。')
                      if data.get('timed_out') else f"命令退出码：{data['exit_code']}")
            parts = [status]
            if data.get('output_note'):
                parts.append(str(data['output_note']))
            for key, title in (('shell', 'Shell'), ('cwd', '工作目录'), ('stderr', '错误输出'), ('stdout', '标准输出')):
                if data.get(key):
                    parts.append(f"{title}：\n{str(data[key])[:2500]}")
            return '\n\n'.join(parts)
        message = data.get('message') or data.get('error') or data.get('detail')
        if isinstance(message, dict):
            message = message.get('message') or message.get('detail')
        return value_text(message) if message else '工具返回错误，未能完成本次操作。'
    if isinstance(data, list):
        return '工具返回错误，未能完成本次操作。'
    if '[hook' in output:
        return '运行前检查未通过，本次工具未执行。'
    if 'Traceback' in output or 'AttributeError:' in output:
        return '工具执行时发生内部错误，本次操作未完成。'
    return output.strip()[:500] or '本次操作未完成。'


class ShellOutput(ChatPlainTextEdit):
    """A selectable terminal transcript that grows up to a small viewport."""

    MAX_HEIGHT = 160

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_height()

    def sync_height(self, *_):
        height = 2
        block = self.document().begin()
        while block.isValid() and height < self.MAX_HEIGHT:
            height += self.blockBoundingRect(block).height()
            block = block.next()
        horizontal = self.horizontalScrollBar()
        if (self.horizontalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                and horizontal.maximum() > horizontal.minimum()):
            height += 6
        height = min(self.MAX_HEIGHT, max(self.fontMetrics().lineSpacing() + 2, round(height)))
        if self.height() != height:
            self.setFixedHeight(height)

    def refresh_typography(self):
        self.sync_height()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        # The fade stays at the edge instead of scrolling with cached pixels.
        self.viewport().update()

    def edge_fades(self):
        bar = self.verticalScrollBar()
        return bar.value() > bar.minimum(), bar.value() < bar.maximum()

    def paintEvent(self, event):
        super().paintEvent(event)
        top, bottom = self.edge_fades()
        if not (top or bottom):
            return
        # Paint directly over the viewport so nested transcript opacity effects
        # and text selection continue to work without another graphics layer.
        height = self.viewport().height()
        band = min(32, height // 3)
        with QPainter(self.viewport()) as painter:
            if theme.animation_enabled():
                # 动画半透卡片下的滚动文本用 DestinationOut 擦除边缘像素 alpha，让卡片下层 @glass_bg 透出而非叠出不透明色块。
                solid = QColor(0, 0, 0, 255)
                clear = QColor(0, 0, 0, 0)
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut)
            else:
                solid = theme.token_color(self.property('_toolDetailBgToken') or 'shell_bg')
                clear = QColor(solid)
                clear.setAlpha(0)
            if top:
                gradient = QLinearGradient(0, 0, 0, band)
                gradient.setColorAt(0, solid)
                gradient.setColorAt(1, clear)
                painter.fillRect(0, 0, self.viewport().width(), band, gradient)
            if bottom:
                gradient = QLinearGradient(0, height - band, 0, height)
                gradient.setColorAt(0, clear)
                gradient.setColorAt(1, solid)
                painter.fillRect(0, height - band, self.viewport().width(), band, gradient)


def shell_tool_card(arguments, output, *, failed, state, parent=None):
    card = QFrame(parent)
    card.setObjectName('shellToolDetail')
    theme.style_widget(card, 'QFrame#shellToolDetail { background:@shell_bg; '
                       'border:1px solid @shell_border; border-radius:10px; }')
    layout = QVBoxLayout(card)
    layout.setContentsMargins(8, 6, 4, 8)
    layout.setSpacing(10)
    title = label('Shell', muted=True)
    title.setFont(text_font(SHELL_FONT_SIZE))
    theme.style_widget(title, 'QLabel { background:transparent; border:0; color:@shell_ink; '
                       f'font-family:{typography.font_css()}; font-size:{SHELL_FONT_SIZE}px; font-weight:400; }}')
    layout.addWidget(title)

    try:
        data, end = json.JSONDecoder().raw_decode(output.strip())
        trailing = output.strip()[end:].strip()
    except (ValueError, TypeError):
        data, trailing = None, ''
    parts = ['$ ' + str(arguments.get('command') or '等待工具参数…')]
    if isinstance(data, dict):
        if data.get('background'):
            # 后台任务没有 stdout/exit_code：这一轮只确认"起来了"，输出在胶囊面板里看。
            title_line = f"已在后台运行（{data.get('terminal_id', '未知 id')}）"
            if data.get('description'):
                title_line += f" · {data['description']}"
            parts.append(title_line)
        for key in ('stdout', 'stderr'):
            if data.get(key):
                parts.append(str(data[key]).rstrip('\r\n'))
        if trailing:
            parts.append(trailing)
    elif output and output != '等待执行结果…':
        parts.append(str(output))
    else:
        parts.append('已停止，未收到执行结果。' if state == 'stopped' else '等待执行结果…')

    text = ShellOutput(card)
    text.setObjectName('shellToolOutput')
    text.setReadOnly(True)
    text.setFrameShape(QFrame.Shape.NoFrame)
    font = text_font(SHELL_FONT_SIZE, mono=True)
    font.setFamilies(TERMINAL_FONT_STACK)
    text.setFont(typography.remember_font(font, SHELL_FONT_SIZE))
    text.viewport().setAutoFillBackground(False)
    text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    text.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    text.document().setDocumentMargin(0)
    text.setAccessibleName('Shell 命令和输出')
    theme.style_widget(text, 'QPlainTextEdit { background:transparent; border:0; color:@shell_ink; '
                       f'font-family:{TERMINAL_FONT_STACK_CSS}; font-size:{SHELL_FONT_SIZE}px; font-weight:400; }}'
                       'QScrollBar:vertical { background:transparent; width:6px; margin:0; padding:0; border:none; }'
                       'QScrollBar::handle:vertical { background:@faint; border-radius:3px; min-height:18px; margin:0; border:none; }'
                       'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; border:none; }'
                       'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }'
                       'QScrollBar:horizontal { background:transparent; height:6px; margin:0; padding:0; border:none; }'
                       'QScrollBar::handle:horizontal { background:@faint; border-radius:3px; min-width:18px; margin:0; border:none; }'
                       'QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; border:none; }'
                       'QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background:transparent; }'
                       'QScrollBar::handle:hover { background:@muted; }'
                       'QAbstractScrollArea::corner { background:transparent; }')
    text.setPlainText('\n\n'.join(parts[:2]) + ('\n' + '\n'.join(parts[2:]) if len(parts) > 2 else ''))
    text.document().documentLayout().documentSizeChanged.connect(text.sync_height)
    text.horizontalScrollBar().rangeChanged.connect(text.sync_height)
    text.sync_height()
    layout.addWidget(text)

    return card


class ToolTextOutput(ShellOutput):
    MAX_HEIGHT = 280


def readable_tool_card(arguments, output, *, failed, state, parent=None, compact_result=False):
    card = QFrame(parent)
    card.setObjectName('readableToolDetail')
    theme.style_widget(card, 'QFrame#readableToolDetail { background:transparent; border:0; }')
    layout = QVBoxLayout(card)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)
    if arguments and not compact_result:
        fields(layout, arguments, arguments=True)
    if failed:
        error = label(failure_explanation(output))
        error.setObjectName('toolFailureExplanation')
        layout.addWidget(error)
    elif not output or output == '等待执行结果…':
        layout.addWidget(label('已停止，未收到执行结果。' if state == 'stopped' else '等待执行结果…', muted=True))
    else:
        try:
            data = None if compact_result else json.loads(output)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            fields(layout, data)
        elif isinstance(data, list):
            layout.addWidget(label(f'返回 {len(data)} 项结果', muted=True))
            for item in data[:8]:
                if isinstance(item, dict):
                    fields(layout, item)
                else:
                    layout.addWidget(label(value_text(item)))
        else:
            text = ToolTextOutput(card)
            text.setObjectName('readableToolOutput')
            text.setReadOnly(True)
            text.setFrameShape(QFrame.Shape.NoFrame)
            text.setFont(text_font(typography.BODY_SIZE, mono=not compact_result))
            text.viewport().setAutoFillBackground(False)
            text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            theme.style_widget(text, 'QPlainTextEdit { background:transparent; border:0; color:@ink_soft; '
                               f'font-family:{typography.font_css(mono=not compact_result)}; font-size:{typography.BODY_SIZE}px; font-weight:400; }}'
                               'QScrollBar:vertical { background:transparent; width:10px; margin:2px 0; padding:0; border:none; }'
                               'QScrollBar::handle:vertical { background:@shell_scrollbar; border-radius:3px; min-height:36px; margin:0 2px; border:none; }'
                               'QScrollBar::handle:vertical:hover { background:@faint; }'
                               'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; border:none; }'
                               'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }')
            text.document().setDocumentMargin(0)
            text.setPlainText(str(output) if compact_result else str(output)[:12000])
            text.document().documentLayout().documentSizeChanged.connect(text.sync_height)
            text.sync_height()
            layout.addWidget(text)
    return card
