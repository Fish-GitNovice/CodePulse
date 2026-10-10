"""One committed appearance and one preview for each desktop settings store."""
from __future__ import annotations

from dataclasses import replace
import weakref

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from . import desktop_theme as theme
from .preferences import APPEARANCE_BOUNDS, APPEARANCE_FIELDS, CHAT_FONT_CHOICES
from .desktop_background_state import background_signature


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
        self.revision = 0
        self._windows = weakref.WeakSet()
        self._owner = None
        self._draft = None
        self._fields = set()
        self._notifying = self._forcing = False
        self._background_signature = background_signature(settings)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.refresh)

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

    def attach(self, window):
        self._windows.add(window)
        self.changed.connect(window._on_appearance_changed)
        window._on_appearance_changed(self.effective)
        self._timer.start()

    def detach(self, window):
        try:
            self.changed.disconnect(window._on_appearance_changed)
        except (RuntimeError, TypeError):
            pass
        self._windows.discard(window)
        self.cancel(window)
        if not self._windows:
            self._timer.stop()
            registry = getattr(QApplication.instance(), "_codepulse_appearance", {})
            if registry.get(self._registry_key) is self:
                registry.pop(self._registry_key)
            self.deleteLater()

    def preview(self, owner, preferences, fields=None):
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
        self._notify()

    def _notify(self, *, force=False):
        if self._notifying:
            return
        self._notifying = True
        self._forcing = force
        try:
            self.changed.emit(self.effective)
        finally:
            self._notifying = self._forcing = False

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
        self.settings.sync()
        updates = {}
        for name in APPEARANCE_FIELDS:
            raw = self.settings.value("preferences/" + name, None)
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
        needs_render = theme.current() != theme.resolve(effective.theme)
        if notify and (changed or background_changed or force or needs_render):
            self._notify(force=force)

    def system_changed(self):
        if self.effective.theme == theme.SYSTEM:
            self._notify()
