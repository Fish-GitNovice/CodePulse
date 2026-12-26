"""Phase 1A regression tests: session leases, Web SessionController, trust keys, locks, CODEPULSE_HOME."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import yaml
from starlette.testclient import TestClient

from codepulse import config_trust, history, sessions, trust_store, userdirs
from codepulse.agent.types import Event
from codepulse.config import MCPServerConfig
from codepulse.conversation import Conversation
from codepulse.mcp import catalog_cache
from codepulse.permission.trust import PolicyTrust
from codepulse.server import ServerState, create_app
from codepulse.session.lease import SessionLease


def _make_state(tmp_path: Path, *, service_builder=None) -> tuple[ServerState, Path]:
    proj = tmp_path / "demo_proj"
    proj.mkdir(exist_ok=True)
    cfg = tmp_path / "user-config.yaml"
    cfg.write_text(
        yaml.safe_dump({
            "providers": [
                {"name": "demo", "model": "gpt-demo", "protocol": "openai", "api_key": "sk-test-1234"},
            ],
        }),
        encoding="utf-8",
    )
    state = ServerState(
        token="phase1a-token",
        extra_projects=[proj],
        allowed_hosts={"testserver"},
        user_config_file=cfg,
        service_builder=service_builder,
    )
    return state, proj.resolve()


def test_web_rename_and_delete_blocked_by_active_session_lease(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    state, proj = _make_state(tmp_path)
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer phase1a-token"}

    conv = Conversation()
    conv.add_user("hello")
    sid = sessions.new_session_id()
    sessions.save_session(str(proj), sid, conv, title="Orig", model="gpt-demo")

    lease = SessionLease.acquire(proj, sid, client="desktop-qt", run_id="run-qt-1")
    try:
        rename_res = client.patch(
            f"/api/sessions/{sid}",
            json={"project": str(proj), "title": "Renamed"},
            headers=auth,
        )
        assert rename_res.status_code == 409
        body = rename_res.json()
        assert body["locked_by"]["client"] == "desktop-qt"
        assert body["locked_by"]["run_id"] == "run-qt-1"

        delete_res = client.delete(
            f"/api/sessions/{sid}",
            params={"project": str(proj)},
            headers=auth,
        )
        assert delete_res.status_code == 409
        assert delete_res.json()["locked_by"]["client"] == "desktop-qt"
    finally:
        lease.release()

    # Once lease is released, rename and delete both succeed.
    ok_rename = client.patch(
        f"/api/sessions/{sid}",
        json={"project": str(proj), "title": "Renamed"},
        headers=auth,
    )
    assert ok_rename.status_code == 200
    assert ok_rename.json()["title"] == "Renamed"

    ok_delete = client.delete(
        f"/api/sessions/{sid}",
        params={"project": str(proj)},
        headers=auth,
    )
    assert ok_delete.status_code == 200
    assert ok_delete.json()["ok"] is True


def test_web_post_message_routes_through_session_controller(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    calls: list[tuple[str, object]] = []

    class FakeController:
        def __init__(self, conv: Conversation) -> None:
            self.conv = conv

        def submit_user(self, text: str, *, images=()) -> None:
            calls.append(("submit_user", (text, len(images))))
            self.conv.add_user(text)

        async def run(self, agent, *, mode, service=None):
            calls.append(("run", (mode.value, service is not None)))
            self.conv.add_assistant("controller-ok")
            yield Event(text="controller-ok")
            yield Event(done=True, outcome="completed")

    def fake_builder(project, *, session_id=None, conversation=None, **_kwargs):
        conv = conversation or Conversation()
        ctrl = FakeController(conv)
        svc = SimpleNamespace(
            conversation=conv,
            controller=ctrl,
            agent=SimpleNamespace(steer=lambda _t: None),
            session_id=session_id,
            save=lambda: calls.append(("save", True)),
            cancel=lambda: None,
        )
        return svc, (lambda: None)

    state, proj = _make_state(tmp_path, service_builder=fake_builder)
    client = TestClient(create_app(state))
    auth = {"Authorization": "Bearer phase1a-token"}

    sid = sessions.new_session_id()
    res = client.post(
        f"/api/sessions/{sid}/messages",
        json={"project": str(proj), "prompt": "run via controller"},
        headers=auth,
    )
    assert res.status_code == 200
    assert "controller-ok" in res.text
    assert ("submit_user", ("run via controller", 0)) in calls
    assert ("run", ("normal", True)) in calls


def test_trust_store_normalizes_and_consolidates_case_aliases(tmp_path):
    trust_path = tmp_path / "hooks_trust.yaml"
    proj = (tmp_path / "MyProject").resolve()
    proj.mkdir()

    # Seed legacy differently-cased project key directly.
    legacy_key = str(proj).upper() if os.name == "nt" else str(proj)
    trust_path.write_text(
        yaml.safe_dump({legacy_key: {"hook_a": "fp_a"}}),
        encoding="utf-8",
    )

    loaded = trust_store.load(trust_path)
    assert trust_store.is_trusted(loaded, proj, "hook_a", "fp_a")

    # Writing a new entry consolidates legacy alias into normalized canonical key.
    trust_store.remember(trust_path, proj, "hook_b", "fp_b")
    reloaded = trust_store.load(trust_path)
    norm = trust_store.normalize_root(proj)
    assert list(reloaded.keys()) == [norm]
    assert reloaded[norm] == {"hook_a": "fp_a", "hook_b": "fp_b"}

    assert trust_store.revoke(trust_path, proj, "hook_a") is True
    assert trust_store.load(trust_path)[norm] == {"hook_b": "fp_b"}


def test_config_trust_survives_provider_reordering_and_reads_legacy_indices(tmp_path):
    trust_path = tmp_path / "config_trust.yaml"
    proj = (tmp_path / "RepoA").resolve()
    proj.mkdir()

    p1 = {"name": "alpha", "protocol": "openai", "base_url": "https://a.example/v1"}
    p2 = {"name": "beta", "protocol": "anthropic", "base_url": "https://b.example/v1"}
    p3 = {"name": "gamma", "protocol": "openai", "base_url": "https://c.example/v1"}

    after_initial = {"providers": [p1, p2]}
    # Approve p1 while keeping p2 pending (index 1).
    config_trust.remember_sections(
        trust_path,
        proj,
        before={},
        after=after_initial,
        sections={"providers"},
        pending_providers={1},
    )

    trust = config_trust.load_trust(trust_path)
    assert config_trust.approved_provider_indices(trust, proj, after_initial) == {0}

    # Reorder providers and insert an untrusted third provider at index 0.
    reordered = {"providers": [p3, p2, p1]}
    assert config_trust.approved_provider_indices(trust, proj, reordered) == {2}

    # Verify legacy providers[i] index entries still authenticate cleanly.
    legacy_path = tmp_path / "legacy_config_trust.yaml"
    legacy_fp = config_trust.fingerprint({"providers": [p1]}, "providers")
    legacy_path.write_text(
        yaml.safe_dump({str(proj): {"providers[0]": legacy_fp}}),
        encoding="utf-8",
    )
    legacy_trust = config_trust.load_trust(legacy_path)
    assert config_trust.approved_provider_indices(legacy_trust, proj, {"providers": [p1, p2]}) == {0}


def test_policy_trust_history_and_mcp_catalog_locking(tmp_path):
    proj = (tmp_path / "LockProj").resolve()
    proj.mkdir()

    pt = PolicyTrust(proj, user_dir=tmp_path)
    pt.remember("project", fingerprint="abc", entries=["e1"])
    assert pt.approvals()["project"]["fingerprint"] == "abc"
    pt.revoke("project")
    assert "project" not in pt.approvals()

    history.append(tmp_path, "first prompt")
    history.append(tmp_path, "second prompt")
    assert history.load(tmp_path) == ["first prompt", "second prompt"]

    cat_path = tmp_path / "mcp_catalog.json"
    srv = MCPServerConfig(name="demo", type="stdio", command="echo hi")
    from codepulse.mcp.client import MCPToolInfo
    tool_info = MCPToolInfo(name="ping", description="Ping", schema={"type": "object", "properties": {}}, read_only=True)
    catalog_cache.save_cached_tools(proj, srv, "fp123", [tool_info], path=cat_path)
    loaded = catalog_cache.load_cached_tools(proj, srv, "fp123", path=cat_path)
    assert loaded is not None and len(loaded) == 1 and loaded[0].name == "ping"


def test_codepulse_home_respected_by_account_skills_and_documents(tmp_path, monkeypatch):
    custom_home = (tmp_path / "cp_home").resolve()
    monkeypatch.setenv("CODEPULSE_HOME", str(custom_home))
    monkeypatch.delenv("CODEPULSE_RENDER_CACHE", raising=False)
    assert userdirs.home() == custom_home

    from codepulse.account import server as account_server
    from codepulse.documents import document_layout
    from codepulse.skills import catalog as skills_catalog
    from codepulse.skills import install as skills_install
    from codepulse.tool import install_skill as install_skill_tool

    srv = account_server.create_server(port=0)
    try:
        assert Path(srv.db.db_path).resolve() == (custom_home / "account" / "auth.db").resolve()
    finally:
        srv.server_close()
        srv.db.close()

    assert skills_install.default_skills_dir() == custom_home / "skills"
    assert install_skill_tool._default_skills_dir() == custom_home / "skills"
    assert document_layout._cache_root() == custom_home / "cache" / "document-layout"

    # Also verify skills_catalog.scan_skills reads custom CODEPULSE_HOME/skills.
    skill_dir = custom_home / "skills" / "demo-home-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-home-skill\ndescription: demo\n---\nbody\n",
        encoding="utf-8",
    )
    proj = tmp_path / "empty_proj"
    proj.mkdir()
    found = [s.meta.name for s in skills_catalog.scan_skills(proj)]
    assert "demo-home-skill" in found
