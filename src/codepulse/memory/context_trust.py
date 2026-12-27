"""Explicit, per-project approval for automatically attached context."""
from __future__ import annotations

from dataclasses import dataclass
import difflib
import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING

from .. import trust_store, userdirs
from ..mutations import atomic_write
from ..prompt.budget import INSTRUCTION_BYTES, bounded_text
from .instructions import load_instructions

if TYPE_CHECKING:
    from .manager import MemoryManager

NOTICE = "项目指令或记忆尚未确认，已暂不加载。输入 /memory review 查看，/memory trust 确认。"
_MAX_DIFF_LINES = 80


def _path() -> Path:
    return userdirs.path("context_trust.yaml")


def _baseline_path(root: Path, kind: str) -> Path:
    key = hashlib.sha256(os.path.normcase(str(root.resolve())).encode("utf-8")).hexdigest()[:24]
    return userdirs.path("context_trust_baselines") / f"{key}_{kind}.txt"


_MAX_BASELINE_BYTES = max(INSTRUCTION_BYTES * 8, 512 * 1024)


def _read_baseline(root: Path, kind: str) -> str | None:
    path = _baseline_path(root, kind)
    try:
        if path.stat().st_size > _MAX_BASELINE_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _write_baseline(root: Path, kind: str, text: str) -> None:
    path = _baseline_path(root, kind)
    try:
        if text:
            atomic_write(path, text, mode=0o600)
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def _clear_baselines(root: Path) -> None:
    for kind in ("instructions", "memory"):
        try:
            _baseline_path(root, kind).unlink(missing_ok=True)
        except OSError:
            pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def approved(root: Path, kind: str, text: str) -> bool:
    return not text or trust_store.is_trusted(trust_store.load(_path()), str(root.resolve()), kind, _digest(text))


def prompt_instructions(work_dir: str | Path) -> str:
    root = Path(work_dir).resolve()
    project = load_instructions(root, source_scope="project")
    if not approved(root, "instructions", project):
        project = ""
    user = load_instructions(root, source_scope="user",
                             budget_bytes=INSTRUCTION_BYTES // 2 if project else INSTRUCTION_BYTES)
    return bounded_text("\n\n---\n\n".join(filter(None, (user, project))), INSTRUCTION_BYTES, "项目指令")


@dataclass(frozen=True)
class Review:
    root: Path
    instructions: str
    memory: str

    @property
    def pending(self) -> bool:
        return not (approved(self.root, "instructions", self.instructions)
                    and approved(self.root, "memory", self.memory))

    def preview(self) -> str:
        sections = []
        for label, kind, text in (("项目指令", "instructions", self.instructions),
                                  ("项目记忆索引", "memory", self.memory)):
            if not text:
                continue
            if approved(self.root, kind, text):
                sections.append(f"{label}（已确认）\n\n" + "\n".join(
                    "    " + line for line in text.splitlines()))
                continue
            baseline = _read_baseline(self.root, kind)
            if baseline is not None and baseline != text:
                diff_lines = list(
                    difflib.unified_diff(
                        baseline.splitlines(),
                        text.splitlines(),
                        fromfile=f"{label}（上次已确认）",
                        tofile=f"{label}（当前待确认）",
                        lineterm="",
                        n=2,
                    )
                )
                if diff_lines:
                    shown = diff_lines[:_MAX_DIFF_LINES]
                    more = f"\n    ...（其余 {len(diff_lines) - _MAX_DIFF_LINES} 行差异已省略）" if len(diff_lines) > _MAX_DIFF_LINES else ""
                    sections.append(
                        f"{label}（内容已变更，待重新确认 · 差异预览）\n\n"
                        + "\n".join("    " + line for line in shown)
                        + more
                    )
                    continue
            sections.append(f"{label}（待确认）\n\n" + "\n".join(
                "    " + line for line in text.splitlines()))
        return "\n\n".join(sections) or "当前项目没有可加载的指令或记忆索引。"

    def question(self) -> str:
        return (f"允许将 {self.root} 当前的项目指令和记忆索引随请求发送给模型？"
                "\n内容变化后需重新确认。可用 /memory review 先查看内容，/memory revoke 撤销。")


def review(manager: MemoryManager) -> Review:
    return Review(manager.project_root, load_instructions(manager.project_root, source_scope="project"),
                  manager.read_index("project"))


def accept(manager: MemoryManager, seen: Review) -> str:
    if seen != review(manager):
        return "项目或内容已变化，未保存授权。请重新查看并确认。"
    trust_store.remember_many(_path(), str(seen.root), {
        "instructions": _digest(seen.instructions), "memory": _digest(seen.memory),
    })
    _write_baseline(seen.root, "instructions", seen.instructions)
    _write_baseline(seen.root, "memory", seen.memory)
    return "已确认当前项目指令和记忆索引，从下一次请求开始生效。"


def prune_question(notes) -> str:
    listed = "\n".join(f"{note.scope} / {note.path.name}" for note in notes[:10])
    more = f"\n另有 {len(notes) - 10} 条。" if len(notes) > 10 else ""
    return f"将永久删除以下 {len(notes)} 条已过期记忆。是否继续？\n{listed}{more}"


def revoke(manager: MemoryManager) -> str:
    trust_store.forget(_path(), str(manager.project_root))
    _clear_baselines(manager.project_root)
    return "已撤销当前项目指令和记忆索引授权。已有对话记录仍会保留。"
