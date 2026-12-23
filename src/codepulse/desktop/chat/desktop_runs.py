"""Session-owned execution, independent of the window's selected conversation.

Workers never read the mutable window. Inactive pages and their ordered events
are retained until revisited; permissions remain pending in their own session.
All page/registry operations run on the GUI thread.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from types import MethodType, SimpleNamespace

from PySide6.QtCore import QSignalBlocker, QTimer

from codepulse.agent.contracts import ToolPhase
from codepulse.desktop import desktop_events as events
from codepulse.desktop.shell.desktop_loop import TurnRunner
from codepulse.desktop.chat.desktop_session_cache import history_version, session_key
from codepulse.session.controller import SessionController, SessionHost


# Bound the amount of previous output copied per delta during a background run.
_COALESCE_CHARS = 8192

_MODEL_EVENT_OTHER_FIELDS = (
    "commit", "done", "err", "iteration", "input_tokens", "output_tokens",
    "stop_reason", "cache_read", "cache_write", "reset_text", "compact",
    "notice", "notice_kind", "retry", "outcome", "text_done", "user_message",
    "steering_id", "plan", "usage_by_category", "context_used", "context_size",
)


def _is_plain_model_event(ev, active_field: str) -> bool:
    for field_name in ("text", "thinking"):
        if field_name != active_field and getattr(ev, field_name, ""):
            return False
    if active_field != "tool" and getattr(ev, "tool", None) is not None:
        return False
    if getattr(ev, "user_history_index", -1) != -1:
        return False
    return not any(getattr(ev, name, None) for name in _MODEL_EVENT_OTHER_FIELDS)


def _is_plain_text_event(ev) -> bool:
    return bool(getattr(ev, "text", "")) and _is_plain_model_event(ev, "text")


def _is_plain_thinking_event(ev) -> bool:
    return bool(getattr(ev, "thinking", "")) and _is_plain_model_event(ev, "thinking")


def _is_plain_requested_tool_event(ev) -> bool:
    tool = getattr(ev, "tool", None)
    return bool(tool is not None and tool.phase == ToolPhase.REQUESTED and _is_plain_model_event(ev, "tool"))


# Resources and UI state that belong to one session, rather than one window.
SESSION_FIELDS = (
    "memory_manager", "instruction_text", "hook_engine", "pending_hook_rules",
    "active_skills", "skills_catalog", "skills_registry", "skill_tools", "skill_executor",
    "_turn_stage", "_turn_outcome", "_last_error", "_stopped", "_input_locked",
    "_session_hooks_started", "_session_ended", "_turn_attachment_context",
    "_turn_started", "_turn_finished", "_turn_provider_config", "_provider_sync_pending",
    "_pending_team_messages", "_pending_prompt", "_compacting",
    # 忙时排队与其乐观引导行：跨 park/restore 保留，切会话不打断用户排好的队。
    "_pending_prompt_queue",
    "_steering_segments", "_steering_rows", "_steering_cut",
    # 概览面板单会话态：本轮工具时间线、计划文档与上轮总耗时，切会话自动隔离。
    "_overview_tool_calls", "_overview_plan", "_overview_last_elapsed_sec",
    # 会话速度与吞吐统计态：切会话与后台运行隔离保存。
    "_session_telemetry",
)


class SessionTurn(SessionHost, TurnRunner):
    """Frozen worker inputs with its own task and cancellation signal."""

    def __init__(self, window):
        self.session_controller = window.session_controller
        self.project = self.session_controller.project
        self.messages = window.messages
        self._shared_loop = window.worker_loop()
        self.loop = self.task = self.agent = None
        self._cancel_requested = threading.Event()
        self._worker_lock = threading.Lock()
        for name in (*SESSION_FIELDS, "providers", "provider_index", "project_backend",
                     "agent_tools", "team_tools", "team_manager", "agent_tool",
                     "worktree_manager", "file_history", "active_cwd",
                     "permission_mode", "plan_mode", "capability_mode", "max_iterations",
                     "enabled_tools", "user_config_path", "mcp_trust_path", "config_trust_path", "model_scope",
                     # 偏好快照：TurnRunner 里的记忆自动写入 / 回复自审 / 自定义指令
                     # 都从这里读。漏拷任何一个，worker 里就是"没有这个属性"或静默走默认值。
                     "preferences", "reply_review_enabled", "custom_instructions",
                     "auto_checkpoints_enabled"):
            if hasattr(window, name):
                value = getattr(window, name)
                if isinstance(value, (list, dict, set)):
                    value = value.copy()
                setattr(self, name, value)
        services = getattr(window, "_automatic_memory_services", None)
        if not isinstance(services, list):
            services = window._automatic_memory_services = []
        self._automatic_memory_services = services
        self._retry_continuation_note = str(getattr(window, "_retry_continuation_note", "") or "")
        if hasattr(window, "_retry_continuation_note"):
            window._retry_continuation_note = ""
        self._config_path = window._model_config_path()
        from codepulse.desktop.shell.desktop_runtime_setup import RuntimeSetupController
        from codepulse.reasoning import with_reasoning_level
        self._runtime_setup = RuntimeSetupController(self)
        # Freeze future subagent configurations as well as the main provider.
        active_provider = (
            window.providers[min(max(window.provider_index, 0), len(window.providers) - 1)]
            if getattr(window, "providers", None)
            else None
        )
        self._reasoning_level = (
            window._model_runtime.requested_level_for(active_provider)
            if active_provider is not None and hasattr(window, "_model_runtime")
            else getattr(getattr(window, "preferences", None), "reasoning_level", "")
        )
        self._apply_reasoning_level = with_reasoning_level
        for name in ("register_extra_tools", "_subagent_host", "effective_cwd",
                     "_skill_system_prompt", "team_tool_filter"):
            setattr(self, name, MethodType(getattr(type(window), name), self))

    def worker_loop(self):
        return self._shared_loop

    def _model_config_path(self):
        return self._config_path

    def _effective_provider_config(self, config):
        return self._apply_reasoning_level(config, self._reasoning_level)

    def cancel(self):
        self._cancel_requested.set()
        lock = getattr(self, "_worker_lock", None)
        if lock is not None:
            with lock:
                gate = getattr(self, "gate_future", None)
                loop = self.loop
                task = self.task
        else:
            gate = getattr(self, "gate_future", None)
            loop = self.loop
            task = self.task
        if gate is not None:
            gate.cancel()
        if loop is not None and task is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass


@dataclass
class SessionRun:
    runner: SessionTurn | None
    title: str
    running: bool = True
    thread: object = None
    page: object = None
    state: object = None
    fields: dict = field(default_factory=dict)
    pending: deque = field(default_factory=deque)
    waiting: bool = False
    gate: dict | None = None
    finished_at: float | None = None
    had_error: bool = False
    was_cancelled: bool = False
    # 常驻资源（页面、内存里的对话、待回放事件、档案句柄）已回收，只剩收件箱记录。
    released: bool = False
    needs_input: bool = False
    blocked: bool = False
    partial: bool = False
    finalized_status: tuple[str, bool, str] | None = None
    model_selection: tuple[str, str] = ("", "")
    _released_controller: SessionController | None = field(default=None, init=False, repr=False)

    @property
    def controller(self):
        return self.runner.session_controller if self.runner is not None else self._released_controller


class DesktopRuns:
    # 跑完仍被切走的会话会一直列在收件箱里，直到用户看过或忽略，所以运行轮本身不删；
    # 但「切回去时原样秒开」靠的那几样重东西只给最近这几份保留。更早的回收掉，
    # 切回去时照常从档案恢复（与任何没在跑的历史会话走同一条路）。
    FINISHED_RETAINED = 4

    def __init__(self, window):
        self.window = window
        self.runs = {}
        self.replay = deque()
        self._pending_session_refresh = False

    def current(self):
        controller = self.window.session_controller
        run = self.find(controller.project, controller.session_id)
        return run if run is not None and run.controller is controller else None

    def _any_running(self):
        return any(
            bool(getattr(run, "running", False)) and not getattr(run, "released", False)
            for run in self.runs.values()
        )

    def find(self, project, session_id):
        run = self.runs.get(session_key(project, session_id))
        # 资源已回收的轮只代表一条收件箱记录，不能再当「可原样恢复的运行轮」用。
        if run is not None and getattr(run, "released", False):
            return None
        return run

    def _trim_finished_runs(self):
        finished = sorted(
            (run for run in self.runs.values()
             if isinstance(run, SessionRun) and not run.running and not run.waiting and not run.released),
            key=lambda run: run.finished_at or 0.0,
            reverse=True,
        )
        for run in finished[self.FINISHED_RETAINED:]:
            self._release_run(run)

    def _release_run(self, run: SessionRun):
        """回收一个已结束后台轮的常驻资源，只留收件箱记录。"""
        self._persist_finished_usage(run)
        if run.page is not None:
            run.page.transcript.deleteLater()
            run.page = None
        run.pending.clear()
        controller = run.controller
        controller.release_finished()
        run._released_controller = controller
        run.runner = run.thread = run.gate = None
        run.fields.clear()
        run.state = None
        run.released = True

    def release(self, project, session_id, *, force=False):
        """丢弃运行轮，并关掉它攥着的会话档案句柄。

        被切走（park）的会话即使这一轮早就 Finished，仍留在 ``runs`` 里：它的
        controller 还拿着 ``conversation.jsonl`` 的 "ab" 句柄。Windows 上只要
        这个句柄在，删除会话目录就必然 WinError 32，所以删除前必须先放掉它。
        默认（``force=False``）只放行已结束的轮；``force=True`` 用于用户确认
        删除正在运行的会话：先取消任务、拒绝挂起请求、废弃 controller（阻止
        取消收尾重新建档写盘）、终止后台命令并短暂等待退出。
        """
        key = session_key(project, session_id)
        run = self.runs.get(key)
        if run is None:
            return True
        if run.running and not force:
            return False
        self.runs.pop(key, None)
        controller = run.controller
        if run.running:
            runner = getattr(run, "runner", None)
            cancel = getattr(runner, "cancel", None)
            if callable(cancel):
                cancel()
            w = self.window
            if controller is not None and controller is getattr(w, "session_controller", None):
                cancel_ev = getattr(w, "_cancel_requested", None)
                if cancel_ev is not None:
                    cancel_ev.set()
                w._stopped = True
                approvals = getattr(w, "_approvals", None)
                if approvals is not None:
                    approvals.cancel_all()
            for item in list(getattr(run, "pending", ()) or ()):
                reject = getattr(item, "reject", None)
                if callable(reject):
                    reject()
            discard = getattr(controller, "discard", None)
            if callable(discard):
                discard()
            elif controller is not None:
                controller.close()
            from codepulse.background import background_hub, scope_key
            background_hub().kill_scope(scope_key(project, session_id))
            thread = getattr(run, "thread", None)
            is_alive = getattr(thread, "is_alive", None)
            join = getattr(thread, "join", None)
            if (callable(is_alive) and is_alive() and callable(join)
                    and thread is not threading.current_thread()):
                join(timeout=0.5)
            ident = getattr(controller, "identity", None) if controller is not None else None
            if ident is not None and self.replay:
                self.replay = deque(
                    item for item in self.replay
                    if not (item.scope is not None and item.scope.accepts(ident))
                )
        elif controller is not None:
            controller.close()
        page = getattr(run, "page", None)
        if page is not None:
            page.transcript.deleteLater()
            run.page = None
        pending = getattr(run, "pending", None)
        if pending is not None:
            pending.clear()
        return True

    def steer(self, text, **payload):
        """把文本提交给正在运行的 Agent；返回 SteerResult，无运行轮时为 None。"""
        run = self.current()
        agent = getattr(run.runner, 'agent', None) if run is not None and run.running else None
        steer = getattr(agent, 'steer', None)
        return steer(text, **payload) if callable(steer) else None

    def unsteer(self, identity):
        run = self.current()
        agent = getattr(run.runner, 'agent', None) if run is not None and run.running else None
        withdraw = getattr(agent, 'unsteer', None)
        return bool(withdraw(identity)) if callable(withdraw) else False

    @staticmethod
    def _capture_active_model(window) -> tuple[str, str]:
        """Return ``(model, provider)`` for the window's active turn or selection."""
        turn_cfg = getattr(window, "_turn_provider_config", None)
        turn_model = str(getattr(turn_cfg, "model", "") or "")
        if turn_model:
            return (turn_model, str(getattr(turn_cfg, "name", "") or ""))
        providers = getattr(window, "providers", None) or ()
        if providers:
            index = min(max(int(getattr(window, "provider_index", 0) or 0), 0), len(providers) - 1)
            active = providers[index]
            return (str(getattr(active, "model", "") or ""), str(getattr(active, "name", "") or ""))
        return ("", "")

    @staticmethod
    def _run_model_selection(run) -> tuple[str, str]:
        """Resolve the session-owned ``(model, provider)`` for a parked or active run."""
        writer = getattr(getattr(run, "controller", None), "writer", None)
        writer_model = str(getattr(writer, "model", "") or "")
        if writer_model:
            return (writer_model, str(getattr(writer, "provider", "") or ""))
        saved = getattr(run, "model_selection", ("", ""))
        if isinstance(saved, tuple) and len(saved) == 2 and saved[0]:
            return (str(saved[0]), str(saved[1] or ""))
        turn_cfg = (getattr(run, "fields", None) or {}).get("_turn_provider_config")
        turn_model = str(getattr(turn_cfg, "model", "") or "")
        if turn_model:
            return (turn_model, str(getattr(turn_cfg, "name", "") or ""))
        meta = getattr(getattr(run, "page", None), "metadata", None)
        meta_model = str(getattr(meta, "model", "") or "")
        if meta_model:
            return (meta_model, str(getattr(meta, "provider", "") or ""))
        return ("", "")

    @staticmethod
    def _record_writer_model(writer, model: str, provider: str) -> None:
        if writer is None or not model:
            return
        if writer.model == model and writer.provider == provider:
            return
        try:
            writer.model, writer.provider = model, provider
            writer.save_metadata()
        except (OSError, ValueError):
            pass

    def start(self, target="_run_turn", args=()):
        w = self.window
        view = w.conversation_view
        if view._view_conversation is not w.conversation:
            view._view_conversation = w.conversation
            view._view_key = session_key(w.project, w.session_id)
            view._view_metadata = None
            view._view_archive_version = None
            view._view_history_version = history_version(w.conversation)
        runner = SessionTurn(w)
        selected = self._capture_active_model(w)
        run = SessionRun(runner, w._current_session_title(), model_selection=selected)
        writer = getattr(w.session_controller, "writer", None)
        if writer is not None and not writer.local_write_busy():
            self._record_writer_model(writer, *selected)
        self.runs[session_key(w.project, w.session_id)] = run
        w._cancel_requested = runner._cancel_requested
        # Preserve explicit embedder/test overrides without binding production
        # worker methods back to a mutable QWidget.
        callback = w.__dict__.get(target) or getattr(runner, target)
        run.thread = w._turn_thread = threading.Thread(target=callback, args=args, daemon=True)
        run.thread.start()
        # 侧栏这一行立即点亮「运行中」：已有行直接原地刷 RUNNING_ROLE，避免每次发送
        # 都同步重扫所有项目目录；仅当新会话尚未进侧栏或刚定名首条消息时才把全量刷新
        # 延后到下一帧空闲执行，避免阻塞点击发送那一帧。
        view = getattr(w, "conversation_view", None)
        sync_rows = getattr(view, "_sync_running_rows", None)
        needs_refresh_fn = getattr(view, "_needs_session_list_refresh", None)
        if callable(sync_rows) and callable(needs_refresh_fn):
            sync_rows()
            user_turns = sum(1 for m in getattr(w.conversation, "history", ()) if getattr(m, "role", "") == "user")
            needs_full = user_turns <= 1 or bool(
                w.session_id and needs_refresh_fn(w.project, w.session_id, discarded=False, switched=False)
            )
            if needs_full and not self._pending_session_refresh:
                self._pending_session_refresh = True

                def _flush_sidebar_refresh():
                    self._pending_session_refresh = False
                    if not getattr(w, "_closing", False):
                        conv_view = getattr(w, "conversation_view", None)
                        if conv_view is not None:
                            conv_view._reuse_idle_projects_once = True
                        try:
                            w._refresh_sessions()
                        finally:
                            if conv_view is not None:
                                conv_view._reuse_idle_projects_once = False

                QTimer.singleShot(0, _flush_sidebar_refresh)
        else:
            w._refresh_sessions()
        return run

    def start_gate(self, prompt, hook_events, draft):
        """Capture hook bindings before navigation can change the selected project."""
        from codepulse.hook import Event as HookEvent
        from codepulse.session.hooks import HookBinding

        w = self.window
        if not getattr(w, "providers", None):
            return None
        if w.session_id is None:
            w.session_id = w.context_runtime.session_id
        writer = w.session_controller.ensure_writer()
        wait_for_writer = writer.local_write_busy()
        if not wait_for_writer and hook_events:
            writer.mark_created()
        w.session_controller.prepare_turn()
        w._turn_provider_config = w._effective_provider_config(w.providers[w.provider_index])
        selected = self._capture_active_model(w)
        if not wait_for_writer:
            self._record_writer_model(writer, *selected)
        runner = SessionTurn(w)
        view = w.conversation_view
        if view._view_conversation is not w.conversation:
            view._view_metadata = None
        view._view_conversation = w.conversation
        view._view_key = session_key(w.project, w.session_id)
        view._view_history_version = history_version(w.conversation)
        view._view_archive_version = None
        pending = w._pending_prompt
        include_attachments = pending[2] if pending and len(pending) > 2 else True
        extra_context = pending[3] if pending and len(pending) > 3 else ""
        held_files = pending[4] if pending and len(pending) > 4 else w._attached_files
        held_images = pending[5] if pending and len(pending) > 5 else w._attached_images
        run = SessionRun(runner, w._current_session_title(), gate={
            "prompt": prompt, "draft": draft,
            "archive_wait": wait_for_writer,
            "include_attachments": include_attachments,
            "extra_context": extra_context,
            "files": dict(held_files) if include_attachments else {},
            "images": list(held_images.values()) if include_attachments else [],
            "goal": w.goal_text,
            "edit": w._editing_message.history_index if w._editing_message is not None else None,
        }, model_selection=selected)
        self.runs[session_key(w.project, w.session_id)] = run
        w._cancel_requested = runner._cancel_requested
        runtime_setup = getattr(w, "_runtime_setup", None)
        if runtime_setup is not None and hasattr(runtime_setup, "bind_hook_subagent_runner"):
            runtime_setup.bind_hook_subagent_runner(w.hook_engine)
        binding = HookBinding(w.hook_engine, w.context_runtime)
        steps = [(event, w._hook_payload(event, **({"prompt": prompt}
                  if event is HookEvent.USER_PROMPT_SUBMIT else {}))) for event in hook_events]
        sink = w.messages.bind()

        async def check():
            try:
                if wait_for_writer:
                    # Wait only on the existing gate worker. Never submit or
                    # amend history here, including after cancellation.
                    try:
                        ready = await asyncio.to_thread(writer.wait_for_local_write, runner._cancel_requested)
                    except Exception:
                        logging.getLogger(__name__).warning("archive wait failed", exc_info=True)
                        ready = False
                    if not ready:
                        sink.put(events.PromptGateDone(events.ArchiveWaitStopped(runner._cancel_requested.is_set())))
                        return
                blocked = None
                for event, payload in steps:
                    result = await binding.dispatch(event, payload)
                    if event is HookEvent.USER_PROMPT_SUBMIT and result.blocked:
                        blocked = result
                        break
                sink.put(events.PromptGateDone(blocked))
            except asyncio.CancelledError:
                if wait_for_writer:
                    sink.put(events.PromptGateDone(events.ArchiveWaitStopped(cancelled=True)))
                else:
                    sink.put(events.Cancelled())
                    sink.put(events.Finished())
                raise
            except Exception:
                logging.getLogger(__name__).warning("prompt gate failed", exc_info=True)
                sink.put(events.PromptGateDone(None))

        runner.gate_future = asyncio.run_coroutine_threadsafe(check(), runner.worker_loop())

    def _accept_background_prompt(self, run):
        """Commit an accepted prompt and start its agent without showing its page."""
        from codepulse import history as prompt_history
        from codepulse.conversation import Conversation

        gate, runner, page = run.gate, run.runner, run.page
        controller = run.controller
        prompt = gate["prompt"]
        files = json.dumps([{"path": path, "content": content}
                            for path, content in gate["files"].items()], ensure_ascii=False) if gate["files"] else ""
        context_parts = []
        if gate["goal"]:
            context_parts.append("用户设定的长期任务目标：\n" + gate["goal"])
        if files:
            context_parts.append("用户添加的文件：\n" + files)
        if gate.get("extra_context"):
            context_parts.append(gate["extra_context"])
        context = "\n\n".join(context_parts)
        if gate["edit"] is not None:
            index = gate["edit"]
            original = controller.conversation.history[index].attachment_context
            context = original + ("\n\n" + context if context and context not in original else "") if original else context
            fork = SessionController(controller.project)
            fork.bind(controller.project, Conversation.from_messages(controller.conversation.history[:index]),
                      active_skills=runner.active_skills, hook_engine=runner.hook_engine)
            fork.session_id = fork.runtime.session_id
            fork.prepare_turn()
            self.runs.pop(session_key(controller.project, controller.session_id))
            controller.close()
            runner.session_controller = controller = fork
            self.runs[session_key(controller.project, controller.session_id)] = run
            run.state = None
            if page is not None:
                page.key = session_key(controller.project, controller.session_id)
                page.conversation = controller.conversation
                self._rebuild_fork_page(
                    page, controller.conversation,
                    on_ready=lambda: self._launch_accepted_turn(
                        run, controller, page, gate, prompt, context))
        host = getattr(self, "window", None)
        if (
            host is not None
            and getattr(host, "project", None) == controller.project
            and hasattr(host, "_enqueue_persist")
            and hasattr(host, "prompt_history")
        ):
            host.prompt_history, changed = prompt_history.append_memory(host.prompt_history, prompt)
            if getattr(host, "input", None) is not None:
                host.input.history = host.prompt_history
            if changed:
                host._enqueue_persist(prompt_history.save, controller.project / ".codepulse", list(host.prompt_history))
        elif host is not None and hasattr(host, "_enqueue_persist"):
            host._enqueue_persist(prompt_history.append, controller.project / ".codepulse", prompt)
        else:
            prompt_history.append(controller.project / ".codepulse", prompt)
        from codepulse.desktop.chat.desktop_attachments import resolve_image_block
        resolved_images = [resolve_image_block(img) for img in gate["images"]] if gate["images"] else []
        controller.submit_user(prompt, images=resolved_images, attachment_context=context, defer_checkpoint=True)
        if sum(m.role == "user" for m in controller.conversation.history) == 1:
            run.title = prompt
        if page is not None and gate["edit"] is not None:
            # 分片重建还没跑完：现在往页里画行会被下一片 `clear()` 抹掉，所以
            # 绘制与 turn 启动都挂在 `_rebuild_fork_page(on_ready=...)` 上，
            # 而 `end_index` 锁住了提交前的历史长度，新记录不会被首屏吞进去。
            return
        self._launch_accepted_turn(run, controller, page, gate, prompt, context)

    def _launch_accepted_turn(self, run, controller, page, gate, prompt, context):
        """Draw the accepted prompt and start its agent turn."""
        sent = controller.conversation.history[-1]
        # page 可能为空：Hook 门判定期间用户切走会话、_save_current_page 又因版本
        # 校验拒绝保存时，detach 拿不到页。这里退化为纯后台提交——事件仍会进
        # run.pending，恢复会话时照常重放；对 None.transcript 取属性才是真事故。
        if page is not None:
            try:
                from codepulse.desktop.chat.desktop_conversations import is_turn_continuation_user
                transcript = page.transcript
                history = controller.conversation.history
                index = len(history) - 1
                row = transcript.start_message(
                    "user",
                    created_at=sent.created_at,
                    history_index=index,
                    suppress_footer=is_turn_continuation_user(history, index),
                )
                row.append(prompt)
                row.set_images(sent.images)
                transcript.start_message("assistant")
            except RuntimeError:
                # 页面在分片期间被回收了：turn 照跑，事件进 pending。
                page = None
        started = time.monotonic()
        if page is not None:
            transcript.start_activity(started)
            transcript.set_busy(True)
        runner = run.runner
        runner._turn_attachment_context = context
        run.fields.update(_pending_prompt=None, _turn_attachment_context=context,
                          _turn_started=started, _turn_finished=None,
                          _turn_stage="正在连接模型", _turn_outcome="",
                          _last_error="", _stopped=False, _overview_tool_calls=[],
                          _overview_last_elapsed_sec=0.0)
        if gate.get("include_attachments", True) and not gate.get('staged_message'):
            if run.state is not None and gate.get("edit") is None:
                run.state.files.clear()
                run.state.images.clear()
        run.gate = None
        run.thread = threading.Thread(target=runner._run_turn, daemon=True)
        run.thread.start()
        self.window._refresh_sessions()

    def _rebuild_fork_page(self, page, conversation, *, on_ready=None):
        """编辑重试 fork 后，只把尾部窗口重建进这一页。

        这一页是离屏的，用户看不到上面那几百行；整档同步重放（300 条 ≈ 7 s）
        会把 GUI 线程整段占死，而 `history_start` + `earlier_count` 已经能保证
        激活后继续往前翻。预算取视口档：`fill_viewport` 会一直铺到填满可见区，
        起点更小只影响"多翻几页"，不影响首屏是否有内容。

        构建走 6 ms 分片：12 行 ≈ 230 ms，一次跑完会明显卡一下，分片后每片只有
        一两帧。分片期间**不能**往页里画东西——每轮扩页都会 `clear()` 重建，抢着
        追加的行会被抹掉；所以调用方把"画新 turn + 启动"放进 `on_ready`，而
        `end_index` 锁住提交前的历史长度，让首屏不会把提交的记录吞进去。
        页面在激活前会被 `_settle_tail_restore()` 补完，读者看到的仍是完整一页。

        这里**不要**顺手写 `view._view_history_version`：那个字段描述的是当前
        正在看的那一页（`_save_current_page` 用它的 history id 判断页面还能不能
        缓存）。fork 页是离屏的，用户此刻看的是别的会话；写进去会让那一次的页面
        缓存校验直接失败。激活时 `_activate_page(cached=page)` 自己会同步它。
        """
        from codepulse.desktop.chat.desktop_conversations import INITIAL_VIEWPORT_RECORDS

        def ready(start):
            # 扩页会让起点比初始值更小，`history_start` 必须跟着走。
            page.history_start = start
            if on_ready is not None:
                on_ready()

        page.history_start = self.window.conversation_view.begin_tail_page(
            page.transcript, conversation, record_limit=INITIAL_VIEWPORT_RECORDS,
            end_index=len(conversation.history), on_ready=ready)
        page.history_version = history_version(conversation)
        return page.history_start

    def detach(self):
        """Called after saving the old page, before binding a different model."""
        w = self.window
        run = self.current()
        if run is None:
            return
        view = w.conversation_view
        key = session_key(run.controller.project, run.controller.session_id)
        run.page = view.session_cache.pages.pop(key, None) or run.page
        run.state = view.session_states.get(key)
        run.fields = {name: getattr(w, name) for name in SESSION_FIELDS if hasattr(w, name)}
        writer = getattr(run.controller, "writer", None)
        if writer is not None and getattr(writer, "model", ""):
            run.model_selection = (str(writer.model), str(getattr(writer, "provider", "") or ""))
        elif getattr(getattr(run.page, "metadata", None), "model", ""):
            meta = run.page.metadata
            run.model_selection = (str(meta.model), str(getattr(meta, "provider", "") or ""))
        else:
            providers = getattr(w, "providers", None) or ()
            if providers:
                chosen = providers[min(max(int(getattr(w, "provider_index", 0) or 0), 0), len(providers) - 1)]
                run.model_selection = (
                    str(getattr(chosen, "model", "") or ""),
                    str(getattr(chosen, "name", "") or ""),
                )
        approvals = getattr(w, "_approvals", None)
        if approvals is not None:
            for request, future, loop in approvals.suspend():
                run.pending.append(events.PermissionNeeded(
                    request, future, loop, scope=events.EventScope.session(run.controller.identity)))
                run.waiting = True
        # The old controller and writer remain owned by the run. Never rebind
        # them while the agent is executing or close their persistence callback.
        w.session_controller = SessionController(w.project)
        w._cancel_requested = threading.Event()
        w.busy = False
        w._turn_provider_config = None
        w._pending_team_messages = []
        # 队列与乐观行属于被切走的会话（快照已存进 run.fields）；窗口回到干净态。
        w._pending_prompt_queue = deque()
        w._pending_guidance_rows = []
        w._compacting = False
        w._steering_segments = set()
        w._steering_rows = {}
        w._steering_cut = set()
        if hasattr(w, "_deferred_message_action"):
            w._deferred_message_action = None
        w._sync_pending_messages()
        w.live_provider = w.live_summary_provider = w.live_registry = w.live_permission = None
        w.tool_count = 0
        w.mcp_summary = []
        w.context_window = w._provider_window()
        from codepulse.session_telemetry import SessionTelemetry
        w._session_telemetry = SessionTelemetry()
        if hasattr(w, "_refresh_speed_meter"):
            w._refresh_speed_meter()
        w.send_controls.setCurrentWidget(w.send_button)
        w.permission_menu.setEnabled(not w.plan_mode)
        w._input_changed()
        if hasattr(w, "_sync_sleep_guard"):
            w._sync_sleep_guard()

    def park(self):
        if self.current() is not None:
            self.window.conversation_view._save_current_page()
            self.detach()
            # 切走的会话行要立刻点亮「运行中」；页面切换自身的刷新拿不到这个信号。
            self.window._refresh_sessions()

    def owns_page(self, transcript):
        return any(run.page is not None and run.page.transcript is transcript for run in self.runs.values())

    def _append_pending(self, run, item):
        """Coalesce high-frequency background deltas so restoring a long run stays fast."""
        if isinstance(item, events.ModelEvent) and run.pending:
            last = run.pending[-1]
            if isinstance(last, events.ModelEvent):
                prev_ev, curr_ev = last.event, item.event
                if (_is_plain_text_event(prev_ev) and _is_plain_text_event(curr_ev)
                        and len(prev_ev.text) + len(curr_ev.text) <= _COALESCE_CHARS):
                    run.pending[-1] = events.ModelEvent(
                        replace(
                            prev_ev,
                            text=prev_ev.text + curr_ev.text,
                            stream_output_tokens=max(prev_ev.stream_output_tokens, curr_ev.stream_output_tokens),
                            stream_elapsed_ms=max(prev_ev.stream_elapsed_ms, curr_ev.stream_elapsed_ms),
                            ttft_ms=curr_ev.ttft_ms or prev_ev.ttft_ms,
                        ),
                        scope=item.scope,
                    )
                    return
                if (_is_plain_thinking_event(prev_ev) and _is_plain_thinking_event(curr_ev)
                        and len(prev_ev.thinking) + len(curr_ev.thinking) <= _COALESCE_CHARS):
                    run.pending[-1] = events.ModelEvent(
                        replace(
                            prev_ev,
                            thinking=prev_ev.thinking + curr_ev.thinking,
                            stream_output_tokens=max(prev_ev.stream_output_tokens, curr_ev.stream_output_tokens),
                            stream_elapsed_ms=max(prev_ev.stream_elapsed_ms, curr_ev.stream_elapsed_ms),
                            ttft_ms=curr_ev.ttft_ms or prev_ev.ttft_ms,
                        ),
                        scope=item.scope,
                    )
                    return
                if (
                    not getattr(prev_ev, "text", "") and not getattr(curr_ev, "text", "")
                    and not getattr(prev_ev, "thinking", "") and not getattr(curr_ev, "thinking", "")
                    and getattr(prev_ev, "stream_output_tokens", 0) > 0
                    and getattr(curr_ev, "stream_output_tokens", 0) > 0
                    and _is_plain_model_event(prev_ev, "text")
                    and _is_plain_model_event(curr_ev, "text")
                ):
                    run.pending[-1] = events.ModelEvent(
                        replace(
                            prev_ev,
                            stream_output_tokens=max(prev_ev.stream_output_tokens, curr_ev.stream_output_tokens),
                            stream_elapsed_ms=max(prev_ev.stream_elapsed_ms, curr_ev.stream_elapsed_ms),
                            ttft_ms=curr_ev.ttft_ms or prev_ev.ttft_ms,
                        ),
                        scope=item.scope,
                    )
                    return
                if _is_plain_requested_tool_event(prev_ev) and _is_plain_requested_tool_event(curr_ev):
                    if (prev_ev.tool.tool_id == curr_ev.tool.tool_id
                            and prev_ev.tool.approval_status == curr_ev.tool.approval_status):
                        run.pending[-1] = item
                        return
        run.pending.append(item)

    def route(self, item):
        """Buffer only events whose complete immutable identity is still owned."""
        scope = item.scope
        run = self.find(scope.project, scope.session_id) if scope is not None else None
        if run is None or not scope.accepts(run.controller.identity):
            return False
        if isinstance(item, events.PreviewRequested):
            item.reject('preview_session_inactive', '发起操作的会话当前未显示，请切回该会话后打开右侧预览。')
            return True
        if isinstance(item, events.PromptGateDone) and run.gate is not None:
            if (item.decision is None and run.gate.get("archive_wait")
                    and run.runner._cancel_requested.is_set()):
                item = replace(item, decision=events.ArchiveWaitStopped(cancelled=True))
            if item.decision is None:
                self._accept_background_prompt(run)
                return True
            run.running = False
            run.was_cancelled = True
            view = getattr(self.window, "conversation_view", None)
            if view is not None:
                view._sync_running_rows()
            reason = (item.decision.blocked_result() if isinstance(item.decision, events.ArchiveWaitStopped)
                      else "会话的提示词被策略拦截")
            self.window._set_status(f"{reason}：{run.title}", timeout_ms=5000)
        if isinstance(item, events.Failure):
            run.had_error = True
        elif isinstance(item, events.Cancelled):
            run.was_cancelled = True
        elif isinstance(item, events.ModelEvent):
            ev = item.event
            if getattr(ev, "err", None):
                run.had_error = True
            if getattr(ev, "stop_reason", None) == "cancelled":
                run.was_cancelled = True
            if getattr(ev, "outcome", "") == "needs_input" or getattr(ev, "stop_reason", "") == "needs_input":
                run.needs_input = True
            from codepulse.verification import display_outcome
            disp = display_outcome(ev)
            if disp == "blocked":
                run.blocked = True
            elif disp == "partial":
                run.partial = True
        self._append_pending(run, item)
        if isinstance(item, events.PermissionNeeded) and not run.waiting:
            run.waiting = True
            self.window._set_status(f"会话需要授权：{run.title}", timeout_ms=5000)
        if isinstance(item, events.Finished):
            run.running = False
            run.waiting = False
            if getattr(run, "finished_at", None) is None:
                run.finished_at = time.monotonic()
            # 「最近」按轮次结束时间排：后台会话跑完这一刻盖时间戳，随后的刷新
            # 把它的行搬到最前——谁先跑完谁置顶，与前台会话同一套规则。
            if run.controller.session_id is not None:
                self.window.project_registry.touch_activity(
                    run.controller.project, run.controller.session_id)
            view = getattr(self.window, "conversation_view", None)
            if view is not None and getattr(view, "_draining", False):
                view._sync_running_rows()
                view._refresh_pending = True
            elif view is not None:
                view.schedule_turn_end_refresh()
            else:
                self.window._refresh_sessions()
            if run.had_error:
                self.window._set_status(f"会话请求失败：{run.title}", timeout_ms=4200)
            elif run.was_cancelled:
                self.window._set_status(f"会话已停止：{run.title}", timeout_ms=3500)
            elif run.blocked:
                self.window._set_status(f"会话任务未完成：{run.title}", timeout_ms=5000)
            elif run.partial:
                self.window._set_status(f"会话任务部分完成：{run.title}", timeout_ms=5000)
            elif run.needs_input:
                self.window._set_status(f"会话等待你补充信息：{run.title}", timeout_ms=5000)
            else:
                self.window._set_status(f"会话已完成：{run.title}", timeout_ms=3500)
        if not run.running:
            # 这一轮到此为止：超出保留数的「已结束后台轮」把常驻资源让出来。
            self._trim_finished_runs()
        return True

    def _filter_pending_after_history_render(self, run):
        """When restoring without a retained widget page, skip already-committed visual events."""
        history = run.controller.conversation.history
        last_hist = history[-1] if history else None
        from codepulse.agent.contracts import CANCELLED_NOTICE, ERROR_NOTICE
        history_has_terminal = bool(
            last_hist is not None
            and (
                getattr(last_hist, "turn_status", "") in ("failed", "cancelled")
                or getattr(last_hist, "content", "") in {ERROR_NOTICE, CANCELLED_NOTICE, "本轮已取消，已保留当前对话历史。"}
            )
        )
        total_iters = sum(
            1 for item in run.pending
            if isinstance(item, events.ModelEvent) and getattr(item.event, "iteration", 0)
        )
        has_live_tail = bool(run.running and last_hist is not None and getattr(last_hist, "role", "") == "user")
        committed_iters = (
            None if not run.running
            else max(0, total_iters - (1 if has_live_tail else 0))
        )
        filtered = []
        seen_iterations = 0
        for item in run.pending:
            if isinstance(item, events.ModelEvent):
                ev = item.event
                if getattr(ev, "iteration", 0):
                    seen_iterations += 1
                already_committed = (
                    True if committed_iters is None
                    else (seen_iterations <= committed_iters if total_iters > 0 else not has_live_tail)
                )
                if already_committed:
                    # Keep accounting/outcome/error/done state without duplicating text/tool widgets.
                    if (getattr(ev, "input_tokens", 0) or getattr(ev, "output_tokens", 0)
                            or getattr(ev, "cache_read", 0) or getattr(ev, "cache_write", 0)
                            or getattr(ev, "outcome", "") or getattr(ev, "stop_reason", None)
                            or getattr(ev, "err", None) or getattr(ev, "done", False)
                            or getattr(ev, "compact", None) is not None):
                        from dataclasses import replace as dc_replace
                        stripped = dc_replace(
                            ev,
                            text="",
                            thinking="",
                            tool=None,
                            plan=None,
                            reset_text=False,
                            user_message="",
                            notice="",
                            iteration=0,
                            text_done=False,
                        )
                        filtered.append(events.ModelEvent(stripped, scope=item.scope))
                    continue
            elif isinstance(item, (events.Failure, events.Cancelled)) and history_has_terminal:
                continue
            filtered.append(item)
        return filtered

    def restore(self, run, title=None):
        w = self.window
        view = w.conversation_view
        project = run.controller.project
        if project != w.project:
            w._set_project(project, opened=True, silent=True, reveal_in_sidebar=False)
            if w.project != project:
                return False
        w._cancel_message_edit()
        page = run.page
        view._activate_page(run.controller.conversation,
                            session_key(project, run.controller.session_id), page)
        # _activate_page has detached the previous controller, if necessary.
        w.session_controller.close()
        w.session_controller = run.controller
        for name, value in run.fields.items():
            setattr(w, name, value)
        # 模型选择是会话级的：从后台运行/保留轮切回时必须选回这个会话自己的模型，
        # 否则下拉框会停留在新会话刚选过的模型上。
        selected_model, selected_provider = self._run_model_selection(run)
        if selected_model and hasattr(w, "_select_session_model"):
            pending_sync = bool(getattr(w, "_provider_sync_pending", False))
            w._select_session_model(
                SimpleNamespace(model=selected_model, provider=selected_provider),
                refresh_ring=False,
            )
            w._provider_sync_pending = pending_sync
            current_meta = getattr(view, "_view_metadata", None)
            if current_meta is not None and (
                current_meta.model != selected_model or current_meta.provider != selected_provider
            ):
                view._view_metadata = replace(current_meta, model=selected_model, provider=selected_provider)
        if page is None:
            # 切走时未保留原页（如 Hook 门期间或压缩重写后）：在当前新页重建最新历史，
            # 并保持末尾助手行处于运行态，绝不以“已完成页脚”冻结一个仍在跑的回合。
            w._render_conversation()
            if run.running:
                tail = w.transcript.current
                if tail is None or tail.role != "assistant":
                    tail = w.transcript.start_message("assistant")
                else:
                    tail.suppress_footer = False
                    tail.set_generating(True)
                    tail._refresh_footer()
                started = getattr(w, "_turn_started", None) or time.monotonic()
                w.transcript.start_activity(started)
        w._sync_pending_messages()
        state = run.state
        if state is not None:
            with QSignalBlocker(w.input):
                w.input.setPlainText(state.draft)
                cursor = w.input.textCursor()
                limit = w.input.document().characterCount() - 1
                cursor.setPosition(min(state.cursor[1], limit))
                cursor.setPosition(min(state.cursor[0], limit), cursor.MoveMode.KeepAnchor)
                w.input.setTextCursor(cursor)
            w._attached_files, w._attached_images = dict(state.files), dict(state.images)
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = state.usage
            w.last_input_tokens = state.last_input
            if getattr(state, "telemetry", None) is not None:
                w._session_telemetry = state.telemetry
            elif getattr(w, "_session_telemetry", None) is None:
                w.conversation_view._hydrate_archived_telemetry()
        else:
            with QSignalBlocker(w.input):
                w.input.clear()
            w._attached_files.clear()
            w._attached_images.clear()
            w._popped_image_keys.clear()
            from codepulse.desktop.chat.desktop_conversations import _archived_last_input, _archived_usage
            (w.total_input_tokens, w.total_output_tokens,
             w.cache_read_tokens, w.cache_write_tokens) = _archived_usage(w)
            w.last_input_tokens = _archived_last_input(w)
            if getattr(w, "_session_telemetry", None) is None:
                w.conversation_view._hydrate_archived_telemetry()
        w._cancel_requested = run.runner._cancel_requested
        w.busy = True  # Finished, if buffered, must finalize the retained page.
        w._sync_pending_messages()
        w.transcript.set_busy(True)
        # 恢复的草稿可能非空：按钮要按「有内容 = 发送」重算，不能硬切成停止。
        w._input_changed()
        w.permission_menu.setEnabled(not w.plan_mode)
        w._set_chat_title(title or run.title)
        w._set_chat_mode(bool(w.conversation.history))
        if hasattr(w, "_sync_sleep_guard"):
            w._sync_sleep_guard()
        w._refresh_attachments()
        w._reload_skill_commands()
        w._refresh_usage()
        overview = getattr(w, "overview_store", None)
        if overview is not None:
            overview.on_session_changed()
        if page is not None:
            view._restore_cached_scroll(page)
        w._turn_finished = getattr(run, "finished_at", None)
        pending_items = self._filter_pending_after_history_render(run) if page is None else run.pending
        self.replay.extend(pending_items)
        run.pending.clear()
        run.page = None
        run.waiting = False
        w._keep_animating()
        w._drain()
        # 后台已结束的短尾队列（如最后一段文本 + Finished）若刚好卡在 8ms 预算边上，
        # 补排至 Finished 落账，避免切回已完成的会话时短暂显示「停止」态。
        if not run.running and self.replay and len(self.replay) <= 16:
            for _ in range(4):
                if not self.replay:
                    break
                w._drain()
        return True

    def finished(self):
        run = self.current()
        if run is not None:
            self.runs.pop(session_key(run.controller.project, run.controller.session_id), None)

    def cancel_all(self):
        for run in self.runs.values():
            if getattr(run, "released", False):
                continue
            run.runner.cancel()
            for item in run.pending:
                if isinstance(item, (events.PermissionNeeded, events.PreviewRequested)):
                    item.reject()

    def close(self):
        for run in self.runs.values():
            if getattr(run, "released", False):
                continue  # 常驻资源与用量在回收时已经落定
            if not run.running and run.controller.session_id is not None:
                self._persist_finished_usage(run)
            run.controller.close()
            if run.page is not None:
                run.page.transcript.deleteLater()
        self.runs.clear()
        self.replay.clear()

    def _persist_finished_usage(self, run):
        """把后台轮攒下的用量写进档案。

        前台轮收尾时就落盘了；在后台跑完的轮没有那一刻，只有这里（回收时）与
        ``close()`` 两个机会。总量 = 切走时会话已有的用量 + 后台这一轮各条事件带来的增量。
        """
        state = getattr(run, "state", None)
        fields = getattr(run, "fields", None) or {}
        if state is not None and getattr(state, "usage", None) is not None:
            base_in, base_out, base_cr, base_cw = state.usage
            total_in = int(base_in or 0)
            total_out = int(base_out or 0)
            cache_read = int(base_cr or 0)
            cache_write = int(base_cw or 0)
            last_input = getattr(state, "last_input", None)
        else:
            total_in = int(fields.get("total_input_tokens", 0) or 0)
            total_out = int(fields.get("total_output_tokens", 0) or 0)
            cache_read = int(fields.get("cache_read_tokens", 0) or 0)
            cache_write = int(fields.get("cache_write_tokens", 0) or 0)
            last_input = fields.get("last_input_tokens")
        for item in getattr(run, "pending", ()) or ():
            if isinstance(item, events.Usage):
                total_in += int(getattr(item, "input_tokens", 0) or 0)
                total_out += int(getattr(item, "output_tokens", 0) or 0)
            elif isinstance(item, events.ModelEvent):
                ev = item.event
                has_input = bool(
                    getattr(ev, "input_tokens", 0)
                    or getattr(ev, "cache_read", 0)
                    or getattr(ev, "cache_write", 0)
                )
                total_in += int(getattr(ev, "input_tokens", 0) or 0)
                total_out += int(getattr(ev, "output_tokens", 0) or 0)
                if has_input and getattr(ev, "usage_purpose", "") != "reply_review":
                    step_cr = max(0, int(getattr(ev, "cache_read", 0) or 0))
                    step_cw = max(0, int(getattr(ev, "cache_write", 0) or 0))
                    step_in = max(0, int(getattr(ev, "input_tokens", 0) or 0))
                    last_input = (
                        max(0, step_in - step_cr)
                        if getattr(ev, "input_includes_cache", False)
                        else max(0, step_in + step_cw)
                    )
                    cache_read = step_cr
                    cache_write = step_cw
        usage = (total_in, total_out, cache_read, cache_write)
        if any(usage):
            run.controller.save_stats(
                usage=usage,
                last_input=last_input,
            )
