import asyncio

import pytest
from test_team import runtime, settled, wait_for

from codepulse.background import background_scope
from codepulse.conversation import Conversation
from codepulse.team import TeamManager
from codepulse.team.tools import SendMessageTool, TeamDeleteTool


@pytest.mark.parametrize("case", ["same", "other", "full", "stopped", "broadcast_ok"])
def test_dispatch(tmp_path, case):
    async def run():
        mgr, rt, p = runtime(tmp_path)
        t = mgr.create("desk", "in-process")
        release = asyncio.Event()

        async def send(to, msg, kind="text"):
            return await SendMessageTool(mgr).execute(dict(team="desk", to=to, message=msg, type=kind))

        try:
            with background_scope(tmp_path, "A"):
                await rt.spawn("desk", "alice", "draft a plan")
                await settled(rt)
                assert t.resolve("alice").status == "idle"
                if case in ("stopped", "broadcast_ok"):
                    await rt.spawn("desk", "bob", "review")
                    await settled(rt)
                    if case == "stopped":
                        shut = await send("bob", "stop", "shutdown_request")
                        assert not shut.is_error and t.resolve("bob").status == "stopped"
                    r = await send("*", "ACTIVE_PEERS_ONLY")
                    await settled(rt)
                    seen = sum("ACTIVE_PEERS_ONLY" in str(q.messages) for q in p.requests)
                    assert seen == (1 if case == "stopped" else 2)
                    return
                if case == "full":
                    rt.tasks.max_pending = 1

                    class Other:
                        async def run_to_completion(self, *args):
                            await release.wait()
                            return "freed"

                    await rt.tasks.launch(Other(), Conversation(), "other", "other work")
                with background_scope(tmp_path, "B" if case == "other" else "A"):
                    r = await send("alice", "OLD_REQUEST")
                if case != "same":
                    assert r.is_error
                    assert "OLD_REQUEST" not in [msg.text for msg in t.mailbox("alice").read()]
                release.set()
                await settled(rt)
                if case == "same":
                    assert not r.is_error and "OLD_REQUEST" in str(p.requests[-1].messages)
                    return
                nxt = await send("alice", "NEW_REQUEST")
                await settled(rt)
                combined = str(p.requests[-1].messages)
                assert not nxt.is_error and "NEW_REQUEST" in combined
                assert not (r.is_error and "OLD_REQUEST" in combined)
        finally:
            release.set()
            await rt.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["local", "second"])
def test_delete_live(tmp_path, case):
    async def run():
        mgr, rt, p = runtime(tmp_path)
        t = mgr.create("desk", "in-process")
        p.gate = asyncio.Event()
        other = None
        try:
            data = await rt.spawn("desk", "alice", "wait")
            await wait_for(lambda: bool(p.requests))
            assert t.resolve("alice").active
            if case == "second":
                peer, other, _ = runtime(tmp_path)
            else:
                peer = mgr
            assert peer.require("desk").resolve("alice").active
            assert not rt.tasks.get(data["task_id"]).terminated
            r = await TeamDeleteTool(peer).execute(dict(name="desk"))
            assert r.is_error and t.directory.exists()
            p.gate.set()
            await settled(rt)
            assert not peer.require("desk").resolve("alice").active
            assert not (await TeamDeleteTool(peer).execute(dict(name="desk"))).is_error
        finally:
            p.gate.set()
            await settled(rt)
            if other:
                await other.close()
            await rt.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["ok", "damaged"])
def test_multi_inbox(tmp_path, case):
    mgr = TeamManager(tmp_path)
    a, b = [mgr.create(x, "in-process").mailbox("lead") for x in ["first", "second"]]
    a.send("alice", "FIRST_REPORT")
    b.send("bob", "SECOND_REPORT")
    payload = b.path.read_bytes()
    if case == "damaged":
        b.path.write_bytes(b"{")
    try:
        initial = mgr.drain_leads()
    except ValueError:
        initial = []
    if case == "damaged":
        b.path.write_bytes(payload)
    retry = mgr.drain_leads()
    seen = str(initial + retry)
    assert seen.count("FIRST_REPORT") == seen.count("SECOND_REPORT") == 1
