"""事件分派引擎：按声明顺序跑规则，收集拦截判定与待注入提醒。

两条主线：

* `dispatch` 用于所有事件，执行完就返回，不改变主流程——除了拦截类事件
  （PreToolUse / UserPromptSubmit）会把 blocked / reason 带出去。
* 拦截类事件下，任一规则表达拦截就立即停止后续规则：写 Hook 时位置很重要，
  最该兜底的规则要放在前面，否则会被后面更宽松的规则跳过。
* 拦截类事件里，声明了 `reject: true` 的规则是「否决闸门」：它执行失败——脚本
  崩溃、超时、HTTP 报错、模板渲染失败——时按拦截处理，而不是放行。否决本来
  就是这两个事件的语义，让一次崩溃等于静默放行是反的。其余规则的失败仍然只
  记一行日志、跳过并继续下一条。

`only_once` 的标记只活在内存里，`reset_for_new_session()` 时清空——`once`
的语义本来就是「本次会话只触发一次」，重启进程等同于开了个全新会话。
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Iterable

from .event import Event, is_blocking, parse_event
from .executor import ExecutionResult, Executor, SubagentRunner
from .matcher import eval_condition
from .rule import ACTION_SHELL, ACTION_SUBAGENT, DispatchResult, Payload, Rule
from .trust import project_approval_current


class Engine:
    def __init__(self, rules: Iterable[Rule] = (), sources: Iterable[str] = (), executor: Executor | None = None) -> None:
        self.rules: list[Rule] = list(rules)
        self.sources: list[str] = list(sources)
        self.executor = executor or Executor()
        self._isolated_worktree = False
        self._fired: set[str] = set()
        self._pending: set[asyncio.Task] = set()
        # async 动作的结果没有调用方在等，先攒起来，下一次 dispatch 时一起交出去。
        self._deferred_prompts: list[str] = []

    def for_session(self) -> Engine:
        """Share immutable rule definitions only; each concurrent session owns its executor and state."""
        child = Engine(self.rules, self.sources)
        child._isolated_worktree = self._isolated_worktree
        return child

    def for_worktree(self) -> Engine:
        """Share rule definitions only. Pending tasks, prompts and once flags belong to one session."""
        child = Engine(self.rules, self.sources)
        child._isolated_worktree = True
        return child

    def set_subagent_runner(self, runner: SubagentRunner | None) -> None:
        """Bind or clear the runtime callback used for ``subagent`` hook actions."""
        self.executor.subagent_runner = runner

    # ── 查询（/hooks 用）───────────────────────────────────────

    def event_rules(self) -> dict[Event, list[Rule]]:
        grouped: dict[Event, list[Rule]] = {}
        for rule in self.rules:
            grouped.setdefault(rule.event, []).append(rule)
        return grouped

    # ── 生命周期 ──────────────────────────────────────────────

    def reset_for_new_session(self) -> None:
        self._fired.clear()
        self._deferred_prompts.clear()

    async def wait_for_pending(self) -> None:
        """等异步动作跑完；测试与退出前用它保证日志不丢。"""
        while self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)

    async def drain_on_exit(self, timeout: float = 5.0) -> None:
        """Give worker notifications time to finish before their event loop closes."""
        try:
            await asyncio.wait_for(self.wait_for_pending(), timeout)
        except TimeoutError:
            self.cancel_pending()
            logging.getLogger(__name__).warning("等待异步 Hook 完成超时，已取消未完成的动作")
        except Exception:
            self.cancel_pending()
            logging.getLogger(__name__).warning("收尾异步 Hook 失败", exc_info=True)

    def cancel_pending(self) -> None:
        """取消还在跑的异步动作。

        退出时用：async 动作是「通知型」副作用，为它拖住退出不值得，而取消会让
        执行器走 CancelledError 分支，把子进程组一起收掉，不留孤儿进程。
        """
        for task in tuple(self._pending):
            task.cancel()

    # ── 分派 ──────────────────────────────────────────────────

    async def dispatch(
        self,
        event: Event | str,
        payload: Payload | None = None,
        *,
        before_approval: bool | None = None,
    ) -> DispatchResult:
        result = DispatchResult()
        resolved = event if isinstance(event, Event) else parse_event(event)
        if resolved is None:
            return result
        data = payload if isinstance(payload, dict) else {}
        if self._deferred_prompts:
            result.injected_prompts.extend(self._deferred_prompts)
            self._deferred_prompts.clear()
        blocking = is_blocking(resolved)
        for rule in self.rules:
            if rule.event is not resolved:
                continue
            if (
                before_approval is not None
                and resolved is Event.PRE_TOOL_USE
                and bool(getattr(rule, "before_approval", True)) is not before_approval
            ):
                continue
            claimed = False
            if rule.only_once:
                if rule.name in self._fired:
                    continue
                # 先占位再执行：同一轮并发批次里的只读工具会让两个 dispatch 交错，
                # 检查与置位之间隔着 await，不占位就可能重复触发。
                self._fired.add(rule.name)
                claimed = True
            if not eval_condition(rule.condition, data):
                if claimed:
                    self._fired.discard(rule.name)
                continue
            if rule.is_async:
                # 异步规则不参与拦截判定：拦截类事件在加载期就不允许 async。
                self._spawn(rule, data)
                continue
            outcome = await self._execute(rule, data, blocking)
            if outcome.error:
                self._log_failure(rule, outcome.error)
                if claimed:
                    # 失败不算「执行过」：下次仍会重试（async 与 sync 语义一致）。
                    self._fired.discard(rule.name)
                if blocking and rule.reject:
                    # `reject: true` 是作者显式声明的否决闸门（加载期已限定只能用在
                    # PreToolUse）。它连一次判定都跑不出来时按「拒绝」处理：否则
                    # 「脚本崩了 / 超时 → 操作照常执行」与声明意图正好相反。
                    result.blocked = True
                    result.reason = f"拦截判定失败，已按拒绝处理：{outcome.error}"
                    result.hook_name = rule.name
                    break
            if outcome.prompt:
                result.injected_prompts.append(outcome.prompt)
            if outcome.blocked and blocking:
                result.blocked = True
                result.reason = outcome.reason
                result.hook_name = rule.name
                break
        return result

    async def _execute(self, rule: Rule, payload: Payload, blocking: bool) -> ExecutionResult:
        try:
            if self._isolated_worktree and rule.action.type in {ACTION_SHELL, ACTION_SUBAGENT}:
                # Neither a shell command nor the parent's review agent is
                # confined to this checkout. Never skip a required decision.
                reason = "隔离 Worktree 无法安全运行主会话的命令或子 Agent Hook"
                return ExecutionResult(blocked=blocking, reason=reason, error=reason)
            if rule.plugin_approval is not None and not await asyncio.to_thread(rule.plugin_approval.current):
                return ExecutionResult(error="插件已停用或发生变化，已拒绝执行，请重新加载")
            if rule.project_approval is not None and not await asyncio.to_thread(project_approval_current, rule):
                return ExecutionResult(error="项目 Hook 的授权或脚本已变更，已拒绝执行，请重新确认")
            return await self.executor.run(rule, payload, blocking=blocking)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 用户脚本/HTTP 的意外失败不该冒泡到 Agent 主流程
            return ExecutionResult(error=f"{type(exc).__name__}: {exc}")

    def _spawn(self, rule: Rule, payload: Payload) -> None:
        task = asyncio.create_task(self._run_async(rule, payload))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _run_async(self, rule: Rule, payload: Payload) -> None:
        try:
            outcome = await self._execute(rule, payload, False)
        except asyncio.CancelledError:
            # 退出时被 cancel_pending 取消：这不是失败，only_once 的占位保留。
            raise
        if outcome.error:
            self._log_failure(rule, outcome.error)
            if rule.only_once:
                self._fired.discard(rule.name)
        if outcome.prompt:
            self._deferred_prompts.append(outcome.prompt)

    @staticmethod
    def _log_failure(rule: Rule, reason: str) -> None:
        print(f"[hook {rule.name}] {rule.event} failed: {reason}", file=sys.stderr)
