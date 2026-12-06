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
    stale_warning: int = 3
    failure_warning: int = 2
    preview_warning: int = 3
    repeated_warning: int = 3

    def __post_init__(self) -> None:
        for stop, warning in ((self.stale_rounds, self.stale_warning),
                              (self.failure_rounds, self.failure_warning),
                              (self.preview_failures, self.preview_warning),
                              (self.repeated_failures, self.repeated_warning)):
            if (type(stop) is not int or type(warning) is not int or not 0 < warning <= stop):
                raise ValueError('停滞阈值必须为正整数，且预警线不得超过停止线。')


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
    diagnostic = re.sub(r'\s+', ' ', diagnostic).strip()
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
    POLL_TOOLS = frozenset({'TaskGet', 'TaskList'})

    def __init__(self, policy: StallPolicy | None = None):
        self.policy = policy or STALL
        self.recent: deque[set[bytes]] = deque(maxlen=8)
        self.stale_rounds = 0
        self.failures: deque[set[bytes]] = deque(maxlen=8)
        self.failure_rounds = 0
        self.completed = 0
        self.latest: deque[dict[str, str]] = deque(maxlen=4)
        self.routine_success = False
        self.preview_failures = 0
        self._warning_due = False
        self.failure_counts: dict[bytes, int] = {}
        self.failure_actions: dict[bytes, set[bytes]] = {}
        self.repeated_failures = 0

    @property
    def warning_due(self) -> bool:
        return self._warning_due

    @property
    def stalled(self) -> bool:
        return (self.stale_rounds >= self.policy.stale_rounds or self.failure_rounds >= self.policy.failure_rounds
                or self.preview_failures >= self.policy.preview_failures
                or self.repeated_failures >= self.policy.repeated_failures)

    def continuation_reminder(self) -> str:
        recovery = ('\n已重复出现相同失败证据。先判断是参数/环境错误、访问限制、网络故障还是目标不存在；'
                    '使用读取日志、检查实际状态或其他可用来源取得新证据，再选择不同方案。'
                    '不要只换命令拼写、URL 参数或无关检查重置失败计数。'
                    '涉及发送、提交、删除或生成时，先确认原操作是否生效；无法核实则报告阻塞。'
                    if self.failure_rounds >= 1 or max(self.failure_counts.values(), default=0) >= 2 else '')
        preview = (f'\n本机预览启动/访问已失败至少 {self.policy.preview_warning} 次；先读取日志、确认入口和实际监听状态，'
                   '不要继续只换端口或命令写法。静态 HTML 使用 start_preview；'
                   '不能把启动进程退出码 0 当作服务探活成功。' if self.preview_failures >= self.policy.preview_warning else '')
        return (f'同一请求已收到 {self.completed} 次工具回执；最近回执（仅状态，不代表业务验收）：'
                + json.dumps(list(self.latest), ensure_ascii=False, separators=(',', ':'))
                + '\n直接依据工具结果继续执行下一步，直到本轮已授权目标与必要验证全部完成再交付结论；'
                  '还有明确未完成项或已知缺陷时不要中途停下询问是否继续，也不要因担心上下文长度自行收尾（历史压缩由应用自动处理）。'
                  '保留已有进度，不重新复述用户需求和完整计划。'
                  '写入成功只代表文件已保存；检查与交互验收仍需根据用户目标继续，'
                  '不能将工具成功当作成品质量通过。' + recovery + preview)

    def observe(self, calls: list[ToolCallComplete], results: list[ToolResultBlock]) -> int:
        previous_failures = self.failure_rounds
        by_id = {result.tool_use_id: result for result in results}
        evidence = set()
        failures = set()
        new_success = False
        known = set().union(*self.recent)
        routine = []
        current_failures = set()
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
            image_token: Any = None
            if result.image is not None:
                img = result.image
                img_digest = sha256(img.data.encode('utf-8')).digest() if len(img.data) > 4096 else img.data
                image_token = [img.media_type, img.name, len(img.data),
                               img_digest.hex() if isinstance(img_digest, bytes) else img_digest]
            payload = json.dumps([call.tool_name, call.arguments, result.content,
                                  result.is_error, image_token],
                                 sort_keys=True, ensure_ascii=False)
            key = sha256(payload.encode('utf-8')).digest()
            evidence.add(key)
            new_success |= not result.is_error and key not in known and call.tool_name not in self.POLL_TOOLS
            if result.is_error:
                failure = _failure_key(call, result)
                if failure is not None:
                    failures.add(failure)
                    current_failures.add(failure)
                    # Unrelated successful reads cannot erase a recurring
                    # failure. Only a success of the failed action clears it.
                    self.failure_counts[failure] = self.failure_counts.get(failure, 0) + 1
                    self.failure_actions.setdefault(failure, set()).add(self._action_key(call))
            else:
                action = self._action_key(call)
                for failure, actions in list(self.failure_actions.items()):
                    if action in actions:
                        self.failure_counts.pop(failure, None)
                        self.failure_actions.pop(failure, None)
            routine.append(_routine_success(call, result))
            self.completed += 1
            self.latest.append({'tool': call.tool_name, 'id': call.tool_id[:80],
                                'status': 'error' if result.is_error else 'ok'})
        polling = any(call.tool_name in self.POLL_TOOLS for call in calls)
        self.stale_rounds = self.stale_rounds + 1 if evidence and evidence <= known and not polling else 0
        if new_success:
            self.failures.clear()
            self.failure_rounds = 0
        elif failures:
            known_failures = set().union(*self.failures)
            self.failure_rounds = self.failure_rounds + 1 if failures <= known_failures else 0
        if failures:
            self.failures.append(failures)
        while len(self.failure_counts) > 32:
            oldest = next(iter(self.failure_counts))
            self.failure_counts.pop(oldest)
            self.failure_actions.pop(oldest, None)
        self.repeated_failures = max((self.failure_counts.get(key, 0) for key in current_failures), default=0)
        self._warning_due = (self.stale_rounds == self.policy.stale_warning
                             or self.repeated_failures == self.policy.repeated_warning
                             or (self.failure_rounds == self.policy.failure_warning
                                 and previous_failures != self.policy.failure_warning))
        self.routine_success = bool(routine) and len(routine) == len(calls) and all(routine) and not self.stalled
        self.recent.append(evidence)
        return self.stale_rounds

    @staticmethod
    def _action_key(call: ToolCallComplete) -> bytes:
        return sha256(json.dumps([call.tool_name, call.arguments], sort_keys=True,
                                 ensure_ascii=False).encode('utf-8')).digest()
