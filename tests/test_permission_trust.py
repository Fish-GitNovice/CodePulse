"""Repository content cannot approve itself or raise a delegated caller's ceiling."""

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


def test_policy_yaml_allows_ordinary_aliases_but_limits_expansion(tmp_path, monkeypatch):
    from codepulse import bounded_yaml
    from codepulse.permission import persist
    project = tmp_path / "project"
    path = write_policy(project, "local")
    path.write_text("one: &rule {rule: run, effect: deny}\nrules: [*rule]\n", encoding="utf-8")
    engine = PermissionEngine(project, "bypassPermissions", user_dir=tmp_path / "user")
    assert engine.check("run", {"command": "echo public"}).effect == "deny"
    many = "a: &a [one, two]\n" + "".join(
        f"{i}: &{i} [*{i-1 if i else 'a'}, *{i-1 if i else 'a'}]\n" for i in range(18)
    )
    for invalid in ("nested: " + "[" * 70 + "]" * 70, "rules: &rules [*rules]", many):
        path.write_text(invalid, encoding="utf-8")
        with pytest.raises(ValueError, match="保留原文件"):
            persist.persist_local_allow(project, "run", "echo test")
        assert path.read_text(encoding="utf-8") == invalid
    monkeypatch.setattr(bounded_yaml, "MAX_BYTES", 64)
    path.write_bytes(b"#" + b"x" * 65)
    with pytest.raises(ValueError, match="保留原文件"):
        persist.persist_local_allow(project, "run", "echo test")
    assert path.stat().st_size == 66
    path.write_text("rules: []", encoding="utf-8")
    with pytest.raises(ValueError, match="保留原文件"):
        persist.persist_local_allow(project, "run", "echo " + "a" * 100)
    assert path.read_text(encoding="utf-8") == "rules: []"


def test_plan_file_exception_checks_effective_target(tmp_path):
    from codepulse.tool import with_cwd
    engine = PermissionEngine(tmp_path, "plan", user_dir=tmp_path / "user")
    args = {"path": ".codepulse/plans/plan.md", "content": "plan"}
    assert engine.check("write", args).code == "plan_file"
    with with_cwd(str(tmp_path / "nested")):
        assert engine.check("write", args).effect == "deny"
        assert engine.check("write", {**args, "path": "../.codepulse/plans/plan.md"}).code == "plan_file"


def test_scope_and_automation_use_effective_directory_for_checks_and_grants(tmp_path):
    from codepulse.permission.scope import TaskScope
    from codepulse.tool import with_cwd
    root = tmp_path / "project"
    root.mkdir()
    engine = PermissionEngine(root, "bypassPermissions", user_dir=tmp_path / "user")
    engine.set_scope(TaskScope(True, allow_paths=(root / "source.py",)))
    with with_cwd(str(root / "nested")):
        assert engine.check("write", {"path": "source.py", "content": "data"}).code == "task_scope"
    engine = PermissionEngine(root, "default", user_dir=tmp_path / "user")
    browser = {"action": "screenshot", "path": "output.png"}
    terminal = {"command": "echo ok", "path": "output.png"}
    for tool, args in (("browser", browser), ("terminal_screenshot", terminal)):
        engine.allow_for_session(tool, args)
        assert engine.check(tool, args).code == "session_allow"
        with with_cwd(str(root / "nested")):
            assert engine.check(tool, args).code != "session_allow"
        with with_cwd(str(tmp_path)):
            assert engine.check(tool, args).code == "path_outside_project"
            assert engine.check("start_preview", {"path": "index.html"}).code == "path_outside_project"


def test_native_shell_prefix_rejects_segments_and_implicit_shell(tmp_path):
    from codepulse.shell_runtime import native_shell
    shell = native_shell()
    write_policy(tmp_path, rules=[{"rule": f"run([{shell}] echo private*)", "effect": "deny"}])
    engine = PermissionEngine(tmp_path, "bypassPermissions", user_dir=tmp_path / "user")
    assert engine.check("run", {"command": "echo private"}).code == "rule"
    assert engine.check("run", {"command": "echo ok && echo private", "shell": shell}).code == "rule"
    assert engine.check("run", {"command": "echo public"}).allowed


@pytest.mark.parametrize("pattern", ["~^private", "!!~^private"])
def test_regex_deny_waits_for_approval_without_running_or_permitting(tmp_path, pattern, monkeypatch):
    from codepulse.permission import rule
    write_policy(tmp_path, rules=[{"rule": f"run({pattern})", "effect": "deny"}])
    with monkeypatch.context() as patch:
        patch.setattr(rule, "compile_matcher", lambda *a, **kw: pytest.fail("untrusted matcher"))
        engine = PermissionEngine(tmp_path, "bypassPermissions", user_dir=tmp_path / "user")
        assert policy(engine).pending
        assert engine.check("run", {"command": "echo public"}).effect == "deny"
    engine.rules.trust_config("project", policy(engine).fingerprint)
    assert engine.check("run", {"command": "echo public"}).allowed
    assert engine.check("run", {"command": "private command"}).effect == "deny"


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
    assert not engine.sandbox.contains(wanted) and not engine.sandbox.contains(other)
    assert engine.check("find", {"pattern": "*", "path": str(wanted)}).allowed
    assert not engine.check("find", {"pattern": "*", "path": str(other)}).allowed
    engine.set_mode("acceptEdits")
    assert not engine.check("write", {"path": str(wanted / "new"), "content": "x"}).allowed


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
