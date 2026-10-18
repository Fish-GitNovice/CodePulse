"""Shared workspace chrome matching the supplied reference in every theme."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from . import desktop_theme as theme
from . import desktop_typography as typography


class ReferenceChrome:
    """各主题共用状态灯、停止和执行条；账号行仍保留原有主题行为。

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
        self._header.insertWidget(6, self.state)
        self.stop = self.button("■  停止", w.stop, "停止当前回复")
        self._header.insertWidget(self._header.indexOf(w.more_button), self.stop)
        # 原来这里还有一个「文件夹 / 终端 / 面板」的图标胶囊，用户要求去掉：
        # 顶栏右侧现在只保留「● 状态 + ■ 停止 + − □ ×」。
        # 待处理胶囊及其右侧面板也已按用户要求移除，别再加回入口。
        self.execution = QWidget()
        self.execution.setObjectName("executionBar")
        self.execution.setFixedHeight(30)
        self.execution.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        row = QHBoxLayout(self.execution)
        row.setContentsMargins(12, 2, 14, 2)
        self.execution_text = QLabel()
        self.execution_text.setObjectName("executionStatus")
        self.execution_text.setFixedHeight(24)
        row.addWidget(self.execution_text)
        row.addStretch()
        w.file_workspace.toggle_button.setFixedSize(26, 26)
        row.addWidget(w.file_workspace.toggle_button)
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
        self.widgets = (self.state, self.stop, self.execution, self.profile)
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
        for widget in (self.state, self.stop, self.execution):
            widget.show()
        self.profile.setVisible(self.active)
        # 新版顶部结构与主题无关，原有操作仍可从侧栏菜单和输入栏进入。
        for widget in (w.share_button, w.spark_badge, w.more_button):
            widget.hide()
        for widget in (w.projects_scroll, w.projects_heading, w.sessions_heading):
            widget.setVisible(not self.active)
        w.window_controls.setVisible(True)
        self._style_topbar()
        self._style_window_buttons()
        if self._agent_badge:
            self._agent_badge.setVisible(not self.active)
        w.crumb_dot.hide()
        separators = w.topbar.findChildren(QLabel, "crumbSep")
        if len(separators) > 1:
            separators[-1].hide()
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
        else:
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
        self._timer.start()
        self.sync()
        navigation = getattr(w, "sidebar_navigation", None)
        if navigation is not None:
            navigation.apply()
        w._refresh_sessions()
        QTimer.singleShot(0, w, w._layout_stage)

    def _style_topbar(self):
        """尺寸与边框形态共用，只按实际生效的主题选色。"""
        dark = theme.is_dark()
        ink, fill, edge = (("#e6c64c", "rgba(98,74,13,120)", "#a18125") if dark else
                           ("#80640b", "rgba(250,240,199,200)", "#b59b48"))
        self.state.setStyleSheet(
            f"color:{ink}; background:{fill}; border:1px solid {edge}; "
            "border-radius:12px; padding:3px 8px; font-size:12px;")
        ink, fill, edge, hover = (("#e6eaf5", "rgba(15,31,51,180)", "#38495f", "rgba(54,75,99,210)") if dark else
                                  ("#333b44", "rgba(250,250,250,180)", "#adb5bf", "rgba(236,238,241,210)"))
        self.stop.setStyleSheet(
            f"QPushButton {{ color:{ink}; background:{fill}; border:1px solid {edge}; "
            "border-radius:10px; padding:4px 8px; font-size:12px; } "
            f"QPushButton:hover {{ background:{hover}; }}")
        self.execution.setStyleSheet(
            "QWidget#executionBar { background:rgba(9,15,34,205); border:none; }" if dark else
            "QWidget#executionBar { background:rgba(244,247,252,205); border:none; }")
        ink, fill, edge = (("#c0bfd4", "rgba(255,255,255,14)", "rgba(157,173,204,38)") if dark else
                           ("#526171", "rgba(255,255,255,155)", "rgba(150,170,194,80)"))
        self.execution_text.setStyleSheet(
            f"QLabel#executionStatus {{ color:{ink}; background:{fill}; border:1px solid {edge}; "
            "border-radius:9px; padding:0 8px; font-size:12px; }")

    def _style_window_buttons(self):
        """所有主题使用相同的窗口按钮形态，墨色和悬停底随主题变化。"""
        w = self.w
        ink = theme.color(typography.INK).name()
        hover_fill = "rgba(74,94,125,100)" if theme.is_dark() else "rgba(150,166,184,100)"
        for button, name, size in ((w.min_button, "windowButton", 18),
                                   (w.max_button, "windowButton", 18),
                                   (w.close_button, "closeButton", 20)):
            hover = ("QPushButton#closeButton:hover { color:white; background:rgba(204,85,95,205); }"
                     if name == "closeButton" else
                     f"QPushButton#windowButton:hover {{ background:{hover_fill}; }}")
            button.setStyleSheet(
                f"QPushButton#{name} {{ color:{ink}; background:transparent; border:none; "
                f"border-radius:8px; padding:0; font-size:{size}px; }}" + hover)

    def sync(self):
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
        idle = "失败" if w._last_error else "已停止" if w._stopped else "已完成" if w.showing_chat else "就绪"
        outcome = getattr(w, '_turn_outcome', '')
        if not w._last_error and not w._stopped:
            idle = {'needs_input': '等待补充信息', 'blocked': '需要处理', 'answered': '已回复'}.get(outcome, idle)
        self.state.setText("●  仍在等待" if waiting else "●  运行中" if w.busy else "●  " + idle)
        execution = "请求失败" if w._last_error else "已停止" if w._stopped else "已完成" if w.showing_chat else "等待开始"
        if not w._last_error and not w._stopped:
            execution = {'needs_input': '等待补充信息', 'blocked': '需要处理', 'answered': '已回复'}.get(outcome, execution)
        self.execution_text.setText("⌁  "+("正在执行" if w.busy else execution))
        self.stop.setEnabled(w.busy)
        self.project_name.setText(w.project_registry.display_name(w.selected_project) if w.selected_project else "普通聊天")
        snapshot = (w.busy, w._input_locked, w._pending_prompt is not None, w._last_error, w.session_id, w.project)
        if snapshot != self._snapshot:
            self._snapshot = snapshot
            w._refresh_sessions()
