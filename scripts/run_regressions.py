"""Run test modules in separate processes to isolate Qt and worker lifetimes."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=("core", "desktop", "all"), default="all")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    modules = sorted((root / "tests").glob("test_*.py"))
    if args.group != "all":
        modules = [p for p in modules if p.name.startswith("test_desktop_") == (args.group == "desktop")]
    if args.files:
        requested = {Path(name).name for name in args.files}
        modules = [p for p in modules if p.name in requested]
        if requested != {p.name for p in modules}:
            parser.error("Unknown test modules or modules outside the selected group")
    if not modules or args.timeout <= 0:
        parser.error("Select at least one test module and a positive timeout")
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONUTF8": "1"}
    results = []
    for module in modules:
        started = time.perf_counter()
        print(f"\nTesting {module.name}", flush=True)
        try:
            status = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", str(module)],
                                    cwd=root, env=env, timeout=args.timeout).returncode
        except subprocess.TimeoutExpired:
            status = 124
        results.append({"module": module.name, "exit_code": status,
                        "seconds": round(time.perf_counter() - started, 3)})
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(results, indent=2), encoding="utf-8")
    failed = [result["module"] for result in results if result["exit_code"]]
    print(f"\n{len(modules) - len(failed)}/{len(modules)} modules passed.", flush=True)
    if failed:
        print("Failed: " + ", ".join(failed), flush=True)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
