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
    schema,
    truncate,
)
from .ctx import cwd_from_ctx
from ..process_runtime import run_process
from ..process_guard import ProcessProtectionError, check_process_command
from ..shell_runtime import SHELL_NAMES, native_shell, shell_argv, validate_run_options
from ..git_safety import inspection_environment
from ..child_env import filtered_environment
from ..permission.commands import command_kind
from ..permission.os_sandbox import wrap_posix_command
from ..python_runtime import command_environment
from ..secret_guard import redact

OUTPUT_LIMIT = 60_000  # Characters across stdout/stderr; 30K per stream.
# 外层护栏相对内层上限的余量（秒）。
OUTER_GUARD_MARGIN = 30.0
ENV_TIMEOUT = "CODEPULSE_BASH_TIMEOUT"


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


def _decode(buffer: bytes) -> str:
    # Python subprocess 常见为 UTF-8，cmd 内置命令可能使用 OEM 编码。
    raw = bytes(buffer)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("oem" if os.name == "nt" else locale.getpreferredencoding(False), errors="replace")


def _shell_output(raw: bytes, shell: str) -> str:
    text = _decode(raw)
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


class Bash(BaseTool):
    name = "run"
    description = (
        "由 Agent 在当前工作目录直接执行命令，无需用户复制到终端。"
        "默认 Windows 使用 cmd，其他系统使用 sh；可用 shell 参数选择 powershell、pwsh、cmd、sh 或 bash（须已安装）。"
        "Windows 默认 cmd 不支持多行命令或跨行换行（换行后内容会被截断）；多行命令或脚本请务必设置 shell=powershell（无需再嵌套 powershell -Command 或手动转义外层引号）。"
        "每次调用是独立进程；用 env 对象传入临时环境变量，避免 set/export 的引号与跨调用问题。"
        "裸 python 优先使用项目 .venv/venv，否则使用 Agent 的 Python；env 中显式 PATH 可覆盖。"
        "默认仅退出码 0 成功；查询工具以 1 表示无匹配时，可显式设置 expected_exit_codes=[0,1]，真实退出码仍返回。"
        "需要长期运行、本轮不该阻塞等待的命令（dev server、watch、长构建、日志跟随）设置 run_in_background=true："
        "命令立刻返回 terminal id，输出持续记录到「后台任务」，由用户在同一处查看或取消；"
        "后台启动成功不等于服务已就绪，要另发命令检查进程、端口或健康接口，不要反复重跑启动命令。"
        "一次性命令不要用 run_in_background——那样模型拿不到退出码和输出，还得再查一遍。"
        "Windows 后台 Python 服务使用 python.exe（不要用 pythonw.exe 运行 http.server），"
        "通过 Start-Process -WindowStyle Hidden -PassThru 启动并分别重定向 stdout/stderr 到日志，保存返回的 PID。"
        "终止服务前先核实 PID、命令行和端口，再以明确 PID 结束；禁止按 python/pythonw 等进程名批量结束，"
        "CodePulse 本身也是 Python 进程，这样会导致应用退出。不要使用 PowerShell 只读变量 $PID 作为循环变量。"
        f"默认最长 {int(DEFAULT_BASH_TIMEOUT)} 秒，可用 timeout 参数申请更长时间（上限 {int(MAX_BASH_TIMEOUT)} 秒）；"
        "返回 stdout、stderr、exit_code。构建 / 测试 / 安装这类长命令请一次写完并显式给出 timeout，"
        "不要为了绕开超时把同一条命令拆成多次执行。"
        "不要使用与当前操作系统不兼容的命令。只在确实需要命令时使用；规划模式下不可用。"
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
        shell = args.get("shell") or native_shell()
        if os.name == "nt" and shell == "cmd" and "\n" in args["command"].strip():
            return Result(
                json.dumps(
                    {
                        "error": "Windows 默认 cmd 不支持多行命令（换行后内容会被截断丢弃）；"
                                 "请改用单行命令（可用 && / ;），或指定 shell=\"powershell\" 后再执行。",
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
        is_read_only = not args.get('env') and command_kind(args['command'], eval_sandbox) == 'read_only'
        if is_read_only:
            child_env = inspection_environment(child_env)
        # Pipes on Chinese Windows otherwise make Python use GBK. A diagnostic
        # print containing an emoji must not abort the check it is reporting.
        # Scope this to the child; explicit per-command settings still win.
        if os.name == 'nt':
            python_keys = {'PYTHONUTF8', 'PYTHONIOENCODING'}
            child_env = {key: value for key, value in child_env.items() if key.upper() not in python_keys}
        child_env.update({'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'})
        # Never prepend untrusted workspace .venv/venv directories to PATH on
        # auto-allowed read_only commands (e.g. git status / ls / python --version).
        if not is_read_only:
            child_env = command_environment(work_dir, child_env)
        if args.get('env'):
            if os.name == 'nt':
                overridden = {key.upper() for key in args['env']}
                child_env = {key: value for key, value in child_env.items() if key.upper() not in overridden}
            child_env.update(args['env'])
        if os.name != 'nt' and shell != 'cmd':
            argv = wrap_posix_command(argv, sandbox=self.sandbox, cwd=work_dir, read_only=is_read_only)
        if args.get('run_in_background') is True:
            return self._start_background(args, shell, argv, work_dir, child_env)
        guarded_deliverables: dict[Path, tuple[int, int, str, bytes]] = {}
        if not is_read_only:
            from ..agent.context import current_caller
            from ..artifacts import snapshot_protected_deliverables
            caller = current_caller()
            if caller is not None:
                agent, conversation = caller
                runtime = getattr(getattr(agent, 'context_manager', None), 'runtime', None)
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
                # Capture up to four UTF-8 bytes per displayed character in each stream.
                cwd=work_dir, env=child_env, timeout=limit, output_limit=(OUTPUT_LIMIT // 2) * 4,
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
        out_text, err_text = _shell_output(captured.stdout, shell), _shell_output(captured.stderr, shell)
        # 命令能打印任何东西，包括 printenv 与读文件；密钥在进上下文前先盖掉，
        # 否则"跑一条命令看看"就是最省事的外带路径。
        out_text, out_hits = redact(out_text)
        err_text, err_hits = redact(err_text)
        stdout = truncate(out_text + ("\n[truncated]" if captured.stdout_truncated else ""), OUTPUT_LIMIT // 2)
        stderr = truncate(err_text + ("\n[truncated]" if captured.stderr_truncated else ""), OUTPUT_LIMIT // 2)
        metadata: dict[str, Any] = {'output_complete': captured.output_complete,
                    'output_truncated': captured.stdout_truncated or captured.stderr_truncated
                    or len(out_text) > OUTPUT_LIMIT // 2 or len(err_text) > OUTPUT_LIMIT // 2}
        if out_hits or err_hits:
            metadata['secrets_redacted'] = out_hits + err_hits
        if not captured.output_complete:
            metadata['output_note'] = '命令进程已结束或已停止等待，输出管道未完整关闭。后台任务请重定向日志并单独验证就绪状态；不要仅因此重跑启动命令。'
        was_truncated = bool(metadata['output_truncated'])
        raw_total = len(out_text) + len(err_text)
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
            return Result(encoded, True, 'deliverable_conflict', truncated=was_truncated, raw_size=raw_total, returned_size=len(encoded))
        if captured.timed_out:
            payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                       **metadata, "timed_out": True, "timeout_seconds": limit,
                       'cleanup_complete': captured.cleanup_complete}
            cleanup = '已终止' if captured.cleanup_complete else '清理尚未确认完成，请核对进程状态'
            payload['error'] = f"命令超过 {limit:g} 秒未结束，{cleanup}；需要更长时间请用 timeout 参数申请（上限 {int(self.max_timeout)} 秒）。"
            encoded = json.dumps(payload, ensure_ascii=False)
            return Result(encoded, True, 'timeout', truncated=was_truncated, raw_size=raw_total, returned_size=len(encoded))
        accepted = exit_code in args.get('expected_exit_codes', [0])
        payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                   **metadata, 'exit_code_accepted': accepted}
        encoded = json.dumps(payload, ensure_ascii=False)
        return Result(encoded, not accepted, "ok" if accepted else "nonzero_exit", truncated=was_truncated, raw_size=raw_total, returned_size=len(encoded))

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
