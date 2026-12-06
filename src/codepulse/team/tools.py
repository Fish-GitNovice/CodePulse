"""团队工具与共享任务板；旧后台任务工具通过无 team 参数的路径保留。"""
from __future__ import annotations

import json
import uuid

from ..tool.base import Result
from ..agent.context import current_caller
from .manager import TeamContext, TeamManager, current_team

TEAM_ONLY_TOOLS = frozenset({"TaskCreate", "TaskUpdate"})
TEAM_ADMIN_TOOLS = frozenset({"TeamCreate", "TeamDelete", "SpawnTeammate", "ListTeams"})
COLLABORATION_TOOLS = frozenset({"TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "SendMessage"})


def obj(required=(), **props):
    return {"type": "object", "properties": {k: ({"type": "string"} if v is str else {"type": "boolean"} if v is bool else {"type": "array", "items": {"type": "string"}} if v is list else {"type": "object"}) for k, v in props.items()}, "required": list(required), "additionalProperties": False}


class TeamTool:
    is_system = False
    requires_permission = True
    read_only = False
    parameters = obj()
    name = ""
    description = ""

    def __init__(self, manager: TeamManager, fallback=None):
        self.manager = manager
        self.fallback = fallback

    def context(self, args) -> TeamContext:
        context = current_team.get()
        caller = current_caller()
        if not context and caller and caller[0].is_subagent:
            raise ValueError("普通子 Agent 不拥有团队身份，请交由 lead 调度")
        if context:
            if args.get("team") and args["team"] != context.team:
                raise ValueError("队员不能操作其他团队")
            return context
        name = args.get("team") or self.manager.active_team
        if not name:
            raise ValueError("请指定 team 或先创建团队")
        self.manager.require(name)
        return TeamContext(name)

    async def execute(self, args: str | dict) -> Result:
        try:
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("参数必须是 JSON 对象")
            for key in self.parameters["required"]:
                if key not in args:
                    raise ValueError(f"缺少参数：{key}")
            types = {"string": str, "boolean": bool, "array": list, "object": dict}
            for key, value in args.items():
                spec = self.parameters["properties"].get(key)
                if not spec or not isinstance(value, types[spec["type"]]):
                    raise ValueError(f"参数类型错误：{key}")
                if key in self.parameters["required"] and isinstance(value, str) and not value.strip():
                    raise ValueError(f"{key} 不能为空")
                if isinstance(value, list) and not all(isinstance(item, str) for item in value):
                    raise ValueError(f"{key} 必须是字符串数组")
            caller = current_caller()
            if self.name in TEAM_ADMIN_TOOLS and (current_team.get() or caller and caller[0].is_subagent):
                raise ValueError("团队管理只能由 lead 执行")
            value = await self.run(args)
            return value if isinstance(value, Result) else Result(json.dumps(value, ensure_ascii=False))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        except Exception as exc:
            return Result(str(exc), True, "team_error")


class TeamCreateTool(TeamTool):
    name = "TeamCreate"
    description = "创建持久化协作团队，返回 team 名称。backend 可选 in-process / tmux / iterm2。"
    parameters = obj(["name"], name=str, backend=str)

    async def run(self, args):
        return self.manager.create(args["name"], args.get("backend") or None).snapshot()


class TeamDeleteTool(TeamTool):
    name = "TeamDelete"
    description = "删除团队配置和邮箱。默认拒绝删除活跃团队；force=true 会停止成员。Worktree 保留供 review。"
    parameters = obj(["name"], name=str, force=bool)

    async def run(self, args):
        await self.manager.delete(args["name"], force=args.get("force", False))
        return {"deleted": args["name"]}


class ListTeamsTool(TeamTool):
    name = "ListTeams"
    description = "查看团队、队员状态、后台任务 ID 和 Worktree 分支。"
    read_only = True

    async def run(self, args):
        return [t.snapshot() for t in self.manager.list()]


class SpawnTeammateTool(TeamTool):
    name = "SpawnTeammate"
    description = "在团队中启动长期后台队员（未传 team 时默认当前活跃团队）。完成后保持上下文，可用 SendMessage 续派；在 Git 仓库根目录工作区可要求 Worktree 隔离或先提交计划。"
    parameters = obj(["name", "task"], team=str, name=str, task=str, subagent_type=str, model=str, isolation=str, plan_mode_required=bool)

    async def run(self, args):
        if self.manager.runtime is None:
            raise ValueError("团队执行环境尚未就绪")
        team_name = args.get("team") or self.manager.active_team
        if not team_name:
            raise ValueError("请指定 team 或先创建团队")
        payload = {
            **args,
            "team": team_name,
            "subagent_type": args.get("subagent_type") or "general-purpose",
            "model": args.get("model") or "inherit",
            "isolation": args.get("isolation") or "",
        }
        return await self.manager.runtime.spawn(**payload)


class SendMessageTool(TeamTool):
    name = "SendMessage"
    description = "给团队成员发消息：team、to（名字/ID/*）、message、summary；支持 shutdown_request、plan_approval_request 和 lead 的 plan_approval_response（payload.approve）。无 team 且使用 name 时兼容后台子 Agent 续派。"
    parameters = obj(["message"], team=str, to=str, name=str, message=str, summary=str, type=str, payload=dict)

    async def run(self, args):
        if not current_team.get() and not args.get("team") and not args.get("to") and self.fallback:
            return await self.fallback.execute({"name": args.get("name", ""), "message": args["message"]})
        ctx = self.context(args)
        if not str(args.get("to") or "").strip():
            raise ValueError("团队消息需要 to")
        recipients = await self.manager.send(
            ctx.team, ctx.member, args["to"], args["message"],
            summary=args.get("summary") or args["message"][:80],
            type=args.get("type") or "text",
            payload=args.get("payload"),
        )
        return {"delivered_to": recipients}


class TaskCreateTool(TeamTool):
    name = "TaskCreate"
    description = "创建团队共享任务：title、description、assignee、blocked_by（依赖任务 ID）。"
    parameters = obj(["title"], team=str, title=str, description=str, assignee=str, blocked_by=list)

    async def run(self, args):
        ctx = self.context(args)
        if args.get("assignee"):
            self.manager.require(ctx.team).resolve(args["assignee"])
        def mutate(rows):
            deps = args.get("blocked_by", [])
            if any(dep not in {r["id"] for r in rows} for dep in deps):
                raise ValueError("依赖任务不存在")
            row = {"id": "task_" + uuid.uuid4().hex[:8], "title": args["title"], "description": args.get("description", ""), "assignee": args.get("assignee", ""), "status": "pending", "blocked_by": list(dict.fromkeys(deps))}
            rows.append(row)
            return row
        return self.manager.update_tasks(ctx.team, mutate)


class TaskListTool(TeamTool):
    name = "TaskList"
    description = "列出团队共享任务；无 team、无团队上下文时列出旧后台任务。"
    parameters = obj(team=str)
    read_only = True

    async def run(self, args):
        if not args.get("team") and not current_team.get() and self.fallback:
            return await self.fallback.execute({})
        return self.manager.tasks(self.context(args).team)


class TaskGetTool(TeamTool):
    name = "TaskGet"
    description = "查询 task_id。指定 team 查共享任务，不指定 team 时查旧后台任务。"
    parameters = obj(["task_id"], team=str, task_id=str)
    read_only = True

    async def run(self, args):
        if not args.get("team") and not current_team.get() and self.fallback:
            return await self.fallback.execute({"task_id": args["task_id"]})
        row = next((r for r in self.manager.tasks(self.context(args).team) if r["id"] == args["task_id"]), None)
        if row is None:
            raise ValueError("任务不存在")
        return row


class TaskUpdateTool(TeamTool):
    name = "TaskUpdate"
    description = "更新团队任务 status（pending/in_progress/completed）、assignee、add_blocked_by、add_blocks；未完成依赖会阻止启动。"
    parameters = obj(["task_id"], team=str, task_id=str, status=str, assignee=str, add_blocked_by=list, add_blocks=list)

    async def run(self, args):
        ctx = self.context(args)
        if args.get("assignee"):
            self.manager.require(ctx.team).resolve(args["assignee"])
        def mutate(rows):
            by_id = {r["id"]: r for r in rows}
            row = by_id.get(args["task_id"])
            if row is None:
                raise ValueError("任务不存在")
            for dep in args.get("add_blocked_by", []):
                if dep not in by_id:
                    raise ValueError("依赖任务不存在")
                row["blocked_by"] = list(dict.fromkeys([*row["blocked_by"], dep]))
            for target in args.get("add_blocks", []):
                if target not in by_id:
                    raise ValueError("目标任务不存在")
                by_id[target]["blocked_by"] = list(dict.fromkeys([*by_id[target]["blocked_by"], row["id"]]))
            state: dict[str, int] = {}

            def visit(key: str) -> None:
                cur = state.get(key, 0)
                if cur == 1:
                    raise ValueError("任务依赖不能构成环")
                if cur == 2:
                    return
                state[key] = 1
                for dep in by_id[key]["blocked_by"]:
                    visit(dep)
                state[key] = 2

            for key in by_id:
                visit(key)
            if "status" in args:
                status = args["status"]
                if status not in {"pending", "in_progress", "completed"}:
                    raise ValueError("无效的任务状态")
                if status in {"in_progress", "completed"} and any(by_id[d]["status"] != "completed" for d in row["blocked_by"]):
                    raise ValueError("依赖任务尚未完成")
                row["status"] = status
            if "assignee" in args:
                row["assignee"] = args["assignee"]
            return row
        return self.manager.update_tasks(ctx.team, mutate)
