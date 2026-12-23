"""Token-budgeted repository symbol map with cross-file reference ranking."""
from __future__ import annotations

import codecs
from collections import OrderedDict
from dataclasses import dataclass
import os
from pathlib import Path
import re
import threading
from typing import Iterable

from ..permission.rule import secret_file_name
from ..secret_guard import redact_with_notice
from .base import MAX_CONTENT, Result
from .search import ScanBudget
from .symbols import CodeSymbol, extract_symbols

SOURCE_SUFFIXES: frozenset[str] = frozenset({
    ".py", ".pyi",
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
    ".go", ".rs",
    ".java", ".kt", ".kts", ".cs",
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp",
})

DEFAULT_REPO_MAP_CHARS = 12_000
MIN_REPO_MAP_CHARS = 500
MAX_REPO_MAP_CHARS = 32_000
MAX_MAP_SOURCE_FILES = 2_000
_MAX_FILE_SYMBOLS = 24
_MAX_CACHE_ENTRIES = 2_048

_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{1,80}\b")
_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:import\s+|from\s+\S+\s+import\s+|use\s+|using\s+|#include\b|"
    r"(?:export\s+)?(?:import|require)\b|package\s+)"
)
_NOISE_SYMBOLS: frozenset[str] = frozenset({
    "__init__", "__str__", "__repr__", "__len__", "__iter__", "__next__",
    "__enter__", "__exit__", "__call__", "__eq__", "__hash__", "__getattr__",
    "main", "run", "get", "set", "close", "open", "read", "write", "init",
    "setup", "teardown", "build", "render", "update", "reset", "clear",
    "load", "save", "parse", "format", "check", "validate", "handle",
    "start", "stop", "name", "value", "data", "item", "items", "state",
})


@dataclass(frozen=True, slots=True)
class _IndexedFile:
    stamp: tuple[int, int]
    symbols: tuple[CodeSymbol, ...]
    identifiers: frozenset[str]


_CACHE_LOCK = threading.Lock()
_FILE_CACHE: OrderedDict[str, _IndexedFile] = OrderedDict()


def _base_symbol_name(name: str) -> str:
    tail = name.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
    return tail.split("(", 1)[0].strip()


def _read_utf8_prefix(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_CONTENT + 1)
    except OSError:
        return None
    if b"\x00" in data:
        return None
    clipped = len(data) > MAX_CONTENT
    try:
        decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="strict")
        return decoder.decode(data[:MAX_CONTENT], final=not clipped)
    except UnicodeDecodeError:
        return None


def _index_file(path: Path) -> _IndexedFile | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    stamp = (stat.st_mtime_ns, stat.st_size)
    key = os.path.normcase(str(path))
    with _CACHE_LOCK:
        cached = _FILE_CACHE.get(key)
        if cached is not None and cached.stamp == stamp:
            _FILE_CACHE.move_to_end(key)
            return cached
    text = _read_utf8_prefix(path)
    if text is None:
        return None
    symbols = tuple(extract_symbols(path, text))
    identifiers = frozenset(
        tok for tok in _IDENT_RE.findall(text)
        if len(tok) >= 3 and tok not in _NOISE_SYMBOLS
    )
    entry = _IndexedFile(stamp=stamp, symbols=symbols, identifiers=identifiers)
    with _CACHE_LOCK:
        _FILE_CACHE[key] = entry
        _FILE_CACHE.move_to_end(key)
        while len(_FILE_CACHE) > _MAX_CACHE_ENTRIES:
            _FILE_CACHE.popitem(last=False)
    return entry


def _focus_terms(focus: str) -> tuple[str, ...]:
    terms = [t.casefold() for t in re.findall(r"[A-Za-z0-9_./-]+|[\u4e00-\u9fff]+", focus or "") if len(t) >= 2]
    return tuple(dict.fromkeys(terms))


def _format_symbol_line(sym: CodeSymbol) -> str:
    span = f"L{sym.start_line}-{sym.end_line}" if sym.end_line > sym.start_line else f"L{sym.start_line}"
    detail = sym.signature or f"{sym.kind} {sym.name}"
    if len(detail) > 100:
        detail = detail[:97] + "..."
    return f"  {span:<11} [{sym.kind}] {detail}"


def build_repo_map(
    files: Iterable[tuple[Path, str]],
    *,
    focus: str = "",
    max_chars: int = DEFAULT_REPO_MAP_CHARS,
    max_files: int = MAX_MAP_SOURCE_FILES,
    budget: ScanBudget | None = None,
) -> Result:
    """Build a cross-file ranked repository symbol map within *max_chars*."""
    budget_chars = max(MIN_REPO_MAP_CHARS, min(MAX_REPO_MAP_CHARS, int(max_chars)))
    terms = _focus_terms(focus)
    indexed: list[tuple[str, _IndexedFile]] = []
    budget = budget or ScanBudget()
    ident_file_counts: dict[str, int] = {}
    scanned = 0
    clipped = False

    for path, rel_display in files:
        if not budget.available():
            break
        if path.suffix.lower() not in SOURCE_SUFFIXES:
            continue
        if secret_file_name(str(path)) is not None:
            continue
        scanned += 1
        if scanned > max_files:
            clipped = True
            break
        entry = _index_file(path)
        if entry is None:
            continue
        indexed.append((rel_display, entry))
        for tok in entry.identifiers:
            ident_file_counts[tok] = ident_file_counts.get(tok, 0) + 1

    if not indexed:
        return budget.annotate(Result("未找到可提取符号的源码文件（可调整 pattern/path 或改用 search）。"))

    ranked: list[tuple[tuple[int, int, int, str], str, int, list[tuple[int, CodeSymbol]]]] = []
    for rel, entry in indexed:
        if not budget.available():
            if not ranked:
                # Preserve a small, explicitly unranked outline on timeout.
                sample = [rel, *(_format_symbol_line(s) for s in entry.symbols[:_MAX_FILE_SYMBOLS])]
                text = redact_with_notice("\n".join(["# Repo Map（未完成排名）", *sample])[:budget_chars])
                return budget.annotate(Result(text, truncated=True))
            break
        rel_low = rel.casefold()
        path_hits = sum(1 for t in terms if t in rel_low) if terms else 0
        file_ref_total = 0
        sym_rows: list[tuple[int, CodeSymbol]] = []
        seen_names: set[str] = set()
        for sym in entry.symbols:
            base = _base_symbol_name(sym.name)
            total_mentions = ident_file_counts.get(base, 1) if base and base not in _NOISE_SYMBOLS else 1
            cross_refs = max(0, total_mentions - 1)
            if base and base not in seen_names:
                seen_names.add(base)
                file_ref_total += cross_refs
            sym_focus = sum(1 for t in terms if t in sym.name.casefold() or t in sym.signature.casefold()) if terms else 0
            sym_score = sym_focus * 100 + cross_refs * 5 + (2 if sym.kind in {"class", "interface", "struct", "trait"} else 1)
            sym_rows.append((sym_score, sym))

        if not sym_rows and not path_hits:
            continue

        file_sym_focus = sum(
            1 for t in terms
            if any(t in s.name.casefold() or t in s.signature.casefold() for _, s in sym_rows)
        ) if terms else 0
        focus_score = path_hits * 200 + file_sym_focus * 80
        # Sort key descending for scores, ascending for rel path.
        sort_key = (-focus_score, -file_ref_total, -len(sym_rows), rel)
        sym_rows.sort(key=lambda item: (-item[0], item[1].start_line))
        ranked.append((sort_key, rel, file_ref_total, sym_rows))

    if not ranked:
        return Result("已扫描源码文件，但未提取到结构化符号（可改用 search 按正则检索）。")

    ranked.sort(key=lambda item: item[0])

    blocks: list[str] = []
    used_chars = 220  # Reserve room for header and footer summary.
    shown_files = 0
    for _, rel, refs, sym_rows in ranked:
        header = f"{rel}  [refs:{refs} | symbols:{len(sym_rows)}]"
        selected_syms = [sym for _, sym in sym_rows[:_MAX_FILE_SYMBOLS]]
        selected_syms.sort(key=lambda s: s.start_line)
        entry_lines = [header, *(_format_symbol_line(s) for s in selected_syms)]
        if len(sym_rows) > len(selected_syms):
            entry_lines.append(f"  ... (+{len(sym_rows) - len(selected_syms)} symbols; use read(path={rel!r}, outline=true))")
        block = "\n".join(entry_lines)
        if blocks and used_chars + len(block) + 2 > budget_chars:
            clipped = True
            break
        if not blocks and used_chars + len(block) > budget_chars:
            # Always include at least the top-ranked file, trimmed if needed.
            avail = max(120, budget_chars - used_chars)
            marker = f"\n  ... [truncated; use read(path={rel!r}, outline=true)]"
            keep = max(40, avail - len(marker))
            block = block[:keep].rstrip() + marker
            blocks.append(block)
            used_chars += len(block) + 2
            shown_files += 1
            clipped = True
            break
        blocks.append(block)
        used_chars += len(block) + 2
        shown_files += 1

    focus_note = f" | focus={focus!r}" if focus.strip() else ""
    summary = (
        f"# Repo Map（扫描 {len(indexed)} 个源码文件，展示 {shown_files}/{len(ranked)} 个高关联文件{focus_note}）"
    )
    parts = [summary, *blocks]
    if shown_files < len(ranked) or clipped:
        parts.append(
            f"[truncated: 仅展示预算内前 {shown_files}/{len(ranked)} 个文件；"
            "可用 pattern（如 'src/**/*.py'）、path 或 focus 聚焦后重查，并用 read(..., outline=true) 看单文件完整大纲。]"
        )
    text = redact_with_notice("\n\n".join(parts))
    return budget.annotate(Result(text, truncated=bool(clipped or shown_files < len(ranked))))


def classify_reference_line(line: str, *, is_def: bool) -> str:
    """Tag a matched source line as definition, import, or reference."""
    if is_def:
        return "def"
    if _IMPORT_LINE_RE.match(line):
        return "import"
    return "ref"


__all__ = [
    "DEFAULT_REPO_MAP_CHARS",
    "MAX_REPO_MAP_CHARS",
    "MIN_REPO_MAP_CHARS",
    "SOURCE_SUFFIXES",
    "build_repo_map",
    "classify_reference_line",
]
