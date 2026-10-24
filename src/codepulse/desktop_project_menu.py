"""Project context menu; operations retain a path, never a transient sidebar row."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QMenu

from .desktop_popup import attach_popup_trigger_reset, white_palette
from . import desktop_theme as theme
from .desktop_typography import FONT_STACK_CSS, text_font
from .desktop_file_icons import FILE_ICONS


_PATHS = {
    "pin": '<path d="m8 3 8 2-2 6 3 4-5-1-4 5-1-6-4-3 5-2Z"/><path d="m8 16-5 5"/>',
    "edit": '<path d="m14 4 6 6M4 16l12-12 4 4L8 20H4Z"/>',
    "section": '<path d="M8 5h13M8 12h13M8 19h13M3 5h1M3 12h1M3 19h1"/>',
    "folder": FILE_ICONS['folder_closed'],
    "archive": '<rect x="4" y="7" width="16" height="14" rx="3"/><path d="M3 3h18v4H3ZM9 12h6"/>',
    "remove": '<path d="m6 6 12 12M18 6 6 18"/>',
}


def action_icon(kind, dpr):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
           f'fill="none" color="{theme.token("ink_soft")}" stroke="{theme.token("ink_soft")}" stroke-width="1.6" stroke-linecap="round" '
           f'stroke-linejoin="round">{_PATHS[kind]}</svg>')
    pixmap = QPixmap(round(18 * dpr), round(18 * dpr))
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, 18, 18))
    return QIcon(pixmap)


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
        menu = QMenu(self.w)
        menu.setObjectName("projectContextMenu")
        menu.setFont(text_font(15))
        white_palette(menu)
        theme.style_widget(menu, f"""
            QMenu {{ background:@sheet; color:@ink; border:1px solid @border;
                border-radius:10px; padding:7px 0; font-family:{FONT_STACK_CSS}; font-size:15px; }}
            QMenu::item {{ padding:9px 30px 9px 36px; min-width:185px; background:transparent; }}
            QMenu::item:selected {{ background:@hover; }}
            QMenu::item:disabled {{ color:@faint; }}
            QMenu::separator {{ height:1px; background:@border; margin:6px 0; }}
            QMenu::icon {{ left:12px; }}
        """)

        def add(title, kind, callback, *, enabled=True):
            action = menu.addAction(action_icon(kind, self.w.devicePixelRatioF()), title)
            action.setEnabled(enabled)
            action.triggered.connect(lambda _checked=False: callback(project))
            return action

        add("取消置顶" if self.registry.is_pinned(project) else "置顶", "pin", self.toggle_pin)
        add("编辑", "edit", self.edit)
        menu.addSeparator()
        section = menu.addMenu(action_icon("section", self.w.devicePixelRatioF()), "分区")
        white_palette(section)
        for name in ["", *self.registry.sections()]:
            action = section.addAction(name or "未分区")
            action.setCheckable(True)
            action.setChecked(name == self.registry.section(project))
            action.triggered.connect(lambda _checked=False, name=name: self.set_section(project, name))
        section.addSeparator()
        section.addAction("新建分区…").triggered.connect(lambda: self.new_section(project))
        add("在资源管理器中打开", "folder", self.w._reveal_folder)
        menu.addSeparator()
        add("归档聊天", "archive", self.archive, enabled=not (self.w.busy and project == self.w.project))
        archived = self.registry.archived_sessions(project)
        if archived:
            add(f"恢复归档聊天（{len(archived)}）", "archive", self.restore)
        menu.addSeparator()
        add("移除项目", "remove", self.remove, enabled=not (self.w.busy and project == self.w.project))
        self.w._project_menu = menu
        # 项目卡片也是"点击开合"的弹层触发器：收起后同样要把悬停灰底归位。
        trigger = getattr(self.w, "project_buttons", {}).get(project)
        if trigger is not None:
            attach_popup_trigger_reset(menu, trigger)
        menu.popup(position)

    def toggle_pin(self, project):
        if project not in self.registry.paths:
            return
        self.registry.toggle_pin(project)
        self.w._refresh_projects()

    def edit(self, project):
        if project not in self.registry.paths:
            return
        name = self.w._ask_text("编辑项目", self.registry.display_name(project),
                                f"项目显示名称\n文件夹：{project}", "保存")
        if name is None:
            return
        try:
            self.registry.rename(project, name)
        except ValueError as exc:
            self.w._set_status(str(exc))
            return
        self.w._refresh_projects()
        self.w._set_status("项目名称已保存", timeout_ms=2400)

    def set_section(self, project, name):
        if project not in self.registry.paths:
            return
        self.registry.set_section(project, name)
        self.w._refresh_projects()

    def new_section(self, project):
        name = self.w._ask_text("新建项目分区", "", "分区名称", "创建")
        if name:
            self.set_section(project, name)

    def archive(self, project):
        if project not in self.registry.paths or (self.w.busy and project == self.w.project):
            return
        if project == self.w.project:
            try:
                self.w.session_controller.save()
            except OSError as exc:
                self.w._set_status(f"无法归档聊天：{exc}")
                return
        identities = [session.session_id for session, owner in self.w._iter_recent_sessions() if owner == project]
        self.registry.archive_sessions(project, identities)
        self.w._refresh_sessions()
        self.w._set_status(f"已归档 {len(identities)} 个聊天，可在项目右键菜单恢复", timeout_ms=3500)

    def restore(self, project):
        self.registry.restore_archived_sessions(project)
        self.w._refresh_sessions()
        self.w._set_status("归档聊天已恢复", timeout_ms=2400)

    def remove(self, project):
        if project not in self.registry.paths or (self.w.busy and project == self.w.project):
            return
        if project == self.w.project:
            try:
                # 与 archive 同一守卫：当前对话落不了盘就不能移除，否则切换项目
                # 的过程会把它丢掉。首页"无会话且无历史不写盘"的优化在 save() 内部。
                self.w.session_controller.save()
            except OSError as exc:
                self.w._set_status(f"无法移除项目：{exc}")
                return
            self.w.clear_project_selection()
            if self.w.project == project:
                return
        self.registry.remove(project)
        self.navigation.expanded.discard(project)
        self.navigation.show_all.discard(project)
        self.w._refresh_sessions()
        self.w._set_status("项目已从侧栏移除，文件和聊天历史保留", timeout_ms=3500)
