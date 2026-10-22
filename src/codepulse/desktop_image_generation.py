"""Auto-saving image service settings, independent of chat provider cards."""
from dataclasses import asdict, replace

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLineEdit, QVBoxLayout, QWidget

from .config import ConfigError
from .desktop_provider_editor import FeedbackLabel, action, note
from .image_generation import load_image_config, read_mapping, save_image_config


class ImageGenerationSettings(QFrame):
    def __init__(self, path, *, on_saved, parent=None):
        super().__init__(parent)
        self.path = path
        self._on_saved = on_saved
        self.setObjectName("imageGenerationSettings")
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.flush_pending)
        self._pending = False
        self._loading = True
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)
        self.connection_button = action("图片服务接入 ›", lambda: None)
        self.connection_button.setCheckable(True)
        self.connection_button.setObjectName("imageServiceConnection")
        layout.addWidget(self.connection_button)
        self.base_url = QLineEdit()
        self.base_url.setObjectName("imageGenerationBaseUrl")
        self.base_url.setPlaceholderText("https://你的生图服务地址/v1")
        self.model = QLineEdit()
        self.model.setObjectName("imageGenerationModel")
        self.model.setPlaceholderText("填写服务支持的生图模型 ID")
        self.api_key = QLineEdit()
        self.api_key.setObjectName("imageGenerationApiKey")
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("API 密钥或 ${环境变量名}")
        self.api_key.setMinimumWidth(0)
        keys = QWidget()
        key_layout = QHBoxLayout(keys)
        key_layout.setContentsMargins(0, 0, 0, 0)
        key_layout.addWidget(self.api_key, 1)
        reveal = action("显示", lambda: None)
        reveal.setCheckable(True)
        def show_key(checked):
            self.api_key.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
            reveal.setText("隐藏" if checked else "显示")
        reveal.toggled.connect(show_key)
        key_layout.addWidget(reveal)
        self.controls = QWidget()
        controls = QVBoxLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        controls.addWidget(note("接入后自动按需使用，无需启用开关。聊天模型保持独立，支持兼容 Images API 的图片服务。"))
        for title, control in (("API 地址", self.base_url), ("生图模型", self.model), ("API 密钥", keys)):
            controls.addWidget(note(title, muted=False))
            controls.addWidget(control)
        controls.addWidget(note("填写支持 /images/generations 的基础地址（通常以 /v1 结尾）。聊天兼容接口不一定支持生图，请以服务文档为准。"))
        layout.addWidget(self.controls)
        self.status = FeedbackLabel()
        self.status.setObjectName("imageGenerationStatus")
        layout.addWidget(self.status)
        try:
            config = load_image_config(path)
            self._source_section = read_mapping(path).get("image_generation", {})
        except ConfigError as exc:
            self.status.setText(str(exc))
            # Keep malformed source data intact until the user repairs the file.
            self.setEnabled(False)
            return
        self._baseline = asdict(config)
        self._config = config
        for attr in ("base_url", "model", "api_key"):
            getattr(self, attr).setText(getattr(config, attr))
        self.controls.hide()
        def expand(checked):
            self.controls.setVisible(checked)
            self.connection_button.setText("图片服务接入 ⌄" if checked else "图片服务接入 ›")
        self.connection_button.toggled.connect(expand)
        for field in (self.base_url, self.model, self.api_key):
            field.textChanged.connect(lambda *_: self._queue(500))
            field.editingFinished.connect(self.flush_pending)
        self._loading = False

    def _queue(self, delay):
        if not self._loading:
            self._pending = True
            self._timer.start(delay)

    def flush_pending(self):
        if not self._pending:
            return True
        self._timer.stop()
        config = replace(self._config, **{name: getattr(self, name).text().strip()
                                         for name in ("base_url", "model", "api_key")})
        if asdict(config) == self._baseline:
            self._pending = False
            self.status.clear()
            return True
        try:
            # Compare only this section, so chat auto-save and image auto-save
            # do not overwrite one another or produce spurious conflicts.
            before = save_image_config(self.path, config, expected=self._source_section)
        except (ConfigError, OSError) as exc:
            self.status.setText("尚未保存 · " + str(exc))
            return False
        self._baseline = asdict(config)
        self._config = config
        self._source_section = asdict(config)
        self._pending = False
        self.status.setText("已自动保存，图片服务可按需使用。" if config.configured
                            else "已自动保存，补齐生图模型和密钥后即可使用。")
        self._on_saved(self.path, before, config.configured)
        return True
