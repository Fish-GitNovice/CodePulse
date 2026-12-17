"""Pure-core tests covering remaining gaps in PermissionEngine, RepoMap, SpecCheck, and Compaction."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from codepulse.agent.spec_check import (
    Constraint,
    check_file,
    check_limits,
    check_require,
    extract_constraints,
    snapshot_workspace_files,
)
from codepulse.compact import manager as cm
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.permission import PermissionEngine
from codepulse.tool.repo_map import build_repo_map, classify_reference_line


def test_permission_engine_modes_git_terminal_review_and_registered_tools(tmp_path):
    user_dir = tmp_path / "user"
    proj_cfg = tmp_path / ".codepulse" / "permissions.yaml"
    proj_cfg.parent.mkdir(parents=True)
    proj_cfg.write_text(
        yaml.safe_dump({"rules": [{"rule": "run(git push)", "effect": "deny"}]}),
        encoding="utf-8",
    )

    parent = PermissionEngine(tmp_path, mode="default", user_dir=user_dir)
    child = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=user_dir, parent=parent)
    # Child cannot exceed parent mode
    assert child.mode == "default"
    with pytest.raises(ValueError, match="未知权限模式"):
        parent.set_mode("invalid_mode")  # type: ignore[arg-type]

    assert parent.cycle_mode() == "acceptEdits"
    assert parent.cycle_mode() == "plan"
    assert parent.check("deliver", {"path": "out.txt"}).effect == "deny"
    assert parent.cycle_mode() == "bypassPermissions"
    assert parent.check("deliver", {"path": ""}).code == "invalid_arguments"
    assert parent.check("deliver", {"path": "out.txt"}).allowed

    # Git tool checks: bad args, outside sandbox, shell deny propagation, plan mode, session allow
    assert parent.check("git_status", {"path": 123}).code == "invalid_arguments"  # type: ignore[dict-item]
    assert parent.check("git_status", {"path": str(tmp_path.parent)}).code == "path_outside_project"
    assert parent.check("git_status", {"path": "."}).code == "read_only"
    assert parent.check("git_push", {"path": "."}).effect == "deny"
    parent.set_mode("plan")
    assert parent.check("git_commit", {"path": ".", "message": "init"}).code == "plan_mode_blocked"
    parent.set_mode("default")
    assert parent.check("git_commit", {"path": ".", "message": "init"}).effect == "ask"
    parent.allow_for_session("git_commit", {"path": ".", "message": "init"})
    assert parent.check("git_commit", {"path": ".", "message": "init"}).code == "session_allow"

    # review_ui extra paths: invalid and denial propagation
    (tmp_path / "shot.png").write_bytes(b"png")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    assert parent.check("review_ui", {"path": "shot.png", "reference_path": "bad\x00.png"}).code == "invalid_arguments"
    assert parent.check("review_ui", {"path": "shot.png", "reference_path": ".env"}).effect == "deny"

    # terminal_screenshot validation, outside path, session allow
    assert parent.check("terminal_screenshot", {"command": "", "path": "s.png"}).code == "invalid_arguments"
    assert parent.check("terminal_screenshot", {"command": "echo ok", "path": str(tmp_path.parent / "s.png")}).effect == "deny"
    assert parent.check("terminal_screenshot", {"command": "echo ok", "path": "s.png"}).effect == "ask"
    parent.allow_for_session("terminal_screenshot", {"command": "echo ok", "path": "s.png"})
    assert parent.check("terminal_screenshot", {"command": "echo ok", "path": "s.png"}).code == "session_allow"

    # Automation tools: preview & browser outside path
    assert parent.check("open_preview", {"url": "ftp://bad"}).code == "invalid_arguments"
    assert parent.check("start_preview", {"path": str(tmp_path.parent / "a.html")}).code == "path_outside_project"
    assert parent.check("browser", {"action": "screenshot", "path": str(tmp_path.parent / "dl.png")}).code == "path_outside_project"

    # Registered MCP / skill / agent tools
    parent.register_external_tool("mcp__demo__tool", read_only=True)
    parent.register_skill_tool("MySkillRead", read_only=True)
    parent.register_skill_tool("MySkillWrite", read_only=False)
    parent.register_agent_tool("Explore", read_only=True)
    parent.register_agent_tool("Agent", read_only=False)
    assert parent.check("mcp__demo__tool", {}).code == "mcp_confirmation"
    assert parent.check("MySkillRead", {}).code == "read_only"
    assert parent.check("MySkillWrite", {}).code == "skill_confirmation"
    assert parent.check("Explore", {}).code == "read_only"
    assert parent.check("Agent", {}).code == "agent_confirmation"


def test_repo_map_ranking_budget_clipping_and_cache(tmp_path):
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("ignored suffix", encoding="utf-8")
    (tmp_path / "bin.py").write_bytes(b"\x00def x(): pass")
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe")

    empty_res = build_repo_map([(tmp_path / "notes.txt", "notes.txt"), (tmp_path / ".env", ".env")])
    assert "未找到可提取符号" in empty_res.content

    big_py = tmp_path / "many_symbols.py"
    big_py.write_text("\n".join(f"class CustomModel{i}:\n    pass" for i in range(30)), encoding="utf-8")
    ref_py = tmp_path / "consumer.py"
    ref_py.write_text("from many_symbols import CustomModel0\ndef use_model():\n    return CustomModel0()\n", encoding="utf-8")

    # Tight budget includes top file and truncates with diagnostic hint
    clipped = build_repo_map(
        [(big_py, "many_symbols.py"), (ref_py, "consumer.py")],
        focus="CustomModel0",
        max_chars=500,
    )
    assert clipped.truncated is True
    assert "many_symbols.py" in clipped.content and "truncated:" in clipped.content

    full = build_repo_map([(big_py, "many_symbols.py"), (ref_py, "consumer.py")], max_chars=32000)
    assert "(+6 symbols" in full.content
    assert classify_reference_line("def f(): pass", is_def=True) == "def"
    assert classify_reference_line("import os", is_def=False) == "import"
    assert classify_reference_line("x = f()", is_def=False) == "ref"


def test_spec_check_limits_require_files_and_workspace_snapshot(tmp_path, monkeypatch):
    # extract_constraints JSON keys + page/table limits
    prompt = "必须包含 `ALPHA-1`。最多 2 条要点。保存为 output.json。output.json 必须包含 `total_count` 和 `valid_sum`"
    constraints = extract_constraints(prompt)
    kinds = {c.kind for c in constraints}
    assert {"require", "limit", "file", "json_keys"} <= kinds

    # check_limits table and list violation
    table_c = Constraint("limit", "最多 2 行", limit=2, unit="行", scope="table")
    table_ans = "| A | B |\n|---|---|\n| 1 | a |\n| 2 | b |\n| 3 | c |\n"
    assert "超过上限" in check_limits(table_c, table_ans, [])

    # check_limits pptx per-page and page-count branches via mocked _pptx_body_limits
    import codepulse.agent.spec_check as sc

    deck = tmp_path / "slides.pptx"
    deck.write_bytes(b"zip")
    monkeypatch.setattr(sc, "_pptx_body_limits", lambda _p: [(1, 8), (2, 3)])
    page_c = Constraint("limit", "每页最多 5 条", limit=5, unit="条", scope="page")
    assert "第 1 页 8 条" in check_limits(page_c, "", [deck])
    slide_count_c = Constraint("limit", "最多 1 页", limit=1, unit="页", scope="list")
    assert "共 2 页" in check_limits(slide_count_c, "", [deck])

    # check_require space tolerance & artifact lookup
    out_md = tmp_path / "deliverable.md"
    out_md.write_text("Summary: 2026-04 / A verified", encoding="utf-8")
    req_c = Constraint("require", "必须包含", literal="2026-04/A")
    assert check_require(req_c, "2026-04 / A", []) == ""
    assert "找不到" in check_require(Constraint("require", "必须包含", literal="MISSING-KEY"), "text", [out_md])

    # check_file & snapshot_workspace_files
    assert check_file(Constraint("file", "输出文件", path="deliverable.md"), tmp_path) == ""
    assert "没有找到" in check_file(Constraint("file", "输出文件", path="missing.md"), tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x", encoding="utf-8")
    snapped = snapshot_workspace_files(tmp_path)
    assert out_md.resolve() in snapped and (tmp_path / ".git" / "config").resolve() not in snapped


def test_compact_manager_pairing_archive_refs_and_summary_preservation():
    from codepulse.llm.errors import NetworkError

    cm.set_auto_compact_enabled(False)
    assert cm.auto_compact_enabled() is False
    cm.set_auto_compact_enabled(True)
    assert cm.auto_compact_enabled() is True

    wrapped = RuntimeError("outer")
    wrapped.__cause__ = NetworkError("down")
    assert cm._is_transient_compaction_error(wrapped) is True
    assert cm._is_transient_compaction_error(ValueError("bad")) is False

    m1 = Message("assistant", "", tool_uses=[ToolUseBlock("id-1", "read", {"path": "a.py"})])
    m2 = Message("user", "", tool_results=[ToolResultBlock("id-1", "<persisted-output>\n完整内容已保存到：/tmp/raw-1.txt\n")])
    m3 = Message("user", "必须保留 `MUST-TOKEN` 并生成 `report.md`")

    assert cm._validate_tool_pairs([m1, m2]) is True
    assert cm._validate_tool_pairs([m2]) is False
    assert cm._split_preserves_tool_pairs([m1, m2], [m1], [m2]) is False
    assert cm._split_preserves_tool_pairs([m1, m2], [m1, m2], []) is True

    assert cm._prefix_archive_refs([m2]) == ["/tmp/raw-1.txt"]

    msg_diag = cm._verify_summary_preserves_state("只写了无关概述", [m3], [])
    assert "MUST-TOKEN" in msg_diag and "report.md" in msg_diag
    assert cm._verify_summary_preserves_state("包含 MUST-TOKEN 和 report.md", [m3], []) == ""
    assert SimpleNamespace(check=True)
