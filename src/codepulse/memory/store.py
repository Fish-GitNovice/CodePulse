"""Small store facade retained for callers using the split modules."""
from __future__ import annotations

from pathlib import Path

from .manager import MemoryManager, parse_frontmatter


class Store:
    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory).resolve()

    def ensure_dir(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)

    def load_index(self) -> str:
        try:
            return (self.directory / "MEMORY.md").read_text(encoding="utf-8")
        except OSError:
            return ""

    def apply(self, actions):
        # Use a temporary manager rooted at the parent and route the requested
        # scope to this store's directory for compatibility with old tests.
        from dataclasses import asdict
        normalized = []
        for action in actions:
            item = asdict(action) if not isinstance(action, dict) else dict(action)
            item["level"] = "project"
            if item.get("type") in {"user", "feedback", "user_preference", "correction_feedback"}:
                item["type"] = "project_knowledge"
            normalized.append(item)
        manager = MemoryManager(self.directory.parent.parent if self.directory.name == "memory" else self.directory.parent, user_dir=self.directory)
        manager.project_dir = self.directory
        manager.user_dir = self.directory / ".unused-user"
        return manager.apply(normalized)


__all__ = ["Store", "parse_frontmatter"]
