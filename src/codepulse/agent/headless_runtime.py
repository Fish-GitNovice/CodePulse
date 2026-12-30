"""Headless protocol runtime and JSON-lines daemon bridge for Core Agent.

Frontend clients (Desktop, TUI, CLI, external editors) can consume Core Agent
strictly as a headless event stream without importing PySide6 or Textual.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import deque
import json
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from pathlib import Path
from typing import Any, TextIO

from ..secret_guard import redact, redact_json_value
from ..child_env import filtered_environment
from ..conversation import Conversation
from ..llm import ImageBlock
from ..runtime_policy import TURN_HARD_DEADLINE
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
        payload["error"] = {"type": type(event.err).__name__, "message": redact(str(event.err))[0]}
    if event.iteration:
        payload["iteration"] = event.iteration
    if (
        event.input_tokens
        or event.output_tokens
        or event.cache_read
        or event.cache_write
        or event.usage_available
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
        raw_before = getattr(event.compact, "before", None)
        if raw_before is None:
            raw_before = getattr(event.compact, "before_tokens", 0)
        raw_after = getattr(event.compact, "after", None)
        if raw_after is None:
            raw_after = getattr(event.compact, "after_tokens", 0)
        reason = str(getattr(event.compact, "reason", None) or getattr(event.compact, "kind", "") or "")
        phase = str(getattr(event.compact, "phase", None) or getattr(event.compact, "stage", "") or "")
        before = int(raw_before or 0)
        after = int(raw_after or 0)
        payload["compact"] = {
            "reason": reason,
            "phase": phase,
            "before": before,
            "after": after,
            "kind": reason,
            "stage": phase,
            "before_tokens": before,
            "after_tokens": after,
            "error": str(getattr(event.compact, "error", "") or ""),
        }
    if event.notice:
        payload["notice"] = event.notice
        if event.notice_kind:
            payload["notice_kind"] = event.notice_kind
    if event.retry is not None:
        retry_payload: dict[str, Any] = {
            "reason": event.retry.reason,
            "attempt": event.retry.attempt,
            "limit": event.retry.limit,
            "retry_at": event.retry.retry_at,
        }
        if event.retry.phase:
            retry_payload["phase"] = event.retry.phase
        payload["retry"] = retry_payload
    if event.assessment:
        payload["assessment"] = event.assessment
    if event.task_status:
        payload["task_status"] = event.task_status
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
        steps_attr = getattr(event.plan, "steps", ())
        payload["plan_steps"] = len(steps_attr)
        payload_fn = getattr(event.plan, "payload", None)
        if callable(payload_fn):
            payload["plan"] = payload_fn()
        else:
            payload["plan"] = {
                "steps": [
                    {"title": str(getattr(s, "title", "")), "status": str(getattr(s, "status", "pending"))}
                    for s in steps_attr
                ],
                "revision": int(getattr(event.plan, "revision", 1) or 1),
                "explanation": str(getattr(event.plan, "explanation", "") or ""),
            }
    if event.usage_purpose:
        payload["usage_purpose"] = str(event.usage_purpose)
    if event.elapsed_ms:
        payload["elapsed_ms"] = float(event.elapsed_ms)
    if event.ttft_ms:
        payload["ttft_ms"] = float(event.ttft_ms)
    if event.response_model:
        payload["response_model"] = str(event.response_model)
    if event.stream_output_tokens:
        payload["stream_output_tokens"] = int(event.stream_output_tokens)
    if event.stream_elapsed_ms:
        payload["stream_elapsed_ms"] = float(event.stream_elapsed_ms)
    if event.usage_by_category is not None:
        payload["usage_by_category"] = dict(event.usage_by_category)
    if event.context_used or event.context_size:
        payload["context_used"] = event.context_used
        payload["context_size"] = event.context_size
    return payload


class CoreSessionService:
    """Thin protocol-driven facade decoupling frontends from concrete ``Agent`` internals."""

    def __init__(
        self, agent: CoreAgentProtocol, conv: Conversation, *, controller: Any = None,
        provider_config: Any = None, mcp_problems: Sequence[str] = (),
    ) -> None:
        self.agent = agent
        self.conversation = conv
        self.controller = controller
        self.provider_config = provider_config
        self.mcp_problems = list(mcp_problems)
        self._active_task: asyncio.Task[Any] | None = None

    async def run_turn(
        self,
        mode: PlanMode | None = PlanMode.NORMAL,
        *,
        sink: TurnEventSink | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Execute a single turn via :class:`CoreAgentProtocol` and optionally notify ``sink``."""
        if self._active_task is not None:
            raise RuntimeError('当前会话正在执行另一轮请求')
        active = asyncio.current_task()
        self._active_task = active
        self._cancel_requested = False
        initial = active.cancelling() if active is not None else 0
        try:
            call = self.agent.run(self.conversation) if mode is None else self.agent.run(self.conversation, mode)
            async with aclosing(call) as stream:
                async for event in stream:
                    if sink is not None:
                        sink(event)
                    yield event
        finally:
            # Agent consumes the cancellation and returns a terminal event.
            # Pay back exactly our own request, never a caller's outer cancel.
            if self._cancel_requested and active is not None and active.cancelling() > initial:
                active.uncancel()
            if self._active_task is active:
                self._active_task = None

    async def stream_json_events(
        self,
        mode: PlanMode = PlanMode.NORMAL,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Keep per-request usage separate from the terminal aggregate."""
        totals = dict.fromkeys(("input_tokens", "output_tokens", "cache_read", "cache_write"), 0)
        measured = 0
        async for event in self.run_turn(mode):
            data = event_to_dict(event)
            if "usage" in data:
                measured += 1
                for key in totals:
                    totals[key] += data["usage"][key]
            if event.done and measured:
                data["turn_usage"] = {**totals, "measured_requests": measured}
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
            if not self._cancel_requested:
                self._cancel_requested = task.cancel()
            return self._cancel_requested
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
        writer: Callable[[dict[str, Any]], Awaitable[None] | None],
    ) -> None:
        self.service = service
        self._writer = writer
        self._turn_task: asyncio.Task[None] | None = None
        self._active_req_id: Any = None
        self._running = True
        self._pending_permissions: dict[str, asyncio.Future[str]] = {}
        self._perm_seq = 0
        self.last_turn_ok: bool = True

    async def _write(self, frame: dict[str, Any]) -> None:
        pending = self._writer(redact_json_value(frame))
        if pending is not None:
            await pending

    async def _emit_response(self, req_id: Any, *, ok: bool, **extra: Any) -> None:
        payload: dict[str, Any] = {"type": "response", "ok": ok}
        if req_id is not None:
            payload["id"] = req_id
        payload.update(extra)
        await self._write(payload)

    def _resolve_all_permissions(self, decision: str) -> None:
        for perm_id, fut in list(self._pending_permissions.items()):
            self._pending_permissions.pop(perm_id, None)
            if not fut.done():
                fut.set_result(decision)

    async def request_permission(self, req: Any) -> str:
        """Emit a bidirectional permission_request frame and wait for ``permission_reply``."""
        perm_id = f"perm-{secrets.token_urlsafe(12)}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._pending_permissions[perm_id] = fut
        raw_args = getattr(req, "arguments", None)
        args_dict = raw_args if isinstance(raw_args, dict) else {}
        command = str(getattr(req, "command", "") or args_dict.get("command") or "")
        path_val = str(getattr(req, "path", "") or args_dict.get("path") or args_dict.get("file_path") or "")
        from ..permission.models import APPROVAL_DECISIONS
        await self._write({
            "type": "permission_request",
            "id": self._active_req_id,
            "permission_id": perm_id,
            "tool": str(getattr(req, "tool_name", getattr(req, "name", ""))),
            "reason": str(getattr(req, "reason", "")),
            "detail": str(getattr(req, "detail", "") or ""),
            "scope_hint": str(getattr(req, "scope_hint", "") or ""),
            "command": command,
            "path": path_val,
            "arguments": dict(args_dict),
            "options": list(getattr(req, "options", APPROVAL_DECISIONS)),
        })
        try:
            return await fut
        finally:
            self._pending_permissions.pop(perm_id, None)

    async def _run_turn_task(self, req_id: Any, mode: PlanMode) -> None:
        self._active_req_id = req_id
        turn_cancelled = False
        turn_failed = False
        terminal = {}
        try:
            async for item in self.service.stream_json_events(mode):
                await self._write({"type": "event", "id": req_id, "event": item})
                if isinstance(item, dict) and (item.get("error") or item.get("outcome") == "failed"):
                    turn_failed = True
                if isinstance(item, dict) and item.get("done"):
                    terminal = {key: item[key] for key in ("outcome", "task_status", "assessment") if item.get(key)}
                    if item.get("stop_reason") == "cancelled" or item.get("outcome") == "interrupted":
                        turn_cancelled = True
            if turn_cancelled:
                self.last_turn_ok = False
                await self._emit_response(req_id, ok=False, op="run_turn", error="cancelled", **terminal)
            elif turn_failed:
                self.last_turn_ok = False
                terminal["outcome"] = "failed"
                await self._emit_response(req_id, ok=False, op="run_turn", error="turn_failed", **terminal)
            else:
                t_status = str(terminal.get("task_status") or "")
                outcome = str(terminal.get("outcome") or "")
                incomplete = (
                    t_status in {"partial", "blocked"}
                    or outcome in {"blocked", "needs_input", "interrupted", "failed"}
                )
                if incomplete:
                    self.last_turn_ok = False
                    reason = t_status if t_status in {"partial", "blocked"} else outcome
                    await self._emit_response(req_id, ok=False, op="run_turn", error=reason, **terminal)
                else:
                    self.last_turn_ok = True
                    await self._emit_response(req_id, ok=True, op="run_turn", **terminal)
        except asyncio.CancelledError:
            self.last_turn_ok = False
            await self._emit_response(req_id, ok=False, op="run_turn", error="cancelled")
        except Exception as exc:
            self.last_turn_ok = False
            await self._emit_response(req_id, ok=False, op="run_turn", error=f"{type(exc).__name__}: {exc}")
        finally:
            if self._active_req_id == req_id:
                self._active_req_id = None

    async def wait_pending_turn(self, *, cancel: bool = False) -> None:
        """Await or cancel the background turn task cleanly on stream close."""
        if cancel:
            self._resolve_all_permissions("deny")
            if self._turn_task is not None and not self._turn_task.done():
                self._turn_task.cancel()
        if self._turn_task is not None:
            await asyncio.gather(self._turn_task, return_exceptions=True)

    async def handle_line(self, raw_line: str, *, await_turn: bool = True) -> bool:
        """Process a single JSONL command; returns ``False`` on ``shutdown``."""
        line = raw_line.strip()
        if not line:
            return self._running
        try:
            msg = json.loads(line)
        except ValueError as exc:
            await self._emit_response(None, ok=False, error=f"invalid_json: {exc}")
            return self._running
        if not isinstance(msg, dict):
            await self._emit_response(None, ok=False, error="invalid_request: expected JSON object")
            return self._running
        req_id = msg.get("id")
        op = str(msg.get("op") or "").strip()
        if op == "ping":
            await self._emit_response(req_id, ok=True, op="ping", cwd=self.service.agent.cwd)
        elif op == "status":
            await self._emit_response(
                req_id,
                ok=True,
                op="status",
                cwd=self.service.agent.cwd,
                running=bool(self._turn_task is not None and not self._turn_task.done()),
                history_len=len(self.service.conversation.history),
                pending_permissions=len(self._pending_permissions),
            )
        elif op == "permission_reply":
            perm_id = str(msg.get("permission_id") or "")
            decision = str(msg.get("decision") or "deny")
            fut = self._pending_permissions.pop(perm_id, None)
            matched = fut is not None and not fut.done()
            if fut is not None and not fut.done():
                fut.set_result(decision)
            await self._emit_response(req_id, ok=matched, op="permission_reply", permission_id=perm_id)
        elif op == "steer":
            text = str(msg.get("text") or "")
            res = self.service.steer(text, attachment_context=str(msg.get("attachment_context") or ""))
            await self._emit_response(
                req_id,
                ok=res.steered,
                op="steer",
                reason=res.reason,
                steering_id=res.steering_id,
            )
        elif op == "unsteer":
            ok = self.service.unsteer(str(msg.get("identity") or ""))
            await self._emit_response(req_id, ok=ok, op="unsteer")
        elif op == "cancel":
            if "turn_id" in msg and msg["turn_id"] != self._active_req_id:
                await self._emit_response(req_id, ok=True, op="cancel", cancelled=False)
                return self._running
            self._resolve_all_permissions("deny")
            cancelled = self.service.cancel()
            # Only cancel _turn_task directly if service.cancel() did not already cancel it;
            # double-cancelling raises cancelling() to 2 and can interrupt history repair.
            if not cancelled and self._turn_task is not None and not self._turn_task.done():
                self._turn_task.cancel()
                cancelled = True
            await self._emit_response(req_id, ok=True, op="cancel", cancelled=cancelled)
        elif op == "run_turn":
            if self._turn_task is not None and not self._turn_task.done():
                await self._emit_response(req_id, ok=False, op="run_turn", error="turn_already_running")
                return self._running
            prompt = str(msg.get("prompt") or "")
            if prompt:
                self.service.conversation.add_user(prompt)
            raw_mode = str(msg.get("mode") or "normal").lower()
            mode = PlanMode.PLAN if raw_mode == "plan" else PlanMode.NORMAL
            self._active_req_id = req_id
            self._turn_task = asyncio.create_task(self._run_turn_task(req_id, mode))
            if await_turn:
                await self._turn_task
        elif op == "shutdown":
            await self.wait_pending_turn(cancel=True)
            self._running = False
            await self._emit_response(req_id, ok=True, op="shutdown")
        else:
            await self._emit_response(req_id, ok=False, error=f"unknown_op: {op}")
        return self._running


async def serve_jsonl(
    service: CoreSessionService,
    reader: TextIO,
    writer: TextIO,
    *,
    on_server: Callable[[HeadlessProtocolServer], None] | None = None,
) -> None:
    """Run :class:`HeadlessProtocolServer` concurrently over pipe text streams."""
    from .jsonl_transport import JsonlTransport

    transport = JsonlTransport(reader, writer)
    server = HeadlessProtocolServer(service, transport.send)
    try:
        if on_server is not None:
            on_server(server)
        while line := await transport.readline():
            if not await server.handle_line(line, await_turn=False):
                break
    finally:
        await server.wait_pending_turn(cancel=True)
        await transport.close()


class HeadlessSubprocessClient:
    """Out-of-process JSONL protocol client spawning ``codepulse.agent.headless_runtime``.

    Allows thin frontends or external tools to isolate the Core Agent runtime
    into a child OS process using filtered environment inheritance. Supports
    concurrent control operations (``steer`` / ``cancel`` / ``status``) while a
    turn is streaming and interactive ``permission_request`` callbacks.
    """

    def __init__(
        self,
        cwd: Path,
        *,
        python_executable: str | None = None,
        extra_args: Sequence[str] = (),
        command: Sequence[str] | None = None,
    ) -> None:
        self.cwd = Path(cwd)
        cmd = (
            list(command)
            if command is not None
            else [
                python_executable or sys.executable,
                "-m",
                "codepulse.agent.headless_runtime",
                "--cwd",
                str(self.cwd),
                *extra_args,
            ]
        )
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=filtered_environment(),
            bufsize=1,
        )
        self._run_job = None
        if os.name == "nt":
            from ..permission.os_sandbox import create_run_job

            job = create_run_job(kill_on_close=True)
            if job is not None:
                if job.assign_pid(self._proc.pid):
                    self._run_job = job
                else:
                    job.close()
        self._next_id = 0
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._reader_error: RuntimeError | None = None
        self._inflight: dict[int, queue.Queue[tuple[str, Any]]] = {}
        self._ignored_ids: set[int] = set()
        self._stderr_lines: deque[str] = deque(maxlen=200)
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="codepulse-headless-stderr", daemon=True,
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name="codepulse-headless-stdout", daemon=True,
        )
        self._stderr_thread.start()
        self._stdout_thread.start()

    def _drain_stderr(self) -> None:
        pipe = self._proc.stderr
        if pipe is None:
            return
        try:
            for line in pipe:
                self._stderr_lines.append(line.rstrip("\r\n"))
        except Exception:
            pass

    def _read_stdout(self) -> None:
        pipe = self._proc.stdout
        if pipe is None:
            return
        try:
            while True:
                raw = pipe.readline()
                if not raw:
                    break
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                ftype = frame.get("type")
                frame_id = frame.get("id")
                target: queue.Queue[tuple[str, Any]] | None = None
                with self._state_lock:
                    if isinstance(frame_id, int):
                        if ftype == "response" and frame_id in self._ignored_ids:
                            self._ignored_ids.discard(frame_id)
                            continue
                        target = self._inflight.get(frame_id)
                if ftype == "event":
                    if target is not None:
                        target.put(("event", frame.get("event") or {}))
                elif ftype == "permission_request":
                    if target is not None:
                        target.put(("permission", frame))
                    else:
                        try:
                            self._send_frame(
                                "permission_reply",
                                track_ignored=True,
                                permission_id=frame.get("permission_id", ""),
                                decision="deny",
                            )
                        except Exception:
                            pass
                elif target is not None:
                    target.put(("response", dict(frame)))
        except Exception as exc:
            err = RuntimeError(f"Headless daemon reader failed: {exc}")
        else:
            self._stderr_thread.join(timeout=0.2)
            stderr = "\n".join(self._stderr_lines).strip()
            err = RuntimeError(
                f"Headless daemon exited unexpectedly (rc={self._proc.poll()}): {stderr}"
            )
        with self._state_lock:
            self._reader_error = err
            waiters = list(self._inflight.values())
        for waiter in waiters:
            waiter.put(("error", err))

    def __enter__(self) -> HeadlessSubprocessClient:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _send_frame(
        self,
        op: str,
        *,
        track_ignored: bool = False,
        waiter: queue.Queue[tuple[str, Any]] | None = None,
        **params: Any,
    ) -> int:
        with self._write_lock:
            if self._proc.stdin is None or self._proc.stdout is None:
                raise RuntimeError("Headless subprocess stdio pipes are unavailable")
            with self._state_lock:
                if self._reader_error is not None:
                    raise self._reader_error
                self._next_id += 1
                req_id = self._next_id
                if track_ignored:
                    self._ignored_ids.add(req_id)
                if waiter is not None:
                    self._inflight[req_id] = waiter
            payload = {"id": req_id, "op": op, **params}
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except Exception:
                with self._state_lock:
                    self._inflight.pop(req_id, None)
                    self._ignored_ids.discard(req_id)
                raise
            return req_id

    def request(self, op: str, *, timeout: float | None = None, **params: Any) -> dict[str, Any]:
        """Send a non-streaming request (e.g. ``ping``, ``status``, ``steer``, ``cancel``, ``shutdown``)."""
        return self.call(op, timeout=timeout, **params)

    def call(
        self,
        op: str,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_permission: Callable[[dict[str, Any]], str] | None = None,
        timeout: float | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Send one command over JSONL stdio and read responses until completion."""
        waiter: queue.Queue[tuple[str, Any]] = queue.Queue()
        req_id = self._send_frame(op, waiter=waiter, **params)
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        try:
            while True:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"headless daemon 请求超时：{op}")
                    try:
                        kind, payload = waiter.get(timeout=remaining)
                    except queue.Empty:
                        raise TimeoutError(f"headless daemon 请求超时：{op}") from None
                else:
                    kind, payload = waiter.get()
                if kind == "event":
                    if on_event is not None:
                        on_event(payload)
                    continue
                if kind == "permission":
                    decision = "deny"
                    try:
                        if on_permission is not None:
                            decision = str(on_permission(payload))
                    finally:
                        # Even when the UI callback raises, release the daemon's waiting turn.
                        self._send_frame(
                            "permission_reply",
                            track_ignored=True,
                            permission_id=payload.get("permission_id", ""),
                            decision=decision,
                        )
                    continue
                if kind == "error":
                    raise payload
                return dict(payload)
        except TimeoutError:
            # A delayed timeout must never cancel a newer turn in the same daemon.
            if op == "run_turn":
                try:
                    self._send_frame("cancel", track_ignored=True, turn_id=req_id)
                except (OSError, ValueError, RuntimeError):
                    pass
            raise
        finally:
            with self._state_lock:
                self._inflight.pop(req_id, None)

    def run_turn(
        self,
        prompt: str,
        *,
        mode: str = "normal",
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_permission: Callable[[dict[str, Any]], str] | None = None,
        timeout: float | None = TURN_HARD_DEADLINE + 60.0,
    ) -> dict[str, Any]:
        return self.call("run_turn", timeout=timeout, prompt=prompt, mode=mode, on_event=on_event, on_permission=on_permission)

    def steer(self, text: str, *, attachment_context: str = "") -> dict[str, Any]:
        return self.request("steer", text=text, attachment_context=attachment_context)

    def unsteer(self, identity: str) -> dict[str, Any]:
        return self.request("unsteer", identity=identity)

    def cancel(self) -> dict[str, Any]:
        return self.request("cancel")

    def status(self) -> dict[str, Any]:
        return self.request("status")

    def ping(self) -> dict[str, Any]:
        return self.request("ping")

    def close(self) -> int:
        from ..process_runtime import kill_process_tree_sync

        try:
            if self._proc.poll() is None:
                try:
                    self.request("shutdown", timeout=3.0)
                except Exception:
                    kill_process_tree_sync(self._proc, timeout=5.0)
            try:
                return int(self._proc.wait(timeout=5.0))
            except subprocess.TimeoutExpired:
                kill_process_tree_sync(self._proc, timeout=5.0)
                return int(self._proc.wait(timeout=2.0))
        except Exception:
            if self._proc.poll() is None:
                kill_process_tree_sync(self._proc, timeout=2.0)
            return int(self._proc.wait(timeout=2.0))
        finally:
            if self._run_job is not None:
                try:
                    self._run_job.close()
                finally:
                    self._run_job = None
            for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            self._stdout_thread.join(timeout=0.5)
            self._stderr_thread.join(timeout=0.5)


def _build_daemon_service(
    cwd: Path,
    *,
    model: str = "",
    permission_mode: str = "default",
    permission_prompt: Callable[[Any], Awaitable[str]] | None = None,
    max_turns: int | None = None,
    allowed_tools: list[str] | None = None,
    session_id: str | None = None,
    conversation: Conversation | None = None,
    synced: bool = False,
    runtime_pool: Any = None,
    enable_mcp: bool = False,
) -> tuple[CoreSessionService, Callable[[], Any]]:
    from ..session.runtime_pool import SessionBuildSpec, build_session_service

    spec = SessionBuildSpec(
        cwd=cwd,
        model=model,
        permission_mode=permission_mode,
        permission_prompt=permission_prompt,
        max_turns=max_turns,
        allowed_tools=allowed_tools,
        session_id=session_id,
        conversation=conversation,
        synced=synced,
        runtime_pool=runtime_pool,
        enable_mcp=enable_mcp,
    )
    return build_session_service(spec)


_DEFAULT_BUILD_DAEMON_SERVICE = _build_daemon_service


async def _abuild_daemon_service(
    cwd: Path,
    *,
    model: str = "",
    permission_mode: str = "default",
    permission_prompt: Callable[[Any], Awaitable[str]] | None = None,
    max_turns: int | None = None,
    allowed_tools: list[str] | None = None,
    session_id: str | None = None,
    conversation: Conversation | None = None,
    synced: bool = False,
    runtime_pool: Any = None,
    enable_mcp: bool = False,
) -> tuple[CoreSessionService, Callable[[], Awaitable[None]]]:
    from ..session.runtime_pool import SessionBuildSpec, abuild_session_service

    spec = SessionBuildSpec(
        cwd=cwd,
        model=model,
        permission_mode=permission_mode,
        permission_prompt=permission_prompt,
        max_turns=max_turns,
        allowed_tools=allowed_tools,
        session_id=session_id,
        conversation=conversation,
        synced=synced,
        runtime_pool=runtime_pool,
        enable_mcp=enable_mcp,
    )
    return await abuild_session_service(spec)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CodePulse Core Agent headless stdio JSONL daemon")
    parser.add_argument("--cwd", default=".", help="Workspace root directory")
    parser.add_argument("-m", "--model", default="", help="Optional provider/model name")
    parser.add_argument("--permission-mode", default="default", help="Permission mode")
    parser.add_argument("--max-turns", type=int, default=None, help="Optional max tool turns per request")
    parser.add_argument("--allowed-tools", default="", help="Optional comma-separated allowed tool whitelist")
    parser.add_argument(
        "--enable-mcp",
        action="store_true",
        help="Connect configured trusted MCP servers asynchronously before serving",
    )
    parser.add_argument(
        "--echo-only",
        action="store_true",
        help="Start lightweight no-provider protocol daemon (for health checks/tests)",
    )
    parser.add_argument(
        "--interactive-permissions",
        action="store_true",
        help="Forward permission requests over stdio JSONL instead of auto-denying",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    cwd = Path(args.cwd).resolve()
    from .. import userdirs
    from ..runtime_logging import configure_app_logging

    configure_app_logging("daemon.log", userdirs.path("logs"), handler_tag="_codepulse_daemon_log")

    if args.echo_only:
        class _ProbeAgent:
            def __init__(self, root: Path) -> None:
                self.cwd = str(root)

            async def run(self, conv: Conversation, mode: PlanMode = PlanMode.NORMAL) -> AsyncGenerator[Event, None]:
                yield Event(text=f"echo:{len(conv.history)}:{mode.value}", text_done=True)
                yield Event(done=True, outcome="answered", stop_reason="end_turn")

            def steer(self, text: str, *, images: Sequence[ImageBlock] = (), attachment_context: str = "") -> SteerResult:
                return SteerResult(steered=bool(text.strip()), reason="ok", steering_id="probe")

            def unsteer(self, identity: str) -> bool:
                return False

        echo_holder: list[HeadlessProtocolServer] = []
        service = CoreSessionService(_ProbeAgent(cwd), Conversation())
        asyncio.run(serve_jsonl(service, sys.stdin, sys.stdout, on_server=echo_holder.append))
        return 0 if (not echo_holder or echo_holder[-1].last_turn_ok) else 1

    server_holder: list[HeadlessProtocolServer] = []

    async def _rpc_permission(req: Any) -> str:
        if not server_holder:
            return "deny"
        return await server_holder[0].request_permission(req)

    allowed = [t.strip() for t in args.allowed_tools.split(",") if t.strip()] or None
    prompt_cb = _rpc_permission if args.interactive_permissions else None

    async def _serve() -> None:
        if _build_daemon_service is not _DEFAULT_BUILD_DAEMON_SERVICE and not args.enable_mcp:
            service, cleanup = _build_daemon_service(
                cwd,
                model=args.model,
                permission_mode=args.permission_mode,
                permission_prompt=prompt_cb,
                max_turns=args.max_turns,
                allowed_tools=allowed,
            )
        else:
            service, cleanup = await _abuild_daemon_service(
                cwd,
                model=args.model,
                permission_mode=args.permission_mode,
                permission_prompt=prompt_cb,
                max_turns=args.max_turns,
                allowed_tools=allowed,
                enable_mcp=bool(args.enable_mcp),
            )
        try:
            await serve_jsonl(service, sys.stdin, sys.stdout, on_server=server_holder.append)
        finally:
            try:
                await cleanup()
            finally:
                from ..background import background_hub
                await asyncio.to_thread(background_hub().kill_all, budget=2.0)

    asyncio.run(_serve())
    return 0 if (not server_holder or server_holder[-1].last_turn_ok) else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
