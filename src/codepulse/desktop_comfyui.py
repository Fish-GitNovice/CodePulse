"""Settings for a user-owned ComfyUI server and an imported API workflow."""
from __future__ import annotations

import asyncio
from copy import deepcopy

from PySide6.QtCore import QThread, Signal, Slot
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QSpinBox, QVBoxLayout, QWidget,
)

from .comfyui_image import (OUTPUT_CLASSES, binding_choices, discover_settings, probe, read_workflow,
                            validate_settings, validate_workflow)
from .config import ConfigError
from .image_generation import ImageGenerationError
from .desktop_provider_editor import FeedbackLabel, action


class ConnectionProbe(QThread):
    result = Signal(bool, str)

    def __init__(self, address):
        # A settings page may close while the bounded request is in flight.
        # Keep ownership at app level until the thread finishes.
        super().__init__(QApplication.instance())
        self.address = address
        QApplication.instance().aboutToQuit.connect(self.finish_before_quit)

    @Slot()
    def finish_before_quit(self):
        # The probe has a ten-second total deadline. Never destroy a running
        # QThread when the app closes during the connection check.
        self.wait()

    def run(self):
        try:
            message = asyncio.run(probe(self.address))
        except (ConfigError, ImageGenerationError) as exc:
            self.result.emit(False, str(exc))
        except Exception:
            self.result.emit(False, "连接测试失败，请检查服务地址。")
        else:
            self.result.emit(True, message)


class WorkflowDiscovery(ConnectionProbe):
    settings_ready = Signal(object, str)

    def __init__(self, address, media="image"):
        super().__init__(address)
        self.media = media

    def run(self):
        try:
            settings = asyncio.run(discover_settings(self.address, media="video") if self.media == "video" else
                                   discover_settings(self.address))
        except (ConfigError, ImageGenerationError) as exc:
            self.settings_ready.emit(None, str(exc))
        except Exception:
            self.settings_ready.emit(None, "自动配置失败，可以展开手动设置导入 API 工作流。")
        else:
            self.settings_ready.emit(settings, "")


class ComfyUISettings(QFrame):
    def __init__(self, defaults, on_save, parent=None, *, media="image"):
        super().__init__(parent)
        self.media = media
        self.media_label = "视频" if media == "video" else "图片"
        self.setObjectName("comfyuiVideoSettings" if media == "video" else "comfyuiImageSettings")
        self.on_save = on_save
        self.workflow = {}
        self._probe = None
        self._discovery = None
        self._revision = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        title = QLabel("视频生成 · ComfyUI" if media == "video" else "图片生成方式")
        layout.addWidget(title)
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
        hint = QLabel("沿用生图电脑的 ComfyUI 地址，读取最近成功生成视频的工作流；也可以手动导入视频 API 工作流。图片工作流会单独保留。" if media == "video" else
                      "填写生图电脑的地址，自动读取最近成功出图的工作流并保存配置。请先在那台电脑的 ComfyUI 中成功生成一张图片。")
        hint.setWordWrap(True)
        details.addWidget(hint)
        form = QFormLayout()
        self.server = QLineEdit()
        self.server.setObjectName("comfyuiServerAddress")
        if media == "video":
            self.server.setObjectName("comfyuiVideoServerAddress")
        self.server.setPlaceholderText("http://192.168.1.50:8188")
        form.addRow("服务地址", self.server)
        details.addLayout(form)
        buttons = QHBoxLayout()
        self.auto_button = action("连接并自动配置", self.auto_configure, primary=True)
        self.test_button = action("测试连接", self.test_connection)
        buttons.addWidget(self.auto_button)
        buttons.addWidget(self.test_button)
        details.addLayout(buttons)
        self.workflow_label = QLabel()
        self.workflow_label.setWordWrap(True)
        details.addWidget(self.workflow_label)
        self.advanced_button = action("手动导入或调整工作流", lambda: None)
        self.advanced_button.setCheckable(True)
        details.addWidget(self.advanced_button)
        self.advanced = QWidget()
        advanced = QVBoxLayout(self.advanced)
        advanced.setContentsMargins(0, 0, 0, 0)
        advanced.setSpacing(10)
        self.import_button = action("导入 API 工作流", self._choose_workflow)
        advanced.addWidget(self.import_button)
        inputs = QFormLayout()
        self.bindings = {}
        for key, title in (("prompt", "提示词输入"), ("width", "宽度输入"),
                           ("height", "高度输入"), ("seed", "随机种子")):
            combo = QComboBox()
            combo.setObjectName("comfyuiBinding_" + key)
            combo.setMinimumContentsLength(12)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            self.bindings[key] = combo
            inputs.addRow(title, combo)
        self.output = QComboBox()
        self.output.setObjectName("comfyuiOutputNode")
        inputs.addRow(self.media_label + "输出", self.output)
        self.timeout = QSpinBox()
        self.timeout.setObjectName("comfyuiTimeout")
        self.timeout.setRange(10, 3600 if media == "video" else 600)
        self.timeout.setSuffix(" 秒")
        inputs.addRow("最长等待", self.timeout)
        advanced.addLayout(inputs)
        note = QLabel("多个文字节点时请选择正向提示词输入。宽高不映射时沿用工作流尺寸；映射随机种子后每次生成会重新随机。工作流会随配置保存。" +
                      (" 指定秒数时会按工作流帧率调整生成帧数并裁剪至所需时长；未指定时保留原帧数。图生视频继续使用工作流中的远程参考图。支持 SaveVideo、SaveWEBM 和 VHS_VideoCombine 的 MP4/WebM/MKV 输出。" if media == "video" else ""))
        note.setWordWrap(True)
        advanced.addWidget(note)
        details.addWidget(self.advanced)
        layout.addWidget(self.details)
        self.save_button = action("保存视频工作流" if media == "video" else "保存生图方式", self.save, primary=True)
        layout.addWidget(self.save_button)
        self.status = FeedbackLabel()
        layout.addWidget(self.status)
        self.backend.currentIndexChanged.connect(self._backend_changed)
        self.advanced_button.toggled.connect(self._advanced_changed)
        self.server.textChanged.connect(self._edited)
        self.backend.currentIndexChanged.connect(self._edited)
        self.timeout.valueChanged.connect(self._edited)
        self.output.currentIndexChanged.connect(self._edited)
        for combo in self.bindings.values():
            combo.currentIndexChanged.connect(self._edited)
        self.advanced.hide()
        self.set_configuration(defaults)

    def set_configuration(self, defaults):
        self._edited()
        settings = defaults.get("comfyui", {})
        if not isinstance(settings, dict):
            settings = {}
        workflow = settings.get("workflow", {})
        try:
            validate_workflow(workflow)
        except ConfigError:
            workflow = {}
        self.workflow = deepcopy(workflow)
        address = settings.get("base_url", "")
        self.server.setText(address if isinstance(address, str) else "")
        default_timeout = 3600 if self.media == "video" else 600
        timeout = settings.get("timeout", default_timeout)
        self.timeout.setValue(timeout if type(timeout) is int else default_timeout)
        self.backend.setCurrentIndex(max(0, self.backend.findData(defaults.get("backend", "openai"))))
        self._fill_bindings(settings.get("bindings", {}), settings.get("output_node", ""))
        self._backend_changed()

    def _backend_changed(self, *_):
        self.details.setVisible(self.backend.currentData() == "comfyui")
        self._advanced_changed(self.advanced_button.isChecked())
        self.status.clear()

    def _edited(self, *_):
        self._revision += 1

    def _advanced_changed(self, checked):
        self.advanced.setVisible(checked)
        self.save_button.setVisible(self.backend.currentData() != "comfyui" or checked)

    def _fill_bindings(self, selected=None, output=""):
        selected = selected if isinstance(selected, dict) else {}
        for key, combo in self.bindings.items():
            combo.clear()
            combo.addItem("请选择提示词输入" if key == "prompt" else "保留工作流设置", "")
            for binding, title in binding_choices(self.workflow, key):
                combo.addItem(title, binding)
            index = combo.findData(selected.get(key, ""))
            if key not in selected and combo.count() == 2:
                index = 1
            combo.setCurrentIndex(max(0, index))
        self.output.clear()
        self.output.addItem("请选择" + self.media_label + "输出", "")
        classes = OUTPUT_CLASSES
        if self.media == "video":
            from .comfyui_video import OUTPUT_CLASSES as classes
        for node_id, node in self.workflow.items():
            if node.get("class_type") in classes:
                self.output.addItem(f'{node["class_type"]} · {node_id}', node_id)
        found = self.output.findData(output)
        self.output.setCurrentIndex(1 if not output and self.output.count() == 2 else max(0, found))
        self.workflow_label.setText(f"已导入 {len(self.workflow)} 个节点" if self.workflow else
                                    "尚未配置工作流。点击“连接并自动配置”，或展开手动设置导入 API 工作流。")

    def _choose_workflow(self):
        filename, _ = QFileDialog.getOpenFileName(self, "选择 ComfyUI API 工作流", "", "JSON 文件 (*.json)")
        if filename:
            self.import_workflow(filename)

    def import_workflow(self, filename):
        try:
            workflow = read_workflow(filename)
        except ConfigError as exc:
            self.status.setText(str(exc))
            return False
        self.workflow = workflow
        self._edited()
        self._fill_bindings()
        self.status.setText("工作流已导入，请确认输入和输出后保存。")
        return True

    def configuration(self):
        settings = {"base_url": self.server.text().strip().rstrip("/"),
                    "workflow": deepcopy(self.workflow),
                    "bindings": {key: combo.currentData() for key, combo in self.bindings.items()
                                 if combo.currentData()},
                    "output_node": self.output.currentData() or "", "timeout": self.timeout.value()}
        backend = self.backend.currentData()
        if backend == "comfyui":
            if self.media == "video":
                from .comfyui_video import validate_settings as validate
            else:
                validate = validate_settings
            validate(settings, require_ready=True)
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
        self.status.setText("视频工作流已保存，可以让 Agent 生成视频。" if self.media == "video" else
                           "生图方式已保存。" + ("服务地址和工作流将在下一次生图时使用。" if configuration["backend"] == "comfyui" else ""))
        return True

    def test_connection(self):
        if self._probe is not None or self._discovery is not None:
            return
        self.test_button.setEnabled(False)
        self.auto_button.setEnabled(False)
        self.status.setText("正在连接生图电脑…")
        self._probe = thread = ConnectionProbe(self.server.text().strip())
        thread.result.connect(self._connection_result)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    def auto_configure(self):
        if self._discovery is not None or self._probe is not None:
            return
        self.auto_button.setEnabled(False)
        self.test_button.setEnabled(False)
        self.status.setText("正在连接并读取最近成功生成" + self.media_label + "的工作流…")
        self._discovery_revision = self._revision
        self._discovery = thread = WorkflowDiscovery(self.server.text().strip(), self.media)
        thread.settings_ready.connect(self._discovery_result)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    @Slot(object, str)
    def _discovery_result(self, settings, message):
        thread = self._discovery
        self._discovery = None
        self.auto_button.setEnabled(True)
        self.test_button.setEnabled(True)
        if (thread is None or self._discovery_revision != self._revision
                or thread.address != self.server.text().strip()
                or self.backend.currentData() != "comfyui"):
            self.status.setText("设置已变更，未应用自动配置结果。请重新连接。")
            return
        if settings is None:
            self.status.setText(message)
            return
        # Keep the user's previous draft if saving the discovered graph fails.
        previous = (deepcopy(self.workflow),
                    {key: combo.currentData() for key, combo in self.bindings.items()},
                    self.output.currentData())
        self.workflow = deepcopy(settings["workflow"])
        self._fill_bindings(settings["bindings"], settings["output_node"])
        revision = self._revision
        if self.save():
            self.status.setText("已连接并自动保存配置，可以直接让 Agent 生成" + self.media_label + "。")
        elif self._revision == revision:
            # A config conflict may already have reloaded a newer configuration.
            self.workflow = previous[0]
            self._fill_bindings(previous[1], previous[2])

    @Slot(bool, str)
    def _connection_result(self, ok, message):
        thread = self._probe
        self._probe = None
        self.test_button.setEnabled(True)
        self.auto_button.setEnabled(True)
        if thread is not None and thread.address == self.server.text().strip():
            self.status.setText(message)
