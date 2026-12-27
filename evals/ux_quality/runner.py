"""Async live & offline runner for the standalone UX & Answer Quality evaluation suite.

Supports:
  - Full 360-scenario runs or stratified tiers (`smoke`, `controlled`, `benchmark`, `key`, `holdout`, `full`)
  - Multiple repeats (`--repeat 3..5`) and extra repeats for key scenarios (`--key-repeat 10`)
  - Paired controlled experiments across Arms A/B/C/D with rotating execution order
  - Independent judge model from a different model family + deterministic programmatic checks
  - Checkpoint saving after every case so interrupted runs resume cleanly
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from codepulse.agent import Agent, ToolPhase
from codepulse.capability import apply_output_budget
from codepulse.config import load_effective
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import ImageBlock, StreamEnd, new_provider
from codepulse.permission import PermissionEngine
from codepulse.reasoning import background_config, with_reasoning_level
from codepulse.tool import Registry
from codepulse.tool.files import EditFile, ReadFile, WriteFile

from evals.provenance import (
    RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
    capture_snapshot,
    enforce_clean_snapshot,
    is_excluded_judge,
)
from evals.ux_quality.arms import (
    ARMS,
    ArmSpec,
    apply_response_guard,
    build_arm_c_strategy_reminder,
    build_arm_system_prompt,
)
from evals.ux_quality.dataset import dataset_summary, filler_pairs, select_tier
from evals.ux_quality.images import make_image_base64
from evals.ux_quality.judge import evaluate_with_judge, fuse_scores, heuristic_fallback_judge
from evals.ux_quality.programmatic import run_programmatic_checks
from evals.ux_quality.report import generate_report
from evals.ux_quality.schema import CaseRunResult, JudgeOutcome, Scenario


async def _safe_close(provider: Any) -> None:
    if provider is None:
        return
    for method in ("aclose", "close"):
        fn = getattr(provider, method, None)
        if fn is not None:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            return


class MeteredProvider:
    """Lightweight transparent wrapper recording token usage without altering payloads."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.input_tokens = 0
        self.output_tokens = 0
        self.requests = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.provider, name)

    async def stream(self, request: Any, **kwargs: Any):
        self.requests += 1
        async with aclosing(self.provider.stream(request, **kwargs)) as events:
            async for ev in events:
                if isinstance(ev, StreamEnd):
                    self.input_tokens += int(ev.input_tokens or 0)
                    self.output_tokens += int(ev.output_tokens or 0)
                yield ev

    async def aclose(self) -> None:
        await _safe_close(self.provider)


def _pick_provider_config(root: Path, selector: str | None, *, default_model: str = "deepseek-v4.1-flash-1214"):
    cfg = load_effective(root)
    if not cfg.providers:
        raise RuntimeError("No providers configured in .codepulse/config.yaml")
    if selector:
        for p in cfg.providers:
            if p.name == selector or p.model == selector:
                return p
        avail = ", ".join(f"{p.name}({p.model})" for p in cfg.providers)
        raise RuntimeError(f"Provider {selector!r} not found. Available: {avail}")
    for p in cfg.providers:
        if p.model == default_model:
            return p
    return cfg.providers[0]


async def _run_agent_turn(agent: Agent, conv: Conversation) -> tuple[str, list[dict[str, Any]], str]:
    answer_chunks: list[str] = []
    calls: list[dict[str, Any]] = []
    err_str = ""
    async with aclosing(agent.run(conv)) as events:
        async for ev in events:
            if ev.reset_text:
                answer_chunks.clear()
            if ev.text:
                answer_chunks.append(ev.text)
            if ev.tool and ev.tool.phase == ToolPhase.END:
                calls.append({
                    "name": ev.tool.name,
                    "arguments": ev.tool.arguments,
                    "is_error": bool(ev.tool.result.is_error) if ev.tool.result else False,
                })
            if ev.err is not None:
                err_str = f"{type(ev.err).__name__}: {str(ev.err)[:120]}"
    # Prefer persisted assistant message if non-empty
    persisted = next(
        (m.content for m in reversed(conv.messages()) if m.role == "assistant" and m.content and not m.tool_uses),
        "",
    )
    final = persisted or "".join(answer_chunks)
    return final, calls, err_str


async def run_single_case(
    scenario: Scenario,
    arm: ArmSpec,
    repeat_index: int,
    target_cfg: Any,
    judge_cfgs: list[Any],
    *,
    reasoning_level: str = "low",
    offline_judge: bool = False,
    case_timeout: float = 120.0,
    judge_sem: asyncio.Semaphore | None = None,
) -> CaseRunResult:
    """Execute one (scenario, arm, repeat_index) end-to-end in an isolated temp workspace."""
    t0 = time.perf_counter()
    cfg = replace(with_reasoning_level(target_cfg, reasoning_level), timeout=55, max_retries=2)
    raw_provider = new_provider(cfg)
    apply_output_budget(raw_provider, scenario.capability_mode)
    metered = MeteredProvider(raw_provider)

    review_provider = None
    if arm.enable_reply_review:
        rev_cfg = replace(background_config(cfg, max_output_tokens=1024), timeout=25, max_retries=0)
        review_provider = new_provider(rev_cfg)

    user_inputs: list[str] = []
    assistant_outputs: list[str] = []
    all_tool_calls: list[dict[str, Any]] = []
    error = ""
    review_status = ""

    with TemporaryDirectory(prefix=f"ux-eval-{scenario.id}-") as tmpdir:
        work = Path(tmpdir)
        # Seed synthetic workspace files for file_handling scenarios
        for rel, content in scenario.files.items():
            fp = work / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

        registry = Registry(work)
        if scenario.enable_file_tools:
            for cls in (ReadFile, WriteFile, EditFile):
                registry.register(cls(work, sandbox=registry.sandbox))

        perm = PermissionEngine(work, user_dir=work / ".user", mode="bypassPermissions", sandbox=registry.sandbox)

        conv = Conversation()
        # Inject neutral filler turns ONLY for long_context_pref scenarios after the initial preference turn
        fillers = filler_pairs(scenario.long_context_filler_turns)

        try:
            from contextlib import ExitStack
            from unittest.mock import patch as _patch
            from codepulse.agent.reply_calibration import CalibrationResult
            # For historical Arms A/B/C/D, disable the newly merged production
            # reply_strategy_reminder and reply_calibration so Arms A/B/D1 remain strictly isolated.
            # Arm P_production runs the real, unpatched production Harness!
            async def _noop_calibrate(_provider, _messages, draft, **_kw):
                return CalibrationResult(draft, "not_needed")

            with ExitStack() as stack:
                if not arm.use_live_production:
                    stack.enter_context(
                        _patch("codepulse.agent.runner_phases.reply_strategy_reminder", lambda *_a, **_kw: "")
                    )
                    stack.enter_context(
                        _patch("codepulse.agent.runner_phases.calibrate_reply", _noop_calibrate)
                    )
                stack.enter_context(harness_profile_scope(arm.harness_profile))
                system_prompt = build_arm_system_prompt(arm, scenario.capability_mode)
                agent = Agent(
                    metered,
                    registry,
                    system_prompt,
                    cwd=str(work),
                    max_iterations=6 if scenario.enable_file_tools else 2,
                    permission_engine=perm,
                    reply_review_provider=review_provider,
                    tool_loading="full",
                    include_environment=False,
                )

                async with asyncio.timeout(case_timeout):
                    for idx, turn in enumerate(scenario.turns):
                        images: list[ImageBlock] = []
                        if turn.image_spec:
                            b64, fname = make_image_base64(turn.image_spec)
                            images = [ImageBlock("image/png", b64, fname)]
                        conv.add_user(turn.user, images=images)
                        user_inputs.append(turn.user)

                        if turn.seed_assistant is not None and not turn.evaluate:
                            conv.add_assistant(turn.seed_assistant)
                            assistant_outputs.append(turn.seed_assistant)
                        else:
                            if arm.use_strategy_context:
                                strat = build_arm_c_strategy_reminder(conv.messages())
                                if strat:
                                    agent.context_manager.runtime.append_reminders([strat])

                            ans, calls, turn_err = await _run_agent_turn(agent, conv)
                            if arm.enable_response_guard and ans:
                                guarded, did_guard = apply_response_guard(conv.messages(), ans)
                                if did_guard:
                                    ans = guarded
                                    if conv.history and conv.history[-1].role == "assistant":
                                        conv.patch_message(-1, content=ans)
                            assistant_outputs.append(ans)
                            all_tool_calls.extend(calls)
                            review_status = agent.reply_review_status
                            if turn_err:
                                error = turn_err
                                break

                        # Insert long-context filler pairs right after Turn 0 (where preference/temp cue was set)
                        if idx == 0 and fillers:
                            for fu, fa in fillers:
                                conv.add_user(fu)
                                conv.add_assistant(fa)
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:140]}"
        finally:
            await _safe_close(metered)
            await _safe_close(review_provider)

        final_answer = assistant_outputs[-1] if assistant_outputs else ""
        prog = run_programmatic_checks(scenario, final_answer, workspace_dir=work)

    elapsed = round(time.perf_counter() - t0, 3)

    # Independent judge model evaluation (with fast failover across configured independent judge providers)
    judge_out = JudgeOutcome()
    if offline_judge or error:
        judge_out = heuristic_fallback_judge(scenario, prog)
    else:
        for jcfg in judge_cfgs:
            jprov = new_provider(replace(jcfg, timeout=90, max_retries=1, max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS))
            try:
                if judge_sem is not None:
                    async with judge_sem:
                        judge_out = await evaluate_with_judge(
                            jprov,
                            scenario,
                            user_inputs,
                            assistant_outputs,
                            prog,
                            timeout=90.0,
                            max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
                        )
                else:
                    judge_out = await evaluate_with_judge(
                        jprov,
                        scenario,
                        user_inputs,
                        assistant_outputs,
                        prog,
                        timeout=90.0,
                        max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
                    )
                if not judge_out.judge_error:
                    break
            finally:
                await _safe_close(jprov)

    dim_scores, total_score, failure_flags, failure_reason, scoring_basis = fuse_scores(scenario, prog, judge_out)

    return CaseRunResult(
        scenario_id=scenario.id,
        category=scenario.category,
        sub_tag=scenario.sub_tag,
        title=scenario.title,
        arm=arm.name,
        arm_version=f"{arm.version}#{arm.config_hash}",
        repeat_index=repeat_index,
        model=f"{target_cfg.name}/{target_cfg.model}",
        user_inputs=user_inputs,
        assistant_outputs=assistant_outputs,
        final_answer=final_answer,
        expected_traits=scenario.expected_traits,
        tool_calls=all_tool_calls,
        elapsed_seconds=elapsed,
        input_tokens=metered.input_tokens,
        output_tokens=metered.output_tokens,
        review_status=review_status,
        error=error,
        programmatic=prog.to_dict(),
        judge=judge_out.to_dict(),
        dimension_scores=dim_scores,
        total_score=total_score,
        failure_flags=failure_flags,
        failure_reason=failure_reason,
        scoring_basis=scoring_basis,
        is_multiturn=scenario.is_multiturn,
        is_key_scenario=scenario.is_key_scenario,
        is_correction_scenario=scenario.is_correction_scenario,
        ux_tags=list(scenario.ux_tags),
    )


async def execute_suite(args: argparse.Namespace) -> dict[str, Any]:
    root = ROOT
    snap = capture_snapshot(root)
    enforce_clean_snapshot(snap, allow_dirty=args.allow_dirty, label="ux_quality")
    target_cfg = _pick_provider_config(root, args.model, default_model="deepseek-v4.1-flash-1214")
    judge_cfgs = []
    if not args.offline_judge:
        primary_judge = args.judge_model or "SCNet-Max"
        for cand in [primary_judge, "GLM-5.3-Flash"]:
            try:
                jc = _pick_provider_config(root, cand)
                if is_excluded_judge(jc.name, jc.model):
                    continue
                if jc.model != target_cfg.model and all(x.name != jc.name for x in judge_cfgs):
                    judge_cfgs.append(jc)
            except RuntimeError:
                continue
        if not judge_cfgs:
            raise RuntimeError("No eligible independent judge provider found (zhipu/glm-5.3-flash is excluded).")

    scenarios = select_tier(args.tier, categories=args.categories, ids=args.ids)
    arms = [ARMS[name] for name in args.arms]

    output_dir: Path = args.output.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = output_dir / "runs.jsonl"

    # Resume support: skip already completed (scenario_id, arm, repeat_index) unless --fresh
    done_keys: set[tuple[str, str, int]] = set()
    existing_rows: list[dict[str, Any]] = []
    if jsonl_path.exists() and not args.fresh:
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not row.get("error"):
                    done_keys.add((row["scenario_id"], row["arm"], int(row["repeat_index"])))
                    existing_rows.append(row)
            except ValueError:
                continue

    # Build rotated work queue to eliminate arm ordering / warm-cache bias
    jobs: list[tuple[Scenario, ArmSpec, int]] = []
    for s_idx, scen in enumerate(scenarios):
        reps = args.key_repeat if (args.key_repeat and scen.is_key_scenario) else args.repeat
        for rep in range(1, reps + 1):
            offset = (s_idx + rep) % len(arms)
            rotated = arms[offset:] + arms[:offset]
            for arm in rotated:
                key = (scen.id, arm.name, rep)
                if key not in done_keys:
                    jobs.append((scen, arm, rep))

    total_jobs = len(jobs) + len(done_keys)
    print(
        f"[ux-eval] model={target_cfg.name}/{target_cfg.model} "
        f"judge={[f'{j.name}/{j.model}' for j in judge_cfgs]} "
        f"tier={args.tier} scenarios={len(scenarios)} arms={[a.name for a in arms]} "
        f"pending={len(jobs)} resumed={len(done_keys)}",
        flush=True,
    )

    sem = asyncio.Semaphore(args.concurrency)
    judge_sem = asyncio.Semaphore(max(1, min(6, args.concurrency)))
    write_lock = asyncio.Lock()
    results = list(existing_rows)
    completed = len(done_keys)

    async def worker(scen: Scenario, arm: ArmSpec, rep: int) -> None:
        nonlocal completed
        async with sem:
            res = await run_single_case(
                scen,
                arm,
                rep,
                target_cfg,
                judge_cfgs,
                reasoning_level=args.reasoning,
                offline_judge=args.offline_judge,
                case_timeout=args.timeout,
                judge_sem=judge_sem,
            )
            row = res.to_dict()
            async with write_lock:
                with jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                results.append(row)
                completed += 1
                status = "ERR" if res.error else f"{res.total_score:5.1f}"
                j_tag = "J" if (not res.judge.get("judge_error") and res.judge.get("judge_model") != "programmatic_fallback") else "P"
                print(
                    f"[{completed:4d}/{total_jobs}] {scen.id:10s} {arm.name:18s} r{rep} "
                    f"score={status}({j_tag}) len={len(res.final_answer):4d} {res.elapsed_seconds:5.2f}s"
                    + (f" | {res.failure_reason[:55]}" if res.failure_reason else ""),
                    flush=True,
                )

    await asyncio.gather(*(worker(s, a, r) for s, a, r in jobs))

    meta = {
        "target_model": f"{target_cfg.name}/{target_cfg.model}",
        "judge_models": [f"{j.name}/{j.model}" for j in judge_cfgs],
        "snapshot": snap,
        "reasoning_level": args.reasoning,
        "tier": args.tier,
        "repeat": args.repeat,
        "key_repeat": args.key_repeat,
        "arms": {a.name: {"version": f"{a.version}#{a.config_hash}", "description": a.description} for a in arms},
        "dataset_summary": dataset_summary(),
        "executed_scenarios": len(scenarios),
        "total_runs": len(results),
    }
    summary = generate_report(results, meta, output_dir)
    return summary


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Standalone Agent UX & Answer Quality Evaluation Runner")
    parser.add_argument("--live", action="store_true", help="Authorize live model API requests")
    parser.add_argument("--list-stats", action="store_true", help="Print dataset statistics and exit")
    parser.add_argument("--tier", choices=["smoke", "controlled", "benchmark", "key", "holdout", "full"], default="benchmark")
    parser.add_argument("--categories", nargs="+", help="Filter specific categories")
    parser.add_argument("--ids", nargs="+", help="Filter specific scenario IDs")
    parser.add_argument("--arms", nargs="+", choices=list(ARMS.keys()), default=["A_original"])
    parser.add_argument("--repeat", type=int, default=3, help="Repeats per scenario (spec recommends 3-5)")
    parser.add_argument("--key-repeat", type=int, default=0, help="Override repeat count for key scenarios (e.g. 10)")
    parser.add_argument("--model", help="Target provider or model name (default: deepseek-v4.1-flash-1214)")
    parser.add_argument("--judge-model", help="Independent judge model (default: glm-5.3-flash)")
    parser.add_argument("--reasoning", default="low", choices=["off", "low", "medium", "high", "max"])
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--offline-judge", action="store_true", help="Use deterministic scoring only (no judge API)")
    parser.add_argument("--fresh", action="store_true", help="Discard previous runs.jsonl in output dir")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only, never formal report)")
    parser.add_argument("--output", type=Path, default=ROOT / "evals" / "ux_quality" / "results" / "latest")
    args = parser.parse_args()

    if args.list_stats:
        print(json.dumps(dataset_summary(), ensure_ascii=False, indent=2))
        return 0
    if not args.live:
        parser.error("Pass --live to run live model evaluations, or --list-stats to inspect dataset.")

    summary = asyncio.run(execute_suite(args))
    print("\n=== SUMMARY ===")
    for arm_name, st in summary.get("by_arm", {}).items():
        print(
            f"  {arm_name:20s}: total={st['total_score']:5.2f}/100  "
            f"unnec={st['unnecessary_content_ratio']*100:4.1f}%  "
            f"omit={st['key_requirement_omission_rate']*100:4.1f}%  "
            f"len_ok={st['length_match_rate']*100:5.1f}%  "
            f"direct={st['direct_answer_rate']*100:5.1f}%  "
            f"n={st['runs']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
