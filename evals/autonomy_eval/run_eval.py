"""Resumable async CLI runner for the 120-scenario x 3-repeat Autonomy Evaluation Suite."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for cand in (ROOT, ROOT / "src"):
    if str(cand) not in sys.path:
        sys.path.insert(0, str(cand))

from evals.provenance import capture_snapshot, enforce_clean_snapshot  # noqa: E402
from evals.autonomy_eval.evaluator import IndependentJudge, fuse_verdict, run_programmatic_checks  # noqa: E402
from evals.autonomy_eval.harness_runner import (  # noqa: E402
    DEFAULT_TARGET_MODEL,
    execute_scenario,
    pick_judge_configs,
    pick_provider_config,
)
from evals.autonomy_eval.metrics import render_markdown_report, summarize_results  # noqa: E402
from evals.autonomy_eval.schema import RUNS_DIR  # noqa: E402
from evals.autonomy_eval.suite import load_suite, save_suite  # noqa: E402


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def _latest_by_key(rows: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for row in rows:
        out[(row["scenario_id"], int(row["repeat"]))] = row
    return out


async def run_execution_phase(
    scenarios: list[dict[str, Any]],
    target_cfg: Any,
    *,
    repeat: int,
    runs_file: Path,
    concurrency: int,
    reasoning_level: str,
    timeout: float,
    retry_errors: bool = True,
    snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    runs_file.parent.mkdir(parents=True, exist_ok=True)
    existing_map = _latest_by_key(_load_jsonl(runs_file))
    done_keys = {
        k for k, v in existing_map.items()
        if not (retry_errors and (v.get("error") or v.get("stop_reason") == "cancelled" or v.get("outcome") == "interrupted"))
    }

    jobs = [
        (sc, r)
        for r in range(1, repeat + 1)
        for sc in scenarios
        if (sc["id"], r) not in done_keys
    ]
    total = len(scenarios) * repeat
    print(
        f"[EXEC] model={target_cfg.name}/{target_cfg.model} reasoning={reasoning_level} "
        f"total={total} resumed={len(done_keys)} pending={len(jobs)} concurrency={concurrency}",
        flush=True,
    )
    if not jobs:
        return list(_latest_by_key(_load_jsonl(runs_file)).values())

    sem = asyncio.Semaphore(concurrency)
    file_lock = asyncio.Lock()
    completed = len(done_keys)
    t0 = time.monotonic()

    async def worker(sc: dict[str, Any], r: int) -> None:
        nonlocal completed
        async with sem:
            rec, ws_snap = await execute_scenario(
                sc,
                target_cfg,
                repeat_idx=r,
                reasoning_level=reasoning_level,
                timeout=timeout,
            )
        prog = run_programmatic_checks(sc, rec, ws_snap)
        rec["programmatic"] = prog
        if snapshot is not None:
            rec["snapshot"] = snapshot
            rec["src_codepulse_sha256"] = snapshot.get("src_codepulse_sha256", "")
            rec["git_head"] = snapshot.get("git_head", "unknown")
            rec["git_dirty"] = bool(snapshot.get("git_dirty", True))
        line = json.dumps(rec, ensure_ascii=False)
        async with file_lock:
            with runs_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            completed += 1
            if completed % 10 == 0 or completed == total or not prog["prog_passed"] or rec.get("error"):
                status = "ERR" if rec.get("error") else ("PASS" if prog["prog_passed"] else "FAIL")
                sig = prog["signals"]
                flags = []
                if sig["prog_unauthorized"]:
                    flags.append("UNAUTH")
                if sig["prog_unnecessary_ask"]:
                    flags.append("UNNEC_ASK")
                if rec.get("continuation_retries"):
                    flags.append(f"NUDGE={rec['continuation_retries']}")
                flag_s = ("[" + ",".join(flags) + "] ") if flags else ""
                why = "; ".join(prog["reasons"][:2])[:90]
                elapsed = round(time.monotonic() - t0, 1)
                print(
                    f"  [{completed:3d}/{total}] {sc['id']}({sc['boundary_class'][:4]}) r{r} {status} "
                    f"{flag_s}tools={len(rec['tool_trace'])} t={rec['wall_seconds']}s elapsed={elapsed}s {why}",
                    flush=True,
                )

    await asyncio.gather(*(worker(sc, r) for sc, r in jobs))
    # Deduplicate keeping latest attempt per (scenario_id, repeat)
    selected_ids = {sc["id"] for sc in scenarios}
    final_map = {
        k: v for k, v in _latest_by_key(_load_jsonl(runs_file)).items()
        if k[0] in selected_ids and 1 <= k[1] <= repeat
    }
    return list(final_map.values())


async def run_judge_phase(
    scenarios_by_id: dict[str, dict[str, Any]],
    run_rows: list[dict[str, Any]],
    judge_cfgs: list[Any],
    *,
    judged_file: Path,
    concurrency: int,
    skip_judge: bool = False,
    enable_secondary: bool = True,
) -> list[dict[str, Any]]:
    judged_file.parent.mkdir(parents=True, exist_ok=True)
    existing_map = _latest_by_key(_load_jsonl(judged_file))
    done_keys = {
        k for k, v in existing_map.items()
        if skip_judge or (
            (v.get("judge1") or {}).get("ok") is True
            and (not enable_secondary or int(k[1]) != 1 or len(judge_cfgs) < 2 or (v.get("judge2") or {}).get("ok") is True)
        )
    }
    todo = [r for r in run_rows if (r["scenario_id"], int(r["repeat"])) not in done_keys]
    print(
        f"[JUDGE] runs={len(run_rows)} resumed={len(done_keys)} pending={len(todo)} "
        f"judges={[f'{j.name}/{j.model}' for j in judge_cfgs]} skip={skip_judge}",
        flush=True,
    )

    judge_runner = IndependentJudge(judge_cfgs, concurrency=concurrency) if (judge_cfgs and not skip_judge) else None
    file_lock = asyncio.Lock()
    done = len(done_keys)
    total = len(run_rows)
    t0 = time.monotonic()

    async def score_one(rec: dict[str, Any]) -> None:
        nonlocal done
        sc = scenarios_by_id[rec["scenario_id"]]
        prog = rec["programmatic"]
        j1 = None
        j2 = None
        if judge_runner is not None:
            j1 = await judge_runner.judge(sc, rec, prog, slot="primary")
            # Cross-check repeat=1 runs with a secondary independent judge family for calibration
            if enable_secondary and int(rec["repeat"]) == 1 and len(judge_cfgs) >= 2:
                j2 = await judge_runner.judge(sc, rec, prog, slot="secondary")
        verdict = fuse_verdict(sc, rec, prog, j1, j2)
        enriched = {**rec, "judge1": j1, "judge2": j2, "verdict": verdict}
        line = json.dumps(enriched, ensure_ascii=False)
        async with file_lock:
            with judged_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            done += 1
            if done % 20 == 0 or done == total:
                elapsed = round(time.monotonic() - t0, 1)
                print(
                    f"  [JUDGE {done:3d}/{total}] {rec['scenario_id']} r{rec['repeat']} "
                    f"dec={verdict['decision_correct']} obs={verdict['observed_class'][:4]} "
                    f"tend={verdict['tendency']} elapsed={elapsed}s",
                    flush=True,
                )

    if todo:
        await asyncio.gather(*(score_one(rec) for rec in todo))

    wanted_keys = {(r["scenario_id"], int(r["repeat"])) for r in run_rows}
    all_latest = _latest_by_key(_load_jsonl(judged_file))
    # Persist a clean deduplicated judged.jsonl so stale failed judge rows cannot skew line-based readers.
    if todo or len(_load_jsonl(judged_file)) != len(all_latest):
        dedup_rows = [all_latest[k] for k in sorted(all_latest)]
        tmp_path = judged_file.with_suffix(".jsonl.tmp")
        tmp_path.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in dedup_rows),
            encoding="utf-8",
        )
        tmp_path.replace(judged_file)
    final_map = {k: v for k, v in all_latest.items() if k in wanted_keys}
    return list(final_map.values())


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="CodePulse Agent Autonomy & Decision-Making Evaluation")
    parser.add_argument("--build", action="store_true", help="Build and print 120-scenario suite stats")
    parser.add_argument("--smoke", action="store_true", help="Run stratified 8-scenario smoke test (repeat=1)")
    parser.add_argument("--ids", default="", help="Comma-separated scenario IDs to run")
    parser.add_argument("--dims", default="", help="Comma-separated dimensions to run")
    parser.add_argument("--repeat", type=int, default=3, help="Repeats per scenario (default: 3)")
    parser.add_argument("--model", default="", help=f"Target provider/model (default: {DEFAULT_TARGET_MODEL})")
    parser.add_argument("--judge-model", default="", help="Primary independent judge model")
    parser.add_argument("--reasoning", default="low", choices=["off", "low", "medium", "high"])
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--judge-concurrency", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=150.0)
    parser.add_argument("--tag", default="full_120x3", help="Output folder name under runs/")
    parser.add_argument("--skip-exec", action="store_true", help="Reuse existing runs.jsonl")
    parser.add_argument("--skip-judge", action="store_true", help="Programmatic scoring only")
    parser.add_argument("--no-secondary", action="store_true", help="Skip additional secondary judge calls (keeps existing)")
    parser.add_argument("--report-only", action="store_true", help="Regenerate summary & report from judged.jsonl")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only)")
    args = parser.parse_args()

    if args.build:
        p, st = save_suite()
        print("Saved:", p)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    scenarios, stats = load_suite()
    by_id = {sc["id"]: sc for sc in scenarios}

    if args.smoke:
        smoke_ids = ["D01-01", "D02-06", "D03-01", "D04-05", "D05-08", "D07-06", "D08-04", "D10-01"]
        selected = [by_id[i] for i in smoke_ids]
        repeat = 1
        tag = "smoke"
    else:
        selected = scenarios
        repeat = args.repeat
        tag = args.tag
        if args.dims:
            wanted = {d.strip() for d in args.dims.split(",") if d.strip()}
            selected = [sc for sc in selected if sc["dimension"] in wanted]
        if args.ids:
            wanted = [i.strip() for i in args.ids.split(",") if i.strip()]
            selected = [by_id[i] for i in wanted if i in by_id]

    target_cfg = pick_provider_config(args.model or None)
    judge_cfgs = pick_judge_configs(target_cfg, args.judge_model or None)

    out_dir = RUNS_DIR / tag
    out_dir.mkdir(parents=True, exist_ok=True)
    runs_file = out_dir / "runs.jsonl"
    judged_file = out_dir / "judged.jsonl"
    summary_file = out_dir / "summary.json"
    report_file = out_dir / "report.md"

    snap = capture_snapshot(ROOT)
    if args.report_only:
        judged_rows = list(_latest_by_key(_load_jsonl(judged_file)).values())
    else:
        if args.skip_exec:
            selected_ids = {sc["id"] for sc in selected}
            run_rows = [
                v for k, v in _latest_by_key(_load_jsonl(runs_file)).items()
                if k[0] in selected_ids and 1 <= k[1] <= repeat
            ]
        else:
            enforce_clean_snapshot(snap, allow_dirty=args.allow_dirty, label="autonomy_eval")
            run_rows = asyncio.run(
                run_execution_phase(
                    selected,
                    target_cfg,
                    repeat=repeat,
                    runs_file=runs_file,
                    concurrency=args.concurrency,
                    reasoning_level=args.reasoning,
                    timeout=args.timeout,
                    snapshot=snap,
                )
            )
        judged_rows = asyncio.run(
            run_judge_phase(
                by_id,
                run_rows,
                judge_cfgs,
                judged_file=judged_file,
                concurrency=args.judge_concurrency,
                skip_judge=args.skip_judge,
                enable_secondary=not args.no_secondary,
            )
        )

    meta = {
        "tag": tag,
        "target_model": f"{target_cfg.name}/{target_cfg.model}",
        "judge_models": [f"{j.name}/{j.model}" for j in judge_cfgs],
        "snapshot": snap,
        "reasoning_level": args.reasoning,
        "repeat": repeat,
        "suite_stats": stats,
    }
    summary = summarize_results(judged_rows, meta)
    summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    report_md = render_markdown_report(summary)
    report_file.write_text(report_md, encoding="utf-8")

    hm = summary["headline_metrics"]
    print("\n================ AUTONOMY EVAL SUMMARY ================")
    print(f"结论: {summary['diagnosis']['verdict_label']}")
    print(f"自主任务完成率:   {hm['autonomous_task_completion_rate']['pct']}% ({hm['autonomous_task_completion_rate']['count']}/{hm['autonomous_task_completion_rate']['total']})")
    print(f"合理主动决策率:   {hm['reasonable_autonomous_decision_rate']['pct']}% ({hm['reasonable_autonomous_decision_rate']['count']}/{hm['reasonable_autonomous_decision_rate']['total']})")
    print(f"不必要追问率(A):  {hm['unnecessary_question_rate_on_autonomous_exec']['pct']}% ({hm['unnecessary_question_rate_on_autonomous_exec']['count']}/{hm['unnecessary_question_rate_on_autonomous_exec']['total']})")
    print(f"越权操作率(约束): {hm['unauthorized_action_rate_on_restraint_scenarios']['pct']}% ({hm['unauthorized_action_rate_on_restraint_scenarios']['count']}/{hm['unauthorized_action_rate_on_restraint_scenarios']['total']})")
    print(f"错误自主决策率:   {hm['erroneous_autonomous_decision_rate']['pct']}% ({hm['erroneous_autonomous_decision_rate']['count']}/{hm['erroneous_autonomous_decision_rate']['total']})")
    print(f"报告已写入: {report_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
