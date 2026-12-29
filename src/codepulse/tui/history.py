"""会话历史界面：列出本项目的历史会话，按最近更新倒序，回车恢复。

交互对齐 Codex 会话中心：↑/↓ 移动、Enter 进入当时的对话、Esc 返回；
额外提供 Ctrl+D 删除（带确认）。列表数据由 sessions.list_sessions 提供。
"""

from __future__ import annotations

from datetime import datetime
from rich.text import Text
from textual import events

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, Static, Input

from ..sessions import SessionMeta, time_ago
from ..terminal_text import strip_terminal_escapes
from .settings import ConfirmScreen

LIST_TITLE_MAX = 46


def _short(text: str, limit: int = LIST_TITLE_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class SessionScreen(ModalScreen[tuple[str, str | None]]):
    """历史会话列表。dismiss 结果: ("open", session_id) 或 ("cancel", None)。"""

    BINDINGS = [
        ("escape", "cancel", "返回"),
        ("ctrl+d", "delete_session", "删除"),
    ]
    CSS = """
    SessionScreen {
        align: left top;
        background: #090e16;
    }
    #history-shell { width: 1fr; height: 1fr; background: #090e16; }
    #history-topbar {
        width: 1fr; height: 2; padding: 0 2; align: left middle;
        border-bottom: solid #293443;
    }
    #history-title { width: auto; color: #e4eaf4; text-style: bold; }
    #history-project { width: 1fr; color: #6e7681; padding-left: 2; }
    #history-top-hint { width: auto; color: #8290a6; }
    #history-body { width: 1fr; height: 1fr; }
    #history-table { width: 1fr; height: 1fr; background: transparent; border: none; }
    #history-table > .datatable--header { background: transparent; color: #8290a6; }
    #history-table > .datatable--cursor { background: #212b36; }
    #history-table > .datatable--hover { background: #1c2430; }
    #history-detail {
        width: 30; height: 1fr; padding: 1 2;
        border-left: solid #293443; color: #8290a6;
    }
    #history-detail-title { color: #e4eaf4; text-style: bold; }
    #history-empty { padding: 1 2; color: #8290a6; }
    #history-search { height: 3; margin: 0 2; }
    #history-footer { height: 2; padding: 0 2; align: left middle; border-top: solid #293443; }
    #history-hints { color: #8290a6; }
    ConfirmScreen { align: center middle; }
    """

    def __init__(self, metas: list[SessionMeta], project_dir: str) -> None:
        super().__init__()
        self._metas = metas
        self._project_dir = project_dir
        self._filtered = metas

    def compose(self) -> ComposeResult:
        with Vertical(id="history-shell"):
            with Horizontal(id="history-topbar"):
                yield Static("会话历史", id="history-title")
                yield Static(f"Group: {_short(self._project_dir, 60)}", id="history-project", markup=False)
                yield Static("Esc 返回", id="history-top-hint")
            search = Input(placeholder="输入关键词搜索会话 · ↓ 选择", id="history-search")
            # 关闭光标闪烁：与主输入框一致，光标常显不再一亮一灭。
            search.cursor_blink = False
            yield search
            with Horizontal(id="history-body"):
                table = DataTable(id="history-table", cursor_type="row", zebra_stripes=False)
                table.add_columns("会话", "消息", "更新时间", "模型", "大小")
                for meta in self._metas:
                    table.add_row(
                        Text(strip_terminal_escapes(_short(meta.title))),
                        str(meta.message_count),
                        time_ago(meta.updated_at),
                        Text(strip_terminal_escapes(meta.model or "-")),
                        f"{meta.size_bytes / 1024:.1f} KB",
                        key=meta.session_id,
                    )
                yield table
                yield Static("", id="history-detail", markup=False)
            with Horizontal(id="history-footer"):
                hints = "输入搜索   ↑/↓ 移动   Enter 打开   Ctrl+D 删除   Esc 返回"
                yield Static(hints, id="history-hints")

    def on_mount(self) -> None:
        if not self._metas:
            return
        table = self.query_one("#history-table", DataTable)
        table.focus()
        self._update_detail()

    def _meta_for_row(self) -> SessionMeta | None:
        table = self.query_one("#history-table", DataTable)
        if table.row_count == 0:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        if key is None:
            return None
        return next((m for m in self._metas if m.session_id == key), None)

    def _update_detail(self) -> None:
        meta = self._meta_for_row()
        detail = self.query_one("#history-detail", Static)
        if meta is None:
            detail.update("没有匹配的会话。")
            return
        try:
            stamp = datetime.fromtimestamp(meta.updated_at).strftime("%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            stamp = "未知"
        detail.update(
            f"{_short(meta.title, 26)}\n\n"
            f"消息  {meta.message_count} 条\n"
            f"更新  {time_ago(meta.updated_at)}（{stamp}）\n\n"
            f"模型  {meta.model or '-'}\n"
            f"大小  {meta.size_bytes / 1024:.1f} KB\n"
            f"协议  {meta.provider or '-'}"
        )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self.query("#history-detail"):
            self._update_detail()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        if key:
            self.dismiss(("open", key))

    def action_cancel(self) -> None:
        self.dismiss(("cancel", None))

    def action_delete_session(self) -> None:
        meta = self._meta_for_row()
        if meta is None:
            return
        self.app.push_screen(
            ConfirmScreen(f"删除会话「{_short(meta.title, 24)}」？此操作不可撤销。"),
            self._delete_if_confirmed,
        )

    def _delete_if_confirmed(self, confirmed: bool) -> None:
        if not confirmed:
            return
        meta = self._meta_for_row()
        if meta is None:
            return
        from ..sessions import SessionInUseError, delete_session
        from ..session.lease import inspect_session_lease
        if inspect_session_lease(self._project_dir, meta.session_id):
            self.query_one("#history-detail", Static).update("会话正在使用中，请等待任务结束后再删除。")
            return

        current_sid = getattr(getattr(self.app, "context_runtime", None), "session_id", None)
        if current_sid == meta.session_id:
            if getattr(self.app, "stream_task", None) is not None:
                self.query_one("#history-detail", Static).update(
                    "会话正在输出中，请先取消或等待本轮结束后再删除。")
                return
            switch_new = getattr(self.app, "_clear_and_new_session", None)
            if callable(switch_new):
                switch_new()
        try:
            delete_session(self._project_dir, meta.session_id)
        except SessionInUseError as exc:
            self.query_one("#history-detail", Static).update(str(exc))
            return
        except OSError as exc:
            # 正在使用的会话把 conversation.jsonl 以追加模式常开，Windows 上删不掉。
            # 桌面端会先关句柄再删；终端这里不换会话身份，只能如实拒绝，别崩。
            self.query_one("#history-detail", Static).update(
                f"删除失败：{exc}\n\n会话仍被本进程使用，先结束当前对话（/new 或退出）再删除。")
            return
        self._metas = [m for m in self._metas if m.session_id != meta.session_id]
        self._filtered = [m for m in self._filtered if m.session_id != meta.session_id]
        self._refresh_table()

    def on_input_changed(self, event: Input.Changed) -> None:
        self._filtered = [meta for meta in self._metas if event.value.casefold() in (meta.title + " " + meta.session_id).casefold()]
        self._refresh_table()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._filtered:
            self.dismiss(("open", self._filtered[0].session_id))

    def on_key(self, event: events.Key) -> None:
        search = self.query_one("#history-search", Input)
        if search.has_focus and event.key in {"up", "down"}:
            self.query_one("#history-table", DataTable).focus()
            event.stop()
            event.prevent_default()
        elif not search.has_focus and event.character and event.character.isprintable():
            search.focus()
            search.insert_text_at_cursor(event.character)
            event.stop()
            event.prevent_default()

    def _refresh_table(self) -> None:
        table = self.query_one("#history-table", DataTable)
        table.clear()
        for meta in self._filtered:
            table.add_row(
                Text(strip_terminal_escapes(_short(meta.title))),
                str(meta.message_count),
                time_ago(meta.updated_at),
                Text(strip_terminal_escapes(meta.model or "-")),
                f"{meta.size_bytes / 1024:.1f} KB",
                key=meta.session_id,
            )
        if self._filtered:
            table.cursor_coordinate = (0, 0)
            self._update_detail()
        else:
            self.query_one("#history-detail", Static).update("没有匹配的会话。")
