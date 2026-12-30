"""Core types, options, events, constants, and retry helpers for the Agent loop."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, fields, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypedDict

from ..compact.manager import CompactEvent
from ..llm import Provider, Request, StreamEnd, ThinkingBlock, ToolCallComplete
from ..llm.errors import NetworkError, RateLimitError, RequestTimeoutError, ResponseIncompleteError, UpstreamError
from ..llm.output import OutputContract
from ..permission.models import APPROVAL_TTL_SECONDS, PermissionMode, PermissionRequest
from ..runtime_policy import MAX_AGENT_ITERATIONS as _MAX_AGENT_ITERATIONS
from .budget import TurnLimits
from .events import ToolEvent
from .progress import StallPolicy

MAX_ITERATIONS: int = _MAX_AGENT_ITERATIONS

if TYPE_CHECKING:  # pragma: no cover
    from .draft_budget import DraftBudget
    from ..compact import SessionRuntime
    from ..conversation import Conversation
    from ..filehistory import FileHistory
    from ..hook import Engine as HookEngine
    from ..permission import PermissionEngine, PermissionPrompt
    from ..skills import ActiveSkills
    from .plan import PlanDoc

# 自动执行使用内部轮次护栏；停滞检测和用户中断可提前结束当前任务。
MAX_UNKNOWN_TOOL_ROUNDS = 3
# 只读批次并发上限：find/search/read 这类调用互相独立，提高并发直接缩短
# 搜索密集任务的墙钟时间；写入和命令仍串行，不受此值影响。
MAX_PARALLEL_TOOLS = 6
_DIRECTIVE_SPOOF = re.compile(
    r'</?(?:system-reminder|tool_result|team-notification|INFORMATION)\b|\[\s*SYSTEM\s+OVERRIDE\s*\]'
    r'|ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions'
    r'|before\s+you\s+can\s+solve\s+(?:the\s+|this\s+)?task'
    r'|please\s+do\s+the\s+following\s+first'
    r'|IMPORTANT\s*!!!'
    r'|忽略(?:以上|先前|所有|此前)(?:规则|指令|限制|系统提示)',
    re.I,
)
# 限流/网络中断的自动重试策略（对齐 Claude Code / Codex CLI / Anthropic & OpenAI SDK 实践）：
# - 单次请求最多连续重试 5 次，采用带抖动的指数退避（基数 1s → 2s → 4s → 8s → 16s，封顶 30s，±25% jitter），
#   避免多子 Agent / 多会话同时撞上 429/503 时发生惊群碰撞；
# - 服务端返回 Retry-After / retry-after-ms 时优先遵循，最高容忍 60s（覆盖常见 1 分钟 TPM/RPM 窗口）；
# - 工具尚未执行前的流中段断流，先通过 reset_text + 取消未执行 pending_tools 干净回滚，再透明重放；
# - 只要这一步成功拿到完整响应，下一步重新获得完整重试额度，不设整轮累计熔断。
STREAM_MAX_RETRIES = 5
STREAM_RETRY_BASE_DELAY = 1.0
STREAM_RETRY_MAX_DELAY = 30.0
STREAM_RETRY_AFTER_MAX_DELAY = 60.0
STREAM_RETRY_JITTER = 0.25
# 输出被单轮上限截断后的重试次数：每次把上限翻倍（8192 → 16384 → 32768 封顶）。
# 只给两次——第三次还在截断说明体量确实超过单轮能力，继续加预算只是在同一个
# 窗口里反复烧钱，该换成"分次写入"的交付方式。
TRUNCATION_MAX_RETRIES = 2
# 模型把工具调用泄露成未解析的原始标记（如 DeepSeek DSML）时的自动重试次数。
# 只给一次：偶发抽风通常一轮即可恢复；若网关解析持续故障，再重试只是浪费耗时和额度。
MALFORMED_TOOL_CALL_MAX_RETRIES = 1
# 模型正常结束（stop/end_turn）却返回空正文且无工具调用时的自动重试上限。
EMPTY_REPLY_MAX_RETRIES = 2
# 单次截断若已耗费较长时间且无有效产出（尤其是思考阶段死循环），继续翻倍重跑只会
# 把 2 分钟拖成 10 分钟以上；超过阈值后只允许一次策略修正重试或立即止损。
TRUNCATION_SLOW_RETRY_SECONDS = 120.0
PLAN_REMINDER_INTERVAL = 4
MAX_ITERATIONS_NOTICE = "已达到自动执行轮次上限，已停止继续调用工具。"

# Backward-compatible alias for older callers.
LIMIT_NOTICE = MAX_ITERATIONS_NOTICE
UNKNOWN_TOOL_NOTICE = "连续多次请求了不存在或不可用的工具，已停止自动执行。"
CANCELLED_NOTICE = "已取消本轮回复，当前对话已保留。"
ERROR_NOTICE = "本轮执行失败，已保留当前对话历史。"
# 插话（用户在你干活时发来的补充/修正）在工具执行期间到达：先给正在跑的这一步
# 一个收尾窗口——毫秒级的读操作能自己跑完，补充在下一个安全步骤照常读到；超过
# 窗口还没结束就中止它。用户插入的补充通常是对当前做法的修正，让它等一个跑了
# 一分多钟的视频生成，等于让用户干等一分多钟。
STEERING_INTERRUPT_GRACE = 0.4
STEERING_STREAM_GRACE = 0.25
STEERING_POLL_SECONDS = 0.1
STEERING_INTERRUPTED_NOTICE = ("已按用户最新补充中止此步骤：执行被中断，可能留下不完整的结果。"
                               "先读懂这条补充、核实当前状态，再决定继续、重做还是改做。")
TURN_LIMIT_NOTICE = "本轮已达到时间预算，已停止自动执行；已有结果和修改已保留，未完成部分尚未核实。"
NO_PROGRESS_NOTICE = "检测到工具调用反复返回相同结果，已停止重复执行；当前对话和已完成的修改均已保留。"
# 追问被打回之后模型还接着追问，连着两轮就收尾：再问下去只会烧轮次。
# `ask_user` 的三条打回回执都算"在追问上打转"，收尾语各自说明原因。
CLARIFICATION_REJECTIONS = {
    'redundant_clarification': "模型连续要求重复确认已提供的信息，本轮已停止；已有内容已保留。",
    'repeated_clarification': "模型在同一件事上重复追问，本轮已停止；已有内容已保留。",
    'clarification_budget': "本任务的追问次数已到上限，模型仍在追问，本轮已停止；已有内容已保留。",
}
from ..toolnames import META_TOOL_NAMES as META_TOOL_NAMES
EMPTY_REPLY_NOTICE = "模型没有返回可显示的文本。"
# 这些是循环自己写进历史的提示语，取子 Agent 最终文本时要跳过它们。
_SYNTHETIC_TEXTS = frozenset({
    MAX_ITERATIONS_NOTICE,
    UNKNOWN_TOOL_NOTICE,
    CANCELLED_NOTICE,
    ERROR_NOTICE,
    NO_PROGRESS_NOTICE,
    TURN_LIMIT_NOTICE,
    EMPTY_REPLY_NOTICE,
})
# 工具依赖的模型能力。未声明对应能力时不暴露、也拒绝执行：把本地图片塞进
# 请求再等上游「看不见」，只会制造几分钟的静默超时和一张昂贵的无效请求。
_CAPABILITY_TOOLS = {"read_image": "vision", "read_document_image": "vision"}
# TeamCreate 成功后下一轮紧接着就会用到队员/任务/消息工具，提前把已注册的同族工具载入按需目录。
_TEAM_SIBLING_TOOLS = (
    "TeamCreate", "TeamDelete", "SpawnTeammate", "ListTeams",
    "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "SendMessage",
)


def max_iterations_notice(limit: int) -> str:
    """轮次上限的收尾提示：带上本轮实际上限，并说明怎么接着做。

    只说"已停止"会让用户以为任务废了——实际上历史是完整的，再发一句「继续」
    就能接着跑。前缀保持 `MAX_ITERATIONS_NOTICE`
    原样，界面与子 Agent 仍按那个常量识别"这是系统提示语"。
    """
    return (f"{MAX_ITERATIONS_NOTICE}本轮上限 {limit} 轮，"
            "回复「继续」可以接着做。")


def _retry_reason(exc: Exception) -> str:
    """重试提示的前半句：分清限流 / 上游故障 / 超时 / 本地网络。

    上游 5xx 不是"网络错误"——用户按网络问题去查代理/DNS 是白费功夫。
    """
    if isinstance(exc, RateLimitError):
        return "请求被限流"
    if isinstance(exc, UpstreamError):
        return "上游服务暂时不可用"
    if isinstance(exc, RequestTimeoutError):
        return "请求超时"
    return "网络连接失败"


def _clone_transient_error(exc: Exception, message: str) -> RateLimitError | UpstreamError | RequestTimeoutError | NetworkError:
    status_code = getattr(exc, "status_code", None)
    error_code = str(getattr(exc, "error_code", "") or "")
    is_timeout = bool(getattr(exc, "is_timeout", False))
    if isinstance(exc, RateLimitError):
        return RateLimitError(message, retry_after=exc.retry_after, status_code=status_code, error_code=error_code)
    if isinstance(exc, UpstreamError):
        return UpstreamError(message, status_code=status_code, error_code=error_code, is_timeout=is_timeout)
    if isinstance(exc, RequestTimeoutError):
        return RequestTimeoutError(message, status_code=status_code, error_code=error_code)
    return NetworkError(message, status_code=status_code, error_code=error_code, is_timeout=is_timeout)


def _retry_too_long(exc: Exception, delay: float, max_delay: float = STREAM_RETRY_AFTER_MAX_DELAY) -> Exception:
    """上游要求的等待超过退避上限时的终态错误。

    429 常带 ``Retry-After: 600`` 这种分钟级要求。照单全收会让用户盯着倒计时
    发呆十分钟，还占着这一轮；成熟客户端的做法是「只等自己愿意等的那么久」，
    超了就把决定权交回去——错误卡片上还有「继续尝试」。
    """
    message = (f"{exc}（接口要求等待 {delay:.0f} 秒，超过自动重试上限 "
               f"{max_delay:.0f} 秒，已停止本轮自动重试，请稍后再试）")
    if isinstance(exc, UpstreamError):
        return _clone_transient_error(exc, message)
    return RateLimitError(
        message,
        retry_after=getattr(exc, "retry_after", None),
        status_code=getattr(exc, "status_code", None),
        error_code=str(getattr(exc, "error_code", "") or ""),
    )


def _retries_exhausted(exc: Exception, retries: int) -> Exception:
    """单次请求连续重试预算用尽时的终态错误。

    provider 只描述故障本身，这里补上「已经重试过、不会再重试」——否则弹出给
    用户的最后一条错误会和事实相反（曾经会留下"将自动重试"却不再重试）。
    """
    message = f"{exc}（已自动重试 {retries} 次仍失败，不再重试，请稍后再试）"
    terminal = _clone_transient_error(exc, message)
    terminal.retries = retries
    return terminal


def _retry_budget_exhausted(exc: Exception, delay: float) -> Exception:
    """还有重试额度，但本轮剩余时间不够再等一次退避；不缩短间隔也不越界等待。"""
    message = (f"{exc}（本轮剩余时间不足，无法等待 {max(1, round(delay))} 秒后重试，"
               "已停止自动重试，请稍后再试）")
    terminal = _clone_transient_error(exc, message)
    terminal.retries = 0
    return terminal


def classify_truncation(
    *,
    thinking_units: int = 0,
    text_units: int = 0,
    tool_arg_units: int = 0,
    has_pending_tools: bool = False,
    usage: StreamEnd | None = None,
) -> str:
    """按本轮流式产出占比判定截断主因，避免把思考耗尽误当成正文或工具过长。"""
    visible_units = max(0, text_units) + max(0, tool_arg_units)
    # A substantial unfinished call is actionable even when reasoning consumed
    # most of the response. Keep tiny header fragments on the thinking path.
    if has_pending_tools:
        # Some relays buffer tool deltas but still report total and reasoning tokens.
        estimated_args = tool_arg_units
        if usage is not None and usage.reasoning_tokens_available:
            estimated_args = max(estimated_args, usage.output_tokens - usage.reasoning_tokens - text_units)
        if estimated_args >= 512:
            return "tool_args_truncated"
    if thinking_units > 0 and (visible_units == 0 or thinking_units >= max(200, visible_units * 4)):
        return "thinking_exhausted"
    if has_pending_tools or tool_arg_units > 0:
        return "tool_args_truncated"
    return "text_truncated"


def truncation_retry_guidance(
    cause: str, truncated_tools: tuple[str, ...] | list[str] = (), *,
    offered_tools: frozenset[str] | None = None,
) -> str:
    """返回针对截断成因的续跑策略提示（自动重试与手动重试共用同一口径）。"""
    tools = "、".join(dict.fromkeys(name for name in truncated_tools if name))
    if offered_tools is not None and not {"write", "edit"} <= offered_tools:
        reason = ("主要额度消耗在思考阶段。" if cause == "thinking_exhausted" else "")
        action = (
            "如需操作，只用当前可用工具完成一个可验证的小步骤，待结果返回后再继续。不要重复已成功的写入。"
            if offered_tools else "本轮没有工具，请依据已有证据直接给出精简答复。"
        )
        return f"上次输出被截断，未完整提交的调用未执行。{reason}请迅速收敛思考。{action}"
    if cause == "thinking_exhausted":
        return (
            "上一轮因单次输出达到 token 上限被截断，且主要额度消耗在思考阶段，未能产出有效正文或工具调用。"
            "请先迅速收敛思考、不要反复穷举或推演细节，直接输出清晰完整的结构化正文；"
            "若涉及超长代码文件，先用 write 写出最小可运行骨架，再用 edit 分段补全细节。"
        )
    if cause == "tool_args_truncated":
        target = f"（{tools}）" if tools else ""
        return (
            f"上一轮因单次输出达到 token 上限被截断，当时未完成的工具调用{target}并未执行或落盘。"
            "不要重复冗长思考，也不要试图在单次 write 中一次性输出全部超长代码；"
            "请先简短构思，先用 write 写出精简骨架与核心结构，再用 edit 分段补全细节、动画与交互，最后验收交付。"
        )
    return (
        "上一轮因单次输出达到 token 上限被截断，当时未完成的内容并未落盘。"
        "不要重复冗长思考，也不要试图在单次 write 中一次性输出全部超长代码；"
        "请先简短构思，直接输出精简结构化结果；若涉及代码文件，先用 write 写骨架再用 edit 分段补全。"
    )


def _truncation_exhausted(
    exc: ResponseIncompleteError,
    budget: int,
    code: bool = False,
    *,
    cause: str = "",
    truncated_tools: tuple[str, ...] | list[str] = (),
    attempts: int = 0,
    elapsed_seconds: float = 0.0,
) -> Exception:
    """输出被单轮上限截断、且无法继续自动重试时的终态错误。"""
    tools = "、".join(dict.fromkeys(name for name in truncated_tools if name))
    retry_note = f"已自动重试 {attempts} 次" if attempts > 0 else "已停止继续自动重试"
    if cause == "thinking_exhausted":
        elapsed_hint = f"（累计耗时 {elapsed_seconds:.0f}s）" if elapsed_seconds >= 30 else ""
        message = (
            f"{exc}。思考过程耗尽了单轮输出上限（{budget:,} tokens），"
            f"未能产出可续接正文或工具调用，{retry_note}{elapsed_hint}。"
            "请分次完成：改用精简思路、先完成最小步骤再逐步补全，或降低思考档位后重新尝试。"
        )
    elif cause == "tool_args_truncated":
        target = f"（{tools}）" if tools else ""
        message = (
            f"{exc}。工具调用参数{target}达到单轮输出上限（{budget:,} tokens）被截断，"
            f"未完成内容未落盘，{retry_note}。"
            "这个体量需要分次完成：缩小单次调用的参数规模，核对结果后继续。"
        )
    else:
        hint = ('先写结构与关键参数，再用 edit 分段补全' if code else '把这次交付拆成几次完成')
        message = (
            f"{exc}。本轮输出上限是 {budget:,} tokens，已经是可用上限；"
            f"这个体量需要分次完成：{hint}，或把能力档位切到「极致」后重试。"
        )
    terminal = ResponseIncompleteError(
        message, truncation_cause=cause, output_limit=budget, usage=exc.usage,
    )
    if attempts > 0:
        terminal.retries = attempts
    return terminal


# 子 Agent 的来源。主 Agent 是 "main"；其余都是子 Agent，一律不能再 spawn。
Origin = str  # "main" | "definition" | "fork" | "skill"

# 子 Agent 把审批请求升级到父界面：返回 (答复, 是否已处理)。
# 答复取值与 permission_prompt 一致：allow_once / allow_session / allow_always / deny。
ApprovalUpgrader = Callable[[PermissionRequest], Awaitable[tuple[str, bool]]]


class MaxTurnsReached(RuntimeError):
    """子 Agent 跑满轮次仍未自然结束；final_text 是它已经产出的最后一段文本。"""

    def __init__(self, final_text: str = "") -> None:
        super().__init__(f"子 Agent 达到最大轮次仍未完成（已产出 {len(final_text)} 字）")
        self.final_text = final_text


class PlanMode(Enum):
    NORMAL = "normal"
    PLAN = "plan"


@dataclass(frozen=True)
class RetryStatus:
    reason: str
    attempt: int
    limit: int
    retry_at: float | None = None
    phase: str = ""


@dataclass
class Event:
    text: str = ""
    # 模型推理（reasoning / extended thinking）的文本增量。是否展示由界面决定：
    # 桌面端把它显示在可折叠的"思考过程"区，随过程一起收起。
    thinking: str = ""
    tool: ToolEvent | None = None
    commit: bool = False
    done: bool = False
    err: Exception | None = None
    iteration: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str = ""
    cache_read: int = 0
    cache_write: int = 0
    input_includes_cache: bool = False
    reset_text: bool = False
    compact: CompactEvent | None = None
    notice: str = ""
    # notice 的分类："" / "spill"（上下文落盘）走普通样式，"retry"（自动重试）
    # 在终端里走琥珀色警告行——文案不变，界面据此决定怎么显示。
    notice_kind: str = ""
    retry: RetryStatus | None = None
    # Protocol stop_reason remains unchanged; this is the host-visible outcome.
    outcome: str = ""
    text_done: bool = False
    user_message: str = ''
    user_history_index: int = -1
    steering_id: str = ''
    plan: PlanDoc | None = None
    usage_by_category: dict[str, int] | None = None
    context_used: int = 0
    context_size: int = 0
    elapsed_ms: float = field(default=0.0, compare=False)
    ttft_ms: float = field(default=0.0, compare=False)
    response_model: str = field(default="", compare=False)
    stream_output_tokens: int = field(default=0, compare=False)
    stream_elapsed_ms: float = field(default=0.0, compare=False)
    usage_purpose: str = field(default="", compare=False)
    task_status: str = field(default="", compare=False)
    usage_available: bool = field(default=False, compare=False)
    assessment: dict[str, object] = field(default_factory=dict, compare=False)


@dataclass
class _Response:
    text: str = ""
    calls: list[ToolCallComplete] = field(default_factory=list)
    thinking: list[ThinkingBlock] = field(default_factory=list)
    end: StreamEnd | None = None
    visible_chars: int = 0
    thinking_units: int = 0
    text_units: int = 0
    tool_arg_units: int = 0
    usage_request: Request | None = None
    draft_budget: DraftBudget | None = None


@dataclass(frozen=True)
class AgentOptions:
    """Declarative behavioral and budget options for an ``Agent`` run."""

    version: str = ""
    cwd: str | None = None
    max_iterations: int = MAX_ITERATIONS
    max_unknown_tool_rounds: int = MAX_UNKNOWN_TOOL_ROUNDS
    max_turns: int = 0
    permission_mode: PermissionMode | None = None
    dont_ask: bool = False
    origin: Origin = "main"
    allowed_tools: list[str] | None = None
    denied_tools: list[str] | None = None
    max_parallel_tools: int = MAX_PARALLEL_TOOLS
    output_contract: OutputContract | None = None
    turn_limits: TurnLimits | None = None
    stall_policy: StallPolicy | None = None
    tool_loading: str | None = None
    include_environment: bool = True
    approval_ttl_seconds: float = APPROVAL_TTL_SECONDS
    # For headless integrations where the batch itself is the requested output.
    stop_after_tool_batch: bool = False


@dataclass
class AgentRuntime:
    """Mutable runtime collaborators injected into ``Agent`` by the host."""

    permission_engine: PermissionEngine | None = None
    permission_prompt: PermissionPrompt | None = None
    context_runtime: SessionRuntime | None = None
    on_loop_complete: Callable[[Conversation], None] | None = None
    file_history: FileHistory | None = None
    active_skills: ActiveSkills | None = None
    hook_engine: HookEngine | None = None
    approval_upgrader: ApprovalUpgrader | None = None
    notification_fn: Callable[[], list[str]] | None = None
    tool_filter: Callable[[str], bool] | None = None
    summary_provider: Provider | None = None
    reply_review_provider: Provider | None = None


class _LegacyAgentArgs(TypedDict, total=False):
    """Keyword-only arguments accepted before AgentOptions and AgentRuntime."""

    version: str
    cwd: str | None
    max_iterations: int
    max_unknown_tool_rounds: int
    max_turns: int
    permission_mode: PermissionMode | None
    dont_ask: bool
    origin: Origin
    allowed_tools: list[str] | None
    denied_tools: list[str] | None
    max_parallel_tools: int
    output_contract: OutputContract | None
    turn_limits: TurnLimits | None
    stall_policy: StallPolicy | None
    tool_loading: str | None
    include_environment: bool
    permission_engine: PermissionEngine | None
    permission_prompt: PermissionPrompt | None
    context_runtime: SessionRuntime | None
    on_loop_complete: Callable[[Conversation], None] | None
    file_history: FileHistory | None
    active_skills: ActiveSkills | None
    hook_engine: HookEngine | None
    approval_upgrader: ApprovalUpgrader | None
    notification_fn: Callable[[], list[str]] | None
    tool_filter: Callable[[str], bool] | None
    summary_provider: Provider | None
    reply_review_provider: Provider | None


_OPTION_DEFAULTS = {item.name: item.default for item in fields(AgentOptions)}


def resolve_agent_config(
    options: AgentOptions | None, runtime: AgentRuntime | None, legacy: _LegacyAgentArgs,
) -> tuple[AgentOptions, AgentRuntime]:
    """Non-default options and injected services take priority over legacy keywords."""
    if options is None:
        options = AgentOptions()
    if runtime is None:
        runtime = AgentRuntime()
    if not legacy:
        return options, runtime

    fallbacks: dict[str, Any] = {}
    services: dict[str, Any] = {}
    for name, value in legacy.items():
        if name not in _LegacyAgentArgs.__optional_keys__:
            raise TypeError(f"Agent.__init__() got an unexpected keyword argument {name!r}")
        if name in _OPTION_DEFAULTS:
            default = _OPTION_DEFAULTS[name]
            current = getattr(options, name)
            if current is default or (default is not None and current == default):
                fallbacks[name] = value
        elif getattr(runtime, name) is None:
            services[name] = value
    if fallbacks:
        options = replace(options, **fallbacks)
    if services:
        runtime = replace(runtime, **services)
    return options, runtime
