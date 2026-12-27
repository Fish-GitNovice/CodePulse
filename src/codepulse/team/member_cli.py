"""--teammate 自治循环：独立进程，不启动 TUI。"""
from __future__ import annotations

import argparse
import asyncio
import logging
from dataclasses import asdict
from pathlib import Path
from time import monotonic

from ..agent.agent_tool import AgentTool, SubAgentHost
from ..agent import ToolPhase
from ..config import load_effective
from ..llm import new_provider, summary_provider_for
from ..permission import PermissionEngine
from ..hook import load_with_pending as load_hooks_with_pending
from ..subagent import load_catalog_with_pending
from ..task import Manager
from ..tool import new_default_registry
from .mailbox import atomic_json
from .manager import TeamManager
from .runtime import TeamRuntime


async def run(args):
    root = Path(args.project).resolve()
    # 与主程序同一套解析：项目没有自己的配置时继承 ~/.codepulse/config.yaml。
    cfg = load_effective(root)
    manager = TeamManager(root)
    team = manager.require(args.team)
    member = team.resolve(args.member)
    provider_cfg = (
        next((p for p in cfg.providers if p.name == member.provider_name and p.model == member.provider_model), None)
        if member.provider_model else None
    ) or next((p for p in cfg.providers if p.name == member.provider_name), None)
    if provider_cfg is None:
        raise ValueError(f"找不到队员的 provider：{member.provider_name}")
    from ..safe_paths import plain_child
    from ..worktree.manager import WORKTREE_DIRNAME
    cwd = root
    if member.worktree_path:
        relative = Path(member.worktree_path).relative_to(root)
        if relative.parent != Path(WORKTREE_DIRNAME):
            raise ValueError("队员 Worktree 目录无效")
        cwd = plain_child(root, relative)
        if not cwd.is_dir():
            raise ValueError("队员 Worktree 不存在")
    hook_engine, _ = load_hooks_with_pending(root)
    catalog, _ = load_catalog_with_pending(root)
    provider = new_provider(provider_cfg)
    summary_provider = summary_provider_for(provider_cfg)
    registry = new_default_registry(cwd)
    registry.sandbox.root_only = bool(member.worktree_path)
    # 与工具层共享同一沙箱实例：否则规则里的 additionalDirectories 只对引擎生效，
    # 工具层仍按项目根判定，受信任目录静默失效。
    parent = PermissionEngine(root, mode=member.permission_mode) if member.worktree_path else None
    engine = PermissionEngine(cwd, mode=member.permission_mode, sandbox=registry.sandbox, parent=parent)
    # Pane workers inherit explicit modes and persistent rules; interactive Ask
    # remains denied because this process has no lead TUI permission prompt.
    def _member_provider(model: str):
        switched = provider_cfg.for_subagent_model(model)
        return new_provider(switched) if switched is not None else None

    host = SubAgentHost(provider, registry, permission_engine=engine, cwd=str(cwd), hook_engine=hook_engine,
                        provider_factory=_member_provider, summary_provider=summary_provider)
    tool = AgentTool(catalog, Manager(), lambda: host)
    runtime = TeamRuntime(manager, tool)
    agent = runtime._make_agent(team, member)
    conv = runtime._conversation(member)
    progress = team.directory / "progress" / f"{member.agent_id}.json"
    mailbox = team.mailbox(member.name)
    pending = not bool(conv.messages())
    try:
        while True:
            messages = mailbox.read()
            if any(m.type == "shutdown_request" for m in messages):
                mailbox.ack([m.id for m in messages])
                break
            approvals = [m for m in messages if m.type == "plan_approval_response"]
            if member.plan_mode_required and not pending and not approvals:
                await asyncio.sleep(0.5)
                continue
            if approvals:
                member.plan_mode_required = not bool(approvals[-1].payload.get("approve", False))
                agent.apply_plan_requirement(member.plan_mode_required)
            if not messages:
                await asyncio.sleep(0.5)
                continue
            member.status = "planning" if member.plan_mode_required else "running"
            atomic_json(progress, asdict(member))
            events = asyncio.Queue()
            async def record_progress():
                # 内存里每个事件都更新，落盘节流到 2 秒一次：atomic_json 是
                # 临时文件 + fsync + replace，一个 30 工具调用的任务原本要写
                # 60–100 次；进度档案不需要事件级持久性，结束/异常路径会补
                # 最后一次（2026-11-19 性能审计）。
                last_flush = 0.0
                while True:
                    event = await events.get()
                    if event is None:
                        break
                    if event.tool and event.tool.phase is ToolPhase.END:
                        member.tool_count += 1
                        member.last_activity = event.tool.name
                    member.tokens += event.input_tokens + event.output_tokens
                    now = monotonic()
                    if now - last_flush >= 2.0:
                        last_flush = now
                        atomic_json(progress, asdict(member))
                atomic_json(progress, asdict(member))
            recorder = asyncio.create_task(record_progress())
            try:
                from ..tool import with_cwd
                with with_cwd(str(cwd)):
                    result = await agent.run_to_completion(conv, "处理团队邮箱中的指令。", events)
            finally:
                events.put_nowait(None)
                await recorder
            member.last_message = result
            member.status = "awaiting_approval" if member.plan_mode_required else "idle"
            atomic_json(progress, asdict(member))
            team.mailbox("lead").send(member.name, result,
                                      type="plan_approval_request" if member.plan_mode_required else "idle_notification",
                                      summary=member.status)
            pending = False
    except Exception as exc:
        member.status = "failed"
        member.last_message = str(exc)
        team.mailbox("lead").send(member.name, str(exc), type="idle_notification", summary="failed")
        raise
    finally:
        try:
            await hook_engine.drain_on_exit()
        finally:
            if team.directory.exists():
                try:
                    if member.status != "failed":
                        member.status = "stopped"
                        team.mailbox("lead").send(member.name, "Shutdown acknowledged", type="shutdown_response")
                    atomic_json(progress, asdict(member))
                except OSError:
                    pass
            for writer in runtime.writers.values():
                writer.close()
            from ..runtime_services import close_provider
            for client_provider in (summary_provider, provider):
                if client_provider is not None:
                    try:
                        await close_provider(client_provider)
                    except Exception:
                        logging.getLogger(__name__).debug("关闭队员模型客户端失败", exc_info=True)


def main(argv):
    parser = argparse.ArgumentParser(description="CodePulse team member")
    parser.add_argument("--teammate", action="store_true")
    parser.add_argument("--project", required=True)
    parser.add_argument("--team", required=True)
    parser.add_argument("--member", required=True)
    args = parser.parse_args(argv)
    from .. import userdirs
    from ..runtime_logging import configure_app_logging

    configure_app_logging("team-member.log", userdirs.path("logs"), handler_tag="_codepulse_team_member_log")
    asyncio.run(run(args))
