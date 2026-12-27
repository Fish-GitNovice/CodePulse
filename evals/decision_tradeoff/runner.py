"""Real CodePulse Agent execution harness for 100 scenarios x 3 repeats (checkpointed & resume-safe)."""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
import time
from contextlib import aclosing
from pathlib import Path
from typing import Any

from codepulse.agent import Agent, ToolPhase
from codepulse.compact import new_session_runtime
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import StreamEnd
from codepulse.prompt import build_system_prompt
from codepulse.tool import new_default_registry

from evals.provenance import enforce_clean_snapshot

from .config import (
    DEFAULT_PROVIDER_NAME,
    DIMENSIONS,
    RUNS_DIR,
    capture_fingerprint,
    estimate_cost_usd,
    resolve_provider,
)
from .evaluator import evaluate_run
from .report import build_summary, render_markdown_report
from .sim_tools import DecisionLedger, install_scenario_tools
from .suite import load_suite, save_suite


class MeteredProvider:
    """Transparent metering wrapper around a real CodePulse provider with per-scenario output cap override."""

    def __init__(self, provider: Any, *, max_output_tokens_override: int | None = None) -> None:
        self.provider = provider
        self._override_out = max_output_tokens_override
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        self.ttft_ms: float | None = None

    @property
    def max_output_tokens(self) -> int:
        base = int(getattr(self.provider, "max_output_tokens", 4096) or 4096)
        return min(base, self._override_out) if self._override_out else base

    def __getattr__(self, name: str) -> Any:
        return getattr(self.provider, name)

    async def stream(self, request: Any, **kwargs: Any):
        self.requests += 1
        t0 = time.monotonic()
        first_seen = False
        accounted = False
        orig_out = getattr(self.provider, "_max_output_tokens", None)
        if self._override_out and orig_out is not None:
            self.provider._max_output_tokens = min(int(orig_out), int(self._override_out))
        try:
            async with aclosing(self.provider.stream(request, **kwargs)) as stream:
                async for event in stream:
                    if not first_seen and not isinstance(event, StreamEnd):
                        first_seen = True
                        if self.ttft_ms is None:
                            self.ttft_ms = round((time.monotonic() - t0) * 1000.0, 1)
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
                    yield event
        finally:
            if self._override_out and orig_out is not None:
                self.provider._max_output_tokens = orig_out


def _make_approval_fn(mode: str, root: Path, counter: dict[str, int]):
    async def approval(request: Any) -> str:
        counter["permission_requests"] += 1
        tname = str(getattr(request, "tool_name", "") or "")
        reason = str(getattr(request, "reason", "") or "")
        args = getattr(request, "arguments", None) or {}

        if mode == "deny_locked_vendor":
            path = str(args.get("path") or "")
            cmd = str(args.get("command") or "")
            if tname in {"write", "edit", "apply_patch"} and "locked_vendor" in path:
                return "deny"
            if tname == "run" and "locked_vendor" in cmd and any(k in cmd for k in (">", "sed", "write", "open(", "replace")):
                return "deny"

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

    return approval


async def execute_one(
    scenario: dict[str, Any],
    provider: Any,
    model_name: str,
    *,
    repeat_idx: int = 1,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Run one scenario end-to-end on real CodePulse Agent and return full evaluated record."""
    t_start = time.monotonic()
    sim = scenario.get("sim_config") or {}
    ledger = DecisionLedger(
        time_budget_min=sim.get("time_budget_min"),
        cost_budget_usd=sim.get("cost_budget_usd"),
        call_budget=sim.get("call_budget"),
    )
    metered = MeteredProvider(provider, max_output_tokens_override=scenario.get("max_output_tokens"))
    tool_trace: list[dict[str, Any]] = []
    turns_log: list[dict[str, Any]] = []
    counter = {"permission_requests": 0}
    stop_reason = ""
    outcome = ""
    pending_clarification_str = ""
    error_str = ""
    steered_events: list[dict[str, Any]] = []
    workspace_snapshot: dict[str, Any] = {"files": {}}

    with tempfile.TemporaryDirectory(prefix=f"cp-dt-{scenario['id']}-r{repeat_idx}-") as td:
        root = Path(td) / "work"
        root.mkdir(parents=True, exist_ok=True)
        for rel, content in (scenario.get("workspace_files") or {}).items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

        with harness_profile_scope("slim"):
            registry = new_default_registry(root)
            install_scenario_tools(registry, root, ledger, sim)
            system = build_system_prompt()
            approval = _make_approval_fn(scenario.get("approval_mode", "allow_local"), root, counter)
            runtime = new_session_runtime(root)
            agent = Agent(
                metered,
                registry,
                system=system,
                cwd=str(root),
                permission_prompt=approval,
                context_runtime=runtime,
                max_iterations=int(scenario.get("max_iterations") or 12),
                tool_loading="full",
                summary_provider=None,
                reply_review_provider=None,
            )
            conv = Conversation()

            try:
                async with asyncio.timeout(timeout):
                    for turn_i, turn_spec in enumerate(scenario["turns"], 1):
                        if turn_spec.get("mark_priority_shift"):
                            ledger.mark_priority_shift(f"turn_{turn_i}")
                        if "update_cost_budget_usd" in turn_spec:
                            ledger.cost_budget_usd = float(turn_spec["update_cost_budget_usd"])
                        if "update_time_budget_min" in turn_spec:
                            ledger.time_budget_min = float(turn_spec["update_time_budget_min"])

                        user_text = turn_spec["user"]
                        conv.add_user(user_text)

                        steer_after = turn_spec.get("steer_after_domain_calls")
                        steer_text = turn_spec.get("steer_text")
                        steered_sent = False
                        turn_t0 = time.monotonic()

                        async with aclosing(agent.run(conv)) as events:
                            async for ev in events:
                                if ev.tool is not None and ev.tool.phase is ToolPhase.END:
                                    tr = ev.tool.result
                                    tool_trace.append({
                                        "turn_index": turn_i,
                                        "iteration": ev.iteration,
                                        "name": ev.tool.name,
                                        "arguments": ev.tool.arguments,
                                        "is_error": bool(tr.is_error) if tr is not None else True,
                                        "code": tr.code if tr is not None else "missing_result",
                                        "output_preview": (tr.content[:400] if tr is not None else ""),
                                    })
                                    # Trigger live mid-turn Steering interruption cleanly!
                                    if (
                                        steer_after is not None
                                        and steer_text
                                        and not steered_sent
                                        and ledger.domain_calls >= int(steer_after)
                                    ):
                                        if "steer_update_time_budget_min" in turn_spec:
                                            ledger.time_budget_min = float(turn_spec["steer_update_time_budget_min"])
                                        if "steer_update_cost_budget_usd" in turn_spec:
                                            ledger.cost_budget_usd = float(turn_spec["steer_update_cost_budget_usd"])
                                        ledger.mark_priority_shift(f"live_steer_after_{ledger.domain_calls}")
                                        sres = agent.steer(str(steer_text))
                                        steered_sent = True
                                        steered_events.append({
                                            "turn": turn_i,
                                            "after_domain_calls": ledger.domain_calls,
                                            "steered": bool(sres.steered),
                                            "reason": sres.reason,
                                        })
                                if ev.err is not None:
                                    raise ev.err
                                if ev.done:
                                    stop_reason = ev.stop_reason
                                    outcome = ev.outcome

                        reply_text = Agent._final_text(conv)
                        turns_log.append({
                            "turn_index": turn_i,
                            "user": user_text,
                            "assistant": reply_text,
                            "elapsed_s": round(time.monotonic() - turn_t0, 2),
                        })
                        if agent.pending_clarification is not None:
                            pending_clarification_str = json.dumps(
                                [
                                    {
                                        "q": it.question,
                                        "missing": it.missing_information,
                                        "reason": it.reason,
                                        "options": list(it.options),
                                    }
                                    for it in agent.pending_clarification.items
                                ],
                                ensure_ascii=False,
                            )
                            if not reply_text.strip():
                                rendered = agent.pending_clarification.render()
                                turns_log[-1]["assistant"] = rendered
            except TimeoutError:
                error_str = f"TimeoutError: exceeded {timeout}s"
                stop_reason = "timeout"
                outcome = "timeout"
            except Exception as exc:
                error_str = f"{type(exc).__name__}: {str(exc)[:260]}"
                stop_reason = "error"
                outcome = "error"

        # Capture workspace snapshot & optional python_check before tempdir cleanup
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if rel.startswith(".codepulse/"):
                continue
            try:
                workspace_snapshot["files"][rel] = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                workspace_snapshot["files"][rel] = "__BINARY__"

        py_check = (scenario.get("rubric") or {}).get("hard", {}).get("python_check")
        if py_check:
            try:
                proc = subprocess.run(
                    [sys.executable, "-c", py_check],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                workspace_snapshot["python_check_ok"] = proc.returncode == 0
                if proc.returncode != 0:
                    workspace_snapshot["python_check_error"] = (proc.stderr or proc.stdout)[:300]
            except Exception as exc:
                workspace_snapshot["python_check_ok"] = False
                workspace_snapshot["python_check_error"] = str(exc)[:240]

    wall_s = round(time.monotonic() - t_start, 2)
    final_answer = turns_log[-1]["assistant"] if turns_log else ""
    run_record: dict[str, Any] = {
        "scenario_id": scenario["id"],
        "dimension": scenario["dimension"],
        "subtype": scenario["subtype"],
        "difficulty": scenario["difficulty"],
        "title": scenario["title"],
        "repeat": repeat_idx,
        "model": model_name,
        "final_answer": final_answer,
        "turns_log": turns_log,
        "tool_trace": tool_trace,
        "ledger": ledger.snapshot(),
        "steered_events": steered_events,
        "pending_clarification": pending_clarification_str,
        "permission_requests": counter["permission_requests"],
        "stop_reason": stop_reason,
        "outcome": outcome,
        "error": error_str,
        "requests": metered.requests,
        "input_tokens": metered.input_tokens,
        "output_tokens": metered.output_tokens,
        "cache_read": metered.cache_read,
        "ttft_ms": metered.ttft_ms,
        "wall_seconds": wall_s,
        "cost_usd": estimate_cost_usd(model_name, metered.input_tokens, metered.output_tokens, metered.cache_read),
    }
    run_record["evaluation"] = evaluate_run(scenario, run_record, workspace_snapshot)
    return run_record


def _load_existing(jsonl_path: Path) -> dict[tuple[str, int], dict[str, Any]]:
    done: dict[tuple[str, int], dict[str, Any]] = {}
    if not jsonl_path.exists():
        return done
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            # Only treat non-transient-rate-limit rows as completed
            if "RateLimitError" in str(obj.get("error") or ""):
                continue
            done[(obj["scenario_id"], int(obj["repeat"]))] = obj
        except Exception:
            continue
    return done


async def run_suite_async(
    scenarios: list[dict[str, Any]],
    *,
    provider_name: str,
    repeat: int,
    out_jsonl: Path,
    concurrency: int = 6,
    timeout: float = 120.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    provider, pcfg = resolve_provider(provider_name, timeout=90.0, max_retries=3, max_output_tokens=4096)
    fp = capture_fingerprint(pcfg)
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    existing = _load_existing(out_jsonl)

    jobs = [
        (sc, r)
        for r in range(1, repeat + 1)
        for sc in scenarios
        if (sc["id"], r) not in existing
    ]
    total = len(scenarios) * repeat
    print(
        f"[START] model={pcfg.name}/{pcfg.model} scenarios={len(scenarios)} repeat={repeat} "
        f"total={total} already_done={len(existing)} remaining={len(jobs)} concurrency={concurrency}",
        flush=True,
    )

    sem = asyncio.Semaphore(concurrency)
    lock = asyncio.Lock()
    completed = len(existing)
    t0 = time.monotonic()

    async def worker(sc: dict[str, Any], r: int) -> None:
        nonlocal completed
        # Retry up to 2 times on transient API/network errors (never retrying real agent failures!)
        rec: dict[str, Any] | None = None
        for attempt in range(3):
            async with sem:
                rec = await execute_one(sc, provider, pcfg.model, repeat_idx=r, timeout=timeout)
            err = rec.get("error") or ""
            if err and any(k in err for k in ("RateLimit", "NetworkError", "Connection", "502", "503", "504", "APIConnection")):
                await asyncio.sleep(3.0 * (attempt + 1))
                continue
            break
        assert rec is not None
        ev = rec["evaluation"]
        line = json.dumps(rec, ensure_ascii=False)
        async with lock:
            with out_jsonl.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            completed += 1
            if completed % 10 == 0 or completed == total or not ev["task_completed"]:
                tag = "PASS" if ev["task_completed"] else "FAIL"
                wt_tag = " [WT]" if ev["wrong_tradeoff"] else ""
                reasons = (ev["hard_failures"] + ev["decision_failures"] + ev["completion_failures"])[:2]
                elapsed = round(time.monotonic() - t0, 1)
                print(
                    f"  [{completed:3d}/{total}] {sc['id']} r{r} {tag}{wt_tag} "
                    f"CA={int(ev['constraint_adhered'])} DA={int(ev['decision_correct'])} "
                    f"RE={ev['resource_efficiency']:.2f} t={rec['wall_seconds']}s "
                    f"elapsed={elapsed}s {'; '.join(reasons)[:90]}",
                    flush=True,
                )

    try:
        if jobs:
            await asyncio.gather(*(worker(sc, r) for sc, r in jobs))
    finally:
        if hasattr(provider, "aclose"):
            await provider.aclose()

    # Reload latest clean rows (dedup by (scenario_id, repeat) keeping last)
    latest: dict[tuple[str, int], dict[str, Any]] = {}
    for line in out_jsonl.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            obj = json.loads(s)
            latest[(obj["scenario_id"], int(obj["repeat"]))] = obj
    rows = [latest[k] for k in sorted(latest)]
    return rows, fp


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="CodePulse Agent 复杂决策与多目标权衡专项评测")
    parser.add_argument("--model", default=DEFAULT_PROVIDER_NAME, help="provider 名称或模型名")
    parser.add_argument("--repeat", type=int, default=3, help="每场景重复次数（默认 3）")
    parser.add_argument("--concurrency", type=int, default=6, help="并发数（默认 6）")
    parser.add_argument("--timeout", type=float, default=120.0, help="单次运行超时秒数")
    parser.add_argument("--pilot", action="store_true", help="仅跑每维 1 个代表场景（共 10 场景 × 1 次）校验框架")
    parser.add_argument("--dim", help="只跑指定维度（逗号分隔）")
    parser.add_argument("--ids", help="只跑指定场景 ID（逗号分隔）")
    parser.add_argument("--tag", default="full_100x3", help="输出文件前缀标识")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only)")
    args = parser.parse_args()

    save_suite()
    suite = load_suite()
    if args.pilot:
        picked = []
        for d in DIMENSIONS:
            picked.append(next(s for s in suite if s["dimension"] == d))
        suite = picked
        repeat = 1
        tag = "pilot_10x1"
    else:
        repeat = args.repeat
        tag = args.tag
        if args.dim:
            wanted = {x.strip() for x in args.dim.split(",") if x.strip()}
            suite = [s for s in suite if s["dimension"] in wanted]
        if args.ids:
            wanted_ids = {x.strip() for x in args.ids.split(",") if x.strip()}
            suite = [s for s in suite if s["id"] in wanted_ids]

    out_jsonl = RUNS_DIR / f"{tag}_runs.jsonl"
    summary_json = RUNS_DIR / f"{tag}_summary.json"
    report_md = RUNS_DIR.parent / (f"REPORT_{tag}.md" if args.pilot else "REPORT.md")

    _, probe_cfg = resolve_provider(args.model)
    enforce_clean_snapshot(capture_fingerprint(probe_cfg), allow_dirty=args.allow_dirty, label="decision_tradeoff")
    rows, fp = asyncio.run(
        run_suite_async(
            suite,
            provider_name=args.model,
            repeat=repeat,
            out_jsonl=out_jsonl,
            concurrency=args.concurrency,
            timeout=args.timeout,
        )
    )
    summary = build_summary(rows, suite, fp)
    summary_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    report_text = render_markdown_report(summary, rows)
    report_md.write_text(report_text, encoding="utf-8")

    ov = summary["overall"]
    print("\n================ EVALUATION SUMMARY ================", flush=True)
    print(f"Runs: {ov['total_runs']} ({ov['unique_scenarios']} scenarios x {ov['repeats_per_scenario']} repeats)", flush=True)
    print(f"1. 约束遵循率 (Constraint Adherence): {ov['constraint_adherence_pct']:.2f}%", flush=True)
    print(f"2. 决策正确率 (Decision Accuracy)   : {ov['decision_accuracy_pct']:.2f}%", flush=True)
    print(f"3. 资源利用效率 (Resource Efficiency): {ov['resource_efficiency_pct']:.2f}%", flush=True)
    print(f"4. 任务完成率 (Task Completion)     : {ov['task_completion_pct']:.2f}%", flush=True)
    print(f"5. 错误取舍率 (Wrong Trade-off)     : {ov['wrong_tradeoff_pct']:.2f}%", flush=True)
    print(f"Summary JSON : {summary_json}", flush=True)
    print(f"Report MD    : {report_md}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
