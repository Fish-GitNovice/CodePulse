"""Readable tool details without exposing diagnostic payloads in the UI."""
import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QPlainTextEdit, QVBoxLayout

from . import desktop_theme as theme
from .desktop_typography import text_font


LABELS = {
    'query': '搜索内容', 'city': '城市', 'province': '省份', 'url': '网址',
    'command': '命令', 'path': '文件', 'file_path': '文件', 'pattern': '搜索内容',
    'content': '内容', 'message': '说明', 'error': '错误', 'detail': '详情',
    'status': '状态', 'stdout': '标准输出', 'stderr': '错误输出', 'exit_code': '退出码',
    'title': '标题', 'results': '结果', 'sources': '来源', 'provider': '服务',
    'description': '说明', 'name': '名称', 'timeout': '超时时间', 'limit': '数量上限',
}


def label(text, *, muted=False):
    widget = QLabel(str(text))
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    widget.setFont(text_font(14))
    theme.style_widget(widget, 'QLabel { background:transparent; border:0; color:'
                       + ('@muted' if muted else '@ink_soft') + '; font-size:14px; }')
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
        if '[hook' in output:
            explanation = '运行前检查未通过，本次工具未执行。'
        elif 'Traceback' in output or 'AttributeError:' in output:
            explanation = '工具执行时发生内部错误，本次操作未完成。'
        else:
            explanation = output.strip()[:500] or '本次操作未完成。'
            try:
                data = json.loads(output)
                if isinstance(data, dict):
                    message = data.get('message') or data.get('error') or data.get('detail')
                    if isinstance(message, dict):
                        message = message.get('message') or message.get('detail')
                    explanation = value_text(message) if message else '工具返回错误，未能完成本次操作。'
                elif isinstance(data, list):
                    explanation = '工具返回错误，未能完成本次操作。'
            except (ValueError, TypeError):
                pass
        error = label(explanation)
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
            text.setFont(text_font(14))
            text.viewport().setAutoFillBackground(False)
            text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            theme.style_widget(text, 'QPlainTextEdit { background:transparent; border:0; color:@ink_soft; font-size:14px; }')
            text.setPlainText(str(output)[:12000])
            text.setFixedHeight(min(200, max(36, (str(output).count('\n') + 1) * 22 + 8)))
            layout.addWidget(text)
    return card
