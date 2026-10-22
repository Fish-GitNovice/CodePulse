"""Task-oriented preference workspace, independent of the chat shell layout."""
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from . import desktop_theme as theme
from .desktop_settings_widgets import CenteredSettingsPage, SettingsSwitch, SettingRow, FontSizeChoice
from .desktop_ui import AnimatedComboBox, ui_font
from .desktop_tools import BUILTIN_TOOLS, tool_label
from .preferences import MAX_ITERATIONS_CEILING


def build_settings(builder):
    from .desktop_panels import SettingsPage
    from .desktop_models import ModelsPage
    from .desktop_settings_style import finish_surface
    b, w = builder, builder.app_window
    current = w.preferences
    root = SettingsPage(w.main_panel)
    root.setWindowTitle("CodePulse · 偏好设置")
    outer = QVBoxLayout(root)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    def note(text, size=12, muted=True):
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setFont(ui_font(size, 400))
        label.setProperty("preserveTypography", True)
        theme.style_widget(label, f"font-size:{size}px; font-weight:400; color:" + ("@muted;" if muted else "@ink;"))
        return label

    def dismiss_feedback():
        feedback.clear()
        footer.setVisible(False)
        feedback_timer.stop()

    def show_feedback(message):
        feedback.setText(message if message.startswith("保存") else "保存失败 · " + message)
        footer.setVisible(True)
        feedback_timer.start()

    def commit(*_):
        """改动即时生效：控件一变就地落盘，页脚不再需要保存按钮。

        控件是各自独立接入的，草稿与基线由 `SettingsDialog` 在每次成功落盘后
        推进；因此这里只负责触发提交与错误提示。
        """
        if not getattr(root, "_preferences_ready", False):
            return
        callback = getattr(root, "commit_preferences", None)
        if callable(callback) and callback():
            # Controls save immediately. Retaining their already-saved preview
            # would let an old palette override a later header theme switch.
            w._appearance_controller.finish(w)
            dismiss_feedback()
            return True
        return False

    body = QHBoxLayout()
    body.setContentsMargins(0, 0, 0, 0)
    body.setSpacing(0)
    outer.addLayout(body, 1)
    navigation = QWidget()
    navigation.setObjectName("settingsTabStrip")
    navigation.setFixedWidth(204)
    nav = QVBoxLayout(navigation)
    nav.setContentsMargins(16, 24, 16, 20)
    nav.setSpacing(12)
    search = QLineEdit()
    search.setObjectName("settingsSearch")
    search.setPlaceholderText("查找选项")
    search.setClearButtonEnabled(True)
    nav.addWidget(search)
    categories = QListWidget()
    categories.setObjectName("settingsCategories")
    categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    categories.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    from PySide6.QtCore import QSize
    from .desktop_aether import glyph
    categories.setIconSize(QSize(20, 20))
    category_items = (("通用设置", "settings_general"), ("模型", "settings_models"), ("工具", "settings_tools"))
    for title, symbol in category_items:
        item = QListWidgetItem(glyph(symbol, theme.token("muted"), w.devicePixelRatioF(), size=20), title)
        item.setSizeHint(QSize(168, 44))
        categories.addItem(item)
    def refresh_icons():
        for index, (_, symbol) in enumerate(category_items):
            categories.item(index).setIcon(glyph(symbol, theme.token('muted'), w.devicePixelRatioF(), size=20))
    root._settings_palette_changed = refresh_icons
    nav.addWidget(categories, 1)
    body.addWidget(navigation)
    stack = QStackedWidget()
    stack.setObjectName("settingsContents")
    body.addWidget(stack, 1)
    rows = []
    sections = []

    def scrolling_page(index, title, description):
        scroll = CenteredSettingsPage(index)
        intro = scroll.intro_layout
        caption = QLabel(title)
        caption.setProperty('settingsPageHeading', True)
        caption.setFont(ui_font(21, 600))
        theme.style_widget(caption, "font-size:21px; font-weight:700; color:@ink;")
        caption.setProperty("preserveTypography", True)
        intro.addWidget(caption)
        intro.addWidget(note(description, 13))
        stack.addWidget(scroll)
        return scroll.content_layout

    general = scrolling_page(0, "通用设置", "调整常用的界面与会话偏好。")
    models = scrolling_page(1, "模型", "管理提供商、连接与可用模型。")
    tools = scrolling_page(2, "工具", "选择允许使用的内置工具。")

    def section(parent, title):
        frame = QFrame()
        frame.setObjectName("preferenceSection")
        index = parent.parentWidget().property("settingsCategory")
        frame.setProperty("settingsCategory", index)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(2)
        heading = QLabel(title)
        heading.setFont(ui_font(14, 400))
        heading.setProperty("preserveTypography", True)
        layout.addWidget(heading)
        parent.addWidget(frame)
        sections.append((index, title, frame))
        return layout

    def option(parent, title, control, description=""):
        row = SettingRow(title, control, description)
        parent.addWidget(row)
        index = parent.parentWidget().property("settingsCategory")
        row.search_text += ' ' + next((title.casefold() for _, title, frame in sections
                                           if frame is parent.parentWidget()), '')
        rows.append((index, row))
        return row

    appearance = section(general, "外观")
    size = FontSizeChoice(current.chat_font_size)
    size.setObjectName("appearance_chat_font_size")
    size_row = option(appearance, "字号大小", size, "仅影响会话内容的字号")
    size_row.search_text += " 字体 font"
    b._appearance_controls.update(chat_font_size=size)

    permission = AnimatedComboBox()
    permission.setObjectName("settingsPermission")
    for value, title in (("default", "请求批准"), ("acceptEdits", "允许编辑"), ("bypassPermissions", "完全访问")):
        permission.addItem(title, value)
    permission.setCurrentIndex(max(0, permission.findData(current.permission_mode)))
    permission.setMinimumWidth(180)
    group = section(general, "操作授权")
    option(group, "默认权限", permission, "选择文件修改与命令执行的授权方式")
    # 自动执行轮次：写项目这类长任务一次要跑几十上百个工具轮，默认值不再是
    # 25（那样任务做到一半就被截断），并且允许用户在这里按需调高/调低。
    execution = section(general, "自动执行")
    rounds = QSpinBox()
    rounds.setObjectName("settingsMaxIterations")
    rounds.setRange(10, MAX_ITERATIONS_CEILING)
    rounds.setSingleStep(10)
    rounds.setSuffix(" 轮")
    # 手敲数字时不要每按一个键就落盘一次（2 → 20 → 200）；回车或失焦才提交。
    rounds.setKeyboardTracking(False)
    rounds.setAlignment(Qt.AlignmentFlag.AlignRight)
    rounds.setMinimumWidth(140)
    rounds.setValue(max(rounds.minimum(), min(current.max_iterations, rounds.maximum())))
    rounds_row = option(execution, "自动执行轮次上限", rounds,
                        "单轮对话里模型最多自动调用工具的轮数；任务较长时调高，避免中途停下。")
    rounds_row.search_text += " 轮次 上限 循环 iterations max_iterations 自动执行"
    display = section(general, "对话中展示")
    display_controls = {}
    for field, name, title, description in (
        ("show_usage", "settingsUsage", "用量", "显示每轮 Token 使用情况"),
        ("show_elapsed", "settingsElapsed", "耗时", "显示实际响应时间"),
        ("show_thinking", "settingsThinking", "推理过程", "展示模型提供的思考说明；部分模型不提供"),
        ("auto_expand_artifacts", "settingsAutoArtifacts", "按需展开右侧栏", "成功创建或修改文件时打开；普通问答保持专注对话。"),
        ("stream_animation", "settingsStreamAnimation", "流式显示动效", "关闭后直接显示已收到的内容。"),
    ):
        control = SettingsSwitch()
        control.setObjectName(name)
        control.setChecked(getattr(current, field))
        option(display, title, control, description)
        display_controls[field] = control

    model_page = ModelsPage(layout=models, card=section, setting_row=option,
                            providers=list(w.providers), project=w.project,
                            notify=commit,
                            config_path=w._model_config_path())
    provider = model_page.build()
    provider.setCurrentIndex(min(current.provider_index, provider.count()-1))
    b._models_page = model_page
    from .config import ConfigError, config_version
    from .desktop_image_generation import ImageGenerationSettings
    from .image_generation import image_config_path

    def image_saved(path, before, configured):
        # Only acknowledge our own write; retain real provider edit conflicts.
        if path == model_page.config_path() and model_page.source_version() == before:
            model_page._source_version = config_version(path)
        if configured:
            tool_boxes["generate_image"].setChecked(True)

    # ModelsPage leaves a stretch at the end. Keep the image service next to
    # the connection cards instead of below an expanding blank area.
    models.takeAt(models.count() - 1)
    try:
        image_path = image_config_path(w.project, user_config=getattr(w, "user_config_path", None),
                                      fallback=w._model_config_path())
    except ConfigError:
        image_path = w._model_config_path()
    image_settings = ImageGenerationSettings(image_path, on_saved=image_saved)
    b._image_generation_settings = image_settings
    models.addWidget(image_settings)
    models.addStretch()

    def flush_model_edits():
        if model_page.flush_pending() is False:
            return False
        return image_settings.flush_pending()
    root.flush_pending_edits = flush_model_edits

    def preview():
        b._appearance.chat_font_size = size.value()
        w._preview_appearance(b._appearance, b.appearance_changed_fields())

    def apply_appearance(*_):
        preview()
        commit()

    b._preview_flush = preview
    size.currentIndexChanged.connect(apply_appearance)
    general.addStretch()

    tool_boxes = {}
    tool_descriptions = {
        'read_file': '读取文件中的文本内容', 'read_image': '查看图片内容',
        'generate_image': '调用独立生图服务并保存图片素材',
        'glob': '按文件名查找文件', 'grep': '在文件中搜索文字',
        'write_file': '创建或写入文件', 'edit_file': '修改现有文件内容',
        'bash': '执行终端命令', 'web_search': '搜索互联网信息',
        'web_fetch': '读取网页内容', 'get_weather': '查询天气与预报',
    }
    summary = note("")
    tools.addWidget(summary)
    for title, entries in (
        ("阅读与定位", ("read_file", "read_image", "glob", "grep")),
        ("修改与运行", ("write_file", "edit_file", "generate_image", "bash")),
        ("联网信息", ("web_search", "web_fetch", "get_weather")),
    ):
        group = section(tools, title)
        for name in entries:
            toggle = SettingsSwitch()
            toggle.setObjectName("settingsTool_"+name)
            toggle.setChecked(name in current.enabled_tools)
            row = option(group, tool_label(name), toggle, tool_descriptions[name])
            row.search_text += ' ' + name
            tool_boxes[name] = toggle
    def sync_tools():
        enabled = [box for box in tool_boxes.values() if box.isChecked()]
        summary.setText(f"{len(enabled)} 项已启用 / {len(tool_boxes)} 项内置能力")
        for box in tool_boxes.values():
            box.setEnabled(not (len(enabled) == 1 and box.isChecked()))
            box.setToolTip("至少保留一项工具" if not box.isEnabled() else "即时生效，用于后续请求")
    for box in tool_boxes.values():
        box.toggled.connect(sync_tools)
    sync_tools()
    tools.addStretch()

    empty = QWidget()
    empty_layout = QVBoxLayout(empty)
    empty_layout.addStretch()
    empty_layout.addWidget(note("没有匹配的选项。试试“字体”“权限”或工具名称。", 14), alignment=Qt.AlignmentFlag.AlignCenter)
    empty_layout.addStretch()
    stack.addWidget(empty)
    categories.currentRowChanged.connect(lambda index: stack.setCurrentIndex(index) if index >= 0 else None)
    categories.setCurrentRow(0)
    def search_settings(text):
        query = text.strip().casefold()
        found = set()
        matching_categories = {index for index, (title, _) in enumerate(category_items) if query in title.casefold()}
        for index, row in rows:
            matches = not query or query in row.search_text or index in matching_categories
            row.setVisible(matches)
            if matches:
                found.add(index)
        for index, title, frame in sections:
            frame.setVisible(not query or index in matching_categories or query in title.casefold()
                             or any(row.isVisibleTo(frame) for row in frame.findChildren(SettingRow)))
        if query and query in "通用设置外观appearance":
            found.add(0)
        if not query or query in "模型连接服务商密钥apikey接口添加编辑测试图片生成生图image图片服务接入":
            found.add(1)
        if found:
            selected = (min(matching_categories) if matching_categories else
                        categories.currentRow() if categories.currentRow() in found else min(found))
            categories.setCurrentRow(selected)
            stack.setCurrentIndex(selected)
        else:
            stack.setCurrentWidget(empty)
    search.textChanged.connect(search_settings)

    # 设置项即改即存，页脚只保留一条错误提示；保存按钮与取消按钮都不再需要。
    footer = QFrame()
    footer.setObjectName("preferencesFooter")
    actions = QHBoxLayout(footer)
    actions.setContentsMargins(24, 10, 24, 10)
    feedback = note("", 11)
    feedback.setObjectName("settingsFeedback")
    actions.addWidget(feedback, 1)
    feedback_timer = QTimer(root)
    feedback_timer.setSingleShot(True)
    feedback_timer.setInterval(8000)
    feedback_timer.timeout.connect(dismiss_feedback)
    root.show_save_error = show_feedback
    footer.setVisible(False)
    outer.addWidget(footer)

    permission.currentIndexChanged.connect(commit)
    rounds.valueChanged.connect(commit)
    for control in display_controls.values():
        control.toggled.connect(commit)
    for box in tool_boxes.values():
        box.toggled.connect(commit)

    b._collect = lambda: replace(b._baseline,
        provider_index=provider.currentIndex(), permission_mode=permission.currentData(),
        chat_font_size=size.value(), max_iterations=rounds.value(),
        **{field:control.isChecked() for field, control in display_controls.items()},
        enabled_tools=tuple(name for name in BUILTIN_TOOLS if tool_boxes[name].isChecked()))
    finish_surface(root)
    root._preferences_ready = True
    return root
