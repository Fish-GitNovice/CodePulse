"""Render the compact form dialogs and the project context menu for visual QA.

Two themes, no model requests: this is the "look at it before shipping" step for
the 2026-11-02 redesign (参考稿：编辑项目 / 重命名聊天 / 项目右键菜单).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from codepulse.desktop.theme import desktop_theme as theme  # noqa: E402
from codepulse.desktop.shell.desktop_project_editor import ProjectEditorDialog  # noqa: E402
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font  # noqa: E402
from codepulse.glass.form import FormDialog, FormField  # noqa: E402

OUT = ROOT / ".codepulse" / "ui-preview"


class Backdrop(QWidget):
    def __init__(self, dark: bool):
        super().__init__()
        self.dark = dark

    def paintEvent(self, event):
        with QPainter(self) as painter:
            fill = QLinearGradient(0, 0, self.width(), self.height())
            if self.dark:
                fill.setColorAt(0, QColor("#1b1b1c"))
                fill.setColorAt(1, QColor("#101011"))
            else:
                fill.setColorAt(0, QColor("#eef1f5"))
                fill.setColorAt(1, QColor("#dfe5ec"))
            painter.fillRect(self.rect(), fill)


def grab(widget, path: Path, backdrop: Backdrop):
    widget.adjustSize()
    widget.show()
    QTest.qWait(60)
    backdrop.resize(widget.width() + 60, widget.height() + 60)
    backdrop.show()
    QTest.qWait(30)
    canvas = QWidget()
    canvas.resize(backdrop.width(), backdrop.height())
    image = canvas.grab().toImage()
    del image
    painter_image = backdrop.grab().toImage()
    QTest.qWait(10)
    dialog_image = widget.grab().toImage()
    with QPainter(painter_image) as painter:
        painter.drawImage(QPoint(30, 30), dialog_image)
    painter_image.save(str(path))
    widget.hide()


def build_project_dialog(app, dark):
    folder = ROOT / "src" / "codepulse"
    dialog = ProjectEditorDialog(None, ROOT, initial_name="lab-agent",
                                 extra_folders=[folder], dpr=app.devicePixelRatio())
    return dialog


def build_ask_dialog(app, *, multiline=False):
    dialog = FormDialog(None, "重命名聊天", hint="保持简短且易于识别", width=420)
    if multiline:
        from codepulse.desktop.chat.desktop_chat import ChatPlainTextEdit
        editor = ChatPlainTextEdit("检查质量")
        editor.setFixedHeight(104)
        theme.style_widget(editor,
            "QPlainTextEdit { background:@sheet; border:1px solid @border_strong; border-radius:10px;"
            " padding:8px 10px; color:@ink; font-size:15px; }")
        dialog.add_body(editor)
    else:
        field = FormField(placeholder="输入新的聊天名称", initial="数据库迁移方案", dpr=app.devicePixelRatio())
        dialog.add_body(field)
    dialog.footer.addStretch(1)
    dialog.add_footer("取消", dialog.reject, "ghost")
    dialog.add_footer("保存", dialog.accept, "primary")
    return dialog


def build_project_menu(app):
    from codepulse.desktop.theme.desktop_menu import RoundedMenu, menu_style
    from codepulse.desktop.shell.desktop_project_menu import PROJECT_MENU_ITEMS, action_icon
    from codepulse.desktop.theme.desktop_popup import white_palette

    menu = RoundedMenu()
    menu.setObjectName("projectContextMenu")
    theme.style_widget(menu, menu_style(PROJECT_MENU_ITEMS))
    white_palette(menu)
    dpr = app.devicePixelRatio()
    # 工作区右键的三项：打开文件夹 / 重命名 / 移除项目（2026-11-02 收窄后）。
    for title, kind in (("打开文件夹", "folder"), ("重命名", "edit"), ("移除项目", "remove")):
        if title == "移除项目":
            menu.addSeparator()
        menu.addAction(
            action_icon(kind, dpr, color=theme.token("danger") if kind == "remove" else None), title)
    return menu


def grab_menu(menu, path, backdrop):
    menu.popup(QPoint(0, 0))
    QTest.qWait(80)
    backdrop.resize(menu.width() + 60, menu.height() + 60)
    backdrop.show()
    QTest.qWait(20)
    image = backdrop.grab().toImage()
    with QPainter(image) as painter:
        painter.drawImage(QPoint(30, 30), menu.grab().toImage())
    image.save(str(path))
    menu.close()


def main():
    app = QApplication([])
    app.setStyle("Fusion")
    load_bundled_fonts()
    app.setFont(text_font(14))
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    OUT.mkdir(parents=True, exist_ok=True)
    for dark in (False, True):
        theme.set_theme(theme.DARK if dark else theme.LIGHT, app=app)
        suffix = "dark" if dark else "light"
        backdrop = Backdrop(dark)
        grab(build_project_dialog(app, dark), OUT / f"project-editor-{suffix}.png", backdrop)
        grab(build_ask_dialog(app), OUT / f"ask-text-{suffix}.png", backdrop)
        grab(build_ask_dialog(app, multiline=True), OUT / f"ask-text-multiline-{suffix}.png", backdrop)
        grab_menu(build_project_menu(app), OUT / f"project-menu-{suffix}.png", backdrop)
        print(OUT / f"project-editor-{suffix}.png", flush=True)


if __name__ == "__main__":
    main()
