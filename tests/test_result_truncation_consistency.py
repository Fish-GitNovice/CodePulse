"""工具结果只走一个截断口径（审计 P2-3）。

`limit_result` 会归档全文并给出合法预览信封；裸 `truncate()` 砍完就丢，
只应出现在重跑即可取回的场景（grep 子进程、通知文案）。
"""
import asyncio
import json

from codepulse.mcp.client import MCPClient
from codepulse.tool.base import MAX_CONTENT, limit_result, truncate


def test_mcp_result_body_is_left_intact_for_the_shared_result_limiter():
    huge = json.dumps({'items': ['x' * 512] * (MAX_CONTENT // 512 + 16)})
    result = MCPClient._finalize_tool_result(
        object.__new__(MCPClient), {}, [huge], None, [], 0, None,
    )
    assert len(result.content) == len(huge)

    limited = asyncio.run(limit_result(result))
    assert limited.truncated is True
    assert limited.returned_size <= MAX_CONTENT
    envelope = json.loads(limited.content)
    assert envelope['truncated'] is True and envelope['original_size'] == len(huge)
    assert envelope['preview']


def test_truncate_stays_a_plain_slice_for_fields_that_can_be_recomputed():
    assert truncate('abc', 3) == 'abc'
    clipped = truncate('abcdef', 3)
    assert clipped == 'abc\n[truncated]'
    assert 'archive_path' not in clipped
