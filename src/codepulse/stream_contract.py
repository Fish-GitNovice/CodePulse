"""Compatibility facade for the immutable stream reducer in :mod:`codepulse.stream.reduce`."""
from __future__ import annotations

from .stream.reduce import (
    Block,
    BlockKind,
    State,
    StreamError,
    _reduce,
    _reduce_legacy,
    initialState,
    reduce,
)

__all__ = [
    'Block',
    'BlockKind',
    'State',
    'StreamError',
    '_reduce',
    '_reduce_legacy',
    'initialState',
    'reduce',
]
