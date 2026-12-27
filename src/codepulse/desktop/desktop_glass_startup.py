"""Desktop startup, GC tuning, error presentation, and post-startup warmup helpers."""
from __future__ import annotations

import gc
import os
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QPoint, QTimer
from PySide6.QtWidgets import QApplication, QHBoxLayout, QVBoxLayout

from codepulse.config import ConfigError
from codepulse.desktop import default_workspace_root
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import load_user_fonts
from codepulse.glass import GlassDialog, button, label


def configure_desktop_gc(min_thresholds=(2000, 15, 30)):
    """Raise generational GC thresholds to prevent 100ms+ gen2 pauses in long sessions."""
    cur = gc.get_threshold()
    target = tuple(max(a, b) for a, b in zip(cur, min_thresholds))
    if target != cur:
        gc.set_threshold(*target)
    return gc.get_threshold()


def freeze_startup_gc():
    """Collect startup temporaries once and freeze long-lived startup objects out of Gen2 scans."""
    gc.collect()
    gc.freeze()


def show_startup_config_error(exc: Exception) -> None:
    """在配置损坏或不可读时展示阻塞式错误说明对话框。"""
    dialog = GlassDialog()
    dialog.setWindowTitle("CodePulse 配置错误")
    dialog.set_responsive_width(480, scale_ui_px=False, min_floor=280)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(24, 22, 24, 22)
    layout.setSpacing(16)
    layout.addWidget(label("CodePulse 配置错误", font_size=20))
    detail = label(str(exc), "muted")
    detail.setWordWrap(True)
    layout.addWidget(detail)
    row = QHBoxLayout()
    row.addStretch()
    row.addWidget(button("关闭", dialog.accept))
    layout.addLayout(row)
    dialog.exec()


def schedule_post_startup_warmup(
    window,
    splash,
    app_settings,
    *,
    animated_startup: bool,
    source_file: str | None = None,
) -> None:
    """安排启动完成后的后台模型预热、按需终端/WebEngine 预热与外观遥测记录。"""
    workspace_panel = getattr(window, "file_workspace", None)

    def _prewarm_llm_async() -> None:
        providers = getattr(window, "providers", None) or []
        index = int(getattr(window, "provider_index", 0) or 0)
        protocol = (
            str(getattr(providers[index], "protocol", "") or "")
            if 0 <= index < len(providers) else ""
        )

        def _warm() -> None:
            if protocol:
                from codepulse.llm import prewarm_protocol

                prewarm_protocol(protocol)
            from codepulse.desktop.shell.desktop_loop import prewarm_desktop_runtime

            prewarm_desktop_runtime()
            if not getattr(window, "_closing", False) and not os.environ.get("PYTEST_CURRENT_TEST"):
                project = getattr(window, "project", None)
                if project:
                    from codepulse.desktop.settings.desktop_mcp import prewarm_mcp_catalog

                    prewarm_mcp_catalog(project)

        def _prewarm_usage_snapshot() -> None:
            if getattr(window, "_closing", False) or os.environ.get("PYTEST_CURRENT_TEST"):
                return
            try:
                from codepulse.desktop.shell.desktop_usage import collect_usage_projects, _snapshot_path
                from codepulse.usage_stats import save_usage_snapshot, scan_usage_dataset

                snap_path = _snapshot_path()
                if snap_path is None:
                    return
                projects = collect_usage_projects(window)
                if not projects:
                    return
                def _run_scan() -> None:
                    if getattr(window, "_closing", False):
                        return
                    res = scan_usage_dataset(projects)
                    if res is not None and res.changed and not getattr(window, "_closing", False):
                        save_usage_snapshot(snap_path, res.dataset)

                threading.Thread(target=_run_scan, name="codepulse-usage-prewarm", daemon=True).start()
            except Exception:  # noqa: BLE001 - best-effort startup warmup
                pass

        threading.Thread(target=_warm, name="codepulse-llm-prewarm", daemon=True).start()
        _prewarm_usage_snapshot()

    def _warm_settings_page() -> None:
        """Prewarm the hidden WebEngine settings window once the app is idle."""
        if getattr(window, "_closing", False) or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        from codepulse.desktop.shell import desktop_visual_shell as visual_shell

        if not visual_shell.should_prewarm_webengine(app_settings):
            return
        warm_settings = getattr(window, "warm_settings_page", None)
        if callable(warm_settings):
            warm_settings()

    if animated_startup:
        def deferred_prewarm() -> None:
            if splash.isVisible():
                QTimer.singleShot(100, window, deferred_prewarm)
                return
            from codepulse.desktop.shell import desktop_visual_shell as visual_shell

            if visual_shell.should_prewarm_webengine(app_settings):
                from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine

                prewarm_web_engine()
                QTimer.singleShot(500, window, _warm_settings_page)
            if workspace_panel is not None:
                workspace_panel.warm_terminal()
            warm_chat = getattr(window, "warm_chat_surface", None)
            if callable(warm_chat):
                warm_chat()
            _prewarm_llm_async()
            freeze_startup_gc()

        QTimer.singleShot(250, window, deferred_prewarm)
    else:
        def _post_startup_warm() -> None:
            warm_chat = getattr(window, "warm_chat_surface", None)
            if callable(warm_chat):
                warm_chat()
            _prewarm_llm_async()
            freeze_startup_gc()
            QTimer.singleShot(500, window, _warm_settings_page)

        QTimer.singleShot(250, window, _post_startup_warm)

    from codepulse.desktop.settings.desktop_appearance_audit import record_appearance_event

    def record_startup() -> None:
        if getattr(window, "_closing", False) or window._appearance_controller is None:
            return
        appearance = window._appearance_controller.effective
        record_appearance_event(
            window._settings,
            "desktop-started",
            source=source_file or str(Path(__file__).resolve()),
            entrypoint=sys.argv[0],
            project=str(window.project),
            saved_theme=appearance.theme,
            rendered_theme=window._rendered_theme,
            runtime_theme=theme.current(),
            reference_components=window.reference_chrome.active,
            font_size=appearance.chat_font_size,
            background=window.background_image_path,
            composer_width=window.composer.width(),
            composer_x=window.composer.mapTo(window.stage, QPoint()).x(),
            window_size=[window.width(), window.height()],
        )

    QTimer.singleShot(1200, window, record_startup)


def launch_desktop_app(app_cls, *, startup_splash=None, source_file: str | None = None):
    """跑起桌面窗口。单实例守卫在 ``desktop_launch.main()`` 里。"""
    from codepulse.desktop.shell.desktop_launch import (
        apply_app_icon,
        configure_windows_app_id,
        configure_windows_webengine_sandbox,
        configure_windows_webengine_stability,
    )

    configure_windows_app_id()
    configure_windows_webengine_stability()
    configure_windows_webengine_sandbox()
    configure_desktop_gc()
    typography.configure_high_dpi()
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("CodePulse")
    app.setStyle("Fusion")
    apply_app_icon(app)
    from codepulse import sessions as session_store

    session_store.set_client(session_store.CLIENT_DESKTOP)
    load_user_fonts()
    app.setFont(typography.control_font(15))

    from codepulse.desktop.shell.desktop_panels import committed_theme
    from codepulse.desktop.settings.desktop_settings import open_desktop_settings

    app_settings = None
    try:
        app_settings = open_desktop_settings()
        startup_theme = committed_theme(app_settings)
    except (OSError, RuntimeError):
        startup_theme = None
    if isinstance(startup_theme, str):
        theme.set_theme(startup_theme, app=app)

    from codepulse.desktop.shell import desktop_visual_shell as visual_shell
    from codepulse.desktop.shell.desktop_splash import SplashScreen

    create_boot_splash = visual_shell.create_startup_shell
    splash = startup_splash if startup_splash is not None else create_boot_splash(app_settings)
    if startup_splash is None and type(splash) is SplashScreen:
        splash.enable_isolated_renderer()
    splash.show()
    splash.bump(0.15)
    app.processEvents()

    def build_window(*, inside_loop: bool = False):
        animated_startup = hasattr(splash, "when_ready")
        if not animated_startup and visual_shell.should_prewarm_webengine(app_settings):
            splash.bump(0.20, "正在预热渲染引擎…")
            from codepulse.desktop.workspace.desktop_workspace_browser import prewarm_web_engine

            prewarm_web_engine()
        try:
            splash.bump(0.30, "正在读取设置…")
            app.processEvents()
            window = app_cls(
                default_workspace_root(),
                start_on_home=True,
                progress=splash.bump,
            )
        except (ConfigError, OSError) as exc:
            splash.close()
            show_startup_config_error(exc)
            if inside_loop:
                app.quit()
            return None
        app.processEvents()
        workspace_panel = getattr(window, "file_workspace", None)
        if not animated_startup:
            splash.bump(0.97, "正在预热终端…")
            if workspace_panel is not None:
                workspace_panel.warm_terminal()
                if visual_shell.should_prewarm_webengine(app_settings):
                    warm_html = getattr(workspace_panel, "warm_html_preview", None)
                    if callable(warm_html):
                        warm_html()
            warm_chat = getattr(window, "warm_chat_surface", None)
            if callable(warm_chat):
                warm_chat()

        from codepulse.desktop.workspace.desktop_workspace_terminal import ensure_hidden_console

        ensure_hidden_console()

        from codepulse.desktop.shell.desktop_startup_geometry import prepare_startup_geometry

        prepare_startup_geometry(window, window._settings, screen=splash.screen())
        window._remember_geometry = True
        splash.finish(window)
        if not getattr(window, "providers", None):
            QTimer.singleShot(
                300,
                window,
                lambda: window._set_status("尚未配置模型，请前往「设置 → 模型」添加 API Key", timeout_ms=8000),
            )
        schedule_post_startup_warmup(
            window,
            splash,
            app_settings,
            animated_startup=animated_startup,
            source_file=source_file,
        )
        return window

    if hasattr(splash, "when_ready"):
        splash.when_ready(lambda: build_window(inside_loop=True))
    elif build_window() is None:
        return
    app.exec()
