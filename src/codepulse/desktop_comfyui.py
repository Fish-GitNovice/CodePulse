"""Address-only setup for image and video generation on ComfyUI."""
from __future__ import annotations

import asyncio
from copy import deepcopy

from PySide6.QtCore import QThread, Signal, Slot
from PySide6.QtWidgets import QApplication, QComboBox, QFormLayout, QFrame, QLabel, QLineEdit, QVBoxLayout, QWidget

from .comfyui_image import discover_settings, probe, validate_settings, validate_workflow
from .config import ConfigError
from .image_generation import ImageGenerationError
from .desktop_provider_editor import FeedbackLabel, action


def _validate(settings, media):
    if media == "video":
        from .comfyui_video import validate_settings as validate
    else:
        validate = validate_settings
    validate(settings, require_ready=True)


class WorkflowDiscovery(QThread):
    settings_ready = Signal(object, str)

    def __init__(self, address, media="image", *, existing=None):
        # The page can close while a bounded request is in flight.
        super().__init__(QApplication.instance())
        self.address = address
        self.media = media
        self.existing = deepcopy(existing)
        QApplication.instance().aboutToQuit.connect(self.finish_before_quit)

    @Slot()
    def finish_before_quit(self):
        self.wait()

    def run(self):
        try:
            if self.existing is not None:
                # Reconnecting must not replace a working graph or its defaults
                # with an unrelated job from the server's shared history.
                asyncio.run(probe(self.address))
                settings = self.existing
            else:
                settings = asyncio.run(discover_settings(self.address, media="video") if self.media == "video" else
                                       discover_settings(self.address))
        except (ConfigError, ImageGenerationError) as exc:
            self.settings_ready.emit(None, str(exc))
        except Exception:
            self.settings_ready.emit(None, "连接失败，请检查服务地址和 ComfyUI 运行状态后重试。")
        else:
            self.settings_ready.emit(settings, "")


class ComfyUISettings(QFrame):
    def __init__(self, defaults, on_save, parent=None, *, media="image"):
        super().__init__(parent)
        self.media = media
        self.media_label = "视频" if media == "video" else "图片"
        self.setObjectName("comfyuiVideoSettings" if media == "video" else "comfyuiImageSettings")
        self.on_save = on_save
        self._settings = {}
        self._discovery = None
        self._revision = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        layout.addWidget(QLabel("视频生成 · ComfyUI" if media == "video" else "图片生成方式"))
        self.backend = QComboBox()
        self.backend.setObjectName("imageGenerationBackend")
        if media == "image":
            self.backend.addItem("模型服务", "openai")
        self.backend.addItem("ComfyUI · 本机或局域网", "comfyui")
        layout.addWidget(self.backend)
        if media == "video":
            self.backend.hide()
        self.details = QWidget()
        details = QVBoxLayout(self.details)
        details.setContentsMargins(0, 0, 0, 0)
        details.setSpacing(10)
        form = QFormLayout()
        self.server = QLineEdit()
        self.server.setObjectName("comfyuiVideoServerAddress" if media == "video" else "comfyuiServerAddress")
        self.server.setPlaceholderText("http://192.168.1.50:8188")
        form.addRow("服务地址", self.server)
        details.addLayout(form)
        self.auto_button = action("连接并保存", self.auto_configure, primary=True)
        details.addWidget(self.auto_button)
        layout.addWidget(self.details)
        # The alternative model-service backend still needs a way to save the
        # selection. ComfyUI has only the address and its connection action.
        self.save_button = action("保存生图方式", self.save, primary=True)
        layout.addWidget(self.save_button)
        self.status = FeedbackLabel()
        layout.addWidget(self.status)
        self.backend.currentIndexChanged.connect(self._backend_changed)
        self.backend.currentIndexChanged.connect(self._edited)
        self.server.textChanged.connect(self._edited)
        self.server.returnPressed.connect(self.auto_configure)
        self.set_configuration(defaults)

    @property
    def workflow(self):
        return self._settings.get("workflow", {})

    def set_configuration(self, defaults):
        self._edited()
        settings = defaults.get("comfyui", {})
        self._settings = deepcopy(settings) if isinstance(settings, dict) else {}
        try:
            validate_workflow(self.workflow)
        except ConfigError:
            self._settings["workflow"] = {}
        address = self._settings.get("base_url", "")
        self.server.setText(address if isinstance(address, str) else "")
        self.backend.setCurrentIndex(max(0, self.backend.findData(defaults.get("backend", "openai"))))
        self._backend_changed()

    def _backend_changed(self, *_):
        comfyui = self.backend.currentData() == "comfyui"
        self.details.setVisible(comfyui)
        self.save_button.setVisible(not comfyui)
        self.status.clear()

    def _edited(self, *_):
        self._revision += 1

    def configuration(self):
        settings = deepcopy(self._settings)
        settings["base_url"] = self.server.text().strip().rstrip("/")
        backend = self.backend.currentData()
        if backend == "comfyui":
            _validate(settings, self.media)
        return {"backend": backend, "comfyui": settings}

    def save(self):
        try:
            configuration = self.configuration()
        except ConfigError as exc:
            self.status.setText(str(exc))
            return False
        if self.on_save(configuration) is False:
            self.status.setText("保存失败，请检查配置文件或重新打开设置后重试。" +
                                (" " + self.status.text() if self.status.text() else ""))
            return False
        self.status.setText("视频生成设置已保存。" if self.media == "video" else "生图方式已保存。")
        return True

    def auto_configure(self):
        if self._discovery is not None or self.backend.currentData() != "comfyui":
            return
        existing = None
        try:
            configuration = self.configuration()["comfyui"]
            if configuration["base_url"] == self._settings.get("base_url", "").rstrip("/"):
                existing = configuration
        except ConfigError:
            pass
        self.auto_button.setEnabled(False)
        self.status.setText("正在连接并自动配置…")
        self._discovery_revision = self._revision
        self._discovery = thread = WorkflowDiscovery(self.server.text().strip(), self.media, existing=existing)
        thread.settings_ready.connect(self._discovery_result)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    @Slot(object, str)
    def _discovery_result(self, settings, message):
        thread = self._discovery
        self._discovery = None
        self.auto_button.setEnabled(True)
        if (thread is None or self._discovery_revision != self._revision
                or thread.address != self.server.text().strip()
                or self.backend.currentData() != "comfyui"):
            self.status.setText("设置已变更，未应用自动配置结果。请重新连接。")
            return
        if settings is None:
            self.status.setText(message)
            return
        previous = self._settings
        self._settings = deepcopy(settings)
        revision = self._revision
        if self.save():
            self.status.setText("已连接并自动保存配置，可以直接让 Agent 生成" + self.media_label + "。")
        elif self._revision == revision:
            # A save conflict may already have reloaded a newer configuration.
            self._settings = previous
        else:
            self.status.setText("设置已变更，未应用自动配置结果。请重新连接。")
