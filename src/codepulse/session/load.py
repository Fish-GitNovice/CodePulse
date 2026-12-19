from pathlib import Path
from ..llm import Message
from ..mutations import win_long_path
from ..sessions import _load_jsonl, load_session as _load_legacy, rebuild_from_session
from .list import project_of


def load_session(session_dir: str | Path, session_id: str | None = None) -> list[Message]:
    path = Path(session_dir)
    if win_long_path(path).is_dir() and win_long_path(path / "conversation.jsonl").exists():
        return _load_jsonl(path / "conversation.jsonl", path.name)[1].messages()
    if session_id is None:
        session_id = path.name
    return _load_legacy(str(project_of(path)), session_id)[1].messages()

__all__ = ["load_session", "rebuild_from_session"]
