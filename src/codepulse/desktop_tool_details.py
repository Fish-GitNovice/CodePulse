"""Readable tool details without exposing diagnostic payloads in the UI."""
import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QPlainTextEdit, QVBoxLayout

from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import text_font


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


def readable_tool_card(arguments, output, *, failed, state, parent=None):
    card = QFrame(parent)
    card.setObjectName('readableToolDetail')
    theme.style_widget(card, 'QFrame#readableToolDetail { background:transparent; border:0; }')
    layout = QVBoxLayout(card)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)
    if arguments:
        fields(layout, arguments, arguments=True)
    if failed:
        error = label(failure_explanation(output))
        error.setObjectName('toolFailureExplanation')
        layout.addWidget(error)
    elif not output or output == '等待执行结果…':
        layout.addWidget(label('已停止，未收到执行结果。' if state == 'stopped' else '等待执行结果…', muted=True))
    else:
        try:
            data = json.loads(output)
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
            text = QPlainTextEdit(card)
            text.setObjectName('readableToolOutput')
            text.setReadOnly(True)
            text.setFrameShape(QFrame.Shape.NoFrame)
            text.setFont(text_font(typography.BODY_SIZE, mono=True))
            text.viewport().setAutoFillBackground(False)
            text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            theme.style_widget(text, 'QPlainTextEdit { background:transparent; border:0; color:@ink_soft; '
                               f'font-family:{typography.font_css(mono=True)}; font-size:{typography.BODY_SIZE}px; font-weight:400; }}')
            text.setPlainText(str(output)[:12000])
            text.setFixedHeight(min(200, max(36, (str(output).count('\n') + 1) * 22 + 8)))
            layout.addWidget(text)
    return card
