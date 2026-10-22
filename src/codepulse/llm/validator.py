"""模型能力与上下文窗口探测。

上下文窗口解析走多层回退：配置文件显式指定 → 内置映射表 → 按协议保守默认值。
**未知模型的结果取决于 protocol**：openai / openai-compat 回退 128K，
其余（含 anthropic）回退 200K。中转站限制可能不同，应优先显式填写 context_window。
不发额外探测请求。

映射表按从最具体到最通用排序，第一个命中即生效；`1m` 那条只按
"独立 token"匹配（`-1m` / `_1m` / 结尾），不做裸子串匹配。
解析示例（注意最后两条的差别来自 protocol）：
    resolve_context_window(None, "gpt-4.1-mini")        → 1_000_000（命中 "gpt-4.1"）
    resolve_context_window(None, "claude-sonnet-4-6")   → 200_000（命中 "claude"）
    resolve_context_window(None, "qwen3-1m")            → 1_000_000（命中独立 token "1m"）
    resolve_context_window(None, "gpt-5.5", "openai")   → 128_000（无命中，按协议回退）
    resolve_context_window(None, "gpt-5.5", "anthropic")→ 200_000（无命中，按协议回退）
    resolve_context_window(500_000, 任意模型)            → 500_000（显式配置永远优先）
"""

import re

# (匹配器, 窗口)。匹配器要么是子串，要么是带边界的正则——`1m` 必须走后者。
_MODEL_CONTEXT_WINDOWS = [
    # Model Studio lists this model's input tiers through 1M tokens:
    # https://help.aliyun.com/zh/model-studio/model-pricing
    (re.compile(r"(?:^|/)qwen3\.6-flash(?:-\d{4}-\d{2}-\d{2})?(?:-us)?$"), 1_000_000),
    (re.compile(r"(?:^|[-_.])1m(?:$|[-_.])"), 1_000_000),
    ("gpt-4.1", 1_000_000),
    ("gpt-4o", 128_000),
    ("o1", 200_000),
    ("claude", 200_000),
]

_DEFAULT_CONTEXT_WINDOW = 200_000


def resolve_context_window(explicit: int | None, model: str, protocol: str | None = None) -> int:
    """解析模型上下文窗口：显式配置永远优先，第一条命中即生效。

    用子串匹配而非精确匹配：模型 ID 的日期戳/变体后缀会随版本变化
    （gpt-4o-2024-11-20、claude-sonnet-4-6 等），family 名对上就够了。
    `1m` 例外——长度后缀必须自成一段，不然 `gpt-4.1m…`（其实是 4.1 系列）
    这类 id 会被误判成 1M 窗口。
    """
    if explicit:
        return explicit
    lowered = model.strip().lower()
    for pattern, window in _MODEL_CONTEXT_WINDOWS:
        if _matches(pattern, lowered):
            return window
    return 128_000 if protocol in {"openai", "openai-compat"} else _DEFAULT_CONTEXT_WINDOW


def _matches(pattern, lowered: str) -> bool:
    if isinstance(pattern, re.Pattern):
        return pattern.search(lowered) is not None
    return pattern in lowered
