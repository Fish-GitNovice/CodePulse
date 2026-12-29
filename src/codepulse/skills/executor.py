"""Skill 执行器：inline 把渲染后的 SOP 注入主对话，fork 起子 Agent 隔离执行。

inline 复用 inject_and_send——SOP 以 user 消息进入主对话历史，能看到并影响
后续轮次。fork 新建独立 Conversation，按 fork_context 决定带多少主对话历史，
跑完只把最终文本作为 assistant 消息回流，主对话的其余状态不受影响。

fork 不再自己拼装 Agent 与循环，改为走 SubAgent 公共底座
（`agent.launch_fork`）——与 Agent 工具的 Fork 路径共用同一段构造逻辑。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable

from ..agent import MAX_ITERATIONS
from ..agent.launch import ForkLaunchOpts, launch_fork
from ..config import ProviderConfig
from ..conversation import Conversation
from ..compact import ContextManager, new_session_runtime
from ..llm import Provider, new_provider
from .active import ActiveSkills
from .catalog import Catalog
from .parser import fresh_body
from .render import render_body
from .types import Skill

if TYPE_CHECKING:
    from ..command.ui import UI

FORK_RECENT_MESSAGES = 5
FORK_TIMEOUT_SECONDS = 300.0


def align_recent_messages(messages: list[Any], count: int | None = None) -> list[Any]:
    """Slice recent messages without breaking assistant tool_use / user tool_result pairs."""
    if not messages:
        return []
    if count is None:
        start = 0
    else:
        if count <= 0:
            return []
        start = max(0, len(messages) - count)
    # If the slice starts on a user message carrying tool_results, step back one
    # message to include the preceding assistant tool_use (or skip forward if none).
    while start < len(messages) and getattr(messages[start], "tool_results", None):
        if start > 0 and getattr(messages[start - 1], "role", "") == "assistant" and getattr(messages[start - 1], "tool_uses", None):
            start -= 1
            break
        start += 1
    sliced = list(messages[start:])
    # Never leave a dangling assistant message with tool_uses at the tail without tool_results.
    while sliced and getattr(sliced[-1], "role", "") == "assistant" and getattr(sliced[-1], "tool_uses", None):
        sliced.pop()
    return sliced


class Executor:
    def __init__(
        self,
        catalog: Catalog,
        active: ActiveSkills,
        registry: Any,
        config: ProviderConfig | None,
        system_builder: Callable[[], str],
        *,
        permission_engine: Any = None,
        permission_prompt: Any = None,
        hook_engine: Any = None,
        version: str = "",
        max_iterations: int = MAX_ITERATIONS,
        provider_factory: Callable[[ProviderConfig], Provider] = new_provider,
        ready: Callable[[], bool] | None = None,
        file_history: Any = None,
        make_checkpoint: Any = None,
    ) -> None:
        self.catalog = catalog
        self.active = active
        self.registry = registry
        self.config = config
        self.system_builder = system_builder
        self.permission_engine = permission_engine
        self.permission_prompt = permission_prompt
        self.hook_engine = hook_engine
        self.version = version
        self.max_iterations = max_iterations
        self._provider_factory = provider_factory
        self._ready = ready or (lambda: True)
        self._file_history = file_history
        self._make_checkpoint = make_checkpoint

    @staticmethod
    def _resolve(value: Any) -> Any:
        """宿主建好 Executor 之后才可能拥有引擎（桌面端权限/Hook 引擎按项目
        绑定与回合重建），所以允许传零参 callable，fork 启动时再解析。"""
        return value() if callable(value) else value

    async def execute(self, ui: "UI", name: str, args: str = "") -> None:
        """Slash 命令入口；LoadSkill 意图触发不走这里（它只激活，不执行）。"""
        skill = self.catalog.get(name)
        if skill is None:
            ui.error(f"skill not found: {name}")
            return
        if not self._ready():
            ui.error("模型尚未就绪，请稍后重试。")
            return
        # 热加载：每次执行重读磁盘上的 SKILL.md，并在项目级 Skill 上复核信任指纹。
        try:
            body = fresh_body(skill)
            from . import trust as skill_trust

            skill_trust.verify_project_body(
                skill,
                body,
                trust_path=getattr(self.catalog, "trust_path", None),
                work_dir=getattr(self.catalog, "work_dir", None),
            )
            skill.prompt_body = body
            rendered = render_body(skill, args)
        except ValueError as exc:
            ui.error(str(exc))
            return
        if not skill.meta.is_fork():
            ui.inject_and_send(f"/{name}", rendered)
            return
        await self._run_fork(ui, skill, rendered)

    async def _run_fork(self, ui: "UI", skill: Skill, rendered: str) -> None:
        import time

        ui.lock_input()
        fork_provider: Provider | None = None
        try:
            if self._make_checkpoint is not None:
                warning = await self._make_checkpoint(f"/skill {skill.meta.name}")
                if warning:
                    ui.error(warning)
            fork_provider = self._provider_for(skill)
            conversation = Conversation()
            context_mode = skill.meta.fork_context
            deadline = time.monotonic() + FORK_TIMEOUT_SECONDS
            events: asyncio.Queue[Any] = asyncio.Queue()
            failure = ""
            final_text = ""
            try:
                if context_mode in {"recent", "full"}:
                    if context_mode == "full":
                        rem = max(1.0, deadline - time.monotonic())
                        summary = await asyncio.wait_for(
                            ContextManager(fork_provider, new_session_runtime(ui.cwd())).request_summary(
                                ui.recent_messages(10_000)
                            ),
                            timeout=rem,
                        )
                        conversation.add_user(f"<context-summary>\n{summary}\n</context-summary>")
                    else:
                        conversation = Conversation.from_messages(
                            align_recent_messages(ui.recent_messages(FORK_RECENT_MESSAGES))
                        )
                # 任务装进子对话，交给 SubAgent 公共底座跑到底（与 Agent 工具的
                # Fork 路径共用同一段构造逻辑）。
                conversation.add_user(rendered)
                rem = max(0.1, deadline - time.monotonic())
                final_text = await asyncio.wait_for(launch_fork(
                    ForkLaunchOpts(
                        provider=fork_provider,
                        registry=self.registry,
                        conversation=conversation,
                        allowed_tools=list(skill.meta.allowed_tools),
                        system_prompt=self.system_builder(),
                        version=self.version,
                        permission_engine=self._resolve(self.permission_engine),
                        permission_prompt=self.permission_prompt,
                        # 与 Agent 工具子代理、团队队员同构：fork 也必须吃
                        # PreToolUse/PostToolUse 拦截，不能成为 Hook 生命周期外的一支。
                        hook_engine=self._resolve(self.hook_engine),
                        max_iterations=self.max_iterations,
                        cwd=ui.cwd(),
                        events=events,
                        origin="skill",
                        file_history=self._file_history() if self._file_history is not None else None,
                    )
                ), timeout=rem)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                final_text, failure = "", f"独立执行超时（{FORK_TIMEOUT_SECONDS:g} 秒），已停止等待"
            except Exception as exc:
                final_text, failure = "", str(exc) or type(exc).__name__
            input_tokens, output_tokens = _drain_usage(events)
            if input_tokens or output_tokens:
                ui.add_usage(input_tokens, output_tokens)
            final_text = final_text.strip()
            if failure:
                final_text = f"[skill {skill.meta.name} failed: {failure}]"
            # 失败也要回流一条 assistant 消息，主对话不能卡死。
            await ui.append_assistant_message(final_text or f"[skill {skill.meta.name} failed: 子 Agent 没有返回文本]")
        except asyncio.CancelledError:
            try:
                await ui.append_assistant_message(f"[skill {skill.meta.name} failed: 已取消]")
            except asyncio.CancelledError:
                pass
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        except Exception as exc:
            await ui.append_assistant_message(f"[skill {skill.meta.name} failed: {exc}]")
        finally:
            if fork_provider is not None:
                client = getattr(fork_provider, "_client", None)
                close = getattr(fork_provider, "close", None) or getattr(client, "close", None)
                if callable(close):
                    try:
                        res = close()
                        if hasattr(res, "__await__"):
                            await res
                    except Exception:
                        logging.getLogger(__name__).debug("关闭 fork Skill 客户端失败", exc_info=True)
            ui.unlock_input()

    def _provider_for(self, skill: Skill) -> Provider:
        if self.config is None:
            if self._provider_factory is new_provider:
                raise ValueError("尚未配置模型，请先在设置中添加模型与 API Key。")
            try:
                factory: Any = self._provider_factory
                provider: Provider = factory(self.config)
                return provider
            except (AttributeError, TypeError) as exc:
                raise ValueError("尚未配置模型，请先在设置中添加模型与 API Key。") from exc
        if not skill.meta.model:
            return self._provider_factory(self.config)
        return self._provider_factory(replace(self.config, model=skill.meta.model))


def _drain_usage(events: asyncio.Queue[Any]) -> tuple[int, int]:
    """子 Agent 的 token 用量记在主对话的累计值上（/status 可见）。"""
    input_tokens = output_tokens = 0
    while not events.empty():
        event = events.get_nowait()
        if event is None:
            continue
        input_tokens += event.input_tokens
        output_tokens += event.output_tokens
    return input_tokens, output_tokens


__all__ = ["Executor", "FORK_RECENT_MESSAGES"]
