"""四类动作执行器：shell / prompt / http / subagent。

设计上只有一个约定值得记住：**shell 动作的退出码 2 表达拦截**，stderr（或
stdout）就是拒绝原因。其余一切失败——非零退出、超时、HTTP 报错、模板渲染
失败——都只算「这条 Hook 没干成」，记一行日志，绝不影响 Agent 主流程。

唯一的例外在引擎侧：声明了 `reject: true` 的规则是显式的「否决闸门」，它跑不出
判定结果时会被 engine.dispatch 按拦截处理（见该处注释）。执行器本身不区分这点，
它只负责如实报告 blocked / error。

shell 的进程管理沿用工具层 `tool/bash.py` 的写法：有界捕获输出、超时/取消时
终止整个进程组并回收，避免孤儿进程和无限增长的输出缓冲。

HTTP 用标准库 urllib 放到线程里跑：Hook 是辅助机制，不值得为它引入一个
运行时依赖，而且它本来就只发一条 JSON 通知。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Coroutine, Any

from .matcher import lookup_path
from .rule import ACTION_HTTP, ACTION_PROMPT, ACTION_SHELL, ACTION_SUBAGENT, HttpAction, Payload, Rule

DEFAULT_TIMEOUT = 30.0
MAX_RESPONSE_BYTES = 64 * 1024
# Hook 的输出只用于拒绝原因，留一点就够，不必像工具层那样给到 30KB。
MAX_OUTPUT_BYTES = 8 * 1024
MAX_REASON_CHARS = 500
# 只认 `{field}` 这种最基本的插值：JSON 字面量里的 `{"text": ...}` 不会命中，
# 因为 `"` 不是标识符首字符。
_TEMPLATE_FIELD = re.compile(r"\{([A-Za-z_][\w.\-]*)\}")


@dataclass(frozen=True)
class ExecutionResult:
    """动作执行结果；blocked 只在拦截类事件下由 shell exit 2 / http block 产生。"""

    blocked: bool = False
    reason: str = ""
    prompt: str = ""
    error: str = ""


def marshal_payload(payload: Payload) -> str:
    """稳定字段顺序的单行 JSON：key 按字母序，用户脚本可以直接 grep。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def render_template(template: str, payload: Payload) -> str:
    """`{field}` / `{tool_input.path}` 插值；字段不存在按渲染失败处理。"""

    def replace(match: re.Match[str]) -> str:
        found, text = lookup_path(payload, match.group(1))
        if not found:
            raise ValueError(f"unknown template field {match.group(1)!r}")
        return text

    return _TEMPLATE_FIELD.sub(replace, template)


def _tail(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MAX_REASON_CHARS else text[:MAX_REASON_CHARS] + "…"


async def _capture(stream: asyncio.StreamReader) -> str:
    """有界读取子进程输出；超出上限就丢掉余量并标记，避免内存被撑爆。"""
    buffer = bytearray()
    clipped = False
    while data := await stream.read(8192):
        available = max(0, MAX_OUTPUT_BYTES - len(buffer))
        buffer.extend(data[:available])
        clipped = clipped or len(data) > available
    return buffer.decode("utf-8", "replace") + ("\n[truncated]" if clipped else "")


async def _feed(stream: asyncio.StreamWriter, data: bytes) -> None:
    """把 payload 写进子进程 stdin，写完关闭表示 EOF。

    子进程不读 stdin（例如 `echo hi`）时写会拿到 EPIPE，这不算 Hook 失败：
    payload 只是给脚本的输入，没人读就没必要传完。
    """
    try:
        stream.write(data)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


async def _terminate(process: asyncio.subprocess.Process) -> None:
    """终止 shell 及其子进程并回收：Windows 用 taskkill /T，POSIX 杀进程组。"""
    if process.returncode is None:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(process.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            await killer.wait()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    try:
        await process.wait()
    except ProcessLookupError:
        pass


async def _spawn_protected(spawn_coro: Coroutine[Any, Any, asyncio.subprocess.Process]) -> asyncio.subprocess.Process:
    """创建子进程，并保证取消/超时落在创建窗口内也不会泄漏进程树。

    asyncio 的 create_subprocess_exec/shell 在"OS 进程已创建、await 尚未
    返回"之间存在取消窗口：如果协程在这一步被取消，spawn 之后的
    try/_terminate 根本不会执行，进程直接泄漏（且它的子进程一并存活）。
    这里把 spawn 任务 shield 起来——收到取消/异常时先等 spawn 出结果
    （有界），杀掉整棵树，再重新抛出原异常。
    """
    spawn_task = asyncio.ensure_future(spawn_coro)
    try:
        return await asyncio.shield(spawn_task)
    except BaseException:
        try:
            process = await asyncio.wait_for(asyncio.shield(spawn_task), timeout=5)
        except BaseException:
            # spawn 自身失败（OSError 等）或等待期间再次被取消：没有可回收的句柄。
            raise
        await _terminate(process)
        raise


class Executor:
    """把一条规则的 action 跑掉，返回结果而不是抛异常。"""

    async def run(self, rule: Rule, payload: Payload, *, blocking: bool) -> ExecutionResult:
        action = rule.action
        if action.type == ACTION_SHELL and action.shell is not None:
            return await self._run_shell(action.shell.command, rule.timeout, payload, blocking, rule.reject)
        if action.type == ACTION_PROMPT and action.prompt is not None:
            # prompt 动作永不表达拦截：它只往 reminder 区塞文本。
            return ExecutionResult(prompt=action.prompt.text)
        if action.type == ACTION_HTTP and action.http is not None:
            return await self._run_http(action.http, rule.timeout, payload, blocking, rule.reject)
        if action.type == ACTION_SUBAGENT and action.subagent is not None:
            # 子 Agent 运行时尚未接入；这里只打一行固定格式的占位日志，
            # 让用户能提前写好配置，也让后续实现可以直接文本搜索替换。
            print(f"[hook subagent] not yet implemented, skipped: {action.subagent.agent_name}", file=sys.stderr)
            return ExecutionResult()
        return ExecutionResult(error=f"unsupported action type {action.type!r}")

    async def _run_shell(self, command: str, timeout: float, payload: Payload, blocking: bool, reject: bool) -> ExecutionResult:
        # 序列化放在启动子进程之前：payload 万一不可序列化，也不会留下没人回收的进程。
        data = marshal_payload(payload).encode("utf-8")
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        try:
            # 走 _spawn_protected：hook 脚本同样是"创建窗口内被取消就泄漏进程树"的
            # 高危点（cancel_pending / 轮次取消都会取消到 blocking 的 PreToolUse）。
            process = await _spawn_protected(asyncio.create_subprocess_shell(
                command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **options,
            ))
        except OSError as exc:
            return ExecutionResult(error=f"cannot start shell: {exc}")
        out_task = asyncio.create_task(_capture(process.stdout))
        err_task = asyncio.create_task(_capture(process.stderr))
        feed_task = asyncio.create_task(_feed(process.stdin, data))
        try:
            # shield 保护读取任务：wait_for 超时会取消它等待的对象，直接取消会让
            # 管道读挂起、传输不关闭。这里让读取自己跑到 EOF，终止进程后再收结果。
            stdout, stderr = await asyncio.wait_for(asyncio.shield(asyncio.gather(out_task, err_task)), timeout)
        except asyncio.TimeoutError:
            await _terminate(process)
            feed_task.cancel()
            await asyncio.gather(out_task, err_task, feed_task, return_exceptions=True)
            return ExecutionResult(error=f"timed out after {timeout:g}s")
        except asyncio.CancelledError:
            await _terminate(process)
            feed_task.cancel()
            await asyncio.gather(out_task, err_task, feed_task, return_exceptions=True)
            raise
        code = await process.wait()
        # 进程已退出，stdin 不可能再有人读；取消写入任务，避免被后台子进程
        # 继承的管道句柄拖住（payload 写入本来就是尽力而为）。
        feed_task.cancel()
        await asyncio.gather(feed_task, return_exceptions=True)
        out, err = stdout, stderr
        # 拦截信号：`exit 2`（stderr 作为原因）或 `reject: true`（动作输出作为原因）。
        if blocking and (code == 2 or (reject and code == 0)):
            return ExecutionResult(blocked=True, reason=_tail(err or out))
        if code == 0:
            return ExecutionResult()
        return ExecutionResult(error=f"exit {code}: {_tail(err or out)}")

    async def _run_http(self, action: HttpAction, timeout: float, payload: Payload, blocking: bool, reject: bool) -> ExecutionResult:
        try:
            body = render_template(action.body, payload) if action.body else marshal_payload(payload)
        except ValueError as exc:
            return ExecutionResult(error=f"body template failed: {exc}")
        headers = action.header_map()
        headers.setdefault("Content-Type", "application/json")

        def send() -> tuple[int, str]:
            request = urllib.request.Request(action.url, data=body.encode("utf-8"), method=action.method, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                # file:// 之类的非 HTTP 响应没有 status，按 0 处理并在此后判为失败。
                status = getattr(response, "status", None)
                return (status if isinstance(status, int) else 0), response.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace")

        try:
            status, text = await asyncio.to_thread(send)
        except urllib.error.HTTPError as exc:
            return ExecutionResult(error=f"http {exc.code} from {action.url}")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            return ExecutionResult(error=f"http request failed: {exc}")
        if not 200 <= status < 300:
            return ExecutionResult(error=f"http {status} from {action.url}")
        if not blocking:
            return ExecutionResult()
        # 拦截信号：2xx + `{"decision":"block","reason":"..."}`，或 reject: true
        # （响应体即原因）。其余一律放行，免得一个写错的监控脚本把 Agent 卡死。
        try:
            decision = json.loads(text)
        except ValueError:
            decision = None
        if isinstance(decision, dict) and decision.get("decision") == "block":
            return ExecutionResult(blocked=True, reason=_tail(str(decision.get("reason", ""))) or "blocked by hook")
        if reject:
            return ExecutionResult(blocked=True, reason=_tail(text) or "blocked by hook")
        return ExecutionResult()


__all__ = ["DEFAULT_TIMEOUT", "ExecutionResult", "Executor", "marshal_payload", "render_template"]
