"""能力模式（性能挡位）：三档输出详略的统一口径。

终端版与桌面端共用同一份定义——档位顺序、显示名、一句话说明、注入系统提示词的
行为约束，以及单轮 token 预算，全部从这里取。两端各写一份的话，改了一边忘另一边，
"性能挡位"就会在两端表现不一致（用户报过：桌面端有档位、终端里看不到）。

本模块刻意不依赖任何 GUI 库：桌面端（PySide6）与终端版（Textual）都能安全导入。
"""

from __future__ import annotations

# (显示名, 持久化键, 一句话说明) —— 元组顺序即切换顺序。
CAPABILITY_MODES = (
    ("快速", "fast", "简短输出；不改变模型的推理配置"),
    ("均匀", "balanced", "按问题复杂度匹配篇幅；推理配置独立生效（默认）"),
    ("极致", "thorough", "更完整的输出篇幅；不改变模型的推理配置"),
)
CAPABILITY_ORDER = tuple(mode for _title, mode, _desc in CAPABILITY_MODES)
CAPABILITY_TITLES = {mode: title for title, mode, _desc in CAPABILITY_MODES}
CAPABILITY_DESCRIPTIONS = {mode: desc for _title, mode, desc in CAPABILITY_MODES}
CAPABILITY_DEFAULT = "balanced"
VALID_CAPABILITIES = frozenset(CAPABILITY_ORDER)

# 能力模式 → 注入系统提示词的行为约束。键与 Preferences.capability_mode 一致，
# 也与会话界面（desktop_glass.CAPABILITY_MODES）的 data 值对齐。
CAPABILITY_DIRECTIVES = {
    "fast": "【输出详略 · 快速】用户当前要求快速、简短。直接给出最小可用实现，省略无关解释、示例、样板与防御性代码；能用一行就不用三行。",
    "balanced": "【输出详略 · 均匀】按问题复杂度匹配篇幅：简单任务给精炼答案，复杂任务给完整实现，解释点到为止。",
    "thorough": "【输出详略 · 极致】用户当前要求最完整、最高质量。给出生产级实现，覆盖边界条件、错误处理、必要注释与关键说明，宁可更长也要讲透。",
}

# 能力模式 → 单轮生成 token 预算。这是 API 层的硬约束，不是提示词软约束：
# 快速档直接把 max_output_tokens 压到 1024，模型即便想长篇也写不出；极致档放大
# 到 8192，给足产出空间。均匀档沿用 config 里配置的原值（默认 4096），不覆盖。
CAPABILITY_TOKEN_BUDGET = {
    "fast": 1024,
    "thorough": 8192,
}

# 桌面端顶栏状态线的脉动周期（毫秒）：一档一个节奏，让"快/均匀/极致"在视觉上
# 也能被感觉到。终端版没有顶栏动效，但保留这份口径供两端共享、避免漂移。
CAPABILITY_PULSE_MS = {
    "fast": 1500,
    "balanced": 2600,
    "thorough": 4000,
}
CAPABILITY_PULSE_FALLBACK = CAPABILITY_PULSE_MS[CAPABILITY_DEFAULT]


def capability_title(mode: str) -> str:
    """档位键 → 显示名；未知键原样返回，便于日志/提示。"""
    return CAPABILITY_TITLES.get(mode, mode)


def capability_description(mode: str) -> str:
    return CAPABILITY_DESCRIPTIONS.get(mode, "")


def normalize_capability(mode: str | None) -> str:
    """非法 / 空值一律回落到默认档，保证下游拿到的一定是合法键。"""
    return mode if mode in VALID_CAPABILITIES else CAPABILITY_DEFAULT


def cycle_capability(current: str, step: int = 1) -> str:
    """按 ``CAPABILITY_MODES`` 顺序循环到下一档；未知当前值从默认档起算。"""
    index = CAPABILITY_ORDER.index(normalize_capability(current))
    return CAPABILITY_ORDER[(index + step) % len(CAPABILITY_ORDER)]


def token_budget(mode: str | None) -> int | None:
    """档位对应的单轮输出预算；均匀档（或未知档）返回 ``None`` 表示不覆盖。"""
    return CAPABILITY_TOKEN_BUDGET.get(normalize_capability(mode))


def apply_output_budget(provider, mode: str | None, *, base_budget=None) -> None:
    """Apply verbosity independently of provider reasoning controls.

    Keep the original budget so switching back to balanced restores it. Never
    mutate thinking, reasoning effort, sampling or user params here.
    """
    underlying = getattr(provider, 'provider', provider)
    if underlying is None or not hasattr(underlying, '_max_output_tokens'):
        return
    if base_budget is None:
        if not hasattr(underlying, '_codepulse_base_output_budget'):
            underlying._codepulse_base_output_budget = underlying._max_output_tokens
        base_budget = underlying._codepulse_base_output_budget
    underlying._max_output_tokens = token_budget(mode) or base_budget


def directive(mode: str | None) -> str:
    return CAPABILITY_DIRECTIVES.get(normalize_capability(mode), "")
