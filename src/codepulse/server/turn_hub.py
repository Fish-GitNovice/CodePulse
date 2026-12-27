"""Multi-subscriber SSE turn event hub with bounded ring buffer, backpressure, heartbeat, and tombstones.

Design guarantees:
- Decouples SSE client lifetime from backend Agent turn lifetime (disconnect != cancel).
- Composite key ``(resolved_project, session_id)`` prevents cross-project ID collisions.
- Non-blocking fan-out: slow/half-open subscribers are evicted with ``resync_required``
  rather than blocking the runner or silently dropping control frames.
- Strict monotonic ``seq`` per ``run_id`` with ``Last-Event-ID`` / ``?after=`` replay
  and bounded post-finish tombstones to eliminate reconnect races.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Any
import uuid

from ..session.projects import resolved_path
from ..turn_presentation import WebTurn

TurnKey = tuple[Path, str] | tuple[Path, str, str, str]

RING_MAX_EVENTS = 2048
TOMBSTONE_MAX = 64
TOMBSTONE_TTL_SECONDS = 120.0
TOMBSTONE_TAIL_EVENTS = 256
SUBSCRIBER_MAX_EVENTS = 512
SUBSCRIBER_MAX_BYTES = 2 * 1024 * 1024
COALESCE_MAX_BYTES = 8192
HEARTBEAT_SECONDS = 15.0
SSE_RETRY_MS = 1500
CONTROL_EVENTS = frozenset({
    "ready",
    "permission_request",
    "permission_expired",
    "done",
    "error",
    "resync_required",
})
_META_KEYS = frozenset({"run_id", "session_id", "seq", "first_seq", "sent_ms"})


def make_turn_key(
    project: Path | str,
    session_id: str,
    *,
    tenant_id: str = "",
    user_id: str = "",
) -> TurnKey:
    """Build canonical composite key scoped by project, session, and optional user."""
    from ..user_scope import resolve_user_key

    tid, uid = resolve_user_key(user_id=user_id or None, tenant_id=tenant_id or None)
    if uid:
        return (resolved_path(project), str(session_id), tid, uid)
    return (resolved_path(project), str(session_id))


def format_sse_frame(
    event_name: str,
    payload: dict[str, Any],
    *,
    event_id: int | None = None,
) -> bytes:
    """Encode a single SSE frame with optional monotonic ``id:`` field."""
    data = json.dumps(payload, ensure_ascii=False)
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}event: {event_name}\ndata: {data}\n\n".encode("utf-8")


def _plain_agent_kind(event_name: str, payload: dict[str, Any]) -> str | None:
    if event_name != "agent":
        return None
    content_keys = set(payload.keys()) - _META_KEYS
    if content_keys == {"text"} and isinstance(payload.get("text"), str) and payload["text"]:
        return "text"
    if content_keys == {"thinking"} and isinstance(payload.get("thinking"), str) and payload["thinking"]:
        return "thinking"
    return None


@dataclass
class HubFrame:
    seq: int
    event: str
    payload: dict[str, Any]
    encoded: bytes
    is_control: bool
    size_bytes: int


@dataclass
class PendingPermission:
    permission_id: str
    key: TurnKey
    run_id: str
    future: asyncio.Future[str]
    payload: dict[str, Any]
    emitted_expired: bool = False
    created_at: float = field(default_factory=time.time)


@dataclass(eq=False)
class Subscriber:
    items: deque[HubFrame | None] = field(default_factory=deque)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    total_bytes: int = 0
    evicted: bool = False
    closed: bool = False


@dataclass
class TurnRecord:
    key: TurnKey
    session_id: str
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    service: Any = None
    display: WebTurn | None = None
    task: asyncio.Task[None] | None = None
    cancelled: bool = False
    cleaning_up: bool = False
    lease: Any = None
    ring: deque[HubFrame] = field(default_factory=lambda: deque(maxlen=RING_MAX_EVENTS))
    last_seq: int = 0
    seq: int = 0
    subscribers: set[Subscriber] = field(default_factory=set)
    pending_permissions: dict[str, PendingPermission] = field(default_factory=dict)
    terminal_status: str = ""
    closed: bool = False

    def pending_permission_payloads(self) -> list[dict[str, Any]]:
        return [
            dict(entry.payload)
            for entry in self.pending_permissions.values()
            if not entry.future.done()
        ]


@dataclass
class TurnTombstone:
    key: TurnKey
    session_id: str
    run_id: str
    status: str
    last_seq: int
    terminal_frame: HubFrame | None
    tail_ring: deque[HubFrame]
    finished_at: float


class TurnEventHub:
    """In-process hub owning active turns, fan-out subscribers, ring buffers, and tombstones."""

    def __init__(
        self,
        *,
        ring_max_events: int = RING_MAX_EVENTS,
        subscriber_max_events: int = SUBSCRIBER_MAX_EVENTS,
        subscriber_max_bytes: int = SUBSCRIBER_MAX_BYTES,
        coalesce_max_bytes: int = COALESCE_MAX_BYTES,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        tombstone_max: int = TOMBSTONE_MAX,
        tombstone_ttl_seconds: float = TOMBSTONE_TTL_SECONDS,
        tombstone_tail_events: int = TOMBSTONE_TAIL_EVENTS,
    ) -> None:
        self.ring_max_events = ring_max_events
        self.subscriber_max_events = subscriber_max_events
        self.subscriber_max_bytes = subscriber_max_bytes
        self.coalesce_max_bytes = coalesce_max_bytes
        self.heartbeat_seconds = heartbeat_seconds
        self.tombstone_max = tombstone_max
        self.tombstone_ttl_seconds = tombstone_ttl_seconds
        self.tombstone_tail_events = tombstone_tail_events
        self._turns: dict[TurnKey, TurnRecord] = {}
        self._tombstones: OrderedDict[TurnKey, TurnTombstone] = OrderedDict()
        self._orphan_cleanups: set[asyncio.Task[Any]] = set()

    def reserve(self, key: TurnKey, *, run_id: str | None = None) -> TurnRecord | None:
        """Atomically reserve an active turn slot; returns ``None`` if already occupied."""
        if key in self._turns:
            return None
        self._tombstones.pop(key, None)
        record = TurnRecord(
            key=key,
            session_id=key[1],
            run_id=run_id or uuid.uuid4().hex,
            ring=deque(maxlen=self.ring_max_events),
        )
        self._turns[key] = record
        return record

    def release_placeholder(self, key: TurnKey, record: TurnRecord) -> None:
        """Release a turn placeholder if it still owns ``key`` and wake any attached listeners."""
        record.cancelled = True
        record.closed = True
        if self._turns.get(key) is record:
            self._turns.pop(key, None)
        for sub in list(record.subscribers):
            sub.closed = True
            sub.items.append(None)
            sub.wake.set()
        record.subscribers.clear()

    def get(self, key: TurnKey) -> TurnRecord | None:
        return self._turns.get(key)

    def find_by_session(
        self,
        session_id: str,
        project: Path | str | None = None,
        *,
        tenant_id: str = "",
        user_id: str = "",
    ) -> tuple[TurnRecord | None, bool]:
        """Resolve an active turn by exact ``(project, session_id[, tenant, user])`` or unambiguous ``session_id``."""
        from ..user_scope import resolve_user_key

        tid, uid = resolve_user_key(user_id=user_id or None, tenant_id=tenant_id or None)
        if project is not None:
            return self._turns.get(make_turn_key(project, session_id, tenant_id=tid, user_id=uid)), False
        matches = [
            rec
            for key, rec in self._turns.items()
            if key[1] == session_id and (not uid or (len(key) == 4 and key[2] == tid and key[3] == uid))
        ]
        if not matches:
            return None, False
        if len(matches) > 1:
            return None, True
        return matches[0], False

    def all_active(self) -> list[TurnRecord]:
        return list(self._turns.values())

    def track_orphan_cleanup(self, task: asyncio.Task[Any]) -> None:
        """Keep a reference to background cleanup tasks triggered by cancelled initializations."""
        self._orphan_cleanups.add(task)
        task.add_done_callback(self._orphan_cleanups.discard)

    async def drain_orphan_cleanups(self) -> None:
        tasks = list(self._orphan_cleanups)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _make_resync_frame(
        self,
        *,
        session_id: str,
        reason: str,
        run_id: str = "",
        earliest_seq: int = 0,
        last_seq: int = 0,
        status: str = "",
        pending_permissions: list[dict[str, Any]] | None = None,
    ) -> HubFrame:
        payload: dict[str, Any] = {
            "session_id": session_id,
            "reason": reason,
            "run_id": run_id,
            "earliest_seq": earliest_seq,
            "last_seq": last_seq,
        }
        if status:
            payload["status"] = status
        if pending_permissions is not None:
            payload["pending_permissions"] = pending_permissions
        encoded = format_sse_frame("resync_required", payload)
        return HubFrame(
            seq=last_seq,
            event="resync_required",
            payload=payload,
            encoded=encoded,
            is_control=True,
            size_bytes=len(encoded),
        )

    def publish(self, record: TurnRecord, event_name: str, payload: dict[str, Any]) -> HubFrame:
        """Append a sequenced event to the turn ring and fan out non-blockingly to subscribers."""
        record.seq += 1
        seq = record.seq
        stamped = {
            **payload,
            "sent_ms": time.time_ns() // 1_000_000,
            "run_id": record.run_id,
            "session_id": record.session_id,
            "seq": seq,
        }
        encoded = format_sse_frame(event_name, stamped, event_id=seq)
        frame = HubFrame(
            seq=seq,
            event=event_name,
            payload=stamped,
            encoded=encoded,
            is_control=event_name in CONTROL_EVENTS,
            size_bytes=len(encoded),
        )
        record.ring.append(frame)
        record.last_seq = seq
        if event_name == "done":
            record.terminal_status = ("cancelled" if stamped.get("cancelled") else
                                      "error" if stamped.get("failed") else "completed")
        elif event_name == "error":
            record.terminal_status = "error"
        for sub in list(record.subscribers):
            self._enqueue_subscriber(record, sub, frame)
        return frame

    def _evict_subscriber(self, record: TurnRecord, sub: Subscriber, reason: str) -> None:
        if sub.evicted:
            return
        sub.evicted = True
        record.subscribers.discard(sub)
        sub.items.clear()
        sub.total_bytes = 0
        earliest = record.ring[0].seq if record.ring else 0
        resync = self._make_resync_frame(
            session_id=record.session_id,
            reason=reason,
            run_id=record.run_id,
            earliest_seq=earliest,
            last_seq=record.last_seq,
            status=record.terminal_status or "running",
            pending_permissions=record.pending_permission_payloads(),
        )
        sub.items.append(resync)
        sub.items.append(None)
        sub.total_bytes = resync.size_bytes
        sub.wake.set()

    def _enqueue_subscriber(self, record: TurnRecord, sub: Subscriber, frame: HubFrame) -> None:
        if sub.evicted or sub.closed:
            record.subscribers.discard(sub)
            return
        if not frame.is_control and sub.items:
            last = sub.items[-1]
            if last is not None and not last.is_control:
                kind_prev = _plain_agent_kind(last.event, last.payload)
                kind_curr = _plain_agent_kind(frame.event, frame.payload)
                if kind_prev is not None and kind_prev == kind_curr:
                    prev_text = str(last.payload[kind_prev])
                    curr_text = str(frame.payload[kind_curr])
                    merged_text = prev_text + curr_text
                    if len(merged_text.encode("utf-8")) <= self.coalesce_max_bytes:
                        merged_payload = {
                            **last.payload,
                            kind_curr: merged_text,
                            "seq": frame.seq,
                            "first_seq": last.payload.get("first_seq", last.seq),
                        }
                        encoded = format_sse_frame("agent", merged_payload, event_id=frame.seq)
                        merged = HubFrame(
                            seq=frame.seq,
                            event="agent",
                            payload=merged_payload,
                            encoded=encoded,
                            is_control=False,
                            size_bytes=len(encoded),
                        )
                        size = sub.total_bytes - last.size_bytes + merged.size_bytes
                        if size > self.subscriber_max_bytes:
                            self._evict_subscriber(record, sub, "slow_consumer")
                            return
                        sub.total_bytes = size
                        sub.items[-1] = merged
                        sub.wake.set()
                        return
        if (
            len(sub.items) >= self.subscriber_max_events
            or sub.total_bytes + frame.size_bytes > self.subscriber_max_bytes
        ):
            self._evict_subscriber(record, sub, "slow_consumer")
            return
        sub.items.append(frame)
        sub.total_bytes += frame.size_bytes
        sub.wake.set()

    def prune_tombstones(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        expired = [
            key
            for key, stone in self._tombstones.items()
            if ts - stone.finished_at > self.tombstone_ttl_seconds
        ]
        for key in expired:
            self._tombstones.pop(key, None)
        while len(self._tombstones) > self.tombstone_max:
            self._tombstones.popitem(last=False)

    def get_tombstone(self, key: TurnKey) -> TurnTombstone | None:
        self.prune_tombstones()
        return self._tombstones.get(key)

    def close_turn(self, record: TurnRecord, *, status: str | None = None) -> None:
        """Finalize an active turn, store a bounded tombstone, and signal EOF to subscribers."""
        if record.closed:
            return
        record.closed = True
        if self._turns.get(record.key) is record:
            self._turns.pop(record.key, None)
        terminal_frame: HubFrame | None = None
        for frame in reversed(record.ring):
            if frame.event in {"done", "error"}:
                terminal_frame = frame
                break
        final_status = status or record.terminal_status or ("cancelled" if record.cancelled else "completed")
        tail_items = list(record.ring)[-self.tombstone_tail_events:]
        stone = TurnTombstone(
            key=record.key,
            session_id=record.session_id,
            run_id=record.run_id,
            status=final_status,
            last_seq=record.last_seq,
            terminal_frame=terminal_frame,
            tail_ring=deque(tail_items, maxlen=self.tombstone_tail_events),
            finished_at=time.monotonic(),
        )
        self._tombstones.pop(record.key, None)
        self._tombstones[record.key] = stone
        self.prune_tombstones()
        for sub in list(record.subscribers):
            if not sub.evicted and not sub.closed:
                sub.items.append(None)
                sub.wake.set()
        record.subscribers.clear()
        record.pending_permissions.clear()
        record.service = None
        record.task = None

    def subscribe_new_turn(self, record: TurnRecord) -> Subscriber:
        """Attach the initial subscriber for a newly activated turn before ``_run_turn`` starts."""
        sub = Subscriber()
        if record.closed:
            sub.items.append(None)
            sub.wake.set()
        else:
            record.subscribers.add(sub)
        return sub

    def resolve_attach(
        self,
        key: TurnKey,
        *,
        run_id: str | None = None,
        after: int = 0,
    ) -> tuple[TurnRecord | None, Subscriber | None, list[HubFrame], HubFrame | None]:
        """Atomically attach to an active turn, replay a tombstone, or return ``resync_required``.

        Runs with zero ``await``s so replay snapshot + live subscription never miss or duplicate events.
        """
        turn = self._turns.get(key)
        if turn is not None:
            earliest = turn.ring[0].seq if turn.ring else 0
            if run_id and run_id != turn.run_id:
                return (
                    None,
                    None,
                    [],
                    self._make_resync_frame(
                        session_id=turn.session_id,
                        reason="run_mismatch",
                        run_id=turn.run_id,
                        earliest_seq=earliest,
                        last_seq=turn.last_seq,
                        pending_permissions=turn.pending_permission_payloads(),
                    ),
                )
            if after > turn.last_seq:
                return (
                    None,
                    None,
                    [],
                    self._make_resync_frame(
                        session_id=turn.session_id,
                        reason="cursor_ahead",
                        run_id=turn.run_id,
                        earliest_seq=earliest,
                        last_seq=turn.last_seq,
                        pending_permissions=turn.pending_permission_payloads(),
                    ),
                )
            if turn.ring and after < earliest - 1:
                return (
                    None,
                    None,
                    [],
                    self._make_resync_frame(
                        session_id=turn.session_id,
                        reason="cursor_evicted",
                        run_id=turn.run_id,
                        earliest_seq=earliest,
                        last_seq=turn.last_seq,
                        pending_permissions=turn.pending_permission_payloads(),
                    ),
                )
            replay = [f for f in turn.ring if f.seq > after]
            sub = Subscriber()
            if turn.closed:
                sub.items.append(None)
                sub.wake.set()
            else:
                turn.subscribers.add(sub)
            return (turn, sub, replay, None)

        stone = self.get_tombstone(key)
        if stone is not None:
            earliest = stone.tail_ring[0].seq if stone.tail_ring else stone.last_seq
            if run_id and run_id != stone.run_id:
                return (
                    None,
                    None,
                    [],
                    self._make_resync_frame(
                        session_id=stone.session_id,
                        reason="run_mismatch",
                        run_id=stone.run_id,
                        earliest_seq=earliest,
                        last_seq=stone.last_seq,
                        status=stone.status,
                    ),
                )
            if after > stone.last_seq:
                return (
                    None,
                    None,
                    [],
                    self._make_resync_frame(
                        session_id=stone.session_id,
                        reason="cursor_ahead",
                        run_id=stone.run_id,
                        earliest_seq=earliest,
                        last_seq=stone.last_seq,
                        status=stone.status,
                    ),
                )
            if after == stone.last_seq:
                if stone.terminal_frame is not None:
                    term_payload = {**stone.terminal_frame.payload, "already_finished": True}
                    encoded = format_sse_frame(
                        stone.terminal_frame.event,
                        term_payload,
                        event_id=stone.terminal_frame.seq,
                    )
                    term_copy = HubFrame(
                        seq=stone.terminal_frame.seq,
                        event=stone.terminal_frame.event,
                        payload=term_payload,
                        encoded=encoded,
                        is_control=True,
                        size_bytes=len(encoded),
                    )
                    return (None, None, [term_copy], None)
                return (
                    None,
                    None,
                    [],
                    self._make_resync_frame(
                        session_id=stone.session_id,
                        reason="turn_finished",
                        run_id=stone.run_id,
                        earliest_seq=earliest,
                        last_seq=stone.last_seq,
                        status=stone.status,
                    ),
                )
            if stone.tail_ring and after >= earliest - 1:
                replay = [f for f in stone.tail_ring if f.seq > after]
                return (None, None, replay, None)
            tail = [stone.terminal_frame] if stone.terminal_frame is not None else []
            return (
                None,
                None,
                tail,
                self._make_resync_frame(
                    session_id=stone.session_id,
                    reason="turn_finished",
                    run_id=stone.run_id,
                    earliest_seq=earliest,
                    last_seq=stone.last_seq,
                    status=stone.status,
                ),
            )

        return (
            None,
            None,
            [],
            self._make_resync_frame(
                session_id=key[1],
                reason="no_active_turn",
                last_seq=0,
            ),
        )

    def unsubscribe(self, record: TurnRecord | None, sub: Subscriber | None) -> None:
        """Detach a single subscriber without affecting the running turn or other subscribers."""
        if sub is None:
            return
        sub.closed = True
        if record is not None:
            record.subscribers.discard(sub)

    async def stream_events(
        self,
        record: TurnRecord | None,
        sub: Subscriber | None,
        replay: list[HubFrame] = (),  # type: ignore[assignment]
        single_control: HubFrame | None = None,
    ) -> AsyncIterator[bytes]:
        """Yield SSE frames with ``retry:``, replay backlog, live updates, and 15s keepalive pings."""
        try:
            yield f"retry: {SSE_RETRY_MS}\n\n".encode("utf-8")
            if single_control is not None:
                yield single_control.encoded
                for frame in replay:
                    yield frame.encoded
                return
            for frame in replay:
                yield frame.encoded
            if sub is None:
                return
            while True:
                while sub.items:
                    item = sub.items.popleft()
                    if item is None:
                        return
                    sub.total_bytes = max(0, sub.total_bytes - item.size_bytes)
                    yield item.encoded
                if sub.evicted or sub.closed:
                    return
                sub.wake.clear()
                if sub.items:
                    continue
                try:
                    await asyncio.wait_for(sub.wake.wait(), timeout=self.heartbeat_seconds)
                except asyncio.TimeoutError:
                    yield b": ping\n\n"
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            self.unsubscribe(record, sub)
