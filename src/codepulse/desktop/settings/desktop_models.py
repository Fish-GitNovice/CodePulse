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

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout, QWidget)

from codepulse.config import ConfigError, ProviderConfig, config_version, provider_mapping, user_config_path
from codepulse.desktop.theme.desktop_ui import AnimatedComboBox
from codepulse.llm.probe import probe_provider
from codepulse.provider_catalog import infer_provider_key, model_display_name, resolve_provider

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
    from codepulse.desktop import desktop_glass

    return desktop_glass


def _styles():
    """设置页控件样式与 desktop_panels 共用一处，避免两套观感各自漂移。

    延迟 import：desktop_panels 在 build 里会引用本模块，模块级互相 import 会成环。
    """
    from codepulse.desktop.shell import desktop_panels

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


def provider_icon(provider: ProviderConfig) -> str:
    """列表行该用哪张图标：目录 key → 目录 icon；手写配置靠地址反推。"""
    from codepulse.desktop.settings.desktop_model_icons import provider_icon_name

    preset = resolve_provider(provider.provider) if provider.provider else None
    if preset is None:
        # 手写配置里没有 provider 字段，只能按端点/厂商反推（同一家网关的
        # 不同套餐地址不同，反推不到就退回首字母徽标）。
        preset = resolve_provider(infer_provider_key(provider.base_url or "", provider.model))
    return provider_icon_name(preset.icon if preset is not None else "")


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
        user_config: Path | None = None,
        notify: Callable[[], None] | None = None,
        image_path: Path | None = None,
        video_path: Path | None = None,
        read_config: Callable | None = None,
        scope: str | None = None,
        heading_actions=None,
        config_warnings: tuple[str, ...] = (),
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
        self._user_file = user_config_path(user_config)
        self._user_version = config_version(self._user_file)
        self._project = project
        # 模型清单范围（见 model_scope）：决定图片/视频配置跟着工作区还是跟着全局。
        self._scope = scope
        self._image_path = image_path or config_path
        self._video_path_hint = video_path
        from codepulse.media.image_generation import MappingSnapshot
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
        self._editor_dialog = None
        self._editor_slot = None
        self._heading_actions = heading_actions
        self._config_warnings_source = tuple(config_warnings or ())
        self._config_warnings_label = None
        self._generation = 0

    def _image_entries(self):
        """Read unified and legacy image models without writing on navigation."""
        from codepulse.config import _config_from_mapping, apply_config_trust
        from codepulse.media.image_generation import load_image_config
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
                    elif path == self._user_file and name in local_names:
                        # Already present in the merged catalogue. Importing it again
                        # would create a second, renamed copy on the next save.
                        continue
                    elif row.get("purpose") != "image" and (selected is None or name != selected):
                        continue
                    rows.append(row)
                if rows:
                    from codepulse.config_secrets import open_provider
                    images = _config_from_mapping({"providers": rows}, config_path=path).providers
                    rows = [open_provider(path, row) for row in rows]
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

        from codepulse.desktop.settings.desktop_provider_editor import FeedbackLabel, action
        self._config_warnings_label = FeedbackLabel()
        self._config_warnings_label.setObjectName("modelConfigWarnings")
        overview.addWidget(self._config_warnings_label)

        holder = QFrame()
        holder.setObjectName("settingsModelList")
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(14)
        self._list_container = QWidget()
        self._list_layout = QVBoxLayout(self._list_container)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(14)
        holder_layout.addWidget(self._list_container)
        # 虚线空槽：列表末尾永远留一个"还没填的卡片"，比在标题行挤一个按钮好找。
        # 边框走样式表的**实线**（圆角 14）：虚线边框 Qt 会把圆角单独画成实线弧，
        # 弧和直边相位接不上，两端就成了一道缺口。
        self._add_row = action("＋ 添加模型提供商", self._add)
        self._add_row.setObjectName("providerAddRow")
        self._add_row.setMinimumHeight(52)
        self._add_row.setAccessibleName("添加模型提供商")
        holder_layout.addWidget(self._add_row)
        overview.addWidget(holder)

        # 添加/编辑在这里内联展开，不再是独立弹窗：草稿与卡片同屏，取消就是收起。
        self._editor_slot = QWidget()
        editor_slot = QVBoxLayout(self._editor_slot)
        editor_slot.setContentsMargins(0, 0, 0, 0)
        editor_slot.setSpacing(0)
        self._editor_slot.hide()
        overview.addWidget(self._editor_slot)

        from codepulse.desktop.settings.desktop_provider_editor import divider
        overview.addWidget(divider())
        # 图片/视频两套生成配置以前是直接摊在页面上的表单（标签 + 下拉 + 输入框
        # + 两个深色大按钮），和上面那排卡片完全不是一套语言。现在收进「多模态
        # 生成引擎」一节：两张状态卡片，点「配置」才在卡片里展开表单。
        self.image_combo = AnimatedComboBox(self._overview)
        self.image_combo.setObjectName("settingsImageModel")
        self.image_combo.setToolTip("默认生图模型")
        self.image_combo.currentIndexChanged.connect(self._select_image)
        self._refresh_image_combo()
        from codepulse.desktop.settings.desktop_comfyui import ComfyUISettings, MediaEngineSection
        self._media_section = MediaEngineSection(self._overview)
        self._media_section.sync_toggled.connect(self._toggle_shared_address)
        overview.addWidget(self._media_section)
        self.comfyui_settings = ComfyUISettings(self.image_defaults, self._save_image_backend,
                                                self._media_section, model_combo=self.image_combo)
        self._media_section.add_card(self.comfyui_settings)
        self._load_video_settings(self._media_section)

        self._probe_status = FeedbackLabel()
        self._probe_status.setObjectName("modelConnectionStatus")
        if self._image_error:
            self._probe_status.setText("图片模型配置无法读取，请先修复配置文件：" + self._image_error)
        overview.addWidget(self._probe_status)
        layout.addStretch()

        from codepulse.desktop.settings.desktop_settings_style import bind_crisp_surfaces
        bind_crisp_surfaces(self._overview)
        self._render_list()
        self._refresh_config_warnings()
        clear_snapshot = getattr(self._read_config, 'clear', None)
        if clear_snapshot is not None:
            clear_snapshot()
        # Subsequent disk reloads must observe every external edit. The shared
        # snapshot is only for initial construction, never for live updates.
        from codepulse.media.image_generation import read_mapping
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
            empty = _row_label("尚未配置模型提供商，点击下方「添加模型提供商」开始接入。",
                               muted=True, size=13, wrap=True)
            self._list_layout.addWidget(empty)
            return
        groups = {}
        for index, provider in enumerate(self._draft):
            groups.setdefault(provider.connection_id or provider.name, []).append(index)
        for indices in groups.values():
            self._list_layout.addWidget(self._provider_row(indices[0], self._draft[indices[0]], indices))
        self._refresh_config_warnings()

    def _refresh_config_warnings(self) -> None:
        """把配置里的实质性风险（缺失 base_url、疑似占位短密钥、旧 name: 漂移）呈现给用户。"""
        label = self._config_warnings_label
        if label is None:
            return
        from codepulse.provider_catalog import is_loopback_url
        issues: list[str] = []
        for cfg in self._draft:
            preset = resolve_provider(cfg.provider) if cfg.provider else None
            display = cfg.display_name or (preset.label if preset else cfg.name)
            if cfg.protocol == "openai-compat" and preset is None and not cfg.base_url:
                issues.append(f"「{display}」未配置 API 地址，将默认请求 api.openai.com，请点击编辑补充地址。")
            requires_key = preset.api_key_required if preset is not None else not is_loopback_url(cfg.base_url or "")
            key = str(cfg.api_key or "").strip()
            if requires_key and key and key != "local" and not key.startswith("$") and len(key) < 12:
                issues.append(f"「{display}」的 API 密钥仅 {len(key)} 字符，疑似无效或占位值，请核对。")
        for warning in self._config_warnings_source:
            if "仅写了 name:" in warning and warning not in issues:
                issues.append(warning)
        if issues:
            # 最多展示前 2 条，避免长文本撑爆顶部区域。
            shown = list(dict.fromkeys(issues))[:2]
            label.set_state("warn", "\n".join(shown))
        else:
            label.clear()

    def _provider_row(self, index: int, provider: ProviderConfig, indices=None) -> QWidget:
        from codepulse.desktop.settings.desktop_provider_editor import action
        indices = indices or [index]
        row = QFrame()
        row.setObjectName("providerCard")
        row.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        row.setMinimumHeight(64)
        # 单行卡片：名字 + 状态点 + （多个模型时）数量 + 编辑 / 删除。
        # 模型名不再平铺在卡片上——一长串省略号是最显脏的一处，模型清单
        # 交给 tooltip 和编辑面板。
        outer = QHBoxLayout(row)
        outer.setContentsMargins(18, 0, 18, 0)
        outer.setSpacing(10)
        preset = resolve_provider(provider.provider)
        title = provider.display_name or (preset.label if preset else provider.name)
        label = QLabel(title)
        label.setObjectName("providerCardTitle")
        label.setProperty("settingsWeight", 500)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(0)
        label.setToolTip(title)
        outer.addWidget(label)
        dot = QWidget()
        dot.setObjectName("providerCardDot")
        dot.setFixedSize(10, 10)
        dot.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        dot.setToolTip("已配置")
        outer.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        models = [self._draft[i].model if model_display_name(self._draft[i]) == self._draft[i].model
                  else f"{model_display_name(self._draft[i])} ({self._draft[i].model})"
                  for i in indices]
        if len(models) > 1:
            count = QLabel(f"{len(models)} 个模型")
            count.setObjectName("providerCardCount")
            count.setToolTip("\n".join(models))
            outer.addWidget(count, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addStretch()
        edit = action("编辑", lambda: self._edit(index))
        edit.setObjectName("providerEdit")
        edit.setMinimumWidth(54)
        edit.setMinimumHeight(34)
        edit.setAccessibleName(f"编辑 {title}")
        outer.addWidget(edit)
        delete = QPushButton("删除")
        delete.setObjectName("providerDelete")
        delete.setCursor(Qt.CursorShape.PointingHandCursor)
        delete.setMinimumHeight(34)
        delete.setMinimumWidth(48)
        delete.setFlat(True)
        delete.setAccessibleName(f"删除 {title}")
        delete.setToolTip("删除提供商")
        # 最后一条连接不能删：删光了设置页就没有任何模型可选。
        delete.setEnabled(len(indices) < len(self._draft))
        delete.clicked.connect(lambda _checked=False: self._delete(index))
        outer.addWidget(delete)
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        finish_surface(row)
        return row

    def _model_summary(self, indices, active: int) -> str:
        """这条连接下的模型清单（tooltip / 无障碍文本用）。"""
        models = [model_display_name(self._draft[i]) for i in indices]
        return '、'.join(models) + (' · 当前使用' if active in indices else '')

    # ── 交互 ──────────────────────────────────────────────

    def _refresh_active_combo(self, selected_name=None, *, selected_model=None) -> None:
        """重建下拉项。阻断信号：重建过程中索引会来回跳，不该触发重渲染。"""
        combo = self.active_combo
        previous = combo.currentIndex()
        if isinstance(selected_name, tuple):
            selected_name, selected_model = selected_name
        elif selected_name is None:
            selected_name = combo.currentData()
            if selected_model is None:
                selected_model = combo.currentData(Qt.ItemDataRole.ToolTipRole)
        combo.blockSignals(True)
        try:
            combo.clear()
            for provider in self._draft:
                combo.addItem(model_display_name(provider), provider.name)
                combo.setItemData(combo.count() - 1, provider.model, Qt.ItemDataRole.ToolTipRole)
            if combo.count():
                found = -1
                if selected_name and selected_model:
                    found = next(
                        (i for i in range(combo.count())
                         if combo.itemData(i) == selected_name
                         and combo.itemData(i, Qt.ItemDataRole.ToolTipRole) == selected_model),
                        -1,
                    )
                if found < 0 and selected_name:
                    found = combo.findData(selected_name)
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
                self.image_combo.addItem(model_display_name(cfg), cfg.name)
                self.image_combo.setItemData(self.image_combo.count() - 1, cfg.model,
                                            Qt.ItemDataRole.ToolTipRole)
            selected = self.image_combo.findData(self.image_provider())
            self.image_combo.setCurrentIndex(max(0, selected))
            # 只有一个模型时没有可选项，整行不露脸（卡片按这个状态决定要不要挂出来）。
            self.image_combo.setVisible(self.image_combo.count() > 1)
            self.image_combo.setEnabled(self.image_combo.count() > 1)
        finally:
            self.image_combo.blockSignals(False)
        card = getattr(self, "comfyui_settings", None)
        if card is not None:
            card.refresh_model_row()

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
        self._sync_shared_address()
        return True

    def _load_video_settings(self, section):
        """读取视频工作流配置并挂上设置区；`replace_from_disk` 复用同一段。

        以前只有构造时读一次视频段：文件被别的写入者改过、页面整页重载之后，
        图片段跟着新内容走了、视频段还停在旧地址与旧工作流上——用户看到的是
        "配置改了但面板没变"，保存时还会把旧值写回去。
        """
        from codepulse.media.comfyui_video import video_config_path
        from codepulse.desktop.settings.desktop_comfyui import ComfyUISettings
        self._video_path = self._video_path_hint or video_config_path(
            self._project, fallback=self._image_path, read_config=self._read_config,
            scope=self._scope)
        if "video_generation" not in self._read_config(self._video_path):
            self._video_path = self._config_path
        self._video_original = deepcopy(self._read_config(self._video_path).get("video_generation", {}))
        video = deepcopy(self._video_original) if isinstance(self._video_original, dict) else {}
        if not video.get("base_url"):
            video["base_url"] = self.comfyui_settings.server.text()
            for key, value in self.comfyui_settings.saved_auth().items():
                video.setdefault(key, value)
        self.video_defaults = video
        self.video_settings = ComfyUISettings({"backend": "comfyui", "comfyui": video},
                                              self._save_video_backend, section, media="video")
        section.add_card(self.video_settings)
        self.comfyui_settings.server.textChanged.connect(self._share_comfy_address)
        self.comfyui_settings.auth_user.textChanged.connect(self._share_comfy_auth)
        self.comfyui_settings.auth_password.textChanged.connect(self._share_comfy_auth)
        self._sync_shared_address()

    def _reload_video_settings(self):
        """整页重载时只刷新视频区，不重建控件（重建会丢掉正在输入的草稿）。"""
        from codepulse.media.comfyui_video import video_config_path
        self._video_path = self._video_path_hint or video_config_path(
            self._project, fallback=self._image_path, read_config=self._read_config,
            scope=self._scope)
        if "video_generation" not in self._read_config(self._video_path):
            self._video_path = self._config_path
        self._video_original = deepcopy(self._read_config(self._video_path).get("video_generation", {}))
        video = deepcopy(self._video_original) if isinstance(self._video_original, dict) else {}
        if not video.get("base_url"):
            video["base_url"] = self.comfyui_settings.server.text()
            for key, value in self.comfyui_settings.saved_auth().items():
                video.setdefault(key, value)
        self.video_defaults = video
        self.video_settings.set_configuration({"backend": "comfyui", "comfyui": video})
        self._sync_shared_address()

    def _video_shares_image(self):
        """视频是否还在复用图片的 ComfyUI 地址。

        判据就是"视频自己保存过地址没有、保存的是不是图片那一个"：这样开关
        永远和配置文件说同一句话，不需要再存一份状态。
        """
        saved = (self._video_original.get("base_url")
                 if isinstance(self._video_original, dict) else None)
        if not saved or not isinstance(saved, str):
            return True
        return saved.rstrip("/") == self.comfyui_settings.saved_address()

    def _sync_shared_address(self):
        shared = self._video_shares_image()
        self._media_section.set_shared(shared)
        self.video_settings.set_inherited(shared)
        if shared:
            self.video_settings.server.setText(self.comfyui_settings.server.text())
            self.video_settings.set_auth_text(*self.comfyui_settings.auth_text())

    def _toggle_shared_address(self, checked):
        if checked:
            self.video_settings.server.setText(self.comfyui_settings.server.text())
            self.video_settings.set_auth_text(*self.comfyui_settings.auth_text())
        self.video_settings.set_inherited(bool(checked))

    def _share_comfy_address(self, address):
        # Until a separate video connection is explicitly saved, inherit the
        # image server rather than making users enter the same address twice.
        if self._media_section.sync.isChecked():
            self.video_settings.server.setText(address)

    def _share_comfy_auth(self, *_):
        """地址联动时认证也跟着联动：同一个服务不可能只有地址相同、密码不同。"""
        if self._media_section.sync.isChecked():
            self.video_settings.set_auth_text(*self.comfyui_settings.auth_text())

    def _save_video_backend(self, values):
        from codepulse.media.comfyui_video import save_video_config
        previous_version = config_version(self._video_path)
        if ((self._video_path == self._config_path and previous_version != self._source_version)
                or (self._video_path == self._user_file and previous_version != self._user_version)):
            self.video_settings.status.setText("配置已被其他窗口修改，请重新打开设置后保存视频工作流。")
            return False
        try:
            save_video_config(self._video_path, values["comfyui"], expected=self._video_original)
        except (ConfigError, OSError) as exc:
            self.video_settings.status.setText(str(exc))
            return False
        self.video_defaults = deepcopy(values["comfyui"])
        self._video_original = deepcopy(self.video_defaults)
        if self._video_path == self._config_path:
            self._source_version = config_version(self._config_path)
        if self._video_path == self._user_file:
            self._user_version = config_version(self._user_file)
        self._sync_shared_address()
        self._notify()
        return True

    def _use(self, index: int) -> None:
        if index == self.active_combo.currentIndex():
            self._render_list()
            return
        self.active_combo.setCurrentIndex(index)  # 信号回调里会重渲染

    def _edit(self, index: int) -> None:
        provider = self._draft[index]
        if getattr(provider, "origin", "") == "magpie":
            self._status_hint("Magpie 托管模型不可修改")
            return
        group = provider.connection_id or provider.name
        indices = [i for i, cfg in enumerate(self._draft) if (cfg.connection_id or cfg.name) == group]
        self._open_editor(indices)

    def _add(self) -> None:
        self._open_editor([])

    def _open_editor(self, indices):
        """把「添加/编辑模型」在页面里内联展开。

        面板里装的就是同一个 :class:`ProviderEditor`（表单、校验、目录推断
        都在那里），这里只负责开合：``self._editor`` 指向面板里的表单，
        ``self._editor_dialog`` 指向面板本身（旧名沿用，调用点不必全改）。
        """
        from codepulse.desktop.settings.desktop_provider_editor import ProviderEditorPanel
        from codepulse.desktop.theme import desktop_ui as ui
        if self._close_editor() is False:
            return
        entries = [self._draft[i] for i in indices]
        credential = self._credential_for(entries)
        with ui.disclosure_batch(self._editor_slot):
            panel = ProviderEditorPanel(
                self._editor_slot, existing=self._draft, editing=entries, credential=credential,
                on_save=lambda items: self._save_editor(indices, items),
                on_close=self._on_editor_dialog_closed)
            self._editor_slot.layout().addWidget(panel)
            self._editor_slot.show()
            # 面板展开时把虚线空槽收起来：同一屏里只留一个"添加"入口，免得
            # 用户分不清面板里那张表单和下面那条虚线是两条路。
            if getattr(self, "_add_row", None) is not None:
                self._add_row.hide()
            self._editor = panel.editor
            self._editor_dialog = panel
            from codepulse.desktop.settings.desktop_settings_style import finish_surface
            finish_surface(panel)
            panel.open()
        self._reveal(panel)

    def _reveal(self, widget):
        """把刚展开的面板滚进视野：优先对齐顶部，避免表单过长时顶部模式切换被滚出视口。"""
        from PySide6.QtCore import QPoint, QTimer
        from PySide6.QtWidgets import QScrollArea

        def scroll():
            # 面板可能已经被收起（取消/保存）而 C++ 对象随之销毁。
            from PySide6.QtCore import QEvent
            from PySide6.QtWidgets import QApplication
            from shiboken6 import isValid
            if not isValid(widget):
                return
            for _ in range(4):
                QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            parent = widget.parentWidget()
            while parent is not None and not isinstance(parent, QScrollArea):
                parent = parent.parentWidget()
            if parent is not None and parent.widget() is not None:
                canvas = parent.widget()
                top_y = widget.mapTo(canvas, QPoint(0, 0)).y()
                bar = parent.verticalScrollBar()
                bar.setValue(max(0, min(bar.maximum(), top_y - 12)))
        QTimer.singleShot(0, scroll)

    def _on_editor_dialog_closed(self, *_):
        """面板收起（保存、取消）：清掉引用并让出位置。"""
        from codepulse.desktop.theme import desktop_ui as ui
        self._editor = None
        self._editor_dialog = None
        target = self._editor_slot if self._editor_slot is not None else getattr(self, "_add_row", None)
        with ui.disclosure_batch(target):
            if self._editor_slot is not None:
                self._editor_slot.hide()
            if getattr(self, "_add_row", None) is not None:
                self._add_row.show()

    def _credential_for(self, entries):
        """编辑已落盘连接时，尽量拿回 ``${环境变量}`` 原文而不是展开值。"""
        if not entries:
            return None
        path = self._user_file if entries[0].origin == "user" else self._config_path
        import os
        from codepulse.media.image_generation import read_mapping
        try:
            data = read_mapping(path)
            for raw in data.get('providers', []):
                if (raw.get('name') or raw.get('use')) == entries[0].name:
                    value = raw.get('api_key', '')
                    if isinstance(value, str) and '$' in value and os.path.expandvars(value) == entries[0].api_key:
                        return value
        except (OSError, ValueError, TypeError, AttributeError, ConfigError):
            pass  # Saving still reports malformed/unwritable config files.
        return None

    def _close_editor(self):
        """收起面板。取消路径**不落盘**——「取消」的意义就是把改动扔掉。"""
        if self._editor_dialog is not None:
            panel, self._editor_dialog = self._editor_dialog, None
            self._editor = None
            panel.reject()
        elif self._editor is not None:
            self._editor._autosave.stop()
            self._editor.panel.hide()
            self._editor.panel.deleteLater()
            self._editor = None
        return True

    def flush_pending(self):
        return self._editor.flush_pending() if self._editor is not None else True

    def _save_editor(self, indices, entries):
        if self._image_error:
            self._editor._status.setText("尚未保存 · 图片模型配置无法读取：" + self._image_error)
            return False
        previous = list(self._draft)
        if indices:
            existing_origin = getattr(previous[indices[0]], "origin", "")
            if existing_origin == "magpie":
                self._editor._status.setText("Magpie 托管模型不可在此修改。")
                return False
            if existing_origin in {"user", "project"}:
                entries = [replace(entry, origin=existing_origin) for entry in entries]
        generation = self._generation
        original_selection = selected = (
            self.active_combo.currentData(),
            self.active_combo.currentData(Qt.ItemDataRole.ToolTipRole),
        )
        start = min(indices) if indices else len(self._draft)
        self._draft = [cfg for i, cfg in enumerate(self._draft) if i not in indices]
        self._draft[start:start] = entries
        if not self._draft:
            self._draft = previous
            self._editor._status.setText("至少要保留一个模型。")
            return False
        if indices and selected in {(previous[i].name, previous[i].model) for i in indices}:
            if selected not in {(cfg.name, cfg.model) for cfg in entries}:
                selected = (entries[0].name, entries[0].model) if entries else None
        self._refresh_active_combo(
            (entries[0].name, entries[0].model) if entries and not indices else selected
        )
        if self._notify() is False:
            if self._generation != generation:
                return False  # Another writer changed the file; callback loaded its new list.
            self._draft = previous
            self._refresh_active_combo(original_selection)
            if not self._editor._status.text().strip():
                self._editor._status.setText("保存失败，请检查配置文件后重试；表单内容已保留。")
            return False
        # Keep editing the same connection after every save, including additions
        # and removals that change its span in the model list.
        indices[:] = range(start, start + len(entries))
        if self._editor is not None:
            self._editor.existing = self._draft
        self._render_list()
        return True

    def _delete(self, index: int) -> None:
        if self._image_error:
            self._probe_status.setText("尚未保存 · 图片模型配置无法读取：" + self._image_error)
            return
        provider = self._draft[index]
        if getattr(provider, "origin", "") == "magpie":
            self._status_hint("Magpie 托管模型不可删除")
            return
        group = provider.connection_id or provider.name
        indices = [i for i, cfg in enumerate(self._draft) if (cfg.connection_id or cfg.name) == group]
        if len(indices) == len(self._draft):
            self._status_hint("至少要保留一个模型")
            return
        if self._close_editor() is False:
            return
        previous = list(self._draft)
        generation = self._generation
        selected = (
            self.active_combo.currentData(),
            self.active_combo.currentData(Qt.ItemDataRole.ToolTipRole),
        )
        self._draft = [cfg for i, cfg in enumerate(self._draft) if i not in indices]
        self._refresh_active_combo()
        if self._notify() is False:
            if self._generation != generation:
                return
            self._draft = previous
            self._refresh_active_combo(selected)

    def _status_hint(self, message: str) -> None:
        ui = _ui()
        dialog = ui.GlassDialog(self._list_container, acrylic=False)
        dialog.setWindowTitle("提示")
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(14)
        layout.addWidget(_row_label(message, size=14, wrap=True))
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(ui.button("知道了", dialog.accept))
        layout.addLayout(row)
        dialog.set_responsive_width(360, scale_ui_px=False, min_floor=240)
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

    def mark_saved(self, versions: dict[Path, str | None] | None = None) -> None:
        """成功落盘后，草稿成为新的比较基线。"""
        self._original = [_as_provider_config(item) for item in self._draft]
        if versions is None:
            versions = {self._config_path: config_version(self._config_path)}
        self._source_version = versions.get(self._config_path, self._source_version)
        self._user_version = versions.get(self._user_file, self._user_version)
        self._original_image_provider = self._image_provider
        self._original_image_defaults = deepcopy(self.image_defaults)
        self._config_warnings_source = ()
        self._refresh_config_warnings()

    def replace_from_disk(self, providers: list[ProviderConfig], index: int, path: Path) -> None:
        """Discard a stale settings draft after another writer changed the file."""
        self._generation += 1
        if self._editor is not None:
            self._editor._autosave.stop()
            self._editor._pending_save = False
        self._close_editor()
        self._config_path = path
        self._source_version = config_version(path)
        self._user_version = config_version(self._user_file)
        self._draft = [_as_provider_config(item) for item in providers]
        from codepulse.media.image_generation import MappingSnapshot, image_config_path
        self._read_config = MappingSnapshot()
        self._image_path = image_config_path(
            self._project, user_config=self._user_file, fallback=path,
            read_config=self._read_config, scope=self._scope,
        )
        self._image_error = None
        self._renamed_images = {}
        self._draft.extend(self._image_entries())
        raw = self._read_config(self._image_path).get("image_generation", {})
        self._image_provider = raw.get("provider") if isinstance(raw, dict) else None
        self._image_provider = self._renamed_images.get(self._image_provider, self._image_provider)
        self.image_defaults = {key: value for key, value in raw.items()
                               if key in {"size", "quality", "timeout", "backend", "comfyui"}} if isinstance(raw, dict) else {}
        self._original_image_defaults = deepcopy(self.image_defaults)
        self.comfyui_settings.set_configuration(self.image_defaults)
        self._reload_video_settings()
        self._original_image_provider = self._image_provider
        self._original = list(self._draft)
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
