"""Read and apply the committed wallpaper without writing a stale window snapshot."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtGui import QPixmap

from codepulse.desktop.theme.desktop_wallpaper import bounded_number


BACKGROUND_FIELDS = (
    "background_image_path", "background_image_name", "background_fit",
    "background_position", "background_zoom", "background_focus_x", "background_focus_y",
)

# Older desktop instances may still write the legacy image key from a stale
# window snapshot. Keep the last explicit selection separate, just as the
# appearance profile does for the theme.
BACKGROUND_IMAGE_COMMIT_KEY = "background_image_committed"


def read_background_state(settings) -> dict:
    """Return canonical window attributes; the caller owns storage synchronization."""
    def string(key, default=""):
        raw = settings.value(key, default)
        return default if raw is None else str(raw)

    fit = string("background_fit", "fit").strip().lower()
    position = string("background_position", "center").strip().lower()
    committed_image = settings.value(BACKGROUND_IMAGE_COMMIT_KEY, None)
    image = str(committed_image) if committed_image is not None else string("background_image")
    return {
        "background_image_path": image,
        "background_image_name": string("background_name"),
        "background_fit": fit if fit in {"fit", "fill", "custom"} else "fit",
        "background_position": position if position in {"top", "center", "bottom"} else "center",
        "background_zoom": bounded_number(settings.value("background_zoom", 1.), 1., 1., 4.),
        "background_focus_x": bounded_number(settings.value("background_focus_x", .5), .5, 0., 1.),
        "background_focus_y": bounded_number(settings.value("background_focus_y", .5), .5, 0., 1.),
    }


def _signature(state: dict) -> tuple:
    path = state["background_image_path"]
    stamp = None
    if path:
        try:
            stat = Path(path).stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except (OSError, ValueError):
            pass
    # Stored images historically share a fixed current.png filename. Including
    # the file stamp detects replacement even when every QSettings key is equal.
    return (*[state[name] for name in BACKGROUND_FIELDS], stamp)


def background_signature(settings) -> tuple:
    """A stable value signature, including changes to a file at the same path."""
    return _signature(read_background_state(settings))


_effective_background_hook = None


def register_effective_background_hook(hook) -> None:
    """Register an optional shell/plugin hook that overrides effective wallpaper state."""
    global _effective_background_hook
    _effective_background_hook = hook


def apply_saved_background(window) -> bool:
    """Apply a changed canonical wallpaper; retain the old one if the new file is invalid.

    This function does not sync or mutate QSettings. Explicit removal of the
    image key clears the image, whereas an unreadable replacement leaves all
    previous attributes and the last valid pixmap intact.
    """
    state = read_background_state(window._settings)
    if _effective_background_hook is not None:
        state = _effective_background_hook(window, state)
    signature = _signature(state)
    if signature == getattr(window, "_saved_background_signature", None):
        return False
    path = state["background_image_path"]
    if path:
        try:
            picture = window._read_background(path, quiet=True)
        except (OSError, ValueError, RuntimeError):
            return False
        if picture.isNull():
            return False
    else:
        picture = QPixmap()
    for name, value in state.items():
        setattr(window, name, value)
    window._background_pixmap = picture
    window._background_cache_key = None
    window._saved_background_signature = signature
    motion = getattr(window, "_wallpaper_motion", None)
    if motion is not None:
        motion.sync_source()
    # 此刻 `_background_scaled` 还是上一张合成结果（下一次 paintEvent 才会重算），
    # 所以这里抓到的正好是"旧图"，可以垫在新图下面淡出，避免换壁纸时闪一下。
    fade = getattr(window, "_start_background_fade", None)
    if fade is not None:
        fade()
    window.update()
    # 侧栏改名成 `navigation_sidebar` 之后这里漏改过一次：`getattr(..., None)`
    # 会安静地跳过不存在的名字，于是换壁纸时侧栏一直画着旧图。现在统一交给
    # 窗口自己那份清单（它还要给叠化的每一帧用），桩窗口仍走下面的兜底。
    refresh = getattr(window, "_refresh_background_surfaces", None)
    if callable(refresh):
        refresh()
    else:
        for name in ("navigation_sidebar", "main_panel", "stage"):
            panel = getattr(window, name, None)
            if panel is not None:
                panel.update()
    transcript = getattr(window, 'transcript', None)
    if transcript is not None:
        transcript._update_edge_fade()
    nav_scroll = getattr(window, 'navigation_scroll', None)
    if nav_scroll is not None:
        fade = getattr(nav_scroll, '_bottom_fade', None)
        if fade is not None:
            fade._band_key = None
        if hasattr(nav_scroll, '_update_edge_fade'):
            nav_scroll._update_edge_fade()
        if fade is not None and fade.isVisible():
            fade.update()
    return True
