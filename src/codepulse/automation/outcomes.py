"""Shared automation outcomes for history, notification routing and continuation."""

RUN_STATES = {'queued': '排队中', 'running': '执行中', 'completed': '已完成', 'partial': '部分完成', 'failed': '失败',
              'needs_attention': '需要处理', 'missed': '已错过', 'interrupted': '已中断',
              'skipped': '已跳过', 'timeout': '超时'}


RESUMABLE = frozenset({'interrupted', 'timeout', 'partial', 'needs_attention', 'failed'})


def notification_kind(status: str) -> str:
    if status == 'completed':
        return 'schedule'
    if status == 'needs_attention':
        return 'waiting'
    if status == 'skipped':
        return 'skipped'
    # Includes missed runs and unknown states. Never silently report success.
    return 'error'
