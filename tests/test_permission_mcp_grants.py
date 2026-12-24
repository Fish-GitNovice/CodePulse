"""Tests for Phase 2 (P0-1): parameter-fingerprinted grants and lossless migration."""
from __future__ import annotations

import yaml

from codepulse.permission.engine import PermissionEngine
from codepulse.permission.review import policy_command
from codepulse.permission.rule import RuleSet


def _write_yaml(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def test_mcp_session_allow_binds_to_exact_arguments(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    engine.register_external_tool("mcp__fs__read_file")
    args_a = {"path": "a"}
    args_b = {"path": "b"}

    assert engine.check("mcp__fs__read_file", args_a).effect == "ask"
    engine.allow_for_session("mcp__fs__read_file", args_a)
    same = engine.check("mcp__fs__read_file", args_a)
    other = engine.check("mcp__fs__read_file", args_b)
    assert same.effect == "allow" and same.code == "session_allow"
    assert other.effect == "ask"


def test_mcp_allow_always_persists_fingerprint_exact_rule(tmp_path):
    user_dir = tmp_path / "user"
    engine = PermissionEngine(tmp_path, user_dir=user_dir)
    engine.register_external_tool("mcp__fs__read_file")
    args_a = {"path": "a"}
    args_b = {"path": "b"}

    local_file = engine.allow_always("mcp__fs__read_file", args_a)
    saved = yaml.safe_load(local_file.read_text(encoding="utf-8"))
    rules = saved["rules"]
    assert len(rules) == 1
    assert rules[0]["match"] == "exact"
    assert rules[0]["effect"] == "allow"
    assert rules[0]["rule"].startswith("mcp__fs__read_file(sha256:")

    rebuilt = PermissionEngine(tmp_path, user_dir=user_dir)
    rebuilt.register_external_tool("mcp__fs__read_file")
    same = rebuilt.check("mcp__fs__read_file", args_a)
    other = rebuilt.check("mcp__fs__read_file", args_b)
    assert same.effect == "allow" and same.code == "rule"
    assert other.effect == "ask"


def test_skill_tool_allow_always_persists_fingerprint(tmp_path):
    user_dir = tmp_path / "user"
    engine = PermissionEngine(tmp_path, user_dir=user_dir)
    engine.register_skill_tool("my_tool")
    args_a = {"target": "one"}
    args_b = {"target": "two"}

    local_file = engine.allow_always("my_tool", args_a)
    saved = yaml.safe_load(local_file.read_text(encoding="utf-8"))
    assert saved["rules"][0]["match"] == "exact"
    assert saved["rules"][0]["rule"].startswith("my_tool(sha256:")

    rebuilt = PermissionEngine(tmp_path, user_dir=user_dir)
    rebuilt.register_skill_tool("my_tool")
    assert rebuilt.check("my_tool", args_a).effect == "allow"
    assert rebuilt.check("my_tool", args_b).effect == "ask"


def test_legacy_broad_rules_remain_active_and_visible_without_mutating_yaml(tmp_path):
    user_dir = tmp_path / "user"
    user_file = user_dir / "permissions.yaml"
    original_data = {
        "rules": [
            {"rule": "mcp__x", "effect": "allow"},
            {"rule": "my_tool(my_tool)", "effect": "allow", "match": "exact"},
            {"rule": "mcp__wild(*)", "effect": "allow"},
        ]
    }
    _write_yaml(user_file, original_data)
    before_bytes = user_file.read_bytes()

    engine = PermissionEngine(tmp_path, user_dir=user_dir)
    engine.register_external_tool("mcp__x")
    engine.register_external_tool("mcp__wild")
    engine.register_skill_tool("my_tool")

    d1 = engine.check("mcp__x", {"any": "arg"})
    d2 = engine.check("my_tool", {"other": 123})
    d3 = engine.check("mcp__wild", {"foo": "bar"})
    assert d1.effect == "allow" and d1.code == "legacy_broad_rule"
    assert d2.effect == "allow" and d2.code == "legacy_broad_rule"
    assert d3.effect == "allow" and d3.code == "legacy_broad_rule"

    report = engine.rules.migration_report()
    assert ("mcp__x", "mcp_bare") in report
    assert ("my_tool", "self_exact") in report
    assert ("mcp__wild", "mcp_bare") in report
    engine.rules.reload()
    assert engine.rules.migration_report() == report
    assert user_file.read_bytes() == before_bytes

    output = policy_command(RuleSet(tmp_path, user_dir=user_dir), "policies")
    assert "宽规则：任意参数" in output
    assert "mcp__x" in output and "my_tool" in output


def test_legacy_self_referential_deny_still_blocks_and_beats_broad_allow(tmp_path):
    user_dir = tmp_path / "user"
    _write_yaml(user_dir / "permissions.yaml", {
        "rules": [{"rule": "my_tool(my_tool)", "effect": "allow", "match": "exact"}]
    })
    project_file = tmp_path / ".codepulse" / "permissions.yaml"
    _write_yaml(project_file, {
        "rules": [{"rule": "my_tool(my_tool)", "effect": "deny", "match": "exact"}]
    })

    engine = PermissionEngine(tmp_path, user_dir=user_dir)
    engine.register_skill_tool("my_tool")
    decision = engine.check("my_tool", {"k": "v"})
    assert decision.effect == "deny" and decision.code == "rule"


def test_child_adopt_session_grants_keeps_argument_scope(tmp_path):
    parent = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    parent.register_external_tool("mcp__fs__read_file")
    parent.allow_for_session("mcp__fs__read_file", {"path": "a"})

    child = PermissionEngine(tmp_path, user_dir=tmp_path / "user", parent=parent)
    child.register_external_tool("mcp__fs__read_file")
    child.adopt_session_grants(parent)

    assert child.check("mcp__fs__read_file", {"path": "a"}).effect == "allow"
    assert child.check("mcp__fs__read_file", {"path": "b"}).effect == "ask"


def test_bare_skill_rule_reports_legacy_broad_rule_and_remove_scoped_rule_converges(tmp_path):
    from codepulse.permission.persist import remove_scoped_rule
    from codepulse.permission.trust import PolicyTrust

    user_dir = tmp_path / "user"
    _write_yaml(user_dir / "permissions.yaml", {
        "rules": [{"rule": "my_skill", "effect": "allow"}]
    })
    engine = PermissionEngine(tmp_path, user_dir=user_dir)
    engine.register_skill_tool("my_skill")
    decision = engine.check("my_skill", {"x": 1})
    assert decision.effect == "allow" and decision.code == "legacy_broad_rule"

    local_file = tmp_path / ".codepulse" / "permissions.local.yaml"
    _write_yaml(local_file, {
        "rules": [
            {"rule": "mcp__x", "effect": "allow"},
            {"rule": "run(echo ok)", "effect": "allow", "match": "exact"},
        ]
    })
    local_rules = RuleSet(tmp_path, user_dir=user_dir)
    local_policy = next(p for p in local_rules.policies if p.scope == "local")
    local_rules.trust_config("local", local_policy.fingerprint)

    removed = remove_scoped_rule(
        tmp_path,
        "local",
        "mcp__x",
        "allow",
        user_dir=user_dir,
        trust=PolicyTrust(tmp_path, user_dir),
    )
    assert removed is True
    reloaded = PermissionEngine(tmp_path, user_dir=user_dir)
    reloaded.register_external_tool("mcp__x")
    assert reloaded.check("mcp__x", {"a": 1}).effect == "ask"
    assert reloaded.check("run", {"command": "echo ok"}).effect == "allow"

