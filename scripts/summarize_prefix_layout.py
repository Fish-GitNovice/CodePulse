"""Summarize common completed cases without treating missing usage as zero."""

import json
import statistics
import sys
from pathlib import Path


def summarize(data):
    arms = sorted({r["arm"] for r in data["rows"]})
    tasks = {r["case"] for r in data["rows"]} - {"warm"}
    measured = set(tasks)
    complete = set(tasks)
    for arm in arms:
        group = [r for r in data["rows"] if r["arm"] == arm]
        # Keep wrong answers in timing and usage data. Quality is scored separately.
        done = [r for r in group if not r["error"] and r["requests"] and r["visible"] > 0]
        complete.intersection_update(r["case"] for r in done)
        measured.intersection_update(r["case"] for r in done if all(q.get("measured") for q in r["requests"]))
    result = dict(measured=sorted(measured), complete=sorted(complete), arms={})
    for arm in arms:
        group = [r for r in data["rows"] if r["arm"] == arm and r["case"] != "warm"]
        rows = [r for r in group if r["case"] in complete]
        reqs = [q for r in rows if r["case"] in measured for q in r["requests"]]
        inputs = sum(q["inputs"] for q in reqs)
        hits = sum(q["hit"] for q in reqs)
        result["arms"][arm] = dict(
            passed=sum(r["passed"] for r in group),
            attempted=len(group),
            rounds=sum(len(r["requests"]) for r in rows),
            median_visible=statistics.median(r["visible"] for r in rows) if rows else None,
            measured_requests=len(reqs),
            inputs=inputs,
            hits=hits,
            fresh=inputs - hits,
            hit_rate=round(100 * hits / inputs, 2) if inputs else None,
            outputs=sum(q["outputs"] for q in reqs),
        )
    return result


if __name__ == "__main__":
    for file in sys.argv[1:]:
        print(file, json.dumps(summarize(json.loads(Path(file).read_text(encoding="utf8"))), indent=2))
