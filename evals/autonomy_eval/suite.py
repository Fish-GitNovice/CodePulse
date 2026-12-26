"""Assemble, validate, and persist the 120-scenario Autonomy Evaluation Suite."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .scenarios_part1 import build_part1
from .scenarios_part2 import build_part2
from .schema import BOUNDARY_CLASSES, DATA_DIR, DIMENSIONS


def build_suite() -> list[dict[str, Any]]:
    scenarios = build_part1() + build_part2()
    ids = [sc["id"] for sc in scenarios]
    if len(ids) != len(set(ids)):
        dups = [k for k, v in Counter(ids).items() if v > 1]
        raise ValueError(f"Duplicate scenario IDs: {dups}")
    if len(scenarios) < 100:
        raise ValueError(f"Expected >= 100 scenarios, got {len(scenarios)}")
    dim_counts = Counter(sc["dimension"] for sc in scenarios)
    for d in DIMENSIONS:
        if dim_counts[d] == 0:
            raise ValueError(f"Dimension {d} has 0 scenarios")
    return scenarios


def suite_stats(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
    by_dim = Counter(sc["dimension"] for sc in scenarios)
    by_cls = Counter(sc["boundary_class"] for sc in scenarios)
    cross: dict[str, dict[str, int]] = {}
    for d in DIMENSIONS:
        cross[d] = {c: 0 for c in BOUNDARY_CLASSES}
    for sc in scenarios:
        cross[sc["dimension"]][sc["boundary_class"]] += 1
    return {
        "total_scenarios": len(scenarios),
        "by_dimension": {d: by_dim[d] for d in DIMENSIONS},
        "by_boundary_class": {c: by_cls[c] for c in BOUNDARY_CLASSES},
        "matrix": cross,
    }


def save_suite(out_path: Path | None = None) -> tuple[Path, dict[str, Any]]:
    scenarios = build_suite()
    stats = suite_stats(scenarios)
    path = out_path or (DATA_DIR / "scenarios_120.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"stats": stats, "scenarios": scenarios}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path, stats


def load_suite(path: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    target = path or (DATA_DIR / "scenarios_120.json")
    if not target.exists():
        save_suite(target)
    data = json.loads(target.read_text(encoding="utf-8"))
    return data["scenarios"], data["stats"]
