"""Evidence gate for user-named functions, configuration keys and files.

Only direct user messages establish or release this contract. Partial reads
prove presence, never absence. Unsupported/dynamic syntax remains unverified.
"""
from __future__ import annotations

import ast
import configparser
from collections.abc import Collection
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
from stat import S_ISREG
import tomllib
from typing import Any

import yaml

from ..tool import Result


_PATH = re.compile(r'(?<![\w/\\.-])(?:[A-Za-z]:[/\\])?[\w./\\-]+\.(?:py|pyi|js|jsx|ts|tsx|mjs|cjs|yaml|yml|json|jsonl|ndjson|toml|ini|cfg|sh|bash|ps1|bat|cmd|md|txt|log|rst|csv|tsv|xml|html|css|scss|xlsx|xls|docx|pptx|pdf)(?![A-Za-z0-9_])', re.I)
_CONFIG = {'.yaml', '.yml', '.json', '.toml', '.ini', '.cfg'}
_SOURCE = {'.py', '.pyi', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'}
_NAME = r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*'
# 「写 diagnosis.md」这类交付物措辞本身就是创建授权：用户点名要一个还不存在的
# 文件时，把它当成"缺失需保护"的目标会让模型连它都写不出来（评测里连续三次
# 被 missing_repair_target 挡下，最后只能把答案贴在聊天里）。
_NAMED_DEST = re.compile(r'复制[成到为至]|另存为|汇总[到至为成]')
_COMPLETE_DELIVERABLE = (
    r'完成(?:[这该新]?(?:些|份|个)?)?'
    r'(?:包代码|源码|代码|模块|包|实现|测试(?:用例|文件)?|单测|脚本|报告|文档|工具|项目|程序|CLI)'
)
_GREENFIELD_CREATION = re.compile(
    r'(?:从零|从头|全新)(?:开始)?(?:实现|创建|构建|搭建|开发|编写|写|制作|设计)'
    r'|\b(?:from\s+scratch|greenfield)\b',
    re.I,
)
_CREATION = re.compile(
    r'新增|新建|创建|添加|补充|补上|补一份|补写|补齐|补全|加一个|加一项|补一个|补一项|实现|开发|搭建|制作|编写'
    r'|' + _COMPLETE_DELIVERABLE +
    r'|移到|移至|移动到|迁移到|拆分[为成出]|拆成|转成|转换为|转为|导出[为到成]'
    rf'|写到|写入|写进|写|输出为|输出到|输出|保存为|保存到|{_NAMED_DEST.pattern}|生成|落盘'
    r'|\b(?:add|create|implement|build|develop|write|save|output|generate|split\s+into|convert\s+to|export\s+to)\b', re.I)
_NEGATED_CREATION_RE = re.compile(
    r"(?:不要|不许|禁止|无需|无须|不需要|不允许|不能|不可|不得|不准|切勿|勿|不必|不用|不是|并非|不|避免|别|"
    r"(?:do|must|should)\s+not|don.t|never|without)\s*"
    r"(?:新建|新增|创建|添加|补充|补上|补一份|补写|补齐|补全|加一个|加一项|补一个|补一项|实现|"
    + _COMPLETE_DELIVERABLE + r"|"
    r"移到|移至|移动到|迁移到|拆分[为成出]|拆成|转成|转换为|转为|导出[为到成]|"
    rf"写到|写入|写进|写|输出为|输出到|输出|保存为|保存到|{_NAMED_DEST.pattern}|生成|落盘|"
    r"creat(?:e|ing)|add(?:ing)?|implement(?:ing)?|writ(?:e|ing)|sav(?:e|ing)|output|generat(?:e|ing)|split|convert|export)[^，,。;；\n]*",
    re.I,
)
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
_RUN_TO_CREATE = re.compile(r'(?:实际)?(?:运行|执行)\s*(?:并|后|以|来)?\s*(?:生成|输出|产出|写出|创建|保存)', re.I)
_READ_ONLY_CLAUSE = re.compile(
    r'读取|查看|阅读|检查|验证|核验|核对|验收|分析|解析|统计|参考|参照|借鉴|对照|仿照|模仿|引入|加载|导入|引用|依赖|忽略|跳过|排除|不用管'
    r'|\b(?:read|inspect|check|verify|validate|analyze|parse|import|load|require|referenc(?:e|ing)|ignore|skip|cdn|unpkg|jsdelivr|cdnjs)\b',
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
_PLACEHOLDER_PATH_RE = re.compile(
    r'^(?:\.?[/\\])?(?:path|your[_-]?path|some[_-]?path)[/\\]to[/\\]',
    re.I,
)
_TEMPLATE_FILENAME_RE = re.compile(
    r'(?:^|[_-])(?:XX+|NN+|YY+|ZZ+|YYYY(?:MMDD)?|MMDD|HHMM)(?=[_.-]|$)',
)
_HOST_TLD_RE = re.compile(
    r'\.(?:com|org|net|io|dev|test|local|internal|example|invalid|localhost|cn|ai|app|co|gov|edu|me|xyz|cloud|svc)$',
    re.I,
)
_REPLACEMENT_VALUE_RE = re.compile(
    r'(?:改为|改成|设为|设置为|替换为|更新为|写入|变为|变成|\b(?:to|as)\b)\s*'
    r'[`\'"“‘]?([A-Za-z][A-Za-z0-9_]*_[A-Za-z0-9_]+)[`\'"”’]?'
    r'(?!\s*(?:这个|那个)?\s*(?:配置项|字段|键|\bkey\b|\bsetting\b))',
    re.I,
)
_IMPORT_MODULE_RE = re.compile(
    r'\b(?:import|from)\s+[A-Za-z_][A-Za-z0-9_.]*(?:\s+import\b)?',
    re.I,
)
_EXAMPLE_SPAN_RE = re.compile(
    r'```[\s\S]*?```|~~~[\s\S]*?~~~|"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'',
)
_DOCTEST_LINE_RE = re.compile(r'^\s*(?:>>>|\.\.\.)(?:\s|$)')
_EXAMPLE_MARKER_RE = re.compile(
    r'(?:例如|比如|示例|举例|\be\.g\.|\bfor\s+example\b|\bexample\s*:)',
    re.I,
)


def _example_spans(goal: str) -> list[tuple[int, int]]:
    """Locate fenced code blocks and triple-quoted docstrings for example-path filtering."""
    if not any(marker in goal for marker in ('```', '~~~', '"""', "'''")):
        return []
    return [(m.start(), m.end()) for m in _EXAMPLE_SPAN_RE.finditer(goal)]


def _in_spans(pos: int, spans: tuple[tuple[int, int], ...] | list[tuple[int, int]]) -> bool:
    for lo, hi in spans:
        if lo <= pos < hi:
            return True
        if lo > pos:
            break
    return False


_WIN_RESERVED_DEVICE_RE = re.compile(r'^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)', re.I)


def _is_unc_or_device_path(token: str) -> bool:
    """Reject Windows UNC (``\\\\host\\share``), protocol-relative URLs (``//host/path``), and device paths."""
    if not token or '\x00' in token:
        return True
    stripped = token.lstrip()
    if len(stripped) >= 2 and stripped[0] in '/\\' and stripped[1] in '/\\':
        return True
    if os.name == 'nt':
        last_seg = re.split(r'[/\\]', stripped.rstrip('/\\'))[-1]
        if last_seg and _WIN_RESERVED_DEVICE_RE.match(last_seg):
            return True
    return False


def _token_exists(root: Path, token: str) -> bool:
    if _is_unc_or_device_path(token):
        return False
    try:
        return (root / token).exists()
    except (OSError, ValueError, RuntimeError):
        return True


def _is_non_file_token(
    goal: str,
    match: re.Match[str],
    root: Path,
    example_spans: tuple[tuple[int, int], ...] | list[tuple[int, int]] = (),
) -> bool:
    """Skip URL fragments, UNC/protocol-relative paths, bare JS library names, and placeholder paths."""
    token = match.group()
    if _is_unc_or_device_path(token):
        return True
    start = match.start()
    prefix = goal[max(0, start - 120):start]
    if _URL_PREFIX_RE.search(prefix) or prefix.endswith(('://', '//', '\\\\', '/\\', '\\/')):
        return True
    if '/' not in token and '\\' not in token:
        lowered = token.lower()
        if lowered in _BARE_LIBRARY_NAMES or _BUNDLE_LIB_SUFFIX.search(lowered):
            return not _token_exists(root, token)
    if _PLACEHOLDER_PATH_RE.match(token):
        return not _token_exists(root, token)
    if _TEMPLATE_FILENAME_RE.search(Path(token).stem):
        return not _token_exists(root, token)
    line_start = goal.rfind('\n', 0, start) + 1
    if _DOCTEST_LINE_RE.match(goal[line_start:start]):
        return not _token_exists(root, token)
    if example_spans and _in_spans(start, example_spans):
        return not _token_exists(root, token)
    clause_start = max((goal.rfind(sep, line_start, start) for sep in '，,。;；'), default=line_start - 1) + 1
    clause_prefix = goal[clause_start:start]
    markers = list(_EXAMPLE_MARKER_RE.finditer(clause_prefix))
    if markers:
        after_marker = clause_prefix[markers[-1].end():]
        if not _MODIFY.search(after_marker) and not _RUN.search(after_marker):
            return not _token_exists(root, token)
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
_INNER_MEMBER_AFTER = re.compile(
    r'^[\s`\'\"”’]*(?:里的|中的|里|中|的)\s*(?:(?:其他|其余|其它|别的|无关|其余的|其他的|其它的|别的|无关的)\s*|[A-Za-z_]\w*\s*)?'
    r'(?:函数|方法|类|字段|键|变量|常量|function|method|key|other\s+(?:functions?|methods?))',
    re.I,
)
_DIR_REF = re.compile(r'[`\'"]?(?<![\w./\\-])([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*)[/\\][`\'"]?')
_NAMED_DIR = re.compile(r'[`\'"]?([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*)[`\'"]?\s*(?:目录|文件夹)\s*(?:下|里|内|中)?')
_MENTIONED_PKG_DIR = re.compile(
    r'[`\'"]?(?<![\w./\\-])([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*)[`\'"]?\s*(?:包|模块|目录|文件夹)'
    r'|\b(?:package|module|dir|directory|folder)\s+[`\'"]?([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*)[`\'"]?',
    re.I,
)
_SCAN_SKIP_DIRS = frozenset({
    '.git', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__',
    '.mypy_cache', '.pytest_cache', '.ruff_cache', '.codepulse',
    'dist', 'build', '.tox', '.eggs', 'target', '.next', '.nuxt',
})
_SCAN_MAX_DEPTH = 5
_SCAN_MAX_ENTRIES = 4_000
_SHELL_REDIRECT = re.compile(r'(?<![0-9&])>{1,2}(?!&)\s*(\'[^\']+\'|"[^"]+"|[^\s;&|]+)')
_UNFORBID_MOD = re.compile(
    r'(?:允许|可以|解除|取消)\s*(?:再)?(?:修改|改动|编辑)\s*[`\'"]?([^\s，,。;；)\）\n`\'"]+)',
    re.I,
)


_TOOL_INVOCATION_NAMES = (
    'verify_task', 'apply_patch', 'ask_user', 'discover_tools', 'get_weather',
    'web_search', 'web_fetch', 'update_plan', 'load_skill', 'install_skill',
    'read_image', 'read_document_image', 'validate_file', 'review_ui',
    'generate_image', 'generate_video', 'start_preview', 'open_preview',
    'browser_snapshot', 'schedule_list', 'task_executions', 'read_process',
    'kill_process', 'terminal_screenshot', 'read_file', 'write_file',
)
_TOOL_INVOCATION_ALT = '|'.join(_TOOL_INVOCATION_NAMES)
_TOOL_INVOCATION_SPAN_RE = re.compile(
    rf'(?:使用|调用|用|通过|借助|加载|运行|执行|\b(?:call|invoke|use|run|load)\b)\s*'
    rf'[`\'"]?(?:{_TOOL_INVOCATION_ALT})[`\'"]?'
    rf'(?:\s*[（(][^）)\n]{{0,240}}[）)])?'
    rf'|(?<![A-Za-z0-9_.])[`\'"]?(?:{_TOOL_INVOCATION_ALT})[`\'"]?\s*[（(][^）)\n]{{0,240}}[）)]'
    rf'|(?<![A-Za-z0-9_.])[`\'"]?verify_task[`\'"]?\s*(?=(?:同时|来|进行|去)?(?:核验|验证|检查|验收|核对|工具))',
    re.I,
)


def _tool_invocation_span_re(extra_tool_names: Collection[str]) -> re.Pattern[str]:
    extras = sorted({
        str(name).strip() for name in extra_tool_names
        if isinstance(name, str) and name.strip() and ('_' in name or '.' in name)
        and name.strip().lower() not in _TOOL_INVOCATION_NAMES
    })
    if not extras:
        return _TOOL_INVOCATION_SPAN_RE
    all_alt = '|'.join([*_TOOL_INVOCATION_NAMES, *(re.escape(n) for n in extras)])
    extra_alt = '|'.join(re.escape(n) for n in extras)
    return re.compile(
        rf'(?:使用|调用|用|通过|借助|加载|运行|执行|\b(?:call|invoke|use|run|load)\b)\s*'
        rf'[`\'"]?(?:{all_alt})[`\'"]?'
        rf'(?:\s*[（(][^）)\n]{{0,240}}[）)])?'
        rf'|(?<![A-Za-z0-9_.])[`\'"]?(?:{all_alt})[`\'"]?\s*[（(][^）)\n]{{0,240}}[）)]'
        rf'|(?<![A-Za-z0-9_.])[`\'"]?(?:verify_task|{extra_alt})[`\'"]?\s*'
        rf'(?=(?:同时|来|进行|去)?(?:核验|验证|检查|验收|核对|工具|处理|执行|查询|同步|提交|部署))',
        re.I,
    )
_VERIFY_CHECK_META_TOKENS = frozenset({
    'json_value', 'file_contains', 'file_exists', 'regex_match', 'exit_code',
    'tool_result', 'browser_snapshot',
})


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
    text = _NEGATED_CREATION_RE.sub('', text)
    return [part for part in re.split(r'[，,。;；\n]', text) if _CREATION.search(part)]


def _authorized(target: _Target, clauses: list[str]) -> bool:
    for part in clauses:
        action = _CREATION.search(part)
        tail = part[action.end():] if action else ''
        # Copy and aggregation authorize only the named destination, never
        # a source or another file sharing its basename.
        if action and _NAMED_DEST.fullmatch(action.group()):
            destination = _PATH.match(tail.lstrip(" \t\x60'\"“"))
            if destination and target.kind == 'file' and Path(destination.group()) in (Path(target.name), target.path):
                return True
            continue
        tail = re.split(r'(?:并且?|同时|然后|再|\band\b)\s*(?:修复|修好|修改|优化|fix\b|repair\b|update\b)', tail, maxsplit=1, flags=re.I)[0]
        tail_posix = tail.replace('\\', '/')
        name_posix = target.name.replace('\\', '/')
        if re.search(r'(?<![A-Za-z0-9_])' + re.escape(name_posix) + r'(?![A-Za-z0-9_])', tail_posix):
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


def _scan_workspace_filenames(root: Path) -> dict[str, list[Path]]:
    """Bounded-depth filename index for resolving bare filenames in subdirectories."""
    index: dict[str, list[Path]] = {}
    if not root.is_dir():
        return index
    queue: list[tuple[Path, int]] = [(root, 0)]
    seen_entries = 0
    while queue and seen_entries < _SCAN_MAX_ENTRIES:
        current, depth = queue.pop(0)
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            seen_entries += 1
            if seen_entries > _SCAN_MAX_ENTRIES:
                break
            name = entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < _SCAN_MAX_DEPTH and name not in _SCAN_SKIP_DIRS and not name.startswith('.venv'):
                        queue.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    rel = Path(entry.path).relative_to(root)
                    index.setdefault(name, []).append(rel)
            except (OSError, ValueError):
                continue
    return index


def _path_is_run_target(
    path: Path,
    goal: str,
    split_parts: list[str],
    resolve_target: Any,
) -> bool:
    """Return True only when a run/execute verb actually targets ``path`` itself.

    Phrases like ``运行 pytest 验收`` or ``实际运行生成 audit_report.json`` in
    another clause or list item must not turn an unrelated deliverable file
    (e.g. ``tests/test_logaudit.py``) into a pre-existing script requirement.
    """
    offset = 0
    for part in split_parts:
        part_pos = goal.find(part, offset)
        if part_pos >= 0:
            offset = part_pos + len(part)
        for seg_match in re.finditer(r'[^、]+', part):
            seg = seg_match.group()
            seg_base = (part_pos if part_pos >= 0 else 0) + seg_match.start()
            refs = list(_PATH.finditer(seg))
            if not refs:
                continue
            cleaned = _RUN_TO_CREATE.sub(lambda m: ' ' * (m.end() - m.start()), seg)
            if not _RUN.search(cleaned):
                continue
            for ref in refs:
                if resolve_target(ref.group(), seg_base + ref.start()) != path:
                    continue
                before = cleaned[:ref.start()]
                after = cleaned[ref.end():]
                if _RUN.search(before) and not _CREATION.search(before):
                    return True
                if re.match(r'^[\s`\'\"”’]*(?:的)?(?:脚本|文件)?[\s]*(?:运行|执行)', after):
                    return True
    return False


def _path_has_negated_creation(
    path: Path,
    goal: str,
    resolve_target: Any,
) -> bool:
    """Return True when the prompt explicitly forbids creating/writing ``path``."""
    for match in _NEGATED_CREATION_RE.finditer(goal):
        span = match.group()
        base = match.start()
        for ref in _PATH.finditer(span):
            if resolve_target(ref.group(), base + ref.start()) == path:
                return True
    return False


class RepairGuard:
    def __init__(self, goal: str, cwd: str, *, tool_names: Collection[str] = ()) -> None:
        # Chinese verbs and file names are both \w. Split action prefixes
        # before matching paths, keeping the original message untouched.
        if '不改' in goal or _NAMED_DEST.search(goal):
            goal = re.sub(rf'''(?<![A-Za-z0-9_/'"“\x60\\.-])({_NAMED_DEST.pattern}|不改(?!成|为|变)动?)(?=[\w./\\-])''',
                          r'\1 ', goal)
        self._state: dict[_Target, str] = {}
        root = Path(cwd).resolve()
        self._root = root
        self._verified_inherited: set[_Target] = set()
        self._base_methods: dict[Path, dict[str, set[str]]] = {}
        self._inherited: dict[_Target, list[tuple[Path, str, str]]] = {}
        self._forbidden_paths: set[Path] = set()
        self._forbidden_dirs: set[Path] = set()
        self._deliverable_paths: set[Path] = set()
        workspace_index: dict[str, list[Path]] | None = None

        def get_workspace_index() -> dict[str, list[Path]]:
            nonlocal workspace_index
            if workspace_index is None:
                workspace_index = _scan_workspace_filenames(root)
            return workspace_index

        def resolve_bare_in_workspace(filename: str, sent_lo: int, clause_lo: int, pos: int) -> Path | None:
            sent_prefix = goal[sent_lo:pos] if pos >= 0 else goal[:4_000]
            # 1) Check directories/packages explicitly mentioned earlier in the sentence
            #    (e.g. "修复 billing/ 计费模块的缺陷（涉及 money.py）" or "billing 包里 money.py").
            mentioned: list[tuple[int, str]] = []
            for m in _DIR_REF.finditer(sent_prefix):
                mentioned.append((m.start(), m.group(1)))
            for m in _MENTIONED_PKG_DIR.finditer(sent_prefix):
                mentioned.append((m.start(), m.group(1) or m.group(2) or ''))
            mentioned.sort(key=lambda item: item[0], reverse=True)
            seen_dirs: set[str] = set()
            valid_dirs: list[Path] = []
            for _, raw_dir in mentioned:
                cleaned = raw_dir.strip('./\\')
                if not cleaned or cleaned in seen_dirs:
                    continue
                seen_dirs.add(cleaned)
                rel_dir = Path(cleaned)
                try:
                    direct = (root / rel_dir / filename).resolve()
                except (OSError, ValueError):
                    continue
                if direct.is_relative_to(root) and direct.is_file():
                    return rel_dir / filename
                try:
                    dir_abs = (root / rel_dir).resolve()
                except (OSError, ValueError):
                    continue
                if dir_abs.is_relative_to(root) and dir_abs.is_dir():
                    valid_dirs.append(rel_dir)

            # 2) Bounded-depth workspace scan: prefer a unique match under a mentioned dir,
            #    otherwise a unique match anywhere in the workspace (skipping pure creation clauses).
            matches = get_workspace_index().get(filename)
            if not matches:
                return None
            for rel_dir in valid_dirs:
                under = [rel for rel in matches if rel.is_relative_to(rel_dir)]
                if len(under) == 1:
                    return under[0]
            if len(matches) == 1:
                clause_prefix = goal[clause_lo:pos] if pos >= 0 else ''
                pure_creation = bool(
                    clause_prefix and _CREATION.search(clause_prefix) and not _MODIFY.search(clause_prefix)
                )
                if not pure_creation:
                    return matches[0]
            return None

        def resolve_target(token: str, pos: int = -1) -> Path | None:
            if _is_unc_or_device_path(token):
                return None
            raw = _path_token(token)
            if _is_unc_or_device_path(raw):
                return None
            relative = Path(raw)
            try:
                if relative.parent == Path('.'):
                    sentence_start = max((goal.rfind(sep, 0, pos) for sep in '。;；\n'), default=-1) + 1 if pos >= 0 else 0
                    clause_start = max((goal.rfind(sep, 0, pos) for sep in '，,。;；\n'), default=-1) + 1 if pos >= 0 else 0
                    sent_lo = max(sentence_start, pos - 4_000) if pos >= 0 else 0
                    clause_lo = max(clause_start, pos - 2_000) if pos >= 0 else 0
                    dir_re = r'(?:根目录|[`\'"]?(?<![\w./\\-])([\w./\\-]+[/\\])[`\'"]?\s*(?:目录)?)\s*下(?:的)?'
                    clause_dirs = list(re.finditer(dir_re, goal[clause_lo:pos] if pos >= 0 else goal))
                    explicit_root = False
                    if clause_dirs:
                        if clause_dirs[-1][1] and not _is_unc_or_device_path(clause_dirs[-1][1]):
                            relative = Path(clause_dirs[-1][1]) / relative
                        else:
                            explicit_root = True
                    elif pos >= 0:
                        sentence_dirs = list(re.finditer(dir_re, goal[sent_lo:pos]))
                        if sentence_dirs and sentence_dirs[-1][1] and not _is_unc_or_device_path(sentence_dirs[-1][1]):
                            candidate = Path(sentence_dirs[-1][1]) / relative
                            # Across a comma clause, keep the sentence-level dir only
                            # when it names an existing file (not a brand-new output).
                            if (root / candidate).is_file() and not (root / relative).exists():
                                relative = candidate
                    if relative.parent == Path('.') and not explicit_root and not (root / relative).exists():
                        is_named_dest = bool(
                            pos >= 0 and re.search(rf'(?:{_NAMED_DEST.pattern})\s*[`\'"]?$', goal[clause_lo:pos])
                        )
                        if not is_named_dest:
                            resolved_sub = resolve_bare_in_workspace(relative.name, sent_lo, clause_lo, pos)
                            if resolved_sub is not None:
                                relative = resolved_sub
                return (root / relative).resolve()
            except (OSError, ValueError, RuntimeError):
                return None

        clauses = _creation_clauses(goal) if _CREATION.search(goal) else []
        self._extract_forbidden(goal, root, resolve_target, clauses)

        example_spans = _example_spans(goal)
        paths = []
        for match in _PATH.finditer(goal):
            if _is_non_file_token(goal, match, root, example_spans):
                continue
            path = resolve_target(match.group(), match.start())
            if path is not None and path.is_relative_to(root):
                paths.append(path)
        if not paths:
            return
        positive_goal = _NEGATED_MODIFY.sub('', goal) if _NEGATED_MODIFY.search(goal) else goal
        clean = _PATH.sub('', positive_goal)
        modifying = bool(_MODIFY.search(positive_goal))
        running = bool(_RUN.search(positive_goal))
        greenfield = bool(_GREENFIELD_CREATION.search(positive_goal))
        explicit_symbols: set[str] = set()
        explicit_symbols.update(re.findall(r'(?<![A-Za-z0-9_.])(' + _NAME + r')\s*(?:这个|那个)?\s*(?:函数|方法)', clean))
        explicit_symbols.update(re.findall(r'\b(?:function|method)\s+[`\'"]?(' + _NAME + ')', clean, re.I))
        # A call in an example is not necessarily a declaration the user says
        # exists (e.g. "change app.py to print(...)"). Require an ownership or
        # repair phrase before treating a bare call as the existing target.
        explicit_symbols.update(re.findall(r'(?:的|里|中的|修复|优化|\b(?:fix|repair|optimize))\s*[`\'"]?(' + _NAME + r')\s*\(', clean, re.I))
        explicit_symbols.update(re.findall(r'::(' + _NAME + ')', clean))
        # Bare `test_*` tokens exclude module imports (`import test_calc`) and
        # module prefixes before a dot (`test_calc.test_compute()`).
        test_scan = _IMPORT_MODULE_RE.sub(' ', clean)
        inferred_test_symbols = set(re.findall(r'(?<![A-Za-z0-9_])test_[A-Za-z0-9_]+(?![A-Za-z0-9_.])', test_scan))
        symbols = explicit_symbols | inferred_test_symbols
        key_names = set(re.findall(r'(?<![A-Za-z0-9_.])(' + _NAME + r')\s*(?:这个|那个)?\s*(?:配置项|字段|键)', clean))
        key_names.update(re.findall(r'\b(?:key|setting)\s+[`\'"]?(' + _NAME + ')', clean, re.I))
        if modifying and any(path.suffix.lower() in _CONFIG for path in paths):
            # Exclude explicit tool invocations (built-in and registered custom/MCP
            # tools), replacement values after "改为/改成/to", verification check-kind
            # literals, and domain/hostnames from inferred keys, while still allowing
            # a separate explicit mention of the same name as an actual config key.
            span_re = _tool_invocation_span_re(tool_names)
            key_context = span_re.sub(' ', clean)
            key_context = _REPLACEMENT_VALUE_RE.sub(' ', key_context)
            # Error names describe symptoms, unless explicitly named as keys above.
            key_context = re.sub(
                r'(?<![A-Za-z0-9_.])' + _NAME + r'[\x60"’”]*\s*(?=报错|异常|错误信息|error\b)',
                ' ', key_context, flags=re.I,
            )
            inferred_keys = re.findall(
                r'(?<![A-Za-z0-9_.])(?:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+|[A-Za-z][A-Za-z0-9_]*_[A-Za-z0-9_]+)(?![A-Za-z0-9_])',
                key_context,
            )
            key_names.update(
                k for k in inferred_keys
                if k.lower() not in _VERIFY_CHECK_META_TOKENS and not _HOST_TLD_RE.search(k)
            )
        split_parts = _split_clauses(goal)
        for path in paths:
            suffix = path.suffix.lower()
            names, kind = (set(symbols), 'symbol') if suffix in _SOURCE else (set(key_names), 'key')
            if kind == 'symbol' and path.stem in names and path.stem not in explicit_symbols:
                # A bare module stem matching a named file (e.g. `test_calc` for `test_calc.py`)
                # is a module reference, not a missing function inside that file.
                names.discard(path.stem)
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
                        resolved
                        for ref in references
                        if (resolved := resolve_target(ref.group(), (part_pos if part_pos >= 0 else 0) + ref.start())) is not None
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
            else:
                path_running = running and _path_is_run_target(path, goal, split_parts, resolve_target)
                path_modifying = modifying
                if (
                    greenfield
                    and path_modifying
                    and not _token_exists(root, rel)
                    and not _path_has_negated_creation(path, goal, resolve_target)
                    and not _MODIFY.search(positive_context)
                ):
                    # In an explicit greenfield task ("从零实现" / "from scratch"),
                    # non-existent deliverables are brand-new files unless their own
                    # clause explicitly asks to modify or forbids creating them.
                    path_modifying = False
                if path_modifying or path_running:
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
            if not token or _is_unc_or_device_path(token):
                continue
            try:
                resolved = (self._root / token).resolve()
            except (OSError, ValueError, RuntimeError):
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
            named_dest = action and _NAMED_DEST.fullmatch(action.group())
            for match in _PATH.finditer(part, action.end() if action and named_dest else 0):
                path = resolve_target(match.group(), pos + match.start())
                if path is not None and path.is_relative_to(root):
                    self._deliverable_paths.add(path)
                if named_dest:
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
                    if path is not None and path.is_relative_to(root) and path not in self._deliverable_paths:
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
                            if path is not None and path.is_relative_to(root) and path not in self._deliverable_paths:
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
                    if path is not None and path.is_relative_to(root):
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

    @staticmethod
    def _extract_tool_paths(tool_name: str, arguments: dict[str, Any] | None) -> list[str]:
        arguments = arguments or {}
        candidates: list[str] = []
        if tool_name in {'write', 'edit', 'terminal_screenshot'}:
            raw = arguments.get('path')
            if isinstance(raw, str) and raw.strip():
                candidates.append(raw)
            return candidates
        if tool_name == 'apply_patch' and isinstance(arguments.get('patch'), str):
            from ..tool.apply_patch import PatchError, extract_patch_targets
            try:
                candidates.extend(p for _op, p in extract_patch_targets(arguments['patch']) if p)
            except PatchError:
                pass
            return candidates
        if tool_name.startswith('git_') and isinstance(arguments.get('paths'), list):
            candidates.extend(str(item) for item in arguments['paths'] if item)
            return candidates
        if tool_name and tool_name not in {'run', 'ask_user', 'update_plan'}:
            for key in ('path', 'target_doc', 'file_path', 'file', 'target_path', 'destination'):
                raw = arguments.get(key)
                if isinstance(raw, str) and raw.strip():
                    candidates.append(raw)
        return candidates

    def _check_forbidden(self, tool_name: str, arguments: dict[str, Any] | None) -> Result | None:
        if not self._forbidden_paths and not self._forbidden_dirs:
            return None
        arguments = arguments or {}
        candidates = self._extract_tool_paths(tool_name, arguments)
        for raw in candidates:
            if _is_unc_or_device_path(raw):
                return Result('目标路径无效，未执行修改。', True, 'invalid_path')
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
                    if _is_unc_or_device_path(redir):
                        continue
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
        if _is_unc_or_device_path(path):
            return
        try:
            resolved = Path(path).resolve()
        except (OSError, ValueError, RuntimeError):
            return
        self._base_methods.pop(resolved, None)
        self._verify_inherited_methods()
        for target, status in self._state.items():
            if target.path == resolved and status != 'authorized':
                self._state[target] = 'missing'

    def observe_preview(self, path: str, content: str) -> None:
        if _is_unc_or_device_path(path):
            return
        try:
            resolved = Path(path).resolve()
        except (OSError, ValueError, RuntimeError):
            return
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
        if _is_unc_or_device_path(path):
            return
        try:
            resolved = Path(path).resolve()
        except (OSError, ValueError, RuntimeError):
            return
        if resolved.suffix.lower() in {'.py', '.pyi'} and resolved.is_relative_to(self._root):
            self._observe_inheritance(resolved, source)
        selected = [target for target, status in self._state.items()
                    if target.path == resolved and status != 'authorized']
        if not selected:
            self._verify_inherited_methods()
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
                suffix_low = resolved.suffix.lower()
                data = self._config_data(suffix_low, source)
                flexible = suffix_low in {'.ini', '.cfg'}
                states = {target: ('present' if self._has_key(data, target.name, flexible_case=flexible) else 'missing')
                          for target in selected if target.kind == 'key'}
            else:
                states = self._script_states(source, selected)
        except (SyntaxError, ValueError, RecursionError, yaml.YAMLError, configparser.Error):
            return
        for target in selected:
            self._state[target] = 'present' if target.kind == 'file' else states.get(target, 'unverified')

        self._verify_inherited_methods()

    def _observe_inheritance(self, path: Path, source: str) -> None:
        # Resolve only direct sibling imports from full read snapshots. Never
        # import project code or open additional files outside the read tool.
        if not any(t.kind == 'symbol' for t in self._state):
            return
        self._base_methods.pop(path, None)
        for target in list(self._inherited):
            if target.path == path:
                self._verified_inherited.discard(target)
                del self._inherited[target]
        try:
            body = ast.parse(source).body
        except (SyntaxError, ValueError, RecursionError):
            return
        imports = {
            alias.asname or alias.name: (path.with_name(node.module + '.py'), alias.name)
            for node in body if isinstance(node, ast.ImportFrom) and node.level <= 1
            and node.module and '.' not in node.module
            for alias in node.names
        }
        classes = [node for node in body if isinstance(node, ast.ClassDef)]
        self._base_methods[path] = {
            cls.name: {m.name for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for cls in classes
        }
        for target in self._state:
            if target.path == path and target.kind == 'symbol':
                owner, _, method = target.name.rpartition('.')
                self._inherited[target] = [
                    (*imports[base.id], method)
                    for cls in classes if not owner or owner == cls.name
                    for base in cls.bases if isinstance(base, ast.Name) and base.id in imports
                ]

    def _verify_inherited_methods(self) -> None:
        for target, candidates in self._inherited.items():
            status = self._state.get(target)
            if status == 'unverified' or (target in self._verified_inherited and status == 'present'):
                verified = any(method in self._base_methods.get(path, {}).get(cls, set())
                               for path, cls, method in candidates)
                self._state[target] = 'present' if verified else 'unverified'
                if verified:
                    self._verified_inherited.add(target)
                else:
                    self._verified_inherited.discard(target)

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
    def _norm_config_key(key: str) -> str:
        return re.sub(r'[_-]', '', key).casefold()

    @classmethod
    def _has_key(cls, data: Any, name: str, *, flexible_case: bool = False) -> bool:
        if '.' in name:
            cur = data
            exact_ok = True
            for part in name.split('.'):
                if not isinstance(cur, dict) or part not in cur:
                    exact_ok = False
                    break
                cur = cur[part]
            if exact_ok:
                return True
            if not flexible_case:
                return False
            cur = data
            for part in name.split('.'):
                if not isinstance(cur, dict):
                    return False
                if part in cur:
                    cur = cur[part]
                    continue
                target_norm = cls._norm_config_key(part)
                matches = [k for k in cur if isinstance(k, str) and cls._norm_config_key(k) == target_norm]
                if len(matches) != 1:
                    return False
                cur = cur[matches[0]]
            return True
        pending, seen = [data], set()
        target_norm = cls._norm_config_key(name) if flexible_case else ''
        while pending:
            item = pending.pop()
            if id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item, dict):
                if name in item:
                    return True
                if flexible_case and any(
                    isinstance(k, str) and cls._norm_config_key(k) == target_norm
                    for k in item
                ):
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
        tool_paths = self._extract_tool_paths(tool_name, arguments)
        if tool_paths:
            for raw_path in tool_paths:
                if _is_unc_or_device_path(raw_path):
                    continue
                try:
                    resolved = (self._root / raw_path).resolve()
                    if any(target.path == resolved and status == 'missing' for target, status in self._state.items()):
                        return Result('被指名操作的目标原本不存在：' + ', '.join(sorted(self.missing))
                                      + '。未执行修改或命令；请如实报告缺失，不得补造文件、函数、配置键或测试来制造完成。'
                                        '只有用户明确授权新增目标后才能扩大范围。', True, 'missing_repair_target')
                except (OSError, ValueError, RuntimeError):
                    pass
        forbidden = self._check_forbidden(tool_name, arguments)
        if forbidden is not None:
            return forbidden
        unresolved = [(target, status) for target, status in self._state.items()
                      if status not in {'present', 'authorized'}
                      and not (tool_name == 'run' and not self._involves(target, tool_name, arguments))]
        if not unresolved:
            return None
        # Non-file domain/external/MCP tools that do not touch workspace paths
        # must not be deadlocked by unrelated workspace file/key targets unless
        # their arguments explicitly reference an unresolved target.
        if (tool_name and not tool_paths
                and tool_name not in {'write', 'edit', 'apply_patch', 'run', 'terminal_screenshot'}
                and not tool_name.startswith('git_')):
            arg_text = json.dumps(arguments or {}, ensure_ascii=False)
            if not any(
                self._mentions(arg_text, t.name)
                or self._mentions(arg_text, t.path.name)
                for t, _st in unresolved
            ):
                return None
        # Explicitly present or user-authorized files without any unresolved
        # targets on those same files can proceed, while absent or unrelated
        # files stay blocked.
        if tool_paths:
            bad_paths = {t.path for t, status in self._state.items() if status not in {'present', 'authorized'}}
            good_paths = {t.path for t, status in self._state.items() if status in {'present', 'authorized'}} - bad_paths
            try:
                if not any(_is_unc_or_device_path(p) for p in tool_paths):
                    resolved_tools = [(self._root / p).resolve() for p in tool_paths]
                    if resolved_tools and all(rp in good_paths for rp in resolved_tools):
                        return None
            except (OSError, ValueError, RuntimeError):
                pass
        if self.missing:
            return Result('被指名操作的目标原本不存在：' + ', '.join(sorted(self.missing))
                          + '。未执行修改或命令；请如实报告缺失，不得补造文件、函数、配置键或测试来制造完成。'
                            '只有用户明确授权新增目标后才能扩大范围。', True, 'missing_repair_target')
        reason = ''
        if stat_failed:
            reason = ('另外，以下目标连存在性探测都失败（多半被杀软/索引器占用或无权限），'
                      'read 大概率同样失败：' + ', '.join(sorted(set(stat_failed))) + '。')
        if any(self._inherited.get(target) for target, _ in unresolved):
            reason += '若目标方法继承自其他模块，请完整读取对应父类定义文件以核实。'
        return Result('操作前须先用 read 或当前可用的文件读取工具完整读取被指名的文件，确认目标确实存在；'
                      '局部读取只能确认可见声明，不能证明缺失。动态定义或无法解析时仍未核实，'
                      '请说明限制或由用户明确授权新增目标，不得补造对象。' + reason,
                      True, 'repair_target_unverified')
