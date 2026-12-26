"""Shared context limits and unified pressure states for request preparation and usage meters."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .const import (
    CHARS_PER_TOKEN,
    DEFAULT_OUTPUT_RESERVE,
    MANUAL_SAFETY_MARGIN,
    MESSAGE_RESULT_CHARS,
    SINGLE_RESULT_CHARS,
    STAGE_TOKEN_RESERVE,
)

ContextPressureLevel = Literal["normal", "elevated", "warning", "threshold", "overflow"]


@dataclass(frozen=True)
class ContextPressure:
    """Single source of truth for context-window occupancy and overflow status."""

    used: int
    window_tokens: int
    threshold: int
    overflow_tokens: int
    raw_ratio: float
    clamped_ratio: float
    level: ContextPressureLevel

    @property
    def is_overflow(self) -> bool:
        return self.level == "overflow"

    @property
    def is_over_threshold(self) -> bool:
        return self.is_overflow or (self.threshold > 0 and self.used >= self.threshold)


def evaluate_context_pressure(
    used: int,
    window_tokens: int,
    threshold: int = 0,
) -> ContextPressure:
    """Classify context occupancy consistently across Desktop ring, popup, and TUI."""
    used_val = max(0, int(used or 0))
    window_val = max(0, int(window_tokens or 0))
    thresh_val = max(0, int(threshold or 0))
    if window_val <= 0:
        return ContextPressure(
            used=used_val,
            window_tokens=0,
            threshold=thresh_val,
            overflow_tokens=0,
            raw_ratio=0.0,
            clamped_ratio=0.0,
            level="normal",
        )
    raw_ratio = used_val / window_val
    clamped_ratio = min(1.0, raw_ratio)
    overflow_tokens = max(0, used_val - window_val)
    if used_val > window_val:
        level: ContextPressureLevel = "overflow"
    elif (thresh_val > 0 and used_val >= thresh_val) or raw_ratio >= 0.95:
        level = "threshold"
    elif raw_ratio >= 0.75 or (thresh_val > 0 and used_val >= thresh_val * 0.8):
        level = "warning"
    elif raw_ratio >= 0.50:
        level = "elevated"
    else:
        level = "normal"
    return ContextPressure(
        used=used_val,
        window_tokens=window_val,
        threshold=thresh_val,
        overflow_tokens=overflow_tokens,
        raw_ratio=raw_ratio,
        clamped_ratio=clamped_ratio,
        level=level,
    )


def safety_margin(window_tokens: int) -> int:
    return min(MANUAL_SAFETY_MARGIN, max(128, int(window_tokens) // 20))


def stage_reserve(window_tokens: int) -> int:
    """Reserve bounded headroom so the next tool/reasoning stage can complete safely."""
    window = max(1, int(window_tokens))
    return min(STAGE_TOKEN_RESERVE, max(128, window * 3 // 10))


def input_limit(window_tokens: int, output_tokens: int = 0) -> int:
    """Reserve generation space, safety margin and next-stage headroom before input."""
    from ..harness_profile import is_slim

    window = max(1, int(window_tokens))
    out = max(0, int(output_tokens))
    safety = safety_margin(window)
    stage = stage_reserve(window)
    if is_slim() and out > DEFAULT_OUTPUT_RESERVE:
        # High-output reasoning defaults already provide spare headroom; avoid
        # double-reserving full stage_reserve (including narrow <64K windows)
        # while strictly preserving input + out + safety <= window.
        stage = max(0, stage - (out - DEFAULT_OUTPUT_RESERVE))
    return max(0, window - out - safety - stage)


def compaction_threshold(window_tokens: int, output_tokens: int | None = None) -> int:
    """Unified dynamic trigger threshold; no fixed 87.5% cap."""
    window = max(1, int(window_tokens))
    out = min(DEFAULT_OUTPUT_RESERVE, window // 4) if output_tokens is None else max(0, int(output_tokens))
    return input_limit(window, out)


def adaptive_result_limits(window_tokens: int) -> tuple[int, int]:
    """Scale Layer-1 spill thresholds with context window to avoid single-turn overflow on <=32K/64K models.

    Large windows (>=128K) keep the 64K single-result default so prompt-cache prefixes stay stable.
    Smaller windows tighten single/message limits proportionally (e.g. 32K -> 16.8K / 28K chars)
    so medium reads (~35KB) spill cleanly to disk instead of exhausting the window before Layer-2
    compaction has any earlier history to summarize.
    """
    raw = int(window_tokens or 0)
    if raw <= 0:
        return SINGLE_RESULT_CHARS, MESSAGE_RESULT_CHARS
    window = max(4_096, raw)
    window_chars = int(window * CHARS_PER_TOKEN)
    single = min(SINGLE_RESULT_CHARS, max(6_000, int(window_chars * 0.15)))
    message = min(MESSAGE_RESULT_CHARS, max(single + 2_000, int(window_chars * 0.25)))
    return single, message
