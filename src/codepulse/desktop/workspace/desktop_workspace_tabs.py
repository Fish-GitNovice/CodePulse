"""项目工作台（FileWorkspace）标签页调度与文件/浏览器页面切换 Mixin。"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QPushButton, QTabBar

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
from codepulse.desktop.workspace.desktop_workspace_data import (
    DOCUMENT_SUFFIXES,
    IMAGE_SUFFIXES,
    INLINE_VIDEO_SUFFIXES,
    file_stamp,
)
from codepulse.desktop.workspace.desktop_workspace_panes import (
    GIT_MUTATING_TOOLS,
    _DEFAULT_READ_PREVIEW,
    _NEVER_CANCEL,
    _SYNC_FAST_TEXT_LIMIT,
    icon,
    is_html_file,
)
from codepulse.desktop.workspace.desktop_workspace_widgets import WorkspaceBrowser, WorkspaceTerminal


class _WorkspaceTabsMixin:
    """封装 FileWorkspace 的多类型标签页打开、切换、关闭与预览路由。"""

    # ── 空面板上的四个动作 ───────────────────────────────────────
    #
    # 首页选择在当前标签内打开；浏览器和终端各自持有独立页面。
    def _replace_tab(self, index, kind, payload, title, tooltip=""):
        """就地替换指定标签页的类型与展示元数据（用于复用空的新标签页）。"""
        self._tab_kinds[index] = (kind, payload)
        self.tabs.setTabText(index, title)
        self.tabs.setTabToolTip(index, tooltip or title)
        self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        close = self.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)
        if close is not None:
            close.setToolTip('关闭')
            close.setAccessibleName('关闭标签页 ' + title)

    def _open_action_tab(self, kind, payload, title, tooltip):
        index = self.tabs.currentIndex()
        if self._tab_kind(index) == self.TAB_HOME:
            self._replace_tab(index, kind, payload, title, tooltip)
        else:
            index = self._add_tab(kind, payload, title, tooltip)
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def _ensure_tab(self, kind, title, tooltip="", on_create=None):
        if kind != self.TAB_HOME and self._tab_kind(self.tabs.currentIndex()) == self.TAB_HOME:
            index = self._open_action_tab(kind, None, title, tooltip or title)
            if on_create is not None:
                on_create()
            return index
        index = self._find_tab(kind)
        if index < 0:
            index = self._add_tab(kind, None, title, tooltip or title)
            if on_create is not None:
                on_create()
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def _touch_browser(self, browser):
        if browser is not None:
            self._browser_use_seq += 1
            browser._last_used_seq = self._browser_use_seq

    def _find_matching_browser_tab(self, target):
        current = self.tabs.currentIndex()
        if self._tab_kind(current) == self.TAB_BROWSER:
            page = self._tab_payload(current)
            if page is not None and page.matches_url(target):
                return current
        for index, (kind, page) in enumerate(self._tab_kinds):
            if kind == self.TAB_BROWSER and page is not None and page.matches_url(target):
                return index
        return -1

    def _find_blank_browser_tab(self):
        for index, (kind, page) in enumerate(self._tab_kinds):
            if kind == self.TAB_BROWSER and page is not None and page.is_blank():
                return index
        return -1

    def _select_browser_tab_for_reuse(self):
        open_browsers = [
            (index, page) for index, (kind, page) in enumerate(self._tab_kinds)
            if kind == self.TAB_BROWSER and page is not None
        ]
        if not open_browsers:
            return -1, None
        return min(
            open_browsers,
            key=lambda item: (0 if item[1].is_blank() else 1, item[1]._last_used_seq),
        )

    def open_url(self, url):
        """打开链接：本机文件进文件预览，其余进浏览器。

        本地的 txt/json/md/py 一旦交给浏览器，读法就变成 Chromium 自己的：
        JSON 会被它的查看器接管，在地址栏下面插一条自带样式的「Pretty-print」
        工具条和白底内容区——跟 `TAB_FILE` 的等宽高亮、行号、主题底色完全两套。
        所以本地文件统一转 `open_file`（html 也走那条路，里面有网页预览页），
        浏览器标签只留给网址与手动输入的地址。
        """
        from PySide6.QtCore import QUrl
        from codepulse.desktop.workspace.desktop_workspace_browser import browser_url, local_file_path
        self._ensure_context_root()
        raw = url.toString() if isinstance(url, QUrl) else str(url)
        local = local_file_path(raw, self._root)
        if local is not None:
            self.open_file(local)
            return
        if raw.lower().startswith('file:'):
            # 聊天里的文件名链接是渲染那一刻解析成绝对地址的，文件可能在
            # 点之前就被移走/删掉了。这时交给浏览器只会铺一页 Chromium 的
            # 白屏，不如在状态栏说清楚。
            self.set_open(True)
            missing = QUrl(raw).toLocalFile() or raw
            # 措辞里带「不存在」：状态栏本身是隐藏的，真正的可见反馈是浮层
            # 提示，而它只认 "失败/无法/错误/不存在/…" 这组词。
            self.host._set_status('文件不存在或已被移动：' + missing)
            return
        try:
            target = browser_url(raw, self._root)
        except ValueError as exc:
            self.set_open(True)
            self.host._set_status(str(exc))
            return
        if target.isEmpty():
            return
        if target.isLocalFile():
            # Directories or missing local paths must never fall through to browser.open_path()
            # which would start a static HTTP preview server rooted at target.parent (e.g. `~`).
            self.set_open(True)
            self.host._set_status('无法在浏览器中打开本地目录或不存在的文件：' + (target.toLocalFile() or raw))
            return

        def _prepare(_was_open):
            matched_index = self._find_matching_browser_tab(target)
            if matched_index >= 0:
                browser = self._tab_payload(matched_index)
                if self.tabs.currentIndex() != matched_index:
                    self.tabs.setCurrentIndex(matched_index)
                else:
                    self._touch_browser(browser)
                if browser is not None and browser.needs_reload():
                    browser.open_path(raw)
                return
            current_index = self.tabs.currentIndex()
            current_kind = self._tab_kind(current_index)
            current_browser = self._tab_payload(current_index) if current_kind == self.TAB_BROWSER else None
            if current_browser is not None and current_browser.is_blank():
                self._touch_browser(current_browser)
                current_browser.open_path(raw)
                return
            if current_kind != self.TAB_HOME:
                blank_index = self._find_blank_browser_tab()
                if blank_index >= 0:
                    blank_browser = self._tab_payload(blank_index)
                    self.tabs.setCurrentIndex(blank_index)
                    blank_browser.open_path(raw)
                    return
            self._prepare_browser_tab()
            self.browser_page.open_path(raw)

        self._open_with_tab(_prepare)

    def open_preview(self, request):
        """A worker can request navigation, but only the GUI owns this surface."""
        if request.future.done():
            return

        def _prepare(_was_open):
            if self._tab_kind(self.tabs.currentIndex()) != self.TAB_BROWSER:
                self._prepare_browser_tab()
            self.browser_page.open_preview(request)

        self._open_with_tab(_prepare)

    def _prepare_browser_tab(self):
        browser = next((page for page in self._browser_pages
                        if self._find_tab(self.TAB_BROWSER, page) < 0), None)
        if browser is None:
            if len(self._browser_pages) >= 4:
                tab_index, browser = self._select_browser_tab_for_reuse()
                if tab_index >= 0 and browser is not None:
                    self.tabs.setCurrentIndex(tab_index)
                    self._touch_browser(browser)
                    self.host._set_status("浏览器标签已达上限（4 个），已复用现有标签页。", timeout_ms=2400)
                    return tab_index, browser
            else:
                browser = WorkspaceBrowser(self)
                self._browser_pages.append(browser)
                self.pages.addWidget(browser)
        index = self._open_action_tab(self.TAB_BROWSER, browser, '新标签页', '浏览器')
        self._touch_browser(browser)
        return index, browser

    def _open_browser_tab(self, *, focus_url=True):
        """将首页变成独立浏览器，或新增一个独立浏览器标签（上限 4 个以限制 Chromium profile 内存）。"""
        index, browser = self._open_with_tab(lambda _was_open: self._prepare_browser_tab())
        if focus_url and browser is not None:
            browser.setFocus_url()
        return index

    def open_in_browser(self):
        """将首页变成独立浏览器，或新增一个独立浏览器标签（上限 4 个以限制 Chromium profile 内存）。"""
        return self._open_browser_tab(focus_url=True)

    def reveal_workspace(self):
        """打开完整项目文件树。"""
        return self._open_with_tab(
            lambda _was_open: self._ensure_tab(self.TAB_WORKSPACE, '文件', '工作空间')
        )

    def open_terminal(self):
        """终端标签页：在项目目录里执行命令的控制台。"""
        def _prepare(_was_open):
            if self._tab_kind(self.tabs.currentIndex()) != self.TAB_HOME:
                index = self._find_tab(self.TAB_TERMINAL)
                if index >= 0:
                    self.tabs.setCurrentIndex(index)
                    return index
            terminal = next((page for page in self._terminal_pages
                             if self._find_tab(self.TAB_TERMINAL, page) < 0), None)
            if terminal is None:
                terminal = WorkspaceTerminal(self)
                self._terminal_pages.append(terminal)
                self.pages.addWidget(terminal)
                self.sync_scrollbars()
            return self._open_action_tab(self.TAB_TERMINAL, terminal, 'xterm-256color', '终端')

        index = self._open_with_tab(_prepare)
        if not self.isHidden() and self._tab_kind(index) == self.TAB_TERMINAL:
            self.terminal_page.focus_input()
        return index

    def open_background_task(self, terminal_id: str):
        """后台任务详情：只读输出，按 terminal id 复用同一张标签页。"""
        from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskDetail, short_title

        def _prepare(_was_open):
            board = getattr(self.host, "background_board", None)
            view = board.view_of(terminal_id) if board is not None else None
            title = short_title(view, 18) if view is not None else "后台任务"
            index = self._find_tab(self.TAB_BACKGROUND, terminal_id)
            if index < 0:
                page = BackgroundTaskDetail(self, terminal_id)
                self._background_pages[terminal_id] = page
                self.pages.addWidget(page)
                return self._open_action_tab(self.TAB_BACKGROUND, terminal_id, title,
                                             short_title(view, 40) if view is not None else "后台任务")
            if self.tabs.currentIndex() != index:
                self.tabs.setCurrentIndex(index)
            else:
                self._tab_changed(index)
            return index

        return self._open_with_tab(_prepare)

    def open_subagent_detail(self, task_id: str):
        """子智能体详情：只读模型/上下文/任务产出，按 task id 复用同一张标签页。"""
        from codepulse.desktop.workspace.desktop_subagent_detail import SubagentDetail

        def _prepare(_was_open):
            store = getattr(self.host, "overview_store", None)
            snap = store.subagent_snapshot(task_id) if store is not None else None
            raw_title = snap.display_title if snap is not None else "子智能体"
            title = raw_title if len(raw_title) <= 18 else raw_title[:17] + "…"
            index = self._find_tab(self.TAB_SUBAGENT, task_id)
            if index < 0:
                page = SubagentDetail(self, task_id)
                self._subagent_pages[task_id] = page
                self.pages.addWidget(page)
                return self._open_action_tab(self.TAB_SUBAGENT, task_id, title, raw_title)
            if self.tabs.currentIndex() != index:
                self.tabs.setCurrentIndex(index)
            else:
                self._tab_changed(index)
            return index

        return self._open_with_tab(_prepare)

    def open_file(self, path):
        path = Path(path).resolve()
        self._open_with_tab(lambda was_open: self._display_file(path, replace_home=not was_open))

    def present_tool_output(self, event):
        """Open declared deliverables, never infer them from prompt words.

        write/edit 是过程修改，不再触发自动展开——否则写一个中间脚本就把
        右侧面板顶开。只有交付声明（deliver）和媒体生成这类“天生是成品”的
        输出才值得打断用户。
        """
        from codepulse.agent.contracts import ToolPhase
        from codepulse.desktop.workspace.desktop_artifacts import (
            artifact_path, artifact_snapshot, resolve_artifact_source,
        )
        # Agent 自己提交/切换/推送后，及时失效提交菜单与变更缓存并刷新当前视图。
        if (event.phase == ToolPhase.END and event.name in GIT_MUTATING_TOOLS
                and event.result is not None and not event.result.is_error):
            self.on_git_mutated(refresh_changes=True)
        # 判定与路径解析只有 artifact_path 一份：这里以前又写了一遍 expanduser /
        # 项目相对路径，和产物卡片各算各的。失败的结果不打断用户，所以仍然早退。
        if (not self.host.preferences.auto_expand_artifacts or event.phase != ToolPhase.END
                or event.result is None or event.result.is_error):
            return
        path = artifact_path(event.name, event.arguments, event.result.content,
                             event.result.is_error, self.host.project)
        if path is not None:
            target, _ = resolve_artifact_source(path, artifact_snapshot(event.result.content))
            if target.is_file():
                if getattr(self.host, 'busy', False):
                    # 本轮还没说完：只记下最后一个成品，收尾时统一展开。运行中就把
                    # 面板顶开，读起来像「结果已经出来了」，顶栏却还在跑工具。
                    self._pending_output = target
                    return
                self.open_file(target)

    def reveal_pending_output(self):
        """本轮结束：把运行中攒下的自动展开落到实处（取最后一个成品）。"""
        path, self._pending_output = self._pending_output, None
        if path is not None and Path(path).is_file():
            self.open_file(path)

    def active_editor(self):
        """The widget whose text is currently visible, not just the last tab flag."""
        page = self.pages.currentWidget()
        if page is self.changes_page:
            return self.diff
        if self._html_preview_page is not None and page is self._html_preview_page:
            # 网页预览页里没有可选文字（渲染结果不是文本）：复制退回到源码。
            return self.text
        if page is self.document_preview:
            return self.document_preview
        if page is self.text:
            return self.text
        if page is self.document_text:
            return self.document_text
        return None

    def copy_content(self):
        if (self._preview_kind == 'pdf' and hasattr(self, 'paginated_preview')
                and self.pages.currentWidget() is self.paginated_preview):
            self.paginated_preview.copy_selection()
            return
        if self.pages.currentWidget() is self.image_scroll and self._image is not None:
            from PySide6.QtWidgets import QApplication
            QApplication.clipboard().setImage(self._image)
            self.host._set_status("已复制图片", timeout_ms=2200)
            return
        editor = self.active_editor()
        if editor is None:
            self.host._set_status("当前视图没有可复制的内容", timeout_ms=2600)
            return
        cursor = editor.textCursor()
        content = (cursor.selectedText().replace('\u2029', '\n')
                   if cursor.hasSelection() else editor.toPlainText())
        if not content:
            self.host._set_status("当前视图没有可复制的内容", timeout_ms=2600)
            return
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(content)
        self.host._set_status("已复制选区" if cursor.hasSelection() else "已复制内容", timeout_ms=2200)

    # ── 标签页 ───────────────────────────────────────────────────
    #
    # 右侧栏是浏览器式标签栏：种类决定图标与页面，`_tab_kinds` 与 QTabBar 的
    # 下标严格一一对应。文件标签可以同时开多张，变更页与「新标签页」也是标签，
    # 浏览器与终端载荷为各自页面，独立保存导航与进程状态。
    def _tab_kind(self, index):
        return self._tab_kinds[index][0] if 0 <= index < len(self._tab_kinds) else None

    def _tab_payload(self, index):
        return self._tab_kinds[index][1] if 0 <= index < len(self._tab_kinds) else None

    def _find_tab(self, kind, payload=None):
        for index, (current, value) in enumerate(self._tab_kinds):
            if current == kind and (payload is None or value == payload):
                return index
        return -1

    def _tab_icon(self, kind, payload=None):
        dpr, muted = self.devicePixelRatioF(), theme.token("muted")
        if kind == self.TAB_FILE and payload is not None:
            return icon(file_icon_kind(payload), muted, dpr, size=16)
        return icon({self.TAB_CHANGES: "tab", self.TAB_HOME: "tab",
                     self.TAB_WORKSPACE: "folder", self.TAB_BROWSER: "browser",
                     self.TAB_TERMINAL: "terminal", self.TAB_BACKGROUND: "history",
                     self.TAB_SUBAGENT: "tool_team"}.get(kind, "workspace"),
                    muted, dpr, size=16)

    def _add_tab(self, kind, payload=None, title="", tooltip=""):
        if kind == self.TAB_HOME and payload is None:
            self._tab_serial += 1
            payload = self._tab_serial
        index = self.tabs.addTab(title)
        self._tab_kinds.append((kind, payload))
        self.tabs.setTabIcon(index, self._tab_icon(kind, payload))
        self.tabs.setTabToolTip(index, tooltip or title)
        close = QPushButton()
        close.setFixedSize(22, 22)
        # 关掉焦点：不接键盘焦点，也就不吃 `QPushButton:focus` 那块底色，
        # 鼠标移开后会自己回到与页签同底的样子。
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.setProperty("workspaceIcon", "close")
        close.setProperty('workspaceTabClose', True)
        self._refresh_tab_close_icon(close, hovered=False)
        close.installEventFilter(self)
        close.setToolTip("关闭")
        close.setAccessibleName("关闭标签页 " + title)
        # 首页可变为其他种类；按关闭按钮身份寻找当前标签，避免捕获过期种类。
        close.clicked.connect(lambda _checked=False, button=close: self._close_tab_button(button))
        self.tabs.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        # 属性选择器（[workspaceTabClose="true"]）按 polish 时的属性值匹配，
        # 所以在挂到页签栏之后再让样式重算一次，常驻底色才会被清掉。
        close.style().unpolish(close)
        close.style().polish(close)
        self.tabs.sync_close_buttons()
        return index

    def _refresh_tab_close_icon(self, button, hovered=None):
        if hovered is None:
            hovered = button.underMouse()
        color = theme.token('ink') if hovered else ('#a3a6bc' if self.dark else theme.token('muted'))
        button.setIcon(icon('close', color, self.devicePixelRatioF(), size=12))
        button.setIconSize(QSize(12, 12))
        # 悬停只换 × 本身的颜色（灰 → 正文色），不铺底色；属性留着给测试和
        # 样式钩子用，也方便以后要加别的悬停效果。只有真换了状态才重算。
        hovered = bool(hovered)
        if button.property('tabCloseHover') != hovered:
            button.setProperty('tabCloseHover', hovered)
            button.style().unpolish(button)
            button.style().polish(button)
            button.update()

    def _close_tab_button(self, button):
        for index in range(self.tabs.count()):
            if self.tabs.tabButton(index, QTabBar.ButtonPosition.RightSide) is button:
                self.close_tab(index)
                return

    def _add_home_tab(self):
        """加一张「新标签页」并切到它，不改动面板开关状态。"""
        index = self._add_tab(self.TAB_HOME, None, "新标签页", "新标签页")
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        else:
            self._tab_changed(index)
        return index

    def new_tab(self):
        """「+」：加一张新标签页，内容是空面板上的四个动作。"""
        self._artifact_override = None
        index = self._add_home_tab()
        if hasattr(self, "toggle_button") and not self.requested_open:
            self.set_open(True)
        return index

    def show_artifacts(self, paths):
        def _prepare(_was_open):
            self._artifact_override = list(paths)
            self._ensure_tab(self.TAB_HOME, '新标签页')
            self.home.set_artifacts(self._artifact_override)

        self._open_with_tab(_prepare)
        self.sync_context()

    def _refresh_artifacts(self):
        from codepulse.desktop.workspace.desktop_artifacts import (
            history_artifact_records, resolve_artifact_source,
        )
        history = self.host.conversation.history
        signature = (self._context, id(history), len(history),
                     sum(len(message.tool_results) for message in history[-2:]))
        if signature != getattr(self, '_artifact_signature', None):
            self._artifact_signature = signature
            self._session_artifact_records = history_artifact_records(history, self.host.project)
        records = getattr(self, '_session_artifact_records', [])
        self._session_artifacts = [resolve_artifact_source(rec.path, rec.snapshot)[0] for rec in records]
        paths = getattr(self, '_artifact_override', None)
        self.home.set_artifacts(paths if paths is not None else self._session_artifacts)

    def _artifacts_maybe_changed(self, *_):
        """文件树报外部增删时，让首页产物列表重过一遍存在性；没变化就原样早退。"""
        if self._closed or self._tab_kind(self.tabs.currentIndex()) != self.TAB_HOME:
            return
        if not self.home.isVisible():
            return
        if getattr(self, '_artifact_override', None) is None and getattr(self, '_session_artifact_records', None):
            from codepulse.desktop.workspace.desktop_artifacts import resolve_artifact_source
            self._session_artifacts = [
                resolve_artifact_source(rec.path, rec.snapshot)[0]
                for rec in self._session_artifact_records
            ]
            self.home.set_artifacts(self._session_artifacts)
            return
        if self.home.artifact_paths:
            self.home.set_artifacts(self.home.artifact_paths)

    def _display_file(self, path, *, replace_home=False):
        index = self._find_tab(self.TAB_FILE, path)
        replaced = False
        if index < 0:
            if path not in self.paths:
                self.paths.append(path)
            if replace_home and self.tabs.count() == 1 and self._tab_kind(0) == self.TAB_HOME:
                index = 0
                self._replace_tab(index, self.TAB_FILE, path, path.name, str(path))
                replaced = True
            else:
                index = self._add_tab(self.TAB_FILE, path, path.name, str(path))
        if self.tabs.currentIndex() != index:
            self.tabs.setCurrentIndex(index)
        elif replaced:
            self._tab_changed(index)
        else:
            stamp = file_stamp(path)
            html_ready = (
                not is_html_file(path)
                or (
                    self._html_preview_page is not None
                    and not self._html_preview_page._unloaded
                    and self._html_preview_page.path == Path(path)
                )
            )
            already_showing = (
                self.active_path == path
                and self._preview_kind is not None
                and self._preview_stamp == stamp
                and html_ready
            )
            if not already_showing:
                self._load_preview(path)

    def _tab_changed(self, index):
        kind = self._tab_kind(index)
        if kind is None:
            return
        viewer_updates = self.viewer.updatesEnabled()
        if viewer_updates:
            self.viewer.setUpdatesEnabled(False)
        try:
            self.tabs.sync_close_buttons()
            self._invalidate("preview")
            self._image_controls(False)
            self.metadata.clear()
            self.metadata.hide()
            self.breadcrumb.hide()
            self.code_find.hide()
            self._showing_changes = kind == self.TAB_CHANGES
            if self._html_preview_page is not None and kind != self.TAB_FILE:
                self._html_preview_page.stop(freeze=True)
            self._sync_viewer_bar(kind)
            self.attach_button.setEnabled(False)
            self.viewer_refresh_button.setEnabled(False)
            self._preview_kind = None
            self.view_modes.blockSignals(True)
            self.view_modes.setTabEnabled(0, False)
            self.view_modes.setTabEnabled(1, False)
            self.view_modes.blockSignals(False)
            if kind == self.TAB_CHANGES:
                self.attach_button.hide()
                self.viewer_refresh_button.hide()
                self.view_modes.hide()
                self._elided_title_key = None
                self._viewer_file_icon.hide()
                self._viewer_file_dir.setText("")
                self._viewer_file_dir.hide()
                self.viewer_name.setText("工作区变更")
                self.viewer_name.show()
                self.pages.setCurrentWidget(self.changes_page)
                self.copy_artifact.show()
                self.find_button.show()
                self._place_change_list()
                self._update_change_state()
                if hasattr(self, "poll_timer") and not self.isHidden():
                    self._load_changes()
            elif kind == self.TAB_FILE:
                self._place_change_list()
                self.fit, self.zoom = True, 100
                self._load_preview(self._tab_payload(index))
            else:
                # 新标签页 / 工作空间 / 浏览器 / 终端 / 后台任务：各自的页面，没有查看栏要维护。
                if kind == self.TAB_BROWSER:
                    self.browser_page = self._tab_payload(index)
                    self._touch_browser(self.browser_page)
                elif kind == self.TAB_TERMINAL:
                    self.terminal_page = self._tab_payload(index)
                page = {self.TAB_HOME: self.home,
                        self.TAB_WORKSPACE: self.workspace_page,
                        self.TAB_BROWSER: self.browser_page,
                        self.TAB_TERMINAL: self.terminal_page,
                        self.TAB_BACKGROUND: self._background_pages.get(self._tab_payload(index)),
                        self.TAB_SUBAGENT: self._subagent_pages.get(self._tab_payload(index))}[kind]
                self._place_change_list()
                self.attach_button.hide()
                self.viewer_refresh_button.hide()
                self.view_modes.hide()
                self.copy_artifact.hide()
                self.find_button.hide()
                self.pages.setCurrentWidget(page if page is not None else self.home)
                # 这些页默认不带左侧目录；上一页临时展开的目录也收回去。
                self._home_tree = False
                if kind == self.TAB_HOME:
                    self._refresh_artifacts()
            self._sync_explorer()
        finally:
            if viewer_updates:
                self.viewer.setUpdatesEnabled(True)
        if hasattr(self, "poll_timer"):
            if self.isHidden() or kind in (self.TAB_BROWSER, self.TAB_BACKGROUND, self.TAB_SUBAGENT):
                self.poll_timer.stop()
            elif not self.poll_timer.isActive():
                self.poll_timer.start()
        if kind == self.TAB_TERMINAL:
            self.terminal_page.focus_input()

    def _sync_viewer_bar(self, kind):
        """查看栏只属于文件与变更页；其余页不该有「加入对话 / 预览」这些按钮。"""
        self.viewer_bar.setVisible(kind == self.TAB_FILE)

    def close_tab(self, index, *, auto_close=True):
        if not 0 <= index < len(self._tab_kinds):
            return
        kind, payload = self._tab_kinds[index]
        if kind == self.TAB_FILE:
            if payload in self.paths:
                self.paths.remove(payload)
            if not self.paths:
                self._project_previews.pop(self._root, None)
        elif kind == self.TAB_TERMINAL:
            # 关终端标签页就得停掉还在跑的命令，不能让它挂着孤儿进程。
            payload.reset(self._root or self.host.project)
        elif kind == self.TAB_BACKGROUND:
            # 关的只是"看输出"的窗口，后台进程继续跑；取消要在胶囊面板里点。
            page = self._background_pages.pop(payload, None)
            if page is not None:
                self.pages.removeWidget(page)
                page.deleteLater()
        elif kind == self.TAB_SUBAGENT:
            page = self._subagent_pages.pop(payload, None)
            if page is not None:
                self.pages.removeWidget(page)
                page.deleteLater()
        elif kind == self.TAB_BROWSER:
            payload.sync_project(self._root or self.host.project)
        self._tab_kinds.pop(index)
        # 先静音再删：removeTab 会顺手把 currentChanged 发出来，那时下标已经对不上。
        self.tabs.blockSignals(True)
        self.tabs.removeTab(index)
        self.tabs.blockSignals(False)
        if not self.tabs.count():
            if kind == self.TAB_FILE:
                self.active_path = None
                if is_html_file(payload) and self._html_preview_page is not None:
                    self._html_preview_page.unload()
            self._artifact_override = None
            if auto_close:
                self.set_open(False)
            return
        # Removing the current tab can keep its numeric index while selecting
        # a different file, so explicitly resolve the active tab again.
        self._tab_changed(self.tabs.currentIndex())
        if kind == self.TAB_FILE and is_html_file(payload) and self._html_preview_page is not None:
            current_kind = self._tab_kind(self.tabs.currentIndex())
            current_payload = self._tab_payload(self.tabs.currentIndex())
            if current_kind != self.TAB_FILE or not is_html_file(current_payload):
                self._html_preview_page.unload()

    def _load_preview(self, path, *, force_reload=False):
        self._showing_changes = False
        stamp = file_stamp(path)
        stamp_changed = self.active_path == path and stamp != self._preview_stamp
        effective_reload = bool(force_reload or stamp_changed)
        preferred_mode = (self.view_modes.currentIndex()
                          if force_reload and self.active_path == path else None)
        self._force_reload_preview = effective_reload
        self._reload_view_mode = preferred_mode
        self._pending_preview_path = None
        self._preview_loading_timer.stop()
        if self._html_preview_page is not None and not is_html_file(path):
            # 换到别的文件：网页预览页要停下，页面里的动画循环不该在后台继续跑。
            self._html_preview_page.stop(freeze=True)
        self._leave_compact_explorer()
        self._place_change_list()
        self.active_path = path
        if not self._is_session_internal_path(path, self._root):
            self._project_previews[self._root] = path
        self._reveal_file(path)
        self._preview_stamp = stamp
        self._preview_kind = None
        self._update_file_title()
        # 视频页不摆标题：名字已经在页签上，打开文件夹与另存为都在右侧 ⋯ 菜单里，
        # 查看栏留一行空白只会把播放器往下压。
        self.viewer_name.setVisible(path.suffix.lower() not in INLINE_VIDEO_SUFFIXES)
        self.viewer_name.setToolTip(str(path))
        from codepulse.desktop.workspace import desktop_workspace as _ws
        read_fn = _ws.read_preview
        display_path = path.relative_to(self._root).as_posix() if self._root and path.is_relative_to(self._root) else str(path)
        self.breadcrumb.setText(display_path)
        self.breadcrumb.setToolTip(str(path))
        self.breadcrumb.hide()
        if not force_reload and read_fn is _DEFAULT_READ_PREVIEW:
            cached = self._preview_cache_get(path, stamp)
            if cached is not None:
                self._invalidate("preview")
                self._apply_preview_result(cached)
                return
            suffix = path.suffix.lower()
            can_sync_fast = (
                stamp is not None
                and (
                    suffix in INLINE_VIDEO_SUFFIXES
                    or (suffix not in IMAGE_SUFFIXES
                        and suffix not in DOCUMENT_SUFFIXES
                        and stamp[1] <= _SYNC_FAST_TEXT_LIMIT)
                )
            )
            if can_sync_fast:
                self._invalidate("preview")
                try:
                    result = _DEFAULT_READ_PREVIEW(path, _NEVER_CANCEL)
                except (OSError, ValueError) as exc:
                    self._apply_preview_error(str(exc))
                else:
                    self._preview_cache_put(path, stamp, result)
                    self._apply_preview_result(result)
                return
        self.view_modes.blockSignals(True)
        self.view_modes.setTabEnabled(0, False)
        self.view_modes.setTabEnabled(1, False)
        self.view_modes.blockSignals(False)
        self._image = self.canvas.image = None
        self._image_controls(False)
        self.save_button.hide()
        self.metadata.clear()
        self.attach_button.setEnabled(False)
        self.viewer_refresh_button.setEnabled(True)
        self.viewer_refresh_button.show()
        self._pending_preview_path = path
        if (is_html_file(path) and self._html_preview_page is not None
                and self._html_preview_page.view is not None
                and (effective_reload or self._html_preview_page.path is None or self._html_preview_page._unloaded)):
            if not force_reload and read_fn is _DEFAULT_READ_PREVIEW and preferred_mode != 1:
                self._html_preview_page.root = self._root
                self._html_preview_page.load(path, force_reload=effective_reload)
            self.pages.setCurrentWidget(self._html_preview_page)
        elif (is_html_file(path) and not force_reload and read_fn is _DEFAULT_READ_PREVIEW
                and preferred_mode != 1):
            html_page = self._html_page()
            html_page.root = self._root
            html_page.load(path, force_reload=effective_reload)
            self.pages.setCurrentWidget(html_page)
        else:
            # 异步读盘未超时前先保持已有的文件内容，只有原本在首页/变更/空白页或面板未显露时
            # 才先切到干净的空占位页；超过 140ms 后再温和显示「正在读取…」，避免切文件时闪出一帧空白。
            if self.isHidden() or self.pages.currentWidget() in (self.home, self.empty, self.changes_page):
                self.empty.setText("")
                self.pages.setCurrentWidget(self.empty)
            self._preview_loading_timer.start()
        self._submit("preview", lambda cancel: read_fn(path, cancel))

