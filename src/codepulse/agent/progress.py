"""Detect repeated tool evidence without treating longer tasks as stalled."""
from collections import deque
from hashlib import sha256
import json

from ..llm import ToolCallComplete, ToolResultBlock


class ToolProgress:
    # Status polling is explicitly supported by these asynchronous task tools.
    POLL_TOOLS = frozenset({'TaskGet', 'TaskList'})

    def __init__(self):
        self.recent = deque(maxlen=8)
        self.stale_rounds = 0

    def observe(self, calls: list[ToolCallComplete], results: list[ToolResultBlock]) -> int:
        by_id = {result.tool_use_id: result for result in results}
        evidence = set()
        for call in calls:
            result = by_id.get(call.tool_id)
            if result is None:
                continue
            payload = json.dumps([call.tool_name, call.arguments, result.content,
                                  result.is_error, vars(result.image) if result.image else None],
                                 sort_keys=True, ensure_ascii=False)
            evidence.add(sha256(payload.encode('utf-8')).digest())
        known = set().union(*self.recent)
        polling = any(call.tool_name in self.POLL_TOOLS for call in calls)
        self.stale_rounds = self.stale_rounds + 1 if evidence and evidence <= known and not polling else 0
        self.recent.append(evidence)
        return self.stale_rounds
