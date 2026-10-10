"""tool.json 声明的专属工具：以 exec 脚本实现，stdin 收 JSON 参数。

不走 BaseTool 的字符串参数校验——专属工具的 input_schema 是任意
function calling schema，参数结构由 Skill 作者声明、由脚本自己解释。
脚本本身也有 30 秒超时，避免绕过 Registry 直接调用时卡死。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from ..skills.types import ToolSpec
from .base import Result, truncate
from .ctx import cwd_from_ctx
from ..hook.executor import _capture, _feed, _spawn_protected, _terminate

SKILL_TIMEOUT = 30.0


class SkillTool:
    def __init__(self, spec: ToolSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.description = spec.description or spec.name
        self.parameters = spec.input_schema
        self.requires_permission = False
        # 脚本可能有任意副作用，按非只读处理：不参与只读并发批次。
        self.read_only = False

    def _argv(self) -> list[str]:
        raw_first = self.spec.command[0]
        first = Path(raw_first)
        # Bare names such as `python` and `node` must resolve through PATH.
        # Only an explicit relative/absolute path is rooted at the Skill dir.
        if first.is_absolute():
            return [str(first), *self.spec.command[1:]]
        if len(first.parts) > 1 or raw_first.startswith((".", "\\", "/")):
            return [str((Path(self.spec.base_dir) / first).resolve()), *self.spec.command[1:]]
        return list(self.spec.command)

    async def execute(self, args: str | dict[str, Any]) -> Result:
        try:
            if isinstance(args, str):
                args = json.loads(args or "{}")
            if not isinstance(args, dict):
                raise ValueError("工具参数必须是 JSON 对象")
            payload = json.dumps(args, ensure_ascii=False).encode("utf-8")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return Result(str(exc), True, "invalid_arguments")
        try:
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            # _spawn_protected：取消落在创建窗口内时也回收进程树，而不是泄漏。
            process = await _spawn_protected(
                asyncio.create_subprocess_exec(
                    *self._argv(),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    # ctx cwd（Worktree 副本）优先：worktree 隔离会话里专属工具
                    # 的相对路径读写应落在隔离副本，而不是原始项目目录。
                    cwd=cwd_from_ctx() or self.spec.base_dir,
                    **options,
                )
            )
            out_task = asyncio.create_task(_capture(process.stdout))
            err_task = asyncio.create_task(_capture(process.stderr))
            feed_task = asyncio.create_task(_feed(process.stdin, payload))
            wait_task = asyncio.create_task(process.wait())
            tasks = (out_task, err_task, feed_task, wait_task)
            completion = asyncio.gather(*tasks)
            try:
                stdout, stderr, _, _ = await asyncio.wait_for(asyncio.shield(completion), timeout=SKILL_TIMEOUT)
            except asyncio.TimeoutError:
                await _terminate(process)
                feed_task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.gather(completion, return_exceptions=True)
                return Result("专属工具执行超过 30 秒，已终止", True, "timeout")
            except BaseException:
                await _terminate(process)
                feed_task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.gather(completion, return_exceptions=True)
                raise
        except OSError as exc:
            return Result(f"无法执行专属工具脚本：{exc}", True, "skill_tool_error")
        output = truncate(stdout.strip())
        if process.returncode != 0:
            error = truncate(stderr.strip())
            return Result(f"exit {process.returncode}: {error or output or '(无输出)'}", True, "skill_tool_error")
        return Result(output or "(无输出)")
