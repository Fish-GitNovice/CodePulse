"""项目内团队配置与共享任务板，运行句柄交由 Runtime 持有。"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .backend import BackendType, detect_backend
from .mailbox import FileMailbox, atomic_json, file_lock


def sanitize_team_name(name: str) -> str:
    name = re.sub(r"[^\w-]+", "-", name.strip(), flags=re.UNICODE).strip("-_")[:64]
    if not name:
        raise ValueError("团队名称不能为空")
    if name.lower() in {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}:
        name = "team-" + name
    return name


@dataclass(frozen=True)
class TeamContext:
    team: str
    member: str = "lead"


current_team: ContextVar[TeamContext | None] = ContextVar("codepulse_team", default=None)


@dataclass
class Member:
    name: str
    agent_id: str = field(default_factory=lambda: "member_" + uuid.uuid4().hex[:12])
    agent_type: str = ""
    model: str = "inherit"
    provider_name: str = ""
    provider_model: str = ""
    permission_mode: str = "default"
    status: str = "idle"
    task_id: str = ""
    worktree_path: str = ""
    branch: str = ""
    backend_type: str = "in-process"
    pane_id: str = ""
    session_id: str = ""
    plan_mode_required: bool = False
    last_message: str = ""
    tool_count: int = 0
    tokens: int = 0
    last_activity: str = ""

    @property
    def active(self) -> bool:
        return self.status in {"running", "planning"}


@dataclass
class Team:
    name: str
    directory: Path
    backend: str = "in-process"
    created_at: float = field(default_factory=time.time)
    members: dict[str, Member] = field(default_factory=dict)

    def resolve(self, name: str) -> Member:
        member = self.members.get(name) or next((m for m in self.members.values() if m.agent_id == name), None)
        if member is None:
            raise ValueError(f"团队 {self.name} 没有成员 {name}")
        return member

    def mailbox(self, name: str) -> FileMailbox:
        return FileMailbox(self.directory, self.resolve(name).agent_id)

    def snapshot(self) -> dict:
        return {"name": self.name, "backend": self.backend, "created_at": self.created_at,
                "members": [asdict(m) for m in self.members.values()]}

    def save(self) -> None:
        with file_lock(self.directory / "config.lock"):
            atomic_json(self.directory / "config.json", self.snapshot())


class TeamManager:
    def __init__(self, work_dir: str | Path, *, storage_dir: str | Path | None = None) -> None:
        self.work_dir = Path(work_dir).resolve()
        self.root = Path(storage_dir).resolve() if storage_dir else self.work_dir / ".codepulse" / "teams"
        self.teams: dict[str, Team] = {}
        self._lock = threading.RLock()
        self.runtime = None
        self.active_team = ""
        if self.root.exists():
            for path in sorted(self.root.glob("*/config.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if sanitize_team_name(data["name"]) != path.parent.name:
                        continue
                    team = Team(data["name"], path.parent, data["backend"], data["created_at"])
                    for item in data["members"]:
                        member = Member(**item)
                        # In-process workers cannot survive a parent process restart.
                        if member.name != "lead" and member.backend_type == "in-process" and member.active:
                            member.status = "idle"
                        team.members[member.name] = member
                    team.resolve("lead")
                    self.teams[team.name] = team
                except (ValueError, KeyError, TypeError, OSError):
                    continue

    def get(self, name: str) -> Team | None:
        with self._lock:
            team = self.teams.get(name)
            if team:
                self._refresh(team)
            return team

    def require(self, name: str) -> Team:
        team = self.get(name)
        if team is None:
            raise ValueError(f"找不到团队：{name}")
        return team

    def list(self) -> list[Team]:
        with self._lock:
            teams = list(self.teams.values())
            for team in teams:
                self._refresh(team)
            return teams

    def set_member(self, team: Team, name: str, member: Member) -> None:
        with self._lock:
            team.members[name] = member

    def pop_member(self, team: Team, name: str) -> Member | None:
        with self._lock:
            return team.members.pop(name, None)

    def _refresh(self, team: Team) -> None:
        # Pane managers keep their own objects, but new peers are registered by
        # the lead after the pane starts. Merge only missing roster entries so
        # refreshing never overwrites this process's current execution state.
        with self._lock:
            stamps = getattr(team, "_file_stamps", None)
            if stamps is None:
                stamps = {}
                setattr(team, "_file_stamps", stamps)
            cfg_path = team.directory / "config.json"
            try:
                cfg_mtime = cfg_path.stat().st_mtime_ns
                if stamps.get("config") != cfg_mtime:
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    for item in data["members"]:
                        if item["name"] not in team.members:
                            team.members[item["name"]] = Member(**item)
                    stamps["config"] = cfg_mtime
            except (ValueError, KeyError, TypeError, OSError):
                pass
            members = list(team.members.values())
        for member in members:
            if member.backend_type != "in-process" and member.name != "lead":
                path = team.directory / "progress" / f"{member.agent_id}.json"
                try:
                    mtime = path.stat().st_mtime_ns
                except OSError:
                    continue
                if stamps.get(member.agent_id) == mtime:
                    continue
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    for key in ("status", "last_message", "plan_mode_required", "tool_count", "tokens", "last_activity"):
                        if key in value:
                            setattr(member, key, value[key])
                    stamps[member.agent_id] = mtime
                except (ValueError, KeyError, OSError):
                    pass

    def create(self, name: str, backend: str | None = None) -> Team:
        base = sanitize_team_name(name)
        backend = str(BackendType(backend)) if backend else str(detect_backend())
        with file_lock(self.root / ".manager.lock"):
            slug = base
            suffix = 2
            while (self.root / slug).exists():
                tag = f"-{suffix}"
                slug = f"{base[:64 - len(tag)]}{tag}"
                suffix += 1
            directory = self.root / slug
            team = Team(slug, directory, backend)
            team.members["lead"] = Member("lead", backend_type=backend)
            team.save()
        with self._lock:
            self.teams[team.name] = team
            self.active_team = team.name
        return team

    async def delete(self, name: str, *, force: bool = False) -> None:
        with self._lock:
            team = self.require(name)
            members = list(team.members.values())
        if any(m.active for m in members if m.name != "lead") and not force:
            raise ValueError("团队还有活跃成员，请先 shutdown 或使用 force")
        if self.runtime:
            await self.runtime.stop_team(team)
        # Config directories are direct children of this manager's storage root.
        target = team.directory.resolve()
        if target.parent != self.root.resolve():
            raise ValueError("团队目录超出存储范围")
        shutil.rmtree(target)
        with self._lock:
            self.teams.pop(name, None)
            if self.active_team == name:
                self.active_team = next(iter(self.teams), "")

    async def send(self, team_name: str, sender: str, to: str, text: str, *, summary: str = "", type: str = "text", payload: dict | None = None) -> list[str]:
        team = self.require(team_name)
        sender = team.resolve(sender).name
        if type not in {"text", "shutdown_request", "shutdown_response", "plan_approval_request", "plan_approval_response"}:
            raise ValueError("未知消息类型")
        if type == "plan_approval_response" and sender != "lead":
            raise ValueError("只有 lead 可以审批计划")
        if type == "plan_approval_response" and not isinstance((payload or {}).get("approve"), bool):
            raise ValueError("计划回复必须包含布尔字段 payload.approve")
        if type == "shutdown_request" and sender != "lead":
            raise ValueError("只有 lead 可以关闭队员")
        with self._lock:
            recipients = [m for m in team.members.values() if m.name != sender] if to == "*" else [team.resolve(to)]
        for member in recipients:
            if type == "plan_approval_request" and (sender == "lead" or member.name != "lead"):
                raise ValueError("计划请求只能由队员发送给 lead")
            if member.name == "lead" and type in {"shutdown_request", "plan_approval_response"}:
                raise ValueError("该消息只能发送给队员")
            if member.name != "lead" and member.status == "stopped":
                raise ValueError("队员已经终止，请重新创建队员")
            if type == "plan_approval_response" and (not member.plan_mode_required or member.active):
                raise ValueError("队员没有已完成且待审批的计划")
            if self.runtime and member.name != "lead" and type != "shutdown_request":
                self.runtime.validate_wake(member, type)
        for member in recipients:
            team.mailbox(member.name).send(sender, text, summary=summary, type=type, payload=payload)
            if self.runtime and member.name != "lead":
                await self.runtime.wake(team, member, type, payload or {})
        return [m.name for m in recipients]

    def _drain_team(self, team: Team, member: str = "lead") -> list[str]:
        exclude = ("shutdown_request",) if member != "lead" else ()
        messages = team.mailbox(member).receive(exclude_types=exclude)
        if not messages:
            return []
        # JSON envelope avoids unescaped XML attributes from user content.
        return ["<team-notification>\n" + json.dumps({"team": team.name, "messages": [m.to_dict() for m in messages]}, ensure_ascii=False) + "\n</team-notification>"]

    def drain(self, name: str, member: str = "lead") -> list[str]:
        return self._drain_team(self.require(name), member)

    def drain_leads(self) -> list[str]:
        return [text for team in self.list() for text in self._drain_team(team)]

    def tasks(self, team_name: str) -> list[dict]:
        path = self.require(team_name).directory / "tasks.json"
        with file_lock(path.with_suffix(".lock")):
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def update_tasks(self, team_name: str, mutate):
        path = self.require(team_name).directory / "tasks.json"
        with file_lock(path.with_suffix(".lock")):
            rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            result = mutate(rows)
            atomic_json(path, rows)
            return result
