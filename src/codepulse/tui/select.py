"""多 provider 选择界面：配置了多条 provider 时，启动先让用户选一个。"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from ..config import ProviderConfig


class ProviderSelectScreen(ModalScreen[int]):
    BINDINGS = [("escape", "cancel", "取消")]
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
            yield Static("选择一个 provider（↑↓ 移动，Enter 确认，Esc 退出）")
            if self._providers:
                yield OptionList(
                    *[
                        Option(f"{p.name}  ({p.model})", id=str(i))
                        for i, p in enumerate(self._providers)
                    ]
                )
            else:
                # 没有 provider 也要给一条出路：提示配置方法，Esc 可退出，
                # 不能把用户晾在一个空列表上（空面板会显得"卡死没反应"）。
                yield Static(
                    "尚未配置任何 provider。\n"
                    "请在 config.yaml 的 providers 段添加至少一项（含 name / model / api_key），\n"
                    "或设置对应环境变量后重新启动。按 Esc 退出。",
                    markup=False,
                )

    def on_mount(self) -> None:
        if self._providers:
            self.query_one(OptionList).focus()

    def action_cancel(self) -> None:
        # 与其他弹屏一致：主应用的 priority Esc 绑定会委派到这里。
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id is None:
            self.dismiss(None)
            return
        index = int(event.option_id)
        self.dismiss(index)
