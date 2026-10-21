"""Provider cards and inline model settings, backed by validated ProviderConfig.

ProviderEditor presents preset/custom connections within the centered settings
page. Its editor owns connection validation and advanced model controls.
Persistence belongs to config.save_providers; generation probes to llm.probe.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QPoint, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from . import desktop_theme as theme
from .config import ConfigError, ProviderConfig, config_version, project_config_path, provider_mapping
from .desktop_ui import AnimatedComboBox
from .llm.probe import probe_provider
from .provider_catalog import resolve_provider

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


# ───────── 「模型」设置页 ─────────

class ModelsPage:
    """Centered provider cards with isolated inline edit drafts.

    The composer selects the active model. A connection is published only when
    its editor is saved; a failed write retains both the old list and the draft.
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
        notify: Callable[[], None] | None = None,
    ) -> None:
        self._layout = layout
        self._card = card
        self._setting_row = setting_row
        self._notify = notify if callable(notify) else (lambda: None)
        # 编辑走"整条替换"，不会原地改到 window.providers 里的对象，所以浅拷贝就够。
        self._original = [_as_provider_config(item) for item in providers]
        self._draft = [_as_provider_config(item) for item in providers]
        self._config_path = config_path
        self._source_version = config_version(config_path)
        self._project = project
        self._list_container: QWidget | None = None
        self._list_layout: QVBoxLayout | None = None
        self._editor = None
        self._connection_status = {}
        self._generation = 0

    # ── 组装 ──────────────────────────────────────────────

    def build(self) -> AnimatedComboBox:
        ui = _ui()
        layout = self._layout

        self._overview = QWidget()
        self._overview.setProperty('settingsCategory', self._layout.parentWidget().property('settingsCategory'))
        overview = QVBoxLayout(self._overview)
        overview.setContentsMargins(0, 0, 0, 0)
        overview.setSpacing(16)
        layout.addWidget(self._overview)
        # The composer owns model switching. Keep the selection as page state so
        # adding/removing a connection still preserves the active model, without
        # exposing a second "default model" control in settings.
        self.active_combo = AnimatedComboBox(self._overview)
        self.active_combo.setObjectName("settingsProviderState")
        self.active_combo.hide()
        self.active_combo.currentIndexChanged.connect(lambda _index: self._render_list())
        self.active_combo.currentIndexChanged.connect(lambda _index: self._notify())
        self._refresh_active_combo()

        section = _row_label("模型提供商", size=14)
        section.setObjectName("settingsSectionTitle")
        overview.addSpacing(4)
        section_row = QHBoxLayout()
        section_row.addWidget(section)
        section_row.addStretch()
        from .desktop_provider_editor import action
        open_config = action(self._config_action_text(), self._open_config)
        self._open_config_button = open_config
        open_config.setToolTip(f"配置文件：{self._config_path}\n仅更新模型配置，MCP 与其他配置保持不变。")
        section_row.addWidget(open_config)
        section_row.addWidget(action("＋ 添加提供商", self._add))
        overview.addLayout(section_row)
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
        overview.addWidget(holder)
        self._editor_holder = QWidget()
        self._editor_layout = QVBoxLayout(self._editor_holder)
        self._editor_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._editor_holder)
        self._editor_holder.hide()

        from .desktop_provider_editor import FeedbackLabel
        self._probe_status = FeedbackLabel()
        self._probe_status.setObjectName("modelConnectionStatus")
        overview.addWidget(self._probe_status)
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
                widget.hide()
                widget.deleteLater()
        if not self._draft:
            empty = _row_label("尚未配置模型提供商，点击「＋ 添加提供商」开始。", muted=True, size=13, wrap=True)
            self._list_layout.addWidget(empty)
            return
        groups = {}
        for index, provider in enumerate(self._draft):
            groups.setdefault(provider.connection_id or provider.name, []).append(index)
        for indices in groups.values():
            self._list_layout.addWidget(self._provider_row(indices[0], self._draft[indices[0]], indices))

    def _provider_row(self, index: int, provider: ProviderConfig, indices=None) -> QWidget:
        from .desktop_provider_editor import action, note, ProviderMoreButton
        indices = indices or [index]
        row = QFrame()
        row.setObjectName("providerCard")
        outer = QVBoxLayout(row)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(4)
        header = QHBoxLayout()
        preset = resolve_provider(provider.provider)
        title = provider.display_name or (preset.label if preset else provider.name)
        header.addWidget(_styles().row_label(title, size=14, wrap=True))
        status = self._connection_status.get(provider.connection_id or provider.name)
        status_label = note("● 连接正常" if status is True else "● 连接失败" if status is False else "● 未测试")
        if status is not None:
            theme.style_widget(status_label, 'color:@positive;' if status else 'color:@danger;')
        status_label.setVisible(status is not None)
        header.addWidget(status_label)
        header.addStretch()
        header.addWidget(action("编辑", lambda: self._edit(index)))
        from PySide6.QtWidgets import QMenu
        more = ProviderMoreButton()
        more.setObjectName('providerAction')
        more.setCursor(Qt.CursorShape.PointingHandCursor)
        more.clicked.connect(lambda: menu.popup(more.mapToGlobal(QPoint(0, more.height()))))
        more.setAccessibleName(f'{title}的更多操作')
        more.setFixedWidth(34)
        menu = QMenu(more)
        theme.style_widget(menu, 'QMenu { background:@sheet; color:@ink; border:1px solid @border; padding:5px; }'
                           'QMenu::item { padding:7px 16px; border-radius:6px; }'
                           'QMenu::item:selected { background:@hover; }'
                           'QMenu::item:disabled { color:@faint; }')
        menu.addAction('测试连接', lambda: self._test(index))
        delete = menu.addAction('删除提供商', lambda: self._delete(index))
        delete.setEnabled(len(self._draft) > len(indices))
        header.addWidget(more)
        outer.addLayout(header)
        active = self.active_index()
        model = self._draft[active].model if active in indices else provider.model
        description = (model if model != title else '') + (f' · 共 {len(indices)} 个模型' if len(indices) > 1 else '')
        description += (' · ' if description else '') + '当前使用' if active in indices else ''
        detail = note(description)
        detail.setToolTip(provider.base_url or '官方默认端点')
        outer.addWidget(detail)
        from .desktop_settings_style import finish_surface
        finish_surface(row)
        return row

    # ── 交互 ──────────────────────────────────────────────

    def _refresh_active_combo(self, selected_name=None) -> None:
        """重建下拉项。阻断信号：重建过程中索引会来回跳，不该触发重渲染。"""
        combo = self.active_combo
        previous = combo.currentIndex()
        selected_name = selected_name or combo.currentData()
        combo.blockSignals(True)
        try:
            combo.clear()
            for provider in self._draft:
                combo.addItem(provider.model, provider.name)
            if self._draft:
                found = combo.findData(selected_name) if selected_name else -1
                combo.setCurrentIndex(found if found >= 0 else min(max(previous, 0), len(self._draft) - 1))
        finally:
            combo.blockSignals(False)
        self._render_list()

    def _use(self, index: int) -> None:
        if index == self.active_combo.currentIndex():
            self._render_list()
            return
        self.active_combo.setCurrentIndex(index)  # 信号回调里会重渲染

    def _edit(self, index: int) -> None:
        provider = self._draft[index]
        group = provider.connection_id or provider.name
        indices = [i for i, cfg in enumerate(self._draft) if (cfg.connection_id or cfg.name) == group]
        self._open_editor(indices)

    def _add(self) -> None:
        self._open_editor([])

    def _open_editor(self, indices):
        from .desktop_provider_editor import ProviderEditor
        self._close_editor()
        entries = [self._draft[i] for i in indices]
        credential = None
        if entries and self._config_path.exists():
            # Keep the raw environment reference when editing loaded configs.
            import os
            import yaml
            try:
                data = yaml.safe_load(self._config_path.read_text(encoding='utf-8')) or {}
                for raw in data.get('providers', []):
                    if (raw.get('name') or raw.get('use')) == entries[0].name:
                        value = raw.get('api_key', '')
                        if isinstance(value, str) and '$' in value and os.path.expandvars(value) == entries[0].api_key:
                            credential = value
            except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
                pass  # Saving still reports malformed/unwritable config files.
        self._editor = ProviderEditor(self._editor_holder, existing=self._draft,
            editing=entries, credential=credential,
            on_save=lambda entries: self._save_editor(indices, entries), on_cancel=self._close_editor)
        self._editor_layout.addWidget(self._editor.panel)
        self._overview.hide()
        self._editor_holder.show()
        from .desktop_settings_style import finish_surface
        finish_surface(self._editor.panel)
        from PySide6.QtWidgets import QAbstractScrollArea
        ancestor = self._editor_holder.parentWidget()
        while ancestor is not None and not isinstance(ancestor, QAbstractScrollArea):
            ancestor = ancestor.parentWidget()
        if isinstance(ancestor, QScrollArea):
            from shiboken6 import isValid
            anchor = self._editor._tabs
            def reveal_editor():
                if isValid(ancestor) and isValid(anchor):
                    target = self._editor_holder.mapTo(ancestor.widget(), QPoint()).y()-24
                    ancestor.verticalScrollBar().setValue(max(0, target))
            QTimer.singleShot(0, reveal_editor)

    def _close_editor(self):
        if self._editor is not None:
            self._editor.panel.hide()
            self._editor.panel.deleteLater()
            self._editor = None
        self._editor_holder.hide()
        self._overview.show()

    def _save_editor(self, indices, entries):
        previous = list(self._draft)
        generation = self._generation
        original_selection = selected_name = self.active_combo.currentData()
        start = min(indices) if indices else len(self._draft)
        self._draft = [cfg for i, cfg in enumerate(self._draft) if i not in indices]
        self._draft[start:start] = entries
        if indices and selected_name in {previous[i].name for i in indices}:
            if selected_name not in {cfg.name for cfg in entries}:
                selected_name = entries[0].name
        self._refresh_active_combo(entries[0].name if not indices else selected_name)
        if self._notify() is False:
            if self._generation != generation:
                return  # Another writer changed the file; callback loaded its new list.
            self._draft = previous
            self._refresh_active_combo(original_selection)
            self._editor._status.setText("保存失败，请检查配置文件后重试；表单内容已保留。")
            return
        for cfg in entries:
            self._connection_status.pop(cfg.connection_id or cfg.name, None)
        self._close_editor()
        self._render_list()

    def _open_config(self):
        if not self._config_path.exists():
            self._probe_status.setText("配置文件尚未创建，保存第一个提供商后即可打开。")
            return
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._config_path))):
            self._probe_status.setText(f"无法打开配置文件：{self._config_path}")

    def _config_action_text(self) -> str:
        return ("打开工作区配置" if self._config_path == project_config_path(self._project)
                else "打开模型配置")

    def _delete(self, index: int) -> None:
        provider = self._draft[index]
        group = provider.connection_id or provider.name
        indices = [i for i, cfg in enumerate(self._draft) if (cfg.connection_id or cfg.name) == group]
        if len(self._draft) == len(indices):
            self._status_hint("至少要保留一个模型")
            return
        self._close_editor()
        previous = list(self._draft)
        generation = self._generation
        selected_name = self.active_combo.currentData()
        self._draft = [cfg for i, cfg in enumerate(self._draft) if i not in indices]
        self._refresh_active_combo()
        if self._notify() is False:
            if self._generation != generation:
                return
            self._draft = previous
            self._refresh_active_combo(selected_name)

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
        if getattr(self, "_probe", None) is not None and self._probe.isRunning():
            return
        provider = self._draft[index]
        from .desktop_provider_editor import ProviderEditor
        try:
            request_config = ProviderEditor._request_config(provider)
        except (ConfigError, ValueError):
            self._probe_status.setText("请检查密钥与环境变量引用后再测试连接。")
            return
        self._probe_status.setText(f"正在测试 {provider.model}…")
        from PySide6.QtWidgets import QApplication
        from shiboken6 import isValid
        job = ProbeThread(request_config, QApplication.instance())
        self._probe = job
        # The request may finish after this settings page has closed.
        def done(ok, message):
            if isValid(self._probe_status):
                self._probe_status.setText(("✓ 连接成功 · " if ok else "× 连接失败 · ")
                                          + provider.model + ' · ' + ProviderEditor._probe_message(request_config, message))
                if provider in self._draft:
                    self._connection_status[provider.connection_id or provider.name] = ok
                    self._render_list()
        job.finished_with.connect(done)
        QApplication.instance().aboutToQuit.connect(job.wait)
        def cleanup():
            if self._probe is job:
                self._probe = None
        job.finished.connect(cleanup)
        job.finished.connect(job.deleteLater)
        job.start()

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

    def mark_saved(self) -> None:
        """成功落盘后，草稿成为新的比较基线。"""
        self._original = [_as_provider_config(item) for item in self._draft]
        self._source_version = config_version(self._config_path)

    def replace_from_disk(self, providers: list[ProviderConfig], index: int, path: Path) -> None:
        """Discard a stale settings draft after another writer changed the file."""
        self._generation += 1
        self._close_editor()
        self._config_path = path
        self._source_version = config_version(path)
        self._draft = [_as_provider_config(item) for item in providers]
        self._original = list(self._draft)
        self._open_config_button.setText(self._config_action_text())
        self._open_config_button.setToolTip(
            f"配置文件：{path}\n仅更新模型配置，MCP 与其他配置保持不变。")
        self._refresh_active_combo()
        self.active_combo.blockSignals(True)
        try:
            self.active_combo.setCurrentIndex(min(max(index, 0), max(0, len(self._draft) - 1)))
        finally:
            self.active_combo.blockSignals(False)
        self._render_list()

    def source_version(self) -> str | None:
        return self._source_version

    def config_path(self) -> Path:
        return self._config_path


__all__ = [
    "CAPABILITY_LABELS",
    "PROTOCOL_CHOICES",
    "ModelsPage",
    "ProbeThread",
]
