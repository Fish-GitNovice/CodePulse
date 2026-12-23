"""两端会话记录必须互相独立（回归：终端聊过的记录曾出现在桌面端列表里）。

背景：两个客户端都从 `sessions.sessions_dir(cwd)` 取存储根，而它过去只有一个
`<项目>/.codepulse/sessions`。于是同一个项目里，终端写下的会话会直接出现在桌面端
的「最近」列表（桌面端写下的也会出现在终端的 `/resume` 里），两边的历史互相污染。

这里按「写入 → 另一端列举」的闭环验证隔离：只断言列表口径不够，因为列表口径
依赖 `sessions_dir`，而真正会串的是档案落点。
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from codepulse import sessions
from codepulse.conversation import Conversation
from codepulse.llm import Message


def _write(cwd: Path, client: str, session_id: str, text: str, *, named: bool = True) -> Path:
    """以某个客户端的身份写一个会话，返回档案路径。"""
    previous = sessions.set_client(client)
    try:
        conversation = Conversation()
        conversation.history = [Message(role="user", content=text)]
        sessions.save_session(str(cwd), session_id, conversation, title=text if named else None)
        return sessions.get_session_file_path(cwd, session_id)
    finally:
        sessions.set_client(previous)


def _titles(cwd: Path, client: str) -> list[str]:
    previous = sessions.set_client(client)
    try:
        return [meta.title for meta in sessions.list_sessions(str(cwd))]
    finally:
        sessions.set_client(previous)


def test_terminals_and_desktop_stores_are_separate_directories(tmp_path):
    assert sessions.sessions_dir(tmp_path, sessions.CLIENT_TERMINAL) == tmp_path / ".codepulse" / "sessions"
    assert (sessions.sessions_dir(tmp_path, sessions.CLIENT_DESKTOP)
            == tmp_path / ".codepulse" / "sessions" / "desktop")


def test_unknown_client_scope_is_rejected(tmp_path):
    # 作用域名会进路径，必须白名单校验，不能让 `../` 之类拼出去。
    with pytest.raises(ValueError):
        sessions.sessions_dir(tmp_path, "../escape")


def test_terminal_conversation_never_appears_in_desktop_list(tmp_path):
    """核心回归：终端写下的会话不能出现在桌面端的列表里。"""
    archive = _write(tmp_path, sessions.CLIENT_TERMINAL, "20261017-010000-aaaa", "终端的问题")

    assert archive == tmp_path / ".codepulse" / "sessions" / "20261017-010000-aaaa" / "conversation.jsonl"
    assert _titles(tmp_path, sessions.CLIENT_TERMINAL) == ["终端的问题"]
    assert _titles(tmp_path, sessions.CLIENT_DESKTOP) == []


def test_desktop_conversation_never_appears_in_terminal_list(tmp_path):
    """反方向同样成立：桌面端写下的会话不能出现在终端的列表里。"""
    archive = _write(tmp_path, sessions.CLIENT_DESKTOP, "20261017-010100-bbbb", "桌面的问题")

    assert archive == tmp_path / ".codepulse" / "sessions" / "desktop" / "20261017-010100-bbbb" / "conversation.jsonl"
    assert _titles(tmp_path, sessions.CLIENT_DESKTOP) == ["桌面的问题"]
    assert _titles(tmp_path, sessions.CLIENT_TERMINAL) == []


def test_both_clients_can_run_side_by_side_in_one_project(tmp_path):
    _write(tmp_path, sessions.CLIENT_TERMINAL, "20261017-010200-cccc", "终端记录")
    _write(tmp_path, sessions.CLIENT_DESKTOP, "20261017-010300-dddd", "桌面记录")

    assert _titles(tmp_path, sessions.CLIENT_TERMINAL) == ["终端记录"]
    assert _titles(tmp_path, sessions.CLIENT_DESKTOP) == ["桌面记录"]


def test_session_id_lookup_is_scoped_per_client(tmp_path):
    """同一个 ID 在两端各自独立：删除一端不能动到另一端。"""
    _write(tmp_path, sessions.CLIENT_TERMINAL, "shared-id", "终端的会话")
    _write(tmp_path, sessions.CLIENT_DESKTOP, "shared-id", "桌面的会话")

    previous = sessions.set_client(sessions.CLIENT_TERMINAL)
    try:
        assert sessions.delete_session(str(tmp_path), "shared-id") is True
    finally:
        sessions.set_client(previous)

    assert _titles(tmp_path, sessions.CLIENT_TERMINAL) == []
    assert _titles(tmp_path, sessions.CLIENT_DESKTOP) == ["桌面的会话"]


def test_legacy_records_stay_with_the_terminal(tmp_path):
    """作用域之前写下的档案（`sessions/<id>` 直属）归终端，桌面端不看它们。

    这是刻意选择的兼容口径：不迁移任何既有档案，代价是旧的混合记录仍归终端。
    """
    legacy = tmp_path / ".codepulse" / "sessions" / "20261001-000000-old"
    legacy.mkdir(parents=True)
    (legacy / "conversation.jsonl").write_text(
        '{"role": "user", "content": "历史记录", "ts": 1.0}\n', encoding="utf-8")

    assert _titles(tmp_path, sessions.CLIENT_TERMINAL) == ["历史记录"]
    assert _titles(tmp_path, sessions.CLIENT_DESKTOP) == []


def test_session_runtime_dirs_follow_the_client_scope(tmp_path):
    """工具结果与压缩归档也要落在本客户端的作用域里（曾经是手写死的路径）。"""
    from codepulse.compact.state import SessionRuntime

    previous = sessions.set_client(sessions.CLIENT_DESKTOP)
    try:
        runtime = SessionRuntime(tmp_path, "20261017-010400-eeee")
        assert runtime.session_dir == tmp_path / ".codepulse" / "sessions" / "desktop" / "20261017-010400-eeee"
        assert runtime.tool_results_dir.is_dir()
        assert runtime.tool_results_dir.parent == runtime.session_dir
    finally:
        sessions.set_client(previous)


def test_cleanup_only_touches_the_current_client(tmp_path):
    """过期清理按作用域执行：清终端不会顺手删掉桌面端的会话。"""
    old_stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - 90 * 86400))
    terminal_id = f"{old_stamp}-aaaabbbb"
    desktop_id = f"{old_stamp}-ccccdddd"
    terminal_archive = _write(tmp_path, sessions.CLIENT_TERMINAL, terminal_id, "终端旧会话", named=False)
    desktop_archive = _write(tmp_path, sessions.CLIENT_DESKTOP, desktop_id, "桌面旧会话", named=False)

    # 两个档案都改老：不这么做的话「刚写过」的 mtime 会让它们免于过期清理。
    stale = time.time() - 90 * 86400
    for archive in (terminal_archive, desktop_archive):
        os.utime(archive, (stale, stale))
        os.utime(archive.parent, (stale, stale))

    previous = sessions.set_client(sessions.CLIENT_TERMINAL)
    try:
        removed = sessions.clean_expired_sessions(str(tmp_path), max_age_days=30)
    finally:
        sessions.set_client(previous)

    assert removed == [terminal_id]
    assert not terminal_archive.exists()
    assert desktop_archive.exists()


# ── 跨进程传递 ────────────────────────────────────────────────────────────
#
# 团队功能用 `python -m codepulse --teammate ...` 起子进程，那条路径不经过
# `cli.main` 的终端默认值。作用域必须显式带过去，否则桌面端派出的队员会把
# 会话写进终端目录。


def test_scope_defaults_to_terminal_without_the_env_var(monkeypatch):
    monkeypatch.delenv(sessions.CLIENT_ENV, raising=False)
    assert sessions._initial_client() == sessions.CLIENT_TERMINAL


def test_scope_is_inherited_from_the_env_var(monkeypatch):
    monkeypatch.setenv(sessions.CLIENT_ENV, sessions.CLIENT_DESKTOP)
    assert sessions._initial_client() == sessions.CLIENT_DESKTOP


def test_a_bogus_env_value_never_escapes_the_whitelist(monkeypatch):
    monkeypatch.setenv(sessions.CLIENT_ENV, "../escape")
    assert sessions._initial_client() == sessions.CLIENT_TERMINAL


def test_the_cli_claims_the_client_flag_and_strips_it(monkeypatch):
    from codepulse.cli import _claim_client_scope

    previous = sessions.current_client()
    try:
        rest = _claim_client_scope(["--teammate", "--client", sessions.CLIENT_DESKTOP, "--team", "t"])
        assert rest == ["--teammate", "--team", "t"]
        assert sessions.current_client() == sessions.CLIENT_DESKTOP

        # `--client=desktop` 同样认。
        _claim_client_scope(["--client=terminal"])
        assert sessions.current_client() == sessions.CLIENT_TERMINAL
    finally:
        sessions.set_client(previous)


def test_an_unknown_client_flag_is_rejected():
    from codepulse.cli import _claim_client_scope

    with pytest.raises(SystemExit):
        _claim_client_scope(["--client", "../escape"])


def test_teammate_panes_carry_the_current_scope(monkeypatch):
    """桌面端派出队员时，子进程命令行里必须带上 `--client desktop`。"""
    from codepulse.team import pane

    captured: list[tuple[str, ...]] = []

    async def fake_command(*argv):
        captured.append(argv)
        return "%1"

    monkeypatch.setattr(pane, "command", fake_command)
    monkeypatch.setenv("TMUX", "1")

    class _Team:
        name = "demo"

    class _Member:
        name = "worker"
        agent_id = "member_worker"
        backend_type = "tmux"

    previous = sessions.set_client(sessions.CLIENT_DESKTOP)
    try:
        asyncio.run(pane.spawn_pane(_Team(), _Member(), "C:/project"))
    finally:
        sessions.set_client(previous)

    argv = captured[0]
    assert "--client" in argv
    assert argv[argv.index("--client") + 1] == sessions.CLIENT_DESKTOP
    assert "--teammate" in argv


def test_terminal_archive_command_previews_protects_recent_and_restores(tmp_path, monkeypatch, capsys):
    from codepulse.cli import _maintain_sessions

    monkeypatch.chdir(tmp_path)
    sid = "20200101-010101-aabbccdd"
    active = "20200101-010101-bbccddee"
    previous = sessions.set_client(sessions.CLIENT_TERMINAL)
    try:
        old = _write(tmp_path, sessions.CLIENT_TERMINAL, sid, "old", named=False)
        recent = _write(tmp_path, sessions.CLIENT_TERMINAL, active, "active", named=False)
        named = _write(tmp_path, sessions.CLIENT_TERMINAL, "20200101-010101-1234abcd", "my title")
        for path in (old, recent, named):
            stale = time.time() - 120 * 86400
            os.utime(path, (stale, stale))
        sessions.mark_session_opened(tmp_path, active)
        assert _maintain_sessions(["archive", "--days", "90"]) == 0
        output = capsys.readouterr().out
        assert old.is_file() and sid in output and active not in output
        assert _maintain_sessions(["archive", "--days", "90", "--apply"]) == 0
        assert not old.exists() and recent.is_file() and named.is_file()
        assert _maintain_sessions(["restore", sid]) == 0
        assert old.is_file()
    finally:
        sessions.set_client(previous)
