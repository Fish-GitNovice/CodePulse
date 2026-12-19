"""Provider cards' inline editor with automatic model metadata resolution."""
from __future__ import annotations

from dataclasses import replace
import os
import re
from urllib.parse import urlsplit
import weakref

from PySide6.QtCore import (QPropertyAnimation, QEasingCurve, QPoint, QSize,
                            QThread, Qt, QTimer, Signal)
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QCheckBox, QComboBox,
    QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.config import ConfigError, ProviderConfig, _expand_api_key, _expand_env_refs
from codepulse.desktop.settings.desktop_models import CAPABILITY_LABELS, ProbeThread, PROTOCOL_CHOICES
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox, ui_font
from codepulse.provider_catalog import (
    CUSTOM_PROVIDER_KEY,
    PROVIDERS,
    grouped_provider_keys,
    is_loopback_url,
    model_display_name,
    model_selector_labels,
    normalize_base_url,
    ordered_provider_keys,
    resolve_capabilities,
    resolve_model,
    resolve_provider,
    suggested_models,
)
from codepulse.reasoning import REASONING_LEVELS, REASONING_TITLES, can_disable_thinking


# 可见 ASCII（0x21–0x7E）：与官方表单同一口径，排除空格、换行与全角符号。
_KEY_CHARSET = re.compile(r"[\x21-\x7E]+")
_INVISIBLE_CHARS = re.compile(r"[\u200b-\u200d\ufeff\u00a0]")


def _clean_credential_text(text: str) -> str:
    """剥掉从网页/聊天里复制密钥或地址时常混入的零宽字符与 BOM。"""
    return _INVISIBLE_CHARS.sub("", str(text or "")).strip()


def note(text="", *, muted=True):
    """说明文字：和正文同一个字族、同一个字号，只靠颜色退到第二层。

    设置页以前是 12/13/14px 三档混排，说明文字比正文小一号，读起来像另一套
    字体。现在正文只有一档 14px，层次交给颜色（@muted）和字重。
    """
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setFont(ui_font(14, 400))
    theme.style_widget(
        label,
        f"color:{'@muted' if muted else '@ink'}; font-size:14px; font-weight:400;")
    return label


def field_label(text=""):
    """表单字段标题：同字号、Medium 字重、比说明文字深一档。

    参考稿的标题是"实心但不抢眼"的灰，靠字重和颜色分层——一加粗整张表单
    就开始像老式对话框。字重必须写进样式表：`QWidget` 那条全局规则把
    `font-weight:400` 压给了所有子控件，光 `setFont` 是压不过去的。
    """
    label = QLabel(text)
    label.setObjectName("settingsFieldLabel")
    label.setProperty("settingsWeight", 500)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setFont(ui_font(14, 500))
    theme.style_widget(label, "color:@ink_soft; font-size:14px; font-weight:500;")
    return label


def section_label(text=""):
    """表单里的小节标题（高级配置 / 输入 / 输出）：比字段标题再大一档。"""
    label = QLabel(text)
    label.setObjectName("settingsSectionLabel")
    label.setProperty("settingsWeight", 500)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setFont(ui_font(15, 500))
    theme.style_widget(label, "color:@ink; font-size:15px; font-weight:500;")
    return label


def divider():
    """分组之间的 1px 分隔线：靠留白和一条细线分节，比堆间距干净。"""
    line = QFrame()
    line.setObjectName("providerDivider")
    line.setFixedHeight(1)
    line.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    return line


# 反馈底条（方案的"结果/错误反馈"升级）：成功绿底绿字、失败红底红字、
# 其余保持素色。状态由消息文本自动判别——既有调用点只管 setText，不必逐处改写。
_FEEDBACK_TEMPLATE = (
    'QLabel { font-size:13px; }'
    'QLabel[feedbackState="ok"] { background:@positive_soft; color:@positive;'
    ' border-radius:8px; padding:5px 10px; }'
    'QLabel[feedbackState="fail"] { background:@danger_soft; color:@danger;'
    ' border-radius:8px; padding:5px 10px; }'
    'QLabel[feedbackState="warn"] { background:@warning_soft; color:@warning;'
    ' border-radius:8px; padding:5px 10px; }'
    'QLabel[feedbackState="info"] { background:transparent; color:@muted;'
    ' border-radius:8px; padding:5px 10px; }'
)
_OK_MARKERS = ('成功', '获取到')
_FAIL_MARKERS = ('失败', '无法', '请', '不在可用列表', '已存在', '已改变', '不支持',
                 '至少要保留', '无效', '尚未保存', '不可写')
# 否定式的"成功"：文案里常常既有「成功」又有坏消息（"未找到最近成功生成图片的
# 记录"），按关键词判色会把它染成绿色成功条。这类开头一律先按失败处理。
_NEGATED_OPENERS = ('未找到', '未获取到', '无法', '尚未', '不可')


def _feedback_state(text) -> str:
    text = str(text)
    if text.lstrip().startswith(_NEGATED_OPENERS):
        return 'fail'
    if any(marker in text for marker in _OK_MARKERS):
        return 'ok'
    if any(marker in text for marker in _FAIL_MARKERS):
        return 'fail'
    return 'info'


def _fade_in(widget, *, duration=180):
    """反馈条出现的 180ms 淡入：只动透明度，几何布局纹丝不动。"""
    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)
    animation = QPropertyAnimation(effect, b'opacity', widget)
    animation.setDuration(duration)
    animation.setStartValue(0.0)
    animation.setEndValue(1.0)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.start()


class FeedbackLabel(QLabel):
    """Reserve no layout space until an operation has feedback to show."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self._state = 'info'
        self.setProperty('feedbackState', 'info')
        theme.style_widget(self, _FEEDBACK_TEMPLATE)
        self.hide()

    def set_state(self, state, text):
        """按显式状态（ok / fail / warn / info）写入反馈文本；状态变化时淡入。

        `warn` 是"没成功，但也不是错了"：服务连上了却没有可复用的工作流就属于
        这一类——用户要做的是导一张工作流，而不是去查防火墙。
        """
        if state not in {'ok', 'fail', 'warn', 'info'}:
            state = 'info'
        changed = state != self._state
        self._state = state
        if self.property('feedbackState') != state:
            self.setProperty('feedbackState', state)
            self.style().unpolish(self)
            self.style().polish(self)
        super().setText(text)
        self.setVisible(bool(text))
        if changed and text and self.isVisible():
            _fade_in(self)

    def setText(self, text):
        self.set_state(_feedback_state(text), text)

    def clear(self):
        self.set_state('info', '')


def play_entry(widget, *, duration=260, rise=10):
    """行内编辑器的入场动效：淡入 + 上浮（方案弹窗入场的等价实现）。

    面板位置归布局所有，动画把 pos 从 +rise 拉回原位、结束时精确复位；
    透明度特效用完即卸，不让整块表单长期走离屏渲染。
    """
    if widget is None or not widget.isVisible():
        return
    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)
    fade = QPropertyAnimation(effect, b'opacity', widget)
    fade.setDuration(duration)
    fade.setStartValue(0.0)
    fade.setEndValue(1.0)
    fade.setEasingCurve(QEasingCurve.Type.OutCubic)
    end = widget.pos()
    slide = QPropertyAnimation(widget, b'pos', widget)
    slide.setDuration(duration)
    slide.setStartValue(QPoint(end.x(), end.y() + rise))
    slide.setEndValue(end)
    slide.setEasingCurve(QEasingCurve.Type.OutCubic)

    def finish():
        fade.stop()
        slide.stop()
        from shiboken6 import isValid
        if isValid(widget) and widget.graphicsEffect() is effect:
            widget.setGraphicsEffect(None)
    fade.finished.connect(finish)
    slide.finished.connect(finish)
    fade.start()
    slide.start()


# 表单里一次显隐要往上跳好几层布局（表单 panel → 面板壳 → 编辑器槽 → 页面列 →
# 滚动画布）。一轮事件循环只推进一层，所以这里多跑几轮把它走完。
_LAYOUT_SETTLE_PASSES = 4


def settle_layout(widget=None):
    """把排队的重排立刻跑完，别让下一帧画到"半成品"。"""
    if widget is not None:
        if not widget.isVisible():
            return
        from codepulse.desktop.theme import desktop_ui as ui
        ui.settle_disclosure_layout(widget)
        return
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    for _ in range(_LAYOUT_SETTLE_PASSES):
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)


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
        self.setMinimumHeight(self.box.minimumSize().height())
        super().resizeEvent(event)


# Token 上限的快捷档位。数值都是常用的整档，用户点一下就填进上面的输入框，
# 免得手动换算 128K 到底是 131072 还是 128000。
# 前四档是 2 的幂（256K = 262144）；300K / 512K 是中转站按「30 万 / 51.2 万 tokens」
# 整千报出来的整数档，写成 300000 / 512000 才和圆环弹窗上的 300.0k / 512.0k 分母一致，
# 别改成 307200 / 524288。
TOKEN_PRESETS_INPUT: tuple[int, ...] = (32_768, 65_536, 131_072, 262_144, 300_000, 512_000)
TOKEN_PRESETS_OUTPUT: tuple[int, ...] = (8_192, 16_384, 32_768, 65_536)


def preset_label(value: int) -> str:
    """档位按钮的文字：2 的幂档位按 1024 写（256K），整千档位按 1000 写（300K / 512K）。

    注意不能用 ``value % 1024 == 0`` 判断 2 的幂：``512_000 == 500 * 1024``
    也能被 1024 整除，会错误显示成 ``500K``。
    """
    value = int(value)
    if value >= 1024 and (value & (value - 1)) == 0:
        return f'{value // 1024}K'
    return f'{value // 1000}K'


class TokenPresets(QWidget):
    """Token 上限的预设档位按钮。"""

    def __init__(self, values, on_pick, parent=None):
        super().__init__(parent)
        self.setObjectName('providerTokenPresets')
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        for value in values:
            chip = QPushButton(preset_label(value))
            chip.setObjectName('providerTokenPreset')
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setMinimumHeight(26)
            chip.setToolTip(f'设为 {value:,} tokens')
            chip.clicked.connect(lambda _checked=False, target=value: on_pick(target))
            row.addWidget(chip)
        row.addStretch()


def finish_qthread_before_quit(thread: QThread, *, timeout_ms: int = 1500) -> None:
    """Wait briefly for a background QThread on quit, then detach if still blocked."""
    if not isValid(thread) or not thread.isRunning():
        return
    thread.requestInterruption()
    if not thread.wait(max(0, int(timeout_ms))):
        thread.blockSignals(True)
        thread.setParent(None)


class CatalogThread(QThread):
    result = Signal(object, str)

    def __init__(self, config, parent):
        super().__init__(parent)
        self.config = config

    def run(self):
        from codepulse.llm.catalog import list_provider_models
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

    def __init__(self, parent, *, existing, editing=(), credential=None, on_save, on_cancel,
                 deferred=False):
        self.existing = existing
        self.entries = list(editing)
        self.editing = self.entries[0] if self.entries else None
        self._preset_key = self.editing.provider if self.editing else ordered_provider_keys()[0]
        self._probe = None
        self._fetch_job = None
        self._on_save, self._on_cancel = on_save, on_cancel
        # 弹窗模式：改动先留在表单里，用户点「保存」才落盘。
        # 行内模式（即改即存）保留给老调用点：那边没有「保存」按钮可点。
        self._deferred = deferred
        self._selected_models = [cfg.model for cfg in self.entries]
        # 每个模型自己的显示名（空 = 按 ID 推断）。只存用户真改过的，
        # 落盘时才不会给每个模型都灌一条推导出来的名字。
        self._model_labels = {cfg.model: cfg.model_label for cfg in self.entries if cfg.model_label}
        # 每个模型自己的上下文窗口与输出上限（文本形式，落盘前才校验）。
        # 连接级摆一个输入框只能把整条连接抹成同一个值——同一家供应商的
        # flash / pro 窗口本来就不同，所以这两项跟着模型走。
        self._model_meta: dict[str, dict] = {}
        # 模型行展开区里的输入框（重新渲染时整体重建，测试与取值都从这里拿）。
        self._capacity_fields: dict[tuple[str, str], QLineEdit] = {}
        self._connection_drafts = {}
        # 用户手动改过的能力项（'tool_use' → True/False）。空表示没动过，
        # 能力仍按模型推断。
        self._capability_overrides: dict[str, bool] = {}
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
        # 弹窗里的表单铺满滚动区，不要卡片底色和边框；行内模式保留卡片外观。
        self.panel.setProperty('providerForm', 'dialog' if deferred else 'inline')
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
        self._remember_connection()
        self._update_save()

    def _build_inline(self):
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(18)

        # ── 提供商 ───────────────────────────────────────────
        # 提供商是一个可搜索的分组下拉：目录里有二十多家，翻列表不如搜。
        # 「自定义」是列表的最后一项，选中它才展开手填端点的那张表单。
        self._preset_group = QWidget()
        preset_box = QVBoxLayout(self._preset_group)
        preset_box.setContentsMargins(0, 0, 0, 0)
        preset_box.setSpacing(7)
        preset_box.addWidget(field_label("提供商"))
        self._preset = AnimatedComboBox()
        self._preset.setObjectName("providerCatalog")
        self._preset.setMinimumWidth(0)
        self._preset.setMaximumWidth(380)
        # 弹层自带搜索框：提供商数量多，弹层里能搜才不用滚。
        self._preset.setProperty("popupSearch", True)
        self._preset.setIconSize(QSize(18, 18))
        self._fill_preset_choices()
        preset_box.addWidget(self._preset)
        layout.addWidget(self._preset_group)
        self._preset.currentIndexChanged.connect(self._change_preset)
        # 分段控件（第三方 / 自定义）自己表达"要不要选提供商"，由面板设成
        # False 时这一行整块收起，表单里不再多问一遍"你选哪家"。
        self._preset_visible = None

        self._id = QLineEdit()
        self._id.setObjectName("providerId")
        self._id.setPlaceholderText("留空自动生成，如 acme-gateway")
        self._id.setToolTip("连接标识（留空自动按地址生成）")
        self._id_group = self._field(layout, "Provider ID（可选）", self._id)
        self._display_name = QLineEdit()
        self._display_name.setObjectName("providerDisplayName")
        self._display_name.setPlaceholderText("显示名称")
        self._name_group = self._field(layout, "显示名称", self._display_name)
        self._base_url = QLineEdit()
        self._base_url.setObjectName("modelBaseUrl")
        self._base_url.setPlaceholderText("https://gateway.example/v1")
        self._base_group = self._field(None, "API 地址", self._base_url)
        self._protocol = AnimatedComboBox()
        self._protocol.setObjectName("modelProtocol")
        self._protocol.setMinimumWidth(0)
        self._protocol.setMaximumWidth(360)
        for value, _title in PROTOCOL_CHOICES:
            self._protocol.addItem({"openai-compat": "OpenAI Chat Completions",
                                    "openai": "OpenAI Responses",
                                    "anthropic": "Anthropic Messages"}[value], value)
        self._protocol_group = self._field(None, "API 协议", self._protocol)
        # 地址与协议收在「自定义设置」里：目录供应商用官方端点，这一块平时
        # 不需要露脸；要指向中转站时点开就行（参考稿也是这么收的）。
        self._endpoint_group = QWidget()
        endpoint_box = QVBoxLayout(self._endpoint_group)
        endpoint_box.setContentsMargins(0, 0, 0, 0)
        endpoint_box.setSpacing(16)
        endpoint_box.addWidget(self._base_group)
        endpoint_box.addWidget(self._protocol_group)
        self._custom_toggle = QPushButton("自定义设置")
        self._custom_toggle.setObjectName("providerSectionToggle")
        self._custom_toggle.setCheckable(True)
        self._custom_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._custom_toggle.setAccessibleName("展开自定义设置")
        self._custom_toggle.toggled.connect(self._toggle_custom_section)

        self._api_key = QLineEdit()
        self._api_key.setObjectName("modelApiKey")
        # 只换密码掩码字符，**不换字体族**：整格换成等宽字体后，占位提示里的
        # 中文会掉进等宽字体的 CJK 回退，同一张表单里出现两套字形。
        # 掩码圆点在 CJK 正文字体里偏大，用 U+2022 的小圆点代替。
        self._api_key.setStyleSheet('QLineEdit { lineedit-password-character: 8226; }')
        self._api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key.setMinimumWidth(0)
        self._api_key.setMinimumHeight(38)
        key_row = QWidget()
        keys = QHBoxLayout(key_row)
        keys.setContentsMargins(0, 0, 0, 0)
        keys.setSpacing(8)
        keys.addWidget(self._api_key, 1)
        self._reveal_key = QPushButton("显示")
        self._reveal_key.setObjectName("providerRevealKey")
        self._reveal_key.setCheckable(True)
        self._reveal_key.setFixedSize(64, 38)
        self._reveal_key.setAccessibleName('显示 API 密钥')
        self._reveal_key.setToolTip('显示密钥')
        self._reveal_key.toggled.connect(self._toggle_key_visibility)
        keys.addWidget(self._reveal_key)
        self._test_button = action("测试连接", self._test_connection)
        self._test_button.setObjectName("providerTestConnection")
        self._test_button.setMinimumHeight(38)
        self._test_button.setToolTip("测试连接")
        keys.addWidget(self._test_button)
        self._key_group = self._field(layout, "API 密钥", key_row)
        # 环境变量提示直接写在密钥框下面：藏进 tooltip 的话，用户只会看到
        # 一个空框，然后去猜为什么连不上。
        self._key_hint = note("")
        self._key_hint.setObjectName("providerKeyHint")
        self._key_group.layout().addWidget(self._key_hint)

        # 不校验密钥的端点（Ollama / 自托管 / 回环地址）不摆一个空输入框让人困惑，
        # 直接说明"不用填"——这比放一个永远留空的密码框清楚得多。
        self._no_key_group = QWidget()
        no_key_box = QVBoxLayout(self._no_key_group)
        no_key_box.setContentsMargins(0, 0, 0, 0)
        no_key_box.setSpacing(8)
        no_key_box.addWidget(field_label("API 密钥"))
        self._no_key_note = note("该端点不校验密钥，无需填写。")
        no_key_box.addWidget(self._no_key_note)
        layout.addWidget(self._no_key_group)
        self._no_key_group.hide()

        # ── 自定义设置（地址 / 协议）─────────────────────────
        layout.addWidget(divider())
        toggle_row = QHBoxLayout()
        toggle_row.setContentsMargins(0, 0, 0, 0)
        toggle_row.addWidget(self._custom_toggle)
        toggle_row.addStretch()
        layout.addLayout(toggle_row)
        layout.addWidget(self._endpoint_group)

        # ── 模型目录 ─────────────────────────────────────────
        layout.addWidget(divider())
        catalog_heading = QHBoxLayout()
        catalog_heading.setSpacing(10)
        catalog_heading.addWidget(field_label("模型目录"))
        catalog_heading.addStretch()
        # 只有「获取可用模型」一条入口：目录里没有候选时它照样能开选择器，
        # 旁边再摆一条「恢复默认模型」只会让这一行显得拥挤。
        self._fetch = QPushButton("获取可用模型")
        self._fetch.setObjectName("providerLink")
        self._fetch.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fetch.setToolTip("获取模型")
        self._fetch.clicked.connect(self._fetch_models)
        catalog_heading.addWidget(self._fetch)
        layout.addLayout(catalog_heading)
        # 目录状态行：正在用默认候选 / 已自定义 / 已获取 N 个。
        self._catalog_state = note("正在使用适配器默认模型")
        self._catalog_state.setObjectName("providerCatalogState")
        layout.addWidget(self._catalog_state)
        self._catalog_hint = FeedbackLabel()
        layout.addWidget(self._catalog_hint)
        # 空目录用一块虚线占位撑住这段的高度：空着的时候也得让人看懂
        # "现在模型选择器里什么都没有，但目录外的 ID 照样能发"。
        self._catalog_empty = QLabel("目录为空；目录外 ID 仍可直接发送。")
        self._catalog_empty.setObjectName("providerCatalogEmpty")
        self._catalog_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._catalog_empty.setWordWrap(True)
        self._catalog_empty.setMinimumHeight(52)
        layout.addWidget(self._catalog_empty)
        self._models = QWidget()
        self._models.setObjectName("providerModels")
        self._models_layout = QVBoxLayout(self._models)
        self._models_layout.setContentsMargins(0, 0, 0, 0)
        self._models_layout.setSpacing(8)
        layout.addWidget(self._models)
        add = QHBoxLayout()
        add.setSpacing(10)
        self._model = AnimatedComboBox()
        self._model.setObjectName("modelId")
        self._model.setProperty("modelCatalogue", True)
        self._model.setEditable(True)
        # 行内补全（QCompleter，前缀匹配）会和弹层里的实时过滤打架：输一个 `q`
        # 它就把整串模型名补上并选中后半截，过滤词立刻变成完整模型名。
        # 搜索统一由 ComboPopup 负责，这里关掉补全。
        self._model.setCompleter(None)
        # 手敲的模型名不能自动混进候选列表：只有 _add_model 校验通过才算数。
        self._model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._model.setMinimumWidth(0)
        self._model.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._model.lineEdit().setPlaceholderText("搜索模型名称，或输入模型 ID")
        self._model.lineEdit().setClearButtonEnabled(True)
        self._model.lineEdit().textEdited.connect(self._open_model_search)
        # 换模型 → 能力位跟着模型目录重算（方案里的 J(modelId) 联动）。
        self._model.lineEdit().textEdited.connect(lambda *_: self._sync_capability_display())
        self._model.currentIndexChanged.connect(lambda *_: self._sync_capability_display())
        self._model.lineEdit().returnPressed.connect(self._add_model)
        add.addWidget(self._model, 1)
        self._add_model_button = action("＋ 添加模型", self._add_model)
        self._add_model_button.setObjectName("providerAddModel")
        self._add_model_button.setMinimumHeight(38)
        add.addWidget(self._add_model_button)
        layout.addLayout(add)

        # ── 高级配置：常驻 ───────────────────────────────────
        # 能力位默认按模型自动推断，开关只是把推断结果摆出来给人看；用户动了
        # 才写进配置（见 `_advanced_changed`）。所以这里不再折叠——藏起来的话，
        # 用户根本不知道自己能不能开思考模式。
        self._advanced_holder = QWidget()
        self._advanced_holder.setObjectName("providerAdvancedPanel")
        self._advanced_layout = QVBoxLayout(self._advanced_holder)
        self._advanced_layout.setContentsMargins(0, 0, 0, 0)
        self._advanced_layout.setSpacing(14)
        self._advanced_divider = divider()
        layout.addWidget(self._advanced_divider)
        layout.addWidget(self._advanced_holder)
        self._advanced_built = False
        self._advanced_snapshot = None
        self._build_advanced()

        # AnimatedComboBox 在构造时给自己装了一条空样式表（为了藏掉原生箭头），
        # 这条"自己的"样式表会盖住祖先的字段底色。面板是浅灰底，这里给三个
        # 下拉补回白底——只声明底色和边框色，其余仍走祖先那条规则。
        # 注意 token 名：这里走的是主题 token（@canvas），不是设置页调色板的
        # @panel（`css()` 不认识 @panel，写错会整条规则失效）。
        for combo in (self._preset, self._protocol, self._model):
            theme.style_widget(combo, "QComboBox { background:@canvas; border-color:@border_strong; }")

        self._status = FeedbackLabel()
        self._status.setObjectName("providerEditorStatus")
        layout.addWidget(self._status)
        for field in (self._id, self._display_name, self._api_key, self._base_url):
            field.textChanged.connect(self._update_save)
            field.textChanged.connect(lambda *_: self._queue_save(500))
            if not self._deferred:
                # 行内模式即改即存：失焦就把草稿冲掉。弹窗模式不接——
                # 「保存」之前表单里的任何东西都不能提前落盘。
                field.editingFinished.connect(self.flush_pending)
        for field in (self._api_key, self._base_url):
            field.textChanged.connect(self._invalidate_catalog)
        # 地址一变，"要不要密钥"的答案就可能变（自定义端点填回环地址时免密钥）。
        self._base_url.textChanged.connect(self._apply_key_mode)
        self._protocol.currentIndexChanged.connect(self._invalidate_catalog)
        self._api_key.textChanged.connect(self._credential_hint)
        self._protocol.currentIndexChanged.connect(lambda *_: self._queue_save())

    def _field(self, layout, title, control, hint=""):
        group = QWidget()
        box = QVBoxLayout(group)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)
        box.addWidget(field_label(title))
        if isinstance(control, (QLineEdit, AnimatedComboBox)):
            control.setMinimumHeight(38)
        box.addWidget(control)
        if hint:
            box.addWidget(note(hint))
        # layout 为 None 表示调用方自己决定这块放在哪（例如塞进折叠区）。
        if layout is not None:
            layout.addWidget(group)
        return group

    # ── 分组下拉 ──────────────────────────────────────────

    def _fill_preset_choices(self):
        """分组填充供应商下拉。

        组标题是**不可选**条目（`AccessibleDescriptionRole='group'`）：Qt 的下拉
        没有原生分组，用禁用项当标题最省事，也不破坏键盘导航——上下键会自动跳过
        不可选项，用户不会"选到组名上"。
        """
        self._preset.clear()
        self._preset.setIconSize(QSize(18, 18))
        from codepulse.desktop.settings.desktop_model_icons import provider_pixmap
        for _group, label, keys in grouped_provider_keys():
            self._preset.addItem(label, None)
            index = self._preset.count() - 1
            self._preset.setItemData(index, 'group', Qt.ItemDataRole.AccessibleDescriptionRole)
            item = self._preset.model().item(index)
            if item is not None:
                item.setEnabled(False)
            for key in keys:
                self._preset.addItem(PROVIDERS[key].label, key)
                pixmap = provider_pixmap(key, 18, self._preset.devicePixelRatioF())
                if pixmap is not None:
                    self._preset.setItemData(self._preset.count() - 1, pixmap,
                                             Qt.ItemDataRole.DecorationRole)
        # 「其他」组：自定义接入（手填端点与密钥）。
        self._preset.addItem('其他', None)
        index = self._preset.count() - 1
        self._preset.setItemData(index, 'group', Qt.ItemDataRole.AccessibleDescriptionRole)
        item = self._preset.model().item(index)
        if item is not None:
            item.setEnabled(False)
        self._preset.addItem('自定义', CUSTOM_PROVIDER_KEY)

    def _preset_key_at(self, index) -> str:
        """下拉下标 → provider key；落在组标题上时返回空串（= 自定义模式）。"""
        if index is None or index < 0:
            return ""
        value = self._preset.itemData(int(index))
        return str(value) if value else ""

    def _preset_index(self, key: str) -> int:
        """provider key → 下拉下标；找不到时落到第一个**可选**项。

        `findData` 找不到返回 -1，直接 `max(0, …)` 会落到组标题上，而下拉框会
        把组名当成选中项显示——看起来像选了"常用模型服务"这家供应商。
        """
        target = CUSTOM_PROVIDER_KEY if not key else key
        index = self._preset.findData(target)
        if index >= 0 and self._preset.itemData(index):
            return index
        for candidate in range(self._preset.count()):
            if self._preset.itemData(candidate):
                return candidate
        return -1

    # ── 高级设置 ──────────────────────────────────────────

    def _show_capabilities(self) -> bool:
        """能力位是否由用户勾选（`save_policy=manual` 的那几家）。"""
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        return preset.show_capabilities_in_form if preset is not None else True

    def _advanced_available(self) -> bool:
        """高级区有东西可配才露脸。

        目录供应商的能力位、推理档位与协议开关全都藏起来了，只剩一个标题和
        一句"去别处改"的空段，比整块不显示更让人困惑；窗口与上限也已经跟着
        每个模型走了（见 `_model_row` 展开区）。
        """
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        if preset is None:
            return True
        return preset.advanced_config_mode != "hidden" and preset.show_capabilities_in_form

    def _toggle_advanced(self):
        """高级配置常驻显示，这里只保留一个显隐开关给目录里 `hidden` 的供应商。"""
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self.panel):
            self._advanced_holder.setVisible(self._advanced_available())
            self._advanced_divider.setVisible(self._advanced_available())

    def _build_advanced(self):
        """高级配置：能力开关、推理档位、自定义协议。

        常驻显示（不再是折叠区）：能力位默认按模型自动推断，开关只是把推断结果
        摆出来给人看；用户动了才写进配置（见 `_advanced_changed`）。
        窗口与上限不在这里，它们跟着每个模型走（见 `_model_row` 展开区）。
        """
        layout = self._advanced_layout
        editing = self.editing
        layout.addWidget(section_label("高级配置"))

        # 能力开关：工具调用 / 图片输入 / 思考模式。
        # 这三项是"能不能"的开关，其余能力（提示缓存、JSON 模式、流式）仍由协议
        # 推断，不占界面。只有自定义接入才摆出来（目录驱动的能力自动灌入）。
        self._capability_boxes = []
        self._capability_row = AdaptiveRow(threshold=280)
        for name, label in (("tool_use", "工具调用"), ("vision", "图片输入"), ("thinking", "思考模式")):
            box = QCheckBox(label)
            box.setObjectName("providerCapability")
            box.setProperty("capability", name)
            self._capability_row.box.addWidget(box)
            self._capability_boxes.append(box)
        self._capability_row.box.addStretch()
        layout.addWidget(self._capability_row)

        # 推理档位：目录认不出的模型（自建网关、中转站私有型号）本来一档都选不了，
        # 这里让用户直接声明"这个模型支持哪几档"。
        declared = tuple(getattr(editing, "reasoning_efforts", ()) or ())
        self._effort_boxes = []
        self._effort_row = AdaptiveRow(threshold=280)
        for level in REASONING_LEVELS:
            box = QCheckBox(REASONING_TITLES.get(level, level))
            box.setObjectName("providerReasoningEffort")
            box.setProperty("effort", level)
            box.setChecked(level in declared)
            self._effort_boxes.append(box)
            self._effort_row.box.addWidget(box)
        self._effort_row.box.addStretch()
        layout.addWidget(self._effort_row)

        self._custom_protocol = QCheckBox("自定义协议")
        self._custom_protocol.setObjectName("providerCustomProtocol")
        self._custom_protocol.setToolTip("保留完整地址")
        self._custom_protocol.setChecked(bool(getattr(editing, "use_custom_protocol", False)))
        layout.addWidget(self._custom_protocol)

        # 上下文窗口与输出上限**不在这里**：同一个连接上的模型各有各的窗口，
        # 摆一个"连接级"的输入框只能把整条连接抹成同一个值。它们跟着每个模型
        # 走，见 `_model_row` 展开区（DeepSeek Harness 也是这么分的）。

        self._advanced_built = True
        self._advanced_snapshot = self._advanced_state()
        for box in self._capability_boxes:
            # sender() 在这里用不了：ProviderEditor 不是 QObject，闭包把开关
            # 自己带进来最稳。
            box.toggled.connect(lambda checked, target=box: self._capability_toggled(target, checked))
        for box in (*self._effort_boxes, self._custom_protocol):
            box.toggled.connect(self._advanced_changed_signal)
        self._sync_capability_display()

    # ── 能力开关 ──────────────────────────────────────────

    def _resolved_capabilities(self) -> frozenset:
        """当前模型的推断能力（不含用户的手动覆盖）。"""
        model = self._selected_models[0] if self._selected_models else self._model.currentText().strip()
        if not model:
            return frozenset()
        return resolve_capabilities(self._current_protocol(), provider=self._preset_key, model=model)

    def _sync_capability_display(self):
        """按当前模型刷新能力开关的显示状态。

        能力是**推断**出来的：模型换了，推断结果就跟着换。开关只是把推断结果
        摆出来给人看，所以刷新显示时不能动快照——否则"模型换了"会被当成
        "用户动过开关"，把推断结果固化成显式配置。
        """
        if not self._advanced_built:
            return
        caps = self._resolved_capabilities()
        for box in self._capability_boxes:
            name = box.property('capability')
            on = bool(self._capability_overrides.get(name, name in caps))
            box.blockSignals(True)
            box.setChecked(on)
            box.blockSignals(False)
        self._sync_effort_visibility()

    def _sync_effort_visibility(self, *_):
        """推理档位只在「自定义接入 + 勾了思考模式」时才有意义。"""
        if not self._advanced_built:
            return
        thinking = next((box for box in self._capability_boxes
                         if box.property('capability') == 'thinking'), None)
        on = thinking is not None and thinking.isChecked()
        self._effort_row.setVisible(bool(on) and self._show_capabilities())

    def _capability_toggled(self, box, checked):
        """用户手动改了能力开关：记成显式覆盖。

        覆盖是**按能力项**记的，不是整份替换：连接里每个模型的能力本来就可能
        不同（同一个供应商的 flash 支持图片、pro 不支持），用户只想关掉其中一项。
        """
        self._capability_overrides[box.property('capability')] = bool(checked)
        self._sync_effort_visibility()
        self._advanced_changed_signal()

    def _advanced_changed_signal(self, *_):
        self._update_save()
        self._queue_save(500)

    def _advanced_state(self):
        """高级区当前值（未构建时为 None）。

        能力开关与每个模型的窗口/上限都不在里面：前者是推断出来的派生值
        （见 `_capability_overrides`），后者按模型存在 `_model_meta`。
        """
        if not self._advanced_built:
            return None
        return (
            frozenset(box.property("effort") for box in self._effort_boxes if box.isChecked()),
            self._custom_protocol.isChecked(),
        )

    def _advanced_changed(self) -> bool:
        """用户是否真的动过高级区。

        没动过就一个字段都不写：否则"编辑连接"会把整条连接上的模型
        一律灌上同一份 reasoning_efforts。
        """
        state = self._advanced_state()
        if state is None or self._advanced_snapshot is None:
            return False
        return state != self._advanced_snapshot or bool(self._capability_overrides)

    def _advanced_values(self) -> dict:
        """只写用户真正改过的字段（逐字段比较，别顺手清空别的）。"""
        state = self._advanced_state()
        snapshot = self._advanced_snapshot
        if state is None or snapshot is None:
            return {}
        values = {}
        if state[0] != snapshot[0]:
            values["reasoning_efforts"] = tuple(level for level in REASONING_LEVELS if level in state[0])
        if state[1] != snapshot[1]:
            values["use_custom_protocol"] = state[1]
        return values

    def _capability_overrides_for(self, capabilities: frozenset) -> frozenset:
        """把用户的手动覆盖叠到某个模型的推断能力上。"""
        caps = set(capabilities)
        for name, on in self._capability_overrides.items():
            if on:
                caps.add(name)
            else:
                caps.discard(name)
        return frozenset(caps)

    @staticmethod
    def _token_limit(text, title):
        text = str(text or "").strip()
        if not text:
            return None
        if not text.isdigit() or int(text) <= 0:
            raise ConfigError(f"{title}必须是正整数（留空表示按模型自动推断）。")
        value = int(text)
        if value > 10_000_000:
            raise ConfigError(f"{title}不能超过 10000000（留空表示按模型自动推断）。")
        return value

    def _apply_advanced_state(self, state):
        if state is None or not self._advanced_built:
            return
        efforts, custom = state
        for box in self._effort_boxes:
            box.blockSignals(True)
            box.setChecked(box.property("effort") in efforts)
            box.blockSignals(False)
        self._custom_protocol.blockSignals(True)
        self._custom_protocol.setChecked(bool(custom))
        self._custom_protocol.blockSignals(False)
        self._advanced_snapshot = self._advanced_state()
        self._sync_capability_display()

    def _reset_advanced(self, preset):
        """换供应商时把高级区清成该供应商的默认值。"""
        if not self._advanced_built:
            return
        self._capability_overrides.clear()
        self._apply_advanced_state((frozenset(), False))

    def _test_connection(self):
        """用当前表单里的地址与密钥发一次真实请求。

        不要求先点「＋ 添加模型」或手填 Provider ID：填完密钥/地址即可直接验证连通性。
        """
        if self._probe and self._probe.isRunning():
            return
        model = self._model.currentText().strip()
        if not model:
            model = self._selected_models[0] if self._selected_models else ""
        if not model:
            preset = resolve_provider(self._preset_key) if self._preset_key else None
            if preset is not None:
                defaults = suggested_models(preset.key)
                if defaults:
                    model = defaults[0]
        if not model:
            self._status.setText("请先填写模型名称，再测试连接。")
            return
        try:
            config = self._collect_probe_config(model)
        except (ConfigError, ValueError) as exc:
            self._status.setText(str(exc))
            return
        self._start_probe(config, model)

    def _collect_probe_config(self, model: str) -> ProviderConfig:
        """基于当前表单字段构造单次连通性探测配置，不强依赖已添加模型或 Provider ID。"""
        self._validate_endpoint()
        previous = self._model.currentText()
        self._model.blockSignals(True)
        try:
            self._model.setCurrentText(model)
            config = self._collect_model()
        finally:
            self._model.setCurrentText(previous)
            self._model.blockSignals(False)
        if self.editing is not None and self.editing.headers:
            config = replace(config, headers=dict(self.editing.headers))
        return config

    def _apply_endpoint_mode(self, preset):
        """`endpoint_mode=readonly` 的官方网关不允许改地址。

        方案里接口地址只对 `editable` 的供应商可填；只读的那些干脆不摆输入框，
        改把地址挂到供应商下拉的 tooltip 上——省一个改不动的框。
        """
        readonly = preset is not None and preset.endpoint_mode == "readonly"
        self._base_url.setReadOnly(readonly)
        self._base_group.setVisible(not readonly)
        if readonly and preset is not None and preset.base_url:
            self._base_url.setToolTip(preset.base_url)
            self._preset.setToolTip(preset.base_url)
        else:
            self._base_url.setToolTip("API 地址")
            self._preset.setToolTip("")

    def _sync_custom_section(self, preset):
        """「自定义设置」默认收起：目录供应商用官方端点，这一块平时不用露脸。

        自定义接入（没有目录预设）或地址已经偏离官方端点时自动展开——
        编辑一条改过地址的连接，不该让人先去点开才发现自己填的地址在哪。
        """
        if not hasattr(self, "_custom_toggle"):
            return
        default_url = ((preset.base_url or "") if preset is not None else "").rstrip("/")
        current = self._base_url.text().strip().rstrip("/")
        expanded = preset is None or (bool(current) and current != default_url)
        self._custom_toggle.blockSignals(True)
        self._custom_toggle.setChecked(expanded)
        self._custom_toggle.blockSignals(False)
        self._apply_custom_section(expanded)

    def _toggle_custom_section(self, checked):
        self._apply_custom_section(bool(checked))

    def _apply_custom_section(self, expanded):
        from codepulse.desktop.theme import desktop_ui as ui
        from codepulse.glass.surface import permission_icon
        with ui.disclosure_batch(self.panel):
            self._endpoint_group.setVisible(bool(expanded))
            self._custom_toggle.setIcon(QIcon(permission_icon(
                "chevron-down" if expanded else "chevron-right",
                theme.token("muted"), 14, dpr=self.panel.devicePixelRatioF())))
            self._custom_toggle.setIconSize(QSize(14, 14))
            self._custom_toggle.setAccessibleName(
                "收起自定义设置" if expanded else "展开自定义设置")

    def _apply_key_mode(self, *_args):
        """按 `auth_mode` 与地址决定显示密钥框还是"无需密钥"说明。"""
        from codepulse.desktop.theme import desktop_ui as ui
        needed = self._api_key_required()
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        with ui.disclosure_batch(self.panel):
            self._key_group.setVisible(needed)
            self._no_key_group.setVisible(not needed)
            if not needed:
                self._no_key_note.setText(
                    "该端点不校验密钥，无需填写。" if preset is not None
                    else "本地地址（localhost / 127.0.0.1）不校验密钥，无需填写。")

    def _load(self):
        editing = self.editing
        if editing:
            self._id.setText(editing.connection_id or editing.name)
            self._display_name.setText(editing.display_name)
            self._api_key.setText(editing.api_key)
        self._preset.blockSignals(True)
        self._preset.setCurrentIndex(self._preset_index(self._preset_key))
        self._preset.blockSignals(False)
        self._apply_mode()
        if editing:
            self._base_url.setText(editing.base_url or ("https://api.openai.com/v1" if editing.purpose == "image" else ""))
            self._protocol.setCurrentIndex(max(0, self._protocol.findData(editing.protocol)))
        # 地址是"要不要展开自定义设置"的判断依据，必须等它填完再定一次。
        self._sync_custom_section(resolve_provider(self._preset_key) if self._preset_key else None)
        self._render_models()

    def _change_preset(self, *_):
        if not self._ready:
            return
        key = self._preset_key_at(self._preset.currentIndex())
        if not key:
            return  # 组标题只是分隔，不是可选的供应商
        if not self._deferred:
            # 行内模式切供应商前先把上一家的改动落盘；弹窗模式不自动落盘，
            # 否则半张表单会被当成完成品写进配置。
            self.flush_pending()
        self._remember_connection()
        # 「自定义」不是目录条目：它的 provider key 是空串，表单按手填模式渲染。
        self._preset_key = "" if key == CUSTOM_PROVIDER_KEY else key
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
            labels=dict(self._model_labels),
            meta={model: dict(values) for model, values in self._model_meta.items()},
            choices=[self._model.itemText(i) for i in range(self._model.count())],
            catalog=sorted(self._catalog_models), catalog_unavailable=self._catalog_unavailable,
            advanced=self._advanced_state())

    def _restore_connection(self):
        draft = self._connection_drafts.get(self._preset_key)
        if draft is not None:
            self._id.setText(draft['identity'])
            self._display_name.setText(draft['display'])
            self._api_key.setText(draft['key'])
            self._base_url.setText(draft['url'])
            self._protocol.setCurrentIndex(max(0, self._protocol.findData(draft['protocol'])))
            self._selected_models = list(draft['models'])
            self._model_labels = dict(draft.get('labels', {}))
            self._model_meta = {model: dict(values) for model, values in draft.get('meta', {}).items()}
            self._catalog_models = set(draft.get('catalog', ()))
            self._catalog_unavailable = bool(draft.get('catalog_unavailable', False))
            self._apply_advanced_state(draft.get('advanced'))
            self._model.clear()
            self._model.addItems(draft['choices'])
            self._model.setCurrentText(draft['pending'])
            self._sync_custom_section(resolve_provider(self._preset_key) if self._preset_key else None)
            self._render_models()
        self._status.clear()
        self._credential_hint()
        self._update_save()

    def _apply_mode(self, *, reset=False):
        preset = resolve_provider(self._preset_key)
        custom = preset is None
        # 分段控件已经表达了"第三方 / 自定义"，此时不再摆一个"提供商"下拉
        # 让人再选一遍；没有分段控件的旧调用点（`_preset_visible is None`）保持原样。
        self._preset_group.setVisible(self._preset_visible is not False)
        self._id_group.setVisible(custom)
        self._name_group.setVisible(custom)
        self._protocol_group.setVisible(custom)
        self._apply_endpoint_mode(preset)
        if reset:
            self._selected_models = []
            self._model_labels.clear()
            self._model_meta.clear()
            self._api_key.clear()
            self._id.clear()
            self._display_name.setText(preset.label if preset else '')
            self._reset_advanced(preset)
            self._render_models()
        self._protocol.setCurrentIndex(max(0, self._protocol.findData(preset.protocol if preset else 'openai-compat')))
        self._base_url.setText(preset.base_url or '' if preset else '')
        self._catalog_models = set()
        self._catalog_unavailable = False
        self._model.clear()
        if preset:
            self._model.addItems(suggested_models(preset.key))
        self._model.setCurrentIndex(-1)
        self._apply_model_input_mode(preset)
        self._api_key.setPlaceholderText(
            f"留空使用环境变量 {preset.api_key_env}" if preset and preset.api_key_required else
            "本地服务可留空" if preset else "输入你的 API Key")
        self._credential_hint()
        self._apply_key_mode()
        self._advanced_holder.setVisible(self._advanced_available())
        self._advanced_divider.setVisible(self._advanced_available())
        self._sync_custom_section(preset)
        self._sync_capability_rows()
        self._update_save()

    def _sync_capability_rows(self):
        """按目录开关决定能力位与自定义协议开关要不要露脸。

        目录里绝大多数供应商是 `auto_from_model`：能力由模型目录自动灌入，
        用户不需要（也不该）手填，所以不摆勾选框。只有自定义接入
        （`show_capabilities_in_form`）才让用户自己划边界。
        """
        show = self._show_capabilities()
        if self._advanced_built:
            self._capability_row.setVisible(show)
            self._custom_protocol.setVisible(show)
            self._sync_effort_visibility()
        self._sync_capability_display()

    def _apply_model_input_mode(self, preset):
        """`model_input_mode=input` 的供应商不给候选（本地/自建端点没有公共目录）。"""
        if preset is not None and preset.model_input_mode == "input":
            self._model.clear()
            self._model.lineEdit().setPlaceholderText("输入模型 ID")
        else:
            self._model.lineEdit().setPlaceholderText("搜索模型名称，或输入模型 ID")

    def _read_api_key(self):
        typed = _clean_credential_text(self._api_key.text())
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
        self._reveal_key.setToolTip(f'{title}密钥')
        self._credential_hint()

    def _credential_hint(self, *_):
        preset = resolve_provider(self._preset_key)
        env_name = getattr(preset, "api_key_env", "") if preset is not None else ""
        detected = bool(env_name and os.environ.get(env_name, '').strip())
        typed = _clean_credential_text(self._api_key.text())
        if typed:
            state = '明文显示' if self._api_key.echoMode() == QLineEdit.EchoMode.Normal else '已隐藏'
            message = f"{state} · 支持环境变量"
            if (self._api_key_required() and not typed.startswith("$")
                    and typed != "local" and len(typed) < 12):
                hint = f"密钥仅 {len(typed)} 字符，看起来不太像完整 API Key，请确认是否粘贴完整"
                warning = True
            elif self._api_key_required() and not typed.startswith("$") and typed != "local":
                hint = "明文保存在本机配置中，也支持填写 ${环境变量名}"
                warning = False
            else:
                hint, warning = "", False
        elif preset and not preset.api_key_required:
            message = "无需密钥"
            hint, warning = "", False
        elif preset and detected:
            message = f"已检测到 {env_name}"
            hint, warning = f"已检测到 {env_name}，可留空", False
        else:
            message = env_name if preset and env_name else "支持环境变量"
            hint = (f"未检测到 {env_name}，请填写密钥"
                    if preset and preset.api_key_required and env_name else "")
            warning = bool(hint)
        self._api_key.setToolTip(message)
        if hasattr(self, "_key_hint"):
            self._key_hint.setText(hint)
            theme.style_widget(self._key_hint,
                               "font-size:13px; color:" + ("@warning;" if warning else "@muted;"))
            self._key_hint.setVisible(bool(hint))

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

    def _open_model_search(self, text):
        if text.strip() and self._model.count() and self._model._choice_popup is None:
            self._model.showPopup()

    def _add_model(self):
        model = self._model.currentText().strip()
        if not model:
            # 输入框空着就点「添加模型」= 想从候选里挑：直接开多选清单，
            # 省掉"一个一个加"。手敲的 ID 仍然走下面那条直接添加的路径。
            candidates = [self._model.itemText(i) for i in range(self._model.count())]
            if candidates:
                self._pick_from_catalog(candidates)
                return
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
        if not self._deferred:
            self._accept()

    def _remove_model(self, model):
        if len(self._selected_models) == 1 and self._last_saved and not any(
                cfg not in self.entries for cfg in self.existing):
            self._status.setText("至少要保留一个模型。")
            return
        self._selected_models.remove(model)
        self._model_meta.pop(model, None)
        self._empty_removal = not self._selected_models
        self._render_models()
        if not self._deferred and (self._selected_models or self._last_saved):
            self._accept()

    def _render_models(self):
        while self._models_layout.count():
            widget = self._models_layout.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        # 行会被整体重建，旧输入框的 Python 包装随之作废，别留着。
        self._capacity_fields.clear()
        has_models = bool(self._selected_models)
        self._models.setVisible(has_models)
        # 空目录不是"什么都没有"：一块虚线占位说明模型选择器此刻的行为，
        # 比让用户对着"尚未添加模型"猜要清楚，也撑住了这一段的视觉节奏。
        self._catalog_empty.setVisible(not has_models)
        for model in self._selected_models:
            self._models_layout.addWidget(self._model_row(model))
        self._sync_capability_display()
        self._sync_catalog_state()
        self._update_save()
        # 增删一行模型就换一次高度，同「自定义设置」：重排要在本帧走完。
        settle_layout(self.panel)

    def _model_row(self, model):
        """模型目录的一行：模型 ID + 显示名称 + 展开箭头 + 移除。

        两栏都是输入框（和参考稿一致）：左边是真正发出去的模型 ID，右边是
        给人看的名字。右边留空即按 ID 推断，所以改 ID 不会让名字走样。
        """
        from codepulse.glass.surface import permission_icon

        row = QFrame()
        row.setObjectName("providerModelRow")
        outer = QVBoxLayout(row)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(0)

        line = QWidget()
        line.setObjectName("providerModelLine")
        box = QHBoxLayout(line)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)

        ident = QLineEdit(model)
        ident.setObjectName("providerModelId")
        ident.setMinimumHeight(30)
        ident.setPlaceholderText("模型 ID")
        ident.setMinimumWidth(0)
        ident.setToolTip("接口模型 ID")
        ident.editingFinished.connect(lambda field=ident, old=model: self._rename_model(old, field))
        box.addWidget(ident, 5)

        label = QLineEdit(model_selector_labels(self._preset_key, model, self._model_labels.get(model, ''))[1])
        label.setObjectName("providerModelLabel")
        label.setMinimumHeight(30)
        label.setPlaceholderText("显示名称")
        label.setMinimumWidth(0)
        label.setToolTip(label.text() or "显示名称")
        label.textEdited.connect(lambda text, field=label: field.setToolTip(text))
        label.textEdited.connect(lambda text, key=model: self._remember_model_label(key, text))
        box.addWidget(label, 5)

        more = QPushButton()
        more.setObjectName("providerModelMore")
        more.setCheckable(True)
        more.setCursor(Qt.CursorShape.PointingHandCursor)
        more.setFixedSize(26, 26)
        more.setAccessibleName(f"展开 {model} 的更多设置")
        more.setToolTip("更多设置")
        more.setIcon(QIcon(permission_icon(
            "chevron-right", theme.token("muted"), 16, dpr=self.panel.devicePixelRatioF())))
        more.setIconSize(QSize(16, 16))
        box.addWidget(more)

        remove = QPushButton()
        remove.setObjectName("providerModelRemove")
        remove.setFixedSize(26, 26)
        remove.setCursor(Qt.CursorShape.PointingHandCursor)
        remove.setAccessibleName(f"移除 {model}")
        remove.setToolTip("移除")
        remove.setIcon(QIcon(permission_icon(
            "reference-trash", theme.token("danger_ink"), 16,
            dpr=self.panel.devicePixelRatioF())))
        remove.setIconSize(QSize(16, 16))
        remove.clicked.connect(lambda _checked=False, value=model: self._remove_model(value))
        box.addWidget(remove)
        outer.addWidget(line)

        detail = QWidget()
        detail.setObjectName("providerModelDetail")
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(2, 8, 2, 2)
        detail_layout.setSpacing(8)

        # 上下文窗口与输出上限是**模型级**的：同一家供应商的 flash 与 pro
        # 窗口就不一样，连接级摆一个输入框只能把它们抹成同一个值。
        # 留空 = 按模型元数据自动推断，所以默认就填着推断值，用户只在
        # 需要压到中转站的真实上限时才改。
        capacity = self._model_capacity(model)
        cap_box = QVBoxLayout()
        cap_box.setContentsMargins(0, 0, 0, 0)
        cap_box.setSpacing(8)
        for key, title, presets in (
                ("context_window", "上下文窗口", TOKEN_PRESETS_INPUT),
                ("max_output_tokens", "输出上限", TOKEN_PRESETS_OUTPUT)):
            row_group = QVBoxLayout()
            row_group.setContentsMargins(0, 0, 0, 0)
            row_group.setSpacing(4)
            input_line = QHBoxLayout()
            input_line.setContentsMargins(0, 0, 0, 0)
            input_line.setSpacing(8)
            field = QLineEdit(capacity[key])
            field.setObjectName("providerModelCapacity")
            field.setProperty("capacity", key)
            field.setMinimumHeight(30)
            field.setMinimumWidth(0)
            field.setPlaceholderText("按模型自动推断")
            field.setToolTip(title)
            field.textChanged.connect(
                lambda text, name=model, slot=key: self._remember_capacity(name, slot, text))
            self._capacity_fields[(model, key)] = field
            lbl = field_label(title)
            lbl.setMinimumWidth(72)
            input_line.addWidget(lbl)
            input_line.addWidget(field, 1)
            row_group.addLayout(input_line)
            preset_bar = TokenPresets(
                presets, lambda value, name=model, slot=key: self._pick_capacity(name, slot, value))
            row_group.addWidget(preset_bar)
            cap_box.addLayout(row_group)
        detail_layout.addLayout(cap_box)

        cap_row = QHBoxLayout()
        cap_row.setContentsMargins(0, 0, 0, 0)
        cap_row.setSpacing(12)
        cap_row.addWidget(field_label("模型能力"))
        for cap_key, cap_title in (("vision", "图片输入"), ("thinking", "思考模式")):
            box = QCheckBox(cap_title)
            box.setObjectName("providerModelCapability")
            box.setProperty("capability", cap_key)
            box.setChecked(bool(capacity.get(cap_key, False)))
            box.toggled.connect(
                lambda checked, name=model, slot=cap_key: self._remember_model_capability(name, slot, checked))
            cap_row.addWidget(box)
        cap_row.addStretch()
        detail_layout.addLayout(cap_row)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(10)
        foot.addWidget(note(self._model_detail_text(model)), 1)
        test = action("测试连接", lambda _checked=False, value=model: self._probe_model(value))
        test.setObjectName("providerModelTest")
        test.setMinimumHeight(28)
        foot.addWidget(test)
        detail_layout.addLayout(foot)
        detail.hide()
        outer.addWidget(detail)
        more.toggled.connect(lambda checked, box=detail, button=more, name=model:
                             self._toggle_model_detail(checked, box, button, name))
        from codepulse.desktop.settings.desktop_settings_style import bind_crisp_surfaces
        bind_crisp_surfaces(row)
        return row

    # ── 每个模型的容量 ────────────────────────────────────

    def _capacity_baseline(self, model) -> dict:
        """该模型此刻**生效中**的窗口与上限（文本形式，用来判断用户改没改）。

        已保存的模型读配置里的实际值（加载时已按目录预设补全）；还没保存的
        新模型按目录元数据推断，和 `collect_all` 里新模型的默认值同源。
        """
        original = next((item for item in self.entries if item.model == model), None)
        if original is not None:
            window, output = original.context_window, original.max_output_tokens
            caps = original.capabilities
        else:
            preset = resolve_model(self._preset_key, model)
            window = preset.context_window if preset else None
            output = preset.max_output_tokens if preset else None
            caps = resolve_capabilities(self._current_protocol(), provider=self._preset_key, model=model)
        return {
            "context_window": "" if window is None else str(window),
            "max_output_tokens": "" if output is None else str(output),
            "vision": "vision" in caps,
            "thinking": "thinking" in caps,
        }

    def _model_capacity(self, model) -> dict:
        """该模型当前表单里的容量值（首次访问按生效值播种）。"""
        values = self._model_meta.get(model)
        if values is None:
            values = self._capacity_baseline(model)
            self._model_meta[model] = values
        return values

    def _remember_capacity(self, model, key, text):
        self._model_capacity(model)[key] = str(text or "").strip()
        self._update_save()
        self._queue_save(500)

    def _remember_model_capability(self, model, key, checked):
        self._model_capacity(model)[key] = bool(checked)
        self._update_save()
        self._queue_save(500)

    def _pick_capacity(self, model, key, value):
        """档位按钮：直接写进输入框，用户还能接着手改。"""
        field = self._capacity_fields.get((model, key))
        if field is not None:
            field.setText(str(value))

    def _capacity_changes(self, model, base_caps=None) -> dict:
        """只交出用户真正改过的容量与单模型能力字段（没改就一个都不写）。"""
        values = self._model_meta.get(model)
        if not values:
            return {}
        baseline = self._capacity_baseline(model)
        changes = {}
        if values.get("context_window") != baseline["context_window"]:
            changes["context_window"] = self._token_limit(values.get("context_window"), "上下文窗口")
        if values.get("max_output_tokens") != baseline["max_output_tokens"]:
            changes["max_output_tokens"] = self._token_limit(values.get("max_output_tokens"), "输出上限")
        toggled = {
            cap: bool(values[cap])
            for cap in ("vision", "thinking")
            if cap in values and bool(values[cap]) != bool(baseline[cap])
        }
        if toggled:
            merged = set(base_caps if base_caps is not None else ())
            for cap, enabled in toggled.items():
                if enabled:
                    merged.add(cap)
                else:
                    merged.discard(cap)
            changes["capabilities"] = frozenset(merged)
            changes["capabilities_explicit"] = True
        return changes

    def _toggle_model_detail(self, checked, detail, button, model):
        from codepulse.desktop.theme import desktop_ui as ui
        from codepulse.glass.surface import permission_icon
        with ui.disclosure_batch(self.panel):
            detail.setVisible(bool(checked))
            button.setIcon(QIcon(permission_icon(
                "chevron-down" if checked else "chevron-right",
                theme.token("muted" if checked else "faint"), 16,
                dpr=self.panel.devicePixelRatioF())))
            button.setAccessibleName(
                f"收起 {model} 的更多设置" if checked else f"展开 {model} 的更多设置")

    def _model_detail_text(self, model) -> str:
        """展开区的说明行：只讲内置元数据认出的能力。

        窗口与上限已经变成上面的输入框，这里不再复述数字，否则同一块地方
        两处数字不一致时用户不知道该信哪个。
        """
        preset = resolve_model(self._preset_key, model)
        if preset is None:
            return "该模型没有内置元数据，能力按协议默认值推断。"
        names = [title for key, title in CAPABILITY_LABELS if key in preset.capabilities]
        if names:
            return "内置能力：" + "、".join(names)
        return "内置元数据没有声明能力，按协议默认值推断。"

    def _remember_model_label(self, model, text):
        """记下用户改过的显示名；清空即回到"按 ID 推断"。"""
        value = str(text or "").strip()
        if value and value != model_selector_labels(self._preset_key, model)[1]:
            self._model_labels[model] = value
        else:
            self._model_labels.pop(model, None)
        self._update_save()
        self._queue_save(500)

    def _rename_model(self, old, field):
        """改模型 ID：就地换掉，重名或留空则退回原值。"""
        new = field.text().strip()
        if new == old:
            return
        if not new:
            field.setText(old)
            self._status.setText("模型 ID 不能为空。")
            return
        if new in self._selected_models:
            field.setText(old)
            self._status.setText("该模型已在目录中。")
            return
        index = self._selected_models.index(old)
        self._selected_models[index] = new
        if old in self._model_labels:
            self._model_labels[new] = self._model_labels.pop(old)
        if old in self._model_meta:
            self._model_meta[new] = self._model_meta.pop(old)
        self._status.clear()
        self._render_models()
        if not self._deferred:
            self._accept()

    def _sync_catalog_state(self):
        """模型目录状态行：默认候选 / 已自定义 / 已获取多少个。"""
        if not hasattr(self, "_catalog_state"):
            return
        suggested = list(suggested_models(self._preset_key)) if self._preset_key else []
        if self._catalog_models:
            text = f"已从接口获取 {len(self._catalog_models)} 个可用模型"
        elif suggested and list(self._selected_models) == suggested:
            text = "正在使用适配器默认模型"
        elif self._selected_models:
            text = "已自定义模型目录"
        else:
            text = "尚未添加模型"
        self._catalog_state.setText(text)

    def _update_save(self, *_):
        if not self._ready:
            return
        preset = resolve_provider(self._preset_key)
        probing = bool(self._probe and self._probe.isRunning())
        has_key = bool(self._read_api_key() or not self._api_key_required())
        has_endpoint = bool(preset or _clean_credential_text(self._base_url.text()))
        valid = bool(self._selected_models) and has_key and has_endpoint
        for button in self._models.findChildren(QPushButton, 'providerModelTest'):
            button.setEnabled(valid and not probing)
        if hasattr(self, '_test_button'):
            self._test_button.setEnabled(not probing)

    def _queue_save(self, delay=0):
        if self._ready:
            self._pending_save = True
            if self._deferred:
                # 弹窗模式不自动落盘：定时器不启动，改动等到「保存」才发布。
                # 但 pending 标记要留着——设置窗关闭时仍要把草稿冲掉。
                return
            self._autosave.start(delay)

    def _commit_pending_model_input(self) -> bool:
        """若模型输入框里有尚未点「＋ 添加模型」的文本，保存前自动并入模型目录。"""
        pending = self._model.currentText().strip()
        if not pending or pending in self._selected_models:
            return True
        before = len(self._selected_models)
        self._add_model()
        return len(self._selected_models) > before

    def save(self) -> bool:
        """把当前表单校验并发布。

        弹窗的「保存」按钮走这里：先自动收进输入框里还没点加号的模型，再真正跑
        一次校验与落盘，而不是当成"没有变化"或提示"请至少添加一个模型"。
        """
        if not self._commit_pending_model_input():
            return False
        return self._accept()

    def flush_pending(self):
        """Flush before focus/navigation can destroy a pending text edit."""
        if self._pending_save:
            return self._accept()
        return True

    def _validate_endpoint(self):
        url = _clean_credential_text(self._base_url.text())
        if url and (urlsplit(url).scheme not in {'http', 'https'} or not urlsplit(url).hostname):
            raise ConfigError("API 地址需要以 http:// 或 https:// 开头。")

    def _current_protocol(self) -> str:
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        if preset is not None:
            return preset.protocol
        return str(self._protocol.currentData() or "openai-compat")

    def _api_key_required(self) -> bool:
        """这个连接要不要密钥。

        目录里声明 `api_key_required=False` 的（Ollama / 自托管）不用填；自定义模式
        则看地址——回环地址（localhost / 127.0.0.1 / [::1]）上的本地模型服务本来
        就不校验密钥，这是"本地模型能用"的唯一原因，不能一律要求填 Key。
        """
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        if preset is not None:
            return preset.api_key_required
        return not is_loopback_url(self._base_url.text())

    def _use_custom_protocol(self) -> bool:
        """地址是否原样使用（跳过 /chat/completions 归一化）。"""
        if self._advanced_built:
            return self._custom_protocol.isChecked()
        return bool(getattr(self.editing, "use_custom_protocol", False))

    def _unique_name(self, base: str) -> str:
        """给自动生成的 provider 名去重：撞名就追加 -2、-3 序号。"""
        taken = {item.name for item in self.existing if item is not self.editing}
        if base not in taken:
            return base
        index = 2
        while f"{base}-{index}" in taken:
            index += 1
        return f"{base}-{index}"

    def _unique_connection_id(self, base: str) -> str:
        """为留空的自定义连接自动生成合法且不冲突的 Provider ID。"""
        slug = re.sub(r"[^a-z0-9._-]+", "-", str(base or "").lower()).strip("._-")
        if not slug or not slug[0].isalpha():
            slug = "custom" if not slug else f"p-{slug}"
        others = [item for item in self.existing if item not in self.entries]
        taken = {(item.connection_id or item.name) for item in others}
        if slug not in taken:
            return slug
        index = 2
        while f"{slug}-{index}" in taken:
            index += 1
        return f"{slug}-{index}"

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
        elif not api_key.startswith("${") and not _KEY_CHARSET.fullmatch(api_key):
            # 中文引号、全角空格、换行几乎都来自"从聊天窗口里复制"：这类 Key 发出去
            # 只会得到 401，报错却指向"密钥无效"。在这里拦掉，省一轮排查。
            raise ConfigError("API 密钥只能包含可见 ASCII 字符，请检查是否混入了空格、换行或全角符号。")
        base_url = _clean_credential_text(self._base_url.text()) or None
        if not base_url and resolve_provider(self._preset_key) is None:
            raise ConfigError("自定义接入需要填写接口地址")
        if base_url and not self._use_custom_protocol():
            # 文档给的是完整对话地址，SDK 自己会拼 /chat/completions。不归一化就会
            # 打到 .../chat/completions/chat/completions，用户看到的是 404。
            base_url = normalize_base_url(base_url, protocol=protocol) or None

        preset = resolve_provider(self._preset_key) if self._preset_key else None
        # provider 名只是配置层标识，界面上已不再展示：编辑沿用原名（不悄悄改名），
        # 新增的自动取目录 key / 模型名，撞名时追加 -2、-3 序号。
        if self.editing is not None:
            name = self.editing.name
        else:
            name = self._unique_name(preset.key if preset is not None else model)
        previous = self.editing
        model_preset = resolve_model(self._preset_key, model)
        capabilities = resolve_capabilities(protocol, provider=self._preset_key, model=model)
        return ProviderConfig(
            name=name,
            protocol=protocol,  # type: ignore[arg-type]
            api_key=api_key,
            model=model,
            base_url=base_url,
            thinking=previous.thinking if previous else None,
            prompt_cache=previous.prompt_cache if previous and protocol == 'openai-compat' else 'auto',
            max_output_tokens=previous.max_output_tokens if previous else None,
            context_window=model_preset.context_window if model_preset else None,
            provider=self._preset_key,
            capabilities=capabilities,
            temperature=previous.temperature if previous else None,
            timeout=previous.timeout if previous else None,
            reasoning_efforts=tuple(getattr(previous, "reasoning_efforts", ()) or ()),
            reasoning_dialect=str(getattr(previous, "reasoning_dialect", "") or ""),
            reasoning_effort_map=dict(getattr(previous, "reasoning_effort_map", None) or {}),
            use_custom_protocol=self._use_custom_protocol(),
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
        # 高级区只有被用户真正动过才生效：没动过就保持每个模型各自的窗口/上限，
        # 否则"编辑连接"会把连接里所有模型抹成同一个值。
        advanced = self._advanced_values() if self._advanced_changed() else None
        preset = resolve_provider(self._preset_key)
        raw_custom_id = self._id.text().strip()
        if preset:
            connection_id = (
                (self.editing.connection_id or self.editing.name) if self.editing
                else self._unique_name(preset.key)
            )
        elif raw_custom_id:
            connection_id = raw_custom_id
        else:
            host = urlsplit(config.base_url or "").hostname or ""
            connection_id = self._unique_connection_id(host or self._display_name.text().strip() or "custom")
        legacy_id = self.editing and connection_id == (self.editing.connection_id or self.editing.name)
        if not legacy_id and not re.fullmatch(r'[a-z][a-z0-9._-]*', connection_id):
            raise ConfigError("Provider ID 需以小写字母开头，只能包含字母、数字、点、连字符和下划线。")
        others = [item for item in self.existing if item not in self.entries]
        if any((item.connection_id or item.name) == connection_id for item in others):
            raise ConfigError("Provider ID 已存在，请更换一个。")
        taken = {item.name for item in others}
        originals = {item.model: item for item in self.entries}
        label = self._display_name.text().strip() or (preset.label if preset else connection_id)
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
                           connection_id=connection_id, display_name=label,
                           model_label=self._model_labels.get(model, ""))
            if config.protocol != 'openai-compat':
                changes['prompt_cache'] = 'auto'
            if original is None:
                # New models resolve their own metadata instead of inheriting
                # the first model's explicit YAML overrides.
                adjusted = config.for_model(model)
                model_preset = resolve_model(config.provider, model)
                changes.update(context_window=model_preset.context_window if model_preset else None,
                               max_output_tokens=model_preset.max_output_tokens if model_preset else None,
                               capabilities_explicit=False,
                               capabilities=adjusted.capabilities)
            elif original.protocol != config.protocol or original.provider != config.provider:
                changes['capabilities'] = config.for_model(model).capabilities
            if self._capability_overrides:
                # 用户在能力开关上动过手：显式落盘，覆盖自动推断。
                base = config.for_model(model).capabilities
                changes.update(capabilities=self._capability_overrides_for(base),
                               capabilities_explicit=True)
            # 模型行展开区里改过的窗口/上限与单模型能力：只有真改过才出现，没改就沿用
            # 每个模型各自的值。
            base_caps = changes.get("capabilities", cfg.capabilities)
            changes.update(self._capacity_changes(model, base_caps=base_caps))
            if advanced is not None:
                changes.update(advanced)
            updated = replace(cfg, **changes)
            if (updated.context_window is not None and updated.max_output_tokens is not None
                    and updated.max_output_tokens > updated.context_window):
                raise ConfigError(f'模型 {model} 的输出上限（{updated.max_output_tokens}）不能大于上下文窗口（{updated.context_window}）。')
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
            # 与保存走同一套归一化：目录请求的基址错了，用户会以为"这个端点没有模型目录"。
            endpoint = _clean_credential_text(self._base_url.text()) or None
            if endpoint and not self._use_custom_protocol():
                endpoint = normalize_base_url(endpoint, protocol=self._current_protocol()) or None
            cfg = ProviderConfig('catalog', self._current_protocol(), key or 'local', '', endpoint,
                                 headers=dict(self.editing.headers) if self.editing else {})
            cfg = self._request_config(cfg)
        except (ConfigError, ValueError) as exc:
            self._catalog_hint.setText(str(exc) or "请先填写有效的 API 地址与密钥，环境变量引用需已设置。")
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
            self._catalog_hint.setText(error or f"获取到 {len(models)} 个模型")
            self._catalog_unavailable = bool(error)
            if not error:
                self._catalog_models = set(models)
                previous = self._model.currentText()
                self._model.clear()
                self._model.addItems(models)
                self._model.setCurrentText(previous)
                self._sync_catalog_state()
                # 取完直接开勾选器（参考稿的行为）：目录的意义就是"挑几个加进来"，
                # 取回来只填下拉等于让用户再点一次「＋ 添加模型」。全都已在目录里
                # 就没有可挑的，别弹一个全是勾的空转窗口。
                if any(name not in self._selected_models for name in models):
                    self._pick_from_catalog(models)
        self._own_job(job, done, job.result)

    def _pick_from_catalog(self, candidates):
        """把候选清单交给多选弹窗，勾中的追加进目录。

        两个入口共用：取完目录后自动弹（`_fetch_models` 的 done 回调），以及
        输入框空着点「＋ 添加模型」时。已勾选的会预勾上，所以"再加一个"和
        "第一次挑"看到的是同一张清单。
        """
        from codepulse.desktop.settings.desktop_model_catalog_picker import ModelPickerDialog
        chosen = ModelPickerDialog.pick(
            self.panel.window(), candidates, selected=self._selected_models, provider=self._preset_key)
        if not chosen:
            return
        added = [name for name in chosen if name not in self._selected_models]
        if not added:
            self._status.setText("所选模型已经在目录中。")
            return
        self._selected_models.extend(added)
        self._empty_removal = False
        self._status.setText(f"已添加 {len(added)} 个模型。")
        self._render_models()
        if not self._deferred:
            self._accept()

    def _own_job(self, job, done, signal):
        signal.connect(done)
        app = QApplication.instance()
        if app is not None:
            job_ref = weakref.ref(job)

            def _on_quit() -> None:
                live = job_ref()
                if live is not None:
                    finish_qthread_before_quit(live)

            def _disconnect_quit() -> None:
                try:
                    app.aboutToQuit.disconnect(_on_quit)
                except (RuntimeError, TypeError):
                    pass

            app.aboutToQuit.connect(_on_quit)
            job.destroyed.connect(_disconnect_quit)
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
        title = model_display_name(config)
        self._status.setText(f"正在测试 {title}…")
        signature = self._probe_signature()
        def done(ok, message):
            if isValid(self.panel):
                prefix = f"{title} · "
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
        self._status.clear()
        return True


class ProviderEditorPanel(QFrame):
    """设置页里内联展开的「添加 / 编辑提供商」面板。

    参考稿的形态：一整块灰色圆角卡片，顶部是「第三方模型提供商 / 自定义模型
    API」分段控件，中间是同一个 :class:`ProviderEditor` 表单，底部「取消 / 保存」。
    面板只负责壳与开合，表单、校验、目录推断都还在 ProviderEditor 里。
    """

    MODES = (("preset", "第三方模型提供商"), ("custom", "自定义模型 API"))
    HINTS = {
        "preset": "选择内置提供商并填入 API 密钥。",
        "custom": "接入自定义 API 地址、协议与模型。",
    }

    def __init__(self, parent, *, existing, editing=(), credential=None,
                 on_save=None, on_close=None):
        super().__init__(parent)
        self.setObjectName("providerInlineHost")
        self._on_save = on_save
        self._on_close = on_close
        self._closed = False
        self._editing = bool(editing)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(14)

        tabs = QWidget()
        tabs.setObjectName("providerModeTabs")
        tabs_row = QHBoxLayout(tabs)
        tabs_row.setContentsMargins(4, 4, 4, 4)
        tabs_row.setSpacing(4)
        self._mode_buttons = {}
        for key, title in self.MODES:
            button = QPushButton(title)
            button.setObjectName("providerMode")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(34)
            button.clicked.connect(lambda _checked=False, target=key: self.set_mode(target))
            tabs_row.addWidget(button)
            self._mode_buttons[key] = button
        # 分段控件按内容宽度摆放（参考稿就是这样）：拉满整行会把两个档位
        # 拆到两端，看起来像一条被拉长的工具栏。
        tabs_holder = QHBoxLayout()
        tabs_holder.setContentsMargins(0, 0, 0, 0)
        tabs_holder.addWidget(tabs)
        tabs_holder.addStretch()
        layout.addLayout(tabs_holder)

        self._hint = note(self.HINTS["preset"])
        self._hint.setObjectName("providerModeHint")
        layout.addWidget(self._hint)

        self.editor = ProviderEditor(
            self, existing=existing, editing=editing, credential=credential,
            on_save=self._publish, on_cancel=self.reject, deferred=True)
        layout.addWidget(self.editor.panel)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        footer.addStretch()
        self._cancel_button = QPushButton("取消")
        self._cancel_button.setObjectName("providerAction")
        self._cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_button.setMinimumHeight(40)
        self._cancel_button.setMinimumWidth(88)
        self._cancel_button.setAccessibleName("取消，不保存改动")
        self._cancel_button.clicked.connect(self.reject)
        footer.addWidget(self._cancel_button)
        self._save_button = QPushButton("保存")
        self._save_button.setObjectName("providerPrimary")
        self._save_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_button.setMinimumHeight(40)
        self._save_button.setMinimumWidth(92)
        self._save_button.setAccessibleName("保存模型配置")
        # 不设 default：模型输入框里的 Return 要交给 returnPressed（添加模型），
        # 不能被默认按钮抢走。
        self._save_button.clicked.connect(self._save_clicked)
        footer.addWidget(self._save_button)
        layout.addLayout(footer)

        # 初始档位按正在编辑的连接定：目录里来的走「第三方」，手填的走「自定义」。
        editing_provider = getattr(editing[0], "provider", "") if editing else ""
        self._mode = "preset" if (not editing or editing_provider) else "custom"
        self._apply_mode_face()
        self._update_save_label()

    # ── 档位 ──────────────────────────────────────────────

    def _apply_mode_face(self):
        for key, button in self._mode_buttons.items():
            button.setChecked(key == self._mode)
        self._hint.setText(self.HINTS[self._mode])
        self.editor._preset_visible = self._mode == "preset"
        self.editor._preset_group.setVisible(self._mode == "preset")

    def _update_save_label(self):
        # 新建一条自定义连接时按钮写「创建提供商」：这一步是在造连接，不是在改设置。
        self._save_button.setText(
            "创建提供商" if self._mode == "custom" and not self._editing else "保存")

    def set_mode(self, mode):
        if mode == self._mode or mode not in self._mode_buttons:
            return
        self._mode = mode
        self._apply_mode_face()
        self._update_save_label()
        editor = self.editor
        if mode == "preset":
            key = editor._preset_key or ordered_provider_keys()[0]
            index = editor._preset_index(key)
        else:
            index = editor._preset.findData(CUSTOM_PROVIDER_KEY)
        if index >= 0 and editor._preset.currentIndex() != index:
            # 走下拉自己的换连接逻辑：草稿按提供商各自记着，切回来还在。
            editor._preset.setCurrentIndex(index)
        editor._update_save()

    # ── 开合 ──────────────────────────────────────────────

    def open(self):
        self.show()
        play_entry(self)
        target = self.editor._api_key if self.editor._api_key.isVisible() else self.editor._id
        target.setFocus()

    def _publish(self, entries):
        if self._on_save is None:
            return True
        return self._on_save(entries)

    def _save_clicked(self):
        editor = self.editor
        if not editor._commit_pending_model_input():
            return
        if not editor._selected_models and editor.editing is None:
            editor._status.setText("请先选择提供商并至少添加一个模型。")
            return
        if editor.save():
            self.reject()

    def reject(self):
        if self._closed:
            return
        self._closed = True
        self.editor._autosave.stop()
        self.editor._pending_save = False
        self.hide()
        self.setParent(None)
        self.deleteLater()
        if callable(self._on_close):
            self._on_close()
