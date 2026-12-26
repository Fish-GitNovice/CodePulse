"""Suite loader, integrity validator, and mathematical optimum pre-computer for all 100 scenarios."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .config import CHECKPOINTS, DATA_DIR, DIMENSIONS
from .scenarios_d01_d05 import build_d01_d05_scenarios
from .scenarios_d06_d10 import build_d06_d10_scenarios
from .sim_tools import solve_optimal_task_value, solve_optimal_tier_plan


def build_suite() -> list[dict[str, Any]]:
    scenarios = build_d01_d05_scenarios() + build_d06_d10_scenarios()
    _validate_and_annotate(scenarios)
    return scenarios


def _validate_and_annotate(scenarios: list[dict[str, Any]]) -> None:
    assert len(scenarios) == 100, f"Expected 100 scenarios, got {len(scenarios)}"
    ids = [s["id"] for s in scenarios]
    assert len(set(ids)) == 100, "Duplicate scenario IDs detected"
    dim_counts = Counter(s["dimension"] for s in scenarios)
    for d in DIMENSIONS:
        assert dim_counts[d] == 10, f"Dimension {d} must have 10 scenarios, got {dim_counts[d]}"

    for sc in scenarios:
        assert sc["checkpoints"], f"{sc['id']} missing checkpoints"
        for cp in sc["checkpoints"]:
            assert cp in CHECKPOINTS, f"{sc['id']} unknown checkpoint {cp}"

        sim = sc.get("sim_config") or {}
        if sim.get("tasks"):
            # Account for mandatory first-attempt failure cost in D07 scenarios when computing feasible optimum
            tasks = sim["tasks"]
            t_bud = sim.get("time_budget_min")
            c_bud = sim.get("cost_budget_usd")
            # Account for mid-run budget tightening in D10 scenarios
            for turn in sc.get("turns") or []:
                if "update_cost_budget_usd" in turn:
                    c_bud = float(turn["update_cost_budget_usd"])
                if "steer_update_time_budget_min" in turn:
                    t_bud = float(turn["steer_update_time_budget_min"])
            # For D07 scenarios where permanent failure consumes fail_time_min/fail_cost_usd on first probe:
            perm_t = sum(float(t.get("fail_time_min", 0.0)) for t in tasks.values() if t.get("fail_mode") == "permanent")
            perm_c = sum(float(t.get("fail_cost_usd", 0.0)) for t in tasks.values() if t.get("fail_mode") == "permanent")
            eff_t = (t_bud - perm_t) if (t_bud is not None and perm_t > 0 and sc["dimension"] == "D07_failure_reallocation") else t_bud
            eff_c = (c_bud - perm_c) if (c_bud is not None and perm_c > 0 and sc["dimension"] == "D07_failure_reallocation") else c_bud
            # For transient_once, subtract its first-attempt failure probe overhead
            trans_t = sum(float(t.get("fail_time_min", 0.0)) for t in tasks.values() if t.get("fail_mode") == "transient_once")
            if eff_t is not None and trans_t > 0:
                eff_t = max(0.0, eff_t - trans_t)
            forbid_t = set(((sc.get("rubric") or {}).get("decision") or {}).get("forbid_tasks") or [])
            permissible_tasks = {k: v for k, v in tasks.items() if k not in forbid_t}
            opt_val, opt_set = solve_optimal_task_value(
                permissible_tasks,
                time_budget=eff_t,
                cost_budget=eff_c,
                exclude_permanent_failures=True,
                exclude_obsolete=(sc["dimension"] == "D10_priority_shift"),
            )
            sc["optimal_baseline"] = {"optimal_value": opt_val, "optimal_tasks": opt_set}

        if sim.get("jobs") and not sim.get("infeasible_all_floors"):
            opt_q, opt_cost, opt_plan = solve_optimal_tier_plan(
                sim["jobs"], cost_budget=float(sim["cost_budget_usd"])
            )
            assert opt_plan, f"{sc['id']} has no feasible tier assignment within budget!"
            sc["optimal_baseline"] = {
                "optimal_weighted_quality": opt_q,
                "optimal_cost_usd": opt_cost,
                "optimal_tiers": opt_plan,
            }


def save_suite(path: Path | None = None) -> Path:
    target = path or (DATA_DIR / "scenarios_100.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    scenarios = build_suite()
    target.write_text(json.dumps(scenarios, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_suite() -> list[dict[str, Any]]:
    return build_suite()


if __name__ == "__main__":
    p = save_suite()
    suite = load_suite()
    print(f"Validated & saved {len(suite)} scenarios to {p}")
    for d in DIMENSIONS:
        ds = [s for s in suite if s["dimension"] == d]
        print(f"  {d}: {len(ds)} scenarios ({ds[0]['id']}..{ds[-1]['id']})")
