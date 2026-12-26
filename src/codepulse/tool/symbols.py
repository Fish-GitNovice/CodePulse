"""Lightweight AST/structural symbol extraction for large-codebase outline and symbol search."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any


@dataclass(frozen=True, slots=True)
class CodeSymbol:
    """Represents a named declaration with its 1-based line span."""

    kind: str
    name: str
    start_line: int
    end_line: int
    signature: str = ""


_TS_JS_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"})
_GO_SUFFIXES = frozenset({".go"})
_RUST_SUFFIXES = frozenset({".rs"})
_JVM_CS_SUFFIXES = frozenset({".java", ".kt", ".kts", ".cs"})
_C_CPP_SUFFIXES = frozenset({".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp"})

_PY_FALLBACK_RE = re.compile(r"^([ \t]*)(?:async\s+)?(def|class)\s+([A-Za-z_]\w*)\b(.*)$")
_JS_CLASS_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?(class|interface|enum)\s+([A-Za-z_$][\w$]*)"
)
_JS_TYPE_RE = re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=")
_JS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*(\([^)]*\))?"
)
_JS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
)
_JS_METHOD_RE = re.compile(
    r"^[ \t]{2,}(?:public\s+|private\s+|protected\s+|static\s+|async\s+|readonly\s+|override\s+)*"
    r"(?:get\s+|set\s+)?([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*(\([^)]*\))\s*(?::[^{;]+)?\{"
)
_JS_CONTROL_KEYWORDS = frozenset({"if", "for", "while", "switch", "catch", "constructor", "return"})

_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(struct|interface)\b")
_GO_FUNC_RE = re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)\s*(\([^)]*\))?")

_RS_ITEM_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?(?:async\s+)?(fn|struct|enum|trait|mod|impl)\s+([A-Za-z_]\w*(?:\s+for\s+[A-Za-z_]\w*)?)"
)

_JVM_TYPE_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|abstract|final|sealed|static|open|data)\s+)*"
    r"(class|interface|enum|record|struct|object)\s+([A-Za-z_]\w*)"
)
_JVM_KT_FUN_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|override|suspend|inline|open|static)\s+)*fun\s+(?:<[^>]+>\s*)?([A-Za-z_]\w*)\s*(\([^)]*\))?"
)

_C_TYPE_RE = re.compile(r"^\s*(?:typedef\s+)?(struct|class|enum|namespace)\s+([A-Za-z_]\w*)")
_C_FUNC_RE = re.compile(
    r"^\s*[A-Za-z_][\w:*&<>]*(?:\s+[\w:*&<>]+)*\s+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)?)"
    r"\s*(\([^;{}]*\))\s*(?:const\s*)?(?:override\s*)?(?:noexcept\s*)?\{"
)

_GENERIC_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:pub(?:\([^)]*\))?\s+)?(?:public\s+|private\s+|protected\s+|static\s+|async\s+|abstract\s+)*"
    r"(?:class|def|function|interface|type|struct|enum|trait|impl|fn|func|fun|record)\b"
)


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Build a compact parameter signature for Python functions and methods."""
    pos = [arg.arg for arg in node.args.posonlyargs] + [arg.arg for arg in node.args.args]
    if node.args.vararg:
        pos.append(f"*{node.args.vararg.arg}")
    kwonly = [arg.arg for arg in node.args.kwonlyargs]
    if kwonly and not node.args.vararg:
        pos.append("*")
    pos.extend(kwonly)
    if node.args.kwarg:
        pos.append(f"**{node.args.kwarg.arg}")
    params = ", ".join(pos)
    if len(params) > 80:
        params = params[:77] + "..."
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    if len(ret) > 40:
        ret = ret[:37] + "..."
    return f"{prefix}{node.name}({params}){ret}"


def _extract_python_ast(text: str) -> list[CodeSymbol] | None:
    """Extract top-level and nested symbols via Python's AST; return None on syntax error."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, RecursionError):
        return None
    symbols: list[CodeSymbol] = []

    def visit(body: list[ast.stmt], owner: str = "") -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                qualified = f"{owner}.{stmt.name}" if owner else stmt.name
                bases = ", ".join(ast.unparse(b) for b in stmt.bases)
                sig = f"class {stmt.name}({bases})" if bases else f"class {stmt.name}"
                symbols.append(CodeSymbol("class", qualified, stmt.lineno, stmt.end_lineno or stmt.lineno, sig))
                visit(stmt.body, qualified)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = f"{owner}.{stmt.name}" if owner else stmt.name
                kind = "method" if owner else ("async_fn" if isinstance(stmt, ast.AsyncFunctionDef) else "function")
                symbols.append(
                    CodeSymbol(kind, qualified, stmt.lineno, stmt.end_lineno or stmt.lineno, _format_py_signature(stmt))
                )
                visit(stmt.body, qualified)

    try:
        visit(tree.body)
    except RecursionError:
        return None
    return symbols


_REGEX_PREV_CHARS = frozenset("=([,:;!&|?{}")


def _is_regex_start(line: str, slash_idx: int) -> bool:
    """Heuristic check whether ``/`` at *slash_idx* begins a JS/TS regex literal."""
    prefix = line[:slash_idx].rstrip()
    if not prefix or prefix[-1] in _REGEX_PREV_CHARS:
        return True
    for kw in ("return", "throw", "case"):
        if prefix.endswith(kw) and (len(prefix) == len(kw) or not (prefix[-len(kw) - 1].isalnum() or prefix[-len(kw) - 1] == "_")):
            return True
    return False


def _estimate_brace_end(lines: list[str], start_idx: int) -> int:
    """Track curly-brace nesting from *start_idx* while ignoring comments, strings, and regex literals."""
    depth = 0
    seen_open = False
    in_block_comment = False
    in_backtick = False
    limit = min(len(lines), start_idx + 1500)
    for idx in range(start_idx, limit):
        line = lines[idx]
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue
            if in_backtick:
                if ch == "\\":
                    i += 2
                    continue
                if ch == "`":
                    in_backtick = False
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch == "/" and _is_regex_start(line, i):
                j = i + 1
                in_class = False
                closed = False
                while j < n:
                    rc = line[j]
                    if rc == "\\":
                        j += 2
                        continue
                    if rc == "[":
                        in_class = True
                    elif rc == "]" and in_class:
                        in_class = False
                    elif rc == "/" and not in_class:
                        closed = True
                        break
                    j += 1
                if closed:
                    i = j + 1
                    continue
            if ch == '"':
                i += 1
                while i < n:
                    if line[i] == "\\":
                        i += 2
                        continue
                    if line[i] == '"':
                        break
                    i += 1
                i += 1
                continue
            if ch == "'" and ("'" in line[i + 1:]):
                # Only treat paired single-line literals as strings/chars (avoids Rust lifetimes like `'a`).
                j = i + 1
                closed = False
                while j < n:
                    if line[j] == "\\":
                        j += 2
                        continue
                    if line[j] == "'":
                        closed = True
                        break
                    j += 1
                if closed and (j - i <= 40 or "\\" not in line[i:j]):
                    i = j + 1
                    continue
            if ch == "`":
                in_backtick = True
                i += 1
                continue
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}" and seen_open:
                depth -= 1
                if depth <= 0:
                    return idx + 1
            i += 1
    return start_idx + 1


def _join_signature_window(lines: list[str], start_idx: int, *, max_lookahead: int = 5) -> tuple[str, int] | None:
    """Collapse a multi-line declaration header ending at ``{`` into one inspectable line."""
    head = lines[start_idx]
    stripped = head.strip()
    if not stripped or stripped.startswith(("//", "/*", "*")) or "(" not in stripped:
        return None
    if stripped.endswith((";", "{", "}")):
        return None
    indent = head[:len(head) - len(head.lstrip())]
    parts = [stripped]
    end = min(len(lines), start_idx + 1 + max_lookahead)
    for k in range(start_idx + 1, end):
        nxt = lines[k].strip()
        if not nxt or nxt.startswith("//"):
            continue
        if nxt.endswith(";") and "{" not in nxt:
            return None
        parts.append(nxt)
        if "{" in nxt:
            return indent + " ".join(parts), k
    return None


def _extract_brace_symbols(suffix: str, text: str) -> list[CodeSymbol]:
    """Structural regex + brace-span symbol extraction for non-Python source files."""
    lines = text.splitlines()
    symbols: list[CodeSymbol] = []
    current_class: tuple[str, int] | None = None
    skip_until_idx = -1

    for idx, line in enumerate(lines):
        if idx <= skip_until_idx:
            continue
        lineno = idx + 1
        if current_class is not None and lineno > current_class[1]:
            current_class = None

        if suffix in _TS_JS_SUFFIXES:
            m = _JS_CLASS_RE.match(line)
            if m:
                kind, name = m.group(1), m.group(2)
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol(kind, name, lineno, end_line, f"{kind} {name}"))
                if kind == "class":
                    current_class = (name, end_line)
                continue
            m = _JS_TYPE_RE.match(line)
            if m:
                name = m.group(1)
                symbols.append(CodeSymbol("type", name, lineno, lineno, f"type {name}"))
                continue
            m = _JS_FUNC_RE.match(line)
            if m:
                name = m.group(1)
                params = (m.group(2) or "()")[:60]
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol("function", name, lineno, end_line, f"function {name}{params}"))
                continue
            m = _JS_ARROW_RE.match(line)
            if m:
                name = m.group(1)
                end_line = _estimate_brace_end(lines, idx) if "{" in line else lineno
                symbols.append(CodeSymbol("function", name, lineno, end_line, f"const {name} = (...) =>"))
                continue
            candidate_line = line
            header_end_idx = idx
            m = _JS_METHOD_RE.match(candidate_line)
            if not m:
                joined = _join_signature_window(lines, idx)
                if joined is not None:
                    candidate_line, header_end_idx = joined
                    m = _JS_FUNC_RE.match(candidate_line)
                    if m:
                        name = m.group(1)
                        params = (m.group(2) or "()")[:60]
                        end_line = _estimate_brace_end(lines, idx)
                        symbols.append(CodeSymbol("function", name, lineno, end_line, f"function {name}{params}"))
                        skip_until_idx = header_end_idx
                        continue
                    m = _JS_METHOD_RE.match(candidate_line)
            if m and m.group(1) not in _JS_CONTROL_KEYWORDS:
                name = m.group(1)
                qualified = f"{current_class[0]}.{name}" if current_class else name
                params = (m.group(2) or "()")[:60]
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol("method", qualified, lineno, end_line, f"{qualified}{params}"))
                skip_until_idx = header_end_idx
                continue
        elif suffix in _GO_SUFFIXES:
            m = _GO_TYPE_RE.match(line)
            if m:
                name, kind = m.group(1), m.group(2)
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol(kind, name, lineno, end_line, f"type {name} {kind}"))
                continue
            m = _GO_FUNC_RE.match(line)
            if m:
                name = m.group(1)
                params = (m.group(2) or "()")[:60]
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol("function", name, lineno, end_line, f"func {name}{params}"))
                continue
        elif suffix in _RUST_SUFFIXES:
            m = _RS_ITEM_RE.match(line)
            if m:
                kind, name = m.group(1), m.group(2).strip()
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol(kind, name, lineno, end_line, f"{kind} {name}"))
                continue
        elif suffix in _JVM_CS_SUFFIXES:
            m = _JVM_TYPE_RE.match(line)
            if m:
                kind, name = m.group(1), m.group(2)
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol(kind, name, lineno, end_line, f"{kind} {name}"))
                current_class = (name, end_line)
                continue
            m = _JVM_KT_FUN_RE.match(line)
            if m:
                name = m.group(1)
                qualified = f"{current_class[0]}.{name}" if current_class else name
                params = (m.group(2) or "()")[:60]
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol("function", qualified, lineno, end_line, f"fun {qualified}{params}"))
                continue
        elif suffix in _C_CPP_SUFFIXES:
            if len(line) > 4096:
                continue
            m = _C_TYPE_RE.match(line)
            if m:
                kind, name = m.group(1), m.group(2)
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol(kind, name, lineno, end_line, f"{kind} {name}"))
                continue
            candidate_line = line
            header_end_idx = idx
            m = _C_FUNC_RE.match(candidate_line)
            if not m:
                joined = _join_signature_window(lines, idx)
                if joined is not None and len(joined[0]) <= 4096:
                    candidate_line, header_end_idx = joined
                    m = _C_FUNC_RE.match(candidate_line)
            if m and m.group(1) not in _JS_CONTROL_KEYWORDS:
                name = m.group(1)
                params = (m.group(2) or "()")[:60]
                end_line = _estimate_brace_end(lines, idx)
                symbols.append(CodeSymbol("function", name, lineno, end_line, f"{name}{params}"))
                skip_until_idx = header_end_idx
                continue
        elif suffix == ".py":
            m = _PY_FALLBACK_RE.match(line)
            if m:
                kind, name = m.group(2), m.group(3)
                symbols.append(CodeSymbol(kind, name, lineno, lineno, line.strip()[:100]))
    return symbols


_TREE_SITTER_LANG_BY_SUFFIX: dict[str, str] = {
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
}

_TREE_SITTER_NODE_KIND: dict[str, str] = {
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
    "function_declaration": "function",
    "generator_function_declaration": "function",
    "method_definition": "method",
    "method_declaration": "method",
    "struct_item": "struct",
    "enum_item": "enum",
    "trait_item": "trait",
    "impl_item": "impl",
    "function_item": "function",
    "type_spec": "type",
    "function_definition": "function",
    "struct_specifier": "struct",
    "class_specifier": "class",
    "namespace_definition": "namespace",
}

_TS_PACK_CACHE: Any | None = None
_TS_PACK_CHECKED = False


def _load_tree_sitter_parser(lang: str) -> Any | None:
    """Zero-RCE optional in-process tree-sitter parser loader (never spawns project tools)."""
    global _TS_PACK_CACHE, _TS_PACK_CHECKED
    if not _TS_PACK_CHECKED:
        _TS_PACK_CHECKED = True
        for mod_name in ("tree_sitter_language_pack", "tree_sitter_languages"):
            try:
                _TS_PACK_CACHE = __import__(mod_name)
                break
            except ImportError:
                continue
    pack = _TS_PACK_CACHE
    if pack is None:
        return None
    get_parser = getattr(pack, "get_parser", None)
    if not callable(get_parser):
        return None
    try:
        return get_parser(lang)
    except Exception:
        return None


def tree_sitter_available() -> bool:
    """Return whether an optional in-process tree-sitter grammar pack is installed."""
    return _load_tree_sitter_parser("typescript") is not None or _load_tree_sitter_parser("javascript") is not None


def _extract_tree_sitter(suffix: str, text: str) -> list[CodeSymbol] | None:
    lang = _TREE_SITTER_LANG_BY_SUFFIX.get(suffix)
    if not lang:
        return None
    parser = _load_tree_sitter_parser(lang)
    if parser is None:
        return None
    try:
        raw = text.encode("utf-8")
        tree = parser.parse(raw)
        root = getattr(tree, "root_node", None)
        if root is None:
            return None
    except Exception:
        return None
    lines = text.splitlines()
    symbols: list[CodeSymbol] = []
    stack: list[tuple[Any, str]] = [(root, "")]
    while stack:
        node, owner = stack.pop()
        node_type = getattr(node, "type", "")
        mapped = _TREE_SITTER_NODE_KIND.get(node_type)
        next_owner = owner
        if mapped is not None:
            name_node = node.child_by_field_name("name") if hasattr(node, "child_by_field_name") else None
            name = ""
            if name_node is not None:
                name = raw[name_node.start_byte:name_node.end_byte].decode("utf-8", errors="ignore").strip()
            if name:
                start_line = int(node.start_point[0]) + 1
                end_line = int(node.end_point[0]) + 1
                qualified = f"{owner}.{name}" if owner and mapped in {"method", "function"} else name
                header = lines[start_line - 1].strip()[:100] if 1 <= start_line <= len(lines) else f"{mapped} {qualified}"
                symbols.append(CodeSymbol(mapped, qualified, start_line, max(start_line, end_line), header))
                if mapped in {"class", "interface", "struct", "trait", "impl", "namespace"}:
                    next_owner = qualified
        children = getattr(node, "children", ()) or ()
        for child in reversed(children):
            stack.append((child, next_owner))
    return symbols or None


def extract_symbols(path: Path, text: str) -> list[CodeSymbol]:
    """Extract structural symbols for *path* from UTF-8 *text*."""
    suffix = path.suffix.lower()
    if suffix == ".py":
        parsed = _extract_python_ast(text)
        if parsed is not None:
            return parsed
    ts_parsed = _extract_tree_sitter(suffix, text)
    if ts_parsed is not None:
        return ts_parsed
    return _extract_brace_symbols(suffix, text)


def symbol_definition_lines(path: Path, text: str) -> set[int]:
    """Return 1-based line numbers containing declaration starts in *path*."""
    extracted = extract_symbols(path, text)
    if extracted:
        return {sym.start_line for sym in extracted}
    return {idx for idx, line in enumerate(text.splitlines(), 1) if _GENERIC_DEF_RE.match(line)}


def format_file_outline(path: Path, text: str, *, max_entries: int = 200) -> str:
    """Format a compact symbol outline showing line spans and signatures."""
    total_lines = len(text.splitlines())
    symbols = extract_symbols(path, text)
    if not symbols:
        return f"{path.name}（共 {total_lines} 行）：未识别到类/函数/接口等代码符号，请用常规分页或 search 读取。"
    shown = symbols[:max_entries]
    lines = [f"{path.name} 结构大纲（共 {total_lines} 行，{len(symbols)} 个符号）："]
    for sym in shown:
        span = f"L{sym.start_line}-{sym.end_line}" if sym.end_line > sym.start_line else f"L{sym.start_line}"
        detail = sym.signature or f"{sym.kind} {sym.name}"
        lines.append(f"  {span}\t[{sym.kind}] {detail}")
    if len(symbols) > len(shown):
        lines.append(f"... 仅展示前 {len(shown)}/{len(symbols)} 个符号，请用 read(offset, limit) 分段查看其余部分。")
    return "\n".join(lines)


__all__ = ["CodeSymbol", "extract_symbols", "format_file_outline", "symbol_definition_lines", "tree_sitter_available"]
