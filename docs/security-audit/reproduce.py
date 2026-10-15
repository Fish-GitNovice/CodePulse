"""Run the post-fix security regression checks without real API calls."""
from pathlib import Path
import subprocess
import sys

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    raise SystemExit(subprocess.call(
        [sys.executable, "-m", "pytest", "-q", "tests/test_security_regressions.py"],
        cwd=root,
    ))
