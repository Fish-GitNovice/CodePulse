"""独立搜索进程：纯 JSON 输入/输出，不执行模型代码或命令。"""
import json
import sys
from dataclasses import asdict

from .base import MAX_CONTENT, Result, _limit_large_result
from .search import grep_sync
from .search_worker import MAX_PACKET_BYTES


def _bound(result: Result) -> Result:
    result.raw_size = len(result.content)
    if len(result.content) > MAX_CONTENT:
        _limit_large_result(result)
    result.returned_size = len(result.content)
    return result


def serve() -> None:
    while raw := sys.stdin.buffer.readline(MAX_PACKET_BYTES + 1):
        if len(raw) > MAX_PACKET_BYTES or not raw.endswith(b'\n'):
            return
        payload = json.loads(raw)
        result = _bound(grep_sync(payload['args'], files=payload['files']))
        sys.stdout.buffer.write(json.dumps(asdict(result), ensure_ascii=False).encode('utf-8') + b'\n')
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    if '--serve' in sys.argv:
        serve()
    else:
        result = _bound(grep_sync(json.loads(sys.stdin.buffer.read().decode("utf-8"))))
        sys.stdout.buffer.write(json.dumps(asdict(result), ensure_ascii=False).encode("utf-8"))
