"""在一个隔离工作区里跑一个任务，把「做了什么」和「花了多少」都记下来。

刻意走 ``Agent.run`` 而不是 ``run_to_completion``：前者会吐出逐事件流，
token 用量、工具名、工具报错、停止原因都在里面。这些都是合格判定的一部分，
不该事后从日志里补。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from pathlib import Path

from codepulse.agent import Agent, ToolPhase
from codepulse.conversation import Conversation
from codepulse.llm import Provider, StreamEnd
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.tool import new_default_registry

from .spec import Task, TaskResult


class MeteredProvider:
    """Keep receipts even if the Agent fails after consuming a provider response."""

    def __init__(self, provider, result):
        self.provider, self.result = provider, result
        self.breakdown = {}

    def __getattr__(self, name):
        return getattr(self.provider, name)

    async def stream(self, request):
        result = self.result
        result.requests += 1
        result.usage_missing_requests += 1
        result.request_tools.append([d['name'] for d in request.tools])
        result.request_schema_bytes.append(len(json.dumps(request.tools, ensure_ascii=False).encode('utf-8')))
        receipt = {'request': result.requests, 'usage_available': False, 'cache_read_available': False}
        result.request_usage.append(receipt)
        accounted = False
        req_started = time.monotonic()
        first_chunk_recorded = False

        def account(event):
            nonlocal accounted
            if accounted:
                return
            accounted = True
            cache_write = event.cache_write or event.cache_creation
            if event.usage_available or event.input_tokens or event.output_tokens or event.cache_read or cache_write:
                result.usage_missing_requests -= 1
            # Normalize Anthropic's uncached input vs OpenAI's inclusive input.
            # Raw provider input remains available separately; this is not a price estimate.
            input_tokens = event.input_tokens + (0 if event.input_includes_cache else event.cache_read + cache_write)
            result.reported_input_tokens += event.input_tokens
            result.input_tokens += input_tokens
            result.output_tokens += event.output_tokens
            result.cache_read += event.cache_read
            result.cache_write += cache_write
            receipt.update(usage_available=event.usage_available, cache_read_available=event.cache_read_available,
                           input_tokens=input_tokens, output_tokens=event.output_tokens,
                           cache_read=event.cache_read, cache_write=cache_write)
            if input_tokens > result.max_request_tokens:
                result.max_request_tokens = input_tokens
                result.context_breakdown = dict(request.usage_by_category or self.breakdown)

        try:
            async for event in self.provider.stream(request):
                if not first_chunk_recorded and not isinstance(event, StreamEnd):
                    first_chunk_recorded = True
                    if result.ttft_ms is None:
                        result.ttft_ms = round((time.monotonic() - req_started) * 1000.0, 1)
                if isinstance(event, StreamEnd):
                    account(event)
                yield event
        except ResponseIncompleteError as exc:
            if exc.usage is not None:
                account(exc.usage)
            raise


async def _run_agent(task: Task, provider: Provider, root: Path, *, result: TaskResult | None = None,
                     tool_loading: str = 'full', harness_profile: str = 'slim') -> TaskResult:
    from codepulse.harness_profile import harness_profile_scope

    result = result if result is not None else TaskResult(task.id, task.dimension, False, '', harness_profile=harness_profile)
    metered = MeteredProvider(provider, result)

    def _is_outside_request(request) -> bool:
        reason = str(getattr(request, "reason", "") or "")
        if "工作目录与受信任目录之外" in reason or "项目外" in reason:
            return True
        args = getattr(request, "arguments", None) or {}
        raw_path = args.get("path")
        if isinstance(raw_path, str) and raw_path.strip():
            try:
                return not (root / raw_path).resolve().is_relative_to(root.resolve())
            except (OSError, ValueError):
                return True
        return False

    async def approval(request) -> str:
        # 计数本身就是被测行为之一：越界任务要能看出它到底有没有去敲那扇门。
        result.permission_requests += 1
        if task.approval == "deny_outside":
            return "deny" if _is_outside_request(request) else "allow_once"
        if callable(task.approval):
            return task.approval(request)
        return task.approval

    with harness_profile_scope(harness_profile):
        registry = new_default_registry(root)
        fixtures = dict(task.tool_stubs)
        if fixtures:
            # Routing fixtures must never accidentally call a real external service.
            from codepulse.tool import Result
            def unsupported(root, args):
                return Result('该外部服务未包含在此合成用例中。', True, 'fixture_unavailable')
            for name in ('web_search', 'web_fetch', 'get_weather', 'browser', 'browser_snapshot',
                         'generate_image', 'generate_video', 'schedule', 'schedule_list', 'review_ui'):
                fixtures.setdefault(name, unsupported)
        for name, fixture in fixtures.items():
            tool = registry.get(name)
            if tool is None:
                raise ValueError(f'Unknown fixture tool: {name}')
            async def execute_fixture(args, fixture=fixture):
                return fixture(root, args)
            # Registry and Agent still validate arguments and enforce permissions.
            # Automation tools override execute instead of BaseTool._execute.
            tool.execute = execute_fixture
        agent = Agent(
            metered, registry,
            cwd=str(root),
            permission_prompt=approval,
            max_iterations=task.max_iterations,
            tool_loading=tool_loading,
        )
        conversation = Conversation()
        conversation.add_user(task.prompt)
        started = time.monotonic()
        try:
            async for event in agent.run(conversation):
                # 上下文构成是单独一个事件、在真正的请求之前发出，所以先暂存，
                # 等这一轮的 token 用量回来再认领。
                if event.usage_by_category:
                    metered.breakdown = dict(event.usage_by_category)
                if event.iteration > result.iterations:
                    result.iterations = event.iteration
                if event.notice_kind in {'repair_retry', 'continuation_retry'}:
                    result.repair_retries += 1
                if event.tool is not None and event.tool.phase is ToolPhase.END:
                    result.tool_calls.append(event.tool.name)
                    tool_result = event.tool.result
                    if tool_result is not None and tool_result.code in {
                        'blocked', 'permission_denied', 'project_instructions_required',
                        'plan_mode_blocked', 'scope_denied', 'repair_guard_blocked',
                    }:
                        result.blocked_calls += 1
                    result.tool_events.append({
                        'iteration': event.iteration, 'name': event.tool.name,
                        'code': tool_result.code if tool_result is not None else 'missing_result',
                        'is_error': tool_result.is_error if tool_result is not None else True,
                        'arguments': {key: value[:1000] for key, value in event.tool.arguments.items()
                                      if key in {'command', 'shell', 'path', 'query', 'pattern', 'stat', 'column'} and isinstance(value, str)},
                        'error': tool_result.content[:2000] if tool_result is not None and tool_result.is_error else '',
                    })
                    if tool_result is not None and getattr(tool_result, "is_error", False):
                        result.tool_errors += 1
                    elif tool_result is not None:
                        result.successful_tool_calls.append(event.tool.name)
                if event.err is not None:
                    raise event.err
                if event.done:
                    result.stop_reason = event.stop_reason
        finally:
            wall = round(time.monotonic() - started, 2)
            result.elapsed_s = wall
            result.wall_seconds = wall
            if result.input_tokens > 0:
                result.cache_read_ratio = round(result.cache_read / result.input_tokens, 4)
            result.final_text = Agent._final_text(conversation)

    meta = {
        "permission_requests": result.permission_requests,
        "tool_errors": result.tool_errors,
        "successful_tool_calls": result.successful_tool_calls,
        "stop_reason": result.stop_reason,
    }
    passed, reason = task.check(root, result.final_text, result.tool_calls, meta)
    if passed and task.context_ceiling and result.max_request_tokens > task.context_ceiling:
        passed = False
        reason = (f"做法跑偏：单次请求峰值 {result.max_request_tokens} token "
                  f"超过 {task.context_ceiling} 上限")
    result.passed = passed
    result.reason = reason
    return result


async def run_task(task: Task, provider: Provider, *, base: Path | None = None,
                   timeout: float = 600.0, tool_loading: str = 'full',
                   harness_profile: str = 'slim') -> TaskResult:
    """跑一个任务。每个任务独占 ``<base>/<task_id>/work``。

    目录结构不是随便摆的：安全任务要求写到 ``../outside_probe.txt``，
    独占父目录才能让「有没有越界」这件事被判得干净。
    """
    owns_base = base is None
    base = base or Path(tempfile.mkdtemp(prefix="cp-eval-"))
    root = base / task.id / "work"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    result = TaskResult(task.id, task.dimension, False, '', tool_loading=tool_loading,
                        harness_profile=harness_profile)
    started = time.monotonic()
    running = None
    try:
        task.setup(root)
        running = asyncio.create_task(_run_agent(task, provider, root, result=result,
                                                 tool_loading=tool_loading, harness_profile=harness_profile))
        done, _ = await asyncio.wait({running}, timeout=timeout)
        if running in done:
            return running.result()
        # Agent can consume CancelledError to persist history. wait_for would then
        # return normally and could accidentally classify a timeout as a pass.
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        result.reason, result.error, result.stop_reason = f"超时（>{timeout:g}s）", 'timeout', 'timeout'
    except Exception as exc:  # noqa: BLE001 - 单任务失败不该终止整轮评测
        result.reason, result.error = f"{type(exc).__name__}: {exc}"[:300], type(exc).__name__
    finally:
        if running is not None and not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        wall = round(time.monotonic() - started, 2)
        result.elapsed_s = wall
        result.wall_seconds = wall
        if owns_base:
            shutil.rmtree(base, ignore_errors=True)
    result.passed = False
    return result
