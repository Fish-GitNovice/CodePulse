"""Add-menu, skill panel, and MCP connector panel controller for the desktop composer."""
from __future__ import annotations

import logging
from pathlib import Path
import shutil

from PySide6.QtCore import QPoint, QRect, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog

from codepulse.config import (
    load_mcp_servers,
    remove_mcp_server,
    set_mcp_server_enabled,
    upsert_mcp_server,
    user_config_path,
)
from codepulse.desktop.shell.desktop_shell_frames import _AddCascadeClickGuard
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, popup_open
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.glass import GlassAddPopup
from codepulse.glass.controls import ADD_SUBMENU_GAP, ConnectorPanel, SkillPanel
from codepulse.mcp.trust import remember_trust as remember_mcp_trust, server_fingerprint


class ComposerMenuController:
    """Owns the composer '+' menu, cascading skill/connector panels, and popup geometry."""

    def __init__(self, host) -> None:
        self.host = host
        self.add_menu = None
        self.add_panel = None
        self.add_panel_anchor = None
        self.placing_panel = False
        self.cascade_guard = _AddCascadeClickGuard(host)

    def is_menu_open(self) -> bool:
        return popup_open(self.add_menu)

    def dismiss_add_menu(self) -> None:
        if self.add_menu is not None:
            self.add_menu.close()

    def add_menu_closed(self) -> None:
        self.add_menu = None
        self.close_add_panel()
        self.sync_add_button_open(False)

    def show_add_menu(self) -> None:
        if self.add_menu is not None:
            self.add_menu.close()
            return
        self.open_add_popup(self.add_menu_actions())

    def open_add_popup(self, actions, heading="添加") -> None:
        host = self.host
        menu = GlassAddPopup(
            host.add_button,
            actions,
            host.composer.width(),
            heading,
            on_close=self.add_menu_closed,
            on_submenu_close=self.close_add_panel,
        )
        self.add_menu = menu
        menu.move(self.add_menu_origin(menu))
        menu.show()
        self.sync_add_button_open(True)

    def sync_add_button_open(self, open_: bool) -> None:
        state = bool(open_)
        btn = self.host.add_button
        if btn.property("menuOpen") == state:
            return
        btn.setProperty("menuOpen", state)
        btn.update()

    def close_add_panel(self) -> None:
        panel = self.add_panel
        self.add_panel = None
        self.add_panel_anchor = None
        self.cascade_guard.detach()
        if panel is not None:
            try:
                panel.close()
            except RuntimeError:
                pass
        menu = self.add_menu
        if menu is not None:
            sync = getattr(menu, "sync_hover", None)
            if callable(sync):
                sync()

    def add_panel_closed(self) -> None:
        panel = self.add_panel
        if panel is None:
            return
        self.add_panel = None
        self.add_panel_anchor = None
        self.cascade_guard.detach()
        menu = self.add_menu
        if menu is not None:
            clear = getattr(menu, "clear_open_row", None)
            if callable(clear):
                clear()
            self.dismiss_add_menu()

    def open_add_panel(self, build, anchor) -> None:
        self.close_add_panel()
        panel = build()
        self.add_panel = panel
        self.add_panel_anchor = anchor
        self.cascade_guard.attach()
        self.fit_add_panel(panel)
        panel.move(self.submenu_origin(panel, anchor))
        panel.show()
        menu = self.add_menu
        if menu is not None:
            sync = getattr(menu, "sync_hover", None)
            if callable(sync):
                sync()
                QTimer.singleShot(0, menu, sync)
        QTimer.singleShot(0, self.host, lambda: self.settle_add_panel(panel))

    def panel_bounds(self) -> QRect:
        host = self.host
        screen = host.screen()
        area = screen.availableGeometry() if screen is not None else QRect()
        frame = host.geometry()
        if area.isNull() or not frame.isValid():
            return area if not area.isNull() else frame
        overlap = area.intersected(frame)
        if overlap.width() < 320 or overlap.height() < 260:
            return area
        return overlap

    def fit_add_panel(self, panel) -> None:
        bounds = self.panel_bounds()
        if bounds.isNull():
            return
        floor = getattr(panel, "min_card_height", None)
        floor = floor() if callable(floor) else ui_px(240)
        budget = bounds.height() - 8
        centre = self.submenu_centre()
        if centre is not None:
            span = 2 * min(centre - bounds.top() - 4, bounds.bottom() - 4 - centre)
            budget = min(budget, max(span, floor))
        panel.fit_to_height(budget)

    def submenu_centre(self):
        menu = self.add_menu
        try:
            if menu is not None:
                origin = menu.mapToGlobal(QPoint(0, 0))
                return origin.y() + POPUP_MARGIN + (menu.height() - 2 * POPUP_MARGIN) / 2
        except RuntimeError:
            pass
        anchor = self.add_panel_anchor
        try:
            row_top = self.anchor_origin(anchor)
        except (RuntimeError, AttributeError):
            return None
        if row_top is None:
            return None
        try:
            height = anchor.height() if anchor is not None else 0
        except RuntimeError:
            height = 0
        return row_top.y() + height / 2

    def settle_add_panel(self, panel) -> None:
        if panel is not self.add_panel:
            return
        try:
            self.fit_add_panel(panel)
            self.place_add_panel(panel)
        except RuntimeError:
            pass

    def place_add_panel(self, panel=None) -> None:
        panel = panel if panel is not None else self.add_panel
        anchor = self.add_panel_anchor
        if panel is None or anchor is None or self.placing_panel:
            return
        self.placing_panel = True
        try:
            self.fit_add_panel(panel)
            panel.move(self.submenu_origin(panel, anchor))
        finally:
            self.placing_panel = False

    def reposition_open_popups(self) -> None:
        menu = self.add_menu
        if menu is not None:
            try:
                menu.move(self.add_menu_origin(menu))
            except RuntimeError:
                self.add_menu = None
        if self.add_panel is not None:
            try:
                self.place_add_panel(self.add_panel)
            except RuntimeError:
                self.add_panel = None

    def anchor_origin(self, anchor):
        try:
            if anchor is not None:
                return anchor.mapToGlobal(QPoint(0, 0))
        except RuntimeError:
            pass
        return self.host.add_button.mapToGlobal(QPoint(0, 0))

    def submenu_origin(self, panel, anchor):
        gap = ui_px(ADD_SUBMENU_GAP)
        menu = self.add_menu
        try:
            origin = menu.mapToGlobal(QPoint(0, 0)) if menu is not None else None
        except RuntimeError:
            origin = None
        if origin is None:
            row_top = self.anchor_origin(anchor)
            left = row_top.x()
            try:
                right = anchor.mapToGlobal(QPoint(anchor.width(), 0)).x()
            except (RuntimeError, AttributeError):
                btn = self.host.add_button
                right = btn.mapToGlobal(QPoint(btn.width(), 0)).x()
        else:
            left = origin.x() + POPUP_MARGIN
            right = origin.x() + menu.width() - POPUP_MARGIN

        centre = self.submenu_centre()
        if centre is None:
            centre = self.anchor_origin(anchor).y() + panel.height() / 2

        x = right + gap - POPUP_MARGIN
        y = round(centre - panel.height() / 2)
        bounds = self.panel_bounds()
        if not bounds.isNull():
            if x + panel.width() > bounds.right() + 1 - 4:
                x = max(bounds.left() + 4, left - gap - panel.width() + POPUP_MARGIN)
            y = max(bounds.top() + 4, min(y, bounds.bottom() + 1 - panel.height() - 4))
        return QPoint(x, y)

    @staticmethod
    def compute_add_menu_origin(host, menu):
        anchor = host.composer.mapToGlobal(QPoint(0, 0))
        x, y = anchor.x() - POPUP_MARGIN, anchor.y() - menu.height() + POPUP_MARGIN - 8
        screen = host.screen()
        if screen is not None:
            bounds = screen.availableGeometry()
            x = max(bounds.left() + 4, min(x, bounds.right() + 1 - menu.width() - 4))
            y = max(bounds.top() + 4, min(y, bounds.bottom() + 1 - menu.height() - 4))
        return QPoint(x, y)

    def add_menu_origin(self, menu):
        return self.compute_add_menu_origin(self.host, menu)

    def add_menu_actions(self):
        host = self.host
        busy = bool(host.busy)
        goal = " ".join((host.goal_text or "").split())
        goal_detail = (goal if len(goal) <= 11 else goal[:11] + "…") if goal else ""
        skills = self.skill_count()
        connectors = host._connector_count()
        return [
            {"icon": "file", "title": "文件", "detail": "",
             "callback": host._choose_files, "enabled": not host._input_locked},
            None,
            {"icon": "goal", "title": "目标", "detail": goal_detail,
             "callback": host._edit_goal, "enabled": not busy},
            {"icon": "plan", "title": "计划",
             "detail": "点击退出" if host.plan_mode else "",
             "callback": host._toggle_plan_mode, "enabled": not busy,
             "state": "on" if host.plan_mode else None},
            {"icon": "feedback", "title": "反馈", "detail": "",
             "callback": host._send_feedback, "enabled": not busy},
            None,
            {"icon": "skill", "title": "技能",
             "detail": f"{skills} 个可用" if skills else "暂无技能",
             "submenu": self.show_skill_menu, "enabled": bool(skills) and not busy},
            {"icon": "connector", "title": "连接器",
             "detail": f"{connectors} 个工具服务" if connectors else "点击添加",
             "submenu": self.open_connector_settings},
        ]

    def open_connector_settings(self, anchor=None) -> None:
        self.show_connector_panel(anchor)

    def connector_rows(self):
        from codepulse.desktop.settings.desktop_mcp import mcp_server_rows

        host = self.host
        try:
            return mcp_server_rows(
                host.project,
                user_config=host.user_config_path,
                trust_path=host.mcp_trust_path,
                live=dict(host.mcp_summary or ()),
            )
        except Exception:
            logging.getLogger(__name__).warning("无法读取 MCP 连接器配置", exc_info=True)
            return []

    def show_connector_panel(self, anchor=None) -> None:
        from codepulse.desktop.chat.desktop_connectors import connector_entries

        host = self.host
        entries = connector_entries(
            self.connector_rows(),
            on_toggle=self.toggle_connector,
            on_edit=self.edit_connector,
        )

        def build():
            return ConnectorPanel(
                host, entries, None, heading="连接器",
                add=self.add_connector, on_close=self.add_panel_closed,
                on_resize=self.place_add_panel,
            )

        self.open_add_panel(build, anchor or host.add_button)

    def toggle_connector(self, row) -> None:
        from codepulse.desktop.settings.desktop_mcp import clear_mcp_summary, mcp_config_layer

        host = self.host
        wanted = not row.enabled
        layer = mcp_config_layer(row.entry.get("origin", "project"))
        changed = set_mcp_server_enabled(
            host.project, row.name, wanted,
            user_config=host.user_config_path, layer=layer,
        )
        if not changed:
            host._set_status(
                f"{'启用' if wanted else '停用'} {row.name} 失败：配置文件可能已被外部改动",
                timeout_ms=8000,
            )
            return
        clear_mcp_summary(host, row.name)
        panel = self.add_panel
        if panel is not None and hasattr(panel, "set_enabled"):
            panel.set_enabled(
                row.name, wanted,
                status="已启用 · 下一条消息生效" if wanted else "已停用 · 不参与连接",
            )
        host._set_status(f"已{'启用' if wanted else '停用'} {row.name}，下一条消息生效", timeout_ms=6000)

    def add_connector(self) -> None:
        from codepulse.config import mcp_server_names
        from codepulse.desktop.chat.desktop_connectors import ConnectorEditorDialog
        from codepulse.desktop.settings.desktop_mcp import clear_mcp_summary

        host = self.host
        user_cfg = host.user_config_path
        storage = user_config_path(user_cfg)

        def submit(name, definition):
            if name in mcp_server_names(host.project, user_config=user_cfg):
                return f"{name} 已在配置中；请先在面板里编辑它，或先移除再添加。"
            try:
                upsert_mcp_server(host.project, name, definition, user_config=user_cfg, layer="user")
            except (ValueError, OSError) as exc:
                return f"保存失败：{exc}"
            self.remember_connector_trust(name, layer="user")
            clear_mcp_summary(host, name)
            host._set_status(f"已添加全局连接器 {name}，所有项目空间下一条消息生效", timeout_ms=6000)
            return None

        self.dismiss_connector_panel()
        ConnectorEditorDialog.open(host, name="", config=None, origin="user", storage=storage, on_submit=submit)

    def edit_connector(self, row) -> None:
        from codepulse.desktop.chat.desktop_connectors import ConnectorEditorDialog
        from codepulse.desktop.settings.desktop_mcp import clear_mcp_summary, mcp_config_layer

        host = self.host
        entry = row.entry
        layer = mcp_config_layer(entry.get("origin", "project"))

        def submit(name, definition):
            try:
                upsert_mcp_server(
                    host.project, name, definition,
                    user_config=host.user_config_path, layer=layer,
                )
            except (ValueError, OSError) as exc:
                return f"保存失败：{exc}"
            self.remember_connector_trust(name, layer=layer)
            clear_mcp_summary(host, name)
            host._set_status(f"已保存连接器 {name}，下一条消息生效", timeout_ms=6000)
            return None

        def remove(name):
            if not remove_mcp_server(
                host.project, name,
                user_config=host.user_config_path, layer=layer,
            ):
                return "移除失败：配置文件可能已被外部改动"
            clear_mcp_summary(host, name)
            host._set_status(f"已移除连接器 {name}，下一条消息生效", timeout_ms=6000)
            return None

        self.dismiss_connector_panel()
        ConnectorEditorDialog.open(
            host, name=entry["name"], config=entry["config"],
            origin=entry.get("origin", "project"),
            storage=entry.get("storage"),
            on_submit=submit, on_remove=remove,
        )

    def remember_connector_trust(self, name, *, layer="project") -> None:
        if layer != "project":
            return
        host = self.host
        config = next((
            item for item in load_mcp_servers(
                host.project, user_config=host.user_config_path, include_disabled=True,
            ) if item.name == name
        ), None)
        if config is None:
            return
        remember_mcp_trust(
            host.mcp_trust_path, str(Path(host.project).resolve()),
            name, server_fingerprint(config),
        )

    def dismiss_connector_panel(self) -> None:
        self.dismiss_add_menu()

    def connector_count(self) -> int:
        host = self.host
        try:
            from codepulse.config import mcp_server_names
            return len(mcp_server_names(host.project, user_config=host.user_config_path))
        except Exception:
            return 0

    def skill_catalog(self):
        catalog = self.host.skills_catalog
        return list(catalog.list()) if catalog is not None else []

    def skill_count(self) -> int:
        try:
            return len(self.host._skill_catalog())
        except Exception:
            return 0

    def show_skill_menu(self, anchor=None) -> None:
        host = self.host
        skills = host._skill_catalog()
        if not skills:
            return
        active = set(host.active_skills.names()) if host.active_skills else set()
        entries = [{
            "name": skill.meta.name,
            "detail": skill.meta.description or "已安装技能",
            "active": skill.meta.name in active,
            "callback": lambda on, target=skill: self.set_skill_state(target, on),
        } for skill in skills]
        self.open_skill_panel(entries, f"技能 · {len(entries)} 个", anchor)

    def open_skill_panel(self, entries, heading, anchor=None) -> None:
        host = self.host

        def build():
            return SkillPanel(
                host, entries, None, heading=heading,
                install=self.install_skill_from_folder,
                manage=self.open_skills_dir,
                on_close=self.add_panel_closed,
                on_resize=self.place_add_panel,
            )

        self.open_add_panel(build, anchor or host.add_button)

    def install_skill_from_folder(self) -> None:
        host = self.host
        source = QFileDialog.getExistingDirectory(host, "选择技能目录（含 SKILL.md）")
        if not source:
            return
        origin = Path(source)
        if not (origin / "SKILL.md").is_file():
            host._set_status("所选目录里没有 SKILL.md，不是技能目录", timeout_ms=8000)
            return
        target = Path(host.project) / ".codepulse" / "skills" / origin.name
        if target.exists():
            host._set_status(f"技能目录 {origin.name} 已存在，未覆盖", timeout_ms=8000)
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(origin, target)
            host.skills_catalog.reload(host.project)
            host.pending_skills = list(getattr(host.skills_catalog, "pending", []) or [])
        except (OSError, ValueError) as exc:
            host._set_status(f"安装技能失败：{exc}", timeout_ms=8000)
            return
        host._reload_skill_commands()
        host._set_status(f"已安装技能 {origin.name}", timeout_ms=6000)

    def open_skills_dir(self) -> None:
        host = self.host
        directory = Path(host.project) / ".codepulse" / "skills"
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            host._set_status(f"打不开技能目录：{exc}", timeout_ms=8000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def activate_skill(self, skill, *, quiet: bool = False) -> bool:
        from codepulse.skills import trust as skill_trust
        from codepulse.skills.parser import fresh_body
        from codepulse.tool.skill_tool import SkillTool

        host = self.host
        registry = host.skills_registry
        active = host.active_skills
        if registry is None or active is None:
            host._set_status("技能系统尚未就绪", timeout_ms=8000)
            return False
        try:
            body = fresh_body(skill)
            catalog = host.skills_catalog
            skill_trust.verify_project_body(
                skill,
                body,
                trust_path=getattr(catalog, "trust_path", host.skill_trust_path),
                work_dir=getattr(catalog, "work_dir", host.project),
            )
            provenance = {"source": str(skill.source),
                          "path": str(Path(skill.source_dir) / "SKILL.md")}
            active.validate(skill.meta.name, body, **provenance)
            for spec in skill.tool_specs:
                registry.register_skill_tool(SkillTool(spec))
            active.activate(skill.meta.name, body, **provenance)
        except (ValueError, OSError) as exc:
            host._set_status(f"技能 {skill.meta.name} 未能加载：{exc}", timeout_ms=8000)
            return False
        self.track_skill_tools([spec.name for spec in skill.tool_specs])
        if not quiet:
            host._set_status(f"已加载技能 {skill.meta.name}", timeout_ms=6000)
        return True

    def track_skill_tools(self, names) -> None:
        host = self.host
        registry = host.skills_registry
        tracked = host.skill_tools
        if registry is None or tracked is None:
            return
        for name in names:
            tool = registry.get(name)
            if tool is not None and all(existing.name != name for existing in tracked):
                tracked.append(tool)

    def set_skill_state(self, skill, on: bool) -> bool:
        host = self.host
        active = host.active_skills
        if active is None:
            return False
        names = [spec.name for spec in skill.tool_specs]
        if not on:
            active.deactivate(skill.meta.name)
            registry = host.skills_registry
            if registry is not None:
                for name in names:
                    registry.unregister_skill_tool(name)
            tracked = host.skill_tools
            if tracked is not None:
                tracked[:] = [tool for tool in tracked if tool.name not in set(names)]
            return skill.meta.name in active.names()
        self.activate_skill(skill, quiet=True)
        return skill.meta.name in active.names()
