"""Task-oriented preference workspace, independent of the chat shell layout."""
from dataclasses import replace

from PySide6.QtCore import Qt, QEvent, QObject, QTimer, QSignalBlocker
from PySide6.QtGui import QFontMetrics, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem,
    QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.settings.desktop_settings_widgets import CenteredSettingsPage, SettingsSwitch, SettingRow, FontSizeChoice
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, ui_font
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS
from codepulse.desktop.settings.desktop_tools_settings import BuiltinToolsSection, tools_search_text as tools_search_keywords
from codepulse.desktop.chat.desktop_permissions import PERMISSION_CHOICES
from codepulse.preferences import QUEUE_SEND_MODES
from codepulse.desktop.settings import desktop_profile_page as profile_page


# 设置页的分类表。顺序同时是**导航顺序**与 `QStackedWidget` 序号：`build_settings`
# 按这张表建导航项、也按同一张表建页面，行号与页面下标因此永远一致。
# 「个人资料」是账号入口，排在最上面；判断"这是哪一页"一律用名字，别写死行号。
CATEGORY_DEFS = (
    (profile_page.NAME, profile_page.TITLE, "settings_profile"),
    ("general", "通用设置", "settings_general"),
    ("models", "模型", "settings_models"),
    ("tools", "工具", "settings_tools"),
)

# 面板宽度低于这个值，分类条从左侧竖排折成顶部横排（见 `apply_responsive_nav`）。
# 阈值必须**低于** `desktop_settings_window.PANEL_MIN_WIDTH`（680）：常规窗口
# 永远走左侧竖排，只有宿窗口小到面板被压窄时才切形态。
NAV_COMPACT_WIDTH = 660
# 顶部横排形态：分类行高、上下内边距，以及并进同一行的搜索框宽度。
COMPACT_ROW_HEIGHT = 32
COMPACT_MARGIN_Y = 6
COMPACT_SEARCH_WIDTH = 132
# `setFixed*` 的反向操作：Qt 的"无上限"哨兵值（`QWIDGETSIZE_MAX` 是 C 宏，PySide 不导出）。
UNBOUNDED = 16777215


def category_row(name):
    """分类名 → 导航行号（也是内容栈下标），不认识的分类直接报错。"""
    for index, (category, _title, _symbol) in enumerate(CATEGORY_DEFS):
        if category == name:
            return index
    raise KeyError(name)


def build_settings(builder):
    from codepulse.desktop.shell.desktop_panels import SettingsPage
    from codepulse.desktop.settings.desktop_settings_style import finish_surface
    built: list[QWidget | None] = [None]
    with hold_typography(lambda: built[0], fonts=False):
        return _build_settings_inner(builder, SettingsPage, finish_surface, built)


def _build_settings_inner(builder, SettingsPage, finish_surface, built):
    b, w = builder, builder.app_window
    current = w.preferences
    root = SettingsPage(w.main_panel)
    built[0] = root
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
        feedback.setProperty("feedbackState", "")
        footer.setVisible(False)
        feedback_timer.stop()

    def show_feedback(message, ok=None):
        if ok is None:
            is_ok = message.startswith("保存成功") or (
                not message.startswith("保存失败")
                and any(word in message for word in ("连接成功", "已添加", "已保存", "成功"))
            )
            text = message if (message.startswith(("保存", "连接")) or is_ok) else "保存失败 · " + message
        else:
            is_ok = bool(ok)
            text = message
        feedback.setText(text)
        feedback.setProperty("feedbackState", "ok" if is_ok else "fail")
        feedback.style().unpolish(feedback)
        feedback.style().polish(feedback)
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
            wallpaper_section = getattr(root, "wallpaper_section", None)
            if wallpaper_section is not None:
                wallpaper_section["refresh"]()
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
    navigation.setFixedWidth(ui_px(204))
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
    from codepulse.desktop.shell.desktop_aether import glyph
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
    # ── 两种导航形态 ──────────────────────────────────────────────────
    # 竖排（常规）：左侧 204px 分类条，图标 + 文字。
    # 横排（窄窗）：顶部一行文字标签，图标让位给宽度，搜索框按剩余宽度决定去留。
    # 判断依据是**面板宽度**：面板尺寸已经按可视区域钳过，它窄就说明真的没地方了。
    nav_mode = {"compact": None, "search": None}

    def nav_item_size(compact, title=""):
        if compact:
            # 行宽 = 文字墨迹 + 样式表给的左右内边距（12+12）+ 外边距（2+2）+ 描边，
            # 少算任何一项 delegate 就会把标题省略成「个人…」。
            metrics = QFontMetrics(categories.font())
            return QSize(max(ui_px(44), metrics.horizontalAdvance(title) + ui_px(32)),
                         ui_px(COMPACT_ROW_HEIGHT))
        return QSize(ui_px(168), ui_px(44))

    def apply_nav_metrics(compact):
        """按当前形态铺图标与行尺寸；主题刷新（`refresh_icons`）也要走这里。"""
        for index, (title, symbol) in enumerate(category_items):
            item = categories.item(index)
            item.setIcon(QIcon() if compact
                         else glyph(symbol, theme.token('muted'), w.devicePixelRatioF(), size=20))
            item.setSizeHint(nav_item_size(compact, title))
        categories.doItemsLayout()

    def set_nav_compact(compact):
        navigation.setProperty("settingsNavCompact", compact)
        categories.setProperty("settingsNavCompact", compact)
        for widget in (navigation, categories):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        body.setDirection(QBoxLayout.Direction.TopToBottom if compact
                          else QBoxLayout.Direction.LeftToRight)
        # 分类条内部的排列也跟着转：横排形态里搜索框和标签共处一行，竖排形态里
        # 搜索框在上、列表占满剩余高度。只固定高度不转方向会把两者叠在一起。
        nav.setDirection(QBoxLayout.Direction.LeftToRight if compact
                         else QBoxLayout.Direction.TopToBottom)
        if compact:
            nav.setContentsMargins(ui_px(10), ui_px(COMPACT_MARGIN_Y),
                                   ui_px(10), ui_px(COMPACT_MARGIN_Y))
            nav.setSpacing(ui_px(8))
            navigation.setMinimumWidth(0)
            navigation.setMaximumWidth(UNBOUNDED)
            navigation.setFixedHeight(ui_px(COMPACT_ROW_HEIGHT + 2 * COMPACT_MARGIN_Y))
            categories.setFlow(QListView.Flow.LeftToRight)
            categories.setWrapping(False)
            # 横排标签的宽度是按文字量出来的，不能再让 delegate 二次省略：QSS 的
            # 内边距会把它算得比实际可用宽度窄，标题会被省成「个人…」。
            categories.setTextElideMode(Qt.TextElideMode.ElideNone)
            # 面板窄到四个标签排不下时（主窗被拖到屏幕外只剩一条），让列表横着
            # 滚，而不是把最后几个分类切在板外点不到。
            categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            categories.setFixedHeight(ui_px(COMPACT_ROW_HEIGHT))
        else:
            nav.setContentsMargins(16, 24, 16, 20)
            nav.setSpacing(12)
            navigation.setMinimumHeight(0)
            navigation.setMaximumHeight(UNBOUNDED)
            navigation.setFixedWidth(ui_px(204))
            categories.setFlow(QListView.Flow.TopToBottom)
            categories.setWrapping(False)
            categories.setTextElideMode(Qt.TextElideMode.ElideRight)
            categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            categories.setMinimumHeight(0)
            categories.setMaximumHeight(UNBOUNDED)
        apply_nav_metrics(compact)

    def sync_compact_nav_height():
        """横排标签溢出时给分类行让出一条横向滚动条的高度。"""
        if not nav_mode["compact"]:
            return
        extra = ui_px(12) if categories.horizontalScrollBar().maximum() > 0 else 0
        categories.setFixedHeight(ui_px(COMPACT_ROW_HEIGHT) + extra)
        navigation.setFixedHeight(ui_px(COMPACT_ROW_HEIGHT + 2 * COMPACT_MARGIN_Y) + extra)

    def apply_responsive_nav(*_):
        """窄窗折行、宽窗复原。只在形态真的变了才动布局，避免 resize 抖动。"""
        width = root.width()
        compact = width < NAV_COMPACT_WIDTH
        # 搜索框只在"让出它之后四个标签仍排得下"时才并进来：宁可少一个入口，
        # 也不能把分类挤成横向滚动条。
        tabs_width = sum(nav_item_size(True, title).width() for title, _symbol in category_items)
        room = width - 2 - 2 * ui_px(10)
        # 正在用的搜索框不能被藏掉：把窗口缩窄时若把带着关键字的搜索框一起隐藏，
        # 列表还留在过滤后的结果上，用户却没有地方清空它了。
        show_search = (not compact
                       or bool(search.text().strip())
                       or room - ui_px(COMPACT_SEARCH_WIDTH) - ui_px(8) >= tabs_width)
        mode_changed = compact != nav_mode["compact"]
        if mode_changed:
            nav_mode["compact"] = compact
            set_nav_compact(compact)
        # 形态切换也要重排搜索框的宽度：竖排里它铺满分类条，横排里是固定窄条。
        if mode_changed or show_search != nav_mode["search"]:
            nav_mode["search"] = show_search
            search.setVisible(show_search)
            if compact:
                search.setFixedWidth(ui_px(COMPACT_SEARCH_WIDTH))
            else:
                search.setMinimumWidth(0)
                search.setMaximumWidth(UNBOUNDED)
        sync_compact_nav_height()

    root.apply_responsive_nav = apply_responsive_nav
    # 关键字一变，搜索框的去留可能要跟着变（见上面"正在用的搜索框不能被藏掉"）。
    search.textChanged.connect(lambda *_: apply_responsive_nav())

    class _NavResizeWatcher(QObject):
        """面板一改尺寸就重新判一次形态；挂在 root 上随之销毁。

        `Show` 与紧随其后的一次零延时复查都是必需的：面板是在自己的
        `showEvent` 里按可视区域钳尺寸的，那一次改尺寸发生在窗口还没有真正
        可见的时候，Qt 不会补发 Resize——只监听 Resize 会在小屏上开出一个
        仍是竖排分类条的窄面板（实测 412px 宽时左栏占到一半）。
        """

        def __init__(self, dialog):
            super().__init__(dialog)
            self._timer = QTimer(self)
            self._timer.setSingleShot(True)
            self._timer.setInterval(0)
            self._timer.timeout.connect(apply_responsive_nav)

        def eventFilter(self, watched, event):
            if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
                apply_responsive_nav()
                self._timer.start()
            return False

    _nav_watcher = _NavResizeWatcher(root)
    root.installEventFilter(_nav_watcher)
    root._nav_resize_watcher = _nav_watcher

    def refresh_typography():
        apply_nav_metrics(bool(nav_mode["compact"]))
    root.refresh_typography = refresh_typography
    def refresh_icons():
        apply_nav_metrics(bool(nav_mode["compact"]))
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
    general = scrolling_page(category_index["general"], "通用设置", "界面与会话偏好")
    models = scrolling_page(category_index["models"], "模型", "配置模型与 API 密钥")
    tools = scrolling_page(category_index["tools"], "工具", "管理扩展能力与 MCP 服务")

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
    if permission.findData(current.permission_mode) < 0 and current.permission_mode:
        # 保留诸如 plan / acceptEdits 等非下拉常规项，避免修改其他设置时将其覆写成 default。
        extra_labels = {"plan": "仅规划", "acceptEdits": "自动接受编辑"}
        permission.addItem(extra_labels.get(current.permission_mode, current.permission_mode), current.permission_mode)
    permission.setCurrentIndex(max(0, permission.findData(current.permission_mode)))
    permission.setMinimumWidth(180)
    group = section(general, "操作授权")
    option(group, "默认权限", permission, "文件修改与命令授权方式")
    queue_send = AnimatedComboBox()
    queue_send.setObjectName("settingsQueueSendMode")
    for title, value, _description in QUEUE_SEND_MODES:
        queue_send.addItem(title, value)
    queue_send.setCurrentIndex(max(0, queue_send.findData(current.queue_send_mode)))
    queue_send.setMinimumWidth(180)
    option(group, "队列发送方式", queue_send, "忙碌时立即引导或排队发送")
    display = section(general, "对话中展示")
    display_controls = {}
    for field, name, title, description in (
        ("show_usage", "settingsUsage", "用量", "每轮 Token 用量"),
        ("show_elapsed", "settingsElapsed", "耗时", "响应耗时"),
        ("show_thinking", "settingsThinking", "推理过程", "展示模型思考内容"),
        ("stream_animation", "settingsStreamAnimation", "流式显示动效", "关闭后直接显示内容"),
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
        from codepulse.config import ConfigError
        from codepulse.desktop.settings.desktop_models import ModelsPage
        from codepulse.media.image_generation import MappingSnapshot, image_config_path
        from codepulse.media.comfyui_video import video_config_path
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
            with hold_typography(models.parentWidget(), fonts=False):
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
        from codepulse.config import mcp_server_names
        mcp_keywords = ' '.join(sorted(mcp_server_names(w.project, user_config=getattr(w, 'user_config_path', None))))
    except Exception:
        mcp_keywords = ''
    tools_search_text += ' mcp 工具服务 添加工具服务 项目级 用户级 自带 ' + mcp_keywords

    def ensure_tools():
        nonlocal tools_ready, builtin_tools
        if tools_ready:
            return
        with hold_typography(tools.parentWidget(), fonts=False):
            builtin_tools = BuiltinToolsSection(
                page_layout=tools, make_section=section, make_option=option,
                states=tool_states, commit=commit, note=note)
            builtin_tools.build_capabilities()
            b._builtin_tools_section = builtin_tools

            from codepulse.desktop.settings.desktop_mcp_settings import McpToolsSection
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
    empty_layout.setSpacing(12)
    empty_layout.addStretch()
    empty_layout.addWidget(note("没有匹配的选项。试试“字体”“权限”或工具名称。", 14), alignment=Qt.AlignmentFlag.AlignCenter)
    clear_search = QPushButton("清空筛选")
    clear_search.setObjectName("settingsClearSearch")
    clear_search.setCursor(Qt.CursorShape.PointingHandCursor)
    clear_search.clicked.connect(search.clear)
    empty_layout.addWidget(clear_search, alignment=Qt.AlignmentFlag.AlignCenter)
    empty_layout.addStretch()
    stack.addWidget(empty)
    last_found: set[int] = set()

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
    # 用户主动点选无搜索命中的分类时清掉筛选，避免切过去看到整页空卡片；
    # 外部程序调用 open_settings(category=...) 仍保持既有搜索关键字不被清掉。
    def _on_category_clicked(item):
        row_index = categories.row(item)
        if search.text().strip() and row_index not in last_found:
            search.clear()
    categories.itemClicked.connect(_on_category_clicked)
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
        tokens = query.split()
        category_keywords = (
            ("general", ("通用设置", "外观", "appearance", "字号", "字体", "权限", "用量", "耗时", "推理", "流式")),
            (profile_page.NAME, ("个人资料", "账号", "头像", "昵称", "用户名", "邮箱", "profile", "account")),
            ("models", ("模型", "连接", "服务商", "密钥", "apikey", "api key", "接口", "添加", "编辑", "测试",
                        "图片生成", "生图", "image", "视频生成", "video", "服务接入", "comfyui", "局域网", "moss", "工作流")),
        )
        for cat_name, keywords in category_keywords:
            if tokens and all(any(tok in kw for kw in keywords) for tok in tokens):
                found.add(category_index[cat_name])
        last_found.clear()
        last_found.update(found)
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
    feedback = note("", 12)
    feedback.setObjectName("settingsFeedback")
    actions.addWidget(feedback, 1)
    feedback_timer = QTimer(root)
    feedback_timer.setSingleShot(True)
    feedback_timer.setInterval(8000)
    feedback_timer.timeout.connect(dismiss_feedback)
    root.show_save_error = show_feedback
    footer.setVisible(False)
    outer.addWidget(footer)

    def _focus_search():
        if not search.isVisible():
            search.setVisible(True)
        search.setFocus()
        search.selectAll()

    QShortcut(QKeySequence.StandardKey.Find, root, activated=_focus_search)
    categories.setFocus()

    permission.currentIndexChanged.connect(commit)
    queue_send.currentIndexChanged.connect(commit)
    for control in display_controls.values():
        control.toggled.connect(commit)

    b._collect = lambda: replace(b._baseline,
        provider_index=provider.currentIndex() if provider is not None else w.provider_index,
        permission_mode=permission.currentData(),
        queue_send_mode=queue_send.currentData(),
        chat_font_size=size.value(),
        **{field: control.isChecked()
           for field, control in display_controls.items()},
        enabled_tools=tuple(name for name in BUILTIN_TOOLS if tool_states[name]))
    finish_surface(root)
    # 字体定稿之后再判一次形态：横排标签的行宽是按最终字度量出来的。
    apply_responsive_nav()
    root._preferences_ready = True
    return root
