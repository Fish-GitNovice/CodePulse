"""设置页的本地壁纸选择、裁切与主题恢复入口；改动走统一的即改即存流程。"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QLabel, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_ui import ui_font

def _text_label(text: str, *, muted: bool = False, size: int = 13) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setFont(ui_font(size, 400))
    theme.style_widget(
        label,
        f"background:transparent; border:none; font-size:{size}px; font-weight:400;"
        f" color:{'@muted' if muted else '@ink'};",
    )
    return label


def build_wallpaper_section(parent, *, option, window, builder, commit,
                            disable_wallpaper=None, restore_transparent=None):
    """把壁纸与主题恢复设置挂进 `parent`（一个分节的布局）。

    `option` / `commit` 是 `build_settings` 里的闭包：前者建行，后者触发
    一次"即改即存"。窗口侧的读取一律走 `window`，草稿写 `builder`。
    """
    from codepulse.desktop.desktop_glass import button

    state = {"selection": builder._background_selection}

    strip = QWidget()
    strip.setObjectName("wallpaperActions")
    strip_row = QHBoxLayout(strip)
    strip_row.setContentsMargins(0, 0, 0, 0)
    strip_row.setSpacing(ui_px(6))
    name_label = _text_label(_current_name(window, state["selection"]), muted=True, size=12)
    name_label.setObjectName("wallpaperCurrentName")
    name_label.setVisible(False)
    strip_row.addWidget(name_label)

    def refresh():
        has_image = bool(state["selection"])
        current_name = _current_name(window, state["selection"])
        name_label.setText(current_name)
        desc = wallpaper_row.findChild(QLabel, "settingDescription")
        if desc is not None:
            desc.setText(f"当前：{current_name}" if has_image else "窗口底层壁纸，随玻璃透明度透出")
        adjust.setEnabled(has_image)
        clear.setEnabled(has_image)
        adjust.setVisible(has_image)
        clear.setVisible(has_image)
        if restore is not None:
            restore.setEnabled(has_image or window.preferences.wallpaper_effects_enabled)
        if transparent is not None:
            transparent.setEnabled(not window.preferences.wallpaper_effects_enabled)

    def apply(selection: str, *, fit=None) -> bool:
        """改草稿 → 提交 → 失败就回滚草稿，别让界面显示一个没生效的壁纸。"""
        previous = state["selection"]
        previous_fit = builder._background_fit
        previous_position = builder._background_position
        previous_zoom = builder._background_zoom
        previous_focus_x = builder._background_focus_x
        previous_focus_y = builder._background_focus_y
        state["selection"] = selection
        builder._background_selection = selection
        if fit is not None:
            builder._background_fit = fit
            builder._background_position = "center"
            builder._background_zoom = 1.0
            builder._background_focus_x = 0.5
            builder._background_focus_y = 0.5
        if commit() is True:
            refresh()
            return True
        state["selection"] = previous
        builder._background_selection = previous
        builder._background_fit = previous_fit
        builder._background_position = previous_position
        builder._background_zoom = previous_zoom
        builder._background_focus_x = previous_focus_x
        builder._background_focus_y = previous_focus_y
        refresh()
        return False

    def choose():
        selected, _filter = QFileDialog.getOpenFileName(
            window, "选择壁纸", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        if selected:
            apply(selected)

    def adjust():
        from codepulse.desktop.shell.desktop_panels import WallpaperEditor
        picture = window._background_pixmap
        if picture.isNull():
            return
        editor = WallpaperEditor(window, window, picture, builder._background_zoom,
                                 builder._background_focus_x, builder._background_focus_y)
        if editor.exec() != QDialog.DialogCode.Accepted:
            return
        zoom, focus_x, focus_y = editor.result_transform()
        builder._background_fit = "custom"
        builder._background_position = "center"
        builder._background_zoom = zoom
        builder._background_focus_x = focus_x
        builder._background_focus_y = focus_y
        if commit() is False:
            builder._background_fit = window.background_fit
            builder._background_position = window.background_position
            builder._background_zoom = window.background_zoom
            builder._background_focus_x = window.background_focus_x
            builder._background_focus_y = window.background_focus_y

    def clear():
        apply("")

    strip_row.addWidget(button("选择图片", choose, "settingsWallpaperPick", width=ui_px(78)))
    adjust = button("调整", adjust, "settingsWallpaperAdjust", width=ui_px(54))
    clear = button("移除", clear, "settingsWallpaperClear", width=ui_px(54))
    for control in (adjust, clear):
        _ctrl_sp = control.sizePolicy()
        _ctrl_sp.setRetainSizeWhenHidden(True)
        control.setSizePolicy(_ctrl_sp)
        strip_row.addWidget(control)
    wallpaper_row = option(parent, "当前壁纸", strip, "窗口底层壁纸，随玻璃透明度透出")

    restore = None
    if disable_wallpaper is not None:
        restore = button("关闭壁纸与特效", disable_wallpaper,
                         "settingsWallpaperDisable", width=ui_px(152))
        option(parent, "恢复默认主题", restore,
               "关闭动态壁纸、透明特效与启动揭幕，同时移除静态壁纸；保留当前的浅色／深色选择。")

    transparent = None
    if restore_transparent is not None:
        transparent = button("恢复透明主题", restore_transparent,
                             "settingsWallpaperRestoreTransparent", width=ui_px(152))
        option(parent, "透明主题", transparent,
               "恢复动态壁纸与蓝色透明界面，立即生效。")

    refresh()
    return {"refresh": refresh, "apply": apply, "choose": choose}


def _current_name(window, selection: str) -> str:
    """优先用提交后的文件名——选图时窗口会把原文件名记下来。"""
    if not selection:
        return "未设置"
    if str(selection) == str(getattr(window, "background_image_path", "")):
        name = getattr(window, "background_image_name", "")
        if name:
            return str(name)
    return Path(selection).name
