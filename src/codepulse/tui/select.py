"""多 provider 选择界面：配置了多条 provider 时，启动先让用户选一个。"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from ..config import ProviderConfig


class ProviderSelectScreen(ModalScreen[int]):
    CSS = """
    ProviderSelectScreen {
        align: center middle;
    }
    #panel {
        width: 64;
        height: auto;
        max-height: 80%;
        border: round $accent;
        padding: 1 2;
        background: $surface;
    }
    OptionList {
        height: auto;
    }
    """

    def __init__(self, providers: list[ProviderConfig]) -> None:
        super().__init__()
        self._providers = providers

    def compose(self) -> ComposeResult:
        with Vertical(id="panel"):
            yield Static("选择一个 provider（↑↓ 移动，Enter 确认）")
            yield OptionList(
                *[
                    Option(f"{p.name}  ({p.model})", id=str(i))
                    for i, p in enumerate(self._providers)
                ]
            )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id is None:
            self.dismiss(None)
            return
        index = int(event.option_id)
        self.dismiss(index)
