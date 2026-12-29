"""后台任务的三段式界面：右上角胶囊 → 弹出面板 → 右侧详情。

形态参考 WorkBuddy 的「N 个后台任务运行中」：

* **胶囊**固定在标题栏下方的聊天面板右上角，只在有任务时出现；点了展开面板。
* **面板**是胶囊的展开态：标题行 + 1px 分隔线 + 最高 96px 的滚动列表；每行
  悬停才露出取消按钮，取消前二次确认。
* **详情**放在右侧工作台的标签页里（本项目没有独立的右侧详情面，最接近的
  落位就是 `FileWorkspace` 的标签页），按前缀比对做增量写入并吸底。

所有数据来自 :mod:`codepulse.background` 的注册表。注册表在读取线程里发通知，
这里用 ``Signal`` 跨线程收敛成 GUI 线程的一次刷新——绝不在工作线程里碰控件。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
import time

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QFontMetrics, QIcon, QPainter, QTextCursor
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.background import (
    TerminalView, background_hub, completed, failed, format_duration, killed, running, scope_key,
)
from codepulse.tool.static_preview import previews
from codepulse.toolnames import canonical_tool_name
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup, PopupToggle
from codepulse.desktop.theme.desktop_scrollbars import RevealPlainTextEdit, RevealScrollArea
from codepulse.desktop.theme.desktop_tooltip import TIP_GAP, anchored_position
from codepulse.desktop.theme.desktop_typography import set_ui_height, control_font, ui_px, workspace_mono_font
from codepulse.font_catalog import WORKSPACE_MONO_FONT_STACK_CSS
from codepulse.glass.controls import flat_button
from codepulse.glass.dialog import GlassDialog, ModalScrim
from codepulse.glass.surface import centered_label, label

# 详情页最多显示的字符数：注册表本身硬截 2 MB，但把 2 MB 全塞进
# QPlainTextEdit 会让滚动和重排变卡，所以展示层再收一道。
DISPLAY_LIMIT = 400_000
# 面板列表单行设计高度与最大滚动高度（约 4 行完整可见，超出平滑滚动）。
ROW_HEIGHT = 36
ROW_SPACING = 4
LIST_PAD_Y = 2
PANEL_MAX_HEIGHT = ROW_HEIGHT * 4 + ROW_SPACING * 3 + LIST_PAD_Y * 2


def status_text(view) -> str:
    """状态文案：运行中补耗时，历史快照显示「已结束」，其余显示总耗时。"""
    if view.status == running:
        return "已运行 " + format_duration(view.started_at, None)
    if view.status == "historical":
        return "已结束"
    if view.status == completed:
        return "已完成 · " + view.duration()
    if view.status == killed:
        return "已取消 · " + view.duration()
    if view.status == failed:
        if getattr(view, "terminal_id", "").startswith("hist_") or view.ended_at == view.started_at:
            return "任务失败"
        return "任务失败 · " + view.duration()
    return ""


def short_title(view, limit: int = 40) -> str:
    title = " ".join((view.description or view.command or "").split())
    if not title:
        return "后台任务"
    return title if len(title) <= limit else title[:limit - 1] + "…"


def pill_text(active_count: int, total: int) -> str:
    if total <= 0:
        return ""
    if active_count:
        return f"{active_count} 个后台任务运行中"
    return f"{total} 个后台任务已完成"


def _parse_tool_json(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def _history_background_tasks(
    window,
    *,
    existing_ids: set[str],
    existing_urls: set[str],
    existing_cmds: set[str] | None = None,
) -> tuple[TerminalView, ...]:
    """从最近一轮会话历史中还原已结束的后台命令与静态预览（实时进程优先，同命令去重）。"""
    showing_chat = bool(getattr(window, "showing_chat", False))
    session_id = str(getattr(window, "session_id", "") or "")
    conv = getattr(window, "conversation", None)
    history = getattr(conv, "history", None) if conv is not None else None
    if not history or (not session_id and not showing_chat):
        return ()

    start = 0
    for idx in range(len(history) - 1, -1, -1):
        msg = history[idx]
        if getattr(msg, "role", "") == "user" and not getattr(msg, "tool_results", None):
            start = idx + 1
            break

    recent_history = history[start:]
    if not recent_history:
        return ()

    res_map: dict[str, tuple[bool, dict]] = {}
    for msg in recent_history:
        for res in getattr(msg, "tool_results", None) or ():
            tid = str(getattr(res, "tool_use_id", "") or "")
            if tid:
                res_map[tid] = (bool(getattr(res, "is_error", False)), _parse_tool_json(getattr(res, "content", "")))

    deduped: list[TerminalView] = []
    seen_ids = set(existing_ids)
    seen_urls = set(existing_urls)
    seen_cmds = set(existing_cmds or ())
    seen_keys: set[tuple[str, str]] = set()
    for msg_idx in range(len(recent_history) - 1, -1, -1):
        msg = recent_history[msg_idx]
        msg_ts = getattr(msg, "created_at", None)
        ts = float(msg_ts) if isinstance(msg_ts, (int, float)) and msg_ts > 0 else time.time()
        calls = getattr(msg, "tool_uses", None) or getattr(msg, "tool_calls", None) or ()
        for call_idx in range(len(calls) - 1, -1, -1):
            call = calls[call_idx]
            call_id = str(getattr(call, "tool_use_id", "") or getattr(call, "id", "") or "")
            canon = canonical_tool_name(str(getattr(call, "name", "") or "")).lower()
            args = getattr(call, "input", None)
            if args is None:
                args = getattr(call, "arguments", None)
            if not isinstance(args, dict):
                args = {}
            is_err, payload = res_map.get(call_id, (False, {}))

            if canon in ("run", "bash") and args.get("run_in_background"):
                tid = str(payload.get("terminal_id") or "")
                cmd = str(payload.get("command") or args.get("command") or "")
                norm_cmd = cmd.strip()
                dedup_key = ("bg", norm_cmd or tid or call_id)
                if (tid and tid in seen_ids) or (norm_cmd and norm_cmd in seen_cmds) or dedup_key in seen_keys:
                    continue
                if tid:
                    seen_ids.add(tid)
                if norm_cmd:
                    seen_cmds.add(norm_cmd)
                seen_keys.add(dedup_key)
                desc = str(payload.get("description") or args.get("description") or "").strip()
                cwd = str(payload.get("cwd") or getattr(window, "project", "") or "")
                deduped.append(TerminalView(
                    terminal_id=f"hist_bg:{tid or call_id or len(deduped)}",
                    command=cmd,
                    cwd=cwd,
                    description=desc,
                    status=failed if is_err else "historical",
                    started_at=ts,
                    ended_at=ts,
                    exit_code=1 if is_err else 0,
                    signal="",
                    output_bytes=0,
                    truncated=False,
                ))
            elif canon == "start_preview" and not is_err:
                url = str(payload.get("url") or "")
                path_str = str(payload.get("path") or args.get("path") or "")
                dedup_key = ("preview", url or path_str)
                if (url and url in seen_urls) or dedup_key in seen_keys:
                    continue
                if url:
                    seen_urls.add(url)
                seen_keys.add(dedup_key)
                name = Path(path_str).name if path_str else ""
                deduped.append(TerminalView(
                    terminal_id=f"hist_preview:{call_id or len(deduped)}",
                    command=url or path_str,
                    cwd=path_str,
                    description=f"静态预览 {name}".strip(),
                    status="historical",
                    started_at=ts,
                    ended_at=ts,
                    exit_code=0,
                    signal="",
                    output_bytes=0,
                    truncated=False,
                ))
    deduped.reverse()
    return tuple(deduped)


class BackgroundTaskBoard(QObject):
    """注册表与界面之间唯一的桥：跨线程唤醒、按会话取快照、统一取消。"""

    wake = Signal()
    # 取消在工作线程里收尾之后的结果 (terminal_id, outcome)：跨线程收敛回界面线程。
    cancel_settled = Signal(str, str)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.tasks = []
        self.active_count = 0
        self.cancel_supported = True
        self.version = 0
        self._last_snapshot_sig = None
        self._hist_cache_sig = None
        self._hist_cache_tasks: tuple[TerminalView, ...] = ()
        self._listeners = []
        self._hub = background_hub()
        self._unsubscribe = self._hub.subscribe(self._hub_changed)
        self._preview_unsubscribe = previews.subscribe(self._hub_changed)
        # 工作线程 emit → 队列投递到 GUI 线程；合并成一帧再读快照。
        self.wake.connect(self._schedule, Qt.ConnectionType.QueuedConnection)
        self.cancel_settled.connect(self._on_cancel_settled, Qt.ConnectionType.QueuedConnection)
        self._coalesce = QTimer(self)
        self._coalesce.setSingleShot(True)
        self._coalesce.setInterval(40)
        self._coalesce.timeout.connect(self.refresh)
        # 轮询兜底：仅在存在运行中任务时开启 700ms 刷新计时器；空闲时停止轮询。
        self._poller = QTimer(self)
        self._poller.setInterval(700)
        self._poller.timeout.connect(self.refresh)

    # ── 订阅 ──────────────────────────────────────────────────────
    def add_listener(self, callback) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def _hub_changed(self, _scope) -> None:
        self.wake.emit()

    def _schedule(self) -> None:
        if not self._coalesce.isActive():
            self._coalesce.start()

    # ── 数据 ──────────────────────────────────────────────────────
    def scope(self):
        return scope_key(getattr(self.window, "project", ""), getattr(self.window, "session_id", "") or "")

    def hub(self):
        """面板与详情共用同一个注册表实例（测试会替换它）。"""
        return self._hub

    def view_of(self, terminal_id):
        return next((task for task in self.tasks if task.terminal_id == terminal_id), None)

    def refresh(self) -> None:
        scope = self.scope()
        hub_tasks = tuple(self._hub.snapshot(scope))
        preview_tasks = previews.snapshots(scope)
        live_ids = {task.terminal_id for task in hub_tasks}
        live_urls = {task.command for task in preview_tasks}
        live_cmds = {task.command.strip() for task in hub_tasks if task.command and task.command.strip()}
        conv = getattr(self.window, "conversation", None)
        history = getattr(conv, "history", None) if conv is not None else None
        last_msg = history[-1] if history else None
        hist_key = (
            scope,
            bool(getattr(self.window, "showing_chat", False)),
            id(history) if history else None,
            len(history) if history else 0,
            id(last_msg) if last_msg is not None else None,
            len(getattr(last_msg, "tool_uses", ()) or ()) if last_msg is not None else 0,
            len(getattr(last_msg, "tool_results", ()) or ()) if last_msg is not None else 0,
            tuple(sorted(live_ids)),
            tuple(sorted(live_urls)),
            tuple(sorted(live_cmds)),
        )
        if hist_key != self._hist_cache_sig:
            self._hist_cache_sig = hist_key
            self._hist_cache_tasks = _history_background_tasks(
                self.window,
                existing_ids=live_ids,
                existing_urls=live_urls,
                existing_cmds=live_cmds,
            )
        tasks = list(hub_tasks) + list(preview_tasks) + list(self._hist_cache_tasks)
        active = sum(1 for task in tasks if task.running)
        if active > 0:
            if not self._poller.isActive():
                self._poller.start()
        elif self._poller.isActive():
            self._poller.stop()
        sig = (
            scope,
            tuple((task.terminal_id, task.status, bool(task.running), getattr(task, "ended_at", None)) for task in tasks),
        )
        # Skip idle 700ms redraws when nothing is running and the snapshot is unchanged.
        if active == 0 and sig == getattr(self, "_last_snapshot_sig", None):
            return
        self._last_snapshot_sig = sig
        self.tasks, self.active_count = tasks, active
        self.version += 1
        for listener in list(self._listeners):
            try:
                listener()
            except RuntimeError:
                self.remove_listener(listener)  # 控件已经销毁
            except Exception:  # 单个监听方出问题不能带死整块界面
                logging.getLogger(__name__).debug("background task listener failed", exc_info=True)

    # ── 动作 ──────────────────────────────────────────────────────
    def open_detail(self, terminal_id: str) -> None:
        workspace = getattr(self.window, "file_workspace", None)
        if workspace is None:
            return
        if terminal_id.startswith("preview:"):
            entry = previews.entry_of(terminal_id)
            if entry is not None and entry.is_file():
                workspace.open_file(entry)
                return
            url = previews.url_of(terminal_id)
            if url:
                workspace.open_in_browser()
                browser = getattr(workspace, "browser_page", None)
                if browser is not None and browser._ensure_view():
                    browser.set_location(url)
                    browser.view.load(QUrl(url))
                return
        if terminal_id.startswith("hist_preview:"):
            view = self.view_of(terminal_id)
            if view is not None and view.cwd:
                entry = Path(view.cwd)
                if entry.is_file():
                    workspace.open_file(entry)
                    return
        workspace.open_background_task(terminal_id)

    def cancel(self, terminal_id: str) -> str:
        """请求取消并立刻返回；终止与等待不占界面线程。

        ``hub.cancel`` 要等进程退出（最长 2 s，外加 taskkill 自身的开销），关预览
        服务要等 HTTP 服务器收尾——两者都曾直接跑在界面线程上，点完取消之后的那几帧
        就卡在那里。这里只做判定，收尾结果经 ``cancel_settled`` 回到界面线程再提示。
        """
        if not self.cancel_supported:
            return "unsupported"
        if terminal_id.startswith("preview:"):
            outcome = "cancelling"

            def stop_preview() -> None:
                try:
                    self.cancel_settled.emit(terminal_id, previews.stop_service(terminal_id))
                except Exception:  # noqa: BLE001 - 收尾线程不能被服务器的异常带死
                    logging.getLogger(__name__).debug("停止预览服务失败", exc_info=True)

            threading.Thread(target=stop_preview, daemon=True, name="bg-cancel-preview").start()
        else:
            outcome = self._hub.cancel_async(
                terminal_id, lambda result: self.cancel_settled.emit(terminal_id, result))
        if outcome == "cancel_failed":
            self.window._set_status("后台任务取消失败，它可能仍在运行", timeout_ms=4200)
        self.refresh()
        return outcome

    def _on_cancel_settled(self, terminal_id: str, outcome: str) -> None:
        if outcome == "cancel_failed":
            self.window._set_status("后台任务取消失败，它可能仍在运行", timeout_ms=4200)
        self.refresh()

    def shutdown(self) -> None:
        self._poller.stop()
        self._coalesce.stop()
        for unsub in (self._unsubscribe, getattr(self, "_preview_unsubscribe", None)):
            if callable(unsub):
                try:
                    unsub()
                except Exception:
                    logging.getLogger(__name__).debug("取消后台任务/预览监听失败", exc_info=True)
        self._listeners.clear()
        self._hub.kill_scope(self.scope())


class CancelTaskDialog(GlassDialog):
    """取消后台任务前的二次确认；后台任务被终止后无法恢复。"""

    corner_radius = 20
    native_border = False

    def __init__(self, parent, title: str):
        super().__init__(parent)
        self.setWindowTitle("取消后台任务？")
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._scrim = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)
        heading = label("取消这个后台任务？", "dialogTitle")
        theme.style_widget(heading, "color:@ink; font-size:15px; font-weight:700; background:transparent;")
        layout.addWidget(heading)
        detail = label(f"{title}\n取消后进程会被终止，已产生的输出仍保留在面板里。", "muted")
        detail.setWordWrap(True)
        detail.setFont(control_font(13))
        theme.style_widget(detail, "color:@muted; font-size:13px; background:transparent;")
        layout.addWidget(detail)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addStretch()
        self.keep_button = QPushButton("继续运行")
        set_ui_height(self.keep_button, 28)
        # 与表单弹窗同口径：按钮字号显式写进样式表，不能继承 GlassDialog 压在
        # 窗口上的 15px 正文规则，否则确认按钮会比旁边的 13px 说明大一圈。
        theme.style_widget(self.keep_button,
            "QPushButton { background:@sheet; color:@ink; border:1px solid @border; border-radius:9px;"
            " padding:0 14px; font-size:13px; font-weight:500; }"
            "QPushButton:hover { background:@hover; }")
        self.keep_button.clicked.connect(self.reject)
        actions.addWidget(self.keep_button)
        self.stop_button = QPushButton("取消任务")
        set_ui_height(self.stop_button, 28)
        # 与「完全访问」确认框用同一档实心红：白字压在 @danger_ink（浅色档的
        # #f87171）上对比度不够，危险动作的按钮必须两边都看得清。
        theme.style_widget(self.stop_button,
            "QPushButton { background:#df4052; color:#ffffff; border:none; border-radius:9px;"
            " padding:0 14px; font-size:13px; font-weight:500; }"
            "QPushButton:hover { background:#ca3042; }")
        self.stop_button.clicked.connect(self.accept)
        actions.addWidget(self.stop_button)
        layout.addLayout(actions)
        self.set_responsive_width(360, scale_ui_px=True, min_floor=240)

    def _release_scrim(self) -> None:
        if self._scrim is not None:
            self._scrim.release()
            self._scrim = None

    def showEvent(self, event):
        if self._scrim is None:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            self._scrim = ModalScrim.attach(host)
        super().showEvent(event)
        self.keep_button.setFocus(Qt.FocusReason.PopupFocusReason)

    def hideEvent(self, event):
        self._release_scrim()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._release_scrim()
        super().closeEvent(event)

    def done(self, result):
        self._release_scrim()
        super().done(result)


class _TaskStatusDot(QWidget):
    """任务状态小圆点：运行中亮青绿、已完成柔和绿、失败红、取消灰。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status = running
        self.setFixedSize(8, 8)

    def set_status(self, status: str) -> None:
        if self._status != status:
            self._status = status
            self.update()

    def paintEvent(self, event):
        token = {
            running: "running",
            completed: "positive",
            failed: "danger_ink",
            killed: "faint",
        }.get(self._status, "faint")
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color(token))
            painter.drawEllipse(1, 1, 6, 6)


class _TaskListScroll(RevealScrollArea):
    """按实际任务行数上报自然高度，避免 QScrollArea 默认 sizeHint 把行截成一半。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._content_height = 0

    def set_content_height(self, height: int) -> None:
        clamped = max(0, min(int(height), self.maximumHeight()))
        if self._content_height != clamped:
            self._content_height = clamped
            self.setMinimumHeight(clamped)
            self.updateGeometry()

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        if self._content_height > 0:
            return QSize(hint.width(), self._content_height)
        return hint

    def minimumSizeHint(self) -> QSize:
        if self._content_height > 0:
            return QSize(0, self._content_height)
        return super().minimumSizeHint()


class BackgroundTaskRow(QWidget):
    """面板里的一行：状态点 + 标题 + 耗时状态 + 悬停才出现的取消按钮。"""

    def __init__(self, view, capsule):
        super().__init__(capsule.panel_list)
        self.terminal_id = view.terminal_id
        self.capsule = capsule
        self.board = capsule.board
        self._running = bool(view.running)
        self._title_raw = ""
        self._status_raw = ""
        self.setObjectName("backgroundTaskRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"后台任务：{short_title(view)}")
        set_ui_height(self, ROW_HEIGHT)
        theme.style_widget(self,
            "QWidget#backgroundTaskRow { background:transparent; border-radius:8px; }"
            "QWidget#backgroundTaskRow:hover { background:@hover; }")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 8, 0)
        layout.setSpacing(8)
        self.status_dot = _TaskStatusDot(self)
        layout.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.name = centered_label(short_title(view), "backgroundTaskName")
        self.name.setFont(control_font(13))
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(self.name, "color:@ink; font-size:13px; background:transparent;")
        layout.addWidget(self.name, 1)
        self.status = centered_label("", "backgroundTaskStatus")
        self.status.setFont(control_font(12))
        theme.style_widget(self.status, "color:@muted; font-size:12px; background:transparent;")
        layout.addWidget(self.status, 0)
        self.cancel_button = flat_button("", self._confirm_cancel, "backgroundTaskCancel", size=24, radius=12)
        self.cancel_button.setToolTip("取消任务")
        self.cancel_button.setAccessibleName("取消后台任务")
        cancel_policy = self.cancel_button.sizePolicy()
        cancel_policy.setRetainSizeWhenHidden(True)
        self.cancel_button.setSizePolicy(cancel_policy)
        self.cancel_button.hide()
        layout.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignVCenter)
        from codepulse.desktop.theme.desktop_ui import mark_hover_passthrough
        mark_hover_passthrough(self.status_dot, self.name, self.status)
        self.update_view(view)

    def _refresh_icon(self) -> None:
        from codepulse.desktop.workspace.desktop_workspace import icon
        self.cancel_button.setIcon(icon("close", theme.token("muted"), self.devicePixelRatioF(), 13))
        self.cancel_button.setIconSize(QSize(13, 13))

    def sync_theme(self) -> None:
        self._refresh_icon()
        self.status_dot.update()

    def _sync_elided_title(self) -> None:
        width = self.width() or max(ui_px(320), self.capsule.popup.width() - POPUP_MARGIN * 2 - 24)
        cancel_w = max(self.cancel_button.width(), self.cancel_button.sizeHint().width(), ui_px(24))
        elide_key = (self._title_raw, self._status_raw, width, cancel_w)
        if getattr(self, "_elide_key", None) != elide_key:
            self._elide_key = elide_key
            layout = self.layout()
            margins = layout.contentsMargins() if layout is not None else None
            spacing = layout.spacing() if layout is not None else ui_px(8)
            pad_w = (margins.left() + margins.right()) if margins is not None else ui_px(18)
            dot_w = max(self.status_dot.width(), self.status_dot.sizeHint().width(), ui_px(8))
            chrome_w = pad_w + dot_w + cancel_w + spacing * 3
            available = max(48, width - self.status.sizeHint().width() - chrome_w)
            metrics = QFontMetrics(self.name.font())
            self.name.setText(metrics.elidedText(self._title_raw, Qt.TextElideMode.ElideRight, available))
            self.setAccessibleName(f"后台任务：{self._title_raw}，{self._status_raw}")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._title_raw:
            self._sync_elided_title()

    def update_view(self, view) -> None:
        icon_key = (theme.is_dark(), self.devicePixelRatioF())
        if getattr(self, "_icon_key", None) != icon_key:
            self._icon_key = icon_key
            self._refresh_icon()
        self._running = bool(view.running)
        self.status_dot.set_status(view.status)
        status = status_text(view)
        if self.status.text() != status:
            self.status.setText(status)
        self._title_raw = short_title(view)
        self._status_raw = status
        self._sync_elided_title()
        self.cancel_button.setVisible(self._running and self.board.cancel_supported and self.underMouse())

    def enterEvent(self, event):
        super().enterEvent(event)
        self.set_hover(True)

    def mouseMoveEvent(self, event):
        if self.rect().contains(event.position().toPoint()):
            self.set_hover(True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.set_hover(False)

    def hideEvent(self, event):
        self.set_hover(False)
        super().hideEvent(event)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            self.set_hover(True)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            self.set_hover(False)
        return super().event(event)

    def set_hover(self, hovered: bool) -> None:
        """悬停才露出取消按钮；单独成方法，测试不必伪造 QEnterEvent。"""
        self.cancel_button.setVisible(bool(hovered) and self.board.cancel_supported and self._running)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.board.open_detail(self.terminal_id)
            event.accept()
            return
        super().mousePressEvent(event)

    def _confirm_cancel(self) -> None:
        view = self.board.view_of(self.terminal_id)
        if view is None or not view.running:
            return
        owner = self.board.window
        dialog = CancelTaskDialog(owner, short_title(view))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.board.cancel(self.terminal_id)


class _TaskPopup(WhitePopup):
    corner_radius = 12

    def __init__(self, capsule):
        super().__init__(capsule)
        self.capsule = capsule
        self.trigger = capsule.pill
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)

    def refresh_typography(self) -> bool:
        changed = super().refresh_typography()
        if changed:
            self.capsule._sync_scroll_height()
            if self.isVisible():
                self.capsule._place_popup()
        return changed

    def hideEvent(self, event):
        super().hideEvent(event)
        self.capsule.expanded = False
        self.capsule.panel.hide()


class BackgroundTaskCapsule(QWidget):
    """聊天面板右上角的胶囊；点开下方浮层，不挤占输入区。"""

    def __init__(self, board, parent=None):
        super().__init__(parent)
        self.board = board
        self.expanded = False
        self._rows = {}
        self.compact = False
        self._full_text = ''
        self.setObjectName("backgroundTaskCapsule")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(0)
        self.pill = QPushButton("")
        self.pill.setObjectName("backgroundTaskPill")
        self.pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pill.setAccessibleName("后台任务")
        set_ui_height(self.pill, 36)
        self.pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.pill.setFont(control_font(14))
        theme.style_widget(self.pill,
            "QPushButton#backgroundTaskPill { background:@sheet; border:1px solid @line; border-radius:18px;"
            " padding-left:13px; padding-right:16px; color:@muted; text-align:left; }"
            "QPushButton#backgroundTaskPill:hover { border-color:@line_strong; color:@ink_soft; }"
            "QPushButton#backgroundTaskPill:pressed { background:@hover; }"
            "QPushButton#backgroundTaskPill[compact=\"true\"] { padding-left:0px; padding-right:0px; border-radius:9px; text-align:center; }")
        self.pill.clicked.connect(self.toggle)
        top.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignLeft)
        outer.addLayout(top)
        self.popup = _TaskPopup(self)
        popup_layout = QVBoxLayout(self.popup)
        # WhitePopup 的卡面内缩 POPUP_MARGIN（外圈是透明阴影环）；内容必须完全落在卡面内。
        popup_layout.setContentsMargins(POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN, POPUP_MARGIN)
        popup_layout.setSpacing(0)
        self.panel = QFrame(self.popup)
        self.panel.setObjectName("backgroundTaskPanel")
        theme.style_widget(self.panel,
            "QFrame#backgroundTaskPanel { background:transparent; border:none; }")
        panel = QVBoxLayout(self.panel)
        panel.setContentsMargins(10, 8, 8, 8)
        panel.setSpacing(6)
        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 0, 0)
        header.setSpacing(6)
        self.header_icon = QLabel()
        header.addWidget(self.header_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.panel_title = centered_label("", "backgroundTaskPanelTitle")
        self.panel_title.setFont(control_font(13))
        theme.style_widget(self.panel_title, "color:@ink_soft; font-size:13px; font-weight:500; background:transparent;")
        header.addWidget(self.panel_title, 1)
        self.close_button = flat_button("", self.collapse, "backgroundTaskCollapse", size=24, radius=12)
        self.close_button.setToolTip("收起")
        self.close_button.setAccessibleName("收起后台任务")
        header.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignVCenter)
        panel.addLayout(header)
        self.divider = QFrame()
        self.divider.setObjectName("backgroundTaskDivider")
        self.divider.setFixedHeight(1)
        theme.style_widget(self.divider, "background:@divider; border:none;")
        panel.addWidget(self.divider)
        self.scroll = _TaskListScroll()
        self.scroll.setObjectName("backgroundTaskScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setMaximumHeight(ui_px(PANEL_MAX_HEIGHT))
        theme.style_widget(self.scroll, "QScrollArea#backgroundTaskScroll { background:transparent; border:none; }")
        self.panel_list = QWidget()
        self.panel_list.setObjectName("backgroundTaskList")
        theme.style_widget(self.panel_list, "QWidget#backgroundTaskList { background:transparent; }")
        self.list_layout = QVBoxLayout(self.panel_list)
        self.list_layout.setContentsMargins(0, LIST_PAD_Y, 0, LIST_PAD_Y)
        self.list_layout.setSpacing(ROW_SPACING)
        self.scroll.setWidget(self.panel_list)
        panel.addWidget(self.scroll)
        self.panel.hide()
        popup_layout.addWidget(self.panel)
        self._popup_toggle = PopupToggle(self.pill, lambda: self.popup.isVisible(), self.collapse)
        self.hide()
        self.board.add_listener(self.sync)
        self._sync_icons()

    # ── 渲染 ──────────────────────────────────────────────────────
    def refresh_theme(self) -> None:
        """换主题：图标是按旧档位的颜色栅格化的，必须整批重画。"""
        self._sync_icons()
        for row in self._rows.values():
            row.sync_theme()

    def _sync_icons(self) -> None:
        from codepulse.desktop.workspace.desktop_workspace import icon
        dpr = self.devicePixelRatioF()
        muted = theme.token("muted")
        self.pill.setIcon(QIcon() if self.compact else icon("history", muted, dpr, 16))
        self.pill.setIconSize(QSize(16, 16))
        self.header_icon.setPixmap(icon("history", muted, dpr, 16).pixmap(QSize(16, 16)))
        self.close_button.setIcon(icon("close", muted, dpr, 13))
        self.close_button.setIconSize(QSize(13, 13))

    def sync(self) -> None:
        tasks = self.board.tasks
        if not tasks:
            if self.expanded:
                self.expanded = False
                self.panel.hide()
                self.popup.hide()
            # 任务清空后再来新任务时，胶囊必须重新出现。
            self.pill.show()
            if self.isVisible():
                self.hide()
                self._relayout()
            self._clear_rows()
            return
        if not self.isVisible():
            self.show()
            self._relayout()
        active = self.board.active_count
        self._full_text = pill_text(active, len(tasks))
        self.pill.setText(self._full_text)
        self.pill.setToolTip(self._full_text)
        self.place()
        total = len(tasks)
        if active:
            self.panel_title.setText(f"{active} 个后台任务运行中")
        elif total == 1:
            self.panel_title.setText("1 个后台任务")
        else:
            self.panel_title.setText(f"{total} 个后台任务")
        self.pill.setAccessibleName(f"后台任务，{self._full_text}")
        self._sync_rows(tasks)

    def _sync_rows(self, tasks) -> None:
        before = len(self._rows)
        alive = {view.terminal_id for view in tasks}
        for terminal_id in list(self._rows):
            if terminal_id not in alive:
                row = self._rows.pop(terminal_id)
                self.list_layout.removeWidget(row)
                row.deleteLater()
        for index, view in enumerate(tasks):
            row = self._rows.get(view.terminal_id)
            if row is None:
                row = BackgroundTaskRow(view, self)
                self._rows[view.terminal_id] = row
                self.list_layout.insertWidget(index, row)
            else:
                row.update_view(view)
        self._sync_scroll_height()
        # 行数变化只调整浮层高度和锚点，不改变输入区几何。
        if self.expanded and len(self._rows) != before:
            self._relayout()

    def _sync_scroll_height(self) -> None:
        """把滚动区高度精确落到当前任务行的自然高度（封顶 PANEL_MAX_HEIGHT）。"""
        max_h = ui_px(PANEL_MAX_HEIGHT)
        if self.scroll.maximumHeight() != max_h:
            self.scroll.setMaximumHeight(max_h)
        count = len(self._rows)
        if count <= 0:
            self.scroll.set_content_height(0)
            return
        row_h = max(
            (max(row.minimumHeight(), row.sizeHint().height()) for row in self._rows.values()),
            default=ui_px(ROW_HEIGHT),
        )
        margins = self.list_layout.contentsMargins()
        spacing = self.list_layout.spacing()
        natural = margins.top() + margins.bottom() + count * row_h + max(0, count - 1) * spacing
        self.scroll.set_content_height(min(natural, max_h))

    def _clear_rows(self) -> None:
        for row in self._rows.values():
            self.list_layout.removeWidget(row)
            row.deleteLater()
        self._rows.clear()

    def place(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        gap = ui_px(4)
        window = self.board.window
        transcript = getattr(window, 'transcript', None)
        # Use the final viewport, including frame and scrollbar geometry.
        # The requested reading inset can differ by a few pixels after layout.
        viewport = transcript.viewport() if transcript is not None else None
        viewport_right = viewport.mapTo(parent, QPoint(viewport.width(), 0)).x() if viewport is not None else 0
        gutter = max(0, parent.width() - viewport_right)
        workspace = getattr(window, 'file_workspace', None)
        # Measure the expanded label independently of the current compact state.
        expanded_width = self.pill.fontMetrics().horizontalAdvance(self._full_text) + ui_px(58)
        available = max(0, gutter - gap - ui_px(8))
        total = len(self.board.tasks)
        count = self.board.active_count or total
        short_text = f'后台任务 {count}'
        short_width = self.pill.fontMetrics().horizontalAdvance(short_text) + ui_px(58)
        compact = bool((workspace is not None and workspace.isVisible()) or short_width > available)
        if compact != self.compact:
            self.compact = compact
            self.pill.setProperty('compact', compact)
            self.pill.style().unpolish(self.pill)
            self.pill.style().polish(self.pill)
            set_ui_height(self.pill, 28 if compact else 36)
            self._sync_icons()
        text = str(count) if self.compact else (self._full_text if expanded_width <= available else short_text)
        self.pill.setText(text)
        self.pill.setToolTip(self._full_text)
        width = ui_px(max(28, 12 + 8 * len(text))) if self.compact else (expanded_width if text == self._full_text else short_width)
        gap = min(gap, max(0, gutter // 6))
        width = min(width, max(1, gutter - gap))
        # Maximum size policy otherwise lets the one-digit button shrink to its
        # text hint (19px), narrower than its rounded border and hit target.
        self.pill.setFixedWidth(width)
        self.setFixedSize(width, self.pill.height())
        self.layout().activate()
        self.move(max(0, self._right_edge(parent, transcript) - width), ui_px(6))
        self.raise_()
        if self.expanded:
            self._place_popup()

    @staticmethod
    def _right_edge(parent, transcript) -> int:
        """胶囊右缘允许到达的 x：滚动条左沿（再让 8px），没有滚动条就是窗宽。

        两者都在 y≈6 这一行，胶囊顶到窗口右缘就会压在滚动条上。别拿
        `gutter`（右侧 viewport 外边距）反推：宽窗口里那是一整列留白，几百
        像素，和滚动条的位置完全不是一回事；滚动条自己就在 scroll area 的
        右缘，读它的几何才准。
        """
        edge = parent.width() - ui_px(8)
        if transcript is not None and transcript.isVisible():
            bar_getter = getattr(transcript, "verticalScrollBar", None)
            bar = bar_getter() if callable(bar_getter) else None
            if bar is not None and bar.isVisible():
                edge = bar.mapTo(parent, QPoint(0, 0)).x() - ui_px(8)
        return min(edge, parent.width() - ui_px(8))

    def _relayout(self) -> None:
        self.place()
        relayout = getattr(self.board.window, '_schedule_compose_relayout', None)
        if callable(relayout):
            relayout()

    def _place_popup(self):
        self._sync_scroll_height()
        screen = self.screen()
        bounds = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 860)
        card_width = ui_px(380)
        self.popup.setFixedWidth(min(card_width + POPUP_MARGIN * 2, bounds.width() - 16))
        if self.popup.layout() is not None:
            self.popup.layout().invalidate()
            self.popup.layout().activate()
        self.popup.adjustSize()
        # 外围有 POPUP_MARGIN 透明阴影环：锚点横向外扩 POPUP_MARGIN 让可见卡面右缘
        # 与胶囊右缘对齐；纵向减掉 POPUP_MARGIN 让卡面上沿与胶囊底边保持 TIP_GAP。
        anchor = QRect(self.pill.mapToGlobal(QPoint(0, 0)), self.pill.size())
        aligned_anchor = anchor.adjusted(-POPUP_MARGIN, 0, POPUP_MARGIN, 0)
        self.popup.move(anchored_position(self.popup.size(), aligned_anchor, 'below',
                                          gap=TIP_GAP - POPUP_MARGIN,
                                          bounds=bounds, align='end'))

    def hideEvent(self, event):
        if hasattr(self, 'popup'):
            self.collapse()
        super().hideEvent(event)

    # ── 交互 ──────────────────────────────────────────────────────
    def toggle(self) -> None:
        # 先把数据刷新到位：只按下这一刻的旧快照判断，会出现"点了展开又立刻
        # 被 sync 当成空列表收起来"的抖动。
        self.board.refresh()
        if not self.board.tasks:
            return
        self.expanded = not self.expanded
        self.panel.setVisible(self.expanded)
        if self.expanded:
            self.sync()
            self._place_popup()
            self.popup.show()
        else:
            self.popup.hide()

    def collapse(self) -> None:
        self.expanded = False
        self.panel.hide()
        self.popup.hide()
        self.pill.show()


class BackgroundTaskDetail(QWidget):
    """右侧标签页里的任务详情：状态行 + 只读终端输出。"""

    def __init__(self, workspace, terminal_id: str):
        super().__init__(workspace)
        self.workspace = workspace
        self.terminal_id = terminal_id
        self.board = workspace.host.background_board
        self.offset = 0
        self._header_written = False
        self.setObjectName("backgroundTaskDetail")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.title = centered_label("", "backgroundTaskDetailTitle")
        self.title.setFont(control_font(14))
        theme.style_widget(self.title, "color:@ink; font-size:14px; font-weight:700; background:transparent;")
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.title, 1)
        self.status = centered_label("", "backgroundTaskDetailStatus")
        self.status.setFont(control_font(12))
        theme.style_widget(self.status, "color:@muted; font-size:12px; background:transparent;")
        header.addWidget(self.status, 0)
        self.copy_button = flat_button("", self.copy_output, "backgroundTaskCopy", size=24, radius=12)
        self.copy_button.setToolTip("复制输出")
        self.copy_button.setAccessibleName("复制后台任务输出")
        header.addWidget(self.copy_button, 0)
        # 这里不用叉号：标签页右上角已经有一个"关标签页"的叉，两个叉挨在一起
        # 会让人以为点哪个都是关窗口。取消是**终止进程**，写清楚更好。
        self.cancel_button = QPushButton("取消任务")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setFont(control_font(12))
        self.cancel_button.setAccessibleName("取消后台任务")
        self.cancel_button.setToolTip("终止进程")
        theme.style_widget(self.cancel_button,
            "QPushButton { background:transparent; border:1px solid @border; border-radius:7px;"
            " padding:2px 9px 4px 9px; color:@danger_ink; font-size:12px; }"
            "QPushButton:hover { background:@danger_soft; border-color:@danger; }"
            "QPushButton:disabled { color:@faint; border-color:@line; }")
        self.cancel_button.clicked.connect(self._confirm_cancel)
        header.addWidget(self.cancel_button, 0)
        layout.addLayout(header)
        self.output = RevealPlainTextEdit()
        self.output.setObjectName("backgroundTaskOutput")
        self.output.setReadOnly(True)
        from codepulse.desktop.workspace.desktop_workspace import _make_viewport_transparent
        _make_viewport_transparent(self.output)
        self.output.setFont(workspace_mono_font(13))
        self.output.setLineWrapMode(RevealPlainTextEdit.LineWrapMode.NoWrap)
        self.output.setPlaceholderText("命令还没有产生输出…")
        theme.style_widget(self.output,
            "QPlainTextEdit#backgroundTaskOutput { background:@code_bg; color:@code_ink;"
            f" border:1px solid @code_border; border-radius:10px; padding:10px 12px;"
            f" font-family:{WORKSPACE_MONO_FONT_STACK_CSS}; font-size:13px; font-weight:400; }}")
        layout.addWidget(self.output, 1)
        if hasattr(workspace, "sync_scrollbars"):
            workspace.sync_scrollbars()
        self._sync_icons()
        self.board.add_listener(self.refresh)
        self.destroyed.connect(self._detach)
        self.refresh()

    def sync_theme(self) -> None:
        theme.refresh_widgets(self)
        self._sync_icons()

    def _detach(self, *_):
        board = getattr(self, "board", None)
        if board is not None:
            board.remove_listener(self.refresh)

    def _sync_icons(self) -> None:
        from codepulse.desktop.workspace.desktop_workspace import icon
        dpr = self.devicePixelRatioF()
        muted = theme.token("muted")
        self.copy_button.setIcon(icon("copy", muted, dpr, 14))
        self.copy_button.setIconSize(QSize(14, 14))

    def refresh(self) -> None:
        # 面板的 700ms 轮询可能还没跑到这条任务上，直接问注册表兜底。
        view = self.board.view_of(self.terminal_id) or self.board.hub().get(self.terminal_id)
        if view is None:
            self.status.setText("已移除")
            self.cancel_button.setVisible(False)
            return
        self.title.setText(short_title(view, 80))
        self.status.setText(status_text(view))
        self.cancel_button.setVisible(view.running)
        self.cancel_button.setEnabled(view.running and self.board.cancel_supported)
        if not self._header_written:
            self._write_header(view)
        if self.board.hub().get(self.terminal_id) is None:
            if not getattr(self, "_hist_notice_written", False):
                self._hist_notice_written = True
                self._append("（历史会话或已结束的服务记录，当前进程未持有实时输出流）\n")
            return
        text, offset = self.board.hub().output_text(self.terminal_id, self.offset)
        self.offset = offset
        if text:
            self._append(text)

    def _write_header(self, view) -> None:
        self._header_written = True
        vbar = self.output.verticalScrollBar()
        hbar = self.output.horizontalScrollBar()
        self.output.setPlainText(f"$ {view.command}\n\n")
        vbar.setValue(vbar.maximum())
        hbar.setValue(0)

    def _append(self, text: str) -> None:
        vbar = self.output.verticalScrollBar()
        hbar = self.output.horizontalScrollBar()
        follow = vbar.value() >= vbar.maximum() - 4
        hpos = hbar.value()
        # Write via a detached document cursor so appending long lines never
        # triggers ensureCursorVisible() and yanks the horizontal scroll right.
        cursor = QTextCursor(self.output.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        if self.output.document().characterCount() > DISPLAY_LIMIT:
            self._trim()
        if follow:
            vbar.setValue(vbar.maximum())
        hbar.setValue(hpos)

    def _trim(self) -> None:
        """只保留尾部：注册表本身有 2MB 上限，展示层再收一道免得滚动卡顿。"""
        text = self.output.toPlainText()
        keep = text[-DISPLAY_LIMIT // 2:]
        vbar = self.output.verticalScrollBar()
        hbar = self.output.horizontalScrollBar()
        self.output.setPlainText("…（更早的输出已省略）\n" + keep)
        vbar.setValue(vbar.maximum())
        hbar.setValue(0)

    def copy_output(self) -> None:
        from codepulse.glass.editors import set_clipboard_text
        content = self.output.toPlainText()
        if not content:
            self.workspace.host._set_status("这个后台任务还没有输出", timeout_ms=2600)
            return
        set_clipboard_text(content)
        self.workspace.host._set_status("已复制后台任务输出", timeout_ms=2200)

    def _confirm_cancel(self) -> None:
        view = self.board.view_of(self.terminal_id)
        if view is None or not view.running:
            return
        dialog = CancelTaskDialog(self.workspace.host, short_title(view))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.board.cancel(self.terminal_id)


__all__ = [
    "BackgroundTaskBoard", "BackgroundTaskCapsule", "BackgroundTaskDetail",
    "CancelTaskDialog", "pill_text", "short_title", "status_text",
]
