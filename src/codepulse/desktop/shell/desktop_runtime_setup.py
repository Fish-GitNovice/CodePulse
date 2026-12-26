"""Runtime integration setup: hooks, skills, worktrees, subagents, and background consumers."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading

TEAM_POLL_SECONDS = 0.5

from codepulse import __version__
from codepulse.desktop import desktop_events as events
from codepulse.hook import DispatchResult, Event as HookEvent
from codepulse.hook.loader import activated_pending, approve_pending, load_with_pending as load_hooks_with_pending
from codepulse.permission import PermissionEngine
from codepulse.runtime_policy import MAX_AGENT_ITERATIONS as MAX_ITERATIONS
from codepulse.session.backends import ProjectBackend
from codepulse.session.hooks import HookBinding
from codepulse.skills.active import ActiveSkills
from codepulse.skills.catalog import load_catalog_with_pending
from codepulse.skills.trust import remember_trust as remember_skill_trust, skill_fingerprint, trust_key_for


class RuntimeSetupController:
    """Coordinates desktop runtime bindings for hooks, skills, worktrees, and subagents."""

    def __init__(self, app) -> None:
        self._app = app

    def bind_hook_subagent_runner(self, engine) -> None:
        if engine is None or not hasattr(engine, "set_subagent_runner"):
            return
        from codepulse.agent.contracts import run_hook_subagent
        from codepulse.hook import ExecutionResult
        from codepulse.llm import new_provider, summary_provider_for
        from codepulse.runtime_services import close_provider

        async def _runner(action, payload, timeout, blocking):
            app = self._app
            live_provider = getattr(app, "live_provider", None)
            temp_provider = None
            temp_summary = None
            provider = live_provider
            summary_provider = getattr(app, "live_summary_provider", None)
            if provider is None:
                providers = getattr(app, "providers", ()) or ()
                if not providers:
                    return ExecutionResult(error="no provider configured for subagent hook")
                index = min(max(getattr(app, "provider_index", 0), 0), len(providers) - 1)
                cfg = app._effective_provider_config(providers[index])
                temp_provider = provider = new_provider(cfg)
                temp_summary = summary_provider = summary_provider_for(cfg)
            registry = getattr(app, "live_registry", None)
            if registry is None:
                from codepulse.tool import new_default_registry
                registry = new_default_registry(self.effective_cwd())
            perm = getattr(app, "live_permission", None)
            if perm is None:
                mode = "plan" if getattr(app, "plan_mode", False) else getattr(app, "permission_mode", "default")
                perm = PermissionEngine(self.effective_cwd(), mode=mode, sandbox=registry.sandbox)
            try:
                return await run_hook_subagent(
                    provider=provider,
                    registry=registry,
                    cwd=self.effective_cwd(),
                    action=action,
                    payload=payload,
                    timeout=timeout,
                    blocking=blocking,
                    system_prompt=self._skill_system_prompt(),
                    permission_engine=perm,
                    summary_provider=summary_provider,
                )
            finally:
                if temp_provider is not None or temp_summary is not None:
                    await asyncio.gather(
                        *(close_provider(item) for item in (temp_provider, temp_summary) if item is not None),
                        return_exceptions=True,
                    )

        engine.set_subagent_runner(_runner)

    def _load_session_hooks(self):
        """加载当前项目的 hooks；返回 (引擎, 被信任门挡下的项目级规则)。"""
        engine, pending = load_hooks_with_pending(self._app.project, trust_path=self._app.hook_trust_path)
        self.bind_hook_subagent_runner(engine)
        return engine, pending

    def _hooks_allow_command(self, arguments):
        """拒绝排队期间切换项目或同名规则被替换的确认请求。"""
        from codepulse.command.builtin_hook import _describe

        try:
            identity = json.loads(arguments)
        except (TypeError, ValueError, RecursionError):
            identity = None
        rule = next((item for item in getattr(self._app, "pending_hook_rules", [])
                     if [item.name, item.source, item.pending_digest] == identity), None)
        if rule is None:
            self._app._command_output("待确认的项目或规则已变更，请重新查看 /hooks。", True)
            return
        approved = approve_pending(rule, self._app.project, self._app.hook_trust_path)
        # 重载引擎：被挡下的规则此刻转正，其余状态不变。只把新引擎挂到当前
        # runtime 上——bind() 会重置会话身份（新 session_id、丢 writer），
        # 确认一条 hook 不该让用户丢掉正在进行的会话。
        self._app.hook_engine, self._app.pending_hook_rules = self._load_session_hooks()
        self._app.context_runtime.hook_engine = self._app.hook_engine
        if approved and activated_pending(self._app.hook_engine, rule):
            self._app._command_output(f"已确认并激活 hook「{rule.name}」。{_describe(rule)}")
        else:
            self._app._command_output("无法确认当前规则，请重新查看 /hooks 并检查信任文件。", True)

    def _skills_allow_command(self, name):
        """`/skill allow <名称>` 的 GUI 线程落地：写信任库并重扫 Skill 目录。

        `/skill` 命令本体在 worker 线程跑（Kind.LOCAL），它经
        `DesktopCommandUI.allow_skill` 投递意图到这里；这里只做状态变更，
        回显文案由命令层负责。重扫走 `_setup_skills`：目录、专属工具、
        fail-fast 校验与斜杠命令整套重建，与其余安装路径同一条管线。
        """
        skill = next((item for item in getattr(self._app, "pending_skills", [])
                      if item.meta.name == name), None)
        if skill is None:
            # 意图排队期间清单可能已随项目切换消失：只提示不落地。
            self._app._command_output(f"没有待确认的 Skill「{name}」。", True)
            return
        remember_skill_trust(self._app.skill_trust_path, trust_key_for(skill, self._app.project),
                             skill.meta.name, skill_fingerprint(skill))
        self._setup_skills()
        remaining = getattr(self._app, "pending_skills", [])
        if remaining:
            names = "、".join(item.meta.name for item in remaining)
            self._app._command_output(f"仍有 {len(remaining)} 个待确认的 Skill：{names}")

    def _adopt_session(self, session_id, *, synced: bool = False):
        """Point the runtime at an existing session so archives stay together."""
        self._app.session_controller.bind(self._app.project, self._app.conversation, session_id,
                                     active_skills=getattr(self._app, "active_skills", None),
                                     hook_engine=self._app.hook_engine, synced=synced)
        # 会话指针换了，侧栏高亮要跟着走：`/resume`、启动恢复、切空间这些路径
        # 不经过点击，也不会每次都刷新列表。
        navigation = getattr(self._app, "sidebar_navigation", None)
        if navigation is not None:
            navigation.mark_active_session()

    # ── Skill：扫描 / 工具 / 斜杠命令 ─────────────────────────
    def _setup_skills(self):
        """Same three-layer scan and tool wiring the terminal client uses."""
        self._app.active_skills = ActiveSkills()
        self.refresh_skills()

    def refresh_skills(self) -> int:
        """Reload skills from disk with trust gate, rebuild skill tools, and update slash commands."""
        # 信任门与 hooks 同构：项目级 Skill 在 /skill allow 确认前不进目录。
        self._app.skills_catalog, self._app.pending_skills = load_catalog_with_pending(
            self._app.project, trust_path=self._app.skill_trust_path)
        if self._app.pending_skills and hasattr(self._app, "_status_timer"):
            names = "、".join(skill.meta.name for skill in self._app.pending_skills)
            self._app._set_status(
                f"发现 {len(self._app.pending_skills)} 个未确认的 Skills（项目或远端安装），已停用：{names}；"
                "输入 /skill 查看详情，/skill allow <名称> 确认", timeout_ms=10000)
        # 安装技能与工具注册表只在初始化技能/首次装配时加载，避免拖慢模块导入。
        from codepulse.skills.executor import Executor
        from codepulse.tool import InstallSkillTool, LoadSkillTool, SkillTool, new_default_registry

        registry = new_default_registry(self._app.project)
        registry.register_skill_tool(LoadSkillTool(self._app.skills_catalog, self._app.active_skills, registry))
        registry.register_skill_tool(
            InstallSkillTool(self._app.skills_catalog, self._app.project, self._reload_skill_commands)
        )
        for skill in self._app.skills_catalog.list():
            for spec in skill.tool_specs:
                try:
                    registry.register_skill_tool(SkillTool(spec))
                except ValueError:
                    continue
        for issue in self._app.skills_catalog.validate_tools(registry):
            self._app.skills_catalog.remove(issue.skill_name)
        self._app.skills_registry = registry
        self._app.skill_tools = [
            registry.get(name) for name in ("load_skill", "install_skill") if registry.get(name) is not None
        ]
        for skill in self._app.skills_catalog.list():
            self._app.skill_tools.extend(
                registry.get(spec.name) for spec in skill.tool_specs if registry.get(spec.name) is not None
            )
        providers = getattr(self._app, "providers", ()) or ()
        active_cfg = (
            self._app._effective_provider_config(
                providers[min(max(self._app.provider_index, 0), len(providers) - 1)]
            )
            if providers
            else None
        )
        self._app.skill_executor = Executor(
            self._app.skills_catalog,
            self._app.active_skills,
            registry,
            active_cfg,
            self._skill_system_prompt,
            permission_engine=self._skill_fork_permission_engine,
            permission_prompt=self._app._ask_permission,
            # 与 Agent 工具子代理同构：fork 也走当前项目的 Hook 引擎，
            # PreToolUse 拦截对 Skill 子代理同样生效。用 lambda 取最新引擎，
            # /hooks allow 之类的运行期重载不被启动期快照锁死。
            hook_engine=lambda: self._app.hook_engine,
            version=__version__,
            # fork 出去的 Skill 也吃用户设的轮次上限：写项目时它同样会跑很久。
            max_iterations=getattr(self._app, "max_iterations", MAX_ITERATIONS),
            file_history=lambda: self._app.file_history,
            make_checkpoint=lambda label: self._app.session_controller.checkpoint(label),
        )
        self._reload_skill_commands()
        return len(self._app.skills_catalog.list())

    def _skill_fork_permission_engine(self):
        """Skill fork 子代理的权限引擎。

        优先复用当前回合的 live 引擎——它带 UI 档位、会话授权和最新规则；
        回合还没跑过时按当前 UI 档位现建。绝不能像旧实现那样裸建引擎：
        mode=None 会回落到用户层 defaultMode，用户层写 bypassPermissions 而
        会话选「默认」时，子代理就绕过了会话档位。
        """
        live = getattr(self._app, "live_permission", None)
        if live is not None:
            return live
        return PermissionEngine(
            self._app.project,
            mode="plan" if getattr(self._app, "plan_mode", False) else getattr(self._app, "permission_mode", None),
            sandbox=getattr(getattr(self._app, "skills_registry", None), "sandbox", None),
        )

    def _skill_system_prompt(self):
        providers = getattr(self._app, "providers", ()) or ()
        cfg = providers[min(max(self._app.provider_index, 0), len(providers) - 1)] if providers else None
        return self._app._agent_system_prompt(cfg)

    def register_extra_tools(self, registry):
        """Give the turn registry the Skill tools plus the sub-Agent / team tools."""
        for tool in getattr(self._app, "skill_tools", []):
            try:
                registry.register_skill_tool(tool)
            except ValueError:
                continue
        for tool in (*getattr(self._app, "agent_tools", []), *getattr(self._app, "team_tools", [])):
            try:
                registry.register(tool)
            except ValueError:
                continue

    # ── Worktree 隔离（ch14）──────────────────────────────────
    def _setup_worktree(self):
        """目录不是 git 仓库根时保持 None：/worktree 会明确说明原因。"""
        self._app.active_cwd = ""
        self._app._worktree_generation = getattr(self._app, "_worktree_generation", 0) + 1
        self._app._worktree_probe_inflight = False
        if self._app.selected_project is None:
            self._app.worktree_manager = None
            return
        project = self._app.project
        # 已有激活中的 worktree 会话时必须同步恢复 active_cwd；否则把 git 探测
        # 放到后台线程，避免每次打开/切换项目在 GUI 线程上阻塞等待子进程。
        session_file = project / ".codepulse" / "worktree_session.json"
        if session_file.is_file():
            from codepulse.worktree_adapter import open_manager

            self._app.worktree_manager = open_manager(project)
            if self._app.worktree_manager is None:
                return
            session = self._app.worktree_manager.current_session()
            # 上次没退出 Worktree 就关了客户端：恢复成「还在副本里」，否则用户以为
            # 自己的改动落在主仓库上，而实际上它们一直写在副本目录。
            if session is not None and session.worktree_path:
                self._app.active_cwd = session.worktree_path
            self._schedule_stale_worktree_sweep(self._app.worktree_manager)
            return
        self._app.worktree_manager = None
        if not (os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE")):
            try:
                if not (project / ".git").exists():
                    return
            except OSError:
                return
        self._app._worktree_probe_inflight = True
        generation = self._app._worktree_generation

        def probe():
            try:
                from codepulse.worktree_adapter import open_manager

                manager = open_manager(project)
            except Exception:
                manager = None
            try:
                self._app._worktree_ready.emit(generation, project, manager)
            except RuntimeError:
                pass

        threading.Thread(target=probe, name="codepulse-worktree-probe", daemon=True).start()

    def _on_worktree_ready(self, generation, project, manager):
        if getattr(self._app, "_closing", False):
            return
        if generation != getattr(self._app, "_worktree_generation", 0) or project != self._app.project:
            return
        if not getattr(self._app, "_worktree_probe_inflight", False) or getattr(self._app, "worktree_manager", None) is not None:
            return
        self._app._worktree_probe_inflight = False
        self._app.worktree_manager = manager
        if manager is not None:
            session = manager.current_session()
            if session is not None and session.worktree_path:
                self._app.active_cwd = session.worktree_path
            self._schedule_stale_worktree_sweep(manager)
        backend = getattr(self._app, "project_backend", None)
        if backend is not None and getattr(backend, "agent_tool", None) is not None:
            backend.agent_tool.worktree_mgr = manager

    def _schedule_stale_worktree_sweep(self, manager) -> None:
        if manager is None:
            return
        swept = getattr(self._app, "_worktree_swept_roots", None)
        if not isinstance(swept, set):
            swept = set()
            self._app._worktree_swept_roots = swept
        key = os.path.normcase(str(getattr(manager, "repo_root", "")))
        if not key or key in swept:
            return
        swept.add(key)

        def _sweep() -> None:
            import asyncio
            from datetime import datetime, timedelta
            from codepulse.worktree.manager import DEFAULT_STALE_HOURS

            try:
                cutoff = datetime.now() - timedelta(hours=DEFAULT_STALE_HOURS)
                asyncio.run(manager.sweep_stale(cutoff))
            except Exception:
                pass

        threading.Thread(target=_sweep, name="codepulse-worktree-sweep", daemon=True).start()

    def effective_cwd(self) -> str:
        """本轮的工作目录：进入 Worktree 后是副本路径，否则是项目根。"""
        return self._app.active_cwd or str(self._app.project)

    def worktree_accessor(self):
        from codepulse.worktree_adapter import WorktreeAdapter, open_manager

        manager = getattr(self._app, "worktree_manager", None)
        if manager is None and getattr(self._app, "_worktree_probe_inflight", False):
            manager = open_manager(self._app.project)
            self._app.worktree_manager = manager
            self._app._worktree_probe_inflight = False
            self._app._worktree_generation = getattr(self._app, "_worktree_generation", 0) + 1
            backend = getattr(self._app, "project_backend", None)
            if backend is not None and getattr(backend, "agent_tool", None) is not None:
                backend.agent_tool.worktree_mgr = manager
        if manager is None:
            return None
        return WorktreeAdapter(manager, self._set_active_cwd)

    def _set_active_cwd(self, path):
        # 命令分派在线程里跑，这里只改属性；界面上由 /worktree 自己的输出交代
        # 去向，不在这里碰 widget。
        self._app.active_cwd = str(path or "")

    # ── 子 Agent 与后台任务 ───────────────────────────────────
    def _setup_subagents(self):
        backend = self._app._project_backends.get(self._app.project)
        if backend is None:
            backend = ProjectBackend(self._app.project, getattr(self._app, "worktree_manager", None))
            self._app._project_backends[self._app.project] = backend
        self._app.project_backend = backend
        self._app.subagent_catalog = backend.catalog
        # 项目级角色定义同样有信任门（subagent/trust.py）：未确认的不进目录，
        # 否则克隆一个仓库就等于让对方替换子 Agent 的系统提示词。
        pending = list(getattr(backend.catalog, "pending", []) or [])
        if pending and hasattr(self._app, "_status_timer"):
            names = "、".join(item.name for item in pending)
            self._app._set_status(
                f"项目带 {len(pending)} 个未确认的 Agent 定义，已停用：{names}；"
                "输入 /agents 查看详情，/agents allow <名称> 确认", timeout_ms=10000)
        self._app.task_manager = backend.tasks
        self._app.team_manager = backend.teams
        self._app.agent_tool = backend.agent_tool
        self._app.agent_tool.worktree_mgr = getattr(self._app, "worktree_manager", None)
        self._app.team_runtime = backend.runtime
        self._app.agent_tools = backend.agent_tools
        self._app.team_tools = backend.team_tools
        self._start_task_notifications()
        self._start_team_consumer()
        overview = getattr(self._app, "overview_store", None)
        if overview is not None:
            overview.on_session_changed()

    def team_tool_filter(self, name: str) -> bool:
        """没建团队时把建队/派活类工具藏起来，免得模型对着空气调它们。"""
        from codepulse.team import tools as team_tools

        manager = getattr(self._app, "team_manager", None)
        if manager is None:
            return True
        if name in team_tools.TEAM_ONLY_TOOLS and not manager.list():
            return False
        return True

    def _subagent_host(self):
        """Infrastructure a child Agent shares with the running main Agent."""
        provider = getattr(self._app, "live_provider", None)
        registry = getattr(self._app, "live_registry", None)
        if provider is None or registry is None:
            return None
        from codepulse.agent.contracts import SubAgentHost
        from codepulse.llm import new_provider
        providers = getattr(self._app, "providers", ()) or ()
        if not providers:
            return None
        cfg = providers[min(max(self._app.provider_index, 0), len(providers) - 1)]

        def _subagent_provider(model):
            switched = cfg.for_subagent_model(model) if model else None
            return new_provider(self._app._effective_provider_config(switched)) if switched is not None else None

        return SubAgentHost(
            provider=provider,
            registry=registry,
            permission_engine=getattr(self._app, "live_permission", None),
            permission_prompt=self._app._ask_permission,
            hook_engine=getattr(self._app, "hook_engine", None),
            version=__version__,
            cwd=self.effective_cwd(),
            file_history=self._app.file_history,
            max_iterations=self._app.max_iterations,
            system_prompt=self._skill_system_prompt(),
            provider_factory=_subagent_provider,
            summary_provider=getattr(self._app, "live_summary_provider", None),
            active_skills=getattr(self._app, "active_skills", None),
        )

    def _provider_for_model(self, model):
        """Role definitions may pin a model; other roles inherit the current one."""
        if not model or not self._app.providers:
            return None
        from codepulse.llm import new_provider

        index = min(max(self._app.provider_index, 0), len(self._app.providers) - 1)
        switched = self._app.providers[index].for_subagent_model(model)
        return new_provider(self._app._effective_provider_config(switched)) if switched is not None else None

    def _start_task_notifications(self):
        loop = self._app.worker_loop()
        manager = self._app.task_manager
        project = self._app.project
        sink = self._app.messages.bind(events.EventScope(project))

        def start():
            previous = getattr(self._app, "_consumer_task", None)
            if previous is not None and not previous.done():
                previous.cancel()
            self._app._consumer_task = loop.create_task(self._consume_task_done(manager, project, sink))

        loop.call_soon_threadsafe(start)

    def _start_team_consumer(self):
        """常驻消费队员消息：空闲时唤醒 Lead，与终端版的 drain_leads 同一套语义。"""
        loop = self._app.worker_loop()
        manager = self._app.team_manager
        sink = self._app.messages.bind(events.EventScope(self._app.project))

        def start():
            previous = getattr(self._app, "_team_consumer_task", None)
            if previous is not None and not previous.done():
                previous.cancel()
            self._app._team_consumer_task = loop.create_task(self._consume_team_messages(manager, sink))

        loop.call_soon_threadsafe(start)

    async def _consume_team_messages(self, manager, sink):
        """在 worker 循环线程上收队员消息，只把文本投进队列。

        "要不要开一轮、怎么渲染"全在 GUI 线程的 `_drain` 里决定——这里碰 widget
        就是跨线程操作界面。
        """
        while True:
            await asyncio.sleep(TEAM_POLL_SECONDS)
            try:
                messages = await asyncio.to_thread(manager.drain_leads)
            except RuntimeError as exc:
                if "shutdown" in str(exc).lower():
                    return
                logging.getLogger(__name__).warning("team mailbox drain failed", exc_info=True)
                continue
            except Exception:
                logging.getLogger(__name__).warning("team mailbox drain failed", exc_info=True)
                continue
            if messages:
                sink.put(events.TeamReport("\n".join(messages)))

    async def _shutdown_worker_loop(self):
        """Cancel the notification consumers, then stop the loop itself."""
        log = logging.getLogger(__name__)
        try:
            for attribute in ("_consumer_task", "_team_consumer_task"):
                task = getattr(self._app, attribute, None)
                if task is None:
                    continue
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                setattr(self._app, attribute, None)
            try:
                await asyncio.wait_for(self._end_session_hooks(), timeout=2.0)
            except (asyncio.TimeoutError, Exception):
                log.debug("session end hooks timed out during shutdown", exc_info=True)
            services = list(getattr(self._app, "_automatic_memory_services", ()) or ())
            if services:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*(service.close() for service in services), return_exceptions=True),
                        timeout=1.5,
                    )
                except asyncio.TimeoutError:
                    log.debug("automatic memory shutdown timed out during exit", exc_info=True)
            backends = list(self._app._project_backends.values())
            if backends:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*(backend.close() for backend in backends), return_exceptions=True),
                        timeout=2.5,
                    )
                except asyncio.TimeoutError:
                    log.debug("project backend shutdown timed out during exit", exc_info=True)
        finally:
            asyncio.get_running_loop().stop()

    # ── Hook 收口 ─────────────────────────────────────────────
    def _hook_payload(self, event: HookEvent, **extra) -> dict:
        runtime = getattr(self._app, "context_runtime", None)
        payload = {
            "event": event.value,
            "session_id": getattr(self._app, "session_id", None) or getattr(runtime, "session_id", ""),
            "cwd": str(self._app.project),
            "mode": getattr(self._app, "permission_mode", None) or "default",
        }
        payload.update(extra)
        return payload

    def _has_hook_rules(self, event: HookEvent) -> bool:
        """这条事件上有没有规则要跑。

        没有规则就不必惊动 worker 循环——绝大多数使用者根本没配 Hook，不该为
        一个空事件付出一条常驻线程的代价（也让"没装 Hook 时行为与以前完全一致"
        成为可验证的事实，而不是口头保证）。
        """
        engine = getattr(self._app, "hook_engine", None)
        if engine is None:
            return False
        return any(getattr(rule, "event", None) == event for rule in getattr(engine, "rules", ()))

    def _spawn_hook_chain(self, *steps: tuple[HookEvent, dict]) -> None:
        """按顺序派发一串会话事件，界面不等待 Hook 执行。

        用于 new_chat / 打开历史会话这类**同步**路径：SessionEnd 的 payload 在
        换掉 session_id 之前就抓好了，所以后台任务晚一步跑，看到的仍是旧会话的
        标识。拦截类事件不在这里——它们必须同步返回判定结果（见 _run_prompt_gate）。

        任务记在 worker 循环自己的集合里（不是在 GUI 线程里攒 future），退出时
        由 _drain_hook_chains 在**同一条循环**上等待，避免跨线程等待自己而死锁。
        """
        if not any(self._has_hook_rules(event) for event, _ in steps):
            return
        binding = HookBinding(self._app.hook_engine, self._app.context_runtime)
        self._app.worker_loop().call_soon_threadsafe(self._schedule_hook_chain, steps, binding)

    def _schedule_hook_chain(self, steps: tuple[tuple[HookEvent, dict], ...], binding) -> None:
        """在 worker 循环线程上把一个事件链变成任务。"""
        task = asyncio.ensure_future(binding.chain(steps))
        self._app._hook_chain_tasks.add(task)
        task.add_done_callback(self._app._hook_chain_tasks.discard)

    async def _drain_hook_chains(self, timeout: float = 1.5) -> None:
        """给还在飞的会话事件链一个有限的收尾窗口，超时就放弃。

        不加这一步，"刚切完会话就退出"会让 SessionEnd / SessionStart 双双丢失。
        """
        tasks = tuple(self._app._hook_chain_tasks)
        if not tasks:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logging.getLogger(__name__).debug("hook chain did not finish before exit")

    async def _dispatch_hook(self, event: HookEvent, **extra) -> DispatchResult:
        """派发一个会话级事件；prompt 动作的文本进入下一轮 reminder 队列。"""
        return await self._dispatch_payload(event, self._hook_payload(event, **extra))

    async def _dispatch_payload(self, event: HookEvent, payload: dict) -> DispatchResult:
        """与 Agent 内部那套一致：Hook 自己的意外只记日志，绝不阻断界面流程。

        唯一的例外是拦截类事件——判定要同步返回给调用方，所以 CancelledError
        继续传播，其余意外由调用方（_run_prompt_gate）按"拦不住"处理。
        """
        return await HookBinding(self._app.hook_engine, self._app.context_runtime).dispatch(event, payload)

    async def _end_session_hooks(self, timeout: float = 1.5) -> None:
        """SessionEnd 只派发一次，并给还在跑的异步 Hook 一个收尾窗口。

        桌面端是区别于 TUI 的另一个宿主：没有这一步，退出时还在飞的 async Hook
        会随进程一起消失——用户脚本被杀、通知只发出半截。顺序与 TUI 的
        _close_and_exit 一致：先派发 SessionEnd，再等（有界），最后取消余下的。
        """
        if getattr(self._app, "_session_ended", False):
            return
        self._app._session_ended = True
        engine = getattr(self._app, "hook_engine", None)
        if engine is None:
            return
        # 先给"切换会话"留下的 SessionEnd / SessionStart 链一个窗口，再派发本次
        # 退出的 SessionEnd：否则刚 /clear 或刚打开一个历史会话就关窗，前一条链
        # 会整体消失。这个窗口单独限时，免得把后面 wait_for_pending 的预算挤掉。
        await self._drain_hook_chains(min(timeout, 1.0))
        await self._dispatch_hook(HookEvent.SESSION_END)
        wait = getattr(engine, "wait_for_pending", None)
        if callable(wait):
            try:
                await asyncio.wait_for(wait(), timeout=timeout)
            except asyncio.TimeoutError:
                logging.getLogger(__name__).debug("pending hook actions did not finish before exit")
            except Exception:
                logging.getLogger(__name__).warning("hook drain failed", exc_info=True)
        cancel = getattr(engine, "cancel_pending", None)
        if callable(cancel):
            cancel()

    async def _consume_task_done(self, manager, project, sink):
        """The manager and project stay bound for this consumer's lifetime."""
        queue = manager.subscribe_done()
        while True:
            task_id = await queue.get()
            task = manager.get(task_id)
            if task is None:
                continue
            task_sid = str(getattr(task, "session_id", "") or "")
            runtime = getattr(self._app, "context_runtime", None)
            same_session = not task_sid or task_sid == getattr(self._app, "session_id", None)
            if runtime is not None and self._app.project == project and same_session:
                runtime.append_reminders([self._task_notification(task)])
            sink.put(events.TaskNotice(str(task.id), str(task.name), note=str(getattr(task, "note", "") or "")))

    @staticmethod
    def _task_notification(task):
        from codepulse.task import Status
        from codepulse.tool.base import truncate

        max_chars = 24 * 1024
        if task.status is Status.COMPLETED:
            body = task.result or "（子 Agent 没有返回文本）"
        elif task.err is not None:
            body = f"{type(task.err).__name__}: {task.err}"
        elif task.status is Status.CANCELLED:
            body = "（任务已取消）"
        else:
            body = task.result or "（没有结果）"
        if len(body) > max_chars:
            body = truncate(body, limit=max_chars) + "\n[通知正文已截断，完整结果请调用 TaskGet 或查看任务记录]"
        name = f' (name="{task.name}")' if task.name else ""
        note = str(getattr(task, "note", "") or "").strip()
        extra = f"\nNote: {note}" if note else ""
        return f"<task-notification>\nTask {task.id}{name}: {task.status}\nResult: {body}{extra}\n</task-notification>"

    def _skill_summaries(self):
        from codepulse.command import SkillSummary

        return [
            SkillSummary(skill.meta.name, skill.meta.description, str(skill.source), skill.meta.mode)
            for skill in self._app.skills_catalog.list()
        ]

    def _reload_skill_commands(self):
        from codepulse.command import register_skills_as_commands, remove_skill_commands

        remove_skill_commands(self._app.command_registry)
        register_skills_as_commands(self._app.command_registry, self._skill_summaries(), self._app.skill_executor)

