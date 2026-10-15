"""Inline completion state; key routing remains in the input widget."""
from dataclasses import dataclass, field

from rich.text import Text

from ..command import Command, Registry

MAX_ROWS = 8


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
