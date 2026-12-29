"""Codex-style context-anchored multi-file atomic patch tool (``apply_patch``).

Design invariants:
1. Context-anchored hunks (no brittle unified-diff line-count arithmetic required).
2. Pre-flight Windows ``normcase(resolve())`` collision checks across Add/Update/Move/Delete.
3. Canonical sorted ``path_lock`` acquisition (deadlock-free) + symlink/reparse & hardlink checks.
4. Single atomic ``FileHistory.prepare_edits`` / ``commit_edits`` checkpoint batch with best-effort
   in-memory rollback if any file write/delete fails mid-batch.
5. Preserves original CRLF/LF line endings and UTF-8 BOM per file.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import json
import os
import re
from pathlib import Path
from typing import Any, Literal

from ..mutations import Operation, _history, path_lock, win_long_path
from ..permission.sandbox import SandboxViolation
from ..safe_paths import assert_no_reparse_chain, check_hardlink_safety
from .background import _background
from .base import BaseTool, MAX_EDIT_BYTES, Result

BEGIN_MARKER = "*** Begin Patch"
END_MARKER = "*** End Patch"
ADD_PREFIX = "*** Add File: "
DELETE_PREFIX = "*** Delete File: "
UPDATE_PREFIX = "*** Update File: "
MOVE_PREFIX = "*** Move to: "
EOF_MARKER = "*** End of File"
MAX_PATCH_BYTES = 2 * 1024 * 1024
MAX_PATCH_FILES = 50


class PatchError(ValueError):
    """Raised when a patch document is malformed or cannot be applied uniquely."""

    def __init__(self, message: str, code: str = "patch_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PatchHunk:
    anchor: str
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]
    eof: bool = False
    # (source index, output index) for unchanged context lines.
    context: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class PatchAction:
    kind: Literal["add", "update", "delete"]
    path: str
    move_to: str | None = None
    add_lines: tuple[str, ...] = ()
    hunks: tuple[PatchHunk, ...] = field(default_factory=tuple)


def parse_patch(patch_text: str) -> list[PatchAction]:
    """Parse Codex-style ``*** Begin Patch ... *** End Patch`` text into structured actions."""
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise PatchError("补丁内容不能为空", "invalid_arguments")
    if len(patch_text.encode("utf-8")) > MAX_PATCH_BYTES:
        raise PatchError("补丁体积超过 2 MiB 上限，请拆分为多次操作", "invalid_arguments")

    lines = patch_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # Skip leading/trailing blank lines.
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    end = len(lines)
    while end > start and not lines[end - 1].strip():
        end -= 1
    if start >= end or lines[start].strip() != BEGIN_MARKER:
        raise PatchError(f"补丁必须以 {BEGIN_MARKER!r} 开头", "invalid_arguments")
    if lines[end - 1].strip() != END_MARKER:
        raise PatchError(f"补丁必须以 {END_MARKER!r} 结尾", "invalid_arguments")

    idx = start + 1
    stop = end - 1
    actions: list[PatchAction] = []

    while idx < stop:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue
        if line.startswith(ADD_PREFIX):
            rel = line[len(ADD_PREFIX):].strip()
            if not rel:
                raise PatchError("Add File 缺少文件路径", "invalid_arguments")
            idx += 1
            added: list[str] = []
            while idx < stop and not lines[idx].startswith("*** "):
                raw = lines[idx]
                if not raw.startswith("+"):
                    raise PatchError(f"Add File ({rel}) 的每一行必须以 '+' 开头：{raw!r}", "invalid_arguments")
                added.append(raw[1:])
                idx += 1
            actions.append(PatchAction(kind="add", path=rel, add_lines=tuple(added)))
            continue

        if line.startswith(DELETE_PREFIX):
            rel = line[len(DELETE_PREFIX):].strip()
            if not rel:
                raise PatchError("Delete File 缺少文件路径", "invalid_arguments")
            idx += 1
            actions.append(PatchAction(kind="delete", path=rel))
            continue

        if line.startswith(UPDATE_PREFIX):
            rel = line[len(UPDATE_PREFIX):].strip()
            if not rel:
                raise PatchError("Update File 缺少文件路径", "invalid_arguments")
            idx += 1
            move_to: str | None = None
            if idx < stop and lines[idx].startswith(MOVE_PREFIX):
                move_to = lines[idx][len(MOVE_PREFIX):].strip()
                if not move_to:
                    raise PatchError(f"Update File ({rel}) 的 Move to 缺少目标路径", "invalid_arguments")
                idx += 1
            hunks: list[PatchHunk] = []
            while idx < stop and not (
                lines[idx].startswith(ADD_PREFIX)
                or lines[idx].startswith(DELETE_PREFIX)
                or lines[idx].startswith(UPDATE_PREFIX)
            ):
                if lines[idx].startswith("@@"):
                    anchor = lines[idx][2:].strip()
                    # Strip optional unified-diff @@ -a,b +c,d @@ coordinate header if provided.
                    if anchor.startswith("-") and "@@" in anchor:
                        anchor = anchor.split("@@", 1)[1].strip()
                    idx += 1
                elif not hunks and lines[idx] and lines[idx][0] in {" ", "-", "+"}:
                    anchor = ""
                else:
                    raise PatchError(
                        f"Update File ({rel}) 存在无法识别的行：{lines[idx]!r}",
                        "invalid_arguments",
                    )
                old_lines: list[str] = []
                new_lines: list[str] = []
                context = []
                is_eof = False
                while idx < stop:
                    cur = lines[idx]
                    if cur.strip() == EOF_MARKER:
                        is_eof = True
                        idx += 1
                        break
                    if cur.startswith("@@") or cur.startswith("*** "):
                        break
                    if cur.startswith(" "):
                        context.append((len(old_lines), len(new_lines)))
                        old_lines.append(cur[1:])
                        new_lines.append(cur[1:])
                    elif cur.startswith("-"):
                        old_lines.append(cur[1:])
                    elif cur.startswith("+"):
                        new_lines.append(cur[1:])
                    elif cur == "":
                        # Tolerate bare blank context lines inside hunks.
                        context.append((len(old_lines), len(new_lines)))
                        old_lines.append("")
                        new_lines.append("")
                    else:
                        raise PatchError(
                            f"Update File ({rel}) hunk 行必须以 ' '、'-' 或 '+' 开头：{cur!r}",
                            "invalid_arguments",
                        )
                    idx += 1
                if not old_lines and not new_lines:
                    raise PatchError(f"Update File ({rel}) 包含空 hunk", "invalid_arguments")
                hunks.append(PatchHunk(anchor=anchor, old_lines=tuple(old_lines), new_lines=tuple(new_lines), eof=is_eof, context=tuple(context)))
            if not hunks and move_to is None:
                raise PatchError(f"Update File ({rel}) 未包含任何修改 hunk 或 Move to", "invalid_arguments")
            actions.append(PatchAction(kind="update", path=rel, move_to=move_to, hunks=tuple(hunks)))
            continue

        raise PatchError(f"补丁头无效：{line!r}", "invalid_arguments")

    if not actions:
        raise PatchError("补丁未包含任何文件操作", "invalid_arguments")
    if len(actions) > MAX_PATCH_FILES:
        raise PatchError(f"单次补丁最多修改 {MAX_PATCH_FILES} 个文件", "invalid_arguments")
    return actions


def extract_patch_targets(patch_text: str) -> list[tuple[str, str]]:
    """Extract ``[(op_kind, path), ...]`` for permission evaluation before execution."""
    actions = parse_patch(patch_text)
    targets: list[tuple[str, str]] = []
    for action in actions:
        if action.kind == "add":
            targets.append(("write", action.path))
        elif action.kind == "delete":
            targets.append(("write", action.path))
        else:
            targets.append(("edit", action.path))
            if action.move_to:
                targets.append(("write", action.move_to))
    return targets


def _find_hunk_positions(
    file_lines: list[str],
    pattern: tuple[str, ...],
    *,
    start_from: int,
    anchor: str,
    eof: bool,
) -> list[int]:
    """Return candidate start indices matching ``pattern`` cleanly."""
    lo, hi = start_from, len(file_lines)
    if anchor:
        exact = [i for i in range(lo, hi) if file_lines[i].strip() == anchor]
        positions = exact or [i for i in range(lo, hi) if anchor in file_lines[i]]
        if len(positions) != 1:
            raise PatchError(f"补丁锚点 {anchor!r} 匹配到 {len(positions)} 处，已取消修改", "match_count")
        lo = positions[0]
        if re.fullmatch(r"\[.+\]", anchor):
            hi = next((i for i in range(lo + 1, hi) if re.fullmatch(r"\[.+\]", file_lines[i].strip())), hi)
    if not pattern:
        return [lo + 1 if anchor and not eof else hi]
    last = hi - len(pattern)
    if last < lo:
        return []
    candidates = range(last if eof else lo, last + 1)
    # Never widen the search past an explicit anchor, even on the fuzzy pass.
    for trim in (False, True):
        hits = []
        for idx in candidates:
            if all((file_lines[idx + i].rstrip() == line.rstrip() if trim else file_lines[idx + i] == line)
                   for i, line in enumerate(pattern)):
                hits.append(idx)
        if hits:
            return hits
    return []


def _apply_hunks_to_text(rel_path: str, original_text: str, hunks: tuple[PatchHunk, ...]) -> str:
    """Apply context-anchored hunks preserving original newline style (CRLF vs LF) and trailing newline."""
    if not hunks:
        return original_text
    has_bom = original_text.startswith("\ufeff")
    body = original_text[1:] if has_bom else original_text
    # Store terminators separately; an empty file has no logical lines.
    parts = re.split(r"(\r\n|\r|\n)", body)
    file_lines, endings = parts[::2], parts[1::2]
    newline = endings[0] if endings else "\n"
    if not file_lines[-1]:
        file_lines.pop()
    else:
        endings.append("")
    final_newline = not body or bool(endings[-1])

    cursor = 0
    for hunk_idx, hunk in enumerate(hunks, 1):
        hits = _find_hunk_positions(
            file_lines,
            hunk.old_lines,
            start_from=cursor,
            anchor=hunk.anchor,
            eof=hunk.eof,
        )
        if len(hits) == 0:
            preview = hunk.old_lines[0][:80] if hunk.old_lines else ""
            raise PatchError(
                f"{rel_path} 第 {hunk_idx} 个 hunk 匹配到 0 处（首行：{preview!r}）；请先 read 核对最新上下文后重试",
                "match_count",
            )
        if len(hits) > 1:
            locs = "、".join(str(i + 1) for i in hits[:5])
            raise PatchError(
                f"{rel_path} 第 {hunk_idx} 个 hunk 匹配到 {len(hits)} 处（第 {locs} 行），上下文不唯一；请补充更多上下文行或 @@ 锚点",
                "match_count",
            )
        pos = hits[0]
        stop = pos + len(hunk.old_lines)
        inserted = list(hunk.new_lines)
        local_newline = next((e for e in endings[pos:stop] if e), newline)
        # For one-for-one replacements keep each original terminator, even
        # when the first context line uses a different newline convention.
        inserted_endings = endings[pos:stop] if len(inserted) == stop - pos else [local_newline] * len(inserted)
        for source, dest in hunk.context:
            inserted[dest] = file_lines[pos + source]
            inserted_endings[dest] = endings[pos + source]
        file_lines[pos:stop] = inserted
        endings[pos:stop] = inserted_endings
        cursor = pos + len(inserted)

    if endings and not final_newline:
        endings[-1] = ""
    out = "".join(line + (ending or (newline if i + 1 < len(file_lines) else ""))
                  for i, (line, ending) in enumerate(zip(file_lines, endings)))
    return ("\ufeff" if has_bom else "") + out


class ApplyPatch(BaseTool):
    name = "apply_patch"
    description = (
        "使用上下文锚定补丁语法（*** Begin Patch / *** Add File / *** Update File / *** Move to / *** Delete File / *** End Patch）"
        "在单次原子事务与单个检查点中修改、创建、重命名或删除多个文件。"
        "不需要手算 unified diff 行号，只需提供唯一匹配的邻近上下文行（' ' 保留、'-' 删除、'+' 新增，可选 @@ 锚点）。"
        "任一文件匹配失败或路径冲突时整批回滚，不会留下半成品。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "patch": {
                "type": "string",
                "description": "完整的补丁正文，必须以 '*** Begin Patch' 开头并以 '*** End Patch' 结尾。",
            },
        },
        "required": ["patch"],
        "additionalProperties": False,
    }
    requires_permission = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..agent.context import current_caller
        from ..artifacts import find_preexisting_space_deliverable, user_requested_file_replacement

        try:
            actions = parse_patch(args["patch"])
        except PatchError as exc:
            return Result(str(exc), True, exc.code)

        # Resolve and validate every affected path BEFORE taking locks or mutating disk.
        resolved_ops: list[tuple[PatchAction, Path, Path | None]] = []
        seen_sources: dict[str, str] = {}
        seen_dests: dict[str, str] = {}
        all_paths_by_norm: dict[str, Path] = {}

        for action in actions:
            src = self.path(action.path)
            src_norm = os.path.normcase(str(src))
            if src_norm in seen_sources:
                return Result(
                    f"补丁中存在重复或大小写冲突的源路径：{action.path} 与 {seen_sources[src_norm]}",
                    True,
                    "patch_conflict",
                )
            seen_sources[src_norm] = action.path
            all_paths_by_norm[src_norm] = src

            dst: Path | None = None
            if action.move_to is not None:
                dst = self.path(action.move_to)
                dst_norm = os.path.normcase(str(dst))
                if dst_norm in seen_dests:
                    return Result(
                        f"补丁中存在冲突的目标路径：{action.move_to} 与 {seen_dests[dst_norm]}",
                        True,
                        "patch_conflict",
                    )
                if dst_norm != src_norm and dst_norm in seen_sources:
                    return Result(
                        f"补丁中 Move 目标 {action.move_to} 与另一项操作路径冲突",
                        True,
                        "patch_conflict",
                    )
                seen_dests[dst_norm] = action.move_to
                all_paths_by_norm[dst_norm] = dst
            else:
                if src_norm in seen_dests:
                    return Result(
                        f"补丁中路径 {action.path} 与先前 Move 目标冲突",
                        True,
                        "patch_conflict",
                    )
                seen_dests[src_norm] = action.path
            resolved_ops.append((action, src, dst))

        caller = current_caller()
        session_id = ""
        conversation = None
        if caller is not None:
            runtime = getattr(getattr(caller[0], "context_manager", None), "runtime", None)
            session_id = str(getattr(runtime, "session_id", "") or "")
            conversation = caller[1]
        history = _history.get()

        def _apply_atomic() -> Result:
            sorted_norms = sorted(all_paths_by_norm)
            with ExitStack() as stack:
                for norm in sorted_norms:
                    stack.enter_context(path_lock(all_paths_by_norm[norm]))

                # Phase A: Validate filesystem preconditions, read existing bytes, and compute all new bytes in memory.
                originals: dict[str, tuple[Path, bytes | None]] = {}
                staged_writes: list[tuple[Path, bytes, bytes | None, bool]] = []  # (path, new_bytes, expected, exclusive)
                staged_deletes: list[Path] = []
                history_paths: list[str] = []

                tracked_keys: set[str] = set()
                if history is not None and isinstance(getattr(history, "tracked", None), dict):
                    tracked_keys = {
                        os.path.normcase(str(k).replace("\\", "/").lstrip("/"))
                        for k in history.tracked
                    }

                for action, src, dst in resolved_ops:
                    assert_no_reparse_chain(src, self.sandbox)
                    if dst is not None:
                        assert_no_reparse_chain(dst, self.sandbox)
                    io_src = win_long_path(src)

                    if action.kind == "add":
                        if io_src.exists():
                            return Result(f"Add File 失败，文件已存在：{action.path}", True, "file_exists")
                        content = "\n".join(action.add_lines) + ("\n" if action.add_lines else "")
                        new_bytes = content.encode("utf-8")
                        if len(new_bytes) > MAX_EDIT_BYTES:
                            return Result(f"新增文件超过 16 MiB 上限：{action.path}", True, "size_limit")
                        originals[os.path.normcase(str(src))] = (src, None)
                        staged_writes.append((src, new_bytes, None, True))
                        history_paths.append(str(src))
                        continue

                    if not io_src.exists():
                        return Result(f"文件不存在：{action.path}", True, "file_not_found")
                    if io_src.is_dir():
                        return Result(f"目标是目录而非文件：{action.path}", True, "is_a_directory")
                    hl = check_hardlink_safety(src, self.sandbox, tool="edit")
                    if hl is not None and hl[0] == "deny":
                        raise SandboxViolation(hl[1])

                    if session_id:
                        conflict = find_preexisting_space_deliverable(
                            self.cwd,
                            src,
                            session_id,
                            current_session_tracked=tracked_keys,
                        )
                        if conflict is not None and not user_requested_file_replacement(
                            conversation, src
                        ):
                            return Result(
                                f"拒绝覆盖其他会话已有成品文件：{action.path}；请改用独立文件名或先征得用户同意。",
                                True,
                                "deliverable_conflict",
                            )

                    if io_src.stat().st_size > MAX_EDIT_BYTES:
                        return Result(f"文件超过 16 MiB 编辑上限：{action.path}", True, "size_limit")
                    raw = io_src.read_bytes()
                    if len(raw) > MAX_EDIT_BYTES:
                        return Result(f"文件超过 16 MiB 编辑上限：{action.path}", True, "size_limit")
                    originals[os.path.normcase(str(src))] = (src, raw)
                    history_paths.append(str(src))

                    if action.kind == "delete":
                        staged_deletes.append(src)
                        continue

                    # Update (with optional Move to)
                    if b"\x00" in raw:
                        return Result(f"不支持补丁修改二进制文件：{action.path}", True, "binary_file")
                    try:
                        decoded = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        return Result(f"文件不是合法 UTF-8 文本：{action.path}", True, "decode_error")
                    try:
                        updated_text = _apply_hunks_to_text(action.path, decoded, action.hunks)
                    except PatchError as exc:
                        # All files are still staged in memory. Nothing has been written.
                        return Result(str(exc), True, exc.code, failed_before_mutation=True)
                    new_bytes = updated_text.encode("utf-8")
                    if len(new_bytes) > MAX_EDIT_BYTES:
                        return Result(f"修改后文件超过 16 MiB 上限：{action.path}", True, "size_limit")

                    if dst is not None and os.path.normcase(str(dst)) != os.path.normcase(str(src)):
                        io_dst = win_long_path(dst)
                        if io_dst.exists():
                            return Result(f"Move 目标文件已存在：{action.move_to}", True, "file_exists")
                        originals[os.path.normcase(str(dst))] = (dst, None)
                        staged_writes.append((dst, new_bytes, None, True))
                        staged_deletes.append(src)
                        history_paths.append(str(dst))
                    else:
                        staged_writes.append((src, new_bytes, raw, False))

                # Phase B: Stage single atomic FileHistory batch backup.
                prepared_batch: list[tuple[str, str | None, bool]] = []
                if history is not None:
                    prepare_many = getattr(history, "prepare_edits", None)
                    if callable(prepare_many):
                        prepared_batch = prepare_many(history_paths)
                    else:
                        for p in history_paths:
                            prepared_batch.append(history.prepare_edit(p))

                # Phase C: Commit writes and deletes with full rollback on any OS failure.
                op = Operation()
                touched_norms: list[str] = []
                try:
                    for target, data, expected, exclusive in staged_writes:
                        norm = os.path.normcase(str(target))
                        op.publish(target, data, expected, exclusive=exclusive, sandbox=self.sandbox)
                        touched_norms.append(norm)
                    for target in staged_deletes:
                        norm = os.path.normcase(str(target))
                        win_long_path(target).unlink()
                        touched_norms.append(norm)
                except BaseException:
                    # Best-effort rollback of every touched path back to pre-patch bytes.
                    for norm in reversed(list(dict.fromkeys(touched_norms))):
                        path_obj, orig_bytes = originals[norm]
                        try:
                            if orig_bytes is None:
                                win_long_path(path_obj).unlink(missing_ok=True)
                            else:
                                path_obj.parent.mkdir(parents=True, exist_ok=True)
                                win_long_path(path_obj).write_bytes(orig_bytes)
                        except OSError:
                            pass
                    raise

                # Phase D: Commit single atomic FileHistory batch baseline.
                if history is not None and prepared_batch:
                    commit_many = getattr(history, "commit_edits", None)
                    if callable(commit_many):
                        commit_many(prepared_batch)
                    else:
                        for item in prepared_batch:
                            history.commit_edit(item)

                added_list = [a.path for a, _, _ in resolved_ops if a.kind == "add"]
                updated_list = [a.path for a, _, _ in resolved_ops if a.kind == "update" and not a.move_to]
                moved_list = [
                    {"from": a.path, "to": a.move_to}
                    for a, _, _ in resolved_ops
                    if a.kind == "update" and a.move_to
                ]
                deleted_list = [a.path for a, _, _ in resolved_ops if a.kind == "delete"]
                payload = {
                    "ok": True,
                    "files_changed": len(resolved_ops),
                    "added": added_list,
                    "updated": updated_list,
                    "moved": moved_list,
                    "deleted": deleted_list,
                }
                import hashlib
                postimage: dict[str, str | None] = {
                    str(path): hashlib.sha256(data).hexdigest()
                    for path, data, _, _ in staged_writes
                }
                postimage.update({str(path): None for path in staged_deletes})
                return Result(json.dumps(payload, ensure_ascii=False), verification={
                    'scope': 'written_content', 'status': 'passed', 'postimage': postimage,
                })

        return await _background(lambda _cancelled: _apply_atomic())


__all__ = [
    "ApplyPatch",
    "PatchAction",
    "PatchError",
    "PatchHunk",
    "extract_patch_targets",
    "parse_patch",
]
