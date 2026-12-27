"""Fork skills keep their execution mode, resource limit and explicit capabilities."""
import asyncio
from types import SimpleNamespace

import pytest

from codepulse.agent.launch import ForkLaunchOpts, launch_fork
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.skills.active import ActiveSkills
from codepulse.skills.catalog import Catalog
from codepulse.skills.executor import Executor
from codepulse.skills.types import Skill, SkillMeta, SkillSource
from codepulse.tool import new_default_registry
from codepulse.tool.load_skill import LoadSkillTool
from test_backend_chain import Provider


@pytest.mark.parametrize("change", ["script", "definition", "revoke"])
def test_registered_project_script_rechecks_original_approval(tmp_path, monkeypatch, change):
    import os
    from codepulse.skills.catalog import load_catalog_with_pending
    from codepulse.skills.trust import remember_trust, skill_fingerprint
    from codepulse.tool import with_cwd
    from codepulse.tool.skill_tool import SkillTool

    directory = tmp_path / ".codepulse/skills/check"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text("---\nname: check\ndescription: test\n---\nhello")
    definition = directory / "tool.json"
    definition.write_text('{"tools":[{"name":"check-code","command":["python","check.py"]}]}')
    script = directory / "check.py"
    script.write_text("print(1)")
    path = tmp_path / "trust.yaml"
    catalog, pending = load_catalog_with_pending(tmp_path, user_dir=tmp_path / "user", trust_path=path)
    remember_trust(path, str(tmp_path.resolve()), "check", skill_fingerprint(pending[0]))
    catalog.reload(tmp_path, user_dir=tmp_path / "user")
    tool = SkillTool(catalog.get("check").tool_specs[0])
    calls = []

    async def run(**kwargs):
        calls.append(kwargs["cwd"])
        return SimpleNamespace(exit_code=0, timed_out=False, output_complete=True, stdout=b"ok", stderr=b"",
                               stdout_truncated=False, stderr_truncated=False)

    monkeypatch.setattr("codepulse.tool.skill_tool.run_process", run)
    with with_cwd(str(tmp_path)):
        assert not asyncio.run(tool.execute({})).is_error
    assert calls == [str(directory.resolve())]
    if change == "revoke":
        path.unlink()
    else:
        target = script if change == "script" else definition
        stamp = target.stat()
        target.write_bytes(target.read_bytes().replace(b"1", b"2").replace(b"check.py", b"other.py"))
        os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert asyncio.run(tool.execute({})).code == "skill_untrusted"
    assert len(calls) == 1


def fork_skill(tmp_path):
    return Skill(SkillMeta("isolated", "description", mode="fork"), "instructions",
                 str(tmp_path), SkillSource.USER)


def test_load_skill_cannot_inline_a_fork(tmp_path):
    catalog, active = Catalog(), ActiveSkills()
    catalog.register(fork_skill(tmp_path))
    registry = new_default_registry(tmp_path)
    result = asyncio.run(LoadSkillTool(catalog, active, registry).execute({"name": "isolated"}))
    assert result.code == "skill_requires_fork"
    assert not active.names()


@pytest.mark.parametrize("allowed", [[], ["read"], ["read", "update_plan"]])
def test_fork_only_offers_and_executes_explicit_tools(tmp_path, allowed):
    provider = Provider([
        [ToolCallComplete("write1", "write", {"path": "blocked.txt", "content": "no"}),
         StreamEnd("tool_calls")],
        [TextDelta("stopped"), StreamEnd()],
    ])
    conv = Conversation.from_messages([Message("user", "check")])
    opts = ForkLaunchOpts(provider, new_default_registry(tmp_path), conv,
                          origin="skill", allowed_tools=allowed, cwd=str(tmp_path),
                          permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions"))
    with pytest.raises(RuntimeError, match="blocked"):
        asyncio.run(launch_fork(opts))
    assert not (tmp_path / "blocked.txt").exists()
    assert {tool["name"] for tool in provider.requests[0].tools} == set(allowed)
    assert any(b.is_error and "tool_filtered" in b.content for m in conv.history for b in m.tool_results)


def test_fork_timeout_cancels_worker_closes_provider_and_unlocks_ui(tmp_path, monkeypatch):
    events = []

    class Slow:
        async def close(self):
            events.append("closed")

    async def wait(options):
        assert options.allowed_tools == []
        try:
            await asyncio.Event().wait()
        finally:
            events.append("cancelled")

    async def append(text):
        events.append(text)

    monkeypatch.setattr("codepulse.skills.executor.launch_fork", wait)
    monkeypatch.setattr("codepulse.skills.executor.FORK_TIMEOUT_SECONDS", 0.02)
    executor = Executor(Catalog(), ActiveSkills(), new_default_registry(tmp_path), None,
                        lambda: "system", provider_factory=lambda _: Slow())
    ui = SimpleNamespace(lock_input=lambda: events.append("locked"), unlock_input=lambda: events.append("unlocked"),
                         cwd=lambda: str(tmp_path), append_assistant_message=append)
    asyncio.run(executor._run_fork(ui, fork_skill(tmp_path), "work"))
    assert events[:2] == ["locked", "cancelled"] and "超时" in events[2]
    assert events[-2:] == ["closed", "unlocked"]
