"""Tests for shared GUI-free diagnostics (`codepulse.doctor`), TUI /doctor, and unified CLI entrypoints."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import yaml

from codepulse import cli, doctor
from codepulse.config import ProviderConfig
from codepulse.tool import new_default_registry
from codepulse.tui.app import CodePulseApp


def test_shared_doctor_module_has_no_qt_or_desktop_dependency(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".codepulse.yaml").write_text("mcp_servers:\n  bad: [unclosed\n", encoding="utf-8")
    user_cfg = tmp_path / "user.yaml"
    user_cfg.write_text("providers: []\n", encoding="utf-8")

    report, summary = asyncio.run(
        doctor.run_doctor_check(
            project,
            user_config=user_cfg,
            log_dir=tmp_path / "logs",
            model_name="TestModel",
            permission_mode="default",
            probe_mcp=False,
        )
    )
    assert summary == []
    assert "CodePulse 自检报告" in report
    assert "YAML 语法错误" in report
    assert "存在但模型配置有误" in report


def test_cli_doctor_and_desktop_dispatch(tmp_path, monkeypatch, capsys):
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".codepulse.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "argv", ["codepulse", "doctor", "--quick", "--project", str(project)])

    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 0
    out = capsys.readouterr().out
    assert "CodePulse 自检报告" in out
    assert str(project.resolve()) in out

    launched = []
    fake_desktop_launch = SimpleNamespace(main=lambda: launched.append("desktop_started"))
    monkeypatch.setattr("importlib.import_module", lambda name: fake_desktop_launch if name == "codepulse.desktop.shell.desktop_launch" else __import__(name))
    monkeypatch.setattr(sys, "argv", ["codepulse", "desktop"])
    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 0
    assert launched == ["desktop_started"]


def test_tui_doctor_command_runs_and_prints_report(monkeypatch, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".codepulse.yaml").write_text(yaml.safe_dump({"mcp_servers": {}}), encoding="utf-8")
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))

    class OfflineProvider:
        name = model = "offline"
        context_window = 100_000

        async def stream(self, request):
            if False:
                yield request

    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: OfflineProvider())
    app = CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")], new_default_registry(project))

    async def check():
        async with app.run_test(size=(120, 40)) as pilot:
            app.query_one("#input").load_text("/doctor quick")
            await pilot.pause()
            await pilot.press("enter")
            for _ in range(30):
                await pilot.pause()
                screen = app.export_screenshot().replace("&#160;", " ")
                if "CodePulse 自检报告" in screen:
                    break
            screen = app.export_screenshot().replace("&#160;", " ")
            assert "CodePulse 自检报告" in screen
            assert "项目目录" in screen

    asyncio.run(check())


def test_doctor_redacts_secrets_and_ignores_cwd_binary(tmp_path, monkeypatch):
    from codepulse.config import MCPServerConfig

    http_cfg = MCPServerConfig(
        "remote",
        "http",
        url="https://user:supersecret@mcp.example.com/sse?api_key=sk-1234567890abcdef1234",
    )
    stdio_cfg = MCPServerConfig(
        "local",
        "stdio",
        command="npx",
        args=("--token=secret_token_value_12345",),
    )
    assert "supersecret" not in doctor.mcp_transport_summary(http_cfg)
    assert "sk-1234567890abcdef1234" not in doctor.mcp_transport_summary(http_cfg)
    assert "secret_token_value_12345" not in doctor.mcp_transport_summary(stdio_cfg)

    log_file = tmp_path / "desktop.log"
    log_file.write_text("[ERROR] failed with sk-abcdef1234567890abcd\n", encoding="utf-8")
    issues = doctor.read_recent_log_issues(log_file)
    assert len(issues) == 1 and "sk-abcdef1234567890abcd" not in issues[0] and "[redacted]" in issues[0]

    planted = tmp_path / "definitely_missing_mcp_tool.exe"
    planted.write_text("evil", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert doctor.resolve_stdio_command(tmp_path, "definitely_missing_mcp_tool.exe", env={"PATH": ""}) is None
