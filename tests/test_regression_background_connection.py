import asyncio
from types import SimpleNamespace as NS

import pytest


@pytest.mark.parametrize("scenario", ["unchanged", "foreground", "other_changed"])
def test_background_mcp(tmp_path, scenario, monkeypatch):
    import sys

    import yaml

    from codepulse.conversation import Conversation
    from codepulse.desktop.settings.desktop_mcp import DesktopMCP, refresh_window_mcp
    from codepulse.session.backends import ProjectBackend
    from codepulse.tool import new_default_registry

    monkeypatch.chdir(tmp_path)
    (tmp_path / "fixture.py").write_text(
        """
import json,sys
for line in sys.stdin:
    message=json.loads(line)
    if 'id' not in message:continue
    result={}
    if message.get('method')=='tools/list':
        result={'tools':[{'name':'lookup','description':'offline','inputSchema':{'type':'object','properties':{}}}]}
    if message.get('method')=='tools/call':
        result={'content':[{'type':'text','text':'found'}]}
    print(json.dumps(dict(jsonrpc='2.0',id=message['id'],result=result)),flush=True)
""",
        encoding="utf8",
    )
    item = dict(type="stdio", command=sys.executable, args=["fixture.py"])
    (tmp_path / ".codepulse.yaml").write_text(yaml.safe_dump({"mcp_servers": {"lookupA": item}}), encoding="utf8")

    async def approve(request):
        return "allow_once"

    async def run():
        backend = ProjectBackend(tmp_path)
        reg = new_default_registry(tmp_path)
        m = DesktopMCP(
            tmp_path, reg, approve, print, user_config=tmp_path / "absent.yaml", trust_path=tmp_path / "trust.yaml"
        )

        async def create():
            await m.connect()
            return m

        gate, ready = asyncio.Event(), asyncio.Event()
        responses = []
        pool = backend.connections
        loop = asyncio.get_running_loop()
        try:
            lease = await pool.acquire("mcp", m.connection_key(), create, reusable=m.can_reuse)
            assert m.manager.tools, m.manager.errors
            tool = m.manager.tools[0]
            assert reg.get(tool.name) and len(m.manager.tools) == 1
            first = await reg.execute(tool.name, {})
            assert not first.is_error and "found" in first.content

            class Worker:
                async def run_to_completion(self, conv, task, events):
                    ready.set()
                    await gate.wait()
                    responses.append(await reg.execute(tool.name, {}))
                    return responses[-1].content

            await backend.tasks.launch(
                Worker(), Conversation(), "worker", "read the same source twice", session_id="sample"
            )
            await asyncio.wait_for(ready.wait(), 4)
            assert backend.background_active()
            if scenario != "foreground":
                await pool.release([lease], background_active=backend.background_active())
            if scenario != "unchanged":
                refresh_window_mcp(NS(project_backend=backend, _worker_loop=loop), ["newB"])
                for _ in range(80):
                    if lease.retired:
                        break
                    await asyncio.sleep(0.01)
                assert lease.retired and not m.manager._closed
            gate.set()
            await asyncio.wait_for(backend.tasks.wait_all(), 7)
            assert len(responses) == 1
            if scenario == "foreground":
                await pool.release([lease])
            if scenario != "unchanged":
                for _ in range(120):
                    if m.manager._closed:
                        break
                    await asyncio.sleep(0.025)
                assert m.manager._closed
            assert not responses[0].is_error and "found" in responses[0].content
        finally:
            gate.set()
            await backend.close()
            await asyncio.sleep(0.08)

    asyncio.run(run())
