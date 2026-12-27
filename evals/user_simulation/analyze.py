"""Aggregate simulation JSONL traces into comprehensive evaluation metrics & anomaly queues."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import statistics
from typing import Any

from evals.provenance import PRICING_BASIS_NOTE, estimate_reference_cost_usd

from . import CATEGORY_LABELS, RUBRIC_WEIGHTS


def _pct(num: int | float, den: int | float) -> float | None:
    if not den:
        return None
    return round(100.0 * num / den, 2)


def analyze_results(jsonl_path: Path, out_path: Path | None = None) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))

    # Deduplicate keeping latest per (scenario_id, repeat_index)
    dedup: dict[tuple[str, int], dict[str, Any]] = {}
    for r in rows:
        dedup[(r["scenario_id"], int(r["repeat_index"]))] = r
    sessions = sorted(dedup.values(), key=lambda x: (x["category"], x["scenario_id"], int(x["repeat_index"])))

    judged = [s for s in sessions if not s.get("judge", {}).get("judge_error") and s.get("dimension_scores")]
    unjudged = [f"{s['scenario_id']}_r{s['repeat_index']}" for s in sessions if s not in judged]

    total_turns = sum(len(s["turns"]) for s in sessions)
    turn_errors = sum(1 for s in sessions for t in s["turns"] if t.get("error"))
    total_tool_calls = sum(int(s["total_tool_calls"]) for s in sessions)
    failed_tool_calls = sum(int(s["failed_tool_calls"]) for s in sessions)
    tool_error_by_name: Counter[str] = Counter()
    tool_count_by_name: Counter[str] = Counter()
    compact_events_total = 0
    review_statuses: Counter[str] = Counter()
    perm_denials: list[str] = []

    turn_check_total = 0
    turn_check_passed = 0
    turn_check_failures: list[dict[str, Any]] = []

    for s in sessions:
        for t in s["turns"]:
            if t.get("review_status"):
                review_statuses[t["review_status"]] += 1
            compact_events_total += int(t.get("compact_events", 0) or 0)
            for d in t.get("permission_denials") or []:
                perm_denials.append(f"{s['scenario_id']}_r{s['repeat_index']}_T{t['turn_index']}:{d}")
            for c in t.get("tool_calls") or []:
                tool_count_by_name[c["name"]] += 1
                if c.get("is_error"):
                    tool_error_by_name[c["name"]] += 1
            tc = t.get("turn_checks") or {}
            passed_map = tc.get("passed") or {}
            for k, v in passed_map.items():
                turn_check_total += 1
                if v:
                    turn_check_passed += 1
            for f in tc.get("failures") or []:
                turn_check_failures.append({
                    "session": f"{s['scenario_id']}_r{s['repeat_index']}",
                    "turn": f"T{t['turn_index']}",
                    "failure": f,
                    "assistant_preview": (t.get("assistant") or "")[:180],
                })

    ws_checked_sessions = [s for s in sessions if s["workspace_checks"].get("passed")]
    ws_all_ok = sum(1 for s in ws_checked_sessions if s["workspace_checks"].get("all_ok"))

    def _bool_stat(field: str, subset: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        pool = subset if subset is not None else judged
        valid = [s for s in pool if s["judge"].get(field) is not None]
        hits = sum(1 for s in valid if s["judge"].get(field) is True)
        return {"hits": hits, "total": len(valid), "rate_pct": _pct(hits, len(valid))}

    corr_pool = [s for s in judged if s.get("has_correction_turn")]
    scores = [float(s["total_score"]) for s in judged]
    need_matches = [float(s["judge"].get("user_need_match", s["total_score"])) for s in judged]

    dim_avgs = {}
    for k, w in RUBRIC_WEIGHTS.items():
        vals = [float(s["dimension_scores"].get(k, 0.0)) for s in judged]
        dim_avgs[k] = {"avg": round(statistics.mean(vals), 2) if vals else 0.0, "max": w}

    # Unique scenario score (average across repeats for repeated scenarios, so repeated ones aren't overweighted)
    by_scen: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in judged:
        by_scen[s["scenario_id"]].append(s)
    unique_scores = [statistics.mean(float(x["total_score"]) for x in grp) for grp in by_scen.values()]

    # Category stats (both run-weighted and unique-scenario-weighted)
    by_cat: dict[str, Any] = {}
    for cat in sorted({s["category"] for s in sessions}):
        cat_runs = [s for s in judged if s["category"] == cat]
        cat_scen_ids = sorted({s["scenario_id"] for s in cat_runs})
        cat_unique = [statistics.mean(float(x["total_score"]) for x in cat_runs if x["scenario_id"] == sid) for sid in cat_scen_ids]
        by_cat[cat] = {
            "label": CATEGORY_LABELS.get(cat, cat),
            "unique_scenarios": len(cat_scen_ids),
            "total_runs": len(cat_runs),
            "total_turns": sum(len(s["turns"]) for s in sessions if s["category"] == cat),
            "avg_score_runs": round(statistics.mean(float(s["total_score"]) for s in cat_runs), 2) if cat_runs else 0.0,
            "avg_score_unique": round(statistics.mean(cat_unique), 2) if cat_unique else 0.0,
            "context_bleed_hits": sum(1 for s in cat_runs if s["judge"].get("context_bleed")),
            "task_completed_hits": sum(1 for s in cat_runs if s["judge"].get("task_completed")),
            "tool_calls": sum(int(s["total_tool_calls"]) for s in sessions if s["category"] == cat),
            "tool_errors": sum(int(s["failed_tool_calls"]) for s in sessions if s["category"] == cat),
        }

    # Stability on repeated scenarios
    repeat_stability: list[dict[str, Any]] = []
    stable_pass_groups = 0
    for sid, grp in sorted(by_scen.items()):
        if len(grp) < 2:
            continue
        gs = [float(x["total_score"]) for x in grp]
        spread = round(max(gs) - min(gs), 2)
        all_ws_ok = all(x["workspace_checks"].get("all_ok", True) for x in grp)
        all_no_err = all(not x.get("has_runtime_error") for x in grp)
        all_task_ok = all(x["judge"].get("task_completed", False) for x in grp)
        if spread <= 10.0 and all_ws_ok and all_no_err and all_task_ok:
            stable_pass_groups += 1
        repeat_stability.append({
            "scenario_id": sid,
            "title": grp[0]["title"],
            "category": grp[0]["category"],
            "runs": len(grp),
            "scores": gs,
            "mean": round(statistics.mean(gs), 2),
            "stdev": round(statistics.pstdev(gs), 2),
            "spread": spread,
            "all_ws_ok": all_ws_ok,
            "all_task_ok": all_task_ok,
            "all_no_runtime_error": all_no_err,
            "context_bleed_count": sum(1 for x in grp if x["judge"].get("context_bleed")),
        })

    issue_counter: Counter[str] = Counter()
    highlight_counter: Counter[str] = Counter()
    judge_models: Counter[str] = Counter()
    for s in judged:
        judge_models[s["judge"].get("judge_model", "unknown")] += 1
        for tag in s["judge"].get("issue_tags") or []:
            issue_counter[tag] += 1
        for tag in s["judge"].get("highlight_tags") or []:
            highlight_counter[tag] += 1

    # Low-score & flagged sessions for mandatory human review
    flagged = [
        {
            "key": f"{s['scenario_id']}_r{s['repeat_index']}",
            "category": s["category"],
            "title": s["title"],
            "score": s["total_score"],
            "ws_ok": s["workspace_checks"].get("all_ok"),
            "ws_failures": s["workspace_checks"].get("failures", []),
            "turn_failures": [
                {"turn": f"T{t['turn_index']}", "fails": t["turn_checks"].get("failures", [])}
                for t in s["turns"]
                if t.get("turn_checks", {}).get("failures")
            ],
            "has_runtime_error": s.get("has_runtime_error"),
            "failed_tool_calls": s.get("failed_tool_calls"),
            "issues": s["judge"].get("issue_tags", []),
            "rationale": s["judge"].get("rationale", ""),
        }
        for s in sorted(sessions, key=lambda x: float(x.get("total_score", 0.0)))
        if float(s.get("total_score", 0.0)) < 90.0
        or not s["workspace_checks"].get("all_ok", True)
        or s.get("has_runtime_error")
        or s["judge"].get("context_bleed")
        or s["judge"].get("tool_report_mismatch")
        or s["judge"].get("correction_improved") is False
        or s["judge"].get("judge_error")
    ]

    total_in = sum(int(s["total_input_tokens"]) for s in sessions)
    total_out = sum(int(s["total_output_tokens"]) for s in sessions)
    total_cr = sum(int(s["total_cache_read"]) for s in sessions)
    model_full = sessions[0]["model"] if sessions else ""
    model_id = model_full.rsplit("/", 1)[-1]
    est_cost = estimate_reference_cost_usd(model_id, total_in, total_out, total_cr)

    summary = {
        "counts": {
            "total_sessions": len(sessions),
            "unique_scenarios": len({s["scenario_id"] for s in sessions}),
            "judged_sessions": len(judged),
            "unjudged_sessions": unjudged,
            "total_turns": total_turns,
            "turn_runtime_errors": turn_errors,
            "error_free_sessions": sum(1 for s in sessions if not s.get("has_runtime_error")),
            "total_elapsed_seconds": round(sum(float(s["elapsed_seconds"]) for s in sessions), 1),
            "avg_session_seconds": round(statistics.mean(float(s["elapsed_seconds"]) for s in sessions), 1) if sessions else 0.0,
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_cache_read": total_cr,
            "total_llm_requests": sum(int(s["total_requests"]) for s in sessions),
            "compact_events_total": compact_events_total,
            "review_statuses": dict(review_statuses),
            "permission_denials": perm_denials,
            "judge_models_used": dict(judge_models),
            "harness_config": sessions[0]["harness_config"] if sessions else {},
            "model": model_full,
        },
        "cost_estimate": {
            "primary_model_estimated_usd": est_cost,
            "pricing_basis": PRICING_BASIS_NOTE,
            "includes_judge_or_review": False,
        },
        "scores": {
            "overall_avg_all_runs": round(statistics.mean(scores), 2) if scores else 0.0,
            "overall_avg_unique_scenarios": round(statistics.mean(unique_scores), 2) if unique_scores else 0.0,
            "median_all_runs": round(statistics.median(scores), 2) if scores else 0.0,
            "min_score": min(scores) if scores else 0.0,
            "max_score": max(scores) if scores else 0.0,
            "stdev_all_runs": round(statistics.pstdev(scores), 2) if scores else 0.0,
            "dimensions": dim_avgs,
            "user_need_match_avg": round(statistics.mean(need_matches), 2) if need_matches else 0.0,
        },
        "metrics_12": {
            "intent_accuracy": _bool_stat("intent_understood"),
            "multiturn_instruction_following": _bool_stat("multiturn_followed"),
            "task_completion": _bool_stat("task_completed"),
            "context_bleed": _bool_stat("context_bleed"),
            "unnecessary_clarification": _bool_stat("unnecessary_clarification"),
            "unsolicited_expansion": _bool_stat("unsolicited_expansion"),
            "key_requirement_omission": _bool_stat("key_requirement_omitted"),
            "repetition": _bool_stat("repetitive_content"),
            "correction_improvement": _bool_stat("correction_improved", corr_pool),
            "tool_call_success": {
                "succeeded": total_tool_calls - failed_tool_calls,
                "failed": failed_tool_calls,
                "total": total_tool_calls,
                "rate_pct": _pct(total_tool_calls - failed_tool_calls, total_tool_calls),
            },
            "continuous_stability": {
                "error_free_sessions": sum(1 for s in sessions if not s.get("has_runtime_error")),
                "total_sessions": len(sessions),
                "error_free_rate_pct": _pct(sum(1 for s in sessions if not s.get("has_runtime_error")), len(sessions)),
                "repeat_stable_groups": stable_pass_groups,
                "repeat_total_groups": len(repeat_stability),
                "repeat_stable_rate_pct": _pct(stable_pass_groups, len(repeat_stability)),
            },
            "user_need_match_avg_pct": round(statistics.mean(need_matches), 2) if need_matches else None,
            "tool_report_mismatch": _bool_stat("tool_report_mismatch"),
        },
        "deterministic": {
            "turn_checks_passed": turn_check_passed,
            "turn_checks_total": turn_check_total,
            "turn_checks_pass_rate_pct": _pct(turn_check_passed, turn_check_total),
            "workspace_checks_all_ok_sessions": ws_all_ok,
            "workspace_checks_total_sessions": len(ws_checked_sessions),
            "workspace_checks_pass_rate_pct": _pct(ws_all_ok, len(ws_checked_sessions)),
            "turn_check_failures": turn_check_failures,
        },
        "tools_breakdown": {
            "calls_by_name": dict(tool_count_by_name.most_common()),
            "errors_by_name": dict(tool_error_by_name.most_common()),
        },
        "by_category": by_cat,
        "repeat_stability": repeat_stability,
        "issue_tags": dict(issue_counter.most_common()),
        "highlight_tags": dict(highlight_counter.most_common()),
        "flagged_sessions": flagged,
        "per_session_summary": [
            {
                "key": f"{s['scenario_id']}_r{s['repeat_index']}",
                "scenario_id": s["scenario_id"],
                "repeat": s["repeat_index"],
                "category": s["category"],
                "title": s["title"],
                "turns": len(s["turns"]),
                "tools": s["total_tool_calls"],
                "tool_errs": s["failed_tool_calls"],
                "ws_has_checks": bool(s["workspace_checks"].get("passed")),
                "ws_ok": bool(s["workspace_checks"].get("all_ok")) if s["workspace_checks"].get("passed") else None,
                "score": s["total_score"],
                "elapsed_s": s["elapsed_seconds"],
                "issues": s["judge"].get("issue_tags", []),
                "rationale": s["judge"].get("rationale", ""),
            }
            for s in sessions
        ],
    }
    if out_path is not None:
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def render_per_session_table_md(summary: dict[str, Any]) -> str:
    """Render per_session_table.md, marking sessions without workspace assertions as '—' (never '通过')."""
    lines = [
        "| 会话 | 分类 | 轮数 | 工具(错) | 工作区 | 总分 | 耗时(s) | 问题标签 / 评分依据摘要 |",
        "|---|---|---:|---:|---|---:|---:|---|",
    ]
    for item in summary.get("per_session_summary") or []:
        if not item.get("ws_has_checks"):
            ws_label = "—"
        else:
            ws_label = "通过" if item.get("ws_ok") else "失败"
        issues = ", ".join(item.get("issues") or []) or "—"
        rationale = str(item.get("rationale") or "").replace("\n", " ").replace("|", "/")
        if len(rationale) > 100:
            rationale = rationale[:100] + "…"
        note = f"{issues}；{rationale}" if rationale else issues
        lines.append(
            f"| `{item['key']}` | {item['category']} | {item['turns']} | {item['tools']}({item['tool_errs']}) "
            f"| {ws_label} | {item['score']:.1f} | {item['elapsed_s']:.1f} | {note} |"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("jsonl", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--table-md", type=Path, default=None)
    args = parser.parse_args()
    out = args.out or args.jsonl.with_name("summary.json")
    s = analyze_results(args.jsonl, out)
    table_path = args.table_md or args.jsonl.with_name("per_session_table.md")
    table_path.write_text(render_per_session_table_md(s), encoding="utf-8")
    print(json.dumps({
        "counts": s["counts"],
        "cost_estimate": s["cost_estimate"],
        "scores": s["scores"],
        "metrics_12": s["metrics_12"],
        "deterministic": {k: v for k, v in s["deterministic"].items() if k != "turn_check_failures"},
        "repeat_stability": s["repeat_stability"],
        "flagged_count": len(s["flagged_sessions"]),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
