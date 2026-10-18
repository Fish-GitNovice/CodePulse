"""Ctrl+T：团队列表、成员进度与停止操作。"""
from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option


class TeamsScreen(ModalScreen):
    CSS = """
    TeamsScreen { align: center middle; }
    #team-panel { width: 90%; max-width: 110; height: 80%; border: round $accent; padding: 1 2; background: $surface; }
    #team-list { height: 1fr; }
    #team-detail { height: 8; overflow-y: auto; }
    """
    BINDINGS = [Binding("escape", "cancel", "关闭"), Binding("s", "shutdown", "优雅退出"), Binding("k", "kill", "终止")]

    def __init__(self, manager, task_manager=None):
        super().__init__()
        self.manager, self.task_manager = manager, task_manager
        self.members = []

    def compose(self) -> ComposeResult:
        with Vertical(id="team-panel"):
            yield Static("Agent Teams · ↑↓ 选择 · s 退出 · k 终止 · Esc 关闭")
            yield OptionList(id="team-list")
            yield Static(id="team-detail")

    def on_mount(self):
        # 列表必须拿到焦点：否则 ↑↓ / s / k 看似"没反应"。
        self.query_one("#team-list", OptionList).focus()
        self.refresh_teams()
        self.set_interval(0.5, self.refresh_teams)

    def action_cancel(self) -> None:
        # 主应用对 Esc 有 priority 绑定（cancel_turn），弹屏必须提供
        # action_cancel 才能被它委派关闭——漏掉这个动作，Esc 就会被吞掉，
        # 用户会被困在弹屏里（历史 bug：团队面板关不掉）。
        self.dismiss(None)

    def refresh_teams(self):
        options = self.query_one("#team-list", OptionList)
        highlighted = options.highlighted or 0
        self.members = [(team, m) for team in self.manager.list() for m in team.members.values() if m.name != "lead"] if self.manager else []
        labels = []
        for index, (team, member) in enumerate(self.members):
            task = self.task_manager.get(member.task_id) if self.task_manager else None
            count = task.tool_count if task else member.tool_count
            tokens = task.usage.input + task.usage.output if task else member.tokens
            activity = task.last_activity if task else member.last_activity
            progress = f" · {count} tools · {tokens} tokens · {activity}"
            labels.append(Option(Text(f"{team.name} / {member.name} · {member.status}{progress}"), id=str(index)))
        options.clear_options()
        options.add_options(labels or [Option("当前没有队员；让 Agent 创建团队并派发任务。")])
        options.highlighted = min(highlighted, len(labels) - 1) if labels else 0
        self.show_detail()

    def show_detail(self):
        index = self.query_one("#team-list", OptionList).highlighted
        if index is None or index >= len(self.members):
            return
        team, member = self.members[index]
        self.query_one("#team-detail", Static).update(Text(f"Backend: {member.backend_type}\nWorktree: {member.worktree_path or '共享项目目录'}\nBranch: {member.branch or '-'}\nSession: {member.session_id}\n{member.last_message[:1000]}"))

    def on_option_list_option_highlighted(self, event):
        self.show_detail()

    async def action_shutdown(self):
        await self._stop(False)

    async def action_kill(self):
        await self._stop(True)

    async def _stop(self, force):
        index = self.query_one("#team-list", OptionList).highlighted
        if index is None or index >= len(self.members):
            return
        team, member = self.members[index]
        try:
            if force and self.manager.runtime:
                await self.manager.runtime.stop_member(team, member)
            else:
                await self.manager.send(team.name, "lead", member.name, "请结束当前工作并退出", type="shutdown_request")
        except Exception as exc:
            self.query_one("#team-detail", Static).update(Text(str(exc)))
        self.refresh_teams()
