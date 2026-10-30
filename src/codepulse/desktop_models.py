"""Provider cards and inline model settings, backed by validated ProviderConfig.

ProviderEditor presents preset/custom connections within the centered settings
page. Its editor owns connection validation and automatic model metadata.
Persistence belongs to config.save_providers; generation probes to llm.probe.
"""

from __future__ import annotations

from pathlib import Path
from copy import deepcopy
from dataclasses import replace
from typing import Callable

from PySide6.QtCore import QPoint, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from . import desktop_theme as theme
from .config import ConfigError, ProviderConfig, config_version, project_config_path, provider_mapping
from .desktop_popup import attach_popup_trigger_reset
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
        image_path: Path | None = None,
        video_path: Path | None = None,
        read_config: Callable | None = None,
        scope: str | None = None,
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
        # 模型清单范围（见 model_scope）：决定图片/视频配置跟着工作区还是跟着全局。
        self._scope = scope
        self._image_path = image_path or config_path
        self._video_path_hint = video_path
        from .image_generation import MappingSnapshot
        self._read_config = read_config or MappingSnapshot()
        self._image_error = None
        self._renamed_images = {}
        self._draft.extend(self._image_entries())
        self._original = list(self._draft)
        try:
            raw = self._read_config(self._image_path).get("image_generation", {})
            self._image_provider = raw.get("provider") if isinstance(raw, dict) else None
            self._image_provider = self._renamed_images.get(self._image_provider, self._image_provider)
        except (ConfigError, OSError):
            raw = {}
            self._image_provider = None
        self.image_defaults = {key: value for key, value in raw.items()
                               if key in {"size", "quality", "timeout", "backend", "comfyui"}} if isinstance(raw, dict) else {}
        self._original_image_defaults = deepcopy(self.image_defaults)
        self._original_image_provider = self._image_provider
        self._list_container: QWidget | None = None
        self._list_layout: QVBoxLayout | None = None
        self._editor = None
        self._generation = 0

    def _image_entries(self):
        """Read unified and legacy image models without writing on navigation."""
        from .config import _config_from_mapping, apply_config_trust
        from .image_generation import load_image_config
        images = []
        local_names = {cfg.name for cfg in self._draft}
        for path in dict.fromkeys((self._config_path, self._image_path)):
            try:
                data = apply_config_trust(self._read_config(path), path=path,
                                          project_root=self._project)
                raw_image = data.get("image_generation", {})
                selected = raw_image.get("provider") if isinstance(raw_image, dict) else None
                rows = []
                for row in data.get("providers", []):
                    if not isinstance(row, dict):
                        continue
                    name = row.get("name") or row.get("use")
                    if path == self._config_path:
                        if name in local_names:
                            continue
                    elif row.get("purpose") != "image" and (selected is None or name != selected):
                        continue
                    rows.append(row)
                if rows:
                    images = _config_from_mapping({"providers": rows}).providers
                    images = [replace(cfg, api_key=row.get("api_key") or cfg.api_key,
                                      headers=row.get("headers", cfg.headers)) for cfg, row in zip(images, rows)]
                    break
            except (ConfigError, OSError, TypeError) as exc:
                self._image_error = str(exc)
                continue
        if not images:
            try:
                # Only migrate an actual legacy connection. A normal chat
                # catalogue is already usable for images and needs no duplicate.
                raw = self._read_config(self._image_path).get("image_generation", {})
                config = (load_image_config(self._image_path, project_root=self._project)
                          if isinstance(raw, dict) and raw.get("model") else None)
                if config is not None and config.backend == "openai" and config.configured:
                    name = "image-service"
                    taken = {cfg.name for cfg in self._draft}
                    while name in taken:
                        name += "-image"
                    images = [ProviderConfig(name, "openai-compat", config.api_key, config.model,
                                             base_url=config.base_url, purpose="image",
                                             display_name="图片生成", connection_id=name)]
            except (ConfigError, OSError) as exc:
                self._image_error = str(exc)
        existing = {cfg.name for cfg in self._draft}
        groups = {cfg.connection_id or cfg.name for cfg in self._draft}
        imported_groups = {}
        result = []
        for cfg in images:
            if path == self._config_path and any(item.name == cfg.name for item in self._draft):
                continue
            name = cfg.name
            while name in existing:
                name += "-image"
            existing.add(name)
            self._renamed_images[cfg.name] = name
            group = cfg.connection_id or cfg.name
            if path != self._config_path:
                # Identical IDs in independent files need not be the same
                # connection. Never merge inherited credentials into a local one.
                if group not in imported_groups:
                    unique = group
                    while unique in groups:
                        unique += "-images"
                    imported_groups[group] = unique
                    groups.add(unique)
                group = imported_groups[group]
            result.append(replace(cfg, name=name, connection_id=group))
        return result

    # ── 组装 ──────────────────────────────────────────────

    def build(self, *, selected_name=None) -> AnimatedComboBox:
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
        self._refresh_active_combo(selected_name)

        section = _row_label("模型", size=14)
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
        section_row.addWidget(action("＋ 添加模型", self._add))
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
        self.image_combo = AnimatedComboBox(self._overview)
        self.image_combo.setObjectName("settingsImageModel")
        self.image_combo.setToolTip("生成图片时使用的默认模型")
        self.image_combo.currentIndexChanged.connect(self._select_image)
        overview.addWidget(self.image_combo)
        self._refresh_image_combo()
        from .desktop_comfyui import ComfyUISettings
        self.comfyui_settings = ComfyUISettings(self.image_defaults, self._save_image_backend, self._overview)
        overview.addWidget(self.comfyui_settings)
        self._load_video_settings(overview)
        self._editor_holder = QWidget()
        self._editor_layout = QVBoxLayout(self._editor_holder)
        self._editor_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._editor_holder)
        self._editor_holder.hide()

        from .desktop_provider_editor import FeedbackLabel
        # 页面级反馈行（如"配置文件尚未创建"）。连通性测试不在这里做——
        # 每个模型的「测试」在编辑表单的模型行上，结果也显示在那里。
        self._probe_status = FeedbackLabel()
        self._probe_status.setObjectName("modelConnectionStatus")
        if self._image_error:
            self._probe_status.setText("图片模型配置无法读取，请先修复配置文件：" + self._image_error)
        overview.addWidget(self._probe_status)
        layout.addStretch()

        self._render_list()
        clear_snapshot = getattr(self._read_config, 'clear', None)
        if clear_snapshot is not None:
            clear_snapshot()
        # Subsequent disk reloads must observe every external edit. The shared
        # snapshot is only for initial construction, never for live updates.
        from .image_generation import read_mapping
        self._read_config = read_mapping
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
        active = next((i for i, cfg in enumerate(self._draft)
                       if cfg.name == self.active_combo.currentData()), -1)
        row = QFrame()
        row.setObjectName("providerCard")
        outer = QVBoxLayout(row)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(4)
        header = QHBoxLayout()
        preset = resolve_provider(provider.provider)
        title = provider.display_name or (preset.label if preset else provider.name)
        header.addWidget(_styles().row_label(title, size=14, wrap=True))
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
        # 连通性测试只在编辑表单里做（每个模型行都有自己的「测试」按钮）：
        # 卡片这一层不再放测试入口，菜单只留删除。
        delete = menu.addAction('删除提供商', lambda: self._delete(index))
        delete.setEnabled(len(indices) < len(self._draft))
        attach_popup_trigger_reset(menu, more)
        header.addWidget(more)
        outer.addLayout(header)
        detail = note(self._model_summary(indices, active))
        detail.setToolTip(provider.base_url or '官方默认端点')
        outer.addWidget(detail)
        from .desktop_settings_style import finish_surface
        finish_surface(row)
        return row

    def _model_summary(self, indices, active: int) -> str:
        """卡片副标题：把这条连接下的模型都写出来，而不是只写当前那个。

        只写"共 N 个模型"时，用户根本看不到另一个模型叫什么。
        """
        models = [self._draft[i].model for i in indices]
        shown = '、'.join(models[:3]) + (f' 等 {len(models)} 个模型' if len(models) > 3 else '')
        return shown + (' · 当前使用' if active in indices else '')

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
            if combo.count():
                found = combo.findData(selected_name) if selected_name else -1
                combo.setCurrentIndex(found if found >= 0 else min(max(previous, 0), combo.count() - 1))
        finally:
            combo.blockSignals(False)
        self._render_list()
        if hasattr(self, "image_combo"):
            self._refresh_image_combo()

    def _refresh_image_combo(self):
        self.image_combo.blockSignals(True)
        try:
            self.image_combo.clear()
            for cfg in self._draft:
                self.image_combo.addItem("图片生成使用：" + cfg.model, cfg.name)
            selected = self.image_combo.findData(self.image_provider())
            self.image_combo.setCurrentIndex(max(0, selected))
            self.image_combo.setVisible(self.image_combo.count() > 1
                                        and self.image_defaults.get("backend") != "comfyui")
        finally:
            self.image_combo.blockSignals(False)

    def _select_image(self, *_):
        if self._image_error:
            self._refresh_image_combo()
            return
        previous = self._image_provider
        self._image_provider = self.image_combo.currentData()
        if self._notify() is False:
            self._image_provider = previous
            self._refresh_image_combo()

    def image_provider(self):
        names = {cfg.name for cfg in self._draft}
        if self._image_provider in names:
            return self._image_provider
        # Preserve an old image default until the first explicit model edit.
        legacy = next((cfg.name for cfg in self._draft if cfg.purpose == "image"), None)
        return legacy or (self._draft[0].name if self._draft else None)

    def _save_image_backend(self, values):
        previous = deepcopy(self.image_defaults)
        generation = self._generation
        self.image_defaults.update(deepcopy(values))
        self._saving_image_backend = True
        try:
            saved = self._notify()
        finally:
            self._saving_image_backend = False
        if saved is False:
            if self._generation == generation:
                self.image_defaults = previous
            return False
        self._refresh_image_combo()
        return True

    def _load_video_settings(self, overview):
        """读取视频工作流配置并挂上设置区；`replace_from_disk` 复用同一段。

        以前只有构造时读一次视频段：文件被别的写入者改过、页面整页重载之后，
        图片段跟着新内容走了、视频段还停在旧地址与旧工作流上——用户看到的是
        "配置改了但面板没变"，保存时还会把旧值写回去。
        """
        from .comfyui_video import video_config_path
        from .desktop_comfyui import ComfyUISettings
        self._video_path = self._video_path_hint or video_config_path(
            self._project, fallback=self._image_path, read_config=self._read_config,
            scope=self._scope)
        if "video_generation" not in self._read_config(self._video_path):
            self._video_path = self._config_path
        self._video_original = deepcopy(self._read_config(self._video_path).get("video_generation", {}))
        video = deepcopy(self._video_original) if isinstance(self._video_original, dict) else {}
        if not video.get("base_url"):
            video["base_url"] = self.comfyui_settings.server.text()
        self.video_defaults = video
        self.video_settings = ComfyUISettings({"backend": "comfyui", "comfyui": video},
                                              self._save_video_backend, self._overview, media="video")
        overview.addWidget(self.video_settings)
        self.comfyui_settings.server.textChanged.connect(self._share_comfy_address)

    def _reload_video_settings(self):
        """整页重载时只刷新视频区，不重建控件（重建会丢掉正在输入的草稿）。"""
        from .comfyui_video import video_config_path
        self._video_path = self._video_path_hint or video_config_path(
            self._project, fallback=self._image_path, read_config=self._read_config,
            scope=self._scope)
        if "video_generation" not in self._read_config(self._video_path):
            self._video_path = self._config_path
        self._video_original = deepcopy(self._read_config(self._video_path).get("video_generation", {}))
        video = deepcopy(self._video_original) if isinstance(self._video_original, dict) else {}
        if not video.get("base_url"):
            video["base_url"] = self.comfyui_settings.server.text()
        self.video_defaults = video
        self.video_settings.set_configuration({"backend": "comfyui", "comfyui": video})

    def _share_comfy_address(self, address):
        # Until a separate video connection is explicitly saved, inherit the
        # image server rather than making users enter the same address twice.
        if not isinstance(self._video_original, dict) or not self._video_original.get("base_url"):
            self.video_settings.server.setText(address)

    def _save_video_backend(self, values):
        from .comfyui_video import save_video_config
        previous_version = config_version(self._config_path)
        if self._video_path == self._config_path and previous_version != self._source_version:
            self.video_settings.status.setText("配置已被其他窗口修改，请重新打开设置后保存视频工作流。")
            return False
        try:
            save_video_config(self._video_path, values["comfyui"], expected=self._video_original)
        except (ConfigError, OSError) as exc:
            self.video_settings.status.setText(str(exc))
            return False
        self.video_defaults = deepcopy(values["comfyui"])
        self._video_original = deepcopy(self.video_defaults)
        if self._video_path == self._config_path and previous_version == self._source_version:
            self._source_version = config_version(self._config_path)
        self._notify()
        return True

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
        if self._close_editor() is False:
            return
        entries = [self._draft[i] for i in indices]
        credential = None
        if entries and self._config_path.exists():
            # Keep the raw environment reference when editing loaded configs.
            import os
            from .image_generation import read_mapping
            try:
                data = read_mapping(self._config_path)
                for raw in data.get('providers', []):
                    if (raw.get('name') or raw.get('use')) == entries[0].name:
                        value = raw.get('api_key', '')
                        if isinstance(value, str) and '$' in value and os.path.expandvars(value) == entries[0].api_key:
                            credential = value
            except (OSError, ValueError, TypeError, AttributeError, ConfigError):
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
            if self._editor.flush_pending() is False:
                return False
            self._editor._autosave.stop()
            self._editor.panel.hide()
            self._editor.panel.deleteLater()
            self._editor = None
        self._editor_holder.hide()
        self._overview.show()
        return True

    def flush_pending(self):
        return self._editor.flush_pending() if self._editor is not None else True

    def _save_editor(self, indices, entries):
        if self._image_error:
            self._editor._status.setText("尚未保存 · 图片模型配置无法读取：" + self._image_error)
            return False
        previous = list(self._draft)
        generation = self._generation
        original_selection = selected_name = self.active_combo.currentData()
        start = min(indices) if indices else len(self._draft)
        self._draft = [cfg for i, cfg in enumerate(self._draft) if i not in indices]
        self._draft[start:start] = entries
        if not self._draft:
            self._draft = previous
            self._editor._status.setText("至少要保留一个模型。")
            return False
        if indices and selected_name in {previous[i].name for i in indices}:
            if selected_name not in {cfg.name for cfg in entries}:
                selected_name = entries[0].name if entries else None
        self._refresh_active_combo(entries[0].name if entries and not indices else selected_name)
        if self._notify() is False:
            if self._generation != generation:
                return False  # Another writer changed the file; callback loaded its new list.
            self._draft = previous
            self._refresh_active_combo(original_selection)
            self._editor._status.setText("保存失败，请检查配置文件后重试；表单内容已保留。")
            return False
        # Keep editing the same connection after every save, including additions
        # and removals that change its span in the model list.
        indices[:] = range(start, start + len(entries))
        self._editor.existing = self._draft
        self._render_list()
        return True

    def _open_config(self):
        if not self._config_path.exists():
            self._probe_status.setText("配置文件尚未创建，保存第一个提供商后即可打开。")
            return
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._config_path))):
            self._probe_status.setText(f"无法打开配置文件：{self._config_path}")

    def _config_action_text(self) -> str:
        from .model_scope import is_user_level
        if is_user_level(self._config_path):
            return "打开全局配置"
        return "打开工作区配置" if self._config_path == project_config_path(self._project) else "打开模型配置"

    def _delete(self, index: int) -> None:
        if self._image_error:
            self._probe_status.setText("尚未保存 · 图片模型配置无法读取：" + self._image_error)
            return
        provider = self._draft[index]
        group = provider.connection_id or provider.name
        indices = [i for i, cfg in enumerate(self._draft) if (cfg.connection_id or cfg.name) == group]
        if len(indices) == len(self._draft):
            self._status_hint("至少要保留一个模型")
            return
        if self._close_editor() is False:
            return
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
        return self.image_defaults != self._original_image_defaults or self._image_provider != self._original_image_provider or [provider_mapping(item) for item in self._original] != [
            provider_mapping(item) for item in self._draft
        ]

    def trusted_sections(self) -> tuple[str, ...]:
        """按本次操作划分授权，普通模型保存不确认原样保留的 ComfyUI 地址。"""
        sections = []
        if [provider_mapping(item) for item in self._original] != [provider_mapping(item) for item in self._draft]:
            sections.append("providers")
        if getattr(self, "_saving_image_backend", False):
            sections.append("image_generation")
        return tuple(sections)

    def mark_saved(self) -> None:
        """成功落盘后，草稿成为新的比较基线。"""
        self._original = [_as_provider_config(item) for item in self._draft]
        self._source_version = config_version(self._config_path)
        self._original_image_provider = self._image_provider
        self._original_image_defaults = deepcopy(self.image_defaults)

    def replace_from_disk(self, providers: list[ProviderConfig], index: int, path: Path) -> None:
        """Discard a stale settings draft after another writer changed the file."""
        self._generation += 1
        if self._editor is not None:
            self._editor._autosave.stop()
            self._editor._pending_save = False
        self._close_editor()
        self._config_path = path
        self._source_version = config_version(path)
        self._draft = [_as_provider_config(item) for item in providers]
        self._image_path = path
        self._image_error = None
        self._renamed_images = {}
        self._draft.extend(self._image_entries())
        from .image_generation import read_mapping
        raw = read_mapping(path).get("image_generation", {})
        self._image_provider = raw.get("provider") if isinstance(raw, dict) else None
        self._image_provider = self._renamed_images.get(self._image_provider, self._image_provider)
        self.image_defaults = {key: value for key, value in raw.items()
                               if key in {"size", "quality", "timeout", "backend", "comfyui"}} if isinstance(raw, dict) else {}
        self._original_image_defaults = deepcopy(self.image_defaults)
        self.comfyui_settings.set_configuration(self.image_defaults)
        self._reload_video_settings()
        self._original_image_provider = self._image_provider
        self._original = list(self._draft)
        self._open_config_button.setText(self._config_action_text())
        self._open_config_button.setToolTip(
            f"配置文件：{path}\n仅更新模型配置，MCP 与其他配置保持不变。")
        self._refresh_active_combo()
        self.active_combo.blockSignals(True)
        try:
            self.active_combo.setCurrentIndex(min(max(index, 0), max(0, self.active_combo.count() - 1)))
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
