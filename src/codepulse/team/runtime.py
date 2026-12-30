"""把长期队员接到既有后台任务与会话存储。"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, replace

_LOG = logging.getLogger(__name__)

from .. import sessions
from ..agent import Agent, AgentOptions, AgentRuntime
from ..agent.agent_tool import AgentArgs, AgentTool
from ..conversation import Conversation
from ..task import Status
from ..tool import new_default_registry, with_cwd
from ..tool.filter import FilterParams, apply_agent_tool_filter
from .manager import Member, Team, TeamContext, current_team, sanitize_team_name
from .tools import COLLABORATION_TOOLS, SendMessageTool, TaskCreateTool, TaskGetTool, TaskListTool, TaskUpdateTool

TEAM_PROMPT = """
You are a persistent teammate. Your final reply is reported to the lead.
Strictly honor the lead's shared interface, schema, and layout/coordinate contract;
do not silently invent incompatible globals, coordinates, or APIs.
Use SendMessage to communicate directly with lead or other teammates; plain text
is not delivered to peers. Use TaskCreate/TaskList/TaskGet/TaskUpdate for the shared
task board. Report blockers and mark your assigned tasks completed when done.
Before reporting completion, self-verify your changed files (syntax, unit/render sanity,
including balanced Canvas save/restore and complete fill/stroke for rendering code) and
concisely report the result, exact modified files, verified scope, and any unresolved blockers
(omit solved intermediate retries, tool logs, and redundant filler).
After finishing, you remain idle and can receive follow-up work.
"""


def _team_worktree_guidance(sandbox) -> str:
    if sandbox is None or not getattr(sandbox, "root_only", False):
        return (
            "If assigned a Worktree, make all changes there and report the branch, "
            "modified files, and verification results to the lead. Never merge peers' branches yourself.\n"
        )
    parts = ["You are working inside an isolated Worktree. Make all edits inside your Worktree root."]
    if sandbox.worktree_execution_error("git_commit"):
        parts.append(
            "Write-mode Git tools (e.g. git_commit/git_stage) are blocked in isolated Worktrees; "
            "leave changes in the Worktree working tree and report changed files to the lead for review and commit."
        )
    else:
        parts.append("Commit your task changes on the Worktree branch and report branch and test results to the lead.")
    if sandbox.worktree_execution_error("run"):
        parts.append(
            "Shell command execution (`run`) is disabled in this isolated Worktree environment; "
            "do not call `run`, rely on file read/edit/search tools, and list verification commands for the lead."
        )
    parts.append("Never merge peers' branches yourself.")
    return " ".join(parts) + "\n"


class TeammateAgent(Agent):
    def __init__(self, *args, team_context: TeamContext, role_mode, **kwargs):
        super().__init__(*args, **kwargs)
        self.team_context = team_context
        self._role_mode = role_mode

    def apply_plan_requirement(self, required: bool) -> None:
        # Approval releases the temporary gate while preserving the role's own restrictions.
        engine = self.permission_engine
        mode = self._role_mode
        if mode == "default" and engine.parent is not None:
            mode = engine.parent.mode
        engine.set_mode("plan" if required else mode)

    def _select_iteration_tools(self, mode):
        if self._tool_loading is not None:
            # 协作工具每轮首回合立即可用，避免队友先多花一轮 discover_tools 才能汇报进度。
            self._tool_loading.loaded.update(COLLABORATION_TOOLS)
        return super()._select_iteration_tools(mode)

    async def run_to_completion(self, conv, task="", events=None):
        token = current_team.set(self.team_context)
        try:
            with with_cwd(self.cwd):
                return await super().run_to_completion(conv, task, events)
        finally:
            current_team.reset(token)


class TeamRuntime:
    def __init__(self, manager, agent_tool: AgentTool):
        self.manager = manager
        self.agent_tool = agent_tool
        self.tasks = agent_tool.task_manager
        self.watchers: set[asyncio.Task] = set()
        self.writers: dict[str, sessions.Writer] = {}
        self._member_locks: dict[str, asyncio.Lock] = {}
        self.closing = False
        manager.runtime = self

    def _member_lock(self, agent_id: str) -> asyncio.Lock:
        lock = self._member_locks.get(agent_id)
        if lock is None:
            lock = asyncio.Lock()
            self._member_locks[agent_id] = lock
        return lock

    def _make_agent(self, team: Team, member: Member):
        host = self.agent_tool.host()
        if host is None or host.provider is None:
            raise ValueError("模型尚未就绪")
        definition = self.agent_tool.catalog.resolve(member.agent_type or "general-purpose")
        if definition is None:
            raise ValueError(f"未知 subagent_type：{member.agent_type}")
        cwd = member.worktree_path or host.cwd
        # Each teammate owns file-read snapshots and a sandbox rooted at its cwd.
        registry = new_default_registry(cwd)
        registry.sandbox.root_only = bool(member.worktree_path)
        for disabled_name in getattr(host.registry, "_disabled", ()):
            registry.disable(disabled_name)
        for tool_name, attrs in (
            ("review_ui", ("config_path", "user_config", "trust_path")),
            ("generate_image", ("config_path", "user_config", "fallback_config", "trust_path")),
            ("generate_video", ("config_path", "user_config", "fallback_config", "trust_path")),
        ):
            host_tool = host.registry.get(tool_name)
            child_tool = registry.get(tool_name)
            if host_tool is not None and child_tool is not None:
                for attr in attrs:
                    if hasattr(host_tool, attr) and hasattr(child_tool, attr):
                        setattr(child_tool, attr, getattr(host_tool, attr))
        from ..tool.skill_tool import SkillTool
        for item in host.registry.definitions():
            name = str(item["name"])
            if registry.get(name) is not None or name in COLLABORATION_TOOLS:
                continue
            tool_obj = host.registry.get(name)
            # Only forward stateless/scoped dynamic tools (MCP and SkillTool).
            # Never leak host-bound tools (TaskStop, open_preview, load_skill, install_skill).
            if tool_obj is not None and (name.startswith("mcp__") or isinstance(tool_obj, SkillTool)):
                registry.register(tool_obj)
        for cls in (TaskCreateTool, TaskGetTool, TaskListTool, TaskUpdateTool, SendMessageTool):
            registry.register(cls(self.manager))
        child_host = replace(host, registry=registry, cwd=cwd)
        args = AgentArgs(model=member.model)
        base = self.agent_tool._build_child(child_host, definition, args, list(definition.tools), list(definition.disallowed_tools), False, False, member.name, cwd=cwd)
        system = base.system + TEAM_PROMPT + _team_worktree_guidance(registry.sandbox)
        system += f"\nYour team is {team.name}; your name is {member.name}; teammates: {', '.join(team.members)}."
        if member.plan_mode_required:
            system += "\nFirst produce a plan. Wait for lead approval before implementing."
        names = registry.names()
        allowed = apply_agent_tool_filter(FilterParams(
            all=names, source=int(definition.source), allowed=list(definition.tools),
            disallowed=list(definition.disallowed_tools),
            skill_tools=registry.skill_tool_names(),
        ))
        # Only actual team members get the shared board and mailbox. A role's
        # explicit deny list is still applied by the agent after this step.
        allowed.extend(n for n in names if n in COLLABORATION_TOOLS and n not in allowed)
        # 不再额外传 `tool_filter=lambda n: n in allowed`：allowed_tools + denied_tools
        # 已经完整限定真实工具集合；多套一层只认已注册名的 tool_filter 会把虚拟的
        # discover_tools 一起过滤掉，迫使队友把全部 MCP schema 一次性塞进首轮请求而爆窗。
        agent = TeammateAgent(
            base.provider,
            registry,
            system_prompt=system,
            options=AgentOptions(
                cwd=cwd,
                version=host.version,
                max_turns=min(definition.max_turns or host.max_iterations, host.max_iterations),
                allowed_tools=allowed,
                denied_tools=list(definition.disallowed_tools),
                dont_ask=definition.dont_ask,
                origin="team",
                tool_loading=base.tool_loading_override,
            ),
            runtime=AgentRuntime(
                permission_engine=base.permission_engine,
                approval_upgrader=base.approval_upgrader,
                hook_engine=host.hook_engine,
                file_history=base.file_history,
                active_skills=base.active_skills,
                notification_fn=lambda: self.manager.drain(team.name, member.name),
                summary_provider=host.summary_provider if base.provider is host.provider else None,
            ),
            team_context=TeamContext(team.name, member.name),
            role_mode=definition.permission_mode if host.permission_engine is not None else base.permission_engine.mode,
        )
        agent.apply_plan_requirement(member.plan_mode_required)
        agent._owns_provider = getattr(base, "_owns_provider", False)
        return agent

    def _conversation(self, member: Member) -> Conversation:
        if member.session_id:
            try:
                _, conv = sessions.load_session(str(self.manager.work_dir), member.session_id)
            except FileNotFoundError:
                conv = Conversation()
            except (OSError, ValueError):
                member.session_id = sessions.new_session_id()
                conv = Conversation()
        else:
            member.session_id = sessions.new_session_id()
            conv = Conversation()
        # 续派同一位队员会再走一次这里。旧 Writer 攥着一个打开的追加句柄，
        # 不关就每续派一次泄漏一个（直到 GC 才回收，Windows 上还会挡住文件操作）。
        previous = self.writers.pop(member.agent_id, None)
        if previous is not None:
            previous.close()
        writer = sessions.Writer(self.manager.work_dir, member.session_id)
        self.writers[member.agent_id] = writer
        conv.on_append = writer.append
        conv.on_replace = writer.replace_all
        conv.on_patch = writer.patch
        return conv

    async def spawn(self, team: str, name: str, task: str, subagent_type: str = "general-purpose", model: str = "inherit", isolation: str = "", plan_mode_required: bool = False) -> dict:
        if self.closing:
            raise ValueError("团队执行环境正在退出")
        if sanitize_team_name(name) != name or name == "lead":
            raise ValueError("队员名称只能使用字母、数字、下划线、连字符，且不能是 lead")
        if isolation not in {"", "worktree"}:
            raise ValueError("isolation 只支持 worktree")
        group = self.manager.get(team) or self.manager.create(team)
        if name in group.members:
            raise ValueError("队员已存在，请用 SendMessage 续派")
        definition = self.agent_tool.catalog.resolve(subagent_type)
        if definition is None:
            raise ValueError(f"未知 subagent_type：{subagent_type}")
        member = Member(name, agent_type=subagent_type, model=model, backend_type=group.backend, plan_mode_required=plan_mode_required)
        # Validate provider before allocating a worktree or session.
        host = self.agent_tool.host()
        if host is None or host.provider is None:
            raise ValueError("模型尚未就绪")
        member.provider_name = host.provider.name
        member.provider_model = str(getattr(host.provider, "model", "") or "")
        member.permission_mode = host.permission_engine.mode if host.permission_engine else "default"
        created_worktree_name = ""
        if isolation == "worktree" or definition.isolation == "worktree":
            if self.agent_tool.worktree_mgr is None:
                raise ValueError("当前目录不支持 Worktree 隔离（仅在打开 Git 仓库根目录作为项目时可用）；请省略 isolation 参数，改为给各队员分配互不冲突的文件或子目录")
            created_worktree_name = "agent-" + member.agent_id.removeprefix("member_")
            worktree = await self.agent_tool.worktree_mgr.create(created_worktree_name, "HEAD", manual=True)
            member.worktree_path, member.branch = worktree.path, worktree.branch
        self.manager.set_member(group, name, member)
        agent = None
        try:
            if group.backend != "in-process":
                from .pane import spawn_pane
                member.session_id = sessions.new_session_id()
                member.status = "planning" if member.plan_mode_required else "running"
                group.save()
                group.mailbox(name).send("lead", task)
                member.pane_id = await spawn_pane(group, member, self.manager.work_dir)
                member.status = "planning" if member.plan_mode_required else "running"
                group.save()
                return {"team": group.name, **asdict(member)}
            group.claim_workers()
            agent = self._make_agent(group, member)
            member.provider_name = str(getattr(agent.provider, "name", "") or member.provider_name)
            member.provider_model = str(getattr(agent.provider, "model", "") or member.provider_model)
            conv = self._conversation(member)
            member.status = "planning" if member.plan_mode_required else "running"
            member.task_id = await self.tasks.launch(
                agent,
                conv,
                self._task_name(group, member),
                task,
                subagent_type=member.agent_type,
                description=f"{group.name} / {member.name}",
                model_name=member.provider_model,
            )
            group.save()
            self._watch(group, member)
            return {"team": group.name, "name": name, "task_id": member.task_id, "status": member.status, "worktree_path": member.worktree_path, "branch": member.branch}
        except BaseException as exc:
            if member.task_id:
                try:
                    await self.tasks.stop(member.task_id)
                except Exception:
                    _LOG.debug("团队成员 %s 启动回滚停止任务失败", name, exc_info=True)
            elif agent is not None and getattr(agent, "_owns_provider", False):
                from ..runtime_services import close_provider
                await asyncio.gather(close_provider(agent.provider), return_exceptions=True)
            if member.pane_id:
                try:
                    from .pane import kill_pane
                    await kill_pane(member)
                except Exception:
                    _LOG.debug("团队成员 %s 启动回滚关闭窗格失败", name, exc_info=True)
            self.manager.pop_member(group, name)
            group.release_idle_workers()
            try:
                group.save()
            except Exception:
                _LOG.warning("团队 %s 回滚后保存成员状态失败", group.name, exc_info=True)
            writer = self.writers.pop(member.agent_id, None)
            if writer:
                writer.close()
            if created_worktree_name and self.agent_tool.worktree_mgr is not None:
                cleaned = False
                try:
                    await self.agent_tool.worktree_mgr.remove(created_worktree_name)
                    cleaned = True
                except Exception:
                    _LOG.warning("团队成员 %s 启动回滚清理 Worktree %s 失败", name, created_worktree_name, exc_info=True)
                if not cleaned and member.worktree_path and isinstance(exc, Exception):
                    raise ValueError(f"{exc}；已创建的 Worktree 保留供检查：{member.worktree_path}（{member.branch}）") from exc
            elif member.worktree_path and isinstance(exc, Exception):
                raise ValueError(f"{exc}；已创建的 Worktree 保留供检查：{member.worktree_path}（{member.branch}）") from exc
            raise

    @staticmethod
    def _task_name(team, member):
        return f"team:{team.name}:{member.name}"

    def _watch(self, team, member):
        bt = self.tasks.get(member.task_id)
        if bt is None or bt.handle is None:
            return
        handle = bt.handle
        async def watch():
            try:
                try:
                    await handle
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOG.debug("团队成员 %s 后台任务执行异常", member.name, exc_info=True)
                async with self._member_lock(member.agent_id):
                    # Manager clears its finished handle to release frames. A
                    # reassignment reuses the id, but creates a new task record.
                    if (self.closing or self.tasks.get(bt.id) is not bt or member.task_id != bt.id
                            or self.manager.get(team.name) is not team
                            or team.members.get(member.name) is not member or member.status == "stopped"):
                        return
                    member.status = str(bt.status)
                    if bt.status is Status.COMPLETED:
                        member.status = "awaiting_approval" if member.plan_mode_required else "idle"
                    member.last_message = bt.result or (str(bt.err) if bt.err else str(bt.status))
                    member.tool_count = bt.tool_count
                    member.tokens = bt.usage.input + bt.usage.output
                    member.last_activity = bt.last_activity
                    team.save()
                    team.mailbox("lead").send(member.name, member.last_message,
                                              type="plan_approval_request" if member.status == "awaiting_approval" else "idle_notification",
                                              summary=member.status)
                    if not member.plan_mode_required and bt.status is Status.COMPLETED and team.mailbox(member.name).read():
                        await self._wake_locked(team, member, "text", {})
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.warning("团队成员 %s 状态监控回调失败", member.name, exc_info=True)
            finally:
                team.release_idle_workers()
        watcher = asyncio.create_task(watch())
        self.watchers.add(watcher)
        watcher.add_done_callback(self.watchers.discard)

    def validate_wake(self, member, message_type):
        if self.closing:
            raise ValueError("团队执行环境正在退出")
        if member.backend_type != "in-process" or message_type == "shutdown_request":
            return
        if member.status == "stopped":
            raise ValueError("队员已经终止，请重新创建队员")
        bt = self.tasks.get(member.task_id)
        if message_type == "plan_approval_response" and bt and not bt.terminated:
            raise ValueError("队员仍在生成计划")
        if bt and not bt.terminated:
            return
        if bt and bt.status is Status.FAILED:
            if message_type == "text":
                return
            raise ValueError("队员任务失败，请发送新指令后重新执行")
        if member.plan_mode_required and message_type != "plan_approval_response":
            return
        if bt is not None and bt.status is not Status.COMPLETED:
            raise ValueError(f"队员任务状态为 {bt.status}，请重新启动队员")
        if message_type == "plan_approval_response" and not member.plan_mode_required:
            raise ValueError("队员没有待审批的计划")

    async def wake(self, team, member, message_type, payload):
        if message_type == "shutdown_request":
            if member.backend_type != "in-process":
                from .pane import wake_pane
                await wake_pane(member)
                return
            await self.stop_member(team, member)
            team.mailbox("lead").send(member.name, "Shutdown acknowledged", type="shutdown_response")
            return
        async with self._member_lock(member.agent_id):
            team.claim_workers()
            try:
                await self._wake_locked(team, member, message_type, payload)
            finally:
                team.release_idle_workers()

    async def _wake_locked(self, team, member, message_type, payload):
        if self.closing:
            raise ValueError("团队执行环境正在退出")
        if member.backend_type != "in-process":
            from .pane import spawn_pane, wake_pane
            if message_type == "plan_approval_response":
                member.plan_mode_required = not bool(payload.get("approve", False))
            if not member.pane_id:
                member.status = "planning" if member.plan_mode_required else "running"
                team.save()
                member.pane_id = await spawn_pane(team, member, self.manager.work_dir)
                team.save()
            else:
                await wake_pane(member)
            return
        if member.status == "stopped":
            raise ValueError("队员已经终止，请重新创建队员")
        bt = self.tasks.get(member.task_id)
        if message_type == "plan_approval_response" and bt and not bt.terminated:
            raise ValueError("队员仍在生成计划")
        if bt and not bt.terminated:
            return  # next loop iteration reads the mailbox
        if bt is not None and bt.status is Status.FAILED and message_type == "text":
            # A fresh assignment gets a fresh worker. Keep the failed task's
            # record and recover the member's existing session and worktree.
            if getattr(bt.sub_agent, "_owns_provider", False):
                from ..runtime_services import close_provider
                await close_provider(bt.sub_agent.provider)
                bt.sub_agent._owns_provider = False
            bt = None
        elif member.plan_mode_required and message_type != "plan_approval_response":
            return
        if bt is not None and bt.status is not Status.COMPLETED:
            raise ValueError(f"队员任务状态为 {bt.status}，请重新启动队员")
        prev_plan_mode = member.plan_mode_required
        if message_type == "plan_approval_response":
            if not member.plan_mode_required:
                raise ValueError("队员没有待审批的计划")
            member.plan_mode_required = not bool(payload.get("approve", False))
        next_status = "planning" if member.plan_mode_required else "running"
        if bt is None or bt.sub_agent is None:
            agent = None
            try:
                agent = self._make_agent(team, member)
                conv = self._conversation(member)
                member.task_id = await self.tasks.launch(agent, conv, self._task_name(team, member), "处理团队邮箱中的新指令。")
            except BaseException:
                member.plan_mode_required = prev_plan_mode
                writer = self.writers.pop(member.agent_id, None)
                if writer is not None:
                    writer.close()
                if getattr(agent, "_owns_provider", False):
                    from ..runtime_services import close_provider
                    await asyncio.gather(close_provider(agent.provider), return_exceptions=True)
                raise
            member.status = next_status
        else:
            prev_mode = bt.sub_agent.permission_engine.mode
            if message_type == "plan_approval_response":
                bt.sub_agent.apply_plan_requirement(member.plan_mode_required)
            try:
                await self.tasks.send_message(self._task_name(team, member), "处理团队邮箱中的新指令。")
            except BaseException:
                member.plan_mode_required = prev_plan_mode
                if message_type == "plan_approval_response":
                    bt.sub_agent.permission_engine.set_mode(prev_mode)
                raise
            member.status = next_status
        team.save()
        self._watch(team, member)

    async def stop_member(self, team, member):
        if team.foreign_workers():
            raise ValueError("请在运行该团队的窗口停止队员")
        async with self._member_lock(member.agent_id):
            if member.backend_type == "in-process":
                member.status = "stopped"
                await self.tasks.stop(member.task_id)
                bt = self.tasks.get(member.task_id)
                if bt and bt.handle:
                    await asyncio.gather(bt.handle, return_exceptions=True)
                if bt is not None and getattr(bt.sub_agent, "_owns_provider", False):
                    from ..runtime_services import close_provider
                    await asyncio.gather(close_provider(bt.sub_agent.provider), return_exceptions=True)
            else:
                from .pane import kill_pane
                await kill_pane(member)
                member.status = "stopped"
                member.pane_id = ""
                team.save_progress(member)
            writer = self.writers.pop(member.agent_id, None)
            if writer:
                writer.close()
            team.save()
        team.release_idle_workers()
        lock = self._member_locks.get(member.agent_id)
        if lock is not None and not lock.locked():
            self._member_locks.pop(member.agent_id, None)

    async def stop_team(self, team):
        with self.manager._lock:
            members = list(team.members.values())
        for member in members:
            if member.name != "lead":
                await self.stop_member(team, member)

    async def close(self):
        if self.closing:
            return
        self.closing = True
        try:
            for team in self.manager.list():
                if team.foreign_workers():
                    continue
                with self.manager._lock:
                    members = list(team.members.values())
                for member in members:
                    if member.name != "lead":
                        if member.status == "stopped":
                            continue
                        # Exit retains transcripts and permits recovery on next launch.
                        try:
                            await self.stop_member(team, member)
                        except Exception:
                            _LOG.debug("关闭团队时停止成员 %s 失败", member.name, exc_info=True)
                            continue
                        member.status = "idle"
                        if member.backend_type != "in-process":
                            member.pane_id = ""
                            try:
                                with team.lock_current():
                                    (team.directory / "progress" / f"{member.agent_id}.json").unlink(missing_ok=True)
                            except (OSError, ValueError):
                                _LOG.debug("团队已移除或无法清理成员进度", exc_info=True)
                try:
                    team.save()
                except Exception:
                    _LOG.warning("关闭团队 %s 时保存状态失败", team.name, exc_info=True)
        finally:
            if self.watchers:
                await asyncio.gather(*self.watchers, return_exceptions=True)
            self._member_locks.clear()
            if getattr(self.manager, "runtime", None) is self:
                self.manager.runtime = None
