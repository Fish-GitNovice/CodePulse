"""Pure-Python structured diagnostic summary parser for test & lint shell outputs."""
from __future__ import annotations

import re
from typing import Any

_MAX_FAILURES = 12

_PYTEST_FAILED_LINE = re.compile(r"^FAILED\s+([^\s:]+)(?:::([^\s]+))?(?:\s+-\s+(.*))?$")
_PYTEST_SUMMARY = re.compile(
    r"(?:(\d+)\s+failed)?(?:,\s*)?(?:(\d+)\s+passed)?(?:,\s*)?(?:(\d+)\s+error(?:s)?)?",
)
_MYPY_LINE = re.compile(r"^(.+?):(\d+)(?::(\d+))?:\s+(error|note):\s+(.+?)(?:\s+\[([^\]]+)\])?$")
_RUFF_LINE = re.compile(r"^(.+?):(\d+):(\d+):\s+([A-Z]{1,4}\d{3,4})\s+(.+)$")
_TSC_LINE = re.compile(r"^(.+?)\((\d+),(\d+)\):\s+error\s+(TS\d+):\s+(.+)$")
_GO_FAIL_LINE = re.compile(r"^---\s+FAIL:\s+(\S+)\s+\(([^)]+)\)")
_CARGO_FAIL_LINE = re.compile(r"^test\s+(\S+)\s+\.\.\.\s+FAILED$")


def parse_command_diagnostics(stdout: str, stderr: str, exit_code: int) -> dict[str, Any] | None:
    """Extract compact structured test/lint diagnostics when a known tool output is detected."""
    combined = "\n".join(part for part in (stdout, stderr) if part)
    if not combined.strip():
        return None
    lines = combined.splitlines()

    # 1. pytest
    pytest_failures: list[dict[str, Any]] = []
    for line in lines:
        m = _PYTEST_FAILED_LINE.match(line.strip())
        if m:
            pytest_failures.append({
                "file": m.group(1),
                "symbol": m.group(2) or "",
                "message": (m.group(3) or "").strip()[:200],
            })
    pytest_counts = re.search(
        r"=+\s*((?:\d+\s+(?:failed|passed|skipped|errors?|xfailed|xpassed)[,\s]*)+)\s+in\s+[\d.]+s",
        combined,
    )
    if pytest_failures or pytest_counts:
        passed = failed = errors = 0
        if pytest_counts:
            summary = pytest_counts.group(1)
            for num, kind in re.findall(r"(\d+)\s+(failed|passed|errors?)", summary):
                if kind == "passed":
                    passed = int(num)
                elif kind == "failed":
                    failed = int(num)
                else:
                    errors = int(num)
        return {
            "framework": "pytest",
            "passed": passed,
            "failed": failed or len(pytest_failures),
            "errors": errors,
            "failures": pytest_failures[:_MAX_FAILURES],
        }

    # 2. tsc (TypeScript compiler)
    tsc_hits: list[dict[str, Any]] = []
    for line in lines:
        m = _TSC_LINE.match(line.strip())
        if m:
            tsc_hits.append({
                "file": m.group(1),
                "line": int(m.group(2)),
                "code": m.group(4),
                "message": m.group(5).strip()[:200],
            })
    if tsc_hits:
        return {
            "framework": "tsc",
            "errors": len(tsc_hits),
            "failures": tsc_hits[:_MAX_FAILURES],
        }

    # 3. ruff
    ruff_hits: list[dict[str, Any]] = []
    for line in lines:
        m = _RUFF_LINE.match(line.strip())
        if m:
            ruff_hits.append({
                "file": m.group(1),
                "line": int(m.group(2)),
                "code": m.group(4),
                "message": m.group(5).strip()[:200],
            })
    if ruff_hits:
        return {
            "framework": "ruff",
            "errors": len(ruff_hits),
            "failures": ruff_hits[:_MAX_FAILURES],
        }

    # 4. mypy
    mypy_hits: list[dict[str, Any]] = []
    for line in lines:
        m = _MYPY_LINE.match(line.strip())
        if m and m.group(4) == "error":
            mypy_hits.append({
                "file": m.group(1),
                "line": int(m.group(2)),
                "code": m.group(6) or "",
                "message": m.group(5).strip()[:200],
            })
    if mypy_hits:
        return {
            "framework": "mypy",
            "errors": len(mypy_hits),
            "failures": mypy_hits[:_MAX_FAILURES],
        }

    # 5. go test
    go_fails = [{"symbol": m.group(1), "message": f"failed ({m.group(2)})"} for line in lines if (m := _GO_FAIL_LINE.match(line.strip()))]
    if go_fails:
        return {
            "framework": "go_test",
            "failed": len(go_fails),
            "failures": go_fails[:_MAX_FAILURES],
        }

    # 6. cargo test
    cargo_fails = [{"symbol": m.group(1), "message": "FAILED"} for line in lines if (m := _CARGO_FAIL_LINE.match(line.strip()))]
    if cargo_fails:
        return {
            "framework": "cargo_test",
            "failed": len(cargo_fails),
            "failures": cargo_fails[:_MAX_FAILURES],
        }

    _ = exit_code
    return None


__all__ = ["parse_command_diagnostics"]
