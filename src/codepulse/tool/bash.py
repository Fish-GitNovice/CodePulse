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
import signal
import subprocess
from typing import Any

from .base import (
    DEFAULT_BASH_TIMEOUT,
    MAX_BASH_TIMEOUT,
    BaseTool,
    Result,
    schema,
    truncate,
)
from .ctx import cwd_from_ctx
from ..hook.executor import _spawn_protected
from ..shell_runtime import SHELL_NAMES, native_shell, shell_argv

OUTPUT_LIMIT = 30000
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


def _decode(buffer: bytearray) -> str:
    # Python subprocess 常见为 UTF-8，cmd 内置命令可能使用 OEM 编码。
    raw = bytes(buffer)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("oem" if os.name == "nt" else locale.getpreferredencoding(False), errors="replace")


class Bash(BaseTool):
    name = "run"
    description = (
        "由 Agent 在当前工作目录直接执行命令，无需用户复制到终端。"
        "默认 Windows 使用 cmd，其他系统使用 sh；可用 shell 参数选择 powershell、pwsh、cmd、sh 或 bash（须已安装）。"
        "PowerShell 脚本直接填写 command 并设置 shell=powershell，无需再嵌套 powershell -Command 或手动转义外层引号。"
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
    requires_permission = True

    # 单条命令的默认预算与硬上限（秒）；实例可用构造参数或环境变量覆盖。
    default_timeout = DEFAULT_BASH_TIMEOUT
    max_timeout = MAX_BASH_TIMEOUT

    def __init__(self, cwd, sandbox=None, timeout: float | None = None) -> None:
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
        limit = self._limit(args.get("timeout"))
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        # ctx cwd（Worktree 副本）优先：命令在哪个目录里跑是显式声明的，不依赖进程 cwd。
        work_dir = cwd_from_ctx() or str(self.cwd)
        shell = args.get("shell") or native_shell()
        try:
            shell, argv = shell_argv(args["command"], shell)
        except FileNotFoundError as exc:
            return Result(json.dumps({"error": str(exc), "shell": shell, "cwd": work_dir}, ensure_ascii=False), True, "shell_unavailable")
        # _spawn_protected：超时/取消落在进程创建窗口内时同样回收进程树，
        # 否则下方针对 proc 的清理逻辑根本拿不到句柄。
        process_options = dict(cwd=work_dir, stdin=asyncio.subprocess.DEVNULL,
                               stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **options)
        # cmd needs CPython's shell command-line construction. Passing /c source
        # as an argv element applies CRT escaping and corrupts nested quotes.
        spawn = (asyncio.create_subprocess_shell(args["command"], executable=argv[0], **process_options)
                 if shell == "cmd" else asyncio.create_subprocess_exec(*argv, **process_options))
        try:
            proc = await _spawn_protected(spawn)
        except OSError as exc:
            return Result(json.dumps({"error": f"无法启动命令进程：{exc}", "shell": shell, "cwd": work_dir}, ensure_ascii=False), True, "shell_start_error")

        # 缓冲区与截断标记放在协程外：超时会取消 capture，已读到的部分尽量留下，
        # 让"测试跑到一半超时"也能带回失败输出（Windows 管道下为尽力而为）。
        out_buffer, err_buffer = bytearray(), bytearray()
        clipped = {"out": False, "err": False}

        async def capture(stream, sink: bytearray, key: str) -> None:
            while data := await stream.read(8192):
                available = max(0, OUTPUT_LIMIT - len(sink))
                sink.extend(data[:available])
                clipped[key] = clipped[key] or len(data) > available

        stdout_task = asyncio.create_task(capture(proc.stdout, out_buffer, "out"))
        stderr_task = asyncio.create_task(capture(proc.stderr, err_buffer, "err"))

        async def finish() -> int:
            await asyncio.gather(stdout_task, stderr_task)
            return await proc.wait()

        timed_out = False
        try:
            exit_code = await asyncio.wait_for(finish(), limit)
        except TimeoutError:
            timed_out = True
            await self._terminate(proc, stdout_task, stderr_task)
            exit_code = proc.returncode if proc.returncode is not None else -1
        except asyncio.CancelledError:
            # 上层取消（用户中断 / Registry 兜底超时）同样必须终止 shell 及其子进程。
            await self._terminate(proc, stdout_task, stderr_task)
            raise

        # 总输出上限分配给两个流，字段仍是完整的 JSON 结构。
        stdout = truncate(_decode(out_buffer) + ("\n[truncated]" if clipped["out"] else ""), OUTPUT_LIMIT // 2)
        stderr = truncate(_decode(err_buffer) + ("\n[truncated]" if clipped["err"] else ""), OUTPUT_LIMIT // 2)
        if timed_out:
            payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                       "timed_out": True, "timeout_seconds": limit}
            return Result(
                json.dumps(payload, ensure_ascii=False)
                + f"\n命令超过 {limit:g} 秒未结束，已终止；需要更长时间请用 timeout 参数申请（上限 {int(self.max_timeout)} 秒）。",
                True,
                "timeout",
            )
        payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir}
        return Result(json.dumps(payload, ensure_ascii=False), exit_code != 0, "ok" if exit_code == 0 else "nonzero_exit")

    async def _terminate(self, proc, stdout_task: asyncio.Task, stderr_task: asyncio.Task) -> None:
        """终止 shell 及其子进程，而非只停止等待。"""
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            await killer.wait()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
