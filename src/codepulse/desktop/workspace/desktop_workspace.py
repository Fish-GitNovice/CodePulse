"""Embedded file explorer, previews and session changes beside the conversation."""
from __future__ import annotations

from pathlib import Path
from contextlib import nullcontext
import inspect
import shutil
import time

from PySide6.QtCore import (QEvent, QPoint, QRect, QRectF, QSize, Qt,
                            QThreadPool, QTimer, Slot)
from PySide6.QtGui import (QKeySequence, QPainter, QShortcut)
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QListWidgetItem, QSizePolicy, QTabBar, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.font_catalog import WORKSPACE_MONO_FONT_STACK_CSS
from codepulse.desktop.theme.desktop_typography import set_ui_size
from codepulse.desktop.theme.svg_icon import svg_pixmap as svg_pixmap
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_icon_spin import attach_spinner, spinner_for
from codepulse.desktop.theme.desktop_scrollbars import (
    RevealScrollBar, ScrollBarOverlay, reveal_scrollbar_style,
)
from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
from codepulse.glass.surface import window_corner_radius, window_surface_path
from codepulse.glass.controls import flat_button
from codepulse.desktop.workspace.desktop_workspace_data import (
    INLINE_VIDEO_SUFFIXES, WorkspaceJob, file_stamp, find_git_root,
    read_preview, search_files,
)
from codepulse.desktop.workspace.desktop_workspace_palette import workspace_bg_token
from codepulse.desktop.workspace.desktop_workspace_changes import WorkspaceChangesController
from codepulse.desktop.workspace.desktop_workspace_panes import (
    CHAT_MIN_WIDTH as CHAT_MIN_WIDTH,
    CanvasPane as CanvasPane,
    CanvasSplitter as CanvasSplitter,
    DiffHighlighter as DiffHighlighter,
    DocumentPreview as DocumentPreview,
    GIT_MUTATING_TOOLS as GIT_MUTATING_TOOLS,
    HTML_SUFFIXES as HTML_SUFFIXES,
    ICONS as ICONS,
    ImageCanvas as ImageCanvas,
    LEGACY_PANEL_FLOOR as LEGACY_PANEL_FLOOR,
    MAX_RICH_MARKDOWN_CHARS as MAX_RICH_MARKDOWN_CHARS,
    PANEL_WIDTH_SCHEME as PANEL_WIDTH_SCHEME,
    SESSION_SOURCE as SESSION_SOURCE,
    TURN_SOURCE as TURN_SOURCE,
    WORKSPACE_COLLAPSE_PULL as WORKSPACE_COLLAPSE_PULL,
    WORKSPACE_CORNER_RADIUS as WORKSPACE_CORNER_RADIUS,
    WORKSPACE_DEFAULT_SHARE as WORKSPACE_DEFAULT_SHARE,
    WORKSPACE_MIN_WIDTH as WORKSPACE_MIN_WIDTH,
    WORKSPACE_RESIZE_GRIP as WORKSPACE_RESIZE_GRIP,
    WORKSPACE_SNAP_DISTANCE as WORKSPACE_SNAP_DISTANCE,
    WorkbenchTabs as WorkbenchTabs,
    WorkspaceEdge as WorkspaceEdge,
    WorkspaceFileModel as WorkspaceFileModel,
    WorkspaceFiles as WorkspaceFiles,
    WorkspaceHandle as WorkspaceHandle,
    WorkspaceSplitter as WorkspaceSplitter,
    _AccordionChevron as _AccordionChevron,
    _BAND_DARK_COLORS as _BAND_DARK_COLORS,
    _ChangeAccordionHeader as _ChangeAccordionHeader,
    _ChangesPromptPage as _ChangesPromptPage,
    _DEFAULT_READ_PREVIEW as _DEFAULT_READ_PREVIEW,
    _FilterCapsule as _FilterCapsule,
    _HairlineSplitter as _HairlineSplitter,
    _HairlineSplitterGrip as _HairlineSplitterGrip,
    _HairlineSplitterHandle as _HairlineSplitterHandle,
    _NEVER_CANCEL as _NEVER_CANCEL,
    _PREVIEW_CACHE_ENTRY_LIMIT as _PREVIEW_CACHE_ENTRY_LIMIT,
    _PREVIEW_CACHE_MAX_BYTES as _PREVIEW_CACHE_MAX_BYTES,
    _PREVIEW_CACHE_MAX_ENTRIES as _PREVIEW_CACHE_MAX_ENTRIES,
    _PREVIEW_LOADING_DELAY_MS as _PREVIEW_LOADING_DELAY_MS,
    _PaneHeaderBar as _PaneHeaderBar,
    _SYNC_FAST_TEXT_LIMIT as _SYNC_FAST_TEXT_LIMIT,
    _TabEdgeFadeOverlay as _TabEdgeFadeOverlay,
    _TabStripViewport as _TabStripViewport,
    _ViewportTransparencyGuard as _ViewportTransparencyGuard,
    _WORKSPACE_FILTER_EVENTS as _WORKSPACE_FILTER_EVENTS,
    _bounded_markdown_preview as _bounded_markdown_preview,
    _build_svg_icon as _build_svg_icon,
    _diff_band_token_formats as _diff_band_token_formats,
    _hairline_fade as _hairline_fade,
    _make_viewport_transparent as _make_viewport_transparent,
    _render_pixmap as _render_pixmap,
    default_panel_width as default_panel_width,
    icon as icon,
    icon_pixmap as icon_pixmap,
    is_html_file as is_html_file,
    paint_icon as paint_icon,
    svg_icon as svg_icon,
    workspace_outline_path as workspace_outline_path,
)

from codepulse.desktop.workspace.desktop_workspace_setup import _WorkspaceSetupMixin
from codepulse.desktop.workspace.desktop_workspace_tabs import _WorkspaceTabsMixin




class FileWorkspace(_WorkspaceSetupMixin, _WorkspaceTabsMixin, QWidget):
    # 标签页种类。图标按种类取，所以每张标签页一眼能看出开的是什么。
    TAB_HOME = "home"          # 新标签页：空面板上的四个动作
    TAB_CHANGES = "changes"    # 本会话的改动（Git 提交进度不在这里）
    TAB_FILE = "file"          # 文件预览（载荷是 Path）
    TAB_WORKSPACE = "workspace"  # 完整项目文件树
    TAB_BROWSER = "browser"      # 内嵌浏览器
    TAB_TERMINAL = "terminal"    # 持久化 PTY 终端
    TAB_BACKGROUND = "background"  # 后台任务的只读输出（载荷是 terminal id）
    TAB_SUBAGENT = "subagent"      # 子智能体运行态与产出详情（载荷是 task id）
    # 这些页没有查看栏要维护，左侧目录默认也不展开（要展开按目录按钮）。
    PLAIN_TABS = (TAB_HOME, TAB_WORKSPACE, TAB_BROWSER, TAB_TERMINAL, TAB_BACKGROUND, TAB_SUBAGENT)

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setObjectName("fileWorkspace")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        # 唯一的下限：拖动、Qt 的物理最小宽度、`width_limits()` 都是同一个 360。
        self.setMinimumWidth(WORKSPACE_MIN_WIDTH)
        self.setMaximumWidth(16_777_215)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        # 主题与字号切换的延迟边界：面板藏在屏幕外时（聊天模式的常态），refresh_widgets
        # 与字号缩放不要再下钻这棵 174+ 控件的子树逐个重抛光；showEvent 里一次性补齐。
        self.setProperty('_codepulseDeferredTheme', True)
        self.dark = theme.is_dark()
        from codepulse.desktop.theme.desktop_scaling import mark_deferred_typography
        mark_deferred_typography(self)
        self.explorer_enabled = False
        self._compact_explorer = False
        self._home_tree = False
        self._explorer_width = max(160, min(360, host._settings.value(
            "workspace/explorer_width", 200, type=int)))
        self._syncing_explorer = False
        self._root = None
        self._context = None
        self._closed = False
        self._jobs = {}
        self._tickets = {"preview": 0, "search": 0, "changes": 0, "commit_menu": 0, "push": 0, "restore": 0}
        self._commit_menu_state = None
        self._pushing = False
        self._change_scope = 'session'
        self._scope_cache = {}
        self._scope_selection = {}
        self._change_ticket_scopes = {}
        self.paths = []
        self._project_previews = {}
        self.active_path = None
        # 运行中交付的成品：右栏要等这一轮说完再自动展开（见
        # `reveal_pending_output`），否则成品面板会和还挂着阶段行的对话并排出现。
        self._pending_output = None
        self._preview_stamp = None
        self._preview_kind = None
        self._preview_cache = {}
        self._preview_cache_bytes = 0
        self._pending_preview_path = None
        self._preview_loading_timer = QTimer(self)
        self._preview_loading_timer.setSingleShot(True)
        self._preview_loading_timer.setInterval(_PREVIEW_LOADING_DELAY_MS)
        self._preview_loading_timer.timeout.connect(self._show_preview_loading)
        # `.html` 的「预览」另走 Chromium（见 `_html_page`）：首个网页产物打开时
        # 才创建，没用过网页的人不必为它付启动开销；启动期 `warm_html_preview()` 可提前就位。
        self._html_preview_page = None
        self._html_warmed = False
        self._image = None
        self.fit, self.zoom = True, 100
        self.change_rows = []
        self._changes_cache = {}
        self._turn_changes = None
        self._turn_title = ''
        self._showing_changes = False
        self.expanded = False
        self._live_resizing = False
        self._changes = WorkspaceChangesController(self)
        self._build()
        # 图片预览画布右键：复制图片 / 图片另存为（见 `build_image_menu`）。
        self.image_menu_popup = None
        self.canvas.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.canvas.customContextMenuRequested.connect(self._show_image_context_menu)
        self._palette_pending = True
        self._animation_palette = theme.animation_enabled()
        self._overlay_revision = theme.overlay_revision()
        self.canvas.dark = self.dark
        self.diff_highlighter.dark = self.dark
        self.file_model.dark = self.dark
        self.hide()
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(1800)
        self._last_git_changes_at = 0.0
        self.poll_timer.timeout.connect(lambda: self.sync_context(from_poll=True))
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(180)
        self.search_timer.timeout.connect(self._search)
        self.toggle_button = flat_button('', None, 'workspaceToggle', size=28,
                                        focus_policy=Qt.FocusPolicy.TabFocus, radius=14)
        self.toggle_button.setCheckable(True)
        self.toggle_button.toggled.connect(self.set_open)
        self.toggle_button.setToolTip("右侧栏 · Ctrl+B")
        self.toggle_button.setAccessibleName("打开右侧栏")
        self.toggle_shortcut = QShortcut(QKeySequence("Ctrl+B"), host, activated=self.toggle_button.click)
        self.escape_shortcut = QShortcut(QKeySequence("Escape"), self, activated=self._escape)
        self.escape_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.refresh_toggle_icon()
        host.main_stack.currentChanged.connect(self.sync_visibility)
        # Panel visibility belongs to this window, not the next application launch.
        self.requested_open = False
        host._settings.remove("workspace/open")
        host.installEventFilter(self)

    def paintEvent(self, event):
        # 文件面板贴着窗口右缘，底边一直到窗口右下角；按矩形填充会把那个
        # 圆角盖成直角（四个角不一致的第二个来源）。
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(window_corner_radius(self)))
            if theme.animation_enabled():
                painter.setClipPath(window_surface_path(self))
                # 壁纸整块只采一次，染色只铺头带以下：过去先整块铺染色、再让
                # 头部重采一遍壁纸把头带的染色"洗掉"，等于每帧多采一次样。
                # 逐像素结果与原来完全一致。
                header_height = self.header.height()
                drawn = False
                try:
                    drawn = theme.paint_animation_backdrop(self, painter, self.rect(), 0)
                except Exception:
                    # 采样失败（壁纸图还没就绪、窗口正在改尺寸）不能把整块面板留成
                    # "什么都没画"：半透明窗口会直接把桌面透出来，比底色难看一百倍。
                    drawn = False
                if drawn:
                    if header_height < self.height():
                        theme.paint_surface(painter,
                                            QRectF(0, header_height, self.width(),
                                                   self.height() - header_height), 0,
                                            fill=theme.animation_surface_color(), border=None)
                else:
                    # 没采到壁纸（动画主题但特效未激活的过渡态）：先铺一层不透明底，
                    # 再叠那层半透明染色。只铺染色的话底下是通明的，一样漏桌面。
                    painter.fillRect(self.rect(), theme.token_color(workspace_bg_token()))
                    theme.paint_surface(painter, QRectF(self.rect()), 0,
                                        fill=theme.animation_surface_color(), border=None)
                # 轮廓单独画：左上角圆角（对话列那侧），其余三角直角。走
                # `paint_surface(radius=0)` 会把左上角也画成直角——用户截的就是它。
                painter.setPen(theme.border_pen('border_strong'))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(workspace_outline_path(painter, self.rect()))
                # The tab strip continues the same wallpaper as the title bar;
                # keep the card tint in the content pane below that shared row.
                from codepulse.glass.surface import paint_effects_header
                paint_effects_header(self, painter, height=header_height,
                                     sample_ground=False)
                return
            header_height = self.header.height() if self.header.isVisible() else 0
            bg_color = theme.token_color(workspace_bg_token())
            header_bg = bg_color
            body_bg = bg_color
            if window_corner_radius(self) == 0:
                if header_bg == body_bg or header_height <= 0:
                    painter.fillRect(event.rect(), body_bg)
                else:
                    header_rect = event.rect().intersected(QRect(0, 0, self.width(), header_height))
                    if not header_rect.isEmpty():
                        painter.fillRect(header_rect, header_bg)
                    body_rect = event.rect().intersected(
                        QRect(0, header_height, self.width(), max(0, self.height() - header_height))
                    )
                    if not body_rect.isEmpty():
                        painter.fillRect(body_rect, body_bg)
            else:
                surface = window_surface_path(self)
                painter.fillPath(surface, body_bg)
                if header_bg != body_bg and header_height > 0:
                    painter.save()
                    painter.setClipPath(surface)
                    painter.fillRect(QRectF(0, 0, self.width(), header_height), header_bg)
                    painter.restore()

    def _sync_surface_opacity(self):
        # Rectangular/maximized panes paint every pixel themselves; avoid Qt
        # clearing their backing store to transparent while Chromium resizes.
        # Rounded window corners still need the normal clipped paint path.
        opaque = window_corner_radius(self) == 0
        if self.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)

    def _tool(self, kind, description, callback, parent_layout, *, scaled=False, radius=13, icon_size=18, size=26):
        item = flat_button('', callback, 'workspaceTool', size=size,
                           focus_policy=Qt.FocusPolicy.TabFocus, radius=radius)
        item.setToolTip(description)
        item.setAccessibleName(description)
        item.setProperty("workspaceIcon", kind)
        item.setProperty("circleTool", True)
        if size != 28:
            item.setProperty("circleSize", str(size))
        item.setIcon(icon(kind, theme.token("muted"), self.devicePixelRatioF(), size=icon_size))
        item.setIconSize(QSize(icon_size, icon_size))
        if kind == "refresh":
            # 刷新类按钮都挂旋转器：按下就转，任务真的结束才落定；静态时图标仍然是
            # 那份多档位 QIcon（`restore` 负责把逐帧动画留下的单档位位图换回去）。
            attach_spinner(
                item, ICONS["refresh"], icon_size=icon_size,
                restore=lambda b=item, k=kind, s=icon_size: b.setIcon(
                    icon(k, theme.token("muted"), b.devicePixelRatioF(), size=s)),
            )
        if scaled:
            # viewer_bar 这类随字号档收缩的条里的按钮（同 attach_button 的
            # 注释）：26 设计 px 写死会在字号 12 时溢出内容区。header 里的
            # 按钮不缩——36 设计 px 的条在最小档（31px）仍装得下 28px 按钮。
            item.setProperty("circleScaled", True)
            set_ui_size(item, size)
        # Clicks should not leave the keyboard-focus grey fill behind. These
        # toolbar actions remain reachable by Tab, like the adjacent controls.
        # 固定 26px 的按钮放进随字号收缩的条里（header 36 / viewer_bar 36），
        # 字号 12 时内容区放不下；无对齐标记时布局把它顶格摆在格顶，中心偏下。
        # 垂直居中在格大于按钮时就是布局默认重心，格小于按钮时也不会顶格——
        # 与 header 里显式 setAlignment(AlignVCenter) 的口径一致（幂等）。
        parent_layout.addWidget(item, 0, Qt.AlignmentFlag.AlignVCenter)
        return item

    def warm_terminal(self):
        """启动画面期间先把终端页的视口和样式初始化一次。

        终端页第一次真正上屏时，QPlainTextEdit 要建视口、滚动条和字体度量，
        会多发一次窗口级 LayoutRequest；主窗口是逐像素透明窗，那一下被 DWM
        重新合成，用户点「打开终端」时看到对话区闪一下（重启后第一次必现）。
        只在面板还没上屏时预热，避免提前把 PTY 拉起来。
        """
        if self._terminal_warmed or self._closed or not self.isHidden():
            return
        self._terminal_warmed = True
        from codepulse.desktop.workspace.desktop_workspace_terminal import ensure_hidden_console
        ensure_hidden_console()
        page = self.terminal_page
        current = self.pages.currentWidget()
        self.pages.setCurrentWidget(page)
        self.sync_scrollbars()
        page.ensurePolished()
        page.output.ensurePolished()
        layout = page.layout()
        if layout is not None:
            layout.activate()
        # 强制渲染一帧：视口、字体度量、backing store 在这里全部就位，
        # 用户第一次切到终端页时不再有任何首次初始化。
        page.output.grab()
        self.pages.setCurrentWidget(current)
        if (current is not None and current is self._html_preview_page
                and not getattr(current, "_unloaded", False) and current.view is not None):
            from codepulse.desktop.workspace.desktop_workspace_browser import _set_page_lifecycle
            _set_page_lifecycle(current.view, active=True)

    def warm_html_preview(self):
        """Pre-attach HtmlPreview's Chromium RHI surface while the main window is hidden.

        Creating a QQuickWidget-backed QWebEngineView after the translucent desktop window
        is visible forces DWM / Qt RHI recomposition, flashing the whole interface once on
        the first HTML preview click after launch.
        """
        if self._html_warmed or self._closed or not self.isHidden():
            return False
        top = self.window()
        if top is not None and top.isVisible():
            return False
        self._html_warmed = True
        page = self._html_page()
        view = page._ensure_view()
        if view is None:
            return False
        from PySide6.QtCore import QUrl
        from codepulse.desktop.workspace.desktop_workspace_browser import _set_page_lifecycle

        current = self.pages.currentWidget()
        self.pages.setCurrentWidget(page)
        page.ensurePolished()
        view.show()
        layout = page.layout()
        if layout is not None:
            layout.activate()
        view.setUrl(QUrl('about:blank'))
        page.grab()
        _set_page_lifecycle(view, active=False)
        self.pages.setCurrentWidget(current)
        return True

    def sync_scrollbars(self, width=None):
        if width is None:
            preferences = (getattr(self.host, '_appearance_preferences', None)
                           or getattr(self.host, 'preferences', None))
            width = getattr(preferences, 'scrollbar_width', 10)
        for bar in self.findChildren(RevealScrollBar):
            style = reveal_scrollbar_style(width, bar.orientation())
            if bar.styleSheet() != style:
                theme.style_widget(bar, style)
        change_list = getattr(self, 'change_list', None)
        for overlay in self.findChildren(ScrollBarOverlay):
            if overlay.area is not change_list:
                overlay.set_bottom_inset(8)

    def sync_code_preferences(self, *, font_size=None, word_wrap=None,
                              terminal_shell=None, terminal_scrollback=None):
        """同步代码区、Diff 预览与内置终端的字号、换行与终端参数。"""
        from codepulse.desktop.theme.desktop_typography import apply_workspace_code_font
        from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceCode
        from codepulse.desktop.workspace.desktop_workspace_terminal import TerminalView, configure_terminal

        if font_size is not None:
            size = int(font_size)
            WorkspaceCode.CODE_FONT_SIZE = size
            WorkspaceCode.DIFF_FONT_SIZE = size
        if word_wrap is not None:
            WorkspaceCode.CODE_WORD_WRAP = bool(word_wrap)
        if font_size is not None or word_wrap is not None:
            for editor in self.findChildren(WorkspaceCode):
                editor.apply_code_preferences()

        configure_terminal(shell=terminal_shell, scrollback=terminal_scrollback, font_size=font_size)
        if font_size is not None:
            for tv in self.findChildren(TerminalView):
                apply_workspace_code_font(tv, int(font_size))
                term = getattr(tv, "terminal", None)
                if term is not None and hasattr(term, "_resize_pty"):
                    term._resize_pty()

    def _action_icon(self, kind):
        """工作台动作行的字形：自绘，所以直接给 pixmap 而不是 QIcon。"""
        return icon_pixmap(kind, theme.token("muted"), self.devicePixelRatioF(), size=17)

    def refresh_toggle_icon(self):
        self.toggle_button.setIcon(icon("workspace", theme.token("ink"), self.host.devicePixelRatioF(), size=18))
        self.toggle_button.setIconSize(QSize(18, 18))

    def sync_theme(self, *, yield_ms=None, update_widgets=True):
        if (not getattr(self, "_palette_pending", False)
                and self.dark == theme.is_dark()
                and getattr(self, '_overlay_revision', None) == theme.overlay_revision()):
            return
        # 面板不可见时整份重贴纯属白烧：apply_palette 是一次全子树样式重抛光
        # （实测 ~75ms），聊天模式下面板本来就藏在屏幕外，用户一步都看不到。
        # 留着过期的 self.dark 当"待办"标记，showEvent 里再补贴。
        if not self.isVisible():
            return
        # 面板本身是 `_codepulseDeferredTheme` 边界，主窗口的 `refresh_widgets`
        # 会跳过这棵子树；可见状态下切主题时必须先重贴内部用 `style_widget`
        # 登记的模板（顶栏 `+`/放大按钮 hover、后台任务详情页等），否则这些
        # 控件会停在旧主题颜色上。
        self.apply_palette()
        theme.refresh_widgets(self, yield_ms=yield_ms, update_widgets=update_widgets)

    def toggle_explorer(self):
        self.reveal_workspace()

    def _sync_explorer(self):
        # The project tree has its own workspace tab. File previews always use
        # the whole pane, including when an old directory preference was saved.
        self._compact_explorer = False
        if not self.explorer.isHidden():
            self.explorer.hide()
        if self.viewer.isHidden():
            self.viewer.show()
        narrow = self.width() < 420
        if self._showing_changes or narrow != getattr(self, '_last_change_narrow', None):
            self._place_change_list()

    def _remember_explorer_width(self, _position, _index):
        if not self._syncing_explorer and not self.explorer.isHidden() and not self.viewer.isHidden():
            self._explorer_width = max(160, min(360, self.body.sizes()[0]))
            self.host._settings.setValue("workspace/explorer_width", self._explorer_width)

    def _leave_compact_explorer(self):
        if self._compact_explorer:
            self._compact_explorer = False
            self._sync_explorer()

    def _escape(self):
        # 展开态先还原面板：整列会话都没了的时候，Esc 是唯一不用瞄准的退路。
        if self.expanded:
            self.toggle_expanded()
            return
        if self.pages.currentWidget() is self.terminal_page:
            self.terminal_page.write('\x1b')
            return
        if not self.code_find.isHidden():
            self.code_find.close_find()
        elif self.search.hasFocus() and self.search.text():
            self.search.clear()
        elif self._compact_explorer:
            self._leave_compact_explorer()
            self.tabs.setFocus()
        else:
            self.set_open(False)

    def toggle_expanded(self):
        self.host.workspace_splitter.cancel_resize()
        # 拖到边界吸附时也要退出轻量模式，否则松手后着色和文件刷新会一直暂停。
        self.host.workspace_splitter._thaw_panel()
        page = self.pages.currentWidget()
        begin_expand = getattr(page, 'begin_expand_transition', None)
        finish_expand = getattr(page, 'finish_expand_transition', None)
        if callable(begin_expand):
            begin_expand()
        with self.host.transcript.relayout_batch():
            self.expanded = not self.expanded
            self.host.workspace_column.setVisible(not self.expanded)
            self.expand_button.setToolTip('还原工作台' if self.expanded else '展开工作台')
            self.back_button.setVisible(self.expanded)
            self.host.workspace_splitter.reflow()
            self._sync_explorer()
            self._settle_panes()
            if callable(finish_expand):
                finish_expand()
            # 收起/展开是整块面板换几何：自己再标脏一次，底和内容在同一帧里落定
            # （录屏里 4.2s / 4.7~4.9s 那两段空白就是过渡帧没画到底）。
            self.update()
        # 同上，而且这一下必须同步：窗口是半透明的，几何变了却还没画的那一帧
        # 会直接透到桌面上。
        self.repaint()
        motion = getattr(self.host, '_wallpaper_motion', None)
        if motion is not None and hasattr(motion, 'note_live_media_changed'):
            motion.note_live_media_changed()

    def begin_live_resize(self):
        """分隔条拖动开始：网页延迟改宽，代码与变更延迟重排和着色。"""
        self._live_resizing = True
        page = self.pages.currentWidget()
        if page is self.changes_page:
            self.diff.begin_live_resize()
            return True
        hook = getattr(page, 'begin_live_resize', None)
        if hook is not None:
            hook()
        # 始终返回 True，保证拖动结束时 `_thaw_panel` 必定配对调用 `end_live_resize()`，
        # 不会把 `self._live_resizing` 卡死在 True 导致后续轮询刷新被长期屏蔽。
        return True

    def end_live_resize(self):
        self._live_resizing = False
        page = self.pages.currentWidget()
        if page is self.changes_page:
            self.diff.end_live_resize()
            self._elide_change_header()
        else:
            hook = getattr(page, 'end_live_resize', None)
            if hook is not None:
                hook()
        motion = getattr(self.host, '_wallpaper_motion', None)
        if motion is not None and hasattr(motion, '_sync_playback'):
            motion._sync_playback()

    def set_open(self, opened):
        if not opened and self.expanded:
            self.host.workspace_splitter.cancel_resize()
            self.expanded = False
            self.host.workspace_column.setVisible(True)
            self.expand_button.setToolTip('展开工作台')
            self.back_button.setVisible(False)
        self.requested_open = bool(opened)
        if self.toggle_button.isChecked() != self.requested_open:
            self.toggle_button.setChecked(self.requested_open)
        if self.requested_open and not self.tabs.count():
            self._add_home_tab()
        description = "收起右侧栏" if self.requested_open else "打开右侧栏"
        self.toggle_button.setAccessibleName(description)
        self.toggle_button.setToolTip("右侧栏 · Ctrl+B")
        self.sync_visibility()

    def sync_toggle_visibility(self, visible=None):
        """顶栏那枚面板开关只在对话面板且右侧栏**收起**时留着。

        面板打开后，收起入口已经在面板自己的标题栏里（`close_panel`）——太阳
        旁边再挂一枚同样的开关就是重复件，还占掉对话标题的横向空间（截图反馈）。
        切到用量统计/定时任务/插件/设置等非对话页时，右侧栏本就不可用，按钮一并隐藏。
        收起时必须把它放回来：这是除 Ctrl+B / 视图菜单之外，鼠标唯一能点到的
        重新打开入口。`visible` 由 `sync_visibility` 算好后传入，避免重复推导。
        """
        if visible is None:
            visible = not self.isHidden()
        button = getattr(self, "toggle_button", None)
        if button is None:
            return
        on_chat = self.host.main_stack.currentWidget() is self.host.chat_panel
        show_button = on_chat and (not visible)
        # 已经一致就别动：`setVisible` 会触发一次布局，顶栏每 500ms 同步一次。
        if button.isHidden() != (not show_button):
            button.setVisible(show_button)
        topbar = getattr(self.host, "topbar", None)
        top_layout = topbar.layout() if topbar is not None else None
        if top_layout is not None:
            # 仅在对话页且右侧栏展开时（顶栏止于分栏线）留 8px 边距避让分隔条；
            # 右侧栏收起及非对话页（顶栏贴齐主卡右上圆角）统一留 3px，使最右图标与窗口 × 逐列对齐。
            right_margin = 8 if (on_chat and visible) else 3
            margins = top_layout.contentsMargins()
            if margins.right() != right_margin:
                top_layout.setContentsMargins(margins.left(), margins.top(), right_margin, margins.bottom())

    def sync_visibility(self, *_):
        if self._closed:
            return
        was_hidden = self.isHidden()
        visible = (not self._closed and self.requested_open
                   and self.host.main_stack.currentWidget() is self.host.chat_panel)
        changed = (not was_hidden) != visible
        transcript = self.host.transcript
        updates = self.updatesEnabled()
        if changed and updates:
            self.setUpdatesEnabled(False)
        try:
            with transcript.relayout_batch(defer_offscreen=True) if changed else nullcontext():
                if visible and was_hidden:
                    if getattr(self, "_palette_pending", False):
                        theme.refresh_widgets(self)
                        self.apply_palette()
                    from codepulse.desktop.theme.desktop_scaling import sync_deferred_typography_on_show
                    sync_deferred_typography_on_show(self)
                    if not self._terminal_warmed:
                        self.warm_terminal()
                if changed:
                    self.setVisible(visible)
                splitter = getattr(self.host, 'workspace_splitter', None)
                if splitter is not None:
                    splitter.reflow()
                self.sync_toggle_visibility(visible)
                if changed:
                    self._settle_panes()
                else:
                    # Main-stack changes still need immediate header/sidebar state
                    # even when the file pane was already hidden (e.g. settings).
                    self.host._layout_stage()
            if visible:
                active_kind = self._tab_kind(self.tabs.currentIndex())
                if active_kind in (self.TAB_BROWSER, self.TAB_BACKGROUND, self.TAB_SUBAGENT):
                    self.poll_timer.stop()
                else:
                    self.poll_timer.start()
                self.sync_context()
                if was_hidden and self.search.text().strip():
                    self.search_timer.start()
                if (was_hidden and self.active_path is not None
                        and self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE):
                    preview_in_flight = (
                        self._pending("preview")
                        and getattr(self, "_pending_preview_path", None) == self.active_path
                    )
                    html_ready = (
                        not is_html_file(self.active_path)
                        or (
                            self._html_preview_page is not None
                            and not self._html_preview_page._unloaded
                            and self._html_preview_page.path == Path(self.active_path)
                        )
                    )
                    unchanged = (
                        preview_in_flight
                        or (
                            self._preview_kind is not None
                            and html_ready
                            and self._preview_stamp is not None
                            and self._preview_stamp == file_stamp(self.active_path)
                        )
                    )
                    if not unchanged:
                        self._load_preview(self.active_path)
            else:
                self.poll_timer.stop()
                self.search_timer.stop()
                for (pending_kind, _), job in self._jobs.items():
                    if pending_kind not in ('push', 'restore'):
                        job.cancelled.set()
        finally:
            if changed and updates:
                self.setUpdatesEnabled(True)

    def _settle_panes(self):
        """Flush only our layout hierarchy, without pumping input/network events.

        The first pass may fold the project sidebar or wrap the composer tools.
        Resolve that resulting geometry before exposing the conversation again.
        """
        host = self.host
        for _ in range(2):
            for widget in (host, host.right_column, host.workspace_splitter.parentWidget(),
                           host.main_panel_shell, host.main_card, host.workspace_column, host.main_panel, host.main_stack, host.chat_panel):
                layout = widget.layout()
                if layout is not None:
                    layout.activate()
            host.workspace_splitter.reflow()
            host._layout_stage()

    def _ensure_context_root(self):
        if self._closed:
            return
        raw_project = str(self.host.project)
        root = self._root if raw_project == getattr(self, "_last_raw_project", None) and self._root is not None else Path(raw_project).resolve()
        controller = self.host.session_controller
        context = (root, controller.runtime.session_id, controller.generation)
        if root != self._root or context != self._context:
            self.sync_context(force=True)

    def _open_with_tab(self, prepare_fn):
        was_open = self.requested_open
        updates = self.updatesEnabled()
        if updates:
            self.setUpdatesEnabled(False)
        try:
            self._ensure_context_root()
            if hasattr(self, "toggle_button") and not self.requested_open and not self._terminal_warmed:
                self.warm_terminal()
            result = prepare_fn(was_open)
            if hasattr(self, "toggle_button") and not self.requested_open:
                self.set_open(True)
            return result
        finally:
            if updates:
                self.setUpdatesEnabled(True)

    @staticmethod
    def _is_session_internal_path(path: Path, root: Path | None) -> bool:
        if root is None:
            return False
        try:
            sessions_root = (Path(root).resolve() / ".codepulse" / "sessions").resolve()
            return Path(path).resolve().is_relative_to(sessions_root)
        except (OSError, ValueError):
            return False

    @staticmethod
    def _is_foreign_session_path(path: Path, root: Path | None, session_id: str) -> bool:
        if root is None:
            return False
        try:
            resolved = Path(path).resolve()
            sessions_root = (Path(root).resolve() / ".codepulse" / "sessions").resolve()
            if not resolved.is_relative_to(sessions_root):
                return False
            if not session_id:
                return True
            from codepulse.sessions import get_session_file_path
            own_dir = get_session_file_path(root, session_id).parent.resolve()
            return not resolved.is_relative_to(own_dir)
        except (OSError, ValueError):
            return False

    def close_session_paths(self, session_dir: Path | str) -> None:
        """Close any open file preview tabs rooted inside a deleted or inactive session directory."""
        try:
            target_dir = Path(session_dir).resolve()
        except (OSError, ValueError):
            return
        closed_any = False
        for index in range(self.tabs.count() - 1, -1, -1):
            tab_kind, tab_payload = self._tab_kinds[index] if index < len(self._tab_kinds) else (None, None)
            if tab_kind != self.TAB_FILE or tab_payload is None:
                continue
            try:
                inside = Path(tab_payload).resolve().is_relative_to(target_dir)
            except (OSError, ValueError):
                inside = False
            if inside:
                self.close_tab(index, auto_close=False)
                closed_any = True
        if self._html_preview_page is not None and self._html_preview_page.path is not None:
            try:
                if Path(self._html_preview_page.path).resolve().is_relative_to(target_dir):
                    self._html_preview_page.unload()
            except (OSError, ValueError):
                pass
        for key, remembered in list(self._project_previews.items()):
            try:
                if Path(remembered).resolve().is_relative_to(target_dir):
                    self._project_previews.pop(key, None)
            except (OSError, ValueError):
                pass
        if closed_any and self.tabs.count() == 0:
            self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页")
            self.tabs.setCurrentIndex(0)
            self._tab_changed(0)

    def sync_context(self, from_poll: bool = False, *, force: bool = False):
        if self._closed or (self.isHidden() and not force) or getattr(self, '_live_resizing', False):
            return
        if from_poll and not force:
            transcript = getattr(self.host, "transcript", None)
            if transcript is not None and transcript.is_scrolling():
                return
        raw_project = str(self.host.project)
        if raw_project == getattr(self, "_last_raw_project", None) and self._root is not None:
            root = self._root
        else:
            root = Path(raw_project).resolve()
            self._last_raw_project = raw_project
        controller = self.host.session_controller
        context = (root, controller.runtime.session_id, controller.generation)
        project_changed = root != self._root
        if project_changed:
            self._root = root
            self._invalidate("preview")
            self._pending_preview_path = None
            self._preview_loading_timer.stop()
            self._clear_preview_cache()
            self.active_path = None
            self._image = self.canvas.image = None
            self.text.clear()
            self.paths.clear()
            # 换项目等于换一整套文件与变更：标签页全部作废，只留一张新的空面板。
            self.tabs.blockSignals(True)
            while self.tabs.count():
                self.tabs.removeTab(0)
            self.tabs.blockSignals(False)
            self._tab_kinds.clear()
            for page_map in (getattr(self, "_background_pages", None), getattr(self, "_subagent_pages", None)):
                if not page_map:
                    continue
                for page in list(page_map.values()):
                    self.pages.removeWidget(page)
                    page.deleteLater()
                page_map.clear()
            self.search.clear()
            self.project_label.setText(root.name)
            self.project_label.setToolTip(str(root))
            self.tree.setRootIndex(self.file_model.setRootPath(str(root)))
            self._showing_changes = False
            self._image_controls(False)
            self.save_button.hide()
            self._elided_title_key = None
            self.viewer_name.setText("文件预览")
            self.breadcrumb.hide()
            self.attach_button.setEnabled(False)
            self.viewer_refresh_button.setEnabled(False)
            self.empty.setText("从左侧目录选择图片或文件\n\n在这里预览，聊天可继续进行")
            self.metadata.clear()
            self.pages.setCurrentWidget(self.home)
            self.home.header.update()
            for control in (self.attach_button, self.viewer_refresh_button, self.view_modes, self.find_button, self.copy_artifact):
                control.hide()
            # 三个工具页跟着换项目：概览/入口重算，终端回到新项目根目录。
            self.workspace_page.sync_project(root)
            if self._html_preview_page is not None:
                self._html_preview_page.root = root
                self._html_preview_page.unload()
            for browser in self._browser_pages:
                browser.sync_project(root)
            for terminal in self._terminal_pages:
                terminal.reset(root)
            self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页")
            self.tabs.setCurrentIndex(0)
            self._tab_changed(0)
        git_root = find_git_root(root) if (context != self._context or project_changed) else None
        if context != self._context:
            self._context = context
            current_sid = controller.runtime.session_id
            # 同项目切会话时，关闭并清理上一会话打开的历史子智能体/后台详情页以及旧会话产物快照标签。
            closed_session_tab = False
            for index in range(self.tabs.count() - 1, -1, -1):
                tab_kind, tab_payload = self._tab_kinds[index] if index < len(self._tab_kinds) else (None, None)
                if tab_kind in (self.TAB_SUBAGENT, self.TAB_BACKGROUND) and isinstance(tab_payload, str) and tab_payload.startswith("hist_"):
                    self.tabs.blockSignals(True)
                    self._tab_kinds.pop(index)
                    self.tabs.removeTab(index)
                    self.tabs.blockSignals(False)
                    page_map = self._subagent_pages if tab_kind == self.TAB_SUBAGENT else self._background_pages
                    page = page_map.pop(tab_payload, None)
                    if page is not None:
                        self.pages.removeWidget(page)
                        page.deleteLater()
                    closed_session_tab = True
                elif tab_kind == self.TAB_FILE and tab_payload is not None and self._is_foreign_session_path(tab_payload, root, current_sid):
                    self.close_tab(index, auto_close=False)
                    closed_session_tab = True
            if closed_session_tab:
                if self.tabs.count() == 0:
                    self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页")
                    self.tabs.setCurrentIndex(0)
                self._tab_changed(self.tabs.currentIndex())
            self._artifact_override = None
            self._artifact_signature = None
            self._session_artifact_records = []
            self.home.set_artifacts([])
            self._turn_changes = None
            self._turn_title = ''
            self._change_scope = 'session'
            self._scope_cache = {}
            self._scope_selection = {}
            self._change_ticket_scopes = {}
            self._commit_menu_state = None
            self.change_scope_bar.set_scope('session')
            self.change_scope_bar.set_turn_state(False)
            self.change_scope_bar.set_git_enabled(git_root is not None)
            self.change_source.blockSignals(True)
            if self.change_source.currentIndex() == TURN_SOURCE:
                self.change_source.setCurrentIndex(SESSION_SOURCE)
            self.change_source.setTabEnabled(TURN_SOURCE, False)
            self.change_source.setTabVisible(TURN_SOURCE, False)
            self.change_source.blockSignals(False)
            self._changes_cache = {}
            self._invalidate("changes")
            self.change_rows = []
            self.change_list.clear()
            self.diff.clear()
            self._sync_change_totals_and_pill([])
            self.open_changed.setEnabled(False)
            self.review_changed.setEnabled(False)
            self.save_changes.setEnabled(False)
            self._update_change_state()
            self.changes_caption.setText("本会话的文件变更 · 相对最早保留的检查点")
            self._set_change_title(0)
        if project_changed:
            self.change_scope_bar.set_git_enabled(git_root is not None)
            if not (force and self.isHidden()):
                remembered = self._project_previews.get(root)
                if (remembered is not None and remembered.is_file()
                        and not self._is_foreign_session_path(remembered, root, controller.runtime.session_id)):
                    self._display_file(remembered)
        if force and self.isHidden():
            return
        kind = self._tab_kind(self.tabs.currentIndex())
        if kind == self.TAB_HOME:
            self._refresh_artifacts()
        if kind == self.TAB_CHANGES:
            if not (from_poll and self._change_scope == 'git'
                    and time.monotonic() - getattr(self, '_last_git_changes_at', 0.0) < 6.0):
                if self._change_scope == 'git':
                    self._last_git_changes_at = time.monotonic()
                self._load_changes()
        elif (kind == self.TAB_FILE and self.active_path is not None
                and not (self._pending("preview") and getattr(self, "_pending_preview_path", None) == self.active_path)
                and file_stamp(self.active_path) != self._preview_stamp):
            self._load_preview(self.active_path)

    def refresh_preview(self):
        """手动刷新当前文件预览（HTML 预览绕过缓存重载，其余文件重读磁盘）。"""
        if self._tab_kind(self.tabs.currentIndex()) != self.TAB_FILE or self.active_path is None:
            return
        self._preview_cache_pop(self.active_path)
        self._load_preview(self.active_path, force_reload=True)
        self._spin_refresh()

    def clear_turn_changes(self):
        """Clear stale per-turn diff state after rewind or recall."""
        self._turn_changes = None
        self._turn_title = ''
        self._scope_cache.pop('turn', None)
        self._scope_selection.pop('turn', None)
        if self._change_scope == 'turn':
            self._change_scope = 'session'
        self.change_scope_bar.set_turn_state(False)
        self.change_scope_bar.set_scope(self._change_scope)
        self.change_source.blockSignals(True)
        if self.change_source.currentIndex() == TURN_SOURCE:
            self.change_source.setCurrentIndex(SESSION_SOURCE)
        self.change_source.setTabEnabled(TURN_SOURCE, False)
        self.change_source.setTabVisible(TURN_SOURCE, False)
        self.change_source.blockSignals(False)

    def refresh(self):
        if self.search.text().strip():
            self._search()
        if self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE and self.active_path is not None:
            self._preview_cache_pop(self.active_path)
            self._load_preview(self.active_path, force_reload=True)
        self._scope_cache.pop('session', None)
        self._scope_cache.pop('git', None)
        self._changes_cache = {}
        self._commit_menu_state = None
        self._invalidate('commit_menu')
        if self._showing_changes:
            self._invalidate('changes')
        self.sync_context()
        # sync_context normally started the new read. Never cancel it just to start a second one.
        if self._showing_changes and self._change_scope != 'turn' and not self._pending('changes'):
            self._load_changes()
        if not (self._showing_changes and self._change_scope == 'git'):
            self._refresh_commit_menu_state()
        # 回执挂在旋转器落定那一刻：读盘/git 真完了才说"已刷新"，而不是按下去就喊。
        self._spin_refresh(lambda: self.host._set_status('已刷新文件与变更', timeout_ms=1600))

    def _refresh_ready(self):
        """刷新真的完成了：后台的读文件 / 读变更都收工，网页预览也不再重排。"""
        if self._pending('preview') or self._pending('changes'):
            return False
        page = getattr(self, '_html_preview_page', None)
        view = getattr(page, 'view', None) if page is not None else None
        if view is not None and self.pages.currentWidget() is page:
            try:
                return not view.page().isLoading()
            except RuntimeError:
                # 预览页已经在 Chromium 侧拆掉了：没有还要等的加载。
                return True
        return True

    def _spin_refresh(self, on_settle=None):
        """让被点的那颗刷新按钮转圈，程序化调用（没有 sender）不转。"""
        spinner = spinner_for(self.sender())
        if spinner is None:
            if on_settle is not None:
                on_settle()
            return
        spinner.start(self._refresh_ready, on_settle=on_settle)

    def _invalidate(self, kind):
        self._tickets[kind] += 1
        if kind == "preview":
            self._pending_preview_path = None
            self._preview_loading_timer.stop()
        for (pending_kind, _), job in self._jobs.items():
            if pending_kind == kind:
                job.cancelled.set()

    def _clear_preview_cache(self):
        self._preview_cache.clear()
        self._preview_cache_bytes = 0

    @staticmethod
    def _preview_cache_size(result) -> int | None:
        if not isinstance(result, dict):
            return None
        kind = result.get("kind")
        if kind == "text":
            return len(str(result.get("text", "")).encode("utf-8", "replace"))
        if kind == "image":
            img = result.get("image")
            return int(img.sizeInBytes()) if img is not None else None
        if kind == "pdf":
            pdf = result.get("pdf") or b""
            txt = result.get("text") or ""
            return len(pdf) + len(txt.encode("utf-8", "replace"))
        return None

    def _preview_cache_get(self, path: Path, stamp):
        if stamp is None:
            return None
        key = str(path)
        entry = self._preview_cache.get(key)
        if entry is None:
            return None
        cached_stamp, result, _size = entry
        if cached_stamp != stamp:
            self._preview_cache_pop(path)
            return None
        # Move to MRU end.
        del self._preview_cache[key]
        self._preview_cache[key] = entry
        return result

    def _preview_cache_pop(self, path: Path):
        key = str(path)
        entry = self._preview_cache.pop(key, None)
        if entry is not None:
            self._preview_cache_bytes = max(0, self._preview_cache_bytes - entry[2])

    def _preview_cache_put(self, path: Path, stamp, result):
        if stamp is None:
            return
        approx = self._preview_cache_size(result)
        if approx is None or approx > _PREVIEW_CACHE_ENTRY_LIMIT:
            return
        key = str(path)
        self._preview_cache_pop(path)
        while self._preview_cache and (
            len(self._preview_cache) >= _PREVIEW_CACHE_MAX_ENTRIES
            or self._preview_cache_bytes + approx > _PREVIEW_CACHE_MAX_BYTES
        ):
            oldest_key = next(iter(self._preview_cache))
            _, _, oldest_size = self._preview_cache.pop(oldest_key)
            self._preview_cache_bytes = max(0, self._preview_cache_bytes - oldest_size)
        self._preview_cache[key] = (stamp, result, approx)
        self._preview_cache_bytes += approx

    def _show_preview_loading(self):
        if (self._closed or not self._pending("preview")
                or self._tab_kind(self.tabs.currentIndex()) != self.TAB_FILE):
            return
        if self.pages.currentWidget() is not self.empty:
            self.pages.setCurrentWidget(self.empty)
        if not self.empty.text():
            self.empty.setText("正在读取…")

    def _apply_preview_error(self, error: str):
        self._force_reload_preview = False
        self._reload_view_mode = None
        self._pending_preview_path = None
        self._preview_loading_timer.stop()
        viewer_updates = self.viewer.updatesEnabled()
        if viewer_updates:
            self.viewer.setUpdatesEnabled(False)
        try:
            self.attach_button.setEnabled(False)
            self.viewer_refresh_button.setEnabled(self.active_path is not None)
            self.viewer_refresh_button.setVisible(self.active_path is not None)
            self.metadata.hide()
            self.attach_button.setVisible(False)
            self.view_modes.show()
            self.find_button.setVisible(False)
            self.copy_artifact.setVisible(False)
            self._preview_kind = None
            self.view_modes.blockSignals(True)
            self.view_modes.setTabEnabled(0, False)
            self.view_modes.setTabEnabled(1, False)
            self.view_modes.blockSignals(False)
            self._image_controls(False)
            self.save_button.hide()
            self.empty.setText("无法预览\n" + error)
            self.pages.setCurrentWidget(self.empty)
        finally:
            if viewer_updates:
                self.viewer.setUpdatesEnabled(True)

    def _apply_preview_result(self, result, *, force_reload=False, preferred_mode=None):
        self._force_reload_preview = False
        self._reload_view_mode = None
        self._pending_preview_path = None
        self._preview_loading_timer.stop()
        viewer_updates = self.viewer.updatesEnabled()
        if viewer_updates:
            self.viewer.setUpdatesEnabled(False)
        try:
            self.attach_button.setEnabled(True)
            self.viewer_refresh_button.setEnabled(self.active_path is not None)
            self.viewer_refresh_button.setVisible(self.active_path is not None)
            self.metadata.hide()
            self.attach_button.setVisible(True)
            self.view_modes.show()
            self.find_button.setVisible(result['kind'] == 'text')
            self.copy_artifact.setVisible(True)
            self._preview_kind = result["kind"]
            self._textual_document = bool(result.get('extracted_document'))
            self.view_modes.setTabText(1, '文字' if result.get('extracted_document') else '代码')
            self._image_controls(self._preview_kind == "image")
            self._sync_save_button()
            if result["kind"] == "pdf":
                self.metadata.setText(f'{result["size"]:,} 字节')
                self.document_text.setPlainText(result['text'])
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, bool(result['text']))
                try:
                    if not hasattr(self, 'paginated_preview'):
                        from codepulse.desktop.workspace.desktop_document_preview import PaginatedPreview
                        self.paginated_preview = PaginatedPreview(self.pages)
                        self.paginated_preview.failed.connect(self._pagination_failed)
                        self.pages.addWidget(self.paginated_preview)
                        self.sync_scrollbars()
                    if result.get('page_sizes') is not None:
                        self.paginated_preview._prefetched_sizes = (result['pdf'], result['page_sizes'])
                    self.paginated_preview.load(result['pdf'])
                    # 版面页是位图，页面上选不中字：复制时退回到整份提取文本。
                    self.paginated_preview.fallback_text = result['text']
                    self.view_modes.setCurrentIndex(0)
                    self._change_view_mode(0)
                except (ImportError, OSError, ValueError, RuntimeError) as exc:
                    self._pagination_failed(str(exc))
            elif result["kind"] == "video":
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, False)
                self.view_modes.setCurrentIndex(0)
                self.attach_button.setEnabled(False)
                self.attach_button.hide()
                self.copy_artifact.hide()
                if not hasattr(self, "video_preview"):
                    from codepulse.desktop.workspace.desktop_video import VideoPreview
                    self.video_preview = VideoPreview(self.pages)
                    self.pages.addWidget(self.video_preview)
                self.pages.setCurrentWidget(self.video_preview)
                self.video_preview.load(result["path"])
                self.metadata.setText(f'{self.active_path.suffix[1:].upper()} · {result["size"] / 1_000_000:.1f} MB')
                self.metadata.hide()
            elif result["kind"] == "image":
                self.view_modes.setTabEnabled(0, True)
                self.view_modes.setTabEnabled(1, False)
                self.view_modes.setCurrentIndex(0)
                self._image = self.canvas.image = result["image"]
                self.pages.setCurrentWidget(self.image_scroll)
                size = result["size"]
                amount = f"{size / 1_000_000:.1f} MB" if size >= 1_000_000 else f"{size / 1000:.0f} KB"
                self.metadata.setText(f"{self._image.width()} × {self._image.height()} · {amount}")
                self.viewer_name.setToolTip(f'{self.active_path.name} · {self._image.width()} × {self._image.height()} · {result["size"]:,} 字节')
                self._size_image()
            else:
                editor = self.document_text if self._textual_document else self.text
                editor.setPlainText(result["text"])
                suffix = self.active_path.suffix.lower()
                rendered = suffix in {".md", ".markdown", ".html", ".htm"}
                if not rendered:
                    self.pages.setCurrentWidget(editor)
                self.view_modes.setTabEnabled(0, rendered)
                self.view_modes.setTabEnabled(1, True)
                if suffix in {".md", ".markdown"}:
                    if force_reload:
                        self._document_render_signature = None
                    self._render_document()
                target_mode = (preferred_mode
                               if (force_reload and preferred_mode in (0, 1)
                                   and self.view_modes.isTabEnabled(preferred_mode))
                               else (0 if rendered else 1))
                self.view_modes.blockSignals(True)
                self.view_modes.setCurrentIndex(target_mode)
                self.view_modes.blockSignals(False)
                self._change_view_mode(target_mode, force_reload=force_reload)
                if result.get('extracted_document'):
                    self.metadata.setText(f'{result["size"]:,} 字节 · 文档文字提取（不含完整排版）'
                                          + (' · 内容已截取' if result['truncated'] else ''))
                    if result.get('layout_error'):
                        self.host._set_status('排版预览不可用，已显示文字：' + result['layout_error'])
                else:
                    md_notice = (
                        " · 排版仅预览前段，完整内容见「代码」"
                        if suffix in {".md", ".markdown"} and getattr(self, "_markdown_preview_truncated", False)
                        else ""
                    )
                    self.metadata.setText(
                        f'{result["size"]:,} 字节'
                        + (" · 仅显示前 2 MB" if result["truncated"] else "")
                        + md_notice
                    )
        finally:
            if viewer_updates:
                self.viewer.setUpdatesEnabled(True)

    def _submit(self, kind, function):
        self._invalidate(kind)
        ticket = self._tickets[kind]
        job = WorkspaceJob(kind, ticket, function)
        self._jobs[(kind, ticket)] = job
        job.signals.completed.connect(self._completed)
        QThreadPool.globalInstance().start(job)

    def _pending(self, kind):
        return (kind, self._tickets[kind]) in self._jobs

    @Slot(object)
    def _completed(self, payload):
        kind, ticket, result, error = payload
        job = self._jobs.pop((kind, ticket), None)
        if kind == "changes":
            ticket_scope = self._change_ticket_scopes.pop(ticket, self._change_scope)
        if kind == "push" and ticket == self._tickets[kind]:
            self._pushing = False
        if self._closed or ticket != self._tickets[kind] or (job and job.cancelled.is_set()):
            return
        controller = self.host.session_controller
        if self._root != Path(self.host.project).resolve() or (kind == "changes" and
                self._context != (self._root, controller.runtime.session_id, controller.generation)):
            self.sync_context()
            return
        if kind == "search":
            self.results.clear()
            if error:
                self.host._set_status("搜索失败：" + error)
                return
            paths, _limited = result
            for path in paths:
                item = QListWidgetItem(path.relative_to(self._root).as_posix())
                item.setIcon(self.file_model.path_icon(path))
                item.setData(Qt.ItemDataRole.UserRole, path)
                item.setToolTip(str(path))
                self.results.addItem(item)
        elif kind == "preview":
            force_reload = getattr(self, "_force_reload_preview", False)
            preferred_mode = getattr(self, "_reload_view_mode", None)
            if error:
                if self.active_path is not None:
                    self._preview_cache_pop(self.active_path)
                self._apply_preview_error(error)
                return
            if self.active_path is not None and read_preview is _DEFAULT_READ_PREVIEW:
                self._preview_cache_put(self.active_path, self._preview_stamp, result)
            self._apply_preview_result(result, force_reload=force_reload, preferred_mode=preferred_mode)
        elif kind == "commit_menu":
            if error or not isinstance(result, dict):
                return
            self._commit_menu_state = result
            self._sync_scope_bar()
            if self._change_scope == 'git' and self.change_rows:
                branch = self._active_git_branch()
                caption = f'Git 工作区未提交更改 · 相对 {branch} HEAD' if branch else 'Git 工作区未提交更改 · 相对当前 HEAD'
                cached = self._scope_cache.get('git')
                omitted = cached[1] if cached else 0
                self.changes_caption.setText(caption + (f"\n{omitted} 个大文件、二进制或不可读文件未计入" if omitted else ""))
            menu = getattr(self, 'commit_menu_popup', None)
            if popup_open(menu):
                self._sync_commit_popup_rows(menu, result)
        elif kind == "push":
            self._pushing = False
            if error:
                self.host._set_status(f'推送失败：{error}', timeout_ms=4000)
            else:
                target = result.get('target') if isinstance(result, dict) else ''
                self.host._set_status(f'已推送到 {target}' if target else '推送完成', timeout_ms=3000)
            self.on_git_mutated(refresh_changes=True)
        elif kind == "restore":
            if error:
                self.host._set_status(f'撤销更改失败：{error}', timeout_ms=4000)
                return
            self._changes.restored(result)
            if self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE and self.active_path is not None:
                self._preview_cache_pop(self.active_path)
                self._load_preview(self.active_path, force_reload=True)
            self.on_git_mutated(refresh_changes=True)
        elif kind == "changes":
            if ticket_scope != self._change_scope:
                return
            if error:
                self._scope_cache.pop(ticket_scope, None)
                self.changes_caption.setText("读取变更失败：" + error)
                self._update_change_state(error=error)
                return
            rows, omitted, *repository = result
            if ticket_scope == 'git' and len(repository) == 2:
                menu_state, menu_ticket = repository
                if menu_ticket == self._tickets['commit_menu']:
                    self._commit_menu_state = menu_state
                    menu = getattr(self, 'commit_menu_popup', None)
                    if popup_open(menu):
                        self._sync_commit_popup_rows(menu, menu_state)
            self._scope_cache[ticket_scope] = (list(rows), int(omitted or 0), repository)
            self._apply_change_rows(ticket_scope, list(rows), int(omitted or 0))
            overview = getattr(self.host, "overview_store", None)
            if overview is not None:
                overview.ingest_workspace_changes(ticket_scope, list(rows))

    def _tree_clicked(self, index):
        if index.isValid() and not self.file_model.isDir(index):
            self.open_file(self.file_model.filePath(index))

    def _change_view_mode(self, index, *, force_reload=False):
        if not hasattr(self, "pages") or self._showing_changes:
            return
        if self._preview_kind == "image":
            self.pages.setCurrentWidget(self.image_scroll)
        elif self._preview_kind == "video" and hasattr(self, "video_preview"):
            self.pages.setCurrentWidget(self.video_preview)
        elif self._preview_kind == "text":
            if is_html_file(self.active_path):
                # `.html` 的「预览」是 Chromium：QTextDocument 不执行脚本，
                # canvas / 模块脚本页面在那里只剩一张空页（见 `HtmlPreview`）。
                if index == 0:
                    page = self._html_page()
                    page.root = self._root
                    reload_requested = bool(force_reload or self._force_reload_preview)
                    if reload_requested and page.path == Path(self.active_path):
                        page.reload()
                    else:
                        load_fn = page.load
                        if reload_requested and self._accepts_kwarg(load_fn, "force_reload"):
                            load_fn(self.active_path, force_reload=True)
                        else:
                            load_fn(self.active_path)
                            if reload_requested and hasattr(page, "reload"):
                                page.reload()
                    self.pages.setCurrentWidget(page)
                else:
                    self.pages.setCurrentWidget(self.text)
                    if self._html_preview_page is not None:
                        self._html_preview_page.stop(freeze=True)
                return
            self.pages.setCurrentWidget(self.document_text if getattr(self, '_textual_document', False) else
                                        self.document_preview if index == 0 else self.text)
        elif self._preview_kind == 'pdf' and hasattr(self, 'paginated_preview'):
            self.pages.setCurrentWidget(self.paginated_preview if index == 0 else self.document_text)
            self.find_button.setVisible(index == 1)

    @staticmethod
    def _accepts_kwarg(func, name: str) -> bool:
        """检查目标可调用对象是否支持指定关键字参数，兼容未升级的页面或测试替身。"""
        try:
            params = inspect.signature(func).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            p.name == name or p.kind == inspect.Parameter.VAR_KEYWORD
            for p in params
        )

    def _pagination_failed(self, error):
        if self._preview_kind != 'pdf':
            return
        self.view_modes.setTabEnabled(0, False)
        if self.document_text.toPlainText():
            self.view_modes.setCurrentIndex(1)
            self.pages.setCurrentWidget(self.document_text)
            self.find_button.show()
        else:
            self.empty.setText('无法显示文档排版\n' + error)
            self.pages.setCurrentWidget(self.empty)
        self.host._set_status('排版预览不可用：' + error)

    def _render_document(self):
        """把 Markdown 贴进 QTextDocument。

        `.html` 不在这里渲染：QTextDocument 只贴静态文字，脚本不跑、canvas 是空的，
        单文件网页产物在那边就是一张空页。网页走 `_change_view_mode` 里的 Chromium。
        """
        if self.active_path is None:
            return
        suffix = self.active_path.suffix.lower()
        if suffix not in {".md", ".markdown"}:
            return
        # QTextDocument.revision also changes when a theme updates formatting.
        # Compare the source itself so style-only changes cannot trigger parsing.
        source = self.text.toPlainText()
        signature = (self.active_path, source)
        if signature == getattr(self, '_document_render_signature', None):
            return
        # Theme colors come from the browser's palette. Baking them into the
        # document forced a full Markdown/HTML parse on every theme change.
        default_css = f"pre, code {{ font-family:{WORKSPACE_MONO_FONT_STACK_CSS}; }}"
        if self.document_preview.document().defaultStyleSheet() != default_css:
            self.document_preview.document().setDefaultStyleSheet(default_css)
        preview_source, self._markdown_preview_truncated = _bounded_markdown_preview(source)
        # `![](./fig.png)` 是 README 的标准写法：没有 baseUrl 时这些相对路径
        # 解析不到任何东西，整张图是空白。基准目录取当前文件所在目录，
        # 网络地址仍然被 `DocumentPreview.loadResource` 挡在外面。
        from PySide6.QtCore import QUrl
        self.document_preview.document().setBaseUrl(QUrl.fromLocalFile(str(self.active_path.parent)))
        self.document_preview.setMarkdown(preview_source)
        self._document_render_signature = signature

    def _html_page(self):
        """按需创建的 Chromium 预览页；`HtmlPreview` 自己管组件缺失与加载失败。"""
        if self._html_preview_page is None:
            from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview
            self._html_preview_page = HtmlPreview(self.pages)
            # 项目根传给预览页：静态服务只暴露项目内目录（见 HtmlPreview.page_url）。
            self._html_preview_page.root = self._root
            self.pages.addWidget(self._html_preview_page)
        return self._html_preview_page

    def _search_changed(self, text):
        if self._showing_changes:
            query = text.strip().casefold()
            visible_count = 0
            for index in range(self.change_list.count()):
                item = self.change_list.item(index)
                hidden = query not in item.text().casefold()
                item.setHidden(hidden)
                if not hidden:
                    visible_count += 1
            self._change_filter_empty.setVisible(bool(query) and self.change_list.count() > 0 and visible_count == 0)
            self._sync_change_sidebar_size()
            return
        self._invalidate("search")
        self.results.clear()
        self.file_views.setCurrentWidget(self.results if text.strip() else self.tree)
        if text.strip():
            self.search_timer.start()
        else:
            self.search_timer.stop()

    def _search(self):
        query = self.search.text().strip().casefold()
        if not query or self._root is None:
            return
        root = self._root
        self._submit("search", lambda cancel: search_files(root, query, cancel))

    def choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self.host, "在工作区打开文件", str(self.host.project))
        for path in paths:
            self.open_file(path)

    def _reveal_file(self, path):
        if self._root is None or not path.is_relative_to(self._root):
            return
        index = self.file_model.index(str(path))
        parent = index.parent()
        while parent.isValid() and parent != self.tree.rootIndex():
            self.tree.expand(parent)
            parent = parent.parent()
        if index.isValid():
            self.tree.setCurrentIndex(index)
            self.tree.scrollTo(index)

    def _directory_loaded(self, directory):
        if self.active_path is not None and self.active_path.is_relative_to(Path(directory)):
            self._reveal_file(self.active_path)

    def _active_git_branch(self) -> str: return self._changes._active_git_branch()
    def _sync_change_totals_and_pill(self, rows): return self._changes._sync_change_totals_and_pill(rows)
    def _apply_change_rows(self, scope: str, rows, omitted: int): return self._changes._apply_change_rows(scope, rows, omitted)
    def on_git_mutated(self, *, refresh_changes: bool = True): return self._changes.on_git_mutated(refresh_changes=refresh_changes)
    def _activate_change_scope(self): return self._changes._activate_change_scope()
    def _sync_scope_bar(self): return self._changes._sync_scope_bar()
    def _remember_change_selection(self): return self._changes._remember_change_selection()
    def set_change_scope(self, scope: str): return self._changes.set_change_scope(scope)
    def _load_changes(self): return self._changes._load_changes()
    def _change_source(self, index, *, restore_selection=True): return self._changes._change_source(index, restore_selection=restore_selection)
    def _set_change_title(self, count): return self._changes._set_change_title(count)
    def show_changes(self): return self._changes.show_changes()
    def _close_commit_menu(self): return self._changes._close_commit_menu()
    def _refresh_commit_menu_state(self): return self._changes._refresh_commit_menu_state()
    def _sync_commit_popup_rows(self, menu, state: dict): return self._changes._sync_commit_popup_rows(menu, state)
    def _commit_dropdown_menu(self, anchor_widget=None): return self._changes._commit_dropdown_menu(anchor_widget)
    def open_commit_dialog(self, *, amend: bool = False): return self._changes.open_commit_dialog(amend=amend)
    def push_commits(self): return self._changes.push_commits()
    def show_turn_changes(self, rows, *, title): return self._changes.show_turn_changes(rows, title=title)
    def _sync_change_filter_icon(self, focused: bool = False): return self._changes._sync_change_filter_icon(focused=focused)
    def _toggle_change_filter(self): return self._changes._toggle_change_filter()
    def _update_change_state(self, *, loading=False, error=''): return self._changes._update_change_state(loading=loading, error=error)
    def _on_change_splitter_moved(self, *_): return self._changes._on_change_splitter_moved()
    def _sync_change_sidebar_size(self, *, force=False): return self._changes._sync_change_sidebar_size(force=force)
    def _place_change_list(self): return self._changes._place_change_list()
    def _change_list_context_menu(self, point): return self._changes._change_list_context_menu(point)
    def reveal_selected_change(self, index=None): return self._changes.reveal_selected_change(index)
    def copy_all_patches(self): return self._changes.copy_all_patches()
    def copy_selected_change_path(self, index=None): return self._changes.copy_selected_change_path(index)
    def copy_selected_change_patch(self, index=None): return self._changes.copy_selected_change_patch(index)
    def discard_selected_change(self, index=None): return self._changes.discard_selected_change(index)
    def _open_change_item(self, item): return self._changes._open_change_item(item)
    def _preview_change_item(self, item): return self._changes._preview_change_item(item)
    def open_selected_change(self): return self._changes.open_selected_change()
    def _open_change_row(self, index): return self._changes._open_change_row(index)
    def _attach_text(self, key, content): return self._changes._attach_text(key, content)
    def attach_context(self): return self._changes.attach_context()
    def _change_source_name(self): return self._changes._change_source_name()
    def _patch_text(self): return self._changes._patch_text()
    def export_patch(self): return self._changes.export_patch()
    def attach_changes(self): return self._changes.attach_changes()
    def _elide_change_header(self): return self._changes._elide_change_header()
    def _toggle_active_diff(self): return self._changes._toggle_active_diff()
    def _select_change(self, index): return self._changes._select_change(index)
    def _image_controls(self, enabled):
        for widget in (self.zoom_in, self.zoom_out, self.fit_button, self.zoom_label):
            widget.setVisible(enabled)

    def _sync_save_button(self):
        """Only previews worth exporting keep a first-class「另存为」.

        A source file already lives in the project, so copying it to another
        path is a low-frequency action and belongs in ⋯. Images, PDFs and
        Office documents (whose preview may only carry extracted text) still
        need the original bytes, so they keep the button. Video already lives
        in the ⋯ menu.
        """
        kind = self._preview_kind
        useful = kind in {"image", "pdf"} or (
            kind == "text" and getattr(self, "_textual_document", False))
        self.save_button.setVisible(self.active_path is not None and useful)

    def _update_file_title(self, *, resizing=False):
        if self.active_path is not None:
            # 面板和标题会先后收到 Resize。拖动同一文件时只需重新省略名称，
            # 不必两次查找目录、生成图标和修改标签布局。
            previous = getattr(self, '_elided_title_key', None)
            if resizing and self._live_resizing and previous and previous[0] == self.active_path:
                self._elide_file_title(previous[1])
                return
            self._viewer_file_icon.setPixmap(
                icon_pixmap(file_icon_kind(self.active_path), theme.token('ink_soft'),
                            self.devicePixelRatioF(), size=typography.ui_px(14))
            )
            self._viewer_file_icon.setVisible(self.viewer_name.isVisible())
            root = self._root or (Path(self.host.project).resolve() if getattr(self.host, 'project', None) else None)
            if root and self.active_path.is_relative_to(root):
                rel_parent = self.active_path.relative_to(root).parent
                dir_text = '' if rel_parent == Path('.') else f'{rel_parent.as_posix()}/'
            else:
                dir_text = ''
            self._viewer_file_dir.setText(dir_text)
            self._viewer_file_dir.setVisible(self.viewer_name.isVisible() and bool(dir_text))
            self._elide_file_title(dir_text)
        else:
            self._elided_title_key = None
            self._viewer_file_icon.hide()
            self._viewer_file_dir.setText('')
            self._viewer_file_dir.hide()

    def _elide_file_title(self, dir_text):
        parent_w = self.viewer_name.parentWidget().width()
        if dir_text:
            actual_dir_w = self._viewer_file_dir.width()
            natural_dir_w = self._viewer_file_dir.fontMetrics().horizontalAdvance(dir_text)
            dir_w = min(actual_dir_w, natural_dir_w) if actual_dir_w > 0 else natural_dir_w
            # Keep a reasonable floor for the filename when the directory path is long.
            dir_reserve = min(dir_w + 6, max(0, parent_w - 80))
        else:
            dir_reserve = 0
        available = max(24, parent_w - dir_reserve)
        key = (self.active_path, dir_text, available)
        if getattr(self, '_elided_title_key', None) == key:
            return
        self._elided_title_key = key
        self.viewer_name.setText(self.viewer_name.fontMetrics().elidedText(
            self.active_path.name, Qt.TextElideMode.ElideMiddle, available))

    def build_file_menu(self):
        """文件预览的 ⋯ 菜单。

        用应用统一的白色圆角弹层（`GlassSessionPopup`），不再用原生 `QMenu`：
        原生菜单在深色工作台里是黑底直角，跟其它弹层完全两套，而且再点一次 ⋯
        收不起来（`QMenu.exec` 是一次性阻塞调用，没有"开关"语义）。
        """
        path = self.active_path
        if path is None:
            return None
        from codepulse.desktop.workspace.desktop_artifacts import open_artifact_folder
        from codepulse.glass.controls import GlassSessionPopup
        open_folder = lambda: open_artifact_folder(self, path)   # noqa: E731
        if self._preview_kind == 'video':
            dpr = self.devicePixelRatioF()
            entries = [
                {'title': '打开文件夹', 'callback': open_folder,
                 'icon': icon('folder_menu', theme.token('ink_soft'), dpr, size=15)},
                {'title': '另存为…', 'callback': self.save_image, 'enabled': path.is_file(),
                 'icon': icon('save', theme.token('ink_soft'), dpr, size=15)},
            ]
        else:
            entries = [
                {'title': '打开文件夹', 'callback': open_folder},
                {'title': '加入对话', 'callback': self.attach_context,
                 'enabled': self.attach_button.isEnabled()},
                {'title': '复制文件路径', 'callback': lambda: self._copy_file_path(path)},
                {'title': '复制图片' if self._preview_kind == 'image' else '复制内容',
                 'callback': self.copy_content},
                {'title': '另存为…', 'callback': self.save_image, 'enabled': path.is_file()},
            ]
            if self._preview_kind == 'image':
                entries += [
                    (None, None),
                    {'title': '放大 · Ctrl+滚轮', 'callback': lambda: self.alter_zoom(25)},
                    {'title': '缩小 · Ctrl+滚轮', 'callback': lambda: self.alter_zoom(-25)},
                    {'title': '适应窗口 / 原始尺寸', 'callback': self.toggle_fit},
                ]
            elif self._preview_kind == 'pdf':
                current = self.view_modes.currentIndex()
                entries += [(None, None)]
                entries += [{'title': name, 'checked': current == index,
                             'enabled': self.view_modes.isTabEnabled(index),
                             'callback': lambda i=index: self.view_modes.setCurrentIndex(i)}
                            for index, name in enumerate(('原文排版', '文字'))]
                if current == 1:
                    entries.append({'title': '查找 · Ctrl+F', 'callback': self.code_find.open})
            elif self._preview_kind == 'text':
                entries += [(None, None),
                            {'title': '查找 · Ctrl+F', 'callback': self.code_find.open}]
                if self.view_modes.isTabEnabled(0):
                    current = self.view_modes.currentIndex()
                    entries += [{'title': name, 'checked': current == index,
                                 'callback': lambda i=index: self.view_modes.setCurrentIndex(i)}
                                for index, name in enumerate(('预览', '代码'))]
                    if is_html_file(path) and current == 0 and self._html_preview_page is not None:
                        html_page = self._html_preview_page
                        entries += [(None, None)]
                        # 显式缩放要有读数：不然按了 Ctrl+= 只能靠感觉。
                        level = int(round(html_page.zoom_factor() * 100))
                        if level != 100:
                            entries.append({'title': f'当前缩放 {level}%', 'info': True})
                        entries += [
                            {'title': '放大 · Ctrl+=', 'callback': html_page.zoom_in},
                            {'title': '缩小 · Ctrl+-', 'callback': html_page.zoom_out},
                            {'title': '重置缩放 · Ctrl+0', 'callback': html_page.reset_zoom},
                        ]
            if self.metadata.text():
                entries += [(None, None), {'title': self.metadata.text(), 'info': True}]
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.setObjectName('workspaceFileMenu')
        menu.trigger = self.more_button
        return menu

    def _copy_file_path(self, path):
        QApplication.clipboard().setText(str(path))

    def _close_file_menu(self):
        if popup_open(self.file_menu_popup):
            self.file_menu_popup.close()

    def _sync_tabs_overflow_button(self, overflowing: bool):
        if hasattr(self, 'tabs_overflow_button'):
            self.tabs_overflow_button.setVisible(bool(overflowing and self.tabs.count() > 1))

    def _close_tabs_menu(self):
        if popup_open(self.tabs_menu_popup):
            self.tabs_menu_popup.close()

    def _select_tab_from_menu(self, index: int):
        if 0 <= index < self.tabs.count():
            self.tabs.setCurrentIndex(index)
            self.tab_strip.ensure_tab_visible(index)

    def _show_tabs_menu(self):
        if popup_open(self.tabs_menu_popup):
            self.tabs_menu_popup.close()
            return
        from codepulse.glass.controls import GlassSessionPopup
        current = self.tabs.currentIndex()
        entries = [
            {
                'title': self.tabs.tabText(i),
                'checked': i == current,
                'callback': lambda idx=i: self._select_tab_from_menu(idx),
            }
            for i in range(self.tabs.count())
        ]
        if not entries:
            return
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.setObjectName('workbenchTabsMenu')
        menu.trigger = self.tabs_overflow_button
        self.tabs_menu_popup = menu
        self._move_card_anchored(menu, self.tabs_overflow_button, align='start')
        menu.show()

    def _move_card_anchored(self, menu, anchor_btn: QWidget, *, align: str = 'end') -> None:
        """按卡面边界对齐触发器并夹紧在主窗口内（与概览「自定义显示项」一致）。"""
        menu.adjustSize()
        anchor = QRect(anchor_btn.mapToGlobal(QPoint(0, 0)), anchor_btn.size())
        aligned = anchor.adjusted(-POPUP_MARGIN, 0, POPUP_MARGIN, 0)
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        screen_bounds = screen.availableGeometry()
        host = getattr(self, 'host', None)
        if host is not None and host.isVisible():
            win_rect = QRect(host.mapToGlobal(QPoint(0, 0)), host.size())
            bounds = win_rect.adjusted(
                -POPUP_MARGIN + typography.ui_px(6), 0, POPUP_MARGIN - typography.ui_px(6), POPUP_MARGIN
            ).intersected(screen_bounds)
            if bounds.width() < menu.width() or bounds.height() < menu.height():
                bounds = screen_bounds
        else:
            bounds = screen_bounds
        menu.move(anchored_position(menu.size(), aligned, 'below', align=align,
                                    gap=6 - POPUP_MARGIN, bounds=bounds))

    def build_image_menu(self):
        """图片预览画布的右键菜单：只给「复制图片」和「图片另存为」。

        与 ⋯ 菜单的图片项同一套回调（`copy_content` / `save_image`），但
        右键要的是最短路径，不重复放打开文件夹、加入对话等低频项；弹层
        仍走全应用统一的 `GlassSessionPopup`。
        """
        from codepulse.glass.controls import GlassSessionPopup

        path = self.active_path
        entries = [
            {'title': '复制图片', 'callback': self.copy_content,
             'enabled': self._image is not None},
            {'title': '图片另存为…', 'callback': self.save_image,
             'enabled': path is not None and path.is_file()},
        ]
        menu = GlassSessionPopup(self, entries, width=None, compact=True)
        menu.setObjectName('workspaceImageMenu')
        return menu

    def _close_image_menu(self):
        if popup_open(getattr(self, 'image_menu_popup', None)):
            self.image_menu_popup.close()

    def _show_image_context_menu(self, point):
        """在画布上右键：紧贴光标弹出图片菜单，越屏夹回可用区。"""
        if self._preview_kind != 'image' or self._image is None:
            return
        self._close_image_menu()
        if popup_open(self.file_menu_popup):
            self.file_menu_popup.close()
        menu = self.build_image_menu()
        self.image_menu_popup = menu
        menu.adjustSize()
        position = self.canvas.mapToGlobal(point)
        screen = QApplication.screenAt(position) or QApplication.primaryScreen()
        bounds = screen.availableGeometry()
        # 与文本右键菜单同一口径：减掉 POPUP_MARGIN 透明投影环，让卡面贴着光标。
        menu.move(
            max(bounds.left(), min(position.x() - POPUP_MARGIN, bounds.right() - menu.width())),
            max(bounds.top(), min(position.y() - POPUP_MARGIN, bounds.bottom() - menu.height())),
        )
        menu.show()

    def _file_menu(self):
        if popup_open(self.file_menu_popup):
            self.file_menu_popup.close()
            return
        menu = self.build_file_menu()
        if menu is None:
            return
        self.file_menu_popup = menu
        self._move_card_anchored(menu, self.more_button, align='end')
        menu.show()

    def _size_image(self):
        if self._image is None or getattr(self, '_sizing_image', False):
            return
        self._sizing_image = True
        try:
            viewport = self.image_scroll.viewport().size()
            max_w = max(1, viewport.width() - 16)
            max_h = max(1, viewport.height() - 16)
            factor = min(1.0, max_w / self._image.width(), max_h / self._image.height()) if self.fit else 1.0
            factor *= self.zoom / 100
            width, height = round(self._image.width() * factor), round(self._image.height() * factor)
            if self.fit and self.zoom <= 100:
                width, height = min(width, max_w), min(height, max_h)
                canvas_width, canvas_height = viewport.width(), viewport.height()
            else:
                canvas_width, canvas_height = max(viewport.width(), width + 16), max(viewport.height(), height + 16)
            if self.canvas.size() != QSize(canvas_width, canvas_height):
                self.canvas.resize(canvas_width, canvas_height)
            self.canvas.target = QRectF((canvas_width - width) / 2, (canvas_height - height) / 2, width, height)
            self.zoom_label.setText("适应" if self.fit and self.zoom == 100 else f"{self.zoom}%")
            self.canvas.update()
        finally:
            self._sizing_image = False

    def alter_zoom(self, delta):
        self.zoom = max(10, min(400, self.zoom + delta))
        self._size_image()

    def toggle_fit(self):
        self.fit, self.zoom = not self.fit, 100
        self._size_image()

    def save_image(self):
        if self.active_path is None or not self.active_path.is_file():
            return
        target, _ = QFileDialog.getSaveFileName(self.host, "文件另存为", str(self.active_path))
        if not target or Path(target).resolve() == self.active_path:
            return
        try:
            shutil.copyfile(self.active_path, target)
        except OSError as exc:
            self.host._set_status("保存文件失败：" + str(exc))
        else:
            self.host._set_status("文件已保存", timeout_ms=3000)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in _WORKSPACE_FILTER_EVENTS:
            return False
        if watched is self.host:
            if kind == QEvent.Type.WindowStateChange:
                self._sync_surface_opacity()
                self.update()
            elif kind == QEvent.Type.WindowDeactivate:
                self.divider.clear_hover()
                self.divider._end_drag()
            return False
        if watched.property('workspaceTabClose') and kind in (
                QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Hide):
            # 隐藏（切走页签）时收不到 Leave，得在 Hide 上把悬停块收回来，
            # 否则这张页签再出现时会带着别人留下的深色块。
            entering = kind == QEvent.Type.Enter
            self._refresh_tab_close_icon(watched, hovered=entering)
            if entering:
                for idx in range(self.tabs.count()):
                    if self.tabs.tabButton(idx, QTabBar.ButtonPosition.RightSide) is watched:
                        if self.tabs._hovered_tab != idx:
                            self.tabs._hovered_tab = idx
                            self.tabs.sync_close_buttons()
                            self.tabs.update(self.tabs.tabRect(idx))
                        break
            elif kind == QEvent.Type.Leave:
                next_hover = self.tabs._hover_tab_from_cursor()
                if next_hover != self.tabs._hovered_tab:
                    previous, self.tabs._hovered_tab = self.tabs._hovered_tab, next_hover
                    self.tabs.sync_close_buttons()
                    for idx in (previous, next_hover):
                        if 0 <= idx < self.tabs.count():
                            self.tabs.update(self.tabs.tabRect(idx))
        if watched is self.viewer_name:
            if kind == QEvent.Type.Resize:
                self._update_file_title(resizing=True)
            return super().eventFilter(watched, event)
        if watched is self.image_scroll.viewport():
            if kind == QEvent.Type.Resize:
                self._size_image()
            elif kind == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.alter_zoom(10 if event.angleDelta().y() > 0 else -10)
                return True
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        self._sync_surface_opacity()
        super().showEvent(event)
        # 隐藏期间错过了主题或字号切换（见 sync_theme / _codepulseDeferredTheme）：
        # 上屏前把登记过的样式模板、调色板和字号一次性补齐，否则面板会以旧档位
        # 闪一帧。refresh_widgets 以 self 为根时不会跳过自己。
        if (getattr(self, "_palette_pending", False)
                or self.dark != theme.is_dark()
                or getattr(self, '_overlay_revision', None) != theme.overlay_revision()):
            theme.refresh_widgets(self)
            self.apply_palette()
        elif self.devicePixelRatioF() != getattr(self, '_icon_dpr', None):
            self.apply_palette()
        from codepulse.desktop.theme.desktop_scaling import sync_deferred_typography_on_show
        sync_deferred_typography_on_show(self)
        self._fit_divider()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal):
            if self.devicePixelRatioF() != getattr(self, '_icon_dpr', None):
                self.apply_palette()

    def _fit_divider(self):
        target = QRect(0, 0, WORKSPACE_RESIZE_GRIP, self.height())
        if self.divider.geometry() != target:
            self.divider.setGeometry(target)
            self.divider.raise_()

    def resizeEvent(self, event):
        self._sync_surface_opacity()
        super().resizeEvent(event)
        self._fit_divider()
        self._sync_explorer()
        if not self._showing_changes:
            self._update_file_title(resizing=True)
        show_file_title = (
            self._tab_kind(self.tabs.currentIndex()) == self.TAB_FILE
            and (self.active_path is None or self.active_path.suffix.lower() not in INLINE_VIDEO_SUFFIXES)
        )
        if self.viewer_name.isVisible() != show_file_title:
            self.viewer_name.setVisible(show_file_title)
        if not self.workbench_title.isHidden():
            self.workbench_title.hide()
        host_w = max(1, self.host.width()) if hasattr(self.host, 'width') else 1
        dominant = bool(self.expanded or self.width() >= host_w * 0.45)
        if dominant != getattr(self, '_last_dominant_width', False):
            self._last_dominant_width = dominant
            motion = getattr(self.host, '_wallpaper_motion', None)
            if motion is not None and hasattr(motion, '_sync_playback'):
                motion._sync_playback()

    def shutdown(self):
        self._closed = True
        dialog = getattr(self, '_commit_dialog', None)
        if dialog is not None and isValid(dialog):
            dialog.close()
        self._commit_dialog = None
        if self._html_preview_page is not None:
            self._html_preview_page.shutdown()
        if hasattr(self, 'paginated_preview'):
            self.paginated_preview.shutdown()
        if hasattr(self, "video_preview"):
            from PySide6.QtCore import QUrl
            self.video_preview.player.stop()
            self.video_preview.player.setSource(QUrl())
        for terminal in self._terminal_pages:
            terminal.shutdown(wait=True)
        for browser in self._browser_pages:
            browser.shutdown()
        for page_map in (getattr(self, "_background_pages", None), getattr(self, "_subagent_pages", None)):
            if not page_map:
                continue
            for page in list(page_map.values()):
                self.pages.removeWidget(page)
                page.deleteLater()
            page_map.clear()
        self._preview_loading_timer.stop()
        self._clear_preview_cache()
        self.poll_timer.stop()
        self.search_timer.stop()
        for kind in self._tickets:
            self._invalidate(kind)
        self.hide()
