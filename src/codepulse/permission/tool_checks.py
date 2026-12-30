"""Tool-family permission checks delegated by PermissionEngine."""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from ..git_specs import GIT_READ_TOOLS, validate_git
from .builtin_validators import _content
from .models import PermissionDecision
from .run_inspection import _git_deny_commands

if TYPE_CHECKING:
    from .engine import PermissionEngine


def check_git(engine: PermissionEngine, tool: str, args: dict[str, Any]) -> PermissionDecision:
    try:
        validate_git(tool, args)
    except (ValueError, TypeError) as exc:
        return PermissionDecision("deny", str(exc), "invalid_arguments")
    from ..tool.ctx import resolve_path

    if not engine.sandbox.contains(resolve_path(args.get("path", "."))):
        return PermissionDecision("deny", "Git 仓库须在项目或受信任目录内", "path_outside_project")
    if tool in {"git_diff", "git_log"} and args.get("paths"):
        from .rule import secret_file_name

        for raw_rel in args["paths"]:
            if secret_file_name(str(raw_rel)) is not None:
                return PermissionDecision(
                    "deny",
                    f"内置规则：禁止通过 {tool} 读取凭据文件：{raw_rel}",
                    "secret_file_blocked",
                )
    value = engine._grant_value(tool, args)
    rule = engine.rules.evaluate(tool, value)
    # Respect broad existing shell Git denies as well as typed tool rules.
    shell_rules = (engine.rules.evaluate("run", command) for command in _git_deny_commands(tool, args))
    if (rule and rule[0] == "deny") or any(item and item[0] == "deny" for item in shell_rules):
        return PermissionDecision("deny", "Git 操作被权限规则拒绝", "rule")
    if engine.mode == "plan" and tool not in GIT_READ_TOOLS:
        return PermissionDecision("deny", "规划模式不能修改仓库或同步远端", "plan_mode_blocked")
    if tool in GIT_READ_TOOLS:
        return PermissionDecision("allow", "只读 Git 查询", "read_only")
    if engine.scope is not None and engine.scope.active:
        return PermissionDecision("ask", "本轮是文档任务，Git 修改超出任务范围", "task_scope")
    if rule:
        return PermissionDecision(rule[0], rule[1], "rule")
    if (tool, value) in engine._session_allows:
        return PermissionDecision("allow", "本次会话已允许此 Git 操作", "session_allow")
    if engine.mode == "bypassPermissions":
        return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
    return PermissionDecision("ask", "将执行指定 Git 操作；请核对仓库、文件、分支或远端", "command_confirmation")


def check_apply_patch(engine: PermissionEngine, args: dict[str, Any]) -> PermissionDecision:
    from ..tool.apply_patch import PatchError, extract_patch_targets

    if set(args) != {"patch"} or not isinstance(args.get("patch"), str) or not args["patch"].strip():
        return PermissionDecision("deny", "apply_patch 仅接受非空字符串参数 patch", "invalid_arguments")
    try:
        targets = extract_patch_targets(args["patch"])
    except PatchError as exc:
        return PermissionDecision("deny", str(exc), "invalid_arguments")
    value = engine._grant_value("apply_patch", args)
    rule = engine.rules.evaluate("apply_patch", value)
    if rule and rule[0] == "deny":
        return PermissionDecision("deny", rule[1], "rule")
    decisions: list[tuple[str, PermissionDecision]] = []
    for op_kind, target_path in targets:
        sub_args = (
            {"path": target_path, "old_string": "x", "new_string": "x"}
            if op_kind == "edit"
            else {"path": target_path, "content": ""}
        )
        decisions.append((target_path, engine.check(op_kind, sub_args)))
    denied = next((dec for _p, dec in decisions if dec.effect == "deny"), None)
    if denied is not None:
        return denied
    asks = [(p, dec) for p, dec in decisions if dec.effect == "ask"]
    if asks:
        if (rule and rule[0] == "allow") or ("apply_patch", value) in engine._session_allows:
            return PermissionDecision("allow", "已授权本次补丁修改", "session_allow")
        paths_preview = "、".join(list(dict.fromkeys(p for p, _ in asks))[:5])
        return PermissionDecision(
            "ask",
            f"apply_patch 将修改多个文件（{paths_preview}），需要确认",
            asks[0][1].code,
        )
    return PermissionDecision("allow", "补丁涉及的全部目标路径均已获准", "mode_allow")


def check_process_tool(engine: PermissionEngine, tool: str, args: dict[str, Any]) -> PermissionDecision:
    allowed_keys = (
        {"terminal_id", "offset", "wait_seconds", "max_chars"}
        if tool == "read_process"
        else {"terminal_id"}
    )
    if not set(args) <= allowed_keys:
        unknown = sorted(set(args) - allowed_keys)
        return PermissionDecision("deny", f"未知参数：{', '.join(unknown)}", "invalid_arguments")
    tid = args.get("terminal_id")
    if not isinstance(tid, str) or not tid.strip():
        return PermissionDecision("deny", "参数 terminal_id 必须为非空字符串", "invalid_arguments")
    if tool == "read_process":
        if "offset" in args and (type(args["offset"]) is not int or args["offset"] < 0):
            return PermissionDecision("deny", "参数 offset 必须为非负整数", "invalid_arguments")
        if "max_chars" in args and (type(args["max_chars"]) is not int or not 256 <= args["max_chars"] <= 65536):
            return PermissionDecision("deny", "参数 max_chars 必须是 256–65536 的整数", "invalid_arguments")
        if "wait_seconds" in args:
            raw_wait = args["wait_seconds"]
            if (
                isinstance(raw_wait, bool)
                or not isinstance(raw_wait, (int, float))
                or not math.isfinite(float(raw_wait))
                or not 0 <= float(raw_wait) <= 15
            ):
                return PermissionDecision("deny", "参数 wait_seconds 必须是 0–15 之间的数字", "invalid_arguments")
    value = engine._grant_value(tool, args)
    rule = engine.rules.evaluate(tool, value)
    if rule and rule[0] == "deny":
        return PermissionDecision("deny", rule[1], "rule")
    if tool == "read_process":
        return PermissionDecision("allow", "只读后台进程输出", "read_only")
    if engine.mode == "plan":
        return PermissionDecision("deny", "规划模式不能终止后台进程", "plan_mode_blocked")
    if rule:
        return PermissionDecision(rule[0], rule[1], "rule")
    if (tool, value) in engine._session_allows:
        return PermissionDecision("allow", "本次会话已允许此操作", "session_allow")
    if engine.mode == "bypassPermissions":
        return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
    return PermissionDecision("ask", "将终止当前会话启动的后台进程，需要确认", "process_confirmation")


def check_terminal_screenshot(engine: PermissionEngine, tool: str, args: dict[str, Any]) -> PermissionDecision:
    from ..tool.ctx import resolve_path
    from ..tool.terminal import validate_terminal

    try:
        validate_terminal(args)
    except (ValueError, TypeError) as exc:
        return PermissionDecision("deny", str(exc), "invalid_arguments")
    # Compose both existing defenses; an allow for the screenshot must
    # never override a denied command, protected process or output path.
    decisions = [
        engine.check("run", {key: value for key, value in args.items() if key != "path"}),
        engine.check("write", {"path": args["path"], "content": ""}),
    ]
    denied = next((item for item in decisions if item.effect == "deny"), None)
    if denied:
        return denied
    if not engine.sandbox.contains(resolve_path(args["path"])):
        return PermissionDecision("deny", "截图请保存到项目或受信任目录。", "path_outside_project")
    value = engine._grant_value(tool, args)
    rule = engine.rules.evaluate(tool, value)
    if rule and rule[0] == "deny":
        return PermissionDecision("deny", rule[1], "rule")
    scoped = next((item for item in decisions if item.code == "task_scope"), None)
    if scoped:
        return scoped
    if rule:
        return PermissionDecision(rule[0], rule[1], "rule")
    if (tool, value) in engine._session_allows:
        return PermissionDecision("allow", "本次会话已允许此命令及截图路径", "session_allow")
    if all(item.effect == "allow" for item in decisions):
        return PermissionDecision("allow", "命令执行与截图保存均已获准", "mode_allow")
    return PermissionDecision("ask", "将在独立终端执行指定命令并保存该窗口截图", "command_confirmation")


def check_review_ui_extra_paths(engine: PermissionEngine, tool: str, args: dict[str, Any]) -> PermissionDecision:
    extra_keys = ("reference_path", "previous_path")
    for key in extra_keys:
        if key in args:
            val = args[key]
            if not isinstance(val, str) or not val.strip() or "\0" in val:
                return PermissionDecision("deny", f"{key} 必须为有效图片路径", "invalid_arguments")
    main = {key: value for key, value in args.items() if key not in extra_keys}
    decisions = [engine.check(tool, main)]
    for key in extra_keys:
        if key in args:
            decisions.append(engine.check(tool, {**main, "path": args[key]}))
    # A grant for the current screenshot cannot authorize sending a
    # different reference/previous file. Denies on any path always win.
    return next(
        (item for item in decisions if item.effect == "deny"),
        next((item for item in decisions if item.effect == "ask"), decisions[0]),
    )


def check_automation(engine: PermissionEngine, tool: str, args: dict[str, Any]) -> PermissionDecision:
    from ..automation.specs import validate
    from ..tool.ctx import resolve_path

    try:
        if tool == "open_preview":
            from ..tool.preview import preview_url

            preview_url(args)
        elif tool == "start_preview":
            from ..tool.static_preview import validate_preview_path

            validate_preview_path(args)
            if not engine.sandbox.contains(engine.sandbox.resolve(resolve_path(args["path"])).parent):
                return PermissionDecision("deny", "静态预览目录不在项目或受信任目录内", "path_outside_project")
        else:
            validate(tool, args)
    except ValueError as exc:
        return PermissionDecision("deny", str(exc), "invalid_arguments")
    value = engine._grant_value(tool, args)
    rule = engine.rules.evaluate(tool, value)
    if rule and rule[0] == "deny":
        return PermissionDecision("deny", rule[1], "rule")
    if tool in {"browser_snapshot", "schedule_list"}:
        return PermissionDecision("allow", "只读自动化状态", "read_only")
    if engine.mode == "plan":
        return PermissionDecision("deny", "规划模式不能控制浏览器或修改定时任务", "plan_mode_blocked")
    if tool == "browser":
        # 下载与截图的落盘目标：与 write 的越界语义一致，项目外路径要确认。
        # 系统持久化目录（登录启动项、System32 等）在工具层硬拒，到不了这里。
        target = args.get("path")
        if isinstance(target, str) and target and not engine.sandbox.contains(resolve_path(target)):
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
    if (tool, value) in engine._session_allows:
        return PermissionDecision("allow", "本次会话已允许此操作", "session_allow")
    if engine.mode == "bypassPermissions":
        return PermissionDecision("allow", "bypassPermissions 模式", "mode_allow")
    reason = (
        "将在右侧浏览器加载指定网址，需要确认访问地址"
        if tool == "open_preview"
        else "浏览器操作可能提交表单、访问账号或保存文件，需要确认具体操作"
        if tool == "browser"
        else "将修改持久化任务，关闭应用后仍可执行；后台沿用当前权限，待确认操作会停止"
    )
    return PermissionDecision("ask", reason, "automation_confirmation")


def check_network(engine: PermissionEngine, tool: str, args: dict[str, Any]) -> PermissionDecision:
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
                return PermissionDecision(
                    "deny",
                    f"参数 limit 必须为 500 到 {MAX_PAGE_CHARS} 之间的整数",
                    "invalid_arguments",
                )
    value = _content(tool, args)
    rule = engine.rules.evaluate(tool, value)
    if rule:
        return PermissionDecision(rule[0], rule[1], "rule")
    if (tool, value) in engine._session_allows:
        return PermissionDecision("allow", "本次会话已允许", "session_allow")
    # Built-in research tools only query weather/search providers or
    # read public pages. They neither control an authenticated browser
    # nor run arbitrary MCP actions, and are available in default/plan
    # mode too. Explicit rules above still take precedence.
    return PermissionDecision("allow", "只读联网查询", "read_only")
