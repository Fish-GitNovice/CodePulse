"""Shared provenance, snapshot locking, reference pricing, and judge-hygiene helpers for evals.

All evaluation suites should import from this module so that:
  1. Every formal run records ``git_head``, ``src_codepulse_sha256``, and ``src_codepulse_dirty``,
     and refuses dirty ``src/codepulse/`` trees unless explicitly overridden (``--allow-dirty``).
  2. Reference USD cost estimates use ONE consistent pricing table across all suites and are
     explicitly labeled as estimates (never billed invoice figures).
  3. Judge model selection excludes ``zhipu/glm-5.3-flash`` (measured 94.6% exact-100 inflation
     and 61.5% length-exhaustion failure rate at ``max_output_tokens=4096``), sets an adequate
     output token budget (``>= 8192``), and injects an explicit current calendar anchor so judges
     do not miscompute relative weekdays/dates.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import subprocess
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

# Minimum output token budget recommended for reasoning-capable independent judges.
RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS = 8192

# Judges excluded from default primary/fallback selection due to measured bias/truncation.
EXCLUDED_JUDGE_KEYS: frozenset[tuple[str, str]] = frozenset({
    ("zhipu", "glm-5.3-flash"),
})

# Unified reference pricing table (USD per 1M tokens) — APPROXIMATE ESTIMATES ONLY.
# Actual vendor billing invoices are NOT available in this repo and remain unverified.
# Note: src/codepulse/usage_stats.py separately tracks official DeepSeek API peak/off-peak
# USD tariffs for deepseek-v4.1-flash-1214 (peak: 0.30/1.20/0.006; off-peak: 0.15/0.60/0.003).
# For cross-suite comparability in evals, we unify on a single fixed reference tariff below.
UNIFIED_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "deepseek-v4.1-flash-1214": {"prompt": 0.28, "cache_read": 0.028, "completion": 1.12},
    "deepseek-v4.1-flash-1017": {"prompt": 0.28, "cache_read": 0.028, "completion": 1.12},
    "raccoon/sn-deepseek-v4-1-flash-1214": {"prompt": 0.30, "cache_read": 0.006, "completion": 1.20},
    "opencode-go/hy4-flash-free": {"prompt": 0.0, "cache_read": 0.0, "completion": 0.0},
    "opencode-go/mimo-v2.6-flash-free": {"prompt": 0.0, "cache_read": 0.0, "completion": 0.0},
    "glm-5.3-flash": {"prompt": 0.12, "cache_read": 0.03, "completion": 0.42},
    "GLM-5.3-Flash": {"prompt": 0.12, "cache_read": 0.03, "completion": 0.42},
    "kimi-k3": {"prompt": 0.60, "cache_read": 0.15, "completion": 2.50},
    "Kimi-K3.1-Pro": {"prompt": 2.00, "cache_read": 0.20, "completion": 10.00},
}

PRICING_BASIS_NOTE = (
    "统一估算参考单价（非真实账单，单位 USD/1M tokens；实际厂商账单未核验）。"
    "deepseek-v4.1-flash-1214 统一按 prompt=0.28 / cache_read=0.028 / completion=1.12 估算。"
)


def estimate_reference_cost_usd(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
) -> float:
    """Estimate reference USD cost using UNIFIED_PRICING_PER_1M (returns 0.0 if model unlisted)."""
    price = UNIFIED_PRICING_PER_1M.get(model_id) or UNIFIED_PRICING_PER_1M.get((model_id or "").lower())
    if not price:
        return 0.0
    uncached = max(0, int(input_tokens) - int(cache_read))
    cost = (
        uncached * price["prompt"]
        + max(0, int(cache_read)) * price["cache_read"]
        + max(0, int(output_tokens)) * price["completion"]
    ) / 1_000_000.0
    return round(cost, 6)


def compute_src_codepulse_sha256(repo_root: Path = REPO_ROOT) -> str:
    """Compute canonical 16-hex SHA-256 over all src/codepulse/*.py and prompt/text/* files."""
    h = hashlib.sha256()
    src_root = repo_root / "src" / "codepulse"
    for p in sorted(src_root.rglob("*.py")):
        h.update(p.relative_to(repo_root).as_posix().encode("utf-8"))
        h.update(p.read_bytes())
    prompt_dir = src_root / "prompt" / "text"
    if prompt_dir.is_dir():
        for p in sorted(prompt_dir.glob("*")):
            if p.is_file():
                h.update(p.relative_to(repo_root).as_posix().encode("utf-8"))
                h.update(p.read_bytes())
    return h.hexdigest()[:16]


def capture_snapshot(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Capture git HEAD, dirty status, and src/codepulse content fingerprint."""
    try:
        git_head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_root), text=True
        ).strip()
    except Exception:
        git_head = "unknown"
    try:
        git_dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain", "--", "src/codepulse"],
                cwd=str(repo_root),
                text=True,
            ).strip()
        )
    except Exception:
        git_dirty = True
    try:
        repo_dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"],
                cwd=str(repo_root),
                text=True,
            ).strip()
        )
    except Exception:
        repo_dirty = True
    return {
        "git_head": git_head,
        "git_dirty": git_dirty,
        "src_codepulse_dirty": git_dirty,
        "repo_dirty": repo_dirty,
        "src_codepulse_sha256": compute_src_codepulse_sha256(repo_root),
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def enforce_clean_snapshot(
    snapshot: dict[str, Any],
    *,
    allow_dirty: bool = False,
    label: str = "eval",
) -> None:
    """Reject formal runs against a dirty src/codepulse tree unless explicitly allowed."""
    if snapshot.get("src_codepulse_dirty") and not allow_dirty:
        raise RuntimeError(
            f"[{label}] 检测到 src/codepulse/ 存在未提交改动（sha256={snapshot.get('src_codepulse_sha256')}），"
            "已拒绝归入正式评测结果。请先提交/锁定代码快照，或显式传入 --allow-dirty 用于开发调试。"
        )


def is_excluded_judge(provider_name: str, model_id: str) -> bool:
    """Return True if (provider_name, model_id) is excluded from default judge selection."""
    return ((provider_name or "").strip().lower(), (model_id or "").strip().lower()) in EXCLUDED_JUDGE_KEYS


def calendar_anchor(reference_iso: str | None = None, *, days_ahead: int = 14) -> dict[str, Any]:
    """Build an explicit local (CST UTC+8) calendar lookup so judges do not miscompute weekdays."""
    cst = timezone(timedelta(hours=8))
    if reference_iso:
        raw = reference_iso.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=cst)
            else:
                dt = dt.astimezone(cst)
        except ValueError:
            dt = datetime.now(cst)
    else:
        dt = datetime.now(cst)
    weekday_zh = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
    upcoming = []
    for offset in range(days_ahead + 1):
        d = (dt + timedelta(days=offset)).date()
        upcoming.append(f"{d.isoformat()}={weekday_zh[d.weekday()]}")
    return {
        "anchor_date": dt.date().isoformat(),
        "anchor_weekday": weekday_zh[dt.weekday()],
        "timezone": "UTC+08:00",
        "calendar_next_14d": upcoming,
    }
