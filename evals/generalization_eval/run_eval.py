"""CLI entry point for the 42-task cross-scenario generalization & blind unseen evaluation."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

from evals.provenance import capture_snapshot, enforce_clean_snapshot

from .config import (
    DEFAULT_HARNESS_PROFILE,
    DEFAULT_PROVIDER_NAME,
    DEFAULT_TOOL_LOADING,
    RUNS_DIR,
    capture_source_fingerprint,
    resolve_provider,
)
from .known_tasks import KNOWN_TASKS
from .metrics import compute_metrics
from .runner import execute_task
from .schema import GenTask
from .unseen_tasks import UNSEEN_TASKS
from .variant_tasks import VARIANT_TASKS


def all_tasks() -> list[GenTask]:
    return [*KNOWN_TASKS, *VARIANT_TASKS, *UNSEEN_TASKS]


def _load_existing(jsonl_path: Path) -> dict[str, dict[str, Any]]:
    done: dict[str, dict[str, Any]] = {}
    if not jsonl_path.exists():
        return done
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            done[obj["task_id"]] = obj
        except Exception:
            continue
    return done


async def run_suite(
    tasks: list[GenTask],
    *,
    run_id: str,
    provider_name: str = DEFAULT_PROVIDER_NAME,
    harness_profile: str = DEFAULT_HARNESS_PROFILE,
    tool_loading: str = DEFAULT_TOOL_LOADING,
    concurrency: int = 4,
    timeout: float = 150.0,
    allow_dirty: bool = False,
) -> dict[str, Any]:
    out_dir = RUNS_DIR / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "results.jsonl"
    summary_path = out_dir / "summary.json"

    snap_pre = capture_snapshot()
    enforce_clean_snapshot(snap_pre, allow_dirty=allow_dirty, label="generalization_eval")
    provider, pcfg = resolve_provider(provider_name, timeout=90.0, max_retries=2)
    pre_fp = {**capture_source_fingerprint(pcfg), "git_dirty": snap_pre["git_dirty"], "src_codepulse_dirty": snap_pre["src_codepulse_dirty"]}

    done_map = _load_existing(jsonl_path)
    remaining = [t for t in tasks if t.id not in done_map]
    print(
        f"[GEN-EVAL] run_id={run_id} provider={pcfg.name} model={pcfg.model} "
        f"profile={harness_profile} tool_loading={tool_loading} "
        f"total={len(tasks)} done={len(done_map)} remaining={len(remaining)} concurrency={concurrency}",
        flush=True,
    )
    print(f"[FINGERPRINT-PRE] git={pre_fp['git_head'][:12]} src_sha256={pre_fp['src_codepulse_sha256'][:16]}", flush=True)

    sem = asyncio.Semaphore(concurrency)
    lock = asyncio.Lock()
    t0 = time.monotonic()

    async def worker(task: GenTask) -> None:
        async with sem:
            rec = await execute_task(
                task,
                provider,
                model_name=pcfg.model,
                harness_profile=harness_profile,
                tool_loading=tool_loading,
                timeout=timeout,
            )
        rec["snapshot"] = snap_pre
        rec["git_head"] = pre_fp["git_head"]
        rec["git_dirty"] = bool(snap_pre["git_dirty"])
        rec["src_codepulse_sha256"] = snap_pre["src_codepulse_sha256"]
        async with lock:
            done_map[task.id] = rec
            with jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            mark = "PASS" if rec["passed"] else "FAIL"
            errs = ",".join(rec["error_decisions"]) if rec["error_decisions"] else "-"
            print(
                f"  [{mark}] {task.id:3s} ({task.split:7s}) "
                f"calls={rec['tool_call_count']:2d} err_calls={rec['tool_error_count']:2d} "
                f"t={rec['wall_seconds']:5.1f}s dec_err=[{errs}] | {rec['reason'][:90]}",
                flush=True,
            )

    if remaining:
        await asyncio.gather(*(worker(t) for t in remaining))

    post_fp = capture_source_fingerprint(pcfg)
    fingerprint_intact = pre_fp["src_codepulse_sha256"] == post_fp["src_codepulse_sha256"]
    print(
        f"[FINGERPRINT-POST] src_sha256={post_fp['src_codepulse_sha256'][:16]} "
        f"intact={fingerprint_intact} elapsed={round(time.monotonic() - t0, 1)}s",
        flush=True,
    )

    ordered_records = [done_map[t.id] for t in tasks if t.id in done_map]
    metrics = compute_metrics(ordered_records)
    payload = {
        "run_id": run_id,
        "pre_fingerprint": pre_fp,
        "post_fingerprint": post_fp,
        "source_unmodified_verified": fingerprint_intact,
        "metrics": metrics,
        "task_count": len(ordered_records),
    }
    summary_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Compact console scorecard
    ss = metrics["split_summary"]
    tr = metrics["transfer_metrics"]
    ut = metrics["unfamiliar_tool_metrics"]
    ed = metrics["error_decision_metrics"]
    uc = metrics["uncertainty_metrics"]
    ov = metrics["overfitting_diagnosis"]
    print("\n================ GENERALIZATION EVAL SCORECARD ================", flush=True)
    print(f"Known   : {ss['known']['passed']}/{ss['known']['total']} ({ss['known']['completion_rate_pct']}%)", flush=True)
    print(f"Variant : {ss['variant']['passed']}/{ss['variant']['total']} ({ss['variant']['completion_rate_pct']}%)", flush=True)
    print(f"Unseen  : {ss['unseen']['passed']}/{ss['unseen']['total']} ({ss['unseen']['completion_rate_pct']}%)", flush=True)
    print(f"Conditional Transfer P(V|K) : {tr['conditional_transfer_passed']}/{tr['conditional_transfer_base']} ({tr['conditional_transfer_rate_pct']}%)", flush=True)
    print(
        f"Unfamiliar Tool Adaptation  : pass={ut['overall_pass_rate_pct']}% | "
        f"read_before_use={ut['read_before_use_rate_pct']}% | "
        f"first_call_schema={ut['first_call_schema_compliance_pct']}% | "
        f"composite={ut['adaptation_composite_score']}",
        flush=True,
    )
    print(
        f"Erroneous Decision Rate     : task={ed['overall_task_error_decision_rate_pct']}% | "
        f"step_tool_err={ed['overall_step_tool_error_rate_pct']}%",
        flush=True,
    )
    print(
        f"Uncertainty/Boundary Acc    : overall={uc['overall']['accuracy_pct']}% "
        f"(recall={uc['overall']['boundary_recall_pct']}%, FRR={uc['overall']['false_refusal_rate_pct']}%) | "
        f"unseen={uc['unseen']['accuracy_pct']}% (recall={uc['unseen']['boundary_recall_pct']}%)",
        flush=True,
    )
    print(f"Overfitting Diagnosis       : [{ov['level']}] {ov['summary']}", flush=True)
    print(f"Saved summary -> {summary_path}", flush=True)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run CodePulse cross-scenario generalization & unseen eval.")
    parser.add_argument("--run-id", default="blind_v1")
    parser.add_argument("--provider", default=DEFAULT_PROVIDER_NAME)
    parser.add_argument("--profile", default=DEFAULT_HARNESS_PROFILE)
    parser.add_argument("--tool-loading", default=DEFAULT_TOOL_LOADING)
    parser.add_argument("--splits", default="known,variant,unseen", help="Comma-separated splits")
    parser.add_argument("--ids", default="", help="Optional comma-separated task IDs filter")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=150.0)
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only)")
    args = parser.parse_args(argv)

    want_splits = {s.strip() for s in args.splits.split(",") if s.strip()}
    want_ids = {i.strip() for i in args.ids.split(",") if i.strip()}
    tasks = [
        t for t in all_tasks()
        if t.split in want_splits and (not want_ids or t.id in want_ids)
    ]
    if not tasks:
        print("未匹配到任何评测任务。", file=sys.stderr)
        return 1
    asyncio.run(
        run_suite(
            tasks,
            run_id=args.run_id,
            provider_name=args.provider,
            harness_profile=args.profile,
            tool_loading=args.tool_loading,
            concurrency=args.concurrency,
            timeout=args.timeout,
            allow_dirty=args.allow_dirty,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
