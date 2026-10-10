from pathlib import Path

from ..memory.instructions import load_instructions


class Loader:
    def __init__(self, project_root: str | Path, user_home: str | Path | None = None, max_depth: int = 5) -> None:
        self.project_root = Path(project_root).resolve()
        self.user_home = Path(user_home).resolve() if user_home is not None else Path.home()
        self.max_depth = max_depth

    def load(self) -> str:
        # The shared loader has the same security and ordering rules. Its depth
        # constant is deliberately fixed by the public API contract.
        return load_instructions(self.project_root, user_dir=self.user_home / ".codepulse", max_depth=self.max_depth)
