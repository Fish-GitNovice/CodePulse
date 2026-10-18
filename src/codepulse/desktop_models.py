"""桌面端「模型」配置界面：接入、编辑、测试连接、切换当前模型。

这一层只做**交互**——把用户填的东西组装成 :class:`~codepulse.config.ProviderConfig`；
落盘交给 ``config.save_providers``，连通性验证交给 ``llm.probe``。

交互参照成熟 agent 产品（Cline / Continue / Cherry Studio）的三段式：

1. **选服务商**——内置目录里挑一家，或选「自定义」；
2. **填参数**——API Key / 接口地址 / 模型名，高级项折叠在后面；
3. **先测后存**——点「测试连接」真发一次请求，通过了再保存。

第 3 步的顺序是刻意的：Key 填错、模型名拼错、端点少个 ``/v1``，在保存前就能发现，
而不是等到第一次对话才炸。这也是「测试连接」用真实 API 调用而不是 ping 端点的原因。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QPoint, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from . import desktop_theme as theme
from .config import ConfigError, ProviderConfig, provider_mapping
from .llm.probe import probe_provider
from .provider_catalog import (
    PROVIDERS,
    ordered_provider_keys,
    resolve_capabilities,
    resolve_provider,
    suggested_models,
)

# 能力名 → 界面上的人话。顺序即展示顺序。
CAPABILITY_LABELS: tuple[tuple[str, str], ...] = (
    ("vision", "图片输入"),
    ("tool_use", "工具调用"),
    ("thinking", "思考过程"),
    ("prompt_cache", "提示缓存"),
    ("json_mode", "JSON 模式"),
    ("streaming", "流式输出"),
)

PROTOCOL_CHOICES: tuple[tuple[str, str], ...] = (
    ("openai-compat", "OpenAI 兼容（Chat Completions，中转站通用）"),
    ("openai", "OpenAI Responses（官方新接口）"),
    ("anthropic", "Anthropic Messages"),
)

CUSTOM_KEY = ""


def _as_provider_config(item) -> ProviderConfig:
    """把任意 provider 形状归一成 :class:`ProviderConfig`。

    生产路径上 ``window.providers`` 永远来自 ``config.load()``，本来就是
    ProviderConfig；但设置页不该因为拿到一个字段不全的对象就整窗打不开
    （测试里的轻量替身就是这种情况）。归一化一次，下游就不必到处 ``getattr``。
    """
    if isinstance(item, ProviderConfig):
        return item
    protocol = str(getattr(item, "protocol", "openai-compat") or "openai-compat")
    if protocol not in {"anthropic", "openai", "openai-compat"}:
        protocol = "openai-compat"
    return ProviderConfig(
        name=str(getattr(item, "name", "") or ""),
        protocol=protocol,  # type: ignore[arg-type]
        api_key=str(getattr(item, "api_key", "") or ""),
        model=str(getattr(item, "model", "") or ""),
        base_url=getattr(item, "base_url", None),
    )


def _ui():
    from . import desktop_glass

    return desktop_glass


def _styles():
    """设置页控件样式与 desktop_panels 共用一处，避免两套观感各自漂移。

    延迟 import：desktop_panels 在 build 里会引用本模块，模块级互相 import 会成环。
    """
    from . import desktop_panels

    return desktop_panels


def _row_label(text: str, *, muted: bool = False, size: int = 13, wrap: bool = False) -> QLabel:
    return _styles().row_label(text, muted=muted, size=size, wrap=wrap)


def _mini(text: str, callback, *, width: int | None = None):
    button = _ui().button(text, callback, "settingsGhost", width=width)
    button.setFixedHeight(30)
    return button


def _field_style(light: bool = False) -> str:
    """单行输入框。`light=True` 用于恒白面板（表单窗），配色与下拉/微调同源。"""
    if light:
        return _styles().light_field_sheet("QLineEdit", padding="5px 10px")
    return (
        "QLineEdit { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        " border-radius: 9px; padding: 5px 10px; color: #202124; font-size: 13px; min-height: 22px; }"
        "QLineEdit:focus { background: rgba(255,255,255,200); border-color: #8db7e1; }"
    )


def _double_style(light: bool = False) -> str:
    if light:
        return _styles().light_field_sheet("QDoubleSpinBox", padding="4px 8px")
    return (
        "QDoubleSpinBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        " border-radius: 9px; padding: 4px 8px; color: #202124; font-size: 13px; min-height: 22px; }"
    )


def _picker_style(light: bool = False) -> str:
    """服务商选择列表。

    这里以前是**裸的 `setStyleSheet`**——不登记、也不翻档，于是深色档下留着一块
    浅灰板子压在深色表单窗上（用户截图里的"雾面灰块"）。改成登记模板：白面板
    上贴浅色档，主窗口那种深色面板上由 `css()` 翻深。
    """
    if light:
        panels = _styles()
        return (
            f"QListWidget {{ background: {panels.LIGHT_FIELD_FILL};"
            f" border: 1px solid {panels.LIGHT_FIELD_BORDER}; border-radius: 10px;"
            " outline: none; padding: 4px; }"
            f"QListWidget::item {{ padding: 8px 10px; border-radius: 8px;"
            f" color: {panels.LIGHT_FIELD_INK}; }}"
            "QListWidget::item:selected { background: #e8efe8; color: #285749; border: none; }"
            "QListWidget::item:hover:!selected { background: #f2f5ef; }"
        )
    return (
        "QListWidget { background: rgba(255,255,255,120); border: 1px solid rgba(255,255,255,180);"
        " border-radius: 10px; outline: none; padding: 4px; }"
        "QListWidget::item { padding: 8px 10px; border-radius: 8px; color: #202124; }"
        "QListWidget::item:selected { background: rgba(190,215,240,190); }"
        "QListWidget::item:hover { background: rgba(224,235,246,150); }"
    )


# ───────── 连通性探测的工作线程 ─────────

class ProbeThread(QThread):
    """在工作线程里跑一次真实请求，结果用信号送回 GUI 线程。

    探测是阻塞式的网络调用，放在 GUI 线程会整窗卡住（用户会以为程序死了）。
    """

    finished_with = Signal(bool, str)

    def __init__(self, cfg: ProviderConfig, parent=None) -> None:
        super().__init__(parent)
        self._cfg = cfg

    def run(self) -> None:  # pragma: no cover - 线程体，逻辑本身由 probe 单测覆盖
        try:
            ok, message = probe_provider(self._cfg)
        except Exception as exc:  # 兜底：线程里抛出去会静默丢掉
            ok, message = False, f"{type(exc).__name__}: {exc}"
        self.finished_with.emit(ok, message)


# ───────── 添加 / 编辑表单 ─────────

def _form_dialog_class():
    """拿 GlassDialog 当基类。

    desktop_glass 在模块级会 import 本模块（注册设置页），所以这里只能延迟取。
    """
    return _ui().GlassDialog


class ProviderForm:
    """添加 / 编辑一个模型接入的表单窗口。

    不做成 QDialog 子类，是因为基类只能延迟取；这里改成"组合 + 显式构造"，
    把 ``self.dialog`` 暴露出去给调用方 connect ``accepted`` / ``rejected``。
    """

    def __init__(
        self,
        parent,
        *,
        existing: list[ProviderConfig],
        editing: ProviderConfig | None = None,
        active_name: str = "",
    ) -> None:
        self.existing = existing
        self.editing = editing
        self._preset_key = editing.provider if editing is not None else ""
        self._result: ProviderConfig | None = None
        self._probe: ProbeThread | None = None
        self._capability_boxes: dict[str, QCheckBox] = {}
        self.dialog = _form_dialog_class()(parent, acrylic=False)
        self.dialog.setWindowTitle("编辑模型" if editing is not None else "添加模型")
        self.dialog.setMinimumWidth(560)
        self._build()

    # ── 组装 ──────────────────────────────────────────────

    def _build(self) -> None:
        ui = _ui()
        dialog = self.dialog
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(26, 22, 26, 20)
        outer.setSpacing(14)

        header = QHBoxLayout()
        header.addWidget(ui.label("编辑模型" if self.editing is not None else "添加模型", font_size=19))
        header.addStretch()
        header.addWidget(ui.button("×", dialog.reject, width=32))
        outer.addLayout(header)

        # 表单页比一般屏幕高（展开「高级选项」后约 900px），必须放在滚动容器里：
        # 窗口按内容长高、高度由 `_fit_to_content()` 以可视区域封顶，装不下的
        # 部分靠滚动条触达。页脚刻意留在滚动区外，底部按钮永远点得到。
        self._pages = QStackedWidget()
        self._pages.setObjectName("modelFormPages")
        self._scroll = QScrollArea()
        self._scroll.setObjectName("modelFormScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setWidget(self._pages)
        outer.addWidget(self._scroll, 1)
        self._pages.addWidget(self._build_picker())
        self._pages.addWidget(self._build_form())

        footer = QHBoxLayout()
        self._status = _row_label("", muted=True, size=12, wrap=True)
        footer.addWidget(self._status, 1)
        self._back = _mini("← 上一步", self._go_picker)
        footer.addWidget(self._back)
        self._test = _mini("测试连接", self._run_probe, width=88)
        footer.addWidget(self._test)
        footer.addWidget(ui.button("取消", dialog.reject, "settingsGhost"))
        footer.addWidget(ui.button("保存", self._accept, "settingsPrimary"))
        outer.addLayout(footer)

        # 编辑已有模型时直接进表单；新增时先选服务商。
        if self.editing is not None:
            # 编辑态没有"上一步选服务商"这一步，所以预填必须在这里做——
            # 否则用户点「编辑」看到的是一张空表单，一保存就把原配置清空了。
            self._apply_preset()
        self._pages.setCurrentIndex(1 if self.editing is not None else 0)
        self._sync_navigation()
        # Provider forms share the settings palette, including live theme changes.
        from .desktop_settings_style import finish_surface
        finish_surface(self.dialog, sheet=True)
        # 开窗尺寸按当前内容定（滚动容器自己的 sizeHint 被 Qt 封在 24 行以内，
        # 不量内容的话窗会开小、白给一条滚动条）。
        self._fit_to_content()

    # ── 尺寸 ──────────────────────────────────────────────

    def _content_height(self) -> int:
        """整张表单"全部铺开"需要的高度；滚动区按内容本高计，不按视口。"""
        outer = self.dialog.layout()
        margins = outer.contentsMargins()
        total = margins.top() + margins.bottom()
        for index in range(outer.count()):
            item = outer.itemAt(index)
            if index:
                total += outer.spacing()
            if item.widget() is self._scroll:
                total += self._pages.sizeHint().height()
            else:
                total += item.sizeHint().height()
        return total

    def _content_width(self) -> int:
        """窗口至少要多宽才装得下表单内容（含边距与滚动条）。

        不能拿 `dialog.sizeHint().width()` 当内容宽度：滚动容器自己的 sizeHint 被
        Qt 用 `boundedTo(36*h, 24*h)` 封过，报不出内容的真实最小宽。结果窗口宽度
        永远落在 `minimumWidth`（560）这个下限上，内容更宽时（展开「高级选项」后
        能力 chip 行撑到 555）右侧就被窗口边缘直接裁掉——API Key 的「显示」勾选框
        只剩半个、最后一个 chip 被切，都是这 54px 的去处。
        """
        margins = self.dialog.layout().contentsMargins()
        chrome = margins.left() + margins.right()
        scrollbar = self._scroll.verticalScrollBar().sizeHint().width()
        return self._pages.minimumSizeHint().width() + chrome + scrollbar

    def _fit_to_content(self, *, only_if_fits: bool = False) -> None:
        """让窗口尺寸跟着内容走，但以可视区域为上限；超出部分交给滚动条。

        不依赖 Qt 的"布局变化自动长高"：那种自动调整只在窗口未被显式定尺寸时
        生效，而这里开窗就要精确定尺寸；展开/收起折叠区时由 `_toggle_advanced`
        显式再调一次，行为可预期。窗口本体越界的兜底在 `GlassDialog` 里。

        `only_if_fits=True` 用于展开/收起折叠区：只有内容**整块装得下**时才改窗口
        尺寸，装不下就保持原尺寸、让滚动区去滚。否则窗口会先长到可视区上限再停住，
        新展开的下级控件整块落在视口之外——用户看到的就是"窗口被拉长、内容显示
        不全"，而滚动条只有 7px 宽、轨道透明，等于没有提示。
        """
        dialog = self.dialog
        ui = _ui()
        width = max(dialog.sizeHint().width(), dialog.minimumWidth(), self._content_width())
        height = self._content_height()
        area = ui.visible_dialog_area(dialog)
        if area is not None:
            width = min(width, max(area.width() - 2 * ui.DIALOG_EDGE, dialog.minimumWidth()))
            limit = area.height() - 2 * ui.DIALOG_EDGE
            if only_if_fits and height > limit:
                # 装不下：尺寸原样不动，高度差交给滚动区。
                height = dialog.height()
            else:
                height = min(height, limit)
        dialog.resize(width, height)

    def _build_picker(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(_row_label("选择服务商", size=15))
        layout.addWidget(
            _row_label("内置目录会自动带好协议、接口地址和密钥环境变量名。", muted=True, size=12)
        )
        listing = QListWidget()
        listing.setObjectName("modelProviderPicker")
        theme.style_widget(listing, _picker_style(light=True))
        for key in ordered_provider_keys():
            preset = PROVIDERS[key]
            hint = preset.protocol + ("· 需要 API Key" if preset.api_key_required else "· 本地服务，无需 Key")
            item = QListWidgetItem(f"{preset.label}\n{hint}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            listing.addItem(item)
        custom = QListWidgetItem("自定义\n其他 OpenAI 兼容 / Anthropic 端点")
        custom.setData(Qt.ItemDataRole.UserRole, CUSTOM_KEY)
        listing.addItem(custom)
        listing.setCurrentRow(0)
        listing.itemDoubleClicked.connect(lambda _item: self._go_form())
        self._picker = listing
        layout.addWidget(listing, 1)
        next_row = QHBoxLayout()
        next_row.addStretch()
        next_row.addWidget(_ui().button("下一步", self._go_form, "settingsPrimary"))
        layout.addLayout(next_row)
        return page

    def _build_form(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self._form_title = _row_label("", size=15)
        layout.addWidget(self._form_title)
        self._form_hint = _row_label("", muted=True, size=12, wrap=True)
        layout.addWidget(self._form_hint)

        def labeled(label_text: str, widget: QWidget, hint: str = "") -> None:
            layout.addWidget(_row_label(label_text, size=13))
            layout.addWidget(widget)
            if hint:
                layout.addWidget(_row_label(hint, muted=True, size=12, wrap=True))

        # 自定义端点才需要选协议；内置目录已经定好了。
        self._protocol = QComboBox()
        self._protocol.setObjectName("modelProtocol")
        theme.style_widget(self._protocol, _styles()._combo_style(light=True))
        for value, title in PROTOCOL_CHOICES:
            self._protocol.addItem(title, value)
        self._protocol_row = QWidget()
        protocol_layout = QVBoxLayout(self._protocol_row)
        protocol_layout.setContentsMargins(0, 0, 0, 0)
        protocol_layout.setSpacing(4)
        protocol_layout.addWidget(_row_label("协议", size=13))
        protocol_layout.addWidget(self._protocol)
        layout.addWidget(self._protocol_row)

        self._base_url = QLineEdit()
        self._base_url.setObjectName("modelBaseUrl")
        self._base_url.setPlaceholderText("https://api.example.com/v1")
        theme.style_widget(self._base_url, _field_style(light=True))
        labeled("接口地址", self._base_url, "中转站一般要带 /v1；官方端点留空即用默认")

        self._api_key = QLineEdit()
        self._api_key.setObjectName("modelApiKey")
        self._api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key.setPlaceholderText("sk-…  或 ${环境变量名}")
        theme.style_widget(self._api_key, _field_style(light=True))
        key_row = QWidget()
        key_layout = QHBoxLayout(key_row)
        key_layout.setContentsMargins(0, 0, 0, 0)
        key_layout.setSpacing(8)
        key_layout.addWidget(self._api_key, 1)
        reveal = QCheckBox("显示")
        reveal.setObjectName("modelRevealKey")
        theme.style_widget(reveal, _styles()._check_style())
        reveal.toggled.connect(
            lambda on: self._api_key.setEchoMode(
                QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password
            )
        )
        key_layout.addWidget(reveal)
        labeled("API Key", key_row, "填 ${VAR} 则从环境变量读取，不把密钥写进配置文件")

        self._model = QComboBox()
        self._model.setObjectName("modelId")
        self._model.setEditable(True)
        theme.style_widget(self._model, _styles()._combo_style(light=True))
        labeled("模型名", self._model, "以服务方的模型列表为准；目录里的候选仅供参考")

        self._name = QLineEdit()
        self._name.setObjectName("modelDisplayName")
        self._name.setPlaceholderText("留空则用服务商名")
        theme.style_widget(self._name, _field_style(light=True))
        labeled("显示名", self._name, "只影响界面显示，随便起")

        self._advanced_toggle = _mini("▸ 高级选项", self._toggle_advanced)
        layout.addWidget(self._advanced_toggle)
        self._advanced = self._build_advanced()
        self._advanced.setVisible(False)
        layout.addWidget(self._advanced)
        layout.addStretch()
        return page

    def _build_advanced(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        def numeric(label_text: str, widget: QWidget, hint: str = "") -> None:
            row = QHBoxLayout()
            text = QVBoxLayout()
            text.setSpacing(2)
            text.addWidget(_row_label(label_text, size=13))
            if hint:
                text.addWidget(_row_label(hint, muted=True, size=12, wrap=True))
            row.addLayout(text, 1)
            row.addWidget(widget)
            layout.addLayout(row)

        self._context_window = QSpinBox()
        self._context_window.setObjectName("modelContextWindow")
        self._context_window.setRange(0, 10_000_000)
        self._context_window.setSingleStep(1000)
        self._context_window.setSpecialValueText("自动")
        theme.style_widget(self._context_window, _styles()._spin_style(light=True))
        numeric("上下文窗口", self._context_window, "留 0 自动按模型推断；中转站有限制时手填")

        self._max_output = QSpinBox()
        self._max_output.setObjectName("modelMaxOutput")
        self._max_output.setRange(0, 200_000)
        self._max_output.setSingleStep(512)
        self._max_output.setSpecialValueText("默认")
        theme.style_widget(self._max_output, _styles()._spin_style(light=True))
        numeric("单轮输出上限", self._max_output, "留 0 用默认值 4096")

        self._timeout = QSpinBox()
        self._timeout.setObjectName("modelTimeout")
        self._timeout.setRange(0, 3600)
        self._timeout.setSingleStep(10)
        self._timeout.setSuffix(" 秒")
        self._timeout.setSpecialValueText("默认")
        theme.style_widget(self._timeout, _styles()._spin_style(light=True))
        numeric("请求超时", self._timeout)

        self._temperature = QDoubleSpinBox()
        self._temperature.setObjectName("modelTemperature")
        self._temperature.setRange(0.0, 2.0)
        self._temperature.setSingleStep(0.1)
        self._temperature.setDecimals(2)
        theme.style_widget(self._temperature, _double_style(light=True))
        temp_row = QWidget()
        temp_layout = QHBoxLayout(temp_row)
        temp_layout.setContentsMargins(0, 0, 0, 0)
        temp_layout.setSpacing(8)
        self._temperature_on = QCheckBox("自定义")
        self._temperature_on.setObjectName("modelTemperatureOn")
        theme.style_widget(self._temperature_on, _styles()._check_style())
        self._temperature_on.toggled.connect(self._temperature.setEnabled)
        self._temperature.setEnabled(False)
        self._temperature.setValue(0.7)
        temp_layout.addWidget(self._temperature)
        temp_layout.addWidget(self._temperature_on)
        numeric("采样温度", temp_row, "不勾选则用服务端默认；开启思考时会被自动略过")

        self._thinking = QCheckBox("开启扩展思考")
        self._thinking.setObjectName("modelThinking")
        theme.style_widget(self._thinking, _styles()._check_style())
        layout.addWidget(self._thinking)

        layout.addWidget(_row_label("模型能力", size=13))
        self._auto_capabilities = QCheckBox("自动检测（推荐）")
        self._auto_capabilities.setObjectName("modelAutoCapabilities")
        self._auto_capabilities.setChecked(True)
        theme.style_widget(self._auto_capabilities, _styles()._check_style())
        self._auto_capabilities.toggled.connect(self._sync_capability_boxes)
        layout.addWidget(self._auto_capabilities)
        chips = QWidget()
        # 六项单行排开时最小宽 555，比窗口的可用宽度还宽——展开「高级选项」后
        # 最后一个 chip 必被右边缘切掉。改成三列网格，最小宽降到 ~360，窄窗口
        # 也放得下；列宽由每列最宽的一项决定，视觉上仍然是整齐的几块。
        chip_layout = QGridLayout(chips)
        chip_layout.setContentsMargins(0, 0, 0, 0)
        chip_layout.setHorizontalSpacing(12)
        chip_layout.setVerticalSpacing(6)
        for index, (name, title) in enumerate(CAPABILITY_LABELS):
            chip = QCheckBox(title)
            chip.setObjectName(f"modelCapability_{name}")
            chip.setEnabled(False)
            theme.style_widget(chip, _styles()._check_style())
            self._capability_boxes[name] = chip
            chip_layout.addWidget(chip, index // 3, index % 3)
        chip_layout.setColumnStretch(3, 1)
        layout.addWidget(chips)
        return container

    # ── 状态同步 ──────────────────────────────────────────

    def _sync_navigation(self) -> None:
        on_form = self._pages.currentIndex() == 1
        self._back.setVisible(on_form and self.editing is None)

    def _go_picker(self) -> None:
        self._pages.setCurrentIndex(0)
        self._sync_navigation()

    def _go_form(self) -> None:
        item = self._picker.currentItem()
        key = item.data(Qt.ItemDataRole.UserRole) if item is not None else CUSTOM_KEY
        self._preset_key = key or CUSTOM_KEY
        self._apply_preset()
        self._pages.setCurrentIndex(1)
        self._sync_navigation()
        self._model.setFocus()

    def _apply_preset(self) -> None:
        """按选中的服务商把表单预填成"只差一个 Key"的状态。"""
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        editing = self.editing

        if preset is None:
            self._form_title.setText("自定义接入")
            self._form_hint.setText("填协议、接口地址与模型名。适用于自建网关、中转站或目录未收录的服务。")
            self._protocol_row.setVisible(True)
            self._protocol.setCurrentIndex(max(0, self._protocol.findData("openai-compat")))
            self._base_url.clear()
            self._model.clear()
        else:
            self._form_title.setText(preset.label)
            if preset.api_key_required:
                hint = f"密钥默认从环境变量 {preset.api_key_env} 读取，直接粘贴也可以。"
            else:
                hint = "本地服务，无需 API Key。"
            self._form_hint.setText(hint + f"  协议：{preset.protocol}")
            self._protocol_row.setVisible(False)
            self._protocol.setCurrentIndex(max(0, self._protocol.findData(preset.protocol)))
            self._base_url.setText(preset.base_url or "")
            candidates = suggested_models(preset.key)
            self._model.clear()
            self._model.addItems(candidates)
            self._model.setCurrentText(candidates[0] if candidates else "")

        # 编辑时用现有值覆盖预填值。
        if editing is not None:
            self._name.setText(editing.name)
            self._api_key.setText(editing.api_key)
            self._model.setCurrentText(editing.model)
            self._base_url.setText(editing.base_url or "")
            self._protocol.setCurrentIndex(max(0, self._protocol.findData(editing.protocol)))
            self._thinking.setChecked(editing.thinking)
            self._context_window.setValue(editing.context_window or 0)
            self._max_output.setValue(0 if editing.max_output_tokens == 4096 else editing.max_output_tokens)
            self._timeout.setValue(int(editing.timeout) if editing.timeout else 0)
            if editing.temperature is not None:
                self._temperature_on.setChecked(True)
                self._temperature.setValue(editing.temperature)
            self._auto_capabilities.setChecked(not editing.capabilities_explicit)
            for name, box in self._capability_boxes.items():
                box.setChecked(name in editing.capabilities)
        else:
            self._name.clear()
            self._api_key.clear()
        self._sync_capability_boxes()
        self._status.setText("")

    def _sync_capability_boxes(self) -> None:
        auto = self._auto_capabilities.isChecked()
        for box in self._capability_boxes.values():
            box.setEnabled(not auto)
        if auto:
            # 自动模式下把推断结果**显示**出来，用户能看到"系统认为这个模型支持什么"。
            inferred = resolve_capabilities(
                self._current_protocol(),
                provider=self._preset_key,
                model=self._model.currentText().strip(),
            )
            for name, box in self._capability_boxes.items():
                box.setChecked(name in inferred)

    def _toggle_advanced(self) -> None:
        # 用 `isVisibleTo(页面)` 而不是 `isVisible()`：后者在表单页不是当前页
        # （或整窗还没显示）时恒为 False，展开状态会被判反、收不回去。
        shown = not self._advanced.isVisibleTo(self._pages)
        self._advanced.setVisible(shown)
        self._advanced_toggle.setText("▾ 高级选项" if shown else "▸ 高级选项")
        # 内容高度变了：装得下就让窗口跟上，装不下就保持原尺寸由滚动区消化。
        self._fit_to_content(only_if_fits=True)
        if shown:
            # 布局要等一轮事件循环才落位，滚动条最大值也得那之后才准。
            QTimer.singleShot(0, self._reveal_advanced)

    def _reveal_advanced(self) -> None:
        """把刚展开的那一段滚进视口。

        窗口装不下时不会长高，新展开的内容就落在视口下方；这里按"块底边超出
        视口多少"补一次滚动，保证点完就能看到，而不是让用户猜下面还有东西。
        """
        try:
            block = self._advanced
            visible = block.isVisibleTo(self._pages)
        except RuntimeError:  # 弹窗已经销毁（定时器晚于 close 触发）
            return
        if not visible:
            return
        bar = self._scroll.verticalScrollBar()
        bottom = block.mapTo(self._pages, QPoint(0, block.height())).y()
        overflow = bottom - (bar.value() + self._scroll.viewport().height())
        if overflow > 0:
            bar.setValue(min(bar.maximum(), bar.value() + overflow + 12))

    # ── 取值 ──────────────────────────────────────────────

    def _current_protocol(self) -> str:
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        if preset is not None:
            return preset.protocol
        return str(self._protocol.currentData() or "openai-compat")

    def _api_key_required(self) -> bool:
        preset = resolve_provider(self._preset_key) if self._preset_key else None
        return preset.api_key_required if preset is not None else True

    def collect(self) -> ProviderConfig:
        """把表单读成一个 :class:`ProviderConfig`（尚未落盘）。

        校验失败抛 :class:`ConfigError`，消息直接给用户看。
        """
        protocol = self._current_protocol()
        model = self._model.currentText().strip()
        if not model:
            raise ConfigError("请填写模型名")
        api_key = self._api_key.text().strip()
        if not api_key:
            if self._api_key_required():
                raise ConfigError("请填写 API Key（也可以填 ${环境变量名}）")
            api_key = "local"
        base_url = self._base_url.text().strip() or None
        if not base_url and resolve_provider(self._preset_key) is None:
            raise ConfigError("自定义接入需要填写接口地址")

        preset = resolve_provider(self._preset_key) if self._preset_key else None
        name = self._name.text().strip() or (preset.key if preset is not None else model)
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
            thinking=self._thinking.isChecked(),
            max_output_tokens=max_output,
            context_window=context_window,
            provider=self._preset_key,
            capabilities=capabilities,
            temperature=self._temperature.value() if self._temperature_on.isChecked() else None,
            timeout=float(self._timeout.value()) or None,
            capabilities_explicit=explicit_caps,
        )

    # ── 动作 ──────────────────────────────────────────────

    def _run_probe(self) -> None:
        try:
            cfg = self.collect()
        except ConfigError as exc:
            self._status.setText(str(exc))
            return
        self._test.setEnabled(False)
        self._status.setText("正在测试连接…")
        thread = ProbeThread(cfg, self.dialog)
        thread.finished_with.connect(self._probe_done)
        self._probe = thread
        thread.start()

    def _probe_done(self, ok: bool, message: str) -> None:
        self._test.setEnabled(True)
        prefix = "✓ " if ok else "✗ "
        self._status.setText(prefix + message)

    def _accept(self) -> None:
        try:
            cfg = self.collect()
        except ConfigError as exc:
            self._status.setText(str(exc))
            return
        clash = next((item for item in self.existing if item.name == cfg.name
                      and item is not self.editing), None)
        if clash is not None:
            self._status.setText(f"显示名「{cfg.name}」已被占用，请换一个")
            return
        self._result = cfg
        self.dialog.accept()

    def result_provider(self) -> ProviderConfig | None:
        return self._result


# ───────── 「模型」设置页 ─────────

class ModelsPage:
    """设置页里的「模型」分类：当前使用的模型 + 已接入模型的增删改。

    所有改动先落在**草稿**里，点「保存」才写回配置文件——与设置窗其它分类
    的「确定时统一收集」保持一致；取消则整份丢弃。
    """

    def __init__(
        self,
        *,
        layout: QVBoxLayout,
        card: Callable,
        setting_row: Callable,
        providers: list[ProviderConfig],
        config_path: Path,
        project: Path,
    ) -> None:
        self._layout = layout
        self._card = card
        self._setting_row = setting_row
        # 编辑走"整条替换"，不会原地改到 window.providers 里的对象，所以浅拷贝就够。
        self._original = [_as_provider_config(item) for item in providers]
        self._draft = [_as_provider_config(item) for item in providers]
        self._config_path = config_path
        self._project = project
        self._list_container: QWidget | None = None
        self._list_layout: QVBoxLayout | None = None

    # ── 组装 ──────────────────────────────────────────────

    def build(self) -> QComboBox:
        ui = _ui()
        layout = self._layout

        current_rows = self._card(layout, "当前使用的模型")
        self.active_combo = QComboBox()
        self.active_combo.setObjectName("settingsProvider")
        # Use an opaque field template; finish_surface applies the selected palette.
        theme.style_widget(self.active_combo, _styles()._combo_style(light=True))
        self.active_combo.setMinimumWidth(260)
        # 这个下拉**要**接信号：它决定下面列表里哪一行显示「使用中」。
        # 设置窗其它控件走「确定时统一收集」，这里是刻意的例外（有页内联动）。
        self.active_combo.currentIndexChanged.connect(lambda _index: self._render_list())
        self._setting_row(current_rows, "模型", self.active_combo,
                          "对话默认使用的模型；也可在输入框下方随时切换")
        self._refresh_active_combo()

        section = _row_label("已接入的模型", size=13)
        section.setObjectName("settingsSectionTitle")
        layout.addSpacing(4)
        section_row = QHBoxLayout()
        section_row.addWidget(section)
        section_row.addStretch()
        section_row.addWidget(ui.button("＋ 添加模型", self._add, "settingsGhost"))
        layout.addLayout(section_row)
        holder = QFrame()
        holder.setObjectName("settingsModelList")
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(0)
        self._list_container = QWidget()
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(12)
        holder_layout.addWidget(self._list_container)
        layout.addWidget(holder)

        note = _row_label(
            "模型配置将在保存后生效。",
            muted=True, size=12, wrap=True,
        )
        note.setToolTip(f"配置文件：{self._config_path}\n仅更新模型配置，MCP 与其他配置保持不变。")
        layout.addWidget(note)
        layout.addStretch()

        self._render_list()
        return self.active_combo

    # ── 列表渲染 ──────────────────────────────────────────

    def _render_list(self) -> None:
        # build() 里先建下拉、后建列表容器；期间触发的那次渲染直接跳过。
        if self._list_layout is None:
            return
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not self._draft:
            empty = _row_label("还没有接入任何模型，点下方「＋ 添加模型」开始。", muted=True, size=13, wrap=True)
            self._list_layout.addWidget(empty)
            return
        for index, provider in enumerate(self._draft):
            self._list_layout.addWidget(self._provider_row(index, provider))

    def _provider_row(self, index: int, provider: ProviderConfig) -> QWidget:
        row = QFrame()
        row.setObjectName("settingsModelItem")
        row.setProperty("activeProvider", index == self.active_index())
        outer = QHBoxLayout(row)
        outer.setContentsMargins(20, 18, 20, 18)
        outer.setSpacing(16)
        mark = QLabel((provider.name or provider.model or "M")[0].upper())
        mark.setObjectName("settingsModelMark")
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setFixedSize(44, 44)
        outer.addWidget(mark)

        text = QVBoxLayout()
        text.setSpacing(3)
        title = QHBoxLayout()
        title.setSpacing(8)
        title.addWidget(_styles().row_label(f"{provider.name} · {provider.model}", size=14, bold=True, wrap=True))
        if index == self.active_index():
            badge = QLabel("使用中")
            theme.style_widget(
                badge,
                "QLabel { background: #edf2ee; border: 1px solid #dbe5de; border-radius: 4px;"
                " padding: 2px 7px; color: #42624c; font-size: 11px; }",
            )
            title.addWidget(badge)
        title.addStretch()
        text.addLayout(title)
        endpoint = provider.base_url or "官方默认端点"
        caps = " · ".join(title_text for key, title_text in CAPABILITY_LABELS
                          if key in provider.capabilities) or "未声明能力"
        text.addWidget(_row_label(f"{provider.protocol} · {endpoint}", muted=True, size=12, wrap=True))
        text.addWidget(_row_label(caps, muted=True, size=12, wrap=True))
        outer.addLayout(text, 1)

        if index != self.active_index():
            outer.addWidget(_mini("使用", lambda i=index: self._use(i), width=56))
        outer.addWidget(_mini("测试", lambda i=index: self._test(i), width=56))
        outer.addWidget(_mini("编辑", lambda i=index: self._edit(i), width=56))
        outer.addWidget(_mini("删除", lambda i=index: self._delete(i), width=56))
        from .desktop_settings_style import finish_surface
        finish_surface(row)
        return row

    # ── 交互 ──────────────────────────────────────────────

    def _refresh_active_combo(self) -> None:
        """重建下拉项。阻断信号：重建过程中索引会来回跳，不该触发重渲染。"""
        combo = self.active_combo
        previous = combo.currentIndex()
        combo.blockSignals(True)
        try:
            combo.clear()
            for provider in self._draft:
                combo.addItem(f"{provider.name} · {provider.model}")
            if self._draft:
                combo.setCurrentIndex(min(max(previous, 0), len(self._draft) - 1))
        finally:
            combo.blockSignals(False)
        self._render_list()

    def _use(self, index: int) -> None:
        if index == self.active_combo.currentIndex():
            self._render_list()
            return
        self.active_combo.setCurrentIndex(index)  # 信号回调里会重渲染

    def _edit(self, index: int) -> None:
        form = ProviderForm(self._list_container, existing=self._draft, editing=self._draft[index])
        if form.dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = form.result_provider()
        if updated is None:
            return
        self._draft[index] = updated
        self._refresh_active_combo()

    def _add(self) -> None:
        form = ProviderForm(self._list_container, existing=self._draft)
        if form.dialog.exec() != QDialog.DialogCode.Accepted:
            return
        created = form.result_provider()
        if created is None:
            return
        self._draft.append(created)
        self.active_combo.blockSignals(True)
        try:
            self.active_combo.addItem(f"{created.name} · {created.model}")
            self.active_combo.setCurrentIndex(len(self._draft) - 1)
        finally:
            self.active_combo.blockSignals(False)
        self._render_list()

    def _delete(self, index: int) -> None:
        if len(self._draft) == 1:
            self._status_hint("至少要保留一个模型")
            return
        del self._draft[index]
        self._refresh_active_combo()

    def _status_hint(self, message: str) -> None:
        ui = _ui()
        dialog = ui.GlassDialog(self._list_container, acrylic=False)
        dialog.setWindowTitle("提示")
        dialog.setMinimumWidth(320)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)
        layout.addWidget(_row_label(message, size=14, wrap=True))
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(ui.button("知道了", dialog.accept))
        layout.addLayout(row)
        dialog.exec()

    def _test(self, index: int) -> None:
        provider = self._draft[index]
        self._status_hint(f"正在测试「{provider.name} · {provider.model}」…")
        ok, message = probe_provider(provider)
        self._status_hint(("✓ " if ok else "✗ ") + message)

    # ── 结果 ──────────────────────────────────────────────

    def providers(self) -> list[ProviderConfig]:
        return list(self._draft)

    def active_index(self) -> int:
        """当前选中项在草稿列表里的下标。

        直接读下拉框而不是另存一个字段：用户在下拉里换选择时（不点「使用」按钮）
        也应当算数，而 ``_collect`` 读的就是这个值。
        """
        return min(max(self.active_combo.currentIndex(), 0), max(0, len(self._draft) - 1))

    def providers_changed(self) -> bool:
        """按"将要落盘的内容"比较，而不是按对象身份——避免顺序相同却判成改动。"""
        return [provider_mapping(item) for item in self._original] != [
            provider_mapping(item) for item in self._draft
        ]


__all__ = [
    "CAPABILITY_LABELS",
    "CUSTOM_KEY",
    "PROTOCOL_CHOICES",
    "ModelsPage",
    "ProbeThread",
    "ProviderForm",
]
