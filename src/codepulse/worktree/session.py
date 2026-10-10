"""Worktree 会话状态的持久化。

进入 Worktree 时记录「进来之前在哪」——原 cwd、原分支、原 HEAD。退出时靠它切回去。
这份状态必须落盘：CodePulse 进程意外退出后，下次启动才能知道还有没结束的 Worktree
会话，而不是让用户自己去猜。

退出时必须把它写成 `null`（而不是删文件）：留着旧记录会让下次启动误以为会话还在，
去切一个已经退出、甚至已被删除的目录。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class WorktreeSession:
    original_cwd: str
    worktree_path: str
    worktree_name: str
    original_branch: str
    original_head_commit: str
    session_id: str
    hook_based: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, raw: str) -> "WorktreeSession":
        return cls(**json.loads(raw))


def load_session(path: Path) -> WorktreeSession | None:
    """读会话文件；不存在、内容为空或为 null 都返回 None。

    JSON 本身损坏时抛 ValueError，由调用方决定是警告清空还是向上抛。
    """
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if not raw or raw == "null":
        return None
    try:
        return WorktreeSession.from_json(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Worktree 会话文件损坏：{exc}") from exc


def save_session(path: Path, session: WorktreeSession | None) -> None:
    """原子写：先写同目录临时文件再替换，避免写一半留下坏 JSON。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "null" if session is None else session.to_json()
    temporary = target.with_name(target.name + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def clear_session(path: Path) -> None:
    save_session(path, None)


__all__ = ["WorktreeSession", "clear_session", "load_session", "save_session"]
