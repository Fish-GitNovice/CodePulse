"""Launch bundled JSON workers from this installation, independent of the caller's cwd."""
from __future__ import annotations

from pathlib import Path
import runpy
import sys

_WORKERS = frozenset({
    "codepulse.pdf_worker", "codepulse.formula_worker", "codepulse.tool._grep_worker",
    "codepulse.terminal_capture",
})


def worker_argv(module: str, *args: str) -> list[str]:
    if module not in _WORKERS:
        raise ValueError("未知的内部工作进程")
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        # scripts/launch_desktop.py dispatches the bundled binary's own allowlist.
        if module == "codepulse.terminal_capture" and sys.platform == "win32":
            executable = executable.with_name("CodePulse-Terminal.exe")
        return [str(executable), "-m", module, *args]
    if executable.name.lower() == "pythonw.exe" and executable.with_name("python.exe").is_file():
        executable = executable.with_name("python.exe")
    return [str(executable), "-I", "-X", "utf8", str(Path(__file__).resolve()), module, *args]


if __name__ == "__main__":
    if not sys.flags.isolated or len(sys.argv) < 2 or sys.argv[1] not in _WORKERS:
        raise SystemExit("Invalid worker invocation")
    # A source checkout might not be installed in site-packages. Only restore
    # the parent of this package, never the working directory or PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.argv.pop(0)
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
