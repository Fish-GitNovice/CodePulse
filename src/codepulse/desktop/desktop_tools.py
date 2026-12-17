"""桌面端的内置工具词汇表与图标映射；共用词汇已下沉到 ``codepulse.tool_catalog``。"""

from __future__ import annotations

from codepulse.tool_catalog import (
    BUILTIN_TOOLS,
    SUMMARY_KEYS,
    TOOL_VOCABULARY,
    UNKNOWN_TOOL,
    _first_failure_line,
    code_reason,
    failure_reason,
    shorten_display_path,
    summarize_shell_command,
    tool_activity_title,
    tool_display,
    tool_label,
    tool_row_summary,
    tool_summary,
)
from codepulse.toolnames import canonical_tool_name

_CATEGORY_ICONS = {
    "Git": "terminal",
    "对话": "tool_message",
    "验收": "tool_check",
    "任务": "list",
    "文件": "file",
    "图片": "image",
    "文档": "image",
    "视频": "tool_video",
    "编辑": "tool_edit",
    "交付": "folder",
    "Shell": "terminal",
    "搜索": "search",
    "联网": "search",
    "网页": "browser",
    "天气": "tool_weather",
    "浏览器": "browser",
    "调度": "clock",
    "技能": "tool_skill",
    "协作": "tool_team",
}


def tool_icon(name: str) -> str:
    """Use the same functional symbol for live and restored tool records."""
    name = canonical_tool_name(name)
    if name in {"write", "edit"}:
        return "tool_edit"
    if name == "validate_file":
        return "tool_check"
    if name == "SendMessage":
        return "tool_message"
    return _CATEGORY_ICONS.get(tool_display(name)[1], "tool_plugin")


def quiet_tool_activity(name: str, arguments: dict, state: str, *, failed: bool = False) -> bool:
    """Routine presentation and cleanup stay internal; errors and approvals remain visible."""
    name = canonical_tool_name(name)
    routine = name in {"open_preview", "deliver"} or (name == "browser" and arguments.get("action") == "close")
    return routine and state in {"requested", "start", "end"} and not failed


__all__ = [
    "BUILTIN_TOOLS",
    "SUMMARY_KEYS",
    "TOOL_VOCABULARY",
    "UNKNOWN_TOOL",
    "_first_failure_line",
    "code_reason",
    "failure_reason",
    "quiet_tool_activity",
    "shorten_display_path",
    "summarize_shell_command",
    "tool_activity_title",
    "tool_display",
    "tool_icon",
    "tool_label",
    "tool_row_summary",
    "tool_summary",
]
