"""Scoped read/stop tools for background shell tasks started by ``run(run_in_background=true)``."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from ..background import background_hub, current_scope
from .base import BaseTool, Result

MAX_WAIT_SECONDS = 15.0
DEFAULT_MAX_BYTES = 32_768
MAX_READ_BYTES = 65_536
MIN_READ_BYTES = 256


class ReadProcess(BaseTool):
    name = "read_process"
    description = (
        "读取当前会话通过 run(run_in_background=true) 启动的后台进程增量输出与状态。"
        "支持按单调绝对字节偏移 offset 增量拉取（带 256 KB 固定头部与 1.75 MB 滚动尾部缓冲），"
        "以及最多 15 秒的 wait_seconds 等待新输出或进程退出；仅能读取当前会话启动的后台任务。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "terminal_id": {"type": "string", "description": "run(run_in_background=true) 返回的后台任务 ID"},
            "offset": {"type": "integer", "minimum": 0, "description": "从该绝对字节偏移之后读取新输出（默认 0）"},
            "wait_seconds": {
                "type": "number",
                "minimum": 0,
                "maximum": MAX_WAIT_SECONDS,
                "description": "可选：若暂无新输出且进程仍在运行，最多阻塞等待多少秒（0–15，默认 0）",
            },
            "max_chars": {
                "type": "integer",
                "minimum": MIN_READ_BYTES,
                "maximum": MAX_READ_BYTES,
                "description": "可选：本次最多读取的字节窗口上限（256–65536，默认 32768）",
            },
        },
        "required": ["terminal_id"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False
    timeout = MAX_WAIT_SECONDS + 15.0

    async def _execute(self, args: dict[str, Any]) -> Result:
        terminal_id = str(args["terminal_id"]).strip()
        if not terminal_id:
            return Result("terminal_id 不能为空", True, "invalid_arguments")
        offset = int(args.get("offset", 0) or 0)
        wait_seconds = min(MAX_WAIT_SECONDS, max(0.0, float(args.get("wait_seconds", 0.0) or 0.0)))
        max_bytes = min(MAX_READ_BYTES, max(MIN_READ_BYTES, int(args.get("max_chars", DEFAULT_MAX_BYTES) or DEFAULT_MAX_BYTES)))
        scope = current_scope()
        window = await asyncio.to_thread(
            background_hub().read_window,
            terminal_id,
            offset,
            max_bytes=max_bytes,
            wait_seconds=wait_seconds,
            scope=scope,
        )
        if window is None:
            return Result(
                json.dumps(
                    {
                        "terminal_id": terminal_id,
                        "error": "未找到当前会话下的对应后台进程（可能不存在、已被清理或属于其他会话）。",
                    },
                    ensure_ascii=False,
                ),
                True,
                "process_not_found",
            )
        encoded = json.dumps(window, ensure_ascii=False)
        return Result(
            encoded,
            False,
            "ok",
            truncated=bool(window.get("truncated")),
            raw_size=int(window.get("total_bytes", 0)),
            returned_size=len(encoded),
        )


class KillProcess(BaseTool):
    name = "kill_process"
    description = (
        "终止当前会话通过 run(run_in_background=true) 启动的后台进程树。"
        "仅作用于当前会话的 terminal_id，不能终止其他会话或任意系统 PID。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "terminal_id": {"type": "string", "description": "要终止的后台任务 ID"},
        },
        "required": ["terminal_id"],
        "additionalProperties": False,
    }
    read_only = False
    requires_permission = True
    timeout = 15.0

    async def _execute(self, args: dict[str, Any]) -> Result:
        terminal_id = str(args["terminal_id"]).strip()
        if not terminal_id:
            return Result("terminal_id 不能为空", True, "invalid_arguments")
        scope = current_scope()
        outcome = await asyncio.to_thread(
            background_hub().cancel_scoped,
            terminal_id,
            scope=scope,
        )
        view = background_hub().get(terminal_id)
        payload: dict[str, Any] = {
            "terminal_id": terminal_id,
            "outcome": outcome,
        }
        if view is not None:
            payload["status"] = view.status
            payload["exit_code"] = view.exit_code
        if outcome == "not_found":
            payload["error"] = "未找到当前会话下的对应后台进程，未执行终止。"
            return Result(json.dumps(payload, ensure_ascii=False), True, "process_not_found")
        if outcome == "cancel_failed":
            payload["error"] = "终止后台进程失败，请核对进程状态。"
            return Result(json.dumps(payload, ensure_ascii=False), True, "cancel_failed")
        return Result(json.dumps(payload, ensure_ascii=False), False, "ok")


__all__ = ["KillProcess", "ReadProcess"]
