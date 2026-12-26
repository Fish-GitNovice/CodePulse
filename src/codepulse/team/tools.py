"""团队工具与共享任务板；旧后台任务工具通过无 team 参数的路径保留。"""
from __future__ import annotations

import json
import uuid

from ..tool.base import Result, limit_result
from ..agent.context import current_caller
from .manager import Team, TeamContext, TeamManager, current_team

TEAM_ONLY_TOOLS = frozenset({"TaskCreate", "TaskUpdate"})
TEAM_ADMIN_TOOLS = frozenset({"TeamCreate", "TeamDelete", "SpawnTeammate", "ListTeams"})
COLLABORATION_TOOLS = frozenset({"TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "SendMessage"})


def obj(required=(), **props):
    properties = {}
    for k, spec in props.items():
        if isinstance(spec, dict):
            properties[k] = dict(spec)
        elif spec is str:
            properties[k] = {"type": "string"}
        elif spec is bool:
            properties[k] = {"type": "boolean"}
        elif spec is list:
            properties[k] = {"type": "array", "items": {"type": "string"}}
        else:
            properties[k] = {"type": "object"}
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _prop(kind: str, description: str, *, enum: list[str] | None = None) -> dict:
    spec: dict = {"type": kind, "description": description}
    if kind == "array":
        spec["items"] = {"type": "string"}
    if enum is not None:
        spec["enum"] = list(enum)
    return spec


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
                if "enum" in spec and value not in spec["enum"]:
                    raise ValueError(f"参数 {key} 不在允许选项中：{', '.join(map(str, spec['enum']))}")
                if key in self.parameters["required"] and isinstance(value, str) and not value.strip():
                    raise ValueError(f"{key} 不能为空")
                if isinstance(value, list) and not all(isinstance(item, str) for item in value):
                    raise ValueError(f"{key} 必须是字符串数组")
            caller = current_caller()
            if self.name in TEAM_ADMIN_TOOLS and (current_team.get() or caller and caller[0].is_subagent):
                raise ValueError("团队管理只能由 lead 执行")
            value = await self.run(args)
            result = value if isinstance(value, Result) else Result(json.dumps(value, ensure_ascii=False))
            return await limit_result(result)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        except Exception as exc:
            return Result(str(exc), True, "team_error")


class TeamCreateTool(TeamTool):
    name = "TeamCreate"
    description = "创建持久化协作团队，返回 team 名称。推荐使用默认 in-process 后端（保留 MCP/Skills/审批能力）。"
    parameters = obj(
        ["name"],
        name=_prop("string", "团队名称（字母/数字/短横线）"),
        backend=_prop("string", "运行后端；默认推荐 in-process（tmux/iterm2 独立窗格不继承 MCP 与交互审批）", enum=["", "in-process", "tmux", "iterm2"]),
    )

    async def run(self, args):
        return self.manager.create(args["name"], args.get("backend") or None).snapshot()


class TeamDeleteTool(TeamTool):
    name = "TeamDelete"
    description = "删除团队配置和邮箱。默认拒绝删除活跃团队；force=true 会停止成员。Worktree 保留供 review。"
    parameters = obj(
        ["name"],
        name=_prop("string", "要删除的团队名称"),
        force=_prop("boolean", "为 true 时强制停止活跃成员并删除团队"),
    )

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
    parameters = obj(
        ["name", "task"],
        team=_prop("string", "目标团队名称（省略时使用当前活跃团队）"),
        name=_prop("string", "队员名称，在团队内唯一"),
        task=_prop("string", "分配给该队员的自包含任务指令"),
        subagent_type=_prop("string", "子 Agent 角色名（默认 general-purpose）"),
        model=_prop("string", "模型覆盖（默认 inherit 沿用主模型）"),
        isolation=_prop("string", "工作区隔离策略：留空共享工作区，worktree 使用独立 Git Worktree", enum=["", "worktree"]),
        plan_mode_required=_prop("boolean", "为 true 时队员必须先提交计划并获 lead 批准后再实施"),
    )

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
    description = "给团队成员发消息或给后台子 Agent 续派任务。可用 scope='team' 或 scope='subagent' 显式区分两者（默认 auto 自动判断）。"
    parameters = obj(
        ["message"],
        scope=_prop("string", "路由作用域：auto（默认自动判断）、team（团队邮箱）或 subagent（后台子 Agent 续派）", enum=["auto", "team", "subagent"]),
        team=_prop("string", "目标团队名称（scope=team 或 auto 团队路由时使用）"),
        to=_prop("string", "团队收件人名字、member_id 或 '*' 广播"),
        name=_prop("string", "后台子 Agent 名称（scope=subagent 或无 team/to 回退时使用）"),
        message=_prop("string", "消息正文或续派指令"),
        summary=_prop("string", "可选：团队消息摘要（用于通知预览）"),
        type=_prop("string", "团队消息类型（默认 text）", enum=["text", "shutdown_request", "plan_approval_request", "plan_approval_response"]),
        payload=_prop("object", "可选：结构化附加数据（如 plan_approval_response 的 {approve: true/false}）"),
    )

    async def run(self, args):
        scope = args.get("scope") or "auto"
        if scope == "subagent" or (scope == "auto" and not current_team.get() and not args.get("team") and not args.get("to") and self.fallback):
            if not self.fallback:
                raise ValueError("当前上下文不支持后台子 Agent 续派")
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


def _check_task_owner(team: Team, ctx: TeamContext, row: dict, assignee: str | None = None) -> None:
    actor = team.resolve(ctx.member)
    owner = row.get("assignee")
    if assignee:
        team.resolve(assignee)
    if actor.name == "lead":
        return
    if owner and team.resolve(owner) is not actor:
        raise ValueError("队员只能修改自己的任务，其他成员的任务请由负责人调整")
    if assignee and team.resolve(assignee) is not actor:
        raise ValueError("队员只能领取自己的任务，转派请由负责人操作")


class TaskCreateTool(TeamTool):
    name = "TaskCreate"
    description = "创建团队共享任务：title、description、assignee、blocked_by（依赖任务 ID）。"
    parameters = obj(
        ["title"],
        team=_prop("string", "团队名称（省略时使用当前活跃团队）"),
        title=_prop("string", "任务标题"),
        description=_prop("string", "任务详细说明"),
        assignee=_prop("string", "指派的队员名称"),
        blocked_by=_prop("array", "前置依赖任务 ID 列表"),
    )

    async def run(self, args):
        ctx = self.context(args)
        team = self.manager.require(ctx.team)
        def mutate(rows):
            _check_task_owner(team, ctx, {}, args.get("assignee"))
            deps = args.get("blocked_by", [])
            row = {"id": "task_" + uuid.uuid4().hex[:8], "title": args["title"], "description": args.get("description", ""), "assignee": args.get("assignee", ""), "status": "pending", "blocked_by": list(dict.fromkeys(deps))}
            rows.append(row)
            return row
        return self.manager.update_tasks(ctx.team, mutate)


class TaskListTool(TeamTool):
    name = "TaskList"
    description = "列出团队共享任务板或当前会话的后台子 Agent 任务（可用 scope='team'/'subagent' 明确指定，默认 auto）。"
    parameters = obj(
        team=_prop("string", "团队名称（指定后查询团队任务板）"),
        scope=_prop("string", "查询作用域：auto（默认）、team（团队任务板）或 subagent（后台子 Agent 列表）", enum=["auto", "team", "subagent"]),
    )
    read_only = True

    async def run(self, args):
        scope = args.get("scope") or "auto"
        if scope == "subagent" or (scope == "auto" and not args.get("team") and not current_team.get() and self.fallback):
            if not self.fallback:
                raise ValueError("当前上下文无后台子 Agent 任务列表")
            return await self.fallback.execute({})
        return self.manager.tasks(self.context(args).team)


class TaskGetTool(TeamTool):
    name = "TaskGet"
    description = "查询 task_id 详情；可用 scope='team'/'subagent' 明确指定查团队任务板还是后台子 Agent。"
    parameters = obj(
        ["task_id"],
        team=_prop("string", "团队名称（查询团队任务时使用）"),
        task_id=_prop("string", "要查询的任务 ID"),
        scope=_prop("string", "查询作用域：auto（默认）、team 或 subagent", enum=["auto", "team", "subagent"]),
    )
    read_only = True

    async def run(self, args):
        scope = args.get("scope") or "auto"
        if scope == "subagent" or (scope == "auto" and not args.get("team") and not current_team.get() and self.fallback):
            if not self.fallback:
                raise ValueError("当前上下文无后台子 Agent 任务详情")
            return await self.fallback.execute({"task_id": args["task_id"]})
        row = next((r for r in self.manager.tasks(self.context(args).team) if r["id"] == args["task_id"]), None)
        if row is None:
            raise ValueError("任务不存在")
        return row


class TaskUpdateTool(TeamTool):
    name = "TaskUpdate"
    description = "更新团队任务 status（pending/in_progress/completed）、assignee、add_blocked_by、add_blocks。队员可认领未分配任务、更新自己的任务。转派由负责人操作。未完成依赖会阻止启动。"
    parameters = obj(
        ["task_id"],
        team=_prop("string", "团队名称（省略时使用当前活跃团队）"),
        task_id=_prop("string", "要更新的任务 ID"),
        status=_prop("string", "新任务状态", enum=["pending", "in_progress", "completed"]),
        assignee=_prop("string", "新的负责队员名称"),
        add_blocked_by=_prop("array", "追加前置依赖任务 ID"),
        add_blocks=_prop("array", "追加被本任务阻塞的下游任务 ID"),
    )

    async def run(self, args):
        ctx = self.context(args)
        team = self.manager.require(ctx.team)
        def mutate(rows):
            by_id = {r["id"]: r for r in rows}
            row = by_id.get(args["task_id"])
            if row is None:
                raise ValueError("任务不存在")
            _check_task_owner(team, ctx, row, args.get("assignee"))
            row["blocked_by"] = list(dict.fromkeys([*row["blocked_by"], *args.get("add_blocked_by", [])]))
            for target in args.get("add_blocks", []):
                if target not in by_id:
                    raise ValueError("目标任务不存在")
                _check_task_owner(team, ctx, by_id[target])
                by_id[target]["blocked_by"] = list(dict.fromkeys([*by_id[target]["blocked_by"], row["id"]]))
            if "status" in args:
                row["status"] = args["status"]
            if "assignee" in args:
                row["assignee"] = args["assignee"]
            actor = team.resolve(ctx.member)
            if actor.name != "lead" and not row.get("assignee") and row["status"] != "pending":
                row["assignee"] = actor.name
            return row
        return self.manager.update_tasks(ctx.team, mutate)
