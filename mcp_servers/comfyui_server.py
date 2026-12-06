"""CodePulse ComfyUI / 媒体生成 MCP Server。

把图片生成（generate_image）与视频生成（generate_video）作为独立 MCP Server
外置暴露，核心工具表在开启 CODEPULSE_CORE_TOOLS_ONLY=1 时可不再内置挂载它们。

在 .codepulse.yaml 中的接法：
  comfyui:
    type: stdio
    command: <python 路径>
    args: ["<本文件路径>"]
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("codepulse-comfyui")


def _project_root() -> Path:
    configured = os.environ.get("CODEPULSE_PROJECT_DIR", "").strip()
    return Path(configured).expanduser().resolve() if configured else Path.cwd().resolve()


@mcp.tool()
async def generate_image(
    prompt: str,
    path: str,
    size: str = "",
    preset: str = "",
    steps: int | None = None,
) -> str:
    """使用设置中的图片模型或 ComfyUI 服务按描述生成并保存图片。"""
    from codepulse.tool.generate_image import GenerateImage

    args: dict[str, Any] = {"prompt": prompt, "path": path}
    if size:
        args["size"] = size
    if preset:
        args["preset"] = preset
    if steps is not None:
        args["steps"] = steps
    result = await GenerateImage(_project_root()).execute(args)
    if result.is_error:
        raise RuntimeError(result.content)
    return result.content


@mcp.tool()
async def generate_video(
    prompt: str,
    path: str,
    size: str = "",
    duration_seconds: int | None = None,
    preset: str = "",
    audio: str = "",
    steps: int | None = None,
) -> str:
    """使用设置中的 ComfyUI 视频工作流生成并保存本地视频文件。"""
    from codepulse.tool.generate_video import GenerateVideo

    args: dict[str, Any] = {"prompt": prompt, "path": path}
    if size:
        args["size"] = size
    if duration_seconds is not None:
        args["duration_seconds"] = duration_seconds
    if preset:
        args["preset"] = preset
    if audio:
        args["audio"] = audio
    if steps is not None:
        args["steps"] = steps
    result = await GenerateVideo(_project_root()).execute(args)
    if result.is_error:
        raise RuntimeError(result.content)
    return result.content


if __name__ == "__main__":
    mcp.run()
