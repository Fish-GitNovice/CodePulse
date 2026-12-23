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

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import PermissionDecision
from .sandbox import PathSandbox

# 交付物是"文档"的任务：报告、作业、论文、填报……命中这些词才可能激活范围契约。
_DOCUMENT_TASK = re.compile(
    r'报告|论文|作业|文档|简历|开题|答辩|读书笔记|周报|日报|实习|实验|实训|'
    r'课程设计|填报|表格填写|演示文稿|ppt\b|docx?\b|word\s*文档',
    re.I)

# 同时要求改代码/工程或构建软件产物的任务不是文档任务：范围契约不激活，避免挡住正常开发。
_CODE_TASK = re.compile(
    r'修复|调试|重构|实现|开发|编码|编译|写代码|改代码|单元测试|集成测试|测试|修改|更新|'
    r'部署|打包|接口实现|报错|网页|前端|后端|页面|网站|应用|管理系统|生成器|小程序|插件|导出功能|脚本|程序|'
    r'config\.ya?ml|schema\.json|\b(?:bug|fix|refactor|pytest)\b',
    re.I)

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
    r'|\bshutil\s*\.\s*rmtree\b|\bos\s*\.\s*(?:remove|unlink|rmdir)\b'
    r'|(?<![-\w.])git\s+(?:reset|checkout|clean|revert|stash)(?![-\w./\\])'
    r'|(?<![-\w.])(?:npm|pnpm|yarn|pip|pip3|uv|poetry|conda)\s+(?:install|add|remove|uninstall)(?![-\w./\\])'
    r'|\.sqlite3?\b',
    re.I)

_TOKEN_OR_OP = re.compile(r'''"[^"]*"|'[^']*'|>&[12]|[;&|]+|\r?\n|>>|>|[^\s;&|>"']+''')
_WRITE_SINKS = frozenset({'tee', 'out-file', 'set-content', 'add-content'})
_IGNORED_SINKS = frozenset({'/dev/null', 'nul', '/dev/stderr', '/dev/stdout', '&1', '&2'})


def _non_doc_write_target(command: str) -> str | None:
    """Detect shell redirections or file copies/edits that target non-document files."""
    segments: list[list[str]] = [[]]
    for token in _TOKEN_OR_OP.findall(command):
        if token in {';', '&', '&&', '|', '||', '\n', '\r\n'}:
            segments.append([])
        else:
            segments[-1].append(token)
    for tokens in segments:
        candidates: list[str] = []
        for idx, token in enumerate(tokens):
            if token in {'>', '>>'} and idx + 1 < len(tokens):
                candidates.append(tokens[idx + 1])
            elif token.startswith(('>>', '>')) and len(token) > 1 and not token.startswith('>&'):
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

    def check_write(self, path: Path) -> PermissionDecision | None:
        if not self.active:
            return None
        if self._allowed(path):
            return None
        reason = (f'本轮是文档任务，只产出文档、表格、演示稿、数据与配图；'
                  f'{path.name or path} 不是文档类文件，写入它会改动项目本体，超出本轮任务范围')
        self.note('write', str(path))
        return PermissionDecision('ask', reason, 'task_scope')

    def check_run(self, command: str) -> PermissionDecision | None:
        if not self.active:
            return None
        if not _STATE_CHANGING.search(command) and _non_doc_write_target(command) is None:
            return None
        reason = ('本轮是文档任务，该命令会改变项目状态（迁移、启动服务、清库、删改文件或安装依赖），'
                  '超出本轮任务范围；需要真实运行结果时如实说明并留占位，不为了补证据去执行')
        self.note('run', command.strip()[:160])
        return PermissionDecision('ask', reason, 'task_scope')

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
            '文档里缺截图、终端输出或运行结果时，不为了"把证据做出来"去执行迁移、启动服务、清库或删文件；'
            '只用已经存在的真实材料，确实没有就留占位符【待补：需要什么、怎么补】并在回复里说明。\n'
            '确实需要写脚本、转换或运行项目时，先说明用途和影响再调用；程序会把它作为范围外操作单独请用户确认，'
            '不要改用别的工具绕开。'
        )


def infer_scope(text: str, cwd: str | Path) -> TaskScope | None:
    """从用户这一轮的原话推断是否属于文档任务。

    只读文本本身：历史、工具结果和环境快照都不参与，避免上一轮的项目语境把
    这一轮的文档任务误判成开发任务，反之亦然。识别不出时返回 None（不设围栏）。
    """
    goal = (text or '').strip()
    if not goal or not _DOCUMENT_TASK.search(goal) or _CODE_TASK.search(goal):
        return None
    return TaskScope(active=True, reason='本轮交付物是文档')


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
            return scope.check_run(command)
    return None
