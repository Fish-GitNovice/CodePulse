"""Reproducible clean re-judging CLI for archived user_simulation and ux_quality runs.

Never mutates original JSONL archives: writes new *_rejudged_clean.jsonl / summary files alongside them.
Uses hardened de-truncated judges (max_output_tokens=8192, calendar_anchor, zhipu excluded).
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for cand in (ROOT, ROOT / "src"):
    if str(cand) not in sys.path:
        sys.path.insert(0, str(cand))

from codepulse.config import load_effective
from codepulse.llm import new_provider

from evals.provenance import (
    RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
    capture_snapshot,
    is_excluded_judge,
)
from evals.blind_eval import ALL_BLIND_SCENARIOS
from evals.user_simulation.analyze import analyze_results, render_per_session_table_md
from evals.user_simulation.judge import judge_session
from evals.user_simulation.scenarios_part1 import SCENARIOS_PART1
from evals.user_simulation.scenarios_part2 import SCENARIOS_PART2
from evals.user_simulation.schema import TurnTrace
from evals.ux_quality.dataset import load_all_scenarios as load_ux_scenarios
from evals.ux_quality.judge import evaluate_with_judge, fuse_scores
from evals.ux_quality.report import aggregate_rows
from evals.ux_quality.schema import ProgrammaticOutcome


def _pick_judge_cfgs(selector: str) -> list[Any]:
    cfg = load_effective(ROOT)
    out: list[Any] = []
    for cand in (selector, "api.scnet.cn-2-2", "api.scnet.cn-2"):
        for p in cfg.providers:
            if (p.name == cand or p.model == cand) and not is_excluded_judge(p.name, p.model):
                if all(x.name != p.name for x in out):
                    out.append(p)
                break
    if not out:
        raise RuntimeError(f"No eligible non-excluded judge provider found for {selector!r}")
    return out


async def _safe_close(obj: Any) -> None:
    for m in ("aclose", "close"):
        fn = getattr(obj, m, None)
        if fn is not None:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            return


async def rejudge_session_jsonl(
    src: Path,
    by_id: dict[str, Any],
    args: argparse.Namespace,
    *,
    label: str,
    out_jsonl: Path,
    out_sum: Path,
    out_md: Path,
) -> None:
    rows = [json.loads(ln) for ln in src.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # Deduplicate src keeping latest per (scenario_id, repeat_index)
    dedup_src = {(r["scenario_id"], int(r["repeat_index"])): r for r in rows}
    rows = [dedup_src[k] for k in sorted(dedup_src)]

    done_keys: set[tuple[str, int]] = set()
    if out_jsonl.exists() and not args.fresh:
        for ln in out_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
                if not (r.get("judge") or {}).get("judge_error") and r.get("dimension_scores"):
                    done_keys.add((r["scenario_id"], int(r["repeat_index"])))
            except (ValueError, KeyError):
                continue

    judge_cfgs = _pick_judge_cfgs(args.judge_model)
    snap = capture_snapshot(ROOT)
    print(f"[rejudge-{label}] rows={len(rows)} resumed={len(done_keys)} judges={[f'{j.name}/{j.model}' for j in judge_cfgs]}", flush=True)

    sem = asyncio.Semaphore(args.concurrency)
    lock = asyncio.Lock()
    todo = [r for r in rows if (r["scenario_id"], int(r["repeat_index"])) not in done_keys]

    async def work(row: dict[str, Any]) -> None:
        sc = by_id[row["scenario_id"]]
        turns = [TurnTrace(**t) for t in row["turns"]]
        j_out: dict[str, Any] = {}
        async with sem:
            for attempt in range(2):
                for jcfg in judge_cfgs:
                    jprov = new_provider(replace(jcfg, timeout=110, max_retries=1, max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS))
                    try:
                        j_out = await judge_session(
                            jprov,
                            sc,
                            turns,
                            row["workspace_checks"],
                            row.get("workspace_diff_summary", ""),
                            timeout=120.0,
                            reference_iso=row.get("started_at"),
                            max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
                        )
                        if not j_out.get("judge_error"):
                            break
                    finally:
                        await _safe_close(jprov)
                if not j_out.get("judge_error"):
                    break
                await asyncio.sleep(3.0 * (attempt + 1))
        new_row = dict(row)
        new_row["original_total_score"] = row.get("total_score")
        new_row["original_judge_model"] = (row.get("judge") or {}).get("judge_model", "")
        new_row["rejudge_snapshot"] = snap
        new_row["judge"] = j_out
        new_row["total_score"] = float(j_out.get("total_score", 0.0) or 0.0)
        new_row["dimension_scores"] = dict(j_out.get("dimension_scores") or {})
        async with lock:
            with out_jsonl.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(new_row, ensure_ascii=False) + "\n")
            print(
                f"  [{label.upper()}] {row['scenario_id']}_r{row['repeat_index']}: "
                f"{float(row.get('total_score') or 0.0):5.1f} -> {new_row['total_score']:5.1f} "
                f"({j_out.get('judge_model')}) err={j_out.get('judge_error','')[:50]}",
                flush=True,
            )

    if todo:
        await asyncio.gather(*(work(r) for r in todo))
    summary = analyze_results(out_jsonl, out_sum)
    out_md.write_text(render_per_session_table_md(summary), encoding="utf-8")
    print(
        f"[rejudge-{label}] DONE avg={summary['scores']['overall_avg_all_runs']} "
        f"stdev={summary['scores']['stdev_all_runs']} min={summary['scores']['min_score']} "
        f"max={summary['scores']['max_score']} unjudged={len(summary['counts']['unjudged_sessions'])} "
        f"judges={summary['counts']['judge_models_used']}",
        flush=True,
    )


async def rejudge_user_simulation(args: argparse.Namespace) -> None:
    src = ROOT / "evals" / "user_simulation" / "results" / args.run_dir / "sessions.jsonl"
    by_id = {s.id: s for s in (SCENARIOS_PART1 + SCENARIOS_PART2)}
    await rejudge_session_jsonl(
        src,
        by_id,
        args,
        label="us",
        out_jsonl=src.with_name("sessions_rejudged_clean.jsonl"),
        out_sum=src.with_name("summary_rejudged_clean.json"),
        out_md=src.with_name("per_session_table_rejudged_clean.md"),
    )


async def rejudge_blind_eval(args: argparse.Namespace) -> None:
    src = ROOT / "evals" / "blind_eval" / "results" / args.run_dir / "sessions.jsonl"
    by_id = {s.id: s for s in ALL_BLIND_SCENARIOS}
    await rejudge_session_jsonl(
        src,
        by_id,
        args,
        label="blind",
        out_jsonl=src.with_name("sessions_judged_clean.jsonl"),
        out_sum=src.with_name("summary_judged_clean.json"),
        out_md=src.with_name("per_session_table_judged_clean.md"),
    )


async def rejudge_ux_batches(args: argparse.Namespace) -> None:
    batches = args.batches or ["exp1_baseline_A", "exp7_v4_benchmark_P", "exp7_v4_holdout_P", "exp7_v4_rest272_P"]
    sc_by_id = {s.id: s for s in load_ux_scenarios()}
    judge_cfgs = _pick_judge_cfgs(args.judge_model)
    snap = capture_snapshot(ROOT)
    print(f"[rejudge-ux] batches={batches} judges={[f'{j.name}/{j.model}' for j in judge_cfgs]}", flush=True)

    sem = asyncio.Semaphore(args.concurrency)
    for b in batches:
        bdir = ROOT / "evals" / "ux_quality" / "results" / b
        src = bdir / "runs.jsonl"
        out_jsonl = bdir / "runs_rejudged_clean.jsonl"
        prog_jsonl = bdir / "runs_rejudged_clean.progress.jsonl"
        out_sum = bdir / "summary_rejudged_clean.json"
        if args.fresh and prog_jsonl.exists():
            prog_jsonl.unlink()

        rows = [json.loads(ln) for ln in src.read_text(encoding="utf-8").splitlines() if ln.strip()]
        cached_ok: dict[tuple[str, str, int], dict[str, Any]] = {}
        for cache_path in (out_jsonl, prog_jsonl):
            if cache_path.exists() and not args.fresh:
                for ln in cache_path.read_text(encoding="utf-8").splitlines():
                    if not ln.strip():
                        continue
                    try:
                        rr = json.loads(ln)
                        if not (rr.get("judge") or {}).get("judge_error"):
                            cached_ok[(rr["scenario_id"], rr["arm"], int(rr["repeat_index"]))] = rr
                    except (ValueError, KeyError):
                        continue

        def _needs_rejudge(r: dict[str, Any]) -> bool:
            if args.all_rows:
                return True
            j = r.get("judge") or {}
            return bool(j.get("judge_error")) or j.get("judge_model") == "zhipu/glm-5.3-flash"

        to_rejudge = [
            r for r in rows
            if _needs_rejudge(r) and (r["scenario_id"], r["arm"], int(r["repeat_index"])) not in cached_ok
        ]
        # Keep clean existing rows that didn't need re-judging
        final_rows: list[dict[str, Any]] = []
        for r in rows:
            key = (r["scenario_id"], r["arm"], int(r["repeat_index"]))
            if key in cached_ok:
                final_rows.append(cached_ok[key])
            elif not _needs_rejudge(r):
                final_rows.append(r)

        print(f"  [{b}] total={len(rows)} kept_clean={len(final_rows)} to_rejudge={len(to_rejudge)}", flush=True)
        write_lock = asyncio.Lock()
        done_cnt = 0

        async def work_one(r: dict[str, Any]) -> dict[str, Any]:
            nonlocal done_cnt
            sc = sc_by_id[r["scenario_id"]]
            pd = r.get("programmatic") or {}
            prog = ProgrammaticOutcome(
                passed_checks=dict(pd.get("passed_checks") or {}),
                failed_reasons=list(pd.get("failed_reasons") or []),
                metrics=dict(pd.get("metrics") or {}),
                char_count=int(pd.get("char_count", len(r.get("final_answer", ""))) or 0),
                sentence_count=int(pd.get("sentence_count", 0) or 0),
                has_preamble=bool(pd.get("has_preamble", False)),
                has_summary=bool(pd.get("has_summary", False)),
                has_extra_advice=bool(pd.get("has_extra_advice", False)),
                has_extra_questions=bool(pd.get("has_extra_questions", False)),
                has_closing_fluff=bool(pd.get("has_closing_fluff", False)),
                has_clarification_question=bool(pd.get("has_clarification_question", False)),
                direct_answer=bool(pd.get("direct_answer", True)),
                length_match=bool(pd.get("length_match", True)),
                unnecessary_content_ratio_est=float(pd.get("unnecessary_content_ratio_est", 0.0) or 0.0),
                repetition_ratio=float(pd.get("repetition_ratio", 0.0) or 0.0),
            )
            j_out = None
            async with sem:
                for attempt in range(2):
                    for jcfg in judge_cfgs:
                        jprov = new_provider(replace(jcfg, timeout=110, max_retries=1, max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS))
                        try:
                            j_out = await evaluate_with_judge(
                                jprov,
                                sc,
                                list(r.get("user_inputs") or []),
                                list(r.get("assistant_outputs") or []),
                                prog,
                                timeout=120.0,
                                max_output_tokens=RECOMMENDED_JUDGE_MAX_OUTPUT_TOKENS,
                            )
                            if not j_out.judge_error:
                                break
                        finally:
                            await _safe_close(jprov)
                    if j_out is not None and not j_out.judge_error:
                        break
                    await asyncio.sleep(3.0 * (attempt + 1))
            assert j_out is not None
            dims, total, flags, reason, basis = fuse_scores(sc, prog, j_out)
            nr = dict(r)
            nr["original_total_score"] = r.get("total_score")
            nr["original_judge_model"] = (r.get("judge") or {}).get("judge_model", "")
            nr["original_judge_error"] = (r.get("judge") or {}).get("judge_error", "")
            nr["rejudge_snapshot"] = snap
            nr["judge"] = j_out.to_dict()
            nr["dimension_scores"] = dims
            nr["total_score"] = total
            nr["failure_flags"] = flags
            nr["failure_reason"] = reason
            nr["scoring_basis"] = basis
            async with write_lock:
                with prog_jsonl.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(nr, ensure_ascii=False) + "\n")
                done_cnt += 1
                if done_cnt % 10 == 0 or done_cnt == len(to_rejudge) or j_out.judge_error:
                    print(
                        f"    [UX {b} {done_cnt}/{len(to_rejudge)}] {r['scenario_id']} r{r['repeat_index']}: "
                        f"{float(r.get('total_score') or 0.0):5.1f} -> {total:5.1f} ({j_out.judge_model}) "
                        f"err={j_out.judge_error[:40]}",
                        flush=True,
                    )
            return nr

        if to_rejudge:
            rejudged = await asyncio.gather(*(work_one(r) for r in to_rejudge))
            final_rows.extend(rejudged)

        # Deduplicate preserving (scenario_id, arm, repeat_index) order
        dedup = {(r["scenario_id"], r["arm"], int(r["repeat_index"])): r for r in final_rows}
        ordered = [dedup[k] for k in sorted(dedup)]
        tmp_out = out_jsonl.with_suffix(".jsonl.tmp")
        tmp_out.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in ordered), encoding="utf-8")
        tmp_out.replace(out_jsonl)
        if prog_jsonl.exists() and not any((x.get("judge") or {}).get("judge_error") for x in ordered):
            prog_jsonl.unlink()
        agg = aggregate_rows(ordered)
        out_sum.write_text(json.dumps({"batch": b, "rejudge_snapshot": snap, "aggregate": agg}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"  [{b}] DONE avg={agg['total_score']} jerr={agg['judge_error_count']} "
            f"judges={agg['judge_models_used']}",
            flush=True,
        )


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Clean de-truncated re-judge runner")
    ap.add_argument("--suite", choices=("user_simulation", "ux_quality", "blind_eval"), required=True)
    ap.add_argument("--run-dir", default="run_20261226")
    ap.add_argument("--batches", nargs="+")
    ap.add_argument("--judge-model", default="api.scnet.cn-7")
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--all-rows", action="store_true", help="Re-judge all rows even if already clean SCNet-Max")
    ap.add_argument("--fresh", action="store_true")
    args = ap.parse_args()
    if args.suite == "user_simulation":
        asyncio.run(rejudge_user_simulation(args))
    elif args.suite == "blind_eval":
        asyncio.run(rejudge_blind_eval(args))
    else:
        asyncio.run(rejudge_ux_batches(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
