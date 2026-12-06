"""Headless protocol runtime and JSON-lines daemon bridge for Core Agent.

Frontend clients (Desktop, TUI, CLI, external editors) can consume Core Agent
strictly as a headless event stream without importing PySide6 or Textual.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing
from typing import Any, TextIO

from ..conversation import Conversation
from ..llm import ImageBlock
from .events import ToolEvent
from .protocol import CoreAgentProtocol, TurnEventSink
from .steering import SteerResult
from .types import Event, PlanMode


def _serialize_tool_event(tool: ToolEvent) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tool_id": tool.tool_id,
        "name": tool.name,
        "arguments": dict(tool.arguments),
        "phase": tool.phase.value,
        "execution_status": tool.execution_status,
        "approval_status": tool.approval_status,
    }
    if tool.started_at is not None:
        payload["started_at"] = tool.started_at
    if tool.duration_ms is not None:
        payload["duration_ms"] = tool.duration_ms
    if tool.result is not None:
        payload["result"] = {
            "content": tool.result.content,
            "is_error": tool.result.is_error,
            "code": tool.result.code,
            "truncated": tool.result.truncated,
        }
    return payload


def event_to_dict(event: Event) -> dict[str, Any]:
    """Convert a Core Agent :class:`Event` into a JSON-serializable dictionary."""
    payload: dict[str, Any] = {}
    if event.text:
        payload["text"] = event.text
    if event.thinking:
        payload["thinking"] = event.thinking
    if event.tool is not None:
        payload["tool"] = _serialize_tool_event(event.tool)
    if event.commit:
        payload["commit"] = True
    if event.done:
        payload["done"] = True
    if event.err is not None:
        payload["error"] = {"type": type(event.err).__name__, "message": str(event.err)}
    if event.iteration:
        payload["iteration"] = event.iteration
    if (
        event.input_tokens
        or event.output_tokens
        or event.cache_read
        or event.cache_write
        or event.stop_reason
    ):
        payload["usage"] = {
            "input_tokens": event.input_tokens,
            "output_tokens": event.output_tokens,
            "cache_read": event.cache_read,
            "cache_write": event.cache_write,
            "input_includes_cache": event.input_includes_cache,
            "stop_reason": event.stop_reason,
        }
    if event.reset_text:
        payload["reset_text"] = True
    if event.compact is not None:
        payload["compact"] = {
            "kind": getattr(event.compact, "kind", ""),
            "stage": getattr(event.compact, "stage", ""),
            "before_tokens": getattr(event.compact, "before_tokens", 0),
            "after_tokens": getattr(event.compact, "after_tokens", 0),
            "error": getattr(event.compact, "error", ""),
        }
    if event.notice:
        payload["notice"] = event.notice
        if event.notice_kind:
            payload["notice_kind"] = event.notice_kind
    if event.retry is not None:
        payload["retry"] = {
            "reason": event.retry.reason,
            "attempt": event.retry.attempt,
            "limit": event.retry.limit,
            "retry_at": event.retry.retry_at,
        }
    if event.outcome:
        payload["outcome"] = event.outcome
    if event.stop_reason:
        payload["stop_reason"] = event.stop_reason
    if event.text_done:
        payload["text_done"] = True
    if event.user_message:
        payload["user_message"] = event.user_message
        payload["user_history_index"] = event.user_history_index
        if event.steering_id:
            payload["steering_id"] = event.steering_id
    if event.plan is not None:
        payload["plan_steps"] = len(getattr(event.plan, "steps", ()))
    if event.usage_by_category is not None:
        payload["usage_by_category"] = dict(event.usage_by_category)
    if event.context_used or event.context_size:
        payload["context_used"] = event.context_used
        payload["context_size"] = event.context_size
    return payload


class CoreSessionService:
    """Thin protocol-driven facade decoupling frontends from concrete ``Agent`` internals."""

    def __init__(self, agent: CoreAgentProtocol, conv: Conversation) -> None:
        self.agent = agent
        self.conversation = conv
        self._active_task: asyncio.Task[Any] | None = None

    async def run_turn(
        self,
        mode: PlanMode = PlanMode.NORMAL,
        *,
        sink: TurnEventSink | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Execute a single turn via :class:`CoreAgentProtocol` and optionally notify ``sink``."""
        self._active_task = asyncio.current_task()
        try:
            async with aclosing(self.agent.run(self.conversation, mode)) as stream:
                async for event in stream:
                    if sink is not None:
                        sink(event)
                    yield event
        finally:
            self._active_task = None

    async def stream_json_events(
        self,
        mode: PlanMode = PlanMode.NORMAL,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Yield normalized JSON-serializable event payloads for the active turn."""
        async for event in self.run_turn(mode):
            data = event_to_dict(event)
            if data:
                yield data

    def steer(
        self,
        text: str,
        *,
        images: Sequence[ImageBlock] = (),
        attachment_context: str = "",
    ) -> SteerResult:
        """Forward user steering input to the underlying headless agent."""
        return self.agent.steer(text, images=images, attachment_context=attachment_context)

    def unsteer(self, identity: str) -> bool:
        """Withdraw a buffered steering entry before the agent consumes it."""
        return self.agent.unsteer(identity)

    def cancel(self) -> bool:
        """Request cancellation of the active headless turn, if any."""
        task = self._active_task
        if task is not None and not task.done():
            task.cancel()
            return True
        return False


class HeadlessProtocolServer:
    """Line-delimited JSON protocol server driving a :class:`CoreSessionService`.

    Commands (one JSON object per line):
      - ``{"id": ..., "op": "ping"}``
      - ``{"id": ..., "op": "run_turn", "prompt": "...", "mode": "normal"|"plan"}``
      - ``{"id": ..., "op": "steer", "text": "..."}``
      - ``{"id": ..., "op": "unsteer", "identity": "..."}``
      - ``{"id": ..., "op": "cancel"}``
      - ``{"id": ..., "op": "shutdown"}``
    """

    def __init__(
        self,
        service: CoreSessionService,
        writer: Callable[[dict[str, Any]], None],
    ) -> None:
        self.service = service
        self._write = writer
        self._turn_task: asyncio.Task[None] | None = None
        self._running = True

    def _emit_response(self, req_id: Any, *, ok: bool, **extra: Any) -> None:
        payload: dict[str, Any] = {"type": "response", "ok": ok}
        if req_id is not None:
            payload["id"] = req_id
        payload.update(extra)
        self._write(payload)

    async def _run_turn_task(self, req_id: Any, mode: PlanMode) -> None:
        try:
            async for item in self.service.stream_json_events(mode):
                self._write({"type": "event", "id": req_id, "event": item})
            self._emit_response(req_id, ok=True, op="run_turn")
        except asyncio.CancelledError:
            self._emit_response(req_id, ok=False, op="run_turn", error="cancelled")
        except Exception as exc:
            self._emit_response(req_id, ok=False, op="run_turn", error=f"{type(exc).__name__}: {exc}")

    async def handle_line(self, raw_line: str) -> bool:
        """Process a single JSONL command; returns ``False`` on ``shutdown``."""
        line = raw_line.strip()
        if not line:
            return self._running
        try:
            msg = json.loads(line)
        except ValueError as exc:
            self._emit_response(None, ok=False, error=f"invalid_json: {exc}")
            return self._running
        if not isinstance(msg, dict):
            self._emit_response(None, ok=False, error="invalid_request: expected JSON object")
            return self._running
        req_id = msg.get("id")
        op = str(msg.get("op") or "").strip()
        if op == "ping":
            self._emit_response(req_id, ok=True, op="ping", cwd=self.service.agent.cwd)
        elif op == "steer":
            text = str(msg.get("text") or "")
            res = self.service.steer(text, attachment_context=str(msg.get("attachment_context") or ""))
            self._emit_response(
                req_id,
                ok=res.steered,
                op="steer",
                reason=res.reason,
                steering_id=res.steering_id,
            )
        elif op == "unsteer":
            ok = self.service.unsteer(str(msg.get("identity") or ""))
            self._emit_response(req_id, ok=ok, op="unsteer")
        elif op == "cancel":
            cancelled = self.service.cancel()
            if self._turn_task is not None and not self._turn_task.done():
                self._turn_task.cancel()
                cancelled = True
            self._emit_response(req_id, ok=True, op="cancel", cancelled=cancelled)
        elif op == "run_turn":
            if self._turn_task is not None and not self._turn_task.done():
                self._emit_response(req_id, ok=False, op="run_turn", error="turn_already_running")
                return self._running
            prompt = str(msg.get("prompt") or "").strip()
            if prompt:
                self.service.conversation.add_user(prompt)
            raw_mode = str(msg.get("mode") or "normal").lower()
            mode = PlanMode.PLAN if raw_mode == "plan" else PlanMode.NORMAL
            self._turn_task = asyncio.create_task(self._run_turn_task(req_id, mode))
            await self._turn_task
        elif op == "shutdown":
            if self._turn_task is not None and not self._turn_task.done():
                self._turn_task.cancel()
                await asyncio.gather(self._turn_task, return_exceptions=True)
            self._running = False
            self._emit_response(req_id, ok=True, op="shutdown")
        else:
            self._emit_response(req_id, ok=False, error=f"unknown_op: {op}")
        return self._running


async def serve_jsonl(
    service: CoreSessionService,
    reader: TextIO,
    writer: TextIO,
) -> None:
    """Run :class:`HeadlessProtocolServer` over blocking or pipe text streams."""

    def _emit(payload: dict[str, Any]) -> None:
        writer.write(json.dumps(payload, ensure_ascii=False) + "\n")
        writer.flush()

    server = HeadlessProtocolServer(service, _emit)
    while True:
        line = await asyncio.to_thread(reader.readline)
        if not line:
            break
        if not await server.handle_line(line):
            break
