"""Pick a checkpoint, then choose code and/or conversation restoration."""
from rich.text import Text
from textual.app import ComposeResult
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static

from ..terminal_text import strip_terminal_escapes


class RewindScreen(ModalScreen[tuple[int, str] | None]):
    BINDINGS = [("escape", "cancel", "取消")]
    CSS = """
    RewindScreen { align: center middle; }
    #rewind-options { width: 85%; height: auto; max-height: 75%; border: round #319cff; padding: 1; }
    #rewind-title { width: 85%; height: auto; }
    """

    def __init__(self, snapshots) -> None:
        super().__init__()
        self.snapshots = snapshots
        self.selected: int | None = None

    def compose(self) -> ComposeResult:
        yield Static("回滚检查点 · Esc 取消", id="rewind-title")
        yield OptionList(
            *(Text(f"{i + 1}. {strip_terminal_escapes(str(s.label))}") for i, s in enumerate(self.snapshots)),
            id="rewind-options",
        )

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self.selected is None:
            self.selected = event.option_index
            self.query_one("#rewind-title", Static).update("选择恢复范围 · 会覆盖该检查点之后对这些文件的改动")
            options = self.query_one(OptionList)
            options.clear_options()
            options.add_options(["恢复代码和对话", "仅恢复对话", "仅恢复代码", "取消"])
            options.highlighted = 0
        elif event.option_index == 3:
            self.dismiss(None)
        else:
            self.dismiss((self.selected, ("both", "conversation", "code")[event.option_index]))

    def action_cancel(self) -> None:
        self.dismiss(None)
