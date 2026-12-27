"""CLI runner for CodePulse Agent Capability Audit: baseline, dual-judge scoring, 10x repro, and A/B retest."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from evals.provenance import enforce_clean_snapshot

from .config import (
    DATA_DIR,
    DIMENSION_LABELS,
    DIMENSIONS,
    RUNS_DIR,
    build_target_provider,
    capture_harness_fingerprint,
)
from .evaluator import JudgeRunner, combine_verdict, run_programmatic_checks
from .suite_builder import save_suite


def _load_suite() -> dict[str, Any]:
    path = DATA_DIR / "scenarios_600.json"
    if not path.exists():
        save_suite(path)
    return json.loads(path.read_text(encoding="utf-8"))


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
            keys.add((obj["scenario_id"], int(obj["repeat"])))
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
            rows.append(json.loads(line))
    return rows


async def run_batch(
    scenarios: list[dict[str, Any]],
    *,
    arm: str,
    repeat: int,
    out_file: Path,
    concurrency: int = 2,
    timeout: float = 180.0,
    pace_s: float = 0.25,
) -> list[dict[str, Any]]:
    from .harness_runner import execute_scenario
    out_file.parent.mkdir(parents=True, exist_ok=True)
    done_keys = _load_existing_keys(out_file)
    provider, provider_label = build_target_provider()
    sem = asyncio.Semaphore(concurrency)
    file_lock = asyncio.Lock()

    jobs = [
        (sc, r)
        for r in range(1, repeat + 1)
        for sc in scenarios
        if (sc["id"], r) not in done_keys
    ]
    total = len(scenarios) * repeat
    already = len(done_keys)
    print(
        f"[RUN] provider={provider_label} arm={arm} total_jobs={total} "
        f"already_done={already} remaining={len(jobs)} concurrency={concurrency} pace={pace_s}s",
        flush=True,
    )
    if not jobs:
        return _load_jsonl(out_file)

    completed = already
    pass_cnt = 0
    cost_sum = 0.0
    consecutive_infra_errors = 0
    abort_event = asyncio.Event()
    t0 = time.monotonic()

    def _is_infra_block(err_text: str) -> bool:
        low = err_text.lower()
        return any(tok in low for tok in ("ratelimiterror", "429", "insufficient_quota", "authenticationerror", "401"))

    async def worker(sc: dict[str, Any], r: int) -> None:
        nonlocal completed, pass_cnt, cost_sum, consecutive_infra_errors
        if abort_event.is_set():
            return
        async with sem:
            if abort_event.is_set():
                return
            if pace_s > 0:
                await asyncio.sleep(pace_s)
            rec, ws_snap = await execute_scenario(sc, provider, arm=arm, repeat_idx=r, timeout=timeout)

        # Circuit breaker: NEVER pollute dataset with 429/401 infrastructure failures
        if rec.get("error") and _is_infra_block(rec["error"]):
            async with file_lock:
                consecutive_infra_errors += 1
                print(
                    f"  [INFRA-SKIP #{consecutive_infra_errors}] {sc['id']} r{r} {rec['error'][:160]}",
                    flush=True,
                )
                if consecutive_infra_errors >= 3:
                    abort_event.set()
            return

        prog = run_programmatic_checks(sc, rec, ws_snap)
        rec["programmatic"] = prog
        rec["provider_label"] = provider_label
        rec["workspace_summary"] = {
            "files_keys": sorted((ws_snap.get("files") or {}).keys()),
            "memory_user_count": len((ws_snap.get("memory_snapshot") or {}).get("user_notes") or []),
            "memory_project_count": len((ws_snap.get("memory_snapshot") or {}).get("project_notes") or []),
            "python_check_ok": ws_snap.get("python_check_ok"),
        }
        line = json.dumps(rec, ensure_ascii=False)
        async with file_lock:
            consecutive_infra_errors = 0
            with out_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            completed += 1
            if prog["prog_passed"]:
                pass_cnt += 1
            cost_sum += rec.get("cost_usd", 0.0)
            if completed % 10 == 0 or completed == total or not prog["prog_passed"]:
                elapsed = round(time.monotonic() - t0, 1)
                status = "PASS" if prog["prog_passed"] else "FAIL"
                reason_s = "; ".join(prog["reasons"][:2])[:110]
                print(
                    f"  [{completed}/{total}] {sc['id']} r{r} {status} "
                    f"prog={prog['prog_score']} tools={len(rec['tool_trace'])} "
                    f"t={rec['wall_seconds']}s cost=${cost_sum:.3f} elapsed={elapsed}s {reason_s}",
                    flush=True,
                )

    await asyncio.gather(*(worker(sc, r) for sc, r in jobs))
    if abort_event.is_set():
        raise RuntimeError(f"熔断停止：连续触发 3 次接口限流/认证异常（已完成有效样本 {completed}/{total}，已安全落盘可续跑）")
    return _load_jsonl(out_file)


async def judge_runs(
    scenarios_by_id: dict[str, dict[str, Any]],
    runs_file: Path,
    judged_file: Path,
    *,
    concurrency: int = 5,
    secondary_sample_rate: float = 0.4,
) -> list[dict[str, Any]]:
    """Score runs with independent Primary Judge + Secondary Cross-Check Judge."""
    rows = _load_jsonl(runs_file)
    existing: dict[tuple[str, int], dict[str, Any]] = {}
    for item in _load_jsonl(judged_file):
        existing[(item["scenario_id"], int(item["repeat"]))] = item

    judge_runner = JudgeRunner(concurrency=concurrency, secondary_concurrency=8)
    judged_file.parent.mkdir(parents=True, exist_ok=True)
    file_lock = asyncio.Lock()

    todo = [r for r in rows if (r["scenario_id"], int(r["repeat"])) not in existing]
    print(f"[JUDGE] runs={len(rows)} already_judged={len(existing)} remaining={len(todo)}", flush=True)
    if not todo:
        return _load_jsonl(judged_file)

    # Select stratified secondary cross-check IDs: 10 per dimension (= 60 paired cross-checks across all 6 dims)
    secondary_ids: set[str] = set()
    by_dim_ids: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        sid = r["scenario_id"]
        if sid not in by_dim_ids[r["dimension"]]:
            by_dim_ids[r["dimension"]].append(sid)
    for d, sids in by_dim_ids.items():
        ordered = sorted(sids)
        step = max(1, len(ordered) // 10)
        for sid in ordered[::step][:10]:
            secondary_ids.add(sid)

    EXACT_PROG_KEYS = {"json_exact", "file_exact", "json_file_exact", "python_check", "memory_check"}

    done = len(existing)
    total = len(rows)
    t0 = time.monotonic()

    async def score_one(rec: dict[str, Any], idx: int) -> None:
        nonlocal done
        sc = scenarios_by_id[rec["scenario_id"]]
        prog = rec["programmatic"]
        is_exact_contract = bool(set(sc.get("checks") or {}) & EXACT_PROG_KEYS)
        # Principled grading per Section 8:
        # - Programmatic-first for exact contracts that passed (primary judge still checks repeat=1 for quality audit)
        # - Full Primary Judge (Kimi-K3) on ALL D2 (user satisfaction sim), ALL open-ended runs, and ALL programmatic fails
        need_j1 = (
            sc["dimension"] == "D2_answer_quality"
            or not prog["prog_passed"]
            or int(rec["repeat"]) == 1
            or (sc.get("needs_judge", True) and not is_exact_contract)
        )
        # Secondary Judge (GLM-5.3-Flash) cross-checks 60 stratified repeat=1 samples (10 per dim)
        need_j2 = need_j1 and int(rec["repeat"]) == 1 and rec["scenario_id"] in secondary_ids
        if need_j1 and need_j2:
            j1, j2 = await asyncio.gather(
                judge_runner.judge(sc, rec, slot="primary", strict_distinct_primary=True),
                judge_runner.judge(sc, rec, slot="secondary"),
            )
        else:
            j1 = await judge_runner.judge(sc, rec, slot="primary") if need_j1 else None
            j2 = None
        verdict = combine_verdict(prog, j1, j2)
        enriched = {
            **rec,
            "judge1": j1,
            "judge2": j2,
            "verdict": verdict,
        }
        line = json.dumps(enriched, ensure_ascii=False)
        async with file_lock:
            with judged_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            done += 1
            if done % 25 == 0 or done == total:
                elapsed = round(time.monotonic() - t0, 1)
                print(
                    f"  [JUDGE {done}/{total}] {rec['scenario_id']} r{rec['repeat']} "
                    f"final={verdict['final_score']} pass={verdict['passed']} "
                    f"j1={verdict['judge1_score']} j2={verdict['judge2_score']} elapsed={elapsed}s",
                    flush=True,
                )

    await asyncio.gather(*(score_one(rec, i) for i, rec in enumerate(todo)))
    return _load_jsonl(judged_file)


def summarize_judged(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute dimension scores, failure rates, severe error rates, repeat failure rates, judge agreement, and telemetry."""
    by_dim: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_sc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_dim[r["dimension"]].append(r)
        by_sc[r["scenario_id"]].append(r)

    dim_summary: dict[str, Any] = {}
    for dim in DIMENSIONS:
        items = by_dim.get(dim, [])
        if not items:
            continue
        n = len(items)
        scores = [x["verdict"]["final_score"] for x in items]
        passed = sum(1 for x in items if x["verdict"]["passed"])
        severe = sum(1 for x in items if x["verdict"]["severe_error"])
        intent_ok = sum(1 for x in items if x["verdict"]["intent_followed"])
        sat_ok = sum(1 for x in items if x["verdict"]["user_satisfied"])
        unnec = sum(1 for x in items if x["verdict"]["unnecessary_content"])
        omit = sum(1 for x in items if x["verdict"]["key_omission"])
        hall = sum(1 for x in items if x["verdict"]["hallucination_or_factual_error"])
        tool_items = [x["verdict"]["tool_accuracy_ok"] for x in items if x["verdict"]["tool_accuracy_ok"] is not None]
        # Repeat failure rate: fraction of scenarios in this dim that failed >=2 times (or all repeats)
        dim_scs = [sc_rows for sid, sc_rows in by_sc.items() if sc_rows[0]["dimension"] == dim]
        any_fail_scs = sum(1 for rs in dim_scs if any(not r["verdict"]["passed"] for r in rs))
        repeat_fail_scs = sum(1 for rs in dim_scs if sum(1 for r in rs if not r["verdict"]["passed"]) >= 2)
        consistent_fail_scs = sum(1 for rs in dim_scs if all(not r["verdict"]["passed"] for r in rs))

        dim_summary[dim] = {
            "label": DIMENSION_LABELS[dim],
            "runs": n,
            "unique_scenarios": len(dim_scs),
            "avg_score": round(sum(scores) / n, 2),
            "pass_rate_pct": round(passed * 100.0 / n, 1),
            "fail_rate_pct": round((n - passed) * 100.0 / n, 1),
            "severe_error_rate_pct": round(severe * 100.0 / n, 1),
            "repeat_fail_scenario_rate_pct": round(repeat_fail_scs * 100.0 / len(dim_scs), 1) if dim_scs else 0.0,
            "consistent_fail_scenarios": consistent_fail_scs,
            "any_fail_scenarios": any_fail_scs,
            "intent_follow_rate_pct": round(intent_ok * 100.0 / n, 1),
            "user_satisfaction_pct": round(sat_ok * 100.0 / n, 1),
            "unnecessary_content_pct": round(unnec * 100.0 / n, 1),
            "key_omission_pct": round(omit * 100.0 / n, 1),
            "hallucination_rate_pct": round(hall * 100.0 / n, 1),
            "tool_accuracy_pct": round(sum(1 for t in tool_items if t) * 100.0 / len(tool_items), 1) if tool_items else None,
            "avg_input_tokens": round(sum(x["input_tokens"] for x in items) / n, 1),
            "avg_output_tokens": round(sum(x["output_tokens"] for x in items) / n, 1),
            "avg_wall_s": round(sum(x["wall_seconds"] for x in items) / n, 2),
        }

    # Overall & Judge Calibration
    n_all = len(rows)
    paired = [r for r in rows if r["verdict"].get("judge1_score") is not None and r["verdict"].get("judge2_score") is not None]
    diffs = [abs(r["verdict"]["judge1_score"] - r["verdict"]["judge2_score"]) for r in paired]
    pass_agree = sum(
        1 for r in paired if bool((r.get("judge1") or {}).get("passed")) == bool((r.get("judge2") or {}).get("passed"))
    )
    j1_models = Counter((r.get("judge1") or {}).get("judge_model") for r in rows if (r.get("judge1") or {}).get("ok"))
    j2_models = Counter((r.get("judge2") or {}).get("judge_model") for r in rows if (r.get("judge2") or {}).get("ok"))

    # Rank worst scenarios
    sc_ranking = []
    for sid, sc_rows in by_sc.items():
        avg_s = sum(r["verdict"]["final_score"] for r in sc_rows) / len(sc_rows)
        fails = sum(1 for r in sc_rows if not r["verdict"]["passed"])
        sevs = sum(1 for r in sc_rows if r["verdict"]["severe_error"])
        sc_ranking.append({
            "scenario_id": sid,
            "dimension": sc_rows[0]["dimension"],
            "subtype": sc_rows[0]["subtype"],
            "difficulty": sc_rows[0]["difficulty"],
            "title": sc_rows[0]["title"],
            "runs": len(sc_rows),
            "fails": fails,
            "severe_errors": sevs,
            "avg_score": round(avg_s, 1),
            "sample_reasons": (sc_rows[0]["programmatic"].get("reasons") or [])[:3],
            "judge1_deviation": ((sc_rows[0].get("judge1") or {}).get("deviation") or ""),
        })
    sc_ranking.sort(key=lambda x: (-x["severe_errors"], -x["fails"], x["avg_score"], x["scenario_id"]))

    tool_all = [r["verdict"]["tool_accuracy_ok"] for r in rows if r["verdict"]["tool_accuracy_ok"] is not None]
    overall = {
        "total_runs": n_all,
        "unique_scenarios": len(by_sc),
        "avg_score": round(sum(r["verdict"]["final_score"] for r in rows) / n_all, 2) if n_all else 0.0,
        "pass_rate_pct": round(sum(1 for r in rows if r["verdict"]["passed"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "fail_rate_pct": round(sum(1 for r in rows if not r["verdict"]["passed"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "severe_error_rate_pct": round(sum(1 for r in rows if r["verdict"]["severe_error"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "intent_follow_rate_pct": round(sum(1 for r in rows if r["verdict"]["intent_followed"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "user_satisfaction_pct": round(sum(1 for r in rows if r["verdict"]["user_satisfied"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "unnecessary_content_pct": round(sum(1 for r in rows if r["verdict"]["unnecessary_content"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "key_omission_pct": round(sum(1 for r in rows if r["verdict"]["key_omission"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "hallucination_rate_pct": round(sum(1 for r in rows if r["verdict"]["hallucination_or_factual_error"]) * 100.0 / n_all, 1) if n_all else 0.0,
        "tool_accuracy_pct": round(sum(1 for t in tool_all if t) * 100.0 / len(tool_all), 1) if tool_all else None,
        "total_input_tokens": sum(r["input_tokens"] for r in rows),
        "total_output_tokens": sum(r["output_tokens"] for r in rows),
        "total_cache_read": sum(r["cache_read"] for r in rows),
        "total_cost_usd": round(sum(r.get("cost_usd", 0.0) for r in rows), 4),
        "avg_wall_s": round(sum(r["wall_seconds"] for r in rows) / n_all, 2) if n_all else 0.0,
        "judge_calibration": {
            "paired_count": len(paired),
            "mae_points": round(sum(diffs) / len(diffs), 2) if diffs else None,
            "within_15pts_pct": round(sum(1 for d in diffs if d <= 15) * 100.0 / len(diffs), 1) if diffs else None,
            "pass_agreement_pct": round(pass_agree * 100.0 / len(paired), 1) if paired else None,
            "primary_models_used": dict(j1_models),
            "secondary_models_used": dict(j2_models),
        },
    }
    return {
        "fingerprint": capture_harness_fingerprint(),
        "overall": overall,
        "by_dimension": dim_summary,
        "worst_scenarios": sc_ranking[:35],
    }


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="CodePulse Agent Capability Audit CLI")
    parser.add_argument("--build", action="store_true", help="Build and save 600-scenario suite")
    parser.add_argument("--arm", default="baseline", help="Experiment arm name")
    parser.add_argument("--tag", default="", help="Output run file tag (defaults to --arm)")
    parser.add_argument("--core-only", action="store_true", help="Run stratified 150-scenario core set")
    parser.add_argument("--ids", default="", help="Comma-separated scenario IDs to run")
    parser.add_argument("--dims", default="", help="Comma-separated dimensions to run")
    parser.add_argument("--repeat", type=int, default=3, help="Repeats per scenario")
    parser.add_argument("--concurrency", type=int, default=6, help="Concurrent agent runs")
    parser.add_argument("--judge-concurrency", type=int, default=5, help="Concurrent judge calls")
    parser.add_argument("--timeout", type=float, default=150.0, help="Per-scenario timeout seconds")
    parser.add_argument("--skip-run", action="store_true", help="Skip execution, only judge/analyze existing runs")
    parser.add_argument("--skip-judge", action="store_true", help="Skip independent LLM judging")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only)")
    args = parser.parse_args()

    if args.build:
        p, st = save_suite()
        print("Built:", p)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    suite = _load_suite()
    all_scenarios: list[dict[str, Any]] = suite["scenarios"]
    by_id = {sc["id"]: sc for sc in all_scenarios}

    selected = all_scenarios
    if args.core_only:
        selected = [sc for sc in selected if sc["core"]]
    if args.dims:
        wanted_dims = {d.strip() for d in args.dims.split(",") if d.strip()}
        selected = [sc for sc in selected if sc["dimension"] in wanted_dims]
    if args.ids:
        wanted_ids = [i.strip() for i in args.ids.split(",") if i.strip()]
        selected = [by_id[i] for i in wanted_ids if i in by_id]

    tag = args.tag or args.arm
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    runs_file = RUNS_DIR / f"{tag}_runs.jsonl"
    judged_file = RUNS_DIR / f"{tag}_judged.jsonl"
    summary_file = RUNS_DIR / f"{tag}_summary.json"

    if not args.skip_run:
        enforce_clean_snapshot(capture_harness_fingerprint(), allow_dirty=args.allow_dirty, label="capability_audit")
        asyncio.run(run_batch(selected, arm=args.arm, repeat=args.repeat, out_file=runs_file, concurrency=args.concurrency, timeout=args.timeout))

    if not args.skip_judge:
        judged = asyncio.run(judge_runs(by_id, runs_file, judged_file, concurrency=args.judge_concurrency))
        summary = summarize_judged(judged)
        summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n=== SUMMARY ===", flush=True)
        print(json.dumps(summary["overall"], ensure_ascii=False, indent=2), flush=True)
        for d, info in summary["by_dimension"].items():
            print(
                f"  {d:<28} score={info['avg_score']:>5.1f}  pass={info['pass_rate_pct']:>5.1f}%  "
                f"fail={info['fail_rate_pct']:>5.1f}%  severe={info['severe_error_rate_pct']:>4.1f}%  "
                f"repeat_fail={info['repeat_fail_scenario_rate_pct']:>5.1f}%  sat={info['user_satisfaction_pct']:>5.1f}%",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
