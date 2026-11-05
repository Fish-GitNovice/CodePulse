"""把两侧结果合成对比表。

    python evals/hard_report.py --codepulse evals/reports/hard-codepulse.json \
        --workbuddy-dir evals/reports --json evals/reports/hard-summary.json

只做聚合，不做解释：数字都来自两侧原始结果，报告正文另写。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

GROUPS = {
    "reasoning": "智力能力",
    "coding": "编码能力",
    "office": "办公能力",
    "problem": "问题解决",
    "comprehension": "代码理解",
}

SUITES = {"hard": None, "r3": None}


def suite_ids(name: str) -> set[str] | None:
    if name == "r3":
        from evals.harness.r3 import TASKS
    elif name == "hard":
        from evals.harness.hard import TASKS
    else:
        return None
    return {task.id for task in TASKS}


def load_codepulse(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {item["task_id"]: item for item in data["results"]}


def load_workbuddy(directory: Path) -> dict[str, dict]:
    found = {}
    for path in sorted(directory.glob("hard-workbuddy-*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        found[item["task"]] = item
    return found


def summarize(items: dict[str, dict]) -> dict:
    rows = list(items.values())
    total_in = sum(int(item.get("input_tokens") or 0) for item in rows)
    total_out = sum(int(item.get("output_tokens") or 0) for item in rows)
    cache = sum(int(item.get("cache_read") or 0) for item in rows)
    requests = sum(int(item.get("requests") or item.get("steps") or 0) for item in rows)
    passed = sum(1 for item in rows if item.get("passed"))
    return {
        "tasks": len(rows),
        "passed": passed,
        "rate": round(passed / len(rows), 3) if rows else 0.0,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "cache_read": cache,
        "uncached_input": max(0, total_in - cache),
        "cache_rate": round(cache / total_in, 3) if total_in else 0.0,
        "requests": requests,
        "elapsed_s": round(sum(float(item.get("elapsed_s") or 0) for item in rows), 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--codepulse", default="evals/reports/hard-codepulse.json")
    parser.add_argument("--workbuddy-dir", default="evals/reports")
    parser.add_argument("--json", default="evals/reports/hard-summary.json")
    parser.add_argument("--suite", default="", choices=["", "hard", "r3"],
                        help="只聚合该题集里的任务，避免和上一轮的结果混在一起")
    args = parser.parse_args()

    keep = suite_ids(args.suite) if args.suite else None
    cp = load_codepulse(ROOT / args.codepulse)
    wb = load_workbuddy(ROOT / args.workbuddy_dir)
    if keep is not None:
        cp = {key: value for key, value in cp.items() if key in keep}
        wb = {key: value for key, value in wb.items() if key in keep}
    task_ids = list(cp) + [item for item in wb if item not in cp]

    per_task = []
    for task_id in task_ids:
        left, right = cp.get(task_id, {}), wb.get(task_id, {})
        dimension = left.get("dimension") or right.get("dimension") or ""
        per_task.append({
            "task": task_id,
            "dimension": dimension,
            "group": GROUPS.get(dimension, dimension),
            "codepulse": {key: left.get(key) for key in
                          ("passed", "reason", "input_tokens", "output_tokens", "cache_read",
                           "requests", "iterations", "elapsed_s", "tool_errors", "stop_reason")},
            "workbuddy": {key: right.get(key) for key in
                          ("passed", "reason", "input_tokens", "output_tokens", "cache_read", "steps")},
        })

    groups = {}
    for dimension, label in GROUPS.items():
        left = {task_id: item for task_id, item in cp.items() if item.get("dimension") == dimension}
        right = {task_id: item for task_id, item in wb.items() if item.get("dimension") == dimension}
        groups[label] = {"codepulse": summarize(left), "workbuddy": summarize(right)}

    payload = {
        "overall": {"codepulse": summarize(cp), "workbuddy": summarize(wb)},
        "groups": groups,
        "tasks": per_task,
    }
    out = ROOT / args.json
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("| 任务 | 类别 | CodePulse | WorkBuddy | CP 输入 | WB 输入 | CP 非缓存 | WB 非缓存 |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in per_task:
        left, right = row["codepulse"], row["workbuddy"]
        cp_in = left.get("input_tokens") or 0
        wb_in = right.get("input_tokens") or 0
        print(f"| {row['task']} | {row['group']} | {'PASS' if left.get('passed') else 'FAIL'} | "
              f"{'PASS' if right.get('passed') else 'FAIL'} | {cp_in:,} | {wb_in:,} | "
              f"{max(0, cp_in - (left.get('cache_read') or 0)):,} | "
              f"{max(0, wb_in - (right.get('cache_read') or 0)):,} |")
    for label, data in groups.items():
        print(f"\n{label}: CP {data['codepulse']['passed']}/{data['codepulse']['tasks']} · "
              f"WB {data['workbuddy']['passed']}/{data['workbuddy']['tasks']} · "
              f"CP {data['codepulse']['total_tokens']:,} tok · WB {data['workbuddy']['total_tokens']:,} tok")
    print(f"\n汇总写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
