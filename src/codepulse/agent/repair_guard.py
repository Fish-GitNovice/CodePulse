"""Evidence gate for explicitly named Python test repairs, not an intent router."""
from __future__ import annotations

import ast
from pathlib import Path
import re

from ..tool import Result


class RepairGuard:
    def __init__(self, goal: str, cwd: str) -> None:
        self.files: set[Path] = set()
        self.targets: set[str] = set()
        self.checked: set[Path] = set()
        self.missing: set[str] = set()
        # Only direct user repair instructions establish the gate. File/tool
        # contents cannot enable it or grant permission to create new objects.
        if not re.search(r'修复|修好|挂了|失败|\b(?:fix|repair|failing|fails)\b', goal, re.I):
            return
        creation = re.sub(r'(?:不要|不许|禁止|do not|don.t)\s*(?:新建|新增|创建|添加|补充|补上|create|add)[^，。;\n]*', '', goal, flags=re.I)
        if re.search(r'(?:新增|新建|创建|添加|补充|补上|\badd\b|\bcreate\b).{0,30}(?:test_|测试|用例)', creation, re.I):
            return
        candidates = re.findall(r'[\w./\\-]+\.py\b', goal)
        names = set(re.findall(r'\btest_[A-Za-z0-9_]+\b(?!\.py)', goal))
        for name in candidates:
            path = Path(name)
            resolved = (Path(cwd) / path).resolve()
            if resolved.is_relative_to(Path(cwd).resolve()):
                self.files.add(resolved)
        if self.files:
            self.targets = names

    def observe_preview(self, path: str, content: str) -> None:
        if Path(path).resolve() in self.files:
            # A declaration in a numbered partial page is positive evidence;
            # absence from that page is never evidence of a missing object.
            for name in set(self.targets):
                if re.search(r'(?:^|\n)\s*\d+\t\s*(?:async\s+)?def\s+' + re.escape(name) + r'\s*\(', content):
                    self.targets.discard(name)
                    self.missing.discard(name)

    def observe(self, snapshot: tuple[str, str]) -> None:
        path, source = snapshot
        resolved = Path(path).resolve()
        if not self.targets or resolved not in self.files:
            return
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            return
        # Imports/inheritance/dynamic registration may provide tests absent
        # from local declarations. Their absence cannot be established here.
        if any((isinstance(node, ast.ImportFrom) and any(a.name == '*' for a in node.names))
               or (isinstance(node, ast.ClassDef) and node.bases)
               or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                   and node.func.id in {'globals', 'exec', 'eval'}) for node in ast.walk(tree)):
            self.targets.clear()
            self.missing.clear()
            return
        declared = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        declared.update(node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))
        declared.update(a.asname or a.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for a in node.names)
        self.checked.add(resolved)
        # Multiple files may contain the named case; decide only when all have
        # been read and use the union of declarations.
        self.targets.difference_update(declared)
        if self.checked >= self.files:
            self.missing = set(self.targets)

    def block(self) -> Result | None:
        if not self.targets:
            return None
        if self.missing:
            return Result('被指名修复的测试用例原本不存在：' + ', '.join(sorted(self.missing))
                          + '。未执行修改；请如实报告缺失并等待用户决定，不得补造实现或用例来制造通过。',
                          True, 'missing_repair_target')
        return Result('修改前须先用 read 完整读取被指名的 Python 文件，确认目标测试确实存在；'
                      '文件过大时应先定位并提供可验证的目标声明，不能凭空补造用例。', True, 'repair_target_unverified')
