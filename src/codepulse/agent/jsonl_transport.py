"""Bounded JSONL transport. Only the two daemon threads perform blocking pipe I/O."""
from __future__ import annotations

import asyncio
import json
import queue
import threading
from typing import Any, TextIO


class JsonlTransport:
    MAX_PENDING = 4096
    CONTROL_RESERVE = 16
    WRITE_TIMEOUT = 30.0

    def __init__(self, reader: TextIO, writer: TextIO):
        self.reader, self.writer = reader, writer
        self.loop = asyncio.get_running_loop()
        self.outgoing: queue.Queue[str | None] = queue.Queue(self.MAX_PENDING + self.CONTROL_RESERVE)
        self.incoming: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.request_line = threading.Event()
        self.closed = threading.Event()
        self.failed = threading.Event()
        self.output = threading.Thread(target=self._write_loop, name="codepulse-headless-stdout", daemon=True)
        self.output.start()
        threading.Thread(target=self._read_loop, name="codepulse-headless-stdin", daemon=True).start()

    def _notify(self, item: str | Exception) -> None:
        try:
            self.loop.call_soon_threadsafe(self.incoming.put_nowait, item)
        except RuntimeError:
            # Loop already closed after a disconnected pipe.
            self.closed.set()

    def _read_loop(self) -> None:
        while self.request_line.wait():
            self.request_line.clear()
            if self.closed.is_set():
                return
            try:
                self._notify(self.reader.readline())
            except Exception as exc:
                self._notify(exc)
                return

    async def readline(self) -> str:
        self.request_line.set()
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    def _write_loop(self) -> None:
        try:
            while (line := self.outgoing.get()) is not None:
                self.writer.write(line)
                self.writer.flush()
        except Exception as exc:
            self.failed.set()
            self._notify(BrokenPipeError(f"JSONL output failed: {exc}"))

    async def _enqueue(self, line: str | None, *, control: bool = True) -> None:
        deadline = self.loop.time() + self.WRITE_TIMEOUT
        while not self.failed.is_set():
            try:
                if not control and self.outgoing.qsize() >= self.MAX_PENDING:
                    raise queue.Full
                self.outgoing.put_nowait(line)
                return
            except queue.Full:
                # Yield to permission replies and cancellation while the peer drains.
                if self.loop.time() >= deadline:
                    self.failed.set()
                    self._notify(BrokenPipeError("JSONL output stalled"))
                    break
                await asyncio.sleep(0.005)
        raise BrokenPipeError("JSONL output unavailable")

    async def send(self, payload: dict[str, Any]) -> None:
        event = payload.get("event") or {}
        control = payload.get("type") != "event" or bool(event.get("done") or event.get("error"))
        await self._enqueue(json.dumps(payload, ensure_ascii=False) + "\n", control=control)

    async def close(self) -> None:
        self.closed.set()
        self.request_line.set()
        if not self.failed.is_set():
            await self._enqueue(None)
            await asyncio.to_thread(self.output.join, self.WRITE_TIMEOUT)
            if self.output.is_alive() or self.failed.is_set():
                raise BrokenPipeError("JSONL output did not finish")
