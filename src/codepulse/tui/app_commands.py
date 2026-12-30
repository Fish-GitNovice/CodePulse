"""MCP lifecycle, capability tier selector, and model picker mixin for :class:`CodePulseApp`."""
from __future__ import annotations

import asyncio
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any

from textual import events
from textual.widgets import Static

from ..capability import (
    CAPABILITY_MODES,
    VALID_CAPABILITIES,
    apply_output_budget,
    capability_description,
    capability_title,
    cycle_capability,
    normalize_capability,
)
from ..config import load_mcp_servers, project_mcp_server_names, remove_mcp_server, upsert_mcp_server
from ..mcp import MCPManager
from ..mcp.trust import DEFAULT_TRUST_PATH as MCP_TRUST_PATH
from ..mcp.trust import describe_config as describe_mcp_config
from ..mcp.trust import is_trusted as mcp_is_trusted
from ..mcp.trust import load_trust as load_mcp_trust
from ..mcp.trust import remember_trust as remember_mcp_trust
from ..mcp.trust import server_fingerprint as mcp_server_fingerprint
from .input_area import InputArea, tui_app_symbol
from .model_menu import MAX_ROWS as MODEL_MENU_ROWS, ModelEntry, build_entries
from .settings import ConfirmScreen
from .transcript import Transcript
from .view import (
    assistant_block,
    capability_menu_view,
    error_block,
    model_menu_view,
    model_switch_block,
)

_DEFAULT_NO_PROVIDER_HINT = (
    "尚未配置任何 provider：请在 config.yaml 的 providers 段添加至少一项"
    "（含 name / model / api_key），保存后重启。"
)


class _TuiCommandsMixin:
    """MCP trust/commands, capability picker, and model switching commands."""

    async def _connect_mcp_servers(self) -> None:
        """连接 MCP 服务器；项目级配置首次使用需用户确认。

        项目 .codepulse.yaml 随仓库分发，等于"打开这个项目就执行里面的
        command"，因此只对项目层定义的 server 弹确认；确认结果连同配置
        指纹记在用户目录，之后同配置不再打扰，配置一变即重新确认。
        """
        manager = self.mcp_manager
        if manager is None:
            return
        trust_path = tui_app_symbol("MCP_TRUST_PATH", MCP_TRUST_PATH)
        project_names = project_mcp_server_names(self.cwd)
        if project_names:
            trust = load_mcp_trust(trust_path)
            for config in list(manager.servers):
                if config.name not in project_names:
                    continue
                fingerprint = mcp_server_fingerprint(config)
                if mcp_is_trusted(trust, self.cwd, config.name, fingerprint):
                    continue
                details = describe_mcp_config(config)
                lead = "启动时将在本机执行：" if config.type == "stdio" else "启动时将连接到："
                message = (
                    f"项目的 .codepulse.yaml 定义了 MCP 服务器「{config.name}」，{lead}\n"
                    f"{details}\n\n"
                    "来源不明的项目配置可能执行命令或把数据发往该地址。允许并记住该配置吗？"
                )
                if await self._confirm_modal(message):
                    remember_mcp_trust(trust_path, self.cwd, config.name, fingerprint)
                else:
                    manager.servers.remove(config)
                    self.query_one("#log", Transcript).write(
                        assistant_block(f"MCP：已跳过未确认的服务器「{config.name}」（可通过 /mcp add 重新添加）。")
                    )
        tools = await manager.connect_all()
        for tool in tools:
            try:
                self.registry.register(tool)
            except ValueError as exc:
                print(f"[mcp] warning: skip tool {tool.name}: {exc}")
                continue
            self.permission_engine.register_external_tool(tool.name, tool.read_only)
        if not manager.clients:
            self.query_one("#log", Transcript).write(assistant_block("MCP：没有成功连接的服务器，内置工具仍可用。"))

    def _mcp_command(self, arguments: str) -> None:
        log = self.query_one("#log", Transcript)
        usage = (
            "用法：\n"
            "  /mcp                          查看已连接的服务器与工具\n"
            "  /mcp add <名称> <命令> [参数...] [-e KEY=VALUE ...]\n"
            "                                添加本地 stdio 服务器并立即连接\n"
            "  /mcp add <名称> <http(s)://地址> [-H KEY=VALUE ...]\n"
            "                                添加远程 HTTP 服务器并立即连接\n"
            "  /mcp remove <名称>            断开并从配置移除\n"
            "示例：/mcp add github npx -y @modelcontextprotocol/server-github -e GITHUB_TOKEN=xxx\n"
            "注意：Server 会以你的身份在本机运行，只添加可信来源。"
        )
        parts = shlex.split(arguments, posix=False) if arguments else []
        parts = [item.strip('"') for item in parts]
        sub = parts[0] if parts else "list"

        def report(lines: list[str]) -> None:
            log.write(assistant_block("\n".join(lines)))

        if sub in {"list", ""}:
            lines = []
            if self.mcp_manager is not None and self.mcp_manager.clients:
                for name, client in sorted(self.mcp_manager.clients.items()):
                    lines.append(f"● {name}（已连接，{len(client.tools)} 个工具）")
                    for tool in client.tools:
                        lines.append(f"    - {tool.name}" + ("（只读）" if tool.read_only else ""))
            else:
                lines.append("尚无已连接的 MCP 服务器。")
            lines.append(f"配置文件：{Path(self.cwd) / '.codepulse.yaml'}")
            lines.append(usage)
            report(lines)
            return

        if sub == "add":
            if len(parts) < 3:
                report([usage])
                return
            name = parts[1]
            if self.mcp_manager is not None and name in self.mcp_manager.clients:
                report([f"服务器 {name} 已连接；如需更换请先 /mcp remove {name}。"])
                return
            env: dict[str, str] = {}
            headers: dict[str, str] = {}
            rest: list[str] = []
            pending = None
            for token in parts[2:]:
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
                report([usage])
                return
            target = rest[0]
            if target.lower().startswith(("http://", "https://")):
                definition: dict[str, Any] = {"type": "http", "url": target}
                if headers:
                    definition["headers"] = headers
            else:
                definition = {"type": "stdio", "command": target, "args": rest[1:]}
                if env:
                    definition["env"] = env
            try:
                upsert_mcp_server(self.cwd, name, definition)
            except ValueError as exc:
                report([f"写入配置失败：{exc}"])
                return
            config_path = Path(self.cwd) / ".codepulse.yaml"
            log.write(assistant_block(f"[MCP] 已写入 {config_path}，正在连接 {name} …"))
            if self.mcp_manager is None:
                self.mcp_manager = MCPManager([])
            manager = self.mcp_manager
            servers = load_mcp_servers(self.cwd)
            config = next((item for item in servers if item.name == name), None)
            if config is None:
                report(["[MCP] 配置校验未通过（详见 stderr），已保留在文件中，重启后会重试。"])
                return

            async def connect_and_register() -> None:
                tools = await manager.connect_one(config)
                if not tools:
                    report([f"[MCP] {name} 连接失败；配置已保留，重启 CodePulse 后会自动重试。"])
                    return
                for tool in tools:
                    try:
                        self.registry.register(tool)
                    except ValueError:
                        continue
                    self.permission_engine.register_external_tool(tool.name, tool.read_only)
                names = "、".join(tool.name for tool in tools)
                report([f"[MCP] {name} 已连接，注册 {len(tools)} 个工具：{names}", "立即生效，无需重启。"])

            task = asyncio.create_task(connect_and_register())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return

        if sub == "remove":
            if len(parts) < 2:
                report([usage])
                return
            name = parts[1]
            removed_from_config = remove_mcp_server(self.cwd, name)
            lines = []
            if self.mcp_manager is not None and name in self.mcp_manager.clients:
                for tool in self.mcp_manager.tools_of(name):
                    if self.registry.get(tool.name) is not None:
                        self.registry.disable(tool.name)
                lines.append(f"[MCP] {name} 已断开，其 {len(self.mcp_manager.tools_of(name))} 个工具已停用。")
                task = asyncio.create_task(self.mcp_manager.disconnect(name))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
            if removed_from_config:
                lines.append(f"[MCP] 已从 {Path(self.cwd) / '.codepulse.yaml'} 移除 {name}。")
            elif not lines:
                lines.append(f"[MCP] 配置与连接中都没有 {name}。")
            report(lines)
            return

        report([usage])

    def _doctor_command(self, arguments: str = "") -> None:
        """``/doctor [quick]``：检查运行环境、配置、日志与 MCP 连通性。"""
        from rich.padding import Padding
        from rich.text import Text
        from ..doctor import DOCTOR_USAGE, parse_doctor_mode, run_doctor_check

        log = self.query_one("#log", Transcript)
        probe_mcp = parse_doctor_mode(arguments)
        if probe_mcp is None:
            log.write(error_block(DOCTOR_USAGE))
            return
        log.write(assistant_block("正在运行自检 …" if probe_mcp else "正在检查本地环境与配置 …"))
        model_name = self.provider.model if getattr(self, "provider", None) else ""
        perm_mode = self.permission_engine.mode if getattr(self, "permission_engine", None) else ""
        active_cwd = getattr(self, "active_cwd", "") or self.cwd

        async def _run_doctor() -> None:
            try:
                report, _summary = await run_doctor_check(
                    self.cwd,
                    active_cwd=active_cwd,
                    model_name=model_name,
                    permission_mode=perm_mode,
                    probe_mcp=probe_mcp,
                )
                log.write(Padding(Text(report + "\n"), (0, 0, 0, 2)))
                log.call_after_refresh(log.scroll_end, animate=False, immediate=True, x_axis=False)
            except Exception as exc:
                log.write(error_block(f"自检失败：{type(exc).__name__}: {exc}"))

        task = asyncio.create_task(_run_doctor())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    # ── 性能挡位选择（Ctrl+G / /capability）─────────────────────

    def action_open_capability(self) -> None:
        """Ctrl+G：在输入框内打开性能挡位选择器（纯键盘）。"""
        if self.stream_task is not None or self.compacting or len(self.screen_stack) > 1:
            return
        if self.model_menu.active:
            # 两个弹层共用输入框上方的位置，先关模型面板再开挡位选择器。
            self._close_model_menu()
        self._hide_permission_strip()
        self.completion.hide()
        self._render_completion()
        self.capability_menu.open(self.capability_mode)
        self._render_capability()
        self.query_one("#input", InputArea).focus()

    def _handle_capability_key(self, event: events.Key) -> bool:
        """选择器开着时独占按键：↑/↓ 移动、数字直选、Enter 确认、Esc 取消。"""
        menu = self.capability_menu
        if not menu.active:
            return False
        if event.key in {"up", "down"}:
            menu.move(-1 if event.key == "up" else 1)
            self._render_capability()
            return True
        if event.key == "enter":
            self._commit_capability(menu.selected())
            return True
        if event.key in {"1", "2", "3"}:
            menu.select(int(event.key) - 1)
            self._commit_capability(menu.selected())
            return True
        if event.key == "escape":
            menu.hide()
            self._render_capability()
            return True
        if event.character and event.character.isprintable():
            # 用户改主意要打字：收起选择器，字符照常进入输入框。
            menu.hide()
            self._render_capability()
        return False

    def _commit_capability(self, mode: str) -> None:
        self.capability_menu.hide()
        self._set_capability_mode(mode)
        self.query_one("#input", InputArea).focus()

    def _set_capability_mode(self, mode: str) -> None:
        """切换性能挡位：写偏好 + 落盘 + 同步提示词与 token 预算 + 刷新可视化。"""
        self.capability_mode = normalize_capability(mode)
        self.preferences = replace(self.preferences, capability_mode=self.capability_mode)
        self._save_preferences()
        self._apply_capability_budget()
        self._render_capability()
        self._refresh_statusbar()

    def _apply_capability_budget(self) -> None:
        """把当前档位对应的单轮输出预算写进 provider（硬约束）。

        快速档压到 1024、极致档放大到 8192；均匀档恢复 provider 出厂值，不覆盖。
        与桌面端 desktop_loop 的口径一致——提示词是软约束，这里才是真正卡住篇幅。
        """
        provider = self.provider
        if provider is None:
            return
        apply_output_budget(provider, self.capability_mode, base_budget=self._base_max_output_tokens)

    def _capability_command(self, arguments: str) -> None:
        """``/capability`` 落点：查看或切换性能挡位（与 Ctrl+G 选择器同一份状态）。"""
        log = self.query_one("#log", Transcript)
        requested = arguments.strip().lower()
        if requested in {"next", "prev", "+", "-"}:
            self._set_capability_mode(cycle_capability(self.capability_mode, -1 if requested in {"prev", "-"} else 1))
            log.write(assistant_block(f"性能挡位已切换为「{capability_title(self.capability_mode)}」：{capability_description(self.capability_mode)}"))
            return
        if requested in VALID_CAPABILITIES:
            self._set_capability_mode(requested)
            log.write(assistant_block(f"性能挡位已切换为「{capability_title(requested)}」：{capability_description(requested)}"))
            return
        if requested:
            log.write(error_block(f"未知挡位：{requested}。可选 fast / balanced / thorough，或 next / prev。"))
            return
        lines = [f"当前性能挡位：{capability_title(self.capability_mode)}"]
        for title, key, description in CAPABILITY_MODES:
            marker = "●" if key == self.capability_mode else "○"
            lines.append(f"  {marker} {key:<9} {title}  {description}")
        lines.append("用法：/capability fast|balanced|thorough|next|prev（或按 Ctrl+G 在输入框内选择）")
        log.write(assistant_block("\n".join(lines)))

    def _render_capability(self) -> None:
        """刷新挡位选择器；当前档位由状态栏右侧的 ``⚡ 徽标`` 常驻显示。"""
        try:
            menu = self.query_one("#capability-menu", Static)
        except Exception:  # 组件尚未挂载（早期测试）时静默跳过
            return
        menu.display = self.capability_menu.active
        menu.update(capability_menu_view(self.capability_menu.cursor) if self.capability_menu.active else "")
        self._refresh_statusbar()

    # ── 模型切换（/model）──────────────────────────────────────

    def open_model_picker(self) -> None:
        """``/model`` 落点：在输入框上方打开模型选择面板（纯键盘）。"""
        if self.stream_task is not None or self.compacting or len(self.screen_stack) > 1:
            return
        if not self.providers:
            hint = tui_app_symbol("NO_PROVIDER_HINT", _DEFAULT_NO_PROVIDER_HINT)
            self.query_one("#log", Transcript).write(error_block(hint))
            return
        # 三个弹层互斥：面板打开时收起补全与挡位选择器，避免叠在一起。
        self._hide_permission_strip()
        self.completion.hide()
        self._render_completion()
        self.capability_menu.hide()
        self._render_capability()
        self.model_menu.open(build_entries(self.providers), self.current_provider_index, MODEL_MENU_ROWS)
        self._render_model_menu()
        self.query_one("#input", InputArea).focus()

    def _close_model_menu(self) -> None:
        self.model_menu.hide()
        self._render_model_menu()
        self.query_one("#input", InputArea).focus()

    def _handle_model_key(self, event: events.Key) -> bool:
        """面板开着时独占按键：↑/↓ 选择、打字过滤、Enter 切换、Esc 取消。"""
        menu = self.model_menu
        if not menu.active:
            return False
        if event.key in {"up", "down"}:
            menu.move(-1 if event.key == "up" else 1, MODEL_MENU_ROWS)
        elif event.key == "enter":
            entry = menu.selected()
            self._close_model_menu()
            if entry is not None:
                self._request_model_switch(entry.index)
            return True
        elif event.key == "escape":
            self._close_model_menu()
            return True
        elif event.key in {"backspace", "ctrl+h"}:
            menu.backspace(MODEL_MENU_ROWS)
        elif event.key == "ctrl+u":
            menu.clear_query(MODEL_MENU_ROWS)
        elif event.key == "tab":
            # 面板里 Tab 没有可跳转的目标，吃掉它免得焦点跑到别处。
            return True
        elif event.character and event.character.isprintable():
            menu.type_char(event.character, MODEL_MENU_ROWS)
        else:
            return False
        self._render_model_menu()
        return True

    def _render_model_menu(self) -> None:
        """刷新模型面板；收起时把高度也让出去（display:none）。"""
        try:
            widget = self.query_one("#model-menu", Static)
        except Exception:  # 组件尚未挂载（早期测试）时静默跳过
            return
        widget.display = self.model_menu.active
        widget.update(model_menu_view(self.model_menu, MODEL_MENU_ROWS) if self.model_menu.active else "")

    def _model_command(self, arguments: str) -> None:
        """``/model`` 落点：无参数开面板，带参数按序号或名称直接切换。"""
        log = self.query_one("#log", Transcript)
        if not self.providers:
            hint = tui_app_symbol("NO_PROVIDER_HINT", _DEFAULT_NO_PROVIDER_HINT)
            log.write(error_block(hint))
            return
        requested = arguments.strip()
        if not requested:
            self.open_model_picker()
            return
        hits = self._match_models(build_entries(self.providers), requested)
        if not hits:
            log.write(error_block(f"没有找到模型「{requested}」。输入 /model 打开选择面板查看全部模型。"))
            return
        if len(hits) > 1:
            names = "、".join(f"{entry.model}（{entry.name}）" for entry in hits[:4])
            log.write(error_block(f"「{requested}」匹配到多个模型：{names}。请输入更完整的名称或序号。"))
            return
        self._request_model_switch(hits[0].index)

    @staticmethod
    def _match_models(entries: list[ModelEntry], requested: str) -> list[ModelEntry]:
        """按序号（1 起）或名称找模型；名称先精确匹配，再退回子串。"""
        if requested.isdigit():
            position = int(requested) - 1
            return [entries[position]] if 0 <= position < len(entries) else []
        needle = requested.casefold()
        exact = [entry for entry in entries if needle in {entry.model.casefold(), entry.name.casefold()}]
        if exact:
            return exact
        return [
            entry for entry in entries
            if needle in entry.model.casefold() or needle in entry.name.casefold()
        ]

    def _request_model_switch(self, index: int) -> None:
        """切换前的必要提示：有对话历史时先确认，避免悄悄清空上下文。"""
        log = self.query_one("#log", Transcript)
        if index == self.current_provider_index and self.provider is not None:
            config = self.providers[index]
            log.write(assistant_block(f"当前已经在使用「{config.name} · {config.model}」，无需切换。"))
            return
        if self.conversation.history:
            self.push_screen(
                ConfirmScreen("切换模型会开启新会话并清空当前对话，是否继续？"),
                lambda confirmed: self._apply_model_switch(index, clear_history=True) if confirmed else None,
            )
            return
        self._apply_model_switch(index)

    def _apply_model_switch(self, index: int, clear_history: bool = False) -> None:
        """真正切换：写偏好 →（必要时）新会话 → 重建 provider → 回执。"""
        if not 0 <= index < len(self.providers):
            return
        if clear_history:
            self._clear_and_new_session()
        from ..model_identity import model_key
        self.preferences = replace(self.preferences, provider_index=index, provider_key=model_key(self.providers[index]))
        self._save_preferences()
        self._setup_provider(index)
        config = self.providers[index]
        self.query_one("#log", Transcript).write(
            model_switch_block(config.model, cleared=clear_history)
        )
        self.query_one("#input", InputArea).focus()
