"""MCP 服务器首次使用信任确认的单元测试。"""

import pytest
import yaml

from codepulse.config import MCPServerConfig
from codepulse.mcp.trust import forget_project, is_trusted, load_trust, remember_trust, server_fingerprint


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


def test_env_value_changes_do_not_invalidate_trust_but_key_changes_do():
    config = MCPServerConfig("weather", "stdio", command="py", args=(), env={"TOKEN": "a"})
    fingerprint = server_fingerprint(config)
    rotated = MCPServerConfig("weather", "stdio", command="py", args=(), env={"TOKEN": "b"})
    assert server_fingerprint(rotated) == fingerprint  # 密钥轮换不触发重新确认
    renamed = MCPServerConfig("weather", "stdio", command="py", args=(), env={"TOKEN2": "a"})
    assert server_fingerprint(renamed) != fingerprint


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
