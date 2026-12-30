import os
import subprocess

import pytest


@pytest.fixture(autouse=True)
def isolate_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "demo@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "demo@example.com")


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=True, text=True, encoding="utf8"
    ).stdout.strip()


from starlette.testclient import TestClient

from codepulse.server import ServerState, create_app


@pytest.fixture
def api(tmp_path, monkeypatch):
    root = tmp_path / "example"
    root.mkdir()
    cfg = tmp_path / "settings.yaml"
    s = ServerState(token="unit-test-only", extra_projects=[root], allowed_hosts={"testserver"}, user_config_file=cfg)
    monkeypatch.setattr(s, "projects", lambda scope=None: [root])
    with TestClient(create_app(s), headers={"Authorization": "Bearer unit-test-only"}) as cli:
        yield root, cfg, cli


@pytest.mark.parametrize("scenario", ["ordinary", "leading_space", "git_status", "stale"])
def test_file_api(api, scenario):
    root, _, cli = api
    old = root / "note.txt"
    other = root / " note.txt"
    for f in (old, other):
        f.write_bytes(b"old")
    if scenario == "git_status":
        git(root, "init")
        r = cli.get("/api/git/status", params=dict(project=str(root)))
        assert r.status_code == 200 and r.json()["is_repo"]
        paths = [f["path"] for f in r.json()["files"]]
        assert sorted(paths) == [" note.txt", "note.txt"]
        return
    rel = other.name if scenario == "leading_space" else old.name
    url = "/api/files/content"
    r = cli.get(url, params=dict(project=str(root), rel=rel))
    assert r.status_code == 200
    data = r.json()
    assert data["rel"] == rel and data["version"] and data["content"] == "old"
    if scenario == "stale":
        old.write_bytes(b"updated")
    w = cli.put(url, json=dict(project=data["project"], rel=data["rel"], version=data["version"], content="new"))
    if scenario == "stale":
        assert w.status_code == 409 and old.read_bytes() == b"updated"
    else:
        assert w.status_code == 200
        assert (root / rel).read_bytes() == b"new" and (other if rel == old.name else old).read_bytes() == b"old"


@pytest.mark.parametrize("scenario", ["valid", "invalid"])
def test_settings_api(api, scenario):
    _, cfg, cli = api
    initial = b"mcp_servers:\n  demo:\n    command: local-tool\nproviders: " + (
        b"[]\n" if scenario == "valid" else b"[\n"
    )
    cfg.write_bytes(initial)
    w = cli.post(
        "/api/settings/provider", json={"name": "other", "model": "gpt-demo", "protocol": "openai", "api_key": "dummy"}
    )
    if scenario == "valid":
        assert w.status_code == 200 and b"local-tool" in cfg.read_bytes() and b"gpt-demo" in cfg.read_bytes()
    else:
        assert w.status_code >= 400 and cfg.read_bytes() == initial
