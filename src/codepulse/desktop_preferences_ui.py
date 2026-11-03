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
from .desktop_tools import BUILTIN_TOOLS
from .desktop_tools_settings import BuiltinToolsSection, tools_search_text as tools_search_keywords
from .desktop_permissions import PERMISSION_CHOICES
from . import desktop_profile_page as profile_page


# 设置页的分类表。顺序同时是**导航顺序**与 `QStackedWidget` 序号：`build_settings`
# 按这张表建导航项、也按同一张表建页面，行号与页面下标因此永远一致。
# 「个人资料」是账号入口，排在最上面；判断"这是哪一页"一律用名字，别写死行号。
CATEGORY_DEFS = (
    (profile_page.NAME, profile_page.TITLE, "settings_profile"),
    ("general", "通用设置", "settings_general"),
    ("models", "模型", "settings_models"),
    ("tools", "工具", "settings_tools"),
)


def category_row(name):
    """分类名 → 导航行号（也是内容栈下标），不认识的分类直接报错。"""
    for index, (category, _title, _symbol) in enumerate(CATEGORY_DEFS):
        if category == name:
            return index
    raise KeyError(name)


def build_settings(builder):
    from .desktop_panels import SettingsPage
    from .desktop_settings_style import finish_surface
    b, w = builder, builder.app_window
    current = w.preferences
    root = SettingsPage(w.main_panel)
    root.setWindowTitle("CodePulse · 偏好设置")
    outer = root.window_layout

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
    # QWidget 的样式表底色要这个属性才真画：没有它，`background:@nav`
    # 会被当成透明，左侧继续露出窗底的灰。
    navigation.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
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
    # 分类的身份用**名字**表达，下标只是它在导航里的位置：窗口层要跳「个人资料」
    # 时传名字，别处调整分类顺序不会把跳转指到别人身上。
    category_defs = CATEGORY_DEFS
    category_index = {name: index for index, (name, _title, _symbol) in enumerate(category_defs)}
    category_items = tuple((title, symbol) for _name, title, symbol in category_defs)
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
    # 建页顺序必须与 `category_defs` 一致：`addWidget` 的先后就是 stack 序号，
    # 而 stack 序号又被当作分类下标写进 `settingsCategory` 属性。
    profile = scrolling_page(category_index[profile_page.NAME], profile_page.TITLE,
                             profile_page.DESCRIPTION)
    general = scrolling_page(category_index["general"], "通用设置", "调整常用的界面与会话偏好。")
    models = scrolling_page(category_index["models"], "模型", "填入各提供商的 API 密钥即可使用其模型。")
    tools = scrolling_page(category_index["tools"], "工具", "管理扩展能力与 MCP 服务，按需调整高级工具设置。")

    def section(parent, title):
        frame = QFrame()
        frame.setObjectName("preferenceSection")
        index = parent.parentWidget().property("settingsCategory")
        frame.setProperty("settingsCategory", index)
        framed = index in (category_index["general"], category_index["tools"])
        frame.setProperty("settingsSectionCard", framed)
        layout = QVBoxLayout(frame)
        if framed:
            layout.setContentsMargins(16, 16, 16, 12)
        else:
            layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(2)
        heading = QLabel(title)
        heading.setFont(ui_font(14, 500 if framed else 400))
        if framed:
            heading.setProperty("settingsSectionHeading", True)
            heading.setProperty("settingsWeight", 500)
        heading.setProperty("preserveTypography", True)
        layout.addWidget(heading)
        if framed:
            layout.addSpacing(8)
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

    # 资料由账号服务保存，不参与 Preferences 的收集或即改即存。
    profile_page.build_profile_page(profile, w, section=section, option=option, note=note,
                                    actions=pages[category_index[profile_page.NAME]].intro_actions)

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
        if builtin_tools is not None:
            builtin_tools.apply({name: True})
        else:
            tool_states[name] = True
            if commit() is False:
                tool_states[name] = False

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
                                   heading_actions=pages[category_index["models"]].intro_actions)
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

    tool_states = {name: name in current.enabled_tools for name in BUILTIN_TOOLS}
    tools_ready = False
    builtin_tools = None
    tools_search_text = tools_search_keywords()
    try:
        from .config import mcp_server_names
        mcp_keywords = ' '.join(sorted(mcp_server_names(w.project, user_config=getattr(w, 'user_config_path', None))))
    except Exception:
        mcp_keywords = ''
    tools_search_text += ' mcp 工具服务 添加工具服务 项目级 用户级 自带 ' + mcp_keywords

    def ensure_tools():
        nonlocal tools_ready, builtin_tools
        if tools_ready:
            return
        builtin_tools = BuiltinToolsSection(
            page_layout=tools, make_section=section, make_option=option,
            states=tool_states, commit=commit, note=note)
        builtin_tools.build_capabilities()
        b._builtin_tools_section = builtin_tools

        from .desktop_mcp_settings import McpToolsSection
        page_index = category_index['tools']
        mcp = McpToolsSection(
            app_window=w, page_layout=tools, make_section=section,
            register_row=lambda row: rows.append((page_index, row)),
            rows_list=rows, sections_list=sections, notify=show_feedback)
        mcp.build()
        mcp.on_refreshed = lambda: search_settings(search.text())
        b._mcp_tools_section = mcp
        builtin_tools.build_advanced()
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
        if not 0 <= index < len(category_defs):
            return
        name = category_defs[index][0]
        if name == "models":
            try:
                ensure_models()
            except Exception:
                show_feedback('模型设置无法加载，请检查配置文件后重试。')
                fallback = category_index["general"]
                with QSignalBlocker(categories):
                    categories.setCurrentRow(fallback)
                stack.setCurrentIndex(fallback)
                return
        elif name == "tools":
            ensure_tools()
        stack.setCurrentIndex(index)

    categories.currentRowChanged.connect(show_category)
    # 打开设置默认落在「通用设置」，不跟随导航第一行：个人资料排在导航最上面
    # 只是因为它是账号入口，进设置的人多半是来改偏好的。
    categories.setCurrentRow(category_index["general"])

    def select_category(index):
        """跳到一个分类：导航高亮与右侧内容必须一起走。

        设置页会从别处被叫起来（账号菜单点「个人资料」），所以这里既处理
        「还没进过这一页」（走 `show_category` 的惰性物化），也处理「已经停在
        这一页、只是要重新落一次」。
        """
        if not isinstance(index, int) or not 0 <= index < categories.count():
            return False
        if categories.currentRow() == index:
            show_category(index)
        else:
            categories.setCurrentRow(index)
        return True

    def show_named_category(name):
        index = category_index.get(str(name))
        return select_category(index) if index is not None else False

    # 模型弹层里的「管理」直接落到这一页。
    b.show_category = select_category
    b.show_named_category = show_named_category
    def search_settings(text):
        query = text.strip().casefold()
        # Search metadata is cheap; materialize the tool controls only when a
        # result can be shown, including searches made before visiting the tab.
        if query and query in tools_search_text.casefold():
            ensure_tools()
        found = set()
        # 空查询不是"每个标题都包含空串"：那会把所有分类都算成命中，再把用户
        # 搬到导航第一行去。空查询只解除过滤，停在哪一页就留在哪一页。
        matching_categories = ({index for index, (title, _) in enumerate(category_items)
                                if query and query in title.casefold()})
        if builtin_tools is not None:
            builtin_tools.filter_search(query, category_match=category_index['tools'] in matching_categories)
        for index, row in rows:
            matches = not query or query in row.search_text or index in matching_categories
            row.setVisible(matches)
            if matches:
                found.add(index)
        for index, title, frame in reversed(sections):
            frame.setVisible(not query or index in matching_categories or query in title.casefold()
                             or any(row.isVisibleTo(frame) for row in frame.findChildren(SettingRow)))
        if not query:
            if stack.currentWidget() is empty:
                show_category(categories.currentRow())
            return
        if query in "通用设置外观appearance":
            found.add(category_index["general"])
        if query in "个人资料账号头像昵称用户名邮箱profileaccount":
            found.add(category_index[profile_page.NAME])
        if query in "模型连接服务商密钥apikey接口添加编辑测试图片生成生图image图片视频生成video服务接入comfyui局域网moss工作流":
            found.add(category_index["models"])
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
