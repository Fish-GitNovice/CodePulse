"""Evidence gate for user-named functions, configuration keys and files.

Only direct user messages establish or release this contract. Partial reads
prove presence, never absence. Unsupported/dynamic syntax remains unverified.
"""
from __future__ import annotations

import ast
import configparser
from dataclasses import dataclass
import json
from pathlib import Path
import re
from stat import S_ISREG
import tomllib
from typing import Any

import yaml

from ..tool import Result


_PATH = re.compile(r'(?<![\w/\\.-])(?:[A-Za-z]:[/\\])?[\w./\\-]+\.(?:py|pyi|js|jsx|ts|tsx|mjs|cjs|yaml|yml|json|toml|ini|cfg|sh|bash|ps1|bat|cmd|md|txt|rst|csv|tsv|xml|html|css|scss)(?![A-Za-z0-9_])', re.I)
_CONFIG = {'.yaml', '.yml', '.json', '.toml', '.ini', '.cfg'}
_SOURCE = {'.py', '.pyi', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'}
_NAME = r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*'
# 「写 diagnosis.md」这类交付物措辞本身就是创建授权：用户点名要一个还不存在的
# 文件时，把它当成"缺失需保护"的目标会让模型连它都写不出来（评测里连续三次
# 被 missing_repair_target 挡下，最后只能把答案贴在聊天里）。
_CREATION = re.compile(
    r'新增|新建|创建|添加|补充|补上|加一个|加一项|补一个|补一项|实现|移到|移至|移动到|迁移到'
    r'|写到|写入|写进|写|输出为|输出到|输出|保存为|保存到|另存为|生成|落盘'
    r'|\b(?:add|create|implement|write|save|output|generate)\b', re.I)
_MODIFY = re.compile(r'修复|修好|挂了|失败|优化|修改|改成|改为|只改|加一行|更新|替换|删除|\b(?:fix|repair|failing|fails|optimize|change|update|replace|delete)\b', re.I)
_NEGATED_MODIFY = re.compile(
    r"(?:不要|不许|禁止|无需|无须|不需要|不允许|不能|不可|切勿|勿|不必|不用|不是|并非|绝对不要|绝不|别|"
    r"(?:do|must|should)\s+not|don.t|never|without)\s*"
    r"(?:修复|修好|优化|修改|改动|编辑|改成|改为|只改|更新|替换|删除|覆盖|动|"
    r"fix(?:ing)?|repair(?:ing)?|optimiz(?:e|ing)|chang(?:e|ing)|updat(?:e|ing)|replac(?:e|ing)|delet(?:e|ing)|modify(?:ing)?)"
    r"[^，,。;；)\）\n]*",
    re.I,
)
_RUN = re.compile(r'运行|执行|\b(?:run|execute)\b', re.I)
_READ_ONLY_CLAUSE = re.compile(r'读取|查看|阅读|检查|分析|解析|统计|\b(?:read|inspect|check|analyze|parse)\b', re.I)
# 会落盘/改盘的 shell 形态：这类命令在缺失目标未澄清时仍一律拦住。
_SHELL_WRITE = re.compile(r'(?<![0-9&])>{1,2}(?!&)\s*\S|\b(?:tee|cp|mv|rm|mkdir|touch|dd|truncate)\b|\bsed\s+-i', re.I)


class _CaseSensitiveConfig(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


@dataclass(frozen=True)
class _Target:
    path: Path
    name: str
    kind: str


def _path_token(value: str) -> str:
    return re.sub(r'^(?:(?:请|帮我)\s*)?(?:修复|修好|优化|修改|运行|执行|读取|查看)(?=[A-Za-z_.])', '', value)


def _creation_clauses(text: str) -> list[str]:
    text = re.sub(r"(?:不要|不许|禁止|无需|无须|不需要|不允许|不能|不可|切勿|勿|不必|不用|不是|并非|不|避免|别|(?:do|must|should)\s+not|don.t|never|without)\s*(?:新建|新增|创建|添加|补充|补上|加一个|加一项|补一个|补一项|实现|移到|移至|移动到|迁移到|写到|写入|写进|写|输出为|输出到|输出|保存为|保存到|另存为|生成|落盘|creat(?:e|ing)|add(?:ing)?|implement(?:ing)?|writ(?:e|ing)|sav(?:e|ing)|output|generat(?:e|ing))[^，,。;；\n]*", '', text, flags=re.I)
    return [part for part in re.split(r'[，,。;；\n]', text) if _CREATION.search(part)]


def _authorized(target: _Target, clauses: list[str]) -> bool:
    for part in clauses:
        action = _CREATION.search(part)
        tail = part[action.end():] if action else ''
        tail = re.split(r'(?:并且?|同时|然后|再|\band\b)\s*(?:修复|修好|修改|优化|fix\b|repair\b|update\b)', tail, maxsplit=1, flags=re.I)[0]
        if re.search(r'(?<![A-Za-z0-9_])' + re.escape(target.name) + r'(?![A-Za-z0-9_])', tail):
            return True
        if re.search(r'(?<![\w.-])' + re.escape(target.path.name) + r'(?![\w.-])', tail):
            if target.kind == 'file' or not re.search(
                    r'(?:到|至|\b(?:to|into|in)\b)\s*[\w./\\-]*' + re.escape(target.path.name), tail, re.I):
                return True
        nouns = {'symbol': r'函数|方法|用例|测试|function|method|test',
                 'key': r'键|配置项|字段|key|setting', 'file': r'文件|脚本|file|script'}
        if re.search(r'(?:该|这个|此|缺失的|不存在的|the\s+missing|this)\s*(?:' + nouns[target.kind] + ')', tail, re.I):
            return True
    return False


class RepairGuard:
    def __init__(self, goal: str, cwd: str) -> None:
        self._state: dict[_Target, str] = {}
        root = Path(cwd).resolve()
        self._root = root

        def resolve_target(token: str, pos: int = -1) -> Path:
            relative = Path(_path_token(token))
            if relative.parent == Path('.'):
                clause_start = max((goal.rfind(sep, 0, pos) for sep in '，,。;；\n'), default=-1) + 1 if pos >= 0 else 0
                clause_prefix = goal[clause_start:pos] if pos >= 0 else goal
                dirs = list(re.finditer(r'(?:根目录|(?<![\w./\\-])([\w./\\-]+[/\\]))\s*下(?:的)?', clause_prefix))
                if dirs and dirs[-1][1]:
                    relative = Path(dirs[-1][1]) / relative
            return (root / relative).resolve()

        paths = []
        for match in _PATH.finditer(goal):
            path = resolve_target(match.group(), match.start())
            if path.is_relative_to(root):
                paths.append(path)
        if not paths:
            return
        positive_goal = _NEGATED_MODIFY.sub('', goal)
        clean = _PATH.sub('', positive_goal)
        modifying = bool(_MODIFY.search(positive_goal))
        running = bool(_RUN.search(positive_goal))
        symbols = set(re.findall(r'(?<![A-Za-z0-9_])test_[A-Za-z0-9_]+(?![A-Za-z0-9_])', clean))
        symbols.update(re.findall(r'(?<![A-Za-z0-9_.])(' + _NAME + r')\s*(?:这个|那个)?\s*(?:函数|方法)', clean))
        symbols.update(re.findall(r'\b(?:function|method)\s+[`\'"]?(' + _NAME + ')', clean, re.I))
        # A call in an example is not necessarily a declaration the user says
        # exists (e.g. "change app.py to print(...)"). Require an ownership or
        # repair phrase before treating a bare call as the existing target.
        symbols.update(re.findall(r'(?:的|里|中的|修复|优化|\b(?:fix|repair|optimize))\s*[`\'"]?(' + _NAME + r')\s*\(', clean, re.I))
        symbols.update(re.findall(r'::(' + _NAME + ')', clean))
        key_names = set(re.findall(r'(?<![A-Za-z0-9_.])(' + _NAME + r')\s*(?:这个|那个)?\s*(?:配置项|字段|键)', clean))
        key_names.update(re.findall(r'\b(?:key|setting)\s+[`\'"]?(' + _NAME + ')', clean, re.I))
        if modifying and any(path.suffix.lower() in _CONFIG for path in paths):
            key_names.update(re.findall(r'(?<![A-Za-z0-9_.])(?:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+|[A-Za-z][A-Za-z0-9_]*_[A-Za-z0-9_]+)(?![A-Za-z0-9_])', clean))
        for path in paths:
            suffix = path.suffix.lower()
            names, kind = (symbols, 'symbol') if suffix in _SOURCE else (key_names, 'key')
            context = ''
            if len(set(paths)) > 1:
                # Bind explicit objects to their own clause, rather than
                # claiming foo is missing in b.py when the user named a.py.
                local = []
                for part in re.split(r'[，,。;；\n]|\band\b', goal, flags=re.I):
                    references = list(_PATH.finditer(part))
                    if len(references) == 1 and resolve_target(references[0].group(), goal.find(part) + references[0].start()) == path:
                        local.append(_PATH.sub('', part))
                context = ' '.join(local)
                names = {name for name in names if re.search(r'(?<![A-Za-z0-9_.])' + re.escape(name) + r'(?![A-Za-z0-9_.])', context)}
            positive_context = _NEGATED_MODIFY.sub('', context)
            if positive_context and _READ_ONLY_CLAUSE.search(positive_context) and not (
                    _MODIFY.search(positive_context) or _RUN.search(positive_context)):
                continue
            if suffix not in _SOURCE | _CONFIG:
                names = set()
            if names:
                for name in names:
                    self._state[_Target(path, name, kind)] = 'unverified'
            elif modifying or running:
                self._state[_Target(path, str(path.relative_to(root)), 'file')] = 'unverified'
        self.authorize(goal)

    @property
    def files(self) -> set[Path]:
        return {target.path for target in self._state}

    @property
    def targets(self) -> set[str]:
        return {target.name for target, status in self._state.items() if status not in {'present', 'authorized'}}

    @property
    def missing(self) -> set[str]:
        return {target.name for target, status in self._state.items() if status == 'missing'}

    def authorize(self, user_message: str) -> None:
        clauses = _creation_clauses(user_message)
        for target in self._state:
            if _authorized(target, clauses):
                self._state[target] = 'authorized'

    def observe_missing(self, path: str) -> None:
        resolved = Path(path).resolve()
        for target, status in self._state.items():
            if target.path == resolved and status != 'authorized':
                self._state[target] = 'missing'

    def observe_preview(self, path: str, content: str) -> None:
        resolved = Path(path).resolve()
        for target, status in self._state.items():
            if target.path != resolved or status == 'authorized':
                continue
            if target.kind == 'file':
                self._state[target] = 'present'
                continue
            if target.kind != 'symbol':
                continue
            if '.' not in target.name and resolved.suffix.lower() in {'.py', '.pyi'} and re.search(
                    r'(?:^|\n)\s*\d+\t\s*(?:async\s+)?def\s+' + re.escape(target.name) + r'\s*\(', content):
                self._state[target] = 'present'

    def observe(self, snapshot: tuple[str, str]) -> None:
        path, source = snapshot
        resolved = Path(path).resolve()
        selected = [target for target, status in self._state.items()
                    if target.path == resolved and status != 'authorized']
        if not selected:
            return
        for target in selected:
            if target.kind == 'file':
                self._state[target] = 'present'
        try:
            if resolved.suffix.lower() in {'.py', '.pyi'}:
                names, dynamic = self._python_names(source)
                states = {target: ('present' if target.name in names else 'unverified' if dynamic else 'missing')
                          for target in selected if target.kind == 'symbol'}
            elif resolved.suffix.lower() in _CONFIG:
                data = self._config_data(resolved.suffix.lower(), source)
                states = {target: ('present' if self._has_key(data, target.name) else 'missing')
                          for target in selected if target.kind == 'key'}
            else:
                states = self._script_states(source, selected)
        except (SyntaxError, ValueError, RecursionError, yaml.YAMLError, configparser.Error):
            return
        for target in selected:
            self._state[target] = 'present' if target.kind == 'file' else states.get(target, 'unverified')

    @staticmethod
    def _python_names(source: str) -> tuple[set[str], bool]:
        tree = ast.parse(source)
        names: set[str] = set()

        def visit(node: ast.AST, prefix: str = '') -> None:
            for child in ast.iter_child_nodes(node):
                nested = prefix
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.update({child.name, prefix + child.name})
                    nested += child.name + '.'
                elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    names.update({child.id, prefix + child.id})
                elif isinstance(child, (ast.Import, ast.ImportFrom)):
                    names.update(a.asname or a.name for a in child.names if a.name != '*')
                visit(child, nested)

        visit(tree)
        dynamic = any((isinstance(node, ast.ImportFrom) and any(a.name == '*' for a in node.names))
                      or (isinstance(node, ast.ClassDef) and node.bases)
                      or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                          and node.func.id in {'globals', 'locals', 'setattr', 'exec', 'eval'})
                      for node in ast.walk(tree))
        return names, dynamic

    @staticmethod
    def _config_data(suffix: str, source: str) -> Any:
        if suffix == '.json':
            return json.loads(source)
        if suffix == '.toml':
            return tomllib.loads(source)
        if suffix in {'.ini', '.cfg'}:
            parser = _CaseSensitiveConfig(interpolation=None)
            parser.read_string(source)
            return {section: dict(parser[section]) for section in parser}
        return yaml.safe_load(source)

    @staticmethod
    def _has_key(data: Any, name: str) -> bool:
        if '.' in name:
            for part in name.split('.'):
                if not isinstance(data, dict) or part not in data:
                    return False
                data = data[part]
            return True
        pending, seen = [data], set()
        while pending:
            item = pending.pop()
            if id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item, dict):
                if name in item:
                    return True
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
        return False

    @staticmethod
    def _script_states(source: str, selected: list[_Target]) -> dict[_Target, str]:
        # References/dynamic JS/TS are inconclusive; never invent declarations.
        code = re.sub(r'/\*[\s\S]*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`', ' ', source)
        declarations = set(re.findall(r'\b(?:function|class|const|let|var)\s+([A-Za-z_$][\w$]*)', code))
        dynamic = bool(re.search(r'\b(?:eval|Function|Object\.assign|defineProperty)\s*\(|\bextends\b', code))
        states = {}
        for target in selected:
            if target.kind != 'symbol':
                continue
            if target.name in declarations:
                states[target] = 'present'
            elif dynamic or re.search(r'(?<!\w)' + re.escape(target.name) + r'(?!\w)', code):
                states[target] = 'unverified'
            else:
                states[target] = 'missing'
        return states

    @staticmethod
    def _mentions(command: str, name: str) -> bool:
        if not command or not name:
            return False
        text = command.replace('\\', '/')
        for token in {name, Path(name).name}:
            token = token.replace('\\', '/')
            if token and re.search(r'(?<![\w.-])' + re.escape(token) + r'(?![\w.-])', text):
                return True
        return False

    def _involves(self, target: _Target, tool_name: str, arguments: dict[str, Any] | None) -> bool:
        """这次操作是否真的碰到这个缺失目标。

        缺失目标原本会拦住一切工具，于是「用户让我写 diagnosis.md，但我还没建它」
        会连 pytest 都跑不了（评测里连续三次被挡，最后只能把答案贴在聊天里）。
        写入只按目标路径判断，命令按「是否提到目标」或「是否会落盘」判断。
        """
        arguments = arguments or {}
        if tool_name == 'run':
            command = str(arguments.get('command') or '')
            # 可能补造文件的命令保持原口径：一律不放行。
            if _SHELL_WRITE.search(command):
                return True
            return self._mentions(command, target.name)
        return True

    def block(self, tool_name: str = '', arguments: dict[str, Any] | None = None) -> Result | None:
        # File existence needs metadata, not an extra round trip reading its
        # contents. Symbols/keys still require actual source evidence. Check
        # before any mutation so the model cannot create a missing script and
        # then present that script as the original verification target.
        for target, status in self._state.items():
            if target.kind == 'file' and status == 'unverified':
                try:
                    if S_ISREG(target.path.stat().st_mode):
                        self._state[target] = 'present'
                except FileNotFoundError:
                    self._state[target] = 'missing'
                except OSError:
                    pass
        unresolved = [(target, status) for target, status in self._state.items()
                      if status not in {'present', 'authorized'}
                      and not (status == 'missing' and not self._involves(target, tool_name, arguments))]
        if not unresolved:
            return None
        # A batch of explicitly existing files can still update verified
        # members, while absent members stay protected and are reported.
        if tool_name in {'write', 'edit'} and arguments and all(t.kind == 'file' for t in self._state):
            path = arguments.get('path')
            if isinstance(path, str):
                roots = {target.path for target, status in self._state.items() if status == 'present'}
                try:
                    if (self._root / path).resolve() in roots:
                        return None
                except (OSError, ValueError):
                    pass
        if self.missing:
            return Result('被指名操作的目标原本不存在：' + ', '.join(sorted(self.missing))
                          + '。未执行修改或命令；请如实报告缺失，不得补造文件、函数、配置键或测试来制造完成。'
                            '只有用户明确授权新增目标后才能扩大范围。', True, 'missing_repair_target')
        return Result('操作前须先用 read 完整读取被指名的文件，确认目标确实存在；'
                      '局部读取只能确认可见声明，不能证明缺失。动态定义或无法解析时仍未核实，'
                      '请说明限制或由用户明确授权新增目标，不得补造对象。', True, 'repair_target_unverified')
