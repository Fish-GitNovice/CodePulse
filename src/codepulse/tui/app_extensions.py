"""Subagent, team, worktree, hook, and skill extension wiring mixin for :class:`CodePulseApp`."""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from datetime import datetime, timedelta

from textual.widgets import Static

from ..agent.agent_tool import AgentTool
from ..agent.contracts import PlanMode, SubAgentHost, make_hook_subagent_runner
from ..command import AgentSummary, HookSummary, SkillSummary, TaskSummary, register_skills_as_commands, remove_skill_commands
from ..command.builtin_hook import _describe as describe_hook_rule
from ..command.builtin_skill import _describe as describe_skill
from ..hook import DispatchResult, Event as HookEvent
from ..hook.loader import activated_pending, approve_pending, load_with_pending as load_hooks_with_pending
from ..llm import Provider, new_provider
from ..session.hooks import HookBinding
from ..skills import ActiveSkills, load_catalog_with_pending
from ..skills.executor import Executor
from ..skills.trust import remember_trust as remember_skill_trust, skill_fingerprint, trust_key_for, warn_pending as warn_pending_skills
from ..task import SendMessageTool, TaskGetTool, TaskListTool, TaskStopTool, task_detail
from ..team import tools as team_tools
from ..team.coordinator import COORDINATOR_TOOLS
from ..team.runtime import TeamRuntime
from ..tool import InstallSkillTool, LoadSkillTool, SkillTool
from ..worktree import DEFAULT_STALE_HOURS
from .input_area import tui_app_symbol
from .stream import consume_stream, tick
from .transcript import Transcript
from .view import assistant_block
from .worktree_adapter import WorktreeAdapter


class _TuiExtensionsMixin:
    """Subagent/team orchestration, worktree lifecycle, hook dispatch, and skill loading."""

    def _setup_subagent_tools(self) -> None:
        """注册 Agent 工具与 4 个后台任务工具。

        主 Agent 是每轮新建的，工具却要长期活着，所以这里传一个回调：真正调用
        发生时才去读当时的 provider / 权限引擎 / 界面状态。
        """
        if self.subagent_catalog is None or self.task_mgr is None:
            return
        self.agent_tool = AgentTool(
            self.subagent_catalog,
            self.task_mgr,
            self.subagent_host,
            bg_enabled=self.subagent_background,
            worktree_mgr=self.worktree_mgr,
            team_mgr=self.team_mgr,
        )
        if self.team_mgr is not None:
            self.team_runtime = TeamRuntime(self.team_mgr, self.agent_tool)
        for tool in (
            self.agent_tool,
            team_tools.TaskListTool(self.team_mgr, TaskListTool(self.task_mgr)) if self.team_mgr else TaskListTool(self.task_mgr),
            team_tools.TaskGetTool(self.team_mgr, TaskGetTool(self.task_mgr)) if self.team_mgr else TaskGetTool(self.task_mgr),
            TaskStopTool(self.task_mgr),
            team_tools.SendMessageTool(self.team_mgr, SendMessageTool(self.task_mgr)) if self.team_mgr else SendMessageTool(self.task_mgr),
        ):
            try:
                self.registry.register(tool)
            except ValueError:
                pass  # 已经注册过（例如测试自己注册了），不重复
            self.permission_engine.register_agent_tool(tool.name, bool(getattr(tool, "read_only", False)))

        if self.team_mgr is not None:
            for cls in (
                team_tools.TeamCreateTool,
                team_tools.TeamDeleteTool,
                team_tools.SpawnTeammateTool,
                team_tools.ListTeamsTool,
                team_tools.TaskCreateTool,
                team_tools.TaskUpdateTool,
            ):
                tool = cls(self.team_mgr)
                self.registry.register(tool)
                self.permission_engine.register_agent_tool(tool.name, tool.read_only)

    def team_tool_filter(self, name: str) -> bool:
        if self.coordinator_mode and name not in COORDINATOR_TOOLS:
            return False
        if self.team_mgr is None:
            return True
        if name in team_tools.TEAM_ONLY_TOOLS and not self.team_mgr.list():
            return False
        return True

    def action_open_teams(self) -> None:
        from .teams import TeamsScreen

        if len(self.screen_stack) > 1 or isinstance(self.screen, TeamsScreen):
            return
        self.push_screen(TeamsScreen(self.team_mgr, self.task_mgr))

    async def _consume_team_messages(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            try:
                members = [
                    m
                    for t in self.team_mgr.list()
                    for m in t.members.values()
                    if m.name != "lead" and m.status != "stopped"
                ]
                self.query_one("#team-status", Static).update(
                    f"● {len(members)} teammate(s) · {sum(m.active for m in members)} running" if members else ""
                )
                if (self.stream_task is not None or self.compacting or getattr(self, "_submitting", False)
                        or self._session_closing or self.provider is None or len(self.screen_stack) > 1):
                    continue  # leave messages unread until the lead can safely resume
                pending_buf = getattr(self, "_deferred_team_messages", None)
                if pending_buf:
                    messages = list(pending_buf)
                    pending_buf.clear()
                else:
                    messages = await asyncio.to_thread(self.team_mgr.drain_leads)
                if not messages:
                    continue
                if (self.stream_task is not None or self.compacting or getattr(self, "_submitting", False)
                        or self._session_closing or self.provider is None or len(self.screen_stack) > 1):
                    # 线程池拉取期间状态变忙：暂存等下一轮空闲再注入，避免破坏 user/assistant 交替结构。
                    buf = getattr(self, "_deferred_team_messages", None)
                    if buf is None:
                        buf = []
                        self._deferred_team_messages = buf
                    buf.extend(messages)
                    continue
                self.conversation.add_team_notification("\n".join(messages))
                self.query_one("#log", Transcript).write(assistant_block("[团队] 收到队员消息，Lead 正在处理。"))
                # Completion resumes the lead without submitting or clearing user drafts.
                self.turn_mode = PlanMode.PLAN if self.plan_mode else PlanMode.NORMAL
                self.turn_start = time.monotonic()
                self.turn_iteration = 0
                self.first_output_at = None
                self.turn_input_tokens = self.turn_output_tokens = 0
                self._tool_started_at.clear()
                self.query_one("#log", Transcript).begin_stream()
                self.cur_reply = ""
                self.frame_index = 0
                self.input_tokens = self.output_tokens = self.cache_read = self.cache_write = 0
                self.stream_task = asyncio.create_task(consume_stream(self))
                self.refresh_timer = self.set_interval(0.1, lambda: tick(self))
                self.refresh_streaming_view()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[team] warning: 团队消息消费异常：{exc}", file=sys.stderr)

    def subagent_host(self) -> SubAgentHost | None:
        """给子 Agent 的可共享基础设施；模型未就绪时返回 None。"""
        if self.provider is None:
            return None
        return SubAgentHost(
            provider=self.provider,
            registry=self.registry,
            permission_engine=self.permission_engine,
            permission_prompt=self.permission_prompt,
            hook_engine=self.hook_engine,
            version=self.version,
            cwd=self.effective_cwd(),
            system_prompt=self.agent_system_prompt(),
            file_history=self.file_history,
            max_iterations=self.preferences.max_iterations,
            provider_factory=self._provider_for_model,
            summary_provider=getattr(self, "summary_provider", None),
            active_skills=getattr(self, "active_skills", None),
        )

    def _provider_for_model(self, model: str) -> Provider | None:
        """按角色定义里的 model 新建 provider；拿不到配置或跨协议档位别名时返回 None（沿用父 provider）。"""
        if not model or not self.providers:
            return None
        index = min(max(self.current_provider_index, 0), len(self.providers) - 1)
        switched = self.providers[index].for_subagent_model(model)
        provider_factory = tui_app_symbol("new_provider", new_provider)
        return provider_factory(switched) if switched is not None else None

    def list_agents(self) -> list[AgentSummary]:
        if self.subagent_catalog is None:
            return []
        return [
            AgentSummary(
                name=definition.name,
                description=definition.description,
                source=str(definition.source),
                model=definition.model,
                max_turns=definition.max_turns,
                disallowed=tuple(definition.disallowed_tools),
            )
            for definition in self.subagent_catalog.list()
        ]

    def agent_catalog(self):
        """`/agents allow` 用它确认项目级角色定义（见 subagent/trust.py）。"""
        return self.subagent_catalog

    def task_summaries(self) -> list[TaskSummary]:
        if self.task_mgr is None:
            return []
        summaries: list[TaskSummary] = []
        for task in self.task_mgr.list():
            detail = task_detail(task)
            summaries.append(
                TaskSummary(
                    id=str(detail["id"]),
                    status=str(detail["status"]),
                    name=str(detail["name"]),
                    task=str(detail["task"]),
                    tool_count=int(detail["tool_count"]),
                    last_activity=str(detail["last_activity"]),
                    duration=float(detail["duration"]),
                    result=str(detail["result"]),
                    error=str(detail["error"]),
                )
            )
        return summaries

    async def cancel_task(self, task_id: str) -> bool:
        if self.task_mgr is None:
            return False
        return await self.task_mgr.stop(task_id)

    # ── Worktree 隔离 ──────────────────────────────────

    def effective_cwd(self) -> str:
        """主 Agent 这一轮的工作目录：进入 Worktree 后就是副本路径。"""
        return self.active_cwd or self.cwd

    def worktree_accessor(self) -> WorktreeAdapter | None:
        if self.worktree_mgr is None:
            return None
        return WorktreeAdapter(self.worktree_mgr, self._set_active_cwd)

    def _set_active_cwd(self, path: str) -> None:
        self.active_cwd = path

    async def _sweep_stale_worktrees(self) -> None:
        """后台清理过期的临时 Worktree（只认 agent-a* 命名 + fail-closed 变更检查）。"""
        if self.worktree_mgr is None:
            return
        cutoff = datetime.now() - timedelta(hours=DEFAULT_STALE_HOURS)
        try:
            removed = await self.worktree_mgr.sweep_stale(cutoff)
        except Exception:
            logging.getLogger(__name__).warning("worktree sweep failed", exc_info=True)
            return
        if removed:
            logging.getLogger(__name__).info("worktree sweep removed: %s", ", ".join(removed))

    async def _close_task_manager(self) -> None:
        """退出时收掉还在跑的后台子 Agent。"""
        if self.task_mgr is None:
            return
        self.task_mgr.cancel_all()
        try:
            await asyncio.wait_for(self.task_mgr.wait_all(), timeout=3)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logging.getLogger(__name__).debug("background subagents did not stop in time")

    # ── Hook 接入 ──────────────────────────────────────

    def _hook_payload(self, event: HookEvent, **extra) -> dict:
        payload = {
            "event": event.value,
            "session_id": self.context_runtime.session_id,
            "cwd": self.cwd,
            "mode": self.permission_engine.mode,
        }
        payload.update(extra)
        return payload

    async def _dispatch_hook(self, event: HookEvent, **extra) -> DispatchResult:
        """派发会话级事件；prompt 动作的文本进入下一轮 reminder 队列。"""
        self._bind_hook_subagent_runner()
        return await self._dispatch_payload(event, self._hook_payload(event, **extra))

    async def _dispatch_payload(self, event: HookEvent, payload: dict) -> DispatchResult:
        return await HookBinding(self.hook_engine, self.context_runtime).dispatch(event, payload)

    def _spawn_hook_chain(self, *steps: tuple[HookEvent, dict]) -> None:
        """按顺序派发一串会话事件，界面不等待 Hook 执行。

        用于 /clear 与 /resume 这类同步路径：SessionEnd 的 payload 在切换之前
        就抓好了，所以即使后台任务晚一步跑，看到的仍是旧会话的标识。拦截类
        事件不在这里——它们必须同步返回判定结果。

        这些任务单独记账（不混进 _background_tasks），退出前先给它们一个有限的
        收尾窗口，免得刚 /clear 就退出导致 SessionEnd / SessionStart 双双丢失。
        """
        if self.hook_engine is None:
            return
        bound_steps = [
            (step[2] if len(step) == 3 else HookBinding(self.hook_engine, self.context_runtime), step[0], step[1])
            for step in steps
        ]
        task = asyncio.create_task(self._run_hook_chain(bound_steps))
        self._hook_tasks.add(task)
        task.add_done_callback(self._hook_tasks.discard)

    async def _run_hook_chain(self, steps: tuple[tuple[HookEvent, dict], ...]) -> None:
        for binding, event, payload in steps:
            await binding.dispatch(event, payload)

    async def _drain_hook_tasks(self, timeout: float = 3.0) -> None:
        """给待发的会话事件一个有限的收尾窗口，超时就放弃。"""
        if not self._hook_tasks:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*tuple(self._hook_tasks), return_exceptions=True), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logging.getLogger(__name__).debug("hook chain did not finish before exit")

    def hook_summaries(self) -> list[HookSummary]:
        engine = self.hook_engine
        if engine is None:
            return []
        return [
            HookSummary(rule.name, rule.event.value, rule.action.type, rule.only_once, rule.is_async, rule.reject)
            for rule in engine.rules
        ]

    def hook_sources(self) -> list[str]:
        return list(self.hook_engine.sources) if self.hook_engine is not None else []

    def allow_hook(self, name: str) -> str | None:
        """确认一条待信任的项目 hook；成功返回回显文案，名称无效返回 None。

        终端是单线程事件循环，这里直接写信任库并重载引擎，不像桌面端那样
        走意图队列。
        """
        rule = next((item for item in self.pending_hook_rules if item.name == name), None)
        if rule is None:
            return None
        approved = approve_pending(rule, self.cwd, self.hook_trust_path)
        self.hook_engine, self.pending_hook_rules = load_hooks_with_pending(
            self.cwd,
            trust_path=self.hook_trust_path,
        )
        self.context_runtime.hook_engine = self.hook_engine
        self._bind_hook_subagent_runner()
        return describe_hook_rule(rule) if approved and activated_pending(self.hook_engine, rule) else None

    def _bind_hook_subagent_runner(self) -> None:
        engine = getattr(self, "hook_engine", None)
        if engine is None or not hasattr(engine, "set_subagent_runner"):
            return
        engine.set_subagent_runner(make_hook_subagent_runner(
            cwd=lambda: self.effective_cwd() if hasattr(self, "effective_cwd") else self.cwd,
            provider_getter=lambda: getattr(self, "provider", None),
            registry_getter=lambda: getattr(self, "registry", None),
            system_getter=lambda: self.agent_system_prompt() if hasattr(self, "agent_system_prompt") else "",
            permission_engine_getter=lambda: getattr(self, "permission_engine", None),
            summary_provider_getter=lambda: getattr(self, "summary_provider", None),
        ))

    def _register_skill_tool_specs(self) -> None:
        """注册各 Skill 的 tool.json 专属工具并做 allowed_tools 依赖校验。

        先注册工具再做校验，否则 Skill 无法声明自己的专属工具；启动扫描与
        /skill allow 确认后的重扫共用这段。
        """
        for skill in self.skills_catalog.list():
            for spec in skill.tool_specs:
                try:
                    self.registry.register_skill_tool(SkillTool(spec))
                except ValueError as exc:
                    print(f"[skills] warning: {skill.meta.name}: {exc}", file=sys.stderr)
        for issue in self.skills_catalog.validate_tools(self.registry):
            print(
                f'[skills] error: skill {issue.skill_name}: allowed_tool "{issue.tool_name}" not registered, skipped',
                file=sys.stderr,
            )
            self.skills_catalog.remove(issue.skill_name)

    def allow_skill(self, name: str) -> str | None:
        """确认一条待信任的项目 Skill；成功返回回显文案，名称无效返回 None。

        终端是单线程事件循环，这里直接写信任库并重扫目录，不像桌面端那样
        走意图队列。重扫只补注册专属工具与斜杠命令，不重建 Executor。
        """
        skill = next((item for item in getattr(self, "pending_skills", []) if item.meta.name == name), None)
        if skill is None:
            return None
        # 信任键与 loader 口径一致：loader 内部对 project_root 做 resolve()。
        remember_skill_trust(
            self.skill_trust_path,
            trust_key_for(skill, self.cwd),
            skill.meta.name,
            skill_fingerprint(skill),
        )
        refreshed, self.pending_skills = load_catalog_with_pending(
            self.cwd,
            trust_path=self.skill_trust_path,
        )
        # 已注册的工具和 Executor 仍持有启动时的目录引用。
        self.skills_catalog.replace_all(refreshed.list())
        self._register_skill_tool_specs()
        self._reload_skill_commands()
        return describe_skill(skill)

    # ── Skill 接线 ──────────────────────────────────────

    def _setup_skills(self) -> None:
        """启动期 Skill 接线：三层扫描 → 注册 LoadSkill/InstallSkill → fail-fast 校验 → 注册命令。

        单个 Skill 的问题（解析失败、依赖缺失、与内置命令重名）只跳过它自己，
        全部打到 stderr，不阻断启动。
        """
        self.active_skills = ActiveSkills()
        # 信任门与 hooks 同构：项目级 Skill 在 /skill allow 确认前不进目录。
        self.skills_catalog, self.pending_skills = load_catalog_with_pending(
            self.cwd,
            trust_path=self.skill_trust_path,
        )
        warn_pending_skills(self.pending_skills)
        self.registry.register_skill_tool(LoadSkillTool(self.skills_catalog, self.active_skills, self.registry))
        self.registry.register_skill_tool(InstallSkillTool(self.skills_catalog, self.cwd, self._reload_skill_commands))
        self._register_skill_tool_specs()
        self.skill_executor = Executor(
            self.skills_catalog,
            self.active_skills,
            self.registry,
            # 0 providers 时这里是 None：Executor 只在 _ready()（provider 就绪）
            # 之后才真正用它创建 provider，占位不会被执行路径碰到。
            self.providers[self.current_provider_index] if self.providers else None,
            self.agent_system_prompt,
            permission_engine=self.permission_engine,
            permission_prompt=self.permission_prompt,
            # 与 Agent 工具子代理同构：fork 也走当前 Hook 引擎（/hooks allow
            # 会整体重载引擎，用 lambda 取最新实例）。
            hook_engine=lambda: self.hook_engine,
            version=self.version,
            max_iterations=self.preferences.max_iterations,
            # 运行期取模块级 new_provider：测试 monkeypatch 的是 codepulse.tui.app 的名字。
            provider_factory=lambda cfg: tui_app_symbol("new_provider", new_provider)(cfg),
            ready=lambda: self.provider is not None,
            file_history=lambda: self.file_history,
            make_checkpoint=lambda label: self.session_controller.checkpoint(label),
        )
        expected = set(self.skills_catalog.names())
        registered = set(register_skills_as_commands(self.cmd_registry, self.skill_summaries(), self.skill_executor))
        for name in sorted(expected - registered):
            print(f"[skills] warning: skill {name} 与既有命令重名，未注册为斜杠命令", file=sys.stderr)

    def skill_summaries(self) -> list[SkillSummary]:
        return [
            SkillSummary(skill.meta.name, skill.meta.description, str(skill.source), skill.meta.mode)
            for skill in self.skills_catalog.list()
        ]

    def _reload_skill_commands(self) -> None:
        """InstallSkill 之后的命令同步：摘掉旧 skill 命令再按最新 Catalog 注册。"""
        remove_skill_commands(self.cmd_registry)
        register_skills_as_commands(self.cmd_registry, self.skill_summaries(), self.skill_executor)
