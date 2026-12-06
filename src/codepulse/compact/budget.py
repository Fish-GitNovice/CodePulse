"""Shared context limits for request preparation and the usage meter."""

from .const import (
    DEFAULT_OUTPUT_RESERVE,
    MANUAL_SAFETY_MARGIN,
    STAGE_TOKEN_RESERVE,
)


def safety_margin(window_tokens: int) -> int:
    return min(MANUAL_SAFETY_MARGIN, max(128, int(window_tokens) // 20))


def stage_reserve(window_tokens: int) -> int:
    """Reserve bounded headroom so the next tool/reasoning stage can complete safely."""
    window = max(1, int(window_tokens))
    return min(STAGE_TOKEN_RESERVE, max(128, window * 3 // 10))


def input_limit(window_tokens: int, output_tokens: int = 0) -> int:
    """Reserve generation space, safety margin and next-stage headroom before input."""
    window = max(1, int(window_tokens))
    out = max(0, int(output_tokens))
    return max(0, window - out - safety_margin(window) - stage_reserve(window))


def compaction_threshold(window_tokens: int, output_tokens: int | None = None) -> int:
    """Unified dynamic trigger threshold; no fixed 87.5% cap."""
    window = max(1, int(window_tokens))
    out = min(DEFAULT_OUTPUT_RESERVE, window // 4) if output_tokens is None else max(0, int(output_tokens))
    return input_limit(window, out)
