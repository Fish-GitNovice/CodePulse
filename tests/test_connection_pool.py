import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from codepulse.config import ProviderConfig
from codepulse.desktop.shell.desktop_runtime import pool_provider_client
from codepulse.session.resources import ConnectionPool


class Resource:
    def __init__(self):
        self.closes = 0

    async def close(self):
        self.closes += 1

    def is_closed(self):
        return bool(self.closes)


def test_model_roles_share_transport_across_turns_until_project_shutdown():
    async def check():
        pool = ConnectionPool()
        config = ProviderConfig(name='test', model='main', protocol='openai', api_key='offline')
        borrowed = []
        candidates = []
        for _ in range(2):
            leases = []
            for model in ['main', 'review', 'summary']:
                candidate = Resource()
                candidates.append(candidate)
                provider = SimpleNamespace(_client=candidate)
                assert await pool_provider_client(provider, replace(config, model=model), pool, leases)
                borrowed.append(provider._client)
            await pool.release(leases)
        assert all(client is candidates[0] for client in borrowed)
        assert candidates[0].closes == 0
        assert all(client.closes == 1 for client in candidates[1:])
        await pool.close()
        assert all(client.closes == 1 for client in candidates)
    asyncio.run(check())


@pytest.mark.parametrize('field,value', [('api_key', 'changed'), ('base_url', 'https://other.invalid'),
                                       ('timeout', 55), ('max_retries', 2), ('headers', {'x-test': 'new'})])
def test_role_transport_reuse_respects_connection_settings(field, value):
    async def check():
        pool = ConnectionPool()
        config = ProviderConfig(name='test', model='main', protocol='openai', api_key='offline')
        leases = []
        first, second = SimpleNamespace(_client=Resource()), SimpleNamespace(_client=Resource())
        await pool_provider_client(first, config, pool, leases)
        await pool_provider_client(second, replace(config, **{field: value}), pool, leases)
        assert first._client is not second._client
        assert first._client.closes == 0
        await pool.release(leases)
        assert first._client.closes == 1 and second._client.closes == 0
        await pool.close()
    asyncio.run(check())


@pytest.mark.parametrize('cancelled', [False, True])
def test_failed_pool_acquisition_closes_unowned_candidate(cancelled):
    async def check():
        class FailedPool:
            async def acquire(self, *args, **kwargs):
                raise asyncio.CancelledError() if cancelled else RuntimeError('closed pool')
        provider = SimpleNamespace(_client=Resource())
        leases = []
        with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
            await pool_provider_client(provider, SimpleNamespace(), FailedPool(), leases)
        assert provider._client.closes == 1 and not leases
    asyncio.run(check())


@pytest.mark.parametrize('failed_turn', [False, True])
def test_desktop_turn_cleanup_retains_all_pooled_model_roles(tmp_path, monkeypatch, failed_turn):
    from codepulse.desktop import desktop_events
    from codepulse.desktop.shell import desktop_loop
    from codepulse.agent import Event
    from codepulse.conversation import Conversation

    clients, roles = [], []
    class Client(Resource):
        def with_options(self, **kwargs):
            return self
    def new_provider(config):
        client = Client()
        clients.append(client)
        return SimpleNamespace(_client=client)
    class MCP:
        def __init__(self, *args, **kwargs):
            self.manager = SimpleNamespace(servers=[], clients={}, errors={})
        def connection_key(self):
            return 'offline'
        def can_reuse(self, resource):
            return True
        def reuse(self, resource):
            pass
        async def connect(self):
            pass
        async def close(self):
            pass
    class Agent:
        def __init__(self, provider, registry, *args, summary_provider=None, reply_review_provider=None, **kwargs):
            roles.extend([provider, reply_review_provider, summary_provider])
        async def run(self, conversation):
            if failed_turn:
                raise RuntimeError('offline failure')
            yield Event(done=True)
    async def release_resources(*resources):
        assert all(resource is None for resource in resources)
    config = ProviderConfig(name='test', model='main', protocol='openai', api_key='offline', summary_model='summary')
    pool = ConnectionPool()
    backend = SimpleNamespace(connections=pool, background_active=lambda: False, release_resources=release_resources)
    identity = SimpleNamespace(project=tmp_path, session_id='pooled-turn', generation='', turn_id='')
    loop = asyncio.new_event_loop()
    worker = SimpleNamespace(project=tmp_path, providers=[config], provider_index=0, conversation=Conversation(),
                             session_id='pooled-turn', messages=desktop_events.EventQueue(lambda: identity),
                             project_backend=backend, permission_mode='bypassPermissions',
                             _ask_permission=lambda request: None, _subagent_host=lambda: SimpleNamespace(),
                             _submit_worker=loop.run_until_complete)
    monkeypatch.setattr(desktop_loop, 'DesktopMCP', MCP)
    monkeypatch.setattr(desktop_loop, 'Agent', Agent)
    monkeypatch.setattr(desktop_loop, 'new_provider', new_provider)
    monkeypatch.setattr(desktop_loop, 'summary_provider_for', new_provider)
    try:
        for _ in range(2):
            worker.conversation.add_user('offline task')
            desktop_loop.TurnRunner._run_turn(worker)
        assert len(roles) == 6 and all(role._client is clients[0] for role in roles)
        assert clients[0].closes == 0
        assert all(client.closes == 1 for client in clients[1:])
    finally:
        loop.run_until_complete(pool.close())
        loop.close()
    assert all(client.closes == 1 for client in clients)


def test_same_connection_is_reused_and_closed_on_project_shutdown():
    async def check():
        pool = ConnectionPool()
        created = []
        async def factory():
            item = Resource()
            created.append(item)
            return item
        first = await pool.acquire('llm', 'a', factory)
        await pool.release([first])
        second = await pool.acquire('llm', 'a', factory)
        assert first.resource is second.resource and len(created) == 1
        await pool.release([second])
        assert created[0].closes == 0
        await pool.close()
        await pool.close()
        assert created[0].closes == 1
    asyncio.run(check())


def test_changed_configuration_retires_only_unborrowed_connections():
    async def check():
        pool = ConnectionPool()
        async def factory():
            return Resource()
        old = await pool.acquire('mcp', 'old-command', factory)
        current = await pool.acquire('mcp', 'new-command', factory)
        await pool.release([current])
        assert old.resource.closes == 0
        await pool.release([old])
        assert old.resource.closes == 1 and current.resource.closes == 0
        await pool.close()
        assert current.resource.closes == 1
    asyncio.run(check())


def test_background_agents_keep_retired_connections_until_safe_cleanup():
    async def check():
        pool = ConnectionPool()
        async def factory():
            return Resource()
        old = await pool.acquire('llm', 'old-key', factory)
        current = await pool.acquire('llm', 'new-key', factory)
        await pool.release([old, current], background_active=True)
        assert old.resource.closes == 0
        await pool.release([], background_active=False)
        assert old.resource.closes == 1 and current.resource.closes == 0
        await pool.close()
    asyncio.run(check())


def test_unhealthy_connection_is_replaced_and_failed_factory_keeps_old_lease():
    async def check():
        pool = ConnectionPool()
        async def factory():
            return Resource()
        old = await pool.acquire('mcp', 'same', factory)
        replacement = await pool.acquire('mcp', 'same', factory, reusable=lambda _: False)
        assert replacement.resource is not old.resource
        async def fail():
            raise RuntimeError('connect failed')
        try:
            await pool.acquire('mcp', 'broken', fail)
        except RuntimeError:
            pass
        still_current = await pool.acquire('mcp', 'same', factory)
        assert still_current.resource is replacement.resource
        await pool.release([old, replacement, still_current])
        await pool.close()
    asyncio.run(check())


def test_desktop_provider_preserves_pooled_openai_client_identity():
    from codepulse.desktop.shell.desktop_runtime import DesktopProvider, desktop_transport_config
    from codepulse.llm.openai_provider import OpenAIProvider

    async def check():
        pool = ConnectionPool()
        config = ProviderConfig(name='test', model='gpt-5.2', protocol='openai', api_key='offline')
        transport_cfg = desktop_transport_config(config)
        leases = []
        first_raw = OpenAIProvider(transport_cfg)
        second_raw = OpenAIProvider(transport_cfg)
        await pool_provider_client(first_raw, transport_cfg, pool, leases)
        await pool_provider_client(second_raw, transport_cfg, pool, leases)
        first = DesktopProvider(first_raw, config)
        second = DesktopProvider(second_raw, config)
        assert first.provider._client is leases[0].resource
        assert second.provider._client is leases[0].resource
        assert first._first_event_timeout == 300.0
        assert first._idle_timeout == 120.0
        assert first.provider._client.max_retries == 0
        assert first.provider._client.timeout == 600.0
        await pool.release(leases)
        await pool.close()

    asyncio.run(check())
