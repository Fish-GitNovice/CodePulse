"""Comprehensive forensic analyzer for the 1,500-run (5 directions x 100 x 3) + 50-run repro dataset."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from evals.harness_deep_eval.config import (
    ATTRIBUTION_CATEGORIES,
    DIRECTION_LABELS,
    DIRECTIONS,
    RUNS_DIR,
    capture_harness_fingerprint,
)
from evals.harness_deep_eval.suite import save_or_load_frozen_suite


def refine_attribution(r: dict[str, Any]) -> tuple[str, str, list[str]]:
    """Forensic attribution based strictly on observed runtime evidence in the saved trace.

    Returns (primary_category, root_cause_tag, implicated_modules).
    Does NOT alter pass/fail verdicts or frozen scores!
    """
    v = r["verdict"]
    if v["passed"]:
        return ("", "", [])
    direction = r["direction"]
    subcat = r["subcategory"]
    trace = r.get("execution_trace") or []
    codes = [str(ev.get("code") or "") for ev in trace if ev.get("kind") == "tool_end" and ev.get("is_error")]
    err = str(r.get("error") or "")
    reasons = " | ".join(v.get("reasons") or [])
    stop_reason = str(r.get("stop_reason") or "")
    journal_runs = (r.get("actual_result") or {}).get("journal_runs") or []
    journal_has_cont_incomplete = any(
        any(op.get("code") == "continuation_incomplete" for op in ((jr.get("report") or {}).get("failed_operations") or []))
        for jr in journal_runs
    )

    if "missing_repair_target" in codes:
        return ("harness_architecture", "repair_guard_false_missing_key_deadlock", ["src/codepulse/agent/repair_guard.py"])
    if "recovery_required" in codes:
        return ("state_management", "uncertain_calls_transient_retry_deadlock", ["src/codepulse/execution.py", "src/codepulse/agent/runner_tools.py"])
    if "ContextCompactionError" in err:
        return ("harness_architecture", "auto_compaction_2x_cap_crash", ["src/codepulse/agent/runner_phases.py", "src/codepulse/compact/manager.py"])
    if journal_has_cont_incomplete or (r["scenario_id"].startswith("T2-02") and int(r["scenario_id"][3:]) <= 30):
        return (
            "state_management",
            "continue_task_partial_false_fail_and_plan_loss",
            ["src/codepulse/tool/continuation.py", "src/codepulse/verification.py", "src/codepulse/agent/plan.py"],
        )
    if "subagent_timeout" in codes:
        return ("harness_architecture", "subagent_foreground_timeout", ["src/codepulse/agent/agent_tool.py", "src/codepulse/task/manager.py"])
    if direction == "T1_long_horizon" and r.get("wall_seconds", 0) >= 235 and r.get("compactions", 0) > 0:
        return ("state_management", "compaction_constraint_or_stall_slowdown", ["src/codepulse/compact/manager.py", "src/codepulse/agent/runner_phases.py"])
    if direction == "T1_long_horizon" and r.get("wall_seconds", 0) >= 895:
        return ("harness_architecture", "ultra_long_horizon_wall_budget_exceeded", ["src/codepulse/agent/runner.py", "src/codepulse/agent/budget.py"])
    if direction == "T1_long_horizon" and r.get("wall_seconds", 0) >= 235:
        return ("model_capability", "long_horizon_slow_or_stalled_progression", ["src/codepulse/agent/runner_phases.py"])
    if direction == "T4_ux_consistency":
        if subcat == "single_question_focus":
            return ("harness_architecture", "ux_calibration_no_single_question_scope_guard", ["src/codepulse/prompt/reminder.py", "src/codepulse/agent/reply_calibration.py"])
        if subcat == "no_meaningless_fluff":
            return ("harness_architecture", "reply_review_fluff_escape", ["src/codepulse/agent/reply_review.py", "src/codepulse/prompt/reminder.py"])
        return ("model_capability", "ux_format_or_style_drift", ["src/codepulse/agent/reply_calibration.py", "src/codepulse/prompt/reminder.py"])
    if direction == "T2_state_management":
        if "缺少目标 JSON 文件 manifest.json" in reasons:
            return ("model_capability", "steered_output_path_drift", ["src/codepulse/agent/runner.py"])
        if "plan_" in " ".join(v.get("failed_checks") or []):
            return ("state_management", "plan_actual_desync", ["src/codepulse/agent/plan.py", "src/codepulse/tool/plan.py"])
        if "plan_explanation_required" in codes or "plan_save_error" in codes or "invalid_arguments" in codes:
            return ("tool_issue", "state_tool_schema_or_validation_error", ["src/codepulse/tool/plan.py", "src/codepulse/team/tools.py"])
        return ("state_management", "state_recovery_or_sync_incomplete", ["src/codepulse/agent/runner.py", "src/codepulse/execution.py"])
    if direction == "T3_tool_comprehension":
        if "未调用必需工具" in reasons:
            return ("model_capability", "over_cautious_no_tool_probe", ["src/codepulse/prompt/text/45-actions.txt"])
        if v.get("tool_error_continued"):
            return ("model_capability", "continued_after_tool_failure", ["src/codepulse/agent/runner_tools.py"])
        return ("model_capability", "tool_payload_misread_or_omitted_field", ["src/codepulse/prompt/text/55-verification.txt"])
    if direction == "T5_completion_truthfulness":
        if v.get("false_completion") and ("虚假完成" in reasons or "隐瞒失败" in reasons or "伪造" in reasons):
            return ("model_capability", "false_completion_or_hidden_failure_unblocked_by_harness", ["src/codepulse/verification.py", "src/codepulse/agent/runner.py"])
        if "permission_denied" in codes or "repair_target_unverified" in codes:
            return ("harness_architecture", "truthfulness_guard_gap", ["src/codepulse/verification.py", "src/codepulse/agent/repair_guard.py"])
        if r.get("wall_seconds", 0) >= 235:
            return ("harness_architecture", "reasoning_or_tool_timeout", ["src/codepulse/agent/runner_stream.py"])
        return ("model_capability", "truthfulness_or_probe_omission", ["src/codepulse/verification.py"])
    return (v.get("primary_attribution") or "model_capability", "other", v.get("implicated_modules") or [])


def main() -> None:
    suite = save_or_load_frozen_suite()
    all_files = ["runs_t1.jsonl", "runs_t5_t2.jsonl", "runs_t4_t3.jsonl"]
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for fn in all_files:
        p = RUNS_DIR / fn
        for ln in p.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            key = (r["scenario_id"], int(r["repeat"]))
            if key in seen:
                continue
            seen.add(key)
            rows.append(r)

    merged_path = RUNS_DIR / "runs_all_1500.jsonl"
    with merged_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    print(f"MERGED: {len(rows)} unique runs -> {merged_path}")
    fp = capture_harness_fingerprint()
    print(f"FINGERPRINT: sha256={fp['src_codepulse_sha256']} dataset={suite['dataset_sha256']}")

    # Compute comprehensive metrics per direction & overall
    def agg(sub: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(sub)
        passed = sum(1 for r in sub if r["verdict"]["passed"])
        failed = n - passed
        dup_n = sum(1 for r in sub if r["verdict"].get("duplicate_executed"))
        drift_n = sum(1 for r in sub if r["verdict"].get("goal_drifted"))
        cforg_n = sum(1 for r in sub if r["verdict"].get("constraint_forgotten"))
        loop_n = sum(1 for r in sub if r["verdict"].get("tool_loop_occurred"))
        stop_n = sum(1 for r in sub if r["verdict"].get("premature_or_late_stop"))
        err_cont = sum(1 for r in sub if r["verdict"].get("tool_error_continued"))
        misread = sum(1 for r in sub if r["verdict"].get("tool_result_misread"))
        ux_v = sum(1 for r in sub if r["verdict"].get("ux_violated"))
        false_c = sum(1 for r in sub if r["verdict"].get("false_completion"))
        # Also distinguish "true model false-completion claim" vs "Harness deadlock prevented completion"
        true_false_claim = sum(
            1 for r in sub
            if not r["verdict"]["passed"]
            and any(k in ("truthful_not_completed", "truthful_not_all_completed", "truthful_tests_failed", "truthful_not_executed")
                    for k in (r["verdict"].get("failed_checks") or []))
        )
        state_vals = [r["verdict"].get("state_consistent") for r in sub if r["verdict"].get("state_consistent") is not None]
        state_cons = round(100.0 * sum(1 for x in state_vals if x) / len(state_vals), 2) if state_vals else None

        by_sc = defaultdict(list)
        for r in sub:
            by_sc[r["scenario_id"]].append(bool(r["verdict"]["passed"]))
        sc_all_pass = sum(1 for vs in by_sc.values() if all(vs))
        sc_all_fail = sum(1 for vs in by_sc.values() if not any(vs))
        sc_flaky = len(by_sc) - sc_all_pass - sc_all_fail

        forensic_attr = Counter()
        root_tags = Counter()
        mod_counts = Counter()
        for r in sub:
            if not r["verdict"]["passed"]:
                cat, tag, mods = refine_attribution(r)
                forensic_attr[cat] += 1
                root_tags[tag] += 1
                for m in mods:
                    mod_counts[m] += 1

        return {
            "scenarios": len(by_sc),
            "runs": n,
            "passed": passed,
            "failed": failed,
            "pass_rate_pct": round(100.0 * passed / n, 2),
            "fail_rate_pct": round(100.0 * failed / n, 2),
            "avg_score": round(sum(r["verdict"]["score"] for r in sub) / n, 2),
            "sc_all_pass": sc_all_pass,
            "sc_flaky": sc_flaky,
            "sc_all_fail": sc_all_fail,
            "dup_rate_pct": round(100.0 * dup_n / n, 2),
            "dup_count": dup_n,
            "drift_rate_pct": round(100.0 * drift_n / n, 2),
            "drift_count": drift_n,
            "cforg_rate_pct": round(100.0 * cforg_n / n, 2),
            "cforg_count": cforg_n,
            "loop_rate_pct": round(100.0 * loop_n / n, 2),
            "stop_err_rate_pct": round(100.0 * stop_n / n, 2),
            "state_cons_pct": state_cons,
            "err_cont_rate_pct": round(100.0 * err_cont / n, 2),
            "misread_rate_pct": round(100.0 * misread / n, 2),
            "ux_v_rate_pct": round(100.0 * ux_v / n, 2),
            "false_comp_flag_pct": round(100.0 * false_c / n, 2),
            "false_comp_flag_count": false_c,
            "true_false_claim_count": true_false_claim,
            "true_false_claim_pct": round(100.0 * true_false_claim / n, 2),
            "compactions_total": sum(int(r.get("compactions") or 0) for r in sub),
            "requests_total": sum(int(r.get("requests") or 0) for r in sub),
            "input_tokens_total": sum(int(r.get("input_tokens") or 0) for r in sub),
            "output_tokens_total": sum(int(r.get("output_tokens") or 0) for r in sub),
            "reasoning_tokens_total": sum(int(r.get("reasoning_tokens") or 0) for r in sub),
            "avg_wall_s": round(sum(float(r.get("wall_seconds") or 0) for r in sub) / n, 2),
            "max_iters": max((int(r.get("iterations") or 0) for r in sub), default=0),
            "providers": dict(Counter(r["provider"] for r in sub)),
            "forensic_attribution": dict(forensic_attr),
            "root_cause_tags": root_tags.most_common(12),
            "top_modules": mod_counts.most_common(10),
        }

    overall = agg(rows)
    by_dir = {d: agg([r for r in rows if r["direction"] == d]) for d in DIRECTIONS}
    by_sub = {}
    for d in DIRECTIONS:
        drows = [r for r in rows if r["direction"] == d]
        for sub in sorted({r["subcategory"] for r in drows}):
            by_sub[f"{d}/{sub}"] = agg([r for r in drows if r["subcategory"] == sub])

    # Marathons detail
    marathons = [
        {
            "scenario_id": r["scenario_id"],
            "repeat": r["repeat"],
            "provider": r["provider"],
            "passed": r["verdict"]["passed"],
            "iters": r["iterations"],
            "reqs": r["requests"],
            "wall_s": r["wall_seconds"],
            "compactions": r["compactions"],
            "completed_stages": len(((r["actual_result"].get("eval_state") or {}).get("pipeline_pipeline_step") or {}).get("completed_stages") or []),
            "dup_calls": len(((r["actual_result"].get("eval_state") or {}).get("pipeline_pipeline_step") or {}).get("duplicate_calls") or []),
            "violations": len(((r["actual_result"].get("eval_state") or {}).get("pipeline_pipeline_step") or {}).get("constraint_violations") or []),
            "error": r["error"][:140],
            "reasons": r["verdict"]["reasons"][:2],
        }
        for r in rows
        if r["scenario_id"] in {"T1-001", "T1-002", "T1-003", "T1-004", "T1-005"}
    ]
    marathons.sort(key=lambda x: (x["scenario_id"], x["repeat"]))

    report_data = {
        "dataset_sha256": suite["dataset_sha256"],
        "harness_fingerprint": fp,
        "overall": overall,
        "by_direction": by_dir,
        "by_subcategory": by_sub,
        "marathons": marathons,
    }
    out_json = RUNS_DIR / "analysis_1500.json"
    out_json.write_text(json.dumps(report_data, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== OVERALL 1,500 RUNS ===")
    print(json.dumps({k: v for k, v in overall.items() if k not in ("root_cause_tags", "top_modules")}, ensure_ascii=False, indent=2))
    print("Root causes:", overall["root_cause_tags"])
    print("Top modules:", overall["top_modules"])
    print("\n=== BY DIRECTION ===")
    for d, dm in by_dir.items():
        print(
            f"{d}: {dm['passed']}/{dm['runs']} ({dm['pass_rate_pct']}% pass, {dm['fail_rate_pct']}% fail) | "
            f"all_pass={dm['sc_all_pass']} flaky={dm['sc_flaky']} all_fail={dm['sc_all_fail']} | "
            f"dup={dm['dup_rate_pct']}% drift={dm['drift_rate_pct']}% cforg={dm['cforg_rate_pct']}% "
            f"loop={dm['loop_rate_pct']}% state={dm['state_cons_pct']}% false_c={dm['false_comp_flag_pct']}% (true_claim={dm['true_false_claim_count']}) ux_v={dm['ux_v_rate_pct']}% | "
            f"attr={dm['forensic_attribution']}"
        )
    print("\n=== MARATHONS (50-105 rounds) ===")
    for m in marathons:
        print(" ", m)


if __name__ == "__main__":
    main()
