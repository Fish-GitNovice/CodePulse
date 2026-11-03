"""Shared context limits for request preparation and the usage meter."""

from .const import (
    AUTO_COMPACT_MIN_WINDOW, AUTO_COMPACT_TOKEN_LIMIT,
    AUTO_SAFETY_MARGIN, MANUAL_SAFETY_MARGIN, SUMMARY_OUTPUT_RESERVE,
)


def safety_margin(window_tokens: int) -> int:
    return min(MANUAL_SAFETY_MARGIN, max(128, int(window_tokens) // 20))


def compaction_threshold(window_tokens: int) -> int:
    window = max(1, int(window_tokens))
    if window >= AUTO_COMPACT_MIN_WINDOW:
        # Preserve the established 175K / 200K headroom without capping
        # larger models at 175K. Integer arithmetic keeps meter and runtime
        # boundaries identical, including non-round model window sizes.
        return window * AUTO_COMPACT_TOKEN_LIMIT // AUTO_COMPACT_MIN_WINDOW
    return max(window // 2, window - SUMMARY_OUTPUT_RESERVE - AUTO_SAFETY_MARGIN)


def input_limit(window_tokens: int, output_tokens: int = 0) -> int:
    """Reserve both generation space and safety before accepting more input."""
    window = max(1, int(window_tokens))
    return max(0, min(compaction_threshold(window),
                      window - max(0, int(output_tokens)) - safety_margin(window)))
