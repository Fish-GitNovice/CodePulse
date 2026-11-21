"""Transparent-theme plugin configuration, using the shared settings transaction."""
from dataclasses import replace

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QVBoxLayout

from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch, SettingRow
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, ui_font


def build_transparent_page(b):
    from codepulse.desktop.settings.desktop_settings_style import finish_surface
    from codepulse.desktop.desktop_glass import button
    w = b.app_window
    current = w.preferences
    root = QDialog(w.main_panel, Qt.WindowType.Widget)
    root.setWindowFlags(Qt.WindowType.Widget)
    root.setObjectName('settingsPage')
    root._plugin_id = "transparent-theme"
    root.setWindowTitle("CodePulse · 透明主题")
    outer = QVBoxLayout(root)
    outer.setContentsMargins(24, 20, 24, 20)
    header = QHBoxLayout()
    back = button("返回插件", root.reject, "pluginBack")
    header.addWidget(back)
    title = QLabel("透明主题")
    title.setProperty('settingsPageHeading', True)
    title.setFont(ui_font(21, 600))
    header.addWidget(title)
    header.addStretch()
    outer.addLayout(header)
    from codepulse.desktop.automation.desktop_automation_ui import scroll_page
    scroll, body = scroll_page()
    general = QVBoxLayout(body)
    general.setContentsMargins(24, 20, 24, 20)
    general.setSpacing(20)
    outer.addWidget(scroll, 1)
    error = QLabel()
    error.setWordWrap(True)
    error.hide()
    outer.addWidget(error)

    def note(text, size=12):
        label = QLabel(text)
        label.setWordWrap(True)
        label.setFont(ui_font(size, 400))
        return label

    def section(parent, title):
        card = QFrame(objectName="preferenceSection")
        card.setProperty('settingsSectionCard', True)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 18, 18, 18)
        heading = QLabel(title)
        heading.setFont(ui_font(14, 500))
        layout.addWidget(heading)
        parent.addWidget(card)
        return layout

    def option(parent, title, control, description=""):
        row = SettingRow(title, control, description)
        parent.addWidget(row)
        return row

    def commit(*_):
        callback = getattr(root, "commit_preferences", None)
        if not callable(callback):
            return False
        if callback():
            root.wallpaper_section["refresh"]()
            error.hide()
            return True
        error.setText(w.status.text() or "保存失败，请重试。")
        error.show()
        return False

    startup = section(general, "透明主题")
    startup_controls = {}
    for field, name, title, description in (
        ("wallpaper_effects_enabled", "settingsWallpaperEffects", "启用透明主题",
         "立即切换动态壁纸与蓝色玻璃配色；消息、表格、菜单与卡片同步变化，关闭后恢复普通浅色／深色主题。"),
        ("startup_animation", "settingsStartupAnimation", "启动动画",
         "仅控制下次启动时是否播放线稿与网格揭幕（不影响上方主题开关的即时切换）；按 Esc 可跳过。"),
    ):
        control = SettingsSwitch()
        control.setObjectName(name)
        control.setChecked(getattr(current, field))
        option(startup, title, control, description)
        startup_controls[field] = control
    # The direct reveal is the default; full video playback remains an explicit option.
    boot_style = AnimatedComboBox()
    boot_style.setObjectName("settingsStartupStyle")
    for title, value in (("壁纸直接揭幕", "direct"), ("全屏影片", "video")):
        boot_style.addItem(title, value)
    boot_style.setCurrentIndex(max(0, boot_style.findData(current.startup_animation_style)))
    boot_style.setMinimumWidth(180)
    option(startup, "启动动画样式", boot_style,
           "直接揭幕：人物发光线稿 → 网格扫描 → 彩色壁纸与聊天界面叠化，无介绍和授权步骤。"
           "全屏影片：播放完整短片。下次启动生效。")
    def sync_effect_controls(*_):
        active = startup_controls["wallpaper_effects_enabled"].isChecked()
        startup_controls["startup_animation"].setEnabled(active)
        boot_style.setEnabled(active and startup_controls["startup_animation"].isChecked())

    startup_controls["wallpaper_effects_enabled"].toggled.connect(sync_effect_controls)
    startup_controls["startup_animation"].toggled.connect(sync_effect_controls)
    sync_effect_controls()

    # 本地壁纸和主题恢复共用「即改即存」入口。
    from codepulse.desktop.settings.desktop_wallpaper_picker import build_wallpaper_section
    def set_transparent_theme(enabled):
        control = startup_controls["wallpaper_effects_enabled"]
        # Submit the wallpaper removal and effect switch together, rather than
        # letting the switch's immediate-save signal commit an intermediate draft.
        with QSignalBlocker(control):
            control.setChecked(enabled)
        sync_effect_controls()
        saved = commit() if enabled else root.wallpaper_section["apply"]("")
        if saved is not True:
            with QSignalBlocker(control):
                control.setChecked(w.preferences.wallpaper_effects_enabled)
            sync_effect_controls()
            root.wallpaper_section["refresh"]()

    wallpaper = section(general, "壁纸")
    wallpaper.addWidget(note("可选择本地图片，也可切回默认主题或恢复透明主题。", 12))
    root.wallpaper_section = build_wallpaper_section(
        wallpaper, option=option, window=w, builder=b, commit=commit,
        disable_wallpaper=lambda: set_transparent_theme(False),
        restore_transparent=lambda: set_transparent_theme(True))

    for control in startup_controls.values():
        control.toggled.connect(commit)
    boot_style.currentIndexChanged.connect(commit)
    b._collect = lambda: replace(b._baseline,
        startup_animation_style=boot_style.currentData(),
        **{name: control.isChecked() for name, control in startup_controls.items()})
    root.show_save_error = lambda message: (error.setText(message), error.show())
    finish_surface(root)
    return root
