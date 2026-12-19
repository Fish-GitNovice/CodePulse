"""四类动作执行器：shell / prompt / http / subagent。

设计上只有一个约定值得记住：**shell 动作的退出码 2 表达拦截**，stderr（或
stdout）就是拒绝原因。其余一切失败——非零退出、超时、HTTP 报错、模板渲染
失败、subagent 审查超时或未返回结构化判定——都只算「这条 Hook 没干成」，
记一行日志，绝不影响 Agent 主流程（`reject: true` 闸门除外）。

唯一的例外在引擎侧：声明了 `reject: true` 的规则是显式的「否决闸门」，它跑不出
判定结果时会被 engine.dispatch 按拦截处理（见该处注释）。执行器本身不区分这点，
它只负责如实报告 blocked / error。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Coroutine

from .matcher import lookup_path
from .rule import ACTION_HTTP, ACTION_PROMPT, ACTION_SHELL, ACTION_SUBAGENT, HttpAction, Payload, Rule, SubagentAction
from ..process_runtime import kill_process_tree, run_process
from ..process_guard import ProcessProtectionError
from ..child_env import filtered_environment
from ..http_redirects import open_authenticated
from ..secret_guard import redact

SubagentRunner = Callable[[SubagentAction, Payload, float, bool], Awaitable["ExecutionResult"]]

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


async def _terminate(process: asyncio.subprocess.Process) -> None:
    """终止 shell 及其子进程并回收；超时预算与兜底统一走共享实现。

    此前这里的 killer.wait() 没有超时：taskkill 本身挂住会拖死整个钩子清理。
    """
    await kill_process_tree(process)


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


def parse_subagent_decision(text: str, *, blocking: bool) -> ExecutionResult:
    """Parse structured JSON allow/block output from a review subagent."""
    raw = (text or "").strip()
    decision_obj: dict[str, Any] | None = None
    fenced = re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw, re.I)
    candidates = [*reversed(fenced)]
    for idx in range(len(raw) - 1, -1, -1):
        if raw[idx] == "{":
            candidates.append(raw[idx:])
            break
    if raw.startswith("{"):
        candidates.append(raw)
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            parsed, _ = decoder.raw_decode(candidate.lstrip())
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and "decision" in parsed:
            decision_obj = parsed
            break
    if decision_obj is None:
        if blocking:
            return ExecutionResult(error="subagent 审查未返回合法的 JSON decision（allow/block）")
        return ExecutionResult(prompt=_tail(raw)) if raw else ExecutionResult()
    verdict = str(decision_obj.get("decision") or "").strip().lower()
    reason = str(decision_obj.get("reason") or decision_obj.get("note") or "").strip()
    if verdict in {"block", "deny", "reject"}:
        if blocking:
            return ExecutionResult(blocked=True, reason=_tail(reason) or "blocked by subagent hook")
        return ExecutionResult(prompt=_tail(reason)) if reason else ExecutionResult()
    if verdict in {"allow", "approve", "pass"}:
        note = str(decision_obj.get("note") or "").strip()
        return ExecutionResult(prompt=_tail(note)) if note else ExecutionResult()
    if blocking:
        return ExecutionResult(error=f"subagent 返回未知 decision：{verdict!r}")
    return ExecutionResult()


class Executor:
    """把一条规则的 action 跑掉，返回结果而不是抛异常。"""

    def __init__(self, *, subagent_runner: SubagentRunner | None = None) -> None:
        self.subagent_runner = subagent_runner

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
            if self.subagent_runner is None:
                return ExecutionResult(error=f"subagent 动作尚未绑定审查运行时，未执行审查：{action.subagent.agent_name}")
            try:
                return await asyncio.wait_for(
                    self.subagent_runner(action.subagent, payload, rule.timeout, blocking),
                    timeout=rule.timeout,
                )
            except asyncio.TimeoutError:
                return ExecutionResult(error=f"subagent timed out after {rule.timeout:g}s")
        return ExecutionResult(error=f"unsupported action type {action.type!r}")

    async def _run_shell(self, command: str, timeout: float, payload: Payload, blocking: bool, reject: bool) -> ExecutionResult:
        # 序列化放在启动子进程之前：payload 万一不可序列化，也不会留下没人回收的进程。
        data = marshal_payload(payload).encode("utf-8")
        try:
            # Hook 的 shell 动作是过了信任门、由用户自己写的命令，口径与 Skill
            # 一致：全继承、只剔凭据。白名单会让依赖自定义变量的钩子静默失效。
            captured = await run_process(command=command, stdin=data, timeout=timeout,
                                         output_limit=MAX_OUTPUT_BYTES, env=filtered_environment())
        except (OSError, ProcessProtectionError) as exc:
            return ExecutionResult(error=f"cannot start shell: {exc}")
        if captured.timed_out:
            return ExecutionResult(error=f"timed out after {timeout:g}s")
        code = captured.exit_code
        from ..secret_guard import redact

        out, err = captured.stdout.decode('utf-8', 'replace'), captured.stderr.decode('utf-8', 'replace')
        # 拦截信号：`exit 2`（stderr 作为原因）或 `reject: true`（动作输出作为原因）。
        if blocking and code == 2:
            return ExecutionResult(blocked=True, reason=redact(_tail(err or out))[0] or 'blocked by hook exit 2')
        if blocking and reject and code == 0:
            if not captured.output_complete or captured.stdout_truncated or captured.stderr_truncated:
                return ExecutionResult(error='hook decision output incomplete; redirect background process output')
            return ExecutionResult(blocked=True, reason=redact(_tail(err or out))[0])
        if code == 0:
            return ExecutionResult()
        return ExecutionResult(error=f"exit {code}: {redact(_tail(err or out))[0]}")

    async def _run_http(self, action: HttpAction, timeout: float, payload: Payload, blocking: bool, reject: bool) -> ExecutionResult:
        try:
            body = render_template(action.body, payload) if action.body else marshal_payload(payload)
        except ValueError as exc:
            return ExecutionResult(error=f"body template failed: {exc}")
        headers = action.header_map()
        headers.setdefault("Content-Type", "application/json")

        def send() -> tuple[int, str]:
            request = urllib.request.Request(action.url, data=body.encode("utf-8"), method=action.method, headers=headers)
            with open_authenticated(request, timeout=timeout) as response:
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
            return ExecutionResult(blocked=True, reason=_tail(redact(str(decision.get("reason", "")))[0]) or "blocked by hook")
        if reject:
            return ExecutionResult(blocked=True, reason=_tail(redact(text)[0]) or "blocked by hook")
        return ExecutionResult()


__all__ = [
    "DEFAULT_TIMEOUT",
    "ExecutionResult",
    "Executor",
    "SubagentRunner",
    "marshal_payload",
    "parse_subagent_decision",
    "render_template",
]
