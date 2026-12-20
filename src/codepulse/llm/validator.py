"""模型能力与上下文窗口探测。

上下文窗口解析走多层回退：配置文件显式指定 → 内置映射表 → 统一默认 512K。
未知模型不按 protocol 区分，一律回退 512K；`protocol` 参数保留（调用方都在传，
也留作未来按协议区分映射的口子）。中转站限制可能不同，应优先显式填写 context_window。
不发额外探测请求。

映射表按从最具体到最通用排序，第一个命中即生效；`1m` / `512k` 那两条只按
"独立 token"匹配（`-1m` / `_1m` / `-512k` / 结尾），不做裸子串匹配。
解析示例：
    resolve_context_window(None, "gpt-4.1-mini")        → 1_000_000（命中 "gpt-4.1"）
    resolve_context_window(None, "claude-sonnet-4-6")   → 200_000（命中 "claude"）
    resolve_context_window(None, "qwen3-1m")            → 1_000_000（命中独立 token "1m"）
    resolve_context_window(None, "qwen3-512k")          → 512_000（命中独立 token "512k"）
    resolve_context_window(None, "gpt-5.5")             → 512_000（无命中，统一回退）
    resolve_context_window(500_000, 任意模型)            → 500_000（显式配置永远优先）
"""

from dataclasses import dataclass
import re
from typing import Literal

ContextWindowSource = Literal["explicit", "known", "default"]


@dataclass(frozen=True)
class ContextWindowInfo:
    """Resolved context window together with where the number came from."""

    tokens: int
    source: ContextWindowSource


# (匹配器, 窗口)。匹配器要么是子串，要么是带边界的正则——`1m` / `512k` 必须走后者。
_MODEL_CONTEXT_WINDOWS: list[tuple[str | re.Pattern[str], int]] = [
    # Model Studio lists these models' input tiers through 1M tokens:
    # https://help.aliyun.com/zh/model-studio/model-pricing
    (re.compile(r"(?:^|/)qwen3\.[67]-flash(?:-\d{4}-\d{2}-\d{2})?(?:-us)?$"), 1_000_000),
    # 百炼帮助页（2026-11）：deepseek-v4.1-flash-1017 上下文 1,000,000、最大输入
    # 1,000,000、最大输出 393,216。只认这一族——v4-pro / v3 等窗口未核实，
    # 继续走统一默认兜底，别顺手写成 "deepseek" 全家匹配。
    (re.compile(r"(?:^|/)deepseek-v4\.1-flash(?:-\d{4}(?:-\d{2}-\d{2})?)?$"), 1_000_000),
    (re.compile(r"(?:^|/)gemini-(?:2\.5|3(?:\.\d+)?)-(?:pro|flash)"), 1_000_000),
    (re.compile(r"(?:^|[-_.])1m(?:$|[-_.])"), 1_000_000),
    (re.compile(r"(?:^|[-_./])512k(?:$|[-_.])"), 512_000),
    ("gpt-4.1", 1_000_000),
    ("gpt-4o", 128_000),
    ("o1", 200_000),
    ("claude", 200_000),
]

DEFAULT_CONTEXT_WINDOW = 512_000
_DEFAULT_CONTEXT_WINDOW = DEFAULT_CONTEXT_WINDOW


def resolve_context_window_info(
    explicit: int | None,
    model: str,
    protocol: str | None = None,
) -> ContextWindowInfo:
    """解析模型上下文窗口并标明来源：显式配置（explicit）> 内置规则（known）> 默认兜底（default）。"""
    del protocol  # 保留参数兼容所有调用方，当前未知模型统一回退 512K。
    if explicit:
        return ContextWindowInfo(int(explicit), "explicit")
    lowered = model.strip().lower()
    for pattern, window in _MODEL_CONTEXT_WINDOWS:
        if _matches(pattern, lowered):
            return ContextWindowInfo(window, "known")
    return ContextWindowInfo(_DEFAULT_CONTEXT_WINDOW, "default")


def resolve_context_window(explicit: int | None, model: str, protocol: str | None = None) -> int:
    """解析模型上下文窗口：显式配置永远优先，第一条命中即生效。

    用子串匹配而非精确匹配：模型 ID 的日期戳/变体后缀会随版本变化
    （gpt-4o-2024-11-20、claude-sonnet-4-6 等），family 名对上就够了。
    `1m` / `512k` 例外——长度后缀必须自成一段，不然 `gpt-4.1m…`（其实是 4.1 系列）
    这类 id 会被误判成 1M 窗口。`protocol` 目前不影响结果（未知模型统一回退
    512K），保留给未来按协议区分的映射。
    """
    return resolve_context_window_info(explicit, model, protocol).tokens


def _matches(pattern: str | re.Pattern[str], lowered: str) -> bool:
    if isinstance(pattern, re.Pattern):
        return pattern.search(lowered) is not None
    return pattern in lowered
