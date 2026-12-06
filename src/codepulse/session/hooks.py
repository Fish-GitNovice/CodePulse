"""Capture a hook's owner before scheduling asynchronous lifecycle work."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Iterable

from ..hook import DispatchResult


@dataclass(frozen=True)
class HookBinding:
    engine: Any
    runtime: Any

    async def dispatch(self, event: Any, payload: dict[str, Any]) -> DispatchResult:
        if self.engine is None:
            return DispatchResult()
        try:
            result: DispatchResult = await self.engine.dispatch(event, payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).warning("hook dispatch failed", exc_info=True)
            return DispatchResult()
        if result.injected_prompts:
            self.runtime.append_reminders(result.injected_prompts)
        return result

    async def chain(self, steps: Iterable[tuple[Any, dict[str, Any]]]) -> None:
        for event, payload in steps:
            await self.dispatch(event, payload)
