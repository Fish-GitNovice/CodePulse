"""Human-readable approval detail rendering, strictly separate from grant keys."""
from __future__ import annotations

import json
import unicodedata
from pathlib import Path
from typing import Any

from ..shell_runtime import native_shell
from ..terminal_text import strip_terminal_escapes
from ..toolnames import AUTOMATION_TOOLS
from .rule import normalize_tool

_SECRET_NAME_PARTS = ("TOKEN", "SECRET", "PASS", "AUTH", "KEY")
_SENSITIVE_ENV_NAMES = frozenset({
    "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "NODE_OPTIONS",
    "PYTHONSTARTUP",
    "PYTHONPATH",
    "BASH_ENV",
    "ENV",
    "PERL5OPT",
    "RUBYOPT",
    "PROMPT_COMMAND",
})
_MAX_WRITE_PREVIEW_LINES = 20
_MAX_EDIT_PREVIEW_ITEMS = 3
_MAX_EDIT_SIDE_CHARS = 800
_MAX_PROMPT_PREVIEW_CHARS = 800
_MAX_JSON_PREVIEW_CHARS = 4000


def plain_text(text: str) -> str:
    """Strip ANSI/control escapes and Unicode format characters (bidi spoofing)."""
    cleaned = strip_terminal_escapes(str(text))
    return "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")


def mask_value(name: str, value: str) -> str:
    """Redact credential-like or execution-hijacking values while keeping others."""
    upper = str(name).upper()
    if upper in _SENSITIVE_ENV_NAMES or any(part in upper for part in _SECRET_NAME_PARTS):
        return "***"
    return str(value)


def _run(args: dict[str, Any], cwd: Path | str) -> str:
    command = str(args.get("command", ""))
    shell = str(args.get("shell") or native_shell())
    lines = [
        f"命令：{command}",
        f"解释器：{shell}",
        f"工作目录：{cwd}",
    ]
    env = args.get("env")
    if isinstance(env, dict) and env:
        # Redact all run env values so secrets and command-injection overrides never leak.
        pairs = ", ".join(f"{key}=***" for key in sorted(env, key=str))
        lines.append(f"环境变量：{pairs}")
    expected = args.get("expected_exit_codes")
    if expected is not None and expected != [0]:
        lines.append(f"接受退出码：{expected}")
    return "\n".join(lines)


def _write(args: dict[str, Any]) -> str:
    path = str(args.get("path", ""))
    overwrite = args.get("overwrite")
    action = "覆盖" if overwrite is True else "新建" if overwrite is False else "新建或覆盖"
    content = str(args.get("content", ""))
    all_lines = content.splitlines()
    total_lines = len(all_lines)
    total_chars = len(content)
    lines = [f"路径：{path}", f"操作：{action}"]
    if all_lines:
        lines.append("\n".join(all_lines[:_MAX_WRITE_PREVIEW_LINES]))
    lines.append(f"（共 {total_lines} 行 / {total_chars} 字符）")
    return "\n".join(lines)


def _truncate_edit_side(value: Any) -> str:
    text = str(value)
    if len(text) > _MAX_EDIT_SIDE_CHARS:
        return f"{text[:_MAX_EDIT_SIDE_CHARS]}…（已省略 {len(text) - _MAX_EDIT_SIDE_CHARS} 字符）"
    return text


def _edit(args: dict[str, Any]) -> str:
    path = str(args.get("path", ""))
    lines = [f"路径：{path}"]
    edits = args.get("edits")
    if isinstance(edits, list) and edits:
        for item in edits[:_MAX_EDIT_PREVIEW_ITEMS]:
            if isinstance(item, dict):
                lines.append(f"- {_truncate_edit_side(item.get('old_string', ''))}")
                lines.append(f"+ {_truncate_edit_side(item.get('new_string', ''))}")
        hidden = len(edits) - _MAX_EDIT_PREVIEW_ITEMS
        if hidden > 0:
            lines.append(f"……（其余 {hidden} 处已折叠，共 {len(edits)} 处）")
    else:
        lines.append(f"- {_truncate_edit_side(args.get('old_string', ''))}")
        lines.append(f"+ {_truncate_edit_side(args.get('new_string', ''))}")
    return "\n".join(lines)


def _browser(args: dict[str, Any]) -> str:
    lines = [f"动作：{args.get('action', '')}"]
    if args.get("url"):
        lines.append(f"地址：{args['url']}")
    locator = args.get("locator")
    if locator:
        loc_text = json.dumps(locator, ensure_ascii=False, sort_keys=True) if isinstance(locator, dict) else str(locator)
        lines.append(f"定位：{loc_text}")
    if args.get("path"):
        lines.append(f"落盘：{args['path']}")
    return "\n".join(lines)


def _automation(tool: str, args: dict[str, Any]) -> str:
    if tool == "browser":
        return _browser(args)
    if tool == "schedule":
        lines = [f"动作：{args.get('action', '')}"]
        name = str(args.get("name", ""))
        kind = str(args.get("kind", ""))
        if name or kind:
            lines.append(f"任务：{name}（{kind}）" if kind else f"任务：{name}")
        triggers = [
            f"{key}={args[key]}"
            for key in ("cron", "run_at", "seconds")
            if args.get(key) is not None and args.get(key) != ""
        ]
        if triggers:
            lines.append("触发：" + "，".join(triggers))
        prompt = args.get("prompt")
        if prompt:
            text = str(prompt)
            snippet = text[:_MAX_PROMPT_PREVIEW_CHARS]
            if len(text) > _MAX_PROMPT_PREVIEW_CHARS:
                snippet += "…"
            lines.append(f"内容：{snippet}")
        return "\n".join(lines)
    if tool in {"open_preview", "start_preview"}:
        lines = []
        if args.get("url"):
            lines.append(f"地址：{args['url']}")
        if args.get("path"):
            lines.append(f"目录：{args['path']}")
        return "\n".join(lines)
    return ""


def _json(args: dict[str, Any]) -> str:
    text = json.dumps(args, ensure_ascii=False, indent=2, sort_keys=True)
    if len(text) > _MAX_JSON_PREVIEW_CHARS:
        omitted = len(text) - _MAX_JSON_PREVIEW_CHARS
        return f"{text[:_MAX_JSON_PREVIEW_CHARS]}\n…（已省略 {omitted} 字符）"
    return text


def render(tool: str, args: dict[str, Any], *, cwd: Path | str, category: str) -> str:
    """Render human-facing details for an approval prompt, or '' to fall back to content."""
    if category in {"mcp", "agent", "skill", "external"}:
        return plain_text(_json(args))
    tool_key = normalize_tool(tool)
    if tool_key == "run":
        text = _run(args, cwd)
    elif tool_key == "write":
        text = _write(args)
    elif tool_key == "edit":
        text = _edit(args)
    elif tool_key in AUTOMATION_TOOLS:
        text = _automation(tool_key, args)
    elif tool_key.startswith("mcp__"):
        text = _json(args)
    else:
        return ""
    return plain_text(text) if text else ""
