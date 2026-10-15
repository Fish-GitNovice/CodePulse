"""系统 shell 命令：Windows 为 cmd，POSIX 为 sh；有界输出与进程清理。"""
from __future__ import annotations

import asyncio
import json
import locale
import os
import signal
import subprocess
from typing import Any

from .base import BaseTool, Result, schema, truncate
from .ctx import cwd_from_ctx
from ..hook.executor import _spawn_protected

OUTPUT_LIMIT = 30000


class Bash(BaseTool):
    name = "bash"
    description = "在当前工作目录执行系统 shell 命令。Windows 使用 cmd.exe，非 Windows 使用 /bin/sh。最长 30 秒；返回 stdout、stderr、exit_code。不要使用与当前操作系统不兼容的命令。只在确实需要命令时使用；规划模式下不可用。"
    parameters = schema(["command"], command="完整 shell 命令，支持管道与重定向")
    requires_permission = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        # ctx cwd（Worktree 副本）优先：命令在哪个目录里跑是显式声明的，不依赖进程 cwd。
        work_dir = cwd_from_ctx() or str(self.cwd)
        # _spawn_protected：超时/取消落在进程创建窗口内时同样回收进程树，
        # 否则下方针对 proc 的清理逻辑根本拿不到句柄。
        proc = await _spawn_protected(
            asyncio.create_subprocess_shell(
                args["command"], cwd=work_dir, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, **options,
            )
        )

        async def capture(stream) -> str:
            buffer = bytearray()
            clipped = False
            while data := await stream.read(8192):
                available = max(0, OUTPUT_LIMIT - len(buffer))
                buffer.extend(data[:available])
                clipped = clipped or len(data) > available
            # Python subprocess 常见为 UTF-8，cmd 内置命令可能使用 OEM 编码。
            try:
                text = buffer.decode("utf-8")
            except UnicodeDecodeError:
                text = buffer.decode("oem" if os.name == "nt" else locale.getpreferredencoding(False), errors="replace")
            return text + ("\n[truncated]" if clipped else "")

        stdout_task = asyncio.create_task(capture(proc.stdout))
        stderr_task = asyncio.create_task(capture(proc.stderr))
        try:
            stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
            exit_code = await proc.wait()
        except asyncio.CancelledError:
            # 超时会取消本协程。必须终止 shell 及其子进程，而非只停止等待。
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
            raise
        # 总输出上限分配给两个流，字段仍是完整的 JSON 结构。
        stdout = truncate(stdout, OUTPUT_LIMIT // 2)
        stderr = truncate(stderr, OUTPUT_LIMIT // 2)
        return Result(json.dumps({"stdout": stdout, "stderr": stderr, "exit_code": exit_code}, ensure_ascii=False), exit_code != 0, "ok" if exit_code == 0 else "nonzero_exit")
