from dataclasses import dataclass
from pathlib import Path
from typing import Any
from ..mutations import win_long_path
from ..sessions import SessionMeta, list_sessions as _list

@dataclass(frozen=True)
class SessionInfo:
    id: str
    title: str
    modified_at: float
    model: str
    size: int
    dir: str
    session_id: str = ""


def project_of(sessions_root: Path) -> Path:
    """会话存储根 → 工程根。

    根现在可能是 `<项目>/.codepulse/sessions`（终端）或
    `<项目>/.codepulse/sessions/desktop`（桌面端），按名字判断层数会算错，
    所以往上找 `.codepulse` 再取它的父目录。
    """
    for parent in Path(sessions_root).parents:
        if parent.name == ".codepulse":
            return parent.parent
    return Path(sessions_root)


def list_sessions(sessions_dir: str | Path, **kwargs: Any) -> list[SessionInfo]:
    """列出会话；`sessions_dir` 必须是**当前客户端**的存储根（见 `cleanup.clean_expired`）。"""
    root = Path(sessions_dir)
    return [SessionInfo(m.session_id, m.title, m.updated_at, m.model, m.size_bytes, str(root / m.session_id), m.session_id) for m in _list(str(project_of(root)), **kwargs) if win_long_path(root / m.session_id / "conversation.jsonl").exists()]

__all__ = ["SessionInfo", "SessionMeta", "list_sessions", "project_of"]
