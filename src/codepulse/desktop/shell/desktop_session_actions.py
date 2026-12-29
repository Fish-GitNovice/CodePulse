"""Top-bar menus and active-session actions extracted from ``SilverDesktopApp``."""
from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtCore import QPoint, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QFileDialog

from codepulse.desktop.theme.desktop_popup import PopupToggle, popup_open
from codepulse.glass import GlassSessionPopup
from codepulse.sessions import export_session, rename_session


def dismiss_topbar_menu(window) -> None:
    popup = getattr(window, "_topbar_popup", None)
    if popup_open(popup):
        popup.close()


def show_topbar_menu(window, anchor, actions) -> None:
    """Open a glass action menu anchored cleanly under a top-bar button."""
    menu = GlassSessionPopup(window, actions, width=None, compact=True)
    window._topbar_popup = menu
    menu.trigger = anchor
    window._topbar_anchor = anchor
    PopupToggle.attach(
        anchor,
        lambda: window._topbar_anchor is anchor and popup_open(window._topbar_popup),
        lambda: dismiss_topbar_menu(window),
    )
    corner = anchor.mapToGlobal(QPoint(anchor.width(), anchor.height()))
    screen = QApplication.screenAt(corner) or QApplication.primaryScreen()
    bounds = screen.availableGeometry()
    menu.move(
        max(bounds.left(), min(corner.x() - menu.width(), bounds.right() - menu.width())),
        max(bounds.top(), min(corner.y() + 5, bounds.bottom() - menu.height())),
    )
    menu.show()


def current_session_title(window) -> str:
    return window.chat_title.toolTip() or window.chat_title.text()


def export_current_session(window, fmt: str) -> None:
    if not window.session_id or not window.conversation.history:
        window._set_status("当前还没有可导出的会话", timeout_ms=3000)
        return
    project, session_id, live = str(window.project), window.session_id, window.conversation
    suffix = "json" if fmt == "json" else "md"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", current_session_title(window)).strip(" .")[:48] or "会话"
    suggested = str(Path.home() / "Desktop" / f"{stem}.{suffix}")
    filters = "JSON (*.json);;Markdown (*.md)" if fmt == "json" else "Markdown (*.md);;JSON (*.json)"
    destination, _selected = QFileDialog.getSaveFileName(window, "分享会话", suggested, filters)
    if not destination:
        return
    path = Path(destination)
    if path.suffix.lower() not in {".md", ".json"}:
        suffix = "json" if _selected.startswith("JSON") else suffix
        path = Path(str(path) + f".{suffix}")
        if path.exists() and not window._confirm("覆盖文件", f"文件 {path.name} 已存在，覆盖它吗？", "覆盖"):
            return
    try:
        export_session(
            project, session_id, path, live=live,
            format="json" if path.suffix.lower() == ".json" else "markdown",
        )
    except (OSError, ValueError) as exc:
        window._set_status(f"导出失败：{exc}")
        return
    window._set_status(f"已导出到 {path}", timeout_ms=4000)


def copy_conversation(window) -> None:
    """Copy the current transcript as plain text."""
    blocks = []
    for message in window.conversation.history:
        if not message.content.strip():
            continue
        blocks.append(f"{'你' if message.role == 'user' else 'CodePulse'}：\n{message.content}")
    if not blocks:
        window._set_status("当前会话还没有内容", timeout_ms=3000)
        return
    QApplication.clipboard().setText("\n\n".join(blocks))
    window._set_status("已复制会话全文", timeout_ms=3000)


def reveal_folder(window, path) -> None:
    """Open *path* in the OS file manager."""
    target = Path(path)
    if not target.is_dir():
        window._set_status(f"目录不存在：{target}")
        return
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
    window._set_status(f"已在文件管理器中打开 {target}", timeout_ms=3000)


def rename_current_session(window) -> None:
    if not window.session_id:
        window._set_status("当前还没有会话", timeout_ms=3000)
        return
    proposed = window._ask_session_title(current_session_title(window))
    if proposed is None:
        return
    try:
        title = rename_session(window.project, window.session_id, proposed)
    except (OSError, ValueError) as exc:
        window._set_status(f"重命名失败：{exc}")
        return
    registry = getattr(window, "project_registry", None)
    if registry is not None:
        view = registry.views.get(window.project)
        if view is not None and view.session_id == window.session_id:
            view.title = title
    runs = getattr(window, "session_runs", None)
    if runs is not None:
        run = runs.find(window.project, window.session_id)
        if run is not None:
            run.title = title
    window._set_chat_title(title)
    window._refresh_sessions()
    window._set_status("会话已重命名", timeout_ms=3000)


def delete_current_session(window) -> None:
    if not window.session_id:
        window._set_status("当前还没有会话", timeout_ms=3000)
        return
    title = current_session_title(window)
    runs = getattr(window, "session_runs", None)
    run = runs.find(window.project, window.session_id) if runs is not None else None
    if run is not None and getattr(run, "running", False):
        prompt = f"会话「{title}」正在运行，删除将停止当前任务并移除会话记录。此操作不可撤销。"
    else:
        prompt = f"删除会话「{title}」？此操作不可撤销。"
    if not window._confirm("删除会话", prompt, "删除"):
        return
    window.conversation_view.delete_session_files(window.project, window.session_id)


__all__ = [
    "copy_conversation",
    "current_session_title",
    "delete_current_session",
    "dismiss_topbar_menu",
    "export_current_session",
    "rename_current_session",
    "reveal_folder",
    "show_topbar_menu",
]
