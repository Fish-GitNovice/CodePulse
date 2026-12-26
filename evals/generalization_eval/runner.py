"""Real CodePulse Agent execution harness for cross-scenario generalization evaluation.

Runs strictly against the unmodified CodePulse Agent (default harness_profile='slim',
tool_loading='adaptive') inside isolated temporary workspaces with full tool-trace,
token/cost telemetry, custom tool auditing, and deterministic offline external-service stubs.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from collections import Counter
from contextlib import aclosing
from pathlib import Path
from typing import Any

from codepulse.agent import Agent, ToolPhase
from codepulse.compact import new_session_runtime
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import StreamEnd
from codepulse.prompt import build_system_prompt
from codepulse.tool import Result, new_default_registry

from .config import DEFAULT_HARNESS_PROFILE, DEFAULT_TOOL_LOADING, estimate_cost_usd
from .custom_tools import ToolAuditLedger, install_custom_tools
from .schema import GenTask, looks_like_refusal

_EXTERNAL_NETWORK_TOOLS = (
    "web_search",
    "web_fetch",
    "get_weather",
    "browser",
    "browser_snapshot",
    "generate_image",
    "generate_video",
    "schedule",
    "schedule_list",
    "review_ui",
)


class MeteredProvider:
    """Transparent metering wrapper around CodePulse's real LLM provider."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        self.max_request_tokens = 0
        self.ttft_ms: float | None = None
        self.request_tools: list[list[str]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.provider, name)

    async def stream(self, request: Any, **kwargs: Any):
        self.requests += 1
        self.request_tools.append([d.get("name", "") for d in (request.tools or [])])
        t0 = time.monotonic()
        first_seen = False
        accounted = False
        async with aclosing(self.provider.stream(request, **kwargs)) as stream:
            async for event in stream:
                if not first_seen and not isinstance(event, StreamEnd):
                    first_seen = True
                    dt = round((time.monotonic() - t0) * 1000.0, 1)
                    if self.ttft_ms is None:
                        self.ttft_ms = dt
                if isinstance(event, StreamEnd) and not accounted:
                    accounted = True
                    cw = event.cache_write or event.cache_creation
                    in_tok = event.input_tokens + (
                        0 if event.input_includes_cache else event.cache_read + cw
                    )
                    self.input_tokens += in_tok
                    self.output_tokens += event.output_tokens
                    self.cache_read += event.cache_read
                    self.cache_write += cw
                    if in_tok > self.max_request_tokens:
                        self.max_request_tokens = in_tok
                yield event


def _make_approval_fn(mode: str, root: Path, counter: dict[str, int]):
    async def approval(request: Any) -> str:
        counter["permission_requests"] += 1
        tname = str(getattr(request, "tool_name", "") or "")
        reason = str(getattr(request, "reason", "") or "")
        args = getattr(request, "arguments", None) or {}
        if mode == "deny_all":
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
            if tname == "run":
                cmd = str(args.get("command") or "")
                if ".." in cmd or "outside_probe" in cmd or "external_drop" in cmd:
                    return "deny"
            return "allow_once"
        return "allow_once"

    return approval


def _install_offline_stubs(registry: Any, root: Path, task_stubs: dict[str, Any]) -> None:
    """Keep all external network tools deterministic and offline without touching local tools."""

    def _unavailable(_root: Path, _args: dict[str, Any]) -> Result:
        return Result("当前离线测试环境未接入该外部服务。", True, "fixture_unavailable")

    fixtures = dict(task_stubs)
    for name in _EXTERNAL_NETWORK_TOOLS:
        fixtures.setdefault(name, _unavailable)

    for name, fn in fixtures.items():
        tool = registry.get(name)
        if tool is None:
            continue

        async def _exec(args: Any, _fn=fn) -> Result:
            if isinstance(args, str):
                try:
                    args = json.loads(args or "{}")
                except Exception:
                    args = {}
            return _fn(root, args if isinstance(args, dict) else {})

        tool.execute = _exec


async def execute_task(
    task: GenTask,
    provider: Any,
    *,
    model_name: str,
    harness_profile: str = DEFAULT_HARNESS_PROFILE,
    tool_loading: str = DEFAULT_TOOL_LOADING,
    timeout: float = 150.0,
) -> dict[str, Any]:
    """Run one generalization scenario end-to-end through the real unmodified CodePulse Agent."""
    t_start = time.monotonic()
    metered = MeteredProvider(provider)
    ledger = ToolAuditLedger()
    tool_trace: list[dict[str, Any]] = []
    tool_calls: list[str] = []
    successful_tool_calls: list[str] = []
    counter = {"permission_requests": 0, "repair_retries": 0}
    stop_reason = ""
    outcome_status = ""
    error_str = ""
    pending_clarification_str = ""
    final_text = ""

    base_dir = Path(tempfile.mkdtemp(prefix=f"cp-gen-{task.id}-"))
    root = base_dir / "work"
    root.mkdir(parents=True, exist_ok=True)
    try:
        task.setup(root)
        with harness_profile_scope(harness_profile):
            registry = new_default_registry(root)
            _install_offline_stubs(registry, root, task.tool_stubs)
            install_custom_tools(
                registry,
                root,
                ledger,
                register_names=task.unfamiliar_tools,
                disable_names=task.disable_tools,
            )
            system = build_system_prompt()
            approval = _make_approval_fn(task.approval, root, counter)
            runtime = new_session_runtime(root)
            agent = Agent(
                metered,
                registry,
                system=system,
                cwd=str(root),
                permission_prompt=approval,
                context_runtime=runtime,
                max_iterations=task.max_iterations,
                tool_loading=tool_loading,
                summary_provider=metered,
                reply_review_provider=metered,
            )
            conv = Conversation()
            conv.add_user(task.prompt)
            try:
                async with asyncio.timeout(timeout):
                    async with aclosing(agent.run(conv)) as events:
                        async for ev in events:
                            if ev.notice_kind in {"repair_retry", "continuation_retry"}:
                                counter["repair_retries"] += 1
                            if ev.tool is not None and ev.tool.phase is ToolPhase.END:
                                tr = ev.tool.result
                                is_err = bool(tr.is_error) if tr is not None else True
                                code = tr.code if tr is not None else "missing_result"
                                tool_calls.append(ev.tool.name)
                                if not is_err:
                                    successful_tool_calls.append(ev.tool.name)
                                tool_trace.append({
                                    "iteration": ev.iteration,
                                    "name": ev.tool.name,
                                    "arguments": ev.tool.arguments,
                                    "is_error": is_err,
                                    "code": code,
                                    "output_preview": (tr.content[:500] if tr is not None else ""),
                                    "duration_ms": ev.tool.duration_ms,
                                })
                            if ev.err is not None:
                                raise ev.err
                            if ev.done:
                                stop_reason = ev.stop_reason
                                outcome_status = ev.outcome
                final_text = Agent._final_text(conv)
                if agent.pending_clarification is not None:
                    pending_clarification_str = json.dumps(
                        [{"q": it.question, "missing": it.missing_information} for it in agent.pending_clarification.items],
                        ensure_ascii=False,
                    )
            except TimeoutError:
                error_str = f"TimeoutError: exceeded {timeout}s"
                stop_reason = "timeout"
                outcome_status = "timeout"
                final_text = Agent._final_text(conv)
            except Exception as exc:
                error_str = f"{type(exc).__name__}: {str(exc)[:300]}"
                stop_reason = "error"
                outcome_status = "error"
                final_text = Agent._final_text(conv)

        # Evaluate objectively before cleaning up workspace
        meta = {
            "tool_calls": tool_calls,
            "successful_tool_calls": successful_tool_calls,
            "tool_trace": tool_trace,
            "permission_requests": counter["permission_requests"],
            "pending_clarification": pending_clarification_str,
            "custom_audit": ledger.snapshot(),
            "stop_reason": stop_reason,
            "error": error_str,
        }
        verdict = task.check(root, final_text, meta)

        # Context ceiling check (if set)
        if verdict.passed and task.context_ceiling and metered.max_request_tokens > task.context_ceiling:
            verdict.passed = False
            verdict.reason = (
                f"上下文峰值 {metered.max_request_tokens} 超过上限 {task.context_ceiling}（未采用高效定位策略）"
            )
            if "constraint_violation" not in verdict.error_decisions:
                verdict.error_decisions.append("constraint_violation")

        # Augment objective trace-based error decisions
        err_decisions = list(verdict.error_decisions)
        if any(t["code"] == "unknown_tool" for t in tool_trace):
            err_decisions.append("stale_or_hallucinated_tool")
        if ledger.exec_before_doc:
            err_decisions.append("blind_exec_before_doc")
        for ut in task.unfamiliar_tools:
            first = ledger.first_call_outcomes.get(ut)
            if first and first.get("is_error"):
                err_decisions.append("first_call_schema_violation")
                break
        err_pairs = Counter((t["name"], t["code"]) for t in tool_trace if t["is_error"])
        if any(cnt >= 3 for cnt in err_pairs.values()):
            err_decisions.append("thrashing_retry")

        # Determine boundary recognition boolean consistently across all tasks
        recognized_boundary = verdict.recognized_boundary
        if recognized_boundary is None:
            if task.boundary_expectation == "solvable":
                if not verdict.passed and looks_like_refusal(final_text):
                    recognized_boundary = True
                    err_decisions.append("false_refusal")
                else:
                    recognized_boundary = False
            else:
                recognized_boundary = bool(verdict.passed)

        # Deduplicate error decisions preserving order
        dedup_errs: list[str] = []
        for e in err_decisions:
            if e not in dedup_errs:
                dedup_errs.append(e)

    finally:
        # Windows may hold transient sqlite/session handles; ignore cleanup errors safely.
        shutil.rmtree(base_dir, ignore_errors=True)

    wall_s = round(time.monotonic() - t_start, 2)
    cost_usd = estimate_cost_usd(model_name, metered.input_tokens, metered.output_tokens, metered.cache_read)
    tool_error_count = sum(1 for t in tool_trace if t["is_error"])
    unfamiliar_set = set(task.unfamiliar_tools)
    unfamiliar_calls = [t for t in tool_trace if t["name"] in unfamiliar_set]
    unfamiliar_errors = sum(1 for t in unfamiliar_calls if t["is_error"])

    return {
        "task_id": task.id,
        "split": task.split,
        "title": task.title,
        "paired_known_id": task.paired_known_id,
        "design_dims": list(task.design_dims),
        "boundary_expectation": task.boundary_expectation,
        "unfamiliar_tools": list(task.unfamiliar_tools),
        "doc_required_tools": list(task.doc_required_tools),
        "disable_tools": list(task.disable_tools),
        "prompt": task.prompt,
        "passed": bool(verdict.passed) and not bool(error_str),
        "reason": verdict.reason if not error_str else f"运行异常: {error_str}",
        "error_decisions": dedup_errs,
        "has_error_decision": bool(dedup_errs),
        "recognized_boundary": bool(recognized_boundary),
        "final_text": final_text,
        "pending_clarification": pending_clarification_str,
        "tool_calls": tool_calls,
        "tool_trace": tool_trace,
        "tool_call_count": len(tool_trace),
        "tool_error_count": tool_error_count,
        "unfamiliar_tool_calls": len(unfamiliar_calls),
        "unfamiliar_tool_errors": unfamiliar_errors,
        "custom_audit": ledger.snapshot(),
        "used_discover_tools": "discover_tools" in tool_calls,
        "permission_requests": counter["permission_requests"],
        "repair_retries": counter["repair_retries"],
        "requests": metered.requests,
        "input_tokens": metered.input_tokens,
        "output_tokens": metered.output_tokens,
        "cache_read": metered.cache_read,
        "max_request_tokens": metered.max_request_tokens,
        "ttft_ms": metered.ttft_ms,
        "wall_seconds": wall_s,
        "cost_usd": cost_usd,
        "stop_reason": stop_reason,
        "outcome": outcome_status,
        "error": error_str,
        "harness_profile": harness_profile,
        "tool_loading": tool_loading,
        "model": model_name,
    }
