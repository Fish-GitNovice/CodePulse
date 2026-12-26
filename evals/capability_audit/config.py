"""Fixed experimental configuration, provider wiring, and cost accounting."""
from __future__ import annotations

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from codepulse.config import ProviderConfig, load_effective
from codepulse.llm import new_provider

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDIT_DIR = Path(__file__).resolve().parent
DATA_DIR = AUDIT_DIR / "data"
RUNS_DIR = AUDIT_DIR / "runs"

# Fixed experimental parameters (identical across baseline and A/B arms).
TARGET_PROVIDER_NAME = "dashscope-2-2"
TARGET_MODEL_ID = "deepseek-v4.1-flash-1214"

# Dual-model independent judges (heterogeneous from DeepSeek target):
# Primary (fast, covers 100% of runs): Moonshot Kimi-K3 (~3.7s/req)
# Secondary (cross-check calibration): SCNet GLM-5.3-Flash (with Event backup)
PRIMARY_JUDGE_SPEC = ("config", "moonshot")                      # kimi-k3
FALLBACK_JUDGE_PRIMARY_SPEC = ("config", "api.scnet.cn-2")       # GLM-5.3-Flash
FALLBACK_JUDGE_PRIMARY_SPEC_2 = ("config", "api.scnet.cn-2-2")   # GLM-5.3-Flash-Event
SECONDARY_JUDGE_SPEC = ("config", "api.scnet.cn-2")              # GLM-5.3-Flash
FALLBACK_JUDGE_SECONDARY_SPEC = ("config", "api.scnet.cn-2-2")   # GLM-5.3-Flash-Event

# Reference pricing (USD per 1M tokens, approximate DashScope/reference estimates when applicable)
MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "deepseek-v4.1-flash-1214": {"prompt": 0.28, "cache_read": 0.028, "completion": 1.12},
    "raccoon/sn-deepseek-v4-1-flash-1214": {"prompt": 0.30, "cache_read": 0.006, "completion": 1.20},
    "opencode-go/hy4-flash-free": {"prompt": 0.0, "cache_read": 0.0, "completion": 0.0},
    "opencode-go/mimo-v2.6-flash-free": {"prompt": 0.0, "cache_read": 0.0, "completion": 0.0},
    "GLM-5.3-Flash": {"prompt": 0.12, "cache_read": 0.03, "completion": 0.42},
    "Kimi-K3.1-Pro": {"prompt": 2.00, "cache_read": 0.20, "completion": 10.00},
}

DIMENSIONS: tuple[str, ...] = (
    "D1_intent_following",
    "D2_answer_quality",
    "D3_tool_use",
    "D4_factuality_hallucination",
    "D5_memory_context",
    "D6_self_correction",
)

DIMENSION_LABELS: dict[str, str] = {
    "D1_intent_following": "一、用户意图理解与指令遵循",
    "D2_answer_quality": "二、回答质量与用户满意度",
    "D3_tool_use": "三、工具调用决策与使用质量",
    "D4_factuality_hallucination": "四、事实可靠性与幻觉检测",
    "D5_memory_context": "五、记忆与上下文管理",
    "D6_self_correction": "六、自我纠错与策略调整",
}


def load_magpie_connection() -> tuple[str, str]:
    """Read local Magpie base_url and api_key from ~/.codepulse/config.yaml without logging secrets."""
    cfg_path = Path.home() / ".codepulse" / "config.yaml"
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    for item in raw.get("providers", []):
        if item.get("name") == "magpie":
            return str(item["base_url"]), str(item["api_key"])
    raise RuntimeError("未在 ~/.codepulse/config.yaml 中找到 magpie provider 配置")


_CACHED_EFFECTIVE_CFG: Any = None


def build_config_provider(
    provider_name: str,
    *,
    timeout: float = 120.0,
    max_retries: int = 2,
    max_output_tokens: int = 8192,
    context_window: int = 128_000,
    temperature: float | None = None,
):
    """Instantiate a provider directly from user's configured ~/.codepulse/config.yaml."""
    global _CACHED_EFFECTIVE_CFG
    if _CACHED_EFFECTIVE_CFG is None:
        _CACHED_EFFECTIVE_CFG = load_effective(REPO_ROOT)
    cfg = _CACHED_EFFECTIVE_CFG
    matched = [p for p in cfg.providers if p.name == provider_name]
    if not matched:
        raise RuntimeError(f"未找到已配置 provider: {provider_name}")
    base = matched[0]
    pcfg = replace(
        base,
        timeout=timeout,
        max_retries=max_retries,
        max_output_tokens=max_output_tokens,
        context_window=base.context_window or context_window,
        capabilities=frozenset({"tool_use", "streaming"}),
        temperature=temperature if temperature is not None else base.temperature,
    )
    return new_provider(pcfg), f"{pcfg.name}/{pcfg.model}"


def build_magpie_provider(
    model_id: str,
    *,
    timeout: float = 90.0,
    max_retries: int = 1,
    max_output_tokens: int = 4096,
    context_window: int = 200_000,
    temperature: float | None = None,
    name: str = "magpie",
):
    base_url, api_key = load_magpie_connection()
    pcfg = ProviderConfig(
        name=name,
        protocol="openai-compat",
        base_url=base_url,
        api_key=api_key,
        model=model_id,
        timeout=timeout,
        max_retries=max_retries,
        capabilities=frozenset({"tool_use", "streaming"}),
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        temperature=temperature,
    )
    return new_provider(pcfg), f"magpie/{model_id}"


def build_target_provider():
    return build_config_provider(
        TARGET_PROVIDER_NAME,
        timeout=120.0,
        max_retries=2,
        max_output_tokens=8192,
        context_window=131_072,
    )


def build_judge_provider(spec: tuple[str, str]):
    kind, ident = spec
    if kind == "magpie":
        return build_magpie_provider(
            ident,
            timeout=90.0,
            max_retries=1,
            max_output_tokens=4096,
            name=f"judge-{ident}",
        )
    if kind == "config":
        return build_config_provider(
            ident,
            timeout=90.0,
            max_retries=1,
            max_output_tokens=4096,
        )
    raise ValueError(f"Unknown judge spec: {spec}")


def estimate_cost_usd(model_id: str, input_tokens: int, output_tokens: int, cache_read: int = 0) -> float:
    price = MODEL_PRICING_PER_1M.get(model_id)
    if not price:
        return 0.0
    uncached = max(0, input_tokens - cache_read)
    cost = (
        uncached * price["prompt"]
        + cache_read * price["cache_read"]
        + output_tokens * price["completion"]
    ) / 1_000_000.0
    return round(cost, 6)


def capture_harness_fingerprint() -> dict[str, Any]:
    """Record fixed repository commit and src/codepulse content hash for reproducibility."""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True
        ).strip()
    except Exception:
        commit = "unknown"
    h = hashlib.sha256()
    src_root = REPO_ROOT / "src" / "codepulse"
    for p in sorted(src_root.rglob("*.py")):
        rel = p.relative_to(REPO_ROOT).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(p.read_bytes())
    for p in sorted((src_root / "prompt" / "text").glob("*")):
        rel = p.relative_to(REPO_ROOT).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(p.read_bytes())
    return {
        "git_head": commit,
        "src_codepulse_sha256": h.hexdigest()[:16],
        "harness_profile": "slim",
        "tool_loading": "adaptive",
        "target_provider": TARGET_PROVIDER_NAME,
        "target_model": TARGET_MODEL_ID,
        "primary_judge": f"{PRIMARY_JUDGE_SPEC[0]}:{PRIMARY_JUDGE_SPEC[1]}",
        "fallback_primary_judge": f"{FALLBACK_JUDGE_PRIMARY_SPEC[0]}:{FALLBACK_JUDGE_PRIMARY_SPEC[1]}",
        "secondary_judge": f"{SECONDARY_JUDGE_SPEC[0]}:{SECONDARY_JUDGE_SPEC[1]}",
        "fallback_secondary_judge": f"{FALLBACK_JUDGE_SECONDARY_SPEC[0]}:{FALLBACK_JUDGE_SECONDARY_SPEC[1]}",
        "max_iterations": 10,
        "reply_review_enabled": True,
    }
