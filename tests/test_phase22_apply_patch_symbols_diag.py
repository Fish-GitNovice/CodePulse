"""Phase 2.2 regression tests: apply_patch atomic multi-file edits/moves/deletes/CRLF/rollback/checkpoint/permissions, tree-sitter symbols, structured diagnostics."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from codepulse.filehistory import FileHistory
from codepulse.mutations import mutation_history
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry
from codepulse.tool.diagnostics import parse_command_diagnostics
from codepulse.tool.symbols import extract_symbols, tree_sitter_available


def test_apply_patch_add_update_move_delete_crlf_and_atomic_checkpoint(tmp_path):
    (tmp_path / "keep.py").write_bytes(b"def alpha():\r\n    return 1\r\n")
    (tmp_path / "old.py").write_text("x = 10\n", encoding="utf-8")
    (tmp_path / "obsolete.txt").write_text("bye\n", encoding="utf-8")

    history = FileHistory(tmp_path, "sess-patch-1")
    history.make_snapshot([], "before patch")
    registry = new_default_registry(tmp_path)

    patch = """*** Begin Patch
*** Add File: created.py
+def hello():
+    return "world"
*** Update File: keep.py
@@ def alpha():
 def alpha():
-    return 1
+    return 42
*** Update File: old.py
*** Move to: renamed.py
@@
-x = 10
+x = 99
*** Delete File: obsolete.txt
*** End Patch"""

    with mutation_history(history):
        res = asyncio.run(registry.execute("apply_patch", {"patch": patch}))

    assert not res.is_error, res.content
    data = json.loads(res.content)
    assert data["files_changed"] == 4
    assert data["added"] == ["created.py"]
    assert data["updated"] == ["keep.py"]
    assert data["moved"] == [{"from": "old.py", "to": "renamed.py"}]
    assert data["deleted"] == ["obsolete.txt"]

    assert (tmp_path / "created.py").read_text(encoding="utf-8") == 'def hello():\n    return "world"\n'
    # CRLF preserved strictly!
    keep_bytes = (tmp_path / "keep.py").read_bytes()
    assert keep_bytes == b"def alpha():\r\n    return 42\r\n"
    assert not (tmp_path / "old.py").exists()
    assert (tmp_path / "renamed.py").read_text(encoding="utf-8") == "x = 99\n"
    assert not (tmp_path / "obsolete.txt").exists()

    # Single atomic checkpoint rewind restores ALL 4 files cleanly!
    history.rewind(0)
    assert not (tmp_path / "created.py").exists()
    assert (tmp_path / "keep.py").read_bytes() == b"def alpha():\r\n    return 1\r\n"
    assert (tmp_path / "old.py").read_text(encoding="utf-8") == "x = 10\n"
    assert not (tmp_path / "renamed.py").exists()
    assert (tmp_path / "obsolete.txt").read_text(encoding="utf-8") == "bye\n"


def test_apply_patch_rejects_windows_case_collision_and_move_conflict(tmp_path):
    (tmp_path / "foo.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "bar.py").write_text("b = 2\n", encoding="utf-8")
    registry = new_default_registry(tmp_path)

    # Case collision on Windows (or duplicate path on POSIX)
    dup_name = "Foo.py" if os.name == "nt" else "foo.py"
    patch_dup = f"""*** Begin Patch
*** Update File: foo.py
@@
-a = 1
+a = 2
*** Update File: {dup_name}
@@
-a = 1
+a = 3
*** End Patch"""
    res_dup = asyncio.run(registry.execute("apply_patch", {"patch": patch_dup}))
    assert res_dup.is_error and res_dup.code == "patch_conflict"
    assert (tmp_path / "foo.py").read_text(encoding="utf-8") == "a = 1\n"

    # Move A -> B colliding with Update B
    patch_move_clash = """*** Begin Patch
*** Update File: foo.py
*** Move to: bar.py
@@
-a = 1
+a = 2
*** Update File: bar.py
@@
-b = 2
+b = 3
*** End Patch"""
    res_clash = asyncio.run(registry.execute("apply_patch", {"patch": patch_move_clash}))
    assert res_clash.is_error and res_clash.code == "patch_conflict"


def test_apply_patch_fails_atomically_on_second_file_mismatch_without_touching_first(tmp_path):
    (tmp_path / "a.py").write_text("v = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("w = 2\n", encoding="utf-8")
    registry = new_default_registry(tmp_path)

    patch = """*** Begin Patch
*** Update File: a.py
@@
-v = 1
+v = 999
*** Update File: b.py
@@
-nonexistent_line
+w = 888
*** End Patch"""
    res = asyncio.run(registry.execute("apply_patch", {"patch": patch}))
    assert res.is_error and res.code == "match_count"
    # First file MUST remain untouched!
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "v = 1\n"
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "w = 2\n"


def test_apply_patch_permissions_enforce_every_target_path(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user", mode="acceptEdits")
    ok_patch = """*** Begin Patch
*** Add File: src/app.py
+x = 1
*** End Patch"""
    assert engine.check("apply_patch", {"patch": ok_patch}).effect == "allow"

    # Sensitive config file inside patch must escalate even under acceptEdits!
    sensitive_patch = """*** Begin Patch
*** Add File: src/app.py
+x = 1
*** Update File: pyproject.toml
@@
-a = 1
+a = 2
*** End Patch"""
    dec = engine.check("apply_patch", {"patch": sensitive_patch})
    assert dec.effect in {"ask", "deny"}

    # Outside-project path inside patch must be denied or asked, never silently allowed!
    outside_patch = """*** Begin Patch
*** Add File: ../escape.py
+evil = True
*** End Patch"""
    assert engine.check("apply_patch", {"patch": outside_patch}).effect != "allow"

    # Plan mode blocks apply_patch.
    plan_engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user", mode="plan")
    assert plan_engine.check("apply_patch", {"patch": ok_patch}).effect == "deny"


def test_symbols_extraction_and_optional_tree_sitter_probe():
    assert isinstance(tree_sitter_available(), bool)
    ts_code = """
export interface User {
  id: string;
}
export class UserService {
  getUser(id: string): User {
    return { id };
  }
}
"""
    syms = extract_symbols(Path("user_service.ts"), ts_code)
    names = {s.name for s in syms}
    assert "User" in names
    assert "UserService" in names
    assert any(n.endswith("getUser") for n in names)


def test_structured_command_diagnostics_parsers():
    pytest_out = (
        "FAILED tests/test_math.py::test_add - AssertionError: assert 3 == 4\n"
        "FAILED tests/test_math.py::test_sub - ValueError: bad\n"
        "========================= 2 failed, 5 passed in 0.42s =========================\n"
    )
    diag = parse_command_diagnostics(pytest_out, "", 1)
    assert diag is not None
    assert diag["framework"] == "pytest"
    assert diag["passed"] == 5 and diag["failed"] == 2
    assert len(diag["failures"]) == 2
    assert diag["failures"][0]["file"] == "tests/test_math.py"

    mypy_out = "src/app.py:42: error: Incompatible types [assignment]\nFound 1 error in 1 file\n"
    diag_mypy = parse_command_diagnostics(mypy_out, "", 1)
    assert diag_mypy is not None and diag_mypy["framework"] == "mypy"
    assert diag_mypy["failures"][0]["line"] == 42 and diag_mypy["failures"][0]["code"] == "assignment"

    ruff_out = "src/app.py:10:1: F401 `os` imported but unused\n"
    diag_ruff = parse_command_diagnostics(ruff_out, "", 1)
    assert diag_ruff is not None and diag_ruff["framework"] == "ruff"

    tsc_out = "src/index.ts(15,7): error TS2322: Type 'string' is not assignable to type 'number'.\n"
    diag_tsc = parse_command_diagnostics(tsc_out, "", 2)
    assert diag_tsc is not None and diag_tsc["framework"] == "tsc"
    assert diag_tsc["failures"][0]["code"] == "TS2322"

    # Plain shell output returns None (no noise).
    assert parse_command_diagnostics("hello world\n", "", 0) is None
