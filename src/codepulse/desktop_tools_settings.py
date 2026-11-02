"""工具页：常用能力开关与默认收起的内置工具细项，共用一份保存状态。"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

from . import desktop_theme as theme
from .desktop_settings_widgets import SettingsSwitch
from .desktop_tools import BUILTIN_TOOLS, tool_label
from .preferences import Preferences


TOOL_DESCRIPTIONS = {
    'read': '读取文本及 PDF、Word、Excel 中的文字和表格',
    'read_image': '读取本地图片内容，需要模型支持视觉',
    'read_document_image': '按页查看文档的渲染图像，核对排版、公式与扫描内容',
    'review_ui': '使用已配置的视觉模型审查网页截图',
    'validate_file': '重新打开并校验文档、表格、图片与文本文件',
    'generate_image': '使用图片生成模型或 ComfyUI 生成图片',
    'generate_video': '使用 ComfyUI 和视频工作流生成视频',
    'find': '按文件名查找文件', 'search': '在文件中搜索文字',
    'write': '创建文件或写入完整文件内容', 'edit': '修改现有文件的部分内容',
    'run': '执行命令、处理数据与运行脚本',
    'start_preview': '启动本地静态网页预览',
    'web_search': '搜索互联网信息', 'web_fetch': '读取网页内容',
    'get_weather': '查询天气与预报',
    'browser': '打开网页、点击、填写、截图和下载',
    'browser_snapshot': '读取浏览器页面和标签状态',
    'schedule': '创建、修改和管理定时任务', 'schedule_list': '查看定时任务和执行结果',
    'verify_task': '按任务目标检查实际成果',
    'task_executions': '查看中断任务的步骤和执行记录',
    'continue_task': '从中断处继续任务',
}
TOOL_TITLES = {'write': '创建与写入文件', 'edit': '修改文件内容'}
TOOL_GROUPS = (
    ('文件与文档', ('read', 'read_image', 'read_document_image', 'find', 'search', 'write', 'edit')),
    ('执行与验收', ('run', 'start_preview', 'validate_file', 'review_ui', 'verify_task',
                 'task_executions', 'continue_task')),
    ('联网与浏览器', ('web_search', 'web_fetch', 'get_weather', 'browser', 'browser_snapshot')),
    ('媒体生成', ('generate_image', 'generate_video')),
    ('定时任务', ('schedule', 'schedule_list')),
)
CAPABILITIES = (
    ('web', '联网搜索', '搜索互联网、读取网页和查询天气', ('web_search', 'web_fetch', 'get_weather')),
    ('browser', '浏览器操作', '打开网页并完成点击、填写、截图等操作', ('browser', 'browser_snapshot')),
    ('image', '图片生成', '使用已配置的图片模型或 ComfyUI 生成图片', ('generate_image',)),
    ('video', '视频生成', '使用已配置的 ComfyUI 视频工作流生成视频', ('generate_video',)),
    ('schedule', '定时任务', '创建和管理任务，查看执行结果', ('schedule', 'schedule_list')),
)


def tools_search_text():
    return '工具 扩展能力 高级设置 内置工具 恢复默认 ' + ' '.join(
        f'{name} {TOOL_TITLES.get(name, tool_label(name))} {TOOL_DESCRIPTIONS.get(name, "")}'
        for name in BUILTIN_TOOLS) + ' ' + ' '.join(
            f'{title} {description}' for _, title, description, _ in CAPABILITIES)


class CapabilitySwitch(SettingsSwitch):
    """分组有部分启用时显示中间态；点击中间态会启用整组。"""

    def __init__(self):
        super().__init__()
        self.setTristate(True)

    def nextCheckState(self):
        self.setCheckState(Qt.CheckState.Unchecked if self.checkState() == Qt.CheckState.Checked
                           else Qt.CheckState.Checked)

    def paintEvent(self, event):
        if self.checkState() != Qt.CheckState.PartiallyChecked:
            return super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('border_strong'))
            painter.drawRoundedRect(QRectF(1, 3, 40, 20), 10, 10)
            painter.setBrush(theme.token_color('ink'))
            painter.drawEllipse(QPointF(21, 13), 7, 7)


class BuiltinToolsSection:
    def __init__(self, *, page_layout, make_section, make_option, states, commit, note):
        self.page_layout = page_layout
        self.section = make_section
        self.option = make_option
        self.states = states
        self.commit = commit
        self.note = note
        self.boxes = {}
        self.capabilities = {}
        self.advanced_rows = []
        self._expanded = False
        self._search_expanded = False

    def build_capabilities(self):
        group = self.section(self.page_layout, '扩展能力')
        for key, title, description, names in CAPABILITIES:
            toggle = CapabilitySwitch()
            toggle.setObjectName('settingsCapability_' + key)
            self.option(group, title, toggle, description)
            self.capabilities[key] = toggle
            toggle.clicked.connect(
                lambda _checked, names=names, toggle=toggle: self.apply(
                    {name: toggle.checkState() == Qt.CheckState.Checked for name in names}))
        group.addWidget(self.note('基础的文件读取、查找与修改由 Agent 按需使用；操作授权沿用当前权限设置。'))

    def build_advanced(self):
        group = self.section(self.page_layout, '高级设置')
        self.toggle = self._button('展开', 'settingsToolsAdvancedToggle')
        self.toggle.setCheckable(True)
        self.option(group, '内置工具', self.toggle, '逐项调整基础能力与扩展能力的工具开关')
        self.body = QWidget()
        self.body.setObjectName('settingsToolsAdvancedBody')
        self.body.setProperty('settingsCategory', group.parentWidget().property('settingsCategory'))
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)
        self.summary = self.note('')
        self.summary.setObjectName('settingsToolsSummary')
        layout.addWidget(self.summary)
        included = set()
        groups = list(TOOL_GROUPS)
        remaining = set(BUILTIN_TOOLS) - {name for _, names in groups for name in names}
        if remaining:
            groups.append(('其他工具', tuple(name for name in BUILTIN_TOOLS if name in remaining)))
        for title, names in groups:
            section = self.section(layout, title)
            for name in names:
                if name not in self.states or name in included:
                    continue
                included.add(name)
                toggle = SettingsSwitch()
                toggle.setObjectName('settingsTool_' + name)
                row = self.option(section, TOOL_TITLES.get(name, tool_label(name)), toggle,
                                  TOOL_DESCRIPTIONS.get(name, ''))
                row.search_text += ' 高级设置 内置工具 ' + name
                self.boxes[name] = toggle
                self.advanced_rows.append(row)
                toggle.toggled.connect(lambda checked, name=name: self.apply({name: checked}))
        reset_group = self.section(layout, '默认设置')
        self.reset = self._button('恢复默认', 'settingsToolsReset')
        self.option(reset_group, '恢复内置工具默认设置', self.reset, '按推荐配置重新设置内置工具')
        self.reset.clicked.connect(lambda: self.apply(
            {name: name in Preferences.enabled_tools for name in self.states}))
        group.addWidget(self.body)
        self.body.hide()
        self.toggle.clicked.connect(self._toggle_advanced)
        self.sync()

    @staticmethod
    def _button(text, name):
        button = QPushButton(text)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(button, 'QPushButton { color:@ink_soft; background:@sheet;'
                           ' border:1px solid @line_strong; border-radius:8px; padding:7px 14px; }'
                           ' QPushButton:hover { color:@ink; background:@hover; }'
                           ' QPushButton:focus { border-color:@focus; }'
                           ' QPushButton:disabled { color:@faint; }')
        return button

    def apply(self, changes):
        previous = dict(self.states)
        proposed = {**previous, **changes}
        if any(proposed.values()) and proposed != previous:
            self.states.update(proposed)
            # 分组、恢复默认均作为一次修改落盘。保存失败时恢复可见状态。
            if self.commit() is False:
                self.states.update(previous)
        self.sync()

    def sync(self):
        count = sum(self.states.values())
        for name, box in self.boxes.items():
            with QSignalBlocker(box):
                box.setChecked(self.states[name])
            box.setEnabled(not (count == 1 and self.states[name]))
            box.setToolTip('至少保留一项工具' if not box.isEnabled() else '即时生效，用于后续请求')
        for key, _title, _description, names in CAPABILITIES:
            selected = sum(self.states[name] for name in names)
            state = (Qt.CheckState.Checked if selected == len(names) else
                     Qt.CheckState.PartiallyChecked if selected else Qt.CheckState.Unchecked)
            box = self.capabilities[key]
            with QSignalBlocker(box):
                box.setCheckState(state)
            box.setEnabled(not (state == Qt.CheckState.Checked and selected == count))
            box.setToolTip('部分启用，点击启用整组' if state == Qt.CheckState.PartiallyChecked else
                           '至少保留一项工具' if not box.isEnabled() else '即时生效，用于后续请求')
        self.summary.setText(f'{count} / {len(self.states)} 项工具已启用')
        defaults = {name: name in Preferences.enabled_tools for name in self.states}
        self.reset.setEnabled(self.states != defaults)

    def _toggle_advanced(self, checked):
        self._expanded = checked
        self._sync_expansion()

    def filter_search(self, query, *, category_match=False):
        self._search_expanded = bool(query and not category_match and (
            any(query in row.search_text for row in self.advanced_rows)
            or query in '高级设置 内置工具 恢复默认 默认设置'))
        self._sync_expansion()

    def _sync_expansion(self):
        expanded = self._expanded or self._search_expanded
        self.body.setVisible(expanded)
        with QSignalBlocker(self.toggle):
            self.toggle.setChecked(expanded)
        self.toggle.setText('收起' if expanded else '展开')
        self.toggle.setAccessibleName('收起内置工具' if expanded else '展开内置工具')

