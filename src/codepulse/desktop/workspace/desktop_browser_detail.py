"""A compact browser result, with protocol metadata behind a disclosure."""
import json

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QToolButton, QVBoxLayout

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.chat.desktop_tool_details import ShellOutput, failure_explanation, fields
from codepulse.desktop.theme.desktop_typography import text_font


DETAIL_SIZE = 13
ACTIONS = {
    'open': '打开页面', 'navigate': '访问页面', 'back': '返回上一页',
    'click': '点击元素', 'fill': '填写内容', 'press': '按下按键',
    'select': '选择选项', 'download': '下载文件', 'screenshot': '截取页面',
    'close': '关闭浏览器',
}
METADATA_LABELS = {
    'page_id': '页面编号', 'snapshot_id': '快照编号', 'offset': '读取起点',
    'next_offset': '下次读取起点', 'total_characters': '页面总字数',
    'headless': '后台模式', 'locator': '目标元素', 'value': '操作内容',
    'full_page': '整页截图', 'limit': '读取上限', 'tabs': '标签页',
    'truncated': '内容已截断', 'content_trust': '内容来源',
}


def browser_label(text, *, muted=False, size=DETAIL_SIZE):
    widget = QLabel(str(text))
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    widget.setFont(text_font(size))
    theme.style_widget(widget, 'QLabel { background:transparent; border:0; '
                       f'color:{"@muted" if muted else "@ink_soft"}; '
                       f'font-family:{typography.font_css()}; font-size:{size}px; }}')
    return widget


class BrowserContent(ShellOutput):
    MAX_HEIGHT = 200


class BrowserToolDetail(QFrame):
    changed = Signal()

    def __init__(self, name, arguments, output, *, failed, state, parent=None, quiet_failure=False):
        super().__init__(parent)
        from codepulse.desktop.chat.desktop_chat import MessageAction

        self.setObjectName('browserToolDetail')
        theme.style_widget(self, 'QFrame#browserToolDetail { background:@shell_bg; '
                           'border:1px solid @shell_border; border-radius:12px; }')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        try:
            decoded = json.loads(output)
        except (ValueError, TypeError):
            decoded = None
        data = decoded if isinstance(decoded, dict) else {}
        waiting = not output or output == '等待执行结果…'
        failed = failed or (not quiet_failure and data.get('status') in ('error', 'failed'))
        action = {'browser_snapshot': '读取页面', 'open_preview': '打开右侧预览',
                  'start_preview': '启动静态预览'}.get(name, ACTIONS.get(arguments.get('action'), '浏览器操作'))
        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(browser_label(action, muted=True, size=12))
        header.addStretch()
        status = ('结果不确定' if state == 'uncertain' else '未完成' if state == 'notice' else
                  '执行失败' if failed else '已停止' if state == 'stopped' else
                  '执行中' if waiting else '已完成')
        badge = browser_label(status, muted=True, size=12)
        badge.setObjectName('browserResultStatus')
        header.addWidget(badge)
        layout.addLayout(header)

        title = str(data.get('title') or '')
        if title:
            page_title = browser_label(title)
            page_title.setObjectName('browserPageTitle')
            layout.addWidget(page_title)
        url = str(data.get('url') or arguments.get('url') or '')
        if url:
            address = browser_label(url, muted=True)
            address.setObjectName('browserPageUrl')
            layout.addWidget(address)
        tabs = data.get('tabs')
        if isinstance(tabs, list) and tabs:
            layout.addWidget(browser_label(f'{len(tabs)} 个标签页', muted=True, size=12))
        if failed or quiet_failure:
            error = browser_label(failure_explanation(output))
            error.setObjectName('browserResultMessage' if quiet_failure else 'toolFailureExplanation')
            layout.addWidget(error)
        elif waiting:
            layout.addWidget(browser_label('已停止，未收到执行结果。' if state == 'stopped' else '等待执行结果…', muted=True))
        elif data.get('closed'):
            layout.addWidget(browser_label('浏览器已关闭'))
        elif data.get('path'):
            layout.addWidget(browser_label(str(data['path'])))

        snapshot = data.get('snapshot')
        if isinstance(snapshot, str) and snapshot:
            heading = QHBoxLayout()
            heading.addWidget(browser_label('页面内容', muted=True, size=12))
            if data.get('truncated'):
                heading.addWidget(browser_label('部分内容', muted=True, size=12))
            heading.addStretch()
            copy = MessageAction('copy', self, ink='muted')
            copy.setToolTip('复制')
            copy.setAccessibleName('复制页面内容')
            def copy_snapshot():
                QApplication.clipboard().setText(snapshot)
                copy.confirm_copy()
            copy.clicked.connect(copy_snapshot)
            heading.addWidget(copy)
            layout.addLayout(heading)
            text = BrowserContent(self)
            text.setObjectName('browserPageContent')
            text.setReadOnly(True)
            text.setFrameShape(QFrame.Shape.NoFrame)
            text.setFont(text_font(DETAIL_SIZE))
            text.document().setDocumentMargin(0)
            text.viewport().setAutoFillBackground(False)
            text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            theme.style_widget(text, 'QPlainTextEdit { background:transparent; border:0; color:@ink_soft; '
                               f'font-family:{typography.font_css()}; font-size:{DETAIL_SIZE}px; }}'
                               'QScrollBar:vertical { background:transparent; width:10px; margin:2px 0; padding:0; border:none; }'
                               'QScrollBar::handle:vertical { background:@shell_scrollbar; border-radius:3px; min-height:36px; margin:0 2px; border:none; }'
                               'QScrollBar::handle:vertical:hover { background:@faint; }'
                               'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; border:none; }'
                               'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }')
            text.setPlainText(snapshot)
            text.document().documentLayout().documentSizeChanged.connect(text.sync_height)
            text.sync_height()
            layout.addWidget(text)
        elif not failed and not waiting and not data and output:
            layout.addWidget(browser_label(str(output)))

        # Keep exact metadata available without mixing it into the page summary.
        metadata = {key: value for key, value in {**arguments, **data}.items()
                    if key not in {'url', 'title', 'snapshot', 'status', 'action', 'closed', 'path',
                                   'content_trust', 'message', 'error', 'detail'} and value is not None}
        if metadata:
            toggle = QToolButton(self)
            toggle.setObjectName('browserMetadataToggle')
            toggle.setText('运行详情')
            toggle.setCheckable(True)
            toggle.setArrowType(Qt.ArrowType.RightArrow)
            toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            toggle.setFont(text_font(12))
            theme.style_widget(toggle, 'QToolButton { background:transparent; border:0; padding:2px 0; '
                               'color:@muted; font-size:12px; } QToolButton:hover { color:@ink; }')
            layout.addWidget(toggle, 0, Qt.AlignmentFlag.AlignLeft)
            details = QFrame(self)
            details.setObjectName('browserMetadata')
            details_layout = QVBoxLayout(details)
            details_layout.setContentsMargins(0, 4, 0, 0)
            fields(details_layout, {METADATA_LABELS.get(key, key): value for key, value in metadata.items()})
            details.hide()
            layout.addWidget(details)
            def show_metadata(checked):
                from codepulse.desktop.theme import desktop_ui as ui
                with ui.disclosure_batch(self, anchor=toggle, expanding=bool(checked)):
                    details.setVisible(checked)
                    toggle.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
                    self.changed.emit()
            toggle.toggled.connect(show_metadata)
