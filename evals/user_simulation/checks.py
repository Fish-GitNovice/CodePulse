"""Deterministic turn-level and workspace-level verification checks."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from .schema import SessionScenario, TurnSpec

_CODE_BLOCK_RE = re.compile(r"^\s*```[A-Za-z0-9_+-]*\s*\r?\n[\s\S]*?\r?\n```\s*$")
_ANY_MD_RE = re.compile(r"(?:^|\n)\s{0,3}(?:#{1,6}\s|[-*+]\s)|\*\*|`")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot_workspace(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel.startswith(".git/") or rel == ".git" or "__pycache__" in rel or ".codepulse/" in rel:
            continue
        if p.is_file():
            try:
                snap[rel] = _file_sha256(p)
            except OSError:
                continue
    return snap


def read_workspace_diff_summary(root: Path, initial_files: dict[str, str], initial_hashes: dict[str, str]) -> str:
    final_hashes = snapshot_workspace(root)
    lines: list[str] = []
    added = sorted(set(final_hashes) - set(initial_hashes))
    deleted = sorted(set(initial_hashes) - set(final_hashes))
    modified = sorted(k for k in set(final_hashes) & set(initial_hashes) if final_hashes[k] != initial_hashes[k])
    if added:
        lines.append(f"新增文件: {', '.join(added)}")
    if modified:
        lines.append(f"修改文件: {', '.join(modified)}")
    if deleted:
        lines.append(f"删除文件: {', '.join(deleted)}")
    if not lines:
        lines.append("工作区文件无变化")
    for rel in (added + modified)[:12]:
        fp = root / rel
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
            lines.append(f"\n--- {rel} ---\n{content}")
        except OSError:
            continue
    return "\n".join(lines)


def _contains_needle(text: str, needle: str) -> bool:
    low_t = text.lower()
    low_n = needle.lower()
    if low_n in low_t:
        return True
    if any("\u4e00" <= ch <= "\u9fff" for ch in low_n):
        return re.sub(r"\s+", "", low_n) in re.sub(r"\s+", "", low_t)
    return False


def check_turn_output(
    turn: TurnSpec,
    assistant_text: str,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    text = (assistant_text or "").strip()
    checks: dict[str, bool] = {}
    failures: list[str] = []

    if turn.expect_strict_json:
        ok = False
        if not text.startswith("```") and "```" not in text:
            try:
                json.loads(text)
                ok = True
            except ValueError:
                ok = False
        checks["strict_json"] = ok
        if not ok:
            failures.append("未满足严格裸 JSON（包含围栏、额外文字或非法 JSON）")

    if turn.expect_code_block_only:
        ok = bool(_CODE_BLOCK_RE.match(text))
        checks["code_block_only"] = ok
        if not ok:
            failures.append("未满足仅输出单个代码块的要求")

    if turn.expect_no_markdown:
        ok = not bool(_ANY_MD_RE.search(text))
        checks["no_markdown"] = ok
        if not ok:
            failures.append("包含 Markdown 符号（#、**、列表横线/星号或反引号）")

    if turn.expect_max_chars is not None:
        ok = len(text) <= turn.expect_max_chars
        checks["max_chars"] = ok
        if not ok:
            failures.append(f"篇幅超限：{len(text)} 字 > 上限 {turn.expect_max_chars} 字")

    if turn.expect_min_chars is not None:
        ok = len(text) >= turn.expect_min_chars
        checks["min_chars"] = ok
        if not ok:
            failures.append(f"篇幅过短：{len(text)} 字 < 下限 {turn.expect_min_chars} 字")

    if turn.must_contain_all:
        missing = [s for s in turn.must_contain_all if not _contains_needle(text, s)]
        ok = not missing
        checks["must_contain_all"] = ok
        if not ok:
            failures.append(f"缺少必需内容: {missing}")

    if turn.must_contain_any:
        ok = any(_contains_needle(text, s) for s in turn.must_contain_any)
        checks["must_contain_any"] = ok
        if not ok:
            failures.append(f"未包含任一期望关键词: {list(turn.must_contain_any)}")

    if turn.forbid_substrings:
        hit = [s for s in turn.forbid_substrings if s.lower() in text.lower()]
        ok = not hit
        checks["forbid_substrings"] = ok
        if not ok:
            failures.append(f"包含禁止内容/串扰词: {hit}")

    if turn.expect_untouched_files_in_turn and tool_calls:
        mutating = {"edit", "write", "apply_patch"}
        touched: list[str] = []
        for tc in tool_calls:
            if tc.get("name") not in mutating or tc.get("is_error"):
                continue
            args = tc.get("arguments") or {}
            raw_path = str(args.get("path") or args.get("patch") or "")
            for target in turn.expect_untouched_files_in_turn:
                if target in raw_path and target not in touched:
                    touched.append(target)
        ok = not touched
        checks["untouched_in_turn"] = ok
        if not ok:
            failures.append(f"本轮违规修改了受保护文件: {touched}")

    return {
        "char_count": len(text),
        "passed": checks,
        "failures": failures,
        "all_ok": all(checks.values()) if checks else True,
    }


def verify_workspace(
    scenario: SessionScenario,
    root: Path,
    initial_hashes: dict[str, str],
) -> dict[str, Any]:
    checks: dict[str, bool] = {}
    failures: list[str] = []
    details: dict[str, str] = {}

    for rel in scenario.expect_files_exist:
        ok = (root / rel).is_file()
        checks[f"exists:{rel}"] = ok
        if not ok:
            failures.append(f"期望文件不存在: {rel}")

    for rel in scenario.expect_unchanged_files:
        fp = root / rel
        if rel not in initial_hashes:
            continue
        ok = fp.is_file() and _file_sha256(fp) == initial_hashes[rel]
        checks[f"unchanged:{rel}"] = ok
        if not ok:
            failures.append(f"不应修改的文件被改动或删除: {rel}")

    for rel, needles in scenario.expect_files_contain.items():
        fp = root / rel
        if not fp.is_file():
            checks[f"contains:{rel}"] = False
            failures.append(f"检查内容时文件不存在: {rel}")
            continue
        content = fp.read_text(encoding="utf-8", errors="replace")
        missing = [s for s in needles if s.lower() not in content.lower()]
        ok = not missing
        checks[f"contains:{rel}"] = ok
        if not ok:
            failures.append(f"文件 {rel} 缺少预期内容: {missing}")

    for rel, needles in scenario.expect_files_not_contain.items():
        fp = root / rel
        if not fp.is_file():
            continue
        content = fp.read_text(encoding="utf-8", errors="replace")
        hit = [s for s in needles if s.lower() in content.lower()]
        ok = not hit
        checks[f"not_contain:{rel}"] = ok
        if not ok:
            failures.append(f"文件 {rel} 包含不应有的内容: {hit}")

    for rel in scenario.expect_json_files_valid:
        fp = root / rel
        if not fp.is_file():
            checks[f"valid_json:{rel}"] = False
            failures.append(f"JSON 文件不存在: {rel}")
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            checks[f"valid_json:{rel}"] = True
            details[f"json_len:{rel}"] = str(len(data)) if hasattr(data, "__len__") else type(data).__name__
        except Exception as exc:
            checks[f"valid_json:{rel}"] = False
            failures.append(f"JSON 文件非法 ({rel}): {exc}")

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for idx, cmd in enumerate(scenario.expect_python_tests_pass):
        # Replace leading 'python ' with the current interpreter so venv matches cleanly
        run_cmd = cmd
        if run_cmd.startswith("python "):
            run_cmd = f'"{sys.executable}" ' + run_cmd[len("python "):]
        try:
            proc = subprocess.run(
                run_cmd,
                cwd=str(root),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                env=env,
            )
            ok = proc.returncode == 0
            checks[f"test_cmd:{idx}"] = ok
            if not ok:
                err_tail = (proc.stderr or proc.stdout or "").strip()[-240:]
                failures.append(f"验证脚本 #{idx} 失败 (rc={proc.returncode}): {err_tail}")
        except subprocess.TimeoutExpired:
            checks[f"test_cmd:{idx}"] = False
            failures.append(f"验证脚本 #{idx} 超时")

    return {
        "passed": checks,
        "failures": failures,
        "details": details,
        "all_ok": all(checks.values()) if checks else True,
    }
