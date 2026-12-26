"""Unified token-level ContextBudgetPlanner for deterministic request budgeting & shedding.

Replaces ad-hoc unbounded reminder accumulation with a single token-level budget
decision before request dispatch:
1. Measures tokens consistently across all request segments (stable system, tools,
   dynamic environment, active skills, deferred tool directory, reminders, history).
2. Enforces a hard ceiling on per-iteration ``reminder`` text (default 2,400 tokens,
   tightened under context pressure) while preserving balanced ``<system-reminder>``
   envelopes and high-priority leading alerts.
3. Under tight headroom, deterministically trims lower-priority optional segments
   (optional reminders -> deferred tool directory -> flags ``recommend_compact``)
   before the caller risks hitting ``ContextCompactionError``.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any

REMINDER_MAX_TOKENS = 2_400
REMINDER_PRESSURE_TOKENS = 1_000
TOOL_DIR_PRESSURE_TOKENS = 1_200
SAFETY_MARGIN_TOKENS = 2_048

_REMINDER_BLOCK_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _estimate_tokens(text: str, tokenizer: Any = None) -> int:
    if not text:
        return 0
    if callable(tokenizer):
        try:
            measured = int(tokenizer(text))
            if measured >= 0:
                return measured
        except Exception:
            pass
    # Conservative UTF-8 byte-based estimate matching compact/token.py fallback (~3 bytes/token).
    return max(1, math.ceil(len(text.encode("utf-8")) / 3))


def _trim_text_to_tokens(text: str, max_tokens: int, notice: str, tokenizer: Any = None) -> str:
    if max_tokens <= 0:
        return ""
    if _estimate_tokens(text, tokenizer) <= max_tokens:
        return text
    notice_tokens = _estimate_tokens(notice, tokenizer)
    target = max(16, max_tokens - notice_tokens)
    raw = text.encode("utf-8")
    # Binary search on byte prefix so UTF-8 boundaries and tokenizer counts remain exact.
    lo, hi = 0, len(raw)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = raw[:mid].decode("utf-8", errors="ignore")
        if _estimate_tokens(candidate, tokenizer) <= target:
            lo = mid
        else:
            hi = mid - 1
    clipped = raw[:lo].decode("utf-8", errors="ignore").rstrip()
    return f"{clipped}\n{notice}" if clipped else notice


def bound_reminder_text(reminder: str, *, max_tokens: int = REMINDER_MAX_TOKENS, tokenizer: Any = None) -> tuple[str, bool]:
    """Bound per-iteration reminder text to ``max_tokens`` while preserving balanced tags."""
    if not reminder or _estimate_tokens(reminder, tokenizer) <= max_tokens:
        return reminder, False
    blocks = _REMINDER_BLOCK_RE.findall(reminder)
    if blocks:
        kept: list[str] = []
        used = 0
        omitted = 0
        reserve_notice = _estimate_tokens(
            "<system-reminder>\n[部分较长提醒已按上下文预算裁剪]\n</system-reminder>",
            tokenizer,
        )
        budget = max(64, max_tokens - reserve_notice)
        for block in blocks:
            cost = _estimate_tokens(block, tokenizer)
            if used + cost <= budget:
                kept.append(block)
                used += cost
            elif not kept:
                inner = block[len("<system-reminder>"):-len("</system-reminder>")].strip()
                trimmed_inner = _trim_text_to_tokens(
                    inner,
                    max(32, budget - 16),
                    "[提醒超预算已截断]",
                    tokenizer,
                )
                kept.append(f"<system-reminder>\n{trimmed_inner}\n</system-reminder>")
                used = budget
                omitted += 1
            else:
                omitted += 1
        if omitted:
            kept.append(
                f"<system-reminder>\n[已按上下文预算省略 {omitted} 条次要提醒，聚焦当前核心目标与验证。]\n</system-reminder>"
            )
        return "\n".join(kept), True
    return _trim_text_to_tokens(reminder, max_tokens, "[提醒超上下文预算已截断]", tokenizer), True


@dataclass(frozen=True)
class BudgetPlan:
    reminder: str
    tool_directory: str
    by_segment: dict[str, int]
    total_tokens: int
    input_limit: int
    headroom: int
    shed_actions: tuple[str, ...]
    recommend_compact: bool


def plan_request_budget(
    *,
    context_window: int,
    output_reserve: int,
    stable_system: str,
    tool_tokens: int,
    env_text: str,
    active_skills_text: str = "",
    tool_directory: str = "",
    reminder_text: str = "",
    history_tokens: int = 0,
    tokenizer: Any = None,
) -> BudgetPlan:
    """Compute a unified token-level request budget and deterministically shed optional tail overflow."""
    window = max(4_096, int(context_window or 128_000))
    reserve = max(512, min(window // 2, int(output_reserve or 4_096)))
    limit = max(1_024, window - reserve - SAFETY_MARGIN_TOKENS)

    stable_tok = _estimate_tokens(stable_system, tokenizer)
    env_tok = _estimate_tokens(env_text, tokenizer)
    skills_tok = _estimate_tokens(active_skills_text, tokenizer)
    dir_tok = _estimate_tokens(tool_directory, tokenizer)
    shed: list[str] = []

    # Step 1: Always enforce the hard ceiling on unbounded per-iteration reminders.
    bounded_reminder, trimmed = bound_reminder_text(reminder_text, max_tokens=REMINDER_MAX_TOKENS, tokenizer=tokenizer)
    if trimmed:
        shed.append("reminder_cap")
    rem_tok = _estimate_tokens(bounded_reminder, tokenizer)

    def _total() -> int:
        return stable_tok + max(0, int(tool_tokens)) + env_tok + skills_tok + dir_tok + rem_tok + max(0, int(history_tokens))

    # Step 2: Under tight headroom, tighten reminders first.
    if _total() > limit and rem_tok > REMINDER_PRESSURE_TOKENS:
        bounded_reminder, trimmed2 = bound_reminder_text(
            bounded_reminder, max_tokens=REMINDER_PRESSURE_TOKENS, tokenizer=tokenizer
        )
        if trimmed2:
            shed.append("reminder_pressure_trim")
            rem_tok = _estimate_tokens(bounded_reminder, tokenizer)

    # Step 3: Next trim deferred tool directory tail while keeping discover_tools usable.
    bounded_dir = tool_directory
    if _total() > limit and dir_tok > TOOL_DIR_PRESSURE_TOKENS:
        bounded_dir = _trim_text_to_tokens(
            tool_directory,
            TOOL_DIR_PRESSURE_TOKENS,
            "[工具目录已按上下文预算压缩，请使用 discover_tools(query=...) 检索所需工具。]",
            tokenizer,
        )
        dir_tok = _estimate_tokens(bounded_dir, tokenizer)
        shed.append("tool_directory_trim")

    total = _total()
    headroom = limit - total
    recommend_compact = total >= limit
    if recommend_compact:
        shed.append("recommend_compact")

    return BudgetPlan(
        reminder=bounded_reminder,
        tool_directory=bounded_dir,
        by_segment={
            "stable_system": stable_tok,
            "tools": max(0, int(tool_tokens)),
            "environment": env_tok,
            "active_skills": skills_tok,
            "tool_directory": dir_tok,
            "reminder": rem_tok,
            "history": max(0, int(history_tokens)),
        },
        total_tokens=total,
        input_limit=limit,
        headroom=headroom,
        shed_actions=tuple(shed),
        recommend_compact=recommend_compact,
    )


__all__ = [
    "BudgetPlan",
    "REMINDER_MAX_TOKENS",
    "REMINDER_PRESSURE_TOKENS",
    "TOOL_DIR_PRESSURE_TOKENS",
    "bound_reminder_text",
    "plan_request_budget",
]
