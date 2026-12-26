"""Built-in tool vocabulary, display titles, argument summaries, and failure formatting.

Shared by preferences, terminal TUI, and desktop UI without introducing any
dependency on GUI packages or ``codepulse.desktop``.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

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
    "apply_patch",
    "run",
    "read_process",
    "kill_process",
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
    "apply_patch": ("应用多文件补丁", "编辑"),
    "deliver": ("交付产物", "交付"),
    "run": ("运行", "Shell"),
    "read_process": ("查看后台进程", "Shell"),
    "kill_process": ("终止后台进程", "Shell"),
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
    "terminal_id",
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


_ABS_WIN_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_QUOTED_PATH_RE = re.compile(
    r"""(?:Path|open|readFileSync|writeFileSync|statSync|existsSync)\s*\(\s*r?['"]([^'"]{1,260})['"]"""
)
_QUOTED_FILE_RE = re.compile(
    r"""r?['"]([^'"]+\.(?:py|js|ts|tsx|jsx|html|css|json|md|txt|yaml|yml|toml|sh|bat|ps1|csv|svg|png|jpg))['"]""",
    re.IGNORECASE,
)
_IMPORT_CHECK_RE = re.compile(r"""\bimport\s+([A-Za-z_][A-Za-z0-9_.]*)""")
_URL_RE = re.compile(r"""https?://[^\s'"`]+""")
_CURL_OUT_RE = re.compile(r"""(?:^|\s)(?:-o|--output)\s+['"]?([^\s'"]+)['"]?""")
_PYTHON_INLINE_RE = re.compile(r"""^\s*(?:py(?:thon(?:\d+(?:\.\d+)?)?)?(?:\.exe)?)\s+(?:-[A-Za-z]+\s+)*-c\s+(.+)$""", re.DOTALL)
_NODE_INLINE_RE = re.compile(r"""^\s*node(?:\.exe)?\s+(?:-[A-Za-z]+\s+)*-e\s+(.+)$""", re.DOTALL)
_CURL_CMD_RE = re.compile(r"""^\s*curl(?:\.exe)?\b""", re.IGNORECASE)


def shorten_display_path(raw_path: str, *, keep_parts: int = 2) -> str:
    """Shorten absolute paths for compact timeline rows while preserving readability."""
    text = str(raw_path or "").strip()
    if not text:
        return ""
    is_abs = text.startswith(("/", "\\\\")) or bool(_ABS_WIN_PATH_RE.match(text))
    if not is_abs:
        return text
    parts = [part for part in text.replace("\\", "/").split("/") if part and not part.endswith(":")]
    if not parts:
        return text
    if len(parts) <= keep_parts:
        return "/".join(parts)
    return "/".join(parts[-keep_parts:])


def _extract_inline_script_target(body: str) -> str:
    match = _QUOTED_PATH_RE.search(body) or _QUOTED_FILE_RE.search(body)
    if match:
        candidate = match.group(1).strip()
        if candidate:
            return shorten_display_path(candidate, keep_parts=1)
    return ""


def summarize_shell_command(command: str) -> str:
    """Turn verbose inline shell/script invocations into concise human-readable summaries."""
    compact = " ".join(str(command or "").split())
    if not compact:
        return ""

    # Inline Python one-liners (e.g. `python -c "from pathlib import Path; ..."`).
    py_match = _PYTHON_INLINE_RE.match(compact)
    if py_match:
        body = py_match.group(1)
        target = _extract_inline_script_target(body)
        lowered = body.lower()
        if target:
            if any(tok in lowered for tok in ("write_text", "write_bytes", "'w'", '"w"', "replace(")):
                return f"更新 {target} · python"
            if any(tok in lowered for tok in ("read_text", "read_bytes", "readlines", "open(")):
                return f"检查 {target} · python"
            return f"处理 {target} · python"
        imp = _IMPORT_CHECK_RE.search(body)
        if imp and len(compact) <= 120:
            mod = imp.group(1).split(".")[0]
            if mod not in {"sys", "os", "re", "json", "pathlib"}:
                return f"检查 {mod} 环境 · python"
        if len(compact) > 48:
            return "运行内联脚本 · python"

    # Inline Node one-liners (e.g. `node -e "const fs=require('fs'); ..."`).
    node_match = _NODE_INLINE_RE.match(compact)
    if node_match:
        body = node_match.group(1)
        target = _extract_inline_script_target(body)
        lowered = body.lower()
        if target:
            if "writefilesync" in lowered or "writefile(" in lowered:
                return f"更新 {target} · node"
            return f"检查 {target} · node"
        if len(compact) > 48:
            return "运行内联脚本 · node"

    # Verbose curl probes/downloads.
    if _CURL_CMD_RE.match(compact) and len(compact) > 42:
        url_match = _URL_RE.search(compact)
        if url_match:
            parsed = urlparse(url_match.group(0))
            host = parsed.netloc or url_match.group(0)
            path_head = "/".join(seg for seg in parsed.path.split("/")[:2] if seg)
            endpoint = f"{host}/{path_head}" if path_head else host
            out_match = _CURL_OUT_RE.search(compact)
            out_target = out_match.group(1) if out_match else ""
            if out_target and out_target.upper() not in {"NUL", "/DEV/NULL", "-"}:
                short_out = shorten_display_path(out_target, keep_parts=1)
                return f"下载 {short_out} · {host}"
            return f"检查 {endpoint} · curl"

    return compact


def tool_row_summary(name: str, arguments: dict) -> tuple[str, str]:
    """Return ``(display_summary, hover_detail)`` tailored for compact timeline rows."""
    if not arguments:
        return "", ""
    canonical = canonical_tool_name(name)
    if canonical == "run":
        raw_cmd = " ".join(str(arguments.get("command") or "")[:500].split())
        desc = " ".join(str(arguments.get("description") or "").split())
        if desc:
            return desc, (f"$ {raw_cmd}" if raw_cmd else "")
        summarized = summarize_shell_command(raw_cmd)
        hover = f"$ {raw_cmd}" if summarized and summarized != raw_cmd else ""
        return summarized, hover

    if canonical in {"search", "find"}:
        pattern = " ".join(str(arguments.get("pattern") or arguments.get("query") or "").split())
        raw_path = str(arguments.get("path") or arguments.get("file_path") or "").strip()
        short_path = shorten_display_path(raw_path, keep_parts=2) if raw_path else ""
        hover = raw_path if short_path and short_path != raw_path else ""
        if pattern and short_path:
            return f"{pattern} · {short_path}", hover
        if pattern:
            return pattern, hover
        if short_path:
            return short_path, hover

    if canonical in {"validate_file", "read_image", "read_document_image"}:
        raw_path = str(arguments.get("path") or arguments.get("file_path") or "").strip()
        short_path = shorten_display_path(raw_path, keep_parts=1) if raw_path else ""
        if short_path:
            return short_path, (raw_path if short_path != raw_path else "")

    return tool_summary(arguments), ""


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
    "search_irrelevant": "未命中相关资料",
    "search_empty": "暂无匹配结果",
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
                value, end = json.JSONDecoder().raw_decode(text)
                if not isinstance(value, (dict, str)) and text[end:].strip():
                    raise ValueError("leading json scalar followed by plain text")
            except (ValueError, RecursionError):
                if "[hook" in text:
                    return "运行前检查未通过，本次工具未执行。"
                if "Traceback" in text or "AttributeError:" in text:
                    return "工具执行时发生内部错误，本次操作未完成。"
                if "不符合工具 schema" in text or "additionalProperties" in text or "schema validation" in text.lower():
                    if "required" in text.lower() or "缺少" in text:
                        return "缺少必填参数"
                    return "参数格式有误"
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
    "shorten_display_path",
    "summarize_shell_command",
    "tool_activity_title",
    "tool_display",
    "tool_label",
    "tool_row_summary",
    "tool_summary",
]
