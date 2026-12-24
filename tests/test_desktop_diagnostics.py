"""Tests for desktop diagnostic logging, stderr capture, and /doctor diagnostics."""
from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace

import pytest
import yaml

from codepulse.desktop.chat.desktop_doctor import run_doctor_check
from codepulse.desktop.shell import desktop_logging
from codepulse.mcp.client import _StdioTransport


def test_desktop_logging_redacts_secrets_and_captures_none_stderr(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_logging, "_HOOKS_INSTALLED", True)
    monkeypatch.setattr(desktop_logging, "_ACTIVE_LOG_PATH", None)
    original_stderr = sys.stderr
    original_handlers = list(logging.getLogger().handlers)
    try:
        sys.stderr = None
        log_file = desktop_logging.configure_desktop_logging(tmp_path)
        assert desktop_logging.desktop_log_path() == log_file
        assert sys.stderr is not None
        print("mcp warning api_key=sk-secretvalue1234567890", file=sys.stderr)
        sys.stderr.flush()
        logging.getLogger("test.diag").error("boom token=figd_abcdefghijklmnop")
        for handler in logging.getLogger().handlers:
            handler.flush()
        content = log_file.read_text(encoding="utf-8")
        assert "sk-secretvalue1234567890" not in content
        assert "figd_abcdefghijklmnop" not in content
        assert "[redacted]" in content
        issues = desktop_logging.read_recent_log_issues(log_file, max_lines=5)
        assert len(issues) >= 2
        assert any("mcp warning" in item for item in issues)
    finally:
        sys.stderr = original_stderr
        root = logging.getLogger()
        for handler in list(root.handlers):
            if handler not in original_handlers:
                root.removeHandler(handler)
                handler.close()


def test_read_recent_log_issues_skips_partial_utf8_head_over_64kb(tmp_path):
    log_file = tmp_path / "desktop.log"
    filler = ("2026-11-25 [INFO] filler: 中文填充文本\n" * 3000).encode("utf-8")
    tail = "2026-11-25 [ERROR] demo: 完整尾部告警\n".encode("utf-8")
    log_file.write_bytes(filler + tail)
    issues = desktop_logging.read_recent_log_issues(log_file, max_lines=5)
    assert issues == ["2026-11-25 [ERROR] demo: 完整尾部告警"]


def test_stdio_close_cancels_stderr_task_even_when_wait_is_cancelled():
    async def check():
        transport = _StdioTransport(SimpleNamespace(name="fake"))
        never = asyncio.create_task(asyncio.sleep(60))
        transport._stderr_task = never

        class HangingProcess:
            returncode = None
            stdin = None
            stdout = None

            def kill(self):
                pass

            async def wait(self):
                await asyncio.sleep(60)

        transport.process = HangingProcess()
        close_task = asyncio.create_task(transport.close())
        await asyncio.sleep(0.02)
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_task
        assert never.cancelled() or never.done()

    asyncio.run(check())


def test_run_doctor_check_flags_invalid_yaml_syntax(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".codepulse.yaml").write_text("mcp_servers:\n  bad: [unclosed\n", encoding="utf-8")
    user_cfg = tmp_path / "user.yaml"
    user_cfg.write_text("providers: []\n", encoding="utf-8")

    report, _summary = asyncio.run(
        run_doctor_check(project, user_config=user_cfg, log_dir=tmp_path / "logs", probe_mcp=False)
    )
    assert "YAML 语法错误" in report
    assert "存在但模型配置有误" in report


def test_stderr_stream_bounds_unterminated_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_logging, "_HOOKS_INSTALLED", True)
    monkeypatch.setattr(desktop_logging, "_ACTIVE_LOG_PATH", None)
    original_stderr = sys.stderr
    original_handlers = list(logging.getLogger().handlers)
    try:
        sys.stderr = None
        log_file = desktop_logging.configure_desktop_logging(tmp_path)
        sys.stderr.write("A" * 9000)
        for handler in logging.getLogger().handlers:
            handler.flush()
        assert "AAAA" in log_file.read_text(encoding="utf-8")
    finally:
        sys.stderr = original_stderr
        root = logging.getLogger()
        for handler in list(root.handlers):
            if handler not in original_handlers:
                root.removeHandler(handler)
                handler.close()


def test_run_doctor_check_reports_config_logs_and_mcp_status(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "ok_server.py").write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if 'id' not in req: continue\n"
        "    m = req.get('method')\n"
        "    res = {'tools': [{'name': 'ping', 'description': 'p', 'inputSchema': {'type': 'object'}}]} if m == 'tools/list' else {}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res}), flush=True)\n",
        encoding="utf-8",
    )
    (project / ".codepulse.yaml").write_text(
        yaml.safe_dump({
            "mcp_servers": {
                "ok": {"type": "stdio", "command": sys.executable, "args": ["-u", "ok_server.py"]},
                "off": {"type": "stdio", "command": "anything", "enabled": False},
                "missing": {"type": "stdio", "command": "definitely-nonexistent-mcp-bin-xyz"},
            }
        }),
        encoding="utf-8",
    )
    from codepulse.config import load_mcp_servers
    from codepulse.mcp import trust as mcp_trust

    for server_name in ("ok", "missing"):
        cfg = next(item for item in load_mcp_servers(project) if item.name == server_name)
        mcp_trust.remember_trust(
            mcp_trust.DEFAULT_TRUST_PATH,
            str(project),
            server_name,
            mcp_trust.server_fingerprint(cfg),
        )
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "desktop.log").write_text("2026-11-25 [ERROR] demo: sample failure\n", encoding="utf-8")
    user_cfg = tmp_path / "user.yaml"
    user_cfg.write_text("providers: []\n", encoding="utf-8")

    report, summary = asyncio.run(
        run_doctor_check(
            project,
            user_config=user_cfg,
            log_dir=log_dir,
            model_name="TestModel",
            permission_mode="default",
            probe_mcp=True,
        )
    )
    assert "CodePulse 自检报告" in report
    assert "sample failure" in report
    assert "✓ ok" in report and "mcp__ok__ping" in report or "ping" in report
    assert "off" in report and "已停用" in report
    assert "✗ missing" in report and "未在 PATH 中找到命令" in report
    summary_map = dict(summary)
    assert summary_map["ok"] == "已连接 · 1 个工具"
    assert summary_map["missing"].startswith("连接失败")


def test_stdio_terminate_process_tree_falls_back_without_pid():
    killed = []

    class FakeProcess:
        returncode = None

        def kill(self):
            killed.append(True)
            self.returncode = -9

    asyncio.run(_StdioTransport._terminate_process_tree(FakeProcess()))
    assert killed == [True]
