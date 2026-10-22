import asyncio

from codepulse.session.resources import ConnectionPool


class Resource:
    def __init__(self):
        self.closes = 0

    async def close(self):
        self.closes += 1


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
