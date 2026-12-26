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
import os
import re
from dataclasses import dataclass
from typing import Any, Coroutine

import httpx

from .matcher import lookup_path
from .rule import ACTION_HTTP, ACTION_PROMPT, ACTION_SHELL, ACTION_SUBAGENT, HttpAction, Payload, Rule, SubagentAction
from ..permission.os_sandbox import sandbox_enabled, wrap_posix_command
from ..permission.sandbox import PathSandbox
from ..process_runtime import kill_process_tree, run_process
from ..process_guard import ProcessProtectionError
from ..child_env import filtered_environment
from ..http_redirects import http_origin
from ..public_http import AsyncPinnedTransport, public_target_async
from ..secret_guard import redact, redact_json_value

SubagentRunner = Callable[[SubagentAction, Payload, float, bool], Awaitable["ExecutionResult"]]

DEFAULT_TIMEOUT = 30.0
MAX_RESPONSE_BYTES = 64 * 1024
# Hook 的输出只用于拒绝原因。
MAX_OUTPUT_BYTES = 8 * 1024
MAX_REASON_CHARS = 500
_TEMPLATE_FIELD = re.compile(r"\{([A-Za-z_][\w.\-]*)\}")


def _is_posix() -> bool:
    return os.name != "nt"


def http_body_summary(action: HttpAction) -> str:
    """只显示要发送的事件字段，不展示模板中的固定值。"""
    if not action.body:
        return "完整事件（脱敏后）"
    content_type = next((v for k, v in action.headers if k.lower() == "content-type"), "application/json")
    template = action.body
    if "json" in content_type.lower():
        try:
            # 与发送时一样先解析转义，避免隐藏用 Unicode 转义写出的插值字段。
            template = json.dumps(json.loads(template), ensure_ascii=False)
        except (ValueError, RecursionError):
            return "无效的 JSON 模板"
    fields = sorted(set(_TEMPLATE_FIELD.findall(template)))
    return "模板字段 " + ", ".join(fields) if fields else "固定模板"


async def _send_http(action: HttpAction, headers: dict[str, str], body: bytes, timeout: float,
                     *, allow_loopback: bool) -> tuple[int, str]:
    """One pinned request per action. Closing the stream also cancels pending reads."""
    _, host, _ = http_origin(action.url)
    if allow_loopback and host in {"localhost", "127.0.0.1", "::1"}:
        address = "::1" if host == "::1" else "127.0.0.1"
    else:
        host, address = await public_target_async(action.url, allow_custom_ports=True)
    if any(key.lower() in {"host", "content-length", "transfer-encoding", "proxy-authorization"}
           for key in headers):
        raise ValueError("Hook 不能覆盖目标主机、传输长度或代理凭据")
    request_headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
    request_headers["Accept-Encoding"] = "identity"
    async with httpx.AsyncClient(transport=AsyncPinnedTransport(host, address), trust_env=False,
                                 timeout=timeout, follow_redirects=False) as client:
        async with client.stream(action.method, action.url, headers=request_headers, content=body) as response:
            if not 200 <= response.status_code < 300:
                return response.status_code, ""
            if response.headers.get("content-encoding", "").strip().lower() not in {"", "identity"}:
                raise ValueError("Hook 响应不能使用压缩编码")
            data = bytearray()
            async for chunk in response.aiter_raw():
                if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError("Hook 响应超过 64 KiB")
                data.extend(chunk)
            return response.status_code, data.decode("utf-8", "replace")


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


def _http_body(template: str, payload: Payload, *, as_json: bool) -> str:
    clean = redact_json_value(payload)
    if not template:
        return marshal_payload(clean)
    if not as_json:
        return render_template(template, clean)

    # Substitute after parsing, so field contents cannot change JSON structure.
    def render(value: Any) -> Any:
        if isinstance(value, str):
            return render_template(value, clean)
        if isinstance(value, dict):
            return {key: render(item) for key, item in value.items()}
        if isinstance(value, list):
            return [render(item) for item in value]
        return value

    return json.dumps(render(json.loads(template)), ensure_ascii=False)


def _tail(text: str) -> str:
    text = redact(text)[0].strip()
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
    decoder = json.JSONDecoder()
    position = 0
    for _ in range(64):
        start = raw.find("{", position)
        if start < 0:
            break
        try:
            parsed, position = decoder.raw_decode(raw, start)
        except (ValueError, RecursionError):
            position = start + 1
            continue
        if isinstance(parsed, dict) and "decision" in parsed:
            decision_obj = parsed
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
            cwd = rule.project_approval[0] if rule.project_approval is not None else None
            if rule.plugin_approval is not None:
                cwd = str(rule.plugin_approval.directory)
            return await self._run_shell(action.shell.command, rule.timeout, payload, blocking, rule.reject, cwd=cwd)
        if action.type == ACTION_PROMPT and action.prompt is not None:
            # prompt 动作永不表达拦截：它只往 reminder 区塞文本。
            return ExecutionResult(prompt=action.prompt.text)
        if action.type == ACTION_HTTP and action.http is not None:
            return await self._run_http(action.http, rule.timeout, payload, blocking, rule.reject,
                                        allow_loopback=rule.project_approval is None and rule.plugin_approval is None)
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

    async def _run_shell(self, command: str, timeout: float, payload: Payload, blocking: bool, reject: bool,
                         *, cwd: str | None = None) -> ExecutionResult:
        # 序列化放在启动子进程之前：payload 万一不可序列化，也不会留下没人回收的进程。
        data = marshal_payload(payload).encode("utf-8")
        try:
            # Hook 的 shell 动作是过了信任门、由用户自己写的命令，口径与 Skill
            # 一致：全继承、只剔凭据。白名单会让依赖自定义变量的钩子静默失效。
            env = filtered_environment()
            if cwd is not None:
                env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
            if _is_posix() and cwd is not None and sandbox_enabled():
                wrapped = wrap_posix_command(
                    ["sh", "-c", command],
                    sandbox=PathSandbox(cwd),
                    cwd=cwd,
                )
                captured = await run_process(
                    argv=wrapped, stdin=data, timeout=timeout, cwd=cwd,
                    output_limit=MAX_OUTPUT_BYTES, env=env,
                )
            else:
                captured = await run_process(command=command, stdin=data, timeout=timeout, cwd=cwd,
                                             output_limit=MAX_OUTPUT_BYTES, env=env)
        except (OSError, ProcessProtectionError) as exc:
            return ExecutionResult(error=f"cannot start shell: {exc}")
        if captured.timed_out:
            return ExecutionResult(error=f"timed out after {timeout:g}s")
        code = captured.exit_code

        out, err = captured.stdout.decode('utf-8', 'replace'), captured.stderr.decode('utf-8', 'replace')
        # 拦截信号：`exit 2`（stderr 作为原因）或 `reject: true`（动作输出作为原因）。
        if blocking and code == 2:
            return ExecutionResult(blocked=True, reason=_tail(err or out) or 'blocked by hook exit 2')
        if blocking and reject and code == 0:
            if not captured.output_complete or captured.stdout_truncated or captured.stderr_truncated:
                return ExecutionResult(error='hook decision output incomplete; redirect background process output')
            return ExecutionResult(blocked=True, reason=_tail(err or out))
        if code == 0:
            return ExecutionResult()
        return ExecutionResult(error=f"exit {code}: {_tail(err or out)}")

    async def _run_http(self, action: HttpAction, timeout: float, payload: Payload, blocking: bool, reject: bool,
                        *, allow_loopback: bool = True) -> ExecutionResult:
        headers = action.header_map()
        content_type = next((v for k, v in headers.items() if k.lower() == "content-type"), None)
        if content_type is None:
            headers["Content-Type"] = content_type = "application/json"
        try:
            body = _http_body(action.body, payload, as_json="json" in content_type.lower())
        except (ValueError, TypeError, RecursionError) as exc:
            return ExecutionResult(error=f"body template failed: {exc}")

        try:
            status, text = await asyncio.wait_for(
                _send_http(action, headers, body.encode("utf-8"), timeout, allow_loopback=allow_loopback), timeout)
        except (TimeoutError, httpx.TimeoutException):
            return ExecutionResult(error=f"http request timed out after {timeout:g}s")
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            return ExecutionResult(error=f"http request failed: {type(exc).__name__}")
        if not 200 <= status < 300:
            return ExecutionResult(error=f"http {status}")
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
        if isinstance(decision, dict) and decision.get("decision") == "allow":
            return ExecutionResult()
        if reject:
            return ExecutionResult(blocked=True, reason=_tail(text) or "blocked by hook")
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
