"""Wallpaper rendering, cross-fade transitions, and persistence helpers for the main window."""
from __future__ import annotations

import hashlib
import logging
import math
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QPainter, QPixmap
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_settings_io import (
    record_appearance_event,
    settings_for_write,
    sync_settings,
)
from codepulse.desktop.theme.desktop_wallpaper import bounded_number


# 换壁纸的交叉叠化：上一张垫在下面淡出，两张同时"够实"地叠着换。
# 单段淡出再接单段淡入会在交界处露出底色，看起来就是闪一下，所以宁可让两层重叠。
# tick 用 33ms（30fps）：叠化只有 420ms 一次换壁纸时才发生，没必要按 60fps
# 每步都全窗重绘。
BACKGROUND_FADE_MS = 420
BACKGROUND_FADE_TICK_MS = 33

# 自己画壁纸的子控件：窗口重绘不会顺带把它们重绘（`apply_saved_background`
# 里那串显式 `panel.update()` 就是为此存在的），叠化的每一帧都要一起刷，
# 否则侧栏/正文会停在"旧图"或"新图"，只有窗口本体在淡。
BACKGROUND_SURFACES = (
    "navigation_sidebar",
    "main_panel_shell",
    "main_panel",
    "main_panel_frame",
    "stage",
    "topbar",
    "window_bar",
    "file_workspace",
)


def refresh_background_surfaces(window) -> None:
    workspace = getattr(window, "file_workspace", None)
    workspace_opaque_live = False
    if workspace is not None and workspace.isVisible():
        pages = getattr(workspace, "pages", None)
        current = pages.currentWidget() if pages is not None else None
        probe = getattr(current, "theme_live_surface", None)
        workspace_opaque_live = bool(callable(probe) and probe())
    workspace_expanded = bool(workspace is not None and getattr(workspace, "expanded", False))
    occluded_surfaces = {"file_workspace", "stage", "main_panel", "main_panel_frame"} if (workspace_opaque_live and workspace_expanded) else {"file_workspace"} if workspace_opaque_live else ()
    for name in window.BACKGROUND_SURFACES:
        surface = getattr(window, name, None)
        if surface is None or surface.isHidden():
            continue
        if name in occluded_surfaces:
            continue
        surface.update()
    transcript = getattr(window, "transcript", None)
    if (transcript is not None and getattr(transcript, "_local_backdrop", False)
            and transcript.isVisible() and getattr(window, "showing_chat", False)
            and not workspace_expanded):
        # Opaque chat viewports stop ancestor paint propagation intentionally.
        # Video/wallpaper frames must explicitly invalidate their local ground.
        transcript.viewport().invalidate_ground()
        transcript._top_fade.update()
        transcript._bottom_fade.update()
    nav_scroll = getattr(window, "navigation_scroll", None)
    if nav_scroll is not None:
        fade = getattr(nav_scroll, "_bottom_fade", None)
        if fade is not None and fade.isVisible():
            fade._band_key = None
            fade.update()
    # Detached popups sample wallpaper themselves. Repaint visible ones on
    # every video frame; weak references do not retain dismissed controls.
    for surface in tuple(getattr(window, "_animation_backdrops", ())):
        if isValid(surface) and surface.isVisible():
            surface.update()


def start_background_fade(window) -> None:
    """换壁纸时把上一张垫在下面淡出（交叉叠化）。"""
    if window._background_scaled.isNull():
        return
    window._background_prev = window._background_scaled
    window._background_fade_size = (window.width(), window.height())
    window._background_fade_start = time.monotonic()
    QTimer.singleShot(BACKGROUND_FADE_TICK_MS, window, window._tick_background_fade)


def tick_background_fade(window) -> None:
    if not window._background_fade_start:
        return
    elapsed_fn = getattr(window, "_background_fade_elapsed", None)
    elapsed = elapsed_fn() if callable(elapsed_fn) else background_fade_elapsed(window)
    refresh_fn = getattr(window, "_refresh_background_surfaces", None)
    if elapsed >= BACKGROUND_FADE_MS:
        window._background_fade_start = 0.0
        window._background_prev = QPixmap()
        window.update()
        if callable(refresh_fn):
            refresh_fn()
        else:
            refresh_background_surfaces(window)
        return
    window.update()
    if callable(refresh_fn):
        refresh_fn()
    else:
        refresh_background_surfaces(window)
    QTimer.singleShot(BACKGROUND_FADE_TICK_MS, window, window._tick_background_fade)


def background_fade_elapsed(window) -> float:
    if not window._background_fade_start:
        return BACKGROUND_FADE_MS
    return (time.monotonic() - window._background_fade_start) * 1000.0


def draw_clipped_background(window, painter: QPainter, pixmap: QPixmap) -> None:
    target = QRectF(window.rect())
    if target.isEmpty() or pixmap.isNull():
        return
    if painter.hasClipping():
        clip = painter.clipBoundingRect().intersected(target)
        if clip.isEmpty():
            return
        sx = pixmap.width() / target.width()
        sy = pixmap.height() / target.height()
        x0 = max(0, math.floor(clip.left() * sx))
        y0 = max(0, math.floor(clip.top() * sy))
        x1 = min(pixmap.width(), math.ceil(clip.right() * sx))
        y1 = min(pixmap.height(), math.ceil(clip.bottom() * sy))
        if x1 <= x0 or y1 <= y0:
            return
        painter.drawPixmap(
            QRectF(x0 / sx, y0 / sy, (x1 - x0) / sx, (y1 - y0) / sy),
            pixmap,
            QRectF(x0, y0, x1 - x0, y1 - y0),
        )
        return
    painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))


def paint_background_fade(window, painter: QPainter) -> None:
    if not window._background_prev.isNull() and window._background_fade_start:
        if window._background_fade_size != (window.width(), window.height()):
            # 淡出过程中窗口被改了尺寸：上一张的构图已经不对，直接收掉。
            window._background_fade_start = 0.0
            window._background_prev = QPixmap()
        else:
            elapsed_fn = getattr(window, "_background_fade_elapsed", None)
            elapsed = elapsed_fn() if callable(elapsed_fn) else background_fade_elapsed(window)
            progress = min(1.0, elapsed / BACKGROUND_FADE_MS)
            painter.save()
            painter.setOpacity(1.0 - progress)
            painter.drawPixmap(QPointF(0, 0), window._background_prev)
            painter.restore()


_background_shade_hook = None


def register_background_shade_hook(hook) -> None:
    """Register an optional shell/plugin hook that grades cached background bitmaps."""
    global _background_shade_hook
    _background_shade_hook = hook


def paint_background_image(window, painter: QPainter, *, soft: bool = False) -> None:
    draw_fn = getattr(window, "_draw_clipped_background", None)
    fade_fn = getattr(window, "_paint_background_fade", None)
    if (not window._background_pixmap.isNull()
            and getattr(window, "_background_motion_key", None) == window._background_pixmap.cacheKey()):
        # A video frame is already fitted and shaded by the worker. During
        # resize, stretch that completed snapshot until the next composition
        # arrives; re-composing it here both stalls the GUI and shades it twice.
        # Source pixels are physical pixels, including on fractional-DPI screens.
        pixmap = window._glass_background_scaled if soft else window._background_scaled
        if callable(draw_fn):
            draw_fn(painter, pixmap)
        else:
            draw_clipped_background(window, painter, pixmap)
        if callable(fade_fn):
            fade_fn(painter)
        else:
            paint_background_fade(window, painter)
        return
    ratio = window.devicePixelRatioF()
    # 档位必须进 key：`compose_background` 的衬底（fit 模式的留白、无图时的整片底色）
    # 是跟着主题取的，不重算的话切深色后那圈浅色留白会一直留在缓存里。
    key = (window.width(), window.height(), ratio, window._background_pixmap.cacheKey(),
           window.background_fit, window.background_position, window.background_zoom,
           window.background_focus_x, window.background_focus_y, theme.current())
    if key != window._background_cache_key:
        pixels = QSize(max(1, round(window.width() * ratio)), max(1, round(window.height() * ratio)))
        window._background_scaled = window._compose_background(
            window._background_pixmap, pixels, window.background_fit, window.background_position,
            window.background_zoom, window.background_focus_x, window.background_focus_y)
        # 曝光/压暗烘进缓存图：过去每一块玻璃面每次重绘都各自做一遍
        # Multiply 全幅填充（视频模式下一秒 30 帧 × 十几块面板），两头的
        # 数学完全等价——均匀的乘法与半透明填充和模糊、交叉叠化都可交换。
        if getattr(window, "_wallpaper_effects_active", False) and _background_shade_hook is not None:
            with QPainter(window._background_scaled) as shade_painter:
                _background_shade_hook(window, shade_painter, window._background_scaled.rect())
        # 软化（磨砂） backdrop：1/4 降采样再放大，比 1/2 的两趟平滑缩放
        # 省一半以上带宽，隔着半透明纱看不出来。
        if getattr(window, "_wallpaper_effects_active", False):
            window._glass_background_scaled = window._background_scaled
        else:
            small = window._background_scaled.scaled(
                max(1, window._background_scaled.width() // 4),
                max(1, window._background_scaled.height() // 4),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            window._glass_background_scaled = small.scaled(
                window._background_scaled.size(),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        window._background_scaled.setDevicePixelRatio(ratio)
        window._glass_background_scaled.setDevicePixelRatio(ratio)
        window._background_cache_key = key
        # 供 desktop_scrim 采样亮度：一张小图随帧更新，免去每次重绘把
        # 整窗位图 toImage() 一遍（视频模式下那是每秒 30 次全幅拷贝）。
        # KeepAspectRatio 保证横纵缩放一致——scrim 按 image.width()/窗宽
        # 折算区域，纵向比例错位会让行亮度采到别的行。
        window._background_tint_sample = (
            window._background_scaled.cacheKey(),
            window._background_scaled.scaled(
                96, 96, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation).toImage(),
        )
    if callable(draw_fn):
        draw_fn(painter, window._glass_background_scaled if soft else window._background_scaled)
    else:
        draw_clipped_background(window, painter, window._glass_background_scaled if soft else window._background_scaled)
    if callable(fade_fn):
        fade_fn(painter)
    else:
        paint_background_fade(window, painter)


def commit_background(window, values) -> bool:
    """Persist touched keys before applying them; a failed flush leaves the UI intact."""
    from codepulse.desktop.theme.desktop_background_state import BACKGROUND_IMAGE_COMMIT_KEY, apply_saved_background

    values = dict(values)
    if "background_image" in values:
        values[BACKGROUND_IMAGE_COMMIT_KEY] = values["background_image"] or ""

    settings = settings_for_write(window._settings)
    settings.sync()
    previous = {key: (settings.contains(key), settings.value(key, None)) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                settings.remove(key)
            else:
                settings.setValue(key, value)
        sync_settings(settings)
    except OSError as exc:
        for key, (present, value) in previous.items():
            if present:
                settings.setValue(key, value)
            else:
                settings.remove(key)
        # QSettings retains its first error; flush the restored keys without
        # treating that sticky status as a second transaction failure.
        settings.sync()
        if settings is not window._settings:
            window._settings.sync()
        window._set_status(f"保存背景设置失败：{exc}")
        record_appearance_event(settings, "wallpaper-save-failed", requested=values, error=str(exc))
        return False
    record_appearance_event(
        settings,
        "wallpaper-saved",
        before={key: raw for key, (_, raw) in previous.items()},
        after=values,
    )
    # Tests may swap this window's settings backend after construction.
    # Apply its actual store before broadcasting through the coordinator.
    if settings is not window._settings:
        window._settings.sync()
    apply_saved_background(window)
    controller = getattr(window, "_appearance_controller", None)
    if controller is not None:
        controller.refresh()
    return True


def apply_background_layout(window, mode, position, zoom=1.0, focus_x=0.5, focus_y=0.5) -> bool:
    return window._commit_background({
        "background_fit": mode if mode in {"fit", "fill", "custom"} else "fit",
        "background_position": position if position in {"top", "center", "bottom"} else "center",
        "background_zoom": bounded_number(zoom, 1.0, 1.0, 4.0),
        "background_focus_x": bounded_number(focus_x, 0.5, 0.0, 1.0),
        "background_focus_y": bounded_number(focus_y, 0.5, 0.0, 1.0),
    })


def background_storage_dir() -> Path:
    from codepulse import userdirs
    return userdirs.path("desktop-backgrounds")


def apply_background_selection(window, selection) -> bool:
    if not selection:
        return window._commit_background({"background_image": None, "background_name": None})
    temporary = None
    try:
        window._read_background(selection)
        source = Path(selection)
        content = source.read_bytes()
        if len(content) > 30 * 1024 * 1024:
            raise ValueError("图片超过 30 MB")
        directory = window._background_storage_dir()
        directory.mkdir(parents=True, exist_ok=True)
        # Never replace current.png: an unsuccessful settings commit must
        # leave every previously committed wallpaper file available.
        target = directory / ("wallpaper-" + hashlib.sha256(content).hexdigest() + source.suffix.lower())
        if not target.is_file() or target.read_bytes() != content:
            with tempfile.NamedTemporaryFile(dir=directory, prefix="wallpaper-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
            temporary.replace(target)
            temporary = None
        window._read_background(str(target))
        name = source.name
        if str(source) == window.background_image_path and window.background_image_name:
            name = window.background_image_name
        return window._commit_background({"background_image": str(target), "background_name": name})
    except (OSError, ValueError) as exc:
        window._set_status(f"设置背景图片失败：{exc}")
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).warning("无法清理未提交的背景临时文件", exc_info=True)
