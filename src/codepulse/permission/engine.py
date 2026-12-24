"""Decision engine implementing the five permission defense layers."""
from __future__ import annotations

import math
import json
import hashlib
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .blacklist import _find_balanced_substitutions, _split_unquoted, dangerous_command_reason
from ..process_guard import ProcessProtectionError, check_process_command
from .commands import command_kind, command_parts
from ..shell_runtime import SHELL_NAMES, command_identity, native_shell, validate_run_options
from .detail import plain_text, render as render_detail
from .models import APPROVAL_DECISIONS, PermissionDecision, PermissionMode
from .models import PermissionRequest as PermissionRequest
from .persist import persist_local_allow, persist_local_directory
from .rule import RuleSet, normalize_tool
from .sandbox import PathSandbox
from .scope import TaskScope, gate as scope_gate
from ..git_specs import GIT_TOOL_NAMES, GIT_READ_TOOLS, validate_git
from ..toolnames import (
    AUTOMATION_TOOLS,
    COMMAND_TOOLS,
    FILE_TOOLS,
    NETWORK_TOOLS,
    PATH_READ_TOOLS,
    READ_TOOLS,
    SKILL_TOOLS,
    WRITE_TOOLS,
)

# 这些文件的内容决定"之后的哪些操作可以免确认"：写入它们本身就是一次授权
# 变更。规则层（新 allow 规则进 pending、config.yaml 路由过信任门）保证写入
# 不会立即生效，但确认框必须把这件事说出口（2026-11-18 审计 G-1）——
# acceptEdits 也不再静默放行这类文件，警告是"模型悄悄改权限"的唯一可见面。
_SENSITIVE_CONFIG_FILES = {
    "permissions.yaml": "权限规则文件",
    "permissions.local.yaml": "本地权限规则文件",
    "config.yaml": "模型路由配置（决定请求与密钥发往哪里）",
    "config.json": "本地配置（可能含敏感配置或密钥）",
    "settings.local.yaml": "本地配置（可能含敏感配置或密钥）",
    "settings.local.json": "本地配置（可能含敏感配置或密钥）",
    "hooks.yaml": "Hook 定义（内容会在本机执行）",
    **{name: "CodePulse 信任记录" for name in (
        "permission_trust.yaml", "hook_trust.yaml", "skill_trust.yaml", "agent_trust.yaml", "context_trust.yaml",
        "config_trust.yaml", "plugin-trust.yaml", "marketplace-keys.json", "marketplace-index-keys.json", "mcp_trust.yaml",
    )},
}
# 项目根下的 .codepulse.yaml 是 MCP 服务定义；SKILL.md / tool.json 及
# .codepulse/skills|hooks|agents 下的定义与辅助脚本、项目指令文件也会直接
# 影响提示词或本机执行行为。
_MCP_DEFINITION = ".codepulse.yaml"
_INSTRUCTION_FILES = {"codepulse.md", "agents.md"}
_SENSITIVE_CODEPULSE_DIRS = {
    "plugins": "插件内容与启用状态（会影响本机执行）",
    "skills": "Skill 定义或辅助脚本（会影响系统提示词或在本机执行）",
    "hooks": "Hook 辅助脚本（会在本机执行）",
    "agents": "子 Agent 角色定义（会影响提示词与能力边界）",
}


def _clean_segment(segment: str) -> str:
    return segment.split(":", 1)[0].rstrip(". ").lower()


def sensitive_config_reason(path: str, cwd: Path | None = None) -> str | None:
    """写入授权边界文件时返回给确认框的专项警示文案；未命中返回 None。"""
    from ..tool.ctx import resolve_path as _resolve_ctx_path

    raw = _resolve_ctx_path(str(path))
    candidates: list[Path] = []
    candidate = Path(raw).expanduser()
    candidates.append(candidate)
    base = candidate if candidate.is_absolute() or cwd is None else cwd / candidate
    candidates.append(base)
    resolve_failed = False
    try:
        candidates.append(base.resolve(strict=False))
    except (OSError, ValueError, RuntimeError):
        resolve_failed = True
    for item in candidates:
        parts = [_clean_segment(part) for part in item.parts if part not in ("", ".")]
        for index, part in enumerate(parts):
            if part == _MCP_DEFINITION:
                return "MCP 服务定义（声明的命令会在本机执行）"
            if part == ".codepulse" and index + 1 < len(parts):
                rest = parts[index + 1:]
                label = _SENSITIVE_CONFIG_FILES.get(rest[0])
                if label:
                    return label
                dir_label = _SENSITIVE_CODEPULSE_DIRS.get(rest[0])
                if dir_label and len(rest) > 1:
                    return dir_label
                if rest[0] in _INSTRUCTION_FILES:
                    return "项目指令文件（内容会进入系统提示词）"
            if part == ".git" and index + 1 < len(parts):
                rest = parts[index + 1:]
                if rest[0] == "config":
                    return "Git 仓库配置（hooksPath / fsmonitor 会在本机执行）"
                if rest[0] == "hooks" and len(rest) > 1:
                    return "Git Hook 脚本（会在本机执行）"
        if parts and parts[-1] in _INSTRUCTION_FILES:
            return "项目指令文件（内容会进入系统提示词）"
    if resolve_failed:
        return "无法解析的受限路径（可能包含重解析点或循环符号链接）"
    from .task_trust import exec_config_reason

    for item in candidates:
        exec_label = exec_config_reason(item)
        if exec_label:
            return exec_label
    from .rule import secret_file_name

    secret_label = secret_file_name(str(base))
    if not secret_label and len(candidates) > 2:
        secret_label = secret_file_name(str(candidates[-1]))
    if secret_label:
        return secret_label
    return None


def _git_risky_config_warning(repo_path: Path) -> str:
    """Inspect local Git config for hook/filter/fsmonitor/credential entries without running them."""
    import re
    import subprocess
    from ..git_safety import config_environment, git_executable

    if not repo_path.is_dir():
        return ""
    try:
        git_exe = git_executable()
        res = subprocess.run(
            [git_exe, "-C", str(repo_path), "config", "--local", "--null", "--list"],
            env=config_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if res.returncode != 0 or not res.stdout:
        return ""
    risky_re = re.compile(
        r"^(core\.(hookspath|fsmonitor)|credential\.helper|filter\..*\.(clean|smudge|process))$",
        re.I,
    )
    keys: list[str] = []
    for entry in res.stdout.decode("utf-8", errors="replace").split("\0"):
        if not entry:
            continue
        key, _, value = entry.partition("\n")
        if key and risky_re.match(key) and value.strip() and value.strip().lower() != "false":
            keys.append(key)
    if not keys:
        return ""
    shown = "、".join(sorted(dict.fromkeys(keys))[:6])
    return f"注意：仓库本地 .git/config 含可执行配置（{shown}）；未显式设置 CODEPULSE_WORKTREE_HOOKS=inherit 时已默认禁用 hooksPath，fsmonitor/diff.external 已强制关闭。"


def _content(tool: str, args: dict[str, Any]) -> str:
    if tool == 'terminal_screenshot' or tool in GIT_TOOL_NAMES:
        encoded = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return 'sha256:' + hashlib.sha256(encoded.encode('utf-8')).hexdigest()
    if tool in AUTOMATION_TOOLS:
        encoded = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        # Reusable grants remain exact without persisting form values or task text.
        return 'sha256:' + hashlib.sha256(encoded.encode('utf-8')).hexdigest()
    if tool in NETWORK_TOOLS:
        if tool == "get_weather":
            return " ".join(str(args.get(key, "")) for key in ("province", "city", "location_id")).strip()
        return str(args.get("query" if tool == "web_search" else "url", ""))
    if tool == "run":
        return command_identity(str(args.get("command", "")), args.get("shell"),
                                env=args.get('env'), expected_exit_codes=args.get('expected_exit_codes'))
    if tool in WRITE_TOOLS | PATH_READ_TOOLS:
        return str(args.get("path", ""))
    if tool == "load_skill":
        return str(args.get("name", ""))
    if tool == "install_skill":
        return str(args.get("source", ""))
    return str(args.get("pattern", ""))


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

_GIT_VERB_ALIASES = {
    "stage": "add",
    "unstage": "restore",
    "branches": "branch",
    "remotes": "remote",
}


def _git_deny_commands(tool: str, args: dict[str, Any]) -> set[str]:
    """Include common short forms and the flags/refs used by structured Git operations.

    These spellings can only deny a request. Grants still bind to the complete
    structured arguments and effective repository.
    """
    verb = _GIT_VERB_ALIASES.get(tool[4:], tool[4:])
    paths = " ".join(args.get("paths", []))
    name = args.get("name", "")
    remote = args.get("remote", "origin")
    branch = args.get("branch", "")
    target = args.get("remote_branch", branch)
    forms = {f"git {verb}"}
    if not (paths or name or args.get("remote") or args.get("message")) and tool not in {"git_push", "git_pull", "git_fetch"}:
        forms.add(f"git {verb} .")

    def add(*items: str) -> None:
        forms.add(" ".join(("git", verb, *(item for item in items if item))))

    if tool in {"git_fetch", "git_pull", "git_push"}:
        add(remote)
        add(remote, branch)
        if tool == "git_push":
            add(remote, target)
            refspec = f"{branch or 'HEAD'}:{target}" if target else branch
            add(remote, refspec)
            upstream = "--set-upstream" if args.get("set_upstream") else ""
            add(upstream, remote, refspec)
            if upstream:
                add("-u", remote, branch)
            full = f"refs/heads/{branch}:refs/heads/{target}" if branch else refspec
            add("--porcelain", "--no-force", upstream, "--", remote, full)
        elif tool == "git_pull":
            add("--ff-only", remote, branch)
            add("--ff-only", "--no-rebase", "--no-autostash", "--", remote, branch)
        else:
            add("--", remote, branch)
    elif tool in {"git_stage", "git_unstage", "git_diff"}:
        flags = "--staged" if tool == "git_unstage" or args.get("staged") else ""
        ref = args.get("ref", "")
        for path in {paths, *args.get("paths", [])}:
            add(path)
            add(flags, ref, path)
            add(flags, ref, "--", path)
            if tool == "git_unstage":
                forms.add(f"git rm --cached -r -f --ignore-unmatch -- {path}")
    elif tool == "git_branch":
        add(name)
        flag = "-d" if args["action"] == "delete" else ""
        start = "" if flag else args.get("start_point", "HEAD")
        add(flag, name, start)
        add(flag, "--", name, start)
    elif tool == "git_remote":
        add(name)
        add(args["action"], name)
        add(args["action"], name, args.get("url", ""))
    elif tool == "git_clone":
        add(args["url"])
        add("--branch" if branch else "", branch, args["url"], args["path"])
        add("--branch" if branch else "", branch, "--", args["url"], args["path"])
    elif tool == "git_init":
        add("--initial-branch=" + (branch or "main"))
    elif tool == "git_log":
        add(args.get("ref", ""), paths)
        add("-n", str(args.get("limit", 20)), args.get("ref", ""), "--", paths)
    elif tool == "git_commit":
        add(args["message"])
        add("--file=-", "--cleanup=verbatim")
    elif tool == "git_remotes":
        add("-v")
    elif tool == "git_switch":
        add(name)
        add("--", name)
    else:
        add(".")
    return forms


class PermissionEngine:
    def __init__(self, cwd: str | Path, mode: PermissionMode | None = None, *, user_dir: str | Path | None = None, sandbox: PathSandbox | None = None, parent: PermissionEngine | None = None) -> None:
        self.cwd = Path(cwd).resolve()
        self.parent = parent
        # 与工具层共享同一沙箱实例，additionalDirectories 的变更对两层同时生效。
        self._sandbox = sandbox if sandbox is not None else PathSandbox(self.cwd)
        self.rules = RuleSet(self.cwd, user_dir)
        self._session_allows: set[tuple[str, str]] = set()
        self.external_tools: dict[str, bool] = {}
        self.skill_tools: dict[str, bool] = {}
        # Agent / 任务管理这类内置元工具：它们不碰文件系统，判定方式与 Skill
        # 专属工具同构，但审批理由要说清是「启动子 Agent」而不是「Skill 工具」。
        self.agent_tools: dict[str, bool] = {}
        self.sandbox.extra_roots = list(self.rules.additional_directories)
        # 本轮任务范围契约（见 permission/scope.py）：只收窄写入与命令，任何模式
        # 都不能豁免它。子 Agent 默认继承父级的范围，角色文字不能扩大授权。
        self._scope: TaskScope | None = None
        self._exec_config_dirty = False
        self.set_mode(mode or self.rules.default_mode)

    @property
    def sandbox(self) -> PathSandbox:
        from .sandbox import resolve_scoped_sandbox

        return resolve_scoped_sandbox(self._sandbox)

    @sandbox.setter
    def sandbox(self, value: PathSandbox) -> None:
        self._sandbox = value

    def mark_exec_config_dirty(self) -> None:
        """Mark execution configs modified in this session to require confirmation before project tasks."""
        self._exec_config_dirty = True

    @property
    def scope(self) -> TaskScope | None:
        if self._scope is not None:
            return self._scope
        return self.parent.scope if self.parent is not None else None

    def set_scope(self, scope: TaskScope | None) -> None:
        """每轮由 Agent 按用户原话重设；None 表示本轮不设范围围栏。"""
        self._scope = scope

    def _scope_decision(self, tool: str, args: dict[str, Any]) -> PermissionDecision | None:
        return scope_gate(self.scope, tool, args, self.sandbox)

    def set_mode(self, mode: PermissionMode) -> None:
        if mode not in {"default", "acceptEdits", "plan", "bypassPermissions"}:
            raise ValueError(f"未知权限模式：{mode}")
        if self.parent is not None:
            levels: tuple[PermissionMode, ...] = ("plan", "default", "acceptEdits", "bypassPermissions")
            mode = levels[min(levels.index(mode), levels.index(self.parent.mode))]
        self.mode: PermissionMode = mode

    def cycle_mode(self) -> PermissionMode:
        modes: tuple[PermissionMode, ...] = ("default", "acceptEdits", "plan", "bypassPermissions")
        self.set_mode(modes[(modes.index(self.mode) + 1) % len(modes)])
        return self.mode

    def _plan_file(self, path: Path | None) -> bool:
        return path is not None and path.is_relative_to(self.cwd / ".codepulse" / "plans")

    def reload_rules(self) -> None:
        """重新读取规则文件，并让沙箱同步最新的 additionalDirectories。"""
        self.rules.reload()
        self.sandbox.extra_roots = list(self.rules.additional_directories)

    def register_external_tool(self, name: str, read_only: bool = False) -> None:
        if name.startswith("mcp__"):
            self.external_tools[name] = read_only

    def register_skill_tool(self, name: str, read_only: bool = False) -> None:
        """Register a tool declared by a Skill's tool.json."""
        if name and not name.startswith("mcp__"):
            # 与 check() 用同一套归一化：否则 Agent / TaskList 这类驼峰名注册进来，
            # 判定时被小写成 agent / tasklist，就会掉进「未知工具」。
            self.skill_tools[normalize_tool(name)] = read_only

    def register_agent_tool(self, name: str, read_only: bool = False) -> None:
        """注册 Agent / 任务管理这类内置元工具。"""
        if name and not name.startswith("mcp__"):
            self.agent_tools[normalize_tool(name)] = read_only

    def _grant_value(self, tool: str, args: dict[str, Any]) -> str:
        """会话与持久化授权共用的键；注册类工具按完整参数指纹绑定。"""
        if tool in self.external_tools or tool in self.agent_tools or tool in self.skill_tools:
            encoded = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        if tool in GIT_TOOL_NAMES:
            from ..tool.ctx import resolve_path
            repository = str(self.sandbox.resolve(resolve_path(args.get('path', '.'))))
            return _content(tool, {**args, 'path': repository})
        if tool in {"terminal_screenshot", "browser", "start_preview"} and args.get("path"):
            from ..tool.ctx import resolve_path
            target = str(self.sandbox.resolve(resolve_path(args["path"])))
            return _content(tool, {**args, "path": target})
        return _content(tool, args)

    def check(self, tool_name: str, args: dict[str, Any]) -> PermissionDecision:
        if self.parent is not None:
            # Roles may reduce permissions, never exceed a parent or its denies.
            self.set_mode(self.mode)
            decision = self.parent.check(tool_name, args)
            if decision.effect == "deny" and decision.code != "unknown_tool":
                return decision
        tool = normalize_tool(tool_name)
        external = tool in self.external_tools
        dynamic = tool in self.skill_tools
        managed = tool in self.agent_tools
        boundary = self.sandbox.worktree_execution_error(tool, extension=external or dynamic)
        if boundary:
            return PermissionDecision("deny", boundary, "worktree_boundary")
        if not isinstance(args, dict):
            return PermissionDecision("deny", "工具参数必须是对象", "invalid_arguments")
        if tool == "deliver":
            if self.mode == "plan":
                return PermissionDecision("deny", "规划模式下禁止交付产物声明", "plan_mode")
            # 交付声明只登记「用户要的成品」路径，不读写文件；成品常在项目外
            #（桌面上的作业），不能进 FILE_TOOLS——那会触发沙箱外路径确认。
            if not isinstance(args.get("path"), str) or not args["path"].strip():
                return PermissionDecision("deny", "参数 path 必须为有效字符串", "invalid_arguments")
            if self.sandbox.root_only:
                from ..tool.ctx import resolve_path
                if not self.sandbox.contains(resolve_path(args["path"])):
                    return PermissionDecision("deny", "隔离任务只允许交付当前 Worktree 内的文件", "worktree_boundary")
            return PermissionDecision("allow", "产物交付声明", "deliver_declaration")
        known_builtin = FILE_TOOLS | COMMAND_TOOLS | SKILL_TOOLS | NETWORK_TOOLS | AUTOMATION_TOOLS
        if tool not in known_builtin and not external and not dynamic and not managed:
            return PermissionDecision("deny", f"未知工具：{tool_name}", "unknown_tool")
        if self.sandbox.root_only and (tool in FILE_TOOLS or tool in GIT_TOOL_NAMES):
            from ..tool.ctx import resolve_path
            for key in ("path", "reference_path", "previous_path"):
                value = args.get(key)
                if isinstance(value, str) and value and not self.sandbox.contains(resolve_path(value)):
                    return PermissionDecision("deny", "隔离任务只允许访问当前 Worktree", "worktree_boundary")
        if tool in GIT_TOOL_NAMES:
            return self._check_git(tool, args)
        if tool == "terminal_screenshot":
            return self._check_terminal_screenshot(tool, args)
        if tool == "review_ui" and any(k in args for k in ("reference_path", "previous_path")):
            return self._check_review_ui_extra_paths(tool, args)
        if tool in AUTOMATION_TOOLS:
            return self._check_automation(tool, args)
        if tool in NETWORK_TOOLS:
            return self._check_network(tool, args)
        if external or dynamic or managed:
            return self._check_registered_tool(tool, args, external=external, dynamic=dynamic)
        invalid = self._validate_builtin_args(tool, args)
        if invalid is not None:
            return invalid
        return self._evaluate_builtin_decision(tool, args)

    def _check_git(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        try:
            validate_git(tool, args)
        except (ValueError, TypeError) as exc:
            return PermissionDecision("deny", str(exc), "invalid_arguments")
        from ..tool.ctx import resolve_path

        if not self.sandbox.contains(resolve_path(args.get("path", "."))):
            return PermissionDecision("deny", "Git 仓库须在项目或受信任目录内", "path_outside_project")
        if tool in {"git_diff", "git_log"} and args.get("paths"):
            from .rule import secret_file_name

            for raw_rel in args["paths"]:
                if secret_file_name(str(raw_rel)) is not None:
                    return PermissionDecision("deny", f"内置规则：禁止通过 {tool} 读取凭据文件：{raw_rel}", "secret_file_blocked")
        value = self._grant_value(tool, args)
        rule = self.rules.evaluate(tool, value)
        # Respect broad existing shell Git denies as well as typed tool rules.
        shell_rules = (self.rules.evaluate("run", command) for command in _git_deny_commands(tool, args))
        if (rule and rule[0] == "deny") or any(item and item[0] == "deny" for item in shell_rules):
            return PermissionDecision("deny", "Git 操作被权限规则拒绝", "rule")
        if self.mode == "plan" and tool not in GIT_READ_TOOLS:
            return PermissionDecision("deny", "规划模式不能修改仓库或同步远端", "plan_mode_blocked")
        if tool in GIT_READ_TOOLS:
            return PermissionDecision("allow", "只读 Git 查询", "read_only")
        if self.scope is not None and self.scope.active:
            return PermissionDecision("ask", "本轮是文档任务，Git 修改超出任务范围", "task_scope")
        if rule:
            return PermissionDecision(rule[0], rule[1], "rule")
        if (tool, value) in self._session_allows:
            return PermissionDecision("allow", "本次会话已允许此 Git 操作", "session_allow")
        if self.mode == "bypassPermissions":
            return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
        return PermissionDecision("ask", "将执行指定 Git 操作；请核对仓库、文件、分支或远端", "command_confirmation")

    def _check_terminal_screenshot(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        from ..tool.ctx import resolve_path
        from ..tool.terminal import validate_terminal

        try:
            validate_terminal(args)
        except (ValueError, TypeError) as exc:
            return PermissionDecision("deny", str(exc), "invalid_arguments")
        # Compose both existing defenses; an allow for the screenshot must
        # never override a denied command, protected process or output path.
        decisions = [
            self.check("run", {key: value for key, value in args.items() if key != "path"}),
            self.check("write", {"path": args["path"], "content": ""}),
        ]
        denied = next((item for item in decisions if item.effect == "deny"), None)
        if denied:
            return denied
        if not self.sandbox.contains(resolve_path(args["path"])):
            return PermissionDecision("deny", "截图请保存到项目或受信任目录。", "path_outside_project")
        value = self._grant_value(tool, args)
        rule = self.rules.evaluate(tool, value)
        if rule and rule[0] == "deny":
            return PermissionDecision("deny", rule[1], "rule")
        scoped = next((item for item in decisions if item.code == "task_scope"), None)
        if scoped:
            return scoped
        if rule:
            return PermissionDecision(rule[0], rule[1], "rule")
        if (tool, value) in self._session_allows:
            return PermissionDecision("allow", "本次会话已允许此命令及截图路径", "session_allow")
        if all(item.effect == "allow" for item in decisions):
            return PermissionDecision("allow", "命令执行与截图保存均已获准", "mode_allow")
        return PermissionDecision("ask", "将在独立终端执行指定命令并保存该窗口截图", "command_confirmation")

    def _check_review_ui_extra_paths(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        extra_keys = ("reference_path", "previous_path")
        for key in extra_keys:
            if key in args:
                val = args[key]
                if not isinstance(val, str) or not val.strip() or "\0" in val:
                    return PermissionDecision("deny", f"{key} 必须为有效图片路径", "invalid_arguments")
        main = {key: value for key, value in args.items() if key not in extra_keys}
        decisions = [self.check(tool, main)]
        for key in extra_keys:
            if key in args:
                decisions.append(self.check(tool, {**main, "path": args[key]}))
        # A grant for the current screenshot cannot authorize sending a
        # different reference/previous file. Denies on any path always win.
        return next(
            (item for item in decisions if item.effect == "deny"),
            next((item for item in decisions if item.effect == "ask"), decisions[0]),
        )

    def _check_automation(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        from ..automation.specs import validate
        from ..tool.ctx import resolve_path

        try:
            if tool == "open_preview":
                from ..tool.preview import preview_url

                preview_url(args)
            elif tool == "start_preview":
                from ..tool.static_preview import validate_preview_path

                validate_preview_path(args)
                if not self.sandbox.contains(self.sandbox.resolve(resolve_path(args["path"])).parent):
                    return PermissionDecision("deny", "静态预览目录不在项目或受信任目录内", "path_outside_project")
            else:
                validate(tool, args)
        except ValueError as exc:
            return PermissionDecision("deny", str(exc), "invalid_arguments")
        value = self._grant_value(tool, args)
        rule = self.rules.evaluate(tool, value)
        if rule and rule[0] == "deny":
            return PermissionDecision("deny", rule[1], "rule")
        if tool in {"browser_snapshot", "schedule_list"}:
            return PermissionDecision("allow", "只读自动化状态", "read_only")
        if self.mode == "plan":
            return PermissionDecision("deny", "规划模式不能控制浏览器或修改定时任务", "plan_mode_blocked")
        if tool == "browser":
            # 下载与截图的落盘目标：与 write 的越界语义一致，项目外路径要确认。
            # 系统持久化目录（登录启动项、System32 等）在工具层硬拒，到不了这里。
            target = args.get("path")
            if isinstance(target, str) and target and not self.sandbox.contains(resolve_path(target)):
                return PermissionDecision(
                    "ask",
                    f"浏览器将把内容写入工作目录之外：{target}；"
                    "确认后执行，或将目标目录加入 permissions.yaml 的 additionalDirectories",
                    "path_outside_project",
                )
        if rule:
            return PermissionDecision(rule[0], rule[1], "rule")
        if tool == "start_preview":
            return PermissionDecision("allow", "仅在本机提供项目内静态页面预览", "local_preview")
        if (tool, value) in self._session_allows:
            return PermissionDecision("allow", "本次会话已允许此操作", "session_allow")
        if self.mode == "bypassPermissions":
            return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
        reason = (
            "将在右侧浏览器加载指定网址，需要确认访问地址"
            if tool == "open_preview"
            else "浏览器操作可能提交表单、访问账号或保存文件，需要确认具体操作"
            if tool == "browser"
            else "将修改持久化任务，关闭应用后仍可执行；后台沿用当前权限，待确认操作会停止"
        )
        return PermissionDecision("ask", reason, "automation_confirmation")

    def _check_network(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        key = {"web_search": "query", "web_fetch": "url", "get_weather": "city"}[tool]
        optional = (
            {"province", "location_id"}
            if tool == "get_weather"
            else {"focus", "intent"}
            if tool == "web_search"
            else {"offset", "limit"}
        )
        int_keys = {"offset", "limit"} if tool == "web_fetch" else set()
        if (
            key not in args
            or not set(args) <= {key} | optional
            or not isinstance(args[key], str)
            or not args[key].strip()
            or any(not isinstance(item, str) for name, item in args.items() if name not in int_keys)
        ):
            return PermissionDecision("deny", f"参数 {key} 必须为有效字符串", "invalid_arguments")
        if tool == "web_fetch":
            if "offset" in args and (type(args["offset"]) is not int or args["offset"] < 0):
                return PermissionDecision("deny", "参数 offset 必须为非负整数", "invalid_arguments")
            if "limit" in args:
                from ..tool.web import MAX_PAGE_CHARS
                if type(args["limit"]) is not int or not 500 <= args["limit"] <= MAX_PAGE_CHARS:
                    return PermissionDecision("deny", f"参数 limit 必须为 500 到 {MAX_PAGE_CHARS} 之间的整数", "invalid_arguments")
        value = _content(tool, args)
        rule = self.rules.evaluate(tool, value)
        if rule:
            return PermissionDecision(rule[0], rule[1], "rule")
        if (tool, value) in self._session_allows:
            return PermissionDecision("allow", "本次会话已允许", "session_allow")
        # Built-in research tools only query weather/search providers or
        # read public pages. They neither control an authenticated browser
        # nor run arbitrary MCP actions, and are available in default/plan
        # mode too. Explicit rules above still take precedence.
        return PermissionDecision("allow", "只读联网查询", "read_only")

    def _check_registered_tool(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        external: bool,
        dynamic: bool,
    ) -> PermissionDecision:
        value = self._grant_value(tool, args)
        rule = self.rules._evaluate_rule(tool, value, registered=True)
        # Preserve legacy self-referential/broad deny rules across parameter fingerprinting.
        legacy_deny = self.rules.evaluate(tool, tool)
        if (rule and rule[0] == "deny") or (legacy_deny and legacy_deny[0] == "deny"):
            reason = rule[1] if (rule and rule[0] == "deny") else legacy_deny[1]  # type: ignore[index]
            return PermissionDecision("deny", reason, "rule")
        if rule:
            return PermissionDecision("allow", rule[1], "legacy_broad_rule" if rule[2] else "rule")
        broad = self.rules.broad_rule_for(tool)
        if broad is not None:
            return PermissionDecision("allow", broad[1], "legacy_broad_rule")
        if (tool, value) in self._session_allows:
            return PermissionDecision("allow", "本次会话已允许", "session_allow")
        if external:
            # readOnlyHint 来自 MCP server 自我声明，不作授权依据：声明失真
            # （或恶意）时免确认执行就是一次完整的权限绕过。它只用于 agent 层
            # 的只读并发分组；放行仍走规则 / 会话授权 / 模式 / 询问。
            if self.mode == "bypassPermissions":
                return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
            return PermissionDecision("ask", "MCP 工具可能产生副作用，需要确认", "mcp_confirmation")
        # Skill 专属工具与 Agent 元工具的判定同构：规则优先，其次本次会话的
        # 授权，再看工具自己声明的只读性，最后按模式或询问。
        flags = self.skill_tools if dynamic else self.agent_tools
        if flags[tool]:
            return PermissionDecision("allow", "工具声明为只读", "read_only")
        if self.mode == "bypassPermissions":
            return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
        if dynamic:
            return PermissionDecision("ask", "Skill 专属工具可能产生副作用，需要确认", "skill_confirmation")
        return PermissionDecision("ask", "委派子 Agent / 操作后台任务会启动独立上下文，需要确认", "agent_confirmation")

    def _validate_builtin_args(self, tool: str, args: dict[str, Any]) -> PermissionDecision | None:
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

    def _evaluate_builtin_decision(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        value = _content(tool, args)
        parts = command_parts(args["command"]) if tool == "run" else []
        if tool == "run":
            try:
                check_process_command(args["command"])
            except ProcessProtectionError as exc:
                return PermissionDecision("deny", str(exc), "process_protected")
            danger_reason = dangerous_command_reason(args["command"])
            if danger_reason:
                return PermissionDecision("deny", danger_reason, "dangerous_command")
            # A denied command cannot hide behind a different shell or a safe
            # first segment. All denies still precede mode and reusable grants.
            import base64
            from ..process_guard import _ENC_VALUE_RE, _NESTED_SHELL_RE

            shell_only_value = command_identity(args["command"], shell=args.get("shell"))
            shell = args.get("shell") or native_shell()
            split_modes: tuple[tuple[bool, bool], ...] = (
                ((True, False), (False, False), (True, True))
                if shell in {"cmd", "powershell", "pwsh"}
                else ((True, True),)
            )
            to_scan = [args["command"]]
            seen_scan: set[str] = set()
            segments: list[str] = [args["command"], *parts]

            def _enqueue(candidate_cmd: str) -> None:
                c = candidate_cmd.strip()
                if c and c not in seen_scan and c not in to_scan:
                    to_scan.append(c)

            while to_scan and len(seen_scan) < 64:
                cur = to_scan.pop()
                if cur in seen_scan:
                    continue
                seen_scan.add(cur)
                for allow_sq, allow_bs in split_modes:
                    for seg in _split_unquoted(cur, allow_single_quote=allow_sq, allow_backslash_escape=allow_bs):
                        cleaned = seg.lstrip(";&|\n \t").strip()
                        if cleaned:
                            segments.append(cleaned)
                            stripped = cleaned.replace('"', "").replace("'", "")
                            if stripped != cleaned:
                                segments.append(stripped)
                # Decode PowerShell -EncodedCommand / -ec payloads (space or colon syntax).
                stripped_cur = cur.replace('"', "").replace("'", "")
                for enc_src in ((cur,) if stripped_cur == cur else (cur, stripped_cur)):
                    for enc_match in _ENC_VALUE_RE.finditer(enc_src):
                        if len(enc_match[1]) > 266_668:
                            return PermissionDecision("deny", "编码命令超过安全检查上限", "dangerous_command")
                        try:
                            decoded = base64.b64decode(enc_match[1], validate=True).decode("utf-16-le")
                        except (ValueError, UnicodeError):
                            return PermissionDecision("deny", "无法校验编码命令", "dangerous_command")
                        if len(decoded) > 100_000:
                            return PermissionDecision("deny", "编码命令超过安全检查上限", "dangerous_command")
                        _enqueue(decoded)
                # Expand nested shell invocations (cmd /c, sh -c, bash -c, powershell -Command/-c).
                for nest_match in _NESTED_SHELL_RE.finditer(cur):
                    tail = cur[nest_match.end():].strip()
                    if tail:
                        _enqueue(tail)
                        # Strip matching outer quotes if the nested command argument was quoted.
                        prefix = cur[nest_match.start():nest_match.end()]
                        if prefix and prefix[-1] in {'"', "'"}:
                            q = prefix[-1]
                            end_q = tail.rfind(q)
                            if end_q > 0:
                                _enqueue(tail[:end_q])
                for _, _, inner in _find_balanced_substitutions(cur):
                    _enqueue(inner)
                # Expand unquoted (...) subshells under the same quoting modes as splitting.
                for allow_sq, allow_bs in split_modes:
                    quote = ""
                    depth = 0
                    start = -1
                    idx = 0
                    while idx < len(cur):
                        ch = cur[idx]
                        if quote:
                            if allow_bs and ch == "\\" and quote == '"' and idx + 1 < len(cur):
                                idx += 2
                                continue
                            if ch == quote:
                                quote = ""
                        elif ch == '"' or (allow_sq and ch == "'"):
                            quote = ch
                        elif ch == "(":
                            if depth == 0:
                                start = idx + 1
                            depth += 1
                        elif ch == ")" and depth > 0:
                            depth -= 1
                            if depth == 0 and start >= 0:
                                sub = cur[start:idx].strip()
                                if sub:
                                    _enqueue(sub)
                                start = -1
                        idx += 1
            if to_scan:
                return PermissionDecision("deny", "嵌套命令层级或片段过多，超过安全规则检查上限", "rule")
            for part in dict.fromkeys([value, shell_only_value, *segments]):
                part_rule = self.rules.evaluate(tool, part)
                if part_rule and part_rule[0] == "deny":
                    return PermissionDecision("deny", part_rule[1], "rule")
            # A synthetic prefix must not change ordinary negated/anchored rules.
            for part in dict.fromkeys(segments):
                part_rule = self.rules.evaluate(tool, f"[{shell}] {part}", shell_prefix_only=True)
                if part_rule and part_rule[0] == "deny":
                    return PermissionDecision("deny", part_rule[1], "rule")

        from ..tool.ctx import resolve_path as _resolve_ctx_path

        resolved_target: Path | None = None
        if tool in FILE_TOOLS:
            try:
                resolved_target = self.sandbox.resolve(_resolve_ctx_path(str(args.get("path", "."))))
                outside = not self.sandbox.contains_resolved(resolved_target)
                if outside and tool in {"find", "search"}:
                    outside = not any(resolved_target.is_relative_to(root) for root in self.rules.search_directories)
            except (OSError, ValueError, RuntimeError):
                outside = True
        else:
            outside = False

        if tool == "run":
            # Allow 规则必须逐段命中：通配 `*` 会跨越 && 等分隔符，整串放行等于把
            # 链上的每条命令一起授权（`run(git *)` 放行 `git status && 任意命令`）。
            # 拆不出段的命令（含管道、命令替换、重定向等）只有精确规则——历史
            # 「永久允许」与 = 前缀——可以放行，其余照旧落到会话授权 / 模式 / 询问。
            rule: tuple[Any, str] | None
            # 整串精确规则要先于逐段判定生效：它锁的是整条命令原文（含 && 与
            # `[shell]` 前缀），比逐段放行更窄；不先看它，确认面板「始终允许」
            # 存下的授权对链式命令和指定 shell 的命令永远轮不到，下次照样弹窗。
            # deny 同理——精确 deny（含 `[shell]` 归一化前缀的持久拒绝）一旦
            # 落进逐段分支，就会被各段 allow 拼回放行，违反 deny 优先。
            exact = self.rules.evaluate(tool, value, exact_only=True)
            if exact:
                rule = exact
            elif parts and not args.get("env") and args.get("expected_exit_codes", [0]) == [0]:
                shell_arg = args.get("shell")
                segment_rules = [
                    self.rules.evaluate(tool, command_identity(part, shell=shell_arg))
                    for part in parts
                ]
                rule = segment_rules[0] if all(item and item[0] == "allow" for item in segment_rules) else None
            else:
                rule = None
        else:
            rule = self.rules.evaluate(tool, value, resolved_path=resolved_target)
        if rule and rule[0] == "deny":
            return PermissionDecision("deny", rule[1], "rule")

        hardlink_decision: tuple[str, str] | None = None
        if tool in FILE_TOOLS and tool not in {"find", "search"} and resolved_target is not None:
            from ..safe_paths import check_hardlink_safety

            hardlink_decision = check_hardlink_safety(resolved_target, self.sandbox, tool=tool)
            if hardlink_decision is not None and hardlink_decision[0] == "deny":
                return PermissionDecision("deny", hardlink_decision[1], "hardlink_escape")

        if self.mode == "plan" and tool not in READ_TOOLS and not (tool in {"write", "edit"} and self._plan_file(resolved_target)):
            return PermissionDecision("deny", "规划模式只允许读取项目和写入 .codepulse/plans 规划文件", "plan_mode_blocked")
        if hardlink_decision is not None and hardlink_decision[0] == "ask":
            return PermissionDecision("ask", hardlink_decision[1], "hardlink_unverified")
        if tool in {"write", "edit"} and self.mode == "plan" and self._plan_file(resolved_target):
            return PermissionDecision("allow", "规划文件例外", "plan_file")
        # find/search 的规则和会话放行只约束模式，不约束搜索路径；项目外路径要单独确认。
        # read/write/edit 的规则按具体路径授权，可以放行项目外目标。
        path_scoped = tool in PATH_READ_TOOLS | WRITE_TOOLS and (rule is not None or (tool, value) in self._session_allows)
        if outside and self.mode != "bypassPermissions" and not path_scoped:
            return PermissionDecision(
                "ask",
                f"路径在工作目录与受信任目录之外：{args.get('path', '.')}；确认后执行，或将目录加入 permissions.yaml 的 additionalDirectories",
                "path_outside_project",
            )

        if rule:
            return PermissionDecision(rule[0], rule[1], "rule")

        if (tool, value) in self._session_allows:
            return PermissionDecision("allow", "本次会话已允许", "session_allow")

        command_kind_now = None
        if tool == "run" and not args.get("env"):
            command_kind_now = command_kind(args["command"], self.sandbox)
            if command_kind_now == "read_only":
                return PermissionDecision("allow", "安全只读命令", "safe_command")

        # 任务范围契约排在模式放行与项目命令放行之前：完全访问只放宽「确认次数」，
        # 不放宽「本轮任务范围」。只读命令不受约束——文档任务里读项目是正常的。
        if tool in WRITE_TOOLS or tool == "run":
            scoped = self._scope_decision(tool, args)
            if scoped is not None:
                return scoped

        if tool == "run" and command_kind_now == "project_task" and self.mode == "acceptEdits":
            if self._exec_config_dirty:
                return PermissionDecision(
                    "ask",
                    "本轮已修改测试/构建配置文件；为防止借壳执行，请确认后再运行项目任务",
                    "exec_config_dirty",
                )
            from .task_trust import is_tasks_trusted

            if not is_tasks_trusted(self.sandbox.root, self.rules.user_dir):
                return PermissionDecision(
                    "ask",
                    "该仓库的执行配置尚未受信任；在 acceptEdits 模式下首次自动运行测试/构建/检查前"
                    "请先确认（或执行 /permission trust-tasks <指纹>）",
                    "untrusted_project_task",
                )
            return PermissionDecision("allow", "帮我批准模式：自动执行已信任仓库的项目测试、构建或检查", "project_command")

        if tool in READ_TOOLS:
            return PermissionDecision("allow", "只读工具", "read_only")
        if self.mode == "bypassPermissions":
            return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
        if tool in {"write", "edit"}:
            label = sensitive_config_reason(str(args.get("path", "")), self.sandbox.root)
            if label:
                # 授权边界文件不进 acceptEdits 的静默放行：改它就是改授权。
                # 会话内已批准、用户显式规则在上方已返回，走到这里的是首次。
                return PermissionDecision(
                    "ask",
                    f"目标是{label}，写入它会改变本工作台后续的授权边界；"
                    "请确认内容来源可信（新规则生效前仍需在设置里审批）",
                    "sensitive_config_write",
                )
        if self.mode == "acceptEdits" and tool in WRITE_TOOLS:
            return PermissionDecision("allow", "acceptEdits 模式", "mode_allow")
        category = "command" if tool == "run" else "write"
        return PermissionDecision("ask", "该操作需要确认", f"{category}_confirmation")

    def approval_options(self, tool: str, decision: PermissionDecision) -> tuple[str, ...]:
        if self.sandbox.root_only:
            return ("allow_once", "allow_session", "deny")
        return APPROVAL_DECISIONS

    def scope_hint(self, tool: str, options: tuple[str, ...]) -> str:
        hints = {
            "allow_once": "本次",
            "allow_session": "本会话内相同参数",
            "allow_always": "永久，仅限此次参数",
            "deny": "拒绝",
        }
        return " · ".join(hints[o] for o in options if o in hints)

    def request(self, tool_name: str, args: dict[str, Any], decision: PermissionDecision) -> PermissionRequest:
        tool = normalize_tool(tool_name)
        category = (
            "network" if (tool in NETWORK_TOOLS or tool == "install_skill")
            else "read" if tool in READ_TOOLS
            else "write" if tool in WRITE_TOOLS
            else "command"
        )
        content = _content(tool_name, args)
        reason = decision.reason
        if tool in GIT_TOOL_NAMES:
            from ..tool.ctx import resolve_path
            repo_path = self.sandbox.resolve(resolve_path(args.get('path', '.')))
            repository = str(repo_path)
            content = tool_name + '\n' + json.dumps({**args, 'path': repository}, ensure_ascii=False, indent=2)
            if tool not in GIT_READ_TOOLS and decision.effect == "ask":
                warning = _git_risky_config_warning(repo_path)
                if warning:
                    reason = f"{reason}\n{warning}"
        if tool == 'terminal_screenshot':
            content = f"{args.get('command', '')}\n截图：{args.get('path', '')}\n解释器：{args.get('shell', 'cmd')}"
        if tool == 'review_ui':
            if args.get('reference_path'):
                content += '\n参考图：' + args['reference_path']
            if args.get('previous_path'):
                content += '\n上一轮截图：' + args['previous_path']
        render_category = (
            "mcp" if tool in self.external_tools
            else "skill" if tool in self.skill_tools
            else "agent" if tool in self.agent_tools
            else category
        )
        options = self.approval_options(tool, decision)
        hint = self.scope_hint(tool, options)
        detail = plain_text(render_detail(tool_name, args, cwd=self.cwd, category=render_category))
        return PermissionRequest(
            tool_name,
            {str(k): str(v) for k, v in args.items()},
            content,
            reason,
            category,
            detail=detail,
            options=options,
            scope_hint=hint,
            created_at=time.monotonic(),
        )

    def allow_once(self, tool_name: str, args: dict[str, Any]) -> None:
        """A one-time answer deliberately leaves no reusable grant."""

    def allow_for_session(self, tool_name: str, args: dict[str, Any]) -> None:
        tool = normalize_tool(tool_name)
        extra_keys = ('reference_path', 'previous_path')
        if tool == 'review_ui' and any(k in args for k in extra_keys):
            main = {key: value for key, value in args.items() if key not in extra_keys}
            self.allow_for_session(tool, main)
            for key in extra_keys:
                if key in args:
                    self.allow_for_session(tool, {**main, 'path': args[key]})
            return
        self._session_allows.add((tool, self._grant_value(tool, args)))

    def session_grants(self) -> frozenset[tuple[str, str]]:
        """本会话已批准的 (工具, 内容) 授权集合。"""
        return frozenset(self._session_allows)

    def bind_session_grants(self, grants: set[tuple[str, str]]) -> None:
        """Share volatile grants across turns owned by the same session binding."""
        self._session_allows = grants

    def adopt_session_grants(self, other: "PermissionEngine") -> None:
        """继承另一个引擎的会话授权。

        子 Agent 用独立账本（模式与规则判定互不干扰），但父对话这次会话里已经
        批准过的操作没必要再问一遍用户——这正是权限决策链的第一层。
        """
        self._session_allows |= set(other.session_grants())

    def allow_always(self, tool_name: str, args: dict[str, Any]) -> Path:
        if getattr(self.sandbox, "root_only", False):
            raise ValueError("隔离 Worktree 沙箱不允许保存永久放行规则")
        from ..tool.ctx import resolve_path as _resolve_ctx_path

        tool = normalize_tool(tool_name)
        extra_keys = ('reference_path', 'previous_path')
        if tool == 'review_ui' and any(k in args for k in extra_keys):
            main = {key: value for key, value in args.items() if key not in extra_keys}
            for key in extra_keys:
                if key in args:
                    self.allow_always(tool, {**main, 'path': args[key]})
            return self.allow_always(tool, main)
        value = self._grant_value(tool, args)
        if tool in WRITE_TOOLS | PATH_READ_TOOLS:
            value = str(self.sandbox.resolve(_resolve_ctx_path(value)))
        elif tool in {"find", "search"}:
            # 只免去此目录的搜索确认。工具执行时仍使用单次路径授权。
            target = _resolve_ctx_path(str(args.get("path") or "."))
            if not self.sandbox.contains(target):
                directory = self.sandbox.resolve(target)
                if directory.is_file():
                    directory = directory.parent
                path = persist_local_directory(self.cwd, directory, search_only=True, trust=self.rules.trust)
                self.rules.approve_local_directory(directory, search_only=True)
                self.reload_rules()
                return path
        path = persist_local_allow(self.cwd, tool, value, trust=self.rules.trust)
        self.rules.approve_local_rule(tool, value)
        self.reload_rules()
        return path


PermissionPrompt = Callable[[PermissionRequest], Awaitable[str]]
