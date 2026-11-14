"""Only the capabilities needed by command handlers; no Textual dependency."""
from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from ..llm import Message


@dataclass(frozen=True, slots=True)
class SkillSummary:
    """给 /skill 列表和命令注册用的 Skill 摘要（避免 command 依赖 skills 包）。"""

    name: str
    description: str
    source: str
    mode: str


@dataclass(frozen=True, slots=True)
class HookSummary:
    """给 /hooks 列表用的 Hook 摘要（避免 command 依赖 hook 包）。"""

    name: str
    event: str
    action_type: str
    only_once: bool = False
    is_async: bool = False
    reject: bool = False

    def flags(self) -> str:
        return " ".join(
            flag
            for flag, on in (("[once]", self.only_once), ("[async]", self.is_async), ("[reject]", self.reject))
            if on
        )


@dataclass(frozen=True, slots=True)
class AgentSummary:
    """给 /agents 列表用的子 Agent 角色摘要。"""

    name: str
    description: str
    source: str
    model: str = "inherit"
    max_turns: int = 0
    disallowed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TaskSummary:
    """给 /tasks 与 /task 用的后台任务摘要。"""

    id: str
    status: str
    name: str = ""
    task: str = ""
    tool_count: int = 0
    last_activity: str = ""
    duration: float = 0.0
    result: str = ""
    error: str = ""


@dataclass(frozen=True, slots=True)
class WorktreeSummary:
    """给 /worktree list 用的隔离副本摘要。"""

    name: str
    path: str
    branch: str
    active: bool = False
    manual: bool = False


class WorktreeAccessor(Protocol):
    """命令层与 Worktree 管理器之间的窄接口。

    放在 command 包里而不是直接引用 worktree 包：命令层不该为了一个列表输出
    去依赖 Worktree 的内部类型。
    """

    async def create(self, name: str) -> tuple[str, str]: ...
    def list(self) -> list[WorktreeSummary]: ...
    async def enter(self, name: str) -> None: ...
    async def exit(self, action: str, discard: bool) -> bool: ...
    async def remove(self, name: str, discard: bool) -> None: ...


class UI(Protocol):
    def println(self, message: str) -> None: ...
    def error(self, message: str) -> None: ...
    def mode(self) -> str: ...
    def set_mode(self, mode: str) -> None: ...
    def inject_and_send(self, label: str, prompt: str) -> None: ...
    def usage_in(self) -> int: ...
    def usage_out(self) -> int: ...
    def model_name(self) -> str: ...
    def cwd(self) -> str: ...
    def tool_count(self) -> int: ...
    def memory_files(self) -> list[str]: ...
    def session_path(self) -> str: ...
    def session_id(self) -> str: ...
    def idle(self) -> bool: ...
    def quit(self) -> None: ...
    def force_compact(self) -> None: ...
    def open_resume_menu(self) -> None: ...
    def clear_and_new_session(self) -> None: ...
    def extension(self, name: str, arguments: str) -> None: ...

    # ── Skill 系统 ─────────────────────────────────────
    def list_catalog_skills(self) -> list[SkillSummary]: ...
    def list_active_skills(self) -> list[str]: ...
    def clear_active_skills(self) -> None: ...
    # 信任门：项目级 Skill 在确认前不进目录（见 skills/trust.py），待确认的
    # 以原始 Skill 对象给出，便于 /skill 展示将注册的执行内容。
    def pending_skills(self) -> list: ...
    def allow_skill(self, name: str) -> "str | None":
        """确认一条待信任的项目 Skill；成功返回回显文案，名称无效返回 None。"""
    def recent_messages(self, count: int) -> list["Message"]: ...
    def add_usage(self, input_tokens: int, output_tokens: int) -> None: ...
    # fork 执行期间占住输入，避免主对话被并发提交打断。
    def lock_input(self) -> None: ...
    def unlock_input(self) -> None: ...
    async def append_assistant_message(self, text: str) -> None: ...

    # ── Hook 系统 ──────────────────────────────────────
    def hook_summaries(self) -> list[HookSummary]: ...
    def hook_sources(self) -> list[str]: ...
    # 信任门：项目级 shell / http hooks 在确认前不进引擎（见 hook/trust.py）。
    def pending_hook_rules(self) -> list: ...
    def allow_hook(self, name: str) -> "str | None":
        """确认一条待信任的项目 hook；成功返回回显文案，名称无效返回 None。"""

    # ── SubAgent 系统 ──────────────────────────────────
    def list_agents(self) -> list[AgentSummary]: ...

    def agent_catalog(self) -> object | None:
        """返回 subagent Catalog，供 `/agents allow` 确认项目级角色。

        可选方法：`builtin_agent.handle_agents` 用 getattr 拿，未实现的宿主
        按"没有待确认角色"处理，因此不破坏现有的 UI 实现与测试替身。
        """
    def task_summaries(self) -> list[TaskSummary]: ...
    async def cancel_task(self, task_id: str) -> bool: ...

    # ── Worktree 隔离 ──────────────────────────────────
    def worktree_accessor(self) -> WorktreeAccessor | None: ...
