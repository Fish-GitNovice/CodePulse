"""Tests for core protocol decoupling, centralized policy helpers, and startup extraction."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from codepulse.agent import Agent, CoreAgentProtocol
from codepulse.config import MCPServerConfig
from codepulse.desktop.desktop_glass import configure_desktop_gc
from codepulse.mcp.trust import trusted_mcp_config
from codepulse.permission.rule import is_safe_local_open_target
from codepulse.public_http import classify_browser_host, is_safe_markdown_href
from codepulse.tool import new_default_registry


def test_core_agent_protocol_and_runner_helpers(tmp_path):
    provider = SimpleNamespace(name="mock", model="m", protocol="openai")
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path))
    assert isinstance(agent, CoreAgentProtocol)


def test_centralized_core_security_policies(tmp_path):
    assert classify_browser_host("169.254.169.254", resolve=False) == "metadata"
    assert classify_browser_host("127.0.0.1", resolve=False) == "local"
    assert classify_browser_host("8.8.8.8", resolve=False) == "public"

    assert is_safe_markdown_href("https://example.com/a") is True
    assert is_safe_markdown_href("#section") is True
    assert is_safe_markdown_href(r"\attacker\share") is False
    assert is_safe_markdown_href("//attacker/share") is False
    assert is_safe_markdown_href("ms-msdt:/id") is False

    assert is_safe_local_open_target(Path("report.pdf")) is True
    assert is_safe_local_open_target(Path("payload.exe")) is False
    assert is_safe_local_open_target(r"\\attacker\share\doc.pdf") is False

    (tmp_path / ".codepulse.yaml").write_text(
        "mcp_servers:\n  proj:\n    type: stdio\n    command: python\n",
        encoding="utf-8",
    )
    cfg = MCPServerConfig(name="proj", type="stdio", command="python")
    assert trusted_mcp_config(cfg, tmp_path, trust_path=tmp_path / "trust.yaml") is False


def test_desktop_gc_config_threshold():
    thresholds = configure_desktop_gc()
    assert thresholds[0] >= 2000 and thresholds[1] >= 15 and thresholds[2] >= 30
