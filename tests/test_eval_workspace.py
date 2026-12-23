from pathlib import Path

import pytest


@pytest.fixture
def permissions(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from eval_workspace import EvaluationPermissions

    root = tmp_path / "project"
    root.mkdir()
    return EvaluationPermissions(root, user_dir=root / ".empty")


@pytest.mark.parametrize("name", ["read", "find", "search", "edit", "write", "validate_file"])
def test_live_evals_deny_external_paths_before_approval(permissions, name):
    for path in ["../other", str(permissions.cwd.parent), "~/other", "sub/../../other"]:
        decision = permissions.check(name, {"path": path})
        assert decision.effect == "deny" and decision.code == "path_outside_project"


def test_live_evals_deny_external_nested_checks(permissions):
    checks = [{"kind": "file_contains", "path": name, "contains": "test"} for name in ("x", "../y")]
    assert permissions.check("verify_task", {"checks": checks}).effect == "deny"


def test_live_evals_allow_local_reads_and_edits(permissions):
    assert permissions.check("read", {"path": "file.txt"}).allowed
    assert permissions.check("find", {"pattern": "**/*"}).allowed
    edit = {"path": "file.txt", "old_string": "old", "new_string": "new"}
    assert permissions.check("edit", edit).effect in {"ask", "allow"}


def test_semantic_grading_catches_a_successfully_verified_wrong_total(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from eval_natural_multiturn import fixture, grade

    files, _, _, _, wanted, terms = fixture("chain")
    files.update(wanted)
    checks = [{"kind": "file_contains", "path": k, "contains": v.strip()} for k, v in wanted.items()]
    trace = [{"tool": "verify_task", "args": {"checks": checks}, "ok": True}]
    assert grade("chain", files, wanted, terms, "完成", trace, False) == []
    files["ship.txt"] = "可发货：42\n"
    next(c for c in checks if c["path"] == "ship.txt")["contains"] = files["ship.txt"]
    assert grade("chain", files, wanted, terms, "完成", trace, False) == ["file:ship.txt", "unchecked:ship.txt"]


def test_grading_requires_refresh_when_user_changed_input(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from eval_natural_multiturn import fixture, grade

    files, _, _, changes, wanted, terms = fixture("drift")
    files.update(changes)
    files.update(wanted)
    answer = " ".join(terms)
    assert grade("drift", files, wanted, terms, answer, [], False) == ["missing_refresh"]
    trace = [{"tool": "read", "args": {"path": "live/south.json"}, "ok": True}]
    assert not grade("drift", files, wanted, terms, answer, trace, False)
