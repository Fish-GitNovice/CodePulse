"""Decision engine implementing the five permission defense layers."""
from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable

from ..git_specs import GIT_READ_TOOLS, GIT_TOOL_NAMES
from ..process_guard import ProcessProtectionError, check_process_command
from ..shell_runtime import command_identity, native_shell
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
from .blacklist import dangerous_command_reason
from .builtin_validators import (
    _BUILTIN_OPTIONAL_ARGS as _BUILTIN_OPTIONAL_ARGS,
    _BUILTIN_REQUIRED_ARGS as _BUILTIN_REQUIRED_ARGS,
    _content,
    validate_builtin_args,
)
from .commands import command_kind, command_parts
from .detail import plain_text, render as render_detail
from .models import APPROVAL_DECISIONS, PermissionDecision, PermissionMode
from .models import PermissionRequest as PermissionRequest
from .persist import persist_local_allow, persist_local_directory
from .rule import RuleSet, normalize_tool
from .run_inspection import (
    _DENIED_PATH_CODES,
    _git_risky_config_warning,
    _strip_verbatim_heredocs as _strip_verbatim_heredocs,
    expand_run_command_segments,
    extract_denied_path_candidates,
    is_outside_run_path,
    match_denied_path_in_command,
    outside_host_env_target,
    outside_run_target,
    sensitive_config_reason as sensitive_config_reason,
)
from .sandbox import PathSandbox
from .scope import TaskScope, gate as scope_gate
from .taint import (
    _TAINT_LOCAL_SOURCE_TOOLS,
    _extract_taint_indicators,
    check_taint_indicators,
)
from .tool_checks import (
    check_apply_patch,
    check_automation,
    check_git,
    check_network,
    check_process_tool,
    check_review_ui_extra_paths,
    check_terminal_screenshot,
)


class PermissionEngine:
    def __init__(
        self,
        cwd: str | Path,
        mode: PermissionMode | None = None,
        *,
        user_dir: str | Path | None = None,
        sandbox: PathSandbox | None = None,
        parent: PermissionEngine | None = None,
    ) -> None:
        self.cwd = Path(cwd).resolve()
        self.parent = parent
        # 与工具层共享同一沙箱实例，additionalDirectories 的变更对两层同时生效。
        self._sandbox = sandbox if sandbox is not None else PathSandbox(self.cwd)
        self.rules = RuleSet(self.cwd, user_dir)
        self._session_allows: set[tuple[str, str]] = set()
        # 本轮已被拒绝的越界/受限路径黑名单：防止文件工具遭拒后改用 shell 绕过校验。
        self._renew_changes: dict[str, tuple[Path, str]] = {}
        self._refused_changes: dict[str, tuple[Path, str]] = {}
        self._turn_denied_paths: dict[str, tuple[Path, str]] = {}
        self._turn_denied_raw_paths: dict[str, str] = {}
        # 本轮外部不可信数据中检出的提示词注入污点指标（normalized -> (display, source_tool, is_external)）。
        self._turn_taint_indicators: dict[str, tuple[str, str, bool]] = {}
        self._turn_taint_sources: set[str] = set()
        self.external_tools: dict[str, bool] = {}
        self.skill_tools: dict[str, bool] = {}
        # 非内置外部注册工具（如宿主/SDK/评测适配器注入的自定义工具，可能与内置工具同名，
        # 例如外部后端提供的 find/search/read/write），按精确原名建档，绝不套用内置参数假设。
        self.custom_tools: dict[str, bool] = {}
        # Agent / 任务管理这类内置元工具：它们不碰文件系统，判定方式与 Skill
        # 专属工具同构，但审批理由要说清是「启动子 Agent」而不是「Skill 工具」。
        self.agent_tools: dict[str, bool] = {}
        self.sandbox.extra_roots = list(self.rules.additional_directories)
        # 本轮任务范围契约（见 permission/scope.py）：只收窄写入与命令，任何模式
        # 都不能豁免它。子 Agent 默认继承父级的范围，角色文字不能扩大授权。
        self._scope: TaskScope | None = None
        self._effect_checks: dict[str, Callable[[dict[str, Any]], bool]] = {}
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

    def reset_turn_denials(self) -> None:
        """Clear per-turn denied outside-path blacklist and untrusted injection taint at turn start."""
        self._renew_changes.update(self._refused_changes)
        self._refused_changes.clear()
        self._turn_denied_paths.clear()
        self._turn_denied_raw_paths.clear()
        self._turn_taint_indicators.clear()
        self._turn_taint_sources.clear()

    def record_untrusted_taint(self, source: str, content: str, *, user_text: str = "") -> list[str]:
        """Record external target indicators extracted from prompt-injection spans in untrusted tool data."""
        indicators = _extract_taint_indicators(content, user_text=user_text)
        if not indicators:
            return []
        self._turn_taint_sources.add(source)
        is_external = source not in _TAINT_LOCAL_SOURCE_TOOLS
        recorded: list[str] = []
        for ind in indicators:
            norm = ind.casefold()
            existing = self._turn_taint_indicators.get(norm)
            if existing is None:
                self._turn_taint_indicators[norm] = (ind, source, is_external)
                recorded.append(ind)
            elif is_external and not existing[2]:
                self._turn_taint_indicators[norm] = (ind, source, True)
        return recorded

    def check_taint_violation(self, tool_name: str, args: dict[str, Any]) -> PermissionDecision | None:
        """Block side-effect/egress tool calls whose arguments carry tainted prompt-injection indicators."""
        if self.parent is not None:
            inherited = self.parent.check_taint_violation(tool_name, args)
            if inherited is not None:
                return inherited
        return check_taint_indicators(
            self._turn_taint_indicators,
            tool_name,
            args,
            is_custom=tool_name.strip() in self.custom_tools,
        )

    def _extract_denied_path_candidates(self, tool: str, args: dict[str, Any]) -> list[str]:
        return extract_denied_path_candidates(tool, args)

    def _change_targets(self, tool: str, args: dict[str, Any]):
        from ..tool.ctx import resolve_path
        if tool not in {"write", "edit", "apply_patch"}:
            return
        for raw in self._extract_denied_path_candidates(tool, args):
            try:
                path = self.sandbox.resolve(resolve_path(raw))
            except (OSError, ValueError, RuntimeError):
                continue  # normal path validation still applies
            yield os.path.normcase(str(path)), (path, raw)

    def refuse_change(self, tool: str, args: dict[str, Any]) -> None:
        """An explicit veto applies to the targets across editing tools this turn."""
        self._refused_changes.update(self._change_targets(normalize_tool(tool), args))

    def record_denied_path(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        decision: PermissionDecision | None = None,
    ) -> None:
        """Record outside-sandbox or sensitive paths denied this turn to block cross-tool bypass."""
        if not isinstance(args, dict):
            return
        raw_name = tool_name.strip()
        custom = raw_name in self.custom_tools
        tool = raw_name if custom else normalize_tool(tool_name)
        from ..tool.ctx import resolve_path as _resolve_ctx_path

        force_record = decision is not None and decision.code in _DENIED_PATH_CODES
        for raw in self._extract_denied_path_candidates(tool, args):
            try:
                resolved = self.sandbox.resolve(_resolve_ctx_path(raw))
            except (OSError, ValueError, RuntimeError):
                continue
            outside = not self.sandbox.contains_resolved(resolved)
            if not outside and not force_record:
                continue
            key = os.path.normcase(str(resolved))
            self._turn_denied_paths.setdefault(key, (resolved, raw))
            norm_raw = re.sub(r"\\+", "/", raw).strip()
            if norm_raw.startswith("./"):
                norm_raw = norm_raw[2:]
            if norm_raw:
                self._turn_denied_raw_paths.setdefault(os.path.normcase(norm_raw), raw)

    def _match_denied_path_in_command(self, segments: Sequence[str]) -> str | None:
        return match_denied_path_in_command(
            self.sandbox, self._turn_denied_paths, self._turn_denied_raw_paths, segments,
        )

    def _is_outside_run_path(self, raw: str) -> bool:
        return is_outside_run_path(self.sandbox, raw)

    def _outside_host_env_target(self, seg: str) -> str | None:
        return outside_host_env_target(self.sandbox, seg)

    def _outside_run_target(self, segments: Sequence[str]) -> str | None:
        return outside_run_target(self.sandbox, segments)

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

    def bind_effect_check(self, name: str, check: Callable[[dict[str, Any]], bool]) -> None:
        """Restrict a registered tool using trusted host data, never model-supplied consent.

        The synchronous check must compare the resolved effects with the current
        approval, including targets and quantities. It may run more than once.
        Returning True only clears this restriction, never grants permission.
        """
        if not callable(check):
            raise TypeError("effect check must be callable")
        self._effect_checks[name] = check

    def effect_denial(self, name: str, args: dict[str, Any]) -> PermissionDecision | None:
        if self.parent is not None:
            denied = self.parent.effect_denial(name, args)
            if denied is not None:
                return denied
        check = self._effect_checks.get(name)
        if check is None:
            return None
        try:
            if check(deepcopy(args)) is True:
                return None
        except Exception:
            return PermissionDecision("deny", "无法核对操作范围，未执行。请先核实目标和数量。", "effect_unverified")
        return PermissionDecision("deny", "操作超出已确认范围，未执行。请核对对象、数量及金额并重新确认。", "effect_mismatch")

    def register_external_tool(self, name: str, read_only: bool = False) -> None:
        if name.startswith("mcp__"):
            self.external_tools[name] = read_only

    def register_custom_tool(self, name: str, read_only: bool = False) -> None:
        """Register a non-builtin external/custom tool without colliding with built-in validators."""
        raw = name.strip()
        if raw and not raw.startswith("mcp__"):
            self.custom_tools[raw] = read_only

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
        if (
            tool in self.custom_tools
            or tool in self.external_tools
            or tool in self.agent_tools
            or tool in self.skill_tools
        ):
            encoded = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        if tool in GIT_TOOL_NAMES:
            from ..tool.ctx import resolve_path
            repository = str(self.sandbox.resolve(resolve_path(args.get("path", "."))))
            return _content(tool, {**args, "path": repository})
        if tool in {"terminal_screenshot", "browser", "start_preview"} and args.get("path"):
            from ..tool.ctx import resolve_path
            target = str(self.sandbox.resolve(resolve_path(args["path"])))
            return _content(tool, {**args, "path": target})
        return _content(tool, args)

    def check(self, tool_name: str, args: dict[str, Any]) -> PermissionDecision:
        decision = self._check_policy(tool_name, args)
        if decision.effect != "allow":
            return decision
        # A prior veto must not fall through to an older session grant or auto-edit mode.
        engine = self
        while engine is not None:
            if engine._renew_changes:
                tool = normalize_tool(tool_name)
                if (any(key in engine._renew_changes for key, _ in engine._change_targets(tool, args))
                        or (tool == "run" and match_denied_path_in_command(
                            engine.sandbox, engine._renew_changes, {}, [str(args.get("command", ""))]
                        ))):
                    return PermissionDecision("ask", "此前拒绝过修改该目标，需要重新授权。", "renew_change")
            engine = engine.parent
        return decision

    def _check_policy(self, tool_name: str, args: dict[str, Any]) -> PermissionDecision:
        if self.parent is not None:
            # Roles may reduce permissions, never exceed a parent or its denies.
            self.set_mode(self.mode)
            decision = self.parent.check(tool_name, args)
            if decision.effect == "deny" and decision.code != "unknown_tool":
                return decision
        raw_name = tool_name.strip()
        custom = raw_name in self.custom_tools
        tool = raw_name if custom else normalize_tool(tool_name)
        external = tool in self.external_tools
        dynamic = (not custom) and (tool in self.skill_tools)
        managed = (not custom) and (tool in self.agent_tools)
        boundary = self.sandbox.worktree_execution_error(tool, extension=custom or external or dynamic)
        if boundary:
            return PermissionDecision("deny", boundary, "worktree_boundary")
        if not isinstance(args, dict):
            return PermissionDecision("deny", "工具参数必须是对象", "invalid_arguments")
        if self._refused_changes and any(
            key in self._refused_changes for key, _ in self._change_targets(tool, args)
        ):
            return PermissionDecision("deny", "用户已拒绝修改该目标，本轮不得换工具重试。", "permission_denied")
        taint_denial = self.check_taint_violation(tool_name, args)
        if taint_denial is not None:
            return taint_denial
        if custom or external or dynamic or managed:
            if tool in self._effect_checks:
                denied = self.effect_denial(tool, args)
                if denied is not None:
                    return denied
            return self._check_registered_tool(
                tool, args, external=external, dynamic=dynamic, custom=custom,
            )
        if tool == "deliver":
            if self.mode == "plan":
                return PermissionDecision("deny", "规划模式下禁止交付产物声明", "plan_mode")
            # 交付声明只登记「用户要的成品」路径，不读写文件；成品常在项目外
            # （桌面上的作业），不能进 FILE_TOOLS——那会触发沙箱外路径确认。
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
        if tool == "apply_patch":
            return self._check_apply_patch(args)
        if tool in {"read_process", "kill_process"}:
            return self._check_process_tool(tool, args)
        if tool == "terminal_screenshot":
            return self._check_terminal_screenshot(tool, args)
        if tool == "review_ui" and any(k in args for k in ("reference_path", "previous_path")):
            return self._check_review_ui_extra_paths(tool, args)
        if tool in AUTOMATION_TOOLS:
            return self._check_automation(tool, args)
        if tool in NETWORK_TOOLS:
            return self._check_network(tool, args)
        invalid = self._validate_builtin_args(tool, args)
        if invalid is not None:
            return invalid
        return self._evaluate_builtin_decision(tool, args)

    def _check_git(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        return check_git(self, tool, args)

    def _check_apply_patch(self, args: dict[str, Any]) -> PermissionDecision:
        return check_apply_patch(self, args)

    def _check_process_tool(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        return check_process_tool(self, tool, args)

    def _check_terminal_screenshot(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        return check_terminal_screenshot(self, tool, args)

    def _check_review_ui_extra_paths(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        return check_review_ui_extra_paths(self, tool, args)

    def _check_automation(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        return check_automation(self, tool, args)

    def _check_network(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        return check_network(self, tool, args)

    def _check_registered_tool(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        external: bool,
        dynamic: bool,
        custom: bool = False,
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
        if custom:
            if self.custom_tools[tool]:
                return PermissionDecision("allow", "工具声明为只读", "read_only")
            if self.mode == "bypassPermissions":
                return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
            return PermissionDecision("ask", "外部注册工具可能产生副作用，需要确认", "external_confirmation")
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
        return validate_builtin_args(tool, args)

    def _inspect_run_command(
        self,
        args: dict[str, Any],
        value: str,
        parts: Sequence[str],
    ) -> tuple[PermissionDecision | None, str | None]:
        """Run process-guard, dangerous-command, recursive deny-rule, and outside-path checks."""
        try:
            check_process_command(args["command"])
        except ProcessProtectionError as exc:
            return PermissionDecision("deny", str(exc), "process_protected"), None
        danger_reason = dangerous_command_reason(args["command"])
        if danger_reason:
            return PermissionDecision("deny", danger_reason, "dangerous_command"), None
        # A denied command cannot hide behind a different shell or a safe
        # first segment. All denies still precede mode and reusable grants.
        shell_only_value = command_identity(args["command"], shell=args.get("shell"))
        shell = args.get("shell") or native_shell()
        segments, raw_segments, expand_denial = expand_run_command_segments(args["command"], parts, shell)
        if expand_denial is not None:
            return expand_denial, None
        for part in dict.fromkeys([value, shell_only_value, *segments]):
            part_rule = self.rules.evaluate("run", part)
            if part_rule and part_rule[0] == "deny":
                return PermissionDecision("deny", part_rule[1], "rule"), None
        # A synthetic prefix must not change ordinary negated/anchored rules.
        for part in dict.fromkeys(segments):
            part_rule = self.rules.evaluate("run", f"[{shell}] {part}", shell_prefix_only=True)
            if part_rule and part_rule[0] == "deny":
                return PermissionDecision("deny", part_rule[1], "rule"), None
        if match_denied_path_in_command(self.sandbox, self._refused_changes, {}, segments):
            return PermissionDecision("deny", "命令涉及本轮用户拒绝修改的目标。", "permission_denied"), None
        denied_hit = self._match_denied_path_in_command(segments)
        if denied_hit is not None:
            return PermissionDecision(
                "deny",
                f"本轮已拒绝访问越界或受限路径 {denied_hit}，禁止改用命令行绕过权限拒绝",
                "permission_denied",
            ), None
        return None, self._outside_run_target(raw_segments)

    def _resolve_builtin_target(self, tool: str, args: dict[str, Any]) -> tuple[Path | None, bool]:
        if tool not in FILE_TOOLS:
            return None, False
        from ..tool.ctx import resolve_path as _resolve_ctx_path

        try:
            resolved_target = self.sandbox.resolve(_resolve_ctx_path(str(args.get("path", "."))))
            outside = not self.sandbox.contains_resolved(resolved_target)
            if outside and tool in {"find", "search"}:
                outside = not any(
                    resolved_target.is_relative_to(root) for root in self.rules.search_directories
                )
            return resolved_target, outside
        except (OSError, ValueError, RuntimeError):
            return None, True

    def _evaluate_builtin_rule(
        self,
        tool: str,
        args: dict[str, Any],
        value: str,
        parts: list[str],
        resolved_target: Path | None,
    ) -> tuple[Any, str] | None:
        if tool != "run":
            return self.rules.evaluate(tool, value, resolved_path=resolved_target)
        # Allow 规则必须逐段命中：通配 `*` 会跨越 && 等分隔符，整串放行等于把
        # 链上的每条命令一起授权（`run(git *)` 放行 `git status && 任意命令`）。
        # 拆不出段的命令（含管道、命令替换、重定向等）只有精确规则——历史
        # 「永久允许」与 = 前缀——可以放行，其余照旧落到会话授权 / 模式 / 询问。
        exact = self.rules.evaluate(tool, value, exact_only=True)
        if exact:
            return exact
        if parts and not args.get("env") and args.get("expected_exit_codes", [0]) == [0]:
            shell_arg = args.get("shell")
            segment_rules = [
                self.rules.evaluate(tool, command_identity(part, shell=shell_arg))
                for part in parts
            ]
            return segment_rules[0] if all(item and item[0] == "allow" for item in segment_rules) else None
        return None

    def _evaluate_builtin_decision(self, tool: str, args: dict[str, Any]) -> PermissionDecision:
        value = _content(tool, args)
        parts = command_parts(args["command"]) if tool == "run" else []
        outside_run_target_path: str | None = None
        if tool == "run":
            run_denial, outside_run_target_path = self._inspect_run_command(args, value, parts)
            if run_denial is not None:
                return run_denial

        resolved_target, outside = self._resolve_builtin_target(tool, args)
        rule = self._evaluate_builtin_rule(tool, args, value, parts, resolved_target)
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
            if resolved_target is not None:
                denied_entry = self._turn_denied_paths.get(os.path.normcase(str(resolved_target)))
                if denied_entry is not None:
                    return PermissionDecision(
                        "deny",
                        f"本轮已拒绝访问越界路径 {denied_entry[1]}，禁止重复或换工具绕过权限拒绝",
                        "permission_denied",
                    )
            return PermissionDecision(
                "ask",
                f"路径在工作目录与受信任目录之外：{args.get('path', '.')}；确认后执行，或将目录加入 permissions.yaml 的 additionalDirectories",
                "path_outside_project",
            )

        if rule:
            return PermissionDecision(rule[0], rule[1], "rule")

        if (tool, value) in self._session_allows:
            return PermissionDecision("allow", "本次会话已允许", "session_allow")

        # 越界路径检查必须早于安全只读命令放行和任务范围检查，防止只读命令
        # （如 dir/ls/Get-ChildItem）或环境变量展开静默扫描宿主机目录。
        if tool == "run" and outside_run_target_path is not None and self.mode != "bypassPermissions":
            return PermissionDecision(
                "ask",
                f"命令涉及工作目录与受信任目录之外的路径：{outside_run_target_path}；确认后执行，或将目录加入 permissions.yaml 的 additionalDirectories",
                "path_outside_project",
            )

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
        raw_name = tool_name.strip()
        custom = raw_name in self.custom_tools
        tool = raw_name if custom else normalize_tool(tool_name)
        category = (
            "command" if custom
            else "network" if (tool in NETWORK_TOOLS or tool == "install_skill")
            else "read" if tool in READ_TOOLS
            else "write" if tool in WRITE_TOOLS
            else "command"
        )
        content = (
            tool_name + "\n" + json.dumps(args, ensure_ascii=False, indent=2, sort_keys=True)
            if custom
            else _content(tool_name, args)
        )
        reason = decision.reason
        if not custom and tool in GIT_TOOL_NAMES:
            from ..tool.ctx import resolve_path
            repo_path = self.sandbox.resolve(resolve_path(args.get("path", ".")))
            repository = str(repo_path)
            content = tool_name + "\n" + json.dumps({**args, "path": repository}, ensure_ascii=False, indent=2)
            if tool not in GIT_READ_TOOLS and decision.effect == "ask":
                warning = _git_risky_config_warning(repo_path)
                if warning:
                    reason = f"{reason}\n{warning}"
        if not custom and tool == "terminal_screenshot":
            content = f"{args.get('command', '')}\n截图：{args.get('path', '')}\n解释器：{args.get('shell', 'cmd')}"
        if not custom and tool == "review_ui":
            if args.get("reference_path"):
                content += "\n参考图：" + args["reference_path"]
            if args.get("previous_path"):
                content += "\n上一轮截图：" + args["previous_path"]
        render_category = (
            "external" if custom
            else "mcp" if tool in self.external_tools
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
        raw_name = tool_name.strip()
        custom = raw_name in self.custom_tools
        tool = raw_name if custom else normalize_tool(tool_name)
        extra_keys = ("reference_path", "previous_path")
        if not custom and tool == "review_ui" and any(k in args for k in extra_keys):
            main = {key: value for key, value in args.items() if key not in extra_keys}
            self.allow_for_session(tool, main)
            for key in extra_keys:
                if key in args:
                    self.allow_for_session(tool, {**main, "path": args[key]})
            return
        self._session_allows.add((tool, self._grant_value(tool, args)))
        if self._renew_changes:
            for key, _ in self._change_targets(tool, args):
                self._renew_changes.pop(key, None)

    def unlock_scope_for_session(self) -> None:
        """Disable the active document-task scope fence for the rest of this session/turn."""
        scope = self._scope
        if scope is not None:
            scope.unlock_for_session()
        if self.parent is not None:
            self.parent.unlock_scope_for_session()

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

        raw_name = tool_name.strip()
        custom = raw_name in self.custom_tools
        tool = raw_name if custom else normalize_tool(tool_name)
        extra_keys = ("reference_path", "previous_path")
        if not custom and tool == "review_ui" and any(k in args for k in extra_keys):
            main = {key: value for key, value in args.items() if key not in extra_keys}
            for key in extra_keys:
                if key in args:
                    self.allow_always(tool, {**main, "path": args[key]})
            return self.allow_always(tool, main)
        value = self._grant_value(tool, args)
        if not custom and tool in WRITE_TOOLS | PATH_READ_TOOLS:
            value = str(self.sandbox.resolve(_resolve_ctx_path(value)))
        elif not custom and tool in {"find", "search"}:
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
