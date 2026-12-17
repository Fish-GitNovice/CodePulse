"""Tests for one-time legacy account conversation & workspace migration."""
from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QSettings

from codepulse.desktop.settings.desktop_settings import (
    _LEGACY_CONVERSATIONS_MIGRATED_MARKER,
    migrate_legacy_account_conversations,
)
from codepulse.session.projects import ProjectRegistry


def _write_minimal_session(base_dir: Path, session_id: str, text: str) -> Path:
    session_dir = base_dir / ".codepulse" / "sessions" / "desktop" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "model": "test-model",
        "provider": "test",
        "role": "user",
        "content": text,
        "tool_uses": [],
        "tool_results": [],
        "thinking_blocks": [],
        "response_items": [],
        "tool_calls": [],
        "ts": 1700000000.0,
    }
    (session_dir / "conversation.jsonl").write_text(
        json.dumps(record, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (session_dir / "usage.json").write_text('{"input": 10}', encoding="utf-8")
    return session_dir


def test_migrate_legacy_account_conversations_merges_sessions_projects_and_activity(
    monkeypatch, tmp_path: Path
):
    home = tmp_path / ".codepulse"
    monkeypatch.setenv("CODEPULSE_HOME", str(home))

    # Current global data: 1 existing session and 1 existing project + 1 removed project
    cur_chats = home / "chats"
    _write_minimal_session(cur_chats, "20261214-cur", "current chat")
    _write_minimal_session(cur_chats, "20261201-shared", "newer global version")

    cur_proj = tmp_path / "CurrentProj"
    cur_proj.mkdir()
    removed_proj = tmp_path / "RemovedProj"
    removed_proj.mkdir()
    legacy_proj = tmp_path / "LegacyProj"
    legacy_proj.mkdir()
    missing_proj = tmp_path / "MissingProj"  # does not exist on disk

    target_ini = home / "desktop.ini"
    target_settings = QSettings(str(target_ini), QSettings.Format.IniFormat)
    target_settings.setFallbacksEnabled(False)
    target_settings.setValue("projects/paths", [str(cur_proj)])
    target_settings.setValue("projects/removed", [str(removed_proj)])
    target_settings.setValue(ProjectRegistry.session_key(cur_chats), "20261214-cur")
    target_settings.sync()
    del target_settings

    # Legacy account data
    legacy_user = home / "users" / "acct123"
    legacy_chats = legacy_user / "chats"
    _write_minimal_session(legacy_chats, "20261203-old", "old chat content")
    _write_minimal_session(legacy_chats, "20261201-shared", "older legacy version")
    # Empty directory without conversation.jsonl should be skipped
    (legacy_chats / ".codepulse" / "sessions" / "desktop" / "20261125-empty").mkdir(
        parents=True, exist_ok=True
    )

    legacy_ini = legacy_user / "desktop.ini"
    legacy_settings = QSettings(str(legacy_ini), QSettings.Format.IniFormat)
    legacy_settings.setFallbacksEnabled(False)
    legacy_settings.setValue(
        "projects/paths", [str(legacy_proj), str(removed_proj), str(missing_proj)]
    )
    legacy_settings.setValue(
        ProjectRegistry.metadata_key(legacy_proj) + "/name", "我的旧空间"
    )
    legacy_settings.setValue(ProjectRegistry.session_key(legacy_proj), "legacy-last-sid")
    legacy_settings.setValue(ProjectRegistry.session_key(legacy_chats), "20261203-old")
    legacy_chats_key = ProjectRegistry.session_key(legacy_chats)
    legacy_proj_key = ProjectRegistry.session_key(legacy_proj)
    removed_proj_key = ProjectRegistry.session_key(removed_proj)
    legacy_settings.setValue(f"activity/{legacy_chats_key}/20261203-old", 1796887545.5)
    legacy_settings.setValue(f"activity/{legacy_proj_key}/legacy-last-sid", 1796127160.2)
    legacy_settings.setValue(f"activity/{removed_proj_key}/removed-sid", 1796000000.0)
    legacy_settings.setValue(f"session_pins/{legacy_chats_key}/20261203-old", True)
    legacy_settings.setValue(f"session_pins/{legacy_proj_key}/legacy-last-sid", True)
    legacy_settings.sync()
    del legacy_settings

    result = migrate_legacy_account_conversations()

    assert result.sessions == ("20261203-old",)
    assert result.projects == (str(legacy_proj.resolve()),)
    assert result.activities == 2
    assert result.pins == 2
    assert (home / _LEGACY_CONVERSATIONS_MIGRATED_MARKER).is_file()

    # Copied session exists with auxiliary files, and existing session was NOT overwritten
    migrated_file = (
        cur_chats / ".codepulse" / "sessions" / "desktop" / "20261203-old" / "conversation.jsonl"
    )
    assert migrated_file.is_file()
    assert "old chat content" in migrated_file.read_text(encoding="utf-8")
    assert (
        cur_chats / ".codepulse" / "sessions" / "desktop" / "20261203-old" / "usage.json"
    ).is_file()
    shared_file = (
        cur_chats / ".codepulse" / "sessions" / "desktop" / "20261201-shared" / "conversation.jsonl"
    )
    assert "newer global version" in shared_file.read_text(encoding="utf-8")
    assert not (
        cur_chats / ".codepulse" / "sessions" / "desktop" / "20261125-empty"
    ).exists()

    # Original legacy files remain intact as backup
    assert (
        legacy_chats / ".codepulse" / "sessions" / "desktop" / "20261203-old" / "conversation.jsonl"
    ).is_file()

    # Verify desktop.ini merged cleanly
    check = QSettings(str(target_ini), QSettings.Format.IniFormat)
    check.setFallbacksEnabled(False)
    registry = ProjectRegistry(check, cur_proj, general_project=cur_chats)
    assert legacy_proj.resolve() in registry.paths
    assert cur_proj.resolve() in registry.paths
    assert removed_proj.resolve() not in registry.paths
    assert registry.display_name(legacy_proj) == "我的旧空间"
    # Existing chats last-session pointer preserved; new project pointer copied
    assert check.value(ProjectRegistry.session_key(cur_chats)) == "20261214-cur"
    assert check.value(ProjectRegistry.session_key(legacy_proj)) == "legacy-last-sid"
    # Activity timestamps remapped from legacy chats hash -> global chats hash
    assert registry.last_activity(cur_chats, "20261203-old") == 1796887545.5
    assert registry.last_activity(legacy_proj, "legacy-last-sid") == 1796127160.2
    assert check.value(f"activity/{removed_proj_key}/removed-sid", None) is None
    # Pinned status remapped
    cur_chats_key = ProjectRegistry.session_key(cur_chats)
    assert check.value(f"session_pins/{cur_chats_key}/20261203-old", False, type=bool) is True
    assert check.value(f"session_pins/{legacy_proj_key}/legacy-last-sid", False, type=bool) is True


def test_migrate_legacy_account_conversations_is_idempotent_and_does_not_resurrect(
    monkeypatch, tmp_path: Path
):
    home = tmp_path / ".codepulse"
    monkeypatch.setenv("CODEPULSE_HOME", str(home))

    legacy_chats = home / "users" / "acct123" / "chats"
    _write_minimal_session(legacy_chats, "20261203-old", "old chat")

    first = migrate_legacy_account_conversations()
    assert first.sessions == ("20261203-old",)

    # User later deletes the migrated session
    migrated_dir = home / "chats" / ".codepulse" / "sessions" / "desktop" / "20261203-old"
    for child in migrated_dir.iterdir():
        child.unlink()
    migrated_dir.rmdir()

    # Running migration again does NOT resurrect the deleted session
    second = migrate_legacy_account_conversations()
    assert not second.migrated_any
    assert not migrated_dir.exists()


def test_migrate_legacy_account_conversations_copies_workspace_files_and_rewrites_paths(
    monkeypatch, tmp_path: Path
):
    home = tmp_path / ".codepulse"
    monkeypatch.setenv("CODEPULSE_HOME", str(home))

    cur_chats = (home / "chats").resolve()
    cur_chats.mkdir(parents=True, exist_ok=True)
    (cur_chats / "existing.html").write_text("newer global", encoding="utf-8")

    legacy_chats = (home / "users" / "acct123" / "chats").resolve()
    legacy_chats.mkdir(parents=True, exist_ok=True)
    (legacy_chats / "pelican.html").write_text("<svg>pelican</svg>", encoding="utf-8")
    (legacy_chats / "existing.html").write_text("older legacy", encoding="utf-8")
    nested = legacy_chats / "forest-cabin"
    nested.mkdir()
    (nested / "index.html").write_text("<html>forest</html>", encoding="utf-8")

    session_dir = legacy_chats / ".codepulse" / "sessions" / "desktop" / "20261202-pelican"
    session_dir.mkdir(parents=True, exist_ok=True)
    legacy_artifact = str(legacy_chats / "pelican.html")
    record = {
        "model": "test-model",
        "provider": "test",
        "role": "assistant",
        "content": f"已输出 {legacy_artifact}",
        "tool_uses": [
            {"id": "t1", "name": "deliver", "input": {"path": legacy_artifact}},
        ],
        "tool_results": [
            {"tool_use_id": "t1", "content": json.dumps({"path": legacy_artifact})},
        ],
        "thinking_blocks": [
            {"type": "thinking", "thinking": f"keep signed {legacy_artifact}", "signature": "sig-abc"},
        ],
        "response_items": [],
        "tool_calls": [],
        "ts": 1700000000.0,
    }
    (session_dir / "conversation.jsonl").write_text(
        json.dumps(record, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    result = migrate_legacy_account_conversations()
    assert result.sessions == ("20261202-pelican",)
    assert result.workspace_files == 2
    assert result.rewritten_sessions == 1

    # Workspace files copied without overwriting existing
    assert (cur_chats / "pelican.html").read_text(encoding="utf-8") == "<svg>pelican</svg>"
    assert (cur_chats / "forest-cabin" / "index.html").read_text(encoding="utf-8") == "<html>forest</html>"
    assert (cur_chats / "existing.html").read_text(encoding="utf-8") == "newer global"

    # Rewritten paths in conversation.jsonl point inside cur_chats, while thinking_blocks stays untouched
    migrated_conv = cur_chats / ".codepulse" / "sessions" / "desktop" / "20261202-pelican" / "conversation.jsonl"
    loaded = json.loads(migrated_conv.read_text(encoding="utf-8").splitlines()[0])
    expected_artifact = str(cur_chats / "pelican.html")
    assert loaded["content"] == f"已输出 {expected_artifact}"
    assert loaded["tool_uses"][0]["input"]["path"] == expected_artifact
    assert json.loads(loaded["tool_results"][0]["content"])["path"] == expected_artifact
    assert loaded["thinking_blocks"][0]["thinking"] == f"keep signed {legacy_artifact}"
    assert loaded["thinking_blocks"][0]["signature"] == "sig-abc"


def test_v1_marker_upgrades_workspace_files_without_resurrecting_deleted_sessions(
    monkeypatch, tmp_path: Path
):
    home = tmp_path / ".codepulse"
    monkeypatch.setenv("CODEPULSE_HOME", str(home))

    cur_chats = (home / "chats").resolve()
    legacy_chats = (home / "users" / "acct123" / "chats").resolve()
    _write_minimal_session(legacy_chats, "20261201-deleted", "user deleted this")
    _write_minimal_session(cur_chats, "20261202-kept", f"open {legacy_chats / 'demo.html'}")
    (legacy_chats / "demo.html").write_text("<html>ok</html>", encoding="utf-8")

    # Simulate a v1 marker from an earlier migration
    (home / _LEGACY_CONVERSATIONS_MIGRATED_MARKER).write_text(
        json.dumps({"migrated_at": "2026-12-14T00:00:00Z", "sessions": ["20261201-deleted"]}),
        encoding="utf-8",
    )

    upgraded = migrate_legacy_account_conversations()
    assert upgraded.sessions == ()
    assert upgraded.workspace_files == 1
    assert upgraded.rewritten_sessions == 1
    assert not (cur_chats / ".codepulse" / "sessions" / "desktop" / "20261201-deleted").exists()
    assert (cur_chats / "demo.html").is_file()
    kept_text = (
        cur_chats / ".codepulse" / "sessions" / "desktop" / "20261202-kept" / "conversation.jsonl"
    ).read_text(encoding="utf-8")
    assert str(cur_chats / "demo.html") in json.loads(kept_text)["content"]

    # Third call is now a no-op
    assert not migrate_legacy_account_conversations().migrated_any

