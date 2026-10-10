"""Dark workspace chrome matching the supplied reference."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from . import desktop_theme as theme
from . import desktop_typography as typography


class ReferenceChrome:
    """深色档专属的几件 chrome：状态灯、停止、执行条、账号行、待处理胶囊。

    这里**只留仍然可达**的控件。原先还有四块——侧栏导航行（`nav`）、会话筛选
    （`filters`）、分组工具行（`grouping`）、置顶开关（`pins`）——它们在
    `SidebarNavigation` 出现后就被后者无条件隐藏了，且后者的项目分组 / 搜索 /
    展开收起覆盖了同样的需求，所以整块删除（连同只挂在它们上面的
    `more` / `set_filter` / `toggle_grouping` / `toggle_pinned` / `delete_current` /
    `project_menu` 与 `SessionCardDelegate`）。**别再自动加回来**：想加侧栏控件请加在
    `SidebarNavigation` 上，那里才是当前生效的侧栏实现。
    """

    def __init__(self, window):
        self.w = w = window
        self.active = False
        self._snapshot = None
        self._spacers = [(w.side.layout().itemAt(i).spacerItem(), w.side.layout().itemAt(i).spacerItem().sizeHint().height()) for i in range(w.side.layout().count()) if w.side.layout().itemAt(i).spacerItem()]
        self._project_row = next(w.side.layout().itemAt(i).layout() for i in range(w.side.layout().count()) if w.side.layout().itemAt(i).layout() and w.side.layout().itemAt(i).layout().indexOf(w.projects_heading) >= 0)
        self._brand_row = next(w.side.layout().itemAt(i).layout() for i in range(w.side.layout().count()) if w.side.layout().itemAt(i).layout() and any(w.side.layout().itemAt(i).layout().itemAt(j).widget() and w.side.layout().itemAt(i).layout().itemAt(j).widget().objectName() == "brand" for j in range(w.side.layout().itemAt(i).layout().count())))
        self._agent_badge = w.side.findChild(QLabel, "agentBadge")
        self._old_footer = w.side.layout().itemAt(w.side.layout().count()-1).layout()
        self._old_new_text = w.new_button.text()
        self._header = w.topbar.layout()
        self.state = QLabel()
        self.state.setObjectName("referenceState")
        self.state.setFixedHeight(24)
        self.state.setStyleSheet("color:#e6c64c; background:rgba(98,74,13,120); border:1px solid #a18125; border-radius:12px; padding:3px 8px; font-size:12px;")
        self._header.insertWidget(6, self.state)
        self.stop = self.button("■  停止", w.stop, "停止当前回复")
        self._header.insertWidget(self._header.indexOf(w.more_button), self.stop)
        # 原来这里还有一个「文件夹 / 终端 / 面板」的图标胶囊，用户要求去掉：
        # 顶栏右侧现在只保留「● 状态 + ■ 停止 + − □ ×」。
        # 三个功能仍可达——项目文件走侧栏「项目文件」，任务记录走 chip 与执行条的 ›，
        # 打开项目文件夹走项目菜单。别再自动加回来。
        self.execution = QWidget()
        self.execution.setFixedHeight(30)
        self.execution.setStyleSheet("background:rgba(9,15,34,205);")
        row = QHBoxLayout(self.execution)
        row.setContentsMargins(16, 0, 14, 0)
        self.execution_text = QLabel()
        self.execution_text.setStyleSheet("color:#c0bfd4; font-size:12px;")
        row.addWidget(self.execution_text)
        row.addStretch()
        row.addWidget(self.button("›", lambda: self.show_dock("tasks"), "查看任务记录"))
        w.right_column.layout().insertWidget(1, self.execution)
        # 侧栏顶部原本在这里插一排 macOS 红黄绿交通灯（#ff6058/#ffca2f/#2bc93b）。
        # 用户要求去掉：它们不是本窗口的控件形态（窗口用右侧的 − □ ×），
        # 且落在"顶部最左侧不做任何实现"的范围里。别再自动加回来。
        # 侧栏底部的服务卡（账号·模型 / 输入输出 token / 查看上下文用量链接）已被用户
        # 要求去掉："你可以把这个面板去掉"。模型与用量改由 composer 里的上下文圆环呈现
        # （悬停弹一行气泡，见 ContextPopup）。别再自动加回来。
        self.profile = QWidget()
        profile = QHBoxLayout(self.profile)
        profile.setContentsMargins(0, 8, 0, 0)
        avatar = self.button("M", w.open_settings, "设置")
        avatar.setFixedSize(24, 24)
        avatar.setStyleSheet("background:#346a8b; color:#eef6ff; border:0; border-radius:12px; padding:0;")
        profile.addWidget(avatar)
        self.profile_name = QLabel("本地工作台")
        profile.addWidget(self.profile_name)
        profile.addStretch()
        self.project_name = QLabel()
        profile.addWidget(self.project_name)
        w.side.layout().addWidget(self.profile)
        w.sessions_box.setMouseTracking(True)
        self.chip = self.button("⌁  待处理 0 项  ›", lambda: self.show_dock("tasks"), "查看待处理任务")
        self.chip.setParent(w.main_panel)
        self.chip.setStyleSheet("color:#d5dfed; background:rgba(12,27,47,215); border:1px solid #334762; border-radius:15px; padding:6px 12px; font-size:12px;")
        self.widgets = (self.state, self.stop, self.execution, self.profile, self.chip)
        self._timer = QTimer(w)
        self._timer.setInterval(600)
        self._timer.timeout.connect(self.sync)
        self.apply()

    @staticmethod
    def icon(name):
        return QIcon(str(Path(__file__).parent / "assets" / f"reference-{name}.svg"))

    @staticmethod
    def button(text, callback, tooltip):
        b = QPushButton(text)
        b.clicked.connect(callback)
        b.setToolTip(tooltip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setStyleSheet("QPushButton { color:#e6eaf5; background:rgba(15,31,51,180); border:1px solid #38495f; border-radius:10px; padding:4px 8px; font-size:12px; } QPushButton:hover { background:rgba(54,75,99,210); }")
        return b

    def apply(self):
        w = self.w
        self.active = theme.is_dark()
        for widget in self.widgets:
            widget.setVisible(self.active)
        # 深色档要藏起来的：分享 / Spark / ⋯（⋯ 原有的重命名·导出已并入侧栏 ⋯ 与
        # 会话右键菜单）。`window_controls` 反过来——深色档**必须露出来**：窗口是无边框的，
        # 原先把 − □ × 一起藏掉，深色档下屏幕上根本没有任何关闭入口。
        for widget in (w.share_button, w.spark_badge, w.more_button, w.projects_scroll, w.projects_heading, w.sessions_heading):
            widget.setVisible(not self.active)
        w.window_controls.setVisible(True)
        self._style_window_buttons()
        if self._agent_badge:
            self._agent_badge.setVisible(not self.active)
        w.crumb_dot.setVisible(not self.active)
        separators = w.topbar.findChildren(QLabel, "crumbSep")
        if len(separators) > 1:
            separators[-1].setVisible(not self.active)
        for i in range(self._project_row.count()):
            widget = self._project_row.itemAt(i).widget()
            if widget:
                widget.setVisible(not self.active)
        for spacer, height in self._spacers:
            spacer.changeSize(0, min(height, 6) if self.active else height)
        for i in range(self._old_footer.count()):
            widget = self._old_footer.itemAt(i).widget()
            if widget:
                widget.setVisible(not self.active)
        w.new_button.setText("新建任务" if self.active else self._old_new_text)
        # Reorder the existing controls, rather than creating a second search.
        side = w.side.layout()
        side.removeWidget(w.new_button)
        side.insertWidget(3 if self.active else side.indexOf(w.session_search)+1, w.new_button)
        if self.active:
            w.session_search.setStyleSheet("QLineEdit { background:rgba(13,23,44,210); color:#e5e6f2; border:1px solid #424254; border-radius:12px; padding:0 10px; font-size:13px; }")
            w.sessions_box.setStyleSheet("QListWidget { background:transparent; border:0; padding:0; } QListWidget::item { margin:0; padding:0; border:0; }")
            w.side.layout().setContentsMargins(18, 10, 12, 12)
            w.status.setAlignment(Qt.AlignmentFlag.AlignLeft)
            self._timer.start()
        else:
            self._timer.stop()
            # 只刷本窗口的子树，别用 `refresh_widgets()`（无参 = `QApplication.allWidgets()`）。
            # `apply()` 会在 `__init__` 里被调一次，那时窗口还没构造完，而 allWidgets()
            # 会把**进程里所有**窗口（含之前用例遗留、C++ 已析构的）一起遍历——
            # 逐条 `setStyleSheet`/`update` 会踩到悬空控件，表现为
            # `Windows fatal exception 0xc0000374`（Qt 堆损坏，崩点还会漂移）。
            # 主题真正切换时 `apply_theme()` 已经在调 `reference.apply()` 之前全局刷过一遍，
            # 这里收窄不会漏掉任何窗口。
            theme.refresh_widgets(w)
            w.sessions_box.setStyleSheet("")
            w.side.layout().setContentsMargins(13, 12, 13, 16)
            w.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._brand_row.removeWidget(w.side_toggle)
            self._header.insertWidget(0, w.side_toggle)
            w.side_toggle.setText("☰")
        self.sync()
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            navigation.apply()
        w._refresh_sessions()
        QTimer.singleShot(0, w, w._layout_stage)

    def _style_window_buttons(self):
        """顶栏右侧的 − □ ×：深色档要换一套颜色。

        浅色档的 QSS 是 `color:#4c5560`（深灰），压在深色顶栏上等于隐形，所以这里按主题
        取墨色重写一份；切回浅色档时清空，让全局 QSS 接管（`refresh_widgets()` 只管
        样式表、且只认 `_codepulseThemeStyle`，而这三个按钮的样式来自全局 QSS）。
        """
        w = self.w
        if not self.active:
            for button in (w.min_button, w.max_button, w.close_button):
                button.setStyleSheet("")
            return
        ink = theme.color(typography.INK).name()
        for button, name, size in ((w.min_button, "windowButton", 18),
                                   (w.max_button, "windowButton", 18),
                                   (w.close_button, "closeButton", 20)):
            hover = ("QPushButton#closeButton:hover { color:white; background:rgba(204,85,95,205); }"
                     if name == "closeButton" else
                     "QPushButton#windowButton:hover { background:rgba(74,94,125,100); }")
            button.setStyleSheet(
                f"QPushButton#{name} {{ color:{ink}; background:transparent; border:none; "
                f"border-radius:8px; padding:0; font-size:{size}px; }}" + hover)

    def sync(self):
        if not self.active:
            return
        w = self.w
        if w.side.isHidden():
            if self._header.indexOf(w.side_toggle) < 0:
                self._brand_row.removeWidget(w.side_toggle)
                self._header.insertWidget(0, w.side_toggle)
        else:
            if self._brand_row.indexOf(w.side_toggle) < 0:
                self._header.removeWidget(w.side_toggle)
                self._brand_row.addWidget(w.side_toggle)
        w.side_toggle.setText("◫")
        w.side_toggle.show()
        waiting = bool(w.busy and (w._pending_prompt is not None or w._input_locked or "等待" in w._turn_stage))
        self.state.setText("●  仍在等待" if waiting else "●  运行中" if w.busy else "●  已完成" if w.showing_chat else "●  就绪")
        self.execution_text.setText("⌁  "+("正在执行" if w.busy else "等待开始" if not w.showing_chat else "已完成"))
        self.stop.setEnabled(w.busy)
        self.project_name.setText(w.selected_project.name if w.selected_project else "普通聊天")
        manager = getattr(w, "task_manager", None)
        tasks = manager.list() if manager else []
        pending = sum(getattr(t.status, "value", "") in {"running", "pending"} for t in tasks)+int(w._pending_prompt is not None)
        self.chip.setText(f"⌁  待处理 {pending} 项  ›")
        self.chip.adjustSize()
        self.chip.move(max(0, w.main_panel.width()-self.chip.width()-12), 12)
        self.chip.raise_()
        snapshot = (w.busy, w._input_locked, w._pending_prompt is not None, w._last_error, w.session_id, w.project)
        if snapshot != self._snapshot:
            self._snapshot = snapshot
            w._refresh_sessions()

    def show_dock(self, view):
        if self.w.files_panel.isHidden():
            self.w._toggle_files()
        self.w.dock.show_view(view)
