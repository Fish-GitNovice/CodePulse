"""Hook 生命周期钩子：在 Agent 的关键时刻自动执行用户声明的动作。

一条 Hook 由三要素组成——事件（什么时候）、条件（什么情况下）、动作（做什么）。
条件可以省略表示无条件触发，事件和动作必须有。

事件覆盖四层：会话级（SessionStart / SessionEnd / SessionResume）、轮次级
（UserPromptSubmit / Stop / PreUserMessage）、工具级（PreToolUse / PostToolUse）、
上下文与通知级（PreCompact / PostCompact / Notification）。其中 PreToolUse 与
UserPromptSubmit 是拦截类事件，能阻止工具执行或阻止消息进入对话历史。

动作有三种：shell（跑命令，`exit 2` 表达拦截）、prompt（注入提醒，不进对话
历史）、http（把事件通知发给外部系统）。`subagent` 是保留的动作名，运行时尚
未接入，加载期会报错并跳过该条规则——不保留"能加载但不执行"的静默占位。

规则从 YAML 声明式加载，进程启动期一次性完成；任何加载错误只写 stderr 并跳过
该条规则，不阻断启动。Hook 自身执行失败同样只记日志，绝不中断 Agent 主流程。

本包只依赖标准库与 permission.matcher，保持零重依赖，方便被 agent / tui / 测试
三层共用。
"""

from .engine import DispatchResult, Engine
from .event import BLOCKING_EVENTS, Event, is_blocking, parse_event
from .executor import ExecutionResult, Executor, SubagentRunner, parse_subagent_decision
from .loader import DEFAULT_TIMEOUT, load, load_with_pending, warn_pending
from .matcher import eval_condition, get_by_path, lookup_path
from .rule import (
    Action,
    AtomCondition,
    Condition,
    HttpAction,
    Payload,
    PromptAction,
    Rule,
    ShellAction,
    SubagentAction,
)

__all__ = [
    "Action",
    "AtomCondition",
    "BLOCKING_EVENTS",
    "Condition",
    "DEFAULT_TIMEOUT",
    "DispatchResult",
    "Engine",
    "Event",
    "ExecutionResult",
    "Executor",
    "HttpAction",
    "Payload",
    "PromptAction",
    "Rule",
    "ShellAction",
    "SubagentAction",
    "SubagentRunner",
    "eval_condition",
    "get_by_path",
    "is_blocking",
    "load",
    "load_with_pending",
    "lookup_path",
    "parse_event",
    "parse_subagent_decision",
    "warn_pending",
]
