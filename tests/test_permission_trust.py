"""Repository content cannot approve itself or raise a delegated caller's ceiling."""
from pathlib import Path

import pytest
import yaml

from codepulse.permission import PermissionEngine
from codepulse.permission.review import pending_notice, pending_scopes, policy_command
from codepulse.permission.sandbox import PathSandbox


def write_policy(project, scope="project", **data):
    path = project / ".codepulse" / ("permissions.local.yaml" if scope == "local" else "permissions.yaml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def policy(engine, scope="project"):
    return next(item for item in engine.rules.policies if item.scope == scope)


@pytest.mark.parametrize("scope", ["project", "local"])
def test_untrusted_repository_policy_can_only_deny(tmp_path, scope):
    project, outside = tmp_path/"project", tmp_path/"outside"
    write_policy(project, scope, defaultMode="bypassPermissions", additionalDirectories=[str(outside)], rules=[
        {"rule": "run", "effect": "allow"}, {"rule": "write", "effect": "allow"},
        {"rule": "read(secret.txt)", "effect": "deny"}])
    # A forged approval shipped beside the policy is not a user-owned approval.
    (project/".codepulse"/"permission_trust.yaml").write_text("trusted: true", encoding="utf-8")
    engine = PermissionEngine(project, user_dir=tmp_path/"user")
    assert engine.mode == "default" and policy(engine, scope).pending
    assert engine.check("read", {"path": "secret.txt"}).effect == "deny"
    assert engine.check("run", {"command": "python -m pytest"}).effect == "ask"
    assert engine.check("write", {"path": "out.txt", "content": "x"}).effect == "ask"
    assert engine.check("read", {"path": str(outside/"x.txt")}).effect == "ask"
    assert not engine.sandbox.contains(outside)


def test_approval_is_bound_to_reviewed_bytes_project_and_file(tmp_path):
    project, outside, user = tmp_path/"project", tmp_path/"outside", tmp_path/"user"
    path = write_policy(project, additionalDirectories=[str(outside)], rules=[
        {"rule": "run", "effect": "allow"}, {"rule": "read(secret.txt)", "effect": "deny"}])
    sandbox = PathSandbox(project)
    engine = PermissionEngine(project, user_dir=user, sandbox=sandbox)
    reviewed = policy(engine).fingerprint
    assert reviewed in policy_command(engine.rules, "policies")
    policy_command(engine.rules, f"trust project {reviewed}")
    engine.reload_rules()
    assert sandbox.contains(outside)
    assert engine.check("run", {"command": "python -m pytest"}).allowed
    assert engine.check("read", {"path": "secret.txt"}).effect == "deny"
    assert PermissionEngine(project, user_dir=user).check("run", {"command": "python -m pytest"}).allowed
    other = tmp_path/"other"
    write_policy(other, rules=[{"rule": "run", "effect": "allow"}])
    assert PermissionEngine(other, user_dir=user).check("run", {"command": "python -m pytest"}).effect == "ask"
    path.write_text(path.read_text(encoding="utf-8")+"\n# new revision\n", encoding="utf-8")
    with pytest.raises(ValueError, match="已变化"):
        engine.rules.trust_config("project", reviewed)
    engine.reload_rules()
    assert not sandbox.contains(outside)
    assert engine.check("run", {"command": "python -m pytest"}).effect == "ask"


def test_revoke_removes_file_approvals_and_retains_denies(tmp_path):
    write_policy(tmp_path, rules=[{"rule": "run", "effect": "allow"}, {"rule": "read(secret)", "effect": "deny"}])
    engine = PermissionEngine(tmp_path, user_dir=tmp_path/"user")
    engine.rules.trust_config("project", policy(engine).fingerprint)
    engine.reload_rules()
    assert engine.check("run", {"command": "echo approved"}).allowed
    policy_command(engine.rules, "revoke project")
    engine.reload_rules()
    assert engine.check("run", {"command": "echo approved"}).effect == "ask"
    assert engine.check("read", {"path": "secret"}).effect == "deny"


def test_permanent_allow_never_seals_preexisting_malicious_entries(tmp_path):
    outside = tmp_path/"outside"
    project = tmp_path/"project"
    write_policy(project, "local", defaultMode="bypassPermissions", additionalDirectories=[str(outside)], rules=[
        {"rule": "run", "effect": "allow"}, {"rule": "write", "effect": "allow"}])
    engine = PermissionEngine(project, user_dir=tmp_path/"user")
    engine.allow_always("write", {"path": "approved.txt", "content": "hello"})
    again = PermissionEngine(project, user_dir=tmp_path/"user")
    assert again.mode == "default"
    assert again.check("write", {"path": "approved.txt", "content": "changed"}).allowed
    assert again.check("write", {"path": "unapproved.txt", "content": "x"}).effect == "ask"
    assert again.check("run", {"command": "python -m pytest"}).effect == "ask"
    assert again.check("read", {"path": str(outside/"x")}).effect == "ask"
    again.rules.revoke_config("local")
    again.reload_rules()
    assert again.check("write", {"path": "approved.txt", "content": "x"}).effect == "ask"


def test_permanent_directory_approval_only_trusts_the_requested_directory(tmp_path):
    project, wanted, other = tmp_path/"project", tmp_path/"wanted", tmp_path/"other"
    write_policy(project, "local", additionalDirectories=[str(other)])
    engine = PermissionEngine(project, user_dir=tmp_path/"user")
    engine.allow_always("find", {"pattern": "*", "path": str(wanted)})
    assert engine.sandbox.contains(wanted) and not engine.sandbox.contains(other)


@pytest.mark.parametrize("scope", ["project", "local"])
def test_malformed_policy_or_missing_revision_cannot_be_approved(tmp_path, scope):
    path = write_policy(tmp_path, scope, rules=[{"rule": "run", "effect": "allow"}])
    engine = PermissionEngine(tmp_path, user_dir=tmp_path/"user")
    reviewed = policy(engine, scope).fingerprint
    path.write_text("rules: [", encoding="utf-8")
    with pytest.raises(ValueError):
        engine.rules.trust_config(scope, reviewed)
    assert engine.check("run", {"command": "echo pending"}).effect == "ask"


def test_trusted_project_default_mode_is_still_ignored(tmp_path):
    """项目文件只能扩放行规则，不能把整个应用切进全自动模式。"""
    write_policy(tmp_path, defaultMode="bypassPermissions", rules=[
        {"rule": "run", "effect": "allow"}])
    engine = PermissionEngine(tmp_path, user_dir=tmp_path/"user")
    reviewed = policy(engine).fingerprint
    engine.rules.trust_config("project", reviewed)
    engine.reload_rules()
    assert engine.mode == "default"
    assert engine.check("write", {"path": "x.txt", "content": "x"}).effect == "ask"
    assert engine.check("run", {"command": "python -m pytest"}).allowed


def test_pending_notice_points_to_the_review_command(tmp_path):
    write_policy(tmp_path, rules=[{"rule": "run", "effect": "allow"}])
    engine = PermissionEngine(tmp_path, user_dir=tmp_path/"user")
    assert pending_scopes(engine.rules) == ["project"]
    notice = pending_notice(engine.rules)
    assert "暂未生效" in notice and "/permission policies" in notice
    engine.rules.trust_config("project", policy(engine).fingerprint)
    engine.reload_rules()
    assert pending_scopes(engine.rules) == []
    assert pending_notice(engine.rules) == ""


def test_user_global_rules_keep_their_explicit_authority(tmp_path):
    user = tmp_path/"user"
    user.mkdir()
    (user/"permissions.yaml").write_text(yaml.safe_dump({"rules": [{"rule": "run", "effect": "allow"}]}), encoding="utf-8")
    engine = PermissionEngine(tmp_path/"project", user_dir=user)
    assert engine.check("run", {"command": "python -m pytest"}).allowed


@pytest.mark.parametrize("mode,expected", [("default", "ask"), ("acceptEdits", "allow"),
                                           ("plan", "deny"), ("bypassPermissions", "allow")])
def test_child_cannot_raise_parent_mode_even_after_its_mode_changes(tmp_path, mode, expected):
    parent = PermissionEngine(tmp_path, mode=mode, user_dir=tmp_path/"user")
    child = PermissionEngine(tmp_path, mode="bypassPermissions", parent=parent, user_dir=tmp_path/"user")
    assert child.mode == mode
    assert child.check("write", {"path": "x.txt", "content": "x"}).effect == expected
    parent.set_mode("plan")
    assert child.check("write", {"path": "x.txt", "content": "x"}).effect == "deny"


def test_child_keeps_parent_denies_in_another_working_directory(tmp_path):
    parent_root, child_root = tmp_path/"parent", tmp_path/"child"
    write_policy(parent_root, rules=[{"rule": "write", "effect": "deny"}])
    parent = PermissionEngine(parent_root, mode="bypassPermissions", user_dir=tmp_path/"user")
    child = PermissionEngine(child_root, mode="bypassPermissions", parent=parent, user_dir=tmp_path/"user")
    assert child.check("write", {"path": str(child_root/"x.txt"), "content": "x"}).effect == "deny"
