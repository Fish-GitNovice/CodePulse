"""Command extension handlers (/memory, /permission, /rewind, /mcp, /doctor, /compact) for the desktop window."""
from __future__ import annotations

import asyncio
import shlex
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog

from codepulse.config import load_mcp_servers, remove_mcp_server, upsert_mcp_server
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat.desktop_commands import configured_mcp_servers
from codepulse.mcp.trust import remember_trust as remember_mcp_trust, server_fingerprint


def _glass_attr(name: str, fallback):
    mod = sys.modules.get("codepulse.desktop.desktop_glass")
    return getattr(mod, name, fallback) if mod is not None else fallback

MCP_COMMAND_USAGE = (
    "用法：\n"
    "  /mcp                                                          查看已配置的服务与连接状态\n"
    "  /mcp add <名称> <命令> [参数...] [-e KEY=VALUE ...]           添加本地 stdio 服务并验证连接\n"
    "  /mcp add <名称> <http(s)://地址> [-H KEY=VALUE ...]           添加远程 HTTP 服务并验证连接\n"
    "  /mcp remove <名称>                                            断开并从项目配置移除\n"
    "示例：/mcp add github npx -y @modelcontextprotocol/server-github -e GITHUB_TOKEN=xxx\n"
    "注意：Server 会以你的身份在本机运行，只添加可信来源。"
)
MCP_PROBE_TIMEOUT = 45.0


def split_mcp_definition(tokens):
    """Parse `-e K=V` / `-H K=V` flags out of `/mcp add` arguments."""
    env: dict[str, str] = {}
    headers: dict[str, str] = {}
    rest: list[str] = []
    pending = None
    for token in tokens:
        if pending == "env" and "=" in token:
            key, value = token.split("=", 1)
            env[key] = value
            pending = None
            continue
        if pending == "header" and "=" in token:
            key, value = token.split("=", 1)
            headers[key] = value
            pending = None
            continue
        if token in {"-e", "--env"}:
            pending = "env"
            continue
        if token in {"-H", "--header"}:
            pending = "header"
            continue
        rest.append(token)
    if not rest:
        return rest, None
    endpoint = rest[0]
    if endpoint.lower().startswith(("http://", "https://")):
        definition = {"type": "http", "url": endpoint}
        if headers:
            definition["headers"] = headers
    else:
        definition = {"type": "stdio", "command": endpoint, "args": rest[1:]}
        if env:
            definition["env"] = env
    return rest, definition


class DesktopCommandHandlers:
    """Coordinates desktop slash-command extensions, checkpoints, MCP, and diagnostics."""

    def __init__(self, window) -> None:
        self.window = window

    def handle_extension(self, name: str, arguments: str) -> None:
        w = self.window
        if name == "memory":
            w._memory_command(arguments)
        elif name == "permission":
            self._permission_command(arguments)
        elif name == "resume":
            w._resume_from_command(arguments)
        elif name == "rewind":
            w._rewind_command(arguments)
        elif name == "mcp":
            w._mcp_command(arguments)
        elif name == "doctor":
            w._doctor_command(arguments)
        elif name == "hooks_allow":
            w._hooks_allow_command(arguments)
        elif name == "skills_allow":
            w._skills_allow_command(arguments)
        elif name == "settings":
            w.open_settings()
        elif name == "teams":
            QTimer.singleShot(0, w, w._show_teams)
        else:
            w._command_output(f"/{name} 在桌面端尚未接入。", True)

    def _permission_command(self, arguments: str) -> None:
        w = self.window
        requested = arguments.removeprefix("mode ").strip()
        if requested in {"trust project", "trust local"}:
            w.permission_menu.request_policy_review(requested.split()[1])
        elif requested == "policies" or requested.startswith(("trust ", "revoke ")):
            from codepulse.permission.review import policy_command
            from codepulse.permission.rule import RuleSet
            try:
                w._command_output(policy_command(RuleSet(w.project), requested))
                live = getattr(w, "live_permission", None)
                if live is not None:
                    live.reload_rules()
            except (OSError, ValueError) as exc:
                w._command_output(str(exc), True)
        elif requested in {"default", "acceptEdits", "plan", "bypassPermissions"}:
            if w._apply_permission_mode(requested):
                actual = getattr(w, "permission_mode", requested)
                if requested == "acceptEdits" and actual != "acceptEdits":
                    from codepulse.desktop.chat.desktop_permissions import legacy_permission_notice
                    w._command_output(legacy_permission_notice("acceptEdits"))
                else:
                    w._command_output(f"权限模式已切换为 {actual}。")
        elif requested == "reload":
            live = getattr(w, "live_permission", None)
            if live is not None:
                live.reload_rules()
            w._command_output("已重新读取权限规则。")
        else:
            w._command_output(
                "用法：/permission [mode default|plan|bypassPermissions | reload | policies | trust project|local | revoke project|local]",
                True,
            )

    def memory_command(self, arguments: str) -> None:
        w = self.window
        manager = w.memory_manager
        if arguments in {"review", "trust", "revoke"}:
            from codepulse.memory import context_trust
            try:
                if arguments == "revoke":
                    message = context_trust.revoke(manager)
                else:
                    seen = context_trust.review(manager)
                    w._command_output(seen.preview())
                    if arguments == "review" or not seen.pending:
                        return
                    if not w._confirm("确认项目指令和记忆", seen.question(), "确认加载"):
                        return
                    if manager is not w.memory_manager:
                        return
                    message = context_trust.accept(manager, seen)
                w.instruction_text = context_trust.prompt_instructions(manager.project_root)
                w._command_output(message)
            except (ValueError, OSError) as exc:
                w._command_output(str(exc), True)
            return
        if arguments in {"", "list"}:
            manager.rebuild_index(missing_only=True)
            w._command_output(manager.build_system_reminder(preview=True) or "尚无长期记忆。")
        elif arguments == "prune":
            from codepulse.memory.context_trust import prune_question
            notes = manager.expired_notes()
            if not notes:
                w._command_output("没有已过期的记忆。")
            elif w._confirm("清理过期记忆", prune_question(notes), "删除过期记忆") and w.memory_manager is manager:
                w._command_output(f"已删除 {manager.prune_expired(notes)} 条过期记忆。")
        elif arguments == "rebuild":
            manager.rebuild_index()
            w._command_output("已重建记忆索引。")
        elif arguments in {"clear", "clear project", "clear user", "clear all"}:
            scope = arguments.partition(" ")[2] or "project"
            if w._confirm("清空长期记忆", f"将删除 {scope} 范围的记忆笔记文件，此操作不可撤销。", "清空"):
                w._command_output(manager.clear(scope))
        else:
            w._command_output("用法：/memory [review | trust | revoke | list | rebuild | prune | clear project | clear user | clear all]", True)

    @staticmethod
    def backup_text(history, backup_name) -> str:
        if not backup_name or history is None:
            return ""
        from codepulse.mutations import win_long_path
        try:
            return win_long_path(history.directory / backup_name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def undo_turn_changes(self) -> None:
        w = self.window
        transcript = getattr(w, "transcript", None)
        card = getattr(transcript, "_requested_undo_card", None) if transcript is not None else None
        if transcript is not None and hasattr(transcript, "_requested_undo_card"):
            transcript._requested_undo_card = None
        if getattr(w, "busy", False):
            w._set_status("请等待当前任务完成后再撤销", timeout_ms=3600)
            return
        snapshots = list(getattr(getattr(w, "file_history", None), "snapshots", []))
        if not snapshots:
            w._set_status("没有可回滚的检查点", timeout_ms=3200)
            return
        target_index = getattr(card, "checkpoint_index", None)
        if not isinstance(target_index, int) or not 0 <= target_index < len(snapshots):
            target_index = len(snapshots) - 1
        w._rewind_command(str(target_index))

    def show_turn_diff(self, files, *, backups=None, title="本轮代码变更") -> None:
        import re
        from codepulse.desktop.workspace.desktop_workspace_data import ChangeRow, read_change_text, text_change

        w = self.window
        transcript = getattr(w, "transcript", None)
        card = getattr(transcript, "_requested_diff_card", None) if transcript is not None else None
        if transcript is not None and hasattr(transcript, "_requested_diff_card"):
            transcript._requested_diff_card = None
        history = getattr(w, "file_history", None)
        snapshots = list(getattr(history, "snapshots", [])) if history is not None else []
        if backups is None:
            card_backups = getattr(card, "turn_backups", None)
            backups = card_backups if card_backups is not None else ((snapshots[-1].backups or {}) if snapshots else {})
        card_after = getattr(card, "turn_after", None)
        root = Path(w.project).resolve()
        rows = []
        seen = set()
        for name, _added, _removed in files or []:
            raw = str(name or "")
            if not raw:
                continue
            candidate = Path(raw)
            rel_name = raw
            try:
                resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
                if resolved.is_relative_to(root):
                    rel_name = str(resolved.relative_to(root))
                    target = resolved
                else:
                    target = w.project / raw
            except (OSError, ValueError):
                target = w.project / raw
            if rel_name in seen:
                continue
            seen.add(rel_name)
            backup_name = backups.get(rel_name)
            if backup_name is None and raw != rel_name:
                backup_name = backups.get(raw)
            if backup_name is None:
                posix_rel = rel_name.replace("\\", "/")
                backup_name = backups.get(posix_rel)
            try:
                if (not target.is_relative_to(root) or target.resolve() != target
                        or rel_name in getattr(card, 'turn_unreadable', ())):
                    raise ValueError("文件不可用")
                before = None
                if backup_name is not None:
                    if history is None or not re.fullmatch(r'[0-9a-f]{64}\.bak', backup_name):
                        raise ValueError("备份不可用")
                    before = read_change_text(history.directory / backup_name)
                if isinstance(card_after, dict) and rel_name in card_after:
                    after = card_after[rel_name]
                else:
                    try:
                        after = read_change_text(target)
                    except FileNotFoundError:
                        after = None
                if before != after:
                    rows.append(text_change(rel_name, before, after))
            except (OSError, ValueError):
                rows.append(ChangeRow(rel_name, 0, 0, '无法完整读取文件或检查点，未生成补丁', '?', ''))
        w.file_workspace.show_turn_changes(rows, title=title)

    def rewind_command(self, arguments: str) -> None:
        w = self.window
        history = getattr(w, "file_history", None)
        snapshots = list(getattr(history, "snapshots", []))
        if not snapshots:
            w._command_output("当前会话没有可回滚的检查点（检查点在每轮用户消息前创建）。")
            return
        if not arguments.strip():
            lines = ["可回滚的检查点（用 /rewind <序号> 恢复代码与对话）："]
            lines.extend(f"  {index}  {snapshot.label}" for index, snapshot in enumerate(snapshots))
            w._command_output("\n".join(lines))
            return
        try:
            index = int(arguments.strip())
        except ValueError:
            w._command_output("用法：/rewind 或 /rewind <序号>", True)
            return
        if not 0 <= index < len(snapshots):
            w._command_output(f"序号需在 0–{len(snapshots) - 1} 之间。", True)
            return
        snapshot = snapshots[index]
        has_external = False
        conv = getattr(w, "conversation", None)
        msg_count = getattr(snapshot, "message_count", None)
        if conv is not None and msg_count is not None:
            for msg in conv.messages()[msg_count:]:
                for block in getattr(msg, "tool_uses", ()) or ():
                    tname = str(getattr(block, "name", "") or "")
                    if tname in {"run", "bash"} or tname.startswith(("mcp__", "browser")):
                        has_external = True
                        break
                if has_external:
                    break
        detail = f"恢复到检查点 {index}（{snapshot.label}），并回退对话历史。项目内的内置文件改动会被撤销。"
        if has_external:
            detail += "\n注意：此期间执行过命令行、浏览器或外部 MCP 工具，其本机或外部副作用不在检查点内，不会被自动撤销。"
        try:
            preview = history.preview_rewind(index, count_lines=False)
            if not w._confirm("回滚检查点", detail, "回滚"):
                return
            if history is not w.file_history or conv is not w.conversation or w.busy:
                raise ValueError("当前会话已变化，请重新选择检查点")
            changes = w._edit_rewind._commit_rewind(preview, restore=True)
        except (OSError, ValueError, RuntimeError) as exc:
            w._command_output(f"回滚失败：{exc}", True)
            return
        summary = f"已回滚到检查点 {index}；恢复的文件：{', '.join(changes) if changes else '无'}"
        if has_external:
            summary += "（命令行 / 外部工具副作用需手动确认）"
        if getattr(w, "showing_chat", bool(w.conversation.history)):
            w._command_output(summary, suppress_footer=True)
        else:
            w._set_status(summary, timeout_ms=6500)

    def start_compact(self) -> None:
        w = self.window
        if w.busy:
            w._command_output("请等待当前任务完成。", True)
            return
        if not w.conversation.history:
            w._command_output("当前没有可压缩的对话。")
            return
        if not getattr(w, "providers", None):
            w._command_output("尚未配置模型，请先在「设置 → 模型」中添加 API Key。", True)
            return
        monitor = getattr(w, "_model_config_watch", None)
        if monitor is not None:
            monitor.check_now()
        w.session_controller.prepare_turn()
        w._cancel_requested.clear()
        provider_cfg = w._effective_provider_config(w.providers[w.provider_index])
        w.busy = True
        w._turn_started = time.monotonic()
        w._turn_finished = None
        w._keep_animating()
        w._last_error = ""
        w._stopped = False
        w._turn_outcome = ""
        w._compacting = True
        view = getattr(w, "conversation_view", None)
        if view is not None and hasattr(view, "note_user_activity"):
            view.note_user_activity()
        w._set_status("正在压缩上下文…", timeout_ms=3600)
        overview = getattr(w, "overview_store", None)
        if overview is not None:
            overview.on_turn_state_sync()
        w._input_changed()
        w.session_runs.start("_run_compact", (provider_cfg,))

    def mcp_command(self, arguments: str = "") -> None:
        w = self.window
        parts = [item.strip('"') for item in shlex.split(arguments, posix=False)] if arguments else []
        sub = (parts[0] if parts else "list").lower()
        if sub in {"list", ""}:
            w._mcp_list_command()
        elif sub == "add":
            w._mcp_add_command(parts[1:])
        elif sub == "remove":
            w._mcp_remove_command(parts[1:])
        else:
            w._command_output(MCP_COMMAND_USAGE, True)

    def mcp_list_command(self) -> None:
        w = self.window
        rows = _glass_attr("configured_mcp_servers", configured_mcp_servers)(w.project)
        if not rows:
            w._command_output("当前项目未配置 MCP 工具服务。\n\n" + MCP_COMMAND_USAGE)
            return
        state = dict(getattr(w, "mcp_summary", []))
        disabled = {config.name for config in load_mcp_servers(
            w.project, user_config=getattr(w, "user_config_path", None),
            include_disabled=True) if not config.enabled}
        lines = ["MCP 工具服务："]
        for name, kind, target in rows:
            status = "已停用" if name in disabled else state.get(name, "本轮未连接")
            lines.append(f"  {name}  ·  {kind}  ·  {status}\n      {target}")
        lines.append(f"配置文件：{Path(w.project) / '.codepulse.yaml'}")
        w._command_output("\n".join(lines))

    def mcp_add_command(self, rest) -> None:
        w = self.window
        if len(rest) < 2:
            w._command_output(MCP_COMMAND_USAGE, True)
            return
        name = rest[0]
        if name in {row[0] for row in _glass_attr("configured_mcp_servers", configured_mcp_servers)(w.project)}:
            w._command_output(f"{name} 已在配置中；如需更换请先 /mcp remove {name}。", True)
            return
        _tokens, definition = w._split_mcp_definition(rest[1:])
        if definition is None:
            w._command_output(MCP_COMMAND_USAGE, True)
            return
        try:
            upsert_mcp_server(w.project, name, definition)
        except ValueError as exc:
            w._command_output(f"写入配置失败：{exc}", True)
            return
        path = Path(w.project) / ".codepulse.yaml"
        config = next((item for item in load_mcp_servers(w.project) if item.name == name), None)
        if config is None:
            w._command_output(f"配置校验未通过，已写入 {path} 但连接时会被跳过；修正后重试。", True)
            return
        remember_mcp_trust(w.mcp_trust_path, str(w.project.resolve()), name, server_fingerprint(config))
        w._command_output(f"已写入 {path}，正在验证连接 …")
        w._verify_mcp_connection(config)

    def verify_mcp_connection(self, config) -> None:
        from codepulse.desktop.settings.desktop_mcp import probe_mcp_server

        w = self.window
        project = w.project
        sink = w.messages.bind()

        def worker():
            future = None
            try:
                loop = w.worker_loop()
                future = asyncio.run_coroutine_threadsafe(probe_mcp_server(config, project), loop)
                ok, _badge_summary, message = future.result(timeout=MCP_PROBE_TIMEOUT)
            except Exception as exc:
                if future is not None and not future.done():
                    future.cancel()
                ok, message = False, f"{config.name} 验证失败：{type(exc).__name__}: {exc}"
            suffix = "发送下一条消息时会自动加载。" if ok else "配置已保留，修正后重试。"
            sink.put(events.CommandOutput(f"{message}；{suffix}", not ok))

        thread_cls = _glass_attr("threading", threading).Thread
        thread_cls(target=worker, name="mcp-probe", daemon=True).start()

    def doctor_command(self, arguments: str = "") -> None:
        from codepulse.desktop.chat.desktop_doctor import run_doctor_check

        w = self.window
        mode = arguments.strip().lower()
        if mode not in {"", "quick"}:
            w._command_output(
                "用法：/doctor [quick]\n"
                "  /doctor       运行完整自检（含并发探测已启用的 MCP 服务）\n"
                "  /doctor quick 仅检查运行环境、诊断日志与本地配置，不连接 MCP",
                True,
            )
            return
        probe_mcp = mode != "quick"
        w._command_output("正在运行自检 …" if probe_mcp else "正在检查本地环境与配置 …")
        project = w.project
        user_config = getattr(w, "user_config_path", None)
        active_cwd = getattr(w, "active_cwd", "") or project
        model_name = w.command_ui.model_name() if hasattr(w, "command_ui") else ""
        perm_mode = w.command_ui.mode() if hasattr(w, "command_ui") else getattr(w, "permission_mode", "")
        sink = w.messages.bind()

        def worker():
            try:
                report, _summary = asyncio.run(
                    run_doctor_check(
                        project,
                        user_config=user_config,
                        active_cwd=active_cwd,
                        model_name=model_name,
                        permission_mode=perm_mode,
                        probe_mcp=probe_mcp,
                    )
                )
                sink.put(events.CommandOutput(report, False))
            except Exception as exc:
                sink.put(events.CommandOutput(f"自检失败：{type(exc).__name__}: {exc}", True))

        thread_cls = _glass_attr("threading", threading).Thread
        thread_cls(target=worker, name="doctor-check", daemon=True).start()

    def mcp_remove_command(self, rest) -> None:
        w = self.window
        if not rest:
            w._command_output(MCP_COMMAND_USAGE, True)
            return
        name = rest[0]
        if remove_mcp_server(w.project, name):
            from codepulse.desktop.settings.desktop_mcp import refresh_window_mcp

            refresh_window_mcp(w, (name,))
            w._command_output(f"已从 {Path(w.project) / '.codepulse.yaml'} 移除 {name}；下一条消息起不再连接。")
        else:
            w._command_output(f"项目配置里没有 {name}。")

    def confirm(self, title: str, detail: str, accept_text: str = "确认") -> bool:
        from codepulse.glass.form import FormDialog
        dialog = FormDialog(self.window, title, hint=detail, width=408)
        dialog.footer.addStretch(1)
        dialog.add_footer("取消", dialog.reject, "outline")
        dialog.add_footer(accept_text, dialog.accept, "dangerSolid")
        return dialog.exec() == QDialog.DialogCode.Accepted
