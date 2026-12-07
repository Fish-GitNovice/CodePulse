"""Project context menu; operations retain a path, never a transient sidebar row."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QDialog

from codepulse.desktop.theme.desktop_menu import MENU_RULE_MARGIN, RoundedMenu, menu_style
from codepulse.desktop.theme.desktop_popup import attach_popup_trigger_reset, white_palette
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_file_icons import FILE_ICONS


# 图标列 + 勾选列的行：图标贴在行首，文字避开两块预留位。
# 行高按参考稿（2026-11-02）放宽到 10px 上下内边距：文字与图标之间留出呼吸，
# 整块菜单读起来是一列清楚的清单，而不是挤在一起的灰行。`min-width` 反而收窄了——
# 旧值 185 让菜单比最长的一项宽出一大截，深色档下像一块空面板；只剩三项之后
# 再收到 96：卡片宽度由「打开文件夹」五个字决定，右边不再拖一块空白。
PROJECT_MENU_ITEMS = (
    "QMenu::item { padding:6px 14px 6px 26px; min-width:72px; border-radius:6px;"
    " background:transparent; }"
    "QMenu::item:selected { background:@hover; }"
    "QMenu::item:disabled { color:@faint; }"
    f"QMenu::separator {{ height:1px; background:@divider; margin:{MENU_RULE_MARGIN}px 6px; }}"
    "QMenu::icon { left:10px; }"
)

# 工作区右键只剩三件事（2026-11-02 用户要求）：打开文件夹、重命名、移除项目。
# 置顶、分区、归档聊天三项连同它们的入口一起去掉了——少一层子菜单，也少三种
# "只有这个菜单能改、别处看不见"的状态。
_PATHS = {
    "edit": '<path d="m14 4 6 6M4 16l12-12 4 4L8 20H4Z"/>',
    "folder": FILE_ICONS['folder_closed'],
    "remove": '<path d="m6 6 12 12M18 6 6 18"/>',
}


def action_icon(kind, dpr, *, color=None, size=15):
    from codepulse.desktop.workspace.desktop_workspace import svg_icon

    return svg_icon(_PATHS[kind], color or theme.token("ink_soft"), dpr, size=size)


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
        if previous is not None:
            previous.close()
            previous.deleteLater()
        # 圆角卡片由 `desktop_menu` 统一画：原生 QMenu 是直角方窗，深色档下四角
        # 会露出实心方角（用户 2026-11-02 截图）。这里只保留行规则。
        # 调色板必须在样式表**之后**贴：QSS 的 `background:transparent` 会把
        # `QPalette::Window` 一并写成透明，先贴会被它盖掉（勾选框、滚动箭头这些
        # 由 Qt 自己画的部分读的就是调色板）。
        menu = RoundedMenu(self.w)
        menu.setObjectName("projectContextMenu")
        theme.style_widget(menu, menu_style(PROJECT_MENU_ITEMS))
        white_palette(menu)

        def add(title, kind, callback, *, enabled=True, danger=False):
            action = menu.addAction(
                action_icon(kind, self.w.devicePixelRatioF(), color=theme.token("danger") if danger else None),
                title)
            action.setEnabled(enabled)
            action.triggered.connect(lambda _checked=False: callback(project))
            return action

        add("打开文件夹", "folder", self.w._reveal_folder)
        add("重命名", "edit", self.edit)
        menu.addSeparator()
        add("移除项目", "remove", self.remove,
            enabled=not (self.w.busy and project == self.w.project), danger=True)
        self.w._project_menu = menu
        # 项目卡片也是"点击开合"的弹层触发器：收起后同样要把悬停灰底归位。
        trigger = getattr(self.w, "project_buttons", {}).get(project)
        if trigger is not None:
            attach_popup_trigger_reset(menu, trigger)
        menu.popup(position)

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
