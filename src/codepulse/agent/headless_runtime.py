"""Headless protocol runtime and JSON-lines daemon bridge for Core Agent.

Frontend clients (Desktop, TUI, CLI, external editors) can consume Core Agent
strictly as a headless event stream without importing PySide6 or Textual.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from pathlib import Path
from typing import Any, TextIO

from ..child_env import filtered_environment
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
        mode: PlanMode | None = PlanMode.NORMAL,
        *,
        sink: TurnEventSink | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Execute a single turn via :class:`CoreAgentProtocol` and optionally notify ``sink``."""
        self._active_task = asyncio.current_task()
        try:
            call = self.agent.run(self.conversation) if mode is None else self.agent.run(self.conversation, mode)
            async with aclosing(call) as stream:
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
        self._active_req_id: Any = None
        self._running = True
        self._pending_permissions: dict[str, asyncio.Future[str]] = {}
        self._perm_seq = 0

    def _emit_response(self, req_id: Any, *, ok: bool, **extra: Any) -> None:
        payload: dict[str, Any] = {"type": "response", "ok": ok}
        if req_id is not None:
            payload["id"] = req_id
        payload.update(extra)
        self._write(payload)

    def _resolve_all_permissions(self, decision: str) -> None:
        for perm_id, fut in list(self._pending_permissions.items()):
            self._pending_permissions.pop(perm_id, None)
            if not fut.done():
                fut.set_result(decision)

    async def request_permission(self, req: Any) -> str:
        """Emit a bidirectional permission_request frame and wait for ``permission_reply``."""
        self._perm_seq += 1
        perm_id = f"perm-{self._perm_seq}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._pending_permissions[perm_id] = fut
        self._write({
            "type": "permission_request",
            "id": self._active_req_id,
            "permission_id": perm_id,
            "tool": str(getattr(req, "tool_name", getattr(req, "name", ""))),
            "reason": str(getattr(req, "reason", "")),
            "command": str(getattr(req, "command", "")),
            "path": str(getattr(req, "path", "") or ""),
            "options": list(getattr(req, "options", ("allow", "allow_session", "deny"))),
        })
        try:
            return await fut
        finally:
            self._pending_permissions.pop(perm_id, None)

    async def _run_turn_task(self, req_id: Any, mode: PlanMode) -> None:
        self._active_req_id = req_id
        try:
            async for item in self.service.stream_json_events(mode):
                self._write({"type": "event", "id": req_id, "event": item})
            self._emit_response(req_id, ok=True, op="run_turn")
        except asyncio.CancelledError:
            self._emit_response(req_id, ok=False, op="run_turn", error="cancelled")
        except Exception as exc:
            self._emit_response(req_id, ok=False, op="run_turn", error=f"{type(exc).__name__}: {exc}")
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
            self._emit_response(None, ok=False, error=f"invalid_json: {exc}")
            return self._running
        if not isinstance(msg, dict):
            self._emit_response(None, ok=False, error="invalid_request: expected JSON object")
            return self._running
        req_id = msg.get("id")
        op = str(msg.get("op") or "").strip()
        if op == "ping":
            self._emit_response(req_id, ok=True, op="ping", cwd=self.service.agent.cwd)
        elif op == "status":
            self._emit_response(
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
            self._emit_response(req_id, ok=matched, op="permission_reply", permission_id=perm_id)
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
            self._resolve_all_permissions("deny")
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
            if await_turn:
                await self._turn_task
        elif op == "shutdown":
            await self.wait_pending_turn(cancel=True)
            self._running = False
            self._emit_response(req_id, ok=True, op="shutdown")
        else:
            self._emit_response(req_id, ok=False, error=f"unknown_op: {op}")
        return self._running


async def serve_jsonl(
    service: CoreSessionService,
    reader: TextIO,
    writer: TextIO,
    *,
    on_server: Callable[[HeadlessProtocolServer], None] | None = None,
) -> None:
    """Run :class:`HeadlessProtocolServer` concurrently over pipe text streams."""

    def _emit(payload: dict[str, Any]) -> None:
        writer.write(json.dumps(payload, ensure_ascii=False) + "\n")
        writer.flush()

    server = HeadlessProtocolServer(service, _emit)
    if on_server is not None:
        on_server(server)
    try:
        while True:
            line = await asyncio.to_thread(reader.readline)
            if not line:
                break
            if not await server.handle_line(line, await_turn=False):
                break
    finally:
        await server.wait_pending_turn(cancel=True)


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
            env=filtered_environment(),
            bufsize=1,
        )
        self._next_id = 0
        self._write_lock = threading.Lock()
        self._resp_cv = threading.Condition()
        self._reader_active = False
        self._reader_error: RuntimeError | None = None
        self._responses: dict[int, dict[str, Any]] = {}
        self._ignored_ids: set[int] = set()

    def __enter__(self) -> HeadlessSubprocessClient:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _send_frame(self, op: str, *, track_ignored: bool = False, **params: Any) -> int:
        with self._write_lock:
            if self._proc.stdin is None or self._proc.stdout is None:
                raise RuntimeError("Headless subprocess stdio pipes are unavailable")
            self._next_id += 1
            req_id = self._next_id
            if track_ignored:
                with self._resp_cv:
                    self._ignored_ids.add(req_id)
            payload = {"id": req_id, "op": op, **params}
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
            return req_id

    def request(self, op: str, **params: Any) -> dict[str, Any]:
        """Send a non-streaming request (e.g. ``ping``, ``status``, ``steer``, ``cancel``, ``shutdown``)."""
        events: list[dict[str, Any]] = []
        return self.call(op, on_event=events.append, **params)

    def call(
        self,
        op: str,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_permission: Callable[[dict[str, Any]], str] | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Send one command over JSONL stdio and read responses until completion."""
        req_id = self._send_frame(op, **params)
        with self._resp_cv:
            while True:
                if req_id in self._responses:
                    return dict(self._responses.pop(req_id))
                if self._reader_error is not None:
                    raise self._reader_error
                if not self._reader_active:
                    self._reader_active = True
                    break
                self._resp_cv.wait(timeout=0.5)

        try:
            while True:
                if self._proc.stdout is None:
                    raise RuntimeError("Headless subprocess stdout pipe unavailable")
                raw = self._proc.stdout.readline()
                if not raw:
                    stderr = self._proc.stderr.read() if self._proc.stderr is not None else ""
                    err = RuntimeError(
                        f"Headless daemon exited unexpectedly (rc={self._proc.poll()}): {stderr.strip()}"
                    )
                    with self._resp_cv:
                        self._reader_error = err
                        self._resp_cv.notify_all()
                    raise err
                frame = json.loads(raw)
                ftype = frame.get("type")
                if ftype == "event":
                    if on_event is not None:
                        on_event(frame.get("event") or {})
                    continue
                if ftype == "permission_request":
                    decision = str(on_permission(frame) if on_permission is not None else "deny")
                    self._send_frame(
                        "permission_reply",
                        track_ignored=True,
                        permission_id=frame.get("permission_id", ""),
                        decision=decision,
                    )
                    continue
                frame_id = frame.get("id")
                if frame_id == req_id:
                    return dict(frame)
                with self._resp_cv:
                    if isinstance(frame_id, int) and frame_id in self._ignored_ids:
                        self._ignored_ids.discard(frame_id)
                        continue
                    if isinstance(frame_id, int):
                        self._responses[frame_id] = dict(frame)
                        self._resp_cv.notify_all()
        finally:
            with self._resp_cv:
                self._reader_active = False
                self._resp_cv.notify_all()

    def run_turn(
        self,
        prompt: str,
        *,
        mode: str = "normal",
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_permission: Callable[[dict[str, Any]], str] | None = None,
    ) -> dict[str, Any]:
        return self.call("run_turn", prompt=prompt, mode=mode, on_event=on_event, on_permission=on_permission)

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
        try:
            if self._proc.poll() is None:
                try:
                    self.request("shutdown")
                except Exception:
                    self._proc.terminate()
            return int(self._proc.wait(timeout=5.0))
        except Exception:
            if self._proc.poll() is None:
                self._proc.kill()
            return int(self._proc.wait(timeout=2.0))


def _build_daemon_service(
    cwd: Path,
    *,
    model: str = "",
    permission_mode: str = "default",
    permission_prompt: Callable[[Any], Awaitable[str]] | None = None,
    max_turns: int | None = None,
    allowed_tools: list[str] | None = None,
) -> tuple[CoreSessionService, Callable[[], Any]]:
    from typing import cast

    from ..config import load_effective
    from ..llm import new_provider
    from ..permission import PermissionEngine
    from ..permission.models import PermissionMode
    from ..tool import new_default_registry
    from .runner import Agent
    from .types import AgentOptions, AgentRuntime, MAX_ITERATIONS

    providers = load_effective(cwd).providers
    if not providers:
        raise RuntimeError("尚未配置任何模型提供商")
    selected = next(
        (p for p in providers if p.name == model or p.model == model),
        providers[0],
    ) if model else providers[0]
    provider = new_provider(selected)
    registry = new_default_registry(cwd)
    normalized_mode: PermissionMode = (
        cast(PermissionMode, permission_mode)
        if permission_mode in {"default", "acceptEdits", "plan", "bypassPermissions"}
        else "default"
    )
    engine = PermissionEngine(cwd, mode=normalized_mode, sandbox=registry.sandbox)
    conv = Conversation()

    async def _deny_prompt(_request: Any) -> str:
        return "deny"

    agent = Agent(
        provider,
        registry,
        options=AgentOptions(
            cwd=str(cwd),
            max_iterations=max_turns if max_turns is not None and max_turns > 0 else MAX_ITERATIONS,
            allowed_tools=allowed_tools,
        ),
        runtime=AgentRuntime(
            permission_engine=engine,
            permission_prompt=permission_prompt or _deny_prompt,
        ),
    )
    service = CoreSessionService(agent, conv)

    async def _cleanup() -> None:
        close = getattr(provider, "close", None)
        if callable(close):
            res = close()
            if asyncio.iscoroutine(res):
                await res

    return service, _cleanup


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CodePulse Core Agent headless stdio JSONL daemon")
    parser.add_argument("--cwd", default=".", help="Workspace root directory")
    parser.add_argument("-m", "--model", default="", help="Optional provider/model name")
    parser.add_argument("--permission-mode", default="default", help="Permission mode")
    parser.add_argument("--max-turns", type=int, default=None, help="Optional max tool turns per request")
    parser.add_argument("--allowed-tools", default="", help="Optional comma-separated allowed tool whitelist")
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

        service = CoreSessionService(_ProbeAgent(cwd), Conversation())
        asyncio.run(serve_jsonl(service, sys.stdin, sys.stdout))
        return 0

    server_holder: list[HeadlessProtocolServer] = []

    async def _rpc_permission(req: Any) -> str:
        if not server_holder:
            return "deny"
        return await server_holder[0].request_permission(req)

    allowed = [t.strip() for t in args.allowed_tools.split(",") if t.strip()] or None
    service, cleanup = _build_daemon_service(
        cwd,
        model=args.model,
        permission_mode=args.permission_mode,
        permission_prompt=_rpc_permission if args.interactive_permissions else None,
        max_turns=args.max_turns,
        allowed_tools=allowed,
    )

    async def _serve() -> None:
        try:
            await serve_jsonl(service, sys.stdin, sys.stdout, on_server=server_holder.append)
        finally:
            await cleanup()

    asyncio.run(_serve())
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
