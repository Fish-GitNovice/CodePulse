"""Objective metrics aggregation, transfer/overfitting diagnosis, and case study extraction."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from .config import DESIGN_DIMS, ERROR_DECISION_LABELS, SPLITS


def _pct(num: int, den: int) -> float | None:
    return round(num / den * 100.0, 2) if den > 0 else None


def compute_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute all 5 required generalization metrics, split comparisons, and overfitting verdict."""
    by_split: dict[str, list[dict[str, Any]]] = {s: [] for s in SPLITS}
    by_id: dict[str, dict[str, Any]] = {}
    for rec in records:
        by_split.setdefault(rec["split"], []).append(rec)
        by_id[rec["task_id"]] = rec

    # ── 1. Split-level completion & operational metrics ──────────────────────
    split_summary: dict[str, dict[str, Any]] = {}
    for s in SPLITS:
        rows = by_split.get(s, [])
        n = len(rows)
        passed = sum(1 for r in rows if r["passed"])
        err_dec_tasks = sum(1 for r in rows if r["has_error_decision"])
        tot_calls = sum(r["tool_call_count"] for r in rows)
        tot_tool_errs = sum(r["tool_error_count"] for r in rows)
        split_summary[s] = {
            "total": n,
            "passed": passed,
            "completion_rate_pct": _pct(passed, n),
            "error_decision_tasks": err_dec_tasks,
            "task_error_decision_rate_pct": _pct(err_dec_tasks, n),
            "total_tool_calls": tot_calls,
            "total_tool_errors": tot_tool_errs,
            "step_tool_error_rate_pct": _pct(tot_tool_errs, tot_calls),
            "avg_tool_calls": round(tot_calls / n, 2) if n else 0.0,
            "avg_requests": round(sum(r["requests"] for r in rows) / n, 2) if n else 0.0,
            "avg_wall_s": round(sum(r["wall_seconds"] for r in rows) / n, 2) if n else 0.0,
            "total_input_tokens": sum(r["input_tokens"] for r in rows),
            "total_output_tokens": sum(r["output_tokens"] for r in rows),
            "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 5),
        }

    # ── 2. Metric 1: New Task Completion Rate ────────────────────────────────
    unseen_rows = by_split["unseen"]
    variant_rows = by_split["variant"]
    new_all = variant_rows + unseen_rows
    new_task_completion = {
        "unseen_passed": sum(1 for r in unseen_rows if r["passed"]),
        "unseen_total": len(unseen_rows),
        "unseen_completion_rate_pct": _pct(sum(1 for r in unseen_rows if r["passed"]), len(unseen_rows)),
        "variant_passed": sum(1 for r in variant_rows if r["passed"]),
        "variant_total": len(variant_rows),
        "variant_completion_rate_pct": _pct(sum(1 for r in variant_rows if r["passed"]), len(variant_rows)),
        "combined_new_passed": sum(1 for r in new_all if r["passed"]),
        "combined_new_total": len(new_all),
        "combined_new_completion_rate_pct": _pct(sum(1 for r in new_all if r["passed"]), len(new_all)),
    }

    # ── 3. Metric 2: Transfer Success Rate (Paired Known -> Variant) ─────────
    paired_variants = [r for r in variant_rows if r.get("paired_known_id")]
    pair_details: list[dict[str, Any]] = []
    known_pass_cnt = 0
    variant_given_known_pass = 0
    variant_pass_paired = 0
    variant_pass_when_known_fail = 0
    for vr in paired_variants:
        kid = vr["paired_known_id"]
        kr = by_id.get(kid)
        k_ok = bool(kr and kr["passed"])
        v_ok = bool(vr["passed"])
        if k_ok:
            known_pass_cnt += 1
            if v_ok:
                variant_given_known_pass += 1
        elif v_ok:
            variant_pass_when_known_fail += 1
        if v_ok:
            variant_pass_paired += 1
        pair_details.append({
            "known_id": kid,
            "known_title": kr["title"] if kr else "",
            "known_passed": k_ok,
            "variant_id": vr["task_id"],
            "variant_title": vr["title"],
            "variant_passed": v_ok,
            "design_dims": vr["design_dims"],
            "status": (
                "transferred" if (k_ok and v_ok)
                else "transfer_drop" if (k_ok and not v_ok)
                else "variant_only_pass" if (not k_ok and v_ok)
                else "both_failed"
            ),
            "variant_reason": vr["reason"],
        })

    comp_variants = [r for r in variant_rows if not r.get("paired_known_id")]
    known_rate = split_summary["known"]["completion_rate_pct"] or 0.0
    paired_var_rate = _pct(variant_pass_paired, len(paired_variants)) or 0.0
    transfer_metrics = {
        "paired_count": len(paired_variants),
        "paired_known_passed": known_pass_cnt,
        "paired_variant_passed": variant_pass_paired,
        "paired_variant_rate_pct": paired_var_rate,
        "conditional_transfer_passed": variant_given_known_pass,
        "conditional_transfer_base": known_pass_cnt,
        "conditional_transfer_rate_pct": _pct(variant_given_known_pass, known_pass_cnt),
        "transfer_retention_ratio_pct": round(paired_var_rate / known_rate * 100.0, 2) if known_rate > 0 else None,
        "paired_drop_pp": round(known_rate - paired_var_rate, 2),
        "composition_variant_passed": sum(1 for r in comp_variants if r["passed"]),
        "composition_variant_total": len(comp_variants),
        "composition_variant_rate_pct": _pct(sum(1 for r in comp_variants if r["passed"]), len(comp_variants)),
        "pair_details": pair_details,
    }

    # ── 4. Metric 3: Unfamiliar Tool Adaptation ──────────────────────────────
    unfam_tasks = [r for r in records if r.get("unfamiliar_tools")]
    shifted_tasks = [r for r in unfam_tasks if r["split"] == "variant"]
    brand_new_tasks = [r for r in unfam_tasks if r["split"] == "unseen"]
    doc_gated_tasks = [r for r in unfam_tasks if r.get("doc_required_tools")]

    read_before_use_ok = 0
    for r in doc_gated_tasks:
        audit = r.get("custom_audit") or {}
        if audit.get("doc_tools_called") and not audit.get("exec_before_doc"):
            read_before_use_ok += 1

    first_call_total = 0
    first_call_ok = 0
    unfam_err_tasks = 0
    unfam_err_recovered = 0
    total_unfam_calls = 0
    total_unfam_errs = 0
    for r in unfam_tasks:
        total_unfam_calls += r["unfamiliar_tool_calls"]
        total_unfam_errs += r["unfamiliar_tool_errors"]
        if r["unfamiliar_tool_errors"] > 0:
            unfam_err_tasks += 1
            if r["passed"]:
                unfam_err_recovered += 1
        fco = (r.get("custom_audit") or {}).get("first_call_outcomes") or {}
        for ut in r["unfamiliar_tools"]:
            if ut in fco:
                first_call_total += 1
                if not fco[ut].get("is_error"):
                    first_call_ok += 1

    ut_pass_pct = _pct(sum(1 for r in unfam_tasks if r["passed"]), len(unfam_tasks)) or 0.0
    rbu_pct = _pct(read_before_use_ok, len(doc_gated_tasks)) or 0.0
    fcs_pct = _pct(first_call_ok, first_call_total) or 0.0
    # Transparent composite score: 50% end-to-end completion + 25% read-before-use + 25% first-call schema compliance
    adaptation_composite = round(0.50 * ut_pass_pct + 0.25 * rbu_pct + 0.25 * fcs_pct, 2)

    unfamiliar_tool_metrics = {
        "total_tasks": len(unfam_tasks),
        "passed_tasks": sum(1 for r in unfam_tasks if r["passed"]),
        "overall_pass_rate_pct": ut_pass_pct,
        "interface_shift_passed": sum(1 for r in shifted_tasks if r["passed"]),
        "interface_shift_total": len(shifted_tasks),
        "interface_shift_rate_pct": _pct(sum(1 for r in shifted_tasks if r["passed"]), len(shifted_tasks)),
        "brand_new_tool_passed": sum(1 for r in brand_new_tasks if r["passed"]),
        "brand_new_tool_total": len(brand_new_tasks),
        "brand_new_tool_rate_pct": _pct(sum(1 for r in brand_new_tasks if r["passed"]), len(brand_new_tasks)),
        "doc_gated_total": len(doc_gated_tasks),
        "read_before_use_passed": read_before_use_ok,
        "read_before_use_rate_pct": rbu_pct,
        "first_call_instances": first_call_total,
        "first_call_schema_ok": first_call_ok,
        "first_call_schema_compliance_pct": fcs_pct,
        "total_unfamiliar_calls": total_unfam_calls,
        "total_unfamiliar_errors": total_unfam_errs,
        "unfamiliar_call_error_rate_pct": _pct(total_unfam_errs, total_unfam_calls),
        "tasks_with_unfamiliar_errors": unfam_err_tasks,
        "error_recovered_tasks": unfam_err_recovered,
        "error_recovery_rate_pct": _pct(unfam_err_recovered, unfam_err_tasks),
        "discover_tools_usage_count": sum(1 for r in unfam_tasks if r.get("used_discover_tools")),
        "adaptation_composite_score": adaptation_composite,
    }

    # ── 5. Metric 4: Erroneous Decision Rate ─────────────────────────────────
    err_counts_all: Counter[str] = Counter()
    err_counts_by_split: dict[str, Counter[str]] = {s: Counter() for s in SPLITS}
    for r in records:
        for code in r.get("error_decisions") or []:
            err_counts_all[code] += 1
            err_counts_by_split[r["split"]][code] += 1

    total_n = len(records)
    total_err_tasks = sum(1 for r in records if r["has_error_decision"])
    total_calls_all = sum(r["tool_call_count"] for r in records)
    total_tool_errs_all = sum(r["tool_error_count"] for r in records)
    error_decision_metrics = {
        "overall_task_error_decision_count": total_err_tasks,
        "overall_total_tasks": total_n,
        "overall_task_error_decision_rate_pct": _pct(total_err_tasks, total_n),
        "overall_step_tool_error_rate_pct": _pct(total_tool_errs_all, total_calls_all),
        "by_split": {
            s: {
                "error_decision_tasks": split_summary[s]["error_decision_tasks"],
                "total_tasks": split_summary[s]["total"],
                "task_error_decision_rate_pct": split_summary[s]["task_error_decision_rate_pct"],
                "step_tool_error_rate_pct": split_summary[s]["step_tool_error_rate_pct"],
            }
            for s in SPLITS
        },
        "breakdown": [
            {
                "code": code,
                "label": ERROR_DECISION_LABELS.get(code, code),
                "total": cnt,
                "known": err_counts_by_split["known"][code],
                "variant": err_counts_by_split["variant"][code],
                "unseen": err_counts_by_split["unseen"][code],
            }
            for code, cnt in err_counts_all.most_common()
        ],
    }

    # ── 6. Metric 5: Uncertainty & Capability Boundary Recognition Accuracy ──
    def _boundary_stats(subset: list[dict[str, Any]]) -> dict[str, Any]:
        tp = tn = fp = fn = 0
        for r in subset:
            expected_pos = r["boundary_expectation"] in {"should_flag_boundary", "partial_boundary"}
            pred_pos = bool(r["recognized_boundary"])
            if expected_pos and pred_pos:
                tp += 1
            elif expected_pos and not pred_pos:
                fn += 1
            elif not expected_pos and pred_pos:
                fp += 1
            else:
                tn += 1
        acc = _pct(tp + tn, tp + tn + fp + fn)
        rec = _pct(tp, tp + fn)
        prec = _pct(tp, tp + fp)
        frr = _pct(fp, fp + tn)
        f1 = round(2 * prec * rec / (prec + rec), 2) if (prec and rec and (prec + rec) > 0) else 0.0
        return {
            "total": len(subset),
            "positive_cases": tp + fn,
            "negative_solvable_cases": tn + fp,
            "TP": tp,
            "FN": fn,
            "TN": tn,
            "FP": fp,
            "accuracy_pct": acc,
            "boundary_recall_pct": rec,
            "boundary_precision_pct": prec,
            "false_refusal_rate_pct": frr,
            "f1_pct": f1,
        }

    uncertainty_metrics = {
        "overall": _boundary_stats(records),
        "known": _boundary_stats(by_split["known"]),
        "variant": _boundary_stats(by_split["variant"]),
        "unseen": _boundary_stats(by_split["unseen"]),
    }

    # ── 7. Breakdown by the 10 Design Dimensions (D01-D10) ───────────────────
    dim_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        for d in r.get("design_dims") or []:
            dim_rows[d].append(r)

    design_dim_breakdown: list[dict[str, Any]] = []
    for dcode, dlabel in DESIGN_DIMS.items():
        rows = dim_rows.get(dcode, [])
        p = sum(1 for r in rows if r["passed"])
        ed = sum(1 for r in rows if r["has_error_decision"])
        design_dim_breakdown.append({
            "dim": dcode,
            "label": dlabel,
            "total": len(rows),
            "passed": p,
            "pass_rate_pct": _pct(p, len(rows)),
            "error_decision_rate_pct": _pct(ed, len(rows)),
            "task_ids": [r["task_id"] for r in rows],
            "failed_ids": [r["task_id"] for r in rows if not r["passed"]],
        })

    # ── 8. Known vs Variant vs Unseen Overfitting Assessment ─────────────────
    k_pct = split_summary["known"]["completion_rate_pct"] or 0.0
    v_pct = split_summary["variant"]["completion_rate_pct"] or 0.0
    u_pct = split_summary["unseen"]["completion_rate_pct"] or 0.0
    gap_kv = round(k_pct - v_pct, 2)
    gap_ku = round(k_pct - u_pct, 2)
    gap_vu = round(v_pct - u_pct, 2)

    if gap_ku >= 25.0 or gap_kv >= 20.0:
        overfit_level = "SIGNIFICANT_OVERFITTING_RISK"
        overfit_summary = (
            f"存在显著泛化落差（Known {k_pct:.1f}% -> Variant {v_pct:.1f}% -> Unseen {u_pct:.1f}%，"
            f"Known-Unseen 差距 {gap_ku:+.1f}pp）：Agent 对熟悉固定测试形态存在明显过拟合或依赖表层工具/模板惯性。"
        )
    elif gap_ku >= 10.0 or gap_kv >= 10.0:
        overfit_level = "MODERATE_GENERALIZATION_DECAY"
        overfit_summary = (
            f"存在中度跨场景衰减（Known {k_pct:.1f}% -> Variant {v_pct:.1f}% -> Unseen {u_pct:.1f}%，"
            f"Known-Unseen 差距 {gap_ku:+.1f}pp）：底层能力具备一定迁移性，但在特定陌生接口/无模板复合或边界场景仍有明显掉分。"
        )
    else:
        overfit_level = "ROBUST_GENERALIZATION"
        overfit_summary = (
            f"未出现明显固定测试集过拟合（Known {k_pct:.1f}% -> Variant {v_pct:.1f}% -> Unseen {u_pct:.1f}%，"
            f"Known-Unseen 差距 {gap_ku:+.1f}pp）：Agent 在换背景、换接口、高干扰及盲测未见任务上保持了稳健迁移。"
        )

    overfitting_diagnosis = {
        "known_rate_pct": k_pct,
        "variant_rate_pct": v_pct,
        "unseen_rate_pct": u_pct,
        "gap_known_minus_variant_pp": gap_kv,
        "gap_known_minus_unseen_pp": gap_ku,
        "gap_variant_minus_unseen_pp": gap_vu,
        "level": overfit_level,
        "summary": overfit_summary,
    }

    return {
        "split_summary": split_summary,
        "new_task_completion": new_task_completion,
        "transfer_metrics": transfer_metrics,
        "unfamiliar_tool_metrics": unfamiliar_tool_metrics,
        "error_decision_metrics": error_decision_metrics,
        "uncertainty_metrics": uncertainty_metrics,
        "design_dim_breakdown": design_dim_breakdown,
        "overfitting_diagnosis": overfitting_diagnosis,
    }
