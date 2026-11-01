"""Task-oriented preference workspace, independent of the chat shell layout."""
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer, QSignalBlocker
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QStackedWidget, QVBoxLayout, QWidget,
)

from . import desktop_theme as theme
from .desktop_settings_widgets import CenteredSettingsPage, SettingsSwitch, SettingRow, FontSizeChoice
from .desktop_ui import AnimatedComboBox, ui_font
from .desktop_typography import ui_px
from .desktop_tools import BUILTIN_TOOLS, tool_label
from .desktop_permissions import PERMISSION_CHOICES


def build_settings(builder):
    from .desktop_panels import SettingsPage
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
        item.setSizeHint(QSize(168, ui_px(44)))
        categories.addItem(item)
    def refresh_typography():
        for index in range(categories.count()):
            categories.item(index).setSizeHint(QSize(168, ui_px(44)))
        categories.doItemsLayout()
    root.refresh_typography = refresh_typography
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
        # 标题 + 说明在左，页面级动作（「打开配置文件」这类）在右：参考稿的
        # 模型页就是这么排的，动作和标题同一行，不再占一行独立按钮。
        head = QHBoxLayout()
        head.setSpacing(12)
        copy = QVBoxLayout()
        copy.setSpacing(6)
        caption = QLabel(title)
        caption.setProperty('settingsPageHeading', True)
        caption.setFont(ui_font(21, 600))
        theme.style_widget(caption, "font-size:21px; font-weight:700; color:@ink;")
        caption.setProperty("preserveTypography", True)
        copy.addWidget(caption)
        copy.addWidget(note(description, 13))
        head.addLayout(copy, 1)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        head.addLayout(actions, 0)
        head.setAlignment(actions, Qt.AlignmentFlag.AlignTop)
        intro.addLayout(head)
        scroll.intro_actions = actions
        stack.addWidget(scroll)
        pages[index] = scroll
        return scroll.content_layout

    pages = {}
    general = scrolling_page(0, "通用设置", "调整常用的界面与会话偏好。")
    models = scrolling_page(1, "模型", "填入各提供商的 API 密钥即可使用其模型。")
    tools = scrolling_page(2, "工具", "选择允许使用的内置工具，并管理 MCP 工具服务。")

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
    size_row = option(appearance, "字号大小", size, "统一调整界面字号")
    size_row.search_text += " 字体 font"
    b._appearance_controls.update(chat_font_size=size)

    permission = AnimatedComboBox()
    permission.setObjectName("settingsPermission")
    for title, value, _description, _icon in PERMISSION_CHOICES:
        permission.addItem(title, value)
    permission.setCurrentIndex(max(0, permission.findData(current.permission_mode)))
    permission.setMinimumWidth(180)
    group = section(general, "操作授权")
    option(group, "默认权限", permission, "选择文件修改与命令执行的授权方式")
    display = section(general, "对话中展示")
    display_controls = {}
    for field, name, title, description in (
        ("show_usage", "settingsUsage", "用量", "显示每轮 Token 使用情况"),
        ("show_elapsed", "settingsElapsed", "耗时", "显示实际响应时间"),
        ("show_thinking", "settingsThinking", "推理过程", "展示模型提供的思考说明；部分模型不提供"),
        ("stream_animation", "settingsStreamAnimation", "流式显示动效", "关闭后直接显示已收到的内容。"),
    ):
        control = SettingsSwitch()
        control.setObjectName(name)
        control.setChecked(getattr(current, field))
        option(display, title, control, description)
        display_controls[field] = control

    # General preferences must not wait for model imports, workflow YAML, or
    # construction of hidden ComfyUI forms. Each visit builds models at most once.
    model_page = provider = None

    def enable_tool(name):
        if tool_states.get(name):
            return
        if name in tool_boxes:
            tool_boxes[name].setChecked(True)
        else:
            tool_states[name] = True
            commit()

    def models_saved():
        result = commit()
        if result is True and (model_page.image_provider() is not None
                               or model_page.image_defaults.get("backend") == "comfyui"):
            enable_tool("generate_image")
        if result is True and model_page.video_defaults.get("workflow"):
            enable_tool("generate_video")
        return result

    def ensure_models():
        nonlocal model_page, provider
        if model_page is not None:
            return
        from .config import ConfigError
        from .desktop_models import ModelsPage
        from .image_generation import MappingSnapshot, image_config_path
        from .comfyui_video import video_config_path
        snapshot = MappingSnapshot()
        config_path = w._model_config_path()
        try:
            image_path = image_config_path(w.project, user_config=getattr(w, "user_config_path", None),
                                           fallback=config_path, read_config=snapshot,
                                           scope=w.model_scope)
        except ConfigError:
            image_path = config_path
        try:
            video_path = video_config_path(w.project, user_config=getattr(w, "user_config_path", None),
                                           fallback=config_path, read_config=snapshot,
                                           scope=w.model_scope)
        except ConfigError:
            video_path = config_path
        # 「模型清单」范围不再出现在设置里：范围是"这份配置从哪来"的实现细节，
        # 不该让用户在这里配置。`window.model_scope` 仍由其他入口维护。
        initial_count, row_count, section_count = models.count(), len(rows), len(sections)
        try:
            candidate = ModelsPage(layout=models, card=section, setting_row=option,
                                   providers=list(w.providers), project=w.project,
                                   notify=models_saved, image_path=image_path, video_path=video_path,
                                   config_path=config_path, read_config=snapshot,
                                   scope=w.model_scope,
                                   heading_actions=pages[1].intro_actions)
            selected = w.providers[w.provider_index] if w.providers else None
            combo = candidate.build(selected_name=getattr(selected, 'name', None))
        except Exception:
            while models.count() > initial_count:
                item = models.takeAt(initial_count)
                if item.widget() is not None:
                    item.widget().hide()
                    item.widget().setParent(None)
                    item.widget().deleteLater()
            del rows[row_count:]
            del sections[section_count:]
            raise
        model_page, provider = candidate, combo
        b._models_page = model_page
        root.flush_pending_edits = model_page.flush_pending
        finish_surface(models.parentWidget())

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
    tool_states = {name: name in current.enabled_tools for name in BUILTIN_TOOLS}
    tools_ready = False
    tool_descriptions = {
        'read': '读取文本及 PDF、Word、Excel 中的文字和表格', 'read_image': '仅在模型声明视觉能力时读取本地图片内容',
        'read_document_image': '按页查看 PDF/Word 的实际渲染图像，核对排版、公式与扫描题',
        'review_ui': '将单张网页截图交给已配置的视觉模型审查，主模型无需具备读图能力',
        'validate_file': '交付前重新打开并校验文档、表格、图片与文本文件',
        'generate_image': '使用图片生成模型或 ComfyUI 服务保存图片素材',
        'generate_video': '使用同一 ComfyUI 连接和独立视频工作流生成视频',
        'find': '按文件名查找文件', 'search': '在文件中搜索文字',
        'write': '创建或写入文件', 'edit': '修改现有文件内容',
        'run': '执行命令、数据处理、文档制作与自动化脚本', 'web_search': '搜索互联网信息',
        'web_fetch': '读取网页内容', 'get_weather': '查询天气与预报',
        'browser': '使用 Playwright 打开网页、点击、填写、截图和下载',
        'browser_snapshot': '读取浏览器页面和标签状态',
        'schedule': '创建、修改和管理关闭主窗口后仍可运行的定时任务',
        'schedule_list': '查看定时任务和执行结果',
        'verify_task': '按用户目标声明检查项，实际读取成果做验收',
        'task_executions': '查看中断任务已完成的步骤和执行记录',
        'continue_task': '从中断处续做任务，不重放已完成的操作',
    }
    tool_groups = (
        ("阅读与定位", ("read", "read_image", "read_document_image", "validate_file", "find", "search")),
        ("修改与运行", ("write", "edit", "generate_image", "generate_video", "run")),
        ("验收与续做", ("review_ui", "verify_task", "task_executions", "continue_task")),
        ("联网信息", ("web_search", "web_fetch", "get_weather")),
        ("浏览器与调度", ("browser", "browser_snapshot", "schedule", "schedule_list")),
    )
    tools_search_text = '工具 ' + ' '.join(title for title, _ in tool_groups) + ' ' + ' '.join(
        f'{name} {tool_label(name)} {description}' for name, description in tool_descriptions.items())
    # MCP 工具服务的关键字：服务名在构建时轻量读一次配置（只取键名），
    # 让搜索"echo"这类服务名也能先把工具页物化出来。
    try:
        from .config import mcp_server_names
        mcp_keywords = ' '.join(sorted(mcp_server_names(w.project, user_config=getattr(w, 'user_config_path', None))))
    except Exception:
        mcp_keywords = ''
    tools_search_text += ' mcp 工具服务 添加工具服务 项目级 用户级 自带 ' + mcp_keywords

    def ensure_tools():
        nonlocal tools_ready
        if tools_ready:
            return
        summary = note("")
        tools.addWidget(summary)
        for title, entries in tool_groups:
            group = section(tools, title)
            for name in entries:
                toggle = SettingsSwitch()
                toggle.setObjectName("settingsTool_"+name)
                toggle.setChecked(tool_states[name])
                row = option(group, tool_label(name), toggle, tool_descriptions[name])
                row.search_text += ' ' + name
                tool_boxes[name] = toggle

        # 内置工具之后是 MCP 工具服务区：按来源分组（自带/项目级/用户级）、
        # 状态徽标、行内详情与添加表单。行与分组经回调注册进搜索索引。
        from .desktop_mcp_settings import McpToolsSection
        page_index = tools.parentWidget().property("settingsCategory") or 2
        mcp = McpToolsSection(
            app_window=w, page_layout=tools, make_section=section,
            register_row=lambda row: rows.append((page_index, row)),
            rows_list=rows, sections_list=sections, notify=show_feedback)
        mcp.build()
        b._mcp_tools_section = mcp

        def sync_tools():
            enabled = [box for box in tool_boxes.values() if box.isChecked()]
            summary.setText(f"{len(enabled)} 项已启用 / {len(tool_boxes)} 项内置能力")
            for box in tool_boxes.values():
                box.setEnabled(not (len(enabled) == 1 and box.isChecked()))
                box.setToolTip("至少保留一项工具" if not box.isEnabled() else "即时生效，用于后续请求")

        def tool_changed(name, checked):
            tool_states[name] = checked
            sync_tools()
            commit()

        for name, box in tool_boxes.items():
            box.toggled.connect(lambda checked, name=name: tool_changed(name, checked))
        sync_tools()
        tools.addStretch()
        finish_surface(tools.parentWidget())
        tools_ready = True

    empty = QWidget()
    empty_layout = QVBoxLayout(empty)
    empty_layout.addStretch()
    empty_layout.addWidget(note("没有匹配的选项。试试“字体”“权限”或工具名称。", 14), alignment=Qt.AlignmentFlag.AlignCenter)
    empty_layout.addStretch()
    stack.addWidget(empty)
    def show_category(index):
        if index < 0:
            return
        if index == 1:
            try:
                ensure_models()
            except Exception:
                show_feedback('模型设置无法加载，请检查配置文件后重试。')
                with QSignalBlocker(categories):
                    categories.setCurrentRow(0)
                stack.setCurrentIndex(0)
                return
        elif index == 2:
            ensure_tools()
        stack.setCurrentIndex(index)

    categories.currentRowChanged.connect(show_category)
    categories.setCurrentRow(0)
    # 模型弹层里的「管理」直接落到这一页。
    b.show_category = show_category
    def search_settings(text):
        query = text.strip().casefold()
        # Search metadata is cheap; materialize the tool controls only when a
        # result can be shown, including searches made before visiting the tab.
        if query and query in tools_search_text.casefold():
            ensure_tools()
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
        if not query or query in "模型连接服务商密钥apikey接口添加编辑测试图片生成生图image图片视频生成video服务接入comfyui局域网moss工作流":
            found.add(1)
        if found:
            selected = (min(matching_categories) if matching_categories else
                        categories.currentRow() if categories.currentRow() in found else min(found))
            if categories.currentRow() == selected:
                show_category(selected)
            else:
                categories.setCurrentRow(selected)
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
    for control in display_controls.values():
        control.toggled.connect(commit)

    b._collect = lambda: replace(b._baseline,
        provider_index=provider.currentIndex() if provider is not None else w.provider_index,
        permission_mode=permission.currentData(),
        chat_font_size=size.value(),
        **{field:control.isChecked() for field, control in display_controls.items()},
        enabled_tools=tuple(name for name in BUILTIN_TOOLS if tool_states[name]))
    finish_surface(root)
    root._preferences_ready = True
    return root
