"""Provider cards' inline editor, sharing validation and advanced model options."""
from __future__ import annotations

from dataclasses import replace
import os
import re
from urllib.parse import urlsplit

from PySide6.QtCore import QPointF, QThread, Qt, QTimer, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from . import desktop_theme as theme
from .config import ConfigError, ProviderConfig, _expand_api_key, _expand_env_refs
from .desktop_models import CAPABILITY_LABELS, ProbeThread, PROTOCOL_CHOICES
from .desktop_ui import AnimatedComboBox, ui_font
from .font_catalog import font_css
from .provider_catalog import PROVIDERS, ordered_provider_keys, resolve_capabilities, resolve_provider, suggested_models
from .reasoning import can_disable_thinking, sampling_policy


def note(text="", *, muted=True):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setFont(ui_font(13, 400))
    theme.style_widget(label, "color:@muted; font-size:13px;" if muted else "color:@ink; font-size:13px;")
    return label


class FeedbackLabel(QLabel):
    """Reserve no layout space until an operation has feedback to show."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        theme.style_widget(self, 'color:@muted; font-size:13px;')
        self.hide()

    def setText(self, text):
        super().setText(text)
        self.setVisible(bool(text))

    def clear(self):
        self.setText('')


def action(text, callback, *, primary=False):
    button = QPushButton(text)
    button.setObjectName("providerPrimary" if primary else "providerAction")
    button.setMinimumHeight(34)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(callback)
    return button


class AdaptiveRow(QWidget):
    """Stack controls before narrow settings columns can clip them."""

    def __init__(self, threshold=340):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.threshold = threshold
        self.box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.box.setContentsMargins(0, 0, 0, 0)

    def resizeEvent(self, event):
        self.box.setDirection(QBoxLayout.Direction.TopToBottom if self.width() < self.threshold
                              else QBoxLayout.Direction.LeftToRight)
        super().resizeEvent(event)


class ProviderMoreButton(QPushButton):
    """Paint three legible dots independently of font ellipsis glyphs."""

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color('muted'))
            for offset in (-5, 0, 5):
                painter.drawEllipse(QPointF(self.width()/2+offset, self.height()/2), 1.4, 1.4)


class CatalogThread(QThread):
    result = Signal(object, str)

    def __init__(self, config, parent):
        super().__init__(parent)
        self.config = config

    def run(self):
        from .llm.catalog import list_provider_models
        try:
            self.result.emit(list_provider_models(self.config), "")
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status in {401, 403}:
                message = "认证失败，请检查 API 密钥与访问权限。"
            elif status == 404:
                message = "该接口没有模型目录，请手动添加模型 ID。"
            elif status == 429:
                message = "请求过于频繁，请稍后再试。"
            else:
                message = "获取失败，请检查网络和 API 地址；也可以手动添加模型。"
            self.result.emit([], message)


class ProviderEditor:
    """Inline connection editor; completed edits publish without leaving the page."""

    ADVANCED_FIELDS = ("thinking", "max_output_tokens", "context_window", "temperature",
                       "timeout", "capabilities_explicit", "capabilities")

    def __init__(self, parent, *, existing, editing=(), credential=None, on_save, on_cancel):
        self.existing = existing
        self.entries = list(editing)
        self.editing = self.entries[0] if self.entries else None
        self._preset_key = self.editing.provider if self.editing else ordered_provider_keys()[0]
        self._probe = None
        self._fetch_job = None
        self._capability_boxes = {}
        self._on_save, self._on_cancel = on_save, on_cancel
        self._selected_models = [cfg.model for cfg in self.entries]
        self._connection_drafts = {}
        # Live catalogue fetched for the current connection. Built-in suggestions
        # still come from provider_catalog; this only records what /models returned.
        self._catalog_models = set()
        # A failed /models call means this endpoint cannot be checked at all; the
        # editor then falls back to manual input instead of blocking unknown IDs.
        self._catalog_unavailable = False
        self._ready = False
        self._pending_save = False
        self._empty_removal = False
        self.panel = QFrame(parent)
        self.panel.setObjectName("providerEditor")
        self._autosave = QTimer(self.panel)
        self._autosave.setSingleShot(True)
        self._autosave.timeout.connect(self._accept)
        self._last_saved = list(self.entries)
        self._saved_models = {cfg.model for cfg in self.entries}
        self._build_inline()
        self._load()
        if credential is not None:
            self._api_key.setText(credential)
        self._ready = True
        self._baseline_advanced = self._advanced_values()
        self._remember_connection()
        self._update_save()

    def _build_inline(self):
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)
        layout.addWidget(action("‹ 模型提供商", self._on_cancel), alignment=Qt.AlignmentFlag.AlignLeft)
        self._tabs = AdaptiveRow()
        self._tabs.setObjectName("providerModeTabs")
        self._tabs.setMaximumWidth(360)
        self._tabs.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        tabs = self._tabs.box
        tabs.setContentsMargins(4, 4, 4, 4)
        tabs.setSpacing(4)
        self._mode = QButtonGroup(self.panel)
        for index, title in enumerate(("第三方模型提供商", "自定义模型 API")):
            button = QPushButton(title)
            button.setCheckable(True)
            button.setMinimumHeight(34)
            button.setObjectName("providerMode")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._mode.addButton(button, index)
            tabs.addWidget(button)
        self._mode.idClicked.connect(self._change_mode)
        layout.addWidget(self._tabs)
        self._preset = AnimatedComboBox()
        self._preset.setObjectName("providerCatalog")
        self._preset.setMaximumWidth(300)
        for key in ordered_provider_keys():
            self._preset.addItem(PROVIDERS[key].label, key)
        self._preset_group = self._field(layout, "提供商", self._preset)
        self._preset.currentIndexChanged.connect(self._change_preset)

        self._id = QLineEdit()
        self._id.setObjectName("providerId")
        self._id.setPlaceholderText("acme-gateway")
        self._id.setToolTip("以小写字母开头，可使用数字、连字符、下划线和点。")
        self._id_group = self._field(layout, "Provider ID", self._id)
        self._display_name = QLineEdit()
        self._display_name.setObjectName("providerDisplayName")
        self._display_name.setPlaceholderText("显示名称")
        self._name_group = self._field(layout, "显示名称", self._display_name)
        self._base_url = QLineEdit()
        self._base_url.setObjectName("modelBaseUrl")
        self._base_url.setPlaceholderText("https://gateway.example/v1")
        self._base_group = self._field(layout, "API 地址", self._base_url)
        self._protocol = AnimatedComboBox()
        self._protocol.setObjectName("modelProtocol")
        self._protocol.setMaximumWidth(360)
        for value, _title in PROTOCOL_CHOICES:
            self._protocol.addItem({"openai-compat": "OpenAI Chat Completions",
                                    "openai": "OpenAI Responses",
                                    "anthropic": "Anthropic Messages"}[value], value)
        self._protocol_group = self._field(layout, "API 协议", self._protocol)

        self._api_key = QLineEdit()
        self._api_key.setObjectName("modelApiKey")
        # The platform's full-circle mask is oversized in the CJK UI font.
        # Keep native password editing, using a smaller bullet for the mask.
        self._api_key.setStyleSheet(
            f'QLineEdit {{ font-family: {font_css(mono=True)}; lineedit-password-character: 8226; }}')
        self._api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key.setMinimumWidth(0)
        self._api_key.setMinimumHeight(36)
        key_row = QWidget()
        keys = QHBoxLayout(key_row)
        keys.setContentsMargins(0, 0, 0, 0)
        keys.addWidget(self._api_key, 1)
        self._reveal_key = QPushButton("显示")
        self._reveal_key.setObjectName("providerRevealKey")
        self._reveal_key.setCheckable(True)
        self._reveal_key.setFixedSize(64, 36)
        self._reveal_key.setAccessibleName('显示 API 密钥')
        self._reveal_key.setToolTip('显示 API 密钥')
        self._reveal_key.toggled.connect(self._toggle_key_visibility)
        keys.addWidget(self._reveal_key)
        self._field(layout, "API 密钥", key_row)

        catalog_heading = QHBoxLayout()
        catalog_heading.addWidget(note("模型", muted=False))
        catalog_heading.addStretch()
        self._fetch = action("获取可用模型", self._fetch_models)
        catalog_heading.addWidget(self._fetch)
        layout.addLayout(catalog_heading)
        self._catalog_hint = FeedbackLabel()
        layout.addWidget(self._catalog_hint)
        self._models = QWidget()
        self._models.setObjectName("providerModels")
        self._models_layout = QVBoxLayout(self._models)
        self._models_layout.setContentsMargins(0, 0, 0, 0)
        self._models_layout.setSpacing(6)
        layout.addWidget(self._models)
        add = QHBoxLayout()
        self._model = AnimatedComboBox()
        self._model.setObjectName("modelId")
        self._model.setEditable(True)
        # 行内补全（QCompleter，前缀匹配）会和弹层里的实时过滤打架：输一个 `q`
        # 它就把整串模型名补上并选中后半截，过滤词立刻变成完整模型名。
        # 搜索统一由 ComboPopup 负责，这里关掉补全。
        self._model.setCompleter(None)
        # 手敲的模型名不能自动混进候选列表：只有 _add_model 校验通过才算数。
        self._model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._model.setMinimumWidth(0)
        self._model.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._model.lineEdit().setPlaceholderText("选择或输入模型 ID")
        self._model.lineEdit().returnPressed.connect(self._add_model)
        add.addWidget(self._model, 1)
        add.addWidget(action("＋ 添加模型", self._add_model))
        layout.addLayout(add)

        self._advanced_toggle = action("更多设置", self._toggle_advanced)
        self._advanced_toggle.setObjectName('providerDisclosure')
        layout.addWidget(self._advanced_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        self._advanced = self._build_advanced()
        self._advanced.hide()
        layout.addWidget(self._advanced)
        self._status = FeedbackLabel()
        self._status.setObjectName("providerEditorStatus")
        layout.addWidget(self._status)
        for field in (self._id, self._display_name, self._api_key, self._base_url):
            field.textChanged.connect(self._update_save)
            field.textChanged.connect(lambda *_: self._queue_save(500))
            field.editingFinished.connect(self.flush_pending)
        for field in (self._api_key, self._base_url):
            field.textChanged.connect(self._invalidate_catalog)
        self._protocol.currentIndexChanged.connect(self._invalidate_catalog)
        self._api_key.textChanged.connect(self._credential_hint)
        self._model.currentTextChanged.connect(self._sync_capability_boxes)
        self._protocol.currentIndexChanged.connect(self._sync_capability_boxes)
        for combo in (self._protocol, self._thinking):
            combo.currentIndexChanged.connect(lambda *_: self._queue_save())
        for control in (self._context_window, self._max_output, self._timeout, self._temperature):
            control.setKeyboardTracking(False)
            control.valueChanged.connect(lambda *_: self._queue_save())
            control.editingFinished.connect(self.flush_pending)
        for box in (self._temperature_on, self._auto_capabilities, *self._capability_boxes.values()):
            if box in self._capability_boxes.values():
                box.toggled.connect(lambda *_: self._queue_save() if not self._auto_capabilities.isChecked() else None)
            else:
                box.toggled.connect(lambda *_: self._queue_save())

    def _field(self, layout, title, control, hint=""):
        group = QWidget()
        box = QVBoxLayout(group)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(7)
        box.addWidget(note(title, muted=False))
        if isinstance(control, (QLineEdit, AnimatedComboBox)):
            control.setMinimumHeight(36)
        box.addWidget(control)
        if hint:
            box.addWidget(note(hint))
        layout.addWidget(group)
        return group

    def _build_advanced(self):
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        layout.addWidget(self._base_group)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setVerticalSpacing(12)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        layout.addLayout(form)
        for attr, title, maximum, step in (
            ('_context_window', '上下文窗口', 10_000_000, 1000),
            ('_max_output', '输出上限', 200_000, 512),
            ('_timeout', '请求超时', 3600, 10),
        ):
            control = QSpinBox()
            control.setRange(0, maximum)
            control.setSingleStep(step)
            control.setSpecialValueText('默认')
            control.setObjectName({'_context_window': 'modelContextWindow',
                                   '_max_output': 'modelMaxOutput', '_timeout': 'modelTimeout'}[attr])
            if attr == '_timeout':
                control.setSuffix(' 秒')
            setattr(self, attr, control)
            form.addRow(title, control)
        self._context_window.setToolTip(
            '0 表示自动识别；填写 200000 可将本地上下文预算设为 200K。'
            '该预算包含输入和输出，需在模型接口支持的范围内设置。')
        temperature = QWidget()
        temp = QHBoxLayout(temperature)
        temp.setContentsMargins(0, 0, 0, 0)
        self._temperature_on = QCheckBox('自定义')
        self._temperature = QDoubleSpinBox()
        self._temperature.setRange(0, 2)
        self._temperature.setSingleStep(.1)
        self._temperature.setDecimals(2)
        self._temperature.setValue(.7)
        self._temperature.setEnabled(False)
        self._temperature_on.toggled.connect(self._sync_sampling_controls)
        temp.addWidget(self._temperature_on)
        temp.addWidget(self._temperature)
        form.addRow('采样温度', temperature)
        self._thinking = AnimatedComboBox()
        self._thinking.setObjectName('modelThinkingMode')
        for title, value in (('使用模型默认', None), ('开启', True), ('关闭', False)):
            self._thinking.addItem(title, value)
        self._thinking.currentIndexChanged.connect(self._sync_sampling_controls)
        form.addRow('思考模式', self._thinking)
        self._sampling_hint = FeedbackLabel()
        layout.addWidget(self._sampling_hint)
        self._auto_capabilities = QCheckBox('自动判断模型能力')
        self._auto_capabilities.setChecked(True)
        self._auto_capabilities.toggled.connect(self._sync_capability_boxes)
        layout.addWidget(self._auto_capabilities)
        capabilities = QWidget()
        grid = QGridLayout(capabilities)
        grid.setContentsMargins(0, 0, 0, 0)
        for index, (name, title) in enumerate(CAPABILITY_LABELS):
            box = QCheckBox(title)
            box.setEnabled(False)
            self._capability_boxes[name] = box
            grid.addWidget(box, index // 3, index % 3)
        layout.addWidget(capabilities)
        return container

    def _load(self):
        editing = self.editing
        if editing:
            self._id.setText(editing.connection_id or editing.name)
            self._display_name.setText(editing.display_name)
            self._api_key.setText(editing.api_key)
            self._thinking.setCurrentIndex({None: 0, True: 1, False: 2}[editing.thinking])
            self._context_window.setValue(editing.context_window or 0)
            self._max_output.setValue(0 if editing.max_output_tokens == 4096 else editing.max_output_tokens)
            self._timeout.setValue(int(editing.timeout or 0))
            self._temperature_on.setChecked(editing.temperature is not None)
            self._temperature.setValue(editing.temperature if editing.temperature is not None else .7)
            self._auto_capabilities.setChecked(not editing.capabilities_explicit)
            for name, box in self._capability_boxes.items():
                box.setChecked(name in editing.capabilities)
        self._mode.button(0 if self._preset_key else 1).setChecked(True)
        self._preset.blockSignals(True)
        self._preset.setCurrentIndex(max(0, self._preset.findData(self._preset_key)))
        self._preset.blockSignals(False)
        self._apply_mode()
        if editing:
            self._base_url.setText(editing.base_url or "")
            self._protocol.setCurrentIndex(max(0, self._protocol.findData(editing.protocol)))
        self._render_models()

    def _change_mode(self, index):
        self.flush_pending()
        self._remember_connection()
        self._preset_key = str(self._preset.currentData()) if index == 0 else ""
        self._switch_connection()

    def _change_preset(self, *_):
        if self._ready:
            self.flush_pending()
            self._remember_connection()
            self._preset_key = str(self._preset.currentData())
            self._switch_connection()

    def _switch_connection(self):
        # Never publish the intermediate cleared fields while switching forms.
        self._ready = False
        self._empty_removal = False
        try:
            self._apply_mode(reset=True)
            self._restore_connection()
        finally:
            self._ready = True
        self._update_save()
        self._queue_save()

    def _remember_connection(self):
        self._connection_drafts[self._preset_key] = dict(
            identity=self._id.text(), display=self._display_name.text(), key=self._api_key.text(),
            url=self._base_url.text(), protocol=self._protocol.currentData(),
            models=list(self._selected_models), pending=self._model.currentText(),
            choices=[self._model.itemText(i) for i in range(self._model.count())],
            catalog=sorted(self._catalog_models), catalog_unavailable=self._catalog_unavailable)

    def _restore_connection(self):
        draft = self._connection_drafts.get(self._preset_key)
        if draft is not None:
            self._id.setText(draft['identity'])
            self._display_name.setText(draft['display'])
            self._api_key.setText(draft['key'])
            self._base_url.setText(draft['url'])
            self._protocol.setCurrentIndex(max(0, self._protocol.findData(draft['protocol'])))
            self._selected_models = list(draft['models'])
            self._catalog_models = set(draft.get('catalog', ()))
            self._catalog_unavailable = bool(draft.get('catalog_unavailable', False))
            self._model.clear()
            self._model.addItems(draft['choices'])
            self._model.setCurrentText(draft['pending'])
            self._render_models()
            self._sync_capability_boxes()
        self._status.clear()
        self._credential_hint()
        self._update_save()

    def _apply_mode(self, *, reset=False):
        preset = resolve_provider(self._preset_key)
        custom = preset is None
        self._preset_group.setVisible(not custom)
        self._id_group.setVisible(custom)
        self._name_group.setVisible(custom)
        self._protocol_group.setVisible(custom)
        # Keep custom API address near ID/name, presets place it in the fold.
        if custom:
            self.panel.layout().insertWidget(self.panel.layout().indexOf(self._name_group)+1, self._base_group)
        else:
            self._advanced.layout().insertWidget(0, self._base_group)
        self._base_group.show()
        if reset:
            self._selected_models = []
            self._api_key.clear()
            self._id.clear()
            self._display_name.setText(preset.label if preset else '')
            self._render_models()
        self._protocol.setCurrentIndex(max(0, self._protocol.findData(preset.protocol if preset else 'openai-compat')))
        self._base_url.setText(preset.base_url or '' if preset else '')
        self._catalog_models = set()
        self._catalog_unavailable = False
        self._model.clear()
        if preset:
            self._model.addItems(suggested_models(preset.key))
        self._model.setCurrentIndex(-1)
        self._api_key.setPlaceholderText(
            f"留空使用环境变量 {preset.api_key_env}" if preset and preset.api_key_required else
            "本地服务可留空" if preset else "输入 API 密钥或 ${环境变量名}")
        self._credential_hint()
        self._sync_capability_boxes()
        self._update_save()

    def _toggle_advanced(self):
        shown = self._advanced.isHidden()
        self._advanced.setVisible(shown)
        self._advanced_toggle.setText("收起更多设置" if shown else "更多设置")

    def _read_api_key(self):
        typed = self._api_key.text().strip()
        if typed:
            return typed
        preset = resolve_provider(self._preset_key)
        if preset and os.environ.get(preset.api_key_env, '').strip():
            return '${' + preset.api_key_env + '}'
        return ''

    def _toggle_key_visibility(self, visible):
        cursor = self._api_key.cursorPosition()
        self._api_key.setEchoMode(QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
        self._api_key.setCursorPosition(cursor)
        title = '隐藏' if visible else '显示'
        self._reveal_key.setText(title)
        self._reveal_key.setAccessibleName(f'{title} API 密钥')
        self._reveal_key.setToolTip(f'{title} API 密钥')
        self._credential_hint()

    def _credential_hint(self, *_):
        preset = resolve_provider(self._preset_key)
        if self._api_key.text().strip():
            state = '明文显示' if self._api_key.echoMode() == QLineEdit.EchoMode.Normal else '已隐藏'
            message = f"支持 ${{环境变量名}}，当前密钥{state}。"
        elif preset and not preset.api_key_required:
            message = "本地服务不要求 API 密钥。"
        elif preset and self._read_api_key():
            message = f"已检测到环境变量 {preset.api_key_env}。"
        else:
            message = f"填写 API 密钥，或设置环境变量 {preset.api_key_env}。" if preset else "支持 ${环境变量名} 引用。"
        self._api_key.setToolTip(message)

    def _invalidate_catalog(self, *_):
        """连接参数一变，上一次 /models 的结果就不再能证明模型存在。"""
        self._catalog_models = set()
        self._catalog_unavailable = False

    def _known_models(self) -> set[str]:
        """当前连接可验证的模型名：内置候选 + 本次获取到的真实目录。

        自定义端点 / 不提供目录的服务没有可对照的列表，此时返回空集，
        仍允许手动输入模型 ID（这是官方文档保留的接入方式）。目录获取失败
        也按"无法验证"处理，否则错误提示让用户手动添加、表单却拒绝添加。
        """
        if self._catalog_unavailable:
            return set()
        preset = resolve_provider(self._preset_key)
        known: set[str] = set()
        if preset is not None:
            # 内置模型名只对官方端点负责；指向中转站时它可能完全是另一套目录，
            # 此时只认这次成功获取到的 /models 结果，避免把合法模型挡在门外。
            official = (preset.base_url or '').strip().rstrip('/')
            current = self._base_url.text().strip().rstrip('/')
            if current == official:
                known.update(suggested_models(preset.key))
        known.update(self._catalog_models)
        if not known:
            return set()
        # 已保存的模型即使不在最新目录里也必须能重新添加，否则编辑旧配置时
        # 误删一个模型就再也放不回去了。只有存在目录时才收紧校验；没有目录的
        # 自定义端点仍允许任意模型 ID（不能让 entries 反过来把白名单变出来）。
        known.update(self._saved_models)
        return known

    def _add_model(self):
        model = self._model.currentText().strip()
        if not model:
            self._status.setText("请输入模型 ID。")
            return
        if model in self._selected_models:
            self._status.setText("该模型已在目录中。")
            return
        known = self._known_models()
        if known and model not in known:
            self._status.setText(
                f"模型“{model}”不在可用列表中，请从候选中选择，或点「获取可用模型」刷新目录。")
            return
        self._selected_models.append(model)
        self._empty_removal = False
        self._status.clear()
        self._model.setCurrentIndex(-1)
        self._model.setEditText('')
        self._render_models()
        self._accept()

    def _remove_model(self, model):
        if len(self._selected_models) == 1 and self._last_saved and not any(
                cfg not in self.entries for cfg in self.existing):
            self._status.setText("至少要保留一个模型。")
            return
        self._selected_models.remove(model)
        self._empty_removal = not self._selected_models
        self._render_models()
        if self._selected_models or self._last_saved:
            self._accept()

    def _render_models(self):
        while self._models_layout.count():
            widget = self._models_layout.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        if not self._selected_models:
            self._models.hide()
        else:
            self._models.show()
        for model in self._selected_models:
            row = QFrame()
            row.setObjectName("providerModelRow")
            box = QHBoxLayout(row)
            box.setContentsMargins(10, 4, 8, 4)
            box.addWidget(note(model, muted=False), 1)
            # Test each model with its own configuration.
            test = action("测试", lambda _checked=False, value=model: self._probe_model(value))
            test.setObjectName("providerModelTest")
            box.addWidget(test)
            remove = action("移除", lambda _checked=False, value=model: self._remove_model(value))
            box.addWidget(remove)
            self._models_layout.addWidget(row)
        self._update_save()

    def _update_save(self, *_):
        if not self._ready:
            return
        self._sync_sampling_controls()
        preset = resolve_provider(self._preset_key)
        valid = bool(self._selected_models) and bool(self._read_api_key() or (preset and not preset.api_key_required))
        if not preset:
            valid = valid and bool(self._id.text().strip() and self._base_url.text().strip())
        for button in self._models.findChildren(QPushButton, 'providerModelTest'):
            button.setEnabled(valid and not (self._probe and self._probe.isRunning()))

    def _queue_save(self, delay=0):
        if self._ready:
            self._pending_save = True
            self._autosave.start(delay)

    def flush_pending(self):
        """Flush before focus/navigation can destroy a pending text edit."""
        if self._pending_save:
            return self._accept()
        return True

    def _advanced_values(self):
        return (self._thinking.currentData(), self._context_window.value(), self._max_output.value(),
                self._timeout.value(), self._temperature_on.isChecked(), self._temperature.value(),
                self._auto_capabilities.isChecked(), tuple(box.isChecked() for box in self._capability_boxes.values()))

    def _sync_sampling_controls(self, *_):
        if not self._ready:
            return
        models = self._selected_models or [self._model.currentText().strip()]
        originals = {entry.model: entry for entry in self.entries}
        mode = self._thinking.currentData()
        baseline = getattr(self, '_baseline_advanced', None)
        changed = baseline is not None and baseline[0] is not mode
        previews = []
        for model in models:
            original = originals.get(model)
            base = original or self.editing or ProviderConfig('preview', self._current_protocol(), '', model)
            config = replace(base, model=model, protocol=self._current_protocol(),
                             thinking=mode if changed or original is None else original.thinking)
            effective = getattr(self.panel.window(), '_effective_provider_config', None)
            previews.append(effective(config) if callable(effective) else config)
        policies = [sampling_policy(config) for config in previews]
        allowed = all(policy.temperature for policy in policies)
        self._temperature_on.setEnabled(allowed)
        self._temperature.setEnabled(allowed and self._temperature_on.isChecked())
        reason = next((policy.reason for policy in policies if not policy.temperature), '')
        self._sampling_hint.setText(reason)
        self._temperature_on.setToolTip(reason)
        self._temperature.setToolTip(reason)
        disable_allowed = all(can_disable_thinking(config) for config in previews)
        self._thinking.model().item(2).setEnabled(disable_allowed)
        self._thinking.model().item(2).setToolTip('' if disable_allowed else '所选模型不支持关闭思考。')

    def _validate_endpoint(self):
        url = self._base_url.text().strip()
        if url and (urlsplit(url).scheme not in {'http', 'https'} or not urlsplit(url).hostname):
            raise ConfigError("API 地址需要以 http:// 或 https:// 开头。")

    def _current_protocol(self) -> str:
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        if preset is not None:
            return preset.protocol
        return str(self._protocol.currentData() or "openai-compat")

    def _api_key_required(self) -> bool:
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        return preset.api_key_required if preset is not None else True

    def _unique_name(self, base: str) -> str:
        """给自动生成的 provider 名去重：撞名就追加 -2、-3 序号。"""
        taken = {item.name for item in self.existing if item is not self.editing}
        if base not in taken:
            return base
        index = 2
        while f"{base}-{index}" in taken:
            index += 1
        return f"{base}-{index}"

    def _sync_capability_boxes(self) -> None:
        auto = self._auto_capabilities.isChecked()
        for box in self._capability_boxes.values():
            box.setEnabled(not auto)
        if auto:
            # 自动模式下把推断结果**显示**出来，用户能看到"系统认为这个模型支持什么"。
            inferred = resolve_capabilities(
                self._current_protocol(),
                provider=self._preset_key,
                model=self._model.currentText().strip() or next(iter(self._selected_models), ''),
            )
            for name, box in self._capability_boxes.items():
                box.setChecked(name in inferred)
        self._sync_sampling_controls()

    def _collect_model(self) -> ProviderConfig:
        """把表单读成一个 :class:`ProviderConfig`（尚未落盘）。

        校验失败抛 :class:`ConfigError`，消息直接给用户看。
        """
        protocol = self._current_protocol()
        model = self._model.currentText().strip()
        if not model:
            raise ConfigError("请填写模型名")
        api_key = self._read_api_key()
        if not api_key:
            if self._api_key_required():
                raise ConfigError("请填写 API Key（也可以填 ${环境变量名}）")
            api_key = "local"
        base_url = self._base_url.text().strip() or None
        if not base_url and resolve_provider(self._preset_key) is None:
            raise ConfigError("自定义接入需要填写接口地址")

        preset = resolve_provider(self._preset_key) if self._preset_key else None
        # provider 名只是配置层标识，界面上已不再展示：编辑沿用原名（不悄悄改名），
        # 新增的自动取目录 key / 模型名，撞名时追加 -2、-3 序号。
        if self.editing is not None:
            name = self.editing.name
        else:
            name = self._unique_name(preset.key if preset is not None else model)
        context_window = self._context_window.value() or None
        max_output = self._max_output.value() or 4096
        explicit_caps = not self._auto_capabilities.isChecked()
        capabilities = (
            frozenset(name for name, box in self._capability_boxes.items() if box.isChecked())
            if explicit_caps
            else resolve_capabilities(protocol, provider=self._preset_key, model=model)
        )
        return ProviderConfig(
            name=name,
            protocol=protocol,  # type: ignore[arg-type]
            api_key=api_key,
            model=model,
            base_url=base_url,
            thinking=self._thinking.currentData(),
            max_output_tokens=max_output,
            context_window=context_window,
            provider=self._preset_key,
            capabilities=capabilities,
            temperature=self._temperature.value() if self._temperature_on.isChecked() else None,
            timeout=float(self._timeout.value()) or None,
            capabilities_explicit=explicit_caps,
        )

    def collect(self):
        if not self._selected_models:
            raise ConfigError("请至少添加一个模型。")
        self._validate_endpoint()
        # Reuse shared model validation without changing the input awaiting Add.
        previous = self._model.currentText()
        self._model.blockSignals(True)
        try:
            self._model.setCurrentText(self._selected_models[0])
            config = self._collect_model()
        finally:
            self._model.setCurrentText(previous)
            self._model.blockSignals(False)
        return config

    def collect_all(self):
        config = self.collect()
        # Validate environment references before anything is written to disk.
        self._request_config(config)
        preset = resolve_provider(self._preset_key)
        connection_id = self._id.text().strip() if not preset else (
            (self.editing.connection_id or self.editing.name) if self.editing else self._unique_name(preset.key))
        legacy_id = self.editing and connection_id == (self.editing.connection_id or self.editing.name)
        if not legacy_id and not re.fullmatch(r'[a-z][a-z0-9._-]*', connection_id):
            raise ConfigError("Provider ID 需以小写字母开头，只能包含字母、数字、点、连字符和下划线。")
        others = [item for item in self.existing if item not in self.entries]
        if any((item.connection_id or item.name) == connection_id for item in others):
            raise ConfigError("Provider ID 已存在，请更换一个。")
        taken = {item.name for item in others}
        originals = {item.model: item for item in self.entries}
        label = self._display_name.text().strip() or (preset.label if preset else connection_id)
        now, before = self._advanced_values(), self._baseline_advanced
        advanced_changes = set()
        for slot, field in ((0, 'thinking'), (1, 'context_window'),
                            (2, 'max_output_tokens'), (3, 'timeout')):
            if now[slot] != before[slot]:
                advanced_changes.add(field)
        if now[4:6] != before[4:6]:
            advanced_changes.add('temperature')
        if now[6] != before[6] or (not now[6] and now[7:] != before[7:]):
            advanced_changes.update(('capabilities_explicit', 'capabilities'))
        result = []
        for index, model in enumerate(self._selected_models):
            original = originals.get(model)
            cfg = original or (self.editing.for_model(model) if self.editing else config.for_model(model))
            name = original.name if original else (connection_id if index == 0 else f'{connection_id}-{index+1}')
            suffix = 2
            base_name = name
            while name in taken:
                name = f'{base_name}-{suffix}'
                suffix += 1
            taken.add(name)
            changes = dict(name=name, model=model, protocol=config.protocol, api_key=config.api_key,
                           base_url=config.base_url, provider=config.provider,
                           connection_id=connection_id, display_name=label)
            if original is None or advanced_changes:
                adjusted = config.for_model(model)
                fields = self.ADVANCED_FIELDS if original is None else advanced_changes
                changes.update({field: getattr(adjusted, field) for field in fields})
            elif original.protocol != config.protocol or original.provider != config.provider:
                changes['capabilities'] = config.for_model(model).capabilities
            updated = replace(cfg, **changes)
            if updated.thinking is False and not can_disable_thinking(updated):
                raise ConfigError(f'模型 {model} 不支持关闭思考，请选择使用模型默认或开启。')
            result.append(updated)
        return result

    @staticmethod
    def _request_config(config):
        return replace(config, api_key=_expand_api_key(config.api_key, 0),
                       headers={key: _expand_env_refs(value, 'headers') for key, value in config.headers.items()})

    @staticmethod
    def _probe_message(config, message):
        text = str(message)
        if config.api_key and config.api_key != 'local':
            text = text.replace(config.api_key, '••••')
        return text[:500]

    def _fetch_models(self):
        if self._fetch_job and self._fetch_job.isRunning():
            return
        try:
            self._validate_endpoint()
            preset = resolve_provider(self._preset_key)
            if not preset and not self._base_url.text().strip():
                raise ConfigError("请先填写 API 地址。")
            key = self._read_api_key()
            if not key and self._api_key_required():
                raise ConfigError("请先填写 API 密钥。")
            cfg = ProviderConfig('catalog', self._current_protocol(), key or 'local', '',
                                 self._base_url.text().strip() or None,
                                 headers=dict(self.editing.headers) if self.editing else {})
            cfg = self._request_config(cfg)
        except (ConfigError, ValueError):
            self._catalog_hint.setText("请先填写有效的 API 地址与密钥，环境变量引用需已设置。")
            return
        signature = (self._preset_key, self._api_key.text(), self._base_url.text(), self._protocol.currentData())
        job = CatalogThread(cfg, QApplication.instance())
        self._fetch_job = job
        self._fetch.setEnabled(False)
        self._catalog_hint.setText("正在获取模型目录…")
        def done(models, error):
            if not isValid(self.panel):
                return
            self._fetch.setEnabled(True)
            if signature != (self._preset_key, self._api_key.text(), self._base_url.text(), self._protocol.currentData()):
                self._catalog_hint.setText("连接配置已改变，请重新获取模型。")
                return
            self._catalog_hint.setText(error or f"获取到 {len(models)} 个模型；选择后添加到目录。")
            self._catalog_unavailable = bool(error)
            if not error:
                self._catalog_models = set(models)
                previous = self._model.currentText()
                self._model.clear()
                self._model.addItems(models)
                self._model.setCurrentText(previous)
        self._own_job(job, done, job.result)

    def _own_job(self, job, done, signal):
        signal.connect(done)
        app = QApplication.instance()
        app.aboutToQuit.connect(job.wait)
        attribute = '_fetch_job' if isinstance(job, CatalogThread) else '_probe'
        def cleanup():
            if getattr(self, attribute) is job:
                setattr(self, attribute, None)
                if attribute == '_probe' and isValid(self.panel):
                    self._update_save()
        job.finished.connect(cleanup)
        job.destroyed.connect(cleanup)
        job.finished.connect(job.deleteLater)
        job.start()

    def _probe_model(self, model):
        """用指定模型自己的配置测试连接。"""
        if self._probe and self._probe.isRunning():
            return
        try:
            configs = self.collect_all()
        except (ConfigError, ValueError) as exc:
            self._status.setText(str(exc))
            return
        config = next((item for item in configs if item.model == model), configs[0])
        self._start_probe(config, model)

    def _probe_signature(self):
        return (self._preset_key, self._api_key.text(), self._base_url.text(),
                self._protocol.currentData(), tuple(self._selected_models))

    def _start_probe(self, config, model):
        cfg = self._request_config(config)
        job = ProbeThread(cfg, QApplication.instance())
        self._probe = job
        self._status.setText(f"正在测试 {model}…")
        signature = self._probe_signature()
        def done(ok, message):
            if isValid(self.panel):
                prefix = f"{model} · "
                self._status.setText(("连接成功 · " if ok else "连接失败 · ") + prefix + self._probe_message(cfg, message)
                                     if signature == self._probe_signature() else '配置已改变，请重新测试该模型。')
                self._update_save()
        self._own_job(job, done, job.finished_with)
        self._update_save()

    def _accept(self):
        self._autosave.stop()
        self._pending_save = False
        try:
            if not self._selected_models and not self._empty_removal:
                return True  # A connection is a draft until its first model.
            result = self.collect_all() if self._selected_models else []
        except (ConfigError, ValueError) as exc:
            self._pending_save = True
            self._status.setText("尚未保存 · " + str(exc))
            return False
        if result == self._last_saved:
            return True
        if self._on_save(result) is False:
            self._pending_save = True
            return False
        self._last_saved = list(result)
        self._saved_models.update(cfg.model for cfg in result)
        if result:
            self.entries = list(result)
            self.editing = result[0]
        self._baseline_advanced = self._advanced_values()
        self._status.clear()
        return True
