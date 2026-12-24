"""Hook 的数据结构：规则、条件、动作、事件负载。

全部用不可变 dataclass：规则在加载期一次构造，运行期只读复用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from ..plugin_approval import PluginApproval

from ..permission.matcher import Matcher
from .event import Event

# 事件负载：通用字段 event / session_id / cwd / mode，加上各事件的特化字段。
# 用 dict 而不是结构体，因为 11 个事件字段差异大，且条件求值按字段路径取值。
Payload = dict[str, Any]

COMBINE_ALL_OF = "all_of"
COMBINE_ANY_OF = "any_of"

ACTION_SHELL = "shell"
ACTION_PROMPT = "prompt"
ACTION_HTTP = "http"
ACTION_SUBAGENT = "subagent"
ACTION_TYPES = (ACTION_SHELL, ACTION_PROMPT, ACTION_HTTP, ACTION_SUBAGENT)


@dataclass(frozen=True)
class AtomCondition:
    """一个原子条件：payload 里的字段路径 + 匹配器。"""

    field: str
    matcher: Matcher


@dataclass(frozen=True)
class Condition:
    """多个原子条件按「全部满足」或「任一满足」组合，两种模式不混用。"""

    mode: str
    atoms: tuple[AtomCondition, ...]


@dataclass(frozen=True)
class ShellAction:
    command: str


@dataclass(frozen=True)
class PromptAction:
    text: str


@dataclass(frozen=True)
class HttpAction:
    url: str
    method: str = "POST"
    headers: tuple[tuple[str, str], ...] = ()
    # 请求体模板，支持 {field} 字段插值；为空时发送 payload JSON。
    body: str = ""

    def header_map(self) -> dict[str, str]:
        return dict(self.headers)


@dataclass(frozen=True)
class SubagentAction:
    agent_name: str
    prompt: str


@dataclass(frozen=True)
class Action:
    type: str
    shell: ShellAction | None = None
    prompt: PromptAction | None = None
    http: HttpAction | None = None
    subagent: SubagentAction | None = None


@dataclass(frozen=True)
class Rule:
    name: str
    event: Event
    action: Action
    condition: Condition | None = None
    only_once: bool = False
    # YAML 字段名是 `async`，Python 里避开关键字。
    is_async: bool = False
    timeout: float = 30.0
    source: str = ""
    # 拦截标记：动作输出即拒绝原因。等价的写法是 shell `exit 2`，
    # 两种都支持；只允许出现在 PreToolUse 上。
    reject: bool = False
    before_approval: bool = True
    plugin_approval: PluginApproval | None = field(default=None, repr=False, compare=False)
    project_approval: tuple[str, str | None, str] | None = field(default=None, repr=False, compare=False)
    pending_digest: str = field(default="", repr=False, compare=False)

    def flags(self) -> str:
        parts = [flag for flag, on in (("[once]", self.only_once), ("[async]", self.is_async), ("[reject]", self.reject)) if on]
        return " ".join(parts)


@dataclass
class DispatchResult:
    """一次事件派发的结果：是否拦截 + 待注入的提醒文本。"""

    blocked: bool = False
    reason: str = ""
    hook_name: str = ""
    injected_prompts: list[str] = field(default_factory=list)

    def blocked_result(self) -> str:
        """回灌给模型的工具结果文本。"""
        prefix = f"[hook {self.hook_name}]"
        if self.reason.startswith(prefix):
            return self.reason
        return f"{prefix} {self.reason}"
