"""Build a relocatable Linux x86_64 headless runtime bundle for CodePulse.

Creates two artifacts under ``evals/external_bench/.cache/``:
1. ``codepulse-linux-runtime.tar.gz`` (cached once):
   - ``/opt/codepulse-runtime/py/``: Astral python-build-standalone CPython 3.12
     (glibc 2.17+ compatible, works inside Ubuntu 20.04/22.04/24.04 & Debian containers).
   - ``/opt/codepulse-runtime/.venv/``: Real Python venv (contains ``pyvenv.cfg`` so
     ``codepulse.python_runtime._is_unrelated_app_venv()`` skips it and preserves
     each benchmark container's own Python/conda environment!) preinstalled with
     CodePulse's headless Linux dependencies (no PySide6 GUI stack).
2. ``codepulse-src.tar.gz`` (rebuilt quickly from current ``src/codepulse``):
   - ``/opt/codepulse-runtime/src/codepulse/``: Exact unmodified source tree.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import tarfile

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = Path(__file__).resolve().parent / ".cache"
RUNTIME_TAR = CACHE_DIR / "codepulse-linux-runtime.tar.gz"
SRC_TAR = CACHE_DIR / "codepulse-src.tar.gz"

# Headless Linux dependencies derived from pyproject.toml (excludes PySide6 & pywinpty).
HEADLESS_LINUX_DEPS = [
    "ptyprocess>=0.7,<1",
    "pyte>=0.8.2,<0.9",
    "pillow>=13,<14",
    "pypdf[crypto]>=6.21.4,<7",
    "cryptography>=41",
    "python-docx>=1.2,<2",
    "openpyxl>=3.1.5,<4",
    "xlrd>=2,<3",
    "textual>=1.0",
    "rich>=13",
    "anthropic>=0.50",
    "openai>=1.60",
    "pyyaml>=6",
    "httpx>=0.28,<1",
    "mcp>=1.30,<2",
    "soupsieve>=4.0.0",
    "jsonschema>=4.20,<5",
    "referencing>=0.35",
    "APScheduler>=3.11,<4",
    "SQLAlchemy>=2,<3",
    "filelock>=4.2.1,<5",
    "keyring>=25,<26",
    "tzdata>=2025.1",
]


def build_src_tarball(force: bool = True) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if SRC_TAR.exists() and not force:
        return SRC_TAR
    src_root = REPO_ROOT / "src" / "codepulse"
    tmp = SRC_TAR.with_suffix(".tmp.tar.gz")
    with tarfile.open(tmp, "w:gz", compresslevel=5) as tf:
        for path in sorted(src_root.rglob("*")):
            if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            # Exclude large desktop wallpaper/font assets never used by headless CLI.
            rel = path.relative_to(src_root)
            if rel.parts and rel.parts[0] == "assets" and path.suffix.lower() in {
                ".mp4", ".png", ".ico", ".webp", ".jpg", ".ttf", ".otf", ".woff", ".woff2",
            }:
                continue
            arcname = f"opt/codepulse-runtime/src/codepulse/{rel.as_posix()}"
            tf.add(path, arcname=arcname, recursive=False)
    tmp.replace(SRC_TAR)
    print(f"[build_runtime] built {SRC_TAR} ({SRC_TAR.stat().st_size / 1024:.1f} KiB)", flush=True)
    return SRC_TAR


def build_runtime_tarball(force: bool = False, builder_image: str = "ghcr.io/astral-sh/uv:debian-slim") -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if RUNTIME_TAR.exists() and not force:
        print(f"[build_runtime] using cached {RUNTIME_TAR} ({RUNTIME_TAR.stat().st_size / (1024*1024):.1f} MiB)", flush=True)
        return RUNTIME_TAR

    deps_str = " ".join(f'"{d}"' for d in HEADLESS_LINUX_DEPS)
    build_script = f"""set -euo pipefail
mkdir -p /opt/codepulse-runtime/py /out
export UV_PYTHON_INSTALL_DIR=/opt/codepulse-runtime/py
uv python install 3.12
PY_BIN=$(find /opt/codepulse-runtime/py -maxdepth 3 -path '*/bin/python3.12' | head -n 1)
echo "Standalone Python: $PY_BIN"
"$PY_BIN" --version
uv venv --python "$PY_BIN" /opt/codepulse-runtime/.venv
uv pip install --python /opt/codepulse-runtime/.venv/bin/python {deps_str}
# Verify core imports without PySide6
/opt/codepulse-runtime/.venv/bin/python -c "import openai, anthropic, httpx, yaml, jsonschema, rich, textual, pypdf, docx, openpyxl, ptyprocess, pyte, mcp; print('CORE DEPS OK')"
# Trim bytecode & cache to keep tarball lean and fast to copy
find /opt/codepulse-runtime -type d -name '__pycache__' -exec rm -rf {{}} +
tar -czf /out/codepulse-linux-runtime.tmp.tar.gz -C / opt/codepulse-runtime/py opt/codepulse-runtime/.venv
mv /out/codepulse-linux-runtime.tmp.tar.gz /out/codepulse-linux-runtime.tar.gz
ls -lh /out/codepulse-linux-runtime.tar.gz
"""
    cmd = [
        "docker", "run", "--rm",
        "-v", f"{CACHE_DIR.resolve()}:/out",
        builder_image,
        "bash", "-c", build_script,
    ]
    print(f"[build_runtime] building portable Linux runtime via {builder_image} ...", flush=True)
    subprocess.run(cmd, check=True)
    return RUNTIME_TAR


def smoke_test_in_container(test_image: str = "ubuntu:20.04") -> None:
    """Verify the bundle runs unmodified `codepulse run --help` inside an old glibc container."""
    build_src_tarball(force=True)
    if not RUNTIME_TAR.exists():
        raise FileNotFoundError(f"Missing runtime tarball: {RUNTIME_TAR}")
    script = """set -euo pipefail
tar -xzf /cache/codepulse-linux-runtime.tar.gz -C /
tar -xzf /cache/codepulse-src.tar.gz -C /
export PYTHONPATH=/opt/codepulse-runtime/src
export CODEPULSE_HOME=/tmp/cp-smoke-home
mkdir -p /tmp/cp-smoke-home /app
/opt/codepulse-runtime/.venv/bin/python -m codepulse run --help | head -n 8
/opt/codepulse-runtime/.venv/bin/python -c "
from pathlib import Path
import sys
from codepulse.python_runtime import _is_unrelated_app_venv, command_python
print('sys.executable:', sys.executable)
print('unrelated_for_/app:', _is_unrelated_app_venv(Path(sys.executable), '/app'))
print('command_python(/app):', command_python('/app'))
"
"""
    cmd = [
        "docker", "run", "--rm",
        "-v", f"{CACHE_DIR.resolve()}:/cache:ro",
        test_image,
        "bash", "-c", script,
    ]
    print(f"[build_runtime] smoke-testing inside {test_image} ...", flush=True)
    subprocess.run(cmd, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build portable Linux headless runtime for CodePulse benchmarks")
    parser.add_argument("--force", action="store_true", help="Rebuild cached runtime tarball")
    parser.add_argument("--src-only", action="store_true", help="Only refresh src tarball")
    parser.add_argument("--smoke", action="store_true", help="Run smoke test inside ubuntu:20.04 container")
    parser.add_argument("--builder-image", default="ghcr.io/astral-sh/uv:debian-slim")
    args = parser.parse_args()

    build_src_tarball(force=True)
    if not args.src_only:
        build_runtime_tarball(force=args.force, builder_image=args.builder_image)
    if args.smoke:
        smoke_test_in_container()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
