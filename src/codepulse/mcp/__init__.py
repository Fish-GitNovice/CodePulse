"""Small MCP client layer used to expose external tools to CodePulse.

Only the tools primitive is implemented. Resources, prompts, sampling and
server initiated notifications remain outside the host's tool registry
until needed.
"""

from .client import MCPClient, MCPError, MCPTool, MCPToolInfo
from .manager import LazyMCPTool, MCPManager

__all__ = ["LazyMCPTool", "MCPClient", "MCPError", "MCPManager", "MCPTool", "MCPToolInfo"]
