"""Evidence gate for user-named functions, configuration keys and files.

Only direct user messages establish or release this contract. Partial reads
prove presence, never absence. Unsupported/dynamic syntax remains unverified.
"""
from __future__ import annotations

import ast
import configparser
from dataclasses import dataclass
import json
import logging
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
_COPY_DEST = re.compile(r'复制[成到为至]|另存为')
_CREATION = re.compile(
    r'新增|新建|创建|添加|补充|补上|加一个|加一项|补一个|补一项|实现|开发|搭建|制作|编写|移到|移至|移动到|迁移到'
    r'|写到|写入|写进|写|输出为|输出到|输出|保存为|保存到|复制[成到为至]|另存为|生成|落盘'
    r'|\b(?:add|create|implement|build|develop|write|save|output|generate)\b', re.I)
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
_READ_ONLY_CLAUSE = re.compile(
    r'读取|查看|阅读|检查|分析|解析|统计|参考|参照|借鉴|对照|仿照|模仿|引入|加载|导入|引用|依赖|忽略|跳过|排除|不用管'
    r'|\b(?:read|inspect|check|analyze|parse|import|load|require|referenc(?:e|ing)|ignore|skip|cdn|unpkg|jsdelivr|cdnjs)\b',
    re.I,
)
_BUNDLE_LIB_SUFFIX = re.compile(r'\.(?:min|module|wasm|umd|esm|bundle|browser)\.(?:js|mjs|cjs)$', re.I)
_QUOTED_STRINGS = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')


def _strip_quoted_strings(command: str) -> str:
    """Replace single/double quoted literals with empty placeholders for shell-op checks."""
    return _QUOTED_STRINGS.sub('""', command)
# 会落盘/改盘的 shell 形态：这类命令在缺失目标未澄清时仍一律拦住。
# 使用排除 `-` / `.` 的词边界，避免把 CSS 的 `touch-action` 或 JS 的 `.touch` 误认成命令。
_SHELL_WRITE = re.compile(
    r'(?<![0-9&])>{1,2}(?!&)\s*\S|(?<![.\w-])(?:tee|cp|mv|rm|mkdir|touch|dd|truncate)(?![.\w-])|\bsed\s+-i',
    re.I,
)
_BARE_LIBRARY_NAMES = frozenset({
    'three.js', 'node.js', 'next.js', 'nuxt.js', 'vue.js', 'react.js',
    'express.js', 'chart.js', 'd3.js', 'pixi.js', 'babylon.js', 'anime.js',
    'gsap.js', 'tone.js', 'howler.js', 'cannon.js', 'rapier.js', 'matter.js',
    'p5.js', 'plotly.js', 'leaflet.js', 'alpine.js', 'solid.js', 'svelte.js',
    'remix.js', 'astro.js', 'electron.js', 'phaser.js', 'aframe.js',
    'cesium.js', 'echarts.js', 'fabric.js', 'konva.js', 'paper.js',
    'ammo.js', 'planck.js', 'backbone.js', 'ember.js', 'jquery.js',
    'lodash.js', 'moment.js', 'dayjs.js', 'axios.js', 'vite.js',
    'rollup.js', 'esbuild.js', 'webpack.js', 'tailwind.js', 'bootstrap.js',
})
_URL_PREFIX_RE = re.compile(r'https?://\S*$', re.I)


def _is_non_file_token(goal: str, match: re.Match[str], root: Path) -> bool:
    """Skip URL fragments and bare JS library names that do not exist on disk."""
    token = match.group()
    prefix = goal[max(0, match.start() - 120):match.start()]
    if _URL_PREFIX_RE.search(prefix) or prefix.endswith('://'):
        return True
    if '/' not in token and '\\' not in token:
        lowered = token.lower()
        if lowered in _BARE_LIBRARY_NAMES or _BUNDLE_LIB_SUFFIX.search(lowered):
            try:
                return not (root / token).exists()
            except OSError:
                return False
    return False
_INLINE_WRITE = re.compile(
    r'\b(?:Set-Content|Add-Content|Out-File|Copy-Item|Move-Item|Remove-Item|Rename-Item)\b'
    r'|\[(?:System\.)?IO\.File\]::Write(?:AllText|AllBytes|AllLines)\b'
    r'|\.(?:write_text|write_bytes|unlink|rmdir)\s*\('
    r'|shutil\.'
    r'|os\.(?:remove|unlink|rename|replace)\s*\('
    r'|open\([^)]*[\'"][wax+]'
    r'|\bgit\s+(?:checkout|restore|rm)\b',
    re.I,
)
_FORBID_MOD_START = re.compile(
    r'不改(?!成|为|变)动?|'
    r'(?:绝对)?(?:不要|不许|禁止|严禁|绝不|不得|切勿|勿|不可|不允许|不能|不准|without|never|'
    r'(?:do|must|should)\s+not|don[\'’]t)\s*(?:再|去|对)?\s*'
    r'(?:修改|改动|更改|改(?!成|为|变|善|进)|编辑|重写|覆盖|删除|移除|删改|动(?!态|作|画|机|物|力|手)|'
    r'modify(?:ing)?|edit(?:ing)?|chang(?:e|ing)|alter(?:ing)?|overwrite|touch(?:ing)?|delet(?:e|ing)|remov(?:e|ing)|rewrite)',
    re.I,
)
_STANDALONE_FORBID = re.compile(
    r'^(?:[\s（(]+|绝对)*(?:不要|不许|禁止|严禁|不得|切勿|勿|不能|不可|不允许|never|don[\'’]t|do\s+not)'
    r'(?:修改|改动|更改|动|删除|modify|edit|change)[。\s）)]*$',
    re.I,
)
_ANAPHORIC_TARGET = re.compile(
    r'(?:这些|上述|原有|已有|原|所有)?(?:输入|源|原始|原有|已有)(?:文件|源码|目录|配置|数据)?'
    r'|(?:这些|上述|已有|原)(?:文件|源码|目录|配置|数据)'
    r'|\b(?:input|source|original|existing)\s+files?\b',
    re.I,
)
_CONTRAST_STOP = re.compile(r'[，,。;；)\）\n]|(?:仅|只)(?:在|用|写|改|生成|输出|允许)', re.I)
_EXCEPT_AFTER = re.compile(r'^\s*(?:以外|之外|\bother\s+than\b|\bexcept\b)', re.I)
_EXCEPT_BEFORE = re.compile(r'(?:除|除了|\bother\s+than\b|\bapart\s+from\b|\bexcept\b)\s*$', re.I)
_INNER_MEMBER_AFTER = re.compile(r'^\s*(?:里的|中的|的)\s*(?:[A-Za-z_]\w*\s*)?(?:函数|方法|字段|键|function|method|key)', re.I)
_DIR_REF = re.compile(r'[`\'"]?(?<![\w./\\-])([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*)[/\\][`\'"]?')
_NAMED_DIR = re.compile(r'[`\'"]?([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*)[`\'"]?\s*(?:目录|文件夹)\s*(?:下|里|内|中)?')
_SHELL_REDIRECT = re.compile(r'(?<![0-9&])>{1,2}(?!&)\s*(\'[^\']+\'|"[^"]+"|[^\s;&|]+)')
_UNFORBID_MOD = re.compile(
    r'(?:允许|可以|解除|取消)\s*(?:再)?(?:修改|改动|编辑)\s*[`\'"]?([^\s，,。;；)\）\n`\'"]+)',
    re.I,
)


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
    text = re.sub(r"(?:不要|不许|禁止|无需|无须|不需要|不允许|不能|不可|不得|不准|切勿|勿|不必|不用|不是|并非|不|避免|别|(?:do|must|should)\s+not|don.t|never|without)\s*(?:新建|新增|创建|添加|补充|补上|加一个|加一项|补一个|补一项|实现|移到|移至|移动到|迁移到|写到|写入|写进|写|输出为|输出到|输出|保存为|保存到|复制[成到为至]|另存为|生成|落盘|creat(?:e|ing)|add(?:ing)?|implement(?:ing)?|writ(?:e|ing)|sav(?:e|ing)|output|generat(?:e|ing))[^，,。;；\n]*", '', text, flags=re.I)
    return [part for part in re.split(r'[，,。;；\n]', text) if _CREATION.search(part)]


def _authorized(target: _Target, clauses: list[str]) -> bool:
    for part in clauses:
        action = _CREATION.search(part)
        tail = part[action.end():] if action else ''
        # A copy authorizes only its named destination, never a source or
        # another file sharing its basename. No symbol creation is implied.
        if action and _COPY_DEST.fullmatch(action.group()):
            destination = _PATH.match(tail.lstrip(" \t\x60'\"“"))
            if destination and target.kind == 'file' and Path(destination.group()) in (Path(target.name), target.path):
                return True
            continue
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


def _split_clauses(text: str) -> list[str]:
    """Split prompt text into clause segments, separating chained multi-path actions."""
    parts = []
    for raw in re.split(r'[，,。;；\n]|\band\b', text, flags=re.I):
        if len(list(_PATH.finditer(raw))) > 1:
            subparts = re.split(r'(?<=后)\s*|(?<!^)\s*(?:并且?|同时|然后|再)\s*', raw)
            parts.extend(subparts)
        else:
            parts.append(raw)
    return parts


class RepairGuard:
    def __init__(self, goal: str, cwd: str) -> None:
        # Chinese verbs and file names are both \w. Split action prefixes
        # before matching paths, keeping the original message untouched.
        if '复制' in goal or '另存为' in goal or '不改' in goal:
            goal = re.sub(r'''(?<![A-Za-z0-9_/'"“\x60\\.-])(复制[成到为至]|另存为|不改(?!成|为|变)动?)(?=[\w./\\-])''',
                          r'\1 ', goal)
        self._state: dict[_Target, str] = {}
        root = Path(cwd).resolve()
        self._root = root
        self._forbidden_paths: set[Path] = set()
        self._forbidden_dirs: set[Path] = set()
        self._deliverable_paths: set[Path] = set()

        def resolve_target(token: str, pos: int = -1) -> Path:
            relative = Path(_path_token(token))
            if relative.parent == Path('.'):
                sentence_start = max((goal.rfind(sep, 0, pos) for sep in '。;；\n'), default=-1) + 1 if pos >= 0 else 0
                clause_start = max((goal.rfind(sep, 0, pos) for sep in '，,。;；\n'), default=-1) + 1 if pos >= 0 else 0
                dir_re = r'(?:根目录|[`\'"]?(?<![\w./\\-])([\w./\\-]+[/\\])[`\'"]?\s*(?:目录)?)\s*下(?:的)?'
                clause_dirs = list(re.finditer(dir_re, goal[clause_start:pos] if pos >= 0 else goal))
                if clause_dirs:
                    if clause_dirs[-1][1]:
                        relative = Path(clause_dirs[-1][1]) / relative
                elif pos >= 0:
                    sentence_dirs = list(re.finditer(dir_re, goal[sentence_start:pos]))
                    if sentence_dirs and sentence_dirs[-1][1]:
                        candidate = Path(sentence_dirs[-1][1]) / relative
                        # Across a comma clause, keep the sentence-level dir only
                        # when it names an existing file (not a brand-new output).
                        if (root / candidate).is_file() and not (root / relative).exists():
                            relative = candidate
            return (root / relative).resolve()

        clauses = _creation_clauses(goal) if _CREATION.search(goal) else []
        self._extract_forbidden(goal, root, resolve_target, clauses)

        paths = []
        for match in _PATH.finditer(goal):
            if _is_non_file_token(goal, match, root):
                continue
            path = resolve_target(match.group(), match.start())
            if path.is_relative_to(root):
                paths.append(path)
        if not paths:
            return
        positive_goal = _NEGATED_MODIFY.sub('', goal) if _NEGATED_MODIFY.search(goal) else goal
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
            # Exclude only an explicit tool invocation from inferred keys. A
            # separate mention of the same name as a config key still counts.
            key_context = re.sub(
                r'(?:使用|调用|用)\s*`?verify_task`?\s*(?=(?:同时|来|进行)?(?:核验|验证|检查|验收|核对))',
                ' ', clean)
            key_names.update(re.findall(r'(?<![A-Za-z0-9_.])(?:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+|[A-Za-z][A-Za-z0-9_]*_[A-Za-z0-9_]+)(?![A-Za-z0-9_])', key_context))
        split_parts = _split_clauses(goal)
        for path in paths:
            suffix = path.suffix.lower()
            names, kind = (symbols, 'symbol') if suffix in _SOURCE else (key_names, 'key')
            context = ''
            clause_context = ''
            if len(set(paths)) > 1:
                # Bind explicit symbols/keys only when the clause names a single
                # file (never claim foo is missing in b.py when the user named a.py).
                # Keep clause_context even for multi-path clauses (e.g.
                # "从 CDN 引入 OrbitControls.js 和 GLTFLoader.js") so read-only /
                # external-import intent still protects both tokens.
                local = []
                shared = []
                offset = 0
                for part in split_parts:
                    part_pos = goal.find(part, offset)
                    if part_pos >= 0:
                        offset = part_pos + len(part)
                    references = list(_PATH.finditer(part))
                    resolved_refs = [
                        resolve_target(ref.group(), (part_pos if part_pos >= 0 else 0) + ref.start())
                        for ref in references
                    ]
                    if path in resolved_refs:
                        stripped = _PATH.sub('', part)
                        shared.append(stripped)
                        if len(references) == 1:
                            local.append(stripped)
                context = ' '.join(local)
                clause_context = ' '.join(shared)
                names = {name for name in names if re.search(r'(?<![A-Za-z0-9_.])' + re.escape(name) + r'(?![A-Za-z0-9_.])', context)}
            if path in self._forbidden_paths:
                # 已被明确禁止修改的路径由 _check_forbidden 严格守护，不再误标为待修复/缺失目标。
                continue
            positive_context = _NEGATED_MODIFY.sub('', clause_context or context)
            if positive_context and _READ_ONLY_CLAUSE.search(positive_context) and not (
                    _MODIFY.search(positive_context) or _RUN.search(positive_context)):
                continue
            rel = str(path.relative_to(root))
            file_target = _Target(path, rel, 'file')
            if suffix in _CONFIG and _authorized(file_target, clauses) and not _MODIFY.search(positive_context):
                # Creating a brand-new config/JSON deliverable does not imply its
                # documented output keys must already exist beforehand.
                names = set()
            if suffix not in _SOURCE | _CONFIG:
                names = set()
            if names:
                for name in names:
                    self._state[_Target(path, name, kind)] = 'unverified'
            elif modifying or running:
                self._state[file_target] = 'unverified'
        self.authorize(goal, clauses=clauses)

    @property
    def files(self) -> set[Path]:
        return {target.path for target in self._state}

    @property
    def targets(self) -> set[str]:
        return {target.name for target, status in self._state.items() if status not in {'present', 'authorized'}}

    @property
    def missing(self) -> set[str]:
        return {target.name for target, status in self._state.items() if status == 'missing'}

    def authorize(self, user_message: str, *, clauses: list[str] | None = None) -> None:
        if clauses is None:
            clauses = _creation_clauses(user_message)
        for target in self._state:
            if _authorized(target, clauses):
                self._state[target] = 'authorized'
        for match in _UNFORBID_MOD.finditer(user_message):
            token = _path_token(match.group(1))
            if not token:
                continue
            try:
                resolved = (self._root / token).resolve()
            except (OSError, ValueError):
                continue
            self._forbidden_paths.discard(resolved)
            self._forbidden_dirs.discard(resolved)

    def _extract_forbidden(self, goal: str, root: Path, resolve_target: Any, creation_parts: list[str]) -> None:
        if not goal or not (_FORBID_MOD_START.search(goal) or _STANDALONE_FORBID.search(goal)):
            return
        for part in creation_parts:
            pos = goal.find(part)
            if pos < 0:
                continue
            action = _CREATION.search(part)
            copy = action and _COPY_DEST.fullmatch(action.group())
            for match in _PATH.finditer(part, action.end() if action and copy else 0):
                path = resolve_target(match.group(), pos + match.start())
                if path.is_relative_to(root):
                    self._deliverable_paths.add(path)
                if copy:
                    break

        def collect_dirs(segment: str) -> set[Path]:
            dirs: set[Path] = set()
            for m in _DIR_REF.finditer(segment):
                rel = m.group(1).strip('./\\')
                if not rel:
                    continue
                try:
                    candidate = (root / rel).resolve()
                except (OSError, ValueError):
                    continue
                if candidate.is_relative_to(root) and candidate != root:
                    dirs.add(candidate)
            for m in _NAMED_DIR.finditer(segment):
                rel = m.group(1).strip('./\\')
                if not rel:
                    continue
                try:
                    candidate = (root / rel).resolve()
                except (OSError, ValueError):
                    continue
                if candidate.is_relative_to(root) and candidate != root and candidate.is_dir():
                    dirs.add(candidate)
            return dirs

        global_ro_paths: set[Path] = set()
        global_ro_dirs: set[Path] = set()
        pending_anaphoric_local: list[tuple[set[Path], set[Path]]] = []
        need_global_anaphoric = False

        for sent in re.finditer(r'[^。;；\n]+', goal):
            s_text = sent.group()
            s_start = sent.start()
            if len(s_text) > 16_000 and not (_FORBID_MOD_START.search(s_text) or _READ_ONLY_CLAUSE.search(s_text)):
                continue
            sent_ro_paths: set[Path] = set()
            sent_ro_dirs: set[Path] = set()
            sent_no_mod = _NEGATED_MODIFY.sub('', s_text) if _NEGATED_MODIFY.search(s_text) else s_text
            if _READ_ONLY_CLAUSE.search(sent_no_mod) and not _MODIFY.search(sent_no_mod):
                sent_ro_dirs.update(collect_dirs(sent_no_mod))
                for m in _PATH.finditer(s_text):
                    if _EXCEPT_BEFORE.search(s_text[:m.start()]) or _EXCEPT_AFTER.search(s_text[m.end():]):
                        continue
                    path = resolve_target(m.group(), s_start + m.start())
                    if path.is_relative_to(root) and path not in self._deliverable_paths:
                        sent_ro_paths.add(path)
                global_ro_paths.update(sent_ro_paths)
                global_ro_dirs.update(sent_ro_dirs)
            else:
                # 混合句（如“读取 A 后输出 B（禁止修改输入文件）”）：只提取在读类子句里的路径与目录。
                for clause in re.finditer(r'[^，,]+', s_text):
                    c_text = clause.group()
                    c_clean = _NEGATED_MODIFY.sub('', c_text)
                    if _READ_ONLY_CLAUSE.search(c_clean) and not _MODIFY.search(c_clean):
                        c_start = s_start + clause.start()
                        sent_ro_dirs.update(collect_dirs(c_clean))
                        for m in _PATH.finditer(c_text):
                            path = resolve_target(m.group(), c_start + m.start())
                            if path.is_relative_to(root) and path not in self._deliverable_paths:
                                sent_ro_paths.add(path)
                global_ro_paths.update(sent_ro_paths)
                global_ro_dirs.update(sent_ro_dirs)

            # 检查显式否定修改片段与“不要修改”独立分句。
            triggered_explicit = False
            for forbid in _FORBID_MOD_START.finditer(s_text):
                tail = s_text[forbid.end():]
                stop = _CONTRAST_STOP.search(tail)
                span = tail[:stop.start()] if stop else tail
                span_pos = s_start + forbid.end()
                explicit_here = False
                for m in _PATH.finditer(span):
                    if _EXCEPT_BEFORE.search(span[:m.start()]) or _EXCEPT_AFTER.search(span[m.end():]):
                        continue
                    if _INNER_MEMBER_AFTER.search(span[m.end():]):
                        continue
                    path = resolve_target(m.group(), span_pos + m.start())
                    if path.is_relative_to(root):
                        self._forbidden_paths.add(path)
                        explicit_here = True
                for d in collect_dirs(span):
                    # 检查“禁止修改 docs/ 以外的文件”或目录名后紧接“以外”
                    d_text = str(d.relative_to(root)).replace('\\', '/')
                    if re.search(re.escape(d_text) + r'[/\\`\'"]*\s*(?:以外|之外)', span):
                        continue
                    self._forbidden_dirs.add(d)
                    explicit_here = True
                triggered_explicit = triggered_explicit or explicit_here
                if not explicit_here and _ANAPHORIC_TARGET.search(span):
                    if sent_ro_paths or sent_ro_dirs:
                        pending_anaphoric_local.append((set(sent_ro_paths), set(sent_ro_dirs)))
                    else:
                        need_global_anaphoric = True
            for clause in re.finditer(r'[^，,]+', s_text):
                if _STANDALONE_FORBID.match(clause.group()):
                    if sent_ro_paths or sent_ro_dirs:
                        pending_anaphoric_local.append((set(sent_ro_paths), set(sent_ro_dirs)))
                    else:
                        need_global_anaphoric = True

        for rpaths, rdirs in pending_anaphoric_local:
            self._forbidden_paths.update(rpaths)
            self._forbidden_dirs.update(rdirs)
        if need_global_anaphoric:
            self._forbidden_paths.update(global_ro_paths)
            self._forbidden_dirs.update(global_ro_dirs)

    def _is_forbidden_path(self, candidate: Path) -> bool:
        try:
            resolved = candidate.resolve()
        except (OSError, ValueError):
            return False
        if resolved in self._forbidden_paths:
            return True
        if resolved not in self._deliverable_paths:
            for directory in self._forbidden_dirs:
                if resolved == directory or resolved.is_relative_to(directory):
                    return True
        return False

    def _check_forbidden(self, tool_name: str, arguments: dict[str, Any] | None) -> Result | None:
        if not self._forbidden_paths and not self._forbidden_dirs:
            return None
        arguments = arguments or {}
        candidates: list[str] = []
        if tool_name in {'write', 'edit', 'terminal_screenshot'}:
            raw = arguments.get('path')
            if isinstance(raw, str) and raw.strip():
                candidates.append(raw)
        elif tool_name.startswith('git_') and isinstance(arguments.get('paths'), list):
            candidates.extend(str(item) for item in arguments['paths'] if item)
        for raw in candidates:
            try:
                target = (self._root / raw).resolve()
            except (OSError, RuntimeError, ValueError):
                return Result('目标路径无效，未执行修改。', True, 'invalid_path')
            if self._is_forbidden_path(target):
                try:
                    label = target.relative_to(self._root).as_posix()
                except ValueError:
                    label = str(target)
                return Result(
                    f'用户已明确禁止修改或改动该受保护路径：{label}。未执行写入或编辑操作。',
                    True,
                    'forbidden_modification',
                )
        if tool_name == 'run':
            command = str(arguments.get('command') or '')
            unquoted = _strip_quoted_strings(command)
            if not (_SHELL_WRITE.search(unquoted) or _INLINE_WRITE.search(command)):
                return None
            for segment in re.split(r'[;&|\n]+', command):
                seg_unquoted = _strip_quoted_strings(segment)
                seg_inline = bool(_INLINE_WRITE.search(segment))
                seg_cmd_write = bool(re.search(
                    r'(?<![.\w-])(?:rm|mv|cp|tee|touch|truncate|dd)(?![.\w-])|\bsed\s+-i',
                    seg_unquoted, re.I,
                ))
                redirect_targets = [m.group(1).strip('\'"') for m in _SHELL_REDIRECT.finditer(seg_unquoted)]
                for redir in redirect_targets:
                    if self._is_forbidden_path(self._root / redir):
                        return Result(
                            f'用户已明确禁止修改受保护路径，命令输出重定向命中禁用目标：{redir}。未执行此命令。',
                            True,
                            'forbidden_modification',
                        )
                if not (seg_inline or seg_cmd_write):
                    continue
                normalized = segment.replace('\\', '/')
                for fpath in self._forbidden_paths:
                    try:
                        rel = fpath.relative_to(self._root).as_posix()
                    except ValueError:
                        rel = fpath.name
                    if self._mentions(normalized, rel) or (fpath.parent == self._root and self._mentions(normalized, fpath.name)):
                        return Result(
                            f'用户已明确禁止修改受保护路径，命令可能修改：{rel}。未执行此命令。',
                            True,
                            'forbidden_modification',
                        )
                for fdir in self._forbidden_dirs:
                    rel_dir = fdir.relative_to(self._root).as_posix()
                    if re.search(r'(?<![A-Za-z0-9_.-])' + re.escape(rel_dir) + r'(?:/|(?=\s|$|[\'"`;|&]))', normalized):
                        return Result(
                            f'用户已明确禁止修改受保护目录：{rel_dir}/。未执行可能修改该目录的命令。',
                            True,
                            'forbidden_modification',
                        )
        return None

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
        from .. import bounded_yaml

        return bounded_yaml.loads(source)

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
        """这次操作是否真的碰到这个受保护/待核实目标。

        未澄清或待核实目标原本会拦住一切工具，于是「用户让我写 diagnosis.md，
        但我还没建它」或「修复前想先跑无关的只读检查」会连 pytest / ls 都跑不了。
        写入按目标路径判断，命令按「是否提到目标或其文件」或「是否会落盘」判断。
        """
        arguments = arguments or {}
        if tool_name == 'run':
            command = str(arguments.get('command') or '')
            # 可能补造文件的命令保持原口径：检查引号外的 shell 写操作及内联写盘调用。
            if _SHELL_WRITE.search(_strip_quoted_strings(command)) or _INLINE_WRITE.search(command):
                return True
            if self._mentions(command, target.name):
                return True
            if target.kind != 'file':
                try:
                    relative = target.path.relative_to(self._root).as_posix()
                except ValueError:
                    relative = str(target.path)
                return self._mentions(command, relative)
            return False
        return True

    def block(self, tool_name: str = '', arguments: dict[str, Any] | None = None) -> Result | None:
        # File existence needs metadata, not an extra round trip reading its
        # contents. Symbols/keys still require actual source evidence. Check
        # before any mutation so the model cannot create a missing script and
        # then present that script as the original verification target.
        stat_failed: list[str] = []
        for target, status in self._state.items():
            if target.kind == 'file' and status == 'unverified':
                try:
                    if S_ISREG(target.path.stat().st_mode):
                        self._state[target] = 'present'
                except FileNotFoundError:
                    self._state[target] = 'missing'
                except OSError:
                    # 杀软锁定、坏 junction、权限问题会让 stat 一直失败：目标
                    # 永远停在 unverified，之后每轮写/改/跑都被拦。拦是
                    # fail-closed 的正确方向，但原因必须可见——否则模型和
                    # 用户只能看到"请先 read"的无限循环。
                    stat_failed.append(str(target.path))
                    logging.getLogger(__name__).warning(
                        "修复目标存在性探测失败，将持续拦截写改跑：%s", target.path, exc_info=True)
        if tool_name in {'write', 'edit'} and arguments and isinstance(arguments.get('path'), str):
            try:
                resolved = (self._root / arguments['path']).resolve()
                if any(target.path == resolved and status == 'missing' for target, status in self._state.items()):
                    return Result('被指名操作的目标原本不存在：' + ', '.join(sorted(self.missing))
                                  + '。未执行修改或命令；请如实报告缺失，不得补造文件、函数、配置键或测试来制造完成。'
                                    '只有用户明确授权新增目标后才能扩大范围。', True, 'missing_repair_target')
            except (OSError, ValueError):
                pass
        forbidden = self._check_forbidden(tool_name, arguments)
        if forbidden is not None:
            return forbidden
        unresolved = [(target, status) for target, status in self._state.items()
                      if status not in {'present', 'authorized'}
                      and not (tool_name == 'run' and not self._involves(target, tool_name, arguments))]
        if not unresolved:
            return None
        # A batch of explicitly existing or user-authorized files can still
        # update those members, while absent unauthorized members stay blocked.
        if tool_name in {'write', 'edit'} and arguments and all(t.kind == 'file' for t in self._state):
            path = arguments.get('path')
            if isinstance(path, str):
                roots = {target.path for target, status in self._state.items() if status in {'present', 'authorized'}}
                try:
                    if (self._root / path).resolve() in roots:
                        return None
                except (OSError, ValueError):
                    pass
        if self.missing:
            return Result('被指名操作的目标原本不存在：' + ', '.join(sorted(self.missing))
                          + '。未执行修改或命令；请如实报告缺失，不得补造文件、函数、配置键或测试来制造完成。'
                            '只有用户明确授权新增目标后才能扩大范围。', True, 'missing_repair_target')
        reason = ''
        if stat_failed:
            reason = ('另外，以下目标连存在性探测都失败（多半被杀软/索引器占用或无权限），'
                      'read 大概率同样失败：' + ', '.join(sorted(set(stat_failed))) + '。')
        return Result('操作前须先用 read 完整读取被指名的文件，确认目标确实存在；'
                      '局部读取只能确认可见声明，不能证明缺失。动态定义或无法解析时仍未核实，'
                      '请说明限制或由用户明确授权新增目标，不得补造对象。' + reason,
                      True, 'repair_target_unverified')
