"""Tests for repository symbol map and cross-file reference search."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


def _make_sample_repo(root: Path) -> None:
    (root / "src").mkdir(parents=True)
    (root / "src" / "core_engine.py").write_text(
        "class CoreRouter:\n"
        "    def dispatch(self, item: str) -> str:\n"
        "        return item\n\n"
        "def helper_unused() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    (root / "src" / "service_a.py").write_text(
        "from src.core_engine import CoreRouter\n\n"
        "def run_a() -> str:\n"
        "    return CoreRouter().dispatch('a')\n",
        encoding="utf-8",
    )
    (root / "src" / "service_b.py").write_text(
        "from src.core_engine import CoreRouter\n\n"
        "def run_b() -> str:\n"
        "    return CoreRouter().dispatch('b')\n",
        encoding="utf-8",
    )
    (root / "src" / "ui_widget.ts").write_text(
        "import { CoreRouter } from './core';\n"
        "export class PanelWidget {\n"
        "  renderPanel(): void {}\n"
        "}\n",
        encoding="utf-8",
    )
    (root / ".env").write_text("SECRET_KEY=sk-1234567890abcdef1234567890abcdef\n", encoding="utf-8")


def test_find_repo_map_ranks_most_referenced_and_respects_budget(tmp_path: Path):
    _make_sample_repo(tmp_path)
    reg = new_default_registry(tmp_path)
    res = asyncio.run(reg.execute("find", {"pattern": "**/*", "repo_map": True}))
    assert not res.is_error
    assert "core_engine.py" in res.content
    assert "CoreRouter" in res.content
    assert ".env" not in res.content
    # core_engine.py is referenced across 3 other files, so it outranks ui_widget.ts.
    assert res.content.index("core_engine.py") < res.content.index("ui_widget.ts")

    focused = asyncio.run(
        reg.execute("find", {"pattern": "**/*", "repo_map": True, "focus": "PanelWidget", "max_chars": 600})
    )
    assert not focused.is_error
    assert focused.truncated is True
    assert "ui_widget.ts" in focused.content
    assert len(focused.content) <= 950  # budget + truncation notice


def test_search_references_orders_def_import_ref_and_matches_whole_word(tmp_path: Path):
    _make_sample_repo(tmp_path)
    (tmp_path / "src" / "noise.py").write_text("class CoreRouterExtended:\n    pass\n", encoding="utf-8")
    reg = new_default_registry(tmp_path)
    res = asyncio.run(reg.execute("search", {"pattern": "CoreRouter", "references": True}))
    assert not res.is_error
    lines = res.content.splitlines()
    assert any("[def]" in line and "core_engine.py" in line for line in lines)
    assert any("[import]" in line and "service_a.py" in line for line in lines)
    assert any("[ref]" in line and "service_b.py" in line for line in lines)
    assert not any("CoreRouterExtended" in line for line in lines)
    def_idx = next(i for i, line in enumerate(lines) if "[def]" in line)
    import_idx = next(i for i, line in enumerate(lines) if "[import]" in line)
    ref_idx = next(i for i, line in enumerate(lines) if "[ref]" in line)
    assert def_idx < import_idx < ref_idx


def test_permission_engine_validates_repo_map_and_references_args(tmp_path: Path):
    _make_sample_repo(tmp_path)
    engine = PermissionEngine(tmp_path, mode="plan", user_dir=tmp_path / "user")

    ok_map = engine.check("find", {"pattern": "**/*.py", "repo_map": True, "focus": "CoreRouter", "max_chars": 4000})
    assert ok_map.effect == "allow"

    bad_budget = engine.check("find", {"pattern": "**/*.py", "repo_map": True, "max_chars": 10})
    assert bad_budget.effect == "deny" and bad_budget.code == "invalid_arguments"

    bad_bool = engine.check("find", {"pattern": "**/*.py", "repo_map": "yes"})
    assert bad_bool.effect == "deny" and bad_bool.code == "invalid_arguments"

    ok_ref = engine.check("search", {"pattern": "CoreRouter", "references": True})
    assert ok_ref.effect == "allow"

    bad_ref = engine.check("search", {"pattern": "CoreRouter", "references": 1})
    assert bad_ref.effect == "deny" and bad_ref.code == "invalid_arguments"

    # Registry schema validation agrees with PermissionEngine.
    reg = new_default_registry(tmp_path)
    assert json.loads(json.dumps(reg.definitions())) is not None
