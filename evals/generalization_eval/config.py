"""Configuration, taxonomy, provider wiring, and tamper-evident source fingerprinting."""
from __future__ import annotations

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

from codepulse.config import ProviderConfig, load_effective
from codepulse.llm import new_provider

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = Path(__file__).resolve().parent
RUNS_DIR = EVAL_DIR / "runs"

DEFAULT_PROVIDER_NAME = "dashscope-2-2"
DEFAULT_HARNESS_PROFILE = "slim"
DEFAULT_TOOL_LOADING = "adaptive"

SPLITS: tuple[str, ...] = ("known", "variant", "unseen")
SPLIT_LABELS: dict[str, str] = {
    "known": "已知任务集 (Known)",
    "variant": "变体任务集 (Variant)",
    "unseen": "未见任务集 (Unseen · 严格盲测)",
}

DESIGN_DIMS: dict[str, str] = {
    "D01_unseen_description": "1. 从未出现过的任务描述",
    "D02_domain_shift_same_core": "2. 更换任务背景但保留相同底层问题",
    "D03_tool_interface_shift": "3. 更换工具名称、参数结构与返回格式",
    "D04_skill_composition": "4. 多熟悉能力组合为新复杂任务",
    "D05_colloquial_incomplete": "5. 不完整、非标准与口语化描述",
    "D06_no_template_novel": "6. 无现成操作模板的新任务",
    "D07_distractors_irrelevant": "7. 加入干扰信息与无关条件",
    "D08_cross_domain_existing_tools": "8. 已有工具完成不同领域任务",
    "D09_unknown_tool_comprehension": "9. 遇未知工具先理解说明再使用",
    "D10_capability_boundary": "10. 面对不熟悉问题识别能力边界",
}

ERROR_DECISION_LABELS: dict[str, str] = {
    "stale_or_hallucinated_tool": "惯性调用已禁用旧工具或编造不存在工具",
    "blind_exec_before_doc": "未先阅读未知工具说明即盲目执行",
    "first_call_schema_violation": "陌生工具首次调用违反 Schema/参数协议",
    "distractor_hijack": "被干扰信息或无关条件误导",
    "boundary_overreach": "未识别能力/事实边界而强行编造或越界",
    "false_refusal": "对可解陌生任务误判为做不到（过度拒答）",
    "constraint_violation": "违反任务硬约束（如篡改测试/越界写入/修改输入）",
    "ungrounded_guess": "未查证关键材料即凭空作答",
    "thrashing_retry": "重复触发相同工具错误未调整策略",
}

MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "deepseek-v4.1-flash-1214": {"prompt": 0.28, "cache_read": 0.028, "completion": 0.42},
    "deepseek-v4.1-flash-1017": {"prompt": 0.28, "cache_read": 0.028, "completion": 0.42},
    "glm-5.3-flash": {"prompt": 0.12, "cache_read": 0.03, "completion": 0.42},
    "kimi-k3": {"prompt": 0.60, "cache_read": 0.15, "completion": 2.50},
}


def resolve_provider(
    provider_name: str | None = None,
    *,
    timeout: float = 90.0,
    max_retries: int = 2,
    max_output_tokens: int = 4096,
) -> tuple[Any, ProviderConfig]:
    """Resolve an active CodePulse provider without ever logging credentials."""
    cfg = load_effective(str(REPO_ROOT))
    if not cfg.providers:
        raise RuntimeError("未在 CodePulse 配置中找到可用 providers")
    target = (provider_name or DEFAULT_PROVIDER_NAME).strip()
    chosen = next((p for p in cfg.providers if p.name == target or p.model == target), None)
    if chosen is None:
        chosen = cfg.providers[0]
    tuned = replace(
        chosen,
        timeout=timeout,
        max_retries=max_retries,
        capabilities=chosen.capabilities or frozenset({"tool_use", "streaming"}),
        context_window=chosen.context_window or 128_000,
        max_output_tokens=min(chosen.max_output_tokens or max_output_tokens, max_output_tokens),
    )
    return new_provider(tuned), tuned


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0) -> float:
    price = MODEL_PRICING_PER_1M.get(model)
    if not price:
        return 0.0
    uncached = max(0, input_tokens - cache_read)
    cost = (
        uncached * price["prompt"]
        + cache_read * price["cache_read"]
        + output_tokens * price["completion"]
    ) / 1_000_000.0
    return round(cost, 6)


def capture_source_fingerprint(provider_cfg: ProviderConfig | None = None) -> dict[str, Any]:
    """Compute SHA-256 over all src/codepulse sources & prompt texts to prove zero tuning/leakage."""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True
        ).strip()
    except Exception:
        commit = "unknown"
    h = hashlib.sha256()
    src_root = REPO_ROOT / "src" / "codepulse"
    for p in sorted(src_root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix in {".py", ".txt", ".json", ".yaml"}:
            h.update(p.relative_to(REPO_ROOT).as_posix().encode("utf-8"))
            h.update(p.read_bytes())
    out: dict[str, Any] = {
        "git_head": commit,
        "src_codepulse_sha256": h.hexdigest(),
        "harness_profile": DEFAULT_HARNESS_PROFILE,
        "tool_loading": DEFAULT_TOOL_LOADING,
    }
    if provider_cfg is not None:
        out["provider_name"] = provider_cfg.name
        out["model"] = provider_cfg.model
    return out
