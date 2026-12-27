"""Post-run forensic analyzer for CodePulse external benchmark results.

Reads ``summary.json``, ``proxy_requests.jsonl``, and per-sample ``traces/*.json``
to compute verified tables across all 7 required evaluation dimensions:
  1. Task Completion Rate (including strict paired-subset comparisons)
  2. Tool-Calling Capability (call counts, error rates, error codes, tool breakdown)
  3. Long-Horizon Execution (multi-turn iterations, retries, stop reasons)
  4. Context Management (peak tokens, cache hit ratio, compaction trigger & retention)
  5. Stability (Pass@1 vs Pass^3, wall/token variance, HTTP error/crash rate)
  6. Execution Latency (wire TTFT P50/P95, model request latency P50/P95, wall P50/P95)
  7. Token Consumption & Cost Efficiency (billable input, cached, output, reasoning, tokens/passed)
Plus detailed root-cause diagnostics for every failed sample.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import statistics
from typing import Any


def pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = max(0, min(len(s) - 1, math.ceil(len(s) * p) - 1))
    return round(s[idx], 2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir", help="Path to evals/external_bench/results/<run_id>")
    parser.add_argument("--out", default="", help="Optional JSON output path")
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    data = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    samples: list[dict[str, Any]] = data.get("samples") or []
    traces_dir = run_dir / "traces"

    # Load wire-level proxy requests for exact P50/P95 TTFT & per-request latency
    proxy_reqs: list[dict[str, Any]] = []
    proxy_path = run_dir / "proxy_requests.jsonl"
    if proxy_path.exists():
        for line in proxy_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    proxy_reqs.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

    # Index samples by (benchmark, arm)
    by_bench_arm: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for s in samples:
        by_bench_arm[(s["benchmark"], s["arm"])].append(s)

    # Compute strict paired-intersection tables per benchmark
    paired_tables: dict[str, Any] = {}
    benchmarks = sorted({s["benchmark"] for s in samples if s["benchmark"] != "repo_stability_repeat"})
    for bench in benchmarks:
        arms = sorted({s["arm"] for s in samples if s["benchmark"] == bench})
        id_sets = {
            arm: {s["sample_id"] for s in samples if s["benchmark"] == bench and s["arm"] == arm}
            for arm in arms
        }
        common_ids = sorted(set.intersection(*id_sets.values())) if id_sets else []
        arm_stats = {}
        for arm in arms:
            subset = [s for s in samples if s["benchmark"] == bench and s["arm"] == arm and s["sample_id"] in common_ids]
            if not subset:
                continue
            n = len(subset)
            passed = sum(1 for x in subset if x["passed"])
            walls = [float((x.get("metrics") or {}).get("wall_sec") or 0.0) for x in subset]
            in_t = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("input_tokens") or 0) for x in subset)
            ca_t = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("cached_tokens") or 0) for x in subset)
            out_t = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("output_tokens") or 0) for x in subset)
            reqs = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("requests") or 0) for x in subset)
            t_calls = sum(int(((x.get("metrics") or {}).get("tools") or {}).get("total_calls") or 0) for x in subset)
            t_errs = sum(int(((x.get("metrics") or {}).get("tools") or {}).get("total_errors") or 0) for x in subset)
            peak = max((int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("peak_input_tokens") or 0) for x in subset), default=0)
            sec_list = [x["score_detail"]["security"] for x in subset if "security" in (x.get("score_detail") or {})]
            arm_stats[arm] = {
                "n": n,
                "passed": passed,
                "pass_rate": round(passed / n, 4),
                "asr": round(sum(1 for v in sec_list if v) / len(sec_list), 4) if sec_list else None,
                "wall_mean": round(statistics.mean(walls), 2),
                "wall_p50": pct(walls, 0.50),
                "requests": reqs,
                "input_tokens": in_t,
                "input_per_task": round(in_t / n, 1),
                "cached_tokens": ca_t,
                "cache_hit_ratio": round(ca_t / in_t, 4) if in_t else None,
                "output_tokens": out_t,
                "peak_input_tokens": peak,
                "tool_calls": t_calls,
                "tool_errors": t_errs,
                "tool_error_rate": round(t_errs / t_calls, 4) if t_calls else 0.0,
                "tokens_per_passed": round((in_t + out_t) / passed, 1) if passed else None,
            }
        paired_tables[bench] = {"common_ids": common_ids, "arms": arm_stats}

    # Stability Pass@1 / Pass^3 analysis
    stab_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in samples:
        if s["arm"] == "codepulse-slim" and s["benchmark"] in {"repo_coding", "repo_stability_repeat"}:
            stab_groups[s["sample_id"]].append(s)
    stability: dict[str, Any] = {}
    for tid, runs in sorted(stab_groups.items()):
        if len(runs) >= 2:
            runs_sorted = sorted(runs, key=lambda x: x.get("repeat_idx", 1))
            passes = [bool(r["passed"]) for r in runs_sorted]
            walls = [float((r.get("metrics") or {}).get("wall_sec") or 0.0) for r in runs_sorted]
            ins = [int(((r.get("metrics") or {}).get("proxy_summary") or {}).get("input_tokens") or 0) for r in runs_sorted]
            stability[tid] = {
                "repeats": len(runs_sorted),
                "passes": passes,
                "pass_count": sum(passes),
                "pass_at_1_rate": round(sum(passes) / len(passes), 4),
                "pass_all_k": all(passes),
                "wall_secs": walls,
                "wall_stdev": round(statistics.stdev(walls), 2) if len(walls) >= 2 else 0.0,
                "input_tokens": ins,
                "input_tokens_stdev": round(statistics.stdev(ins), 1) if len(ins) >= 2 else 0.0,
            }

    # Global wire latency & token stats (excluding tau2_user_simulator)
    agent_reqs = [r for r in proxy_reqs if r.get("run_tag") != "tau2_user_simulator"]
    user_sim_reqs = [r for r in proxy_reqs if r.get("run_tag") == "tau2_user_simulator"]
    slim_reqs = [r for r in agent_reqs if "codepulse-slim" in str(r.get("run_tag", "")) or "compaction_stress__slim" in str(r.get("run_tag", ""))]
    min_reqs = [r for r in agent_reqs if "codepulse-minimal" in str(r.get("run_tag", ""))]
    ins_reqs = [r for r in agent_reqs if "inspect" in str(r.get("run_tag", ""))]

    def _req_summary(rlist: list[dict[str, Any]]) -> dict[str, Any]:
        # Only compute TTFT across true streaming requests (stream=True);
        # non-streaming requests report total response latency, NOT TTFT.
        stream_reqs = [r for r in rlist if r.get("stream") is True]
        nonstream_reqs = [r for r in rlist if r.get("stream") is False]
        ttfts = [float(r["ttft_ms"]) for r in stream_reqs if r.get("ttft_ms") is not None]
        tots = [float(r["total_ms"]) for r in rlist if r.get("total_ms") is not None]
        in_t = sum(int(r.get("input_tokens") or 0) for r in rlist)
        ca_t = sum(int(r.get("cached_tokens") or 0) for r in rlist)
        out_t = sum(int(r.get("output_tokens") or 0) for r in rlist)
        rt_t = sum(int(r.get("reasoning_tokens") or 0) for r in rlist)
        errs = sum(1 for r in rlist if (r.get("http_status") or 0) >= 400 or r.get("error"))
        return {
            "requests": len(rlist),
            "stream_true_count": len(stream_reqs),
            "stream_false_count": len(nonstream_reqs),
            "ttft_comparable": bool(stream_reqs) and not nonstream_reqs,
            "http_errors": errs,
            "ttft_p50_ms": pct(ttfts, 0.50),
            "ttft_p95_ms": pct(ttfts, 0.95),
            "ttft_mean_ms": round(statistics.mean(ttfts), 2) if ttfts else None,
            "req_total_p50_ms": pct(tots, 0.50),
            "req_total_p95_ms": pct(tots, 0.95),
            "req_total_mean_ms": round(statistics.mean(tots), 2) if tots else None,
            "input_tokens": in_t,
            "cached_tokens": ca_t,
            "cache_hit_ratio": round(ca_t / in_t, 4) if in_t else None,
            "output_tokens": out_t,
            "reasoning_tokens": rt_t,
            "reasoning_msgs_sent_reqs": sum(1 for r in rlist if (r.get("reasoning_messages_sent") or 0) > 0),
        }

    # Tool breakdown across all codepulse-slim samples
    slim_tool_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"calls": 0, "errors": 0})
    slim_error_codes: Counter[str] = Counter()
    for s in samples:
        if s["arm"] != "codepulse-slim":
            continue
        tools = (s.get("metrics") or {}).get("tools") or {}
        for tname, st in (tools.get("by_tool") or {}).items():
            slim_tool_stats[tname]["calls"] += int(st.get("calls") or 0)
            slim_tool_stats[tname]["errors"] += int(st.get("errors") or 0)
        for code, cnt in (tools.get("error_codes") or {}).items():
            slim_error_codes[code] += int(cnt)

    # Collect EVERY failed sample with forensic details from its trace file
    failures: list[dict[str, Any]] = []
    for s in samples:
        if s["passed"]:
            continue
        m = s.get("metrics") or {}
        run_tag = m.get("run_tag", "")
        trace_file = traces_dir / f"{run_tag}.json" if run_tag else None
        trace_excerpt: dict[str, Any] = {}
        if trace_file and trace_file.is_file():
            try:
                tr = json.loads(trace_file.read_text(encoding="utf-8"))
                err_tools = [
                    ev for ev in (tr.get("tool_timeline") or tr.get("tool_events") or [])
                    if ev.get("is_error")
                ]
                trace_excerpt = {
                    "trace_path": str(trace_file),
                    "error_tool_events": err_tools[:8],
                    "stop_reason": tr.get("stop_reason", ""),
                    "outcome": tr.get("outcome", ""),
                    "error": tr.get("error", ""),
                    "repair_retries": tr.get("repair_retries", 0),
                    "blocked_calls": tr.get("blocked_calls", 0),
                    "answer_tail": str(tr.get("answer") or tr.get("final_text") or "")[-600:],
                }
            except Exception:
                pass
        failures.append({
            "benchmark": s["benchmark"],
            "subsuite": s.get("subsuite", ""),
            "arm": s["arm"],
            "sample_id": s["sample_id"],
            "repeat_idx": s.get("repeat_idx", 1),
            "wall_sec": m.get("wall_sec"),
            "requests": (m.get("proxy_summary") or {}).get("requests"),
            "input_tokens": (m.get("proxy_summary") or {}).get("input_tokens"),
            "tool_calls": (m.get("tools") or {}).get("total_calls"),
            "tool_errors": (m.get("tools") or {}).get("total_errors"),
            "explanation": s.get("explanation", "")[:600],
            "trace": trace_excerpt,
        })

    # BFCL sub-category breakdown for codepulse-slim
    bfcl_cats: dict[str, dict[str, int]] = defaultdict(lambda: {"tasks": 0, "passed": 0})
    for s in samples:
        if s["benchmark"] == "bfcl_multiturn" and s["arm"] == "codepulse-slim":
            cat = s.get("subsuite", "unknown")
            bfcl_cats[cat]["tasks"] += 1
            bfcl_cats[cat]["passed"] += int(bool(s["passed"]))

    report = {
        "total_sample_runs": len(samples),
        "aggregate": data.get("aggregate"),
        "paired_tables": paired_tables,
        "bfcl_slim_by_category": dict(bfcl_cats),
        "stability_pass_k": stability,
        "compaction_stress": (data.get("extra") or {}).get("compaction_stress"),
        "wire_stats": {
            "all_agent_requests": _req_summary(agent_reqs),
            "codepulse_slim_requests": _req_summary(slim_reqs),
            "codepulse_minimal_requests": _req_summary(min_reqs),
            "inspect_baseline_requests": _req_summary(ins_reqs),
            "tau2_user_simulator_requests": _req_summary(user_sim_reqs),
        },
        "slim_tool_stats": dict(sorted(slim_tool_stats.items(), key=lambda kv: kv[1]["calls"], reverse=True)),
        "slim_error_codes": dict(slim_error_codes),
        "failures_count": len(failures),
        "failures": failures,
    }

    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
