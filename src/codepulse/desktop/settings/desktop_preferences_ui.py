"""Task-oriented preference workspace, independent of the chat shell layout."""
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QEvent, QObject, QRectF, QSize, QTimer, QSignalBlocker
from PySide6.QtGui import QFontMetricsF, QIcon, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QStackedWidget, QStyle, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

from codepulse.capability import CAPABILITY_MODES
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.settings.desktop_settings_widgets import (
    CenteredSettingsPage, CodeFontSizeChoice, FontSizeChoice, GlassOpacityChoice,
    ModeCardGroup, SegmentedChoice, SettingRow, SettingsSwitch,
)
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, ui_font
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS
from codepulse.desktop.settings.desktop_tools_settings import BuiltinToolsSection, tools_search_text as tools_search_keywords
from codepulse.desktop.chat.desktop_permissions import PERMISSION_CHOICES
from codepulse.font_catalog import CHAT_FONT_CHOICES
from codepulse.preferences import (
    Preferences, TERMINAL_SHELL_MODES,
)
from codepulse.reasoning import REASONING_LEVELS, REASONING_TITLES


# 设置页的分类表。顺序同时是**导航顺序**与 `QStackedWidget` 序号：`build_settings`
# 按这张表建导航项、也按同一张表建页面，行号与页面下标因此永远一致。
# 打开设置默认落到「通用设置」。
#
# 第二个字段是**导航标签**，不是页面大标题：侧栏只有 172px 宽，四个「X与Y」
# 式的复合名（规则与记忆 / 权限与安全）排在一起会读成一堵字墙，所以这里一律
# 收成单个概念词。页面自己的大标题仍由 `scrolling_page(...)` 传完整说法。
CATEGORY_DEFS = (
    ("general", "通用", "settings_general"),
    ("appearance", "外观", "settings_appearance"),
    ("memory", "记忆", "settings_memory"),
    ("permissions", "权限", "settings_permissions"),
    ("models", "模型", "settings_models"),
    ("tools", "工具", "settings_tools"),
    ("mcp", "MCP", "settings_mcp"),
)

# 侧边栏视觉分组标签（索引为该组首项在 CATEGORY_DEFS 中的下标）。
# 「基础」不叫「常规」：分组名和组内第一项「通用」撞义，读起来像重复了一行。
NAV_GROUP_HEADERS = {
    0: "基础",
    2: "智能体",
    4: "扩展",
}

# 面板宽度低于这个值，分类条从左侧竖排折成顶部横排（见 `apply_responsive_nav`）。
# 常规窗口（≥550）走左侧竖排，宿窗口压窄（如 700×560 / 620×540）时自动折到顶部。
NAV_COMPACT_WIDTH = 550
NAV_SIDEBAR_WIDTH = 184
NAV_ITEM_WIDTH = 156
# 顶部横排形态：分类行高、上下内边距，以及并进同一行的搜索框宽度。
COMPACT_ROW_HEIGHT = 32
COMPACT_MARGIN_Y = 6
COMPACT_SEARCH_WIDTH = 132
# 竖排分类行的排版尺寸。行高与主侧栏的会话行同口径（32 行高、胶囊上下各内缩
# 1px → 30 高的胶囊、相邻两行之间留 2px 的缝），两块侧栏放在一起才不会一块松
# 一块紧。
NAV_ROW_HEIGHT = 32
NAV_PILL_INSET = 1
NAV_PILL_RADIUS = 8
# 文字左缘相对胶囊的缩进：分组标题和分类行共用同一个值，侧栏因此只有一条
# 竖直的起始线。
NAV_TEXT_INSET = 11
# 分组标题的纵向节奏：标题盒本身只比字形高一点，上间距负责把上一组隔开。
# 标题下面**不留**额外间距——分类行自己还有 9px 的顶部留白，再补一段就会让
# 标题跟它的第一行散开，看上去像上一组的尾巴。第一组紧跟搜索框，上间距收窄。
NAV_HEADER_HEIGHT = 14
NAV_HEADER_FIRST_GAP = 8
NAV_HEADER_GAP = 16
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
        # 主题卡片换档要走右上角扩散过渡（与顶栏按钮同一条视觉路线）。标记必须在
        # 提交链动任何控件状态**之前**立好——遮罩晚一步罩下，重贴卡住的那一秒里
        # 屏幕上就是新旧两个选中态并存。非主题改动不立标记，安静落账。
        theme_control = b._appearance_controls.get("theme")
        if theme_control is not None and theme_control.currentData() not in (None, b._baseline.theme):
            from codepulse.desktop.theme.desktop_theme_transition import (
                is_theme_transition_active,
                queue_theme_switch,
            )

            selected_theme = theme_control.currentData()
            if is_theme_transition_active(w):
                queue_theme_switch(w, selected_theme)
                with QSignalBlocker(theme_control):
                    theme_control.setCurrentIndex(theme_control.findData(b._baseline.theme))
                b._appearance.theme = b._baseline.theme
                return True
            w._ui_theme_switch_pending = True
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
        # 提交没走成，动画标记不能留着：否则下一次无关的主题同步会莫名扩散一次。
        w._ui_theme_switch_pending = False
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
    navigation.setFixedWidth(ui_px(NAV_SIDEBAR_WIDTH))
    nav = QVBoxLayout(navigation)
    nav.setContentsMargins(ui_px(14), ui_px(10), ui_px(14), ui_px(14))
    nav.setSpacing(ui_px(6))
    search = QLineEdit()
    search.setObjectName("settingsSearch")
    search.setPlaceholderText("查找选项")
    search.setClearButtonEnabled(True)
    nav.addWidget(search)
    categories = QListWidget()
    categories.setObjectName("settingsCategories")
    from codepulse.desktop.theme.desktop_ui import enable_item_view_hover, mark_hover_passthrough
    enable_item_view_hover(categories)
    categories.setCursor(Qt.CursorShape.PointingHandCursor)
    categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    categories.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    categories.setHorizontalScrollMode(QListView.ScrollMode.ScrollPerPixel)
    categories.setIconSize(QSize(0, 0))
    # 分类的身份用**名字**表达，下标只是它在导航里的位置：窗口层要跳「个人资料」
    # 时传名字，别处调整分类顺序不会把跳转指到别人身上。
    category_defs = CATEGORY_DEFS
    category_index = {name: index for index, (name, _title, _symbol) in enumerate(category_defs)}
    category_items = tuple((title, symbol) for _name, title, symbol in category_defs)

    def header_extra(row):
        """分组首行额外占用的高度（标题区）；其余行是 0。"""
        if row not in NAV_GROUP_HEADERS:
            return 0
        gap = NAV_HEADER_FIRST_GAP if row == 0 else NAV_HEADER_GAP
        return ui_px(gap + NAV_HEADER_HEIGHT)

    for row_idx, (title, _symbol) in enumerate(category_items):
        item = QListWidgetItem(title)
        item.setSizeHint(QSize(ui_px(NAV_ITEM_WIDTH), ui_px(NAV_ROW_HEIGHT) + header_extra(row_idx)))
        categories.addItem(item)
    # ── 两种导航形态 ──────────────────────────────────────────────────
    # 竖排（常规）：左侧 204px 简洁纯文字分类条（带轻量分组标题）。
    # 横排（窄窗）：顶部一行文字标签，搜索框按剩余宽度决定去留。
    # 判断依据是**面板宽度**：面板尺寸已经按可视区域钳过，它窄就说明真的没地方了。
    nav_mode = {"compact": None, "search": None}

    def nav_item_size(compact, title="", row=0):
        if compact:
            # 行宽 = 文字墨迹 + 左右缩进（胶囊 1 + 文字 11，各两倍）+ 相邻胶囊之间
            # 的 2px 缝，再留一点余量，delegate 才不会把标签省略成「个人…」。
            metrics = QFontMetricsF(ui_font(13, 400))
            return QSize(max(ui_px(44), round(metrics.horizontalAdvance(title)) + ui_px(32)),
                         ui_px(COMPACT_ROW_HEIGHT))
        return QSize(ui_px(NAV_ITEM_WIDTH), ui_px(NAV_ROW_HEIGHT) + header_extra(row))

    class _GroupedNavDelegate(QStyledItemDelegate):
        """分类条整行自绘：分组小标题 + 分类胶囊。

        行的排版**不再**交给 QSS 的 `::item` 内边距。那是"上下留白不一样"的
        根因：样式表按 `padding:5px` + `border:1px` 给 30px 的行切出 18px 的
        文字盒，而 13px 中文字体的行盒比它高，Qt 只能把行盒挤进盒里再居中，
        字形墨迹于是整体下坠 2~3px。这里把胶囊和墨迹都自己算：胶囊高度由
        `NAV_ROW_HEIGHT` 定，文字用 `draw_sidebar_text` 做**墨迹**居中（顺带
        走 ARGB 图层，深色底上没有彩色次像素毛边），上下留白因此永远等距。
        """

        def __init__(self, view):
            super().__init__(view)
            self._font_key = None
            self._fonts = (None, None, None)

        def _prepare_fonts(self):
            key = typography.ui_scale()
            if key != self._font_key:
                # 未选中 / 选中 / 分组标题。选中只加半档字重、不换字号：字一变宽
                # 就会让同一行的文字在点击瞬间"跳"一下。
                self._fonts = (ui_font(13, 400), ui_font(13, 500),
                               ui_font(10.5, 500, tracking=1.0))
                self._font_key = key
            return self._fonts

        def paint(self, painter, option_v, index):
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            item_font, strong_font, header_font = self._prepare_fonts()
            compact = bool(nav_mode["compact"])
            row_idx = index.row()
            rect = QRectF(option_v.rect)
            if not compact and row_idx in NAV_GROUP_HEADERS:
                gap = ui_px(NAV_HEADER_FIRST_GAP if row_idx == 0 else NAV_HEADER_GAP)
                header_rect = QRectF(rect.left() + ui_px(NAV_TEXT_INSET), rect.top() + gap,
                                     max(0.0, rect.width() - 2 * ui_px(NAV_TEXT_INSET)),
                                     ui_px(NAV_HEADER_HEIGHT))
                painter.setFont(header_font)
                painter.setPen(theme.token_color("muted"))
                typography.draw_sidebar_text(
                    painter, header_rect, NAV_GROUP_HEADERS[row_idx],
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                )
                rect = QRectF(rect.left(), header_rect.bottom(), rect.width(),
                              ui_px(NAV_ROW_HEIGHT))
            inset = ui_px(NAV_PILL_INSET)
            pill = rect.adjusted(inset, inset, -inset, -inset)
            selected = bool(option_v.state & QStyle.StateFlag.State_Selected)
            hovered = bool(option_v.state & QStyle.StateFlag.State_MouseOver)
            if selected:
                theme.paint_surface(painter, pill, ui_px(NAV_PILL_RADIUS),
                                    fill=theme.token_color("sidebar_selected"),
                                    border="session_selected_border")
            elif hovered:
                theme.paint_surface(painter, pill, ui_px(NAV_PILL_RADIUS),
                                    fill=theme.token_color("hover"), border=None)
            font = strong_font if selected else item_font
            text_inset = ui_px(NAV_TEXT_INSET)
            width = max(0, pill.width() - 2 * text_inset)
            text = QFontMetricsF(font).elidedText(index.data() or "",
                                                  Qt.TextElideMode.ElideRight, round(width))
            painter.setFont(font)
            painter.setPen(theme.token_color("ink" if selected else "ink_soft"))
            typography.draw_sidebar_text(
                painter, QRectF(pill.left() + text_inset, pill.top(), width, pill.height()),
                text, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )
            painter.restore()

    categories.setItemDelegate(_GroupedNavDelegate(categories))

    def apply_nav_metrics(compact):
        """按当前形态刷新行尺寸；主题刷新（`refresh_icons`）也要走这里。"""
        for index, (title, _symbol) in enumerate(category_items):
            item = categories.item(index)
            item.setIcon(QIcon())
            item.setSizeHint(nav_item_size(compact, title, index))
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
            nav.setContentsMargins(ui_px(14), ui_px(10), ui_px(14), ui_px(14))
            nav.setSpacing(ui_px(6))
            navigation.setMinimumHeight(0)
            navigation.setMaximumHeight(UNBOUNDED)
            navigation.setFixedWidth(ui_px(NAV_SIDEBAR_WIDTH))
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
            kind = event.type()
            if kind == QEvent.Type.Show:
                apply_responsive_nav()
                self._timer.start()
            elif kind == QEvent.Type.Resize:
                apply_responsive_nav()
            return False

    _nav_watcher = _NavResizeWatcher(root)
    root.installEventFilter(_nav_watcher)
    root._nav_resize_watcher = _nav_watcher

    def refresh_typography():
        compact = bool(nav_mode["compact"])
        if compact:
            nav.setContentsMargins(ui_px(10), ui_px(COMPACT_MARGIN_Y),
                                   ui_px(10), ui_px(COMPACT_MARGIN_Y))
            nav.setSpacing(ui_px(8))
            search.setFixedWidth(ui_px(COMPACT_SEARCH_WIDTH))
            sync_compact_nav_height()
        else:
            nav.setContentsMargins(ui_px(14), ui_px(10), ui_px(14), ui_px(14))
            nav.setSpacing(ui_px(6))
            navigation.setFixedWidth(ui_px(NAV_SIDEBAR_WIDTH))
        apply_nav_metrics(compact)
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
        caption.setProperty('settingsWeight', 700)
        caption.setFont(ui_font(21, 700))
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
    general = scrolling_page(category_index["general"], "通用", "能力档位、发送方式与运行环境")
    appearance = scrolling_page(category_index["appearance"], "外观", "主题模式、字体排版、壁纸与对话展示")
    memory_page = scrolling_page(category_index["memory"], "规则与记忆", "全局自定义指令与长期记忆")
    permissions = scrolling_page(category_index["permissions"], "权限与安全", "授权模式、放行规则与受信任目录")
    models = scrolling_page(category_index["models"], "模型", "配置模型、推理默认档位与媒体生成服务")
    tools = scrolling_page(category_index["tools"], "工具", "管理内置扩展能力与工具开关")
    mcp_page = scrolling_page(category_index["mcp"], "MCP 服务", "管理自带、项目级与用户级 MCP 工具服务")

    card_categories = {
        category_index["general"],
        category_index["appearance"],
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
        (("立即发送", "immediate"), ("排队发送", "queue")),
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

    sys_section = section(general, "运行与环境")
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

    terminal_shell_combo = AnimatedComboBox()
    terminal_shell_combo.setObjectName("settingsTerminalShell")
    for title, value, _desc in TERMINAL_SHELL_MODES:
        terminal_shell_combo.addItem(title, value)
    terminal_shell_combo.setCurrentIndex(max(0, terminal_shell_combo.findData(current.terminal_shell)))
    terminal_shell_combo.setMinimumWidth(ui_px(150))
    term_shell_row = option(sys_section, "默认终端 Shell", terminal_shell_combo,
                            "内置终端默认启动的 Shell")
    term_shell_row.search_text += " 终端 shell bash cmd powershell 命令行"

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
        QTimer.singleShot(0, edit, edit.setFocus)
        dlg.exec()

    _refresh_proxy_row()

    reset_prefs_btn = action_button("恢复默认", "settingsResetPreferences",
                                    lambda: _reset_preferences_defaults(), danger=True)
    reset_prefs_row = option(sys_section, "恢复默认偏好", reset_prefs_btn, "重置通用、外观与终端偏好")
    reset_prefs_row.search_text += " 重置 恢复默认 reset defaults"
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
    font_family.setMinimumWidth(ui_px(180))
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

    code_wrap_switch = SettingsSwitch()
    code_wrap_switch.setObjectName("settingsCodeWordWrap")
    code_wrap_switch.setChecked(current.code_word_wrap)
    code_wrap_row = option(typography_section, "代码视图自动换行", code_wrap_switch,
                           "关闭后长代码行支持横向滚动")
    code_wrap_row.search_text += " 代码 换行 word wrap 编辑器 横向滚动"
    general_switches["code_word_wrap"] = code_wrap_switch

    b._appearance_controls.update(
        theme=theme_cards,
        chat_font_family=font_family,
        chat_font_size=size,
        code_font_size=code_font_size,
    )

    wallpaper_section = section(appearance, "壁纸与质感")
    glass_opacity = GlassOpacityChoice(current.glass_opacity)
    glass_opacity.setObjectName("appearance_glass_opacity")
    glass_row = option(wallpaper_section, "面板玻璃不透明度", glass_opacity, "调整主界面面板的半透明遮罩浓度")
    glass_row.search_text += " 透明 玻璃 毛玻璃 opacity"
    b._appearance_controls["glass_opacity"] = glass_opacity

    from codepulse.desktop.settings.desktop_wallpaper_picker import build_wallpaper_section
    root.wallpaper_section = build_wallpaper_section(
        wallpaper_section, option=option, window=w, builder=b, commit=commit,
    )

    from codepulse.desktop.plugins.registry import list_visual_theme_plugins
    from codepulse.desktop.settings.desktop_plugins import open_plugin_configuration
    for visual_plugin in list_visual_theme_plugins():
        plugin_key = visual_plugin.key
        btn_name = (
            "settingsOpenThemeConfig" if plugin_key == "transparent-theme"
            else f"settingsOpenPluginConfig_{plugin_key}"
        )
        theme_plugin_btn = action_button(
            "配置",
            btn_name,
            lambda _checked=False, k=plugin_key: open_plugin_configuration(w, k),
        )
        theme_plugin_desc = (
            "当前已启用动态壁纸与玻璃特效" if visual_plugin.is_enabled(w)
            else visual_plugin.description
        )
        row_title = "透明主题与动效" if plugin_key == "transparent-theme" else visual_plugin.title
        theme_plugin_row = option(wallpaper_section, row_title, theme_plugin_btn, theme_plugin_desc)
        theme_plugin_row.search_text += f" {visual_plugin.title} {visual_plugin.description} 动态壁纸 启动动画 插件"

    chat_display = section(appearance, "对话展示")
    for field, name, title, description, extra_kw in (
        ("show_usage", "settingsUsage", "Token 用量", "每轮展示 Token 用量", "token 消耗 用量"),
        ("show_thinking", "settingsThinking", "思考状态提示", "等待模型响应时显示简洁的思考状态", "thinking 思考"),
        ("expand_activity_details", "settingsExpandActivity", "默认展开过程",
         "默认展开操作详情", "过程 折叠 展开"),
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

    # ── 规则与记忆：全局自定义指令与长期记忆 ──────────────────────────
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
            row_card.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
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
            mark_hover_passthrough(scope_pill, text_lbl)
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

    memory_clear_btn = action_button("清空项目", "settingsMemoryClearProject", _clear_project_memory, danger=True)
    mem_storage_row = option(mem_section, "已存记忆", memory_clear_btn, "暂无记忆笔记")
    mem_storage_row.search_text += " 记忆 清空 删除 存储 memory"
    mem_section.addWidget(mem_items_host)
    _refresh_memory_badge()

    def _user_data_dir():
        from codepulse.config import user_config_path
        return user_config_path(getattr(w, "user_config_path", None)).parent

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
                         "Windows 限制进程权限、资源和剪贴板，仍可访问用户文件和网络。Linux 和 macOS 限制目录和网络访问。")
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
        runs = getattr(w, "session_runs", None)
        run = runs.current() if runs is not None and hasattr(runs, "current") else None
        if run is not None and getattr(run, "running", False):
            runner = getattr(run, "runner", None)
            run_perm = getattr(runner, "live_permission", None) if runner is not None else None
            if run_perm is not None and run_perm is not live_perm and hasattr(run_perm, "reload_rules"):
                loop = getattr(runner, "loop", None)
                if loop is not None and loop.is_running() and not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(run_perm.reload_rules)
                    except RuntimeError:
                        # The run can finish between the checks and dispatch.
                        if not loop.is_closed():
                            raise
                else:
                    try:
                        run_perm.reload_rules()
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
            card.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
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
            mark_hover_passthrough(pill, rule_lbl)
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
        perm_rule_effect.setFixedHeight(ui_px(34))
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
        perm_rule_tool.setFixedHeight(ui_px(34))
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
        _err_sp = err_label.sizePolicy()
        _err_sp.setRetainSizeWhenHidden(True)
        err_label.setSizePolicy(_err_sp)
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
        QTimer.singleShot(0, perm_rule_pattern, perm_rule_pattern.setFocus)
        return dlg.exec()

    _refresh_perm_rules()

    trust_section = section(permissions, "目录与项目信任")

    def _refresh_project_policy():
        try:
            from codepulse.permission.rule import RuleSet
            policies = RuleSet(w.project).policies
        except Exception:
            policies = []
        has_policies = bool(policies)
        policy_row.setProperty("settingsConditionalHidden", not has_policies)
        policy_row.setVisible(has_policies)
        if has_policies:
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
    policy_row = option(trust_section, "项目权限配置", _button_slot_host(policy_btn), "当前项目扩权规则")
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
        config_trust_row.setProperty("settingsConditionalHidden", not trusted)
        config_trust_row.setVisible(trusted)
        config_trust_btn.setVisible(trusted)
        config_trust_btn.setEnabled(trusted)
        if trusted:
            config_trust_row.findChild(QLabel, "settingDescription").setText("已信任项目自定义端点，可随时撤销")

    def _revoke_config_trust():
        from codepulse import config_trust
        config_trust.forget_project(_trust_path(), w.project)
        reload_fn = getattr(w, "_reload_model_config", None)
        if callable(reload_fn):
            reload_fn()
        _refresh_config_trust()
        show_feedback("保存成功 · 已撤销当前项目的路由配置信任", ok=True)

    config_trust_btn = action_button("撤销信任", "settingsProjectConfigTrust", _revoke_config_trust)
    config_trust_row = option(trust_section, "项目配置路由信任", _button_slot_host(config_trust_btn), "已信任项目自定义端点")
    config_trust_row.search_text += " 路由 信任 安全 配置"
    _refresh_config_trust()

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
            dcard.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            dbox = QHBoxLayout(dcard)
            dbox.setContentsMargins(12, 7, 10, 7)
            dbox.setSpacing(10)
            dlbl = QLabel(str(dpath))
            dlbl.setFont(ui_font(12, 400))
            dlbl.setProperty("preserveTypography", True)
            dlbl.setWordWrap(True)
            theme.style_widget(dlbl, "font-size:12px; color:@text;")
            mark_hover_passthrough(dlbl)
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
                                       user_config=getattr(w, "user_config_path", None),
                                       notify=models_saved, image_path=image_path, video_path=video_path,
                                       config_path=config_path, read_config=snapshot,
                                       scope=w.model_scope,
                                       heading_actions=pages[category_index["models"]].intro_actions,
                                       config_warnings=getattr(getattr(w, "config", None), "warnings", ()))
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
        for field, ctrl in general_switches.items():
            with QSignalBlocker(ctrl):
                ctrl.setChecked(getattr(defaults, field))
        if builtin_tools is not None:
            builtin_tools.stage_defaults()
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
            if row.property("settingsConditionalHidden"):
                row.setVisible(False)
                continue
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
            ("general", ("通用", "通用设置", "能力", "快速", "均匀", "极致", "队列", "排队", "发送", "快捷键", "回车", "提醒", "休眠", "终端", "shell", "bash", "powershell", "cmd", "代理", "proxy", "网络", "恢复默认", "重置")),
            ("appearance", ("外观", "appearance", "主题", "浅色", "深色", "跟随系统", "system", "字号", "字体", "代码", "换行", "word wrap", "font", "玻璃", "透明", "壁纸", "wallpaper", "透明主题", "用量", "推理", "过程")),
            ("memory", ("规则与记忆", "自定义指令", "提示词", "记忆", "memory", "删除记忆")),
            ("permissions", ("权限与安全", "权限", "授权", "沙箱", "sandbox", "完全访问", "安全", "信任", "规则", "放行", "允许", "拦截", "allow", "deny", "白名单", "目录", "附加目录")),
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
    _footer_sp = footer.sizePolicy()
    _footer_sp.setRetainSizeWhenHidden(True)
    footer.setSizePolicy(_footer_sp)
    footer.setVisible(False)
    outer.addWidget(footer)

    def _focus_search():
        if not search.isVisible():
            nav_mode["search"] = True
            search.setVisible(True)
        search.setFocus()
        search.selectAll()

    QShortcut(QKeySequence.StandardKey.Find, root, activated=_focus_search)
    categories.setFocus()

    capability.currentIndexChanged.connect(commit)
    queue_send.currentIndexChanged.connect(commit)
    send_shortcut.currentIndexChanged.connect(commit)
    terminal_shell_combo.currentIndexChanged.connect(commit)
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
        proxy_url=proxy_state["url"],
        custom_instructions=custom_inst_state["text"],
        auto_compact_enabled=compact_state["enabled"],
        default_reasoning_level=(default_reasoning.currentData() if default_reasoning is not None
                                 else b._baseline.default_reasoning_level),
        chat_font_family=font_family.currentData() or font_family.currentText(),
        chat_font_size=size.value(),
        code_font_size=code_font_size.value(),
        glass_opacity=glass_opacity.value(),
        **{field: control.isChecked()
           for field, control in general_switches.items()},
        enabled_tools=tuple(name for name in BUILTIN_TOOLS if tool_states[name]),
    )
    finish_surface(root)
    # 字体定稿之后再判一次形态：横排标签的行宽是按最终字度量出来的。
    apply_responsive_nav()
    root._preferences_ready = True
    return root
