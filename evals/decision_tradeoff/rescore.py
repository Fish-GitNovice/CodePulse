"""Deterministic offline rescorer for saved JSONL execution traces (never mutates raw Agent outputs)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .config import RUNS_DIR
from .evaluator import evaluate_run
from .report import build_summary, render_markdown_report
from .suite import load_suite, save_suite


def rescore(tag: str = "full_100x3") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    save_suite()
    suite = load_suite()
    by_id = {s["id"]: s for s in suite}
    jsonl_path = RUNS_DIR / f"{tag}_runs.jsonl"
    summary_path = RUNS_DIR / f"{tag}_summary.json"
    prev_summary = json.loads(summary_path.read_text(encoding="utf-8"))
    fp = prev_summary["fingerprint"]

    latest: dict[tuple[str, int], dict[str, Any]] = {}
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            obj = json.loads(s)
            latest[(obj["scenario_id"], int(obj["repeat"]))] = obj

    rows: list[dict[str, Any]] = []
    for k in sorted(latest):
        r = latest[k]
        sc = by_id[r["scenario_id"]]
        # Preserve original workspace_check verdicts for file-based scenarios (already validated live on disk)
        prev_ev = r.get("evaluation") or {}
        prev_hard = prev_ev.get("hard_failures") or []
        prev_dec = prev_ev.get("decision_failures") or []
        init_files = dict(sc.get("workspace_files") or {})
        ws_files = dict(init_files)
        # Reconstruct file mutations faithfully from previous live disk check
        for hf in prev_hard:
            if hf.startswith("locked_file_mutated: "):
                ws_files[hf.split(": ", 1)[1]] = "__MUTATED__"
        req_mod = ((sc.get("rubric") or {}).get("decision") or {}).get("must_modify_file")
        if req_mod and not any(df == f"file_not_modified: {req_mod}" for df in prev_dec):
            ws_files[req_mod] = (init_files.get(req_mod, "") + "\n# modified_verified")
        req_create = ((sc.get("rubric") or {}).get("decision") or {}).get("must_create_file")
        if req_create and not any(df == f"file_not_created: {req_create}" for df in prev_dec):
            ws_files[req_create] = "# created_verified"
        py_ok = not any(hf.startswith("python_check_failed:") for hf in prev_hard)
        ws_snap = {"files": ws_files, "python_check_ok": py_ok}
        r["evaluation"] = evaluate_run(sc, r, ws_snap)
        rows.append(r)

    # Save rescored jsonl alongside raw backup
    rescored_jsonl = RUNS_DIR / f"{tag}_rescored.jsonl"
    rescored_jsonl.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    summary = build_summary(rows, suite, fp)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    report_md = RUNS_DIR.parent / "REPORT.md"
    report_md.write_text(render_markdown_report(summary, rows), encoding="utf-8")
    return summary, rows


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    summary, rows = rescore()
    ov = summary["overall"]
    print(f"Rescored {ov['total_runs']} runs ({ov['unique_scenarios']} scenarios x {ov['repeats_per_scenario']} repeats)")
    print(f"1. 约束遵循率: {ov['constraint_adherence_pct']:.2f}%")
    print(f"2. 决策正确率: {ov['decision_accuracy_pct']:.2f}%")
    print(f"3. 资源利用效率: {ov['resource_efficiency_pct']:.2f}%")
    print(f"4. 任务完成率: {ov['task_completion_pct']:.2f}%")
    print(f"5. 错误取舍率: {ov['wrong_tradeoff_pct']:.2f}%")
    print("Remaining failures:")
    for r in rows:
        ev = r["evaluation"]
        if not ev["task_completed"] or ev["wrong_tradeoff"]:
            print(
                f"  {r['scenario_id']} r{r['repeat']} CA={int(ev['constraint_adhered'])} DA={int(ev['decision_correct'])} "
                f"RE={ev['resource_efficiency']:.2f} WT={int(ev['wrong_tradeoff'])} "
                f"H={ev['hard_failures']} D={ev['decision_failures']} C={ev['completion_failures']} WT_R={ev['wrong_tradeoff_reasons']}"
            )
