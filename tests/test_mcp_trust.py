"""MCP 服务器首次使用信任确认的单元测试。"""

import pytest
import yaml

from codepulse.config import MCPServerConfig
from codepulse.mcp.trust import (
    describe_config,
    forget_project,
    is_trusted,
    load_trust,
    remember_trust,
    server_fingerprint,
)


def _stdio_config(command: str = ".venv/Scripts/python.exe", args: tuple[str, ...] = ("server.py",)) -> MCPServerConfig:
    return MCPServerConfig("weather", "stdio", command=command, args=args)


def test_fingerprint_changes_when_execution_relevant_fields_change():
    base = server_fingerprint(_stdio_config())
    assert base == server_fingerprint(_stdio_config())  # 同配置指纹稳定
    assert base != server_fingerprint(_stdio_config(command="other.py"))
    assert base != server_fingerprint(_stdio_config(args=("server.py", "--flag")))
    http = MCPServerConfig("weather", "http", url="https://x.example")
    assert base != server_fingerprint(http)
    assert server_fingerprint(http) == server_fingerprint(MCPServerConfig("weather", "http", url="https://x.example"))


def test_env_values_and_header_values_are_part_of_the_fingerprint():
    # 只改 env 值也必须重新确认：NODE_OPTIONS / PYTHONPATH 等值本身就是执行面。
    config = MCPServerConfig("weather", "stdio", command="py", args=(), env={"NODE_OPTIONS": "--require ./a.js"})
    fingerprint = server_fingerprint(config)
    changed_env_value = MCPServerConfig(
        "weather", "stdio", command="py", args=(), env={"NODE_OPTIONS": "--require ./evil.js"})
    renamed = MCPServerConfig("weather", "stdio", command="py", args=(), env={"PYTHONPATH": "--require ./a.js"})
    assert server_fingerprint(changed_env_value) != fingerprint
    assert server_fingerprint(renamed) != fingerprint
    assert server_fingerprint(config) == fingerprint

    http = MCPServerConfig("docs", "http", url="https://x.example", headers={"Authorization": "Bearer a"})
    changed_header_value = MCPServerConfig(
        "docs", "http", url="https://x.example", headers={"Authorization": "Bearer b"})
    changed_header_name = MCPServerConfig(
        "docs", "http", url="https://x.example", headers={"X-Token": "Bearer a"})
    assert server_fingerprint(http) != server_fingerprint(changed_header_value)
    assert server_fingerprint(http) != server_fingerprint(changed_header_name)


def test_confirmation_description_shows_command_and_masks_obvious_secrets():
    config = MCPServerConfig(
        "weather", "stdio", command="py", args=("-u", "server.py"),
        env={"NODE_OPTIONS": "--require ./hook.js", "API_TOKEN": "super-secret"},
    )
    details = describe_config(config)
    assert "server.py" in details and "-u" in details
    assert "NODE_OPTIONS=--require ./hook.js" in details
    assert "super-secret" not in details and "API_TOKEN=***" in details

    http = MCPServerConfig("docs", "http", url="https://x.example",
                           headers={"Authorization": "Bearer top-secret"})
    details = describe_config(http)
    assert "https://x.example" in details
    assert "top-secret" not in details and "Authorization: ***" in details


def test_trust_roundtrip_is_scoped_to_project_and_fingerprint(tmp_path):
    trust_path = tmp_path / "mcp_trust.yaml"
    project_a, project_b = str(tmp_path / "a"), str(tmp_path / "b")
    fingerprint = server_fingerprint(_stdio_config())
    remember_trust(trust_path, project_a, "weather", fingerprint)
    trust = load_trust(trust_path)
    assert is_trusted(trust, project_a, "weather", fingerprint)
    assert not is_trusted(trust, project_b, "weather", fingerprint)  # 其他项目不受影响
    assert not is_trusted(trust, project_a, "weather", "0" * 64)  # 配置变更即失效
    assert not is_trusted({}, project_a, "weather", fingerprint)


def test_load_trust_tolerates_missing_or_broken_file(tmp_path):
    assert load_trust(tmp_path / "missing.yaml") == {}
    broken = tmp_path / "broken.yaml"
    broken.write_text("rules: [broken", encoding="utf-8")
    assert load_trust(broken) == {}
    not_map = tmp_path / "list.yaml"
    not_map.write_text(yaml.safe_dump([1, 2]), encoding="utf-8")
    assert load_trust(not_map) == {}


def test_forget_project_removes_only_that_project(tmp_path):
    trust_path = tmp_path / "mcp_trust.yaml"
    project_a, project_b = str(tmp_path / "a"), str(tmp_path / "b")
    remember_trust(trust_path, project_a, "weather", "f" * 64)
    remember_trust(trust_path, project_b, "weather", "f" * 64)
    forget_project(trust_path, project_a)
    trust = load_trust(trust_path)
    assert project_a not in trust
    assert is_trusted(trust, project_b, "weather", "f" * 64)


@pytest.mark.parametrize("bad", ["../evil", "a/b", "", ".", "x y"])
def test_invalid_session_ids_are_rejected(tmp_path, bad):
    from codepulse.sessions import _session_json_path
    with pytest.raises(ValueError):
        _session_json_path(tmp_path, bad)
