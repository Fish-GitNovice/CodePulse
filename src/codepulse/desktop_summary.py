"""Pinned, session-scoped summary beside the desktop conversation."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import threading

from PySide6.QtCore import QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from . import desktop_theme as theme
from .desktop_attachments import image_pixmap, preview_image
from .desktop_typography import text_font
from .filehistory import FileHistory
from .sessions import get_session_file_path


STATUS_TEXT = {
    "running": "进行中", "completed": "完成", "failed": "失败",
    "cancelled": "已停止", "unknown": "已结束",
}


@dataclass(frozen=True)
class Source:
    key: str
    name: str
    text: str = ""
    image: object = None
    draft: bool = False


@dataclass(frozen=True)
class ChildAgent:
    key: str
    name: str
    status: str
    prompt: str = ""
    result: str = ""


def _json_object(text):
    try:
        result = json.loads(text)
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def _file_sources(context):
    """Read only the attachment envelope written by _begin_turn."""
    if "用户添加的文件：\n" in context:
        context = context.partition("用户添加的文件：\n")[2]
    if not context.lstrip().startswith("["):
        return []
    try:
        records, _ = json.JSONDecoder().raw_decode(context.lstrip())
    except ValueError:
        return []
    if not isinstance(records, list):
        return []
    return [row for row in records if isinstance(row, dict)
            and isinstance(row.get("path"), str) and isinstance(row.get("content"), str)]


class SummaryData(QObject):
    """Cache archived metadata and diffs; never enumerate another session's tasks."""

    changed = Signal()
    checkpoint_loaded = Signal(object)

    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self._history_key = None
        self._sources = ()
        self._calls = {}
        self._results = {}
        self._changes_key = None
        self.rows = []
        self.backups = {}
        self.omitted = 0
        self.loading = False
        self._loading_key = None
        self._loaded_key = None
        self._loaded_history = None
        self.checkpoint_loaded.connect(self._accept_checkpoint, Qt.ConnectionType.QueuedConnection)

    def _session_key(self):
        controller = self.host.session_controller
        return (controller.project, controller.runtime.session_id, controller.generation)

    @Slot(object)
    def _accept_checkpoint(self, payload):
        key, history = payload
        if key != self._session_key():
            return
        self._loaded_key, self._loaded_history = key, history
        self._loading_key = None
        self.changed.emit()

    def _history(self):
        controller = self.host.session_controller
        if controller._file_history is not None:
            return controller._file_history
        key = self._session_key()
        if self._loaded_key == key:
            return self._loaded_history
        project, session_id, _generation = key
        checkpoint = get_session_file_path(project, session_id).parent / "file-history" / "checkpoints.json"
        try:
            large = checkpoint.stat().st_size > 2_000_000
        except OSError:
            large = False
        if not large:
            return controller.file_history
        if self._loading_key != key:
            self._loading_key = key

            def load():
                history = FileHistory(project, session_id)
                try:
                    self.checkpoint_loaded.emit((key, history))
                except RuntimeError:
                    pass  # The window can close while the checkpoint is read.

            threading.Thread(target=load, name="codepulse-summary-load", daemon=True).start()
        return None

    def read(self):
        w = self.host
        history = w.conversation.history
        key = (w.project, w.session_id, id(history), len(history),
               id(history[-1]) if history else None)
        if key != self._history_key:
            self._history_key = key
            sources, calls, results = {}, {}, {}
            for message in history:
                if message.role == "user" and not message.tool_results:
                    for row in _file_sources(message.attachment_context):
                        source = Source("file:" + row["path"], Path(row["path"]).name, row["content"])
                        sources[source.key] = source
                    for picture in message.images:
                        source = Source(f"image:{picture.name}:{hash(picture.data)}", picture.name, image=picture)
                        sources[source.key] = source
                for call in message.tool_uses:
                    if call.name == "Agent":
                        calls[call.tool_use_id] = call.input
                for result in message.tool_results:
                    if result.tool_use_id in calls:
                        results[result.tool_use_id] = result
            self._sources, self._calls, self._results = tuple(sources.values()), calls, results
        sources = {source.key: source for source in self._sources}
        for path, content in w._attached_files.items():
            sources["file:" + path] = Source("file:" + path, Path(path).name, content, draft=True)
        for picture in w._attached_images.values():
            key = f"image:{picture.name}:{hash(picture.data)}"
            sources[key] = Source(key, picture.name, image=picture, draft=True)

        calls = dict(self._calls)
        live = {}
        activity = w.transcript.activity()
        if activity is not None:
            for record in tuple(activity.records.values()):
                if record.name == "Agent":
                    calls[record.tool_id] = record.arguments
                    live[record.tool_id] = record
        agents = []
        manager = getattr(w, "task_manager", None)
        for key, args in calls.items():
            result = self._results.get(key)
            record = live.get(key)
            output = result.content if result is not None else record.output if record else ""
            payload = _json_object(output) if output.startswith("{") else {}
            task = manager.get(payload.get("task_id")) if manager and payload.get("task_id") else None
            if task is not None:
                status, output = str(task.status), str(task.result or task.err or task.last_activity or "")
            elif payload.get("task_id"):
                status = "unknown"  # Historical background jobs do not survive a restart.
            elif result is not None:
                status = "failed" if result.is_error else "completed"
            elif record is not None and record.state in {"end", "failed", "stopped"}:
                status = {"end": "completed", "failed": "failed", "stopped": "cancelled"}[record.state]
            else:
                status = "running" if w.busy else "cancelled"
            agents.append(ChildAgent(key, str(args.get("name") or args.get("subagent_type") or "子智能体"),
                                     status, str(args.get("prompt") or ""), output))
        return tuple(sources.values()), tuple(agents)

    def changes(self):
        w = self.host
        history = self._history()
        self.loading = history is None
        if history is None:
            self.rows, self.backups, self.omitted = [], {}, 0
            return self.rows
        snapshots = history.snapshots
        backups = dict(snapshots[0].backups) if snapshots else dict(history.tracked)
        stamps = []
        for name, backup in sorted(backups.items()):
            try:
                target = history._path(name)
                stat = target.stat() if target.exists() else None
                stamps.append((name, backup, stat.st_mtime_ns if stat else None, stat.st_size if stat else 0))
            except (OSError, ValueError):
                stamps.append((name, backup, None, -1))
        signature = (w.project, w.session_id, id(history), tuple(stamps))
        if signature == self._changes_key:
            return self.rows
        from .desktop_glass import _diff_counts

        rows, omitted = [], 0
        for name, backup, _stamp, size in stamps:
            try:
                if size < 0 or size > 2_000_000:
                    raise ValueError("not a bounded text file")
                before = ""
                if backup:
                    if not re.fullmatch(r"[0-9a-f]{64}\.bak", backup):
                        raise ValueError("invalid backup")
                    baseline = history.directory / backup
                    if baseline.stat().st_size > 2_000_000:
                        raise ValueError("large backup")
                    before = baseline.read_text(encoding="utf-8")
                target = history._path(name)
                after = target.read_text(encoding="utf-8") if target.is_file() else ""
                if "\x00" in before or "\x00" in after:
                    raise ValueError("binary file")
                if before != after:
                    added, removed = _diff_counts(before, after)
                    rows.append((name, added, removed))
            except (OSError, UnicodeError, ValueError):
                omitted += 1
        self._changes_key, self.rows, self.backups, self.omitted = signature, rows, backups, omitted
        return rows


def _icon(kind, color="#73767b", size=22):
    """Small vector icons, independent of the installed font's symbol coverage."""
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(2)
    with QPainter(pixmap) as p:
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(size / 24, size / 24)
        p.setPen(QPen(QColor(color), 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        if kind == "summary":
            for y in (7, 17):
                p.drawEllipse(QPointF(5, y), 2.3, 2.3)
                p.drawLine(QPointF(12, y), QPointF(21, y))
        elif kind == "more":
            p.setBrush(QColor(color))
            p.setPen(Qt.PenStyle.NoPen)
            for x in (5, 12, 19):
                p.drawEllipse(QPointF(x, 12), 1.45, 1.45)
        elif kind == "plus":
            p.drawLine(12, 3, 12, 21)
            p.drawLine(3, 12, 21, 12)
        elif kind == "changes":
            p.drawRoundedRect(QRectF(4, 3, 16, 18), 3, 3)
            p.drawLine(9, 9, 15, 9)
            p.drawLine(12, 6, 12, 12)
            p.drawLine(9, 16, 15, 16)
        elif kind == "sources":
            p.drawLine(7, 17, 17, 7)
            p.setBrush(QColor("#ffffff"))
            for x, y in ((5, 19), (12, 12), (19, 5)):
                p.drawEllipse(QPointF(x, y), 3.2, 3.2)
        elif kind == "file":
            p.drawRoundedRect(QRectF(5, 2, 14, 20), 2, 2)
            p.drawLine(8, 9, 16, 9)
            p.drawLine(8, 13, 16, 13)
            p.drawLine(8, 17, 13, 17)
    return QIcon(pixmap)


class SummaryToggle(QPushButton):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("summaryToggle")
        self.setCheckable(True)
        self.setFixedSize(28, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("切换置顶摘要")
        self.setAccessibleName("切换置顶摘要")

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = QRectF(self.rect()).adjusted(2, 2, -2, -2)
            p.setBrush(QColor("#edf3ff") if self.isChecked() else
                       theme.color(236, 238, 241) if self.underMouse() else Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor("#4386ff"), 2) if self.isChecked() else Qt.PenStyle.NoPen)
            p.drawRoundedRect(area, 10, 10)
            ink = "#313740" if self.isChecked() else theme.color("#4c5560").name()
            _icon("summary", ink, 20).paint(p, (self.width()-20)//2, (self.height()-20)//2, 20, 20)


class AgentMarks(QWidget):
    def __init__(self):
        super().__init__()
        self.count = 0
        self.setFixedSize(0, 28)

    def set_count(self, count):
        self.count = min(count, 3)
        self.setFixedWidth(self.count * 25)
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            for index in range(self.count):
                p.save()
                p.translate(11 + index * 25, 14)
                colors = ("#66cdb0", "#f29ac5", "#eda4cc")
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(colors[index]))
                for petal in range(3 if index == 0 else 5):
                    p.save()
                    p.rotate(petal * (120 if index == 0 else 72))
                    p.drawEllipse(QRectF(-3, -10, 6, 9))
                    p.restore()
                p.setBrush(QColor("#ffffff"))
                p.drawEllipse(QPointF(), 2, 2)
                p.restore()


def _button(text, callback, *, icon=None):
    button = QPushButton(text)
    button.clicked.connect(callback)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setMinimumHeight(32)
    button.setFont(text_font(16))
    if icon:
        button.setIcon(_icon(icon))
        button.setIconSize(QSize(22, 22))
    return button


class SourceButton(QPushButton):
    def __init__(self, source, callback):
        super().__init__()
        self.source = source
        self.setObjectName("summarySource")
        self.setMinimumHeight(36)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(source.name + (" · 待发送" if source.draft else ""))
        self.setAccessibleName(self.toolTip())
        self.clicked.connect(lambda: callback(source))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 3, 0, 3)
        layout.setSpacing(13)
        thumbnail = QLabel()
        thumbnail.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        thumbnail.setFixedSize(24, 26)
        thumbnail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = image_pixmap(source.image) if source.image else _icon("file").pixmap(24, 24)
        if source.image and not pixmap.isNull():
            side = min(pixmap.width(), pixmap.height())
            pixmap = pixmap.copy((pixmap.width()-side)//2, (pixmap.height()-side)//2, side, side)
        thumbnail.setPixmap(pixmap.scaled(24, 24, Qt.AspectRatioMode.KeepAspectRatio,
                                          Qt.TransformationMode.SmoothTransformation))
        layout.addWidget(thumbnail)
        self.caption = QLabel()
        self.caption.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.caption.setTextFormat(Qt.TextFormat.PlainText)
        self.caption.setMinimumWidth(0)
        self.caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.caption, 1)
        self._elide()

    def _elide(self):
        text = self.source.name + (" · 待发送" if self.source.draft else "")
        self.caption.setText(self.caption.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, max(1, self.width() - 37)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()


class SummaryCard(QFrame):
    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(9, 7, -9, -11)
            p.setPen(Qt.PenStyle.NoPen)
            for spread in range(8, 0, -1):
                p.setBrush(QColor(32, 37, 44, 2))
                p.drawRoundedRect(surface.adjusted(-spread, -spread + 3, spread, spread + 3),
                                  22 + spread, 22 + spread)
            p.setPen(QPen(QColor("#e0e1e4"), .8))
            p.setBrush(QColor("#ffffff"))
            p.drawRoundedRect(surface, 22, 22)


CARD_STYLE = """
QWidget { color:#73767b; background:transparent; border:none; font-size:16px; }
QPushButton { text-align:left; border-radius:7px; padding:0; }
QPushButton:hover { background:#f5f6f8; }
QPushButton:focus { border:1px solid #94b7fb; }
QPushButton:disabled { color:#a5a7aa; }
QLabel { background:transparent; border:none; }
"""


class PinnedSummary:
    def __init__(self, window, content, columns):
        self.host, self.content, self.columns = window, content, columns
        self.data = SummaryData(window)
        self.data.changed.connect(self.refresh)
        self.sources, self.agents = (), ()
        self._source_key = None
        self._floating = None
        self._closed = False
        # ReferenceChrome attaches this to the execution row after _build().
        self.toggle = SummaryToggle(window.right_column)
        self.toggle.hide()
        self.toggle.toggled.connect(self.set_pinned)
        self.rail = QScrollArea(content)
        self.rail.setObjectName("pinnedSummaryRail")
        self.rail.setFrameShape(QFrame.Shape.NoFrame)
        self.rail.setWidgetResizable(True)
        self.rail.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rail.setStyleSheet("QScrollArea { background:transparent; border:none; }")
        self.rail.viewport().setAutoFillBackground(False)
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 12, 8, 0)
        layout.setSpacing(0)
        self.card = SummaryCard()
        self.card.setObjectName("pinnedSummaryCard")
        self.card.setFont(text_font(16))
        theme.style_widget(self.card, CARD_STYLE, light=True)
        inner = QVBoxLayout(self.card)
        inner.setContentsMargins(33, 26, 33, 29)
        inner.setSpacing(12)
        header = QHBoxLayout()
        title = QLabel("CodePulse")
        title.setStyleSheet("font-size:17px;")
        header.addWidget(title)
        header.addStretch()
        self.more = _button("", self.open_menu, icon="more")
        self.more.setFixedSize(26, 28)
        self.more.setToolTip("摘要选项")
        self.more.setAccessibleName("摘要选项")
        header.addWidget(self.more)
        inner.addLayout(header)
        changes = QHBoxLayout()
        self.change_button = _button("  变更", self.show_changes, icon="changes")
        self.change_button.setIcon(_icon("changes", "#202124"))
        self.change_button.setStyleSheet("QPushButton { color:#202124; } QPushButton:disabled {color:#91959a;}")
        self.change_button.setToolTip("查看本会话的文件变更")
        changes.addWidget(self.change_button)
        changes.addStretch()
        self.stats = _button("+0  -0", self.show_changes)
        self.stats.setAccessibleName("查看本会话的文件变更")
        # Rich-text totals use a label inside a real keyboard-accessible button.
        stats_layout = QHBoxLayout(self.stats)
        stats_layout.setContentsMargins(0, 0, 0, 0)
        self.totals = QLabel()
        self.totals.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        stats_layout.addWidget(self.totals)
        self.stats.setText("")
        changes.addWidget(self.stats)
        inner.addLayout(changes)
        self._divider(inner)
        inner.addWidget(QLabel("子智能体"))
        self.agent_button = _button("", self.show_agents)
        agents = QHBoxLayout(self.agent_button)
        agents.setContentsMargins(0, 0, 0, 0)
        agents.setSpacing(4)
        self.marks = AgentMarks()
        self.agent_text = QLabel()
        self.agent_text.setWordWrap(True)
        self.agent_text.setMinimumWidth(0)
        self.agent_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        for child in (self.marks, self.agent_text):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            agents.addWidget(child)
        agents.addStretch()
        inner.addWidget(self.agent_button)
        self._divider(inner)
        source_head = QHBoxLayout()
        source_head.addWidget(QLabel("来源"))
        source_head.addStretch()
        self.add_source = _button("", window._choose_files, icon="plus")
        self.add_source.setFixedSize(26, 28)
        self.add_source.setToolTip("添加来源")
        self.add_source.setAccessibleName("添加来源")
        source_head.addWidget(self.add_source)
        inner.addLayout(source_head)
        self.source_rows = QVBoxLayout()
        self.source_rows.setSpacing(3)
        inner.addLayout(self.source_rows)
        self.all_sources = _button("  查看全部", self.show_sources, icon="sources")
        inner.addWidget(self.all_sources)
        layout.addWidget(self.card)
        layout.addStretch()
        self.rail.setWidget(holder)
        self.rail.hide()
        self.timer = QTimer(window)
        self.timer.setInterval(600)
        self.timer.timeout.connect(self.refresh)
        window.main_stack.currentChanged.connect(self.reflow)
        self.toggle.setChecked(window._settings.value("summary/pinned", False, type=bool))

    @staticmethod
    def _divider(layout):
        line = QFrame()
        line.setFixedHeight(1)
        line.setStyleSheet("background:#ececee;")
        layout.addSpacing(2)
        layout.addWidget(line)
        layout.addSpacing(2)

    def set_pinned(self, checked):
        self.host._settings.setValue("summary/pinned", checked)
        self.host._settings.sync()
        self.reflow()
        QTimer.singleShot(0, self.host, self.host._layout_stage)

    def reflow(self, *_):
        visible = (not self._closed and self.toggle.isChecked()
                   and self.host.main_stack.currentWidget() is self.host.chat_panel)
        floating = self.content.width() < 980
        if floating != self._floating:
            self.columns.removeWidget(self.rail)
            self.rail.setMinimumWidth(0)
            self.rail.setMaximumWidth(16777215)
            if not floating:
                self.columns.addWidget(self.rail)
            self._floating = floating
        width = min(410, max(330, round(self.content.width() * .32)))
        width = min(width, max(1, self.content.width() - 16))
        if floating:
            height = min(self.content.height(), max(350, self.card.sizeHint().height() + 24))
            self.rail.setGeometry(max(0, self.content.width() - width - 8), 0, width, height)
        elif self.rail.width() != width:
            self.rail.setFixedWidth(width)
        changed = self.rail.isHidden() == visible
        self.rail.setVisible(visible)
        if visible:
            self.rail.raise_()
            if not self.timer.isActive() or self._source_key is None:
                self.refresh()
                self.timer.start()
        else:
            self.timer.stop()
        if changed:
            self.columns.activate()

    def refresh(self):
        if self._closed or not self.rail.isVisible():
            return
        self.sources, self.agents = self.data.read()
        rows = self.data.changes()
        added, removed = sum(row[1] for row in rows), sum(row[2] for row in rows)
        self.totals.setText(f'<span style="color:#00ae54">+{added:,}</span> '
                            f'<span style="color:#df2626">-{removed:,}</span>')
        if self.data.loading:
            self.totals.setText("正在读取…")
        hint = (f"本会话净变更：{len(rows)} 个文件，新增 {added:,} 行，删除 {removed:,} 行"
                "（相对最早保留的检查点）")
        if self.data.omitted:
            hint += f"；{self.data.omitted} 个大文件或非文本文件未计入"
        self.stats.setToolTip("正在读取会话变更…" if self.data.loading else hint)
        self.change_button.setToolTip(hint)
        self.stats.setEnabled(bool(rows))
        self.change_button.setEnabled(bool(rows))
        counts = {status: sum(agent.status == status for agent in self.agents) for status in STATUS_TEXT}
        text = " · ".join(f"{count} {STATUS_TEXT[status]}" for status, count in counts.items() if count)
        self.agent_text.setText(text or "暂无子智能体")
        self.marks.set_count(len(self.agents))
        self.agent_button.setEnabled(bool(self.agents))
        self.agent_button.setAccessibleName("子智能体：" + (text or "暂无子智能体"))
        self.add_source.setEnabled(not self.host.busy and not self.host._input_locked)
        key = tuple((source.key, source.draft, hash(source.text)) for source in self.sources)
        if key != self._source_key:
            self._source_key = key
            while self.source_rows.count():
                widget = self.source_rows.takeAt(0).widget()
                widget.hide()
                widget.deleteLater()
            if not self.sources:
                empty = QLabel("暂无来源")
                empty.setStyleSheet("color:#a5a7aa; font-size:15px; padding:4px 0;")
                self.source_rows.addWidget(empty)
            for source in self.sources[-2:]:
                self.source_rows.addWidget(SourceButton(source, self.preview_source))
        self.all_sources.setEnabled(bool(self.sources))
        self.all_sources.setText("  查看全部" + (f"（{len(self.sources)}）" if self.sources else ""))

    def close(self):
        self._closed = True
        self.timer.stop()
        self.rail.hide()

    def open_menu(self):
        self.host._topbar_menu(self.more, [
            ("刷新摘要", self.refresh),
            ("取消置顶摘要", lambda: self.toggle.setChecked(False)),
        ])

    def show_changes(self):
        self.refresh()
        if self.data.rows:
            self.host._show_turn_diff(self.data.rows, backups=self.data.backups, title="会话文件变更")

    def _dialog(self, title):
        from .desktop_glass import GlassDialog, button, label

        dialog = GlassDialog(self.host)
        dialog.setWindowTitle(title + " · CodePulse")
        dialog.resize(600, 460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 22)
        header = QHBoxLayout()
        header.addWidget(label(title))
        header.addStretch()
        header.addWidget(button("×", dialog.close, width=32))
        layout.addLayout(header)
        self.host._viewers.append(dialog)
        dialog.finished.connect(lambda _result: self.host._viewers.remove(dialog)
                                if dialog in self.host._viewers else None)
        return dialog, layout

    def preview_source(self, source):
        if source.image:
            preview_image(source.image, self.host)
            return
        from .desktop_chat import ChatPlainTextEdit

        dialog, layout = self._dialog(source.name)
        text = ChatPlainTextEdit(source.text)
        text.setReadOnly(True)
        text.setFont(text_font(14, mono=True))
        layout.addWidget(text, 1)
        dialog.show()

    def show_sources(self):
        self.refresh()
        dialog, layout = self._dialog(f"全部来源（{len(self.sources)}）")
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        rows = QVBoxLayout(holder)
        rows.setAlignment(Qt.AlignmentFlag.AlignTop)
        theme.style_widget(holder, CARD_STYLE, light=True)
        for source in self.sources:
            rows.addWidget(SourceButton(source, self.preview_source))
        area.setWidget(holder)
        layout.addWidget(area, 1)
        dialog.show()

    def show_agents(self):
        self.refresh()
        from .desktop_chat import ChatPlainTextEdit

        dialog, layout = self._dialog("子智能体")
        text = ChatPlainTextEdit()
        text.setReadOnly(True)
        text.setFont(text_font(14))
        text.setPlainText("\n\n".join(
            f"{agent.name} · {STATUS_TEXT[agent.status]}\n{agent.prompt}"
            + ("\n" + agent.result if agent.result else "") for agent in self.agents))
        layout.addWidget(text, 1)
        dialog.show()
