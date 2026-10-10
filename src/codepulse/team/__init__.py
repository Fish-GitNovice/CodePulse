"""：长期协作团队、文件邮箱和共享任务板。"""
from .backend import BackendType, detect_backend
from .manager import Member, Team, TeamManager, sanitize_team_name
from .mailbox import FileMailbox, MailMessage

__all__ = ["BackendType", "FileMailbox", "MailMessage", "Member", "Team", "TeamManager", "detect_backend", "sanitize_team_name"]
