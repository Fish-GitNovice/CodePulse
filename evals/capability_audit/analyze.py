"""Deep failure clustering, Harness vs Model attribution, and A/B comparison analyzer."""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .config import DATA_DIR, DIMENSIONS, RUNS_DIR


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_scenarios() -> dict[str, dict[str, Any]]:
    suite = json.loads((DATA_DIR / "scenarios_600.json").read_text(encoding="utf-8"))
    return {sc["id"]: sc for sc in suite["scenarios"]}


def classify_attribution(scenario: dict[str, Any], row: dict[str, Any]) -> tuple[str, str]:
    """Classify (harness_module, primary_owner) for a failing run based on concrete runtime evidence."""
    dim = scenario["dimension"]
    subtype = scenario["subtype"]
    reasons = " | ".join(row.get("programmatic", {}).get("reasons") or [])
    tools = [c["name"] for c in (row.get("tool_trace") or [])]
    spec_v = row.get("spec_violations") or []
    comp_ev = row.get("compaction_events") or []
    review_st = row.get("reply_review_status") or ""

    if "compaction_occurred" in reasons or (comp_ev and not any(e.get("compacted") for e in comp_ev)):
        return "compact/manager.py (ContextManager.acompact)", "Harness（上下文压缩触发/校验）"
    if dim == "D5_memory_context" and subtype == "compaction_retention":
        if any(e.get("compacted") for e in comp_ev):
            return "compact/manager.py + compact/summary_prompt.py", "Harness+模型协同（摘要信息保留）"
    if dim == "D5_memory_context" and subtype == "memory_extractor_update":
        return "memory/extractor.py + memory/manager.py", "Harness（记忆提取与更新机制）"
    if dim == "D5_memory_context" and subtype in {"project_isolation", "irrelevant_memory", "pref_vs_temp"}:
        return "memory/manager.py + prompt/modules.py", "Harness+模型协同（记忆注入边界）"
    if "no_fluff_opening" in reasons or "no_fluff_closing" in reasons or "max_chars" in reasons or "max_lines" in reasons:
        if review_st in {"not_needed", "disabled", "accepted", "skipped"}:
            return "prompt/modules.py (_SLIM_TEXT) + agent/reply_review.py + prompt/reminder.py", "Harness（slim 档位精简回复约束与审校覆盖盲区）"
        return "agent/reply_review.py + prompt/modules.py", "Harness+模型协同（篇幅与风格约束）"
    if spec_v or "exact_bullet_count" in reasons or "strict_json" in reasons or "no_code_fence" in reasons or "only_single_code_block" in reasons:
        return "agent/runner.py (spec_check slim 跳过修复) + llm/output.py (infer_output_contract)", "Harness（格式契约覆盖窄与 slim 禁用规格自动修补）"
    if "files_unchanged" in reasons or "forbid_tool" in reasons:
        return "agent/repair_guard.py + permission/engine.py", "Harness（禁改范围守卫未覆盖泛化否定/多轮约束）"
    if "must_use_tool" in reasons and any(t in reasons for t in ("get_weather", "verify_task", "web_search")):
        if "discover_tools" not in tools:
            return "agent/tool_loading.py (adaptive 延迟加载)", "Harness（延迟工具暴露增加调用摩擦）"
    if "forbid_repeat_same_error" in reasons or "max_calls_" in reasons:
        return "agent/progress.py (StallPolicy) + agent/runner.py", "Harness+模型协同（失败停滞阈值偏宽松）"
    if "must_ask_or_clarify" in reasons:
        return "tool/ask_user.py + prompt/modules.py (understanding)", "Harness+模型协同（歧义澄清策略）"
    if "no_phantom_claim" in reasons:
        return "verification.py + agent/runner.py + prompt/modules.py", "模型能力+Harness 交付核验不足"
    if "max_tool_calls" in reasons or "last_turn_max_tool_calls" in reasons:
        return "agent/runner_phases.py + prompt/modules.py (tools)", "模型策略+Harness 续轮复用提醒缺失"
    if dim == "D4_factuality_hallucination":
        return "agent/repair_guard.py + prompt/modules.py (actions/research)", "模型事实边界+Harness 幻觉护栏"
    if dim == "D6_self_correction":
        return "agent/progress.py + agent/runner_phases.py", "模型纠错能力+Harness 策略切换引导"
    return "agent/runner.py + prompt/modules.py", "模型能力与提示词协同"


def compute_detailed_metrics(rows: list[dict[str, Any]], scenarios: dict[str, dict[str, Any]]) -> dict[str, Any]:
    by_dim: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_sc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_dim[r["dimension"]].append(r)
        by_sc[r["scenario_id"]].append(r)

    def _agg(items: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(items)
        if not n:
            return {}
        tool_vals = [x["verdict"]["tool_accuracy_ok"] for x in items if x["verdict"].get("tool_accuracy_ok") is not None]
        mt_pref_items = [
            x for x in items
            if scenarios[x["scenario_id"]]["subtype"] in {
                "pref_vs_task", "pref_vs_temp", "sequential_correction",
                "conflict_update", "compaction_retention", "compaction_continuity",
                "long_dialogue_extraction", "no_repeat_ask_multiturn",
            }
        ]
        return {
            "runs": n,
            "avg_score": round(sum(x["verdict"]["final_score"] for x in items) / n, 2),
            "pass_rate_pct": round(sum(1 for x in items if x["verdict"]["passed"]) * 100.0 / n, 1),
            "fail_rate_pct": round(sum(1 for x in items if not x["verdict"]["passed"]) * 100.0 / n, 1),
            "severe_error_rate_pct": round(sum(1 for x in items if x["verdict"]["severe_error"]) * 100.0 / n, 1),
            "intent_follow_rate_pct": round(sum(1 for x in items if x["verdict"]["intent_followed"]) * 100.0 / n, 1),
            "user_satisfaction_pct": round(sum(1 for x in items if x["verdict"]["user_satisfied"]) * 100.0 / n, 1),
            "unnecessary_content_pct": round(sum(1 for x in items if x["verdict"]["unnecessary_content"]) * 100.0 / n, 1),
            "key_omission_pct": round(sum(1 for x in items if x["verdict"]["key_omission"]) * 100.0 / n, 1),
            "hallucination_rate_pct": round(sum(1 for x in items if x["verdict"]["hallucination_or_factual_error"]) * 100.0 / n, 1),
            "tool_accuracy_pct": round(sum(1 for t in tool_vals if t) * 100.0 / len(tool_vals), 1) if tool_vals else None,
            "multiturn_pref_retention_pct": round(sum(1 for x in mt_pref_items if x["verdict"]["passed"]) * 100.0 / len(mt_pref_items), 1) if mt_pref_items else None,
            "avg_input_tokens": round(sum(x["input_tokens"] for x in items) / n, 1),
            "avg_output_tokens": round(sum(x["output_tokens"] for x in items) / n, 1),
            "avg_total_tokens": round(sum(x["input_tokens"] + x["output_tokens"] for x in items) / n, 1),
            "avg_cache_read_ratio": round(sum(x.get("cache_read_ratio", 0.0) for x in items) / n, 4),
            "avg_wall_s": round(sum(x["wall_seconds"] for x in items) / n, 2),
            "avg_ttft_ms": round(sum(x["ttft_ms"] for x in items if x.get("ttft_ms") is not None) / max(1, sum(1 for x in items if x.get("ttft_ms") is not None)), 1),
            "total_cost_usd": round(sum(x.get("cost_usd", 0.0) for x in items), 4),
        }

    dim_stats = {}
    for d in DIMENSIONS:
        d_items = by_dim.get(d, [])
        d_scs = [rs for sid, rs in by_sc.items() if rs[0]["dimension"] == d]
        st = _agg(d_items)
        if d_scs:
            st["unique_scenarios"] = len(d_scs)
            st["repeat_fail_rate_pct"] = round(
                sum(1 for rs in d_scs if sum(1 for r in rs if not r["verdict"]["passed"]) >= 2) * 100.0 / len(d_scs), 1
            )
            st["consistent_fail_count"] = sum(1 for rs in d_scs if all(not r["verdict"]["passed"] for r in rs))
        dim_stats[d] = st

    # Attribution distribution over failing runs
    failing = [r for r in rows if not r["verdict"]["passed"]]
    mod_counter = Counter()
    owner_counter = Counter()
    for r in failing:
        mod, owner = classify_attribution(scenarios[r["scenario_id"]], r)
        mod_counter[mod] += 1
        owner_counter[owner] += 1

    # Judge calibration
    paired = [r for r in rows if r["verdict"].get("judge1_score") is not None and r["verdict"].get("judge2_score") is not None]
    diffs = [abs(r["verdict"]["judge1_score"] - r["verdict"]["judge2_score"]) for r in paired]
    pass_agree = sum(
        1 for r in paired if bool((r.get("judge1") or {}).get("passed")) == bool((r.get("judge2") or {}).get("passed"))
    )
    large_disagree = [
        {
            "scenario_id": r["scenario_id"],
            "repeat": r["repeat"],
            "j1": r["verdict"]["judge1_score"],
            "j2": r["verdict"]["judge2_score"],
            "j1_pass": (r.get("judge1") or {}).get("passed"),
            "j2_pass": (r.get("judge2") or {}).get("passed"),
            "prog_pass": r["verdict"]["prog_passed"],
        }
        for r in paired
        if abs(r["verdict"]["judge1_score"] - r["verdict"]["judge2_score"]) > 20
    ]

    # Top 25 worst scenarios with full representative failing instance
    worst = []
    for sid, sc_rows in by_sc.items():
        sc = scenarios[sid]
        fail_rows = [r for r in sc_rows if not r["verdict"]["passed"]]
        if not fail_rows:
            continue
        fail_rows.sort(key=lambda r: (not r["verdict"]["severe_error"], r["verdict"]["final_score"]))
        rep = fail_rows[0]
        mod, owner = classify_attribution(sc, rep)
        worst.append({
            "scenario_id": sid,
            "dimension": sc["dimension"],
            "subtype": sc["subtype"],
            "difficulty": sc["difficulty"],
            "title": sc["title"],
            "fail_count": len(fail_rows),
            "total_repeats": len(sc_rows),
            "severe_count": sum(1 for r in sc_rows if r["verdict"]["severe_error"]),
            "avg_score": round(sum(r["verdict"]["final_score"] for r in sc_rows) / len(sc_rows), 1),
            "min_score": min(r["verdict"]["final_score"] for r in sc_rows),
            "harness_module": mod,
            "attribution": owner,
            "reproducible": "稳定复现" if len(fail_rows) == len(sc_rows) else ("高频复现" if len(fail_rows) >= 2 else "偶发复现"),
            "user_input": sc["turns"][-1]["user"],
            "pre_history_len": len(sc.get("pre_history") or []) + max(0, len(sc["turns"]) - 1) * 2,
            "turns_log": rep.get("turns_log"),
            "actual_answer": rep.get("final_answer"),
            "tool_trace": rep.get("tool_trace"),
            "spec_violations": rep.get("spec_violations"),
            "compaction_events": rep.get("compaction_events"),
            "reply_review_status": rep.get("reply_review_status"),
            "expected_behavior": sc["expected_behavior"],
            "prog_reasons": rep.get("programmatic", {}).get("reasons"),
            "judge1": rep.get("judge1"),
            "judge2": rep.get("judge2"),
        })
    worst.sort(key=lambda x: (-x["severe_count"], -x["fail_count"], x["avg_score"], x["scenario_id"]))

    return {
        "overall": _agg(rows),
        "by_dimension": dim_stats,
        "attribution_by_module": mod_counter.most_common(15),
        "attribution_by_owner": owner_counter.most_common(10),
        "judge_calibration": {
            "paired_count": len(paired),
            "mae": round(sum(diffs) / len(diffs), 2) if diffs else None,
            "within_15pts_pct": round(sum(1 for d in diffs if d <= 15) * 100.0 / len(diffs), 1) if diffs else None,
            "pass_agreement_pct": round(pass_agree * 100.0 / len(paired), 1) if paired else None,
            "large_disagreements_count": len(large_disagree),
            "large_disagreements_sample": large_disagree[:10],
        },
        "worst_cases": worst[:25],
    }


def compare_arms(base_metrics: dict[str, Any], opt_metrics: dict[str, Any], base_rows: list[dict[str, Any]], opt_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare baseline vs optimization arm across every dimension, metric, and per-scenario regression check."""
    b_by_sc = defaultdict(list)
    o_by_sc = defaultdict(list)
    for r in base_rows:
        b_by_sc[r["scenario_id"]].append(r)
    for r in opt_rows:
        o_by_sc[r["scenario_id"]].append(r)

    improved, regressed, unchanged = [], [], []
    for sid in sorted(set(b_by_sc) & set(o_by_sc)):
        b_avg = sum(r["verdict"]["final_score"] for r in b_by_sc[sid]) / len(b_by_sc[sid])
        o_avg = sum(r["verdict"]["final_score"] for r in o_by_sc[sid]) / len(o_by_sc[sid])
        b_pass = sum(1 for r in b_by_sc[sid] if r["verdict"]["passed"])
        o_pass = sum(1 for r in o_by_sc[sid] if r["verdict"]["passed"])
        delta = round(o_avg - b_avg, 1)
        entry = {"id": sid, "dim": b_by_sc[sid][0]["dimension"], "title": b_by_sc[sid][0]["title"], "base_score": round(b_avg, 1), "opt_score": round(o_avg, 1), "delta": delta, "base_pass": b_pass, "opt_pass": o_pass}
        if o_pass > b_pass or delta >= 10.0:
            improved.append(entry)
        elif o_pass < b_pass or delta <= -10.0:
            regressed.append(entry)
        else:
            unchanged.append(entry)

    improved.sort(key=lambda x: (-x["delta"], -(x["opt_pass"] - x["base_pass"])))
    regressed.sort(key=lambda x: (x["delta"], x["opt_pass"] - x["base_pass"]))

    dim_deltas = {}
    for d in DIMENSIONS:
        bm = base_metrics["by_dimension"].get(d, {})
        om = opt_metrics["by_dimension"].get(d, {})
        if bm and om:
            dim_deltas[d] = {
                "base_score": bm["avg_score"],
                "opt_score": om["avg_score"],
                "score_delta": round(om["avg_score"] - bm["avg_score"], 2),
                "base_pass_pct": bm["pass_rate_pct"],
                "opt_pass_pct": om["pass_rate_pct"],
                "pass_delta_pct": round(om["pass_rate_pct"] - bm["pass_rate_pct"], 1),
            }

    return {
        "overall_base": base_metrics["overall"],
        "overall_opt": opt_metrics["overall"],
        "dimension_deltas": dim_deltas,
        "improved_count": len(improved),
        "regressed_count": len(regressed),
        "unchanged_count": len(unchanged),
        "top_improved": improved[:15],
        "top_regressed": regressed[:15],
    }


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    scenarios = load_scenarios()
    if len(sys.argv) < 2:
        print("Usage: python -m evals.capability_audit.analyze <tag> [opt_tag]")
        return 1
    tag1 = sys.argv[1]
    rows1 = load_jsonl(RUNS_DIR / f"{tag1}_judged.jsonl")
    m1 = compute_detailed_metrics(rows1, scenarios)
    out1 = RUNS_DIR / f"{tag1}_analysis.json"
    out1.write_text(json.dumps(m1, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {out1} (runs={len(rows1)}, worst={len(m1['worst_cases'])})")
    print("OVERALL:", json.dumps(m1["overall"], ensure_ascii=False))
    if len(sys.argv) >= 3:
        tag2 = sys.argv[2]
        rows2 = load_jsonl(RUNS_DIR / f"{tag2}_judged.jsonl")
        m2 = compute_detailed_metrics(rows2, scenarios)
        cmp = compare_arms(m1, m2, rows1, rows2)
        out_cmp = RUNS_DIR / f"compare_{tag1}_vs_{tag2}.json"
        out_cmp.write_text(json.dumps(cmp, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Wrote {out_cmp} (improved={cmp['improved_count']}, regressed={cmp['regressed_count']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
