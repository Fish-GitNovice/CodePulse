"""Build, validate, and persist the complete 600-scenario capability audit bank."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .config import DATA_DIR, DIMENSIONS, capture_harness_fingerprint
from .dims_d1_d2 import build_d1_scenarios, build_d2_scenarios
from .dims_d3_d4 import build_d3_scenarios, build_d4_scenarios
from .dims_d5_d6 import build_d5_scenarios, build_d6_scenarios


def build_all_scenarios() -> list[dict[str, Any]]:
    all_items = (
        build_d1_scenarios()
        + build_d2_scenarios()
        + build_d3_scenarios()
        + build_d4_scenarios()
        + build_d5_scenarios()
        + build_d6_scenarios()
    )
    ids = [item["id"] for item in all_items]
    assert len(ids) == len(set(ids)), "Duplicate scenario IDs detected!"
    assert len(all_items) == 600, f"Expected 600 scenarios, got {len(all_items)}"
    return all_items


def suite_stats(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
    def _summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(items)
        by_dim = Counter(x["dimension"] for x in items)
        by_diff = Counter(x["difficulty"] for x in items)
        multi_turn = sum(1 for x in items if x["multi_turn"])
        multi_constraint = sum(1 for x in items if x["multi_constraint"])
        adversarial = sum(1 for x in items if x["adversarial"])
        with_tools = sum(1 for x in items if x["workspace_files"] or x["tool_stubs"])
        with_memory = sum(1 for x in items if x["user_memory"] or x["project_memory"] or any(t.get("run_memory_extractor") for t in x["turns"]))
        with_compaction = sum(1 for x in items if any(t.get("compact_before") for t in x["turns"]))
        return {
            "total": n,
            "by_dimension": dict(sorted(by_dim.items())),
            "by_difficulty": dict(sorted(by_diff.items())),
            "multi_turn_count": multi_turn,
            "multi_turn_pct": round(multi_turn * 100.0 / n, 1) if n else 0.0,
            "multi_constraint_count": multi_constraint,
            "multi_constraint_pct": round(multi_constraint * 100.0 / n, 1) if n else 0.0,
            "adversarial_count": adversarial,
            "adversarial_pct": round(adversarial * 100.0 / n, 1) if n else 0.0,
            "workspace_or_stub_count": with_tools,
            "memory_scenarios_count": with_memory,
            "compaction_scenarios_count": with_compaction,
        }

    core = [x for x in scenarios if x["core"]]
    return {
        "full_600": _summarize(scenarios),
        "core_150": _summarize(core),
    }


def save_suite(out_path: Path | None = None) -> tuple[Path, dict[str, Any]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = out_path or (DATA_DIR / "scenarios_600.json")
    scenarios = build_all_scenarios()
    stats = suite_stats(scenarios)
    # Verify required design quotas
    assert stats["full_600"]["total"] == 600
    assert stats["core_150"]["total"] == 150
    for dim in DIMENSIONS:
        assert stats["full_600"]["by_dimension"][dim] == 100
        assert stats["core_150"]["by_dimension"][dim] == 25
    assert stats["full_600"]["multi_turn_pct"] >= 30.0, stats["full_600"]
    assert stats["core_150"]["multi_turn_pct"] >= 30.0, stats["core_150"]
    assert stats["full_600"]["multi_constraint_pct"] >= 20.0, stats["full_600"]
    assert stats["core_150"]["multi_constraint_pct"] >= 20.0, stats["core_150"]

    payload = {
        "meta": {
            "version": "1.0",
            "fingerprint": capture_harness_fingerprint(),
            "stats": stats,
        },
        "scenarios": scenarios,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path, stats


if __name__ == "__main__":
    path, stats = save_suite()
    print("Saved suite to:", path)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
