"""独立搜索进程：纯 JSON 输入/输出，不执行模型代码或命令。"""
import json
import sys
from dataclasses import asdict

from .base import truncate
from .search import grep_sync

if __name__ == "__main__":
    result = grep_sync(json.loads(sys.stdin.buffer.read().decode("utf-8")))
    result.content = truncate(result.content)
    sys.stdout.buffer.write(json.dumps(asdict(result), ensure_ascii=False).encode("utf-8"))
