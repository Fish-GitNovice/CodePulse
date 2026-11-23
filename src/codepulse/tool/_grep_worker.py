"""独立搜索进程：纯 JSON 输入/输出，不执行模型代码或命令。"""
import json
import sys
from dataclasses import asdict

from .base import truncate
from .search import grep_sync
from .search_worker import MAX_PACKET_BYTES


def serve() -> None:
    while raw := sys.stdin.buffer.readline(MAX_PACKET_BYTES + 1):
        if len(raw) > MAX_PACKET_BYTES or not raw.endswith(b'\n'):
            return
        payload = json.loads(raw)
        result = grep_sync(payload['args'], files=payload['files'])
        result.content = truncate(result.content)
        sys.stdout.buffer.write(json.dumps(asdict(result), ensure_ascii=False).encode('utf-8') + b'\n')
        sys.stdout.buffer.flush()

if __name__ == "__main__":
    if '--serve' in sys.argv:
        serve()
    else:
        result = grep_sync(json.loads(sys.stdin.buffer.read().decode("utf-8")))
        result.content = truncate(result.content)
        sys.stdout.buffer.write(json.dumps(asdict(result), ensure_ascii=False).encode("utf-8"))
