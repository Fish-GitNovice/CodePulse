"""Inline completion state; key routing remains in the input widget."""
from dataclasses import dataclass, field

from rich.text import Text

from ..capability import CAPABILITY_ORDER, normalize_capability
from ..command import Command, Registry

MAX_ROWS = 8


@dataclass
class CapabilityMenu:
    """性能挡位的行内选择器状态：开关 + 高亮项。

    与补全菜单同属"输入框内的键盘弹层"：按键路由留在输入组件，这里只管状态。
    纯键盘——↑/↓ 移动、数字直选、Enter 确认、Esc 取消，不依赖任何鼠标点击。
    """

    cursor: int = 0
    active: bool = False

    def open(self, current: str) -> None:
        self.cursor = CAPABILITY_ORDER.index(normalize_capability(current))
        self.active = True

    def hide(self) -> None:
        self.active = False

    def move(self, step: int) -> None:
        self.cursor = (self.cursor + step) % len(CAPABILITY_ORDER)

    def select(self, index: int) -> None:
        self.cursor = max(0, min(index, len(CAPABILITY_ORDER) - 1))

    def selected(self) -> str:
        return CAPABILITY_ORDER[self.cursor]


@dataclass
class CompletionMenu:
    items: list[Command] = field(default_factory=list)
    cursor: int = 0
    offset: int = 0
    active: bool = False

    def update(self, text: str, registry: Registry) -> None:
        if not text.startswith("/") or "\n" in text or any(c.isspace() for c in text):
            self.hide()
            return
        items = registry.prefix_match(text)
        if items != self.items:
            self.cursor = self.offset = 0
        self.items, self.active = items, True

    def hide(self) -> None:
        self.active = False

    def move(self, step: int) -> None:
        if self.items:
            self.cursor = (self.cursor + step) % len(self.items)
            self.offset = min(self.offset, self.cursor)
            if self.cursor >= self.offset + MAX_ROWS:
                self.offset = self.cursor - MAX_ROWS + 1

    def selected(self) -> Command | None:
        return self.items[self.cursor] if self.items else None

    def render(self, width: int) -> Text:
        result = Text()
        if not self.items:
            return Text("  无匹配命令", style="dim")
        column = max(len(cmd.name) for cmd in self.items) + 1
        for index in range(self.offset, min(len(self.items), self.offset + MAX_ROWS)):
            cmd = self.items[index]
            row = Text(f"{'›' if index == self.cursor else ' '} {'/' + cmd.name:<{column}}  {cmd.description}",
                       style="bold cyan" if index == self.cursor else "dim")
            row.truncate(max(1, width), overflow="ellipsis")
            if result:
                result.append("\n")
            result.append_text(row)
        return result
