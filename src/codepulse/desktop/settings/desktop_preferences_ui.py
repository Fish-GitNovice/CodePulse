"""Task-oriented preference workspace, independent of the chat shell layout."""
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QEvent, QObject, QTimer, QSignalBlocker
from PySide6.QtGui import QFontMetrics, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QStackedWidget, QStyleOptionViewItem, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

from codepulse.capability import CAPABILITY_MODES
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.settings.desktop_settings_widgets import (
    CenteredSettingsPage, CodeFontSizeChoice, FontSizeChoice, GlassOpacityChoice,
    ModeCardGroup, ScrollbarWidthChoice, SegmentedChoice, SettingRow, SettingsSwitch,
    TerminalScrollbackChoice,
)
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, ui_font
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS
from codepulse.desktop.settings.desktop_tools_settings import BuiltinToolsSection, tools_search_text as tools_search_keywords
from codepulse.desktop.chat.desktop_permissions import PERMISSION_CHOICES
from codepulse.font_catalog import CHAT_FONT_CHOICES
from codepulse.preferences import (
    Preferences, QUEUE_SEND_MODES, TERMINAL_SHELL_MODES,
)
from codepulse.reasoning import REASONING_LEVELS, REASONING_TITLES
from codepulse.desktop.settings import desktop_profile_page as profile_page


# 设置页的分类表。顺序同时是**导航顺序**与 `QStackedWidget` 序号：`build_settings`
# 按这张表建导航项、也按同一张表建页面，行号与页面下标因此永远一致。
# 打开设置默认落到「通用设置」，「个人资料」收在常规组末尾并支持头像胶囊直达。
CATEGORY_DEFS = (
    ("general", "通用", "settings_general"),
    ("appearance", "外观", "settings_appearance"),
    ("shortcuts", "快捷键", "settings_shortcuts"),
    (profile_page.NAME, profile_page.TITLE, "settings_profile"),
    ("memory", "规则与记忆", "settings_memory"),
    ("permissions", "权限与安全", "settings_permissions"),
    ("workspace", "工作区", "settings_workspace"),
    ("models", "模型", "settings_models"),
    ("tools", "工具", "settings_tools"),
    ("mcp", "MCP 服务", "settings_mcp"),
)

# 侧边栏视觉分组标签（索引为该组首项在 CATEGORY_DEFS 中的下标）。
NAV_GROUP_HEADERS = {
    0: "常规",
    4: "智能体与工作区",
    7: "扩展与能力",
}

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

    def action_button(text, object_name, callback, *, danger=False, quiet_danger=False):
        btn = QPushButton(text)
        btn.setObjectName(object_name)
        btn.setProperty("settingsActionButton", not (danger or quiet_danger))
        if quiet_danger:
            btn.setProperty("quietDangerAction", True)
        elif danger:
            btn.setProperty("dangerAction", True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setAutoDefault(False)
        btn.setMinimumHeight(28 if quiet_danger else 32)
        if quiet_danger:
            theme.style_widget(
                btn,
                "QPushButton { color:@muted; background:transparent; border:none;"
                " border-radius:8px; font-size:12px; padding:0 10px; }"
                " QPushButton:hover { color:@danger_ink; }",
            )
        else:
            theme.style_widget(
                btn,
                "QPushButton { color:" + ("@danger_ink" if danger else "@ink") + "; background:transparent; border:1px solid transparent;"
                " border-radius:9px; font-size:13px; padding:0 13px; }"
                " QPushButton:disabled { color:@faint; }",
            )
        btn.clicked.connect(callback)
        return btn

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
    nav.setContentsMargins(16, 18, 16, 16)
    nav.setSpacing(6)
    search = QLineEdit()
    search.setObjectName("settingsSearch")
    search.setPlaceholderText("查找选项")
    search.setClearButtonEnabled(True)
    nav.addWidget(search)
    categories = QListWidget()
    categories.setObjectName("settingsCategories")
    categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    categories.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    categories.setHorizontalScrollMode(QListView.ScrollMode.ScrollPerPixel)
    from PySide6.QtCore import QSize
    categories.setIconSize(QSize(0, 0))
    # 分类的身份用**名字**表达，下标只是它在导航里的位置：窗口层要跳「个人资料」
    # 时传名字，别处调整分类顺序不会把跳转指到别人身上。
    category_defs = CATEGORY_DEFS
    category_index = {name: index for index, (name, _title, _symbol) in enumerate(category_defs)}
    category_items = tuple((title, symbol) for _name, title, symbol in category_defs)
    for title, _symbol in category_items:
        item = QListWidgetItem(title)
        item.setSizeHint(QSize(172, ui_px(30)))
        categories.addItem(item)
    # ── 两种导航形态 ──────────────────────────────────────────────────
    # 竖排（常规）：左侧 204px 简洁纯文字分类条（带轻量分组标题）。
    # 横排（窄窗）：顶部一行文字标签，搜索框按剩余宽度决定去留。
    # 判断依据是**面板宽度**：面板尺寸已经按可视区域钳过，它窄就说明真的没地方了。
    nav_mode = {"compact": None, "search": None}

    def nav_item_size(compact, title=""):
        if compact:
            # 行宽 = 文字墨迹 + 样式表给的左右内边距（12+12）+ 外边距（2+2）+ 描边，
            # 少算任何一项 delegate 就会把标题省略成「个人…」。
            metrics = QFontMetrics(categories.font())
            return QSize(max(ui_px(44), metrics.horizontalAdvance(title) + ui_px(32)),
                         ui_px(COMPACT_ROW_HEIGHT))
        return QSize(ui_px(172), ui_px(30))

    class _GroupedNavDelegate(QStyledItemDelegate):
        """在竖排侧边栏中为分组首行上方绘制轻量分组小标题，不改变列表真实项数。"""

        def sizeHint(self, option_v, index):
            base = super().sizeHint(option_v, index)
            if not nav_mode["compact"] and index.row() in NAV_GROUP_HEADERS:
                extra = ui_px(22 if index.row() == 0 else 28)
                return QSize(base.width(), base.height() + extra)
            return base

        def paint(self, painter, option_v, index):
            row_idx = index.row()
            if not nav_mode["compact"] and row_idx in NAV_GROUP_HEADERS:
                top_pad = ui_px(22 if row_idx == 0 else 28)
                header_rect = option_v.rect.adjusted(ui_px(10), ui_px(0 if row_idx == 0 else 6), -ui_px(8), 0)
                header_rect.setHeight(ui_px(20))
                painter.save()
                painter.setFont(ui_font(11, 500))
                painter.setPen(theme.token_color("muted"))
                painter.drawText(
                    header_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    NAV_GROUP_HEADERS[row_idx],
                )
                painter.restore()
                sub = QStyleOptionViewItem(option_v)
                sub.rect = option_v.rect.adjusted(0, top_pad, 0, 0)
                super().paint(painter, sub, index)
                return
            super().paint(painter, option_v, index)

    categories.setItemDelegate(_GroupedNavDelegate(categories))

    def apply_nav_metrics(compact):
        """按当前形态刷新行尺寸；主题刷新（`refresh_icons`）也要走这里。"""
        for index, (title, _symbol) in enumerate(category_items):
            item = categories.item(index)
            item.setIcon(QIcon())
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
            # 面板窄到多个标签排不下时，让列表横着滚，而不是把最后几个分类切在板外点不到。
            categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            categories.setFixedHeight(ui_px(COMPACT_ROW_HEIGHT))
        else:
            nav.setContentsMargins(16, 18, 16, 16)
            nav.setSpacing(6)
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
        # 搜索框只在"让出它之后所有标签仍排得下"时才并进来：宁可少一个入口，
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
        # 标题 + 说明在左，页面级动作（「全部测试」这类）在右。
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
        copy.addWidget(note(description, 12))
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
    general = scrolling_page(category_index["general"], "通用", "能力档位、发送方式与运行偏好")
    appearance = scrolling_page(category_index["appearance"], "外观", "主题模式、排版字体、玻璃质感与对话展示")
    shortcuts_page = scrolling_page(category_index["shortcuts"], "快捷键", "聊天、导航、编辑与内置浏览器键盘快捷键")
    profile = scrolling_page(category_index[profile_page.NAME], profile_page.TITLE,
                             profile_page.DESCRIPTION)
    memory_page = scrolling_page(category_index["memory"], "规则与记忆", "全局自定义指令、项目规范、长期记忆与技能")
    permissions = scrolling_page(category_index["permissions"], "权限与安全", "授权模式、放行规则、受信任目录与沙箱")
    workspace_page = scrolling_page(category_index["workspace"], "工作区", "内置终端、撤销快照、会话导出与环境检查")
    models = scrolling_page(category_index["models"], "模型", "配置模型、推理默认档位与媒体生成服务")
    tools = scrolling_page(category_index["tools"], "工具", "管理内置扩展能力与工具开关")
    mcp_page = scrolling_page(category_index["mcp"], "MCP 服务", "管理自带、项目级与用户级 MCP 工具服务")

    card_categories = {
        category_index[profile_page.NAME],
        category_index["general"],
        category_index["appearance"],
        category_index["shortcuts"],
        category_index["workspace"],
        category_index["memory"],
        category_index["permissions"],
        category_index["models"],
        category_index["tools"],
        category_index["mcp"],
    }

    def section(parent, title, *, box=True):
        parent_widget = parent.parentWidget()
        index = parent_widget.property("settingsCategory")
        top_level = parent_widget.objectName() == "settingsContentColumn"
        framed = top_level and index in card_categories
        if framed:
            wrapper = QWidget()
            wrapper.setProperty("settingsCategory", index)
            wrapper_layout = QVBoxLayout(wrapper)
            wrapper_layout.setContentsMargins(0, 0, 0, 0)
            wrapper_layout.setSpacing(8)
            heading = QLabel(title)
            heading.setFont(ui_font(13, 500))
            heading.setProperty("settingsSectionHeading", True)
            heading.setProperty("settingsWeight", 500)
            heading.setProperty("preserveTypography", True)
            heading.setContentsMargins(4, 2, 0, 0)
            theme.style_widget(heading, "font-size:13px; font-weight:500; color:@muted;")
            wrapper_layout.addWidget(heading)
            if not box:
                parent.addWidget(wrapper)
                sections.append((index, title, wrapper))
                return wrapper_layout
            frame = QFrame()
            frame.setObjectName("preferenceSection")
            frame.setProperty("settingsCategory", index)
            frame.setProperty("settingsSectionCard", True)
            layout = QVBoxLayout(frame)
            layout.setContentsMargins(20, 4, 20, 4)
            layout.setSpacing(2)
            wrapper_layout.addWidget(frame)
            parent.addWidget(wrapper)
            sections.append((index, title, wrapper))
            return layout

        frame = QFrame()
        frame.setObjectName("preferenceSection")
        frame.setProperty("settingsCategory", index)
        frame.setProperty("settingsSectionCard", False)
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
        owner = parent.parentWidget()
        wrapper = owner.parentWidget() if owner is not None else None
        row.search_text += ' ' + next(
            (title.casefold() for _, title, frame in sections if frame is owner or frame is wrapper),
            '',
        )
        rows.append((index, row))
        return row

    def _button_slot_host(btn_obj):
        host = QWidget()
        box = QHBoxLayout(host)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        box.addWidget(btn_obj, 0, Qt.AlignmentFlag.AlignVCenter)
        return host

    def _badge_button_host(badge_obj, btn_obj):
        host = QWidget()
        box = QHBoxLayout(host)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(10)
        box.addWidget(badge_obj, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addWidget(btn_obj, 0, Qt.AlignmentFlag.AlignVCenter)
        return host

    def _clear_layout_widgets(box_layout):
        while box_layout.count():
            child = box_layout.takeAt(0)
            widget = child.widget()
            if widget is not None:
                widget.deleteLater()

    def _preview_text(text: str, empty_fallback: str, *, count_lines: bool = False) -> str:
        clean = str(text or "").strip()
        if not clean:
            return empty_fallback
        lines = [line.strip() for line in clean.splitlines() if line.strip()]
        first = (lines[0] if lines else clean).lstrip("#-• ").strip() or (lines[0] if lines else clean)
        if len(first) > 34:
            first = first[:33] + "…"
        unit = f"{len(lines)} 行" if count_lines else f"{len(clean)} 字"
        return f"已生效（{unit}）：{first}"

    def _open_markdown_editor_dialog(
        *,
        title: str,
        hint: str,
        initial_text: str,
        placeholder: str,
        presets: tuple[tuple[str, str], ...],
        save_label: str,
        edit_object_name: str,
        save_object_name: str,
        on_save,
        allow_clear: bool = False,
    ):
        from codepulse.glass.form import FormDialog

        del presets  # 保持简洁专注，不在弹窗内堆叠冗余模板药丸条。
        dlg = FormDialog(root, title=title, hint=hint, width=500)
        dlg.setObjectName("settingsRuleEditorDialog")

        editor = QPlainTextEdit(dlg)
        editor.setObjectName(edit_object_name)
        editor.setPlainText(initial_text)
        editor.setPlaceholderText(placeholder)
        editor.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        editor.setFixedHeight(ui_px(200))
        editor.setFont(ui_font(13, 400))
        editor.setViewportMargins(4, 0, 4, 0)
        theme.style_widget(
            editor,
            "QPlainTextEdit { background:@wash; color:@ink; border:1px solid @line;"
            " border-radius:10px; padding:12px 14px; font-size:13px; }"
            "QPlainTextEdit:focus { border-color:@line_strong; background:@wash; }",
        )
        dlg.add_body(editor)
        dlg.footer.setContentsMargins(0, ui_px(8), 0, 0)

        if allow_clear:
            clear_btn = dlg.add_footer("清空", editor.clear, "danger")
            clear_btn.setObjectName("settingsRuleEditorClear")
        dlg.footer.addStretch(1)
        dlg.add_footer("取消", dlg.reject, "ghost")

        def _handle_save():
            if on_save(editor.toPlainText()) is not False:
                dlg.accept()

        save_btn = dlg.add_footer(save_label, _handle_save, "primary")
        save_btn.setObjectName(save_object_name)
        editor.setFocus()
        return dlg.exec()

    # ── 个人资料 ──────────────────────────────────────────────────────
    # 资料由账号服务保存，不参与 Preferences 的收集或即改即存。
    profile_page.build_profile_page(profile, w, section=section, option=option, note=note,
                                    actions=pages[category_index[profile_page.NAME]].intro_actions)

    # ── 通用设置：能力模式下拉、发送分段胶囊与系统运行行为 ────────────
    chat_input = section(general, "对话与发送")
    capability = AnimatedComboBox()
    capability.setObjectName("settingsCapabilityMode")
    for title, value, _desc in CAPABILITY_MODES:
        capability.addItem(f"{title}（默认）" if value == "balanced" else title, value)
    capability.setCurrentIndex(max(0, capability.findData(current.capability_mode)))
    capability.setMinimumWidth(ui_px(164))
    cap_row = option(chat_input, "默认能力模式", capability, "控制回答详略与篇幅预算（所有模型适用）")
    cap_row.search_text += " 能力 性能 快速 均匀 极致 fast balanced thorough"

    queue_send = SegmentedChoice(
        tuple((title, value) for title, value, _desc in QUEUE_SEND_MODES),
        current.queue_send_mode,
    )
    queue_send.setObjectName("settingsQueueSendMode")
    option(chat_input, "后续消息", queue_send, "忙碌时立即引导或排队发送")

    send_shortcut = SegmentedChoice(
        (("Enter", "enter"), ("Ctrl+Enter", "ctrl_enter")),
        current.send_shortcut,
    )
    send_shortcut.setObjectName("settingsSendShortcut")
    send_row = option(chat_input, "发送快捷键", send_shortcut, "选择输入框发送按键")
    send_row.search_text += " 回车 换行 shortcut enter ctrl 发送"

    general_switches = {}
    reply_review_sw = SettingsSwitch()
    reply_review_sw.setObjectName("settingsReplyReview")
    reply_review_sw.setChecked(current.reply_review_enabled)
    reply_review_row = option(chat_input, "回复智能审校", reply_review_sw, "自动精简末尾多余尾话")
    reply_review_row.search_text += " 审校 精简 尾话 review"
    general_switches["reply_review_enabled"] = reply_review_sw

    sys_section = section(general, "运行与网络")
    for field, name, title, description, extra_kw in (
        ("notify_on_complete", "settingsNotifyOnComplete", "后台完成提醒",
         "后台完成回复后任务栏闪烁提醒", "通知 提醒 完成"),
        ("prevent_sleep_during_turn", "settingsPreventSleep", "长任务防休眠",
         "任务运行期间阻止电脑自动睡眠", "休眠 唤醒 睡眠 sleep awake"),
    ):
        control = SettingsSwitch()
        control.setObjectName(name)
        control.setChecked(getattr(current, field))
        row = option(sys_section, title, control, description)
        row.search_text += " " + extra_kw
        general_switches[field] = control

    proxy_state = {"url": getattr(current, "proxy_url", "")}
    proxy_btn = action_button("配置", "settingsProxyConfig", lambda: _open_proxy_dialog())
    proxy_row = option(sys_section, "网络代理", proxy_btn, "跟随系统环境变量")
    proxy_row.search_text += " 代理 proxy http https socks 翻墙 网络"

    def _refresh_proxy_row():
        val = str(proxy_state["url"] or "").strip()
        proxy_btn.setText("修改" if val else "配置")
        proxy_row.findChild(QLabel, "settingDescription").setText(
            f"当前代理：{val}" if val else "跟随系统环境变量"
        )

    def _open_proxy_dialog():
        from codepulse.glass.form import FormDialog

        dlg = FormDialog(
            root,
            title="网络代理",
            hint="留空则跟随系统环境变量",
            width=400,
        )
        field_wrap = QWidget(dlg)
        fbox = QVBoxLayout(field_wrap)
        fbox.setContentsMargins(0, 0, 0, 0)
        fbox.setSpacing(6)
        fbox.addWidget(note("代理地址", 12))

        edit = QLineEdit(proxy_state["url"], field_wrap)
        edit.setObjectName("settingsProxyInput")
        edit.setPlaceholderText("http://127.0.0.1:7890")
        edit.setFixedHeight(ui_px(38))
        edit.setFont(ui_font(13, 400))
        theme.style_widget(
            edit,
            "QLineEdit { background:@wash; color:@ink; border:1px solid @line;"
            " border-radius:9px; padding:0 14px; font-size:13px; }"
            "QLineEdit:focus { border-color:@line_strong; background:@wash; }",
        )
        fbox.addWidget(edit)
        dlg.add_body(field_wrap)
        dlg.footer.setContentsMargins(0, ui_px(8), 0, 0)

        clear_btn = dlg.add_footer("清空", edit.clear, "danger")
        clear_btn.setObjectName("settingsProxyClear")
        dlg.footer.addStretch(1)
        dlg.add_footer("取消", dlg.reject, "ghost")

        def _save_proxy():
            proxy_state["url"] = edit.text().strip()[:512]
            if commit() is False:
                return
            _refresh_proxy_row()
            show_feedback(
                "保存成功 · 已启用自定义网络代理" if proxy_state["url"] else "保存成功 · 已恢复系统环境变量代理",
                ok=True,
            )
            dlg.accept()

        edit.returnPressed.connect(_save_proxy)
        save_btn = dlg.add_footer("保存", _save_proxy, "primary")
        save_btn.setObjectName("settingsProxySave")
        QTimer.singleShot(0, edit.setFocus)
        dlg.exec()

    _refresh_proxy_row()
    general.addStretch()

    # ── 外观：主题三卡片（浅色/深色/跟随系统）、排版字体与对话展示 ─────
    theme_section = section(appearance, "主题外观", box=False)
    theme_cards = ModeCardGroup(
        (
            ("浅色", "light", "清透明亮工作区", "light"),
            ("深色", "dark", "静谧沉浸深邃区", "dark"),
            ("跟随系统", "system", "随系统深浅色切换", "system"),
        ),
        current.theme,
    )
    theme_cards.setObjectName("appearance_theme")
    theme_cards.search_text = "主题 外观 浅色 深色 跟随系统 light dark system"
    theme_section.addWidget(theme_cards)

    typography_section = section(appearance, "字体与排版")
    font_family = AnimatedComboBox()
    font_family.setObjectName("appearance_chat_font_family")
    for family in CHAT_FONT_CHOICES:
        font_family.addItem(family, family)
    family_index = font_family.findData(current.chat_font_family)
    if family_index < 0:
        font_family.addItem(current.chat_font_family, current.chat_font_family)
        family_index = font_family.count() - 1
    font_family.setCurrentIndex(max(0, family_index))
    font_family.setMinimumWidth(180)
    font_family_row = option(typography_section, "正文字体", font_family, "对话消息与输入框使用的文字字体")
    font_family_row.search_text += " 字体 font family"

    size = FontSizeChoice(current.chat_font_size)
    size.setObjectName("appearance_chat_font_size")
    size_row = option(typography_section, "字号大小", size, "统一调整界面与正文字号")
    size_row.search_text += " 字体 font size"

    code_font_size = CodeFontSizeChoice(current.code_font_size)
    code_font_size.setObjectName("appearance_code_font_size")
    code_size_row = option(typography_section, "代码与终端字号", code_font_size,
                           "右侧代码、对比与终端字体大小")
    code_size_row.search_text += " 代码 终端 字号 等宽 font code diff"

    surface_section = section(appearance, "界面与滚动条")
    glass_opacity = GlassOpacityChoice(current.glass_opacity)
    glass_opacity.setObjectName("appearance_glass_opacity")
    glass_row = option(surface_section, "面板玻璃不透明度", glass_opacity, "调整主界面面板的半透明遮罩浓度")
    glass_row.search_text += " 透明 玻璃 毛玻璃 opacity"

    scrollbar_width = ScrollbarWidthChoice(current.scrollbar_width)
    scrollbar_width.setObjectName("appearance_scrollbar_width")
    scroll_row = option(surface_section, "滚动条宽度", scrollbar_width, "调整对话区与工作区右侧滚动条宽度")
    scroll_row.search_text += " scrollbar 宽度"

    b._appearance_controls.update(
        theme=theme_cards,
        chat_font_family=font_family,
        chat_font_size=size,
        code_font_size=code_font_size,
        glass_opacity=glass_opacity,
        scrollbar_width=scrollbar_width,
    )

    wallpaper_section = section(appearance, "壁纸与视觉效果")
    from codepulse.desktop.settings.desktop_wallpaper_picker import build_wallpaper_section
    root.wallpaper_section = build_wallpaper_section(
        wallpaper_section, option=option, window=w, builder=b, commit=commit,
    )

    def _open_transparent_theme():
        from codepulse.desktop.settings.desktop_plugins import open_theme_configuration
        open_theme_configuration(w)

    theme_plugin_btn = action_button("配置", "settingsOpenThemeConfig", _open_transparent_theme)
    theme_plugin_desc = ("当前已启用动态壁纸与玻璃特效" if current.wallpaper_effects_enabled
                         else "开启动态壁纸、蓝色透明界面与启动动画")
    theme_plugin_row = option(wallpaper_section, "透明主题与动效", theme_plugin_btn, theme_plugin_desc)
    theme_plugin_row.search_text += " 透明主题 动态壁纸 启动动画 插件"

    chat_display = section(appearance, "对话展示与滚动")
    for field, name, title, description, extra_kw in (
        ("show_usage", "settingsUsage", "Token 用量", "每轮展示 Token 用量", "token 消耗 用量"),
        ("show_elapsed", "settingsElapsed", "响应耗时", "每轮展示响应耗时", "耗时 时间"),
        ("show_thinking", "settingsThinking", "推理过程", "展示模型思考内容", "thinking"),
        ("expand_activity_details", "settingsExpandActivity", "默认展开过程",
         "默认展开思考与工具记录", "过程 折叠 展开"),
        ("stream_animation", "settingsStreamAnimation", "流式显示动效",
         "关闭后直接显示内容", "打字机 动画"),
        ("auto_scroll_chat", "settingsAutoScrollChat", "自动跟随底部",
         "生成回复时自动滚到底部", "滚动 自动滚动 跟随"),
        ("smooth_scroll", "settingsSmoothScroll", "平滑滚轮滚动",
         "滚轮缓动滚动，关闭后直达", "平滑 滚动 缓动 滚轮 smooth"),
    ):
        control = SettingsSwitch()
        control.setObjectName(name)
        control.setChecked(getattr(current, field))
        row = option(chat_display, title, control, description)
        row.search_text += " " + extra_kw
        general_switches[field] = control
    appearance.addStretch()

    def preview():
        b._appearance.theme = theme_cards.currentData() or b._appearance.theme
        b._appearance.chat_font_family = font_family.currentData() or font_family.currentText()
        b._appearance.chat_font_size = size.value()
        b._appearance.code_font_size = code_font_size.value()
        b._appearance.glass_opacity = glass_opacity.value()
        b._appearance.scrollbar_width = scrollbar_width.value()
        w._preview_appearance(b._appearance, b.appearance_changed_fields())

    def apply_appearance(*_):
        preview()
        commit()

    b._preview_flush = preview
    theme_cards.currentIndexChanged.connect(lambda *_: commit())
    font_family.currentIndexChanged.connect(apply_appearance)
    size.currentIndexChanged.connect(apply_appearance)
    code_font_size.currentIndexChanged.connect(apply_appearance)
    glass_opacity.currentIndexChanged.connect(apply_appearance)
    scrollbar_width.currentIndexChanged.connect(apply_appearance)

    # ── 快捷键：独立分组键盘快捷键速查页 ──────────────────────────────
    from codepulse.desktop.shell.desktop_shortcuts import SECTIONS as SHORTCUT_SECTIONS

    for sc_title, sc_rows in SHORTCUT_SECTIONS:
        sc_section = section(shortcuts_page, sc_title)
        for action_name, keys in sc_rows:
            caps_host = QWidget()
            caps_box = QHBoxLayout(caps_host)
            caps_box.setContentsMargins(0, 0, 0, 0)
            caps_box.setSpacing(6)
            for key_str in keys:
                cap = QLabel(key_str)
                cap.setObjectName("settingsKeycap")
                cap.setFont(ui_font(12, 400))
                cap.setProperty("preserveTypography", True)
                caps_box.addWidget(cap, 0, Qt.AlignmentFlag.AlignVCenter)
            sc_row = option(sc_section, action_name, caps_host, "")
            sc_row.search_text += " 快捷键 热键 keybind shortcut " + " ".join(keys).casefold()
    shortcuts_page.addStretch()

    # ── 工作区与数据：终端配置、会话存档导出、Worktree 与自检 ─────────
    term_section = section(workspace_page, "内置终端与代码")
    terminal_shell_combo = AnimatedComboBox()
    terminal_shell_combo.setObjectName("settingsTerminalShell")
    for title, value, _desc in TERMINAL_SHELL_MODES:
        terminal_shell_combo.addItem(title, value)
    terminal_shell_combo.setCurrentIndex(max(0, terminal_shell_combo.findData(current.terminal_shell)))
    terminal_shell_combo.setMinimumWidth(ui_px(164))
    term_shell_row = option(term_section, "默认终端 Shell", terminal_shell_combo,
                            "内置终端默认启动的 Shell")
    term_shell_row.search_text += " 终端 shell bash cmd powershell 命令行"

    terminal_scrollback_choice = TerminalScrollbackChoice(current.terminal_scrollback)
    terminal_scrollback_choice.setObjectName("settingsTerminalScrollback")
    term_scroll_row = option(term_section, "终端历史缓冲行数", terminal_scrollback_choice,
                             "终端保留的最大回看行数")
    term_scroll_row.search_text += " 终端 回滚 缓冲 scrollback history 行数"

    code_wrap_switch = SettingsSwitch()
    code_wrap_switch.setObjectName("settingsCodeWordWrap")
    code_wrap_switch.setChecked(current.code_word_wrap)
    code_wrap_row = option(term_section, "代码视图自动换行", code_wrap_switch,
                           "关闭后长代码行支持横向滚动")
    code_wrap_row.search_text += " 代码 换行 word wrap 编辑器 横向滚动"
    general_switches["code_word_wrap"] = code_wrap_switch

    def _checkpoint_summary():
        history = getattr(w, "file_history", None)
        snaps = list(getattr(history, "snapshots", []) or []) if history is not None else []
        return f"当前会话已记录 {len(snaps)} 个快照" if snaps else "编辑前自动保留可回滚快照"

    ckpt_switch = SettingsSwitch()
    ckpt_switch.setObjectName("settingsAutoCheckpoints")
    ckpt_switch.setChecked(current.auto_checkpoints_enabled)
    ckpt_row = option(term_section, "自动保存撤销快照", ckpt_switch, _checkpoint_summary())
    ckpt_row.search_text += " 检查点 快照 回滚 checkpoint snapshot 撤销"
    general_switches["auto_checkpoints_enabled"] = ckpt_switch

    data_section = section(workspace_page, "环境与数据管理")

    def _session_archive_stats():
        try:
            from codepulse.sessions import list_sessions
            items = list_sessions(w.project, client="desktop")
            total_bytes = sum(
                (Path(s.path).stat().st_size if Path(s.path).exists() else 0)
                for s in items
            )
            kb = max(1, round(total_bytes / 1024)) if total_bytes else 0
            return items, kb
        except Exception:
            return [], 0

    def _refresh_session_stats():
        items, kb = _session_archive_stats()
        export_session_btn.setEnabled(bool(items))
        session_stats_row.findChild(QLabel, "settingDescription").setText(
            f"当前项目 {len(items)} 个会话（约 {kb} KB）" if items else "当前项目暂无桌面会话存档"
        )

    def _export_latest_session():
        items, _kb = _session_archive_stats()
        if not items:
            return
        latest = items[0]
        chosen, _ = QFileDialog.getSaveFileName(
            root,
            "导出最近会话",
            str(Path(w.project) / f"{latest.id}.md"),
            "Markdown (*.md)",
        )
        if not chosen:
            return
        try:
            from codepulse.sessions import load_session
            messages = load_session(latest.path)
            lines = [f"# {latest.title or latest.id}", ""]
            for msg in messages:
                role = "用户" if msg.role == "user" else "助手"
                text = getattr(msg, "text", lambda: "")() if callable(getattr(msg, "text", None)) else str(getattr(msg, "content", ""))
                lines.append(f"## {role}\n\n{text.strip()}\n")
            Path(chosen).write_text("\n".join(lines), encoding="utf-8")
            show_feedback("保存成功 · 已导出最近会话为 Markdown", ok=True)
        except Exception as exc:
            show_feedback(f"导出失败：{exc}", ok=False)

    export_session_btn = action_button("导出", "settingsExportSession", _export_latest_session)
    session_stats_row = option(data_section, "会话存档与导出", export_session_btn, "当前项目暂无桌面会话存档")
    session_stats_row.search_text += " 会话 导出 数据 清理 存储 archive export"
    _refresh_session_stats()

    def _worktree_list():
        mgr = getattr(w, "worktree_manager", None)
        if mgr is not None:
            try:
                return list(mgr.list())
            except Exception:
                return []
        wt_dir = Path(w.project) / ".codepulse" / "worktrees"
        if wt_dir.is_dir():
            return [p for p in wt_dir.iterdir() if p.is_dir()]
        return []

    def _refresh_worktree_badge():
        wts = _worktree_list()
        wt_row.findChild(QLabel, "settingDescription").setText(
            f"当前有 {len(wts)} 个活跃隔离工作树" if wts else "当前无活跃隔离工作树"
        )
        wt_prune_btn.setEnabled(bool(wts) and getattr(w, "worktree_manager", None) is not None)

    def _prune_worktrees():
        mgr = getattr(w, "worktree_manager", None)
        if mgr is None:
            return
        import asyncio
        from datetime import datetime
        try:
            removed = asyncio.run(mgr.sweep_stale(datetime.now()))
            _refresh_worktree_badge()
            show_feedback(f"保存成功 · 已清理 {len(removed)} 个闲置 Worktree" if removed else "暂无可清理的无改动 Worktree", ok=True)
        except Exception as exc:
            show_feedback(f"清理 Worktree 失败：{exc}", ok=False)

    wt_prune_btn = action_button("清理闲置", "settingsWorktreePrune", _prune_worktrees)
    wt_row = option(data_section, "隔离工作区清理", wt_prune_btn, "当前无活跃隔离工作区副本")
    wt_row.search_text = "git worktree 隔离工作区 清理 worktree 副本 清理"
    _refresh_worktree_badge()

    doctor_report = QFrame()
    doctor_report.setObjectName("settingsDoctorReport")
    doctor_report_layout = QVBoxLayout(doctor_report)
    doctor_report_layout.setContentsMargins(14, 12, 14, 12)
    doctor_report_layout.setSpacing(4)
    doctor_report_label = note("", 12)
    doctor_report_label.setObjectName("settingsDoctorText")
    doctor_report_layout.addWidget(doctor_report_label)
    doctor_report.setVisible(False)

    def _on_doctor_done(_tone: str, status_text: str, report_text: str):
        from shiboken6 import isValid
        if not isValid(root):
            return
        doctor_btn.setEnabled(True)
        doctor_btn.setText("重新检查")
        doctor_row.findChild(QLabel, "settingDescription").setText(f"自检结果：{status_text}")
        if report_text:
            doctor_report_label.setText(report_text)
            doctor_report.setVisible(True)
            finish_surface(doctor_report)

    def _run_doctor():
        import asyncio
        from codepulse.desktop.chat.desktop_doctor import run_doctor_check
        doctor_btn.setEnabled(False)
        doctor_btn.setText("检查中…")

        def _execute():
            try:
                model_name = (w.providers[w.provider_index].model
                              if 0 <= getattr(w, "provider_index", -1) < len(getattr(w, "providers", [])) else "")
                summary, _items = asyncio.run(
                    run_doctor_check(
                        w.project,
                        user_config=getattr(w, "user_config_path", None),
                        log_dir=getattr(w, "log_dir", None),
                        active_cwd=w.project,
                        model_name=model_name,
                        permission_mode=getattr(w, "permission_mode", "default"),
                        probe_mcp=False,
                    )
                )
                report_text = str(summary or "").strip()
                if report_text.startswith("CodePulse 自检报告："):
                    report_text = report_text.split("\n", 1)[1].strip() if "\n" in report_text else report_text
                has_warn = any(word in report_text for word in ("警告", "失败", "异常", "损坏", "不可用"))
                _on_doctor_done(
                    "warning" if has_warn else "positive",
                    "存在提醒" if has_warn else "环境正常",
                    report_text or "全部检查项均正常。",
                )
            except Exception as exc:
                _on_doctor_done("warning", "检查失败", str(exc))

        QTimer.singleShot(0, _execute)

    doctor_btn = action_button("立即检查", "settingsRunDoctor", _run_doctor)
    doctor_row = option(data_section, "环境健康检查", doctor_btn, "检查模型、日志与工作区状态")
    doctor_row.search_text = "环境健康检查 doctor 检查模型 日志 工作区状态 诊断 自检 健康 数据管理"
    data_section.addWidget(doctor_report)

    reset_prefs_btn = action_button("恢复默认", "settingsResetPreferences",
                                    lambda: _reset_preferences_defaults(), danger=True)
    reset_prefs_row = option(data_section, "恢复默认偏好", reset_prefs_btn, "重置交互、外观与终端偏好")
    reset_prefs_row.search_text += " 重置 恢复默认 reset defaults"
    workspace_page.addStretch()

    # ── 规则与记忆：全局自定义指令、长期记忆与项目规范 ────────────────
    style_section = section(memory_page, "全局指令")

    custom_inst_state = {"text": current.custom_instructions}
    custom_inst_btn = action_button("编辑", "settingsEditCustomInstructions", lambda: _open_custom_inst_dialog())
    custom_inst_row = option(
        style_section,
        "全局自定义指令",
        custom_inst_btn,
        "所有项目通用的回答约束",
    )
    custom_inst_row.search_text += " 全局 自定义指令 提示词 system prompt custom instructions"

    def _refresh_custom_inst_row():
        text = str(custom_inst_state["text"] or "").strip()
        custom_inst_btn.setText("编辑" if text else "添加")
        custom_inst_row.findChild(QLabel, "settingDescription").setText(
            _preview_text(
                text,
                "所有项目通用的回答约束",
                count_lines=False,
            )
        )

    def _open_custom_inst_dialog():
        def _save_inst(new_text: str):
            custom_inst_state["text"] = str(new_text or "").strip()[:4000]
            if commit() is False:
                return False
            _refresh_custom_inst_row()
            show_feedback("保存成功 · 已更新全局自定义指令", ok=True)
            return True

        _open_markdown_editor_dialog(
            title="编辑全局自定义指令",
            hint="跨所有本地项目在对话开始时自动注入（最多 4000 字符）",
            initial_text=custom_inst_state["text"],
            placeholder="例如：- 始终使用简洁直接的中文回答。\n- 修改逻辑前先核对并运行对应测试文件。",
            presets=(),
            save_label="保存指令",
            edit_object_name="settingsCustomInstructions",
            save_object_name="settingsCustomInstructionsSave",
            on_save=_save_inst,
            allow_clear=True,
        )

    _refresh_custom_inst_row()
    mem_section = section(memory_page, "长期记忆")
    auto_memory_switch = SettingsSwitch()
    auto_memory_switch.setObjectName("settingsAutoMemory")
    auto_memory_switch.setChecked(current.auto_memory_enabled)
    auto_memory_row = option(mem_section, "自动提取长期记忆", auto_memory_switch,
                             "自动从对话沉淀偏好与经验")
    auto_memory_row.search_text += " 记忆 memory 自动提取 偏好 笔记"
    general_switches["auto_memory_enabled"] = auto_memory_switch

    def _memory_manager():
        manager = getattr(w, "memory_manager", None)
        if manager is not None:
            return manager
        from codepulse.memory.manager import MemoryManager
        return MemoryManager(w.project)

    def _memory_items():
        try:
            return list(_memory_manager().load_all())
        except Exception:
            return []

    mem_items_host = QWidget()
    mem_items_host.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    mem_items_layout = QVBoxLayout(mem_items_host)
    mem_items_layout.setContentsMargins(0, 6, 0, 8)
    mem_items_layout.setSpacing(6)

    def _refresh_memory_badge():
        notes = _memory_items()
        p_n = sum(1 for item in notes if item.scope == "project")
        u_n = sum(1 for item in notes if item.scope == "user")
        memory_clear_btn.setEnabled(p_n > 0)
        mem_storage_row.findChild(QLabel, "settingDescription").setText(
            f"项目 {p_n} 条 · 全局 {u_n} 条" if (p_n or u_n) else "暂无记忆笔记"
        )
        _clear_layout_widgets(mem_items_layout)
        mem_items_host.setVisible(bool(notes))
        if not notes:
            return
        for idx, mem in enumerate(notes[:8]):
            row_card = QFrame()
            row_card.setObjectName("memoryItemRow")
            row_box = QHBoxLayout(row_card)
            row_box.setContentsMargins(12, 8, 10, 8)
            row_box.setSpacing(10)
            scope_pill = QLabel("项目" if mem.scope == "project" else "全局")
            scope_pill.setObjectName("memoryScopePill")
            scope_pill.setFont(ui_font(11, 500))
            scope_pill.setProperty("preserveTypography", True)
            title_part = (mem.name or mem.path.stem).strip()
            desc_part = (mem.description or "").strip()
            summary_text = f"{title_part} — {desc_part}" if desc_part else title_part
            text_lbl = QLabel(summary_text)
            text_lbl.setFont(ui_font(12, 400))
            text_lbl.setProperty("preserveTypography", True)
            text_lbl.setWordWrap(True)
            theme.style_widget(text_lbl, "font-size:12px; color:@text;")
            del_btn = action_button(
                "删除", f"settingsMemoryDelete_{idx}",
                lambda _checked=False, target_note=mem: _delete_memory_note(target_note),
                quiet_danger=True,
            )
            row_box.addWidget(scope_pill, 0, Qt.AlignmentFlag.AlignVCenter)
            row_box.addWidget(text_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
            row_box.addWidget(del_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            mem_items_layout.addWidget(row_card)
            if getattr(root, "_preferences_ready", False):
                finish_surface(row_card)

    def _delete_memory_note(target_note):
        try:
            _memory_manager().apply([{
                "action": "delete",
                "level": target_note.scope,
                "filename": target_note.path.name,
            }])
            _refresh_memory_badge()
            show_feedback(f"已删除记忆：{target_note.name or target_note.path.stem}", ok=True)
        except Exception as exc:
            show_feedback(f"删除记忆失败：{exc}", ok=False)

    def _rebuild_memory_index():
        try:
            _memory_manager().rebuild_index()
            _refresh_memory_badge()
            show_feedback("保存成功 · 已重建长期记忆索引", ok=True)
        except Exception as exc:
            show_feedback(f"重建记忆索引失败：{exc}", ok=False)

    def _clear_project_memory():
        confirm_fn = getattr(w, "_confirm", None)
        if callable(confirm_fn):
            confirmed = confirm_fn("清空项目记忆", "将删除当前项目 .codepulse/memory 下的全部记忆笔记，此操作不可撤销。", "清空")
        else:
            confirmed = QMessageBox.question(root, "清空项目记忆", "确定删除当前项目的全部长期记忆笔记？") == QMessageBox.StandardButton.Yes
        if not confirmed:
            return
        _memory_manager().clear("project")
        _refresh_memory_badge()
        show_feedback("保存成功 · 已清空当前项目记忆", ok=True)

    memory_rebuild_btn = action_button("重建索引", "settingsMemoryRebuild", _rebuild_memory_index)
    memory_clear_btn = action_button("清空项目", "settingsMemoryClearProject", _clear_project_memory, danger=True)
    mem_ops_host = QWidget()
    mem_ops_box = QHBoxLayout(mem_ops_host)
    mem_ops_box.setContentsMargins(0, 0, 0, 0)
    mem_ops_box.setSpacing(8)
    for item_w in (memory_rebuild_btn, memory_clear_btn):
        mem_ops_box.addWidget(item_w, 0, Qt.AlignmentFlag.AlignVCenter)
    mem_storage_row = option(mem_section, "已存记忆与索引", mem_ops_host, "暂无记忆笔记")
    mem_storage_row.search_text += " 记忆 索引 清空 删除 存储 memory rebuild"
    mem_section.addWidget(mem_items_host)
    _refresh_memory_badge()

    rules_section = section(memory_page, "项目规则与技能")

    def _user_data_dir():
        from codepulse.config import user_config_path
        return user_config_path(getattr(w, "user_config_path", None)).parent

    def _project_rules_path():
        root_dir = Path(w.project)
        for candidate in (root_dir / "CODEPULSE.md", root_dir / ".codepulse" / "CODEPULSE.md"):
            if candidate.exists():
                return candidate
        return None

    def _load_project_rules_text():
        found = _project_rules_path()
        if found is None:
            return None, ""
        try:
            return found, found.read_text(encoding="utf-8")
        except Exception:
            return found, ""

    rules_edit_btn = action_button("编辑", "settingsEditProjectRules", lambda: _open_project_rules_dialog())
    rules_row = option(
        rules_section,
        "项目规范",
        rules_edit_btn,
        "为当前项目配置协作约定（CODEPULSE.md）",
    )
    rules_row.search_text += " 项目规范 规则 协作 instructions codepulse.md claude.md 编辑"

    def _refresh_project_rules_row():
        found, text = _load_project_rules_text()
        rules_edit_btn.setText("编辑" if found is not None else "创建")
        rules_row.findChild(QLabel, "settingDescription").setText(
            _preview_text(
                text,
                "已创建空规则文件" if found is not None else "当前仓库的开发与测试约定",
                count_lines=True,
            )
        )

    def _open_project_rules_dialog():
        found, text = _load_project_rules_text()
        initial = text or (
            "# 项目协作规范（CODEPULSE.md）\n\n"
            "- 修改代码前先核对受影响模块的现有单元测试。\n"
        )

        def _save_rules(new_text: str):
            target = found or (Path(w.project) / "CODEPULSE.md")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_text, encoding="utf-8")
            except Exception as exc:
                show_feedback(f"保存项目规则失败：{exc}", ok=False)
                return False
            _refresh_project_rules_row()
            show_feedback("保存成功 · 已写入项目规则 CODEPULSE.md", ok=True)
            return True

        _open_markdown_editor_dialog(
            title="编辑项目规范（CODEPULSE.md）",
            hint="保存在当前项目的 CODEPULSE.md，启动对话时自动注入上下文",
            initial_text=initial,
            placeholder="- 编写当前项目的目录结构约定、禁止修改边界、构建与测试命令等。",
            presets=(),
            save_label="保存规则",
            edit_object_name="settingsProjectRulesEdit",
            save_object_name="settingsProjectRulesSave",
            on_save=_save_rules,
            allow_clear=False,
        )

    _refresh_project_rules_row()

    def _skill_name(item):
        meta = getattr(item, "meta", None)
        return str(getattr(meta, "name", None) or getattr(item, "name", None) or "").strip()

    def _skills_info():
        catalog = getattr(w, "skills_catalog", None)
        if catalog is None:
            return 0, []
        try:
            items = list(catalog.list())
            names = [name for item in items if (name := _skill_name(item))]
            return len(items), names
        except Exception:
            names = [str(n) for n in getattr(catalog, "names", lambda: [])() if n]
            return len(names), names

    def _skills_desc_text(names):
        if not names:
            return "暂无可用本地技能"
        return f"已加载 {len(names)} 个可用技能"

    def _refresh_skills():
        catalog = getattr(w, "skills_catalog", None)
        if catalog is not None and hasattr(catalog, "reload"):
            try:
                catalog.reload(w.project)
            except Exception as exc:
                show_feedback(f"刷新技能失败：{exc}", ok=False)
                return
        n, names = _skills_info()
        skills_row.findChild(QLabel, "settingDescription").setText(_skills_desc_text(names))
        show_feedback(f"保存成功 · 已扫描 {n} 个可用技能", ok=True)

    _n_skills, skill_names = _skills_info()
    skills_btn = action_button("刷新", "settingsRefreshSkills", _refresh_skills)
    skills_row = option(rules_section, "扩展技能", skills_btn,
                        _skills_desc_text(skill_names))
    skills_row.search_text += " 技能 skills 模板 扩展 规则 codepulse.md"
    memory_page.addStretch()

    # ── 权限与安全：独立分类（执行授权、确认策略与项目信任） ──────────
    auth_section = section(permissions, "执行授权")
    permission = AnimatedComboBox()
    permission.setObjectName("settingsPermission")
    for title, value, _description, _icon in PERMISSION_CHOICES:
        permission.addItem(title, value)
    if permission.findData(current.permission_mode) < 0 and current.permission_mode:
        # 保留诸如 plan / acceptEdits 等非下拉常规项，避免修改其他设置时将其覆写成 default。
        extra_labels = {"plan": "仅规划", "acceptEdits": "自动接受编辑"}
        permission.addItem(extra_labels.get(current.permission_mode, current.permission_mode), current.permission_mode)
    permission.setCurrentIndex(max(0, permission.findData(current.permission_mode)))
    permission.setMinimumWidth(ui_px(164))
    perm_row = option(auth_section, "默认权限", permission, "文件修改与命令授权方式")
    perm_row.search_text += " 操作授权 权限 安全"

    confirm_full = SettingsSwitch()
    confirm_full.setObjectName("settingsConfirmFullAccess")
    confirm_full.setChecked(current.confirm_full_access)
    confirm_row = option(auth_section, "切换完全访问时确认", confirm_full,
                         "开启「完全访问」前弹窗确认")
    confirm_row.search_text += " 安全 确认 完全访问 授权"
    general_switches["confirm_full_access"] = confirm_full

    os_sandbox_switch = SettingsSwitch()
    os_sandbox_switch.setObjectName("settingsOsSandbox")
    os_sandbox_switch.setChecked(current.os_sandbox_enabled)
    sandbox_row = option(auth_section, "系统命令沙箱", os_sandbox_switch,
                         "隔离命令权限与系统资源范围")
    sandbox_row.search_text += " 沙箱 sandbox 隔离 系统安全 命令"
    general_switches["os_sandbox_enabled"] = os_sandbox_switch

    rules_perm_section = section(permissions, "命令与工具放行规则")
    perm_rules_add_open_btn = action_button("添加", "settingsPermRuleAddOpen", lambda: _open_add_perm_rule_dialog())
    perm_rules_row = option(
        rules_perm_section,
        "命令放行与拦截规则",
        perm_rules_add_open_btn,
        "按命令模式自动允许或拦截",
    )
    perm_rules_row.search_text += " 允许 拦截 白名单 黑名单 allow deny 规则 放行 permissions.yaml"

    perm_rules_list_host = QWidget()
    perm_rules_list_host.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    perm_rules_list_box = QVBoxLayout(perm_rules_list_host)
    perm_rules_list_box.setContentsMargins(0, 6, 0, 8)
    perm_rules_list_box.setSpacing(6)
    rules_perm_section.addWidget(perm_rules_list_host)

    def _reload_live_permission():
        live_perm = getattr(w, "live_permission", None)
        if live_perm is not None and hasattr(live_perm, "reload_rules"):
            try:
                live_perm.reload_rules()
            except Exception:
                pass

    def _refresh_perm_rules():
        from codepulse.permission.persist import list_user_rules

        entries = list_user_rules(_user_data_dir())
        perm_rules_row.findChild(QLabel, "settingDescription").setText(
            f"已配置 {len(entries)} 条个人放行与拦截规则"
            if entries else "按命令模式自动允许或拦截"
        )
        _clear_layout_widgets(perm_rules_list_box)
        perm_rules_list_host.setVisible(bool(entries))
        if not entries:
            return
        for idx, item in enumerate(entries[:20]):
            card = QFrame()
            card.setObjectName("permRuleItem")
            card_box = QHBoxLayout(card)
            card_box.setContentsMargins(12, 7, 10, 7)
            card_box.setSpacing(10)
            eff = item["effect"]
            pill = QLabel("ALLOW" if eff == "allow" else "DENY")
            pill.setObjectName("permEffectAllow" if eff == "allow" else "permEffectDeny")
            pill.setFont(ui_font(11, 500))
            pill.setProperty("preserveTypography", True)
            rule_lbl = QLabel(item["rule"])
            rule_lbl.setFont(ui_font(12, 400))
            rule_lbl.setProperty("preserveTypography", True)
            theme.style_widget(rule_lbl, "font-size:12px; color:@text;")
            rm_btn = action_button(
                "删除", f"settingsPermRuleDelete_{idx}",
                lambda _checked=False, r=item["rule"], e=eff: _delete_perm_rule(r, e),
                quiet_danger=True,
            )
            card_box.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
            card_box.addWidget(rule_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
            card_box.addWidget(rm_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            perm_rules_list_box.addWidget(card)
            if getattr(root, "_preferences_ready", False):
                finish_surface(card)

    def _delete_perm_rule(rule_expr: str, effect: str):
        from codepulse.permission.persist import remove_user_rule

        remove_user_rule(_user_data_dir(), rule_expr, effect)
        _reload_live_permission()
        _refresh_perm_rules()
        show_feedback(f"已删除规则：{rule_expr}", ok=True)

    def _open_add_perm_rule_dialog():
        from codepulse.permission.persist import persist_user_rule
        from codepulse.desktop.settings.desktop_settings_style import bind_crisp_surfaces, style_combo_popups
        from codepulse.glass.form import FormDialog

        dlg = FormDialog(
            root,
            title="添加放行规则",
            hint="按命令或路径模式自动允许或拦截",
            width=420,
        )
        dlg.setObjectName("settingsPermRuleDialog")

        top_row = QWidget(dlg)
        top_box = QHBoxLayout(top_row)
        top_box.setContentsMargins(0, 0, 0, 0)
        top_box.setSpacing(12)

        col_eff = QVBoxLayout()
        col_eff.setContentsMargins(0, 0, 0, 0)
        col_eff.setSpacing(6)
        col_eff.addWidget(note("执行动作", 12))
        perm_rule_effect = SegmentedChoice((("允许", "allow"), ("拦截", "deny")), "allow", parent=top_row)
        perm_rule_effect.setObjectName("settingsPermRuleEffect")
        perm_rule_effect.setFixedHeight(ui_px(36))
        col_eff.addWidget(perm_rule_effect)

        col_tool = QVBoxLayout()
        col_tool.setContentsMargins(0, 0, 0, 0)
        col_tool.setSpacing(6)
        col_tool.addWidget(note("适用工具", 12))
        perm_rule_tool = AnimatedComboBox(top_row)
        perm_rule_tool.setObjectName("settingsPermRuleTool")
        for label_text, tool_id in (
            ("命令行 run", "run"),
            ("文件编辑 edit", "edit"),
            ("文件写入 write", "write"),
            ("文件读取 read", "read"),
            ("网页抓取 web_fetch", "web_fetch"),
        ):
            perm_rule_tool.addItem(label_text, tool_id)
        perm_rule_tool.setFixedHeight(ui_px(36))
        theme.style_widget(
            perm_rule_tool,
            "QComboBox { background:@wash; color:@ink; border:1px solid @line;"
            " border-radius:9px; padding:0 28px 0 12px; font-size:13px; }"
            "QComboBox:hover { border-color:@line_strong; background:@hover; }"
            "QComboBox::drop-down { width:24px; border:none; background:transparent; }",
        )
        col_tool.addWidget(perm_rule_tool)

        top_box.addLayout(col_eff, 0)
        top_box.addLayout(col_tool, 1)
        dlg.add_body(top_row)

        pat_wrap = QWidget(dlg)
        pat_box = QVBoxLayout(pat_wrap)
        pat_box.setContentsMargins(0, 0, 0, 0)
        pat_box.setSpacing(6)
        pat_box.addWidget(note("匹配模式（可选，留空匹配全部）", 12))

        perm_rule_pattern = QLineEdit(pat_wrap)
        perm_rule_pattern.setObjectName("settingsPermRulePattern")
        perm_rule_pattern.setFixedHeight(ui_px(38))
        perm_rule_pattern.setFont(ui_font(13, 400))
        theme.style_widget(
            perm_rule_pattern,
            "QLineEdit { background:@wash; color:@ink; border:1px solid @line;"
            " border-radius:9px; padding:0 14px; font-size:13px; }"
            "QLineEdit:focus { border-color:@line_strong; background:@wash; }",
        )

        def _sync_placeholder():
            tool_id = perm_rule_tool.currentData()
            hints = {
                "run": "pytest * 或 git status",
                "edit": "src/**",
                "write": "tests/**",
                "read": "docs/**",
                "web_fetch": "github.com/*",
            }
            perm_rule_pattern.setPlaceholderText(hints.get(tool_id, "输入匹配模式"))

        perm_rule_effect.currentIndexChanged.connect(_sync_placeholder)
        perm_rule_tool.currentIndexChanged.connect(_sync_placeholder)
        _sync_placeholder()
        pat_box.addWidget(perm_rule_pattern)
        dlg.add_body(pat_wrap)

        err_label = QLabel("", dlg)
        err_label.setFont(ui_font(12, 400))
        theme.style_widget(err_label, "color:@danger_ink; font-size:12px; background:transparent;")
        err_label.setVisible(False)
        dlg.add_body(err_label)

        dlg.footer.setContentsMargins(0, ui_px(8), 0, 0)
        dlg.footer.addStretch(1)
        dlg.add_footer("取消", dlg.reject, "ghost")

        def _submit_rule():
            eff = perm_rule_effect.currentData() or "allow"
            tool_name = perm_rule_tool.currentData() or "run"
            pat = perm_rule_pattern.text().strip() or "*"
            try:
                persist_user_rule(_user_data_dir(), eff, tool_name, pat)
            except Exception as exc:
                err_label.setText(f"规则无效：{exc}")
                err_label.setVisible(True)
                return
            _reload_live_permission()
            _refresh_perm_rules()
            show_feedback("保存成功 · 已更新命令与工具放行规则", ok=True)
            dlg.accept()

        perm_rule_pattern.returnPressed.connect(_submit_rule)
        add_btn = dlg.add_footer("添加规则", _submit_rule, "primary")
        add_btn.setObjectName("settingsPermRuleAdd")
        style_combo_popups(dlg)
        bind_crisp_surfaces(dlg)
        QTimer.singleShot(0, perm_rule_pattern.setFocus)
        return dlg.exec()

    _refresh_perm_rules()

    trust_section = section(permissions, "项目信任与隔离")

    def _refresh_project_policy():
        try:
            from codepulse.permission.rule import RuleSet
            policies = RuleSet(w.project).policies
        except Exception:
            policies = []
        if not policies:
            policy_btn.setVisible(False)
            policy_row.findChild(QLabel, "settingDescription").setText("当前项目无扩权规则")
        else:
            pending_count = sum(1 for item in policies if getattr(item, "pending", False))
            policy_btn.setVisible(True)
            policy_btn.setEnabled(True)
            policy_row.findChild(QLabel, "settingDescription").setText(
                f"{pending_count} 份扩权规则待确认" if pending_count else f"已加载 {len(policies)} 份扩权规则"
            )

    def _open_policy_review():
        menu = getattr(w, "permission_menu", None)
        if menu is not None and hasattr(menu, "request_policy_review"):
            menu.request_policy_review()
            _refresh_project_policy()

    policy_btn = action_button("查看配置", "settingsProjectPermissionPolicy", _open_policy_review)
    policy_row = option(trust_section, "项目权限配置", _button_slot_host(policy_btn), "当前项目无扩权规则")
    policy_row.search_text += " 权限 配置 规则 信任"
    _refresh_project_policy()

    def _trust_path():
        return getattr(w, "config_trust_path", None)

    def _refresh_config_trust():
        try:
            from codepulse import config_trust
            trust_map = config_trust.load_trust(_trust_path())
            trusted = str(Path(w.project).resolve()) in trust_map
        except Exception:
            trusted = False
        config_trust_btn.setVisible(trusted)
        config_trust_btn.setEnabled(trusted)
        config_trust_row.findChild(QLabel, "settingDescription").setText(
            "已信任项目自定义端点，可随时撤销" if trusted else "默认隔离项目自定义端点"
        )

    def _revoke_config_trust():
        from codepulse import config_trust
        config_trust.forget_project(_trust_path(), w.project)
        reload_fn = getattr(w, "_reload_model_config", None)
        if callable(reload_fn):
            reload_fn()
        _refresh_config_trust()
        show_feedback("保存成功 · 已撤销当前项目的路由配置信任", ok=True)

    config_trust_btn = action_button("撤销信任", "settingsProjectConfigTrust", _revoke_config_trust)
    config_trust_row = option(trust_section, "项目配置路由信任", _button_slot_host(config_trust_btn), "默认隔离项目自定义端点")
    config_trust_row.search_text += " 路由 信任 安全 配置"
    _refresh_config_trust()

    def _open_mcp_category():
        select_category(category_index["mcp"])

    def _mcp_trust_desc():
        try:
            from codepulse.desktop.settings.desktop_mcp import mcp_server_rows
            project_rows = [
                r for r in mcp_server_rows(
                    w.project, user_config=getattr(w, "user_config_path", None),
                    trust_path=getattr(w, "mcp_trust_path", None),
                ) if r["origin"] == "project"
            ]
            if not project_rows:
                return "当前项目无项目级 MCP 服务"
            trusted_n = sum(1 for r in project_rows if r["trusted"])
            pending_n = len(project_rows) - trusted_n
            if pending_n:
                return f"{pending_n} 项项目服务待信任"
            return f"已信任 {trusted_n} 项项目级服务"
        except Exception:
            return "管理项目级 MCP 服务信任"

    mcp_trust_btn = action_button("管理服务", "settingsProjectMcpTrust", _open_mcp_category)
    mcp_trust_row = option(trust_section, "项目 MCP 服务信任", mcp_trust_btn, _mcp_trust_desc())
    mcp_trust_row.search_text += " mcp 信任 安全 服务"

    def _hooks_summary():
        engine = getattr(w, "hook_engine", None)
        rules_n = len(getattr(engine, "rules", []) or []) if engine is not None else 0
        pending_n = len(getattr(w, "pending_hook_rules", []) or [])
        if pending_n:
            return "待确认", f"已启用 {rules_n} 条 · {pending_n} 条待 `/hooks allow`"
        if rules_n:
            return f"{rules_n} 条生效", "生命周期回调 Hook 已启用"
        return "未配置", "可在 hooks.yaml 配置生命周期回调"

    hk_text, hk_desc = _hooks_summary()
    hooks_lbl = QLabel(hk_text)
    hooks_lbl.setObjectName("settingsHooksStatus")
    hooks_lbl.setFont(ui_font(12, 400))
    hooks_lbl.setProperty("preserveTypography", True)
    theme.style_widget(hooks_lbl, "font-size:12px; color:@muted; background:transparent;")
    hooks_row = option(trust_section, "生命周期 Hooks", hooks_lbl, hk_desc)
    hooks_row.search_text += " hooks 钩子 生命周期 事件"

    trusted_dirs_list_host = QWidget()
    trusted_dirs_list_host.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    trusted_dirs_list_box = QVBoxLayout(trusted_dirs_list_host)
    trusted_dirs_list_box.setContentsMargins(0, 4, 0, 8)
    trusted_dirs_list_box.setSpacing(6)

    def _refresh_trusted_dirs():
        from codepulse.permission.persist import local_directories

        dirs = local_directories(w.project)
        trusted_dirs_row.findChild(QLabel, "settingDescription").setText(
            f"已授权 {len(dirs)} 个项目外目录" if dirs else "暂无项目外授权目录"
        )
        _clear_layout_widgets(trusted_dirs_list_box)
        trusted_dirs_list_host.setVisible(bool(dirs))
        if not dirs:
            return
        for idx, dpath in enumerate(dirs[:12]):
            dcard = QFrame()
            dcard.setObjectName("trustedDirItem")
            dbox = QHBoxLayout(dcard)
            dbox.setContentsMargins(12, 7, 10, 7)
            dbox.setSpacing(10)
            dlbl = QLabel(str(dpath))
            dlbl.setFont(ui_font(12, 400))
            dlbl.setProperty("preserveTypography", True)
            dlbl.setWordWrap(True)
            theme.style_widget(dlbl, "font-size:12px; color:@text;")
            drm = action_button(
                "移除", f"settingsTrustedDirRemove_{idx}",
                lambda _checked=False, target_dir=dpath: _remove_trusted_dir(target_dir),
                quiet_danger=True,
            )
            dbox.addWidget(dlbl, 1, Qt.AlignmentFlag.AlignVCenter)
            dbox.addWidget(drm, 0, Qt.AlignmentFlag.AlignVCenter)
            trusted_dirs_list_box.addWidget(dcard)
            if getattr(root, "_preferences_ready", False):
                finish_surface(dcard)

    def _add_trusted_dir():
        from codepulse.permission.persist import persist_local_directory

        chosen = QFileDialog.getExistingDirectory(root, "选择受信任附加目录", str(w.project))
        if not chosen:
            return
        persist_local_directory(w.project, chosen)
        _reload_live_permission()
        _refresh_trusted_dirs()
        show_feedback("保存成功 · 已授权附加工作目录", ok=True)

    def _remove_trusted_dir(target_dir: str):
        from codepulse.permission.persist import forget_local_directory

        forget_local_directory(w.project, target_dir)
        _reload_live_permission()
        _refresh_trusted_dirs()
        show_feedback("已移除授权目录", ok=True)

    trusted_dir_btn = action_button("添加", "settingsTrustedDirAdd", _add_trusted_dir)
    trusted_dirs_row = option(trust_section, "受信任附加目录", trusted_dir_btn, "暂无项目外授权目录")
    trusted_dirs_row.search_text += " 目录 白名单 附加目录 受信任 workspace folder"
    trust_section.addWidget(trusted_dirs_list_host)
    _refresh_trusted_dirs()
    permissions.addStretch()

    # ── 模型（惰性构建） ──────────────────────────────────────────────
    # General preferences must not wait for model imports, workflow YAML, or
    # construction of hidden ComfyUI forms. Each visit builds models at most once.
    model_page = provider = default_reasoning = auto_compact_switch = None
    compact_state = {"enabled": current.auto_compact_enabled}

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
        nonlocal model_page, provider, default_reasoning, auto_compact_switch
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

                # 在列表与媒体引擎下方追加全局默认推理强度选项（未单独指定模型档位时生效）。
                if models.count() > 0:
                    last_item = models.itemAt(models.count() - 1)
                    if last_item is not None and last_item.spacerItem() is not None:
                        models.takeAt(models.count() - 1)
                reasoning_section = section(models, "推理与上下文配置")
                reasoning_combo = AnimatedComboBox()
                reasoning_combo.setObjectName("settingsDefaultReasoningLevel")
                reasoning_combo.addItem("跟随模型默认", "")
                for level in REASONING_LEVELS:
                    reasoning_combo.addItem(REASONING_TITLES.get(level, level.title()), level)
                active_level = getattr(w.preferences, "default_reasoning_level", "")
                reasoning_combo.setCurrentIndex(max(0, reasoning_combo.findData(active_level)))
                reasoning_combo.setMinimumWidth(ui_px(164))
                reasoning_row = option(
                    reasoning_section, "默认推理强度", reasoning_combo,
                    "仅推理模型适用，控制内部思考深度",
                )
                reasoning_row.search_text += " 推理 思考 reasoning effort"
                reasoning_combo.currentIndexChanged.connect(commit)

                compact_ctrl = SettingsSwitch()
                compact_ctrl.setObjectName("settingsAutoCompact")
                compact_ctrl.setChecked(compact_state["enabled"])
                compact_row = option(
                    reasoning_section, "长对话自动压缩上下文", compact_ctrl,
                    "接近上下文上限时自动归纳摘要",
                )
                compact_row.search_text += " 上下文 压缩 摘要 compact context"

                def _on_compact_toggled(checked):
                    compact_state["enabled"] = bool(checked)
                    commit()

                compact_ctrl.toggled.connect(_on_compact_toggled)
                auto_compact_switch = compact_ctrl
                models.addStretch()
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
        model_page, provider, default_reasoning = candidate, combo, reasoning_combo
        b._models_page = model_page
        finish_surface(models.parentWidget())

    # ── 工具 & MCP 服务（各自惰性构建，独立分类） ────────────────────
    tool_states = {name: name in current.enabled_tools for name in BUILTIN_TOOLS}
    tools_ready = False
    mcp_ready = False
    builtin_tools = None
    mcp_tools = None
    tools_search_text = tools_search_keywords()
    try:
        from codepulse.config import mcp_server_names
        mcp_keywords = ' '.join(sorted(mcp_server_names(w.project, user_config=getattr(w, 'user_config_path', None))))
    except Exception:
        mcp_keywords = ''
    mcp_search_text = 'mcp 服务 工具服务 添加服务 添加工具服务 全部测试 stdio http 项目级 用户级 自带 ' + mcp_keywords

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
            builtin_tools.build_advanced()
            tools.addStretch()
            finish_surface(tools.parentWidget())
        tools_ready = True

    def ensure_mcp():
        nonlocal mcp_ready, mcp_tools
        if mcp_ready:
            return
        with hold_typography(mcp_page.parentWidget(), fonts=False):
            from codepulse.desktop.settings.desktop_mcp_settings import McpToolsSection
            page_index = category_index['mcp']
            mcp = McpToolsSection(
                app_window=w, page_layout=mcp_page, make_section=section,
                register_row=lambda row: rows.append((page_index, row)),
                rows_list=rows, sections_list=sections, notify=show_feedback)
            mcp.build()
            mcp.on_refreshed = lambda: search_settings(search.text())
            b._mcp_tools_section = mcp
            mcp_tools = mcp
            mcp_page.addStretch()
            finish_surface(mcp_page.parentWidget())
        mcp_ready = True

    def _reset_preferences_defaults():
        confirm_fn = getattr(w, "_confirm", None)
        if callable(confirm_fn):
            ok_reset = confirm_fn(
                "恢复默认偏好",
                "将通用、外观、工作区与终端、自动记忆偏好恢复为默认值（保留模型配置、账号和 MCP 服务）。",
                "恢复默认",
            )
        else:
            ok_reset = QMessageBox.question(root, "恢复默认偏好", "确定将通用与外观等偏好恢复为默认值？") == QMessageBox.StandardButton.Yes
        if not ok_reset:
            return
        defaults = Preferences()
        with QSignalBlocker(capability):
            capability.setCurrentIndex(max(0, capability.findData(defaults.capability_mode)))
        with QSignalBlocker(queue_send):
            queue_send.setCurrentIndex(max(0, queue_send.findData(defaults.queue_send_mode)))
        with QSignalBlocker(send_shortcut):
            send_shortcut.setCurrentIndex(max(0, send_shortcut.findData(defaults.send_shortcut)))
        with QSignalBlocker(permission):
            permission.setCurrentIndex(max(0, permission.findData(defaults.permission_mode)))
        with QSignalBlocker(terminal_shell_combo):
            terminal_shell_combo.setCurrentIndex(max(0, terminal_shell_combo.findData(defaults.terminal_shell)))
        with QSignalBlocker(terminal_scrollback_choice):
            terminal_scrollback_choice.setValue(defaults.terminal_scrollback)
        custom_inst_state["text"] = defaults.custom_instructions
        _refresh_custom_inst_row()
        proxy_state["url"] = defaults.proxy_url
        _refresh_proxy_row()
        compact_state["enabled"] = defaults.auto_compact_enabled
        if auto_compact_switch is not None:
            with QSignalBlocker(auto_compact_switch):
                auto_compact_switch.setChecked(defaults.auto_compact_enabled)
        if default_reasoning is not None:
            with QSignalBlocker(default_reasoning):
                default_reasoning.setCurrentIndex(max(0, default_reasoning.findData(defaults.default_reasoning_level)))
        with QSignalBlocker(theme_cards):
            theme_cards.setCurrentIndex(max(0, theme_cards.findData(defaults.theme)))
        with QSignalBlocker(font_family):
            font_family.setCurrentIndex(max(0, font_family.findData(defaults.chat_font_family)))
        with QSignalBlocker(size):
            size.setValue(defaults.chat_font_size)
        with QSignalBlocker(code_font_size):
            code_font_size.setValue(defaults.code_font_size)
        with QSignalBlocker(glass_opacity):
            glass_opacity.setValue(defaults.glass_opacity)
        with QSignalBlocker(scrollbar_width):
            scrollbar_width.setValue(defaults.scrollbar_width)
        for field, ctrl in general_switches.items():
            with QSignalBlocker(ctrl):
                ctrl.setChecked(getattr(defaults, field))
        if builtin_tools is not None:
            builtin_tools.reset_defaults()
        else:
            tool_states.clear()
            tool_states.update({name: name in defaults.enabled_tools for name in BUILTIN_TOOLS})
        preview()
        if commit() is not False:
            show_feedback("保存成功 · 已恢复默认偏好设置", ok=True)

    empty = QWidget()
    empty_layout = QVBoxLayout(empty)
    empty_layout.setSpacing(12)
    empty_layout.addStretch()
    empty_layout.addWidget(note("没有匹配的选项。试试“字体”“权限”“MCP”或工具名称。", 14), alignment=Qt.AlignmentFlag.AlignCenter)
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
        elif name == "mcp":
            ensure_mcp()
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
        # Search metadata is cheap; materialize lazy pages only when a
        # result can be shown, including searches made before visiting the tab.
        if query and query in tools_search_text.casefold():
            ensure_tools()
        if query and query in mcp_search_text.casefold():
            ensure_mcp()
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
        tokens = query.split() if query else []
        for index, title, frame in reversed(sections):
            mcp_toolbar_match = (
                bool(query)
                and index == category_index['mcp']
                and title == "服务管理"
                and all(any(tok in kw for kw in ("服务管理", "添加服务", "添加工具服务", "全部测试", "全部", "已启用", "已停用", "mcp"))
                        for tok in tokens)
            )
            card_group_match = any(
                query in getattr(group, "search_text", "")
                for group in frame.findChildren(ModeCardGroup)
            )
            frame.setVisible(not query or index in matching_categories or query in title.casefold()
                             or mcp_toolbar_match or card_group_match
                             or any(row.isVisibleTo(frame) for row in frame.findChildren(SettingRow)))
        if mcp_tools is not None:
            mcp_tools.set_search_active(bool(query))
            if query:
                for _index, _title, frame in sections:
                    if _index == category_index['mcp'] and any(r.isVisibleTo(frame) for r in frame.findChildren(SettingRow)):
                        frame.setVisible(True)
        if not query:
            if stack.currentWidget() is empty:
                show_category(categories.currentRow())
            return
        tokens = query.split()
        category_keywords = (
            ("general", ("通用", "通用设置", "能力", "快速", "均匀", "极致", "队列", "发送", "快捷键", "回车", "审校", "提醒", "休眠", "代理", "proxy", "网络")),
            ("appearance", ("外观", "appearance", "主题", "浅色", "深色", "跟随系统", "system", "字号", "字体", "代码", "font", "玻璃", "透明", "滚动条", "壁纸", "wallpaper", "透明主题", "用量", "耗时", "推理", "过程", "流式", "滚动", "平滑")),
            ("shortcuts", ("快捷键", "热键", "shortcut", "keybind", "ctrl", "enter", "esc")),
            ("workspace", ("工作区", "工作区与数据", "终端", "shell", "bash", "powershell", "cmd", "缓冲", "换行", "检查点", "快照", "撤销", "worktree", "诊断", "自检", "健康", "doctor", "导出", "会话", "数据管理", "恢复默认", "重置")),
            ("memory", ("规则与记忆", "自定义指令", "提示词", "记忆", "memory", "索引", "规范", "项目规则", "codepulse.md", "技能", "skills", "保存规则", "删除记忆")),
            ("permissions", ("权限与安全", "权限", "授权", "沙箱", "sandbox", "完全访问", "安全", "信任", "规则", "放行", "允许", "拦截", "allow", "deny", "白名单", "目录", "附加目录", "hooks")),
            (profile_page.NAME, ("个人资料", "账号", "头像", "昵称", "用户名", "邮箱", "profile", "account")),
            ("models", ("模型", "连接", "服务商", "密钥", "apikey", "api key", "接口", "添加", "编辑", "测试",
                        "推理强度", "压缩", "上下文", "compact", "图片生成", "生图", "image", "视频生成", "video", "服务接入", "comfyui", "局域网", "工作流")),
            ("mcp", ("mcp", "mcp 服务", "工具服务", "添加服务", "添加工具服务", "全部测试")),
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

    capability.currentIndexChanged.connect(commit)
    queue_send.currentIndexChanged.connect(commit)
    send_shortcut.currentIndexChanged.connect(commit)
    terminal_shell_combo.currentIndexChanged.connect(commit)
    terminal_scrollback_choice.currentIndexChanged.connect(commit)
    permission.currentIndexChanged.connect(commit)
    for control in general_switches.values():
        control.toggled.connect(commit)

    def _flush_pending_all():
        if model_page is not None:
            return model_page.flush_pending()
        return True

    root.flush_pending_edits = _flush_pending_all

    b._collect = lambda: replace(
        b._baseline,
        provider_index=provider.currentIndex() if provider is not None else w.provider_index,
        theme=theme_cards.currentData() or b._baseline.theme,
        capability_mode=capability.currentData(),
        permission_mode=permission.currentData(),
        queue_send_mode=queue_send.currentData(),
        send_shortcut=send_shortcut.currentData(),
        terminal_shell=terminal_shell_combo.currentData(),
        terminal_scrollback=terminal_scrollback_choice.value(),
        proxy_url=proxy_state["url"],
        custom_instructions=custom_inst_state["text"],
        auto_compact_enabled=compact_state["enabled"],
        default_reasoning_level=(default_reasoning.currentData() if default_reasoning is not None
                                 else b._baseline.default_reasoning_level),
        chat_font_family=font_family.currentData() or font_family.currentText(),
        chat_font_size=size.value(),
        code_font_size=code_font_size.value(),
        glass_opacity=glass_opacity.value(),
        scrollbar_width=scrollbar_width.value(),
        **{field: control.isChecked()
           for field, control in general_switches.items()},
        enabled_tools=tuple(name for name in BUILTIN_TOOLS if tool_states[name]),
    )
    finish_surface(root)
    # 字体定稿之后再判一次形态：横排标签的行宽是按最终字度量出来的。
    apply_responsive_nav()
    root._preferences_ready = True
    return root
