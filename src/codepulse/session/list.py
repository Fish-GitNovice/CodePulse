from dataclasses import dataclass
from pathlib import Path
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

def list_sessions(sessions_dir, **kwargs):
    root = Path(sessions_dir)
    cwd = root.parent.parent if root.name == "sessions" else root
    return [SessionInfo(m.session_id, m.title, m.updated_at, m.model, m.size_bytes, str(root / m.session_id), m.session_id) for m in _list(cwd, **kwargs) if (root / m.session_id / "conversation.jsonl").exists()]

__all__ = ["SessionMeta", "SessionInfo", "list_sessions"]
