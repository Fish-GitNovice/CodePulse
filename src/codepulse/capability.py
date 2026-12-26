"""能力模式（性能挡位）：三档输出详略的统一口径。

终端版与桌面端共用同一份定义——档位顺序、显示名、一句话说明、注入系统提示词的
行为约束，以及单轮 token 预算，全部从这里取。两端各写一份的话，改了一边忘另一边，
"性能挡位"就会在两端表现不一致（用户报过：桌面端有档位、终端里看不到）。

本模块刻意不依赖任何 GUI 库：桌面端（PySide6）与终端版（Textual）都能安全导入。
"""

from __future__ import annotations

# (显示名, 持久化键, 一句话说明) —— 元组顺序即切换顺序。
CAPABILITY_MODES = (
    ("快速", "fast", "简短输出"),
    ("均匀", "balanced", "默认档位"),
    ("极致", "thorough", "深入分析与展开"),
)
CAPABILITY_ORDER = tuple(mode for _title, mode, _desc in CAPABILITY_MODES)
CAPABILITY_TITLES = {mode: title for title, mode, _desc in CAPABILITY_MODES}
CAPABILITY_DESCRIPTIONS = {mode: desc for _title, mode, desc in CAPABILITY_MODES}
CAPABILITY_DEFAULT = "balanced"
VALID_CAPABILITIES = frozenset(CAPABILITY_ORDER)

# 能力模式 → 注入系统提示词的行为约束。键与 Preferences.capability_mode 一致，
# 也与会话界面（desktop_glass.CAPABILITY_MODES）的 data 值对齐。
CAPABILITY_DIRECTIVES = {
    "fast": "【输出详略 · 快速】表达精炼，省略重复铺垫和无关示例。此档只控制篇幅，不减少必要的检索、身份核对与验证；来源由界面卡片展示，正文不罗列来源清单。人物介绍仍需交代主要身份、代表内容和有依据的知名原因。用户明确要求详细时按该要求展开。",
    "balanced": "【输出详略 · 均匀】用户指定的篇幅、范围与负面约束绝对优先。简单问题和局部单点提问（如只解释一行、只改一处、直接给关键配置、简单实现即可）只给最直接的核心答案，不附加等价实现、周边配置、验证脚本、次要小节或延伸建议；限一句时不另附举例或补充。仅在用户要求详细解释或完整实施/方案时充分展开实现与验证，不遗漏关键步骤。事实性小问题（天气、汇率、比分、单位换算等）只给结论和必要建议，不附加核对过程、口径说明或来源对比。人物介绍交代身份、内容方向、代表信息与来源，不只列账号或追问。",
    "thorough": "【输出详略 · 极致】用户期望充分、具体、有依据的回答，不是两句概括。先直接回答核心问题，再按主题组织细节。人物或资料介绍通常展开身份背景、主要内容/特点、代表作品或事例、知名原因与影响、当前情况及来源时效；有充分资料时用多个有实质内容的小节讲清楚，不以一句‘知道’加几个标签或房间号结束。解释问题要说明原理、原因、具体例子、适用条件和必要的取舍；比较问题交代比较依据及各自差异。实施请求覆盖完整实现、关键边界、验证结果与必要说明。信息不够时在允许的工具和预算内继续调查；无法核实的部分明确说明，不能编造或把不同人物资料拼接，也不要靠重复、套话、罗列无关内容凑长。最大输出额度只是上限，不是自动扩写保证；必须按本题所需的信息完成回答。事实性小问题（天气、汇率、比分、单位换算等）在任何档位都只给结论，不因为档位高就展开核对过程、来源对比或口径说明。问候、单个事实或用户明确要求简短时照常简洁，不强套长篇模板；不要用‘你想了解哪方面’代替已经可以回答的内容。",
}

# 能力模式 → 单轮生成 token 预算。这是 API 层的硬约束，不是提示词软约束：
# 快速档直接压低 max_output_tokens，模型即便想长篇也写不出；极致档放大到 8192，
# 给足产出空间。均匀档沿用 config 里配置的原值，不覆盖。
#
# 快速档是**下限式**的：思考 token 与正文共用这份额度，推理模型的 provider 会在
# `_reasoning_floor` 里给出"思考 + 最少正文"的下限，低于它的档位不再生效——
# 否则一次长思考就能把正文挤掉，用户看到的是截断而不是简洁。
CAPABILITY_TOKEN_BUDGET = {
    "fast": 1024,
    "thorough": 8192,
}

# 交付物类任务（3D/可视化/交互页面：单个 HTML 往往 1500~3000 行）的单轮输出下限。
#
# 档位控制的是**篇幅**，不该决定「一个成品能不能写完」：快速档 1024 tokens 连一段
# 完整的 <script> 都装不下，模型只能交一版"能跑的最小实现"，于是画面里每件东西都
# 在、每件都没调。下限是**上限值**（cap），不是目标值——写短文的任务不会因为上限
# 变高就变长，正文长短仍由 CAPABILITY_DIRECTIVES 控制，所以抬高它只消除截断，不
# 改变风格。
ARTIFACT_OUTPUT_FLOOR = 8192

# 截断后逐次放大预算的天花板。超过它就该改交付方式（分次写入/拆文件），
# 而不是继续把单轮请求推到窗口边缘。
OUTPUT_BUDGET_CEILING = 32768


def raise_output_budget(current, floor=0, *, available=None,
                        ceiling=OUTPUT_BUDGET_CEILING):
    """把本请求的输出上限抬到 ``max(current, floor)``；只升不降。

    三条边界，缺一条都会把"给交付物留空间"变成新的故障源：

    - **不降**：``thorough`` 的基预算可能高于任何档位常量（思考模型 65536），
      这里只做加法，绝不把用户已经调高的值改小。
    - **不越过天花板**：单轮 32k 已经远超任何单文件交付物，再高只说明该分次写。
    - **不越过可用窗口**：``available`` 是扣除输入与安全余量后的余量。若它比当前
      值还小，说明本轮本来就贴着窗口上限——此时原样返回，让上游既有的
      「超过上下文安全预算」分支照常报错，不在这里制造第二种失败语义。
    """
    current = int(current or 0)
    floor = int(floor or 0)
    if floor <= current:
        return current
    target = min(floor, ceiling) if ceiling > 0 else floor
    if available is not None:
        target = min(target, int(available))
    return max(current, target)


def grow_output_budget(current, *, available=None, ceiling=OUTPUT_BUDGET_CEILING):
    """截断后把预算翻倍（至少到交付物下限）；返回 0 表示已经无法再放大。

    返回 0 而不是抛出，交给调用方决定措辞：调用点比这里更清楚"这轮在做什么
    交付物"，也只有它能把"该怎么改交付方式"写进错误信息。
    """
    current = int(current or 0)
    target = max(ARTIFACT_OUTPUT_FLOOR, current * 2)
    target = min(target, ceiling) if ceiling > 0 else target
    if available is not None:
        target = min(target, int(available))
    return target if target > current else 0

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

    ``thorough`` 与 ``fast`` 都是**相对下限**而不是固定值：
    - thorough 的基预算（DeepSeek 思考档 65536、用户钉的值）本来就高，
      按固定 8192 写会把"极致"调成比"均匀"还小；
    - fast 的 1024 装不下推理 token。provider 构造时按模型算出
      ``_reasoning_floor``（思考额度 + 最少正文），低于它的档位不生效。
    """
    underlying = getattr(provider, 'provider', provider)
    if underlying is None or not hasattr(underlying, '_max_output_tokens'):
        return
    if base_budget is None:
        if not hasattr(underlying, '_codepulse_base_output_budget'):
            underlying._codepulse_base_output_budget = underlying._max_output_tokens
        base_budget = underlying._codepulse_base_output_budget
    floor = int(getattr(underlying, '_reasoning_floor', 0) or 0)
    budget = token_budget(mode)
    if budget is None:
        underlying._max_output_tokens = base_budget
    elif normalize_capability(mode) == "thorough":
        underlying._max_output_tokens = max(budget, base_budget, floor)
    else:
        from .harness_profile import is_slim
        if is_slim() and base_budget and base_budget >= 8192 and (getattr(underlying, '_thinking', False) or floor > 0):
            # Avoid cutting modern reasoning models' output budget to 1024 in fast mode.
            underlying._max_output_tokens = max(budget, floor, min(base_budget, 8192))
        else:
            underlying._max_output_tokens = max(budget, floor)


def directive(mode: str | None) -> str:
    return CAPABILITY_DIRECTIVES.get(normalize_capability(mode), "")
