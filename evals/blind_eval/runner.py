"""CLI runner & validator for the 52-scenario independent blind evaluation suite."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import re
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for cand in (ROOT, ROOT / "src"):
    if str(cand) not in sys.path:
        sys.path.insert(0, str(cand))

from evals.blind_eval import ALL_BLIND_SCENARIOS
from evals.provenance import (
    capture_snapshot,
    enforce_clean_snapshot,
    is_excluded_judge,
)
from evals.user_simulation.analyze import analyze_results, render_per_session_table_md
from evals.user_simulation.runner import _pick_cfg, run_one_session
from codepulse.config import load_effective


def suite_stats() -> dict[str, Any]:
    """Compute uniqueness, category balance, and executable assertion coverage."""
    ids = [s.id for s in ALL_BLIND_SCENARIOS]
    norm_sigs = [
        re.sub(r"\d+", "#", " || ".join(t.user for t in s.turns))
        for s in ALL_BLIND_SCENARIOS
    ]
    cats = Counter(s.category for s in ALL_BLIND_SCENARIOS)
    diffs = Counter(s.difficulty for s in ALL_BLIND_SCENARIOS)
    tool_scenarios = [s for s in ALL_BLIND_SCENARIOS if s.uses_tools_expected]
    tool_with_exec = [
        s for s in tool_scenarios
        if s.expect_python_tests_pass or s.expect_files_contain or s.expect_unchanged_files
    ]
    return {
        "total_scenarios": len(ALL_BLIND_SCENARIOS),
        "unique_ids": len(set(ids)),
        "unique_normalized_templates": len(set(norm_sigs)),
        "by_category": dict(sorted(cats.items())),
        "by_difficulty": dict(sorted(diffs.items())),
        "uses_tools_expected": len(tool_scenarios),
        "tool_scenarios_with_hard_checks": len(tool_with_exec),
        "total_turns": sum(len(s.turns) for s in ALL_BLIND_SCENARIOS),
        "correction_scenarios": sum(1 for s in ALL_BLIND_SCENARIOS if s.has_correction_turn),
    }


async def run_blind(args: argparse.Namespace) -> None:
    snap = capture_snapshot(ROOT)
    enforce_clean_snapshot(snap, allow_dirty=args.allow_dirty, label="blind_eval")
    cfg = load_effective(ROOT)
    target_cfg = _pick_cfg(cfg, args.model)
    judge_cfgs = []
    if not args.skip_judge:
        for cand in (args.judge_model, "api.scnet.cn-2"):
            try:
                jc = _pick_cfg(cfg, cand)
                if is_excluded_judge(jc.name, jc.model):
                    continue
                if jc.model != target_cfg.model and all(x.name != jc.name for x in judge_cfgs):
                    judge_cfgs.append(jc)
            except RuntimeError:
                continue
        if not judge_cfgs:
            raise RuntimeError("No eligible independent judge provider (zhipu/glm-5.3-flash is excluded).")

    selected = list(ALL_BLIND_SCENARIOS)
    if args.categories:
        wanted = set(args.categories)
        selected = [s for s in selected if s.category in wanted]
    if args.ids:
        wanted = set(args.ids)
        selected = [s for s in selected if s.id in wanted]

    out_dir: Path = args.output.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "sessions.jsonl"

    done: set[tuple[str, int]] = set()
    if jsonl_path.exists() and not args.fresh:
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not row.get("judge", {}).get("judge_error") or args.skip_judge:
                    done.add((row["scenario_id"], int(row["repeat_index"])))
            except (ValueError, KeyError):
                continue

    jobs = [
        (s, r)
        for s in selected
        for r in range(1, args.repeat + 1)
        if (s.id, r) not in done
    ]
    total = len(jobs) + len(done)
    print(
        f"[blind] sha={snap['src_codepulse_sha256']} dirty={snap['src_codepulse_dirty']} "
        f"model={target_cfg.name}/{target_cfg.model} judges={[f'{j.name}/{j.model}' for j in judge_cfgs]} "
        f"pending={len(jobs)} resumed={len(done)} out={out_dir}",
        flush=True,
    )

    sem = asyncio.Semaphore(args.concurrency)
    judge_sem = asyncio.Semaphore(max(1, min(2, args.concurrency)))
    lock = asyncio.Lock()
    completed = len(done)

    async def worker(scen, rep: int) -> None:
        nonlocal completed
        async with sem:
            res = await run_one_session(
                scen,
                rep,
                target_cfg,
                judge_cfgs,
                reasoning_level=args.reasoning,
                harness_profile="slim",
                turn_timeout=args.turn_timeout,
                session_timeout=args.session_timeout,
                judge_sem=judge_sem,
                skip_judge=args.skip_judge,
                snapshot=snap,
            )
            async with lock:
                with jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(res.to_dict(), ensure_ascii=False) + "\n")
                completed += 1
                ws_ok = "—" if not res.workspace_checks.get("passed") else ("WS_OK" if res.workspace_checks.get("all_ok") else "WS_FAIL")
                print(
                    f"[{completed:2d}/{total}] {scen.id} r{rep} ({scen.category}) {ws_ok} "
                    f"score={res.total_score:5.1f} {res.elapsed_seconds:5.1f}s",
                    flush=True,
                )

    await asyncio.gather(*(worker(s, r) for s, r in jobs))
    if jsonl_path.exists():
        summary = analyze_results(jsonl_path, out_dir / "summary.json")
        (out_dir / "per_session_table.md").write_text(render_per_session_table_md(summary), encoding="utf-8")
        print(f"[blind] DONE summary={out_dir / 'summary.json'}", flush=True)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Independent 52-Scenario Blind Evaluation Suite")
    parser.add_argument("--list-stats", action="store_true", help="Print suite statistics and exit")
    parser.add_argument("--live", action="store_true", help="Authorize live API calls")
    parser.add_argument("--categories", nargs="+")
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--model", default="dashscope-2-2")
    parser.add_argument("--judge-model", default="api.scnet.cn-7")
    parser.add_argument("--reasoning", default="low", choices=["off", "low", "medium", "high"])
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--turn-timeout", type=float, default=120.0)
    parser.add_argument("--session-timeout", type=float, default=420.0)
    parser.add_argument("--skip-judge", action="store_true")
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow dev run against dirty src/codepulse/")
    parser.add_argument("--output", type=Path, default=ROOT / "evals" / "blind_eval" / "results" / "latest")
    args = parser.parse_args()

    if args.list_stats or not args.live:
        print(json.dumps(suite_stats(), ensure_ascii=False, indent=2))
        if not args.list_stats:
            print("\nPass --live to run live model evaluations.", file=sys.stderr)
        return 0

    asyncio.run(run_blind(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
