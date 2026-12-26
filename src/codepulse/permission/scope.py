"""本轮任务范围契约（TaskScope）：文档任务的写入围栏。

权限引擎回答的是「这个操作有没有被授权」，而模式（尤其 bypassPermissions /
完全访问）会把授权放到无限宽；本模块回答另一个问题——「这个操作属不属于本轮
任务」。两者是独立的两道门：范围只收窄、不放宽，任何模式下都先过它。

为什么需要它：用户只说「帮我完成实验报告」时，交付物只有那一份文档，但模型为了
拿到「数据库迁移截图」可以真实执行 migrate、尝试清空数据库、启动服务——每一步
都被权限引擎放行，因为完全访问模式下每一步都"已授权"。授权不等于属于本次任务，
这一层补的就是这个缺口。

保守原则：识别不出是文档任务时一律不激活（返回 None），绝不影响正常的开发流程。
只在用户明确要一份文档、且没有同时要求改代码时生效。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import PermissionDecision
from .sandbox import PathSandbox

TASK_SCOPE_ENV = "CODEPULSE_TASK_SCOPE"

# 交付物是"文档"的任务：报告、作业、论文、填报……命中这些词才可能激活范围契约。
_DOCUMENT_TASK = re.compile(
    r'报告|论文|作业|文档|简历|开题|答辩|读书笔记|周报|日报|实习|实验|实训|'
    r'课程设计|填报|表格填写|演示文稿|ppt\b|docx?\b|word\s*文档',
    re.I)

# 同时要求改代码/工程或构建软件产物的任务不是文档任务：范围契约不激活，避免挡住正常开发。
_CODE_TASK = re.compile(
    r'修复|修好|修掉|改好|排错|调试|重构|实现|开发|编码|编译|写代码|改代码|代码|单元测试|集成测试|测试|修改|更新|'
    r'部署|打包|接口实现|报错|网页|前端|后端|页面|网站|应用|管理系统|生成器|小程序|插件|导出功能|脚本|程序|'
    r'config\.ya?ml|schema\.json|\b(?:bug|fix|refactor|pytest|python\d*|node)\b',
    re.I)

_EXPLICIT_DATA_OUT = re.compile(
    r'(?:生成|输出[为到]?|导出[为到成]?|写入?|保存[为到]?|交付|创建|新建|产出|完成|'
    r'\b(?:generate|output|export|write|save|create|deliver)\b)'
    r'[^。；;\n]{0,120}',
    re.I,
)
_PATH_FOLLOWED_BY_WRITE = re.compile(
    r'(?<![\w/\\.-])([\w./\\-]+\.(?:json|jsonl|tsv|xml))(?![A-Za-z0-9_])'
    r'[^。；;\n]{0,60}(?:新增|增加|添加|加入|写入|改为|修改|更新|替换|输出|保存|生成|导出|'
    r'\b(?:add|include|update|write|set|output|generate|save)\b)',
    re.I,
)
_NEGATED_DATA_OUT = re.compile(r'(?:不要|不许|禁止|不得|无需|不用|避免|别|never|do\s+not|don\'t)\s*$', re.I)
_READ_OR_KEEP_PREFIX = re.compile(
    r'(?:读取|阅读|查看|检查|参考|保持|保留|不要|不许|禁止|不得|无需|不用|避免|别|'
    r'\b(?:read|view|inspect|keep|preserve|never|do\s+not|don\'t)\b)\s*$',
    re.I,
)
_KEEP_SUFFIX = re.compile(r'^\s*(?:原样|不动|保持不变|不改动|不要改|目录原样|unchanged)', re.I)
_LIST_LINE = re.compile(r'^\s*(?:\d+[.、\)]|[-*•])\s+(.+)$')
_OUTPUT_CONTEXT = re.compile(
    r'生成|输出|导出|写入|保存|交付|创建|新建|产出|完成|修改|更新|新增|改为|变更|替换|'
    r'\b(?:generate|output|export|write|save|create|deliver|update|add|change|replace)\b',
    re.I,
)
_STRUCTURED_DATA_PATH = re.compile(
    r'(?<![\w/\\.-])([\w./\\-]+\.(?:json|jsonl|tsv|xml))(?![A-Za-z0-9_])',
    re.I,
)
_PROTECTED_DATA_NAMES = frozenset({
    'package.json', 'package-lock.json', 'tsconfig.json', 'jsconfig.json',
    'composer.json', 'config.json', 'settings.json', 'settings.local.json',
    'tool.json', 'plugin.json', 'mcp.json', 'launch.json',
    'tasks.json', 'marketplace-keys.json', 'marketplace-index-keys.json',
})
_ROOT_PROTECTED_DATA_NAMES = frozenset({'manifest.json'})
_CONFIG_DIR_NAMES = frozenset({'.codepulse', '.vscode', '.git', '.github', 'src', 'public'})

# 文档任务允许写出的后缀：正文、表格、演示稿、数据与配图。
DOCUMENT_SUFFIXES = frozenset({
    '.docx', '.doc', '.md', '.txt', '.rtf',
    '.pptx', '.ppt', '.xlsx', '.xls', '.csv', '.pdf',
    '.png', '.jpg', '.jpeg', '.webp', '.svg', '.gif',
})

# 会改变项目状态的命令：迁移、启动服务、清库、删文件、装依赖、回滚工作区。
# 只列明确会动的动作；转换/排版类命令（pandoc、soffice）与只读 cmdlet（如 Test-Path）不在此列。
# PowerShell 侧补齐删除家族（Remove-Item 及别名 ri/rd）与注册表/计划任务/格式化：
# `Format-Table` 这类同名前缀不匹配（format 后面必须紧跟盘符冒号）。
_STATE_CHANGING = re.compile(
    r'(?:^|[\s&|;("\'])(?:python[0-9.]*\s+-m\s+)?(?:(?:[^\s&|;("\']*[/\\])?manage\.py\s+)?'
    r'(?:migrate|makemigrations|flush|runserver|collectstatic|loaddata|dbshell|sqlflush|'
    r'createsuperuser)(?![-\w./\\])'
    r'|(?:^|[\s&|;("\'])(?:python[0-9.]*\s+-m\s+|(?:[^\s&|;("\']*[/\\])?manage\.py\s+)test(?![-\w./\\])'
    r'|(?<![-\w.])(?:dropdb|createdb|initdb|pg_ctl|mysqldump|psql|mysql)(?![-\w./\\])'
    r'|(?<![-\w.])(?:rm|del|erase|rmdir|unlink|truncate|remove-item)(?![-\w./\\])'
    r'|(?<![\w./-])(?:ri|rd)(?![-\w./\\])'
    r'|(?<![-\w.])reg\s+(?:add|delete|import|restore|copy)(?![-\w./\\])'
    r'|(?<![-\w.])schtasks\s+/(?:create|delete|change)'
    r'|(?<![-\w.])format\s+[a-z]:'
    r'|(?<![-\w.])mkfs\b'
    r'|\bshutil\s*\.\s*rmtree\b|\bos\s*\.\s*rmdir\b'
    r'|(?<![-\w.])git\s+(?:reset|checkout|clean|revert|stash)(?![-\w./\\])'
    r'|(?<![-\w.])(?:npm|pnpm|yarn|pip|pip3|uv|poetry|conda)\s+(?:install|add|remove|uninstall)(?![-\w./\\])'
    r'|\.sqlite3?\b',
    re.I)

_OS_UNLINK_CALL = re.compile(r'\bos\s*\.\s*(?:remove|unlink)\s*\(([^)\n]*)\)', re.I)
_SIMPLE_DOC_LITERAL = re.compile(r'''^(['"])([A-Za-z0-9_.\-]+\.[A-Za-z0-9]+)\1$''')


def _has_unsafe_os_unlink(command: str, sandbox: PathSandbox | None) -> bool:
    """Block ``os.remove``/``os.unlink`` unless every call only cleans a brand-new scratch doc created in this command."""
    matches = list(_OS_UNLINK_CALL.finditer(command))
    if not matches:
        return False
    for match in matches:
        arg = match.group(1).strip()
        lit = _SIMPLE_DOC_LITERAL.match(arg)
        if lit is None:
            return True
        name = lit.group(2)
        if Path(name).suffix.lower() not in DOCUMENT_SUFFIXES:
            return True
        if name not in command[:match.start()]:
            return True
        if sandbox is None:
            return True
        try:
            resolved = sandbox.resolve(name)
            if not sandbox.contains_resolved(resolved) or resolved.exists():
                return True
        except (OSError, ValueError, RuntimeError):
            return True
    return False

_TOKEN_OR_OP = re.compile(r'''"[^"]*"|'[^']*'|>&[12]|>=|=>|[;&|]+|\r?\n|>>|>|[^\s;&|>"']+''')
_PS_HERESTRING_BODY_RE = re.compile(r"@'[ \t]*\r?\n.*?\r?\n'@", re.S)
_POSIX_HEREDOC_BODY_RE = re.compile(
    r"(<<-?[ \t]*'([A-Za-z_][A-Za-z0-9_]*)'[^\n]*\r?\n)[\s\S]*?(\r?\n[ \t]*\2(?=\r?\n|$))"
)
_SHELL_EVAL_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:iex|invoke-expression|powershell(?:\.exe)?|pwsh(?:\.exe)?|cmd(?:\.exe)?|bash|sh|zsh|eval)(?![A-Za-z0-9_.-])",
    re.I,
)
_WRITE_SINKS = frozenset({'tee', 'out-file', 'set-content', 'add-content'})
_IGNORED_SINKS = frozenset({'/dev/null', 'nul', '/dev/stderr', '/dev/stdout', '&1', '&2'})


def _non_doc_write_target(command: str) -> str | None:
    """Detect shell redirections or file copies/edits that target non-document files."""
    scan = command
    if "@'" in scan:
        stripped = _PS_HERESTRING_BODY_RE.sub("''", scan)
        if stripped != scan and not _SHELL_EVAL_RE.search(stripped):
            scan = stripped
    if "<<" in scan:
        stripped = _POSIX_HEREDOC_BODY_RE.sub(r"\1\3", scan)
        if stripped != scan and not _SHELL_EVAL_RE.search(stripped):
            scan = stripped
    segments: list[list[str]] = [[]]
    for token in _TOKEN_OR_OP.findall(scan):
        if token in {';', '&', '&&', '|', '||', '\n', '\r\n'}:
            segments.append([])
        else:
            segments[-1].append(token)
    for tokens in segments:
        candidates: list[str] = []
        for idx, token in enumerate(tokens):
            if token in {'>', '>>'} and idx + 1 < len(tokens):
                candidates.append(tokens[idx + 1])
            elif token.startswith(('>>', '>')) and len(token) > 1 and not token.startswith(('>&', '>=')):
                target = token[2:] if token.startswith('>>') else token[1:]
                if target:
                    candidates.append(target)
        head = Path(tokens[0].strip('"\'').replace('\\', '/')).name.lower() if tokens else ''
        if head.endswith('.exe'):
            # Windows 上以完整可执行名出现的命令（curl.exe、cp.exe）按裸名归类。
            head = head[:-4]
        if head in _WRITE_SINKS:
            for item in tokens[1:]:
                if not item.startswith('-'):
                    candidates.append(item)
                    break
        elif head == 'sed' and any(t == '-i' or t.startswith('-i') for t in tokens[1:]):
            if len(tokens) > 2:
                candidates.append(tokens[-1])
        elif head in {'cp', 'mv', 'copy', 'move', 'copy-item', 'move-item'}:
            non_flags = [t for t in tokens[1:] if not t.startswith('-')]
            if len(non_flags) >= 2:
                candidates.append(non_flags[-1])
                if head in {'mv', 'move', 'move-item'}:
                    candidates.extend(non_flags[:-1])
            for index, option in enumerate(tokens[1:], 1):
                if option.lower() in {'-t', '--target-directory', '-destination'} and index + 1 < len(tokens):
                    candidates.append(tokens[index + 1])
                elif option.lower().startswith(('--target-directory=', '-destination:')):
                    candidates.append(option[option.index('=' if '=' in option else ':') + 1:])
                elif option.startswith('-t') and len(option) > 2:
                    candidates.append(option[2:])
        elif head in {'curl', 'wget', 'invoke-webrequest', 'iwr', 'invoke-restmethod', 'irm'}:
            # 下载器的落盘参数同样是写落地：curl 的 -o/--output、wget 的 -O/-o/
            # --output-document、Invoke-WebRequest 的 -OutFile。值可能空格分隔
            # （-o app.py）、等号连接（--output=app.py）或贴在短旗标上（-oapp.py）。
            # curl 的 -O 按远端名落盘，把 URL 也当候选交给后缀检查。
            for idx in range(1, len(tokens)):
                token = tokens[idx]
                lowered = token.lower()
                if lowered in {'-o', '--output', '--output-document', '-outfile'}:
                    if idx + 1 < len(tokens):
                        candidates.append(tokens[idx + 1])
                elif lowered.startswith(('--output=', '--output-document=', '-outfile=')):
                    value = token.split('=', 1)[1]
                    if value:
                        candidates.append(value)
                elif lowered.startswith('-outfile:'):
                    value = token.split(':', 1)[1]
                    if value:
                        candidates.append(value)
                elif token.startswith('-o') and len(token) > 2 and not token.startswith('--'):
                    candidates.append(token[2:])
        for raw in candidates:
            target = raw.strip('"\'')
            normalized = target.replace('\\', '/').lower()
            if not target or normalized in _IGNORED_SINKS or normalized.startswith('/dev/'):
                continue
            if Path(target).suffix.lower() not in DOCUMENT_SUFFIXES:
                return target
    return None


@dataclass
class TaskScope:
    """一轮文档任务的写入范围；`active` 为假时引擎完全不看它。"""

    active: bool
    reason: str = ''
    allow_suffixes: frozenset[str] = DOCUMENT_SUFFIXES
    allow_paths: tuple[Path, ...] = ()
    # 被范围契约拦下一次记一条，供回合结束时如实汇报（不改变判定结果）。
    blocked: dict[str, str] = field(default_factory=dict)
    unlocked: bool = False

    def unlock_for_session(self) -> None:
        """Unlock the document scope fence for the remainder of this turn/session."""
        self.unlocked = True
        self.active = False

    def check_write(self, path: Path) -> PermissionDecision | None:
        if not self.active:
            return None
        if self._allowed(path):
            return None
        reason = (f'本轮是文档任务，只产出文档、表格、演示稿、数据与配图；'
                  f'{path.name or path} 不是文档类文件，写入它会改动项目本体，超出本轮任务范围')
        self.note('write', str(path))
        return PermissionDecision('ask', reason, 'task_scope')

    def check_run(self, command: str, sandbox: PathSandbox | None = None) -> PermissionDecision | None:
        if not self.active:
            return None
        non_doc = _non_doc_write_target(command)
        if non_doc is not None and sandbox is not None and self.allow_paths:
            try:
                from ..tool.ctx import resolve_path
                resolved = Path(sandbox.resolve(resolve_path(non_doc)))
                if self._allowed(resolved):
                    non_doc = None
            except (OSError, ValueError, RuntimeError):
                pass
        if (
            not _STATE_CHANGING.search(command)
            and not _has_unsafe_os_unlink(command, sandbox)
            and non_doc is None
        ):
            return None
        reason = ('本轮是文档任务，该命令会改变项目状态（迁移、启动服务、清库、删改文件或安装依赖），'
                  '超出本轮任务范围；需要真实运行结果时如实说明并留占位，不为了补证据去执行')
        self.note('run', command.strip()[:160])
        return PermissionDecision('ask', reason, 'task_scope')

    def allow_from_text(self, text: str, cwd: str | Path) -> tuple[Path, ...]:
        """Merge explicitly requested structured data outputs (e.g. from steering) into allow_paths."""
        extra = _explicit_data_outputs(text, cwd)
        if not extra:
            return ()
        existing = set(self.allow_paths)
        added = tuple(path for path in extra if path not in existing)
        if added:
            self.allow_paths = (*self.allow_paths, *added)
        return added

    def note(self, tool: str, detail: str) -> None:
        self.blocked.setdefault(f'{tool}:{detail}', detail)

    def _allowed(self, path: Path) -> bool:
        if any(path == allowed for allowed in self.allow_paths):
            return True
        return path.suffix.lower() in self.allow_suffixes

    def reminder(self) -> str:
        """本轮下发给模型的范围说明；不重复系统规则，只讲这次任务的边界。"""
        return (
            '【本轮任务范围】\n'
            '这次要的是一份文档成品。允许写出文档、表格、演示稿、数据与配图'
            '（.docx/.md/.pptx/.xlsx/.csv/.pdf/图片）；除此之外不新建、不修改、不删除项目里的源码、'
            '配置、数据库和目录结构。\n'
            '如需用 Python 核算数据或生成 .xlsx/.docx/.pptx/.pdf，直接通过 run 使用内联命令或标准输入'
            '（如 python - 配合 PowerShell @\'...\'@）在内存中执行，不要在工作区新建临时 .py 脚本文件。\n'
            '文档里缺截图、终端输出或运行结果时，不为了"把证据做出来"去执行迁移、启动服务、清库或删文件；'
            '只用已经存在的真实材料，确实没有就留占位符【待补：需要什么、怎么补】并在回复里说明。\n'
            '确实需要写脚本、转换或运行项目时，先说明用途和影响再调用；程序会把它作为范围外操作单独请用户确认，'
            '不要改用别的工具绕开。'
        )


def _is_protected_data_target(resolved: Path, root: Path) -> bool:
    name = resolved.name.lower()
    if name in _PROTECTED_DATA_NAMES:
        return True
    if name in _ROOT_PROTECTED_DATA_NAMES:
        if resolved.parent == root:
            return True
        try:
            rel_parents = resolved.relative_to(root).parts[:-1]
        except ValueError:
            return True
        if any(part.lower() in _CONFIG_DIR_NAMES for part in rel_parents):
            return True
    return False


def _explicit_data_outputs(goal: str, cwd: str | Path) -> tuple[Path, ...]:
    """Allow explicitly requested non-config data deliverables (e.g. `生成 index.json` or list items) inside cwd."""
    root = Path(cwd).resolve()
    allowed: list[Path] = []
    seen: set[Path] = set()

    def _try_add(raw_path: str) -> None:
        raw = raw_path.strip('`\'\"')
        try:
            resolved = (root / raw).resolve()
        except (OSError, ValueError, RuntimeError):
            return
        if not resolved.is_relative_to(root) or '.codepulse' in resolved.parts:
            return
        if _is_protected_data_target(resolved, root):
            return
        if resolved not in seen:
            seen.add(resolved)
            allowed.append(resolved)

    # 1. Inline output clauses (e.g. "生成 outputs/summary.json").
    for m in _EXPLICIT_DATA_OUT.finditer(goal):
        if _NEGATED_DATA_OUT.search(goal[max(0, m.start() - 12):m.start()]):
            continue
        span = m.group()
        for pm in _STRUCTURED_DATA_PATH.finditer(span):
            before = span[max(0, pm.start() - 16):pm.start()].rstrip('`\'\" ')
            after = span[pm.end():pm.end() + 16].lstrip('`\'\" ')
            if _READ_OR_KEEP_PREFIX.search(before) or _KEEP_SUFFIX.search(after):
                continue
            _try_add(pm.group(1))

    # 2. Path-first modification/update clauses (e.g. "outputs/department_stats.json 中必须新增字段...").
    for m in _PATH_FOLLOWED_BY_WRITE.finditer(goal):
        before = goal[max(0, m.start() - 16):m.start()].rstrip('`\'\" ')
        if _READ_OR_KEEP_PREFIX.search(before):
            continue
        between = m.group()[len(m.group(1)):]
        if _NEGATED_DATA_OUT.search(between) or _KEEP_SUFFIX.search(between.lstrip('`\'\" ')):
            continue
        _try_add(m.group(1))

    # 3. Multiline numbered/bulleted deliverable lists (e.g. "完成以下 4 个文件：\n2. outputs/department_stats.json").
    prior_output_context = False
    for line in goal.splitlines():
        list_match = _LIST_LINE.match(line)
        if list_match:
            body = list_match.group(1)
            if prior_output_context or _OUTPUT_CONTEXT.search(body):
                for pm in _STRUCTURED_DATA_PATH.finditer(body):
                    before = body[max(0, pm.start() - 16):pm.start()].rstrip('`\'\" ')
                    after = body[pm.end():pm.end() + 16].lstrip('`\'\" ')
                    if _READ_OR_KEEP_PREFIX.search(before) or _KEEP_SUFFIX.search(after):
                        continue
                    _try_add(pm.group(1))
        else:
            stripped = line.strip()
            if stripped:
                prior_output_context = bool(_OUTPUT_CONTEXT.search(stripped))

    return tuple(allowed)


def infer_scope(text: str, cwd: str | Path) -> TaskScope | None:
    """从用户这一轮的原话推断是否属于文档任务。

    只读文本本身：历史、工具结果和环境快照都不参与，避免上一轮的项目语境把
    这一轮的文档任务误判成开发任务，反之亦然。识别不出时返回 None（不设围栏）。
    可通过环境变量 ``CODEPULSE_TASK_SCOPE=0`` 显式关闭自动推断。
    """
    raw_flag = os.environ.get(TASK_SCOPE_ENV, "").strip().lower()
    if raw_flag in {"0", "false", "off", "no"}:
        return None
    goal = (text or '').strip()
    if not goal or not _DOCUMENT_TASK.search(goal) or _CODE_TASK.search(goal):
        return None
    return TaskScope(active=True, reason='本轮交付物是文档', allow_paths=_explicit_data_outputs(goal, cwd))


def scope_for_turn(text: str, cwd: str | Path) -> TaskScope | None:
    """供 Agent 每轮调用；保留函数名以便后续接入显式范围声明。"""
    return infer_scope(text, cwd)


def gate(scope: TaskScope | None, tool: str, args: dict[str, Any], sandbox: PathSandbox) -> PermissionDecision | None:
    """范围契约的唯一判定入口：写工具看落盘路径，run 看命令内容。"""
    if scope is None or not scope.active:
        return None
    if tool in {'write', 'edit', 'generate_image', 'generate_video'}:
        raw = args.get('path')
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            from ..tool.ctx import resolve_path
            return scope.check_write(Path(sandbox.resolve(resolve_path(raw))))
        except (OSError, ValueError, RuntimeError):
            return None
    if tool == 'run':
        command = args.get('command')
        if isinstance(command, str):
            return scope.check_run(command, sandbox)
    return None
