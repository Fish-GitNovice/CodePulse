"""Check that guidance remains scoped, composable and independent of tool history."""
from types import SimpleNamespace

import pytest

from codepulse.prompt import build_system_prompt, request_hints as hints


@pytest.mark.parametrize("tools", [
    {"read"}, {"read", "write"}, {"read", "edit", "apply_patch"}, {"read", "search"},
])
def test_stable_scope(monkeypatch, tools):
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "slim")
    agent = SimpleNamespace(provider=SimpleNamespace(cache_guided_instructions=True),
                            system=build_system_prompt())
    guidance = hints.guidance(agent, tools)
    assert guidance == " ".join(filter(None, [
        hints.read_reuse_hint(tools), hints.write_policy(tools),
        hints.missing_policy(tools), hints.batch_policy(tools),
    ]))
    assert guidance.count(hints.MISSING_POLICY) == 1
    writes = bool(tools.intersection({"write", "edit", "apply_patch"}))
    assert guidance.count(hints.WRITE_POLICY) == int(writes)
    assert bool(hints.batch_policy(tools)) == writes
    assert hints.guidance(agent, tools | {"external_tool"}) == guidance


def test_no_optional_rules_for_custom_system(monkeypatch):
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "slim")
    agent = SimpleNamespace(provider=SimpleNamespace(cache_guided_instructions=True), system="custom")
    assert hints.guidance(agent, {"read", "write"}) == hints.read_reuse_hint({"read"})
    assert not hints.guidance(agent, {"search"})
