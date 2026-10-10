"""TUI 测试的显式同步点：等「真实条件成立」，而不是等「一个 tick」。

`await pilot.pause()`（不带 delay）内部是 textual 的 `wait_for_idle(0)`，等的是
UI 自己的消息泵空下来；一个正阻塞在线程池里的任务对它不可见。于是只要被测路径
多出一个 `await`（例如 `Agent` 把 `gather_environment` 的 `git status` 子进程挪进
`asyncio.to_thread` 以免卡住共享事件循环），`pause()` 就会在 provider 还没被调用
时就返回——断言随之抢跑。

这里改成条件轮询：带上真实 delay 反复泵事件，直到 `ready()` 成立。结论是「等到
了」还是「超时了」，由调用方自己断言，超时不会伪装成通过。

写 `ready()` 有个要点：**判据要落在真正的终态上，别把「刚出现」当成「已就绪」**。
本轮踩过两次——`InlinePermission` 的节点先进 DOM、内容等 `on_mount` 才填，所以
`len(app.query(InlinePermission)) == 1` 会早一个消息周期成立（`render().plain` 还是
空串）；滚动类判据则必须直接等布局结果（`scroll_y > 0`），而不是等某个状态变量。
判据弱于断言，就会把竞态留给下一行 `assert`。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

DEFAULT_TIMEOUT = 5.0

# 步长不能太小。实测 10ms 会饿死 textual 的刷新/布局周期：`Transcript._follow` 用
# `call_after_refresh` 排的跟随滚动一直落不了地（同一用例 2/4 失败），等到超时都
# 没滚下去；20ms / 50ms 均 4/4 通过。这里的每个 `ready()` 判据等的都是"稳定终态"，
# 不需要毫秒级分辨率，所以取一个对布局友好的步长。
_STEP = 0.05


async def settle(pilot: Any, ready: Callable[[], bool], *, timeout: float = DEFAULT_TIMEOUT) -> bool:
    """泵事件直到 `ready()` 为真；返回是否在超时前成立。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if ready():
            return True
        if loop.time() >= deadline:
            return False
        await pilot.pause(_STEP)
