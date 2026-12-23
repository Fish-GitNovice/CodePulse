"""Token labels shared by model settings and context meters."""

from __future__ import annotations


def compact_count(value: int) -> str:
    """Decimal units for display only. Keep the original integer for budgets."""
    n = max(0, int(value))
    if n < 1_000:
        return str(n)
    if n < 999_950:
        return f"{n / 1_000:.1f}K".replace(".0K", "K")
    # Preserve the difference between e.g. 1,000,000 and 1,048,576.
    return f"{n / 1_000_000:.3f}".rstrip("0").rstrip(".") + "M"
