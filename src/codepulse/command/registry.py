"""An explicit registry shared by dispatch, help, and completion."""
import threading

from .command import Command


class Registry:
    def __init__(self) -> None:
        self._by_name: dict[str, Command] = {}
        self._commands: dict[str, Command] = {}
        self._lock = threading.RLock()

    def register(self, command: Command) -> None:
        names = [name.lower() for name in (command.name, *command.aliases)]
        with self._lock:
            pending = set()
            for name in names:
                if not name or name.startswith("/") or any(c.isspace() for c in name):
                    raise ValueError(f"无效的命令名：{name!r}")
                if name in self._by_name or name in pending:
                    raise RuntimeError(f"命令名或别名冲突：/{name}")
                pending.add(name)
            # Validate the entire registration before mutating either index.
            self._by_name.update({name: command for name in names})
            self._commands[names[0]] = command

    def lookup(self, name: str) -> Command | None:
        with self._lock:
            return self._by_name.get(name.lower())

    def remove_if(self, predicate) -> list[str]:
        """按谓词批量摘除命令（含别名索引），返回被移除的主命令名。"""
        with self._lock:
            removed = [name for name, cmd in self._commands.items() if predicate(cmd)]
            for name in removed:
                command = self._commands.pop(name)
                for alias in (command.name, *command.aliases):
                    if self._by_name.get(alias.lower()) is command:
                        del self._by_name[alias.lower()]
            return removed

    def visible(self) -> list[Command]:
        with self._lock:
            return [cmd for _, cmd in sorted(self._commands.items()) if not cmd.hidden]

    def prefix_match(self, prefix: str) -> list[Command]:
        prefix = prefix.strip().removeprefix("/").lower()
        return [cmd for cmd in self.visible() if cmd.name.lower().startswith(prefix)]

    def help_text(self) -> str:
        commands = self.visible()
        width = max((len(cmd.name) for cmd in commands), default=0) + 1
        return "\n".join(f"{'/' + cmd.name:<{width}}  {cmd.description}" for cmd in commands)
