"""Extra desktop surfaces: the right-hand dock, the context meter, settings.

The glass widget kit lives in :mod:`codepulse.desktop_glass`, so this module
imports it lazily — desktop_glass builds these components, and a module-level
import would be circular.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRectF, QSignalBlocker, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .compact.const import AUTO_SAFETY_MARGIN, SUMMARY_OUTPUT_RESERVE
from .desktop_tools import BUILTIN_TOOLS, tool_label
from . import desktop_theme as theme
from . import desktop_typography as typography
from .desktop_typography import text_font
from .desktop_popup import style_combo_popup
from .desktop_wallpaper import WallpaperCanvas, compose_background
from .llm.validator import resolve_context_window
from .preferences import (
    APPEARANCE_FIELDS,
    CHAT_FONT_CHOICES,
    PREFERENCE_FIELDS,
    Preferences,
    load_preferences,
    preferences_from_mapping,
    save_preferences,
)

PERMISSION_TITLES = (
    ("default", "请求批准"),
    ("acceptEdits", "帮我批准"),
    ("bypassPermissions", "完全访问权限"),
)

DOCK_VIEWS = (
    ("files", "文件"),
    ("tasks", "任务"),
    ("skills", "技能"),
    ("agents", "角色"),
    ("mcp", "服务"),
    ("hooks", "钩子"),
    ("rewind", "回滚"),
)


def _ui():
    from . import desktop_glass

    return desktop_glass


def tokens_text(value: int) -> str:
    """Compact token counts: whole thousands lose the decimal, like 258k."""
    value = int(value)
    for unit, size in (("M", 1_000_000), ("k", 1_000)):
        if value >= size:
            scaled = value / size
            return f"{scaled:.1f}{unit}" if abs(scaled - round(scaled)) > 0.05 else f"{round(scaled)}{unit}"
    return str(value)


def card() -> QFrame:
    frame = QFrame()
    theme.style_widget(
        frame,
        "QFrame { background: rgba(255,255,255,60); border: 1px solid rgba(255,255,255,115); border-radius: 10px; }"
    )
    return frame


def row_label(text: str, *, muted: bool = False, wrap: bool = False, size: int = 13) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(wrap)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setStyleSheet(
        f"background: transparent; border: none; color: {typography.MUTED if muted else typography.INK}; font-size: {size}px;"
    )
    return label


def mini_button(text: str, callback, *, width: int | None = None):
    from PySide6.QtWidgets import QPushButton

    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(26)
    if width:
        button.setFixedWidth(width)
    theme.style_widget(
        button,
        "QPushButton { border: 1px solid rgba(152,184,217,180); border-radius: 8px; padding: 0 9px;"
        " font-size: 12px; color: #28425f; background: rgba(250,253,255,210); }"
        "QPushButton:hover { background: rgba(255,255,255,245); border-color: #8db7e1; }"
        "QPushButton:disabled { color: #9aa3ae; background: rgba(255,255,255,100); }"
    )
    button.clicked.connect(callback)
    return button


def tab_button(text: str, callback):
    from PySide6.QtWidgets import QPushButton

    button = QPushButton(text)
    button.setCheckable(True)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFixedHeight(26)
    theme.style_widget(
        button,
        "QPushButton { border: none; border-radius: 8px; padding: 0 6px; font-size: 12px; color: #55606e;"
        " background: transparent; }"
        "QPushButton:hover { background: rgba(255,255,255,70); }"
        "QPushButton:checked { background: rgba(255,255,255,165); color: #202124; font-weight: 600; }"
    )
    button.clicked.connect(callback)
    return button


def _clear(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()


# ── 右侧面板 ──────────────────────────────────────────────────

@dataclass(frozen=True)
class DockActions:
    """宿主窗口需要为 dock 提供的动作。

    面板只依赖这一小组回调，而不是 `window._xxx` 私有方法——窗口换皮肤、
    换实现时，只要把这里拼出来就行，面板本身不必知道宿主的内部结构。
    """

    toggle_files: Callable[[], None]
    open_file: Callable[[object], None]
    cancel_background_task: Callable[[str], None]
    show_task_detail: Callable[[str], None]
    clear_active_skills: Callable[[], None]
    insert_prompt: Callable[[str], None]
    rewind: Callable[[str], None]


class DockController:
    """Owns the dock's tab row, its pages, and their refresh."""

    def __init__(self, window, panel, actions: DockActions):
        ui = _ui()
        # 只读宿主状态（project / task_manager / ...）；写入与动作一律走 actions。
        self.app_window = window
        self.actions = actions
        self.panel = panel
        self.keys = [key for key, _ in DOCK_VIEWS]
        self.current = "files"
        self.tabs = {}
        self.layouts = {}
        self.builders = {
            "tasks": self._build_tasks,
            "skills": self._build_skills,
            "agents": self._build_agents,
            "mcp": self._build_mcp,
            "hooks": self._build_hooks,
            "rewind": self._build_rewind,
        }
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 46, 12, 14)
        layout.setSpacing(9)
        header = QHBoxLayout()
        header.setSpacing(6)
        self.title = row_label("项目文件", size=13)
        header.addWidget(self.title)
        header.addStretch()
        header.addWidget(mini_button("⟳", self.refresh, width=30))
        header.addWidget(ui.button("×", actions.toggle_files, width=30))
        layout.addLayout(header)
        tabs = QHBoxLayout()
        tabs.setSpacing(2)
        for key, name in DOCK_VIEWS:
            tab = tab_button(name, lambda _checked=False, view=key: self.show_view(view))
            tab.setToolTip(name)
            self.tabs[key] = tab
            tabs.addWidget(tab)
        layout.addLayout(tabs)
        self.stacked = QStackedWidget()
        layout.addWidget(self.stacked, 1)
        self._build_files_page()
        for key in self.keys[1:]:
            self._build_list_page(key)
        self.show_view("files")

    # ── 页面骨架 ──────────────────────────────────────────────
    def _build_files_page(self):
        """文件树三件套由 dock 自己持有，不再往宿主窗口上挂属性。"""
        ui = _ui()
        self.file_model = ui.QFileSystemModel(self.app_window)
        self.file_model.setFilter(ui.QDir.Filter.AllDirs | ui.QDir.Filter.Files | ui.QDir.Filter.NoDotAndDotDot)
        self.files_proxy = ui.ProjectFiles(self.app_window)
        self.files_proxy.setSourceModel(self.file_model)
        tree = ui.QTreeView()
        tree.setModel(self.files_proxy)
        tree.setHeaderHidden(True)
        for column in (1, 2, 3):
            tree.hideColumn(column)
        tree.setStyleSheet("QTreeView { background: transparent; border: none; }")
        tree.doubleClicked.connect(self.actions.open_file)
        self.files_tree = tree
        self.stacked.addWidget(tree)

    def _build_list_page(self, key):
        holder = QWidget()
        holder.setAutoFillBackground(False)
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        layout.addStretch()
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.viewport().setAutoFillBackground(False)
        area.setWidget(holder)
        self.layouts[key] = layout
        self.stacked.addWidget(area)

    def show_view(self, key):
        self.current = key
        for name, tab in self.tabs.items():
            tab.setChecked(name == key)
        self.title.setText(dict(DOCK_VIEWS)[key] if key != "files" else "项目文件")
        self.stacked.setCurrentIndex(self.keys.index(key))
        if key != "files":
            self.refresh()

    def refresh(self):
        if self.current == "files":
            # 文件树是 QFileSystemModel，自己盯着磁盘变化；⟳ 在这里的职责是把根重新
            # 定位到当前项目（切换工作区后 dock 不会自动重挂）。此前直接 return，
            # 于是停在「文件」标签时点 ⟳ 毫无反应。
            self.app_window._populate_files()
            return
        layout = self.layouts[self.current]
        _clear(layout)
        layout.addStretch()
        try:
            self.builders[self.current](layout)
        except Exception as exc:  # a broken view must not take the window down
            layout.insertWidget(0, row_label(f"面板加载失败：{exc}", muted=True, wrap=True, size=12))

    def insert(self, layout, widget):
        layout.insertWidget(max(0, layout.count() - 1), widget)

    # ── 各视图 ────────────────────────────────────────────────
    def _build_tasks(self, layout):
        manager = getattr(self.app_window, "task_manager", None)
        tasks = manager.list() if manager is not None else []
        if not tasks:
            self.insert(layout, row_label("暂无后台任务。", muted=True, wrap=True, size=12))
            self.insert(layout, row_label("让模型把子任务标记为 run_in_background，或角色定义里写 background: true。", muted=True, wrap=True, size=12))
            return
        from .task import task_detail

        for task in reversed(tasks):
            detail = task_detail(task)
            box = card()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(10, 8, 10, 8)
            inner.setSpacing(4)
            head = QHBoxLayout()
            head.setSpacing(6)
            head.addWidget(row_label(detail["name"] or detail["id"]))
            head.addStretch()
            head.addWidget(row_label(str(detail["status"]), muted=True, size=11))
            inner.addLayout(head)
            inner.addWidget(
                row_label(
                    f"{detail['tool_count']} 次工具 · {detail['duration']:.0f} 秒 · {detail['last_activity'] or '刚刚'}",
                    muted=True, wrap=True, size=11,
                )
            )
            actions = QHBoxLayout()
            actions.addStretch()
            if str(detail["status"]) == "running":
                actions.addWidget(mini_button("停止", lambda _=False, tid=detail["id"]: self.actions.cancel_background_task(tid)))
            actions.addWidget(mini_button("详情", lambda _=False, tid=detail["id"]: self.actions.show_task_detail(tid)))
            inner.addLayout(actions)
            self.insert(layout, box)

    def _build_skills(self, layout):
        catalog = getattr(self.app_window, "skills_catalog", None)
        active = getattr(self.app_window, "active_skills", None)
        names = active.names() if active is not None else []
        if names:
            box = card()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(10, 8, 10, 8)
            inner.setSpacing(4)
            inner.addWidget(row_label("已激活", muted=True, size=11))
            inner.addWidget(row_label("、".join(names), wrap=True, size=12))
            row = QHBoxLayout()
            row.addStretch()
            row.addWidget(mini_button("清除", lambda _=False: self.actions.clear_active_skills()))
            inner.addLayout(row)
            self.insert(layout, box)
        skills = catalog.list() if catalog is not None else []
        if not skills:
            self.insert(layout, row_label("没有扫描到 Skill。", muted=True, wrap=True, size=12))
            return
        for skill in skills:
            box = card()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(10, 8, 10, 8)
            inner.setSpacing(4)
            head = QHBoxLayout()
            head.setSpacing(6)
            head.addWidget(row_label(f"/{skill.meta.name}"))
            head.addStretch()
            head.addWidget(row_label(f"{skill.meta.mode} · {skill.source}", muted=True, size=11))
            inner.addLayout(head)
            inner.addWidget(row_label(skill.meta.description, muted=True, wrap=True, size=11))
            row = QHBoxLayout()
            row.addStretch()
            row.addWidget(mini_button("填入输入框", lambda _=False, name=skill.meta.name: self.actions.insert_prompt(f"/{name} ")))
            inner.addLayout(row)
            self.insert(layout, box)

    def _build_agents(self, layout):
        catalog = getattr(self.app_window, "subagent_catalog", None)
        roles = catalog.list() if catalog is not None else []
        if not roles:
            self.insert(layout, row_label("没有可用的子 Agent 角色。", muted=True, wrap=True, size=12))
            return
        for role in roles:
            box = card()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(10, 8, 10, 8)
            inner.setSpacing(4)
            head = QHBoxLayout()
            head.setSpacing(6)
            head.addWidget(row_label(role.name))
            head.addStretch()
            head.addWidget(row_label(f"{role.model} · {role.source}", muted=True, size=11))
            inner.addLayout(head)
            inner.addWidget(row_label(role.description, muted=True, wrap=True, size=11))
            row = QHBoxLayout()
            row.addStretch()
            row.addWidget(
                mini_button("委派", lambda _=False, name=role.name: self.actions.insert_prompt(f"请用 {name} 角色：\n"))
            )
            inner.addLayout(row)
            self.insert(layout, box)

    def _build_mcp(self, layout):
        rows = _ui().configured_mcp_servers(self.app_window.project)
        state = dict(getattr(self.app_window, "mcp_summary", []))
        if not rows:
            self.insert(layout, row_label("当前项目未配置 MCP 工具服务。", muted=True, wrap=True, size=12))
            self.insert(layout, row_label("在 .codepulse.yaml 的 mcp_servers 里添加。", muted=True, wrap=True, size=12))
            return
        for name, kind, target in rows:
            box = card()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(10, 8, 10, 8)
            inner.setSpacing(4)
            head = QHBoxLayout()
            head.setSpacing(6)
            head.addWidget(row_label(name))
            head.addStretch()
            head.addWidget(row_label(kind, muted=True, size=11))
            inner.addLayout(head)
            inner.addWidget(row_label(state.get(name, "本轮未连接"), muted=True, wrap=True, size=11))
            detail = row_label(target, muted=True, wrap=True, size=11)
            detail.setToolTip(target)
            inner.addWidget(detail)
            self.insert(layout, box)

    def _build_hooks(self, layout):
        engine = getattr(self.app_window, "hook_engine", None)
        rules = list(getattr(engine, "rules", [])) if engine is not None else []
        if not rules:
            self.insert(layout, row_label("未加载生命周期 Hook。", muted=True, wrap=True, size=12))
            self.insert(layout, row_label("复制 .codepulse/hooks.yaml.example 为 hooks.yaml 后重启生效。", muted=True, wrap=True, size=12))
            return
        for rule in rules:
            box = card()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(10, 8, 10, 8)
            inner.setSpacing(4)
            head = QHBoxLayout()
            head.setSpacing(6)
            head.addWidget(row_label(rule.name or rule.event.value))
            head.addStretch()
            head.addWidget(row_label(rule.action.type, muted=True, size=11))
            inner.addLayout(head)
            flags = " ".join(
                flag for flag, on in (("[once]", rule.only_once), ("[async]", rule.is_async), ("[reject]", rule.reject)) if on
            )
            inner.addWidget(row_label(f"{rule.event.value} {flags}".strip(), muted=True, wrap=True, size=11))
            self.insert(layout, box)
        sources = list(getattr(engine, "sources", []))
        if sources:
            self.insert(layout, row_label("来源：" + "、".join(str(item) for item in sources), muted=True, wrap=True, size=11))

    def _build_rewind(self, layout):
        history = getattr(self.app_window, "file_history", None)
        snapshots = list(getattr(history, "snapshots", [])) if history is not None else []
        if not snapshots:
            self.insert(layout, row_label("还没有检查点。", muted=True, wrap=True, size=12))
            self.insert(layout, row_label("每轮用户消息前会自动创建，工具改过的文件可以在这里回滚。", muted=True, wrap=True, size=12))
            return
        for index, snapshot in reversed(list(enumerate(snapshots))):
            box = card()
            inner = QVBoxLayout(box)
            inner.setContentsMargins(10, 8, 10, 8)
            inner.setSpacing(4)
            head = QHBoxLayout()
            head.setSpacing(6)
            head.addWidget(row_label(f"#{index}"))
            head.addStretch()
            files = len(snapshot.backups)
            head.addWidget(row_label(f"{files} 个文件", muted=True, size=11))
            inner.addLayout(head)
            inner.addWidget(row_label(snapshot.label or "（空）", muted=True, wrap=True, size=11))
            row = QHBoxLayout()
            row.addStretch()
            row.addWidget(mini_button("回滚", lambda _=False, at=index: self.actions.rewind(str(at))))
            inner.addLayout(row)
            self.insert(layout, box)


# ── 上下文与用量仪表 ──────────────────────────────────────────

def compaction_threshold(window_tokens: int) -> int:
    """Where auto compaction kicks in, same formula the agent uses."""
    window_tokens = max(1, int(window_tokens))
    return max(window_tokens // 2, window_tokens - SUMMARY_OUTPUT_RESERVE - AUTO_SAFETY_MARGIN)


class ContextPopup(QWidget):
    """One-line context tooltip, painted in the window's native backing store."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setVisible(False)
        self._tip_x = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 4, 7, 8)
        self.usage = _card_label(12, "#ffffff")
        self.usage.setFont(text_font(12))
        self.usage.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.usage)

    def set_values(self, used: int, window_tokens: int, threshold: int, hit: int, show_usage: bool = True) -> None:
        """一行上下文用量气泡。

        `show_usage` 是设置里的「显示用量」开关（`Preferences.show_usage`）。此前这个
        参数收下就扔了——勾掉开关气泡一个字都不变，等于设置项失效。开启时补上具体
        token 数与缓存命中率，关闭时只留百分比。
        `threshold` 是自动压缩的触发点，越过它就在同一行末尾标出来。
        """
        percent = used / window_tokens * 100 if window_tokens > 0 else 0
        if not show_usage:
            self.usage.setText(f"{percent:.1f}% 上下文已使用")
            self.adjustSize()
            return
        used_text = f"{used/1000:.1f}K" if used >= 1000 else str(used)
        total_text = f"{window_tokens/1000:.1f}K" if window_tokens >= 1000 else str(window_tokens)
        parts = [f"{percent:.1f}% · {used_text} / {total_text} 上下文已使用"]
        if hit:
            parts.append(f"缓存命中 {hit}%")
        if threshold and used >= threshold:
            parts.append("已达压缩阈值")
        self.usage.setText(" · ".join(parts))
        self.adjustSize()

    def show_at(self, anchor: QPoint) -> None:
        """Anchor the triangle to the ring's top center; clamp to the window."""
        self.adjustSize()
        window = self.parentWidget()
        x = anchor.x() - self.width()//2
        y = anchor.y() - self.height() - 4
        if window is not None:
            x = max(8, min(x, window.width() - self.width() - 8))
            y = max(8, y)
        self.move(x, y)
        self._tip_x = max(11, min(self.width()-11, anchor.x()-x))
        self.update()
        self.raise_()
        self.show()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            body_bottom = self.height()-4
            shape = QPainterPath()
            shape.addRoundedRect(QRectF(0, 0, self.width(), body_bottom), 7, 7)
            triangle = QPainterPath()
            triangle.moveTo(self._tip_x-4, body_bottom-1)
            triangle.lineTo(self._tip_x, self.height())
            triangle.lineTo(self._tip_x+4, body_bottom-1)
            triangle.closeSubpath()
            painter.fillPath(shape.united(triangle), theme.color("#3f3f3f"))


def _card_label(size: int, colour: str) -> QLabel:
    """Only family and size are set here; weight stays inherited (regular)."""
    label = QLabel("")
    theme.style_widget(
        label,
        "background: transparent; border: none;"
        f" color: {colour}; font-size: {size}px; font-weight: 400;"
    )
    label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    return label


class ContextRing(QWidget):
    """Small context ring next to the model selector; hover shows the card."""

    DIAMETER = 22
    STROKE = 2.8

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.app_window = window
        self.used = 0
        self.window_tokens = 200_000
        self.threshold = compaction_threshold(200_000)
        self.hit = 0
        self._text_ref = None
        self.setFixedSize(self.DIAMETER, self.DIAMETER)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.popup = ContextPopup(self.app_window)
        self.refresh()

    def align_with(self, widget) -> None:
        """让圆心跟某个控件的文字「中心对中心」（输入栏里是模型名）。"""
        self._text_ref = widget
        self.update()

    def _compact_offset(self) -> float:
        """折叠态圆环要下沉多少，才能和旁边的模型名「中心对中心」。

        文字按 ``AlignVCenter`` 绘制时 Qt 居中的是 ascent+descent 组成的行盒，
        而文字真正的视觉中心是它**字形外接矩形**的上下边中点（含 g/p 的下伸部）。
        圆心只跟行盒走就会比文字高一线，所以按字形外接矩形把圆心挪到同一条
        中线上。字重算没有缓存——换了模型名，圆环自动跟着重新对齐。
        """
        ref = self._text_ref
        font = ref.font() if ref is not None else text_font(14)
        metrics = QFontMetricsF(font, self)
        text = ref.text() if ref is not None else ""
        if not text:
            return (metrics.ascent() - metrics.capHeight()) / 2
        line_box_centre = ref.height() / 2
        baseline = line_box_centre + (metrics.ascent() - metrics.descent()) / 2
        glyphs = metrics.tightBoundingRect(text)
        return baseline + (glyphs.top() + glyphs.bottom()) / 2 - line_box_centre

    def _numbers(self):
        used = self.app_window.conversation.estimate_tokens()
        total = int(getattr(self.app_window, "context_window", 200_000))
        cache = getattr(self.app_window, "cache_read_tokens", 0)
        incoming = getattr(self.app_window, "total_input_tokens", 0)
        hit = round(cache / (incoming + cache) * 100) if (incoming + cache) else 0
        return used, total, compaction_threshold(total), hit

    def refresh(self):
        self.used, self.window_tokens, self.threshold, self.hit = self._numbers()
        self.setToolTip("")  # Only the custom tooltip should appear on hover.
        self.setAccessibleName("上下文用量")
        self.setAccessibleDescription(
            f"上下文 {self.used / self.window_tokens * 100:.1f}%" if self.window_tokens else "上下文 0.0%"
        )
        self.setAccessibleDescription(self.accessibleDescription() +
            f"（{tokens_text(self.used)} / {tokens_text(self.window_tokens)}）"
        )
        self.update()

    def ratio(self) -> float:
        return min(1.0, self.used / self.window_tokens) if self.window_tokens else 0.0

    def _colour(self) -> QColor:
        pressure = self.used / self.threshold if self.threshold else 0
        if pressure >= 1:
            return theme.color("#b4233b")
        if pressure >= .8:
            return theme.color("#c78a3b")
        return theme.color("#6c85cc")

    def _ring_geometry(self) -> tuple[QRectF, float]:
        """圆环的绘制矩形与线宽；折叠态随模型名的字身一起下沉。"""
        compact = bool(self.property("composerCompact"))
        stroke = 1.5 if compact else self.STROKE
        inset = 4.5 if compact else stroke / 2 + .5
        rect = QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset)
        if compact:
            # 跟模型名共用同一条视觉中线，而不是行盒中心。
            rect.translate(0, self._compact_offset())
        return rect, stroke

    def paintEvent(self, event):
        """composer 里的圆环画在白卡上，描边与状态色要按浅色档取。

        `composerCompact` 就是"在 composer 白卡上"的标志（见 desktop_glass 的
        `_style_composer_surface`）。
        """
        if self.property("composerCompact"):
            with theme.light_surface():
                self._paint_ring(event)
            return
        self._paint_ring(event)

    def _paint_ring(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            compact = bool(self.property("composerCompact"))
            rect, stroke = self._ring_geometry()
            pen = QPen(theme.color(155, 161, 169, 200) if compact else theme.color(214, 219, 226, 220), stroke)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawArc(rect, 90 * 16, -360 * 16)
            ratio = self.ratio()
            if ratio > 0:
                pen.setColor(self._colour())
                painter.setPen(pen)
                painter.drawArc(rect, 90 * 16, -int(360 * 16 * ratio))

    # ── 悬停卡片 ──────────────────────────────────────────────
    def show_popup(self):
        self.refresh()
        self.popup.set_values(self.used, self.window_tokens, self.threshold, self.hit,
                              getattr(self.app_window, "show_usage", True))
        self.popup.show_at(self.mapTo(self.app_window, QPoint(self.width()//2, 0)))

    def hide_popup(self):
        self.popup.hide()

    def enterEvent(self, event):
        # 悬停圆环弹**一行气泡**（"0.6% · 713 / 128.0K 上下文已使用"），不弹大卡——
        # 大卡（侧栏服务卡：账号·模型 / 输入输出 / 链接）已被用户要求去掉。
        self.show_popup()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hide_popup()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.hide_popup()
        super().hideEvent(event)

    def moveEvent(self, event):
        self.hide_popup()
        super().moveEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            QToolTip.hideText()
            return True
        return super().event(event)


# ── 设置对话框 ────────────────────────────────────────────────

class WallpaperEditor:
    """A themed crop editor; changes stay local until the user applies them."""

    def __init__(self, parent, window, picture, zoom=1., focus_x=.5, focus_y=.5):
        ui = _ui()
        self.dialog = ui.GlassDialog(parent, acrylic=False)
        self.dialog.setWindowTitle("CodePulse · 调整壁纸")
        layout = QVBoxLayout(self.dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(row_label("调整壁纸", size=20))
        header.addStretch()
        header.addWidget(ui.button("×", self.dialog.reject, width=32))
        layout.addLayout(header)
        layout.addWidget(row_label("拖动图片调整位置，滚轮或滑块缩放", muted=True, size=13))
        self.canvas = WallpaperCanvas(picture, window.size(), zoom, focus_x, focus_y)
        self.canvas.setObjectName("wallpaperCanvas")
        layout.addWidget(self.canvas, 1)
        controls = QHBoxLayout()
        controls.addWidget(row_label("缩放", size=13))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("wallpaperZoom")
        self.slider.setRange(100, 400)
        self.slider.setValue(round(self.canvas.zoom*100))
        theme.style_widget(
            self.slider,
            "QSlider::groove:horizontal { height:5px; background:#dce4ed; border-radius:2px; }"
            "QSlider::sub-page:horizontal { background:#79afe5; border-radius:2px; }"
            "QSlider::handle:horizontal { width:16px; margin:-6px 0; background:#f9fbfd;"
            " border:1px solid #85add4; border-radius:8px; }"
        )
        controls.addWidget(self.slider, 1)
        self.zoom_label = row_label(f"{self.slider.value()}%", muted=True, size=13)
        self.zoom_label.setFixedWidth(48)
        controls.addWidget(self.zoom_label)
        layout.addLayout(controls)
        layout.addWidget(row_label("100% 为铺满窗口的最小尺寸，拖动不会露出空白", muted=True, size=12))
        actions = QHBoxLayout()
        actions.addWidget(ui.button("一键铺满", lambda: self.canvas.set_transform(1., .5, .5)))
        actions.addWidget(ui.button("居中", lambda: self.canvas.set_transform(self.canvas.zoom, .5, .5)))
        actions.addStretch()
        actions.addWidget(ui.button("取消", self.dialog.reject))
        actions.addWidget(ui.button("应用", self.dialog.accept, "newChat"))
        layout.addLayout(actions)
        self.slider.valueChanged.connect(lambda value: self.canvas.set_zoom(value/100))
        self.canvas.changed.connect(self._changed)
        screen = window.screen().availableGeometry()
        self.dialog.resize(min(860, screen.width()-80), min(640, screen.height()-100))

    def _changed(self, zoom, focus_x, focus_y):
        self.slider.blockSignals(True)
        self.slider.setValue(round(zoom*100))
        self.slider.blockSignals(False)
        self.zoom_label.setText(f"{zoom*100:.0f}%")

    def exec(self):
        return self.dialog.exec()

    def result_transform(self):
        return self.canvas.zoom, self.canvas.focus_x, self.canvas.focus_y


class SettingsPage(QDialog):
    """An embedded page retaining the existing accept/reject settings contract."""

    def __init__(self, parent):
        super().__init__(parent, Qt.WindowType.Widget)
        self.setWindowFlags(Qt.WindowType.Widget)
        self._acrylic = False
        self.setObjectName("settingsPage")
        theme.style_widget(self, _ui().STYLE + """
            QWidget#settingsNavigation { background:rgba(245,247,249,240); border-right:1px solid #dde2e7; }
            QFrame#settingsCard { background:rgba(255,255,255,195); border:1px solid #e1e5e9; border-radius:14px; }
            QLineEdit#settingsSearch { background:#e9edf0; border:none; border-radius:16px; padding:8px 12px; }
            QListWidget#settingsCategories { border:none; background:transparent; outline:none; }
            QListWidget#settingsCategories::item { padding:10px 12px; margin:2px 0; border-radius:9px; }
            QListWidget#settingsCategories::item:selected { background:#e8edf1; color:#202124; }
            QListWidget#settingsCategories::item:hover { background:#edf0f3; }
        """)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), theme.color(246, 248, 251, 250))

    def resizeEvent(self, event):
        navigation = self.findChild(QWidget, "settingsNavigation")
        if navigation is not None:
            navigation.setFixedWidth(min(240, max(180, round(self.width()*.2))))
        super().resizeEvent(event)


class SettingsDialog:
    """Build the category navigation and the existing settings controls."""

    def __init__(self, window):
        self.app_window = window
        self._collect = None
        self._background_selection = window.background_image_path
        self._background_fit = window.background_fit
        self._background_position = window.background_position
        self._background_zoom = window.background_zoom
        self._background_focus_x = window.background_focus_x
        self._background_focus_y = window.background_focus_y
        self._appearance = replace(window.preferences)
        self._baseline = replace(window.preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        self._appearance_controls = {}
        self._appearance_labels = {}
        self._appearance_samples = ()

    def build(self):
        ui = _ui()
        window = self.app_window
        current = window.preferences
        dialog = SettingsPage(window.main_panel)
        dialog.setWindowTitle("CodePulse · 设置")
        outer = QHBoxLayout(dialog)
        outer.setContentsMargins(0, 36, 0, 0)
        outer.setSpacing(0)
        navigation = QWidget()
        navigation.setObjectName("settingsNavigation")
        navigation.setFixedWidth(180)
        nav_layout = QVBoxLayout(navigation)
        nav_layout.setContentsMargins(12, 14, 12, 20)
        nav_layout.setSpacing(16)
        nav_layout.addWidget(ui.label("设置", font_size=21))
        search = QLineEdit()
        search.setObjectName("settingsSearch")
        search.setPlaceholderText("⌕  搜索设置")
        search.setClearButtonEnabled(True)
        nav_layout.addWidget(search)
        nav_layout.addWidget(row_label("个人", muted=True, size=13))
        categories = QListWidget()
        categories.setObjectName("settingsCategories")
        categories.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for title in ("常规", "外观", "工具"):
            item = QListWidgetItem(title)
            item.setSizeHint(QSize(150, 38))
            categories.addItem(item)
        nav_layout.addWidget(categories, 1)
        outer.addWidget(navigation)
        detail = QWidget()
        layout = QVBoxLayout(detail)
        layout.setContentsMargins(0, 8, 0, 16)
        layout.setSpacing(0)
        close_row = QHBoxLayout()
        close_row.setContentsMargins(18, 0, 18, 0)
        close_row.addStretch()
        close_button = ui.button("×", dialog.reject, width=32)
        close_button.setToolTip("返回对话")
        close_row.addWidget(close_button)
        layout.addLayout(close_row)
        pages = QStackedWidget()
        pages.setObjectName("settingsContents")
        layout.addWidget(pages, 1)
        outer.addWidget(detail, 1)

        def page(title):
            scroll = QScrollArea()
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.viewport().setAutoFillBackground(False)
            wrapper = QWidget()
            centered = QHBoxLayout(wrapper)
            centered.setContentsMargins(24, 24, 24, 24)
            content = QWidget()
            content.setMaximumWidth(860)
            content_layout = QVBoxLayout(content)
            content_layout.setContentsMargins(0, 0, 0, 0)
            content_layout.setSpacing(18)
            title_label = ui.label(title, font_size=28)
            title_label.setStyleSheet(f"color:{typography.INK}; font-size:28px; font-weight:600;")
            content_layout.addWidget(title_label)
            content_layout.addSpacing(12)
            centered.addStretch(1)
            centered.addWidget(content, 20)
            centered.addStretch(1)
            scroll.setWidget(wrapper)
            pages.addWidget(scroll)
            return content_layout

        def card(parent, title):
            parent.addWidget(row_label(title, size=15))
            frame = QFrame()
            frame.setObjectName("settingsCard")
            rows = QVBoxLayout(frame)
            rows.setContentsMargins(16, 10, 16, 10)
            rows.setSpacing(0)
            parent.addWidget(frame)
            return rows

        def setting_row(parent, title, control, description=""):
            if parent.count():
                line = QFrame()
                line.setFixedHeight(1)
                theme.style_widget(line, "background:#e4e7ea; border:none;")
                parent.addWidget(line)
            row = QHBoxLayout()
            row.setContentsMargins(0, 12, 0, 12)
            row.setSpacing(16)
            text = QVBoxLayout()
            text.setSpacing(4)
            text.addWidget(row_label(title, size=14))
            if description:
                note = row_label(description, muted=True, size=12)
                note.setWordWrap(True)
                text.addWidget(note)
            row.addLayout(text, 1)
            row.addWidget(control)
            parent.addLayout(row)

        general = page("常规")
        appearance = page("外观")
        tools = page("工具")
        theme_rows = card(appearance, "主题")
        theme_box = QComboBox()
        theme_box.setObjectName("settingsTheme")
        theme_box.setAccessibleName("界面主题")
        theme.style_widget(theme_box, _combo_style())
        style_combo_popup(theme_box)
        theme_box.setMinimumWidth(230)
        for title, value in theme.THEME_CHOICES:
            theme_box.addItem(title, value)
        for row in range(theme_box.count()):
            if theme_box.itemData(row) == current.theme:
                theme_box.setCurrentIndex(row)
                break
        setting_row(theme_rows, "界面主题", theme_box, "浅色 / 深色两套配色，「跟随系统」跟随操作系统外观")
        self._appearance_controls["theme"] = theme_box

        def preview_theme(_index=None):
            # 实时预览：设置窗本身也在控件树里，会跟着一起换色。
            self._appearance.theme = theme_box.currentData() or current.theme
            window._preview_appearance(self._appearance, self.appearance_changed_fields())

        theme_box.currentIndexChanged.connect(preview_theme)
        general_rows = card(general, "模型与权限")
        provider_box = QComboBox()
        provider_box.setObjectName("settingsProvider")
        theme.style_widget(provider_box, _combo_style())
        style_combo_popup(provider_box)
        provider_box.setMinimumWidth(230)
        for provider in window.providers:
            provider_box.addItem(f"{provider.name} · {provider.model}")
        provider_box.setCurrentIndex(min(max(current.provider_index, 0), provider_box.count() - 1))
        setting_row(general_rows, "模型", provider_box)
        permission_box = QComboBox()
        permission_box.setObjectName("settingsPermission")
        theme.style_widget(permission_box, _combo_style())
        style_combo_popup(permission_box)
        permission_box.setMinimumWidth(230)
        for mode, title in PERMISSION_TITLES:
            permission_box.addItem(title, mode)
        for row in range(permission_box.count()):
            if permission_box.itemData(row) == current.permission_mode:
                permission_box.setCurrentIndex(row)
                break
        setting_row(general_rows, "工具权限", permission_box)
        spinner = QSpinBox()
        spinner.setObjectName("settingsMaxIterations")
        spinner.setRange(1, 100)
        spinner.setValue(int(current.max_iterations))
        theme.style_widget(spinner, _spin_style())
        spinner.setMinimumWidth(120)
        setting_row(general_rows, "最大工具轮数", spinner)
        left = card(appearance, "界面背景")
        left.setSpacing(8)
        preview = QLabel()
        preview.setFixedSize(230, 140)
        preview.setObjectName("wallpaperPreview")
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme.style_widget(
            preview,
            "QLabel { background:rgba(226,235,244,130); border:1px solid rgba(255,255,255,190);"
            " border-radius:10px; color:#626970; font-size:13px; }"
        )
        left.addWidget(preview)
        background_note = row_label("", muted=True, size=12)
        background_note.setFixedWidth(230)
        left.addWidget(background_note)
        background_actions = QHBoxLayout()
        background_actions.setSpacing(8)
        left.addLayout(background_actions)
        left.addWidget(row_label("图片适配", muted=True, size=13))
        fit_box = QComboBox()
        fit_box.setMaximumWidth(280)
        fit_box.setObjectName("wallpaperFit")
        theme.style_widget(fit_box, _combo_style())
        style_combo_popup(fit_box)
        fit_box.addItem("完整适配（推荐）", "fit")
        fit_box.addItem("铺满裁剪", "fill")
        fit_box.addItem("手动调整", "custom")
        fit_box.setCurrentIndex(max(0, fit_box.findData(self._background_fit)))
        left.addWidget(fit_box)
        position_box = QComboBox()
        position_box.setMaximumWidth(280)
        position_box.setObjectName("wallpaperPosition")
        theme.style_widget(position_box, _combo_style())
        style_combo_popup(position_box)
        for title, position in (("居中", "center"), ("靠上", "top"), ("靠下", "bottom")):
            position_box.addItem(title, position)
        position_box.setCurrentIndex(max(0, position_box.findData(self._background_position)))
        left.addWidget(position_box)
        fit_note = row_label("", muted=True, size=12)
        fit_note.setWordWrap(True)
        fit_note.setFixedWidth(230)
        left.addWidget(fit_note)
        preview_picture = None

        def refresh_background_layout():
            self._background_fit = fit_box.currentData()
            self._background_position = position_box.currentData()
            position_box.setEnabled(self._background_fit == "fill" and bool(self._background_selection))
            position_box.setVisible(self._background_fit == "fill")
            fit_box.setEnabled(bool(self._background_selection))
            notes = {"fit": "保留完整画面，余边用同图柔化延展",
                     "fill": "等比铺满，超出部分裁剪；可调整上下位置",
                     "custom": f"缩放 {self._background_zoom*100:.0f}% · 点击调整大小与位置"}
            fit_note.setText(notes[self._background_fit])
            adjust_button.setEnabled(bool(self._background_selection))
            if preview_picture is not None:
                # Match the app's aspect ratio rather than an unrelated thumbnail
                # crop, so the preview represents the actual visible photo.
                size = window.size().scaled(QSize(230, 140), Qt.AspectRatioMode.KeepAspectRatio)
                preview.setPixmap(window._compose_background(
                    preview_picture, size, self._background_fit, self._background_position,
                    self._background_zoom, self._background_focus_x, self._background_focus_y))

        def show_background(path):
            nonlocal preview_picture
            preview_picture = None
            refresh_background_layout()
            if not path:
                preview.clear()
                preview.setText("随桌面背景变化")
                background_note.setText("使用原来的透明效果")
                return
            try:
                picture = window._read_background(path)
            except (OSError, ValueError):
                preview.clear()
                preview.setText("背景图片不可用")
                background_note.setText("请重新选择图片")
                return
            preview.setText("")
            preview_picture = picture
            refresh_background_layout()
            name = window.background_image_name if path == window.background_image_path else Path(path).name
            background_note.setText(background_note.fontMetrics().elidedText(
                name, Qt.TextElideMode.ElideMiddle, 225))

        def choose_background():
            selected, _ = QFileDialog.getOpenFileName(
                dialog, "选择界面背景图片", str(Path.home() / "Pictures"),
                "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
            if not selected:
                return
            try:
                picture = window._read_background(selected)
            except (OSError, ValueError) as exc:
                background_note.setText(f"无法使用：{exc}")
                return
            edit = WallpaperEditor(dialog, window, picture)
            if edit.exec() == QDialog.DialogCode.Accepted:
                self._background_selection = selected
                self._background_zoom, self._background_focus_x, self._background_focus_y = edit.result_transform()
                fit_box.setCurrentIndex(fit_box.findData("custom"))
                show_background(selected)

        def adjust_background():
            if preview_picture is None:
                return
            if self._background_fit == "custom":
                transform = self._background_zoom, self._background_focus_x, self._background_focus_y
            else:
                fy = {"top": 0., "center": .5, "bottom": 1.}.get(self._background_position, .5)
                transform = 1., .5, fy if self._background_fit == "fill" else .5
            edit = WallpaperEditor(dialog, window, preview_picture, *transform)
            if edit.exec() == QDialog.DialogCode.Accepted:
                self._background_zoom, self._background_focus_x, self._background_focus_y = edit.result_transform()
                fit_box.setCurrentIndex(fit_box.findData("custom"))
                refresh_background_layout()

        def restore_background():
            self._background_selection = ""
            show_background("")

        background_actions.addWidget(ui.button("选择图片", choose_background, width=110))
        background_actions.addWidget(ui.button("恢复透明", restore_background, width=110))
        background_actions.addStretch()
        adjust_button = ui.button("调整大小与位置", adjust_background)
        adjust_button.setMaximumWidth(280)
        left.insertWidget(left.indexOf(fit_box), adjust_button)
        fit_box.currentIndexChanged.connect(refresh_background_layout)
        position_box.currentIndexChanged.connect(refresh_background_layout)
        show_background(self._background_selection)
        appearance_rows = card(appearance, "阅读与玻璃效果")
        class AppearancePreview(QWidget):
            def paintEvent(self, event):
                with QPainter(self) as painter:
                    clip = QPainterPath()
                    clip.addRoundedRect(QRectF(self.rect()), 12, 12)
                    painter.setClipPath(clip)
                    picture = window._background_pixmap
                    if not picture.isNull():
                        painter.drawPixmap(0, 0, compose_background(picture, self.size(), "fill"))
                    else:
                        painter.fillRect(self.rect(), theme.color(162, 198, 216))
                    gradient = QLinearGradient(0, 0, 0, self.height())
                    alpha = self_builder._appearance.glass_opacity/100
                    gradient.setColorAt(0, theme.color(248, 249, 251, round(alpha*270)))
                    gradient.setColorAt(.5, theme.color(244, 245, 247, round(alpha*240)))
                    gradient.setColorAt(1, theme.color(248, 249, 251, round(alpha*265)))
                    painter.fillRect(self.rect(), gradient)

            def resizeEvent(self, event):
                super().resizeEvent(event)
                for sample in self.findChildren(ChatMessage):
                    sample.set_width(max(150, self.width()-16))

        self_builder = self
        samples = AppearancePreview()
        samples.setObjectName("appearancePreview")
        sample_layout = QVBoxLayout(samples)
        sample_layout.setContentsMargins(8, 6, 8, 6)
        from .desktop_chat import ChatMessage
        user_sample = ChatMessage("user", "", historical=True)
        user_sample.append("让界面更适合我的阅读习惯")
        assistant_sample = ChatMessage("assistant", "", historical=True)
        assistant_sample.append("调整文字、气泡和玻璃层。代码示例：`print('hello')`")
        sample_layout.addWidget(user_sample)
        sample_layout.addWidget(assistant_sample)
        appearance_rows.addWidget(samples)

        def preview_appearance():
            window._preview_appearance(self._appearance, self.appearance_changed_fields())
            for sample in (user_sample, assistant_sample):
                sample.apply_appearance(self._appearance)
                sample.set_width(max(150, samples.width()-16))
            samples.update()

        appearance_sliders = {}
        for field, title, low, high, unit, description in (
            ("glass_opacity", "玻璃层不透明度", 0, 80, "%", "只调整灰白渐变层，文字保持清晰"),
            ("bubble_opacity", "消息气泡不透明度", 0, 100, "%", "50% 表示气泡背景半透明"),
            ("chat_font_size", "对话文字大小", 12, 24, "px", "同步调整输入框与对话正文"),
            ("scrollbar_width", "对话滚动条宽度", 10, 32, "px", "加宽滚动条便于拖动"),
        ):
            controls = QWidget()
            row = QHBoxLayout(controls)
            row.setContentsMargins(0, 0, 0, 0)
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setObjectName("appearance_"+field)
            slider.setAccessibleName(title)
            slider.setRange(low, high)
            slider.setValue(getattr(self._appearance, field))
            slider.setFixedWidth(140)
            theme.style_widget(
                slider,
                "QSlider::groove:horizontal { height:5px; background:#dce4ed; border-radius:2px; }"
                "QSlider::sub-page:horizontal { background:#79afe5; border-radius:2px; }"
                "QSlider::handle:horizontal { width:16px; margin:-6px 0; background:#f9fbfd;"
                " border:1px solid #85add4; border-radius:8px; }"
            )
            value_label = row_label(f"{slider.value()}{unit}", size=13)
            value_label.setFixedWidth(48)
            row.addWidget(slider)
            row.addWidget(value_label)
            setting_row(appearance_rows, title, controls, description)
            def changed(value, field=field, value_label=value_label, unit=unit):
                setattr(self._appearance, field, value)
                value_label.setText(f"{value}{unit}")
                preview_appearance()
            slider.valueChanged.connect(changed)
            appearance_sliders[field] = slider
            self._appearance_controls[field] = slider
            self._appearance_labels[field] = (value_label, unit)
        family_box = QComboBox()
        family_box.setObjectName("appearance_chat_font_family")
        theme.style_widget(family_box, _combo_style())
        style_combo_popup(family_box)
        family_box.addItems(list(CHAT_FONT_CHOICES))
        family_box.setCurrentText(self._appearance.chat_font_family)
        self._appearance_controls["chat_font_family"] = family_box
        def family_changed(family):
            self._appearance.chat_font_family = family
            preview_appearance()
        family_box.currentTextChanged.connect(family_changed)
        setting_row(appearance_rows, "对话字体", family_box,
                    "默认使用圆润字形；同步应用到正文与输入框，代码保持等宽字体")
        def reset_appearance():
            defaults = Preferences()
            for field, slider in appearance_sliders.items():
                slider.setValue(getattr(defaults, field))
            family_box.setCurrentText(defaults.chat_font_family)
            for row in range(theme_box.count()):
                if theme_box.itemData(row) == defaults.theme:
                    theme_box.setCurrentIndex(row)
                    break
        appearance_rows.addWidget(ui.button("恢复默认外观", reset_appearance))
        preview_appearance()
        appearance.addStretch()
        right = card(tools, "启用的内置工具")
        tool_boxes = {}
        for name in BUILTIN_TOOLS:
            box = QCheckBox("启用")
            box.setObjectName(f"settingsTool_{name}")
            box.setAccessibleName(f"{tool_label(name)}（{name}）")
            box.setChecked(name in current.enabled_tools)
            theme.style_widget(box, _check_style())
            tool_boxes[name] = box
            setting_row(right, tool_label(name), box, name)
        tools.addStretch()
        toggles = card(general, "对话显示")
        usage_box = QCheckBox("开启")
        usage_box.setObjectName("settingsUsage")
        usage_box.setAccessibleName("显示用量")
        usage_box.setChecked(bool(current.show_usage))
        theme.style_widget(usage_box, _check_style())
        setting_row(toggles, "显示用量", usage_box)
        elapsed_box = QCheckBox("开启")
        elapsed_box.setObjectName("settingsElapsed")
        elapsed_box.setAccessibleName("显示耗时")
        elapsed_box.setChecked(bool(current.show_elapsed))
        theme.style_widget(elapsed_box, _check_style())
        setting_row(toggles, "显示耗时", elapsed_box)
        thinking_box = QCheckBox("开启")
        thinking_box.setObjectName("settingsThinking")
        thinking_box.setAccessibleName("显示思考过程")
        thinking_box.setChecked(bool(current.show_thinking))
        theme.style_widget(thinking_box, _check_style())
        setting_row(toggles, "显示思考过程", thinking_box)
        general.addStretch()

        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.addWidget(row_label("没有匹配的设置", muted=True), alignment=Qt.AlignmentFlag.AlignCenter)
        pages.addWidget(empty)
        categories.currentRowChanged.connect(lambda index: pages.setCurrentIndex(index) if index >= 0 else None)
        categories.setCurrentRow(0)

        def filter_categories(text):
            keywords = ("常规模型权限最大工具轮数对话显示用量耗时思考过程", "外观背景壁纸图片缩放位置适配阅读玻璃透明气泡文字字体滚动条", "工具内置读取写入编辑查找搜索命令")
            visible = []
            for index, terms in enumerate(keywords):
                match = not text.strip() or text.strip().lower() in terms.lower()
                categories.item(index).setHidden(not match)
                if match:
                    visible.append(index)
            if visible:
                categories.setCurrentRow(visible[0])
                pages.setCurrentIndex(visible[0])
            else:
                pages.setCurrentIndex(3)
        search.textChanged.connect(filter_categories)

        actions = QHBoxLayout()
        actions.setContentsMargins(24, 12, 24, 0)
        saved_note = row_label(
            "这些设置是应用级的，所有项目与会话共用；同时会同步写入 "
            f"{window.preferences_path.relative_to(window.project)}",
            muted=True, size=12)
        saved_note.setWordWrap(True)
        actions.addWidget(saved_note, 1)
        actions.addStretch()
        actions.addWidget(ui.button("取消", dialog.reject))
        actions.addWidget(ui.button("保存", dialog.accept, "newChat"))
        layout.addLayout(actions)

        self._collect = lambda: Preferences(
            provider_index=provider_box.currentIndex(),
            show_usage=usage_box.isChecked(),
            theme=theme_box.currentData() or current.theme,
            max_iterations=spinner.value(),
            show_elapsed=elapsed_box.isChecked(),
            show_thinking=thinking_box.isChecked(),
            enabled_tools=tuple(name for name in BUILTIN_TOOLS if tool_boxes[name].isChecked()) or ("read_file",),
            permission_mode=permission_box.currentData(),
            capability_mode=current.capability_mode,
            glass_opacity=self._appearance.glass_opacity,
            bubble_opacity=self._appearance.bubble_opacity,
            chat_font_size=self._appearance.chat_font_size,
            chat_font_family=self._appearance.chat_font_family,
            scrollbar_width=self._appearance.scrollbar_width,
        )
        self._appearance_samples = (user_sample, assistant_sample)
        return dialog

    def appearance_changed_fields(self):
        return {name for name in APPEARANCE_FIELDS
                if getattr(self._appearance, name) != getattr(self._baseline, name)}

    def sync_saved_appearance(self, preferences):
        """Follow newer commits in controls that the user has not edited."""
        dirty = self.appearance_changed_fields()
        for name in APPEARANCE_FIELDS:
            value = getattr(preferences, name)
            # The save baseline is always the latest commit. An edited draft
            # remains visible, but choosing a previous value afterwards is a
            # new edit when another window has committed a different value.
            setattr(self._baseline, name, value)
            if name in dirty:
                continue
            setattr(self._appearance, name, value)
            control = self._appearance_controls.get(name)
            if control is not None:
                with QSignalBlocker(control):
                    if name == "theme":
                        control.setCurrentIndex(control.findData(value))
                    elif name == "chat_font_family":
                        control.setCurrentText(value)
                    else:
                        control.setValue(value)
            if name in self._appearance_labels:
                label, unit = self._appearance_labels[name]
                label.setText(f"{value}{unit}")
        for sample in self._appearance_samples:
            sample.apply_appearance(self.app_window._appearance_controller.effective)

    def result_changed_fields(self):
        result = self.result()
        return {name for name in PREFERENCE_FIELDS
                if getattr(result, name) != getattr(self._baseline, name)} if result else set()

    def background_changed(self):
        return self._background_selection != self._initial_background

    def background_layout_changed(self):
        return self.result_background_layout() != self._initial_background_layout

    def result(self) -> Preferences | None:
        """The edited preferences; called only after the dialog was accepted."""
        return self._collect() if self._collect is not None else None

    def result_background(self) -> str:
        return self._background_selection

    def result_background_layout(self) -> tuple[str, str, float, float, float]:
        return (self._background_fit, self._background_position, self._background_zoom,
                self._background_focus_x, self._background_focus_y)

def _check_style() -> str:
    # 这里只产出"浅色档模板"，套用与登记交给 theme.style_widget()。
    return "QCheckBox { color: #202124; font-size: 13px; background: transparent; }"


def _combo_style() -> str:
    return (
        "QComboBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        " border-radius: 9px; padding: 4px 10px; color: #202124; font-size: 13px; min-height: 22px; }"
        "QComboBox:hover { background: rgba(255,255,255,175); }"
        "QComboBox::drop-down { border: none; background: transparent; width: 22px; }"
    )


def _spin_style() -> str:
    return (
        "QSpinBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        " border-radius: 9px; padding: 4px 8px; color: #202124; font-size: 13px; min-height: 22px; }"
        "QSpinBox::up-button, QSpinBox::down-button { width: 18px; border: none; background: transparent; }"
    )


def resolve_window_tokens(cfg) -> int:
    """The window the agent actually uses, from the provider configuration."""
    return int(resolve_context_window(getattr(cfg, "context_window", None),
                                      getattr(cfg, "model", ""),
                                      getattr(cfg, "protocol", "")))


def preferences_path(project: Path) -> Path:
    return Path(project) / ".codepulse" / "settings.yaml"


def load_window_preferences(project: Path, provider_count: int, default_permission: str = "default", *,
                            settings=None, persist: bool = True) -> Preferences:
    source = preferences_path(project)
    preferences = load_preferences(source, provider_count, default_permission_mode=default_permission)
    if settings is None:
        return preferences
    # 只有**真的存在一份项目设置文件**时才允许把它迁移成应用级偏好。
    # 项目里没有 settings.yaml 时 `load_preferences` 返回的是一整套默认值——那不是
    # 用户意图，拿它去填应用级存储会把用户真正的偏好（主题 / 权限 / 工具开关）整份
    # 抹成默认。这个坑真实发生过：一个没有 settings.yaml 的临时项目把用户的深色主题
    # 冲成了「跟随系统」，权限从「完全访问」掉回「请求批准」。
    return _apply_stored_preferences(preferences, settings, provider_count,
                                     persist=persist, seed=source.exists())


def save_window_preferences(project: Path, preferences: Preferences, *, settings=None,
                            appearance: bool = True, changed_fields=None) -> None:
    """Commit user intent while preserving newer values outside that intent.

    ``changed_fields`` names exactly the controls the user changed. Other fields
    come from the latest application profile, including in the compatibility
    YAML file. Omitting it preserves the original complete-save API. Runtime
    saves additionally exclude appearance fields even when explicitly listed.
    """
    from .preferences import APPEARANCE_FIELDS

    fields = PREFERENCE_FIELDS
    if changed_fields is not None:
        selected = set(changed_fields)
        unknown = selected.difference(PREFERENCE_FIELDS)
        if unknown:
            raise ValueError(f"未知偏好字段：{', '.join(sorted(unknown))}")
        fields = tuple(name for name in PREFERENCE_FIELDS if name in selected)
    if not appearance:
        fields = tuple(name for name in fields if name not in APPEARANCE_FIELDS)

    target = preferences_path(project)
    if changed_fields is not None or (settings is not None and not appearance):
        # A stale window can have an older provider index too. Determine the
        # validation bound from both snapshots, so a font-only save cannot
        # inadvertently clamp the newer committed model back to index zero.
        provider_count = max(1, preferences.provider_index + 1)
        if settings is not None:
            settings.sync()
            index = _normalise_stored(settings.value("preferences/provider_index", 0), 0)
            provider_count = max(provider_count, index + 1)
        # No provider catalogue is available to this save helper; a standalone
        # YAML merge must preserve its existing index rather than infer a
        # catalogue size from the stale incoming snapshot.
        committed = (load_preferences(target, max(provider_count, 2**31))
                     if changed_fields is not None and target.exists() else preferences)
        if settings is not None:
            committed = _apply_stored_preferences(
                committed, settings, provider_count, persist=False, seed=False)
        merged_fields = (PREFERENCE_FIELDS if changed_fields is not None
                         else APPEARANCE_FIELDS)
        preferences = replace(preferences, **{
            name: getattr(committed, name) for name in merged_fields if name not in fields
        })

    if settings is None:
        save_preferences(target, preferences)
        return
    previous = target.read_bytes() if target.exists() else None
    save_preferences(target, preferences)
    try:
        if fields:
            _store_preferences(settings, preferences, fields=fields)
    except OSError:
        # Do not leave a project file claiming that an application commit which
        # failed actually succeeded. Restore the exact previous YAML bytes.
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            temporary = target.with_suffix(target.suffix + ".rollback.tmp")
            temporary.write_bytes(previous)
            temporary.replace(target)
        raise


def _preference_key(name: str) -> str:
    return "preferences/" + name


def _sync_settings(settings) -> None:
    """QSettings.sync() has no success result; check status after flushing."""
    from PySide6.QtCore import QSettings

    settings.sync()
    status = settings.status()
    if status != QSettings.Status.NoError:
        reason = getattr(status, "name", str(status))
        raise OSError(f"无法保存应用设置（{reason}）")


def _settings_for_write(settings):
    """Retry a real QSettings backend without its sticky historical status.

    Qt retains the first error on a QSettings instance even after the backend
    becomes writable again. A fresh writer distinguishes a new I/O failure
    from that old error. Keep injected wrappers intact so their own storage
    contracts and error reporting continue to apply.
    """
    from PySide6.QtCore import QSettings

    if type(settings) is not QSettings or settings.status() == QSettings.Status.NoError:
        return settings
    writer = QSettings(settings.fileName(), settings.format())
    writer.setAtomicSyncRequired(settings.isAtomicSyncRequired())
    writer.setFallbacksEnabled(settings.fallbacksEnabled())
    return writer


def _store_preferences(settings, preferences: Preferences, *, fields=PREFERENCE_FIELDS) -> None:
    """Commit only the requested keys; restore those keys on a failed sync."""
    original = settings
    settings = _settings_for_write(settings)
    settings.sync()
    previous = {
        _preference_key(name): (settings.contains(_preference_key(name)),
                                settings.value(_preference_key(name), None))
        for name in fields
    }
    for name in fields:
        settings.setValue(_preference_key(name), getattr(preferences, name))
    try:
        _sync_settings(settings)
    except OSError:
        for key, (present, raw) in previous.items():
            if present:
                settings.setValue(key, raw)
            else:
                settings.remove(key)
        # QSettings.status() retains the first error. A second sync flushes the
        # restored values; that sticky status is not a new rollback failure.
        settings.sync()
        raise
    finally:
        if settings is not original:
            # Import values written (or rolled back) through the fresh backend.
            # The original status deliberately stays sticky; future writes
            # will use another fresh writer rather than misreporting success.
            original.sync()


def _normalise_stored(raw, current):
    """QSettings 往返会把 bool / int 变成字符串、把单元素列表变成标量，这里还原。"""
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes"}:
            return True
        if value in {"0", "false", "no"}:
            return False
        return current
    if isinstance(current, int):
        if isinstance(raw, bool):
            return current
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return current
    if isinstance(current, tuple):
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return list(raw)
        return current
    return raw


def _stored_value_matches(raw, value) -> bool:
    """Compare semantic INI values without rewriting valid stringified numbers."""
    if isinstance(value, bool):
        if isinstance(raw, bool):
            return raw == value
        word = str(raw).strip().lower()
        return word in ({"1", "true", "yes"} if value else {"0", "false", "no"})
    if isinstance(value, int):
        if isinstance(raw, bool):
            return False
        try:
            return int(raw) == value
        except (TypeError, ValueError, OverflowError):
            return False
    if isinstance(value, tuple):
        if isinstance(raw, str):
            raw = [raw]
        return isinstance(raw, (tuple, list)) and tuple(raw) == value
    return raw == value


def _apply_stored_preferences(preferences: Preferences, settings, provider_count: int,
                              *, persist: bool = True, seed: bool = True) -> Preferences:
    """偏好跟着应用走，不跟着项目 / 会话走。

    桌面端把 ``Preferences`` 存在 QSettings（应用级）里，和壁纸、窗口几何同级。
    项目目录里的 `.codepulse/settings.yaml` 仍然写（兼容 TUI 与旧文件），但**读的时候
    应用级优先**——否则新建或切换到别的会话时，模型 / 权限 / 工具开关 / 主题会跟着
    那个项目的文件一起变，而用户只是换了个会话。

    第一次（还没存过）时把当前项目里的偏好迁移过来，之后保持一致。``seed=False``
    表示"当前项目根本没有设置文件，手上这份是默认值"——那就**不要**写进应用级存储。
    """
    from .preferences import APPEARANCE_FIELDS

    # Import changes made by another window / process before consulting the
    # profile. Reading remains usable on a read-only settings backend.
    settings.sync()
    present = {}
    for name in PREFERENCE_FIELDS:
        key = _preference_key(name)
        if settings.contains(key):
            present[name] = settings.value(key, None)
        elif name in APPEARANCE_FIELDS and settings.contains("appearance/" + name):
            # Upgrade the earlier appearance-only profile without letting the
            # current project's old theme overwrite it.
            present[name] = settings.value("appearance/" + name, None)
    base = Preferences() if present else preferences
    if present and present.get("theme") is None:
        # A model / permission save can predate the first theme migration.
        # Those runtime keys do not establish an appearance profile. Preserve
        # the saved project appearance once, rather than seeding system / 40%.
        base = replace(base, **{
            name: getattr(preferences, name) for name in APPEARANCE_FIELDS
        })
    values = {}
    for name in PREFERENCE_FIELDS:
        current = getattr(base, name)
        raw = present.get(name, current)
        normalised = _normalise_stored(raw, current)
        # Validate each field separately: one malformed numeric field must not
        # reset a valid dark theme or any of the other committed settings.
        candidate = preferences_from_mapping(
            {"version": 3, name: normalised}, provider_count, fallback=base)
        values[name] = getattr(candidate, name)
    applied = replace(preferences, **values)
    migration_fields = tuple(
        name for name in PREFERENCE_FIELDS if
        not settings.contains(_preference_key(name)) or
        not _stored_value_matches(settings.value(_preference_key(name), None), values[name])
    )
    # `present` 为空 = 应用级存储从没被配置过。这种情况下**只有**手上这份偏好确实来自
    # 一份项目设置文件（`seed`）才允许把它写进去当初始值；否则那就是一整套默认值，
    # 写进去等于把用户真正的偏好抹掉。存储已经配置过时照常修复缺失 / 非法的字段。
    if persist and migration_fields and (present or seed):
        try:
            # Repair only missing / invalid fields. Do not rewrite a valid
            # theme when normalising an unrelated setting from an old reader.
            _store_preferences(settings, applied, fields=migration_fields)
        except OSError:
            import logging

            logging.getLogger(__name__).warning(
                "应用设置只读，保留已读取的主题与偏好，未能保存规范化配置", exc_info=True)
    return applied
