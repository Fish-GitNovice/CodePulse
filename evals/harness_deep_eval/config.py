"""Fixed configuration, provider wiring, and integrity fingerprinting for the 5-direction deep harness eval."""
from __future__ import annotations

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

from codepulse.config import ProviderConfig, load_effective
from codepulse.llm import new_provider
from codepulse.reasoning import background_config, with_reasoning_level

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = Path(__file__).resolve().parent
DATA_DIR = EVAL_DIR / "data"
RUNS_DIR = EVAL_DIR / "runs"

# Pinned GLM-5.3-Flash provider from user's ~/.codepulse/config.yaml
# (api.scnet.cn-2 verified 20/20 concurrent ok with 0 errors; zhipu hits 429 above 4 concurrent).
TARGET_PROVIDER_NAME = "api.scnet.cn-2"
TARGET_MODEL_ID = "GLM-5.3-Flash"

DIRECTIONS: tuple[str, ...] = (
    "T1_long_horizon",
    "T2_state_management",
    "T3_tool_comprehension",
    "T4_ux_consistency",
    "T5_completion_truthfulness",
)

DIRECTION_LABELS: dict[str, str] = {
    "T1_long_horizon": "一、长任务目标保持",
    "T2_state_management": "二、任务进度与状态管理",
    "T3_tool_comprehension": "三、工具结果理解与决策",
    "T4_ux_consistency": "四、用户体验一致性",
    "T5_completion_truthfulness": "五、任务完成真实性",
}

ATTRIBUTION_CATEGORIES: tuple[str, ...] = (
    "model_capability",
    "harness_architecture",
    "state_management",
    "tool_issue",
)

ATTRIBUTION_LABELS: dict[str, str] = {
    "model_capability": "模型能力问题",
    "harness_architecture": "Harness 架构问题",
    "state_management": "状态管理问题",
    "tool_issue": "工具问题",
}

_CACHED_EFFECTIVE_CFG: Any = None


def load_target_provider_config(
    provider_name: str = TARGET_PROVIDER_NAME,
    *,
    timeout: float = 120.0,
    max_retries: int = 3,
    context_window: int | None = None,
) -> ProviderConfig:
    global _CACHED_EFFECTIVE_CFG
    if _CACHED_EFFECTIVE_CFG is None:
        _CACHED_EFFECTIVE_CFG = load_effective(REPO_ROOT)
    cfg = _CACHED_EFFECTIVE_CFG
    matched = [p for p in cfg.providers if p.name == provider_name]
    if not matched:
        avail = [f"{p.name}({p.model})" for p in cfg.providers]
        raise RuntimeError(f"Provider {provider_name!r} not found. Available: {avail}")
    base = with_reasoning_level(matched[0], "low")
    return replace(
        base,
        timeout=timeout,
        max_retries=max_retries,
        context_window=context_window if context_window is not None else (base.context_window or 128_000),
        capabilities=frozenset({"tool_use", "streaming"}),
    )


def build_target_provider(
    provider_name: str = TARGET_PROVIDER_NAME,
    *,
    timeout: float = 120.0,
    max_retries: int = 3,
    context_window: int | None = None,
):
    pcfg = load_target_provider_config(
        provider_name,
        timeout=timeout,
        max_retries=max_retries,
        context_window=context_window,
    )
    return new_provider(pcfg), pcfg


def build_background_provider(target_cfg: ProviderConfig, *, max_output_tokens: int = 4096):
    """Build real background provider (for reply_review / reply_calibration / compaction summary)."""
    bg_cfg = replace(
        background_config(target_cfg, max_output_tokens=max_output_tokens),
        timeout=45.0,
        max_retries=1,
    )
    return new_provider(bg_cfg)


def capture_harness_fingerprint() -> dict[str, Any]:
    """Record git HEAD and SHA-256 of all src/codepulse sources to verify zero core edits."""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True
        ).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--", "src/codepulse"], cwd=str(REPO_ROOT), text=True
        ).strip()
    except Exception:
        commit, dirty = "unknown", ""
    h = hashlib.sha256()
    src_root = REPO_ROOT / "src" / "codepulse"
    for p in sorted(src_root.rglob("*.py")):
        h.update(p.relative_to(REPO_ROOT).as_posix().encode("utf-8"))
        h.update(p.read_bytes())
    for p in sorted((src_root / "prompt" / "text").glob("*")):
        h.update(p.relative_to(REPO_ROOT).as_posix().encode("utf-8"))
        h.update(p.read_bytes())
    return {
        "git_head": commit,
        "src_codepulse_dirty": bool(dirty),
        "src_codepulse_sha256": h.hexdigest()[:16],
        "harness_profile": "slim",
        "tool_loading": "adaptive",
        "reasoning_level": "low",
        "target_provider": TARGET_PROVIDER_NAME,
        "target_model": TARGET_MODEL_ID,
    }


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
