"""Catch-up reveal, without clocks, DOM or fixed per-character delays."""
import math


def advance(shown: int, total: int) -> int:
    backlog = max(0, total-shown)
    return min(total, shown+max(1, math.ceil(backlog/8))) if backlog else shown
