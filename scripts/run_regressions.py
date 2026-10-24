"""Run test modules in separate processes to isolate Qt and worker lifetimes."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


QT_IMPORT = re.compile(r"^\s*(?:from|import)\s+PySide6\b", re.MULTILINE)
SIBLING_IMPORT = re.compile(r"^\s*(?:from|import)\s+(test_\w+)", re.MULTILINE)


def _source(module: Path) -> str:
    try:
        return module.read_text(encoding="utf-8")
    except OSError:
        return ""


def qt_modules(modules: list[Path]) -> set[Path]:
    """Modules that build Qt objects, judged by imports rather than by file name.

    The desktop group used to be "name starts with test_desktop_". Most Qt tests
    are not named that way, so they ran inside the core process and churned
    windows in a single pytest run -- the `Internal C++ object already deleted`
    failures that look like broken code but are only polluted lifetimes.
    """
    by_name = {module.stem: module for module in modules}
    sources = {module: _source(module) for module in modules}
    selected = {module for module, source in sources.items() if QT_IMPORT.search(source)}
    # A module importing a Qt test module inherits its fixtures and windows.
    changed = True
    while changed:
        changed = False
        for module, source in sources.items():
            if module in selected:
                continue
            imported = (by_name[name] for name in SIBLING_IMPORT.findall(source) if name in by_name)
            if any(item in selected for item in imported):
                selected.add(module)
                changed = True
    return selected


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
        qt = qt_modules(modules)
        modules = [p for p in modules if (p in qt) == (args.group == "desktop")]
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
