"""Canonical sync/async session runtime assembler shared across all entrypoints.

Consolidates turn-level Agent wiring (``create_turn_agent``) and full session
service construction (``build_session_service`` / ``abuild_session_service``)
so Headless CLI, Web SSE server, JSONL stdio daemon, and TUI share one
assembly pipeline without configuration drift.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
import weakref

from .. import __version__, sessions
from ..conversation import Conversation
from ..permission.models import PermissionMode

if TYPE_CHECKING:  # pragma: no cover
    from ..acceptance import ArtifactContract
    from .controller import SessionController
    from .runtime_pool import ProjectRuntime, ProjectRuntimePool

_LOG = logging.getLogger(__name__)


class MCPConnectTimeoutError(TimeoutError):
    """Raised when ``abuild_session_service`` exceeds ``SessionBuildSpec.mcp_timeout``."""


@dataclass(frozen=True)
class SessionBuildSpec:
    """Normalized specification consumed by the unified session runtime assembler."""

    cwd: Path
    model: str = ""
    permission_mode: str = "default"
    permission_prompt: Callable[[Any], Awaitable[str]] | None = None
    max_turns: int | None = None
    allowed_tools: list[str] | None = None
    denied_tools: tuple[str, ...] = ("ask_user",)
    session_id: str | None = None
    conversation: Conversation | None = None
    synced: bool = False
    enable_subagents: bool = True
    enable_mcp: bool = False
    project_runtime: ProjectRuntime | None = None
    runtime_pool: ProjectRuntimePool | None = None
    # Extended async / headless options (all optional with backwards-compatible defaults)
    reasoning: str = ""
    turn_limits: Any = None
    enable_session: bool = True
    resume_session_id: str = ""
    enable_reply_review: bool = True
    standalone_subagents: bool = False
    dispatch_session_hooks: bool = False
    save_on_cleanup: bool = True
    version: str = ""
    mcp_timeout: float | None = None
    mcp_policy: dict[str, Any] | None = None
    provider_config: Any = None
    config_loader: Callable[[Path], Any] | None = None
    provider_factory: Callable[[Any], Any] | None = None
    summary_factory: Callable[[Any], Any] | None = None
    reply_review_factory: Callable[[Any], Any] | None = None
    mcp_connector: Callable[..., Awaitable[tuple[Any, list[str]]]] | None = None
    mcp_snapshotter: Callable[..., dict[str, Any]] | None = None
    # Host only. Never derive acceptance callbacks from model or project text.
    artifact_contract: ArtifactContract | None = None
    verify_source_versions: bool = False


@dataclass
class _PreparedSyncSession:
    """Intermediate synchronous state before optional async MCP connection."""

    cwd: Path
    selected: Any
    build_provider: Callable[[Any], Any]
    pooled_runtime: ProjectRuntime | None
    evicted_runtimes: list[ProjectRuntime]
    owned_backend: Any
    provider: Any
    summary_provider: Any
    reply_review_provider: Any
    registry: Any
    active_skills: Any
    skill_catalog: Any
    hook_engine: Any
    shared_hook_engine: Any
    memory_manager: Any


def _make_subagent_provider_factory(
    selected: Any,
    build_provider: Callable[[Any], Any],
) -> Callable[[str], Any]:
    """Create a cycle-free subagent provider factory closed only over frozen config."""

    def _factory(requested_model: str) -> Any:
        if not requested_model:
            return None
        switcher = getattr(selected, "for_subagent_model", None)
        if not callable(switcher):
            return None
        switched = switcher(requested_model)
        return build_provider(switched) if switched is not None else None

    return _factory


def create_turn_agent(
    *,
    provider: Any,
    registry: Any,
    system: Any,
    cwd: str | Path,
    permission_engine: Any,
    permission_prompt: Callable[[Any], Awaitable[str]] | None = None,
    controller: SessionController | None = None,
    max_iterations: int | None = None,
    allowed_tools: list[str] | None = None,
    denied_tools: list[str] | tuple[str, ...] | None = None,
    turn_limits: Any = None,
    version: str = "",
    active_skills: Any = None,
    hook_engine: Any = None,
    tool_filter: Callable[[str], bool] | None = None,
    on_loop_complete: Any = None,
    summary_provider: Any = None,
    reply_review_provider: Any = None,
    agent_factory: Any = None,
) -> Any:
    """Single canonical factory wiring ``AgentOptions`` + ``AgentRuntime`` + ``Agent``."""
    from ..agent import Agent, AgentOptions, AgentRuntime
    from ..agent.types import MAX_ITERATIONS

    resolved_max = (
        max_iterations
        if max_iterations is not None and max_iterations > 0
        else MAX_ITERATIONS
    )
    options = AgentOptions(
        version=version or __version__,
        cwd=str(cwd),
        max_iterations=resolved_max,
        allowed_tools=list(allowed_tools) if allowed_tools is not None else None,
        denied_tools=list(denied_tools) if denied_tools is not None else None,
        turn_limits=turn_limits,
    )
    runtime = AgentRuntime(
        permission_engine=permission_engine,
        permission_prompt=permission_prompt,
        on_loop_complete=on_loop_complete,
        active_skills=active_skills,
        hook_engine=hook_engine,
        tool_filter=tool_filter,
        summary_provider=summary_provider,
        reply_review_provider=reply_review_provider,
    )
    if controller is not None:
        return controller.create_agent(
            provider,
            registry,
            system,
            options=options,
            runtime=runtime,
            agent_factory=agent_factory,
        )
    factory = agent_factory or Agent
    return factory(provider, registry, system, options=options, runtime=runtime)


def _close_provider_best_effort_sync(resource: Any) -> None:
    if resource is None:
        return
    from ..runtime_services import close_provider

    try:
        asyncio.get_running_loop().create_task(close_provider(resource))
    except RuntimeError:
        close_sync = getattr(resource, "close", None)
        if callable(close_sync):
            try:
                outcome = close_sync()
                if asyncio.iscoroutine(outcome):
                    outcome.close()
            except Exception:
                pass


def _abort_prepared_sync(prep: _PreparedSyncSession) -> None:
    if prep.pooled_runtime is not None:
        prep.pooled_runtime.release_turn()
    if (
        prep.hook_engine is not None
        and prep.hook_engine is not prep.shared_hook_engine
        and hasattr(prep.hook_engine, "set_subagent_runner")
    ):
        prep.hook_engine.set_subagent_runner(None)
    if prep.owned_backend is not None:
        _close_provider_best_effort_sync(prep.owned_backend)
    for res in (prep.reply_review_provider, prep.summary_provider, prep.provider):
        _close_provider_best_effort_sync(res)


async def _abort_prepared_async(prep: _PreparedSyncSession, mcp_manager: Any = None) -> None:
    from ..runtime_services import close_provider

    try:
        if (
            prep.hook_engine is not None
            and prep.hook_engine is not prep.shared_hook_engine
            and hasattr(prep.hook_engine, "set_subagent_runner")
        ):
            prep.hook_engine.set_subagent_runner(None)
        if mcp_manager is not None:
            await asyncio.gather(mcp_manager.close(), return_exceptions=True)
        if prep.owned_backend is not None:
            await asyncio.gather(prep.owned_backend.close(), return_exceptions=True)
        await asyncio.gather(
            close_provider(prep.reply_review_provider),
            close_provider(prep.summary_provider),
            close_provider(prep.provider),
            *(rt.close() for rt in prep.evicted_runtimes),
            return_exceptions=True,
        )
    finally:
        if prep.pooled_runtime is not None:
            prep.pooled_runtime.release_turn()


def _prepare_sync_session(spec: SessionBuildSpec) -> _PreparedSyncSession:
    """Resolve config, providers, registry, skills, hooks, and optional pooled runtime."""
    from ..config import load_effective, select_provider
    from ..hook import load_with_pending as load_hooks_with_pending
    from ..llm import lazy_reply_review_provider_for, lazy_summary_provider_for, new_provider
    from ..memory.manager import MemoryManager
    from ..skills import ActiveSkills, load_catalog_with_pending
    from ..tool import LoadSkillTool, new_default_registry
    from .backends import ProjectBackend

    cwd = Path(spec.cwd).resolve()
    if spec.provider_config is not None:
        selected = spec.provider_config
    else:
        loader = spec.config_loader or load_effective
        providers = loader(cwd).providers
        if not providers:
            raise RuntimeError("尚未配置任何模型提供商")
        selected = select_provider(providers, spec.model)
    if spec.reasoning:
        from ..reasoning import with_reasoning_level

        selected = with_reasoning_level(selected, spec.reasoning)

    pooled_runtime = spec.project_runtime
    evicted_runtimes: list[ProjectRuntime] = []
    if pooled_runtime is None and spec.runtime_pool is not None:
        pooled_runtime, evicted_runtimes = spec.runtime_pool.acquire(cwd)
    if pooled_runtime is not None:
        pooled_runtime.acquire_turn()

    build_provider = spec.provider_factory or new_provider
    build_summary = spec.summary_factory or lazy_summary_provider_for
    build_review = spec.reply_review_factory or (
        lazy_reply_review_provider_for if spec.enable_reply_review else None
    )

    provider = None
    summary_provider = None
    reply_review_provider = None
    owned_backend = None
    hook_engine: Any = None
    shared_hook_engine = pooled_runtime.hook_engine if pooled_runtime is not None else None
    try:
        provider = build_provider(selected)
        summary_provider = build_summary(selected)
        reply_review_provider = build_review(selected) if build_review is not None else None
        registry = new_default_registry(cwd)
        active_skills = ActiveSkills()
        if pooled_runtime is not None:
            skill_catalog = pooled_runtime.skill_catalog
            base_hooks = pooled_runtime.hook_engine
            hook_engine = (
                base_hooks.for_session()
                if base_hooks is not None and hasattr(base_hooks, "for_session")
                else base_hooks
            )
            from ..user_scope import resolve_user_key

            tid, uid = resolve_user_key()
            rt_mem = pooled_runtime.memory_manager
            if (getattr(rt_mem, "tenant_id", ""), getattr(rt_mem, "user_id", "")) == (tid, uid):
                memory_manager = rt_mem
            else:
                memory_manager = MemoryManager(cwd)
        else:
            skill_catalog, _pending_skills = load_catalog_with_pending(cwd)
            hook_engine, _pending_hooks = load_hooks_with_pending(cwd)
            memory_manager = MemoryManager(cwd)
        registry.register(LoadSkillTool(skill_catalog, active_skills, registry))

        if spec.enable_subagents and spec.standalone_subagents and pooled_runtime is None:
            try:
                from ..worktree import Manager as WorktreeManager

                worktree_mgr: Any = WorktreeManager(str(cwd))
            except (ValueError, OSError):
                worktree_mgr = None
            owned_backend = ProjectBackend(cwd, worktree_manager=worktree_mgr)
            for extra_tool in owned_backend.agent_tools:
                if not registry.has_registered(extra_tool.name):
                    registry.register(extra_tool)

        return _PreparedSyncSession(
            cwd=cwd,
            selected=selected,
            build_provider=build_provider,
            pooled_runtime=pooled_runtime,
            evicted_runtimes=evicted_runtimes,
            owned_backend=owned_backend,
            provider=provider,
            summary_provider=summary_provider,
            reply_review_provider=reply_review_provider,
            registry=registry,
            active_skills=active_skills,
            skill_catalog=skill_catalog,
            hook_engine=hook_engine,
            shared_hook_engine=shared_hook_engine,
            memory_manager=memory_manager,
        )
    except BaseException:
        if pooled_runtime is not None:
            pooled_runtime.release_turn()
        if (
            hook_engine is not None
            and hook_engine is not shared_hook_engine
            and hasattr(hook_engine, "set_subagent_runner")
        ):
            hook_engine.set_subagent_runner(None)
        if owned_backend is not None:
            _close_provider_best_effort_sync(owned_backend)
        for res in (reply_review_provider, summary_provider, provider):
            _close_provider_best_effort_sync(res)
        raise


class _ProviderCloser:
    def __init__(self, target: Any) -> None:
        self._target = target

    async def close(self) -> None:
        from ..runtime_services import close_provider

        await close_provider(self._target)


def _make_cleanup(
    *,
    controller: SessionController | None,
    conv: Conversation,
    agent: Any,
    selected_model: str,
    selected_name: str,
    save_on_cleanup: bool,
    hook_engine: Any,
    shared_hook_engine: Any,
    hook_binding: Any,
    session_id: str,
    cwd_str: str,
    pooled_runtime: ProjectRuntime | None,
    owned_backend: Any,
    mcp_manager: Any,
    reply_review_provider: Any,
    summary_provider: Any,
    provider: Any,
    evicted_runtimes: list[ProjectRuntime],
) -> Callable[[], Awaitable[None]]:
    """Build a cycle-free async teardown closure for a session service."""

    async def _cleanup() -> None:
        from ..hook import Event as HookEvent
        from ..runtime_services import close_provider

        try:
            if (
                save_on_cleanup
                and controller is not None
                and (controller.writer is not None or controller.persistence_error is not None)
            ):
                try:
                    await asyncio.to_thread(controller.save, model=selected_model, provider=selected_name)
                except Exception as exc:
                    controller.persistence_error = exc
                    conv.persistence_error = exc
                    _LOG.warning("会话收尾保存失败", exc_info=True)
            if hook_binding is not None:
                try:
                    await hook_binding.dispatch(
                        HookEvent.SESSION_END,
                        {"session_id": session_id, "cwd": cwd_str, "reason": "other"},
                    )
                except Exception:
                    _LOG.debug("session hook_binding SESSION_END failed", exc_info=True)
            if hook_engine is not None and hasattr(hook_engine, "drain_on_exit"):
                try:
                    await hook_engine.drain_on_exit()
                except Exception:
                    _LOG.debug("session hook_engine drain failed", exc_info=True)
            if (
                hook_engine is not None
                and hook_engine is not shared_hook_engine
                and hasattr(hook_engine, "set_subagent_runner")
            ):
                hook_engine.set_subagent_runner(None)
            agent._subagent_host = None
            agent._project_backend = None
            if owned_backend is not None:
                owned_backend.host = None
                try:
                    await owned_backend.close()
                except Exception:
                    _LOG.debug("owned ProjectBackend close failed", exc_info=True)
            if mcp_manager is not None:
                try:
                    await mcp_manager.close()
                except Exception:
                    _LOG.debug("MCPManager close failed", exc_info=True)
            if pooled_runtime is not None:
                await pooled_runtime.backend.release_resources(
                    _ProviderCloser(reply_review_provider) if reply_review_provider is not None else None,
                    _ProviderCloser(summary_provider) if summary_provider is not None else None,
                    _ProviderCloser(provider) if provider is not None else None,
                )
                if evicted_runtimes:
                    await asyncio.gather(*(rt.close() for rt in evicted_runtimes), return_exceptions=True)
            else:
                await asyncio.gather(
                    close_provider(reply_review_provider),
                    close_provider(summary_provider),
                    close_provider(provider),
                    *(rt.close() for rt in evicted_runtimes),
                    return_exceptions=True,
                )
            if controller is not None:
                controller.close(close_journals=True)
        finally:
            if pooled_runtime is not None:
                pooled_runtime.release_turn()

    return _cleanup


def _wire_subagent_host(
    prep: _PreparedSyncSession,
    spec: SessionBuildSpec,
    *,
    engine: Any,
    prompt_cb: Callable[[Any], Awaitable[str]],
    system: Any,
    controller: SessionController | None,
) -> tuple[Any, Any]:
    """Create and register a session-scoped ``SubAgentHost`` when subagents are enabled."""
    from ..agent.agent_tool import SubAgentHost
    from ..agent.types import MAX_ITERATIONS

    backend = prep.pooled_runtime.backend if prep.pooled_runtime is not None else prep.owned_backend
    if not (spec.enable_subagents and backend is not None):
        return None, None
    resolved_max_turns = spec.max_turns if spec.max_turns is not None and spec.max_turns > 0 else MAX_ITERATIONS
    session_host = SubAgentHost(
        provider=prep.provider,
        registry=prep.registry,
        permission_engine=engine,
        permission_prompt=prompt_cb,
        hook_engine=prep.hook_engine,
        version=spec.version or __version__,
        cwd=str(prep.cwd),
        system_prompt=system,
        max_iterations=resolved_max_turns,
        file_history=controller.file_history if controller is not None else None,
        provider_factory=_make_subagent_provider_factory(prep.selected, prep.build_provider),
        summary_provider=prep.summary_provider,
        active_skills=prep.active_skills,
    )
    if prep.pooled_runtime is not None:
        session_host_ref = weakref.ref(session_host)

        def _get_session_host() -> SubAgentHost | None:
            return session_host_ref()

        session_agent_tool = prep.pooled_runtime.backend.agent_tool_for(_get_session_host)
        if not prep.registry.has_registered(session_agent_tool.name):
            prep.registry.register(session_agent_tool)
        for extra_tool in (*prep.pooled_runtime.backend.agent_tools, *prep.pooled_runtime.backend.team_tools):
            if extra_tool.name == session_agent_tool.name:
                continue
            if not prep.registry.has_registered(extra_tool.name):
                prep.registry.register(extra_tool)
    return session_host, backend


def _bind_controller_and_conversation(
    prep: _PreparedSyncSession,
    spec: SessionBuildSpec,
) -> tuple[SessionController | None, Conversation, str, Any]:
    """Bind a persistent ``SessionController`` or return an ephemeral ``Conversation``."""
    from .controller import SessionController
    from .hooks import HookBinding

    if not spec.enable_session:
        conv = spec.conversation if spec.conversation is not None else Conversation()
        return None, conv, "", None
    controller = SessionController(prep.cwd)
    try:
        if spec.conversation is not None:
            conv, bound_sid, synced = spec.conversation, spec.session_id, spec.synced
        elif spec.resume_session_id:
            meta, conv = sessions.load_session(str(prep.cwd), spec.resume_session_id)
            bound_sid, synced = meta.session_id, True
        else:
            conv, bound_sid, synced = Conversation(), spec.session_id, spec.synced
        controller.bind(
            prep.cwd,
            conv,
            session_id=bound_sid,
            active_skills=prep.active_skills,
            hook_engine=prep.hook_engine,
            synced=synced,
        )
        session_id = controller.runtime.session_id
        hook_binding = (
            HookBinding(prep.hook_engine, controller.runtime)
            if spec.dispatch_session_hooks and prep.hook_engine is not None
            else None
        )
        return controller, conv, session_id, hook_binding
    except BaseException:
        controller.close(close_journals=True)
        raise


def _finalize_session(
    prep: _PreparedSyncSession,
    spec: SessionBuildSpec,
    *,
    mcp_manager: Any = None,
    mcp_problems: list[str] | None = None,
) -> tuple[Any, Callable[[], Awaitable[None]], Any]:
    """Assemble permissions, prompt, controller, subagents, Agent, and cleanup."""
    from ..agent.headless_runtime import CoreSessionService
    from ..agent.runner import make_hook_subagent_runner
    from ..memory.context_trust import prompt_instructions
    from ..permission import PermissionEngine
    from ..prompt import build_system_prompt, render_skills_catalog
    from ..prompt.request_hints import show_catalog

    cwd = prep.cwd
    normalized_mode: PermissionMode = (
        cast(PermissionMode, spec.permission_mode)
        if spec.permission_mode in {"default", "acceptEdits", "plan", "bypassPermissions"}
        else "default"
    )
    engine = PermissionEngine(cwd, mode=normalized_mode, sandbox=prep.registry.sandbox)
    if prep.owned_backend is not None:
        for extra_tool in prep.owned_backend.agent_tools:
            engine.register_agent_tool(extra_tool.name, bool(getattr(extra_tool, "read_only", False)))

    async def _deny_prompt(_request: Any) -> str:
        from ..permission.models import DECISION_UNAVAILABLE
        return DECISION_UNAVAILABLE

    prompt_cb = spec.permission_prompt or _deny_prompt
    system = build_system_prompt(
        instructions=prompt_instructions(cwd),
        memory=prep.memory_manager.build_system_reminder(),
        skills_catalog=(render_skills_catalog(prep.skill_catalog.to_prompt_records())
                        if show_catalog(spec.denied_tools) else ""),
    )
    if prep.hook_engine is not None and hasattr(prep.hook_engine, "set_subagent_runner"):
        prep.hook_engine.set_subagent_runner(
            make_hook_subagent_runner(
                cwd=cwd,
                provider=prep.provider,
                registry=prep.registry,
                system_prompt=system,
                permission_engine=engine,
                summary_provider=prep.summary_provider,
            )
        )

    controller, conv, session_id, hook_binding = _bind_controller_and_conversation(prep, spec)
    try:
        session_host, backend = _wire_subagent_host(
            prep, spec, engine=engine, prompt_cb=prompt_cb, system=system, controller=controller,
        )
        agent = create_turn_agent(
            provider=prep.provider,
            registry=prep.registry,
            system=system,
            cwd=cwd,
            permission_engine=engine,
            permission_prompt=prompt_cb,
            controller=controller,
            max_iterations=spec.max_turns,
            allowed_tools=spec.allowed_tools,
            denied_tools=spec.denied_tools,
            turn_limits=spec.turn_limits,
            version=spec.version,
            active_skills=prep.active_skills,
            hook_engine=prep.hook_engine,
            summary_provider=prep.summary_provider,
            reply_review_provider=prep.reply_review_provider,
        )
        agent.artifact_contract = spec.artifact_contract
        agent.verify_source_versions = spec.verify_source_versions
        # Finalization can run in a worker thread. Bind the host in the
        # calling task at tool execution time, including for standalone agents.
        if session_host is not None:
            agent._subagent_host = session_host
            agent._project_backend = backend
            del session_host
    except BaseException:
        if controller is not None:
            controller.close(close_journals=True)
        raise

    service = CoreSessionService(
        agent,
        conv,
        controller=controller,
        provider_config=prep.selected,
        mcp_problems=list(mcp_problems or ()),
    )
    cleanup = _make_cleanup(
        controller=controller,
        conv=conv,
        agent=agent,
        selected_model=str(getattr(prep.selected, "model", "") or ""),
        selected_name=str(getattr(prep.selected, "name", "") or ""),
        save_on_cleanup=spec.save_on_cleanup,
        hook_engine=prep.hook_engine,
        shared_hook_engine=prep.shared_hook_engine,
        hook_binding=hook_binding,
        session_id=session_id,
        cwd_str=str(cwd),
        pooled_runtime=prep.pooled_runtime,
        owned_backend=prep.owned_backend,
        mcp_manager=mcp_manager,
        reply_review_provider=prep.reply_review_provider,
        summary_provider=prep.summary_provider,
        provider=prep.provider,
        evicted_runtimes=prep.evicted_runtimes,
    )
    return service, cleanup, hook_binding


def build_session_service(spec: SessionBuildSpec) -> tuple[Any, Callable[[], Awaitable[None]]]:
    """Synchronous canonical assembler for callers that do not require async MCP setup."""
    if spec.enable_mcp:
        raise NotImplementedError(
            "build_session_service is synchronous and cannot connect MCP servers; "
            "use abuild_session_service(spec) or connect MCP asynchronously via "
            "runtime_services.connect_background_mcp."
        )
    prep = _prepare_sync_session(spec)
    try:
        service, cleanup, _hook_binding = _finalize_session(prep, spec)
    except BaseException:
        _abort_prepared_sync(prep)
        raise
    return service, cleanup


async def _run_cancel_safe_thread(
    fn: Callable[..., Any],
    *args: Any,
    on_orphan_result: Callable[[Any], Coroutine[Any, Any, None]],
    on_orphan_error: Callable[[], Coroutine[Any, Any, None]] | None = None,
    **kwargs: Any,
) -> Any:
    """Run ``fn`` in a worker thread, reclaiming its result if the caller is cancelled."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        def _reclaim(done: asyncio.Task[Any]) -> None:
            if done.cancelled():
                return
            try:
                exc = done.exception()
            except BaseException:
                return
            coro: Coroutine[Any, Any, None] | None
            if exc is not None:
                coro = on_orphan_error() if on_orphan_error is not None else None
            else:
                coro = on_orphan_result(done.result())
            if coro is None:
                return
            try:
                asyncio.get_running_loop().create_task(coro)
            except RuntimeError:
                coro.close()

        if task.done():
            _reclaim(task)
        else:
            task.add_done_callback(_reclaim)
        raise


async def abuild_session_service(spec: SessionBuildSpec) -> tuple[Any, Callable[[], Awaitable[None]]]:
    """Asynchronous canonical assembler supporting optional ``connect_background_mcp``."""
    from ..hook import Event as HookEvent
    from ..runtime_services import connect_background_mcp, snapshot_mcp

    prep: _PreparedSyncSession = await _run_cancel_safe_thread(
        _prepare_sync_session,
        spec,
        on_orphan_result=lambda orphan: _abort_prepared_async(orphan),
    )
    mcp_manager: Any = None
    mcp_problems: list[str] = []
    finalize_handed_off = False
    try:
        if spec.enable_mcp:
            snap_fn = spec.mcp_snapshotter or snapshot_mcp
            connect_fn = spec.mcp_connector or connect_background_mcp
            policy = (
                spec.mcp_policy
                if spec.mcp_policy is not None
                else {"mcp_servers": await asyncio.to_thread(snap_fn, prep.cwd)}
            )
            if spec.mcp_timeout is not None:
                deadline = asyncio.timeout(max(0.0, float(spec.mcp_timeout)))
                try:
                    async with deadline:
                        mcp_manager, mcp_problems = await connect_fn(prep.cwd, policy, prep.registry)
                except TimeoutError as exc:
                    if deadline.expired():
                        raise MCPConnectTimeoutError("连接 MCP 超时") from exc
                    raise
            else:
                mcp_manager, mcp_problems = await connect_fn(prep.cwd, policy, prep.registry)

        try:
            service, cleanup, hook_binding = await _run_cancel_safe_thread(
                _finalize_session,
                prep,
                spec,
                mcp_manager=mcp_manager,
                mcp_problems=mcp_problems,
                on_orphan_result=lambda triple: triple[1](),
                on_orphan_error=lambda: _abort_prepared_async(prep, mcp_manager=mcp_manager),
            )
        except asyncio.CancelledError:
            finalize_handed_off = True
            raise
    except BaseException:
        if not finalize_handed_off:
            await _abort_prepared_async(prep, mcp_manager=mcp_manager)
        raise

    if hook_binding is not None:
        try:
            source = "resume" if spec.resume_session_id else "startup"
            await hook_binding.dispatch(
                HookEvent.SESSION_START,
                {"session_id": service.controller.runtime.session_id, "cwd": str(prep.cwd), "source": source},
            )
        except BaseException:
            await cleanup()
            raise
    return service, cleanup


__all__ = [
    "MCPConnectTimeoutError",
    "SessionBuildSpec",
    "abuild_session_service",
    "build_session_service",
    "create_turn_agent",
]
