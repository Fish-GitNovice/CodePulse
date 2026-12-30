"""Shared bounded no-tool streaming helper for auxiliary LLM calls.

Unifies tracing, output bounds, tool-call rejection, timeout enforcement, and
bounded transient retries across compaction, memory extraction, reply review,
and reply calibration.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import TYPE_CHECKING

from . import (
    Provider,
    Request,
    StreamEnd,
    TextDelta,
    ToolCallComplete,
    ToolCallStart,
    stream_request,
)
from .errors import NetworkError, RateLimitError

if TYPE_CHECKING:
    from ..request_trace import TurnTrace


COMPLETE_STOP_REASONS = frozenset({"stop", "end_turn", "stop_sequence"})


def _noop_record(*_args: object, **_kwargs: object) -> None:
    return None


@dataclass(frozen=True)
class AuxiliaryStreamResult:
    """Result of a single bounded auxiliary text completion."""

    text: str
    end: StreamEnd | None
    complete: bool
    record: Callable[..., None]


async def complete_auxiliary_text(
    provider: Provider,
    request: Request,
    *,
    purpose: str,
    trace: TurnTrace | None = None,
    iteration: int = 0,
    timeout: float | None = None,
    max_output_chars: int = 0,
    max_retries: int = 0,
    min_retry_margin: float = 0.5,
    max_retry_delay: float | None = None,
    force_empty_tools: bool = False,
    record_end: bool = True,
    on_attempt_start: Callable[[Callable[..., None], int], None] | None = None,
    on_retry: Callable[[Callable[..., None], float], None] | None = None,
    on_stream_end: Callable[[Callable[..., None], StreamEnd], None] | None = None,
    tool_call_error: Callable[[], Exception] | None = None,
    overflow_error: Callable[[], Exception] | None = None,
) -> AuxiliaryStreamResult:
    """Stream one bounded no-tool auxiliary text completion with tracing and optional retries."""
    from ..request_trace import begin_auxiliary_trace, error_metadata, record_stream_end

    model_name = str(getattr(provider, "model", "") or "")
    provider_name = str(getattr(provider, "name", "") or "")
    started = time.perf_counter()

    async def _run_attempts() -> AuxiliaryStreamResult:
        attempts = max(1, int(max_retries) + 1)
        for attempt in range(attempts):
            record = (
                begin_auxiliary_trace(
                    trace,
                    request,
                    iteration,
                    purpose=purpose,
                    model=model_name,
                    provider=provider_name,
                )
                or _noop_record
            )
            if on_attempt_start is not None:
                on_attempt_start(record, attempt + 1)

            chunks: list[str] = []
            output_length = 0
            end_event: StreamEnd | None = None
            complete = False
            stream = (
                stream_request(provider, request, tools=[])
                if force_empty_tools
                else stream_request(provider, request)
            )
            try:
                async for event in stream:
                    if isinstance(event, TextDelta):
                        chunks.append(event.text)
                        output_length += len(event.text)
                        if max_output_chars > 0 and output_length > max_output_chars:
                            raise (
                                overflow_error()
                                if overflow_error is not None
                                else ValueError(f"{purpose} exceeds output bound")
                            )
                    elif isinstance(event, (ToolCallStart, ToolCallComplete)):
                        raise (
                            tool_call_error()
                            if tool_call_error is not None
                            else ValueError(f"{purpose} cannot call tools")
                        )
                    elif isinstance(event, StreamEnd):
                        end_event = event
                        if record_end and record is not _noop_record:
                            record_stream_end(
                                record,
                                event,
                                purpose=purpose,
                                model=model_name,
                                provider=provider_name,
                            )
                        if on_stream_end is not None:
                            on_stream_end(record, event)
                        complete = event.stop_reason in COMPLETE_STOP_REASONS
                        break
                return AuxiliaryStreamResult("".join(chunks), end_event, complete, record)
            except (NetworkError, RateLimitError) as exc:
                if end_event is None and record is not _noop_record:
                    record(
                        "request_error",
                        **error_metadata(exc),
                        purpose=purpose,
                        model=model_name,
                        provider=provider_name,
                    )
                if attempt + 1 >= attempts:
                    raise
                raw_delay = getattr(exc, "retry_after", None)
                delay = float(raw_delay) if isinstance(raw_delay, (int, float)) and raw_delay > 0 else 0.1
                delay = max(0.1, delay)
                if max_retry_delay is not None:
                    delay = min(delay, max_retry_delay)
                if timeout is not None:
                    remaining = timeout - (time.perf_counter() - started)
                    if remaining < delay + min_retry_margin:
                        raise
                if on_retry is not None:
                    on_retry(record, delay)
                await asyncio.sleep(delay)
            except BaseException as exc:
                if end_event is None and isinstance(exc, Exception) and record is not _noop_record:
                    record(
                        "request_error",
                        **error_metadata(exc),
                        purpose=purpose,
                        model=model_name,
                        provider=provider_name,
                    )
                raise
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
        raise RuntimeError("unreachable auxiliary retry state")

    if timeout is not None and timeout > 0:
        async with asyncio.timeout(timeout):
            return await _run_attempts()
    return await _run_attempts()


__all__ = [
    "AuxiliaryStreamResult",
    "COMPLETE_STOP_REASONS",
    "complete_auxiliary_text",
]
