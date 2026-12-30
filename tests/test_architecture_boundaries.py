"""Architectural boundary gates for non-desktop layers."""
from __future__ import annotations

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "codepulse"

# Core runtime packages, root configuration/session modules, and TUI must remain
# independent of the desktop PySide6 workbench.
NON_DESKTOP_PACKAGES = (
    "agent",
    "command",
    "compact",
    "hook",
    "instructions",
    "llm",
    "mcp",
    "memory",
    "permission",
    "prompt",
    "session",
    "skills",
    "stream",
    "subagent",
    "task",
    "team",
    "tool",
    "tui",
    "worktree",
)
NON_DESKTOP_ROOT_MODULES = (
    "capability.py",
    "cli.py",
    "config.py",
    "conversation.py",
    "doctor.py",
    "headless.py",
    "preferences.py",
    "runtime_context.py",
    "runtime_services.py",
    "sessions.py",
    "sessions_codec.py",
    "spec_constraints.py",
    "terminal_text.py",
    "tool_catalog.py",
)


def _imports_module(path: Path, prefix: str) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == prefix or node.module.startswith(prefix + "."):
                offenders.append(f"{path.relative_to(PACKAGE)}:{node.lineno} -> {node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == prefix or alias.name.startswith(prefix + "."):
                    offenders.append(f"{path.relative_to(PACKAGE)}:{node.lineno} -> {alias.name}")
    return offenders


def test_core_and_tui_do_not_import_desktop() -> None:
    offenders: list[str] = []
    for pkg in NON_DESKTOP_PACKAGES:
        for file in sorted((PACKAGE / pkg).rglob("*.py")):
            offenders.extend(_imports_module(file, "codepulse.desktop"))
    for name in NON_DESKTOP_ROOT_MODULES:
        file = PACKAGE / name
        if file.exists():
            offenders.extend(_imports_module(file, "codepulse.desktop"))
    assert not offenders, f"Core/TUI modules must not depend on codepulse.desktop: {offenders}"


def test_core_packages_and_headless_do_not_import_tui() -> None:
    offenders: list[str] = []
    for pkg in NON_DESKTOP_PACKAGES:
        if pkg == "tui":
            continue
        for file in sorted((PACKAGE / pkg).rglob("*.py")):
            offenders.extend(_imports_module(file, "codepulse.tui"))
    for name in NON_DESKTOP_ROOT_MODULES:
        if name == "cli.py":
            continue
        file = PACKAGE / name
        if file.exists():
            offenders.extend(_imports_module(file, "codepulse.tui"))
    assert not offenders, f"Core/headless modules must not depend on codepulse.tui: {offenders}"


def test_glass_does_not_import_desktop_feature_groups() -> None:
    forbidden = (
        "codepulse.desktop.chat",
        "codepulse.desktop.workspace",
        "codepulse.desktop.automation",
        "codepulse.desktop.desktop_glass",
    )
    offenders: list[str] = []
    for file in sorted((PACKAGE / "glass").rglob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if any(node.module == prefix or node.module.startswith(prefix + ".") for prefix in forbidden):
                    offenders.append(f"{file.relative_to(PACKAGE)}:{node.lineno} -> {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if any(alias.name == prefix or alias.name.startswith(prefix + ".") for prefix in forbidden):
                        offenders.append(f"{file.relative_to(PACKAGE)}:{node.lineno} -> {alias.name}")
    assert not offenders, f"glass controls must not import desktop feature groups: {offenders}"


def test_check_types_fails_loudly_when_mypy_is_missing(monkeypatch) -> None:
    import importlib.util
    import subprocess
    import pytest

    script = Path(__file__).resolve().parents[1] / "scripts" / "check_types.py"
    spec = importlib.util.spec_from_file_location("check_types", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    fake = subprocess.CompletedProcess(["python", "-m", "mypy"], 1, "", "No module named mypy\n")
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **kw: fake)
    with pytest.raises(SystemExit, match="mypy 未正常执行"):
        module.collect()


def test_desktop_only_imports_agent_through_contracts() -> None:
    desktop_root = PACKAGE / "desktop"
    # desktop_loop.py constructs the live Agent bridge.
    allowed_bridge_exceptions = {
        Path("shell/desktop_loop.py"),
    }
    offenders: list[str] = []
    for file in sorted(desktop_root.rglob("*.py")):
        rel = file.relative_to(desktop_root)
        tree = ast.parse(file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "codepulse.agent" or node.module.startswith("codepulse.agent."):
                    if node.module != "codepulse.agent.contracts" and rel not in allowed_bridge_exceptions:
                        offenders.append(f"desktop/{rel}:{node.lineno} -> {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "codepulse.agent" or alias.name.startswith("codepulse.agent."):
                        if alias.name != "codepulse.agent.contracts" and rel not in allowed_bridge_exceptions:
                            offenders.append(f"desktop/{rel}:{node.lineno} -> {alias.name}")
    assert not offenders, f"Desktop UI must import core symbols via codepulse.agent.contracts: {offenders}"
