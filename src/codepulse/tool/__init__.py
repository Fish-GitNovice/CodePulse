"""注册中心：内置工具的启用/禁用、超时和错误兜底。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import json
import logging
import threading
import traceback
from pathlib import Path
from typing import Any

from ..permission.sandbox import PathSandbox
from ..secret_guard import redact
from .base import BaseTool, DEFAULT_BASH_TIMEOUT, DEFAULT_TIMEOUT, MAX_BASH_TIMEOUT, Result, Tool
from .bash import Bash
from .processes import KillProcess, ReadProcess
from .ctx import cwd_from_ctx, resolve_path, with_cwd
from .deliver import Deliver
from .files import EditFile, ReadFile, WriteFile
from .apply_patch import ApplyPatch
from .load_skill import LoadSkillTool
from .search import Glob, Grep
from .skill_tool import SkillTool
from .ask_user import AskUser
from .plan import UpdatePlan
from .static_preview import StartPreview
from .verification import VerifyTask
from .continuation import TaskExecutions, ContinueTask

# 这几个工具的实现各自带重依赖——生图/生视频要 httpx 与 Pillow，网页与天气要
# httpx，文档图片也要 Pillow，自动化要浏览器协议。注册中心在启动期就会被
# 建立，但这些工具一次都不会被调用；用 PEP 562 的模块级 __getattr__ 改成
# "第一次真的取用才导入"，启动链上就不再为它们付几秒钟。
_LAZY_TOOLS = {
    "InstallSkillTool": ".install_skill",
    "ReviewUI": ".ui_review",
    "ReadImage": ".images",
    "ReadDocumentImage": ".documents",
    "ValidateFile": ".documents",
    "GenerateImage": ".generate_image",
    "GenerateVideo": ".generate_video",
    "WebSearch": ".web",
    "WebFetch": ".web",
    "GetWeather": ".weather",
    "Browser": ".automation",
    "BrowserSnapshot": ".automation",
    "Schedule": ".automation",
    "ScheduleList": ".automation",
}


def __getattr__(name: str) -> Any:
    module = _LAZY_TOOLS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value

__all__ = ["BaseTool", "DEFAULT_BASH_TIMEOUT", "DEFAULT_TIMEOUT", "MAX_BASH_TIMEOUT", "Deliver", "InstallSkillTool", "LoadSkillTool", "Result", "SkillTool", "Tool", "Registry", "cwd_from_ctx", "new_default_registry", "resolve_path", "with_cwd"]


_VALIDATION = None


def _validation() -> tuple[Any, Any, Any]:
    """jsonschema 只在真正校验工具参数时才需要。

    注册中心在启动期就要建好，但 schema 校验一次都不会发生；把这三个导入
    压到首次校验，启动链上就少掉 jsonschema（含 referencing / rpds）那一段。
    """
    global _VALIDATION
    if _VALIDATION is None:
        from jsonschema import validators
        from jsonschema.exceptions import SchemaError
        from referencing import Registry as SchemaRegistry

        _VALIDATION = (validators, SchemaError, SchemaRegistry)
    return _VALIDATION


def _clone_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clone_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_json(v) for v in value]
    return value


class Registry:
    def __init__(self, cwd: Path | str | None = None, sandbox: PathSandbox | None = None) -> None:
        self.cwd = Path(cwd or Path.cwd()).resolve()
        self._sandbox = sandbox if sandbox is not None else PathSandbox(self.cwd)
        self._tools: dict[str, Tool] = {}
        self._skill_lock = threading.RLock()
        self._disabled: set[str] = set()
        self._validators: dict[str, tuple[str, Any, dict[str, Any]]] = {}

    @property
    def sandbox(self) -> PathSandbox:
        from ..permission.sandbox import resolve_scoped_sandbox

        return resolve_scoped_sandbox(self._sandbox)

    @sandbox.setter
    def sandbox(self, value: PathSandbox) -> None:
        self._sandbox = value

    def register(self, tool: Tool) -> None:
        with self._skill_lock:
            if tool.name in self._tools:
                raise ValueError(f"工具已经注册：{tool.name}")
            self._tools[tool.name] = tool

    def register_skill_tool(self, tool: Tool) -> None:
        """Only the same Skill may replace its own specialized implementation."""
        self.register_skill_bundle([tool], lambda: None)

    def register_skill_bundle(self, tools: Iterable[Tool], activate: Callable[[], None]) -> None:
        """Validate every tool and activate the skill before publishing any changes."""
        with self._skill_lock:
            pending: dict[str, Tool] = {}
            for tool in tools:
                if tool.name in pending:
                    raise ValueError(f"Skill 内重复的工具名称：{tool.name}")
                self._validate_skill_tool(tool)
                pending[tool.name] = tool
            activate()
            self._tools.update(pending)
            for name in pending:
                self._validators.pop(name, None)

    def _validate_skill_tool(self, tool: Tool) -> None:
        existing = self._tools.get(tool.name)
        if existing is not None:
            same_skill = (
                isinstance(existing, SkillTool) and isinstance(tool, SkillTool)
                and Path(existing.spec.base_dir).resolve() == Path(tool.spec.base_dir).resolve()
            )
            # InstallSkillTool 是惰性导入的（见 _LAZY_TOOLS），这里按工具名认它：
            # 为一次类型比较去拉安装技能的网络栈不值得。
            same_system = type(existing) is type(tool) and (
                isinstance(tool, LoadSkillTool) or tool.name == "install_skill")
            if not same_skill and not same_system:
                raise ValueError(f"工具名称已被其他工具占用：{tool.name}")

    def _terminal_screenshot_blocked_by_run(self, tool: Tool) -> bool:
        """Disable built-in terminal_screenshot whenever built-in run is disabled."""
        return (
            tool.name == "terminal_screenshot"
            and "run" in self._disabled
            and self.tool_origin("terminal_screenshot") == "builtin"
        )

    def get(self, name: str) -> Tool | None:
        with self._skill_lock:
            if name in self._disabled:
                return None
            tool = self._tools.get(name)
            if tool is not None and self._terminal_screenshot_blocked_by_run(tool):
                return None
            return tool

    def unregister_skill_tool(self, name: str) -> bool:
        """Withdraw a Skill's tool when that Skill is deactivated.

        Only `SkillTool` is removable here: everything else was registered by
        the host at startup and has no owner that could take it back. A tool
        whose instructions just left the prompt would otherwise stay callable
        and fail at execution time.
        """
        with self._skill_lock:
            tool = self._tools.get(name)
            if not isinstance(tool, SkillTool):
                return False
            del self._tools[name]
            self._disabled.discard(name)
            return True

    def has_registered(self, name: str) -> bool:
        """Include disabled registrations when checking name ownership."""
        return name in self._tools

    def count(self) -> int:
        """Number of available tools, including connected MCP tools."""
        if self.sandbox.root_only:
            return len(self.names())
        return len(self._tools) - len(self._disabled)

    def is_read_only(self, name: str) -> bool:
        """Return whether this tool is allowed in read-only mode."""
        tool = self.get(name)
        return bool(tool is not None and getattr(tool, "read_only", False))

    def can_run_in_parallel(self, name: str) -> bool:
        tool = self.get(name)
        return self.is_read_only(name) and not getattr(tool, "serial", False)

    def external_permission_tools(self) -> dict[str, bool]:
        """Return metadata for tools whose permission policy is external."""
        with self._skill_lock:
            return {
                name: bool(getattr(tool, "read_only", False))
                for name, tool in self._tools.items()
                if name.startswith("mcp__")
            }

    def skill_tool_names(self) -> frozenset[str]:
        """Return currently enabled SkillTool names for subagent tool filtering."""
        with self._skill_lock:
            return frozenset(
                name
                for name, tool in self._tools.items()
                if name not in self._disabled and isinstance(tool, SkillTool)
            )

    def enable(self, name: str) -> None:
        with self._skill_lock:
            if name not in self._tools:
                raise KeyError(name)
            self._disabled.discard(name)

    def disable(self, name: str) -> None:
        with self._skill_lock:
            if name not in self._tools:
                raise KeyError(name)
            self._disabled.add(name)

    def _worktree_error(self, tool: Tool) -> str:
        return self.sandbox.worktree_execution_error(
            tool.name, extension=isinstance(tool, SkillTool) or tool.name.startswith("mcp__"))

    def _visible(self, tool: Tool) -> bool:
        return (
            tool.name not in self._disabled
            and not self._terminal_screenshot_blocked_by_run(tool)
            and (not self.sandbox.root_only or not self._worktree_error(tool))
        )

    def definitions(self, *, read_only_only: bool = False) -> list[dict[str, Any]]:
        # 返回的 schema 是独立深拷贝：调用方（compact 估算、strict 清理、测试）允许
        # 原地修改而不回写——这是有测试守护的既有契约，不能换成共享快照。
        with self._skill_lock:
            tools = [tool for tool in self._tools.values()
                     if self._visible(tool) and (not read_only_only or getattr(tool, "read_only", False))]
        return [
            {"name": tool.name, "description": tool.description, "input_schema": _clone_json(tool.parameters)}
            for tool in tools
        ]

    def names(self) -> list[str]:
        """Enabled names in registration order, without copying any schema."""
        with self._skill_lock:
            return [tool.name for tool in self._tools.values() if self._visible(tool)]

    def definitions_filtered(self, allowed: list[str], *, read_only_only: bool = False) -> list[dict[str, Any]]:
        """按 allowedTools 白名单过滤；系统工具（如 load_skill）永远可见，
        这是 Skill 嵌套调用的通道。空白名单只保留系统工具。"""
        allow = set(allowed)
        with self._skill_lock:
            tools = [
                tool for tool in self._tools.values()
                if self._visible(tool)
                and (not read_only_only or getattr(tool, "read_only", False))
                and (tool.name in allow or getattr(tool, "is_system", False))
            ]
        return [
            {"name": tool.name, "description": tool.description, "input_schema": _clone_json(tool.parameters)}
            for tool in tools
        ]

    def is_system_tool(self, name: str) -> bool:
        with self._skill_lock:
            tool = self._tools.get(name)
            return bool(tool is not None and getattr(tool, "is_system", False))

    def tool_origin(self, name: str) -> str:
        """Return provenance of a registered tool: 'builtin', 'mcp', 'skill', 'agent', or 'external'."""
        with self._skill_lock:
            tool = self._tools.get(name)
        if tool is None:
            return "unknown"
        explicit = str(getattr(tool, "origin", "") or "").strip().lower()
        if name.startswith("mcp__") or explicit == "mcp":
            return "mcp"
        if isinstance(tool, SkillTool) or explicit == "skill":
            return "skill"
        mod = getattr(type(tool), "__module__", "") or ""
        if mod.startswith(("codepulse.agent.", "codepulse.team.", "codepulse.task.")) or explicit == "agent":
            return "agent"
        if mod.startswith("codepulse.tool.") and explicit not in {"external", "skill", "mcp", "agent"}:
            return "builtin"
        if explicit == "builtin":
            return "builtin"
        return "external"

    def is_builtin_tool(self, name: str) -> bool:
        """True only when the registered tool instance originates from CodePulse's built-in tool package."""
        return self.tool_origin(name) == "builtin"

    def validate_arguments(self, name: str, args: dict[str, Any]) -> Result | None:
        if not isinstance(args, dict):
            return Result('工具参数必须是 JSON 对象。', True, 'invalid_arguments')
        tool = self.get(name)
        if tool is None:
            return Result(f"工具未注册或已禁用：{name}", True, "unknown_tool")
        schema = tool.parameters
        validators, SchemaError, SchemaRegistry = _validation()
        try:
            with self._skill_lock:
                cached = self._validators.get(name)
            if cached is None or cached[2] is not schema:
                encoded = json.dumps(schema, sort_keys=True)
                if cached is None or cached[0] != encoded:
                    validator_type = validators.validator_for(schema)
                    validator_type.check_schema(schema)
                    cached = (encoded, validator_type(schema, registry=SchemaRegistry()), schema)
                else:
                    cached = (cached[0], cached[1], schema)
                with self._skill_lock:
                    self._validators[name] = cached
            error = next(cached[1].iter_errors(args), None)
            if error is not None:
                path = '.'.join(str(part) for part in error.absolute_path) or '<arguments>'
                detail = f"参数 {path} 不符合工具 schema（{error.validator}）：{error.message}"
                if error.validator in {"required", "additionalProperties"} and isinstance(error.schema, dict):
                    props = error.schema.get("properties")
                    if isinstance(props, dict) and props:
                        hints = []
                        req = error.schema.get("required")
                        if isinstance(req, list) and req:
                            hints.append("必填字段：" + ", ".join(str(k) for k in req))
                        hints.append("允许字段：" + ", ".join(str(k) for k in props))
                        detail += f"（{'；'.join(hints)}）"
                if isinstance(tool, VerifyTask):
                    detail += tool.argument_hint(args, list(error.absolute_path))
                return Result(detail, True, 'invalid_arguments')
        except SchemaError:
            return Result('工具声明的参数 schema 无效。', True, 'invalid_tool_schema')
        except Exception:
            # No remote schema retrieval: unresolved external references are a
            # tool declaration error, never a reason to fetch arbitrary URLs.
            return Result('无法验证工具参数 schema 或其引用。', True, 'invalid_tool_schema')
        return None

    async def execute(self, name: str, args: str | dict[str, Any], timeout: float | None = None, *, validate: bool = True) -> Result:
        tool = self.get(name)
        if tool is None:
            return Result(f"工具未注册或已禁用：{name}", True, "unknown_tool")
        boundary = self._worktree_error(tool)
        if boundary:
            return Result(boundary, True, "worktree_boundary")
        try:
            parsed = json.loads(args or '{}') if isinstance(args, str) else args
        except (ValueError, TypeError):
            return Result('工具参数不是有效的 JSON。', True, 'invalid_arguments')
        if validate:
            error = self.validate_arguments(name, parsed)
            if error is not None:
                return error
        # 每个工具可以声明自己的超时：Agent 工具要等子 Agent 跑完（上限 120 秒
        # 才切后台），bash 要跑构建 / 测试这类长命令，30 秒的默认值会把它们误杀。
        limit = timeout if timeout is not None else float(getattr(tool, "timeout", DEFAULT_TIMEOUT))
        try:
            # When Registry.validate_arguments already validated (either here or
            # in Agent._execute_guarded before calling validate=False), avoid
            # running BaseTool's redundant recursive _validate_value pass on
            # standard BaseTool subclasses that do not override execute().
            execute = tool.execute
            if (getattr(execute, "__func__", None) is BaseTool.execute
                    and getattr(execute, "__self__", None) is tool
                    and isinstance(tool, BaseTool) and isinstance(parsed, dict)):
                coro = tool._execute_checked(parsed, skip_schema_validation=True)
            else:
                coro = execute(parsed)
            return await asyncio.wait_for(coro, limit)
        except TimeoutError:
            return Result(f"工具 {name} 执行超过 {limit:g} 秒，已超时", True, "timeout")
        except Exception as exc:
            safe_tb = redact(traceback.format_exc())[0]
            logging.getLogger(__name__).warning("工具 %s 执行异常（%s）\n%s", name, type(exc).__name__, safe_tb)
            return Result(f"{type(exc).__name__}: {exc}", True, "execution_error")


def new_default_registry(
    cwd: Path | str | None = None,
    sandbox: PathSandbox | None = None,
    bash_timeout: float | None = None,
    *,
    include_vertical_tools: bool | None = None,
) -> Registry:
    """内置工具注册中心。

    ``bash_timeout`` 覆盖单条 shell 命令的默认预算（秒）；不传时由
    ``CODEPULSE_BASH_TIMEOUT`` 或内置默认值决定，见 :mod:`codepulse.tool.bash`。
    设置 ``include_vertical_tools=False`` 或 ``CODEPULSE_CORE_TOOLS_ONLY=1``
    可仅挂载核心正交工具，将 ``get_weather`` / ComfyUI 交给外部 MCP Server。
    """
    import os

    root = Path(cwd or Path.cwd()).resolve()
    registry = Registry(root, sandbox)
    if include_vertical_tools is None:
        include_vertical_tools = os.environ.get("CODEPULSE_CORE_TOOLS_ONLY", "").strip().lower() not in {"1", "true", "yes", "on"}
    # 注册中心也会在桌面启动时构建；工具模块保持轻量，网络、图片和文档
    # 依赖在执行时才加载，避免阻塞启动动画。
    from .automation import Browser, BrowserSnapshot, Schedule, ScheduleList
    from .documents import ReadDocumentImage, ValidateFile
    from .images import ReadImage
    from .ui_review import ReviewUI
    from .web import WebFetch, WebSearch
    from .terminal import TerminalScreenshot
    from .git import git_tools

    for cls in (ReadFile, ReadImage, ReviewUI, ReadDocumentImage, ValidateFile, WriteFile, EditFile, ApplyPatch):
        registry.register(cls(root, sandbox=registry.sandbox))
    registry.register(Deliver(root, sandbox=registry.sandbox))
    registry.register(StartPreview(root, sandbox=registry.sandbox))
    for task_cls in (VerifyTask, TaskExecutions, ContinueTask):
        registry.register(task_cls(root, sandbox=registry.sandbox))
    if include_vertical_tools:
        from .generate_image import GenerateImage
        from .generate_video import GenerateVideo
        registry.register(GenerateImage(root, sandbox=registry.sandbox))
        registry.register(GenerateVideo(root, sandbox=registry.sandbox))
    registry.register(Bash(root, sandbox=registry.sandbox, timeout=bash_timeout))
    registry.register(ReadProcess(root, sandbox=registry.sandbox))
    registry.register(KillProcess(root, sandbox=registry.sandbox))
    registry.register(TerminalScreenshot(root, sandbox=registry.sandbox))
    for tool in git_tools(root, registry.sandbox):
        registry.register(tool)
    for search_cls in (Glob, Grep):
        registry.register(search_cls(root, sandbox=registry.sandbox))
    registry.register(AskUser())
    registry.register(UpdatePlan())
    for network_cls in (WebSearch, WebFetch):
        registry.register(network_cls(root, sandbox=registry.sandbox))
    if include_vertical_tools:
        from .weather import GetWeather
        registry.register(GetWeather(root, sandbox=registry.sandbox))
    for automation_cls in (Browser, BrowserSnapshot, Schedule, ScheduleList):
        registry.register(automation_cls(root, sandbox=registry.sandbox))
    return registry
