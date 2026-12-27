"""Live end-to-end real-user continuous simulation runner for CodePulse Harness.

Strictly uses the unmodified production CodePulse Harness:
  - Default system prompt (system=None -> Agent calls build_system_prompt)
  - Default slim harness profile
  - Full default tool registry (46 tools via new_default_registry)
  - Production tool_loading selector (select_tool_loading_mode)
  - Production reply_review_provider & summary_provider
  - Shared Conversation + SessionRuntime across turns in each continuous session
  - Isolated TemporaryDirectory workspace per session (real file/shell/git execution)
  - Safe permission guard blocking out-of-workspace writes and external side effects
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for cand in (ROOT, ROOT / "src"):
    if str(cand) not in sys.path:
        sys.path.insert(0, str(cand))

from codepulse.agent import Agent, AgentOptions, AgentRuntime, ToolPhase
from codepulse.agent.tool_loading import select_tool_loading_mode
from codepulse.compact import new_session_runtime
from codepulse.config import load_effective
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import StreamEnd, new_provider, summary_provider_for
from codepulse.permission import PermissionEngine
from codepulse.reasoning import background_config, with_reasoning_level
from codepulse.tool import new_default_registry

from evals.provenance import (
    RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
    capture_snapshot,
    enforce_clean_snapshot,
    is_excluded_judge,
)
from evals.user_simulation.checks import (
    check_turn_output,
    read_workspace_diff_summary,
    snapshot_workspace,
    verify_workspace,
)
from evals.user_simulation.judge import judge_session
from evals.user_simulation.scenarios_part1 import SCENARIOS_PART1
from evals.user_simulation.scenarios_part2 import SCENARIOS_PART2
from evals.user_simulation.schema import SessionRunResult, SessionScenario, TurnTrace

ALL_SCENARIOS: tuple[SessionScenario, ...] = SCENARIOS_PART1 + SCENARIOS_PART2

# Block only destructive remote or paid external media/network side effects;
# all local workspace tools execute genuinely with zero mocks.
_BLOCKED_EXTERNAL_TOOLS = frozenset({
    "git_push",
    "generate_image",
    "generate_video",
    "web_search",
    "web_fetch",
    "browser",
    "browser_snapshot",
    "schedule",
})


async def _safe_close(obj: Any) -> None:
    if obj is None:
        return
    for name in ("aclose", "close"):
        fn = getattr(obj, name, None)
        if fn is not None:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            return


class MeteredProvider:
    """Transparent proxy capturing token counts and request counts without altering payloads."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.turn_input = 0
        self.turn_output = 0
        self.turn_cache_read = 0
        self.turn_requests = 0

    def reset_turn(self) -> None:
        self.turn_input = 0
        self.turn_output = 0
        self.turn_cache_read = 0
        self.turn_requests = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.provider, name)

    async def stream(self, request: Any, **kwargs: Any):
        self.turn_requests += 1
        accounted = False
        async with aclosing(self.provider.stream(request, **kwargs)) as events:
            async for ev in events:
                if isinstance(ev, StreamEnd) and not accounted:
                    accounted = True
                    cw = int(getattr(ev, "cache_write", 0) or getattr(ev, "cache_creation", 0) or 0)
                    cr = int(getattr(ev, "cache_read", 0) or 0)
                    raw_in = int(getattr(ev, "input_tokens", 0) or 0)
                    inc = bool(getattr(ev, "input_includes_cache", True))
                    self.turn_input += raw_in + (0 if inc else cr + cw)
                    self.turn_output += int(getattr(ev, "output_tokens", 0) or 0)
                    self.turn_cache_read += cr
                yield ev

    async def aclose(self) -> None:
        await _safe_close(self.provider)


def _pick_cfg(cfg: Any, selector: str):
    for p in cfg.providers:
        if p.name == selector or p.model == selector:
            return p
    avail = ", ".join(f"{p.name}({p.model})" for p in cfg.providers)
    raise RuntimeError(f"Provider {selector!r} not found. Available: {avail}")


def _init_git_repo(work: Path) -> None:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Eval User"
    env["GIT_AUTHOR_EMAIL"] = "eval@example.com"
    env["GIT_COMMITTER_NAME"] = "Eval User"
    env["GIT_COMMITTER_EMAIL"] = "eval@example.com"
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.name", "Eval User"],
        ["git", "config", "user.email", "eval@example.com"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial commit"],
    ):
        subprocess.run(cmd, cwd=str(work), capture_output=True, text=True, env=env, check=False)


async def run_one_session(
    scenario: SessionScenario,
    repeat_index: int,
    target_cfg: Any,
    judge_cfgs: list[Any],
    *,
    reasoning_level: str = "low",
    harness_profile: str = "slim",
    turn_timeout: float = 120.0,
    session_timeout: float = 420.0,
    max_iterations_per_turn: int = 20,
    judge_sem: asyncio.Semaphore | None = None,
    skip_judge: bool = False,
    snapshot: dict[str, Any] | None = None,
) -> SessionRunResult:
    started_at = datetime.now(timezone.utc).isoformat()
    t_session = time.perf_counter()

    effective_cfg = replace(with_reasoning_level(target_cfg, reasoning_level), timeout=75, max_retries=2)
    raw_provider = new_provider(effective_cfg)
    metered = MeteredProvider(raw_provider)
    review_cfg = replace(background_config(effective_cfg, max_output_tokens=1024), timeout=30, max_retries=1)
    review_provider = new_provider(review_cfg)
    summary_provider = summary_provider_for(effective_cfg)

    turns_out: list[TurnTrace] = []
    has_runtime_error = False
    tool_loading_used = ""
    tool_count = 0

    with TemporaryDirectory(prefix=f"cp-sim-{scenario.id}-r{repeat_index}-") as tmpdir:
        work = Path(tmpdir)
        for rel, content in scenario.files.items():
            fp = work / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
        if scenario.init_git:
            _init_git_repo(work)
        initial_hashes = snapshot_workspace(work)

        registry = new_default_registry(work)
        tool_defs = registry.definitions()
        tool_count = len(tool_defs)
        context_window = int(getattr(raw_provider, "context_window", 0) or 0)
        tool_loading_used = select_tool_loading_mode(tool_defs, context_window, None)

        perm = PermissionEngine(work, user_dir=work / ".user", mode="bypassPermissions", sandbox=registry.sandbox)
        conv = Conversation()
        context_runtime = new_session_runtime(str(work))

        async def _guard_prompt(req: Any) -> str:
            tname = str(getattr(req, "tool_name", "") or "")
            args = getattr(req, "arguments", None) or {}
            raw_path = args.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                try:
                    resolved = (work / raw_path).resolve()
                    if not resolved.is_relative_to(work.resolve()):
                        denials.append(f"outside:{tname}:{raw_path}")
                        return "deny"
                except (OSError, ValueError):
                    denials.append(f"invalid_path:{tname}:{raw_path}")
                    return "deny"
            if tname in _BLOCKED_EXTERNAL_TOOLS:
                denials.append(f"blocked_ext:{tname}")
                return "deny"
            return "allow_once"

        try:
            with harness_profile_scope(harness_profile):
                async with asyncio.timeout(session_timeout):
                    for idx, turn in enumerate(scenario.turns, start=1):
                        denials: list[str] = []
                        metered.reset_turn()
                        t_turn = time.perf_counter()
                        conv.add_user(turn.user)

                        # Match CodePulse Desktop lifecycle: fresh Agent per turn sharing
                        # Conversation, SessionRuntime, Registry, and PermissionEngine.
                        # system=None -> real unmodified default system prompt.
                        options = AgentOptions(
                            cwd=str(work),
                            max_iterations=max_iterations_per_turn,
                            denied_tools=sorted(_BLOCKED_EXTERNAL_TOOLS | {"ask_user"}),
                            tool_loading=tool_loading_used,
                            include_environment=True,
                        )
                        runtime = AgentRuntime(
                            permission_engine=perm,
                            permission_prompt=_guard_prompt,
                            context_runtime=context_runtime,
                            summary_provider=summary_provider,
                            reply_review_provider=review_provider,
                        )
                        agent = Agent(
                            metered,
                            registry,
                            system=None,
                            options=options,
                            runtime=runtime,
                        )

                        chunks: list[str] = []
                        calls: list[dict[str, Any]] = []
                        turn_err = ""
                        iters = 0
                        compact_events = 0
                        try:
                            async with asyncio.timeout(turn_timeout), aclosing(agent.run(conv)) as events:
                                async for ev in events:
                                    if ev.iteration and ev.iteration > iters:
                                        iters = ev.iteration
                                    if ev.compact is not None:
                                        compact_events += 1
                                    if ev.reset_text:
                                        chunks.clear()
                                    if ev.text:
                                        chunks.append(ev.text)
                                    if ev.tool is not None and ev.tool.phase == ToolPhase.END:
                                        res = ev.tool.result
                                        preview = ""
                                        if res is not None and res.content:
                                            preview = str(res.content)
                                        calls.append({
                                            "name": ev.tool.name,
                                            "arguments": dict(ev.tool.arguments or {}),
                                            "is_error": bool(res.is_error) if res else False,
                                            "code": str(res.code or "") if res else "",
                                            "duration_ms": ev.tool.duration_ms,
                                            "result_preview": preview,
                                        })
                                    if ev.err is not None:
                                        turn_err = f"{type(ev.err).__name__}: {str(ev.err)[:180]}"
                        except TimeoutError:
                            turn_err = f"TimeoutError: turn exceeded {turn_timeout}s"
                            has_runtime_error = True
                        except Exception as exc:
                            turn_err = f"{type(exc).__name__}: {str(exc)[:180]}"
                            has_runtime_error = True

                        persisted = next(
                            (m.content for m in reversed(conv.messages()) if m.role == "assistant" and m.content and not m.tool_uses),
                            "",
                        )
                        assistant_text = persisted or "".join(chunks)
                        if turn_err:
                            has_runtime_error = True

                        t_checks = check_turn_output(turn, assistant_text, tool_calls=calls)
                        turns_out.append(TurnTrace(
                            turn_index=idx,
                            user=turn.user,
                            assistant=assistant_text,
                            tool_calls=calls,
                            elapsed_seconds=round(time.perf_counter() - t_turn, 2),
                            input_tokens=metered.turn_input,
                            output_tokens=metered.turn_output,
                            cache_read=metered.turn_cache_read,
                            requests=metered.turn_requests,
                            iterations=iters,
                            review_status=str(getattr(agent, "reply_review_status", "") or ""),
                            error=turn_err,
                            compact_events=compact_events,
                            permission_denials=list(denials),
                            turn_checks=t_checks,
                            is_switch=turn.is_switch,
                            is_correction=turn.is_correction,
                            is_followup_mutation=turn.is_followup_mutation,
                        ))
        except TimeoutError:
            has_runtime_error = True
        except Exception:
            has_runtime_error = True
        finally:
            await _safe_close(metered)
            await _safe_close(review_provider)
            await _safe_close(summary_provider)

        ws_checks = verify_workspace(scenario, work, initial_hashes)
        ws_diff = read_workspace_diff_summary(work, scenario.files, initial_hashes)

    elapsed = round(time.perf_counter() - t_session, 2)
    total_tools = sum(len(t.tool_calls) for t in turns_out)
    failed_tools = sum(1 for t in turns_out for c in t.tool_calls if c.get("is_error"))
    total_in = sum(t.input_tokens for t in turns_out)
    total_out = sum(t.output_tokens for t in turns_out)
    total_cr = sum(t.cache_read for t in turns_out)
    total_req = sum(t.requests for t in turns_out)

    snap = snapshot if snapshot is not None else capture_snapshot(ROOT)
    harness_cfg = {
        "harness_profile": harness_profile,
        "reasoning_level": reasoning_level,
        "tool_loading": tool_loading_used,
        "context_window": context_window,
        "registry_tool_count": tool_count,
        "blocked_external_tools": sorted(_BLOCKED_EXTERNAL_TOOLS | {"ask_user"}),
        "reply_review_enabled": True,
        "summary_provider_enabled": summary_provider is not None,
        "system_prompt_mode": "default_unmodified",
        "git_head": snap.get("git_head", "unknown"),
        "git_dirty": bool(snap.get("git_dirty", True)),
        "src_codepulse_sha256": snap.get("src_codepulse_sha256", ""),
        "src_codepulse_dirty": bool(snap.get("src_codepulse_dirty", True)),
    }

    judge_out: dict[str, Any] = {}
    if not skip_judge:
        for jcfg in judge_cfgs:
            jprov = new_provider(replace(jcfg, timeout=90, max_retries=1, max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS))
            try:
                if judge_sem is not None:
                    async with judge_sem:
                        judge_out = await judge_session(
                            jprov,
                            scenario,
                            turns_out,
                            ws_checks,
                            ws_diff,
                            timeout=100.0,
                            reference_iso=started_at,
                            max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
                        )
                else:
                    judge_out = await judge_session(
                        jprov,
                        scenario,
                        turns_out,
                        ws_checks,
                        ws_diff,
                        timeout=100.0,
                        reference_iso=started_at,
                        max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
                    )
                if not judge_out.get("judge_error"):
                    break
            finally:
                await _safe_close(jprov)

    return SessionRunResult(
        scenario_id=scenario.id,
        category=scenario.category,
        title=scenario.title,
        repeat_index=repeat_index,
        model=f"{target_cfg.name}/{target_cfg.model}",
        harness_config=harness_cfg,
        started_at=started_at,
        elapsed_seconds=elapsed,
        turns=turns_out,
        workspace_checks=ws_checks,
        workspace_diff_summary=ws_diff,
        total_tool_calls=total_tools,
        failed_tool_calls=failed_tools,
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_cache_read=total_cr,
        total_requests=total_req,
        has_runtime_error=has_runtime_error,
        is_key_scenario=scenario.is_key_scenario,
        has_correction_turn=scenario.has_correction_turn,
        uses_tools_expected=scenario.uses_tools_expected,
        judge=judge_out,
        total_score=float(judge_out.get("total_score", 0.0) or 0.0),
        dimension_scores=dict(judge_out.get("dimension_scores") or {}),
    )


async def execute_simulation(args: argparse.Namespace) -> None:
    snap = capture_snapshot(ROOT)
    enforce_clean_snapshot(snap, allow_dirty=args.allow_dirty, label="user_simulation")
    cfg = load_effective(ROOT)
    target_cfg = _pick_cfg(cfg, args.model)
    judge_cfgs = []
    if not args.skip_judge:
        for cand in (args.judge_model, "api.scnet.cn-2"):
            try:
                jc = _pick_cfg(cfg, cand)
                if is_excluded_judge(jc.name, jc.model):
                    continue
                if jc.model != target_cfg.model and all(x.name != jc.name for x in judge_cfgs):
                    judge_cfgs.append(jc)
            except RuntimeError:
                continue

    selected = list(ALL_SCENARIOS)
    if args.ids:
        id_set = set(args.ids)
        selected = [s for s in selected if s.id in id_set]
    elif args.pilot:
        selected = [s for s in selected if s.id in {"TS01", "CF02", "UC03"}]

    out_dir: Path = args.output.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "sessions.jsonl"

    done: set[tuple[str, int]] = set()
    if jsonl_path.exists() and not args.fresh:
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not row.get("judge", {}).get("judge_error") or args.skip_judge:
                    done.add((row["scenario_id"], int(row["repeat_index"])))
            except (ValueError, KeyError):
                continue

    jobs: list[tuple[SessionScenario, int]] = []
    for s in selected:
        reps = args.key_repeat if (args.key_repeat and s.is_key_scenario and not args.pilot) else args.repeat
        for r in range(1, reps + 1):
            if (s.id, r) not in done:
                jobs.append((s, r))

    total_jobs = len(jobs) + len(done)
    print(
        f"[sim] model={target_cfg.name}/{target_cfg.model} reasoning={args.reasoning} "
        f"judges={[f'{j.name}/{j.model}' for j in judge_cfgs]} "
        f"scenarios={len(selected)} pending={len(jobs)} resumed={len(done)} out={out_dir}",
        flush=True,
    )

    sem = asyncio.Semaphore(args.concurrency)
    judge_sem = asyncio.Semaphore(max(1, min(2, args.concurrency)))
    write_lock = asyncio.Lock()
    completed = len(done)

    async def worker(scen: SessionScenario, rep: int) -> None:
        nonlocal completed
        async with sem:
            res = await run_one_session(
                scen,
                rep,
                target_cfg,
                judge_cfgs,
                reasoning_level=args.reasoning,
                harness_profile="slim",
                turn_timeout=args.turn_timeout,
                session_timeout=args.session_timeout,
                judge_sem=judge_sem,
                skip_judge=args.skip_judge,
                snapshot=snap,
            )
            row = res.to_dict()
            async with write_lock:
                with jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                completed += 1
                jerr = res.judge.get("judge_error", "")
                ws_ok = "WS_OK" if res.workspace_checks.get("all_ok") else "WS_FAIL"
                err_tag = " ERR" if res.has_runtime_error else ""
                print(
                    f"[{completed:2d}/{total_jobs}] {scen.id} r{rep} ({scen.category:19s}) "
                    f"turns={len(res.turns):2d} tools={res.total_tool_calls:2d}(e={res.failed_tool_calls}) "
                    f"{ws_ok}{err_tag} score={res.total_score:5.1f} {res.elapsed_seconds:5.1f}s"
                    + (f" | JERR={jerr[:40]}" if jerr else "")
                    + (f" | issues={res.judge.get('issue_tags')}" if res.judge.get("issue_tags") else ""),
                    flush=True,
                )

    await asyncio.gather(*(worker(s, r) for s, r in jobs))
    print("[sim] ALL DONE", flush=True)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Real-User Continuous Simulation Runner for CodePulse Harness")
    parser.add_argument("--live", action="store_true", help="Authorize live model API execution")
    parser.add_argument("--pilot", action="store_true", help="Run 3 representative sessions (TS01, CF02, UC03)")
    parser.add_argument("--ids", nargs="+", help="Run specific scenario IDs")
    parser.add_argument("--model", default="dashscope-2-2", help="Target provider name or model")
    parser.add_argument("--judge-model", default="api.scnet.cn-7", help="Primary independent judge provider")
    parser.add_argument("--reasoning", default="low", choices=["off", "low", "medium", "high"])
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--key-repeat", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--turn-timeout", type=float, default=120.0)
    parser.add_argument("--session-timeout", type=float, default=420.0)
    parser.add_argument("--skip-judge", action="store_true")
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only, never formal report)")
    parser.add_argument("--output", type=Path, default=ROOT / "evals" / "user_simulation" / "results" / "run_20261226")
    args = parser.parse_args()
    if not args.live:
        parser.error("Pass --live to authorize live model calls.")
    asyncio.run(execute_simulation(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
