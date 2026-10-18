from datetime import timedelta
from pathlib import Path
from ..sessions import clean_expired_sessions
from .list import project_of

def clean_expired(sessions_dir, max_age=timedelta(days=30)):
    """清理过期会话；`sessions_dir` 必须是**当前客户端**的存储根。

    清理按当前客户端作用域执行（见 `sessions.clean_expired_sessions`），
    传另一端的根只会清到本端的目录。
    """
    root = Path(sessions_dir)
    days = max(0, int(max_age.total_seconds() / 86400)) if isinstance(max_age, timedelta) else int(max_age)
    return clean_expired_sessions(str(project_of(root)), max_age_days=days)

__all__ = ["clean_expired", "clean_expired_sessions"]
