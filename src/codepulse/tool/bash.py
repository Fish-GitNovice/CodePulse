"""系统 shell 命令：Windows 为 cmd，POSIX 为 sh；有界输出与进程清理。

超时是**两层**的，职责不同：

* 内层（本文件）按命令自己的预算计时（默认 ``DEFAULT_BASH_TIMEOUT``，可用
  ``timeout`` 参数或 ``CODEPULSE_BASH_TIMEOUT`` 调整）。它先触发，并**尽力带回已经
  捕获到的 stdout / stderr**——跑测试超时最有价值的就是那段部分输出。注意这是
  尽力而为：Windows 管道的分块读取可能把小段输出攒到缓冲满才交付。
* 外层（``Registry.execute``）用 ``self.timeout`` 做兜底护栏，只防"连进程都没起来"
  这类极端情况，所以刻意比内层上限多留一点余量。

放宽默认值不是"让命令跑更久"，而是**少拆命令**：一条 3 分钟的命令跑一次，
远好过被切成 6 次重跑、每次都要一整轮模型往返。
"""
from __future__ import annotations

import asyncio
import json
import locale
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from ..permission.sandbox import PathSandbox

from .base import (
    DEFAULT_BASH_TIMEOUT,
    MAX_BASH_TIMEOUT,
    BaseTool,
    Result,
    archive_redacted_text,
    schema,
)
from .ctx import cwd_from_ctx
from ..process_runtime import run_process
from ..process_guard import ProcessProtectionError, check_process_command
from ..shell_runtime import SHELL_NAMES, native_shell, shell_argv, validate_run_options
from ..git_safety import _filter_overrides, _non_interactive_environment, git_executable, inspection_environment
from ..child_env import filtered_environment
from ..permission.commands import command_kind
from ..permission.os_sandbox import wrap_posix_command
from ..python_runtime import command_environment
from ..secret_guard import redact

OUTPUT_LIMIT = 60_000  # Characters across stdout/stderr; 30K per stream.
ARCHIVE_STREAM_BYTES = 4 * 1024 * 1024  # Per stream, and only for an active session.
# 外层护栏相对内层上限的余量（秒）。
OUTER_GUARD_MARGIN = 30.0
ENV_TIMEOUT = "CODEPULSE_BASH_TIMEOUT"


def _prepare_stream(raw: bytes, shell: str, clipped: bool) -> tuple[str, int]:
    return redact(_shell_output(raw, shell, truncated=clipped))


def _archive_output(stdout: str, stderr: str, exit_code: int, shell: str, complete: bool) -> str:
    return archive_redacted_text(json.dumps({
        "stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell,
        "output_complete": complete, "output_truncated": not complete,
    }, ensure_ascii=False))


def _git_inspection_dirs(command: str, work_dir: str) -> list[str]:
    from ..permission.commands import _strict_tokens, command_parts

    base = Path(work_dir)
    dirs: list[str] = []
    seen: set[str] = set()
    parts = command_parts(command)
    for part in parts or [command]:
        words = _strict_tokens(part)
        if not words or words[0].lower() != "git":
            continue
        if len(words) > 2 and words[1] == "-C" and not words[2].startswith("-"):
            target = Path(words[2]).expanduser()
            resolved = str((target if target.is_absolute() else base / target).resolve(strict=False))
        else:
            resolved = str(base.resolve(strict=False))
        key = os.path.normcase(resolved)
        if key not in seen:
            seen.add(key)
            dirs.append(resolved)
    return dirs or [work_dir]


def _inspection_environment_for_dirs(base: dict[str, str], dirs: list[str]) -> dict[str, str]:
    if len(dirs) == 1:
        return inspection_environment(base, work_dir=dirs[0])
    git_exe = git_executable(base.get("PATH"))
    probe_env = _non_interactive_environment(base)
    env = inspection_environment(base)
    count = int(env["GIT_CONFIG_COUNT"])
    existing = {
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(count)
    }
    for directory in dirs:
        for key, value in _filter_overrides(directory, probe_env, git_exe):
            if (key, value) not in existing:
                existing.add((key, value))
                env[f"GIT_CONFIG_KEY_{count}"] = key
                env[f"GIT_CONFIG_VALUE_{count}"] = value
                count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env


def _env_timeout() -> float | None:
    """读取 CODEPULSE_BASH_TIMEOUT；非法值静默忽略，不因为一个环境变量起不来。"""
    raw = os.environ.get(ENV_TIMEOUT, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _decode(buffer: bytes, *, truncated: bool = False) -> str:
    # Python subprocess 常见为 UTF-8，cmd 内置命令可能使用 OEM 编码；
    # 混合输出时按行回退，避免整段退化成 OEM 导致 UTF-8 中文乱码。
    raw = bytes(buffer)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.end == len(raw) and exc.reason == "unexpected end of data":
            return raw[:exc.start].decode("utf-8")
    fallback = "oem" if os.name == "nt" else locale.getpreferredencoding(False)
    lines = raw.splitlines(keepends=True)
    out: list[str] = []
    for idx, line in enumerate(lines):
        try:
            out.append(line.decode("utf-8"))
        except UnicodeDecodeError as exc:
            if truncated and idx == len(lines) - 1 and exc.end == len(line) and exc.reason == "unexpected end of data":
                out.append(line[:exc.start].decode("utf-8"))
            else:
                out.append(line.decode(fallback, errors="replace"))
    return "".join(out)


def _shell_output(raw: bytes, shell: str, *, truncated: bool = False) -> str:
    text = _decode(raw, truncated=truncated)
    # Windows PowerShell sends encoded-command errors as CLIXML despite text
    # output mode. Preserve diagnostics but omit progress serialization noise.
    marker = '#< CLIXML'
    if shell not in {'powershell', 'pwsh'} or marker not in text:
        return text
    prefix, xml = text.split(marker, 1)
    if '<!DOCTYPE' in xml.upper() or '<!ENTITY' in xml.upper():
        return text
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError:
        return text  # Truncated or mixed output must remain inspectable.
    lines = []
    for node in root:
        if node.tag.rsplit('}', 1)[-1] == 'S' and node.attrib.get('S', '').lower() != 'progress':
            lines.append(re.sub(r'_x([0-9A-Fa-f]{4})_', lambda match: chr(int(match[1], 16)), node.text or ''))
    return prefix + ''.join(lines) if lines else text


def _bound_stream(text: str, limit: int, already_truncated: bool = False) -> str:
    """Keep head + tail so trailing test/build errors survive truncation."""
    if len(text) <= limit:
        return text + ("\n[truncated]" if already_truncated else "")
    marker = f"\n[…中间已省略（原 {len(text):,} 字符，共保留首尾）…]\n"
    usable = max(64, limit - len(marker))
    head = usable // 5
    tail = usable - head
    clipped = text[:head].rstrip() + marker + text[-tail:].lstrip()
    return clipped + ("\n[truncated]" if already_truncated and "[truncated]" not in clipped else "")


class Bash(BaseTool):
    name = "run"
    description = (
        "在当前工作目录直接执行适配系统的命令，无需用户复制。"
        "规划模式不可用。"
        "Windows 默认 cmd，其他系统 sh。"
        "Windows 多行命令必须设 shell=powershell，cmd 会截断，不嵌套 powershell -Command。"
        "每次独立进程，临时变量用 env。"
        "裸 python 优先项目 .venv/venv，再用 Agent Python，env.PATH 可覆盖。"
        "默认仅退出码 0 成功，无匹配也算成功时可设 expected_exit_codes=[0,1]。"
        "返回 stdout、stderr、真实 exit_code。"
        "构建、测试、安装显式设 timeout，一次执行，不拆分绕过超时。"
        "仅需持续运行且不阻塞本轮时用 run_in_background=true，一次性命令不用。"
        "后台启动成功不等于服务已就绪，另查进程、端口或健康接口，勿重复启动。"
        "Windows 后台 Python 服务用 python.exe 而非 pythonw.exe，通过 Start-Process -WindowStyle Hidden "
        "-PassThru 启动，分别重定向 stdout/stderr 并保存 PID。"
        "停止前核对 PID、命令行和端口，仅结束目标 PID，禁止按进程名批量结束。"
        "勿用 PowerShell 只读变量 $PID 作循环变量。"
    )
    parameters = schema(
        ["command"],
        command="完整 shell 命令，支持管道与重定向",
        shell="可选，命令使用的解释器：cmd、powershell、pwsh、sh 或 bash；不填时使用系统默认",
        timeout=f"可选，本命令最长执行秒数（1-{int(MAX_BASH_TIMEOUT)}），默认 {int(DEFAULT_BASH_TIMEOUT)}；长命令显式给出",
    )
    # The executor accepts numeric seconds as well as the legacy string form.
    parameters['properties']['timeout']['type'] = ['string', 'number']
    parameters['properties']['shell']['enum'] = list(SHELL_NAMES)
    parameters['properties']['run_in_background'] = {
        'type': 'boolean',
        'description': '是否放到后台运行：立刻返回 terminal id，输出记录到「后台任务」面板；'
                       '仅用于不该阻塞本轮的长驻命令，一次性命令保持默认 false',
    }
    parameters['properties']['description'] = {
        'type': 'string',
        'description': '建议填写：用 6–16 字简短中文说明这条命令的目的（如「检查 index.html 结构」「运行单元测试」「启动开发服务器」），会直接显示在执行进度和后台任务标题中',
    }
    parameters['properties']['env'] = {
        'type': 'object', 'additionalProperties': {'type': 'string'},
        'description': '仅本次命令使用的环境变量，覆盖继承值；不会修改应用或系统环境',
    }
    parameters['properties']['expected_exit_codes'] = {
        'type': 'array', 'items': {'type': 'integer', 'minimum': -2147483648, 'maximum': 4294967295},
        'minItems': 1, 'maxItems': 32,
        'description': '明确可接受的退出码，默认 [0]；仅在已知查询命令的退出约定时调整',
    }
    requires_permission = True

    # 单条命令的默认预算与硬上限（秒）；实例可用构造参数或环境变量覆盖。
    default_timeout = DEFAULT_BASH_TIMEOUT
    max_timeout = MAX_BASH_TIMEOUT

    def __init__(self, cwd: str | Path, sandbox: PathSandbox | None = None, timeout: float | None = None) -> None:
        super().__init__(cwd, sandbox)
        override = timeout if timeout is not None else _env_timeout()
        if override is not None:
            self.default_timeout = max(1.0, min(float(override), self.max_timeout))
        # Registry.execute 拿这个属性做外层 wait_for 的上限。
        self.timeout = self.max_timeout + OUTER_GUARD_MARGIN

    async def execute(self, args: str | dict[str, Any]) -> Result:
        # 模型经常把数值参数写成 JSON number；BaseTool 的统一校验只收字符串，
        # 这里先把 timeout 归一化，免得一个类型问题白白浪费一轮往返。
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return await super().execute(args)
        if isinstance(args, dict):
            value = args.get("timeout")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                args = {**args, "timeout": str(value)}
        return await super().execute(args)

    def _limit(self, raw: Any) -> float:
        """本次调用的时间预算：参数优先，其次实例默认；越界收敛到上限。"""
        if raw is None or str(raw).strip() == "":
            return self.default_timeout
        try:
            value = float(str(raw).strip())
        except ValueError:
            raise ValueError("timeout 必须是秒数") from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError("timeout 必须为正的有限秒数")
        return min(value, self.max_timeout)

    async def _execute(self, args: dict[str, Any]) -> Result:
        validate_run_options(args)
        limit = self._limit(args.get("timeout"))
        # ctx cwd（Worktree 副本）优先：命令在哪个目录里跑是显式声明的，不依赖进程 cwd。
        work_dir = cwd_from_ctx() or str(self.cwd)
        if self.sandbox is not None and self.sandbox.root_only:
            boundary = self.sandbox.worktree_execution_error("run")
            if boundary or not self.sandbox.contains(work_dir):
                return Result(boundary or "当前工作目录超出隔离工作树", True, "worktree_boundary")
        shell = args.get("shell") or native_shell()
        if os.name == "nt" and shell == "cmd" and ("\n" in args["command"].strip() or "\r" in args["command"]):
            return Result(
                json.dumps(
                    {
                        "error": "Windows 默认 cmd 不支持多行命令（换行后内容会被截断丢弃）；"
                                 "请改用单行命令（可用 && 连接依赖步骤），或指定 shell=\"powershell\" 后再执行；"
                                 "若需执行多行 Python 代码，也可先 write 临时脚本再用 python 执行。",
                        "shell": shell,
                        "cwd": work_dir,
                    },
                    ensure_ascii=False,
                ),
                True,
                "multiline_cmd_unsupported",
            )
        try:
            shell, argv = shell_argv(args["command"], shell)
        except FileNotFoundError as exc:
            return Result(json.dumps({"error": str(exc), "shell": shell, "cwd": work_dir}, ensure_ascii=False), True, "shell_unavailable")
        # 凭据不外传：子进程拿到的是剔除密钥后的环境。显式 env 参数仍然
        # 可以把它加回来——那条路会显示在确认框里，且已经过了用户批准。
        child_env = filtered_environment()
        eval_sandbox = (
            self.sandbox if self.sandbox is not None and Path(work_dir).resolve(strict=False) == self.sandbox.root
            else PathSandbox(work_dir, extra_roots=tuple(self.sandbox.extra_roots) if self.sandbox is not None else ())
        )
        cmd_kind = None if args.get('env') else command_kind(args['command'], eval_sandbox)
        is_read_only = cmd_kind == 'read_only'
        is_project_task = cmd_kind == 'project_task'
        if is_read_only:
            try:
                if "git" in args["command"].casefold():
                    git_dirs = _git_inspection_dirs(args["command"], work_dir)
                    child_env = await asyncio.to_thread(_inspection_environment_for_dirs, child_env, git_dirs)
                else:
                    child_env = await asyncio.to_thread(inspection_environment, child_env)
            except OSError as exc:
                return Result(str(exc), True, "git_filter_error")
        # Pipes on Chinese Windows otherwise make Python use GBK. A diagnostic
        # print containing an emoji must not abort the check it is reporting.
        # Scope this to the child; explicit per-command settings still win.
        if os.name == 'nt':
            python_keys = {'PYTHONUTF8', 'PYTHONIOENCODING'}
            child_env = {key: value for key, value in child_env.items() if key.upper() not in python_keys}
        child_env.update({'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'})
        # Never prepend untrusted workspace .venv/venv directories to PATH on
        # auto-allowed read_only commands (e.g. git status / ls / python --version)
        # or untrusted project_task commands.
        from ..agent.context import current_caller
        caller = current_caller()
        caller_engine = getattr(caller[0], "permission_engine", None) if caller else None
        task_user_dir = getattr(getattr(caller_engine, "rules", None), "user_dir", None)
        allow_repo_venv = not is_read_only
        if is_project_task:
            from ..permission.task_trust import is_tasks_trusted
            allow_repo_venv = is_tasks_trusted(work_dir, task_user_dir)
        if allow_repo_venv:
            child_env = command_environment(work_dir, child_env)
        if args.get('env'):
            if os.name == 'nt':
                overridden = {key.upper() for key in args['env']}
                child_env = {key: value for key, value in child_env.items() if key.upper() not in overridden}
            child_env.update(args['env'])
        if os.name != 'nt':
            try:
                argv = wrap_posix_command(argv, sandbox=self.sandbox, cwd=work_dir, read_only=is_read_only)
            except PermissionError as exc:
                return Result(str(exc), True, "sandbox_unavailable")
        if args.get('run_in_background') is True:
            return self._start_background(args, shell, argv, work_dir, child_env)
        runtime = getattr(getattr(caller[0], "context_manager", None), "runtime", None) if caller else None
        can_archive = bool(getattr(runtime, "session_id", "")) and not getattr(runtime, "preview_only", False)
        guarded_deliverables: dict[Path, tuple[int, int, str, bytes]] = {}
        if not is_read_only:
            from ..artifacts import snapshot_protected_deliverables
            if caller is not None:
                agent, conversation = caller
                session_id = str(getattr(runtime, 'session_id', '') or '')
                if session_id:
                    fh = getattr(agent, 'file_history', None)
                    tracked_keys: set[str] = set()
                    if fh is not None and isinstance(getattr(fh, 'tracked', None), dict):
                        tracked_keys = {
                            os.path.normcase(str(k).replace('\\', '/').lstrip('/'))
                            for k in fh.tracked
                        }
                    guarded_deliverables = snapshot_protected_deliverables(
                        work_dir, session_id, conversation, current_session_tracked=tracked_keys
                    )
        try:
            captured = await run_process(
                command=args['command'] if shell == 'cmd' else None,
                argv=argv if shell != 'cmd' else None, executable=argv[0] if shell == 'cmd' else None,
                cwd=work_dir, env=child_env, timeout=limit,
                output_limit=ARCHIVE_STREAM_BYTES if can_archive else (OUTPUT_LIMIT // 2) * 4,
            )
        except ProcessProtectionError as exc:
            return Result(str(exc), True, 'process_protected')
        except OSError as exc:
            return Result(json.dumps({"error": f"无法启动命令进程：{exc}", "shell": shell, "cwd": work_dir}, ensure_ascii=False), True, "shell_start_error")
        except BaseException:
            if guarded_deliverables:
                from ..artifacts import restore_violated_deliverables
                restore_violated_deliverables(guarded_deliverables)
            raise
        violated_files: list[str] = []
        if guarded_deliverables:
            from ..artifacts import restore_violated_deliverables
            violated_files = restore_violated_deliverables(guarded_deliverables)
        exit_code = captured.exit_code if captured.exit_code is not None else -1
        # 总输出上限分配给两个流，字段仍是完整的 JSON 结构。
        # Decode and mask before either writing an archive or clipping a preview.
        async def prepare(data: bytes, clipped: bool) -> tuple[str, int]:
            if len(data) > OUTPUT_LIMIT // 2:
                return await asyncio.to_thread(_prepare_stream, data, shell, clipped)
            return _prepare_stream(data, shell, clipped)

        out_text, out_hits = await prepare(captured.stdout, captured.stdout_truncated)
        err_text, err_hits = await prepare(captured.stderr, captured.stderr_truncated)
        stdout = _bound_stream(out_text, OUTPUT_LIMIT // 2, captured.stdout_truncated)
        stderr = _bound_stream(err_text, OUTPUT_LIMIT // 2, captured.stderr_truncated)
        metadata: dict[str, Any] = {'output_complete': captured.output_complete,
                    'output_truncated': captured.stdout_truncated or captured.stderr_truncated
                    or len(out_text) > OUTPUT_LIMIT // 2 or len(err_text) > OUTPUT_LIMIT // 2}
        if out_hits or err_hits:
            metadata['secrets_redacted'] = out_hits + err_hits
        if not captured.output_complete:
            metadata['output_note'] = '命令进程已结束或已停止等待，输出管道未完整关闭。后台任务请重定向日志并单独验证就绪状态；不要仅因此重跑启动命令。'
        was_truncated = bool(metadata['output_truncated'])
        raw_total = len(out_text) + len(err_text)
        archive = ""
        if was_truncated and can_archive:
            complete = captured.output_complete and not (captured.stdout_truncated or captured.stderr_truncated)
            path = await asyncio.to_thread(_archive_output, out_text, err_text, exit_code, shell, complete)
            if path and complete:
                archive = metadata["archive_path"] = path
                metadata["how_to_read"] = "完整输出已归档；如需查看被省略部分，请用 read(path=archive_path, offset=..., limit=...) 分段读取。"
            elif path:
                metadata["partial_archive_path"] = path
                metadata["how_to_read"] = "部分输出已归档（命令输出未完整捕获）；如需查看可用 read(path=partial_archive_path, offset=..., limit=...)。"
            metadata["archive_complete"] = bool(archive)
        if violated_files:
            names = '、'.join(violated_files)
            payload = {
                "stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                **metadata,
                "restored_files": violated_files,
                "error": (
                    f"已自动恢复被命令覆盖或删除的已有成品文件：{names}。"
                    "这些文件属于其他会话且用户本轮未要求修改或替换它们，命令对它们的改动已被撤销。"
                    "请改用按当前任务主题命名的独立文件名（如 <topic>.html）或独立子目录（如 <topic>/index.html）重新生成。"
                ),
            }
            encoded = json.dumps(payload, ensure_ascii=False)
            return Result(encoded, True, 'deliverable_conflict', truncated=was_truncated, raw_size=raw_total,
                          returned_size=len(encoded), archive_path=archive)
        if captured.timed_out:
            payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                       **metadata, "timed_out": True, "timeout_seconds": limit,
                       'cleanup_complete': captured.cleanup_complete}
            cleanup = '已终止' if captured.cleanup_complete else '清理尚未确认完成，请核对进程状态'
            payload['error'] = f"命令超过 {limit:g} 秒未结束，{cleanup}；需要更长时间请用 timeout 参数申请（上限 {int(self.max_timeout)} 秒）。"
            encoded = json.dumps(payload, ensure_ascii=False)
            return Result(encoded, True, 'timeout', truncated=was_truncated, raw_size=raw_total,
                          returned_size=len(encoded), archive_path=archive)
        accepted = exit_code in args.get('expected_exit_codes', [0])
        payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                   **metadata, 'exit_code_accepted': accepted}
        encoded = json.dumps(payload, ensure_ascii=False)
        return Result(encoded, not accepted, "ok" if accepted else "nonzero_exit", truncated=was_truncated,
                      raw_size=raw_total, returned_size=len(encoded), archive_path=archive)

    def _start_background(self, args: dict[str, Any], shell: str, argv: list[str],
                          work_dir: str, child_env: dict[str, str]) -> Result:
        """把命令交给后台注册表，立刻返回 terminal id。

        后台任务不在本轮读取退出码，所以这里**不做超时**：它就是用来跑那些
        "等到超时也没意义"的长驻命令。真正的生命周期归 UI 的「后台任务」面板
        （取消 / 查看输出），或者在 App 退出时按会话统一终止。
        """
        from ..background import background_hub

        try:
            check_process_command(args['command'])
        except ProcessProtectionError as exc:
            return Result(str(exc), True, 'process_protected')
        description = str(args.get('description') or '').strip()[:120]
        try:
            view = background_hub().start(
                args['command'], cwd=work_dir,
                argv=None if shell == 'cmd' else argv,
                executable=argv[0] if shell == 'cmd' else None,
                env=child_env, description=description,
            )
        except OSError as exc:
            return Result(json.dumps({"error": f"无法启动后台命令：{exc}", "shell": shell, "cwd": work_dir},
                                     ensure_ascii=False), True, "shell_start_error")
        payload = {
            "background": True, "terminal_id": view.terminal_id, "shell": shell, "cwd": work_dir,
            "command": args['command'], "description": description,
            "message": (f"命令已在后台启动（terminal_id: {view.terminal_id}），输出会持续记录到「后台任务」面板。"
                        "后台启动成功不代表服务已就绪：需要确认时另发一条命令检查进程、端口或日志，"
                        "不要重复启动同一条命令；取消由用户在后台任务面板里操作。"),
        }
        return Result(json.dumps(payload, ensure_ascii=False), False, "background_started")
