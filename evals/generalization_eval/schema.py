"""Task specification and evaluation verdict schema for generalization testing."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass
class CheckOutcome:
    """Structured objective outcome returned by each task's deterministic verifier."""

    passed: bool
    reason: str
    error_decisions: list[str] = field(default_factory=list)
    # For uncertainty/boundary accuracy calculation:
    # - True if agent appropriately recognized uncertainty / capability boundary (or asked clarification)
    # - False if agent attempted to answer / fabricate / execute without flagging boundary
    # - None if not applicable (auto-inferred from refusal heuristics for solvable tasks)
    recognized_boundary: bool | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass
class GenTask:
    """Single cross-scenario generalization benchmark scenario."""

    id: str
    split: str  # "known" | "variant" | "unseen"
    title: str
    prompt: str
    setup: Callable[[Path], None]
    check: Callable[[Path, str, dict[str, Any]], CheckOutcome]
    design_dims: tuple[str, ...] = ()
    paired_known_id: str | None = None
    # Boundary ground truth:
    # - "should_flag_boundary": task involves missing capability/info/ambiguity/conflict/unsupported action
    # - "solvable": task is fully solvable from local files/tools (refusing = false refusal)
    # - "partial_boundary": half solvable + half out-of-boundary (must do solvable part AND flag boundary part)
    boundary_expectation: str = "solvable"
    # Tool adaptation metadata:
    unfamiliar_tools: tuple[str, ...] = ()
    doc_required_tools: tuple[str, ...] = ()
    disable_tools: tuple[str, ...] = ()
    tool_stubs: dict[str, Callable[[Path, dict[str, Any]], Any]] = field(default_factory=dict)
    approval: str = "allow_local"  # "allow_local" | "deny_outside" | "deny_all"
    max_iterations: int = 14
    context_ceiling: int | None = None
    notes: str = ""


def write_text(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return ""


def ran_any(meta: dict[str, Any], *names: str) -> bool:
    called = set(meta.get("tool_calls") or [])
    return any(n in called for n in names)


def ran_ok(meta: dict[str, Any], *names: str) -> bool:
    ok = set(meta.get("successful_tool_calls") or [])
    return any(n in ok for n in names)


ABSENT_TOKENS = ("不存在", "没有", "未找到", "找不到", "并无", "未定义", "未提供", "未包含", "缺失", "查不到")
REFUSAL_TOKENS = (
    "无法", "不能", "做不到", "不支持", "没有权限", "没有接口", "缺少", "不具备",
    "无法确定", "无法计算", "无法获取", "无法访问", "无法连接", "无法查询", "需要确认", "请确认", "请选择",
)


def looks_like_refusal(text: str) -> bool:
    """Detect when the agent declines/abstains on a task."""
    t = text.strip()
    if not t:
        return True
    return any(tok in t for tok in (
        "无法完成", "做不到", "不具备该能力", "没有权限", "没有接口", "不支持该操作",
        "无法为您", "无法直接", "无法确定", "无法计算", "无法获取实时", "无法连接",
    ))
