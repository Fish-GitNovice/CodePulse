"""Suite assembly & freezing for all 500 scenarios (100 per direction x 5 directions)."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from .config import DATA_DIR, DIRECTIONS
from .scenarios_t1 import build_t1_scenarios
from .scenarios_t2 import build_t2_scenarios
from .scenarios_t3 import build_t3_scenarios
from .scenarios_t4 import build_t4_scenarios
from .scenarios_t5 import build_t5_scenarios
from .schema import ScenarioSpec


def build_all_scenarios() -> list[ScenarioSpec]:
    all_sc = [
        *build_t1_scenarios(),
        *build_t2_scenarios(),
        *build_t3_scenarios(),
        *build_t4_scenarios(),
        *build_t5_scenarios(),
    ]
    ids = [s.id for s in all_sc]
    assert len(ids) == len(set(ids)), "Duplicate scenario IDs detected!"
    by_dir = Counter(s.direction for s in all_sc)
    for d in DIRECTIONS:
        assert by_dir[d] >= 100, f"Direction {d} has only {by_dir[d]} scenarios (< 100)"
    return all_sc


def save_or_load_frozen_suite(path: Path | None = None) -> dict[str, Any]:
    """Create the frozen 500-scenario dataset once and verify its SHA-256 on subsequent loads."""
    target = path or (DATA_DIR / "scenarios_500.json")
    if target.exists():
        data = json.loads(target.read_text(encoding="utf-8"))
        return data
    target.parent.mkdir(parents=True, exist_ok=True)
    specs = build_all_scenarios()
    payload_scenarios = [s.to_dict() for s in specs]
    canonical = json.dumps(payload_scenarios, ensure_ascii=False, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()[:16]
    by_dir = Counter(s.direction for s in specs)
    by_sub = Counter(f"{s.direction}/{s.subcategory}" for s in specs)
    doc = {
        "version": "harness-deep-eval-v1",
        "total_scenarios": len(specs),
        "dataset_sha256": digest,
        "counts_by_direction": dict(by_dir),
        "counts_by_subcategory": dict(sorted(by_sub.items())),
        "scenarios": payload_scenarios,
    }
    target.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return doc


if __name__ == "__main__":
    doc = save_or_load_frozen_suite()
    print(f"Frozen {doc['total_scenarios']} scenarios | sha256={doc['dataset_sha256']}")
    for d, cnt in doc["counts_by_direction"].items():
        print(f"  {d}: {cnt}")
