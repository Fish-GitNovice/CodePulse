"""Live desktop task list, shared by the activity rail and task center."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time

from PySide6.QtCore import Qt, QUrl, QRectF
from PySide6.QtGui import QDesktopServices, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.chat.desktop_session_cache import session_key
from codepulse.desktop.shell.desktop_activity_list import ActivityArtwork, ActivityRow, SectionLabel
from codepulse.desktop.shell.desktop_inbox import awaiting_approval
from codepulse.desktop.shell.desktop_usage_kit import (
    UsageAccentBadge, UsageCard, UsagePillButton, UsageRowRule, style_usage_label, usage_tone_color,
    usage_ui_font,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_scrollbars import RevealPlainTextEdit
from codepulse.desktop.theme.desktop_typography import draw_text_centred, ui_px, workspace_mono_font
from codepulse.tool.static_preview import previews
from codepulse.tool_catalog import tool_activity_title


@dataclass(frozen=True)
class Task:
    kind: str
    title: str
    detail: str
    started: float | None
    waiting: bool = False
    project: Path | None = None
    session: str = ""
    terminal: str = ""
    run_id: int = 0
    finished: float | None = None
    context: str = ""


def active_tasks(window) -> list[Task]:
    tasks = []
    manager = window.session_runs
    for run in manager.runs.values():
        running = getattr(run, "running", False)
        approval = awaiting_approval(window, run)
        question = not running and getattr(run, "needs_input", False)
        if not (running or approval or question):
            continue
        ctrl = run.controller
        if ctrl is None:
            continue
        current = ctrl is window.session_controller
        fields = getattr(run, "fields", {})
        started = window._turn_started if current else fields.get("_turn_started")
        stage = window._turn_stage if current else getattr(run, "background_stage", "")
        if current and stage in {"正在执行工具", "正在准备工具调用"}:
            calls = getattr(window, "_overview_tool_calls", ())
            tool = next((item for item in reversed(calls) if item.status == "running"), None)
            if tool:
                verb = tool_activity_title(tool.name, "start" if stage == "正在执行工具" else "requested")
                stage = f"{verb} {tool.summary}".strip()
        if approval:
            stage = "等待授权"
        elif question:
            stage = "等待补充信息"
        elif getattr(run, "gate", None):
            stage = "正在检查提示词"
        model = getattr(run, "model_selection", ("", ""))[0]
        detail = stage or "正在执行"
        project_name = Path(ctrl.project).name if ctrl.project else ""
        context = " · ".join(filter(None, (project_name, model)))
        tasks.append(Task("sessions", run.title or "未命名会话", detail, started if running else None,
                          approval or question, ctrl.project, ctrl.session_id, run_id=id(run) if running else 0,
                          context=context))
    tasks.sort(key=lambda t: not t.waiting)
    for view in window.background_board.hub().running_snapshot():
        tasks.append(Task("commands", view.title, "后台进程 · " + view.cwd, view.started_at,
                          terminal=view.terminal_id))
    for view in previews.snapshots():
        if view.running:
            tasks.append(Task("previews", view.title, view.command, view.started_at, terminal=view.terminal_id))
    return tasks


def _open(window, task):
    if task.kind == "previews":
        url = previews.url_of(task.terminal)
        if not url or not QDesktopServices.openUrl(QUrl(url)):
            window._set_status("预览服务已停止或无法打开", timeout_ms=3200)
        return
    window._show_chat()
    if task.session:
        window.conversation_view._request_session_open(
            task.project, task.session, title=task.title, from_sidebar=True, interactive=True)


def _stop(page, task):
    window = page.w
    runs = window.session_runs
    run = runs.find(task.project, task.session) if task.run_id else None
    timer = getattr(page, "_timer", None)
    was_active = bool(timer is not None and timer.isActive())
    if was_active:
        timer.stop()
    try:
        if not window._confirm("停止任务？", f"确定停止「{task.title}」吗？已产生的更改会保留。", "停止"):
            return
    finally:
        if was_active and page.isVisible():
            timer.start()
    if task.terminal:
        outcome = window.background_board.cancel(task.terminal)
        if outcome in {"not_found", "already_exited", "already_finished"}:
            window._set_status("该任务已结束", timeout_ms=3000)
    else:
        if run is None or id(run) != task.run_id or not runs.stop_run(run):
            window._set_status("该任务已结束", timeout_ms=3000)
    page.refresh()


class TaskFilter(QPushButton):
    """Flat category tabs for the task view. Keep empty counts out of the toolbar."""

    def __init__(self, label, parent):
        super().__init__(label, parent)
        self.label = label
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.set_count(0)

    def set_count(self, count):
        self.count = count
        self.setText(f"{self.label}  {count}")
        self.refresh_typography()

    def refresh_typography(self):
        self.setFont(usage_ui_font(13, 500))
        width = self.fontMetrics().horizontalAdvance(self.label)
        if self.count:
            width += ui_px(25) + ui_px(7) * (len(str(self.count)) - 1)
        self.setFixedSize(width + ui_px(9), ui_px(42))

    def paintEvent(self, event):
        active = self.isChecked()
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(theme.token_color("ink" if active or self.underMouse() or self.hasFocus() else "muted"))
            bounds = QRectF(self.rect()).adjusted(1, -2, 0, -2)
            draw_text_centred(p, bounds, self.label, font=self.font())
            right = self.fontMetrics().horizontalAdvance(self.label) + 1
            if self.count:
                p.setFont(usage_ui_font(11, 500, tnum=True))
                width = max(ui_px(18), p.fontMetrics().horizontalAdvance(str(self.count)) + ui_px(8))
                rect = QRectF(right + ui_px(5), bounds.center().y() - ui_px(9), width, ui_px(18))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(theme.token_color("accent_soft" if active else "hover"))
                p.drawRoundedRect(rect, ui_px(6), ui_px(6))
                p.setPen(theme.token_color("link" if active else "ink_soft"))
                draw_text_centred(p, rect, str(self.count), Qt.AlignmentFlag.AlignCenter)
                right = rect.right()
            if active or self.hasFocus():
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(theme.token_color("ink" if active else "line_strong"))
                p.drawRoundedRect(QRectF(0, self.height() - ui_px(2), right, ui_px(2)), 1, 1)


class _RunningRing(QWidget):
    """A small progress arc, driven by one timer for the visible task list."""

    def __init__(self, parent, timer):
        super().__init__(parent)
        self.setFixedSize(ui_px(34), ui_px(34))
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        timer.timeout.connect(self.update)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            color = usage_tone_color("blue")
            color.setAlpha(32 if theme.is_dark() else 23)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(self.rect()), ui_px(10), ui_px(10))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            inset = ui_px(9)
            rect = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
            color = usage_tone_color("blue")
            color.setAlpha(48)
            pen = QPen(color, ui_px(2))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawEllipse(rect)
            pen.setColor(usage_tone_color("blue"))
            painter.setPen(pen)
            angle = int(time.monotonic() * -180) % 360 if theme.animation_enabled() else 45
            painter.drawArc(rect, angle * 16, 105 * 16)


class TaskRow(ActivityRow):
    def __init__(self, page, task, parent):
        super().__init__(parent, task.title, self._activate)
        self.task = task
        self.page = page
        self.output = None
        if task.waiting or task.finished:
            symbol, tone = ("kit_bell", "amber") if task.waiting else ("compact_check", "green")
            icon = UsageAccentBadge(symbol, tone=tone, size=34, icon_size=19, radius=ui_px(10), parent=self)
        elif task.kind in {"commands", "previews"}:
            symbol = "terminal" if task.kind == "commands" else "browser"
            icon = UsageAccentBadge(symbol, tone="blue", size=34, icon_size=19, radius=ui_px(10), parent=self)
        else:
            icon = _RunningRing(self, page.ring_timer)
        self.line.insertWidget(0, icon)
        self.add_text("   ·   ".join(filter(None, (task.detail, task.context))), size=12.5)
        self.setAccessibleDescription(" · ".join(filter(None, (task.detail, task.context))))
        if task.waiting:
            self.add_meta("去处理 →", accent=True)
        elif task.finished:
            self.add_meta(time.strftime("%m-%d %H:%M", time.localtime(task.finished)))
        else:
            if task.kind in {"commands", "previews"}:
                self.hint = self.add_meta("查看输出" if task.kind == "commands" else "打开预览 ↗")
            if task.started:
                clock = self.add_meta("")
                clock.setToolTip("已运行时长")
                page.task_clocks.append((clock, task))
        if task.run_id or (task.terminal and page.w.background_board.cancel_supported):
            stop = UsagePillButton("停止", height=26, parent=self)
            stop.setAccessibleName("停止 " + task.title)
            stop.clicked.connect(lambda: _stop(page, task))
            self.add_action(stop)

    def _activate(self):
        if self.task.kind != "commands":
            _open(self.page.w, self.task)
            return
        if self.output.isHidden():
            self.page.expanded_commands.add(self.task.terminal)
        else:
            self.page.expanded_commands.discard(self.task.terminal)
        self.output.setVisible(self.output.isHidden())
        self.hint.setText("收起输出" if not self.output.isHidden() else "查看输出")
        self.refresh_output()

    def refresh_output(self):
        if self.output is None or self.output.isHidden():
            return
        hub = self.page.w.background_board.hub()
        view = hub.get(self.task.terminal)
        if view is None:
            return
        result = hub.read_window(self.task.terminal, offset=max(0, view.output_bytes - 8192), max_bytes=8192)
        text = (result or {}).get("output") or "暂无输出"
        if self.output.toPlainText() != text:
            self.output.setPlainText(text)
            bar = self.output.verticalScrollBar()
            bar.setValue(bar.maximum())


def update_clocks(page):
    for label, task in page.task_clocks:
        end = time.monotonic() if task.kind == "sessions" else time.time()
        minutes, seconds = divmod(max(0, int(end - task.started)), 60)
        hours, minutes = divmod(minutes, 60)
        prefix = f"{hours:02d}:" if hours else ""
        label.setText(f"{prefix}{minutes:02d}:{seconds:02d}")
    for row in page.command_rows:
        row.refresh_output()


def task_snapshot(page):
    return page._tab, active_tasks(page.w), tuple(page.w.session_runs.recent_completed)


def _group(page, name, entries, *, collapsible=False):
    group = QWidget(page._host)
    body = QVBoxLayout(group)
    body.setContentsMargins(0, 0, 0, 0)
    body.setSpacing(ui_px(5))
    header = QHBoxLayout()
    header.addWidget(SectionLabel(group, name, len(entries)))
    header.addStretch()
    body.addLayout(header)
    rows = UsageCard(group, radius=13)
    column = QVBoxLayout(rows)
    pad = ui_px(4)
    column.setContentsMargins(pad, pad, pad, pad)
    column.setSpacing(0)
    body.addWidget(rows)
    if collapsible:
        toggle = UsagePillButton("", height=24, parent=group)
        toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        header.addWidget(toggle)

        def expand(show):
            rows.setVisible(show)
            toggle.setText("收起" if show else "展开")

        def switch():
            page.history_expanded = rows.isHidden()
            expand(len(entries) <= 2 if page.history_expanded is None else page.history_expanded)

        toggle.clicked.connect(switch)
        expand(len(entries) <= 2 if page.history_expanded is None else page.history_expanded)
    for i, task in enumerate(entries):
        if i:
            line = QHBoxLayout()
            line.setContentsMargins(ui_px(58), 0, ui_px(12), 0)
            line.addWidget(UsageRowRule(rows))
            column.addLayout(line)
        row = TaskRow(page, task, rows)
        column.addWidget(row)
        if task.kind == "commands":
            row.output = RevealPlainTextEdit(rows)
            row.output.setReadOnly(True)
            row.output.setFont(workspace_mono_font(12))
            row.output.setFixedHeight(ui_px(132))
            theme.style_widget(row.output, "background:@hover; color:@ink; border:0; border-radius:8px; padding:8px;")
            row.output.setVisible(task.terminal in page.expanded_commands)
            if not row.output.isHidden():
                row.hint.setText("收起输出")
            column.addWidget(row.output)
            page.command_rows.append(row)
    page._layout.addWidget(group)


def render_tasks(page, snapshot):
    tab, tasks, history = snapshot
    page.expanded_commands.intersection_update(t.terminal for t in tasks if t.kind == "commands")
    for key, _ in page.TASK_TABS:
        count = sum(key == "tasks" or t.kind == key for t in tasks)
        page._tab_buttons[key].set_count(count)
    selected = [t for t in tasks if tab == "tasks" or t.kind == tab]
    waiting = [t for t in selected if t.waiting]
    live = [t for t in selected if not t.waiting]
    if waiting:
        _group(page, "需要处理", waiting)
    if live:
        _group(page, "正在运行", live)
        if theme.animation_enabled() and any(t.kind == "sessions" for t in live):
            page.ring_timer.start()
    def _session_ref(project, sid):
        return session_key(project, sid) if project is not None else (None, sid)

    active_sessions = {
        _session_ref(t.project, t.session)
        for t in tasks
        if t.kind == "sessions" and t.session
    }
    recent_entries = [
        (project, sid, title, ts)
        for project, sid, title, ts in history
        if not sid or _session_ref(project, sid) not in active_sessions
    ]
    if recent_entries and tab in {"tasks", "sessions"}:
        recent = [Task("sessions", title, Path(project).name if project else "", None,
                       project=project, session=sid, finished=ts)
                  for project, sid, title, ts in recent_entries]
        _group(page, "最近完成", recent, collapsible=bool(selected))
    elif not selected:
        _empty_tasks(page, tab)
    update_clocks(page)


def _empty_tasks(page, tab):
    title, hint = {
        "tasks": ("暂无进行中的任务", "在对话中发起任务后，可以在这里查看进度和结果。"),
        "sessions": ("暂无活跃的 AI 会话", "正在执行和等待你回复的会话会显示在这里。"),
        "commands": ("没有正在运行的后台进程", "后台命令启动后，可以在这里查看实时输出。"),
        "previews": ("没有正在运行的预览服务", "启动本地预览后，可以在这里打开或停止服务。"),
    }[tab]
    empty = QWidget(page._host)
    col = QVBoxLayout(empty)
    col.setContentsMargins(0, ui_px(72), 0, ui_px(32))
    col.setSpacing(ui_px(7))
    center = Qt.AlignmentFlag.AlignHCenter
    col.addWidget(ActivityArtwork(empty), 0, center)
    heading = QLabel(title, empty)
    style_usage_label(heading, 16, 700, color="@ink")
    col.addWidget(heading, 0, center)
    caption = QLabel(hint, empty)
    style_usage_label(caption, 13, color="@muted")
    col.addWidget(caption, 0, center)
    if tab in {"tasks", "sessions"}:
        col.addSpacing(ui_px(10))
        create = UsagePillButton("＋ 新建任务", height=34, primary=True, parent=empty)
        create.setAccessibleName("新建任务")
        create.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        create.clicked.connect(page.w.sidebar_navigation.new_chat)
        col.addWidget(create, 0, center)
    page._layout.addWidget(empty)
