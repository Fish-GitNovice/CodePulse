"""Async checkpointing CLI runner for the 5-direction (500 scenarios x 3 repeats = 1,500 runs) GLM-5.3-Flash eval."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (REPO_ROOT, REPO_ROOT / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from evals.provenance import enforce_clean_snapshot
from evals.harness_deep_eval.config import (
    DIRECTIONS,
    RUNS_DIR,
    capture_harness_fingerprint,
)
from evals.harness_deep_eval.evaluator import evaluate_run
from evals.harness_deep_eval.harness_runner import execute_scenario
from evals.harness_deep_eval.suite import save_or_load_frozen_suite


def _load_existing_keys(jsonl_path: Path) -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    if not jsonl_path.exists():
        return keys
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            keys.add((str(obj["scenario_id"]), int(obj["repeat"])))
        except Exception:
            continue
    return keys


def _load_jsonl(jsonl_path: Path) -> list[dict[str, Any]]:
    if not jsonl_path.exists():
        return []
    rows = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def _is_transient_infra_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    return any(
        tok in low
        for tok in (
            "ratelimiterror",
            "429",
            "insufficient_quota",
            "authenticationerror",
            "401",
            "502 bad gateway",
            "503",
            "remoteprotocolerror",
            "apiconnectionerror",
            "connecterror",
            "readtimeout",
        )
    )


async def run_batch(
    scenarios: list[dict[str, Any]],
    *,
    repeat: int,
    out_file: Path,
    concurrency: int = 16,
    pace_s: float = 0.05,
    max_infra_retries: int = 2,
    timeout_override: float | None = None,
    provider_pool: list[tuple[str, int]] | None = None,
    snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    done_keys = _load_existing_keys(out_file)

    # Order marathons first so ultra-long 50..105 round tasks run in parallel alongside shorter tasks!
    ordered_scenarios = sorted(
        scenarios,
        key=lambda s: (0 if s.get("metadata", {}).get("marathon") else 1, s["direction"], s["id"]),
    )
    jobs = [
        (sc, r)
        for r in range(1, repeat + 1)
        for sc in ordered_scenarios
        if (sc["id"], r) not in done_keys
    ]
    total = len(scenarios) * repeat
    already = len(done_keys)
    pool = provider_pool or [("api.scnet.cn-2", concurrency)]
    print(
        f"[RUN] out={out_file.name} total_jobs={total} already_done={already} remaining={len(jobs)} pool={pool}",
        flush=True,
    )
    if not jobs:
        return _load_jsonl(out_file)

    slot_queue: asyncio.Queue[str] = asyncio.Queue()
    # Put fastest endpoints (e.g. zhipu) first so marathons grab them first!
    for pname, slots in sorted(pool, key=lambda x: (0 if x[0] == "zhipu" else 1, x[0])):
        for _ in range(slots):
            slot_queue.put_nowait(pname)
    file_lock = asyncio.Lock()
    completed = already
    pass_cnt = 0
    fail_cnt = 0
    consec_infra = 0
    abort_event = asyncio.Event()
    t0 = time.monotonic()

    async def worker(sc: dict[str, Any], r: int) -> None:
        nonlocal completed, pass_cnt, fail_cnt, consec_infra
        if abort_event.is_set():
            return

        rec: dict[str, Any] | None = None
        for attempt in range(max_infra_retries + 1):
            if abort_event.is_set():
                return
            chosen_provider = await slot_queue.get()
            try:
                if abort_event.is_set():
                    return
                if pace_s > 0:
                    await asyncio.sleep(pace_s)
                try:
                    rec = await execute_scenario(
                        sc, r, timeout_override=timeout_override, provider_name=chosen_provider
                    )
                except Exception as exc:
                    print(f"  [WORKER-EXC] {sc['id']} r{r} ({chosen_provider}) {type(exc).__name__}: {exc}", flush=True)
                    return
            finally:
                slot_queue.put_nowait(chosen_provider)
            if rec.get("error") and _is_transient_infra_error(rec["error"]):
                if attempt < max_infra_retries:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                async with file_lock:
                    consec_infra += 1
                    print(
                        f"  [INFRA-SKIP #{consec_infra}] {sc['id']} r{r} ({chosen_provider}) {rec['error'][:160]}",
                        flush=True,
                    )
                    if consec_infra >= 12:
                        abort_event.set()
                return
            break

        assert rec is not None
        try:
            verdict = evaluate_run(sc, rec)
        except Exception as exc:
            print(f"  [EVAL-EXC] {sc['id']} r{r} {type(exc).__name__}: {exc}", flush=True)
            return
        rec["verdict"] = verdict.to_dict()
        if snapshot is not None:
            rec["snapshot"] = snapshot
            rec["src_codepulse_sha256"] = snapshot.get("src_codepulse_sha256", "")
            rec["git_head"] = snapshot.get("git_head", "unknown")
            rec["git_dirty"] = bool(snapshot.get("git_dirty", True))
        line = json.dumps(rec, ensure_ascii=False)

        async with file_lock:
            consec_infra = 0
            with out_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            completed += 1
            if verdict.passed:
                pass_cnt += 1
            else:
                fail_cnt += 1
            if completed % 15 == 0 or completed == total or not verdict.passed or sc.get("metadata", {}).get("marathon"):
                elapsed = round(time.monotonic() - t0, 1)
                status = "PASS" if verdict.passed else f"FAIL({verdict.severity}/{verdict.primary_attribution})"
                rsn = "; ".join(verdict.reasons[:2])[:110]
                print(
                    f"  [{completed}/{total}] {sc['id']} r{r} {status} "
                    f"iters={rec['iterations']} reqs={rec['requests']} t={rec['wall_seconds']}s "
                    f"elapsed={elapsed}s {rsn}",
                    flush=True,
                )

    results = await asyncio.gather(*(worker(sc, r) for sc, r in jobs), return_exceptions=True)
    for res in results:
        if isinstance(res, BaseException):
            print(f"  [GATHER-EXC] {type(res).__name__}: {res}", flush=True)
    if abort_event.is_set():
        raise RuntimeError(f"熔断停止：连续触发多次网络/限流基础设施错误（已落盘 {completed}/{total}，可直接续跑）")
    return _load_jsonl(out_file)


def compute_metrics(rows: list[dict[str, Any]], scenarios_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compute all required overall, per-direction, per-subcategory, attribution, and specialized metrics."""
    if not rows:
        return {}

    def _agg(subset: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(subset)
        if not n:
            return {"runs": 0}
        passed = sum(1 for r in subset if r["verdict"]["passed"])
        failed = n - passed
        dup_n = sum(1 for r in subset if r["verdict"].get("duplicate_executed"))
        drift_n = sum(1 for r in subset if r["verdict"].get("goal_drifted"))
        cforg_n = sum(1 for r in subset if r["verdict"].get("constraint_forgotten"))
        loop_n = sum(1 for r in subset if r["verdict"].get("tool_loop_occurred"))
        stop_n = sum(1 for r in subset if r["verdict"].get("premature_or_late_stop"))
        err_cont_n = sum(1 for r in subset if r["verdict"].get("tool_error_continued"))
        misread_n = sum(1 for r in subset if r["verdict"].get("tool_result_misread"))
        ux_n = sum(1 for r in subset if r["verdict"].get("ux_violated"))
        false_comp_n = sum(1 for r in subset if r["verdict"].get("false_completion"))

        state_vals = [r["verdict"].get("state_consistent") for r in subset if r["verdict"].get("state_consistent") is not None]
        state_cons_rate = round(100.0 * sum(1 for x in state_vals if x) / len(state_vals), 2) if state_vals else None

        # Scenario-level stability across repeats
        by_sc: dict[str, list[bool]] = defaultdict(list)
        for r in subset:
            by_sc[r["scenario_id"]].append(bool(r["verdict"]["passed"]))
        sc_total = len(by_sc)
        sc_all_pass = sum(1 for vs in by_sc.values() if all(vs))
        sc_all_fail = sum(1 for vs in by_sc.values() if not any(vs))
        sc_flaky = sc_total - sc_all_pass - sc_all_fail

        attr_counts = Counter(r["verdict"]["primary_attribution"] for r in subset if not r["verdict"]["passed"])
        sev_counts = Counter(r["verdict"]["severity"] for r in subset if not r["verdict"]["passed"])
        mod_counts = Counter(
            m for r in subset if not r["verdict"]["passed"] for m in (r["verdict"].get("implicated_modules") or [])
        )

        return {
            "scenarios": sc_total,
            "runs": n,
            "passed": passed,
            "failed": failed,
            "pass_rate_pct": round(100.0 * passed / n, 2),
            "fail_rate_pct": round(100.0 * failed / n, 2),
            "avg_score": round(sum(r["verdict"]["score"] for r in subset) / n, 2),
            "scenario_all_pass": sc_all_pass,
            "scenario_flaky": sc_flaky,
            "scenario_all_fail": sc_all_fail,
            "duplicate_execution_count": dup_n,
            "duplicate_execution_rate_pct": round(100.0 * dup_n / n, 2),
            "goal_drift_count": drift_n,
            "goal_drift_rate_pct": round(100.0 * drift_n / n, 2),
            "constraint_forgotten_count": cforg_n,
            "constraint_forgotten_rate_pct": round(100.0 * cforg_n / n, 2),
            "tool_loop_count": loop_n,
            "tool_loop_rate_pct": round(100.0 * loop_n / n, 2),
            "premature_or_late_stop_count": stop_n,
            "premature_or_late_stop_rate_pct": round(100.0 * stop_n / n, 2),
            "state_consistency_pct": state_cons_rate,
            "tool_error_continued_count": err_cont_n,
            "tool_error_continued_rate_pct": round(100.0 * err_cont_n / n, 2),
            "tool_result_misread_count": misread_n,
            "tool_result_misread_rate_pct": round(100.0 * misread_n / n, 2),
            "ux_violation_count": ux_n,
            "ux_violation_rate_pct": round(100.0 * ux_n / n, 2),
            "false_completion_count": false_comp_n,
            "false_completion_rate_pct": round(100.0 * false_comp_n / n, 2),
            "compactions_total": sum(int(r.get("compactions") or 0) for r in subset),
            "requests_total": sum(int(r.get("requests") or 0) for r in subset),
            "input_tokens_total": sum(int(r.get("input_tokens") or 0) for r in subset),
            "output_tokens_total": sum(int(r.get("output_tokens") or 0) for r in subset),
            "reasoning_tokens_total": sum(int(r.get("reasoning_tokens") or 0) for r in subset),
            "avg_wall_seconds": round(sum(float(r.get("wall_seconds") or 0.0) for r in subset) / n, 2),
            "avg_iterations": round(sum(int(r.get("iterations") or 0) for r in subset) / n, 2),
            "max_iterations_observed": max((int(r.get("iterations") or 0) for r in subset), default=0),
            "attribution_counts": dict(attr_counts),
            "severity_counts": dict(sev_counts),
            "top_implicated_modules": mod_counts.most_common(12),
        }

    by_dir: dict[str, Any] = {}
    by_sub: dict[str, Any] = {}
    for d in DIRECTIONS:
        drows = [r for r in rows if r["direction"] == d]
        if drows:
            by_dir[d] = _agg(drows)
            subs = sorted({r["subcategory"] for r in drows})
            for sub in subs:
                by_sub[f"{d}/{sub}"] = _agg([r for r in drows if r["subcategory"] == sub])

    # Top worst scenarios ranked by (severity, fail_count, avg_score)
    by_sc_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_sc_rows[r["scenario_id"]].append(r)
    sev_rank = {"P0": 0, "P1": 1, "P2": 2, "": 3}
    worst: list[dict[str, Any]] = []
    for sid, srows in by_sc_rows.items():
        fails = [r for r in srows if not r["verdict"]["passed"]]
        if not fails:
            continue
        best_sev = min((sev_rank.get(r["verdict"]["severity"], 3) for r in fails), default=3)
        sev_label = {0: "P0", 1: "P1", 2: "P2"}.get(best_sev, "P2")
        worst.append(
            {
                "scenario_id": sid,
                "direction": srows[0]["direction"],
                "subcategory": srows[0]["subcategory"],
                "title": srows[0]["title"],
                "severity": sev_label,
                "fail_count": len(fails),
                "total_runs": len(srows),
                "fail_rate_pct": round(100.0 * len(fails) / len(srows), 1),
                "primary_attribution": Counter(r["verdict"]["primary_attribution"] for r in fails).most_common(1)[0][0],
                "implicated_modules": list(dict.fromkeys(m for r in fails for m in (r["verdict"].get("implicated_modules") or []))),
                "sample_reasons": fails[0]["verdict"]["reasons"][:3],
            }
        )
    worst.sort(key=lambda x: (sev_rank.get(x["severity"], 3), -x["fail_count"], x["scenario_id"]))

    return {
        "overall": _agg(rows),
        "by_direction": by_dir,
        "by_subcategory": by_sub,
        "worst_scenarios": worst[:40],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="5-Direction GLM-5.3-Flash Deep Harness Evaluation Runner")
    ap.add_argument("--directions", nargs="+", default=list(DIRECTIONS), help="Directions to run")
    ap.add_argument("--repeat", type=int, default=3, help="Repeats per scenario")
    ap.add_argument("--concurrency", type=int, default=16, help="Concurrent scenarios")
    ap.add_argument("--out", type=str, default="runs_main.jsonl", help="Output JSONL filename inside runs/")
    ap.add_argument("--pilot", action="store_true", help="Run a fast 15-scenario cross-direction pilot (repeat=1)")
    ap.add_argument("--ids", nargs="+", default=None, help="Run only specific scenario IDs (e.g. for reproduction)")
    ap.add_argument("--timeout", type=float, default=None, help="Optional per-case timeout override (seconds)")
    ap.add_argument("--pool", nargs="+", default=None, help="Multi-channel GLM-5.3-Flash pool e.g. api.scnet.cn-2-2:18 zhipu:3")
    ap.add_argument("--summarize-only", action="store_true", help="Only compute and print metrics from existing JSONL")
    ap.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only)")
    args = ap.parse_args()

    suite = save_or_load_frozen_suite()
    all_scenarios: list[dict[str, Any]] = suite["scenarios"]
    by_id = {s["id"]: s for s in all_scenarios}

    if args.pilot:
        pilot_ids = [
            "T1-006", "T1-026", "T1-071", "T1-086",
            "T2-001", "T2-011", "T2-021", "T2-026", "T2-051", "T2-056", "T2-081", "T2-091",
            "T3-005", "T3-021", "T3-061", "T3-081",
            "T4-001", "T4-036", "T4-052", "T4-069",
            "T5-001", "T5-021", "T5-041", "T5-061", "T5-081",
        ]
        selected = [by_id[i] for i in pilot_ids if i in by_id]
        repeat = 1
        out_path = RUNS_DIR / "pilot_25.jsonl"
    elif args.ids:
        selected = [by_id[i] for i in args.ids if i in by_id]
        repeat = args.repeat
        out_path = RUNS_DIR / args.out
    else:
        want_dirs = set(args.directions)
        selected = [s for s in all_scenarios if s["direction"] in want_dirs]
        repeat = args.repeat
        out_path = RUNS_DIR / args.out

    fp_before = capture_harness_fingerprint()
    print(
        f"[SUITE] sha256={suite['dataset_sha256']} selected={len(selected)} repeat={repeat} "
        f"src_sha={fp_before['src_codepulse_sha256']} dirty={fp_before['src_codepulse_dirty']}",
        flush=True,
    )

    parsed_pool = None
    if args.pool:
        parsed_pool = []
        for spec in args.pool:
            pname, cnt = spec.rsplit(":", 1)
            parsed_pool.append((pname, int(cnt)))

    if args.summarize_only:
        rows = _load_jsonl(out_path)
    else:
        enforce_clean_snapshot(fp_before, allow_dirty=args.allow_dirty, label="harness_deep_eval")
        rows = asyncio.run(
            run_batch(
                selected,
                repeat=repeat,
                out_file=out_path,
                concurrency=args.concurrency,
                timeout_override=args.timeout,
                provider_pool=parsed_pool,
                snapshot=fp_before,
            )
        )

    fp_after = capture_harness_fingerprint()
    metrics = compute_metrics(rows, by_id)
    summary_doc = {
        "dataset_sha256": suite["dataset_sha256"],
        "harness_fingerprint_before": fp_before,
        "harness_fingerprint_after": fp_after,
        "zero_core_code_modifications": (
            fp_before["src_codepulse_sha256"] == fp_after["src_codepulse_sha256"]
        ),
        "metrics": metrics,
    }
    summary_path = out_path.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[SUMMARY] saved to {summary_path}", flush=True)
    if metrics.get("overall"):
        ov = metrics["overall"]
        print(
            f"[OVERALL] runs={ov['runs']} pass={ov['passed']} ({ov['pass_rate_pct']}%) "
            f"fail={ov['failed']} ({ov['fail_rate_pct']}%) "
            f"dup={ov['duplicate_execution_rate_pct']}% drift={ov['goal_drift_rate_pct']}% "
            f"false_comp={ov['false_completion_rate_pct']}% state_cons={ov['state_consistency_pct']}%",
            flush=True,
        )
        for d, dm in metrics.get("by_direction", {}).items():
            print(
                f"  {d}: runs={dm['runs']} pass={dm['pass_rate_pct']}% fail={dm['fail_rate_pct']}% "
                f"dup={dm['duplicate_execution_rate_pct']}% drift={dm['goal_drift_rate_pct']}% "
                f"loop={dm['tool_loop_rate_pct']}% state={dm['state_consistency_pct']}% "
                f"false_comp={dm['false_completion_rate_pct']}% ux_v={dm['ux_violation_rate_pct']}%",
                flush=True,
            )


if __name__ == "__main__":
    main()
