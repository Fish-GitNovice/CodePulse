"""Project context menu; operations retain a path, never a transient sidebar row."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication, QDialog

from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, popup_open
from codepulse.glass.controls import GlassSessionPopup


class ProjectActions:
    def __init__(self, navigation):
        self.navigation = navigation
        self.w = navigation.w

    @property
    def registry(self):
        return self.w.project_registry

    def show(self, project, position):
        project = Path(project).resolve()
        if project not in self.registry.paths:
            return
        previous = getattr(self.w, "_project_menu", None)
        if popup_open(previous):
            previous.close()
        # 与侧栏会话右键菜单共用同一套 `GlassSessionPopup` 浮层卡片：圆角、
        # 间距、自绘悬停胶囊、分隔细线及危险项红字/红图标完全一致。
        actions = [
            {
                "title": "打开文件夹",
                "icon_name": "folder",
                "callback": lambda p=project: self.w._reveal_folder(p),
            },
            {
                "title": "重命名",
                "icon_name": "rename",
                "callback": lambda p=project: self.edit(p),
            },
            (None, None),
            {
                "title": "移除项目",
                "icon_name": "remove",
                "callback": lambda p=project: self.remove(p),
                "enabled": not (self.w.busy and project == self.w.project),
                "danger": True,
            },
        ]
        menu = GlassSessionPopup(self.w, actions, width=None, compact=True)
        menu.setObjectName("projectContextMenu")
        # 项目行也是"点击开合"的弹层触发器：登记 trigger 后，收起时由
        # WhitePopup.hideEvent 自动把悬停灰底归位，且左键点回触发器不重放。
        trigger = getattr(self.w, "project_buttons", {}).get(project)
        if trigger is not None:
            menu.trigger = trigger
        self.w._project_menu = menu
        screen = QApplication.screenAt(position) or QApplication.primaryScreen()
        if screen is not None:
            bounds = screen.availableGeometry()
            x = min(
                max(bounds.left() + 4 - POPUP_MARGIN, position.x() - POPUP_MARGIN),
                max(bounds.left() + 4 - POPUP_MARGIN, bounds.right() + 1 + POPUP_MARGIN - 4 - menu.width()),
            )
            y = min(
                max(bounds.top() + 4 - POPUP_MARGIN, position.y() - POPUP_MARGIN),
                max(bounds.top() + 4 - POPUP_MARGIN, bounds.bottom() + 1 + POPUP_MARGIN - 4 - menu.height()),
            )
            menu.move(x, y)
        else:
            menu.move(position.x() - POPUP_MARGIN, position.y() - POPUP_MARGIN)
        menu.show()

    def edit(self, project):
        if project not in self.registry.paths:
            return
        # 改名、源文件夹、移除三件事现在在同一个弹窗里（参考稿 2026-11-02）：
        # 旧版只问一个名字，却铺开一块 145px 高的多行文本框，弹窗高度是需要的两倍。
        from codepulse.desktop.shell.desktop_project_editor import ProjectEditorDialog, apply_folder_changes, source_folders
        dialog = ProjectEditorDialog(
            self.w, project,
            initial_name=self.registry.display_name(project),
            extra_folders=source_folders(project),
            dpr=self.w.devicePixelRatioF())
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if dialog.removed:
            self.remove(project)
            return
        added, removed = dialog.folder_diff()
        if added or removed:
            apply_folder_changes(self.w, project, added, removed)
        name = dialog.result_name()
        if name and name != self.registry.display_name(project):
            try:
                self.registry.rename(project, name)
            except ValueError as exc:
                self.w._set_status(str(exc))
                return
        self.w._refresh_projects()
        self.w._set_status("项目设置已保存", timeout_ms=2400)

    def remove(self, project):
        if project not in self.registry.paths or (self.w.busy and project == self.w.project):
            return
        # 移除＝删档（2026-11-16 用户口径）：以前只摘侧栏行、聊天档案全留，
        # 重新添加同一个文件夹时十几天的旧会话又原样回来。删档不可撤销，
        # 所以两个入口（右键菜单、重命名弹窗里的「移除本地项目」）都要过这道门。
        from codepulse.sessions import list_sessions
        try:
            count = len(list_sessions(str(project)))
        except (OSError, ValueError):
            count = 0
        detail = (f"移除「{self.registry.display_name(project)}」？该项目的 {count} 条聊天记录"
                  "会被删除，且无法恢复。项目文件夹本身不受影响。" if count else
                  f"移除「{self.registry.display_name(project)}」？项目文件夹本身不受影响。")
        if not self.w._confirm("移除项目", detail, "移除"):
            return
        if project == self.w.project:
            try:
                # 当前对话落不了盘就不能移除，否则切换项目的过程会把它丢掉。
                # 首页"无会话且无历史不写盘"的优化在 save() 内部。
                self.w.session_controller.save()
            except OSError as exc:
                self.w._set_status(f"无法移除项目：{exc}")
                return
            self.w.clear_project_selection()
            if self.w.project == project:
                return
        # 先切走再删：活着的会话、静态预览服务、配置监听器和终端句柄都会锁住 Windows 目录。
        from codepulse.tool.static_preview import previews
        previews.close_project(project)
        monitor = getattr(self.w, "_model_config_watch", None)
        if monitor is not None and hasattr(monitor, "unwatch_project"):
            monitor.unwatch_project(project)
        ws = getattr(self.w, "file_workspace", None)
        terminals = list(getattr(ws, "_terminal_pages", ()) or ()) if ws is not None else []
        if not terminals and ws is not None:
            single = getattr(ws, "terminal_page", None) or getattr(ws, "terminal", None)
            if single is not None:
                terminals = [single]
        target_project = Path(project).resolve()
        for terminal in terminals:
            try:
                term_dir = getattr(terminal, "cwd", None) or getattr(terminal, "root", "")
                if term_dir and Path(term_dir).resolve().is_relative_to(target_project):
                    terminal.shutdown(wait=True)
            except (OSError, ValueError):
                pass
        deleted, failed = self.w.conversation_view.delete_project_sessions(project)
        self.registry.remove(project)
        self.navigation.expanded.discard(project)
        self.navigation.save_expanded()
        self.navigation.show_all.discard(project)
        self.w._refresh_sessions()
        if failed:
            self.w._set_status(
                f"项目已移除，但 {failed} 条聊天记录删除失败（任务仍在运行）",
                timeout_ms=5000)
        else:
            self.w._set_status(
                f"项目已移除，{deleted} 条聊天记录已删除，项目文件夹保留" if deleted
                else "项目已移除，项目文件夹保留", timeout_ms=3500)
