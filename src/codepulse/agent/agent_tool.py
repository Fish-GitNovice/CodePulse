"""统一的 Agent 工具：把「子 Agent」包装成模型可以直接调用的工具。

为什么是一个工具加 `subagent_type` 参数，而不是给每个角色注册一个独立工具？
因为角色可以动态加载——用户在 `.codepulse/agents/` 里新建一个文件，下次调用就能
用。若每个角色都是独立工具，工具列表会随定义文件增减而变化，系统提示也要跟着
重渲染。统一成一个工具，模型看到的工具列表始终稳定。

两条路径：

* 定义式（给了 `subagent_type`）——从空白对话 + 角色系统提示启动，工具集受限，
  默认前台同步执行，跑完把最终文本当工具结果返回。
* Fork 式（没给 `subagent_type`）——克隆父对话历史 + Fork Boilerplate，无条件
  后台执行，结果通过 `<task-notification>` 异步回传。

主 Agent 完全不需要知道调用子 Agent 和调用 read 有什么区别：在它看来都是
工具。子 Agent 在独立上下文里干活，中间过程不会污染主对话。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, replace
from pathlib import Path
from ..prompt import build_system_prompt, compose_role_prompt
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from ..conversation import Conversation
from ..hook import Engine as HookEngine
from ..llm import Provider
from ..permission import PermissionEngine, PermissionPrompt
from ..permission.models import PermissionRequest
from ..subagent import Catalog, Definition
from ..task import Manager, Status
from ..tool import Registry, Result, cwd_from_ctx
from ..tool.base import limit_result
from ..tool.filter import FilterParams, apply_agent_tool_filter, background_denied_tools
from ..worktree import Manager as WorktreeManager, random_agent_name
from . import MAX_ITERATIONS, Agent, AgentOptions, AgentRuntime, Event, MaxTurnsReached
from .agent_worktree import run_in_worktree
from .context import current_caller
from .fork import build_forked_messages, is_fork_context

if TYPE_CHECKING:  # pragma: no cover
    from ..filehistory import FileHistory
    from ..team.manager import TeamManager

# 前台子 Agent 的等待上限：超时切后台，主 Agent 不再阻塞。
AUTO_BACKGROUND_SECONDS = 120.0
# 前台阶段没有消费者，事件先攒在队列里等接管，容量给大一点少丢计数。
FOREGROUND_EVENT_QUEUE = 256


@dataclass
class SubAgentHost:
    """子 Agent 需要从主程序拿到的东西。

    运行时状态（对话、权限账本、文件读缓存、token 计数）由子 Agent 自己新建，
    这里给的都是可共享的基础设施：provider、工具注册表、Hook 引擎、文件系统。
    """

    provider: Provider | None
    registry: Registry
    permission_engine: PermissionEngine | None = None
    permission_prompt: PermissionPrompt | None = None
    hook_engine: HookEngine | None = None
    version: str = ""
    cwd: str = ""
    system_prompt: str = ""          # 父 Agent 渲染好的系统提示，Fork 路径要继承
    max_iterations: int = MAX_ITERATIONS
    file_history: FileHistory | None = None
    # 角色定义了 model 时用它换一个 provider；没有工厂就沿用当前 provider。
    provider_factory: Callable[[str], Provider | None] | None = None
    # 沿用父 provider 时顺带复用摘要 provider（避免推理模型带思考参数跑压缩摘要）。
    summary_provider: Provider | None = None
    # 已激活的 Skill SOP（子 Agent 启动时做独立克隆，继承约束但不回写父会话）。
    active_skills: Any = None


@dataclass
class AgentArgs:
    prompt: str = ""
    description: str = ""
    subagent_type: str = ""
    model: str = ""
    run_in_background: bool = False
    name: str = ""
    team_name: str = ""
    isolation: str = ""
    plan_mode_required: bool = False


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return bool(value)


def _delegation_result(agent: Agent, text: str | None) -> Result:
    from ..verification import task_status
    report = getattr(agent, "completion_report", {}) or {}
    evidence = None
    if text and task_status(report) == "completed":
        evidence = {"status": "passed", "scope": "delegated_turn"}
    return Result(text or "子 Agent 没有返回文本", verification=evidence)


class AgentTool:
    """注册到 tool.Registry 的统一 Agent 工具。"""

    name = "Agent"
    read_only = False
    requires_permission = True
    is_system = False
    # 前台最多等 AUTO_BACKGROUND_SECONDS 秒，注册表的整体超时得比它宽裕。
    timeout = AUTO_BACKGROUND_SECONDS + 30
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "交给子 Agent 的完整任务指令，子 Agent 看不到主对话，任务要自包含"},
            "description": {"type": "string", "description": "一句话描述这个子任务，用于界面展示"},
            "subagent_type": {"type": "string", "description": "预定义角色名；留空走 Fork（继承当前对话上下文，后台执行）"},
            "model": {"type": "string", "description": "模型档位覆盖：haiku / sonnet / opus / inherit；档位名会直接作为模型名交给当前 provider，端点不认识时请用 inherit"},
            "run_in_background": {"type": "boolean", "description": "true 时立刻返回 task id，结果稍后自动回传"},
            "name": {"type": "string", "description": "给这次启动命名，之后可以用 SendMessage 续派任务"},
            "team_name": {"type": "string", "description": "指定团队时启动长期队员；name 必填"},
            "isolation": {"type": "string", "enum": ["", "worktree"]},
            "plan_mode_required": {"type": "boolean", "description": "队员先提交计划，lead 审批后才实施"},
        },
        "required": ["prompt", "description"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        catalog: Catalog,
        task_manager: Manager,
        host: Callable[[], SubAgentHost | None],
        *,
        bg_enabled: bool = True,
        worktree_mgr: WorktreeManager | None = None,
        team_mgr: TeamManager | None = None,
    ) -> None:
        self.catalog = catalog
        self.task_manager = task_manager
        self.host = host
        self.bg_enabled = bg_enabled
        # 为 None 表示当前目录不是 git 仓库根（或管理器初始化失败）：isolation 角色会明确报错。
        self.worktree_mgr = worktree_mgr
        self.team_mgr = team_mgr

    @property
    def description(self) -> str:
        """把可用角色写进描述，模型才知道 subagent_type 能填什么。"""
        names = self.catalog.names()
        listing = "、".join(names) if names else "（当前没有自定义角色）"
        return (
            "启动一个独立的子 Agent 来完成子任务：它有自己的上下文、工具集和权限边界，"
            "完成后把结果交回来，中间过程不会污染当前对话。"
            f"可用 subagent_type：{listing}。留空则 Fork 一个继承当前对话的子 Agent（后台执行）。"
        )

    # ── 工具入口 ──────────────────────────────────────────────

    async def execute(self, args: str | dict[str, Any]) -> Result:
        try:
            parsed = self._parse(args)
        except ValueError as exc:
            return Result(str(exc), True, "invalid_arguments")
        return await limit_result(await self._run(parsed))

    @staticmethod
    def _parse(args: str | dict[str, Any]) -> AgentArgs:
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except json.JSONDecodeError as exc:
                raise ValueError(f"参数不是合法 JSON：{exc}") from exc
        if not isinstance(args, dict):
            raise ValueError("工具参数必须是对象")
        for key in args:
            if key not in AgentTool.parameters["properties"]:
                raise ValueError(f"未知参数：{key}")
        prompt = str(args.get("prompt") or "").strip()
        description = str(args.get("description") or "").strip()
        if not prompt:
            raise ValueError("prompt 不能为空：子 Agent 看不到主对话，任务必须自包含")
        if not description:
            raise ValueError("description 不能为空：它用于界面展示这次委派在做什么")
        return AgentArgs(
            prompt=prompt,
            description=description,
            subagent_type=str(args.get("subagent_type") or "").strip(),
            model=str(args.get("model") or "").strip(),
            run_in_background=_as_bool(args.get("run_in_background", False)),
            name=str(args.get("name") or "").strip(),
            team_name=str(args.get("team_name") or "").strip(),
            isolation=str(args.get("isolation") or "").strip(),
            plan_mode_required=_as_bool(args.get("plan_mode_required", False)),
        )

    async def _run(self, args: AgentArgs) -> Result:
        blocked = self._nested_block()
        if blocked is not None:
            return blocked
        if args.team_name:
            if self.team_mgr is None or self.team_mgr.runtime is None:
                return Result("团队执行环境未启用", True, "team_unavailable")
            if not args.name:
                return Result("团队队员需要 name", True, "invalid_arguments")
            try:
                result = await self.team_mgr.runtime.spawn(args.team_name, args.name, args.prompt, args.subagent_type or "general-purpose", args.model or "inherit", args.isolation, args.plan_mode_required)
                return Result(json.dumps(result, ensure_ascii=False))
            except Exception as exc:
                return Result(str(exc), True, "team_spawn_failed")
        caller = current_caller()
        caller_host = getattr(caller[0], "_subagent_host", None) if caller is not None else None
        host = caller_host if caller_host is not None else (self.host() if callable(self.host) else self.host)
        if host is None or host.provider is None:
            return Result("模型尚未就绪，暂时无法启动子 Agent", True, "provider_unavailable")

        definition = self._resolve(args)
        if isinstance(definition, Result):
            return definition
        is_fork = definition.is_fork()
        isolated = definition.isolation == "worktree" or args.isolation == "worktree"
        if isolated and self.worktree_mgr is None:
            return Result(
                "请求了 Worktree 隔离（isolation: worktree），但当前目录不是 git 仓库根目录，"
                "Worktree 功能不可用；如无需隔离请省略 isolation 参数，或改用其他不依赖 Worktree 的方式",
                True,
                "worktree_unavailable",
            )
        # Worktree 隔离只走前台：后台跑完的清理时机与主 Agent 的 review 会打架。
        background = bool(definition.background or args.run_in_background or is_fork) and not isolated
        if background and not self.bg_enabled:
            return Result(
                "后台子 Agent 已被配置禁用（enableSubAgentBackground: false）："
                "Fork 与 run_in_background 都不可用，请改用 subagent_type 前台调用",
                True,
                "background_disabled",
            )

        skill_names_fn = getattr(host.registry, "skill_tool_names", None)
        skill_tool_names = skill_names_fn() if callable(skill_names_fn) else frozenset()
        allowed = apply_agent_tool_filter(
            FilterParams(
                all=[str(item["name"]) for item in host.registry.definitions()],
                source=int(definition.source),
                background=background,
                fork=is_fork,
                allowed=list(definition.tools),
                disallowed=list(definition.disallowed_tools),
                skill_tools=skill_tool_names,
            )
        )
        denied = background_denied_tools(background)
        label = args.name or definition.name
        conv, task_text = self._prepare_conversation(args, definition)

        if isolated:
            return await self._run_isolated(host, definition, args, allowed, denied, conv, label)
        agent = self._build_child(host, definition, args, allowed, denied, is_fork, background, label)

        if background:
            try:
                task_id = await self.task_manager.launch(
                    agent,
                    conv,
                    args.name,
                    args.prompt,
                    run_task=task_text,
                    subagent_type=args.subagent_type or definition.name,
                    description=args.description,
                )
            except BaseException:
                if getattr(agent, "_owns_provider", False):
                    from ..runtime_services import close_provider
                    await asyncio.gather(close_provider(agent.provider), return_exceptions=True)
                raise
            return Result(json.dumps({"task_id": task_id, "status": "async_launched"}, ensure_ascii=False))
        return await self._run_inline(agent, conv, task_text, args)

    async def _run_isolated(
        self,
        host: SubAgentHost,
        definition: Definition,
        args: AgentArgs,
        allowed: list[str],
        denied: list[str],
        conv: Conversation,
        label: str,
    ) -> Result:
        """isolation: worktree：开独立工作目录 → 跑子 Agent → 按变更决定保留或清理。"""
        manager = self.worktree_mgr
        if manager is None:
            # 构造时 manager 为 None 意味着当前目录不是 git 仓库根（或管理器初始化失败）：
            # isolation 在入口就该失败，而不是拖到 Worktree 创建时炸 AttributeError。
            return Result("当前目录不是 git 仓库根，无法在独立 Worktree 中隔离运行。", True, "worktree_unavailable")
        name = random_agent_name()
        try:
            worktree = await manager.create(name, "HEAD", manual=False)
        except (ValueError, RuntimeError) as exc:
            return Result(f"无法创建 Worktree：{exc}", True, "worktree_create_failed")
        # 子 Agent 的工作目录设成 Worktree 路径：环境提示、Hook payload、工具解析都用它。
        try:
            agent = self._build_child(host, definition, args, allowed, denied, False, False, label, cwd=worktree.path)
        except BaseException:
            await asyncio.gather(manager.auto_cleanup(name), return_exceptions=True)
            raise
        try:
            text = await run_in_worktree(
                manager,
                name,
                worktree,
                agent,
                conv,
                args.prompt,
                parent_cwd=cwd_from_ctx() or host.cwd,
            )
        except asyncio.CancelledError:
            raise
        except MaxTurnsReached as exc:
            return Result(f"子 Agent 达到最大轮次仍未完成。\n{exc.final_text}".strip(), True, "max_turns")
        except Exception as exc:
            return Result(f"子 Agent 执行失败：{type(exc).__name__}: {exc}", True, "subagent_error")
        finally:
            if getattr(agent, "_owns_provider", False):
                from ..runtime_services import close_provider
                await asyncio.gather(close_provider(agent.provider), return_exceptions=True)
        return _delegation_result(agent, text)

    # ── 内部 ──────────────────────────────────────────────────

    @staticmethod
    def _nested_block() -> Result | None:
        """嵌套阻断：定义式靠工具列表，Fork 式靠这里的两道闸。"""
        caller = current_caller()
        if caller is None:
            return None
        agent, conversation = caller
        if agent.origin == "fork" or is_fork_context(conversation.messages()):
            return Result(
                "Fork 子 Agent 不能再启动 Agent（检测到 fork 上下文）。请把需要进一步分发的任务交回主 Agent。",
                True,
                "nested_agent_blocked",
            )
        if agent.is_subagent:
            return Result(
                "子 Agent 不能再启动 Agent：嵌套委派会无限放大上下文，请把任务交回主 Agent 调度。",
                True,
                "nested_agent_blocked",
            )
        return None

    def _resolve(self, args: AgentArgs) -> Definition | Result:
        if not args.subagent_type:
            return self.catalog.fork_definition()
        definition = self.catalog.resolve(args.subagent_type)
        if definition is None:
            known = "、".join(self.catalog.names()) or "（无）"
            return Result(f"未知 subagent_type: {args.subagent_type}。可用角色：{known}", True, "unknown_subagent")
        return definition

    @staticmethod
    def _prepare_conversation(args: AgentArgs, definition: Definition) -> tuple[Conversation, str]:
        """返回 (子对话, 交给 run_to_completion 的任务文本)。

        Fork 路径的对话里已经装好 Boilerplate + 任务，所以任务文本传空串避免重复；
        定义式从空白对话开始，任务由 run_to_completion 注入。
        """
        if not definition.is_fork():
            return Conversation(), args.prompt
        caller = current_caller()
        parent_messages = caller[1].messages() if caller is not None else []
        return Conversation.from_messages(build_forked_messages(parent_messages, args.prompt)), ""

    def _build_child(
        self,
        host: SubAgentHost,
        definition: Definition,
        args: AgentArgs,
        allowed: list[str],
        denied: list[str],
        is_fork: bool,
        background: bool,
        label: str,
        cwd: str | None = None,
    ) -> Agent:
        # Roles inherit the caller's ceiling, including explicit deny rules.
        parent = host.permission_engine
        if cwd and Path(cwd).resolve() != Path(host.registry.cwd).resolve():
            from ..tool import new_default_registry
            registry = new_default_registry(cwd)
            for name in getattr(host.registry, "_disabled", ()):
                registry.disable(name)
            registry.sandbox.root_only = True
            host = replace(host, cwd=cwd, registry=registry)
        requested = (parent.mode if parent is not None and definition.permission_mode == "default"
                     else definition.permission_mode)
        engine = PermissionEngine(host.cwd or host.registry.cwd, mode=requested,
                                  user_dir=parent.rules.user_dir if parent is not None else None,
                                  sandbox=getattr(host.registry, "sandbox", None), parent=parent)
        if parent is None:
            engine.set_mode("plan" if requested == "plan" else "default")
        if host.permission_engine is not None and not engine.sandbox.root_only:
            engine.adopt_session_grants(host.permission_engine)
        upgrader = None if background else self._upgrader(host, label)
        caller = current_caller()
        history = host.file_history or (caller[0].file_history if caller is not None else None)
        if history is not None and Path(cwd or host.cwd or host.registry.cwd).resolve() != Path(history.root).resolve():
            history = None  # Isolated worktrees are reviewed/merged separately.
        parent_skills = host.active_skills or (caller[0].active_skills if caller is not None else None)
        clone_skills = getattr(parent_skills, "clone", None)
        child_active_skills = clone_skills() if callable(clone_skills) else parent_skills
        base_prompt = host.system_prompt
        if not base_prompt:
            from ..memory.context_trust import prompt_instructions
            base_prompt = build_system_prompt(instructions=prompt_instructions(cwd or host.cwd or host.registry.cwd))
        child_provider = self._provider_for(host, definition, args)
        child_summary = host.summary_provider if child_provider is host.provider else None
        owns_provider = child_provider is not host.provider
        try:
            child = Agent(
                child_provider,
                host.registry,
                system_prompt=compose_role_prompt(base_prompt, definition.system_prompt,
                                                  source=definition.file_path),
                options=AgentOptions(
                    version=host.version,
                    cwd=cwd or host.cwd or None,
                    max_turns=min(definition.max_turns or host.max_iterations, host.max_iterations),
                    allowed_tools=allowed,
                    denied_tools=denied,
                    dont_ask=definition.dont_ask,
                    origin="fork" if is_fork else "definition",
                    tool_loading=caller[0].tool_loading_override if caller is not None else None,
                ),
                runtime=AgentRuntime(
                    file_history=history,
                    permission_engine=engine,
                    # Background work without an approval channel fails closed on ask.
                    approval_upgrader=upgrader,
                    hook_engine=host.hook_engine,
                    active_skills=child_active_skills,
                    summary_provider=child_summary,
                ),
            )
        except BaseException:
            if owns_provider:
                from ..runtime_services import close_provider
                try:
                    asyncio.get_running_loop().create_task(close_provider(child_provider))
                except RuntimeError:
                    close_sync = getattr(child_provider, "close", None)
                    if callable(close_sync):
                        try:
                            close_sync()
                        except Exception:
                            pass
            raise
        child._owns_provider = owns_provider
        if caller is not None:
            parent_agent = caller[0]
            parent_trace = getattr(parent_agent, "_trace", None)
            parent_turn_id = (
                str(getattr(parent_agent, "turn_id", "") or "")
                or (str(getattr(parent_trace, "turn_id", "") or "") if parent_trace is not None else "")
            )
            parent_session_id = str(
                getattr(getattr(getattr(parent_agent, "context_manager", None), "runtime", None), "session_id", "") or ""
            )
            parent_execution_id = str(getattr(parent_agent, "execution_id", "") or "")
            trace_id = (
                str(getattr(parent_trace, "trace_id", "") or "") if parent_trace is not None else ""
            ) or parent_turn_id
            child.trace_context.update({
                key: val
                for key, val in (
                    ("trace_id", trace_id),
                    ("parent_turn_id", parent_turn_id),
                    ("parent_session_id", parent_session_id),
                    ("parent_execution_id", parent_execution_id),
                )
                if val
            })
        return child

    @staticmethod
    def _provider_for(host: SubAgentHost, definition: Definition, args: AgentArgs) -> Provider:
        """调用参数优先，其次角色定义；都没有（或为 inherit）就沿用父 provider。"""
        wanted = args.model or definition.model
        if not wanted or wanted == "inherit" or host.provider_factory is None:
            provider = host.provider
        else:
            try:
                provider = host.provider_factory(wanted) or host.provider
            except Exception as exc:  # 换模型失败不该让整次委派失败
                logging.getLogger(__name__).warning("无法为 model=%s 建立 provider（%s），沿用父 provider", wanted, exc)
                provider = host.provider
        if provider is None:
            # fail closed：没有 provider 的子 Agent 起不来，这里给出明确原因，
            # 而不是把 None 塞进 Agent 后在第一轮请求里炸出难懂的栈。
            raise ValueError("子 Agent 没有可用 Provider：host.provider 为空，且调用参数/角色定义都没有指定模型")
        return provider

    @staticmethod
    def _upgrader(host: SubAgentHost, label: str) -> Callable[[PermissionRequest], Awaitable[tuple[str, bool]]] | None:
        base = host.permission_prompt
        if base is None:
            return None

        async def upgrade(request: PermissionRequest) -> tuple[str, bool]:
            # 审批弹窗上标出「来自哪个子 Agent」，用户才知道这条请求的来历。
            return await base(replace(request, reason=f"[来自 SubAgent {label}] {request.reason}")), True

        return upgrade

    async def _run_inline(self, agent: Agent, conv: Conversation, task_text: str, args: AgentArgs) -> Result:
        def _note() -> str:
            fn = getattr(agent, "permission_note", None)
            return fn() if callable(fn) else ""

        events: asyncio.Queue[Event] = asyncio.Queue(maxsize=FOREGROUND_EVENT_QUEUE)
        inline_bt = self.task_manager.begin_inline(
            agent,
            conv,
            args.name,
            args.prompt,
            events,
            subagent_type=args.subagent_type,
            description=args.description,
        )
        work = asyncio.create_task(self.task_manager.run_inline(agent, conv, task_text, events, inline_bt=inline_bt))
        inline_bt.work = work
        self.task_manager._sync_snapshot(inline_bt)
        adopted = False
        try:
            # shield：超时只是「不等了」，子 Agent 继续在后台跑，不重头再来。
            text = await asyncio.wait_for(asyncio.shield(work), AUTO_BACKGROUND_SECONDS)
        except asyncio.TimeoutError:
            if work.done():
                try:
                    text = work.result()
                except asyncio.CancelledError:
                    await self.task_manager.finish_inline(inline_bt.id, status=Status.CANCELLED, note=_note())
                    return Result("子 Agent 任务已被停止。", True, "subagent_cancelled")
                except asyncio.TimeoutError as exc:
                    await self.task_manager.finish_inline(inline_bt.id, status=Status.FAILED, err=exc, note=_note())
                    return Result("子 Agent 达到执行时限，已停止。", True, "subagent_timeout")
                except MaxTurnsReached as exc:
                    await self.task_manager.finish_inline(inline_bt.id, status=Status.FAILED, result=exc.final_text, err=exc, note=_note())
                    return Result(f"子 Agent 达到最大轮次仍未完成。\n{exc.final_text}".strip(), True, "max_turns")
                except Exception as exc:
                    await self.task_manager.finish_inline(inline_bt.id, status=Status.FAILED, err=exc, note=_note())
                    return Result(f"子 Agent 执行失败：{type(exc).__name__}: {exc}", True, "subagent_error")
                await self.task_manager.finish_inline(inline_bt.id, status=Status.COMPLETED, result=text or "", note=_note())
                return _delegation_result(agent, text)
            if not self.bg_enabled:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await self.task_manager.finish_inline(inline_bt.id, status=Status.CANCELLED, note=_note())
                return Result("子 Agent 达到执行时限，且已禁用后台切换，已停止。", True, "subagent_timeout")
            try:
                task_id = await self.task_manager.adopt_running(
                    agent,
                    conv,
                    args.name,
                    events,
                    work,
                    inline_id=inline_bt.id,
                    subagent_type=args.subagent_type,
                    description=args.description,
                    task_text=args.prompt,
                )
            except BaseException as exc:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await self.task_manager.finish_inline(
                    inline_bt.id,
                    status=Status.FAILED,
                    err=exc if isinstance(exc, Exception) else None,
                    note=_note(),
                )
                if isinstance(exc, Exception):
                    return Result(f"子 Agent 切入后台失败：{type(exc).__name__}: {exc}", True, "subagent_background_failed")
                raise
            adopted = True
            return Result(json.dumps({"task_id": task_id, "status": "timed_out_to_background"}, ensure_ascii=False))
        except asyncio.CancelledError:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            await self.task_manager.finish_inline(inline_bt.id, status=Status.CANCELLED, note=_note())
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            return Result("子 Agent 任务已被停止。", True, "subagent_cancelled")
        except MaxTurnsReached as exc:
            await self.task_manager.finish_inline(inline_bt.id, status=Status.FAILED, result=exc.final_text, err=exc, note=_note())
            return Result(f"子 Agent 达到最大轮次仍未完成。\n{exc.final_text}".strip(), True, "max_turns")
        except Exception as exc:
            await self.task_manager.finish_inline(inline_bt.id, status=Status.FAILED, err=exc, note=_note())
            return Result(f"子 Agent 执行失败：{type(exc).__name__}: {exc}", True, "subagent_error")
        finally:
            if not adopted and getattr(agent, "_owns_provider", False):
                from ..runtime_services import close_provider
                await asyncio.gather(close_provider(agent.provider), return_exceptions=True)
        await self.task_manager.finish_inline(inline_bt.id, status=Status.COMPLETED, result=text or "", note=_note())
        return _delegation_result(agent, text)


__all__ = ["AUTO_BACKGROUND_SECONDS", "AgentArgs", "AgentTool", "FOREGROUND_EVENT_QUEUE", "SubAgentHost"]
