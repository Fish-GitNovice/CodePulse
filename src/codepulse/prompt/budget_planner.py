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

_REMINDER_BLOCK_RE = re.compile(r"<system-reminder(?:\s[^>\n]*)?>.*?</system-reminder>", re.S)
_REMINDER_OPEN_TAG_RE = re.compile(r"^<system-reminder(?:\s[^>\n]*)?>", re.S)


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
    if notice_tokens >= max_tokens:
        notice = ""
    target = max(0, max_tokens - _estimate_tokens("\n" + notice, tokenizer)) if notice else max_tokens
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
    return f"{clipped}\n{notice}" if clipped and notice else clipped or notice


def bound_reminder_text(reminder: str, *, max_tokens: int = REMINDER_MAX_TOKENS, tokenizer: Any = None) -> tuple[str, bool]:
    """Bound per-iteration reminder text to ``max_tokens`` while preserving balanced tags."""
    if not reminder or _estimate_tokens(reminder, tokenizer) <= max_tokens:
        return reminder, False
    # A raw output contract can sit before, after, or between reminder blocks.
    # Reserve space for it first, even when many smaller reminders would fit.
    blocks = _REMINDER_BLOCK_RE.findall(reminder)
    raw = _REMINDER_BLOCK_RE.sub("\n", reminder).strip()
    kept = [_trim_text_to_tokens(raw, max_tokens, "[提醒超上下文预算已截断]", tokenizer)] if raw else []
    if not blocks:
        return "\n".join(kept), True
    priority = re.compile(r"输出契约|用户原始目标|原始任务|当前核心目标|用户补充|累积生效约束|output contract", re.I)
    # Keep smaller instructions ahead of an oversized workflow block so
    # clipping a single block cannot starve every subsequent constraint.
    blocks.sort(key=lambda block: (not priority.search(block), _estimate_tokens(block, tokenizer) > max_tokens // 2))
    closing = "\n</system-reminder>"
    for block in blocks:
        prefix = "\n".join(kept) + ("\n" if kept else "")
        if _estimate_tokens(prefix + block, tokenizer) <= max_tokens:
            kept.append(block)
            continue
        open_match = _REMINDER_OPEN_TAG_RE.match(block)
        open_tag = open_match.group(0) if open_match is not None else "<system-reminder>"
        opening = f"{open_tag}\n"
        budget = max_tokens - _estimate_tokens(prefix + opening + closing, tokenizer) - 1
        if budget > 0:
            inner = block[len(open_tag):-len("</system-reminder>")].strip()
            clipped = _trim_text_to_tokens(inner, budget, "[提醒超预算已截断]", tokenizer)
            if clipped and _estimate_tokens(prefix + opening + clipped + closing, tokenizer) <= max_tokens:
                kept.append(opening + clipped + closing)
        break
    return "\n".join(kept), True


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
