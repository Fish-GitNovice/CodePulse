from datetime import timedelta
from pathlib import Path
from ..sessions import clean_expired_sessions

def clean_expired(sessions_dir, max_age=timedelta(days=30)):
    root = Path(sessions_dir)
    cwd = root.parent.parent if root.name == "sessions" else root
    days = max(0, int(max_age.total_seconds() / 86400)) if isinstance(max_age, timedelta) else int(max_age)
    return clean_expired_sessions(cwd, max_age_days=days)

__all__ = ["clean_expired", "clean_expired_sessions"]
