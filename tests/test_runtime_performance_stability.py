"""Concurrency, persistence, and serialization performance stability regressions."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import codepulse.sessions as sessions
from codepulse.conversation import Conversation
from codepulse.llm import Message, Request, System
from codepulse.llm import tools as llm_tools
from codepulse.request_trace import TurnTrace, record_transport
from codepulse.session.controller import SessionController
from codepulse.session.resources import ConnectionPool


class _AsyncResource:
    def __init__(self, label: str, *, close_gate: asyncio.Event | None = None,
                 close_entered: asyncio.Event | None = None) -> None:
        self.label = label
        self.closes = 0
        self._close_gate = close_gate
        self._close_entered = close_entered

    async def close(self) -> None:
        self.closes += 1
        if self._close_entered is not None:
            self._close_entered.set()
        if self._close_gate is not None:
            await self._close_gate.wait()


def test_connection_pool_does_not_block_other_kinds_during_slow_connect_or_close():
    async def check() -> None:
        pool = ConnectionPool()
        mcp_entered = asyncio.Event()
        mcp_release = asyncio.Event()
        close_entered = asyncio.Event()
        close_release = asyncio.Event()
        orphaned = _AsyncResource('orphan')

        async def slow_mcp() -> _AsyncResource:
            mcp_entered.set()
            await mcp_release.wait()
            return _AsyncResource('mcp', close_entered=close_entered, close_gate=close_release)

        async def fast_llm() -> _AsyncResource:
            return _AsyncResource('llm')

        mcp_task = asyncio.create_task(pool.acquire('mcp', 'slow-mcp', slow_mcp))
        await mcp_entered.wait()
        # LLM acquisition must not wait behind an in-flight slow MCP startup.
        llm_lease = await asyncio.wait_for(pool.acquire('llm', 'fast-llm', fast_llm), timeout=0.5)
        assert llm_lease.resource.label == 'llm'

        mcp_release.set()
        mcp_lease = await mcp_task
        # Retiring the slow MCP lease and running its slow close must not stall LLM acquire.
        mcp_new = await pool.acquire('mcp', 'new-mcp', lambda: asyncio.sleep(0, result=_AsyncResource('new-mcp')))
        release_task = asyncio.create_task(pool.release([mcp_lease]))
        await close_entered.wait()

        second_llm = await asyncio.wait_for(pool.acquire('llm', 'fast-llm', fast_llm), timeout=0.5)
        assert second_llm.resource is llm_lease.resource

        close_release.set()
        await release_task

        # If pool closes while a factory is mid-flight, the new resource is cleanly closed.
        close_gate = asyncio.Event()
        in_flight_entered = asyncio.Event()

        async def pending_orphan() -> _AsyncResource:
            in_flight_entered.set()
            await close_gate.wait()
            return orphaned

        late_task = asyncio.create_task(pool.acquire('mcp', 'late', pending_orphan))
        await in_flight_entered.wait()
        await pool.release([llm_lease, second_llm, mcp_new])
        await pool.close()
        close_gate.set()
        try:
            await late_task
            raise AssertionError('Expected RuntimeError on closed pool')
        except RuntimeError:
            pass
        assert orphaned.closes == 1

    asyncio.run(check())


def test_connection_pool_coalesces_concurrent_identical_acquires():
    async def check() -> None:
        pool = ConnectionPool()
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def shared_factory() -> _AsyncResource:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return _AsyncResource('shared')

        t1 = asyncio.create_task(pool.acquire('mcp', 'shared-cmd', shared_factory))
        await entered.wait()
        t2 = asyncio.create_task(pool.acquire('mcp', 'shared-cmd', shared_factory))
        await asyncio.sleep(0)
        release.set()
        l1, l2 = await asyncio.gather(t1, t2)
        assert calls == 1
        assert l1 is l2 and l1.users == 2
        await pool.release([l1, l2])
        await pool.close()

    asyncio.run(check())


def test_writer_batches_fsync_on_stream_append_while_keeping_immediate_visibility(tmp_path):
    fsync_calls = []
    real_fsync = sessions.os.fsync

    def tracked_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    with patch.object(sessions.os, 'fsync', side_effect=tracked_fsync):
        writer = sessions.Writer(tmp_path, 'batch-sync')
        for index in range(5):
            writer.append(Message('user' if index % 2 == 0 else 'assistant', f'msg {index}'))
        assert fsync_calls == []
        _, loaded = sessions.load_session(str(tmp_path), 'batch-sync')
        assert [m.content for m in loaded.messages()] == [f'msg {i}' for i in range(5)]

        writer.flush()
        assert len(fsync_calls) == 1
        # Repeated flush without dirty writes is a no-op.
        writer.flush()
        assert len(fsync_calls) == 1

        writer.append(Message('user', 'final'))
        assert len(fsync_calls) == 1
        writer.close()
        assert len(fsync_calls) == 2


def test_controller_ensure_writer_skips_reload_when_empty_or_synced(tmp_path):
    loads = []
    real_load = sessions.load_session

    def counted_load(*args, **kwargs):
        loads.append(args)
        return real_load(*args, **kwargs)

    controller = SessionController(tmp_path)
    try:
        with patch.object(sessions, 'load_session', side_effect=counted_load):
            controller.ensure_writer(model='m1', provider='p1')
            assert loads == []
            controller.submit_user('hello world')
            controller.save()
    finally:
        controller.close()

    sid = controller.session_id
    _, restored = real_load(str(tmp_path), sid)
    reopened = SessionController(tmp_path)
    try:
        reopened.bind(tmp_path, restored, sid, synced=True)
        with patch.object(sessions, 'load_session', side_effect=counted_load):
            reopened.ensure_writer(model='m1', provider='p1')
            assert loads == []
    finally:
        reopened.close()


def test_conversation_notify_avoids_history_deepcopy_and_isolates_list():
    captured = []
    m0 = Message('user', 'first')
    conv = Conversation(history=[m0], on_replace=lambda msgs: captured.append(msgs))
    replacement = [m0, Message('assistant', 'second')]
    conv.replace_messages(replacement)
    assert len(captured) == 1
    assert captured[0][0] is m0
    captured[0].clear()
    assert len(conv.history) == 2


def test_build_tool_definitions_reuses_strict_schema_results():
    definitions = [{
        'name': 'sample_tool',
        'description': 'A sample tool',
        'input_schema': {
            'type': 'object',
            'properties': {'path': {'type': 'string'}, 'limit': {'type': 'integer'}},
            'required': ['path'],
            'additionalProperties': False,
        },
    }]
    llm_tools._TOOL_DEFS_CACHE.clear()
    strict_calls = 0
    real_strict = llm_tools.strict_schema

    def counted_strict(schema):
        nonlocal strict_calls
        strict_calls += 1
        return real_strict(schema)

    with patch.object(llm_tools, 'strict_schema', side_effect=counted_strict):
        first = llm_tools.build_tool_definitions(definitions, 'openai', strict=True)
        second = llm_tools.build_tool_definitions(definitions, 'openai', strict=True)
    assert strict_calls == 1
    assert first == second and first is not second


def test_turn_trace_transport_reuses_unchanged_item_hashes(tmp_path):
    trace = TurnTrace(Path(tmp_path))
    tools = [{'name': f't{i}', 'description': f'Tool {i}',
              'input_schema': {'type': 'object', 'properties': {'x': {'type': 'string'}}}}
             for i in range(6)]
    request = Request(messages=[Message('user', f'u{i}') for i in range(10)], system=System('sys', 'env'), tools=tools)
    payload_items = [{'role': 'user', 'content': f'item {i}'} for i in range(10)]
    built_tools = llm_tools.build_tool_definitions(tools, 'openai')

    digested = []
    import codepulse.request_trace as rt
    real_digest = rt.digest

    def counted_digest(val):
        digested.append(val)
        return real_digest(val)

    with patch.object(rt, 'digest', side_effect=counted_digest):
        trace.begin(request, 1)
        record_transport(request, {'instructions': 'sys', 'tools': built_tools, 'input': payload_items}, 'openai')
        first_round = len(digested)
        digested.clear()

        trace.begin(request, 2)
        record_transport(request, {
            'instructions': 'sys',
            'tools': built_tools,
            'input': payload_items + [{'role': 'assistant', 'content': 'new item'}],
        }, 'openai')
        second_round = len(digested)

    # Second iteration only hashes the 1 new input item + dynamic fields, not all 10 items + 6 tools.
    assert second_round < first_round
    records = [json.loads(line) for line in trace.path.read_text(encoding='utf-8').splitlines()]
    transports = [r for r in records if r['event'] == 'transport']
    assert transports[1]['shared_input_items'] == 10
