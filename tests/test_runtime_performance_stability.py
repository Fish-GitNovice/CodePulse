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


def test_writer_batches_fsync_on_stream_append_while_keeping_immediate_visibility(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", "")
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


def test_patch_message_preserves_prefix_identities_and_token_anchor(tmp_path):
    from codepulse.execution import ExecutionJournal

    conv = Conversation()
    conv.add_user('question 1')
    conv.add_assistant('answer 1')
    conv.add_user('question 2')
    conv.add_assistant('answer 2')
    conv.estimate_tokens()
    conv._anchor_input_tokens = 1234
    conv._anchor_units = conv._units
    prefix_before = list(conv.history[:3])

    journal = ExecutionJournal(tmp_path)
    try:
        run_id = journal.begin(conv.messages(), {'mode': 'test'})
        conv.patch_message(-1, completion_report={'status': 'completed', 'delivery': ['ok']})
        assert [m is old for m, old in zip(conv.history[:3], prefix_before)]
        assert conv.history[-1].completion_report == {'status': 'completed', 'delivery': ['ok']}
        assert conv._anchor_input_tokens == 1234

        with patch('codepulse.sessions._message_to_dict', wraps=sessions._message_to_dict) as spy:
            journal.checkpoint(run_id, conv.messages(), status='completed', report={'status': 'completed'})
        # Prefix 0..2 object identities were preserved, so only the patched trailing message is re-serialized.
        assert spy.call_count == 1
    finally:
        journal.close()


def test_execution_journal_reuses_sqlite_connection_and_skips_processed_steering(tmp_path):
    import sqlite3
    from codepulse.execution import ExecutionJournal

    real_connect = sqlite3.connect
    connect_calls = 0

    def counted_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return real_connect(*args, **kwargs)

    with patch('codepulse.execution.sqlite3.connect', side_effect=counted_connect):
        journal = ExecutionJournal(tmp_path)
        try:
            conv = Conversation()
            conv.add_user('hello')
            run_id = journal.begin(conv.messages(), {})
            sid = journal.accept_steering(run_id, 'follow up')
            conv.add_user('follow up', turn_status='', steering_id=sid)
            journal.checkpoint(run_id, conv.messages())
            conv.add_assistant('done')
            journal.checkpoint(run_id, conv.messages(), status='completed')
            assert connect_calls == 1
            assert sid in journal._processed_steering
        finally:
            journal.close()


def test_mcp_server_rows_loads_servers_once(tmp_path):
    from codepulse.desktop.settings import desktop_mcp

    with patch('codepulse.desktop.settings.desktop_mcp.load_mcp_servers', wraps=desktop_mcp.load_mcp_servers) as spy:
        desktop_mcp.mcp_server_rows(tmp_path, user_config=tmp_path / 'user.yaml', trust_path=tmp_path / 'trust.yaml')
    assert spy.call_count == 1


def test_patch_message_when_units_unwarmed_invalidates_cleanly():
    conv = Conversation()
    conv.add_user('hello')
    conv.add_assistant('world')
    conv._units = None
    conv._units_list = 0
    conv.patch_message(-1, turn_status='completed')
    assert conv.history[-1].turn_status == 'completed'
    assert conv.units() > 0


def test_desktop_turn_overlaps_mcp_connect_and_provider_setup(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from codepulse.agent import Event
    from codepulse.config import ProviderConfig
    from codepulse.desktop import desktop_events
    from codepulse.desktop.shell import desktop_loop

    loop = asyncio.new_event_loop()
    mcp_entered = asyncio.Event()
    provider_started = asyncio.Event()
    overlapped = False

    class Client:
        async def close(self):
            pass

        def is_closed(self):
            return False

        def with_options(self, **kwargs):
            return self

    class MCP:
        def __init__(self, *args, **kwargs):
            self.manager = SimpleNamespace(servers=[], clients={}, errors={})

        def connection_key(self):
            return 'k'

        def can_reuse(self, resource):
            return True

        def reuse(self, resource):
            pass

        async def connect(self):
            mcp_entered.set()
            await asyncio.wait_for(provider_started.wait(), timeout=0.5)

        async def close(self):
            pass

    def fake_provider(config):
        nonlocal overlapped
        if mcp_entered.is_set():
            overlapped = True
        loop.call_soon_threadsafe(provider_started.set)
        return SimpleNamespace(_client=Client())

    class FakeAgent:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self, conversation):
            yield Event(done=True)

    pool = ConnectionPool()
    backend = SimpleNamespace(connections=pool, background_active=lambda: False, release_resources=lambda *r: asyncio.sleep(0))
    identity = SimpleNamespace(project=tmp_path, session_id='overlap', generation='', turn_id='')
    config = ProviderConfig(name='test', model='main', protocol='openai', api_key='offline')
    worker = SimpleNamespace(
        project=tmp_path, providers=[config], provider_index=0, conversation=Conversation(),
        session_id='overlap', messages=desktop_events.EventQueue(lambda: identity),
        project_backend=backend, permission_mode='bypassPermissions',
        _ask_permission=lambda request: None, _subagent_host=lambda: SimpleNamespace(),
        _submit_worker=loop.run_until_complete,
    )
    worker.conversation.add_user('hello')
    monkeypatch.setattr(desktop_loop, 'DesktopMCP', MCP)
    monkeypatch.setattr(desktop_loop, 'Agent', FakeAgent)
    monkeypatch.setattr(desktop_loop, 'new_provider', fake_provider)
    monkeypatch.setattr(desktop_loop, 'summary_provider_for', lambda cfg: None)
    try:
        desktop_loop.TurnRunner._run_turn(worker)
        assert overlapped
    finally:
        loop.run_until_complete(pool.close())
        loop.close()
