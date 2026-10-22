"""读写与唯一匹配编辑；文件操作在线程中执行，界面保持响应。"""
from __future__ import annotations

import asyncio
from typing import Any

from .base import BaseTool, MAX_CONTENT, MAX_EDIT_BYTES, Result, schema
from ..mutations import BackupError, FileConflict, backup, run_mutation


class ReadFile(BaseTool):
    name = "read"
    read_only = True
    description = "分页读取文本文件，返回带行号内容。offset 是起始行号（从 1 开始），limit 最多 2000 行；每次最多 256 KiB。截断后可按提示继续读取。"
    parameters = schema(["path"], path="要读取的文件路径")
    parameters["properties"].update({
        "offset": {"type": "integer", "minimum": 1, "maximum": 10000000, "description": "起始行号，默认 1"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "返回行数，默认 2000"},
    })

    async def _execute(self, args: dict[str, Any]) -> Result:
        def read() -> Result:
            path = self.path(args["path"])
            offset, limit = args.get("offset", 1), args.get("limit", 2000)
            with path.open("rb") as handle:
                for _ in range(offset - 1):
                    part = handle.readline(MAX_CONTENT + 1)
                    while part and not part.endswith(b"\n"):
                        part = handle.readline(MAX_CONTENT + 1)
                    if not part:
                        break
                data = handle.read(MAX_CONTENT + 1)
            truncated = len(data) > MAX_CONTENT
            data = data[:MAX_CONTENT]
            if b"\x00" in data:
                return Result("不是支持的文本文件（检测到二进制内容）", True, "binary_file")
            # 上限可能落在 UTF-8 字符中间，仅忽略被截断的尾字节。
            text = data.decode("utf-8-sig", errors="ignore" if truncated else "strict")
            lines = text.splitlines()
            truncated = truncated or len(lines) > limit
            shown = lines[:limit]
            # A byte limit can cut a line. Re-read that line on the next page.
            partial = len(data) == MAX_CONTENT and not data.endswith(b"\n") and len(lines) <= limit
            next_offset = offset + len(shown) - int(partial)
            content = "\n".join(f"{index:6d}\t{line}" for index, line in enumerate(shown, offset))
            if truncated:
                content += f"\n[truncated] 下一页：offset={next_offset}，limit={limit}"
                if next_offset == offset:
                    content += "（单行超过字节上限，请用命令工具处理）"
            snapshot = (str(path), text) if offset == 1 and not truncated else None
            return Result(content or "（空文件或已到文件末尾）", file_snapshot=snapshot)
        return await asyncio.to_thread(read)


class WriteFile(BaseTool):
    name = "write"
    description = "创建或覆盖 UTF-8 文本文件，自动创建父目录。只在用户要求写入时使用。"
    parameters = schema(["path", "content"], path="要写入的路径", content="完整文件内容，允许空字符串")
    requires_permission = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        path = self.path(args["path"])
        def write(operation, history) -> Result:
            data = args["content"].encode("utf-8")
            if len(data) > MAX_EDIT_BYTES:
                return Result("写入内容超过 16 MiB 上限", True, "size_limit")
            original = None
            if path.exists():
                with path.open("rb") as handle:
                    original = handle.read(MAX_EDIT_BYTES + 1)
            if original is not None and len(original) > MAX_EDIT_BYTES:
                return Result("目标文件超过 16 MiB 修改上限", True, "size_limit")
            backup(history, path)
            operation.publish(path, data, original)
            return Result(f"已写入 {path}（{len(data)} 字节）")
        try:
            return await run_mutation(self.cwd, path, write)
        except FileConflict as exc:
            return Result(str(exc), True, "file_conflict")
        except BackupError as exc:
            return Result(str(exc), True, "backup_error")


class EditFile(BaseTool):
    name = "edit"
    description = "将文件中唯一匹配的 old_string 替换为 new_string；必须先用 read 读取文件，保留足够上下文确保只匹配一次。规划模式下不可用。"
    parameters = schema(
        ["path", "old_string", "new_string"], path="要编辑的文件路径",
        old_string="要替换的准确原文，不能为空", new_string="替换后的文本，允许空字符串",
    )
    requires_permission = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        if not args["old_string"]:
            return Result("old_string 不能为空", True, "invalid_arguments")
        path = self.path(args["path"])
        def edit(operation, history) -> Result:
            with path.open("rb") as handle:
                raw = handle.read(MAX_EDIT_BYTES + 1)
            if len(raw) > MAX_EDIT_BYTES:
                return Result("文件超过 16 MiB 编辑上限", True, "size_limit")
            if b"\x00" in raw:
                return Result("不能编辑二进制文件", True, "binary_file")
            text = raw.decode("utf-8")  # 不转换 CRLF 或 BOM。
            old = args["old_string"]
            count = text.count(old)
            if count != 1:
                return Result(f"匹配到 {count} 处：" + ("未找到原文" if count == 0 else "原文不唯一，请提供更长上下文"), True, "match_count")
            data = text.replace(old, args["new_string"], 1).encode("utf-8")
            if len(data) > MAX_EDIT_BYTES:
                return Result("编辑结果超过 16 MiB 上限", True, "size_limit")
            backup(history, path)
            operation.publish(path, data, raw)
            return Result(f"已编辑 {path}（唯一匹配替换 1 处）")
        try:
            return await run_mutation(self.cwd, path, edit)
        except FileConflict as exc:
            return Result(str(exc), True, "file_conflict")
        except BackupError as exc:
            return Result(str(exc), True, "backup_error")
