"""Settings navigation and wallpaper editing."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QSlider, QVBoxLayout

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings.desktop_settings_window import FloatingSettingsWindow
from codepulse.desktop.theme.desktop_wallpaper import WallpaperCanvas
from codepulse.preferences import APPEARANCE_FIELDS, PREFERENCE_FIELDS, Preferences

from codepulse.desktop.shell.panel_controls import row_label, _ui


# ── 设置对话框 ────────────────────────────────────────────────

class WallpaperEditor:
    """A themed crop editor; changes stay local until the user applies them."""

    def __init__(self, parent, window, picture, zoom=1., focus_x=.5, focus_y=.5):
        ui = _ui()
        self.dialog = ui.GlassDialog(parent, acrylic=False)
        self.dialog.setWindowTitle("CodePulse · 调整壁纸")
        layout = QVBoxLayout(self.dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(row_label("调整壁纸", size=20))
        header.addStretch()
        header.addWidget(ui.button("×", self.dialog.reject, width=32))
        layout.addLayout(header)
        layout.addWidget(row_label("拖动图片调整位置，滚轮或滑块缩放", muted=True, size=13))
        self.canvas = WallpaperCanvas(picture, window.size(), zoom, focus_x, focus_y)
        self.canvas.setObjectName("wallpaperCanvas")
        layout.addWidget(self.canvas, 1)
        controls = QHBoxLayout()
        controls.addWidget(row_label("缩放", size=13))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("wallpaperZoom")
        self.slider.setRange(100, 400)
        self.slider.setValue(round(self.canvas.zoom*100))
        theme.style_widget(
            self.slider,
            "QSlider::groove:horizontal { height:3px; background:@border; border-radius:1px; }"
            "QSlider::sub-page:horizontal { background:@accent; border-radius:1px; }"
            "QSlider::handle:horizontal { width:12px; margin:-5px 0; background:@sheet;"
            " border:1px solid @accent; border-radius:6px; }"
        )
        controls.addWidget(self.slider, 1)
        self.zoom_label = row_label(f"{self.slider.value()}%", muted=True, size=13)
        self.zoom_label.setFixedWidth(48)
        controls.addWidget(self.zoom_label)
        layout.addLayout(controls)
        layout.addWidget(row_label("100% 为铺满窗口的最小尺寸，拖动不会露出空白", muted=True, size=12))
        actions = QHBoxLayout()
        actions.addWidget(ui.button("一键铺满", lambda: self.canvas.set_transform(1., .5, .5)))
        actions.addWidget(ui.button("居中", lambda: self.canvas.set_transform(self.canvas.zoom, .5, .5)))
        actions.addStretch()
        actions.addWidget(ui.button("取消", self.dialog.reject, "settingsGhost"))
        actions.addWidget(ui.button("应用", self.dialog.accept, "settingsPrimary"))
        layout.addLayout(actions)
        self.slider.valueChanged.connect(lambda value: self.canvas.set_zoom(value/100))
        self.canvas.changed.connect(self._changed)
        # The wallpaper editor follows the same palette as the settings page.
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        finish_surface(self.dialog, sheet=True)
        self.dialog.set_responsive_size(860, 640, scale_ui_px=False, min_floor_w=340, min_floor_h=280)

    def _changed(self, zoom, focus_x, focus_y):
        self.slider.blockSignals(True)
        self.slider.setValue(round(zoom*100))
        self.slider.blockSignals(False)
        self.zoom_label.setText(f"{zoom*100:.0f}%")

    def exec(self):
        return self.dialog.exec()

    def result_transform(self):
        return self.canvas.zoom, self.canvas.focus_x, self.canvas.focus_y


class SettingsPage(FloatingSettingsWindow):
    """Floating shell retaining the existing accept/reject settings contract."""

    def accept(self):
        self.done(QDialog.DialogCode.Accepted)

    def done(self, result):
        flush = getattr(self, "flush_pending_edits", None)
        if flush is not None and flush() is False:
            return
        if result == QDialog.DialogCode.Accepted:
            commit = getattr(self, "commit_preferences", None)
            if commit is not None and not commit():
                return
        super().done(result)

class SettingsDialog:
    """Build the category navigation and the existing settings controls."""

    def __init__(self, window):
        self.app_window = window
        self._collect = None
        self._models_page = None
        self._background_selection = window.background_image_path
        self._background_fit = window.background_fit
        self._background_position = window.background_position
        self._background_zoom = window.background_zoom
        self._background_focus_x = window.background_focus_x
        self._background_focus_y = window.background_focus_y
        self._appearance = replace(window.preferences)
        self._baseline = replace(window.preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        self._appearance_controls = {}
        self._synced_appearance = None
        self._preview_flush = None
        self._theme_choices = []
        self._theme_preview_update = lambda: None
        self._background_preview_update = lambda: None

    def _stop_preview(self):
        """设置页收尾：摘掉回调，免得页面已经关掉还被引用着。"""
        self._preview_flush = None

    def reset_for_reopen(self):
        """Refresh baselines when a cached settings window is shown again.

        设置项即改即存，基线只在每次打开时对齐一次；缓存复用旧窗口时若不
        重置，上一轮已保存的值会被当成"草稿改动"，主题/壁纸预览也会带着
        上一次的初始背景比较。
        """
        window = self.app_window
        self._background_selection = window.background_image_path
        self._background_fit = window.background_fit
        self._background_position = window.background_position
        self._background_zoom = window.background_zoom
        self._background_focus_x = window.background_focus_x
        self._background_focus_y = window.background_focus_y
        self._appearance = replace(window.preferences)
        self._baseline = replace(window.preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        self._synced_appearance = None
        self._preview_flush = None
        self._models_page = None

    def build(self):
        from codepulse.desktop.settings.desktop_settings_web import (
            build_web_settings,
            web_settings_available,
        )
        if web_settings_available():
            return build_web_settings(self)
        from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout
        dialog = QDialog(self.window)
        dialog.setWindowTitle("偏好设置")
        dialog.resize(460, 180)
        layout = QVBoxLayout(dialog)
        cfg_path = self.window._model_config_path()
        msg = QLabel(
            "桌面端设置面板需要 PySide6-WebEngine 组件。\n"
            f"请安装 PySide6-WebEngine，或直接编辑配置文件：\n{cfg_path}"
        )
        msg.setWordWrap(True)
        layout.addWidget(msg)
        close_btn = QPushButton("关闭", dialog)
        close_btn.clicked.connect(dialog.reject)
        layout.addWidget(close_btn)
        return dialog

    def appearance_changed_fields(self):
        return {name for name in APPEARANCE_FIELDS
                if getattr(self._appearance, name) != getattr(self._baseline, name)}

    def sync_saved_appearance(self, preferences):
        """Follow newer commits in controls that the user has not edited."""
        dirty = self.appearance_changed_fields()
        for name in APPEARANCE_FIELDS:
            value = getattr(preferences, name)
            # The save baseline is always the latest commit. An edited draft
            # remains visible, but choosing a previous value afterwards is a
            # new edit when another window has committed a different value.
            setattr(self._baseline, name, value)
            if name in dirty:
                continue
            setattr(self._appearance, name, value)
            control = self._appearance_controls.get(name)
            if control is not None:
                with QSignalBlocker(control):
                    if name == "theme":
                        control.setCurrentIndex(control.findData(value))
                    elif name == "chat_font_family":
                        control.setCurrentText(value)
                    else:
                        control.setValue(value)
            if name == "theme":
                for choice in self._theme_choices:
                    choice.setChecked(choice.value == value)
        sync_note = getattr(self, "_sync_theme_note", None)
        if callable(sync_note):
            sync_note()
        web_bridge = getattr(self, "_web_bridge", None)
        if web_bridge is not None:
            web_bridge.push_external_appearance(preferences)
        self._synced_appearance = replace(preferences)

    def result_changed_fields(self):
        result = self.result()
        return {name for name in PREFERENCE_FIELDS
                if getattr(result, name) != getattr(self._baseline, name)} if result else set()

    def background_changed(self):
        return self._background_selection != self._initial_background

    def background_layout_changed(self):
        return self.result_background_layout() != self._initial_background_layout

    def result(self) -> Preferences | None:
        """The edited preferences; called only after the dialog was accepted."""
        return self._collect() if self._collect is not None else None

    def result_providers(self):
        """「模型」页里的草稿 provider 列表；没有这一页时返回 None。"""
        page = self._models_page
        return page.providers() if page is not None else None

    def providers_changed(self) -> bool:
        """模型配置有没有被改动过——决定保存后要不要重载配置、重建模型下拉。"""
        page = self._models_page
        return bool(page is not None and page.providers_changed())

    def result_background(self) -> str:
        return self._background_selection

    def result_background_layout(self) -> tuple[str, str, float, float, float]:
        return (self._background_fit, self._background_position, self._background_zoom,
                self._background_focus_x, self._background_focus_y)

    def mark_committed(self, preferences) -> None:
        """一次成功落盘后推进基线：下一次比较只看新的改动。

        设置项即改即存，没有「确定」这个统一收集点；不推进基线的话，每次
        改动都会被判成"整份草稿都变了"，既多写盘也多触发一次整窗重排。
        """
        self._baseline = replace(preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        page = self._models_page
        saved = getattr(page, "mark_saved", None)
        if callable(saved):
            saved()
