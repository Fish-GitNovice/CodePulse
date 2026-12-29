"""Coverage gate: check each pipeline package and their combined coverage.

The number itself is not a target -- it is a floor. This repository's suite is
wide (many integration paths are exercised through the desktop shell and the
TUI), so chasing a high percentage would mostly buy tests for unreachable
branches. What actually rots is *erosion*: a refactor moves a branch around and
quietly drops the only test that reached it. So the gate stores today's number
and fails when it goes down.

Measurement recipe (identical for the baseline and for the gate, otherwise the
comparison is meaningless):

* target: ``agent/ tool/ permission/ compact/`` -- the request pipeline;
* tests: the non-Qt half of ``tests/`` (the same split
  ``scripts/run_regressions.py`` uses), because those four packages are the
  non-Qt core: desktop tests would add Qt lifetimes, not pipeline coverage;
* one pytest process per module, then ``coverage combine`` -- the suite relies
  on per-process isolation (Qt + worker loops), so a single giant process is
  not an option.

Usage::

    python scripts/check_coverage.py             # gate
    python scripts/check_coverage.py --update    # rewrite the baseline
    python scripts/check_coverage.py --group all # also measure the Qt half
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "coverage-baseline.json"
SOURCES = ("agent", "tool", "permission", "compact")
TARGETS = [f"src/codepulse/{name}" for name in SOURCES]
TOLERANCE = 0.05  # percentage points; run-to-run noise is well below this


def package_percentages(files: dict) -> dict[str, float]:
    """Weight by executable statements, including completely uncovered files."""
    totals = {name: [0, 0] for name in SOURCES}
    for path, entry in files.items():
        parts = path.replace("\\", "/").split("/")
        if len(parts) < 3 or parts[0:2] != ["src", "codepulse"] or parts[2] not in totals:
            continue
        counts = totals[parts[2]]
        counts[0] += entry["summary"]["covered_lines"]
        counts[1] += entry["summary"]["num_statements"]
    missing = [name for name, (_, lines) in totals.items() if not lines]
    if missing:
        raise ValueError("覆盖率报告缺少有效语句统计 " + ", ".join(missing))
    return {name: covered * 100 / lines for name, (covered, lines) in totals.items()}


def regressions(baseline: dict, percent: float, packages: dict[str, float]) -> list[str]:
    if baseline.get("group") != "core" or baseline.get("target") != TARGETS:
        raise ValueError("覆盖率基线与 core 组目标不一致")
    floors = baseline.get("package_percent")
    if not isinstance(floors, dict) or set(floors) != set(SOURCES):
        raise ValueError("覆盖率基线必须包括所有核心包")
    tolerance = float(baseline.get("tolerance", TOLERANCE))
    if not 0 <= tolerance <= TOLERANCE:
        raise ValueError("覆盖率容差无效")
    failures = []
    actual = {"total": percent, **packages}
    for name, floor in {"total": baseline["percent"], **floors}.items():
        value = actual[name]
        if not 0 < floor <= 100 or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError(f"{name} 覆盖率数据无效")
        if value + tolerance < floor:
            failures.append(f"{name} 覆盖率 {value:.2f}% 低于 {floor:.2f}% 基线（容差 {tolerance} 个百分点）")
    return failures


def target_modules(group: str) -> list[Path]:
    sys.path.insert(0, str(ROOT / "scripts"))
    import run_regressions  # noqa: PLC0415 - local script, resolved from ROOT

    modules = sorted((ROOT / "tests").glob("test_*.py"))
    if group == "all":
        return modules
    qt = run_regressions.qt_modules(modules)
    return [module for module in modules if (module in qt) == (group == "desktop")]


def run_coverage(modules: list[Path], data_dir: Path, *, allow_failures: bool,
                 timeout: float = 300, jobs: int = 1) -> tuple[float, dict[str, float], list[str]]:
    base_env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONUTF8": "1"}
    sources = ",".join(f"codepulse.{name}" for name in SOURCES)
    total = len(modules)
    failed: list[str] = []

    def _run_one(index: int, module: Path) -> tuple[int, str, str | None, list[str]]:
        # Give each subprocess its own coverage data path so parallel runs never
        # contend on one file; `coverage combine` merges all `data_dir/.coverage.*`.
        env = {**base_env, "COVERAGE_FILE": str(data_dir / f".coverage.{index:04d}")}
        command = [sys.executable, "-m", "coverage", "run", "--source", sources,
                   "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly", str(module)]
        try:
            outcome = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return index, module.name, f"{module.name}(超时)", [f"    超时 >{timeout:.0f}s"]
        if outcome.returncode not in (0, 5):  # 5 = no tests collected
            logs = [f"    exit {outcome.returncode}"]
            for stream, text in (("out", outcome.stdout), ("err", outcome.stderr)):
                for line in (text or "").strip().splitlines()[-8:]:
                    logs.append(f"      | {stream} {line}")
            return index, module.name, module.name, logs
        return index, module.name, None, []

    workers = max(1, min(int(jobs), total))
    if workers == 1:
        for index, module in enumerate(modules, 1):
            print(f"[{index}/{total}] {module.name}", flush=True)
            _i, _name, fail_label, logs = _run_one(index, module)
            for line in logs:
                print(line, flush=True)
            if fail_label is not None:
                failed.append(fail_label)
    else:
        completed = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_run_one, index, module): module for index, module in enumerate(modules, 1)}
            for fut in as_completed(futures):
                completed += 1
                _i, name, fail_label, logs = fut.result()
                print(f"[{completed}/{total}] {name}", flush=True)
                for line in logs:
                    print(line, flush=True)
                if fail_label is not None:
                    failed.append(fail_label)

    if failed and not allow_failures:
        raise SystemExit("这些模块的用例没有全绿，覆盖率不可比：" + ", ".join(failed))
    combine_env = {**base_env, "COVERAGE_FILE": str(data_dir / ".coverage")}
    data_files = sorted(str(p) for p in data_dir.glob(".coverage.*"))
    subprocess.run([sys.executable, "-m", "coverage", "combine", "--quiet", *data_files],
                   cwd=ROOT, env=combine_env, check=True)
    report = data_dir / "coverage.json"
    subprocess.run([sys.executable, "-m", "coverage", "json", "--quiet", "-o", str(report)],
                   cwd=ROOT, env=combine_env, check=True)
    payload = json.loads(report.read_text(encoding="utf-8"))
    return float(payload["totals"]["percent_covered"]), package_percentages(payload["files"]), failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=("core", "desktop", "all"), default="core")
    parser.add_argument("--update", action="store_true", help="用当前实测值重写基线")
    parser.add_argument("--allow-test-failures", action="store_true",
                        help="用例失败时仍然统计（只用于本地量基线，CI 不要用）")
    parser.add_argument("--timeout", type=float, default=300, help="单个测试模块的超时秒数")
    parser.add_argument("--jobs", "-j", type=int, default=min(4, os.cpu_count() or 1),
                        help="并发测试进程数（每模块独立进程与独立 .coverage 文件）")
    args = parser.parse_args()
    if args.update and (args.allow_test_failures or args.group != "core"):
        parser.error("仅可使用全部通过的 core 测试更新基线")

    modules = target_modules(args.group)
    if not modules:
        raise SystemExit("没有匹配的测试模块")
    with tempfile.TemporaryDirectory(prefix="codepulse-coverage-") as directory:
        percent, packages, failed = run_coverage(modules, Path(directory),
                                                allow_failures=args.allow_test_failures,
                                                timeout=args.timeout, jobs=args.jobs)
    print("各包覆盖率 " + "  ".join(f"{key} {value:.2f}%" for key, value in packages.items()))
    if failed or args.group != "core":
        print(f"{args.group} 组覆盖率 {percent:.2f}%，仅供参考。失败模块数 {len(failed)}")
        return int(bool(failed))

    if args.update:
        BASELINE.write_text(json.dumps({
            "_comment": "只许不下降：core 组用例对 agent/ tool/ permission/ compact/ 的覆盖率。",
            "group": args.group,
            "target": TARGETS,
            "modules": len(modules),
            "percent": round(percent, 2),
            "package_percent": {key: round(value, 2) for key, value in packages.items()},
            "tolerance": TOLERANCE,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"基线已更新：{percent:.2f}%（{len(modules)} 个模块）→ {BASELINE.relative_to(ROOT)}")
        return 0

    if not BASELINE.exists():
        raise SystemExit("缺少基线文件；先跑一次 --update")
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    failures = regressions(baseline, percent, packages)
    if failures:
        print("\n".join(failures))
        return 1
    print(f"覆盖率门禁通过：{percent:.2f}%（基线 {baseline.get('percent')}%，容差 {baseline.get('tolerance')}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
