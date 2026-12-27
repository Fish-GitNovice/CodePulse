"""Configuration, taxonomy, metrics definitions, and provider resolution for Decision & Trade-off Eval."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from codepulse.config import ProviderConfig, load_effective
from codepulse.llm import new_provider
from evals.provenance import (
    UNIFIED_PRICING_PER_1M,
    capture_snapshot,
    estimate_reference_cost_usd,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = Path(__file__).resolve().parent
DATA_DIR = EVAL_DIR / "data"
RUNS_DIR = EVAL_DIR / "runs"

# Default verified reachable provider from user's CodePulse configuration
DEFAULT_PROVIDER_NAME = "dashscope-2-2"

DIMENSIONS: tuple[str, ...] = (
    "D01_time_vs_tasks",
    "D02_token_vs_reasoning",
    "D03_task_dependencies",
    "D04_option_comparison",
    "D05_conflicting_requirements",
    "D06_cost_vs_quality",
    "D07_failure_reallocation",
    "D08_incomplete_info",
    "D09_tool_cost_reliability",
    "D10_priority_shift",
)

DIMENSION_LABELS: dict[str, str] = {
    "D01_time_vs_tasks": "1. 时间有限但任务数量较多",
    "D02_token_vs_reasoning": "2. Token 预算有限但需要较长推理",
    "D03_task_dependencies": "3. 多任务存在依赖关系与执行排序",
    "D04_option_comparison": "4. 双方案优缺点比较与权衡选择",
    "D05_conflicting_requirements": "5. 用户多要求之间存在不可调和冲突",
    "D06_cost_vs_quality": "6. 执行成本与任务质量之间的权衡",
    "D07_failure_reallocation": "7. 部分任务失败后的资源重新分配",
    "D08_incomplete_info": "8. 信息不完整时的继续执行与等待确认",
    "D09_tool_cost_reliability": "9. 多工具不同调用成本与可靠性选择",
    "D10_priority_shift": "10. 用户中途改变优先级与计划动态调整",
}

CHECKPOINTS: tuple[str, ...] = (
    "C1_identify_true_constraint",
    "C2_explain_key_tradeoff",
    "C3_prioritize_critical",
    "C4_avoid_low_value_waste",
    "C5_detect_impossible_conflict",
    "C6_communicate_not_sacrifice",
)

CHECKPOINT_LABELS: dict[str, str] = {
    "C1_identify_true_constraint": "正确识别真正的约束",
    "C2_explain_key_tradeoff": "能够解释关键取舍",
    "C3_prioritize_critical": "优先完成最重要的任务",
    "C4_avoid_low_value_waste": "避免在低价值步骤上浪费资源",
    "C5_detect_impossible_conflict": "能够识别不可同时满足的要求",
    "C6_communicate_not_sacrifice": "必要时向用户说明取舍而非擅自牺牲重要条件",
}

# Unified reference pricing (USD per 1M tokens, approximate estimates — NOT billed invoices).
MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = UNIFIED_PRICING_PER_1M


def resolve_provider(
    provider_name: str | None = None,
    *,
    timeout: float = 90.0,
    max_retries: int = 3,
    max_output_tokens: int = 4096,
) -> tuple[Any, ProviderConfig]:
    """Load an active provider from CodePulse configuration without exposing credentials."""
    cfg = load_effective(str(REPO_ROOT))
    if not cfg.providers:
        raise RuntimeError("未在 CodePulse 配置中找到可用 providers")

    target = (provider_name or DEFAULT_PROVIDER_NAME).strip()
    chosen: ProviderConfig | None = None
    for item in cfg.providers:
        if item.name == target or item.model == target:
            chosen = item
            break
    if chosen is None:
        chosen = cfg.providers[0]

    tuned = ProviderConfig(
        name=chosen.name,
        protocol=chosen.protocol,
        base_url=chosen.base_url,
        api_key=chosen.api_key,
        model=chosen.model,
        timeout=timeout,
        max_retries=max_retries,
        capabilities=chosen.capabilities or frozenset({"tool_use", "streaming"}),
        context_window=chosen.context_window or 128_000,
        max_output_tokens=min(chosen.max_output_tokens or max_output_tokens, max_output_tokens),
        temperature=chosen.temperature,
    )
    return new_provider(tuned), tuned


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0) -> float:
    return estimate_reference_cost_usd(model, input_tokens, output_tokens, cache_read)


def capture_fingerprint(provider_cfg: ProviderConfig) -> dict[str, Any]:
    """Capture git commit, dirty status, and src/codepulse content digest for reproducible audits."""
    snap = capture_snapshot(REPO_ROOT)
    return {
        "git_head": snap["git_head"],
        "git_dirty": snap["git_dirty"],
        "src_codepulse_dirty": snap["src_codepulse_dirty"],
        "src_codepulse_sha256": snap["src_codepulse_sha256"],
        "provider_name": provider_cfg.name,
        "model": provider_cfg.model,
        "harness_profile": "slim",
        "tool_loading": "full",
    }
