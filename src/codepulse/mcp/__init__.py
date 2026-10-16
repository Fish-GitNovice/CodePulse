"""Small MCP client layer used to expose external tools to CodePulse.

Only the tools primitive is implemented. Resources, prompts, sampling and
server initiated notifications remain outside the host's tool registry
until needed.
"""

from .client import MCPError, MCPTool, MCPToolInfo, MCPClient
from .manager import MCPManager

__all__ = ["MCPClient", "MCPError", "MCPManager", "MCPTool", "MCPToolInfo"]
