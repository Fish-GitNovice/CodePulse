"""任务概览面板（Overview Panel）的无 UI 统一状态中枢。

汇聚 6 条真实数据源，向外产出不可变快照 ``OverviewSnapshot``：
1. 工作区审查变更统计（`git_uncommitted_changes` / `session_changes`，后台线程池防抖计算）
2. 扩展状态（MCP 连接器 + Skills + 内置插件）
3. 子智能体运行态（`task.Manager.snapshots()` 跨线程只读快照，含前台内联、后台与团队队友）
4. 后台 Shell 进程（直接复用 `BackgroundTaskBoard`）
5. 任务进度（`PlanDoc` 热事件 + `PlanStore` 历史会话冷加载 + 团队任务板兜底）
6. 本轮工具调用时间线与真实耗时（由 `ToolEvent.started_at` / `duration_ms` 驱动，不受挂起会话影响）

严守线程边界：后台线程只发 ``Signal``（`QueuedConnection`），绝不触碰任何 Qt 控件。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, replace
import json
import logging
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, Signal

from codepulse.agent.contracts import PlanDoc, PlanStore, ToolEvent, ToolPhase
from codepulse.desktop.workspace.desktop_workspace_data import (
    git_uncommitted_changes,
    session_changes,
)
from codepulse.failure_visibility import failure_state, recovered_tool_failures, resolved_nonzero_run_retries
from codepulse.toolnames import canonical_tool_name

log = logging.getLogger(__name__)

# 会触发工作区变更统计防抖刷新的工具名集合（覆盖文件编辑与命令/Git 操作）。
DIFF_TRIGGER_TOOLS = frozenset({
    "edit", "write", "multi_edit", "apply_patch", "notebook_edit",
    "delete", "remove", "move", "rename", "run", "bash",
    "git_commit", "git_checkout", "git_reset", "git_stash", "git_merge", "git_rebase",
})

EXTENSION_TRIGGER_TOOLS = frozenset({
    "load_skill", "install_skill", "uninstall_skill",
})


@dataclass(frozen=True)
class DiffSummary:
    added: int = 0
    removed: int = 0
    file_count: int = 0
    scope: str = "session"
    loading: bool = False
    available: bool = False


@dataclass(frozen=True)
class ExtensionSummary:
    mcp_connected: int = 0
    mcp_total: int = 0
    active_skills: int = 0
    total_skills: int = 0
    enabled_plugins: int = 0
    total_plugins: int = 0

    @property
    def active_total(self) -> int:
        return self.mcp_connected + self.active_skills + self.enabled_plugins


@dataclass(frozen=True)
class SubagentItem:
    id: str
    title: str
    role: str
    status: str
    running: bool
    context_pct: float | None
    model_label: str
    model_full: str
    tool_count: int
    last_activity: str
    elapsed_sec: float
    is_inline: bool
    cancellable: bool
    session_id: str = ""


@dataclass(frozen=True)
class PlanStepItem:
    title: str
    status: str  # 'pending' | 'in_progress' | 'completed'


@dataclass(frozen=True)
class PlanSnapshot:
    steps: tuple[PlanStepItem, ...] = ()
    done_count: int = 0
    total_count: int = 0
    progress_pct: int = 0
    source: str = "none"  # 'plan' | 'team' | 'none'
    explanation: str = ""

    @property
    def has_steps(self) -> bool:
        return self.total_count > 0


@dataclass(frozen=True)
class ToolCallItem:
    tool_id: str
    name: str
    summary: str
    status: str  # 'running' | 'ok' | 'notice' | 'error' | 'denied' | 'stopped'
    started_at: float = 0.0
    duration_ms: float | None = None
    detail: str = ""


@dataclass(frozen=True)
class ArtifactItem:
    path: str
    name: str
    rel_path: str


@dataclass(frozen=True)
class OverviewSnapshot:
    project: str = ""
    session_id: str = ""
    diff: DiffSummary = DiffSummary()
    extensions: ExtensionSummary = ExtensionSummary()
    subagents: tuple[SubagentItem, ...] = ()
    running_subagents: int = 0
    background_tasks: tuple[Any, ...] = ()
    running_background: int = 0
    artifacts: tuple[ArtifactItem, ...] = ()
    plan: PlanSnapshot = PlanSnapshot()
    status_headline: str = "当前会话就绪"
    status_kind: str = "idle"
    is_busy: bool = False
    turn_elapsed_sec: float = 0.0
    turn_elapsed_text: str = "0:00"
    has_completed_turn: bool = False
    last_turn_status: str = ""
    tool_calls: tuple[ToolCallItem, ...] = ()
    show_all_project_subagents: bool = False

    @property
    def live_background_tasks(self) -> tuple[Any, ...]:
        return tuple(
            task for task in self.background_tasks
            if not str(getattr(task, "terminal_id", "")).startswith(("hist_bg:", "hist_preview:"))
            and getattr(task, "status", "") != "historical"
        )

    @property
    def live_subagents(self) -> tuple[SubagentItem, ...]:
        return tuple(
            sub for sub in self.subagents
            if not str(getattr(sub, "id", "")).startswith("hist_sub:")
        )

    @property
    def has_active_work(self) -> bool:
        return bool(self.is_busy or self.running_subagents > 0 or self.running_background > 0)

    @property
    def has_any_capsule_activity(self) -> bool:
        incomplete_plan = self.plan.has_steps and self.plan.done_count < self.plan.total_count
        return bool(
            self.has_active_work
            or self.live_background_tasks
            or self.live_subagents
            or incomplete_plan
        )


def format_short_model_name(model_name: str) -> str:
    """把冗长的模型 ID 压缩成紧凑徽标文案（最多 ~14 字符）。"""
    raw = (model_name or "").strip()
    if not raw:
        return ""
    if "/" in raw:
        raw = raw.rsplit("/", 1)[-1]
    low = raw.lower()
    # Anthropic Claude 系列
    m = re.search(r"claude[-_ ]?(opus|sonnet|haiku)(?:[-_ ]?(\d+(?:[.-]\d+)?))?", low)
    if m:
        tier = m.group(1).capitalize()
        ver = (m.group(2) or "").replace("-", ".")
        if ver and len(ver) > 4:
            ver = ver[:3]
        return f"{tier} {ver}".strip() if ver else tier
    # Google Gemini 系列
    m = re.search(r"gemini[-_ ]?(\d+(?:\.\d+)?)?[-_ ]?(pro|flash|ultra|neon)?", low)
    if m and (m.group(1) or m.group(2)):
        parts = ["Gemini"]
        if m.group(2):
            parts.append(m.group(2).capitalize())
        elif m.group(1):
            parts.append(m.group(1))
        return " ".join(parts)
    # OpenAI GPT / o-series
    m = re.search(r"(gpt[-_ ]?\d+(?:\.\d+)?[a-z]*|o\d+(?:-mini|-pro)?)", low)
    if m:
        return m.group(1).upper().replace("_", "-")
    # DeepSeek / Qwen / GLM / Kimi
    for prefix, display in (
        ("deepseek", "DeepSeek"),
        ("qwen", "Qwen"),
        ("glm", "GLM"),
        ("kimi", "Kimi"),
        ("minimax", "MiniMax"),
    ):
        if low.startswith(prefix):
            return display
    # 通用截断：去掉尾部日期戳 (-20250929)
    cleaned = re.sub(r"[-_]\d{8}$", "", raw)
    return cleaned if len(cleaned) <= 14 else cleaned[:13] + "…"


def format_elapsed_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_tool_duration(
    duration_ms: float | None,
    *,
    started_at: float = 0.0,
    running: bool = False,
    now: float | None = None,
) -> str:
    if duration_ms is None:
        if running and started_at > 0.0:
            cur = time.monotonic() if now is None else now
            duration_ms = max(0.0, (cur - started_at) * 1000.0)
        else:
            return ""
    secs = max(0.0, duration_ms / 1000.0)
    if secs < 10.0:
        return f"{secs:.1f}s"
    if secs < 60.0:
        return f"{int(round(secs))}s"
    minutes, rem = divmod(int(secs), 60)
    return f"{minutes}m {rem:02d}s"


_TOOL_CATEGORY_LABELS: dict[str, str] = {
    "read": "读取",
    "edit": "编辑",
    "search": "查找",
    "run": "命令",
    "agent": "代理",
    "web": "网页",
    "other": "工具",
}


def classify_tool_call(name: str) -> str:
    """将工具名归一到简洁语义分类，供图标、筛选与右列标签复用。"""
    low = canonical_tool_name(name or "").strip().lower()
    if not low:
        return "other"
    if low in {"read", "read_file", "read_image", "read_document_image", "validate_file", "view", "inspect", "cat", "open_file"}:
        return "read"
    if low in {"edit", "write", "write_file", "multi_edit", "apply_patch", "notebook_edit", "delete", "remove", "move", "rename", "patch"}:
        return "edit"
    if low in {"find", "grep", "grep_search", "glob", "search", "list_files", "list_dir", "ls", "code_search", "find_files"}:
        return "search"
    if low in {"run", "bash", "shell", "exec", "terminal", "command", "run_command", "cmd"}:
        return "run"
    if low in {"agent", "invoke_subagent", "subagent", "task"}:
        return "agent"
    if low in {"web_search", "search_web", "fetch", "web_fetch", "browser", "browse", "http"}:
        return "web"
    if "search" in low or "grep" in low or "glob" in low or "find" in low:
        return "search"
    if "read" in low or "view" in low:
        return "read"
    if "edit" in low or "write" in low or "patch" in low:
        return "edit"
    if "run" in low or "shell" in low or "bash" in low or "command" in low:
        return "run"
    if "agent" in low:
        return "agent"
    if "web" in low or "fetch" in low or "url" in low:
        return "web"
    return "other"


def tool_category_label(category: str) -> str:
    return _TOOL_CATEGORY_LABELS.get(category, "工具")


def _compact_parent_dir(path_str: str) -> str:
    norm = " ".join(path_str.strip().split()).replace("\\", "/").strip("/")
    parts = [p for p in norm.split("/") if p and p != "."]
    if len(parts) < 2:
        return ""
    parent = parts[-2]
    if len(parts) >= 3 and parent in {"src", "main", "test", "tests", "app", "pkg", "internal", "resources"}:
        parent = f"{parts[-3]}/{parent}"
    return parent if len(parent) <= 22 else "…" + parent[-21:]


def extract_tool_detail(name: str, arguments: Any) -> str:
    """提取补充上下文（父目录/完整路径/命令），用于区分重名文件与悬停详情。"""
    if not isinstance(arguments, dict) or not arguments:
        return ""
    for key in ("path", "file_path"):
        val = arguments.get(key)
        if isinstance(val, str) and val.strip():
            norm = " ".join(val.strip().split()).replace("\\", "/")
            if "/" in norm:
                return norm
    desc = arguments.get("description")
    cmd = arguments.get("command")
    if isinstance(desc, str) and desc.strip() and isinstance(cmd, str) and cmd.strip():
        flat_cmd = " ".join(cmd.strip().split())
        return flat_cmd if len(flat_cmd) <= 120 else flat_cmd[:119] + "…"
    url = arguments.get("url")
    if isinstance(url, str) and url.strip():
        flat_url = " ".join(url.strip().split())
        return flat_url if len(flat_url) <= 120 else flat_url[:119] + "…"
    return ""


def summarize_tool_args(name: str, arguments: Any) -> str:
    if not isinstance(arguments, dict) or not arguments:
        return ""
    for key in ("description", "path", "file_path", "pattern", "command", "query", "url", "name"):
        val = arguments.get(key)
        if isinstance(val, str) and val.strip():
            text = " ".join(val.strip().split())
            if key in ("path", "file_path") and ("/" in text or "\\" in text):
                text = text.replace("\\", "/").rsplit("/", 1)[-1]
            return text if len(text) <= 36 else text[:35] + "…"
    return ""


class _AsyncJob(QRunnable):
    """在 QThreadPool 里运行轻量只读 I/O（Git Diff / PlanStore），通过回调回传主线程。"""

    def __init__(self, fn: Callable[[threading.Event], Any], cancel: threading.Event, on_done: Callable[[Any], None]):
        super().__init__()
        self.setAutoDelete(True)
        self._fn = fn
        self._cancel = cancel
        self._on_done = on_done

    def run(self) -> None:
        if self._cancel.is_set():
            return
        try:
            result = self._fn(self._cancel)
        except Exception:
            log.debug("overview background job failed", exc_info=True)
            result = None
        if not self._cancel.is_set():
            try:
                self._on_done(result)
            except Exception:
                log.debug("overview job callback failed", exc_info=True)


class OverviewStore(QObject):
    """概览面板状态中枢：单向快照流、跨线程安全、会话严格隔离。"""

    changed = Signal()
    _wake = Signal()
    _diff_done = Signal(int, str, str, object)
    _plan_done = Signal(int, str, str, object)

    def __init__(self, window: Any):
        super().__init__(window)
        self.window = window
        self.snapshot = OverviewSnapshot()
        self._closed = False
        self._listeners: list[Callable[[], None]] = []
        self._diff_scope = "session"
        self._diff_scope_locked = False
        self._diff_cache: OrderedDict[tuple[str, str, str], DiffSummary] = OrderedDict()
        self._diff_cache_limit = 32
        self._diff_ticket = 0
        self._diff_cancel: threading.Event | None = None
        self._plan_ticket = 0
        self._plan_cancel: threading.Event | None = None
        self._plan_loaded_for: tuple[str, str] | None = None
        self._show_all_subagents = False
        self._bound_task_manager: Any = None
        self._task_manager_unsub: Callable[[], None] | None = None
        self._last_sig: Any = None
        self._session_changes_cache: dict = {}
        self._artifact_sig: Any = None
        self._artifact_cache: tuple[ArtifactItem, ...] = ()
        self._artifact_lru: OrderedDict[Any, tuple[ArtifactItem, ...]] = OrderedDict()
        self._hist_tools_sig: Any = None
        self._hist_tools_cache: tuple[ToolCallItem, ...] = ()
        self._hist_tools_lru: OrderedDict[Any, tuple[ToolCallItem, ...]] = OrderedDict()
        self._hist_subagent_sig: Any = None
        self._hist_subagent_cache: tuple[SubagentItem, ...] = ()
        self._hist_subagent_snaps: dict[str, Any] = {}
        self._hist_subagent_lru: OrderedDict[Any, tuple[tuple[SubagentItem, ...], dict[str, Any]]] = OrderedDict()
        self._hist_turn_sig: Any = None
        self._hist_turn_cache: tuple[bool, float, str] = (False, 0.0, "")
        self._hist_turn_lru: OrderedDict[Any, tuple[bool, float, str]] = OrderedDict()
        self._ext_mcp_lru: OrderedDict[Any, tuple[int, int]] = OrderedDict()
        self._ext_summary_key: Any = None
        self._ext_summary_at: float = 0.0
        self._ext_summary_cache: ExtensionSummary | None = None
        self._last_non_tick_sig: Any = None
        self._last_change_tick_only: bool = False
        self._last_change_session_switch: bool = False
        self._last_change_turn_started: bool = False
        self._is_panel_open: Callable[[], bool] | None = None
        self._busy_fallback_started: float | None = None
        self._stage_text: str = ""
        self._stage_started_at: float = 0.0
        self._live_retry_pending: dict[tuple[str, str], list[str]] = {}

        if not hasattr(window, "_overview_tool_calls"):
            window._overview_tool_calls = []
        if not hasattr(window, "_overview_plan"):
            window._overview_plan = None
        if not hasattr(window, "_overview_last_elapsed_sec"):
            window._overview_last_elapsed_sec = 0.0

        self._wake.connect(self._schedule_coalesce, Qt.ConnectionType.QueuedConnection)
        self._diff_done.connect(self._on_diff_done, Qt.ConnectionType.QueuedConnection)
        self._plan_done.connect(self._on_plan_done, Qt.ConnectionType.QueuedConnection)

        # 50ms 合并高频通知（工具事件流、子智能体 token 刷新、后台任务日志唤醒）
        self._coalesce = QTimer(self)
        self._coalesce.setSingleShot(True)
        self._coalesce.setInterval(50)
        self._coalesce.timeout.connect(self.refresh)

        # 350ms 防抖刷新工作区 Diff，避免连续多文件写入反复跑 git diff
        self._diff_debounce = QTimer(self)
        self._diff_debounce.setSingleShot(True)
        self._diff_debounce.setInterval(350)
        self._diff_debounce.timeout.connect(self._run_diff_job)

        # 1s 活跃态计时器：仅在有运行中工作时开启，全空闲彻底停表
        self._ticker = QTimer(self)
        self._ticker.setInterval(1000)
        self._ticker.timeout.connect(self._on_tick)

        bg_board = getattr(window, "background_board", None)
        if bg_board is not None:
            bg_board.add_listener(self._schedule_coalesce)

        self._bind_task_manager()
        self.refresh()

    # ── 订阅管理 ──────────────────────────────────────────────────

    def add_listener(self, callback: Callable[[], None]) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[], None]) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def _on_backend_change(self) -> None:
        if not self._closed:
            self._wake.emit()

    def _schedule_coalesce(self) -> None:
        if self._closed:
            return
        if not self._coalesce.isActive():
            self._coalesce.start()

    def _bind_task_manager(self) -> None:
        backend = getattr(self.window, "project_backend", None)
        manager = getattr(backend, "tasks", None) if backend is not None else None
        if manager is self._bound_task_manager:
            return
        if self._task_manager_unsub is not None:
            try:
                self._task_manager_unsub()
            except Exception:
                log.debug("取消订阅后台任务状态失败", exc_info=True)
            self._task_manager_unsub = None
        self._bound_task_manager = manager
        if manager is not None and hasattr(manager, "subscribe_change"):
            self._task_manager_unsub = manager.subscribe_change(self._on_backend_change)

    # ── 外部事件入口（均在 GUI 主线程调用） ────────────────────────

    def on_turn_started(self) -> None:
        """新一轮对话开始：清空本轮工具时间线并启动实时刷表。"""
        self.window._overview_tool_calls = []
        self.window._overview_last_elapsed_sec = 0.0
        self._busy_fallback_started = None
        self._stage_text = ""
        self._stage_started_at = 0.0
        self._live_retry_pending.clear()
        self._bind_task_manager()
        self.refresh(force=True, use_cache=True, from_turn_start=True)

    @staticmethod
    def _retry_key(name: str, arguments: Any) -> tuple[str, str]:
        return (
            canonical_tool_name(name),
            json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str),
        )

    def on_tool_event(self, event: ToolEvent) -> None:
        """将 Agent 发来的 ToolEvent 投影进本轮工具调用时间线。"""
        items: list[ToolCallItem] = list(getattr(self.window, "_overview_tool_calls", []) or [])
        if not items:
            self._live_retry_pending.clear()
        tool_id = str(event.tool_id or "")
        name = str(event.name or "")
        if not tool_id:
            return
        idx = next((i for i, item in enumerate(items) if item.tool_id == tool_id), -1)
        existing = items[idx] if idx >= 0 else None

        if event.phase == ToolPhase.END:
            res = event.result
            is_err = bool(getattr(res, "is_error", False)) if res is not None else False
            code = str(getattr(res, "code", "") or "") if res is not None else ""
            exec_status = str(getattr(event, "execution_status", "") or "")
            key = self._retry_key(name, event.arguments)
            if event.approval_status == "denied":
                status = "denied"
            elif is_err:
                state = failure_state(True, code, exec_status, tool_name=name)
                status = "notice" if state == "notice" else "error"
                if (key[0] == "run" and code == "nonzero_exit") or (state == "notice" and exec_status == "failed"):
                    self._live_retry_pending.setdefault(key, []).append(tool_id)
            else:
                status = "ok"
                if (not code or code == "ok") and key in self._live_retry_pending:
                    resolved = set(self._live_retry_pending.pop(key))
                    for pos, prev in enumerate(items):
                        if prev.tool_id in resolved and prev.status == "error":
                            items[pos] = replace(prev, status="notice")
            started = event.started_at or (existing.started_at if existing is not None else 0.0)
            dur = event.duration_ms
            if dur is None and started > 0.0:
                dur = round(max(0.0, (time.monotonic() - started) * 1000.0), 3)
            summary = (existing.summary if existing is not None and existing.summary else "") or summarize_tool_args(name, event.arguments)
            detail = (existing.detail if existing is not None and existing.detail else "") or extract_tool_detail(name, event.arguments)
            updated = ToolCallItem(
                tool_id=tool_id,
                name=name or (existing.name if existing is not None else ""),
                summary=summary,
                status=status,
                started_at=started,
                duration_ms=dur,
                detail=detail,
            )
            if idx >= 0:
                items[idx] = updated
            else:
                items.append(updated)
            if name in DIFF_TRIGGER_TOOLS:
                self.request_diff_refresh()
            if name in EXTENSION_TRIGGER_TOOLS:
                self._schedule_coalesce()
        else:
            # REQUESTED 或 START
            started = (
                event.started_at
                if event.started_at > 0.0
                else (existing.started_at if existing is not None and existing.started_at > 0.0
                      else (time.monotonic() if event.phase == ToolPhase.START else 0.0))
            )
            summary = summarize_tool_args(name, event.arguments) or (existing.summary if existing is not None else "")
            detail = extract_tool_detail(name, event.arguments) or (existing.detail if existing is not None else "")
            status = "denied" if event.approval_status == "denied" else "running"
            updated = ToolCallItem(
                tool_id=tool_id,
                name=name or (existing.name if existing is not None else ""),
                summary=summary,
                status=status,
                started_at=started,
                duration_ms=existing.duration_ms if existing is not None else None,
                detail=detail,
            )
            if idx >= 0:
                items[idx] = updated
            else:
                items.append(updated)

        self.window._overview_tool_calls = items
        self._schedule_coalesce()

    def on_plan_updated(self, plan_doc: PlanDoc | None) -> None:
        self.window._overview_plan = plan_doc
        self._plan_loaded_for = self._current_key()
        self._schedule_coalesce()

    def on_stage_changed(self) -> None:
        self._schedule_coalesce()

    def on_turn_state_sync(self) -> None:
        self._bind_task_manager()
        self._schedule_coalesce()

    def on_turn_finished(self) -> None:
        turn_started = getattr(self.window, "_turn_started", None)
        now = time.monotonic()
        end_time = getattr(self.window, "_turn_finished", None)
        effective_end = float(end_time) if isinstance(end_time, (int, float)) else now
        if isinstance(turn_started, (int, float)) and turn_started > 0:
            self.window._overview_last_elapsed_sec = max(0.0, effective_end - float(turn_started))
        raw_tools = list(getattr(self.window, "_overview_tool_calls", ()) or ())
        if raw_tools:
            stopped = bool(getattr(self.window, "_stopped", False))
            terminal_status = "stopped" if stopped else "error"
            updated_tools = []
            changed_tools = False
            for item in raw_tools:
                if item.status == "running":
                    dur = item.duration_ms
                    if dur is None and item.started_at > 0.0:
                        dur = max(0, int((effective_end - item.started_at) * 1000))
                    updated_tools.append(ToolCallItem(
                        tool_id=item.tool_id,
                        name=item.name,
                        summary=item.summary,
                        status=terminal_status,
                        started_at=item.started_at,
                        duration_ms=dur,
                        detail=item.detail,
                    ))
                    changed_tools = True
                else:
                    updated_tools.append(item)
            if changed_tools:
                self.window._overview_tool_calls = updated_tools
        if self._is_panel_open is None or self._is_panel_open():
            self.request_diff_refresh()
        self.refresh(force=True)

    def on_extensions_changed(self) -> None:
        self._ext_summary_cache = None
        self._schedule_coalesce()

    def on_session_changed(self, *, refresh_diff: bool = True) -> None:
        """项目或会话切换时即时重置冷态数据，避免跨会话串台或 700ms 延迟。"""
        self._busy_fallback_started = None
        self._stage_text = ""
        self._stage_started_at = 0.0
        self._bind_task_manager()
        bg_board = getattr(self.window, "background_board", None)
        if bg_board is not None:
            try:
                bg_board.refresh()
            except Exception:
                log.debug("刷新后台任务面板失败", exc_info=True)
        key = self._current_key()
        self._sync_scope_from_workspace()
        if getattr(self.window, "_overview_plan", None) is None and self._plan_loaded_for != key:
            self._load_plan_async(*key)
        if refresh_diff and (self._is_panel_open is None or self._is_panel_open()):
            self.request_diff_refresh()
        self.refresh(force=True, session_switch=True)

    def ingest_workspace_changes(self, scope: str, rows: list[tuple] | tuple[tuple, ...]) -> None:
        """复用 FileWorkspace 已经算好的变更行，避免重复跑 git diff。"""
        if scope not in ("session", "git"):
            return
        project, session_id = self._current_key()
        if not project:
            return
        added = sum(int(row[1]) for row in rows if len(row) >= 3)
        removed = sum(int(row[2]) for row in rows if len(row) >= 3)
        summary = DiffSummary(
            added=added,
            removed=removed,
            file_count=len(rows),
            scope=scope,
            loading=False,
            available=True,
        )
        cache_key = (project, session_id, scope)
        self._store_diff_cache(cache_key, summary)
        if scope == self._diff_scope:
            self._schedule_coalesce()

    def _store_diff_cache(self, cache_key: tuple[str, str, str], summary: DiffSummary) -> None:
        self._diff_cache[cache_key] = summary
        self._diff_cache.move_to_end(cache_key)
        while len(self._diff_cache) > self._diff_cache_limit:
            self._diff_cache.popitem(last=False)

    def set_diff_scope(self, scope: str) -> None:
        if scope not in ("session", "git"):
            return
        self._diff_scope_locked = True
        if scope == self._diff_scope:
            self.request_diff_refresh(immediate=True)
            return
        self._diff_scope = scope
        fw = getattr(self.window, "file_workspace", None)
        if fw is not None and hasattr(fw, "set_change_scope") and getattr(fw, "_change_scope", None) != scope:
            try:
                fw.set_change_scope(scope)
            except Exception:
                log.debug("同步工作区变更范围失败", exc_info=True)
        self.request_diff_refresh(immediate=True)
        self.refresh(force=True)

    def set_show_all_subagents(self, show_all: bool) -> None:
        flag = bool(show_all)
        if self._show_all_subagents != flag:
            self._show_all_subagents = flag
            self.refresh(force=True)

    def request_diff_refresh(self, *, immediate: bool = False) -> None:
        if self._closed:
            return
        project, _ = self._current_key()
        if not project:
            return
        if immediate:
            self._diff_debounce.stop()
            self._run_diff_job()
        else:
            self._diff_debounce.start()

    # ── 动作 ──────────────────────────────────────────────────────

    def stop_subagent(self, task_id: str) -> bool:
        """在 worker_loop 线程安全取消指定子智能体（兼容后台与前台内联）。"""
        backend = getattr(self.window, "project_backend", None)
        manager = getattr(backend, "tasks", None) if backend is not None else None
        loop_getter = getattr(self.window, "worker_loop", None)
        if manager is None or not callable(loop_getter):
            return False
        loop = loop_getter()
        if loop is None or loop.is_closed():
            return False
        try:
            asyncio.run_coroutine_threadsafe(manager.stop(task_id), loop)
            return True
        except RuntimeError:
            return False

    def subagent_snapshot(self, task_id: str):
        """线程安全获取单个子智能体的最新完整只读快照（供详情页使用）。"""
        self._bind_task_manager()
        if self._bound_task_manager is not None and hasattr(self._bound_task_manager, "snapshot"):
            snap = self._bound_task_manager.snapshot(task_id)
            if snap is not None:
                return snap
        return self._hist_subagent_snaps.get(task_id)

    # ── 异步冷加载（Diff / PlanStore） ─────────────────────────────

    def _sync_scope_from_workspace(self) -> None:
        fw = getattr(self.window, "file_workspace", None)
        if fw is None:
            return
        controller = getattr(self.window, "session_controller", None)
        if controller is not None:
            expected = (Path(self.window.project).resolve(), controller.runtime.session_id, controller.generation)
            if getattr(fw, "_context", None) != expected:
                self._diff_scope = "session"
                return
        ws_scope = getattr(fw, "_change_scope", "")
        if ws_scope in ("session", "git"):
            self._diff_scope = ws_scope

    def _run_diff_job(self) -> None:
        if self._closed:
            return
        project, session_id = self._current_key()
        if not project:
            return
        self._sync_scope_from_workspace()
        scope = self._diff_scope
        if self._diff_cancel is not None:
            self._diff_cancel.set()
        cancel = threading.Event()
        self._diff_cancel = cancel
        self._diff_ticket += 1
        ticket = self._diff_ticket
        cache_key = (project, session_id, scope)
        existing = self._diff_cache.get(cache_key)
        if existing is None:
            self._diff_cache[cache_key] = DiffSummary(scope=scope, loading=True, available=False)
        else:
            self._diff_cache[cache_key] = replace(existing, loading=True)

        def work(ev: threading.Event):
            effective_scope = scope
            if scope == "git":
                rows, _omitted = git_uncommitted_changes(project, ev)
            else:
                rows, _omitted = session_changes(project, session_id, ev, self._session_changes_cache)
                # 未手动锁死口径且本会话尚无编辑记录时，自动回退读取真实 Git 未提交变更
                if not rows and not self._diff_scope_locked and not ev.is_set():
                    git_rows, _git_omitted = git_uncommitted_changes(project, ev)
                    if git_rows:
                        rows = git_rows
                        effective_scope = "git"
            added = sum(int(row[1]) for row in rows if len(row) >= 3)
            removed = sum(int(row[2]) for row in rows if len(row) >= 3)
            return DiffSummary(
                added=added,
                removed=removed,
                file_count=len(rows),
                scope=effective_scope,
                loading=False,
                available=True,
            )

        sig = f"{project}|{session_id}"
        job = _AsyncJob(work, cancel, lambda res, t=ticket, sc=scope, s=sig: self._diff_done.emit(t, sc, s, res))
        QThreadPool.globalInstance().start(job)

    def _on_diff_done(self, ticket: int, scope: str, sig: str, result: Any) -> None:
        if self._closed or ticket != self._diff_ticket:
            return
        project, session_id = self._current_key()
        if f"{project}|{session_id}" != sig:
            return
        cache_key = (project, session_id, scope)
        if isinstance(result, DiffSummary):
            self._store_diff_cache(cache_key, result)
        else:
            self._store_diff_cache(cache_key, DiffSummary(scope=scope, loading=False, available=False))
        self._schedule_coalesce()

    def _load_plan_async(self, project: str, session_id: str) -> None:
        if self._closed or not project or not session_id:
            return
        if self._plan_cancel is not None:
            self._plan_cancel.set()
        cancel = threading.Event()
        self._plan_cancel = cancel
        self._plan_ticket += 1
        ticket = self._plan_ticket

        def work(_ev: threading.Event):
            try:
                return PlanStore(project, session_id).load()
            except Exception:
                return None

        job = _AsyncJob(
            work,
            cancel,
            lambda doc, t=ticket, p=project, sid=session_id: self._plan_done.emit(t, p, sid, doc),
        )
        QThreadPool.globalInstance().start(job)

    def _on_plan_done(self, ticket: int, project: str, session_id: str, doc: Any) -> None:
        if self._closed or ticket != self._plan_ticket:
            return
        if self._current_key() != (project, session_id):
            return
        self._plan_loaded_for = (project, session_id)
        if getattr(self.window, "_overview_plan", None) is None and isinstance(doc, PlanDoc):
            self.window._overview_plan = doc
            self._schedule_coalesce()

    # ── 快照组装与分发 ────────────────────────────────────────────

    def _current_key(self) -> tuple[str, str]:
        project = str(getattr(self.window, "project", "") or "")
        session_id = str(getattr(self.window, "session_id", "") or "")
        return project, session_id

    def _collect_extensions(self, project: str, *, from_tick: bool = False, use_cache: bool = False) -> ExtensionSummary:
        from pathlib import Path
        from codepulse.config import user_config_path
        from codepulse.mcp import trust as mcp_trust

        live_raw = getattr(self.window, "mcp_summary", None) or {}
        live_sig = tuple(sorted((str(k), str(v)) for k, v in dict(live_raw).items()))
        active_obj = getattr(self.window, "active_skills", None)
        active_skills = 0
        try:
            if active_obj is not None and hasattr(active_obj, "names"):
                active_skills = len(active_obj.names())
        except Exception:
            log.debug("统计已激活 Skill 数失败", exc_info=True)
        user_cfg = getattr(self.window, "user_config_path", None)
        trust_cfg = getattr(self.window, "mcp_trust_path", None)
        stamps = []
        for path in (
            Path(project) / ".codepulse.yaml" if project else None,
            Path(project) / ".codepulse" / "config.yaml" if project else None,
            user_config_path(user_cfg),
            Path(trust_cfg) if trust_cfg is not None else mcp_trust.DEFAULT_TRUST_PATH,
        ):
            if path is None:
                stamps.append(None)
                continue
            try:
                st = path.stat()
                stamps.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamps.append(None)
        stamps_key = tuple(stamps)
        catalog_obj = getattr(self.window, "skills_catalog", None)
        total_skills = 0
        try:
            if catalog_obj is not None and hasattr(catalog_obj, "names"):
                total_skills = len(catalog_obj.names())
        except Exception:
            log.debug("统计 Skill 目录总数失败", exc_info=True)

        enabled_plugins = 0
        total_plugins = 0
        try:
            from codepulse.desktop.plugins.registry import list_plugins
            plugins = list_plugins()
            total_plugins = len(plugins)
            enabled_plugins = sum(1 for plugin in plugins if plugin.is_enabled(self.window))
        except Exception:
            log.debug("统计插件数失败", exc_info=True)

        tick_key = (
            project,
            str(user_cfg) if user_cfg is not None else None,
            str(trust_cfg) if trust_cfg is not None else None,
            live_sig,
            active_skills,
            total_skills,
            enabled_plugins,
            total_plugins,
            stamps_key,
        )
        now_mono = time.monotonic()
        if (
            (from_tick or use_cache)
            and self._ext_summary_cache is not None
            and self._ext_summary_key == tick_key
            and (now_mono - self._ext_summary_at) < 5.0
        ):
            return self._ext_summary_cache

        ext_key = (
            project,
            str(user_cfg) if user_cfg is not None else None,
            str(trust_cfg) if trust_cfg is not None else None,
            stamps_key,
            live_sig,
        )
        cached_ext = self._ext_mcp_lru.get(ext_key)
        if cached_ext is not None:
            self._ext_mcp_lru.move_to_end(ext_key)
            mcp_connected, mcp_total = cached_ext
        else:
            mcp_connected = 0
            mcp_total = 0
            try:
                from codepulse.desktop.settings.desktop_mcp import mcp_server_rows
                live = dict(live_raw)
                rows = mcp_server_rows(
                    project,
                    user_config=user_cfg,
                    trust_path=trust_cfg,
                    live=live,
                )
                mcp_total = len(rows)
                mcp_connected = sum(
                    1 for row in rows
                    if row.get("enabled") and (row.get("tone") == "positive" or row.get("name") in live)
                )
            except Exception:
                log.debug("统计 MCP 连接状态失败", exc_info=True)
            self._ext_mcp_lru[ext_key] = (mcp_connected, mcp_total)
            self._ext_mcp_lru.move_to_end(ext_key)
            while len(self._ext_mcp_lru) > 8:
                self._ext_mcp_lru.popitem(last=False)

        summary = ExtensionSummary(
            mcp_connected=mcp_connected,
            mcp_total=mcp_total,
            active_skills=active_skills,
            total_skills=total_skills,
            enabled_plugins=enabled_plugins,
            total_plugins=total_plugins,
        )
        self._ext_summary_key = tick_key
        self._ext_summary_at = now_mono
        self._ext_summary_cache = summary
        return summary

    def _collect_history_subagents(
        self,
        session_id: str,
        existing_ids: set[str],
        existing_keys: set[tuple[str, str]] | None = None,
    ) -> tuple[SubagentItem, ...]:
        """从最近一轮历史会话记录还原已结束的内联/历史子智能体调用（实时或磁盘快照优先）。"""
        showing_chat = bool(getattr(self.window, "showing_chat", False))
        conv = getattr(self.window, "conversation", None)
        history = getattr(conv, "history", None) if conv is not None else None
        if not history or (not session_id and not showing_chat):
            self._hist_subagent_sig = None
            self._hist_subagent_cache = ()
            self._hist_subagent_snaps = {}
            return ()

        last_msg = history[-1]
        norm_existing_keys = tuple(sorted(existing_keys or ()))
        sig = (
            session_id,
            id(conv),
            id(history),
            len(history),
            id(last_msg),
            len(getattr(last_msg, "tool_uses", ()) or ()),
            len(getattr(last_msg, "tool_results", ()) or ()),
            tuple(sorted(existing_ids)),
            norm_existing_keys,
        )
        if sig == self._hist_subagent_sig:
            return self._hist_subagent_cache
        if self._hist_subagent_sig is not None and sig in self._hist_subagent_lru:
            cached_items, cached_snaps = self._hist_subagent_lru[sig]
            self._hist_subagent_lru.move_to_end(sig)
            self._hist_subagent_sig = sig
            self._hist_subagent_cache = cached_items
            self._hist_subagent_snaps = cached_snaps
            return self._hist_subagent_cache

        start = 0
        for idx in range(len(history) - 1, -1, -1):
            msg = history[idx]
            if getattr(msg, "role", "") == "user" and not getattr(msg, "tool_results", None):
                start = idx + 1
                break

        recent_history = history[start:]
        if not recent_history:
            self._hist_subagent_sig = sig
            self._hist_subagent_cache = ()
            self._hist_subagent_snaps = {}
            return ()

        res_map: dict[str, tuple[bool, str]] = {}
        for msg in recent_history:
            for res in getattr(msg, "tool_results", None) or ():
                tid = str(getattr(res, "tool_use_id", "") or "")
                if tid:
                    raw = getattr(res, "content", "")
                    res_map[tid] = (bool(getattr(res, "is_error", False)), raw if isinstance(raw, str) else str(raw or ""))

        from codepulse.task.manager import SubagentSnapshot

        items: list[SubagentItem] = []
        snaps: dict[str, SubagentSnapshot] = {}
        seen_ids = set(existing_ids)
        seen_keys: set[tuple[str, str]] = set(existing_keys or ())
        for msg_idx in range(len(recent_history) - 1, -1, -1):
            msg = recent_history[msg_idx]
            calls = getattr(msg, "tool_uses", None) or getattr(msg, "tool_calls", None) or ()
            for call_idx in range(len(calls) - 1, -1, -1):
                call = calls[call_idx]
                call_id = str(getattr(call, "tool_use_id", "") or getattr(call, "id", "") or "")
                canon = canonical_tool_name(str(getattr(call, "name", "") or "")).lower()
                if canon not in ("agent", "invoke_subagent", "subagent"):
                    continue
                args = getattr(call, "input", None)
                if args is None:
                    args = getattr(call, "arguments", None)
                if not isinstance(args, dict):
                    args = {}
                is_err, raw_res = res_map.get(call_id, (False, ""))
                parsed = {}
                if raw_res.startswith("{"):
                    try:
                        obj = json.loads(raw_res)
                        if isinstance(obj, dict):
                            parsed = obj
                    except (ValueError, TypeError):
                        pass
                task_id = str(parsed.get("task_id") or "")
                if task_id and task_id in seen_ids:
                    continue
                item_id = f"hist_sub:{task_id}" if task_id else (f"hist_sub:{call_id}" if call_id else f"hist_sub:{len(items)}")
                role = str(args.get("subagent_type") or args.get("role") or "")
                title = str(args.get("description") or args.get("name") or role or "子智能体").strip()
                if not title:
                    title = "子智能体"
                dedup_key = (role or "Subagent", title)
                if item_id in seen_ids or dedup_key in seen_keys:
                    continue
                if task_id:
                    seen_ids.add(task_id)
                seen_ids.add(item_id)
                seen_keys.add(dedup_key)

                prompt = str(args.get("prompt") or "")
                model_full = str(args.get("model") or "")
                status = "failed" if is_err else "completed"
                snaps[item_id] = SubagentSnapshot(
                    id=item_id,
                    name=str(args.get("name") or ""),
                    subagent_type=role,
                    description=title,
                    task=prompt,
                    status=status,
                    model_name=model_full,
                    context_used=0,
                    context_window=0,
                    input_tokens=0,
                    output_tokens=0,
                    cache_read=0,
                    cache_write=0,
                    tool_count=0,
                    last_activity="",
                    start_time=0.0,
                    end_time=0.0,
                    session_id=session_id,
                    is_inline=not bool(args.get("run_in_background")),
                    result="" if is_err else raw_res,
                    error=raw_res if is_err else "",
                    cancellable=False,
                )
                items.append(SubagentItem(
                    id=item_id,
                    title=title,
                    role=role or "Subagent",
                    status=status,
                    running=False,
                    context_pct=None,
                    model_label=format_short_model_name(model_full),
                    model_full=model_full,
                    tool_count=0,
                    last_activity="",
                    elapsed_sec=0.0,
                    is_inline=not bool(args.get("run_in_background")),
                    cancellable=False,
                    session_id=session_id,
                ))

        items.reverse()
        self._hist_subagent_sig = sig
        self._hist_subagent_cache = tuple(items)
        self._hist_subagent_snaps = snaps
        self._hist_subagent_lru[sig] = (self._hist_subagent_cache, self._hist_subagent_snaps)
        self._hist_subagent_lru.move_to_end(sig)
        while len(self._hist_subagent_lru) > 8:
            self._hist_subagent_lru.popitem(last=False)
        return self._hist_subagent_cache

    def _collect_subagents(self, session_id: str, now: float) -> tuple[tuple[SubagentItem, ...], int]:
        self._bind_task_manager()
        manager = self._bound_task_manager
        raw_snaps: tuple[Any, ...] = ()
        if manager is not None and hasattr(manager, "snapshots"):
            try:
                if self._show_all_subagents:
                    raw_snaps = manager.snapshots(session_id=None)
                elif session_id:
                    raw_snaps = manager.snapshots(session_id=session_id, include_unscoped=False)
                else:
                    # 尚未建立会话（欢迎页）绝不把磁盘恢复的历史旧任务倒进来，仅保留内存中未归属的正在运行任务
                    raw_snaps = tuple(
                        s for s in manager.snapshots(session_id=None)
                        if not s.session_id and s.running
                    )
            except Exception:
                raw_snaps = ()
        items: list[SubagentItem] = []
        running_count = 0
        seen_ids: set[str] = set()
        for snap in raw_snaps:
            seen_ids.add(snap.id)
            if snap.running:
                running_count += 1
            items.append(SubagentItem(
                id=snap.id,
                title=snap.display_title,
                role=snap.subagent_type or ("Fork" if not snap.subagent_type and not snap.name else ""),
                status=snap.status,
                running=snap.running,
                context_pct=snap.context_pct,
                model_label=format_short_model_name(snap.model_name),
                model_full=snap.model_name,
                tool_count=snap.tool_count,
                last_activity=snap.last_activity,
                elapsed_sec=snap.duration(now),
                is_inline=snap.is_inline,
                cancellable=snap.cancellable,
                session_id=snap.session_id,
            ))
        seen_keys = {(item.role or "Subagent", item.title) for item in items}
        items.extend(self._collect_history_subagents(session_id, seen_ids, seen_keys))
        # 运行中的排在前面，其余保持出现/倒序排列
        items.sort(key=lambda item: (0 if item.running else 1, -item.elapsed_sec if item.running else 0))
        return tuple(items), running_count

    def _collect_artifacts(self, project: str) -> tuple[ArtifactItem, ...]:
        conv = getattr(self.window, "conversation", None)
        history = getattr(conv, "history", None) if conv is not None else None
        if not project or not history:
            self._artifact_sig = None
            self._artifact_cache = ()
            return ()
        tail_count = sum(len(getattr(m, "tool_results", ()) or ()) for m in history[-2:])
        sig = (project, id(conv), id(history), len(history), tail_count)
        records_cache = getattr(self, "_artifact_records_lru", None)
        if records_cache is None:
            from collections import OrderedDict
            records_cache = OrderedDict()
            self._artifact_records_lru = records_cache
        try:
            from pathlib import Path
            from codepulse.artifacts import history_artifact_records, resolve_artifact_source
            root = Path(project).resolve()
            records = records_cache.get(sig)
            if records is None:
                records = tuple(history_artifact_records(history, root))
                records_cache[sig] = records
                records_cache.move_to_end(sig)
                while len(records_cache) > 8:
                    records_cache.popitem(last=False)
            else:
                records_cache.move_to_end(sig)
            resolved_records = []
            stamps = []
            for rec in records:
                path_obj = Path(rec.path)
                effective, _is_snapshot = resolve_artifact_source(path_obj, rec.snapshot)
                resolved_records.append((path_obj, effective))
                try:
                    st = effective.stat()
                    stamps.append((str(effective), st.st_mtime_ns, st.st_size))
                except OSError:
                    stamps.append(None)
            full_sig = (sig, tuple(stamps))
            if full_sig == self._artifact_sig:
                return self._artifact_cache
            if self._artifact_sig is not None and full_sig in self._artifact_lru:
                self._artifact_lru.move_to_end(full_sig)
                self._artifact_sig = full_sig
                self._artifact_cache = self._artifact_lru[full_sig]
                return self._artifact_cache
            items = []
            for path_obj, effective in resolved_records:
                if not effective.is_file():
                    continue
                try:
                    rel = path_obj.resolve().relative_to(root).as_posix()
                except (OSError, ValueError):
                    rel = path_obj.name
                items.append(ArtifactItem(path=str(effective), name=path_obj.name, rel_path=rel))
            self._artifact_sig = full_sig
            self._artifact_cache = tuple(items)
            self._artifact_lru[full_sig] = self._artifact_cache
            self._artifact_lru.move_to_end(full_sig)
            while len(self._artifact_lru) > 8:
                self._artifact_lru.popitem(last=False)
        except Exception:
            self._artifact_sig = sig
            self._artifact_cache = ()
        return self._artifact_cache

    def _collect_history_tools(self) -> tuple[ToolCallItem, ...]:
        """打开历史会话时，从 conversation.history 最后一轮还原真实工具调用记录。"""
        conv = getattr(self.window, "conversation", None)
        history = getattr(conv, "history", None) if conv is not None else None
        if not history:
            self._hist_tools_sig = None
            self._hist_tools_cache = ()
            return ()
        sig = (id(conv), id(history), len(history), id(history[-1]))
        if sig == self._hist_tools_sig:
            return self._hist_tools_cache
        if self._hist_tools_sig is not None and sig in self._hist_tools_lru:
            self._hist_tools_lru.move_to_end(sig)
            self._hist_tools_sig = sig
            self._hist_tools_cache = self._hist_tools_lru[sig]
            return self._hist_tools_cache
        # 找到最后一条真实用户消息之后的全部工具调用
        start = 0
        for idx in range(len(history) - 1, -1, -1):
            if getattr(history[idx], "role", "") == "user" and not getattr(history[idx], "tool_results", None):
                start = idx + 1
                break
        res_map: dict[str, tuple[bool, str, str]] = {}
        for msg in history[start:]:
            for res in getattr(msg, "tool_results", None) or ():
                tid = str(getattr(res, "tool_use_id", "") or "")
                if not tid:
                    continue
                is_err = bool(getattr(res, "is_error", False))
                code = ""
                raw = getattr(res, "content", "")
                if isinstance(raw, str) and raw.startswith("{"):
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            code = str(parsed.get("code", "") or "")
                    except (ValueError, TypeError):
                        pass
                if not code and not is_err:
                    code = "ok"
                exec_status = str(getattr(res, "execution_status", "") or "")
                res_map[tid] = (is_err, code, exec_status)
        attempts = []
        raw_calls = []
        for msg in history[start:]:
            calls = getattr(msg, "tool_uses", None) or getattr(msg, "tool_calls", None) or ()
            for call in calls:
                tid = str(getattr(call, "tool_use_id", "") or getattr(call, "id", "") or "")
                name = str(getattr(call, "name", "") or "")
                if not name:
                    continue
                args = getattr(call, "input", None)
                if args is None:
                    args = getattr(call, "arguments", None)
                entry = res_map.get(tid)
                result_obj = SimpleNamespace(is_error=entry[0], code=entry[1]) if entry is not None else None
                exec_status = entry[2] if entry is not None else ""
                attempts.append(SimpleNamespace(
                    tool_id=tid or f"hist_{len(attempts)}",
                    name=name,
                    arguments=args if isinstance(args, dict) else {},
                    result=result_obj,
                    execution_status=exec_status,
                ))
                raw_calls.append((tid, name, args, entry))
        recovered = recovered_tool_failures(attempts)
        resolved_runs = resolved_nonzero_run_retries(attempts)
        items: list[ToolCallItem] = []
        for idx, (tid, name, args, entry) in enumerate(raw_calls):
            item_id = tid or f"hist_{idx}"
            if entry is not None and entry[0]:
                is_err, code, exec_status = entry
                if (item_id in recovered or item_id in resolved_runs
                        or failure_state(True, code, exec_status, tool_name=name) == "notice"):
                    status = "notice"
                else:
                    status = "error"
            else:
                status = "ok"
            items.append(ToolCallItem(
                tool_id=item_id,
                name=name,
                summary=summarize_tool_args(name, args),
                status=status,
                started_at=0.0,
                duration_ms=None,
                detail=extract_tool_detail(name, args),
            ))
        self._hist_tools_sig = sig
        self._hist_tools_cache = tuple(items)
        self._hist_tools_lru[sig] = self._hist_tools_cache
        self._hist_tools_lru.move_to_end(sig)
        while len(self._hist_tools_lru) > 8:
            self._hist_tools_lru.popitem(last=False)
        return self._hist_tools_cache

    def _collect_history_turn_meta(self) -> tuple[bool, float, str]:
        """从 conversation.history 还原最近一轮真实完成态与起止耗时（created_at 差值）。"""
        conv = getattr(self.window, "conversation", None)
        history = getattr(conv, "history", None) if conv is not None else None
        if not history:
            self._hist_turn_sig = None
            self._hist_turn_cache = (False, 0.0, "")
            return self._hist_turn_cache
        from codepulse.agent.contracts import CANCELLED_NOTICE, ERROR_NOTICE
        from codepulse.verification import display_outcome

        last_msg = history[-1]
        is_busy = bool(getattr(self.window, "busy", False))
        win_stopped = bool(getattr(self.window, "_stopped", False)) if not is_busy else False
        win_error = str(getattr(self.window, "_last_error", "") or "") if not is_busy else ""
        last_report = getattr(last_msg, "completion_report", None)
        report_status = str(last_report.get("status", "")) if isinstance(last_report, dict) else ""
        sig = (
            id(conv), id(history), len(history), id(last_msg),
            getattr(last_msg, "turn_status", ""), getattr(last_msg, "created_at", None),
            report_status, win_stopped, bool(win_error),
        )
        if sig == self._hist_turn_sig:
            return self._hist_turn_cache
        if self._hist_turn_sig is not None and sig in self._hist_turn_lru:
            self._hist_turn_lru.move_to_end(sig)
            self._hist_turn_sig = sig
            self._hist_turn_cache = self._hist_turn_lru[sig]
            return self._hist_turn_cache

        turn_started: float | None = None
        turn_ended: float | None = None
        has_assistant = False
        last_status = ""
        # 从尾部回溯到最后一条非工具结果的用户消息，统计该轮耗时与终态
        start_idx = 0
        for idx in range(len(history) - 1, -1, -1):
            msg = history[idx]
            if getattr(msg, "role", "") == "user" and not getattr(msg, "tool_results", None):
                start_idx = idx
                ts = getattr(msg, "created_at", None)
                if isinstance(ts, (int, float)) and ts > 0:
                    turn_started = float(ts)
                break
        for msg in history[start_idx:]:
            if getattr(msg, "role", "") == "assistant":
                has_assistant = True
                ts = getattr(msg, "created_at", None)
                if isinstance(ts, (int, float)) and ts > 0:
                    turn_ended = float(ts)
                st = str(getattr(msg, "turn_status", "") or "")
                outcome = display_outcome(msg)
                if st in ("failed", "cancelled"):
                    last_status = st
                elif outcome in ("blocked", "needs_input"):
                    last_status = outcome
                elif not st:
                    content = str(getattr(msg, "content", "") or "")
                    if content == ERROR_NOTICE:
                        last_status = "failed"
                    elif content in {CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}:
                        last_status = "cancelled"
        if not last_status and not is_busy:
            if win_error:
                last_status = "failed"
            elif win_stopped:
                last_status = "cancelled"
        elapsed = (
            max(0.0, turn_ended - turn_started)
            if (turn_started is not None and turn_ended is not None and turn_ended >= turn_started)
            else 0.0
        )
        self._hist_turn_sig = sig
        self._hist_turn_cache = (has_assistant, elapsed, last_status)
        self._hist_turn_lru[sig] = self._hist_turn_cache
        self._hist_turn_lru.move_to_end(sig)
        while len(self._hist_turn_lru) > 8:
            self._hist_turn_lru.popitem(last=False)
        return self._hist_turn_cache

    def _collect_plan(self) -> PlanSnapshot:
        doc = getattr(self.window, "_overview_plan", None)
        if isinstance(doc, PlanDoc) and doc.steps:
            steps = tuple(PlanStepItem(s.title, s.status) for s in doc.steps)
            done = sum(1 for s in steps if s.status == "completed")
            total = len(steps)
            pct = int(round((done / total) * 100)) if total else 0
            return PlanSnapshot(
                steps=steps,
                done_count=done,
                total_count=total,
                progress_pct=pct,
                source="plan",
                explanation=doc.explanation,
            )
        # 若没有个人 PlanDoc，但存在活跃团队共享任务板，则优雅回退展示团队任务进度
        team_mgr = getattr(self.window, "team_manager", None)
        if team_mgr is not None and hasattr(team_mgr, "list"):
            try:
                teams = team_mgr.list()
                if teams:
                    tasks = teams[-1].tasks()
                    if tasks:
                        steps = tuple(
                            PlanStepItem(
                                str(t.get("title") or t.get("id") or "团队任务"),
                                str(t.get("status") or "pending"),
                            )
                            for t in tasks[:12]
                        )
                        done = sum(1 for s in steps if s.status == "completed")
                        total = len(steps)
                        pct = int(round((done / total) * 100)) if total else 0
                        return PlanSnapshot(
                            steps=steps,
                            done_count=done,
                            total_count=total,
                            progress_pct=pct,
                            source="team",
                        )
            except Exception:
                log.debug("读取团队任务进度快照失败", exc_info=True)
        return PlanSnapshot()

    def _compute_headline(
        self,
        *,
        is_busy: bool,
        turn_stage: str,
        running_subagents: int,
        running_background: int,
        plan: PlanSnapshot,
        has_completed_turn: bool = False,
        last_turn_status: str = "",
        stage_elapsed_sec: int = 0,
    ) -> tuple[str, str]:
        if running_subagents > 0:
            return f"子智能体运行中（{running_subagents} 个）", "subagents"
        if is_busy:
            stage = (turn_stage or "").strip()
            if "授权" in stage or "确认" in stage:
                return stage, "waiting"
            base = stage or "正在处理任务"
            if stage_elapsed_sec >= 1:
                return f"{base} ({stage_elapsed_sec}秒)", "busy"
            return base, "busy"
        if running_background > 0:
            return f"后台任务运行中（{running_background} 个）", "background"
        if plan.has_steps:
            active_step = next((s for s in plan.steps if s.status == "in_progress"), None)
            if active_step is not None:
                return active_step.title, ("busy" if is_busy else "plan")
            if plan.done_count >= plan.total_count:
                return plan.steps[-1].title if plan.steps else f"任务已完成（{plan.done_count}/{plan.total_count}）", "done"
            pending_step = next((s for s in plan.steps if s.status != "completed"), None)
            if pending_step is not None:
                return pending_step.title, "plan"
            return f"计划进行中（{plan.done_count}/{plan.total_count}）", "plan"
        if has_completed_turn:
            if last_turn_status == "failed":
                return "已失败", "failed"
            if last_turn_status == "cancelled":
                return "已停止", "cancelled"
            if last_turn_status == "needs_input":
                return "等待你补充", "waiting"
            return "已完成", "done"
        return "当前会话就绪", "idle"

    def _on_tick(self) -> None:
        if self._closed:
            self._ticker.stop()
            return
        if not self.snapshot.has_active_work:
            self._ticker.stop()
            return
        self.refresh(force=False, from_tick=True)

    def refresh(
        self,
        *,
        force: bool = False,
        from_tick: bool = False,
        session_switch: bool = False,
        from_turn_start: bool = False,
        use_cache: bool = False,
    ) -> None:
        if self._closed:
            return
        now = time.monotonic()
        project, session_id = self._current_key()
        self._sync_scope_from_workspace()
        diff = self._diff_cache.get(
            (project, session_id, self._diff_scope),
            DiffSummary(scope=self._diff_scope, loading=False, available=False),
        )
        extensions = self._collect_extensions(
            project,
            from_tick=from_tick,
            use_cache=use_cache or from_tick or session_switch,
        )
        subagents, running_subagents = self._collect_subagents(session_id, now)

        bg_board = getattr(self.window, "background_board", None)
        bg_tasks = tuple(getattr(bg_board, "tasks", ()) or ())
        running_bg = int(getattr(bg_board, "active_count", 0) or 0)
        artifacts = self._collect_artifacts(project)

        plan = self._collect_plan()
        is_busy = bool(getattr(self.window, "busy", False))
        turn_stage = str(getattr(self.window, "_turn_stage", "") or "")
        turn_started = getattr(self.window, "_turn_started", None)
        hist_completed, hist_elapsed_sec, hist_status = self._collect_history_turn_meta()
        if is_busy:
            stage_key = (turn_stage or "").strip() or "正在处理任务"
            if stage_key != self._stage_text or self._stage_started_at <= 0.0:
                self._stage_text = stage_key
                self._stage_started_at = now
            stage_elapsed_sec = int(max(0.0, now - self._stage_started_at))
            if isinstance(turn_started, (int, float)) and turn_started > 0:
                self._busy_fallback_started = None
                elapsed_sec = max(0.0, now - float(turn_started))
            else:
                if self._busy_fallback_started is None:
                    self._busy_fallback_started = now
                elapsed_sec = max(0.0, now - self._busy_fallback_started)
        else:
            self._busy_fallback_started = None
            self._stage_text = ""
            self._stage_started_at = 0.0
            stage_elapsed_sec = 0
            saved_elapsed = float(getattr(self.window, "_overview_last_elapsed_sec", 0.0) or 0.0)
            if saved_elapsed > 0.0:
                elapsed_sec = saved_elapsed
            elif hist_elapsed_sec > 0.0:
                elapsed_sec = hist_elapsed_sec
            else:
                raw_tools = getattr(self.window, "_overview_tool_calls", ()) or ()
                elapsed_sec = max(0.0, sum((t.duration_ms or 0.0) for t in raw_tools) / 1000.0) if raw_tools else 0.0

        raw_live_tools = tuple(getattr(self.window, "_overview_tool_calls", ()) or ())
        tool_calls = raw_live_tools if (is_busy or raw_live_tools) else self._collect_history_tools()
        has_completed_turn = bool(
            not is_busy and (
                hist_completed
                or float(getattr(self.window, "_overview_last_elapsed_sec", 0.0) or 0.0) > 0.0
                or len(tool_calls) > 0
                or (plan.has_steps and plan.done_count >= plan.total_count)
            )
        )
        headline, status_kind = self._compute_headline(
            is_busy=is_busy,
            turn_stage=turn_stage,
            running_subagents=running_subagents,
            running_background=running_bg,
            plan=plan,
            has_completed_turn=has_completed_turn,
            last_turn_status=hist_status,
            stage_elapsed_sec=stage_elapsed_sec,
        )
        snap = OverviewSnapshot(
            project=project,
            session_id=session_id,
            diff=diff,
            extensions=extensions,
            subagents=subagents,
            running_subagents=running_subagents,
            background_tasks=bg_tasks,
            running_background=running_bg,
            artifacts=artifacts,
            plan=plan,
            status_headline=headline,
            status_kind=status_kind,
            is_busy=is_busy,
            turn_elapsed_sec=elapsed_sec,
            turn_elapsed_text=format_elapsed_mmss(elapsed_sec),
            has_completed_turn=has_completed_turn,
            last_turn_status=hist_status,
            tool_calls=tool_calls,
            show_all_project_subagents=self._show_all_subagents,
        )

        # 按活跃工作态自动启停 1s 计时器：空闲零唤醒
        if snap.has_active_work:
            if not self._ticker.isActive():
                self._ticker.start()
        elif self._ticker.isActive():
            self._ticker.stop()

        non_tick_sig = (
            project, session_id, diff, extensions,
            tuple((s.id, s.status, s.context_pct, s.tool_count, s.last_activity) for s in subagents),
            tuple((t.terminal_id, t.status, int(t.ended_at or 0) if not t.running else -1) for t in bg_tasks),
            artifacts,
            plan, headline, status_kind, is_busy, has_completed_turn, hist_status, tool_calls,
            self._show_all_subagents,
        )
        sig = (
            non_tick_sig,
            tuple(int(s.elapsed_sec) for s in subagents),
            tuple(int(now) for t in bg_tasks if t.running),
            snap.turn_elapsed_text,
        )
        if not force and sig == self._last_sig:
            return
        self._last_change_tick_only = bool(from_tick and non_tick_sig == self._last_non_tick_sig)
        self._last_change_session_switch = bool(session_switch)
        self._last_change_turn_started = bool(from_turn_start)
        self._last_non_tick_sig = non_tick_sig
        self._last_sig = sig
        self.snapshot = snap
        self.changed.emit()
        for listener in list(self._listeners):
            try:
                listener()
            except RuntimeError:
                self.remove_listener(listener)
            except Exception:
                log.debug("overview store listener failed", exc_info=True)

    def shutdown(self) -> None:
        self._closed = True
        self._coalesce.stop()
        self._diff_debounce.stop()
        self._ticker.stop()
        if self._diff_cancel is not None:
            self._diff_cancel.set()
        if self._plan_cancel is not None:
            self._plan_cancel.set()
        if self._task_manager_unsub is not None:
            try:
                self._task_manager_unsub()
            except Exception:
                log.debug("取消订阅后台任务状态失败", exc_info=True)
            self._task_manager_unsub = None
        bg_board = getattr(self.window, "background_board", None)
        if bg_board is not None:
            try:
                bg_board.remove_listener(self._schedule_coalesce)
            except Exception:
                log.debug("移除后台任务监听器失败", exc_info=True)
        self._listeners.clear()


__all__ = [
    "ArtifactItem",
    "DIFF_TRIGGER_TOOLS",
    "DiffSummary",
    "ExtensionSummary",
    "OverviewSnapshot",
    "OverviewStore",
    "PlanSnapshot",
    "PlanStepItem",
    "SubagentItem",
    "ToolCallItem",
    "_compact_parent_dir",
    "classify_tool_call",
    "extract_tool_detail",
    "format_elapsed_mmss",
    "format_short_model_name",
    "format_tool_duration",
    "summarize_tool_args",
    "tool_category_label",
]
