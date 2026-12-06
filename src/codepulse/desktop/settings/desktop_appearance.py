"""One committed appearance and one preview for each desktop settings store."""
from __future__ import annotations

from dataclasses import replace
import weakref

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.preferences import APPEARANCE_BOUNDS, APPEARANCE_FIELDS, CHAT_FONT_CHOICES
from codepulse.desktop.theme.desktop_background_state import background_signature


def merge_appearance(preferences, appearance):
    return replace(preferences, **{
        name: getattr(appearance, name) for name in APPEARANCE_FIELDS
    })


class AppearanceCoordinator(QObject):
    """Synchronise windows without allowing stale snapshots to become commits."""
    changed = Signal(object)

    def __init__(self, settings, preferences, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.committed = replace(preferences)
        # 上一次**通知出去**的外观快照。`preview_fields` 拿它求差，才能回答
        # "这一次到底改了什么"——见该属性的说明。
        self._notified = replace(preferences)
        self.revision = 0
        self._windows = weakref.WeakSet()
        self._owner = None
        self._draft = None
        self._fields = set()
        self._notifying = self._forcing = False
        # 本次通知是不是"用户正按着控件"的中间态。窗口据此决定要不要走轻量档
        # （跳过不可见的长文本重排）。它只在一次 `_notify()` 的生命周期内有效。
        self._live = False
        self._background_signature = background_signature(settings)
        self._legacy_conflicts = {}
        # 外部进程改设置的探测：文件监听 + 防抖为主，慢轮询兜底（QFileSystemWatcher
        # 可能漏报 rename 式替换）。此前是每秒一轮“全键读取 + 壁纸 stat”的常驻
        # 轮询，空闲时也在 GUI 线程上做 IO；改成事件驱动后空闲为零开销。
        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._schedule_refresh)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(200)
        self._debounce.timeout.connect(self.refresh)
        self._timer = QTimer(self)
        self._timer.setInterval(15_000)
        self._timer.timeout.connect(self._slow_poll)

    @classmethod
    def existing(cls, settings):
        registry = getattr(QApplication.instance(), "_codepulse_appearance", {})
        return registry.get((settings.fileName().casefold(), settings.format()))

    @classmethod
    def for_window(cls, settings, preferences):
        app = QApplication.instance()
        registry = getattr(app, "_codepulse_appearance", None)
        if registry is None:
            registry = {}
            app._codepulse_appearance = registry
        key = (settings.fileName().casefold(), settings.format())
        controller = registry.get(key)
        if controller is None:
            controller = cls(settings, preferences, app)
            controller._registry_key = key
            registry[key] = controller
        else:
            controller.refresh()
        return controller

    @property
    def preview_owner(self):
        return self._owner() if self._owner is not None else None

    @property
    def preview_preferences(self):
        return self.effective if self._draft is not None else None

    @property
    def effective(self):
        overrides = {} if self._draft is None else {
            name: getattr(self._draft, name) for name in self._fields
        }
        return replace(self.committed, **overrides)

    @property
    def preview_fields(self):
        """本次通知相对**上一次通知**真正变动的字段（空集 = 外观没有变化）。

        这里以前返回"草稿里的全部字段"，而 `preview(fields=None)` 会把整份
        `APPEARANCE_FIELDS` 放进 `_fields`。于是每一次落盘（提交后的 `refresh()`、
        关闭设置页的 `cancel()`）都带着整份字段集进来，`_apply_appearance` 见
        "含 theme"就走完整路径——每条消息的富文本都要重排一遍，"只改玻璃层不
        透明度"的调节也会把整段对话重新排一次。

        差值在 `_notify()` 里算好存进 `_fields`（在 emit 之前，且只算一次）：
        同一份通知会依次送到多个窗口，谁都不能按"已经推进过的" `_notified`
        再算一遍，否则第二个窗口看到的永远是空差。
        """
        return frozenset(self._fields)

    @property
    def live_preview(self) -> bool:
        """当前这次通知是否为"按住控件中"的中间态（轻量档）。"""
        return self._live

    def attach(self, window):
        self._windows.add(window)
        self.changed.connect(window._on_appearance_changed)
        window._on_appearance_changed(self.effective)
        self._watch_settings_file()
        self._timer.start()

    def _watch_settings_file(self):
        """把设置文件挂上监听；首次写入前它还不存在，慢轮询负责补挂。"""
        name = self.settings.fileName()
        if name and name not in self._watcher.files():
            self._watcher.addPath(name)

    def _schedule_refresh(self, _path):
        # 文件被 rename 式替换后监听可能失效：每次触发都补挂一次。
        self._watch_settings_file()
        self._debounce.start()

    def _slow_poll(self):
        """兜底轮询：顺带补挂首次写入后才出现的设置文件。"""
        self._watch_settings_file()
        # ThemeSlicer runs processEvents mid-apply_theme before _rendered_theme is
        # finalized; polling inside an active restyle would see stale window state
        # and re-enter apply_theme a second time.
        if (self._notifying or theme.is_restyle_active()
                or any(getattr(window, "_applying_theme", False) for window in self._windows)):
            return
        self.refresh()

    def detach(self, window):
        try:
            self.changed.disconnect(window._on_appearance_changed)
        except (RuntimeError, TypeError):
            pass
        self._windows.discard(window)
        self.cancel(window)
        if not self._windows:
            self._timer.stop()
            self._debounce.stop()
            if self._watcher.files():
                self._watcher.removePaths(self._watcher.files())
            registry = getattr(QApplication.instance(), "_codepulse_appearance", {})
            if registry.get(self._registry_key) is self:
                registry.pop(self._registry_key)
            self.deleteLater()

    def preview(self, owner, preferences, fields=None, *, live=False):
        previous_owner = self.preview_owner
        if previous_owner is not None and previous_owner is not owner:
            # There is one app-wide palette, so only one settings page may own
            # its preview. Closing that page uses its normal cancel contract.
            previous_owner._close_settings_page()
        if fields is None:
            fields = {name for name in APPEARANCE_FIELDS
                      if getattr(preferences, name) != getattr(self.committed, name)}
        self._owner = weakref.ref(owner)
        self._draft = replace(preferences)
        self._fields = set(fields).intersection(APPEARANCE_FIELDS)
        self._notify(live=live)

    def _notify(self, *, force=False, live=False):
        if self._notifying:
            return
        self._notifying = True
        self._forcing = force
        self._live = live
        try:
            target = self.effective
            # `_fields` 与 `_notified` 必须在 emit 之前定好：槽里会读
            # `preview_fields`，读到的是"相对上一次通知的差"。
            self._fields = (set(APPEARANCE_FIELDS) if force else
                            {name for name in APPEARANCE_FIELDS
                             if getattr(target, name) != getattr(self._notified, name)})
            self._notified = replace(target)
            self.changed.emit(target)
        finally:
            self._notifying = self._forcing = False
            self._live = False

    def cancel(self, owner):
        if self.preview_owner is not owner:
            return
        self._owner = self._draft = None
        self._fields.clear()
        self._notify()

    def finish(self, owner):
        """Refresh a completed transaction before dropping its draft."""
        self.refresh(notify=False)
        self.cancel(owner)

    def refresh(self, *, force=False, notify=True):
        """Read saved appearance only; invalid or missing keys retain last good values."""
        from codepulse.desktop.shell.desktop_panels import committed_theme

        self.settings.sync()
        from codepulse.desktop.settings.desktop_appearance_audit import ignored_legacy_values, record_appearance_event
        conflicts = ignored_legacy_values(self.settings)
        if conflicts and conflicts != self._legacy_conflicts:
            record_appearance_event(self.settings, "legacy-values-ignored", conflicts=conflicts)
        self._legacy_conflicts = conflicts
        updates = {}
        for name in APPEARANCE_FIELDS:
            raw = (committed_theme(self.settings) if name == "theme" else
                   self.settings.value("preferences/" + name, None))
            # Legacy aliases are migrated at startup. They must not reappear
            # when a canonical key is temporarily missing during runtime.
            if name == "theme":
                if isinstance(raw, str) and raw in {theme.LIGHT, theme.DARK, theme.SYSTEM}:
                    updates[name] = raw
            elif name == "chat_font_family":
                if isinstance(raw, str) and raw in CHAT_FONT_CHOICES:
                    updates[name] = raw
            elif raw is not None and not isinstance(raw, bool):
                try:
                    value = int(raw)
                except (TypeError, ValueError, OverflowError):
                    continue
                low, high = APPEARANCE_BOUNDS[name]
                updates[name] = max(low, min(high, value))
        updated = replace(self.committed, **updates)
        changed = any(getattr(updated, name) != getattr(self.committed, name)
                      for name in APPEARANCE_FIELDS)
        if changed:
            self.committed = updated
            self.revision += 1
            if self._draft is not None:
                self._fields = {name for name in self._fields
                                if getattr(self._draft, name) != getattr(updated, name)}
        signature = background_signature(self.settings)
        background_changed = signature != self._background_signature
        self._background_signature = signature
        effective = self.effective
        chosen = theme.resolve(effective.theme)
        needs_render = theme.current() != chosen or any(
            window._rendered_theme != chosen or
            window.reference_chrome.active != (chosen == theme.DARK)
            for window in self._windows
        )
        if notify and (changed or background_changed or force or needs_render):
            self._notify(force=force)

    def system_changed(self):
        if self.effective.theme == theme.SYSTEM:
            self._notify()
