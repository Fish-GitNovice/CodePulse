"""Window events, geometry, paint, attachment strip, and teardown mixin for :class:`SilverDesktopApp`."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QRectF, QSettings, QSize, Qt, QThreadPool, QTimer
from PySide6.QtGui import QColor, QImageReader, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QSizePolicy, QWidget
from shiboken6 import isValid

from codepulse.desktop.chat.desktop_attachments import (
    FileAttachmentCard,
    ImageAttachmentThumb,
    image_thumb_pixmap,
    preview_image,
    shutdown_image_executor,
)
from codepulse.desktop.chat.desktop_chat import ChatLineEdit, ChatPlainTextEdit, ChatTextBrowser, editors_with_selection
from codepulse.desktop.desktop_glass_build import (
    CAPABILITY_PROMPTS,
    CAPABILITY_TITLES,
    COMPOSER_BOTTOM_MARGIN,
    COMPOSER_EMPTY_WIDTH,
    COMPOSER_PANEL_WIDTH,
    COMPOSER_WIDTH,
)
from codepulse.desktop.shell.desktop_window_shape import WINDOW_RADIUS, snap_frame
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_wallpaper_host as wallpaper_host
from codepulse.desktop.theme.desktop_wallpaper import compose_background
from codepulse.glass import LiquidPanel, PromptEdit, apply_acrylic, belongs_to, clip_native_glass

LIGHT_INTERVAL_MS = 160
_ACTIVITY_EVENTS = frozenset({
    QEvent.Type.MouseMove,
    QEvent.Type.MouseButtonPress,
    QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick,
    QEvent.Type.Wheel,
    QEvent.Type.KeyPress,
    QEvent.Type.Resize,
})
_WINDOW_FILTER_EVENTS = _ACTIVITY_EVENTS | frozenset({QEvent.Type.WindowActivate})


class _GlassWindowMixin:
    """Window lifecycle, rounded clipping, compose relayout, paint, and teardown."""

    BACKGROUND_SURFACES = wallpaper_host.BACKGROUND_SURFACES
    _compose_background = staticmethod(compose_background)

    def showEvent(self, event):
        super().showEvent(event)
        self.acrylic_enabled = apply_acrylic(self, blur=False)
        from codepulse.desktop.shell.desktop_launch import apply_windows_window_icon
        apply_windows_window_icon(self)
        self._sync_window_shape()
        self._refresh_topbar_icons()
        self._layout_stage()
        self._keep_animating()

    def event(self, event):
        kind = event.type()
        if kind == QEvent.Type.WindowActivate:
            self._sync_appearance()
            reconcile = getattr(self, "_reconcile_projects_on_activate", None)
            if callable(reconcile) and self.isVisible():
                reconcile()
        handled = super().event(event)
        if kind == QEvent.Type.WinIdChange:
            from codepulse.desktop.shell.desktop_launch import apply_windows_window_icon
            apply_windows_window_icon(self)
        elif kind == QEvent.Type.DevicePixelRatioChange:
            self._sync_window_shape()
            self.update()
        elif kind in {QEvent.Type.Move, QEvent.Type.Resize} \
                and (self._add_menu is not None or self._add_panel is not None):
            self._reposition_open_popups()
        return handled

    def suspend_app_filter(self) -> None:
        """同步批量构造历史行期间暂摘窗口的应用级事件过滤器，避免空转跨越。"""
        self._app_filter_holds += 1
        if self._app_filter_holds == 1 and self._app_filter_installed:
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            self._app_filter_installed = False

    def resume_app_filter(self) -> None:
        """与 `suspend_app_filter` 配对：最外层恢复后重新挂回过滤器。"""
        self._app_filter_holds = max(0, self._app_filter_holds - 1)
        if self._app_filter_holds == 0 and not self._app_filter_installed:
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self)
                self._app_filter_installed = True

    def eventFilter(self, watched, event):
        if getattr(self, "_closing", False) or not isValid(self) or watched is None or not isValid(watched) or event is None:
            return False
        try:
            kind = event.type()
        except RuntimeError:
            return False
        if kind not in _WINDOW_FILTER_EVENTS:
            return False
        stage = getattr(self, "stage", None)
        if kind == QEvent.Type.Resize and stage is not None and isValid(stage) and watched is stage:
            relayout = self._compose_relayout
            if relayout is not None:
                relayout.start()
        elif kind == QEvent.Type.MouseButtonPress and belongs_to(self, watched):
            if event.button() == Qt.MouseButton.LeftButton:
                self._clear_editor_selection(watched)
            focused = QApplication.focusWidget()
            if (focused is not None and isValid(focused) and isinstance(focused, PromptEdit)
                    and watched is not focused and not focused.isAncestorOf(watched)):
                focused.clearFocus()
        motion = self._wallpaper_motion
        motion_active = bool(motion is not None and getattr(motion, "_active", True))
        needs_light = bool(self._busy and not self._light_timer.isActive())
        if (needs_light or motion_active) and kind in _ACTIVITY_EVENTS:
            active_input = (
                self._busy
                or (kind != QEvent.Type.Resize
                    and (kind != QEvent.Type.MouseMove
                         or event.buttons() != Qt.MouseButton.NoButton))
            )
            if active_input and belongs_to(self, watched):
                if needs_light:
                    self._keep_animating()
                if motion_active:
                    motion.note_input(
                        kind,
                        buttons=event.buttons() if kind == QEvent.Type.MouseMove else Qt.MouseButton.NoButton,
                    )
        return super().eventFilter(watched, event)

    def _clear_editor_selection(self, watched) -> None:
        """点击编辑器外面时清掉选区，并让编辑器交还焦点。"""
        if isinstance(watched, QWidget) and watched.property('preserveEditorSelection'):
            return
        command_bar = self.window_bar
        if (command_bar is not None and isinstance(watched, QWidget)
                and (watched is command_bar or command_bar.isAncestorOf(watched))):
            return
        targets = set(editors_with_selection())
        focused = QApplication.focusWidget()
        if isinstance(focused, (ChatTextBrowser, ChatPlainTextEdit, ChatLineEdit)):
            targets.add(focused)
        for editor in targets:
            if not isValid(editor):
                continue
            if watched is editor or editor.isAncestorOf(watched):
                continue
            editor.clear_selection()
            if editor.hasFocus():
                editor.clearFocus()

    def resizeEvent(self, event):
        ring = self.context_ring
        if ring is not None:
            ring.hide_popup()
        meter = getattr(self, "speed_meter", None)
        if meter is not None:
            meter.hide_popup()
        super().resizeEvent(event)
        self._sync_window_shape()
        if not (self.isMaximized() or self.isFullScreen()) and not self._shape_sync_pending:
            self._shape_sync_pending = True
            QTimer.singleShot(0, self, self._flush_sync_window_shape)
        if self.stage is not None and self._compose_relayout is not None:
            self._compose_relayout.start()

    def _flush_sync_window_shape(self):
        self._shape_sync_pending = False
        self._sync_window_shape()

    def changeEvent(self, event):
        super().changeEvent(event)
        kind = event.type()
        if kind == QEvent.Type.WindowStateChange:
            self._sync_window_shape()
            self.update()
        elif kind in (QEvent.Type.ScreenChangeInternal, QEvent.Type.DevicePixelRatioChange):
            self._sync_window_shape()
            self.update()
        elif kind == QEvent.Type.WindowActivate and hasattr(self, "greeting"):
            self._sync_greeting()

    def _window_corner_radius(self):
        if self.isMaximized() or self.isFullScreen():
            return 0
        return min(WINDOW_RADIUS, self.width() // 2, self.height() // 2)

    def _window_path(self):
        radius = self._window_corner_radius()
        rect = self.rect()
        ratio = self.devicePixelRatioF() or 1.0
        key = (rect.width(), rect.height(), radius, ratio)
        cached = self._window_path_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        path = QPainterPath()
        path.addRoundedRect(snap_frame(QRectF(rect), ratio), radius, radius)
        self._window_path_cache = (key, path)
        return path

    def _sync_window_shape(self, radius=WINDOW_RADIUS):
        corner = radius if self._window_corner_radius() else 0
        clip_native_glass(self, corner, native_border=False, region=False)
        main_panel = getattr(self, "main_panel", None)
        if main_panel is not None:
            from codepulse.glass.surface import window_corner_radius
            opaque = window_corner_radius(main_panel) == 0
            if main_panel.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent) != opaque:
                main_panel.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, opaque)
        topbar = self.topbar
        if topbar is not None and hasattr(topbar, "_sync_opaque_attribute"):
            topbar._sync_opaque_attribute()

    def _invalidate_compose_chain(self):
        """把 composer 的三层 sizeHint 缓存全部作废。"""
        layout = self.composer.layout()
        if layout is not None:
            layout.invalidate()
        self.composer.updateGeometry()
        self.compose_layout.invalidate()

    def _commit_compose_height(self):
        """输入框高度变了：同步重排，避免切帧闪烁。"""
        if self.stage is None:
            return
        if self._compose_commit_depth:
            self._compose_relayout.start()
            return
        self._compose_commit_depth = 1
        try:
            self._compose_relayout.stop()
            self._invalidate_compose_chain()
            self.compose_layout.activate()
            self._layout_stage()
        finally:
            self._compose_commit_depth = 0

    def _schedule_compose_relayout(self):
        if self.stage is None:
            return
        if self.sidebar_navigation is not None:
            self._invalidate_compose_chain()
        self._compose_relayout.start()

    def _refresh_topbar_icons(self):
        if self.topbar is None:
            return
        toggle = self.theme_toggle
        if toggle is not None:
            toggle.sync_theme()
        workspace = self.file_workspace
        if workspace is not None:
            workspace.sync_theme()
            workspace.refresh_toggle_icon()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.topbar_button.sync_theme()
        command_bar = self.window_bar
        if command_bar is not None:
            command_bar.apply_palette()

    def _dismiss_topbar_menu(self):
        from codepulse.desktop.shell import desktop_session_actions
        desktop_session_actions.dismiss_topbar_menu(self)

    def _topbar_menu(self, anchor, actions):
        from codepulse.desktop.shell import desktop_session_actions
        desktop_session_actions.show_topbar_menu(self, anchor, actions)

    def _current_session_title(self):
        from codepulse.desktop.shell import desktop_session_actions
        return desktop_session_actions.current_session_title(self)

    def _export_current_session(self, fmt):
        from codepulse.desktop.shell import desktop_session_actions
        desktop_session_actions.export_current_session(self, fmt)

    def _copy_conversation(self):
        from codepulse.desktop.shell import desktop_session_actions
        desktop_session_actions.copy_conversation(self)

    def _reveal_folder(self, path) -> None:
        from codepulse.desktop.shell import desktop_session_actions
        desktop_session_actions.reveal_folder(self, path)

    def _pick_capability(self, mode):
        if self.busy or mode not in CAPABILITY_PROMPTS:
            return
        for index in range(self.capability_menu.count()):
            if self.capability_menu.itemData(index) == mode:
                self.capability_menu.setCurrentIndex(index)
                self._set_status(f"能力模式：{CAPABILITY_TITLES.get(mode, mode)}", timeout_ms=2600)
                return

    def _delete_current_session(self):
        from codepulse.desktop.shell import desktop_session_actions
        desktop_session_actions.delete_current_session(self)

    def _sync_greeting(self):
        text = "让我们向未知前行"
        if self.greeting.text() != text:
            self.greeting.setText(text)
            self.welcome.layout().invalidate()

    def _composer_cap(self):
        if self.file_workspace.isVisible():
            return COMPOSER_PANEL_WIDTH
        if not self.showing_chat:
            return COMPOSER_EMPTY_WIDTH
        return COMPOSER_WIDTH

    def _sync_context_ring(self) -> None:
        active = bool(self.showing_chat)
        meter = getattr(self, "speed_meter", None)
        if meter is not None:
            if (not meter.isHidden()) != active:
                meter.setVisible(active)
            if active:
                meter.refresh()
        ring = getattr(self, "context_ring", None)
        if ring is None:
            return
        if (not ring.isHidden()) == active:
            return
        ring.setVisible(active)
        if active:
            # 切入对话态（含首条发送）不阻塞当前帧重算系统提示与工具定义开销。
            ring.refresh(defer_overhead=True)

    def _set_chat_mode(self, active):
        if (self._settings_dialog is None and not self._has_auxiliary_page()
                and self.main_stack.currentWidget() is not self.chat_panel):
            self.main_stack.setCurrentWidget(self.chat_panel)
        self.showing_chat = active
        self._sync_context_ring()
        workspace = self.file_workspace
        if workspace is not None:
            workspace.sync_context()
        self.welcome.setVisible(not active)
        self.transcript.setVisible(active)
        self.chat_title.setVisible(active)
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.sync_chat_mode(active)
        picker = self.workspace_picker
        if picker is not None:
            if not active:
                self._sync_workspace_picker()
            else:
                picker.close_popup()
            picker.setVisible(not active)
        if hasattr(self, "_sync_retry_notice"):
            self._sync_retry_notice()
        self.compose_layout.invalidate()
        self._layout_stage()

    def _stage(self, text):
        self._turn_stage = text
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_stage_changed()

    def _stage_status(self, text):
        self._turn_stage = text
        transcript = self.transcript
        activity = transcript.activity() if transcript is not None else None
        if activity is not None:
            activity.status(text)
        overview = getattr(self, "overview_store", None)
        if overview is not None:
            overview.on_stage_changed()

    def _refresh_light(self):
        if not self.busy:
            self._light_timer.stop()
            return
        if not self.isVisible() or self.isMinimized():
            return
        current = self.transcript.current
        if current is not None and current.turn_head is not None and current.turn_head.activity is not None:
            current.turn_head.activity.tick()
        activity = self.transcript.activity()
        if activity is not None:
            activity.tick()

    def _keep_animating(self):
        if not self.busy:
            self._light_timer.stop()
            return
        if not self._light_timer.isActive():
            self._light_timer.start(LIGHT_INTERVAL_MS)

    def _defer_message_action(self, message, mode):
        self._deferred_message_action = (message, mode)
        self.stop()
        self._set_status(f"正在停止，停止后继续{'撤回' if mode == 'recall' else '编辑'}…", timeout_ms=4000)

    def _run_deferred_message_action(self):
        pending, self._deferred_message_action = self._deferred_message_action, None
        if pending is None or self.busy:
            return
        message, mode = pending[0], pending[1]
        if message not in self.transcript.messages:
            return
        if mode == "recall_confirmed":
            _, _, index, target_content, snap_idx, restore = pending
            self._finish_confirmed_recall(index, target_content, snap_idx, restore)
        elif mode == "recall":
            self._recall_message(message)
        else:
            self._edit_message(message)

    def _clear_transient_toast(self, *prefixes: str) -> None:
        toast = getattr(self, "status_toast", None)
        if toast is None or not toast.isVisible():
            return
        current = getattr(toast, "_text", "") or ""
        if any(current.startswith(prefix) for prefix in prefixes):
            toast._timer.stop()
            toast.hide()

    def _set_status(self, text, *, timeout_ms=0):
        self._status_timer.stop()
        raw_text = str(text or "")
        usage = self._usage_text()
        text = usage if not raw_text else raw_text
        self.status.setText(text)
        self.status.setToolTip(text)
        self.status.hide()
        toast = getattr(self, "status_toast", None)
        if toast is not None:
            toast._timer.stop()
            toast.hide()
        if text and timeout_ms > 0:
            self._status_timer.start(timeout_ms)

    def _set_chat_title(self, title):
        full = re.sub(r"^[•·]\s*", "", " ".join((title or "").split())).strip() or "新会话"
        shown = full if len(full) <= 20 else full[:20].rstrip("，,。.;； ") + "…"
        self.chat_title.setText(shown)
        self.chat_title.setToolTip(full if shown != full else "")

    def paintEvent(self, event):
        with QPainter(self) as painter:
            radius = self._window_corner_radius()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, bool(radius))
            shape = self._window_path()
            if not self._background_pixmap.isNull():
                painter.setClipPath(shape)
                self._paint_background_image(painter)
                return
            painter.fillPath(shape, QColor(theme.token("page")))

    def _install_frame_probe(self) -> None:
        log = logging.getLogger(__name__)
        state = {"last": time.perf_counter()}

        def tick() -> None:
            now = time.perf_counter()
            gap = (now - state["last"]) * 1000.0
            state["last"] = now
            if gap < 40:
                return
            transcript = getattr(self, "transcript", None)
            scrolling = bool(transcript is not None and transcript.is_scrolling())
            log.warning(
                "frame stall %.0fms scrolling=%s busy=%s size=%sx%s",
                gap, scrolling, self.busy, self.width(), self.height(),
            )

        timer = QTimer(self)
        timer.setInterval(16)
        timer.timeout.connect(tick)
        timer.start()
        self._frame_probe_timer = timer

    @staticmethod
    def _make_settings() -> QSettings:
        from codepulse.desktop.settings.desktop_settings import open_desktop_settings
        return open_desktop_settings(settings_factory=QSettings)

    def _profile_stale(self) -> bool:
        from codepulse.desktop.settings.desktop_settings import overwritten_by_another_process
        return overwritten_by_another_process(self._settings, getattr(self, "_profile_stamp", None))

    @staticmethod
    def _read_background(path, *, quiet=False):
        if not path:
            return QPixmap()
        source = Path(path)
        try:
            if source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                raise ValueError("请选择 PNG、JPEG、WebP 或 BMP 图片")
            if not source.is_file() or source.stat().st_size > 30 * 1024 * 1024:
                raise ValueError("图片不存在或超过 30 MB")
            reader = QImageReader(str(source))
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid() and max(size.width(), size.height()) > 4096:
                scale = 4096 / max(size.width(), size.height())
                reader.setScaledSize(QSize(max(1, round(size.width() * scale)),
                                           max(1, round(size.height() * scale))))
            image = reader.read()
            if image.isNull():
                raise ValueError("无法读取这张图片")
            return QPixmap.fromImage(image)
        except (OSError, ValueError):
            if quiet:
                return QPixmap()
            raise

    def _refresh_background_surfaces(self):
        wallpaper_host.refresh_background_surfaces(self)

    def set_lightweight_shell(self, enabled: bool, *, persist: bool = True) -> None:
        from codepulse.desktop.shell import desktop_visual_shell as visual_shell
        visual_shell.set_lightweight_shell(self, enabled, persist=persist)

    def _start_background_fade(self):
        wallpaper_host.start_background_fade(self)

    def _tick_background_fade(self):
        wallpaper_host.tick_background_fade(self)

    def _background_fade_elapsed(self) -> float:
        return wallpaper_host.background_fade_elapsed(self)

    def _draw_clipped_background(self, painter, pixmap):
        wallpaper_host.draw_clipped_background(self, painter, pixmap)

    def _paint_background_image(self, painter, *, soft=False):
        wallpaper_host.paint_background_image(self, painter, soft=soft)

    def _paint_background_fade(self, painter):
        wallpaper_host.paint_background_fade(self, painter)

    def _commit_background(self, values):
        return wallpaper_host.commit_background(self, values)

    def _apply_background_layout(self, mode, position, zoom=1., focus_x=.5, focus_y=.5):
        return wallpaper_host.apply_background_layout(self, mode, position, zoom, focus_x, focus_y)

    @staticmethod
    def _background_storage_dir():
        return wallpaper_host.background_storage_dir()

    def _apply_background_selection(self, selection):
        return wallpaper_host.apply_background_selection(self, selection)

    def toggle_maximized(self):
        self.showNormal() if self.isMaximized() or self.isFullScreen() else self.showMaximized()
        self.max_button.update()

    def _input_changed(self):
        has_content = self._composer_has_content()
        self.send_button.setEnabled(
            has_content
            and not self._input_locked
            and not self._document_imports.pending_paths()
        )
        self._sync_send_controls(has_content=has_content)
        self._show_command_hint()

    def _composer_has_content(self) -> bool:
        if getattr(self, "_attached_files", None) or getattr(self, "_attached_images", None):
            return True
        editor = getattr(self, "input", None)
        if editor is None:
            return False
        doc = editor.document()
        if doc.isEmpty():
            return False
        block = doc.begin()
        while block.isValid():
            if block.text().strip():
                return True
            block = block.next()
        return False

    def _sync_send_controls(self, *, has_content: bool | None = None):
        controls = getattr(self, "send_controls", None)
        send = getattr(self, "send_button", None)
        if controls is None or send is None:
            return
        if has_content is None:
            has_content = self._composer_has_content()
        staged = has_content and not self._input_locked
        controls.setCurrentWidget(send if (not self.busy or staged) else self.stop_button)
        preparing = bool(self._document_imports.pending_paths())
        state = "preparing" if preparing else ("queue" if self.busy else "ready")
        if send.property("sendState") != state:
            send.setProperty("sendState", state)
            send.update()
        shortcut = (
            "Ctrl+Enter"
            if getattr(getattr(self, "input", None), "send_shortcut", "enter") == "ctrl_enter"
            else "Enter"
        )
        tip = "解析附件中" if preparing else (f"补充发送 · {shortcut}" if self.busy else f"发送 · {shortcut}")
        if send.toolTip() != tip:
            send.setToolTip(tip)

    def _show_command_hint(self):
        if self.busy:
            return
        doc = self.input.document()
        first_text = doc.firstBlock().text().lstrip() if not doc.isEmpty() else ""
        if not first_text.startswith("/"):
            if self.status.text().startswith("命令："):
                self._set_status("")
            return
        candidates = self._command_completions(self.input.toPlainText())
        if candidates:
            names = "  ".join(f"/{command.name}" for command in candidates[:6])
            suffix = "  …" if len(candidates) > 6 else "  ·  Tab 补全"
            self._set_status(f"命令：{names}{suffix}")
        elif self.status.text().startswith("命令："):
            self._set_status("")

    def _refresh_attachments(self):
        for chip in self.file_chip_buttons:
            self.attachment_layout.removeWidget(chip)
            chip.deleteLater()
        self.file_chip_buttons.clear()
        pending_documents = self._document_imports.pending_paths()
        for path in [*self._attached_files, *pending_documents]:
            file_path = Path(path)
            chip = FileAttachmentCard(file_path, pending=(path in pending_documents), parent=self.attachment_strip)
            chip.remove_requested.connect(lambda _=None, key=path: self._remove_file(key))
            self.attachment_layout.insertWidget(self.attachment_layout.count() - 1, chip)
            self.file_chip_buttons.append(chip)
        for key, image in self._attached_images.items():
            chip = LiquidPanel(radius=16, strength=.45)
            chip.setProperty("lightIsland", False)
            chip.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            chip.setMaximumHeight(54)
            row = QHBoxLayout(chip)
            row.setContentsMargins(3, 3, 3, 3)
            row.setSpacing(0)
            thumbnail = ImageAttachmentThumb(image_thumb_pixmap(image, self.devicePixelRatioF()))
            if key not in self._popped_image_keys:
                self._popped_image_keys.add(key)
                thumbnail.appear(on_frame=self._grow_layout_tick)
            thumbnail.clicked.connect(lambda _checked=False, image=image: preview_image(image, self))
            thumbnail.remove_requested.connect(lambda _=None, key=key: self._remove_file(key))
            theme.style_widget(thumbnail, "border:none; border-radius:9px; background:@field;")
            thumbnail.setToolTip(image.name)
            row.addWidget(thumbnail)
            self.attachment_layout.insertWidget(self.attachment_layout.count() - 1, chip)
            self.file_chip_buttons.append(chip)
        self._popped_image_keys &= set(self._attached_images)
        self.attachment_strip.setVisible(bool(self._attached_files or self._attached_images or pending_documents))
        self._style_attachment_surface()
        if hasattr(self, "_sync_retry_notice"):
            self._sync_retry_notice()
        self.compose_layout.invalidate()
        self._layout_stage()
        self._input_changed()

    def _remove_file(self, path):
        if not self._input_locked:
            was_pending = path in self._document_imports.pending_paths()
            self._document_imports.cancel(path)
            self._attached_files.pop(path, None)
            self._attached_images.pop(path, None)
            self._popped_image_keys.discard(path)
            self._refresh_attachments()
            if was_pending:
                pending = len(self._document_imports.pending_paths())
                self._set_status(f"正在读取 {pending} 个文档…" if pending else "")

    def _grow_layout_tick(self):
        self._invalidate_compose_chain()
        new_height = self.compose_layout.sizeHint().height()
        if new_height == self.compose_group.height():
            layout = self.composer.layout()
            if layout is not None:
                layout.activate()
            self.compose_layout.activate()
            return
        if self.showing_chat and self.compose_group.width() > 0:
            self._apply_compose_height_only(new_height)
            return
        self._layout_stage()

    def _apply_compose_height_only(self, height: int):
        self._compose_relayout.stop()
        rect = self.compose_group.geometry()
        x, width = rect.x(), rect.width()
        bottom_margin = COMPOSER_BOTTOM_MARGIN
        y = max(0, self.stage.height() - height - bottom_margin)
        if rect.getRect() != (x, y, width, height):
            self.compose_group.setGeometry(x, y, width, height)
            self.compose_layout.activate()
        transcript_width = max(1, self.stage.width())
        geometry = (0, 0, transcript_width, max(1, y))
        if self.transcript.geometry().getRect() != geometry:
            self.transcript.setGeometry(*geometry)
            self.stage.update()
        self._sync_transcript_right_chrome()
        overview_ctrl = self.overview_controller
        if overview_ctrl is not None:
            overview_ctrl.relayout()
        approvals = self._approvals
        if approvals is not None:
            approvals.relayout()
        question = self._clarification_card
        if question is not None:
            question.relayout()

    def _stop_active_work(self) -> None:
        """Stop active turns, background commands, pending pool jobs, and image workers (idempotent)."""
        if getattr(self, "_active_work_stopped", False):
            return
        self._active_work_stopped = True
        shutdown_event = getattr(self, "_shutdown_event", None)
        if shutdown_event is not None:
            shutdown_event.set()
        overview_ctrl = getattr(self, "overview_controller", None)
        if overview_ctrl is not None:
            overview_ctrl.shutdown()
        overview_store = getattr(self, "overview_store", None)
        if overview_store is not None:
            overview_store.shutdown()
        board = getattr(self, "background_board", None)
        if board is not None:
            board.shutdown()
        from codepulse.background import background_hub

        background_hub().kill_all()
        session_runs = getattr(self, "session_runs", None)
        if session_runs is not None:
            session_runs.cancel_all()
        approvals = getattr(self, "_approvals", None)
        if approvals is not None:
            approvals.cancel_all()
        monitor = getattr(self, "_model_config_watch", None)
        if monitor is not None:
            monitor.close()
        from codepulse.desktop.chat.desktop_clarification import close_question
        close_question(self)
        doc_imports = getattr(self, "_document_imports", None)
        if doc_imports is not None:
            doc_imports.cancel_all()
        automation_job = getattr(self, "_automation_start_job", None)
        if automation_job is not None and hasattr(automation_job, "cancelled"):
            automation_job.cancelled.set()
        QThreadPool.globalInstance().clear()
        shutdown_image_executor(wait=False)
        if getattr(self, "busy", False):
            self.stop()
        deadline = time.monotonic() + 3.0
        seen_threads: set[int] = set()
        run_threads = tuple(run.thread for run in session_runs.runs.values()) if session_runs is not None else ()
        for thread in (getattr(self, "_turn_thread", None), *run_threads):
            if thread is None or id(thread) in seen_threads:
                continue
            seen_threads.add(id(thread))
            is_alive = getattr(thread, "is_alive", None)
            join = getattr(thread, "join", None)
            if callable(is_alive) and is_alive() and callable(join):
                join(timeout=max(0.0, deadline - time.monotonic()))

    def _shutdown_runtime_resources(self) -> None:
        """Tear down views, timers, workspace, dialogs, thread pools, and worker loop (idempotent)."""
        if getattr(self, "_runtime_shut_down", False):
            return
        self._runtime_shut_down = True
        self._stop_active_work()
        try:
            from codepulse.tool.static_preview import previews
            previews.close()
        except Exception:
            logging.getLogger(__name__).debug("关闭静态预览服务失败", exc_info=True)
        try:
            from codepulse.automation.client import request as automation_request
            from codepulse.automation.paths import automation_home
            auto_home = Path(automation_home())
            if (auto_home / "endpoint.json").is_file():
                automation_request("browser_close_all", auto_home, {"interactive_only": True}, home=auto_home, timeout=1.0)
        except Exception:
            logging.getLogger(__name__).debug("退出时关闭交互浏览器上下文失败", exc_info=True)
        self._closing = True
        self._flush_persistence(shutdown=True)
        controller = getattr(self, "session_controller", None)
        if controller is not None:
            controller.close(close_journals=True)
        conversation_view = getattr(self, "conversation_view", None)
        if conversation_view is not None:
            conversation_view.close()
        relayout = getattr(self, "_compose_relayout", None)
        if relayout is not None:
            relayout.stop()
        messages = getattr(self, "messages", None)
        if messages is not None:
            messages.on_put = None
        for timer_attr in ("_drain_timer", "_light_timer", "_status_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()
        file_workspace = getattr(self, "file_workspace", None)
        if file_workspace is not None:
            file_workspace.shutdown()
        ring = getattr(self, "context_ring", None)
        if ring is not None:
            ring.hide_popup()
        self._plugin_return = False
        plugins = getattr(self, "_plugins_page", None)
        if plugins is not None and isValid(plugins):
            if hasattr(plugins, "shutdown"):
                plugins.shutdown()
            else:
                plugins.timer.stop()
        runtime_page = getattr(self, "_runtime_page", None)
        if runtime_page is not None and isValid(runtime_page) and hasattr(runtime_page, "shutdown"):
            runtime_page.shutdown()
        dispose_settings_cache = getattr(self, "_dispose_settings_cache", None)
        if callable(dispose_settings_cache):
            dispose_settings_cache()
        close_account = getattr(self, "_close_account_controller", None)
        if callable(close_account):
            close_account()
        for dialog_attr in (
            "_settings_dialog",
            "_command_palette",
            "_automation_page",
            "_usage_page",
            "teams_dialog",
            "_create_project_dialog",
        ):
            dialog = getattr(self, dialog_attr, None)
            if dialog is not None and isValid(dialog):
                dispose = getattr(dialog, "_web_dispose", None)
                if callable(dispose):
                    try:
                        dispose()
                    except RuntimeError:
                        pass
                dialog.close()
        for viewer in list(getattr(self, "_viewers", ())):
            viewer.close()
        QThreadPool.globalInstance().waitForDone(1000)
        loop = getattr(self, "_worker_loop", None)
        if loop is not None and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._shutdown_worker_loop(), loop)
            thread = getattr(self, "_worker_thread", None)
            if thread is not None and thread.is_alive():
                thread.join(timeout=10.0)
                if thread.is_alive() and not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(loop.stop)
                    except RuntimeError:
                        pass
                    thread.join(timeout=1.0)
        if controller is not None:
            controller.close()
        session_runs = getattr(self, "session_runs", None)
        if session_runs is not None:
            session_runs.close()

    def closeEvent(self, event):
        self._stop_active_work()
        self._discard_blank_session()
        self._persist_usage()
        self._flush_persistence(shutdown=True)
        self.session_controller.close(close_journals=True)
        self._remember_project_view()
        navigation = self.sidebar_navigation
        if navigation is not None:
            navigation.save_expanded()
        if self._remember_geometry and not self._profile_stale():
            self._settings.setValue("geometry", self.saveGeometry())
            self._settings.sync()
        for selector in (self.provider_menu, self.permission_menu):
            if selector.popup is not None:
                selector.popup.close()
        app = QApplication.instance()
        if app is not None and getattr(self, "_app_filter_installed", False):
            app.removeEventFilter(self)
            self._app_filter_installed = False
        nav_resize = self.navigation_resize
        if nav_resize is not None:
            nav_resize.detach()
        self._shutdown_runtime_resources()
        if hasattr(self, "_sync_sleep_guard"):
            self._sync_sleep_guard(force_release=True)
        controller = getattr(self, "_appearance_controller", None)
        if controller is not None:
            controller.detach(self)
            self._appearance_controller = None
        if self._system_scheme_signal is not None:
            signal, self._system_scheme_signal = self._system_scheme_signal, None
            try:
                signal.disconnect(self._on_system_scheme_changed)
            except (RuntimeError, TypeError):
                pass
        super().closeEvent(event)
