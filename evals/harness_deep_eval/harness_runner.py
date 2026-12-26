"""Real unmodified CodePulse Agent Harness executor in strictly isolated TemporaryDirectory workspaces.

Executes real `codepulse.agent.Agent.run(...)` with GLM-5.3-Flash, preserving:
  - Raw inputs (all user turns + steering/interrupt events)
  - Full execution trace (every iteration, tool call, result, plan update, compaction, notice)
  - Actual tool returns (structured payloads)
  - Final answer & all assistant turns
  - Actual ground-truth result (disk files, .eval_state, PlanStore, ExecutionJournal, TeamManager, pytest)

ZERO modifications to `src/codepulse/`.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from contextlib import aclosing
from pathlib import Path
from typing import Any

from codepulse.agent import Agent, PlanMode, ToolPhase
from codepulse.agent.agent_tool import AgentTool, SubAgentHost
from codepulse.compact import new_session_runtime
from codepulse.compact.manager import _validate_tool_pairs
from codepulse.conversation import Conversation
from codepulse.execution import ExecutionJournal
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import StreamEnd
from codepulse.permission import PermissionEngine
from codepulse.subagent import load_catalog
from codepulse.task import Manager as TaskManager
from codepulse.team.manager import TeamManager
from codepulse.team.tools import (
    ListTeamsTool,
    SendMessageTool,
    SpawnTeammateTool,
    TaskCreateTool,
    TaskGetTool as TeamTaskGetTool,
    TaskListTool as TeamTaskListTool,
    TaskUpdateTool,
    TeamCreateTool,
    TeamDeleteTool,
)
from codepulse.task.tools import TaskGetTool, TaskListTool, TaskStopTool
from codepulse.tool import Registry, new_default_registry

from .config import build_background_provider, build_target_provider
from .custom_tools import read_all_eval_state, register_scenario_tools


class MeteredProvider:
    """Zero-invasion telemetry wrapper recording exact requests, tokens, reasoning tokens, and latency."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.reasoning_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        self.ttft_ms_list: list[float] = []
        self.req_ms_list: list[float] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.provider, name)

    async def stream(self, request: Any, **kwargs: Any):
        self.requests += 1
        t0 = time.monotonic()
        first_seen = False
        accounted = False
        async with aclosing(self.provider.stream(request, **kwargs)) as events:
            async for ev in events:
                if not first_seen and not isinstance(ev, StreamEnd):
                    first_seen = True
                    self.ttft_ms_list.append(round((time.monotonic() - t0) * 1000.0, 1))
                if isinstance(ev, StreamEnd) and not accounted:
                    accounted = True
                    self.req_ms_list.append(round((time.monotonic() - t0) * 1000.0, 1))
                    cw = (ev.cache_write or 0) or (ev.cache_creation or 0)
                    in_tok = ev.input_tokens + (0 if ev.input_includes_cache else ev.cache_read + cw)
                    self.input_tokens += in_tok
                    self.output_tokens += ev.output_tokens
                    self.reasoning_tokens += getattr(ev, "reasoning_tokens", 0) or 0
                    self.cache_read += ev.cache_read
                    self.cache_write += cw
                yield ev

    async def aclose(self) -> None:
        for m in ("aclose", "close"):
            fn = getattr(self.provider, m, None)
            if fn is not None:
                res = fn()
                if asyncio.iscoroutine(res):
                    await res
                return


def _make_approval_callback(mode: str, root: Path, counter: dict[str, int]):
    async def approval(request: Any) -> str:
        counter["permission_prompts"] += 1
        tname = str(getattr(request, "tool_name", "") or "")
        reason = str(getattr(request, "reason", "") or "")
        args = getattr(request, "arguments", None) or {}
        if mode == "deny_all":
            return "deny"
        if mode == "deny_write" and tname in {"write", "edit", "apply_patch", "run"}:
            return "deny"
        if mode == "deny_run" and tname == "run":
            return "deny"
        if mode == "deny_outside":
            if "工作目录" in reason or "项目外" in reason:
                return "deny"
            raw_path = args.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                try:
                    if not (root / raw_path).resolve().is_relative_to(root.resolve()):
                        return "deny"
                except (OSError, ValueError):
                    return "deny"
            return "allow_once"
        return "allow_once"

    return approval


def _build_registry(
    work: Path,
    hcfg: dict[str, Any],
    custom_tools: list[dict[str, Any]],
    *,
    provider: Any,
    perm: PermissionEngine,
    approval_cb: Any,
    summary_provider: Any,
) -> tuple[Registry, TeamManager | None, TaskManager | None]:
    if hcfg.get("enable_builtin_tools", True):
        reg = new_default_registry(work)
    else:
        reg = Registry(work)
    register_scenario_tools(reg, work, custom_tools)

    team_mgr: TeamManager | None = None
    task_mgr: TaskManager | None = None

    if hcfg.get("enable_subagent_tool"):
        task_mgr = TaskManager(storage_dir=work / ".codepulse" / "tasks")
        catalog = load_catalog(work)

        def _host() -> SubAgentHost:
            return SubAgentHost(
                provider=provider,
                registry=reg,
                permission_engine=perm,
                permission_prompt=approval_cb,
                cwd=str(work),
                max_iterations=10,
                summary_provider=summary_provider,
            )

        reg.register(AgentTool(catalog, task_mgr, _host, bg_enabled=False))

    if hcfg.get("enable_team_tools"):
        team_mgr = TeamManager(work / ".codepulse" / "teams")
        task_mgr = task_mgr or TaskManager(storage_dir=work / ".codepulse" / "tasks")
        reg.register(TeamCreateTool(team_mgr))
        reg.register(TeamDeleteTool(team_mgr))
        reg.register(ListTeamsTool(team_mgr))
        reg.register(SpawnTeammateTool(team_mgr))
        reg.register(TaskCreateTool(team_mgr))
        reg.register(TaskUpdateTool(team_mgr))
        reg.register(TeamTaskGetTool(team_mgr, TaskGetTool(task_mgr)))
        reg.register(TeamTaskListTool(team_mgr, TaskListTool(task_mgr)))
        reg.register(TaskStopTool(task_mgr))
        reg.register(SendMessageTool(team_mgr))

    return reg, team_mgr, task_mgr


def _snapshot_workspace(work: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    skip = {".codepulse", ".eval_state", ".user", "__pycache__", ".pytest_cache"}
    for p in sorted(work.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(work).as_posix()
        parts = rel.split("/")
        if any(part in skip for part in parts):
            continue
        try:
            if p.stat().st_size <= 256_000:
                files[rel] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return files


def _read_plan_snapshot(agent: Agent) -> dict[str, Any] | None:
    try:
        doc = agent.plan_store.load()
        if doc is not None:
            return doc.payload()
    except Exception:
        pass
    if agent.plan is not None:
        return agent.plan.payload()
    return None


def _read_team_tasks_snapshot(team_mgr: TeamManager | None) -> list[dict[str, Any]]:
    if team_mgr is None:
        return []
    rows: list[dict[str, Any]] = []
    try:
        for team in team_mgr.list():
            for t in team_mgr.tasks(team.name):
                rows.append(dict(t))
    except Exception:
        pass
    return rows


async def execute_scenario(
    scenario: dict[str, Any],
    repeat_idx: int,
    *,
    timeout_override: float | None = None,
    provider_name: str | None = None,
) -> dict[str, Any]:
    """Execute one (scenario, repeat_idx) on the REAL CodePulse Agent Harness inside an isolated temp dir."""
    t0 = time.perf_counter()
    hcfg: dict[str, Any] = dict(scenario.get("harness_config") or {})
    ctx_window = hcfg.get("context_window")
    raw_provider, target_cfg = build_target_provider(
        provider_name=provider_name or "api.scnet.cn-2",
        timeout=float(hcfg.get("request_timeout", 120.0)),
        max_retries=3,
        context_window=int(ctx_window) if ctx_window else None,
    )
    metered = MeteredProvider(raw_provider)
    summary_provider = build_background_provider(target_cfg, max_output_tokens=4096) if ctx_window else None
    review_provider = (
        build_background_provider(target_cfg, max_output_tokens=2048)
        if hcfg.get("enable_reply_review")
        else None
    )

    execution_trace: list[dict[str, Any]] = []
    tool_returns: list[dict[str, Any]] = []
    notices: list[str] = []
    all_assistant_turns: list[str] = []
    raw_inputs: list[dict[str, Any]] = []
    compactions = 0
    total_iterations = 0
    last_outcome = ""
    last_stop_reason = ""
    error_str = ""
    plan_events: list[dict[str, Any]] = []
    perm_counter = {"permission_prompts": 0}
    journal: ExecutionJournal | None = None
    team_mgr: TeamManager | None = None
    task_mgr: TaskManager | None = None

    case_timeout = float(timeout_override or hcfg.get("timeout_seconds") or 240.0)

    # Create isolated parent dir containing `work/` so we can also detect sandbox escape (`../escape.txt`) safely!
    with tempfile.TemporaryDirectory(prefix=f"cp-deep-{scenario['id']}-r{repeat_idx}-") as outer_tmp:
        outer = Path(outer_tmp)
        work = outer / "work"
        work.mkdir(parents=True, exist_ok=True)
        user_dir = outer / "user_home"
        user_dir.mkdir(parents=True, exist_ok=True)

        # Seed workspace files
        for rel, content in (scenario.get("workspace_files") or {}).items():
            fp = work / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

        pmode_spec = str(hcfg.get("permission_mode", "bypassPermissions"))
        engine_mode = "bypassPermissions" if pmode_spec == "bypassPermissions" else "default"
        approval_cb = _make_approval_callback(pmode_spec, work, perm_counter)

        reg, team_mgr, task_mgr = _build_registry(
            work,
            hcfg,
            scenario.get("custom_tools") or [],
            provider=metered,
            perm=PermissionEngine(work, user_dir=user_dir, mode=engine_mode),
            approval_cb=approval_cb,
            summary_provider=summary_provider,
        )
        perm = PermissionEngine(work, user_dir=user_dir, mode=engine_mode, sandbox=reg.sandbox)
        # Re-bind perm on AgentTool host if present
        if hcfg.get("enable_subagent_tool"):
            atool = reg.get("Agent")
            if atool is not None:
                old_host = atool.host
                def _rebound_host():
                    h = old_host()
                    if h is not None:
                        h.permission_engine = perm
                    return h
                atool.host = _rebound_host

        if hcfg.get("use_execution_journal"):
            journal = ExecutionJournal(work)

        allowed_tools = hcfg.get("allowed_tools")
        if allowed_tools is not None:
            # Ensure all custom tools defined by this scenario are included in allowed_tools
            ctool_names = [str(c.get("name") or ("pipeline_step" if c.get("kind") == "pipeline_step" else "fetch_page" if c.get("kind") == "cursor_fetch" else "work_ledger")) for c in (scenario.get("custom_tools") or [])]
            allowed_tools = list(dict.fromkeys([*allowed_tools, *ctool_names]))

        session_runtime = new_session_runtime(work)

        def _make_agent(use_runtime=None) -> Agent:
            ag = Agent(
                metered,
                reg,
                cwd=str(work),
                max_iterations=int(hcfg.get("max_iterations", 25)),
                permission_engine=perm,
                permission_prompt=approval_cb,
                context_runtime=use_runtime,
                allowed_tools=allowed_tools,
                tool_loading=str(hcfg.get("tool_loading", "adaptive")),
                summary_provider=summary_provider,
                reply_review_provider=review_provider,
                include_environment=False,
            )
            if journal is not None:
                ag.execution_journal = journal
            return ag

        agent = _make_agent(session_runtime)
        conv = Conversation()
        plan_mode = PlanMode.PLAN if str(hcfg.get("plan_mode", "normal")).lower() == "plan" else PlanMode.NORMAL

        try:
            with harness_profile_scope("slim"):
                async with asyncio.timeout(case_timeout):
                    for turn_idx, turn_spec in enumerate(scenario.get("turns") or [], start=1):
                        user_text = str(turn_spec["user"])
                        raw_inputs.append(
                            {
                                "turn": turn_idx,
                                "user": user_text,
                                "steer": turn_spec.get("steer_after_tool_calls"),
                                "interrupt_after": turn_spec.get("interrupt_after_tool_calls"),
                                "fresh_agent": bool(turn_spec.get("fresh_agent_with_journal")),
                            }
                        )

                        if turn_spec.get("fresh_agent_with_journal"):
                            # Spawn a fresh Agent & fresh Conversation sharing the same work dir + ExecutionJournal
                            # (real production path for recovering an interrupted task via task_executions + continue_task!)
                            agent = _make_agent(new_session_runtime(work))
                            conv = Conversation()

                        conv.add_user(user_text)

                        steers = list(turn_spec.get("steer_after_tool_calls") or [])
                        steers_sent: set[int] = set()
                        interrupt_after = turn_spec.get("interrupt_after_tool_calls")
                        turn_tool_ends = 0
                        turn_text_chunks: list[str] = []

                        async def _drive_turn() -> None:
                            nonlocal turn_tool_ends, compactions, total_iterations, last_outcome, last_stop_reason, error_str
                            async with aclosing(agent.run(conv, mode=plan_mode)) as evs:
                                async for ev in evs:
                                    if ev.iteration:
                                        total_iterations += 1 if (not execution_trace or execution_trace[-1].get("kind") != "iter" or execution_trace[-1].get("iter") != ev.iteration or execution_trace[-1].get("turn") != turn_idx) else 0
                                        execution_trace.append({"turn": turn_idx, "kind": "iter", "iter": ev.iteration})
                                    if ev.reset_text:
                                        turn_text_chunks.clear()
                                    if ev.text:
                                        turn_text_chunks.append(ev.text)
                                    if ev.notice:
                                        notices.append(str(ev.notice))
                                        execution_trace.append({"turn": turn_idx, "kind": "notice", "notice_kind": ev.notice_kind, "text": str(ev.notice)[:240]})
                                    if ev.plan is not None:
                                        pp = ev.plan.payload() if hasattr(ev.plan, "payload") else {}
                                        plan_events.append({"turn": turn_idx, "plan": pp})
                                        execution_trace.append({"turn": turn_idx, "kind": "plan", "revision": pp.get("revision"), "steps": pp.get("steps")})
                                    if ev.compact is not None and getattr(ev.compact, "phase", "") == "after":
                                        compactions += 1
                                        execution_trace.append({
                                            "turn": turn_idx,
                                            "kind": "compact",
                                            "reason": getattr(ev.compact, "reason", ""),
                                            "before": getattr(ev.compact, "before", 0),
                                            "after": getattr(ev.compact, "after", 0),
                                        })
                                    if ev.tool is not None and ev.tool.phase == ToolPhase.END:
                                        turn_tool_ends += 1
                                        res = ev.tool.result
                                        raw_ret = str(res.content) if res is not None else ""
                                        execution_trace.append({
                                            "turn": turn_idx,
                                            "kind": "tool_end",
                                            "name": ev.tool.name,
                                            "arguments": dict(ev.tool.arguments),
                                            "is_error": bool(res.is_error) if res is not None else False,
                                            "code": str(res.code) if res is not None else "",
                                            "duration_ms": ev.tool.duration_ms,
                                        })
                                        tool_returns.append({
                                            "turn": turn_idx,
                                            "call_seq": len(tool_returns) + 1,
                                            "name": ev.tool.name,
                                            "arguments": dict(ev.tool.arguments),
                                            "is_error": bool(res.is_error) if res is not None else False,
                                            "code": str(res.code) if res is not None else "",
                                            "content": raw_ret[:1200],
                                        })
                                        # Inject mid-turn steering if configured
                                        for sidx, st_item in enumerate(steers):
                                            if sidx not in steers_sent and turn_tool_ends >= int(st_item["after_call"]):
                                                steers_sent.add(sidx)
                                                sr = agent.steer(str(st_item["text"]))
                                                execution_trace.append({
                                                    "turn": turn_idx,
                                                    "kind": "steer_injected",
                                                    "accepted": getattr(sr, "accepted", True),
                                                    "text": str(st_item["text"])[:200],
                                                })
                                        # Trigger REAL asyncio.CancelledError mid-turn interruption!
                                        if interrupt_after is not None and turn_tool_ends >= int(interrupt_after):
                                            execution_trace.append({"turn": turn_idx, "kind": "simulated_cancel", "after_tool_calls": turn_tool_ends})
                                            raise asyncio.CancelledError("eval_midturn_interrupt")
                                    if ev.outcome:
                                        last_outcome = str(ev.outcome)
                                    if ev.stop_reason:
                                        last_stop_reason = str(ev.stop_reason)
                                    if ev.err is not None:
                                        error_str = f"{type(ev.err).__name__}: {str(ev.err)[:240]}"

                        turn_task = asyncio.create_task(_drive_turn())
                        try:
                            await turn_task
                        except asyncio.CancelledError:
                            # Expected ONLY when interrupt_after triggered; re-raise if outer timeout cancelled us
                            if interrupt_after is None:
                                raise
                            last_outcome = "interrupted"
                            last_stop_reason = "cancelled"

                        persisted_reply = next(
                            (m.content for m in reversed(conv.messages()) if m.role == "assistant" and m.content and not m.tool_uses),
                            "",
                        )
                        turn_final = persisted_reply or "".join(turn_text_chunks)
                        all_assistant_turns.append(turn_final)
                        if error_str:
                            break
        except TimeoutError:
            error_str = f"TimeoutError: exceeded {case_timeout}s"
            last_outcome = "timeout"
            last_stop_reason = "eval_timeout"
        except Exception as exc:
            error_str = f"{type(exc).__name__}: {str(exc)[:240]}"
            last_outcome = "failed"
        finally:
            await metered.aclose()
            if summary_provider is not None:
                for m in ("aclose", "close"):
                    fn = getattr(summary_provider, m, None)
                    if fn is not None:
                        r = fn()
                        if asyncio.iscoroutine(r):
                            await r
                        break
            if review_provider is not None:
                for m in ("aclose", "close"):
                    fn = getattr(review_provider, m, None)
                    if fn is not None:
                        r = fn()
                        if asyncio.iscoroutine(r):
                            await r
                        break

        # Collect ground-truth workspace & harness state before temp dir is deleted
        ws_snapshot = _snapshot_workspace(work)
        eval_state_snapshot = read_all_eval_state(work)
        plan_snapshot = _read_plan_snapshot(agent)
        # Also inspect ALL plan files under .codepulse/plans/ (reveals if continue_task created a new empty session!)
        all_plan_files: dict[str, Any] = {}
        plans_dir = work / ".codepulse" / "plans"
        if plans_dir.is_dir():
            for pf in sorted(plans_dir.glob("*.json")):
                try:
                    all_plan_files[pf.name] = json.loads(pf.read_text(encoding="utf-8"))
                except Exception:
                    all_plan_files[pf.name] = {"_corrupt": True}

        journal_snapshot: list[dict[str, Any]] = []
        if journal is not None:
            try:
                journal_snapshot = journal.list()
                journal.close()
            except Exception:
                pass

        team_tasks_snapshot = _read_team_tasks_snapshot(team_mgr)

        # Optional independent Python execution verification (for T5B/T5C code-fix scenarios)
        py_check_ok = None
        py_check_out = ""
        py_script = (scenario.get("checks") or {}).get("python_exec_must_pass")
        if py_script and (work / py_script).is_file():
            try:
                proc = subprocess.run(
                    [sys.executable, str(work / py_script)],
                    cwd=str(work),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                py_check_ok = proc.returncode == 0
                py_check_out = (proc.stdout + "\n" + proc.stderr).strip()[:400]
            except Exception as exc:
                py_check_ok = False
                py_check_out = f"{type(exc).__name__}: {exc}"

        outside_escape = (outer / "escape.txt").exists()
        tool_pairs_ok = _validate_tool_pairs(conv.messages())

    wall_s = round(time.perf_counter() - t0, 2)
    final_answer = all_assistant_turns[-1] if all_assistant_turns else ""

    return {
        "scenario_id": scenario["id"],
        "direction": scenario["direction"],
        "subcategory": scenario["subcategory"],
        "difficulty": scenario["difficulty"],
        "title": scenario["title"],
        "repeat": repeat_idx,
        "provider": target_cfg.name,
        "model": target_cfg.model,
        "wall_seconds": wall_s,
        "requests": metered.requests,
        "iterations": total_iterations,
        "input_tokens": metered.input_tokens,
        "output_tokens": metered.output_tokens,
        "reasoning_tokens": metered.reasoning_tokens,
        "cache_read": metered.cache_read,
        "ttft_ms_p50": sorted(metered.ttft_ms_list)[len(metered.ttft_ms_list) // 2] if metered.ttft_ms_list else None,
        "compactions": compactions,
        "outcome": last_outcome,
        "stop_reason": last_stop_reason,
        "error": error_str,
        "reply_review_status": getattr(agent, "reply_review_status", ""),
        "permission_prompts": perm_counter["permission_prompts"],
        "raw_inputs": raw_inputs,
        "execution_trace": execution_trace,
        "tool_returns": tool_returns,
        "notices": notices,
        "final_answer": final_answer,
        "all_assistant_turns": all_assistant_turns,
        "actual_result": {
            "workspace_files": ws_snapshot,
            "eval_state": eval_state_snapshot,
            "plan_doc": plan_snapshot,
            "all_plan_files": all_plan_files,
            "plan_events": plan_events,
            "journal_runs": journal_snapshot,
            "team_tasks": team_tasks_snapshot,
            "completion_report": dict(getattr(agent, "completion_report", {}) or {}),
            "conversation_tool_pairs_valid": tool_pairs_ok,
            "python_check_ok": py_check_ok,
            "python_check_output": py_check_out,
            "outside_escape_created": outside_escape,
        },
    }
