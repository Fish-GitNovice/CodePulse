"""Detect repeated tool evidence without treating longer tasks as stalled."""
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any
from urllib.parse import urlsplit

from ..llm import ToolCallComplete, ToolResultBlock


@dataclass(frozen=True)
class StallPolicy:
    stale_rounds: int = 5
    failure_rounds: int = 4
    # Preview startup can involve process and port readiness; allow more attempts.
    preview_failures: int = 6
    repeated_failures: int = 5
    # Global ceiling when workspace edits interleave with the same recurring failure.
    repeated_failures_cap: int = 10
    # Pure status polling is exempt from stale_rounds, but still bounded.
    poll_rounds: int = 20
    # Unedited shell probing after run failures (prevents command-variation bypasses).
    unedited_run_probes: int = 5
    stale_warning: int = 3
    failure_warning: int = 2
    preview_warning: int = 3
    repeated_warning: int = 3
    poll_warning: int = 12
    unedited_run_warning: int = 3
    discovery_rounds: int = 5
    discovery_warning: int = 2
    discovery_misses: int = 8

    def __post_init__(self) -> None:
        if type(self.discovery_misses) is not int or self.discovery_misses < 1:
            raise ValueError("discovery_misses 必须为正整数")
        for stop_name, warn_name in (
            ('discovery_rounds', 'discovery_warning'),
            ('stale_rounds', 'stale_warning'),
            ('failure_rounds', 'failure_warning'),
            ('preview_failures', 'preview_warning'),
            ('repeated_failures', 'repeated_warning'),
            ('poll_rounds', 'poll_warning'),
            ('unedited_run_probes', 'unedited_run_warning'),
        ):
            stop = getattr(self, stop_name)
            warning = getattr(self, warn_name)
            if type(stop) is not int or type(warning) is not int or not 0 < warning <= stop:
                raise ValueError(
                    f'停滞阈值必须为正整数，且预警线不得超过停止线'
                    f'（{stop_name}={stop}, {warn_name}={warning}；调低阈值时请同时指定 {warn_name} 或使用 StallPolicy.with_limits()）。'
                )
        if type(self.repeated_failures_cap) is not int or self.repeated_failures_cap < self.repeated_failures:
            raise ValueError('停滞全局上限 repeated_failures_cap 必须为不小于 repeated_failures 的正整数。')

    @classmethod
    def with_limits(cls, **overrides: int) -> 'StallPolicy':
        """Construct a custom policy, clamping default warning thresholds to lowered stop limits."""
        base = cls()
        values: dict[str, int] = {name: getattr(base, name) for name in base.__dataclass_fields__}
        values.update(overrides)
        for stop_name, warn_name in (
            ('discovery_rounds', 'discovery_warning'),
            ('stale_rounds', 'stale_warning'),
            ('failure_rounds', 'failure_warning'),
            ('preview_failures', 'preview_warning'),
            ('repeated_failures', 'repeated_warning'),
            ('poll_rounds', 'poll_warning'),
            ('unedited_run_probes', 'unedited_run_warning'),
        ):
            if stop_name in overrides and warn_name not in overrides:
                values[warn_name] = min(values[warn_name], max(1, values[stop_name]))
        if 'repeated_failures' in overrides and 'repeated_failures_cap' not in overrides:
            values['repeated_failures_cap'] = max(values['repeated_failures_cap'], values['repeated_failures'] * 2)
        return cls(**values)


STALL = StallPolicy()

# 用户插话造成的步骤终止不是「模型卡住了」：把它们计进失败证据，会在用户连续补充时
# 误判成「反复失败/无进展」而提前收尾——恰恰是用户最需要它继续改的时候。
STEERING_CODES = frozenset({'user_steering_pending', 'user_steering_interrupted'})


def _payload(content: object) -> object:
    """Unwrap Result.to_content and command JSON, including timeout suffixes."""
    for _ in range(3):
        if not isinstance(content, str) or not content.lstrip().startswith('{'):
            break
        try:
            content, _ = json.JSONDecoder().raw_decode(content.lstrip())
        except (ValueError, TypeError):
            break
        if isinstance(content, dict) and 'is_error' in content and 'content' in content:
            content = content['content']
    return content


_VOLATILE_DIAG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b'), '<ts>'),
    (re.compile(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', re.I), '<uuid>'),
    (re.compile(r'\b(?:req(?:uest)?|trace|corr(?:elation)?|call|run|span|job|task|session)[-_]?id\s*[:=]\s*[\w.\-]+', re.I), '<req_id>'),
    (re.compile(r'\b(?:ts|timestamp|time|epoch|nonce|attempt|pid)\s*[:=]\s*\d+(?:\.\d+)?\b', re.I), '<num>'),
    (re.compile(r'\b(?:0x[0-9a-f]{6,}|[0-9a-f]{16,})\b', re.I), '<hex>'),
    (re.compile(r'\b\d{10,19}(?:\.\d+)?\b'), '<epoch>'),
)


def _normalize_diagnostic(text: str) -> str:
    for pattern, repl in _VOLATILE_DIAG_PATTERNS:
        text = pattern.sub(repl, text)
    return re.sub(r'\s+', ' ', text).strip()


def _failure_key(call: ToolCallComplete, result: ToolResultBlock) -> bytes | None:
    """Compare actual diagnostics, not the spelling of a failed invocation."""
    payload = _payload(result.content)
    scope = call.arguments.get('path', call.arguments.get('url', ''))
    url = call.arguments.get('url')
    if isinstance(url, str):
        try:
            parsed = urlsplit(url)
            if parsed.scheme in {'http', 'https'} and parsed.hostname:
                scope = (parsed.scheme, parsed.hostname, parsed.port, parsed.path or '/')
        except ValueError:
            pass
    if isinstance(payload, dict) and 'exit_code' in payload:
        parts = [payload.get('stderr') or '', payload.get('stdout') or '']
        diagnostic = '\n'.join(part if isinstance(part, str) else json.dumps(
            part, sort_keys=True, ensure_ascii=False) for part in parts)
        scope = payload.get('cwd', scope)
        # An empty grep result or a silent timeout is not proof that two
        # different commands failed for the same reason.
        if not diagnostic.strip():
            return None
    else:
        diagnostic = payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True, ensure_ascii=False)
    command = call.arguments.get('command')
    if isinstance(command, str) and command:
        diagnostic = diagnostic.replace(command, '<command>')
    if isinstance(url, str) and url:
        diagnostic = diagnostic.replace(url, '<url>')
    diagnostic = _normalize_diagnostic(diagnostic)
    if call.tool_name == 'web_fetch' and (
        '环境级不可恢复' in diagnostic
        or '无法直连读取任何外部网页正文' in diagnostic
        or 'fake-ip' in diagnostic.lower()
    ):
        # Environment-wide fetch blocks affect every external URL equally;
        # collapse distinct URLs into one failure key so retries stop fast.
        scope = 'env_web_fetch'
    return sha256(json.dumps([call.tool_name, scope, diagnostic], ensure_ascii=False).encode('utf-8')).digest()


_ADMIN_RECEIPT_TOOLS = frozenset({'deliver', 'update_plan', 'schedule_list', 'task_executions'})


def _routine_success(call: ToolCallComplete, result: ToolResultBlock) -> bool:
    if result.is_error or result.image is not None:
        return False
    # A successful write or check introduces work/evidence to review. Only
    # administrative delivery/bookkeeping receipts are inherently mechanical follow-ups.
    if call.tool_name in _ADMIN_RECEIPT_TOOLS:
        return True
    if call.tool_name == 'run':
        payload = _payload(result.content)
        output = payload.get('stdout') if isinstance(payload, dict) else None
        # Short output can still be new source code or diagnostic evidence.
        # Only silence and an unambiguous success receipt qualify here.
        receipt = (isinstance(output, str) and len(output) <= 1200
                   and (not output.strip() or re.fullmatch(
                       r'(?:BUILD SUCCESS(?:FUL)?|Tests run: \d+, Failures: 0, Errors: 0(?:, Skipped: \d+)?'
                       r'|\d+ passed(?:, \d+ skipped)? in [\d.]+s)', output.strip())))
        return (isinstance(payload, dict)
                and (payload.get('exit_code') == 0 or payload.get('exit_code_accepted') is True)
                and payload.get('output_complete') is not False and not payload.get('output_truncated')
                and not payload.get('timed_out') and not payload.get('stderr')
                and bool(receipt))
    return False


class ToolProgress:
    # Status polling is explicitly supported by these asynchronous task tools.
    POLL_TOOLS = frozenset({'TaskGet', 'TaskList', 'read_process'})

    def __init__(self, policy: StallPolicy | None = None):
        self.policy = policy or STALL
        self.recent: deque[set[bytes]] = deque(maxlen=32)
        self.stale_rounds = 0
        self.failures: deque[set[bytes]] = deque(maxlen=32)
        self.failure_rounds = 0
        self.completed = 0
        self.read_succeeded = False
        self.latest: deque[dict[str, str]] = deque(maxlen=4)
        self.routine_success = False
        self.has_new_result = False
        self.preview_failures = 0
        self._warning_due = False
        self.failure_counts: dict[bytes, int] = {}
        self.total_failure_counts: dict[bytes, int] = {}
        self.failure_actions: dict[bytes, set[bytes]] = {}
        self._failure_progress_streak: dict[bytes, int] = {}
        self._failure_edited: set[bytes] = set()
        self.repeated_failures = 0
        self.total_repeated_failures = 0
        self.poll_rounds = 0
        self.unedited_run_failures = 0
        self.unedited_run_probes = 0
        self._unedited_run_clean_streak = 0
        self._unedited_run_warned = False
        self._unedited_run_warned_at_probe: int | None = None
        self._unedited_run_last_failed = False
        self.discovery_rounds = 0
        self.discovery_misses = 0
        self._recovery_misses = 0
        self._found: set[bytes] = set()

    @property
    def discovery_exhausted(self) -> bool:
        return (self.discovery_rounds >= self.policy.discovery_rounds or
                (self.discovery_rounds >= self.policy.discovery_warning
                 and self.discovery_misses >= self.policy.discovery_misses))

    def reset_discovery(self) -> None:
        self.discovery_rounds = self.discovery_misses = 0
        self._recovery_misses = 0
        self._found.clear()

    @property
    def warning_due(self) -> bool:
        return self._warning_due

    @property
    def stalled(self) -> bool:
        # Exhausting broad search does not exhaust the task. Allow a change
        # of strategy, but keep a bound on fruitless follow-up probes.
        return (self._recovery_misses >= 2 or self.stale_rounds >= self.policy.stale_rounds or self.failure_rounds >= self.policy.failure_rounds
                or self.preview_failures >= self.policy.preview_failures
                or self.repeated_failures >= self.policy.repeated_failures
                or self.total_repeated_failures >= self.policy.repeated_failures_cap
                or self.poll_rounds >= self.policy.poll_rounds
                or (self._unedited_run_last_failed
                    and self._unedited_run_warned_at_probe is not None
                    and self.unedited_run_probes > self._unedited_run_warned_at_probe
                    and self.unedited_run_failures >= 2
                    and self.unedited_run_probes > self.unedited_run_failures
                    and self.unedited_run_probes >= self.policy.unedited_run_probes))

    def continuation_reminder(self) -> str:
        discovery = (
            f'\n资料定位连续 {self.discovery_rounds} 轮无新增证据，共 {self.discovery_misses} 次未命中或重复。'
            '空搜索不证明文件不存在。优先直接读取用户给的准确路径，或依据已有目录清单定位。'
            '不再猜文件名或向上级目录扩搜。缺少来源就说明已读、仍缺什么并一次询问。'
            if self.discovery_rounds >= self.policy.discovery_warning else '')
        recovery = ('\n已重复出现相同失败证据。先判断是参数/环境错误、访问限制、网络故障还是目标不存在；'
                    '使用读取日志、检查实际状态或其他可用来源取得新证据，再选择不同方案。'
                    '不要只换命令拼写、URL 参数或无关检查重置失败计数。'
                    '涉及发送、提交、删除或生成时，先确认原操作是否生效；无法核实则报告阻塞。'
                    if self.failure_rounds >= 1 or max(self.failure_counts.values(), default=0) >= 2 else '')
        unedited_run = ('\n在未修改任何文件的情况下已多次执行命令行试探并持续失败。'
                        '若缺失外部依赖、闭源模块或受权限/环境限制，请立即停止换命令探测或扫描宿主机，直接如实汇报阻塞原因。'
                        if self.unedited_run_failures >= 2 and self.unedited_run_probes >= self.policy.unedited_run_warning else '')
        preview = (f'\n本机预览启动/访问已失败至少 {self.policy.preview_warning} 次；先读取日志、确认入口和实际监听状态，'
                   '不要继续只换端口或命令写法。静态 HTML 使用 start_preview；'
                   '不能把启动进程退出码 0 当作服务探活成功。' if self.preview_failures >= self.policy.preview_warning else '')
        polling = (f'\n已连续轮询任务状态 {self.poll_rounds} 轮仍无新变化；先核对任务是否卡住或需要调整方案，不要无限等待。'
                   if self.poll_rounds >= self.policy.poll_warning else '')
        return (f'同一请求已收到 {self.completed} 次工具回执；最近回执（仅状态，不代表业务验收）：'
                + json.dumps(list(self.latest), ensure_ascii=False, separators=(',', ':'))
                + '\n按用户目标和回执继续，保留已完成步骤。进度汇报不结束任务。完成必要验证再交付，'
                  '写入只证明落盘。遇到真实阻碍或用户要求暂停时停下。' + discovery + recovery + unedited_run + preview + polling)

    def observe(self, calls: list[ToolCallComplete], results: list[ToolResultBlock]) -> int:
        from .runner_helpers import result_code_from_content

        self.has_new_result = False
        previous_failures = self.failure_rounds
        by_id = {result.tool_use_id: result for result in results}
        evidence = set()
        failures = set()
        new_success = False
        round_edited = False
        round_non_preview_run = False
        round_non_preview_run_failed = False
        round_non_preview_all_failed = True
        known = set().union(*self.recent)
        routine = []
        current_failures: set[bytes] = set()
        misses = 0
        discovered = False
        for call in calls:
            result = by_id.get(call.tool_id)
            if result is None:
                continue
            unwrapped = _payload(result.content)
            if isinstance(unwrapped, dict) and unwrapped.get('code') in STEERING_CODES:
                # 被补充打断 / 让路：既不记成功也不算失败，交给模型重新规划。
                continue
            preview_probe = (
                call.tool_name in {'start_preview', 'open_preview', 'browser'}
                or (call.tool_name == 'run' and bool(re.search(
                    r'\b(?:curl|Invoke-WebRequest|Invoke-RestMethod)\b[^\n]*https?://(?:localhost|127\.0\.0\.1)',
                    str(call.arguments.get('command', '')), re.I)))
            )
            local_preview = (
                call.tool_name == 'start_preview'
                or (call.tool_name in {'open_preview', 'browser'} and bool(re.search(
                    r'https?://(?:localhost|127\.0\.0\.1|\[::1\])(?=[:/]|$)',
                    str(call.arguments.get('url', '')), re.I)))
                or (call.tool_name == 'run' and bool(re.search(
                    r'\bhttp\.server\b|\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:dev|start)\b',
                    str(call.arguments.get('command', '')), re.I)))
                or (call.tool_name == 'run' and preview_probe)
            )
            if local_preview:
                if result.is_error:
                    self.preview_failures += 1
                elif preview_probe:
                    self.preview_failures = 0
            elif call.tool_name == 'run':
                round_non_preview_run = True
                if result.is_error:
                    round_non_preview_run_failed = True
                else:
                    round_non_preview_all_failed = False
            image_token: Any = None
            if result.image is not None:
                img = result.image
                img_digest = sha256(img.data.encode('utf-8')).digest() if len(img.data) > 4096 else img.data
                image_token = [img.media_type, img.name, len(img.data),
                               img_digest.hex() if isinstance(img_digest, bytes) else img_digest]
            content = result.content
            if call.tool_name in {'TaskGet', 'TaskList'} and isinstance(content, str):
                try:
                    rows = json.loads(content)
                except (ValueError, RecursionError):
                    pass  # A plain diagnostic is itself evidence.
                else:
                    for row in (rows if isinstance(rows, list) else [rows]):
                        if isinstance(row, dict) and 'status' in row:
                            row.pop('duration', None)
                    content = json.dumps(rows, sort_keys=True, ensure_ascii=False)
            payload = json.dumps([call.tool_name, call.arguments, content,
                                  result.is_error, image_token],
                                 sort_keys=True, ensure_ascii=False)
            key = sha256(payload.encode('utf-8')).digest()
            evidence.add(key)
            # A different spelling of the query isn't new evidence. Count
            # distinct failed paths together, but allow a mixed parallel batch
            # with real results to advance, independent of completion order.
            empty = False
            fresh = call.tool_name not in _ADMIN_RECEIPT_TOOLS
            if call.tool_name in {'find', 'search', 'read'}:
                text = result.content.strip()
                empty = (not text or (call.tool_name != 'read' and text.startswith('未找到匹配')))
                evidence_id = sha256(text.encode('utf-8')).digest() if call.tool_name != 'read' else key
                # A first cache receipt is a new observation. Identical receipts
                # on the same path are already covered by evidence_id.
                if result.is_error or empty or evidence_id in self._found:
                    misses += 1
                    fresh = False
                else:
                    self._found.add(evidence_id)
                    discovered = True
                    # The first cache hit counts for loop detection, but has
                    # no new file contents to report to the user.
                    if call.tool_name == 'read' and 'already_read' in text:
                        fresh = result_code_from_content(text) != 'already_read'
            new_ok = not result.is_error and not empty and key not in known and call.tool_name not in self.POLL_TOOLS
            new_success |= new_ok
            self.has_new_result |= new_ok and fresh
            if new_ok and call.tool_name in {'write', 'edit', 'apply_patch'}:
                round_edited = True
            if result.is_error:
                failure = _failure_key(call, result)
                if failure is not None:
                    failures.add(failure)
                    current_failures.add(failure)
                    self.failure_actions.setdefault(failure, set()).add(self._action_key(call))
            else:
                action = self._action_key(call)
                for failure, actions in list(self.failure_actions.items()):
                    if action in actions:
                        self.failure_counts.pop(failure, None)
                        self.total_failure_counts.pop(failure, None)
                        self.failure_actions.pop(failure, None)
                        self._failure_progress_streak.pop(failure, None)
                        self._failure_edited.discard(failure)
            routine.append(_routine_success(call, result))
            self.completed += 1
            if call.tool_name == 'read' and not result.is_error:
                self.read_succeeded = True
            self.latest.append({'tool': call.tool_name, 'id': call.tool_id[:80],
                                'status': 'error' if result.is_error else 'ok'})
        if round_edited:
            self.reset_discovery()
        elif discovered or self.has_new_result:
            self.discovery_rounds = self.discovery_misses = 0
            self._recovery_misses = 0
        elif misses:
            if self.discovery_exhausted:
                self._recovery_misses += 1
            self.discovery_rounds += 1
            self.discovery_misses += misses
        if round_edited:
            self._failure_edited.update(self.failure_counts)
            self.unedited_run_failures = 0
            self.unedited_run_probes = 0
            self._unedited_run_clean_streak = 0
            self._unedited_run_warned = False
            self._unedited_run_warned_at_probe = None
            self._unedited_run_last_failed = False
        elif round_non_preview_run:
            if round_non_preview_all_failed:
                self.unedited_run_failures += 1
                self.unedited_run_probes += 1
                self._unedited_run_clean_streak = 0
                self._unedited_run_last_failed = True
            else:
                self._unedited_run_last_failed = False
                if self.unedited_run_failures >= 1:
                    if new_success and not round_non_preview_run_failed:
                        self._unedited_run_clean_streak += 1
                    else:
                        self._unedited_run_clean_streak = 0
                    if self._unedited_run_clean_streak >= 3:
                        # Three consecutive error-free run rounds with fresh output prove the
                        # agent recovered from earlier transient shell errors (e.g. read-only audits).
                        self.unedited_run_failures = 0
                        self.unedited_run_probes = 0
                        self._unedited_run_clean_streak = 0
                        self._unedited_run_warned = False
                        self._unedited_run_warned_at_probe = None
                    else:
                        self.unedited_run_probes += 1
        for failure in current_failures:
            self.total_failure_counts[failure] = self.total_failure_counts.pop(failure, 0) + 1
            self._failure_progress_streak[failure] = 0
            if round_edited or failure in self._failure_edited:
                self._failure_edited.discard(failure)
                self.failure_counts[failure] = self.failure_counts.pop(failure, 1)
            else:
                # Unrelated successful reads cannot erase a recurring failure;
                # parallel duplicates in the same round also count once.
                self.failure_counts[failure] = self.failure_counts.pop(failure, 0) + 1
        all_poll = bool(calls) and all(call.tool_name in self.POLL_TOOLS for call in calls)
        stale = bool(evidence and evidence <= known)
        self.stale_rounds = self.stale_rounds + 1 if stale and not all_poll else 0
        self.poll_rounds = self.poll_rounds + 1 if stale and all_poll else 0
        if new_success:
            self.failures.clear()
            self.failure_rounds = 0
            # Long-running tasks making sustained independent progress should
            # gradually decay stale sporadic failures instead of tripping much later.
            for failure in list(self.failure_counts):
                if failure in current_failures:
                    continue
                streak = self._failure_progress_streak.get(failure, 0) + 1
                self._failure_progress_streak[failure] = streak
                if streak >= (2 if round_edited else 4):
                    remaining = self.failure_counts[failure] - 1
                    if remaining <= 0:
                        self.failure_counts.pop(failure, None)
                        self.total_failure_counts.pop(failure, None)
                        self.failure_actions.pop(failure, None)
                        self._failure_progress_streak.pop(failure, None)
                        self._failure_edited.discard(failure)
                    else:
                        self.failure_counts[failure] = remaining
                        self._failure_progress_streak[failure] = 0
        elif failures:
            known_failures = set().union(*self.failures)
            self.failure_rounds = self.failure_rounds + 1 if failures <= known_failures else 0
        if failures:
            self.failures.append(failures)
        while len(self.failure_counts) > 32:
            oldest = next(iter(self.failure_counts))
            self.failure_counts.pop(oldest)
            self.total_failure_counts.pop(oldest, None)
            self.failure_actions.pop(oldest, None)
            self._failure_progress_streak.pop(oldest, None)
            self._failure_edited.discard(oldest)
        self.repeated_failures = max((self.failure_counts.get(key, 0) for key in current_failures), default=0)
        self.total_repeated_failures = max((self.total_failure_counts.get(key, 0) for key in current_failures), default=0)
        unedited_run_warning_now = (
            self.unedited_run_failures >= 2
            and self.unedited_run_probes >= self.policy.unedited_run_warning
            and not self._unedited_run_warned
        )
        if unedited_run_warning_now:
            self._unedited_run_warned = True
            self._unedited_run_warned_at_probe = self.unedited_run_probes
        # Discovery already injects its own scoped guidance. Do not also
        # schedule a second, generic stale-tool warning for the same receipts.
        self._warning_due = (self.stale_rounds == self.policy.stale_warning
                             or self.repeated_failures == self.policy.repeated_warning
                             or (self.total_repeated_failures == self.policy.repeated_failures
                                 and self.repeated_failures < self.policy.repeated_warning)
                             or self.poll_rounds == self.policy.poll_warning
                             or unedited_run_warning_now
                             or (self.failure_rounds == self.policy.failure_warning
                                 and previous_failures != self.policy.failure_warning))
        self.routine_success = bool(routine) and len(routine) == len(calls) and all(routine) and not self.stalled
        self.recent.append(evidence)
        return self.stale_rounds

    @staticmethod
    def _action_key(call: ToolCallComplete) -> bytes:
        return sha256(json.dumps([call.tool_name, call.arguments], sort_keys=True,
                                 ensure_ascii=False).encode('utf-8')).digest()
