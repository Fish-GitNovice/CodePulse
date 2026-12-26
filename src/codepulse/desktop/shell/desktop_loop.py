"""桌面宿主的「一轮请求」骨架：worker 线程 + 共享事件循环 + 会话落盘。

这一层原本长在 tkinter 版 `desktop.py` 的 `DesktopApp` 上，玻璃界面
（`desktop_glass.SilverDesktopApp`）靠类属性别名把它借过来用——于是 QWidget
被当成 tk 宿主，方法体里读的一堆 `self.xxx` 在全仓两套界面之间隐式共享，漏设
一个属性只会在某轮请求中途抛 `AttributeError`，而且报错落在已经不用的旧模块里。

现在改成显式的 mixin：宿主继承 `TurnRunner`，由宿主提供下列属性/方法，本模块
只负责「起线程、跑 Agent、把事件塞进队列、收尾落盘」。

宿主契约（子类必须准备好这些）：
    messages           queue.Queue —— 与 GUI 线程之间的唯一通道
    project            Path        —— 当前项目根
    conversation       Conversation
    providers          列表，元素带 .model / .name
    provider_index     int
    session_id         str | None
    _ask_permission    协程，签名 (request) -> str
    register_extra_tools / enabled_tools / plan_mode / permission_mode /
    max_iterations / context_runtime / file_history / active_skills /
    hook_engine / _turn_attachment_context / _cancel_requested
                       —— 均为可选，缺失时按 getattr 默认值走

本模块不 import 任何 GUI 库：tkinter 与 PySide6 都能用它。
"""

from __future__ import annotations

from codepulse.desktop import desktop_events as events

import asyncio
import concurrent.futures
from dataclasses import dataclass
import inspect
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Protocol, runtime_checkable
import warnings

from codepulse import __version__
from codepulse.agent import Agent, AgentOptions, AgentRuntime
from codepulse.agent.contracts import CANCELLED_NOTICE, CoreSessionService, ERROR_NOTICE, Event, MAX_ITERATIONS
# 能力模式（性能挡位）的档位定义、提示词约束与 token 预算收敛在 codepulse.capability，
# 终端版与桌面端共用同一份，避免两端漂移。这里保留同名导出，历史导入路径继续可用。
from codepulse.capability import (
    CAPABILITY_DIRECTIVES,
    CAPABILITY_TOKEN_BUDGET as CAPABILITY_TOKEN_BUDGET,
    apply_output_budget,
)
from codepulse.background import background_scope
from codepulse.compact import ContextManager
from codepulse.compact.manager import CompactEvent
from codepulse.desktop.settings.desktop_mcp import DesktopMCP
from codepulse.desktop.shell.desktop_runtime import DesktopProvider, desktop_transport_config, pool_provider_client
from codepulse.tool_catalog import BUILTIN_TOOLS
from codepulse.llm import new_provider, summary_provider_for
from codepulse.permission import PermissionEngine
from codepulse.secret_guard import redact
from codepulse.sessions import save_session
from codepulse.tool import new_default_registry, with_cwd

_LOG = logging.getLogger(__name__)
_REAL_AGENT = Agent
_DEFAULT_SUMMARY_PROVIDER_FOR = summary_provider_for


def _desktop_tool_loading(registry: Any, provider: Any) -> str:
    """大窗口的协作工具集可按任务预载，其他注册表保留原策略。"""
    from codepulse.agent.tool_loading import select_tool_loading_mode

    window = int(getattr(provider, "context_window", 0) or 0)
    return select_tool_loading_mode(
        registry.definitions(),
        window,
        os.getenv("CODEPULSE_TOOL_LOADING"),
    )


def _accepts_kwarg(target: Any, name: str) -> bool:
    try:
        params = inspect.signature(target).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def prewarm_desktop_runtime() -> None:
    """后台预导入桌面首轮所需模块，消除首轮点击发送后的冷导入停顿。"""
    try:
        from codepulse.permission import PermissionEngine as _PermissionEngine  # noqa: F401
        from codepulse.prompt import build_system_prompt as _build_system_prompt  # noqa: F401
        from codepulse.tool import new_default_registry as _new_default_registry  # noqa: F401
    except Exception:
        pass


def _transport_signature(cfg: Any) -> str:
    from codepulse.request_trace import digest

    return digest({
        name: getattr(cfg, name, None)
        for name in ("protocol", "api_key", "base_url", "headers", "timeout", "max_retries")
    })


class _LazyReviewProvider:
    """按需初始化尾部审校 provider，避免未触发审校的轮次白付客户端与根证书加载开销。"""

    def __init__(self, review_config, pool, leases, *, enabled: bool = True, shared_client: Any = None) -> None:
        self._config = review_config
        self._pool = pool
        self._leases = leases
        self._provider = None
        self._pooled = False
        self._shared_client = shared_client
        self.enabled = enabled
        self._max_output_tokens = int(getattr(review_config, "max_output_tokens", 1024) or 1024)
        self.name = getattr(review_config, "name", "")
        self.model = getattr(review_config, "model", "")

    @property
    def _client(self):
        if self._provider is not None:
            return getattr(self._provider, "_client", None)
        return self._shared_client

    async def _ensure(self):
        if self._provider is None:
            transport_cfg = desktop_transport_config(self._config)
            raw = await asyncio.to_thread(new_provider, transport_cfg)
            self._pooled = await pool_provider_client(raw, transport_cfg, self._pool, self._leases)
            self._provider = DesktopProvider(raw, self._config)
        return self._provider

    async def stream(self, request):
        provider = await self._ensure()
        async for event in provider.stream(request):
            yield event

    async def close(self) -> None:
        if self._provider is not None and not self._pooled:
            await _close_quietly(self._provider, "reply_review_provider")

    aclose = close


class _LazySummaryProvider:
    """按需初始化摘要 provider，避免未触发压缩的轮次白建连接和根证书校验。"""

    def __init__(self, transport_cfg, provider_cfg, pool, leases, *, shared_client: Any = None) -> None:
        from codepulse.llm.validator import resolve_context_window
        from codepulse.reasoning import background_config, reasoning_reserve

        self._transport_cfg = transport_cfg
        self._provider_cfg = provider_cfg
        self._pool = pool
        self._leases = leases
        self._shared_client = shared_client
        self._provider = None
        self._pooled = False
        self.name = getattr(transport_cfg, "name", "")
        summary_model = str(getattr(transport_cfg, "summary_model", "") or "").strip()
        self.model = summary_model or str(getattr(transport_cfg, "model", "") or "")
        protocol = getattr(transport_cfg, "protocol", None)
        self.context_window = resolve_context_window(
            getattr(transport_cfg, "context_window", None),
            self.model,
            protocol,
        )
        bg_cfg = background_config(
            transport_cfg.for_background_model(self.model)
            if summary_model and summary_model != getattr(transport_cfg, "model", "") and hasattr(transport_cfg, "for_background_model")
            else transport_cfg,
            reset_reasoning=bool(summary_model and summary_model != getattr(transport_cfg, "model", "")),
        )
        self._reasoning_reserve = reasoning_reserve(bg_cfg)
        self.reasoning_label = ""
        self.capabilities = getattr(transport_cfg, "capabilities", frozenset())

    @property
    def _client(self):
        if self._provider is not None:
            return getattr(self._provider, "_client", None)
        return self._shared_client

    async def _ensure(self):
        if self._provider is None:
            summary_raw = await asyncio.to_thread(summary_provider_for, self._transport_cfg)
            if summary_raw is None:
                return None
            self._pooled = await pool_provider_client(summary_raw, self._transport_cfg, self._pool, self._leases)
            self._provider = DesktopProvider(summary_raw, self._provider_cfg)
        return self._provider

    def __getattr__(self, name):
        if self._provider is not None:
            return getattr(self._provider, name)
        raise AttributeError(name)

    async def stream(self, request):
        provider = await self._ensure()
        if provider is None:
            return
        async for event in provider.stream(request):
            yield event

    async def close(self) -> None:
        if self._provider is not None and not self._pooled:
            await _close_quietly(self._provider, "summary_provider")

    aclose = close


@runtime_checkable
class TurnHost(Protocol):
    """Typed contract required from hosts executing turns via ``TurnRunner``."""

    messages: Any
    project: Path
    conversation: Any
    providers: list[Any]
    provider_index: int
    session_id: str | None


@dataclass(frozen=True)
class _TurnHostOptions:
    controller: Any
    backend: Any
    pool: Any
    memory_manager: Any
    user_config_path: Any
    config_trust_path: Any
    mcp_trust_path: Any
    model_config_path: Path | None
    register_extra_tools: Callable[[Any], None] | None
    enabled_tools: Any
    permission_mode: Any
    plan_mode: bool
    capability_mode: str | None
    attachment_context: str
    active_cwd: str
    context_runtime: Any
    file_history: Any
    max_iterations: int
    active_skills: Any
    hook_engine: Any
    team_tool_filter: Callable[[str], bool] | None
    reply_review_enabled: bool = True
    custom_instructions: str = ""
    auto_checkpoints_enabled: bool = True
    auto_memory_enabled: bool = True


def _read_host_options(host: Any) -> _TurnHostOptions:
    reader = getattr(type(host), "turn_host_options", None)
    if callable(reader):
        return reader(host)
    controller = getattr(host, "session_controller", None)
    backend = getattr(host, "project_backend", None)
    config_path_fn = getattr(host, "_model_config_path", None)
    return _TurnHostOptions(
        controller=controller,
        backend=backend,
        pool=getattr(backend, "connections", None),
        memory_manager=getattr(host, "memory_manager", None),
        user_config_path=getattr(host, "user_config_path", None),
        config_trust_path=getattr(host, "config_trust_path", None),
        mcp_trust_path=getattr(host, "mcp_trust_path", None),
        model_config_path=config_path_fn() if callable(config_path_fn) else None,
        register_extra_tools=getattr(host, "register_extra_tools", None),
        enabled_tools=getattr(host, "enabled_tools", None),
        permission_mode=getattr(host, "permission_mode", None),
        plan_mode=bool(getattr(host, "plan_mode", False)),
        capability_mode=getattr(host, "capability_mode", None),
        attachment_context=str(getattr(host, "_turn_attachment_context", "") or ""),
        active_cwd=str(getattr(host, "active_cwd", "") or ""),
        context_runtime=getattr(host, "context_runtime", None),
        file_history=getattr(host, "file_history", None),
        max_iterations=getattr(host, "max_iterations", MAX_ITERATIONS),
        active_skills=getattr(host, "active_skills", None),
        hook_engine=getattr(host, "hook_engine", None),
        team_tool_filter=getattr(host, "team_tool_filter", None),
        reply_review_enabled=bool(getattr(host, "reply_review_enabled", True)),
        custom_instructions=str(getattr(host, "custom_instructions", "") or ""),
        auto_checkpoints_enabled=bool(getattr(host, "auto_checkpoints_enabled", True)),
        # worker 不一定持有整个 preferences（SessionTurn 只快照一部分），
        # 所以这里逐层兜底，而不是直接 self.preferences.xxx。
        auto_memory_enabled=bool(getattr(getattr(host, "preferences", None), "auto_memory_enabled", True)),
    )


async def _close_quietly(resource: Any, label: str) -> None:
    if resource is None:
        return
    try:
        await resource.close()
    except Exception:
        _LOG.debug("清理桌面运行时资源失败：%s", label, exc_info=True)


async def _save_turn_session(host: Any, controller: Any, provider_cfg: Any, messages: Any) -> None:
    if controller is not None and getattr(controller, "discarded", False):
        return
    try:
        if controller is not None:
            await asyncio.to_thread(
                controller.save, model=provider_cfg.model, provider=provider_cfg.name
            )
        else:
            await asyncio.to_thread(
                save_session,
                str(host.project),
                host.session_id,
                host.conversation,
                model=provider_cfg.model,
                provider=provider_cfg.name,
            )
    except Exception as exc:
        messages.put(events.Failure(f"保存会话失败：{exc}"))


def _dispatch_work(worker, coro) -> None:
    """Run a turn coroutine on the worker's shared loop when it has one.

    Minimal worker objects (older embedders and tests) have no shared loop, so
    the coroutine falls back to a private one and the loop attributes stay None.
    """
    submit = getattr(worker, "_submit_worker", None)
    if callable(submit):
        submit(coro)
        return
    worker.loop = None
    worker.task = None
    asyncio.run(coro)


class TurnRunner:
    """一次用户请求的完整生命周期，与具体 GUI 无关。"""

    def _agent_system_prompt(self, provider_cfg) -> str:
        """Terminal parity: project instructions (CODEPULSE.md) plus long-term memory."""
        from codepulse.prompt import build_system_prompt

        manager = getattr(self, "memory_manager", None)
        memory = manager.build_system_reminder() if manager is not None else ""
        catalog = getattr(self, "skills_catalog", None)
        skills_catalog = ""
        if catalog is not None:
            from codepulse.prompt import render_skills_catalog

            skills_catalog = render_skills_catalog(catalog.to_prompt_records())
        from codepulse.memory.context_trust import prompt_instructions
        instructions = (prompt_instructions(manager.project_root) if hasattr(manager, "project_root")
                        else getattr(self, "instruction_text", ""))
        capability_mode = getattr(self, "capability_mode", None)
        directive = CAPABILITY_DIRECTIVES.get(capability_mode or "", "")
        custom = str(getattr(self, "custom_instructions", "") or "").strip()
        prompt = build_system_prompt(
            self.project,
            getattr(provider_cfg, "model", ""),
            getattr(provider_cfg, "name", ""),
            instructions=instructions,
            memory=memory,
            skills_catalog=skills_catalog,
            user_instructions=custom,
            directive=directive,
        )
        # 长期团队：Lead 静态规则进 system.stable；动态队伍快照走 _dynamic_team_context 进 env_text，
        # 避免每次增删团队或队员状态变化都击穿 system.stable 的 prompt cache。
        team = getattr(self, "team_manager", None)
        if team is not None:
            from codepulse.team.coordinator import lead_prompt

            worktree_mgr = getattr(self, "worktree_manager", None)
            if worktree_mgr is None:
                worktree_mgr = getattr(getattr(self, "agent_tool", None), "worktree_mgr", None)
            prompt += lead_prompt(worktree_enabled=worktree_mgr is not None)
        return prompt

    def _dynamic_team_context(self) -> str:
        """Render volatile team snapshots for the non-cached dynamic environment tail."""
        team = getattr(self, "team_manager", None)
        if team is None:
            return ""
        teams = team.list()
        if not teams:
            return ""
        import json

        return "Current teams: " + json.dumps(
            [item.snapshot() for item in teams], ensure_ascii=False
        )

    async def _ask_permission(self, request) -> str:
        return await self._permission_through(events.bind_events(self.messages), request)

    async def _permission_through(self, sink, request) -> str:
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        sink.put(events.PermissionNeeded(request, future, loop))
        return await future

    def worker_loop(self):
        """One long-lived loop on its own thread.

        Background sub-Agent tasks have to outlive a single turn: the task
        manager creates them with ``asyncio.create_task`` and its done
        notification queue is an asyncio queue bound to the loop that made it.
        Closing a fresh loop after every turn would cancel both.
        """
        loop = getattr(self, "_worker_loop", None)
        if loop is not None and not loop.is_closed():
            return loop
        loop = asyncio.new_event_loop()
        self._worker_loop = loop

        def _run_loop() -> None:
            try:
                loop.run_forever()
            finally:
                try:
                    pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.wait_for(
                                asyncio.gather(*pending, return_exceptions=True),
                                timeout=1.0,
                            )
                        )
                except Exception:
                    pass
                try:
                    loop.run_until_complete(asyncio.wait_for(loop.shutdown_asyncgens(), timeout=0.5))
                except Exception:
                    pass
                try:
                    executor = getattr(loop, "_default_executor", None)
                    if executor is not None:
                        executor.shutdown(wait=False, cancel_futures=True)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", RuntimeWarning)
                        loop.run_until_complete(loop.shutdown_default_executor(timeout=2.0))
                except Exception:
                    pass
                try:
                    loop.close()
                except Exception:
                    pass

        thread = threading.Thread(target=_run_loop, name="codepulse-worker", daemon=True)
        thread.start()
        self._worker_thread = thread
        return loop

    def _submit_worker(self, coro):
        """Run one coroutine on the shared worker loop and wait for it."""
        loop = self.worker_loop()
        finished = concurrent.futures.Future()
        lock = getattr(self, "_worker_lock", None)
        if lock is not None:
            with lock:
                self.loop = loop
                self.task = None
        else:
            self.loop = loop
            self.task = None

        def done(task):
            try:
                finished.set_result(task.result())
            except BaseException as exc:
                finished.set_exception(exc)

        def start():
            try:
                task = loop.create_task(coro)
                if lock is not None:
                    with lock:
                        self.task = task
                else:
                    self.task = task
                task.add_done_callback(done)
                requested = getattr(self, "_cancel_requested", None)
                if requested is not None and requested.is_set():
                    task.cancel()
            except BaseException as exc:
                coro.close()
                finished.set_exception(exc)

        try:
            loop.call_soon_threadsafe(start)
        except RuntimeError:
            coro.close()
            if lock is not None:
                with lock:
                    self.loop = None
                    self.task = None
            else:
                self.loop = None
                self.task = None
            return None
        try:
            # A run_coroutine_threadsafe Future becomes cancelled immediately,
            # before its coroutine has finished unwinding. Observe the actual
            # asyncio Task so Finished cannot overtake disk commits/cleanup.
            return finished.result()
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            return None
        finally:
            if lock is not None:
                with lock:
                    self.loop = None
                    self.task = None
            else:
                self.loop = None
                self.task = None

    def _run_turn(self) -> None:
        opts = _read_host_options(self)
        controller = opts.controller
        backend = opts.backend
        pool = opts.pool
        messages = events.bind_events(self.messages, controller.identity if controller is not None else None)
        # 本轮用哪份模型配置由 `_launch_turn` 冻结：运行中换模型只影响下一轮，
        # 不能把正在跑的这轮切到新模型上。
        provider_cfg = getattr(self, "_turn_provider_config", None)
        if provider_cfg is None:
            provider_cfg = self.providers[self.provider_index]
            effective_config = getattr(self, "_effective_provider_config", None)
            if callable(effective_config):
                provider_cfg = effective_config(provider_cfg)
        cancel_requested = getattr(self, "_cancel_requested", None)
        if cancel_requested is not None and cancel_requested.is_set():
            messages.put(events.Finished())
            return

        memory_manager = opts.memory_manager

        async def work():
            provider = None
            summary_provider = None
            reply_review_provider = None
            mcp = None
            leases = []
            pooled_provider = pooled_mcp = False
            pooled_summary = pooled_review = False
            startup_started = time.perf_counter()
            startup = {}
            try:
                if controller is not None:
                    await controller.flush_checkpoints()
                if cancel_requested is not None and cancel_requested.is_set():
                    raise asyncio.CancelledError
                sandbox_root = opts.active_cwd or self.project
                registry = await asyncio.to_thread(new_default_registry, sandbox_root)
                if opts.active_cwd:
                    registry.sandbox.root_only = True
                reviewer = registry.get('review_ui')
                reviewer.config_path = opts.model_config_path
                reviewer.user_config = opts.user_config_path
                reviewer.trust_path = opts.config_trust_path
                from codepulse.tool.preview import OpenPreview
                registry.register(OpenPreview(self.project, messages, sandbox=registry.sandbox))
                for media_tool_name in ("generate_image", "generate_video"):
                    media_tool = registry.get(media_tool_name)
                    if media_tool is not None:
                        # Resolve optional media configuration only when called.
                        media_tool.user_config = opts.user_config_path
                        media_tool.fallback_config = opts.model_config_path
                        if hasattr(media_tool, "trust_path"):
                            media_tool.trust_path = opts.config_trust_path
                if callable(opts.register_extra_tools):
                    try:
                        opts.register_extra_tools(registry)
                    except Exception as exc:
                        messages.put(events.Failure(f"加载扩展工具失败：{exc}"))
                enabled = opts.enabled_tools
                if enabled is not None:
                    if 'browser' not in enabled:
                        registry.disable('open_preview')
                    # The settings dialog owns this list; MCP and Skill tools are
                    # outside it and always keep their own permission path.
                    for name in BUILTIN_TOOLS:
                        if not registry.has_registered(name):
                            continue
                        if name in enabled:
                            registry.enable(name)
                        else:
                            registry.disable(name)
                current_mode = getattr(self, "permission_mode", None) or opts.permission_mode
                permission = PermissionEngine(
                    self.project,
                    mode="plan" if opts.plan_mode else current_mode,
                    sandbox=registry.sandbox,
                )
                if controller is not None:
                    permission.bind_session_grants(controller.permission_grants)
                self.live_permission = permission
                mcp = DesktopMCP(self.project, registry,
                                 lambda request: self._permission_through(messages, request)
                                 if hasattr(self, '_permission_through') else self._ask_permission(request),
                                 lambda text: messages.put(events.Stage(text)),
                                 trust_path=opts.mcp_trust_path,
                                 session_grants=controller.mcp_session_grants if controller is not None else None,
                                 user_config=opts.user_config_path)
                needs_live = getattr(mcp, "needs_live_connect", None)
                if needs_live is None or needs_live():
                    messages.put(events.Stage("正在连接工具服务"))

                async def _connect_mcp_phase() -> None:
                    nonlocal pooled_mcp
                    connect_started = time.perf_counter()
                    if pool is not None:
                        candidate = mcp

                        async def connect_mcp():
                            try:
                                await candidate.connect()
                                return candidate
                            except BaseException:
                                await candidate.close()
                                raise

                        lease = await pool.acquire('mcp', mcp.connection_key(), connect_mcp, reusable=mcp.can_reuse)
                        leases.append(lease)
                        pooled_mcp = True
                        startup['mcp_reused'] = lease.resource is not mcp
                        if lease.resource is not mcp:
                            mcp.reuse(lease.resource)
                    else:
                        await mcp.connect()
                        startup['mcp_reused'] = False
                    startup['mcp_connect_ms'] = round((time.perf_counter() - connect_started) * 1000, 3)

                async def _prepare_providers_phase() -> None:
                    nonlocal provider, summary_provider, reply_review_provider, pooled_provider, pooled_summary
                    provider_started = time.perf_counter()
                    transport_cfg = desktop_transport_config(provider_cfg)
                    # SDK client init synchronously loads OS root CA certificates (~25-30 ms per client
                    # on Windows); build candidate providers off the shared worker event loop while MCP connects.
                    raw_provider = await asyncio.to_thread(new_provider, transport_cfg)
                    try:
                        client = getattr(raw_provider, '_client', None)
                        pooled_provider = await pool_provider_client(raw_provider, transport_cfg, pool, leases)
                        startup['http_reused'] = pooled_provider and raw_provider._client is not client
                        provider = DesktopProvider(raw_provider, provider_cfg,
                                                   attachment_context=opts.attachment_context)
                    except BaseException:
                        if provider is None:
                            await _close_quietly(raw_provider, "raw_provider")
                        raise
                    from codepulse.config import ProviderConfig
                    main_sig = _transport_signature(transport_cfg)
                    main_client = getattr(raw_provider, "_client", None)
                    review_enabled = (
                        os.getenv("CODEPULSE_REPLY_REVIEW", "1") != "0"
                        and getattr(opts, "reply_review_enabled", True)
                    )
                    if isinstance(provider_cfg, ProviderConfig):
                        from codepulse.reasoning import background_config, reasoning_active

                        review_config = background_config(provider_cfg, max_output_tokens=1024)
                        review_transport = desktop_transport_config(review_config)
                        shared_review_client = (
                            main_client if _transport_signature(review_transport) == main_sig else None
                        )
                        reply_review_provider = _LazyReviewProvider(
                            review_config,
                            pool,
                            leases,
                            enabled=review_enabled,
                            shared_client=shared_review_client,
                        )
                        needs_summary = (
                            summary_provider_for is not _DEFAULT_SUMMARY_PROVIDER_FOR
                            or bool(str(getattr(transport_cfg, "summary_model", "") or "").strip())
                            or reasoning_active(transport_cfg)
                        )
                        if needs_summary:
                            summary_provider = _LazySummaryProvider(
                                transport_cfg,
                                provider_cfg,
                                pool,
                                leases,
                                shared_client=main_client,
                            )
                    else:
                        summary_raw = await asyncio.to_thread(summary_provider_for, transport_cfg)
                        if summary_raw is not None:
                            try:
                                pooled_summary = await pool_provider_client(summary_raw, transport_cfg, pool, leases)
                                summary_provider = DesktopProvider(summary_raw, provider_cfg)
                            except BaseException:
                                if summary_provider is None:
                                    await _close_quietly(summary_raw, "summary_provider")
                                raise
                    startup['provider_prepare_ms'] = round((time.perf_counter() - provider_started) * 1000, 3)

                mcp_task = asyncio.create_task(_connect_mcp_phase())
                prov_task = asyncio.create_task(_prepare_providers_phase())
                try:
                    await asyncio.gather(mcp_task, prov_task)
                except BaseException:
                    for pending in (mcp_task, prov_task):
                        if not pending.done():
                            pending.cancel()
                    await asyncio.gather(mcp_task, prov_task, return_exceptions=True)
                    raise
                tool_count = registry.count()
                self.tool_count = tool_count
                summary = [
                    (name, f"已连接 · {len(mcp.manager.tools_of(name))} 个工具")
                    for name in mcp.manager.clients
                ]
                summary += [
                    (name, f"就绪（按需启动） · {len(mcp.manager.tools_of(name))} 个工具")
                    for name in getattr(mcp.manager, "lazy_servers", {})
                    if name not in mcp.manager.clients
                ]
                summary += [
                    (name, f"连接失败 · {error}") for name, error in mcp.manager.errors.items()
                ]
                self.mcp_summary = summary
                # 能力模式的底层生效：按档位改写单轮 token 预算（硬约束）。快速档压到
                # 1024，极致档放大到 8192；均匀档不覆盖、沿用 config 原值。三个 provider
                # 都读 self._max_output_tokens，直接改底层 provider 实例即可。
                apply_output_budget(provider, opts.capability_mode)
                # Sub-Agent 工具在调用时才读这些引用，所以它们要指向本轮真实的
                # provider / 注册表 / 权限引擎，而不是某一份启动期快照。
                self.live_provider = provider
                self.live_summary_provider = summary_provider
                self.live_registry = registry
                self.live_permission = permission
                permission_prompt = lambda request: self._permission_through(messages, request)
                if backend is not None:
                    sub_host = self._subagent_host()
                    if sub_host is not None:
                        child_sink = self.messages.bind(events.EventScope(
                            self.project, controller.identity.session_id, controller.identity.generation)
                            if controller is not None else events.EventScope(self.project))
                        sub_host.permission_prompt = lambda request: self._permission_through(child_sink, request)
                        backend.host = sub_host
                live_window = int(getattr(provider, "context_window", 0) or 0)
                if live_window:
                    self.context_window = live_window
                if isinstance(self.messages, events.EventQueue):
                    messages.put(events.TurnStateSync(
                        tool_count=tool_count,
                        mcp_summary=tuple(summary),
                        context_window=live_window,
                        live_provider=provider,
                        live_registry=registry,
                        live_permission=permission,
                    ))
                messages.put(events.Stage("正在连接模型"))
                prompt_builder = getattr(self, "_agent_system_prompt", None)
                system_prompt = prompt_builder(provider_cfg) if callable(prompt_builder) else None
                # 进入 Worktree 后本轮的工作目录换成副本路径：cwd 决定 Agent 采集的
                # 环境与权限判定的基准，with_cwd 让工具的相对路径也跟着走。两者必须
                # 用同一个值，否则会出现"环境说是 A、文件写进 B"的分叉。
                active_cwd = opts.active_cwd
                factory = controller.create_agent if controller is not None else Agent
                prompt_cb = permission_prompt if hasattr(self, "_permission_through") else self._ask_permission
                tool_loading = _desktop_tool_loading(registry, provider) if _accepts_kwarg(Agent, "tool_loading") else None
                if Agent is _REAL_AGENT:
                    agent_options = AgentOptions(
                        cwd=active_cwd or str(self.project),
                        version=__version__,
                        max_iterations=opts.max_iterations,
                        tool_loading=tool_loading,
                    )
                    agent_runtime = AgentRuntime(
                        permission_engine=permission,
                        permission_prompt=prompt_cb,
                        context_runtime=None if controller is not None else opts.context_runtime,
                        file_history=(None if (controller is not None or not opts.auto_checkpoints_enabled)
                                      else opts.file_history),
                        active_skills=opts.active_skills,
                        hook_engine=opts.hook_engine,
                        tool_filter=opts.team_tool_filter,
                        summary_provider=summary_provider,
                        reply_review_provider=reply_review_provider,
                    )
                    extra = {"agent_factory": Agent} if controller is not None else {}
                    self.agent = factory(
                        provider,
                        registry,
                        system_prompt,
                        options=agent_options,
                        runtime=agent_runtime,
                        **extra,
                    )
                else:
                    # 测试替身常直接声明 `permission_engine` 或检查 `max_iterations` 关键字参数。
                    options: dict[str, Any] = {"agent_factory": Agent} if controller is not None else {
                        "context_runtime": opts.context_runtime,
                        "file_history": (opts.file_history if opts.auto_checkpoints_enabled else None)}
                    if tool_loading is not None:
                        options["tool_loading"] = tool_loading
                    self.agent = factory(provider, registry, system_prompt,
                                       cwd=active_cwd or str(self.project),
                                       version=__version__, permission_engine=permission,
                                       permission_prompt=prompt_cb,
                                       max_iterations=opts.max_iterations,
                                       active_skills=opts.active_skills,
                                       hook_engine=opts.hook_engine,
                                       tool_filter=opts.team_tool_filter,
                                       summary_provider=summary_provider, reply_review_provider=reply_review_provider, **options)
                from codepulse.model_scope import execution_source
                self.agent.model_source = execution_source(self)
                self.agent.turn_id = getattr(controller, 'turn_id', '')
                if hasattr(self, "_dynamic_team_context"):
                    self.agent.dynamic_context_fn = self._dynamic_team_context
                retry_note = str(getattr(self, '_retry_continuation_note', '') or '')
                if retry_note:
                    self.agent._initial_continuation_note = retry_note
                    self._retry_continuation_note = ''
                if memory_manager is not None and opts.auto_memory_enabled:
                    from codepulse.memory.automatic import AutomaticMemory
                    services = getattr(self, '_automatic_memory_services', None)
                    if not isinstance(services, list):
                        services = self._automatic_memory_services = []
                    services[:] = [item for item in services if item.manager is memory_manager
                                   or (item.task is not None and not item.task.done())]
                    service = next((item for item in services if item.manager is memory_manager
                                    and item.config == provider_cfg), None)
                    if service is None:
                        service = AutomaticMemory(memory_manager, provider_cfg)
                        services.append(service)
                    _mem_session_dir = getattr(getattr(self.agent, 'context_manager', None), 'runtime', None)
                    _mem_trace_dir = getattr(_mem_session_dir, 'session_dir', None)
                    _mem_turn_id = str(getattr(self.agent, 'turn_id', '') or '')

                    def _submit_auto_memory(conv, *, _svc=service, _sdir=_mem_trace_dir, _tid=_mem_turn_id):
                        return _svc.submit(conv, session_dir=_sdir, turn_id=_tid)

                    self.agent.on_loop_complete = _submit_auto_memory
                self.agent.trace_context = {'mcp_connections': {
                    **{name: 'connected' for name in mcp.manager.clients},
                    **{name: 'lazy' for name in getattr(mcp.manager, "lazy_servers", {}) if name not in mcp.manager.clients},
                    **{name: 'failed' for name in mcp.manager.errors}}, 'startup': {
                        **startup, 'duration_ms': round((time.perf_counter() - startup_started) * 1000, 3)}}
                _bg_session_id = (
                    getattr(getattr(controller, "identity", None), "session_id", "")
                    or getattr(controller, "session_id", "")
                    or getattr(self, "session_id", "")
                )
                with with_cwd(active_cwd), background_scope(self.project, _bg_session_id):
                    service = CoreSessionService(self.agent, self.conversation)
                    self.core_service = service
                    stream = (
                        controller.run(self.agent, service=service)
                        if controller is not None
                        else service.run_turn(mode=None)
                    )
                    async for event in stream:
                        messages.put(events.ModelEvent(event))
            except asyncio.CancelledError:
                if self.conversation.history and self.conversation.history[-1].role == "user":
                    self.conversation.add_assistant(CANCELLED_NOTICE)
                messages.put(events.Cancelled())
            except Exception as exc:
                safe_error = redact(f"{type(exc).__name__}: {exc}")[0]
                if self.conversation.history and self.conversation.history[-1].role == "user":
                    self.conversation.add_assistant(ERROR_NOTICE, turn_status='failed',
                                                    turn_error=safe_error)
                messages.put(events.Failure(safe_error))
            finally:
                # 每一步独立兜底：任何一步抛异常都不能跳过后面的资源释放。
                if pool is not None:
                    try:
                        await pool.release(leases, background_active=backend.background_active())
                    except Exception:
                        _LOG.debug("释放项目连接池租约失败", exc_info=True)
                if backend is not None:
                    try:
                        await backend.release_resources(
                            None if pooled_provider else provider,
                            None if pooled_mcp else mcp,
                            None if pooled_summary else summary_provider,
                        )
                    except Exception:
                        _LOG.debug("释放项目后台资源失败", exc_info=True)
                else:
                    await _close_quietly(mcp, "mcp")
                    await _close_quietly(provider, "provider")
                    if not pooled_summary:
                        await _close_quietly(summary_provider, "summary_provider")
                if not pooled_review:
                    await _close_quietly(reply_review_provider, "reply_review_provider")
                await _save_turn_session(self, controller, provider_cfg, messages)

        try:
            _dispatch_work(self, work())
        finally:
            self.agent = None
            messages.put(events.Finished())

    def _run_compact(self, provider_cfg) -> None:
        """Manual /compact on a worker thread; the history is rewritten in place."""

        controller = getattr(self, "session_controller", None)
        messages = events.bind_events(self.messages, controller.identity if controller is not None else None)
        async def work():
            provider = None
            summary_provider = None
            try:
                runtime = getattr(self, "context_runtime", None)
                if runtime is None:
                    messages.put(events.Failure("当前会话没有上下文运行时，无法压缩。"))
                    return
                if not self.conversation.history:
                    messages.put(events.CommandOutput("当前没有可压缩的对话。", False))
                    return
                registry = await asyncio.to_thread(new_default_registry, self.project)
                transport_cfg = desktop_transport_config(provider_cfg)
                raw_provider = await asyncio.to_thread(new_provider, transport_cfg)
                provider = DesktopProvider(raw_provider, provider_cfg)
                summary_raw = await asyncio.to_thread(summary_provider_for, transport_cfg)
                if summary_raw is not None:
                    summary_provider = DesktopProvider(summary_raw, provider_cfg)
                manager = ContextManager(provider, runtime, summary_provider=summary_provider)
                before = self.conversation.estimate_tokens()
                messages.put(events.ModelEvent(Event(compact=CompactEvent("manual", "before", before))))
                replaced = await manager.acompact(self.conversation, registry.definitions(), reason="manual")
                if not replaced:
                    # 压缩必须真的变小才替换：没有替换就如实上报，不能报"压缩完成"，
                    # 也不要借用 events.Failure 去污染上一条已完成回复的错误卡片。
                    detail = manager.last_error or "压缩未产生更小的上下文。"
                    messages.put(events.ModelEvent(Event(compact=CompactEvent("manual", "failed", before, error=detail))))
                    return
                after = self.conversation.estimate_tokens()
                messages.put(events.ModelEvent(Event(compact=CompactEvent("manual", "after", before, after))))
            except asyncio.CancelledError:
                messages.put(events.Cancelled())
            except Exception as exc:
                detail = redact(str(exc) or type(exc).__name__)[0]
                messages.put(events.ModelEvent(Event(compact=CompactEvent(
                    "manual", "failed", self.conversation.estimate_tokens(), error=detail))))
            finally:
                await _close_quietly(provider, "compact_provider")
                await _close_quietly(summary_provider, "compact_summary_provider")
                if self.session_id is not None:
                    await _save_turn_session(self, controller, provider_cfg, messages)

        try:
            _dispatch_work(self, work())
        finally:
            self.agent = None
            messages.put(events.Finished())


__all__ = ["TurnHost", "TurnRunner"]
