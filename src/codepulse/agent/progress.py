"""Detect repeated tool evidence without treating longer tasks as stalled."""
from collections import deque
from hashlib import sha256
import json
import re

from ..llm import ToolCallComplete, ToolResultBlock


def _payload(content):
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


def _failure_key(call, result):
    """Compare actual diagnostics, not the spelling of a failed invocation."""
    payload = _payload(result.content)
    scope = call.arguments.get('path', call.arguments.get('url', ''))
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
    diagnostic = re.sub(r'\s+', ' ', diagnostic).strip()
    return sha256(json.dumps([call.tool_name, scope, diagnostic], ensure_ascii=False).encode('utf-8')).digest()


def _routine_success(call, result):
    if result.is_error or result.image is not None:
        return False
    # A successful write or check introduces work/evidence to review. Only
    # administrative delivery receipts are inherently mechanical follow-ups.
    if call.tool_name == 'deliver':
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

    def __init__(self):
        self.recent = deque(maxlen=8)
        self.stale_rounds = 0
        self.failures = deque(maxlen=8)
        self.failure_rounds = 0
        self.completed = 0
        self.latest = deque(maxlen=4)
        self.routine_success = False
        self.preview_failures = 0
        self._warning_due = False

    @property
    def warning_due(self):
        return self._warning_due

    @property
    def stalled(self):
        return self.stale_rounds >= 5 or self.failure_rounds >= 4 or self.preview_failures >= 6

    def continuation_reminder(self):
        preview = ('\n本机预览启动/访问已失败至少三次；先读取日志、确认入口和实际监听状态，'
                   '不要继续只换端口或命令写法。静态 HTML 使用 start_preview；'
                   '不能把启动进程退出码 0 当作服务探活成功。' if self.preview_failures >= 3 else '')
        return (f'同一请求已收到 {self.completed} 次工具回执；最近回执（仅状态，不代表业务验收）：'
                + json.dumps(list(self.latest), ensure_ascii=False, separators=(',', ':'))
                + '\n直接依据工具结果执行下一步或交付结论；保留已有进度，不重新复述用户需求和完整计划。'
                  '写入成功只代表文件已保存；检查与交互验收仍需根据用户目标继续，'
                  '不能将工具成功当作成品质量通过。' + preview)

    def observe(self, calls: list[ToolCallComplete], results: list[ToolResultBlock]) -> int:
        previous_failures = self.failure_rounds
        by_id = {result.tool_use_id: result for result in results}
        evidence = set()
        failures = set()
        new_success = False
        known = set().union(*self.recent)
        routine = []
        for call in calls:
            result = by_id.get(call.tool_id)
            if result is None:
                continue
            local_preview = (call.tool_name == 'start_preview' or
                             (call.tool_name in {'open_preview', 'browser'} and re.search(
                                 r'https?://(?:localhost|127\.0\.0\.1|\[::1\])(?=[:/]|$)',
                                 str(call.arguments.get('url', '')), re.I)) or
                             (call.tool_name == 'run' and re.search(
                                 r'\bhttp\.server\b|\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:dev|start)\b'
                                 r'|\b(?:curl|Invoke-WebRequest|Invoke-RestMethod)\b[^\n]*https?://(?:localhost|127\.0\.0\.1)',
                                 str(call.arguments.get('command', '')), re.I)))
            if local_preview:
                if result.is_error:
                    self.preview_failures += 1
                elif call.tool_name in {'start_preview', 'open_preview', 'browser'}:
                    self.preview_failures = 0
            payload = json.dumps([call.tool_name, call.arguments, result.content,
                                  result.is_error, vars(result.image) if result.image else None],
                                 sort_keys=True, ensure_ascii=False)
            key = sha256(payload.encode('utf-8')).digest()
            evidence.add(key)
            new_success |= not result.is_error and key not in known and call.tool_name not in self.POLL_TOOLS
            if result.is_error:
                failure = _failure_key(call, result)
                if failure is not None:
                    failures.add(failure)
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
        self._warning_due = self.stale_rounds == 3 or (self.failure_rounds == 2 and previous_failures != 2)
        self.routine_success = bool(routine) and len(routine) == len(calls) and all(routine) and not self.stalled
        self.recent.append(evidence)
        return self.stale_rounds
