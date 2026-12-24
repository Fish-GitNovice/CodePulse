"""Repository execution-configuration trust store for AcceptEdits project tasks.

Commands such as ``pytest``, ``npm test``, ``pnpm lint``, ``yarn build``, and
``ruff check`` execute repository-controlled configuration, plugins, scripts, or
virtualenvs. Under ``acceptEdits`` they are only auto-approved when the user has
explicitly trusted the current fingerprint of those execution files and none of
them have been modified during the current turn/session.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .. import trust_store, userdirs
from ..safe_paths import is_link

TRUST_FILENAME = "task_trust.yaml"
TRUST_ENTRY_NAME = "accept_edits_tasks"

EXEC_CONFIG_LABELS: dict[str, str] = {
    "conftest.py": "pytest 启动插件配置（运行测试时会自动执行其中代码）",
    "pytest.ini": "pytest 配置文件（可注入插件与启动参数）",
    "pyproject.toml": "Python 项目配置（可配置 pytest / ruff / 构建钩子）",
    "setup.cfg": "Python 构建与测试配置（可影响 pytest / 构建行为）",
    "tox.ini": "tox 测试执行配置（可声明任意命令）",
    "package.json": "Node 项目脚本配置（npm/pnpm/yarn 会执行其中脚本）",
    ".npmrc": "npm 配置文件（可劫持源地址、脚本与运行时行为）",
    ".yarnrc": "Yarn 配置文件（可改变包管理与执行路径）",
    ".yarnrc.yml": "Yarn 配置文件（可指定插件与自定义 yarnPath）",
    ".pnpmfile.cjs": "pnpm 钩子脚本（执行 pnpm 时会直接运行）",
    "ruff.toml": "Ruff 配置文件",
    ".ruff.toml": "Ruff 配置文件",
    "setup.py": "Python 构建脚本（构建/测试时可直接执行任意代码）",
    "noxfile.py": "nox 测试脚本配置",
    "sitecustomize.py": "Python 启动钩子脚本（解释器启动即自动执行）",
    "usercustomize.py": "Python 启动钩子脚本（解释器启动即自动执行）",
    "vitest.config.ts": "Vitest 测试配置（运行测试时会执行其中代码）",
    "vitest.config.js": "Vitest 测试配置（运行测试时会执行其中代码）",
    "vitest.config.mts": "Vitest 测试配置（运行测试时会执行其中代码）",
    "vitest.config.mjs": "Vitest 测试配置（运行测试时会执行其中代码）",
    "jest.config.js": "Jest 测试配置（运行测试时会执行其中代码）",
    "jest.config.ts": "Jest 测试配置（运行测试时会执行其中代码）",
    "jest.config.cjs": "Jest 测试配置（运行测试时会执行其中代码）",
    "jest.config.mjs": "Jest 测试配置（运行测试时会执行其中代码）",
    "vite.config.ts": "Vite 构建配置（运行构建/预览时会执行其中代码）",
    "vite.config.js": "Vite 构建配置（运行构建/预览时会执行其中代码）",
    "vite.config.mts": "Vite 构建配置（运行构建/预览时会执行其中代码）",
    "eslint.config.js": "ESLint 配置文件（lint 时会执行其中代码）",
    "eslint.config.mjs": "ESLint 配置文件（lint 时会执行其中代码）",
    "eslint.config.cjs": "ESLint 配置文件（lint 时会执行其中代码）",
    ".eslintrc.js": "ESLint 配置文件（lint 时会执行其中代码）",
    ".eslintrc.cjs": "ESLint 配置文件（lint 时会执行其中代码）",
}

_ROOT_EXEC_FILES: tuple[str, ...] = (
    "pytest.ini",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "tox.ini",
    "noxfile.py",
    "sitecustomize.py",
    "usercustomize.py",
    "package.json",
    ".npmrc",
    ".yarnrc",
    ".yarnrc.yml",
    ".pnpmfile.cjs",
    "ruff.toml",
    ".ruff.toml",
    "vitest.config.ts",
    "vitest.config.js",
    "vitest.config.mts",
    "vitest.config.mjs",
    "jest.config.js",
    "jest.config.ts",
    "jest.config.cjs",
    "jest.config.mjs",
    "vite.config.ts",
    "vite.config.js",
    "vite.config.mts",
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".venv/pyvenv.cfg",
    ".venv/Scripts/python.exe",
    ".venv/bin/python",
    ".venv/bin/python3",
    "venv/pyvenv.cfg",
    "venv/Scripts/python.exe",
    "venv/bin/python",
    "venv/bin/python3",
)
_IGNORED_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "dist", "build", ".tox", ".codepulse",
})
_MAX_FULL_HASH_BYTES = 1024 * 1024
_LARGE_HEAD_BYTES = 64 * 1024
_MAX_CONFTEST_FILES = 200
_MAX_WALK_DIRS = 5000


def _clean_segment(segment: str) -> str:
    return segment.split(":", 1)[0].rstrip(". ").lower()


def exec_config_reason(path: str | Path) -> str | None:
    """Return the warning label if ``path`` targets an execution-config file."""
    raw = str(path).replace("\\", "/")
    name = _clean_segment(raw.rsplit("/", 1)[-1]) if raw else ""
    return EXEC_CONFIG_LABELS.get(name)


def task_trust_path(user_dir: str | Path | None = None) -> Path:
    home = Path(user_dir).expanduser() if user_dir is not None else userdirs.home()
    return home / TRUST_FILENAME


def _project_key(root: str | Path) -> str:
    return os.path.normcase(str(Path(root).resolve(strict=False)))


def _hash_entry(hasher: "hashlib._Hash", rel: str, target: Path) -> None:
    hasher.update(rel.encode("utf-8", errors="surrogatepass") + b"\0")
    try:
        if is_link(target):
            hasher.update(b"L\0")
            try:
                hasher.update(os.readlink(target).encode("utf-8", errors="surrogatepass") + b"\0")
            except OSError:
                hasher.update(b"?\0")
            return
        st = target.stat()
    except OSError:
        hasher.update(b"-\0")
        return
    if not target.is_file():
        hasher.update(b"D\0")
        return
    hasher.update(f"F:{st.st_size}\0".encode("ascii"))
    try:
        with target.open("rb") as handle:
            if st.st_size <= _MAX_FULL_HASH_BYTES:
                while chunk := handle.read(65536):
                    hasher.update(chunk)
            else:
                hasher.update(f"M:{st.st_mtime_ns}\0".encode("ascii"))
                hasher.update(handle.read(_LARGE_HEAD_BYTES))
    except OSError:
        hasher.update(b"E\0")
    hasher.update(b"\0")


def _discover_conftests(root: Path) -> list[str]:
    found: list[str] = []
    visited = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        visited += 1
        if visited > _MAX_WALK_DIRS:
            found.append("__truncated__")
            break
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in _IGNORED_DIRS and not is_link(Path(dirpath) / name)
        )
        for filename in sorted(filenames):
            if filename.lower() == "conftest.py":
                rel = Path(dirpath, filename).relative_to(root).as_posix()
                found.append(rel)
                if len(found) >= _MAX_CONFTEST_FILES:
                    found.append("__truncated__")
                    return found
    return found


def task_fingerprint(root: str | Path) -> str:
    """Compute a deterministic fingerprint of repository execution config & venv files."""
    repo_root = Path(root).resolve(strict=False)
    hasher = hashlib.sha256()
    hasher.update(b"codepulse-task-trust-v1\0")
    for rel in _ROOT_EXEC_FILES:
        _hash_entry(hasher, rel, repo_root / rel)
    conftests = _discover_conftests(repo_root)
    hasher.update(b"conftests\0")
    for rel in conftests:
        if rel == "__truncated__":
            hasher.update(b"__truncated__\0")
            continue
        _hash_entry(hasher, rel, repo_root / rel)
    return "sha256:" + hasher.hexdigest()


def is_tasks_trusted(root: str | Path, user_dir: str | Path | None = None) -> bool:
    """Return True only when the current execution-config fingerprint is trusted."""
    trust_file = task_trust_path(user_dir)
    if not trust_file.is_file():
        return False
    trust = trust_store.load(trust_file)
    key = _project_key(root)
    saved = trust.get(key, {}).get(TRUST_ENTRY_NAME)
    if not saved:
        return False
    return saved == task_fingerprint(root)


def trust_tasks(
    root: str | Path,
    user_dir: str | Path | None = None,
    fingerprint: str | None = None,
) -> str:
    """Persist trust for the repository's current execution-config fingerprint."""
    current = task_fingerprint(root)
    if fingerprint is not None and fingerprint != current:
        raise ValueError("执行配置指纹已变化，请先重新查看 /permission policies 再确认")
    trust_store.remember(task_trust_path(user_dir), _project_key(root), TRUST_ENTRY_NAME, current)
    return current


def revoke_tasks(root: str | Path, user_dir: str | Path | None = None) -> None:
    """Remove any stored AcceptEdits task trust for ``root``."""
    trust_store.forget(task_trust_path(user_dir), _project_key(root))


__all__ = [
    "EXEC_CONFIG_LABELS",
    "TRUST_ENTRY_NAME",
    "TRUST_FILENAME",
    "exec_config_reason",
    "is_tasks_trusted",
    "revoke_tasks",
    "task_fingerprint",
    "task_trust_path",
    "trust_tasks",
]
