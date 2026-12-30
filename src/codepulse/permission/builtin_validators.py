"""Built-in tool argument schema validation and canonical permission rule key formatting."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from ..git_specs import GIT_TOOL_NAMES
from ..shell_runtime import SHELL_NAMES, command_identity, validate_run_options
from ..toolnames import AUTOMATION_TOOLS, FILE_TOOLS, NETWORK_TOOLS, PATH_READ_TOOLS, WRITE_TOOLS
from .models import PermissionDecision

_BUILTIN_REQUIRED_ARGS: dict[str, tuple[str, ...]] = {
    "run": ("command",),
    "read": ("path",),
    "read_image": ("path",),
    "review_ui": ("path", "goal"),
    "read_document_image": ("path",),
    "validate_file": ("path",),
    "generate_image": ("prompt", "path"),
    "generate_video": ("prompt", "path"),
    "write": ("path", "content"),
    "edit": ("path", "old_string", "new_string"),
    "find": ("pattern",),
    "search": ("pattern",),
    "load_skill": ("name",),
    "install_skill": ("source",),
}

_BUILTIN_OPTIONAL_ARGS: dict[str, set[str]] = {
    "review_ui": {"model"},
    "search": {"path", "glob", "symbols", "references"},
    "find": {"path", "repo_map", "focus", "max_chars"},
    "edit": {"edits"},
    "generate_video": {"size", "duration_seconds", "preset", "audio", "steps"},
    "generate_image": {"size", "preset", "steps"},
    "run": {"timeout", "shell", "env", "expected_exit_codes", "description", "run_in_background"},
    "read": {"offset", "limit", "force", "outline", "count_rows", "stat", "column"},
    "read_document_image": {"index", "mode"},
}


def _content(tool: str, args: dict[str, Any]) -> str:
    if tool in {"terminal_screenshot", "read_process", "kill_process", "apply_patch"} or tool in GIT_TOOL_NAMES:
        encoded = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    if tool in AUTOMATION_TOOLS:
        encoded = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        # Reusable grants remain exact without persisting form values or task text.
        return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    if tool in NETWORK_TOOLS:
        if tool == "get_weather":
            return " ".join(str(args.get(key, "")) for key in ("province", "city", "location_id")).strip()
        return str(args.get("query" if tool == "web_search" else "url", ""))
    if tool == "run":
        return command_identity(
            str(args.get("command", "")),
            args.get("shell"),
            env=args.get("env"),
            expected_exit_codes=args.get("expected_exit_codes"),
        )
    if tool in WRITE_TOOLS | PATH_READ_TOOLS:
        return str(args.get("path", ""))
    if tool == "load_skill":
        return str(args.get("name", ""))
    if tool == "install_skill":
        return str(args.get("source", ""))
    return str(args.get("pattern", ""))


def validate_builtin_args(tool: str, args: dict[str, Any]) -> PermissionDecision | None:
    """Validate arguments for built-in file, shell, search, media, and skill tools."""
    required = _BUILTIN_REQUIRED_ARGS[tool]
    if tool == "edit" and "edits" in args:
        if "old_string" in args or "new_string" in args:
            return PermissionDecision("deny", "edits 与 old_string/new_string 不能同时传入", "invalid_arguments")
        required = ("path",)
    for key in required:
        if not isinstance(args.get(key), str) or (key not in {"content", "new_string"} and not args[key].strip()):
            return PermissionDecision("deny", f"参数 {key} 必须为有效字符串", "invalid_arguments")
    optional = _BUILTIN_OPTIONAL_ARGS.get(tool, set())
    if tool == "run":
        try:
            validate_run_options(args)
        except ValueError as exc:
            return PermissionDecision("deny", str(exc), "invalid_arguments")
    for key, item in args.items():
        if tool == "edit" and key == "edits":
            if not isinstance(item, list) or not 1 <= len(item) <= 30:
                return PermissionDecision("deny", "edits 必须包含 1–30 条替换项", "invalid_arguments")
            for h in item:
                if (not isinstance(h, dict) or not isinstance(h.get("old_string"), str)
                        or not h["old_string"] or not isinstance(h.get("new_string"), str)):
                    return PermissionDecision("deny", "edits 每一项必须包含非空 old_string 与 new_string", "invalid_arguments")
            continue
        if tool == "read" and key == "stat":
            if not isinstance(item, str) or item not in {"max", "min"}:
                return PermissionDecision("deny", "stat 必须为 max 或 min", "invalid_arguments")
            continue
        if ((tool == "read" and key in {"force", "count_rows", "outline"})
                or (tool == "write" and key == "overwrite")
                or (tool == "find" and key == "repo_map")
                or (tool == "search" and key in {"symbols", "references"})
                or (tool == "run" and key == "run_in_background")):
            if type(item) is not bool:
                return PermissionDecision("deny", f"{key} 必须是布尔值", "invalid_arguments")
            continue
        if tool == "find" and key == "max_chars":
            if isinstance(item, bool) or not isinstance(item, int) or not 500 <= item <= 32000:
                return PermissionDecision("deny", "max_chars 必须是 500–32000 的整数", "invalid_arguments")
            continue
        if tool == "run" and key in {"env", "expected_exit_codes"}:
            continue  # Validated together at both execution boundaries.
        if tool == "read_document_image" and key == "mode":
            if not isinstance(item, str) or item not in {"page", "embedded"}:
                return PermissionDecision("deny", "mode 必须是 page 或 embedded", "invalid_arguments")
            continue
        if tool == "read_document_image" and key == "index":
            if type(item) is not int or not 1 <= item <= 10000:
                return PermissionDecision("deny", "index 必须是 1–10000 的整数", "invalid_arguments")
            continue
        if tool in {"generate_image", "generate_video"} and key == "steps":
            from ..media.comfyui_presets import MAX_STEPS

            if type(item) is not int or not 1 <= item <= MAX_STEPS:
                return PermissionDecision("deny", f"steps 必须是 1–{MAX_STEPS} 的整数步数", "invalid_arguments")
            continue
        if tool == "generate_video" and key == "duration_seconds":
            if isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 60:
                return PermissionDecision("deny", "duration_seconds 必须是 1–60 的整数秒数", "invalid_arguments")
            continue
        if tool == "read" and key in {"offset", "limit"}:
            if isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= (2000 if key == "limit" else 10000000):
                return PermissionDecision("deny", f"{key} 超出允许的整数范围", "invalid_arguments")
            continue
        if tool == "run" and key == "timeout":
            try:
                seconds = float(item)
                if isinstance(item, bool) or not math.isfinite(seconds) or seconds <= 0:
                    raise ValueError
            except (ValueError, TypeError, OverflowError):
                return PermissionDecision("deny", "timeout 必须为正的有限秒数", "invalid_arguments")
            continue
        if key not in set(required) | optional or not isinstance(item, str):
            return PermissionDecision("deny", f"无效或未知参数：{key}", "invalid_arguments")
    if tool in FILE_TOOLS and (not isinstance(args.get("path", "."), str) or "\0" in args.get("path", ".")):
        return PermissionDecision("deny", "文件路径无效", "invalid_arguments")
    if tool == "run" and "\0" in args["command"]:
        return PermissionDecision("deny", "命令包含空字符", "invalid_arguments")
    if tool == "run" and "shell" in args and args["shell"] not in SHELL_NAMES:
        return PermissionDecision("deny", "shell 必须是 cmd、powershell、pwsh、sh 或 bash", "invalid_arguments")
    return None
