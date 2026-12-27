"""Tests for non-interactive headless CLI (`codepulse run`)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from codepulse import cli, headless
from codepulse.config import project_config_path
from codepulse.llm import StreamEnd, TextComplete, TextDelta, ToolCallComplete


class _FakeProvider:
    def __init__(self, model: str, plans):
        self.model = model
        self.name = "fake"
        self._plans = list(plans)
        self.requests = []
        self.closed = False

    async def stream(self, request, **_kwargs):
        self.requests.append(request)
        events = self._plans.pop(0)
        for ev in events:
            yield ev

    async def close(self):
        self.closed = True


def _write_config(project: Path) -> None:
    cfg_path = project_config_path(project)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        "providers:\n"
        "  - name: primary\n"
        "    protocol: openai\n"
        "    api_key: local\n"
        "    model: fake-model-a\n"
        "  - name: secondary\n"
        "    protocol: openai\n"
        "    api_key: local\n"
        "    model: fake-model-b\n",
        encoding="utf-8",
    )


def test_cli_run_help_and_validation(capsys):
    rc = headless.main(["--help"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "codepulse run" in out

    assert headless.main(["--cwd", ".", "--prompt", "hi", "--resume", "s1", "--no-session"]) == 2
    assert headless.main(["--cwd", ".", "--prompt", "hi", "--max-turns", "0"]) == 2
    assert headless.main(["--cwd", ".", "--prompt", "hi", "--timeout", "0"]) == 2


def test_headless_run_answers_reads_file_and_resumes_session(tmp_path, monkeypatch):
    _write_config(tmp_path)
    (tmp_path / "hello.txt").write_text("CodePulse-Headless-OK", encoding="utf-8")
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))

    provider1 = _FakeProvider(
        "fake-model-b",
        [
            [
                ToolCallComplete("call-1", "read", {"path": "hello.txt"}),
                StreamEnd("tool_use", 12, 5),
            ],
            [
                TextDelta("已读取："),
                TextDelta("CodePulse-Headless-OK"),
                TextComplete(),
                StreamEnd("end_turn", 20, 8),
            ],
        ],
    )

    opts = headless.parse_args(
        ["--cwd", str(tmp_path), "--model", "secondary", "--no-mcp", "--json", "读取 hello.txt"]
    )
    res = asyncio.run(
        headless.run_headless_async(
            opts,
            provider_factory=lambda cfg: provider1,
            summary_factory=lambda cfg: None,
        )
    )
    assert res.exit_code == 0
    assert res.status == "completed"
    assert res.model == "fake-model-b"
    assert res.answer == "已读取：CodePulse-Headless-OK"
    assert res.session_id
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0]["name"] == "read"
    assert not res.tool_calls[0]["is_error"]
    assert res.input_tokens == 32 and res.output_tokens == 13
    assert provider1.closed

    # Resume the same persisted session.
    provider2 = _FakeProvider(
        "fake-model-b",
        [[TextDelta("继续完成"), TextComplete(), StreamEnd("end_turn", 10, 4)]],
    )
    opts2 = headless.parse_args(
        ["--cwd", str(tmp_path), "--model", "fake-model-b", "--no-mcp", "--resume", res.session_id, "继续"]
    )
    res2 = asyncio.run(
        headless.run_headless_async(
            opts2,
            provider_factory=lambda cfg: provider2,
            summary_factory=lambda cfg: None,
        )
    )
    assert res2.exit_code == 0
    assert res2.session_id == res.session_id
    assert res2.answer == "继续完成"
    # Second request sees prior turn messages.
    assert any("已读取：CodePulse-Headless-OK" in getattr(m, "content", "") for m in provider2.requests[0].messages)


def test_headless_denies_unapproved_writes_in_default_mode(tmp_path, monkeypatch):
    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))

    provider = _FakeProvider(
        "fake-model-a",
        [
            [
                ToolCallComplete("call-w", "write", {"path": "out.txt", "content": "nope"}),
                StreamEnd("tool_use", 10, 5),
            ],
            [
                TextDelta("写入被权限拒绝"),
                TextComplete(),
                StreamEnd("end_turn", 10, 5),
            ],
        ],
    )
    opts = headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "--no-session", "写 out.txt"])
    res = asyncio.run(
        headless.run_headless_async(
            opts,
            provider_factory=lambda cfg: provider,
            summary_factory=lambda cfg: None,
        )
    )
    assert not (tmp_path / "out.txt").exists()
    assert res.status == "blocked" and res.exit_code == 1
    assert res.to_dict()["completion_report"]["status"] == "needs_attention"
    assert "write" in res.blocked_tools
    assert res.tool_calls[0]["is_error"] is True


def test_headless_cli_json_and_jsonl_via_cli_dispatch(tmp_path, monkeypatch, capsys):
    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    fake = _FakeProvider("fake-model-a", [[TextDelta("cli-ok"), TextComplete(), StreamEnd("end_turn", 5, 3)]])
    monkeypatch.setattr(headless, "new_provider", lambda cfg: fake)
    monkeypatch.setattr(headless, "summary_provider_for", lambda cfg: None)
    monkeypatch.setattr(sys, "argv", ["codepulse", "run", "--cwd", str(tmp_path), "--no-mcp", "--no-session", "--json", "hello"])

    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "completed"
    assert payload["answer"] == "cli-ok"

    fake2 = _FakeProvider("fake-model-a", [[TextDelta("stream-ok"), TextComplete(), StreamEnd("end_turn", 5, 3)]])
    monkeypatch.setattr(headless, "new_provider", lambda cfg: fake2)
    monkeypatch.setattr(sys, "argv", ["codepulse", "run", "--cwd", str(tmp_path), "--no-mcp", "--no-session", "--output-format", "jsonl", "hello"])
    with pytest.raises(SystemExit) as exc2:
        cli.main()
    assert exc2.value.code == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert lines[-1]["type"] == "done"
    assert lines[-1]["answer"] == "stream-ok"


def test_headless_timeout_returns_124(tmp_path, monkeypatch):
    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))

    class _SlowProvider:
        model = "fake-model-a"
        name = "fake"

        async def stream(self, _request, **_kwargs):
            await asyncio.sleep(2.0)
            yield StreamEnd("end_turn", 0, 0)

        async def close(self):
            return None

    opts = headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "--no-session", "--timeout", "0.05", "slow"])
    res = asyncio.run(
        headless.run_headless_async(
            opts,
            provider_factory=lambda cfg: _SlowProvider(),
            summary_factory=lambda cfg: None,
        )
    )
    assert res.exit_code == 124
    assert res.status == "timeout"


def test_headless_image_flag_attaches_valid_image_and_rejects_invalid(tmp_path, monkeypatch):
    from PIL import Image

    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    img_path = tmp_path / "shot.png"
    Image.new("RGB", (4, 4), color=(12, 34, 56)).save(img_path, format="PNG")
    bad_path = tmp_path / "bad.txt"
    bad_path.write_text("not an image", encoding="utf-8")

    provider = _FakeProvider(
        "fake-model-a",
        [[TextDelta("已看到图片"), TextComplete(), StreamEnd("end_turn", 8, 4)]],
    )
    opts = headless.parse_args(
        ["--cwd", str(tmp_path), "--no-mcp", "--no-session", "--image", "shot.png", "描述图片"]
    )
    res = asyncio.run(
        headless.run_headless_async(
            opts,
            provider_factory=lambda cfg: provider,
            summary_factory=lambda cfg: None,
        )
    )
    assert res.exit_code == 0
    assert res.answer == "已看到图片"
    sent_images = provider.requests[0].messages[0].images
    assert len(sent_images) == 1
    assert sent_images[0].media_type == "image/png"
    assert sent_images[0].name == "shot.png"

    bad_opts = headless.parse_args(
        ["--cwd", str(tmp_path), "--no-mcp", "--no-session", "--image", str(bad_path), "bad"]
    )
    with pytest.raises(ValueError, match="不支持的图片格式"):
        asyncio.run(headless.run_headless_async(bad_opts))

    monkeypatch.setattr(
        sys,
        "argv",
        ["codepulse", "run", "--cwd", str(tmp_path), "--no-mcp", "--no-session", "--image", "missing.png", "hi"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_headless_supports_subagent_delegation(tmp_path, monkeypatch):
    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    (tmp_path / "secret.txt").write_text("SubAgent-Delegation-OK", encoding="utf-8")

    provider = _FakeProvider(
        "fake-model-a",
        [
            [
                ToolCallComplete(
                    "call-agent",
                    "Agent",
                    {
                        "prompt": "读取 secret.txt 并汇报内容",
                        "description": "子代理读文件",
                        "subagent_type": "Explore",
                        "model": "inherit",
                    },
                ),
                StreamEnd("tool_use", 10, 5),
            ],
            [
                ToolCallComplete("child-read", "read", {"path": "secret.txt"}),
                StreamEnd("tool_use", 8, 4),
            ],
            [
                TextDelta("子代理回报：SubAgent-Delegation-OK"),
                TextComplete(),
                StreamEnd("end_turn", 10, 6),
            ],
            [
                TextDelta("主代理汇总：SubAgent-Delegation-OK"),
                TextComplete(),
                StreamEnd("end_turn", 12, 6),
            ],
        ],
    )
    opts = headless.parse_args(
        [
            "--cwd",
            str(tmp_path),
            "--no-mcp",
            "--no-session",
            "--permission-mode",
            "bypassPermissions",
            "请派子代理读取 secret.txt",
        ]
    )
    res = asyncio.run(
        headless.run_headless_async(
            opts,
            provider_factory=lambda cfg: provider,
            summary_factory=lambda cfg: None,
        )
    )
    assert res.exit_code == 0
    assert "SubAgent-Delegation-OK" in res.answer
    assert any(tc["name"] == "Agent" and not tc["is_error"] for tc in res.tool_calls)
    assert provider.closed is True


def test_headless_resume_blocked_turn_does_not_leak_prior_answer(tmp_path, monkeypatch):
    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))

    p1 = _FakeProvider("fake-model-a", [[TextDelta("第一轮答案"), TextComplete(), StreamEnd("end_turn", 5, 3)]])
    res1 = asyncio.run(
        headless.run_headless_async(
            headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "首轮问答"]),
            provider_factory=lambda cfg: p1,
            summary_factory=lambda cfg: None,
        )
    )
    assert res1.exit_code == 0 and res1.answer == "第一轮答案"

    from codepulse.agent.types import EMPTY_REPLY_MAX_RETRIES

    p2 = _FakeProvider(
        "fake-model-a",
        [
            [ToolCallComplete("call-w2", "write", {"path": "blocked.txt", "content": "x"}), StreamEnd("tool_use", 5, 3)],
            *[[StreamEnd("end_turn", 5, 1)] for _ in range(1 + EMPTY_REPLY_MAX_RETRIES)],
        ],
    )
    res2 = asyncio.run(
        headless.run_headless_async(
            headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "--resume", res1.session_id, "二轮写文件"]),
            provider_factory=lambda cfg: p2,
            summary_factory=lambda cfg: None,
        )
    )
    assert len(p2.requests) <= 2 + EMPTY_REPLY_MAX_RETRIES
    assert res2.status == "blocked"
    assert res2.exit_code == 1
    assert res2.answer == ""
    assert "write" in res2.blocked_tools


def test_headless_real_subprocess_cli_help_and_validation(tmp_path):
    import os
    import subprocess

    _write_config(tmp_path)
    env = dict(os.environ)
    env["CODEPULSE_HOME"] = str(tmp_path / "home")
    env["PYTHONIOENCODING"] = "utf-8"
    help_proc = subprocess.run(
        [sys.executable, "-m", "codepulse", "run", "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert help_proc.returncode == 0
    assert "--image" in help_proc.stdout
    assert "--permission-mode" in help_proc.stdout
    assert "--daemon" in help_proc.stdout

    bad_img = subprocess.run(
        [sys.executable, "-m", "codepulse", "run", "--cwd", str(tmp_path), "--image", "missing.png", "hi"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert bad_img.returncode == 2
    assert "图片文件不存在" in bad_img.stderr


def test_headless_daemon_flag_delegates_to_headless_runtime(tmp_path, monkeypatch):
    from codepulse.agent import headless_runtime

    called: list[list[str]] = []

    def fake_daemon(argv=None):
        called.append(list(argv or []))
        return 0

    monkeypatch.setattr(headless_runtime, "main", fake_daemon)
    rc = headless.main(["--daemon", "--cwd", str(tmp_path), "-m", "fake-model-a", "--permission-mode", "acceptEdits"])
    assert rc == 0
    assert called == [["--cwd", str(tmp_path), "--permission-mode", "acceptEdits", "--model", "fake-model-a"]]

    called.clear()
    rc2 = headless.main([
        "--daemon",
        "--cwd",
        str(tmp_path),
        "--max-turns",
        "7",
        "--allowed-tools",
        "read,glob",
    ])
    assert rc2 == 0
    assert called == [["--cwd", str(tmp_path), "--permission-mode", "default", "--max-turns", "7", "--allowed-tools", "read,glob"]]


def test_package_main_import_does_not_launch_cli(monkeypatch):
    import importlib
    import subprocess

    called = False

    def fail_if_called():
        nonlocal called
        called = True

    monkeypatch.setattr(cli, "main", fail_if_called)
    sys.modules.pop("codepulse.__main__", None)
    importlib.import_module("codepulse.__main__")
    assert called is False

    res = subprocess.run(
        [sys.executable, "-m", "codepulse", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res.returncode == 0
    assert "CodePulse" in res.stdout


def test_headless_unknown_tool_limit_reports_blocked(tmp_path, monkeypatch):
    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    calls = [
        [ToolCallComplete(f"u{i}", "nonexistent_tool", {}), StreamEnd("tool_calls", 5, 2)]
        for i in range(4)
    ]
    fake = _FakeProvider("fake-model-a", calls)
    opts = headless.parse_args(["--cwd", str(tmp_path), "--no-mcp", "--no-session", "test unknown"])
    res = asyncio.run(
        headless.run_headless_async(
            opts,
            provider_factory=lambda cfg: fake,
            summary_factory=lambda cfg: None,
        )
    )
    assert res.status == "blocked"
    assert res.exit_code == 1


@pytest.mark.parametrize("mode", ["text", "json", "jsonl"])
def test_cli_denied_delivery_contract(tmp_path, monkeypatch, capsys, mode):
    _write_config(tmp_path)
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    provider = _FakeProvider("fake-model-a", [
        [ToolCallComplete("w", "write", {"path": "out.txt", "content": "test"}), StreamEnd("tool_use", 10, 5)],
        [TextDelta("写入被权限拒绝"), TextComplete(), StreamEnd("end_turn", 10, 5)],
    ])
    monkeypatch.setattr(headless, "new_provider", lambda cfg: provider)
    monkeypatch.setattr(headless, "summary_provider_for", lambda cfg: None)
    code = headless.main(["--cwd", str(tmp_path), "--no-mcp", "--no-session",
                          "--output-format", mode, "写 out.txt"])
    captured = capsys.readouterr()
    assert code == 1 and not (tmp_path / "out.txt").exists()
    if mode == "text":
        assert "blocked" in captured.err
    else:
        result = json.loads(captured.out if mode == "json" else captured.out.splitlines()[-1])
        assert result["outcome"] == "answered" and result["status"] == "blocked"
        assert result["completion_report"]["status"] == "needs_attention"


def test_verified_alternative_can_resolve_a_blocked_attempt():
    from codepulse.verification import task_status

    assert task_status({"status": "completed"}, blocked=True) == "completed"
    assert task_status({"status": "answered"}, blocked=True) == "blocked"
    assert task_status({"status": "completed", "spec_violations": ["missing"]}) == "partial"


def test_answer_status_roundtrips_without_artifacts_or_tool_calls(tmp_path):
    from codepulse.conversation import Conversation
    from codepulse.sessions import load_session, save_session
    from codepulse.verification import display_outcome, should_save_report

    conversation = Conversation()
    for report, expected in [
        ({"status": "partial", "delivery": {}}, "partial"),
        ({"status": "needs_attention"}, "blocked"),
        ({"status": "answered", "pending_steering": 1}, "blocked"),
        ({"checkpoint_error": "disk full"}, "answered"),
        ({}, "answered"),
    ]:
        if expected != "answered":
            assert should_save_report(report)
        conversation.add_user("verify")
        conversation.add_assistant("reply", turn_status="answered", completion_report=report)
    save_session(str(tmp_path), "roundtrip", conversation)
    _, restored = load_session(str(tmp_path), "roundtrip")
    replies = restored.history[1::2]
    assert all(m.turn_status == "answered" for m in replies)
    assert [display_outcome(m) for m in replies] == ["partial", "blocked", "blocked", "answered", "answered"]
