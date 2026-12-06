"""Verification tests for externalizing vertical tools (weather / ComfyUI) to MCP & Skills."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from codepulse.artifacts import artifact_path
from codepulse.config import MCPServerConfig
from codepulse.mcp import trust as mcp_trust
from codepulse.tool import new_default_registry


def test_core_only_registry_excludes_vertical_tools(tmp_path, monkeypatch):
    default_reg = new_default_registry(tmp_path)
    default_names = {d["name"] for d in default_reg.definitions()}
    assert {"get_weather", "generate_image", "generate_video"} <= default_names

    core_reg = new_default_registry(tmp_path, include_vertical_tools=False)
    core_names = {d["name"] for d in core_reg.definitions()}
    assert not ({"get_weather", "generate_image", "generate_video"} & core_names)
    assert {"read", "write", "edit", "run", "deliver"} <= core_names

    monkeypatch.setenv("CODEPULSE_CORE_TOOLS_ONLY", "1")
    env_core_reg = new_default_registry(tmp_path)
    env_core_names = {d["name"] for d in env_core_reg.definitions()}
    assert not ({"get_weather", "generate_image", "generate_video"} & env_core_names)


def test_comfyui_mcp_server_and_implicit_artifacts(tmp_path, monkeypatch):
    from mcp_servers import comfyui_server

    monkeypatch.setenv("CODEPULSE_PROJECT_DIR", str(tmp_path))

    class FakeTool:
        def __init__(self, cwd):
            self.cwd = cwd

        async def execute(self, args):
            from codepulse.tool.base import Result

            out_path = self.cwd / args["path"]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"png")
            return Result(json.dumps({"status": "ok", "path": str(out_path)}), False, "ok")

    monkeypatch.setattr("codepulse.tool.generate_image.GenerateImage", FakeTool)
    res_text = asyncio.run(comfyui_server.generate_image(prompt="a cat", path="out/cat.png"))
    res = json.loads(res_text)
    assert res["status"] == "ok"

    detected = artifact_path("mcp__comfyui__generate_image", {"path": "out/cat.png"}, res_text, False, tmp_path)
    assert detected == (tmp_path / "out" / "cat.png").resolve()
    assert artifact_path("mcp__comfyui__generate_video", {"path": "v.mp4"}, json.dumps({"status": "ok", "path": str(tmp_path / "v.mp4")}), False, tmp_path) == (tmp_path / "v.mp4").resolve()


def test_bundled_mcp_servers_and_external_skills_exist():
    cfg_comfy = MCPServerConfig(name="comfyui", type="stdio", command=".venv/Scripts/python.exe", args=("mcp_servers/comfyui_server.py",))
    assert mcp_trust.is_bundled_server(mcp_trust.APP_ROOT, cfg_comfy) is True
    assert (Path("mcp_servers/skills/weather/SKILL.md")).is_file()
    assert (Path("mcp_servers/skills/comfyui/SKILL.md")).is_file()
