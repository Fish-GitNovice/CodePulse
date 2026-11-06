"""把阻塞的文档/验证工作丢到线程里，并保证取消能传到线程内部。

单独一个小模块是为了让 ``deliver`` / ``verification`` 这类"只需要这个辅助函数"
的工具不用导入 ``documents``——后者会连带拉起 Pillow 与文档图像栈，
而这些在注册工具时一次都用不到。
"""
from __future__ import annotations

import asyncio
from threading import Event
from typing import Callable, TypeVar

T = TypeVar('T')


async def _background(function: Callable[[Event], T]) -> T:
    cancelled = Event()
    try:
        return await asyncio.to_thread(function, cancelled)
    except asyncio.CancelledError:
        cancelled.set()
        raise
