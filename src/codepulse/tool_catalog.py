"""Built-in tool vocabulary, display titles, argument summaries, and failure formatting.

Shared by preferences, terminal TUI, and desktop UI without introducing any
dependency on GUI packages or ``codepulse.desktop``.
"""

from __future__ import annotations

import json

from codepulse.git_specs import GIT_TITLES, GIT_TOOL_NAMES
from codepulse.toolnames import canonical_tool_name

# Built-in tools users can toggle in settings; order matches the settings panel.
BUILTIN_TOOLS: tuple[str, ...] = (
    "read",
    "read_image",
    "review_ui",
    "read_document_image",
    "validate_file",
    "verify_task",
    "task_executions",
    "continue_task",
    "generate_image",
    "generate_video",
    "write",
    "edit",
    "run",
    "terminal_screenshot",
    *GIT_TOOL_NAMES,
    "start_preview",
    "find",
    "search",
    "web_search",
    "web_fetch",
    "get_weather",
    "browser",
    "browser_snapshot",
    "schedule",
    "schedule_list",
)

# Tool name -> (display label, category label).
TOOL_VOCABULARY: dict[str, tuple[str, str]] = {
    **{name: (title, "Git") for name, title in GIT_TITLES.items()},
    "discover_tools": ("选择工具", "协作"),
    "ask_user": ("补充必要信息", "对话"),
    "update_plan": ("更新计划", "任务"),
    "verify_task": ("验收任务成果", "验收"),
    "task_executions": ("查看执行记录", "任务"),
    "continue_task": ("续做中断任务", "任务"),
    "read": ("读取", "文件"),
    "read_image": ("查看图像", "图片"),
    "review_ui": ("审查网页截图", "验收"),
    "read_document_image": ("查看文档图像", "文档"),
    "validate_file": ("校验文件", "文件"),
    "generate_image": ("生成图片", "图片"),
    "generate_video": ("生成视频", "视频"),
    "write": ("编辑", "文件"),
    "edit": ("编辑", "编辑"),
    "deliver": ("交付产物", "交付"),
    "run": ("运行", "Shell"),
    "terminal_screenshot": ("截取终端运行画面", "Shell"),
    "find": ("查找", "搜索"),
    "search": ("搜索", "搜索"),
    "web_search": ("搜索网页", "联网"),
    "web_fetch": ("读取网页", "网页"),
    "get_weather": ("查询天气", "天气"),
    "browser": ("控制浏览器", "浏览器"),
    "browser_snapshot": ("读取浏览器", "浏览器"),
    "open_preview": ("打开右侧预览", "浏览器"),
    "start_preview": ("启动静态预览", "浏览器"),
    "schedule": ("管理定时任务", "调度"),
    "schedule_list": ("查看定时任务", "调度"),
    "load_skill": ("加载技能", "技能"),
    "install_skill": ("安装技能", "技能"),
    "Agent": ("启动子任务", "协作"),
    "TeamCreate": ("创建团队", "协作"),
    "TeamDelete": ("结束团队", "协作"),
    "ListTeams": ("查看团队", "协作"),
    "SpawnTeammate": ("启动协作成员", "协作"),
    "SendMessage": ("发送协作消息", "协作"),
    "TaskCreate": ("创建任务", "任务"),
    "TaskGet": ("查看任务", "任务"),
    "TaskList": ("查看任务列表", "任务"),
    "TaskUpdate": ("更新任务", "任务"),
    "TaskStop": ("停止任务", "任务"),
    "mcp__weather__get_weather": ("查询天气", "天气"),
    "mcp__fetch__fetch": ("读取网页", "网页"),
}

UNKNOWN_TOOL = "工具"

SUMMARY_KEYS: tuple[str, ...] = (
    "query",
    "command",
    "path",
    "file_path",
    "pattern",
    "city",
    "url",
    "name",
    "description",
)


def tool_summary(arguments: dict) -> str:
    """Return a single concise argument preview for tool activity rows."""
    value = next((arguments.get(key) for key in SUMMARY_KEYS if arguments.get(key)), "")
    if isinstance(value, (dict, list, tuple)):
        return "复杂参数"
    return " ".join(str(value)[:500].split())


def _format_mcp_tool_label(name: str) -> str:
    """Turn verbose ``mcp__server__action`` IDs into compact ``server/action`` labels."""
    if not name.startswith("mcp__"):
        return name
    rest = name[5:]
    if "__" not in rest:
        return rest or name
    server, action = rest.split("__", 1)
    if not server or not action:
        return name
    for prefix in ("API-", "api-", "api_"):
        if action.startswith(prefix) and len(action) > len(prefix):
            action = action[len(prefix):]
            break
    for prefix in (f"{server}_", f"{server}-"):
        if action.lower().startswith(prefix.lower()) and len(action) > len(prefix):
            action = action[len(prefix):]
            break
    return f"{server}/{action}"


def tool_display(name: str) -> tuple[str, str]:
    """Return (display_name, category_label) for a canonical or third-party tool."""
    canonical = canonical_tool_name(name)
    if canonical in TOOL_VOCABULARY:
        return TOOL_VOCABULARY[canonical]
    return (_format_mcp_tool_label(canonical), UNKNOWN_TOOL)


def _first_failure_line(text: str, limit: int = 60) -> str:
    for line in str(text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[:limit].rstrip() + "…"
    return ""


_CODE_REASONS = {
    "user_steering_interrupted": "按你的补充中止",
    "user_steering_pending": "补充到达前未执行",
}


def code_reason(code: str) -> str:
    """Return a short human-readable reason for known result codes."""
    return _CODE_REASONS.get(code or "", "")


def failure_reason(output: str) -> str:
    """Extract a short, actionable failure cause for collapsed UI rows."""
    value = output
    for _ in range(5):
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return ""
            try:
                value, _ = json.JSONDecoder().raw_decode(text)
            except (ValueError, RecursionError):
                if "[hook" in text:
                    return "运行前检查未通过，本次工具未执行。"
                if "Traceback" in text or "AttributeError:" in text:
                    return "工具执行时发生内部错误，本次操作未完成。"
                return _first_failure_line(text)
        if isinstance(value, str):
            continue
        if not isinstance(value, dict):
            return ""
        short = code_reason(value.get("code"))
        if short:
            return short
        if value.get("timed_out"):
            seconds = value.get("timeout_seconds")
            duration = f"（{seconds:g} 秒）" if type(seconds) in (int, float) and seconds > 0 else ""
            return f"命令执行超时{duration}"
        exit_code = value.get("exit_code")
        if exit_code not in (None, 0, "0"):
            return ""
        first = _first_failure_line(value.get("stderr"))
        if first:
            return first
        nested = next(
            (
                value[key]
                for key in ("content", "message", "error", "detail")
                if (isinstance(value.get(key), str) and value[key].strip())
                or (isinstance(value.get(key), dict) and value[key])
            ),
            None,
        )
        if nested is None:
            return ""
        value = nested
    return ""


def tool_activity_title(name: str, state: str, reason: str = "") -> str:
    """Format a localized action title for live and restored tool rows."""
    verb, kind = tool_display(name)
    if kind == UNKNOWN_TOOL and state in {"requested", "start", "end", "quiet"}:
        verb = "调用 " + verb
    prefix = {
        "requested": "准备",
        "start": "正在",
        "end": "已",
        "waiting": "等待授权 · ",
        "stopped": "已停止 · ",
        "failed": "执行失败 · ",
        "quiet": "已",
        "notice": "未完成 · ",
        "uncertain": "结果不确定 · ",
    }[state]
    title = prefix + verb
    return f"{title} · {reason}" if state in {"failed", "notice", "uncertain"} and reason else title


def tool_label(name: str) -> str:
    """Return only the localized tool display name."""
    return tool_display(name)[0]


__all__ = [
    "BUILTIN_TOOLS",
    "SUMMARY_KEYS",
    "TOOL_VOCABULARY",
    "UNKNOWN_TOOL",
    "code_reason",
    "failure_reason",
    "tool_activity_title",
    "tool_display",
    "tool_label",
    "tool_summary",
]
