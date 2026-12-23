"""Run test modules in separate processes to isolate Qt and worker lifetimes."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


QT_IMPORT = re.compile(r"^\s*(?:from|import)\s+PySide6\b", re.MULTILINE)
SIBLING_IMPORT = re.compile(r"^\s*(?:from|import)\s+(test_\w+)", re.MULTILINE)


def _available_mib() -> int | None:
    if os.name != "nt":
        return None
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    try:
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullAvailPhys // (1024 * 1024)
    except (AttributeError, OSError):
        pass
    return None


def _launch_slots(requested: int, capacity: int, running: int) -> int:
    """In auto mode, pace new launches without interrupting active test modules."""
    free = capacity - running
    if requested or free <= 0:
        return free
    available = _available_mib()
    if available is None:
        return free
    # A desktop worker reached ~670 MiB of private memory on Windows.
    # Leave 512 MiB for other work and always allow one module to make progress.
    return min(free, max(int(running == 0), (available - 512) // 768))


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
    parser.add_argument("--jobs", type=int, default=1, help="Parallel test subprocesses (0 = auto, memory-aware on Windows)")
    parser.add_argument("--skip-env-sensitive", action="store_true", help="Exclude tests marked env_sensitive")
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
    if not modules or args.timeout <= 0 or args.jobs < 0:
        parser.error("Select at least one test module, positive timeout, and non-negative jobs")
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONUTF8": "1"}
    jobs = (min(4, os.cpu_count() or 1) if args.jobs == 0 else args.jobs)

    def run_one(module: Path, *, capture: bool) -> dict:
        started = time.perf_counter()
        if not capture:
            print(f"\nTesting {module.name}", flush=True)
        try:
            cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]
            if args.skip_env_sensitive:
                cmd.extend(["-m", "not env_sensitive"])
            cmd.append(str(module))
            proc = subprocess.run(
                cmd,
                cwd=root,
                env=env,
                timeout=args.timeout,
                capture_output=capture,
                text=capture,
                encoding="utf-8" if capture else None,
                errors="replace" if capture else None,
            )
            status = proc.returncode
            output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip() if capture else ""
        except subprocess.TimeoutExpired:
            status = 124
            output = f"Timed out after {args.timeout}s"
        return {
            "module": module.name,
            "exit_code": status,
            "seconds": round(time.perf_counter() - started, 3),
            "output": output,
        }

    if jobs <= 1 or len(modules) <= 1:
        results = [run_one(module, capture=False) for module in modules]
    else:
        ordered: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            pending = iter(modules)
            futures = set()
            while len(ordered) < len(modules):
                for _ in range(_launch_slots(args.jobs, jobs, len(futures))):
                    module = next(pending, None)
                    if module is None:
                        break
                    futures.add(pool.submit(run_one, module, capture=True))
                fut = next(as_completed(futures))
                futures.remove(fut)
                res = fut.result()
                ordered[res["module"]] = res
                mark = "PASS" if res["exit_code"] == 0 else f"FAIL({res['exit_code']})"
                print(f"[{len(ordered)}/{len(modules)}] {res['module']}: {mark} ({res['seconds']}s)", flush=True)
                if res["exit_code"] and res["output"]:
                    print(res["output"][-1500:], flush=True)
        results = [ordered[m.name] for m in modules]
    for res in results:
        res.pop("output", None)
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
