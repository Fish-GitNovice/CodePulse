"""工具页：常用能力开关与默认收起的内置工具细项，共用一份保存状态。"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QSignalBlocker, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS, tool_label
from codepulse.git_specs import GIT_TOOL_NAMES, GIT_TITLES


TOOL_DESCRIPTIONS = {
    **{name: title for name, title in GIT_TITLES.items()},
    'read': '读取文本与 PDF/Word/Excel',
    'read_image': '读取本地图片',
    'read_document_image': '按页查看渲染后的文档图像',
    'review_ui': '用视觉模型审查网页截图',
    'validate_file': '校验文档、表格、图片与文本文件',
    'generate_image': '生成图片',
    'generate_video': '通过 ComfyUI 生成视频',
    'find': '查找文件', 'search': '搜索文件内容',
    'write': '创建与写入文件', 'edit': '修改部分文件内容',
    'run': '执行命令与脚本',
    'terminal_screenshot': '终端执行命令并截图',
    'start_preview': '启动本地静态网页预览',
    'web_search': '搜索互联网信息', 'web_fetch': '读取网页内容',
    'get_weather': '查询天气与预报',
    'browser': '打开并操作网页',
    'browser_snapshot': '读取浏览器页面状态',
    'schedule': '创建与管理定时任务', 'schedule_list': '查看定时任务和结果',
    'verify_task': '检查任务交付成果',
    'task_executions': '查看任务执行记录',
    'continue_task': '继续中断的任务',
}
TOOL_TITLES = {'write': '创建与写入文件', 'edit': '修改文件内容'}
TOOL_GROUPS = (
    ('Git 版本管理', GIT_TOOL_NAMES),
    ('文件与文档', ('read', 'read_image', 'read_document_image', 'find', 'search', 'write', 'edit')),
    ('执行与验收', ('run', 'terminal_screenshot', 'start_preview', 'validate_file', 'review_ui', 'verify_task',
                 'task_executions', 'continue_task')),
    ('联网与浏览器', ('web_search', 'web_fetch', 'get_weather', 'browser', 'browser_snapshot')),
    ('媒体生成', ('generate_image', 'generate_video')),
    ('定时任务', ('schedule', 'schedule_list')),
)
CAPABILITIES = (
    ('git', 'Git 版本管理', '差异、提交、分支与远端同步', GIT_TOOL_NAMES),
    ('web', '联网搜索', '搜索网页与查询天气', ('web_search', 'web_fetch', 'get_weather')),
    ('browser', '浏览器操作', '打开网页与交互操作', ('browser', 'browser_snapshot')),
    ('image', '图片生成', '使用图片模型或 ComfyUI 生成图片', ('generate_image',)),
    ('video', '视频生成', '使用 ComfyUI 工作流生成视频', ('generate_video',)),
    ('schedule', '定时任务', '创建和管理定时任务', ('schedule', 'schedule_list')),
)


def tools_search_text():
    return '工具 扩展能力 高级设置 内置工具 ' + ' '.join(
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
            track_rect, track_r, knob_y, knob_r, _off_x, _on_x, mid_x = self.switch_geometry()
            painter.setBrush(theme.token_color('border_strong'))
            painter.drawRoundedRect(track_rect, track_r, track_r)
            painter.setBrush(theme.token_color('ink'))
            painter.drawEllipse(QPointF(mid_x, knob_y), knob_r, knob_r)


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
        footer_note = self.note('基础文件工具由 Agent 按需调用并遵循当前权限。')
        footer_note.setContentsMargins(4, 0, 4, 2)
        self.page_layout.addWidget(footer_note)

    def build_advanced(self):
        group = self.section(self.page_layout, '高级设置')
        self.reset_btn = self._button('恢复默认', 'settingsToolsResetDefaults')
        self.reset_btn.clicked.connect(self.reset_defaults)
        self.toggle = self._button('展开', 'settingsToolsAdvancedToggle')
        self.toggle.setCheckable(True)
        controls = QWidget()
        box = QHBoxLayout(controls)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)
        box.addWidget(self.reset_btn)
        box.addWidget(self.toggle)
        self.option(group, '内置工具', controls, '逐项管理内置工具开关或恢复默认配置')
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
                           ' border:1px solid @border_strong; border-radius:8px; padding:7px 14px; }'
                           ' QPushButton:hover { color:@ink; background:@hover; }'
                           ' QPushButton:focus { border-color:@focus; }'
                           ' QPushButton:disabled { color:@faint; }')
        return button

    def stage_defaults(self):
        from codepulse.preferences import Preferences
        defaults = set(Preferences.enabled_tools)
        self.states.update({name: (name in defaults) for name in BUILTIN_TOOLS})
        self.sync()

    def reset_defaults(self):
        from codepulse.preferences import Preferences
        defaults = set(Preferences.enabled_tools)
        self.apply({name: (name in defaults) for name in BUILTIN_TOOLS})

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
            box.setToolTip('至少保留一项' if not box.isEnabled() else '')
        for key, _title, _description, names in CAPABILITIES:
            selected = sum(self.states[name] for name in names)
            state = (Qt.CheckState.Checked if selected == len(names) else
                     Qt.CheckState.PartiallyChecked if selected else Qt.CheckState.Unchecked)
            box = self.capabilities[key]
            with QSignalBlocker(box):
                box.setCheckState(state)
            box.setEnabled(not (state == Qt.CheckState.Checked and selected == count))
            box.setToolTip('启用整组' if state == Qt.CheckState.PartiallyChecked else
                           '至少保留一项' if not box.isEnabled() else '')
        visible_count = sum(self.states[name] for name in self.boxes)
        self.summary.setText(f'{visible_count} / {len(self.boxes)} 项工具已启用')

    def _toggle_advanced(self, checked):
        self._expanded = checked
        self._sync_expansion()

    def filter_search(self, query, *, category_match=False):
        self._search_expanded = bool(query and not category_match and (
            any(query in row.search_text for row in self.advanced_rows)
            or query in '高级设置 内置工具'))
        self._sync_expansion()

    def _sync_expansion(self):
        from codepulse.desktop.theme import desktop_ui as ui
        expanded = self._expanded or self._search_expanded
        with ui.disclosure_batch(self.body.parentWidget() or self.body):
            self.body.setVisible(expanded)
            with QSignalBlocker(self.toggle):
                self.toggle.setChecked(expanded)
            self.toggle.setText('收起' if expanded else '展开')
            self.toggle.setAccessibleName('收起内置工具' if expanded else '展开内置工具')

