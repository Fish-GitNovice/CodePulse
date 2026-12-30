"""读写与唯一匹配编辑；文件操作在线程中执行，界面保持响应。"""
from __future__ import annotations

import asyncio
import codecs
import csv
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import threading
import time
from _thread import LockType
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from ..permission.rule import secret_file_name
from ..permission.sandbox import PathSandbox
from .base import BaseTool, MAX_EDIT_BYTES, Result, SandboxViolation, schema
from ..mutations import (
    BackupError, FileConflict, commit_backup, prepare_backup, run_mutation, win_long_path,
)
from ..documents.document_text import DOCUMENT_SUFFIXES, read_document
from ..safe_paths import assert_no_reparse_chain, check_hardlink_safety, verify_opened_handle
from ..secret_guard import redact, redact_with_notice


def _redact_output(content: str) -> str:
    """工具输出里的凭据一律替换成掩码，并在末尾说明改写过。

    具体规则与说明文案在 `secret_guard.redact_with_notice`——`search` 也要用
    同一份口径，两处各写一遍就会有一天不一致。
    """
    return redact_with_notice(content)


# 一次读 800 行：多数源文件一页读完。默认只给 200 行时，六七百行的文件要
# 连翻三四页，模型每页都发一次完整工具调用——这就是"同一个文件连续读取
# 三次"的主要来源。
DEFAULT_READ_LINES = 800
MAX_READ_LINE_CHARS = 2000
MAX_READ_OUTPUT_CHARS = 48_000
# Tables are inspected to learn their shape, then processed locally. Numeric
# cells tokenize poorly; sending the ordinary source-code page can consume an
# entire model context even when its character count fits the output budget.
TABLE_PREVIEW_LINES = 40
MAX_TABLE_OUTPUT_CHARS = 8_000
# Raw I/O is bounded in bytes; do not tie it to the character output budget.
MAX_READ_BYTES = 256 * 1024
MAX_READ_CACHE_ENTRIES = 256


class ReadFile(BaseTool):
    name = "read"
    read_only = True
    timeout = 120
    description = "读取文本或提取PDF、Word、Excel文字与表格，文档最多32 MB、提取最多96 KB。扫描PDF自动本地OCR（最多20页/60秒）；Excel附公式缓存与图表数据区域。原页图像用read_document_image，核算表格用validate_file。大文件用 outline=true 定位符号行号，再用 offset/limit 分段。CSV/TSV：数据行数用count_rows=true；数值列最大/最小值及原始行号用stat=max/min和column列名。这些统计严格校验全文件，最多16 MiB，不受分页限制。表格预览默认40行、最多8K字符，不能据此统计全表；复杂汇总用严格解析的定向脚本。其他文本按行offset/limit分页，默认800行、48K字符。同文件未变用 force=true 重读。文本先 search 定位。"
    parameters = schema(["path"], path="文本、PDF、Word 或 Excel 文件路径")
    parameters["properties"].update({
        "offset": {"type": "integer", "minimum": 1, "maximum": 10000000, "description": "起始行号，默认 1"},
        "byte_offset": {"type": "integer", "minimum": 0, "description": "归档字节游标，首次传 0"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "返回行数上限，文本默认800，CSV/TSV默认40且最多8K字符；仅在确有需要时扩大范围"},
        "force": {"type": "boolean", "description": "重复读取同一文件时强制返回内容，默认 False"},
        "outline": {"type": "boolean", "description": "仅列代码符号签名及行号范围。"},
        "count_rows": {"type": "boolean", "description": "CSV/TSV统计数据记录数（不含表头、忽略空行、支持引号内换行），先严格校验整个文件；最多16 MiB。此模式忽略offset/limit，始终统计全文件。"},
        "stat": {"type": "string", "enum": ["max", "min"], "description": "CSV/TSV数值列极值查询，须同时指定column；严格解析全文件并返回精确值、数据记录号与原始物理行号，最多16 MiB，不受分页限制。"},
        "column": {"type": "string", "description": "stat查询的列名，必须与唯一的表头精确匹配；该列每条记录都必须是非空有限数值。"},
    })

    def __init__(self, cwd: Path | str, sandbox: PathSandbox | None = None) -> None:
        super().__init__(cwd, sandbox)
        # 会话级读取记录：(会话对象ID, 路径) -> (文件戳, 起始行, 结束行, 是否完整, 时间)。
        # 模型忘了自己读过、或探索阶段来回翻同一个文件时，直接提示而不是
        # 把同一份内容再灌一遍上下文；按 Conversation ID 隔离，防止主/子 Agent 串扰。
        self._reads: dict[tuple[Any, str], dict[str, Any]] = {}
        self._reads_lock = threading.Lock()
        self._read_locks: WeakValueDictionary[tuple[Any, str], LockType] = WeakValueDictionary()
        self._read_generation = 0

    @staticmethod
    def _read_scope(conversation: Any) -> tuple[str, int]:
        conv_id = getattr(conversation, "instance_id", None)
        return ("conv", conv_id) if isinstance(conv_id, int) else ("obj", id(conversation))

    def matches_read_version(self, conversation: Any, value: str, version: str) -> bool:
        """Validate a prior full read without exposing new content or populating the cache."""
        from ..safe_paths import open_verified_read

        try:
            path = self.path(value)
            with self._reads_lock:
                entry = self._reads.get((self._read_scope(conversation), str(path)))
                if not entry or not entry["complete"] or not entry["digest"] or entry["version"] != version:
                    return False
                expected: str = entry["digest"]
            assert_no_reparse_chain(path, self.sandbox)
            stat = win_long_path(path).stat()
            if (stat.st_mtime_ns, stat.st_size) != entry["stamp"]:
                return False
            with open_verified_read(path, self.sandbox, tool="read", check_secret=True) as handle:
                return hashlib.sha256(handle.read(MAX_READ_BYTES + 1)).hexdigest() == expected
        except (OSError, ValueError, RuntimeError):
            return False

    def clear_read_cache(self, conversation: Any = None) -> None:
        """清空已读文件缓存（传 conversation 时仅清理该会话作用域，避免误伤并发会话）。"""
        with self._reads_lock:
            if conversation is None:
                self._reads.clear()
                self._read_generation += 1
                return
            scope = self._read_scope(conversation)
            stale = [key for key in self._reads if key[0] == scope]
            for key in stale:
                self._reads.pop(key, None)
            if stale:
                self._read_generation += 1

    def _archive_page(self, path: Path, start: int) -> Result:
        """A byte cursor also works for compact JSON with one very long line."""
        from ..safe_paths import open_verified_read

        size = MAX_READ_OUTPUT_CHARS - 256
        with open_verified_read(path, self.sandbox, tool="read", check_secret=True) as handle:
            handle.seek(start)
            data = handle.read(size + 1)
        if not data:
            return Result("归档已读到末尾。")
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            body = decoder.decode(data[:size], final=len(data) <= size)
        except UnicodeDecodeError:
            return Result("字节位置未对齐 UTF-8 字符，请使用上页返回的 byte_offset。", True, 'invalid_offset')
        more = len(data) > size
        next_pos = start + min(size, len(data)) - len(decoder.getstate()[0])
        suffix = f"\n[truncated] 下一页：byte_offset={next_pos}" if more else ""
        return Result(_redact_output(body) + suffix, truncated=more)

    async def _execute(self, args: dict[str, Any]) -> Result:
        def read() -> Result:
            path = self.path(args["path"])
            assert_no_reparse_chain(path, self.sandbox)
            hl = check_hardlink_safety(path, self.sandbox, tool="read")
            if hl is not None and hl[0] == "deny":
                raise SandboxViolation(hl[1])
            io_path = win_long_path(path)
            if io_path.is_dir():
                return Result('目标是目录而非文件，请改用 find/search 列出目录或查找内容：' + str(args['path']),
                              True, 'is_a_directory')
            if args.get('count_rows') or 'stat' in args or 'column' in args:
                return self._count_rows(path, args.get('stat'), args.get('column'), self.sandbox)
            if args.get('outline'):
                return self._read_outline(path, self.sandbox)
            from ..runtime_context import current_caller
            caller = current_caller()
            ctx_mgr = getattr(caller[0], "context_manager", None) if caller is not None else None
            archived = (ctx_mgr is not None and
                        path.is_relative_to(ctx_mgr.runtime.tool_results_dir.resolve()))
            if 'byte_offset' in args:
                if not archived or 'offset' in args:
                    return Result("byte_offset 仅用于本会话工具归档，不能同时指定行号 offset。", True, 'invalid_argument')
                return self._archive_page(path, args['byte_offset'])
            table = path.suffix.lower() in {'.csv', '.tsv'}
            offset = args.get('offset', 1)
            limit = args.get('limit', TABLE_PREVIEW_LINES if table else DEFAULT_READ_LINES)
            if path.suffix.lower() in DOCUMENT_SUFFIXES:
                return self._read_document(io_path, offset, limit)
            # 按当前 Conversation 实例隔离缓存键：主 Agent 与子 Agent 共享同一个 Registry，
            # 且不能用裸 id(conv)，否则会话回收重分配内存地址后新会话会误撞旧缓存。
            conv_scope = self._read_scope(caller[1]) if caller is not None else 0
            key = (conv_scope, str(path))
            # Serialize cache fills only for the same conversation and file.
            # Re-stat after waiting; failed or incomplete reads are never reused.
            with self._reads_lock:
                generation = self._read_generation
                previous = self._reads.get(key)
                lock = self._read_locks.get(key)
                if lock is None:
                    lock = self._read_locks[key] = threading.Lock()
            with lock:
                return read_text(path, key, generation, previous, archived, table, offset, limit)

        def read_text(path: Path, key: tuple[Any, str], generation: int, previous: dict[str, Any] | None, archived: bool,
                      table: bool, offset: int, limit: int) -> Result:
            io_path = win_long_path(path)
            output_limit = MAX_TABLE_OUTPUT_CHARS if table else MAX_READ_OUTPUT_CHARS
            force = bool(args.get("force"))
            stat = io_path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            with self._reads_lock:
                cached = self._reads.get(key) if generation == self._read_generation else None

            def already_read(entry: dict[str, Any]) -> Result:
                return Result(
                    f"该文件本次会话已读取（第 {entry['offset']}–{entry['end']} 行，内容未变化），"
                    "上下文中已有这段内容，无需重复读取；确需重新加载时加 force=true。",
                    code="already_read",
                    file_snapshot=entry["snapshot"],
                    data_version=entry["version"],
                )

            if archived or force or not cached or not cached["complete"] or cached["stamp"] != stamp:
                cached = None
            if cached is not None and cached is not previous:
                # A concurrent reader filled the entire file while we waited.
                return already_read(cached)
            skipped = 0
            from ..safe_paths import open_verified_read
            with open_verified_read(path, self.sandbox, tool="read", check_secret=True) as handle:
                # A same-size edit can preserve mtime. Complete snapshots fit
                # in one bounded read. Validate even a request for a subrange.
                if cached is not None and offset > 1:
                    if hashlib.sha256(handle.read(MAX_READ_BYTES + 1)).hexdigest() == cached["digest"]:
                        return already_read(cached)
                    handle.seek(0)
                for _ in range(offset - 1):
                    part = handle.readline(MAX_READ_BYTES + 1)
                    while part and not part.endswith(b"\n"):
                        part = handle.readline(MAX_READ_BYTES + 1)
                    if not part:
                        break
                    skipped += 1
                data = handle.read(MAX_READ_BYTES + 1)
            digest = hashlib.sha256(data).hexdigest() if offset == 1 and len(data) <= MAX_READ_BYTES else ""
            if cached is not None and digest and digest == cached["digest"]:
                return already_read(cached)
            byte_truncated = len(data) > MAX_READ_BYTES
            truncated = byte_truncated
            data = data[:MAX_READ_BYTES]
            if b"\x00" in data:
                return Result("不是支持的文本文件（检测到二进制内容）", True, "binary_file")
            # Only an incomplete character at the byte boundary may be buffered.
            # errors='ignore' also erased corrupt bytes in the middle of a page.
            try:
                decoder = codecs.getincrementaldecoder('utf-8-sig')(errors='strict')
                text = decoder.decode(data, final=not byte_truncated)
            except UnicodeDecodeError:
                return Result('文件不是合法 UTF-8 文本，无法可靠读取或统计；请确认源文件编码。',
                              True, 'decode_error')
            # Match binary readline() used by offset. Unicode separators and
            # embedded carriage returns do not advance a physical file line.
            lines = text.replace("\r\n", "\n").split("\n")
            if not lines[-1]:
                lines.pop()
            truncated = truncated or len(lines) > limit
            shown, output_size, clipped_line = [], 0, False
            for index, line in enumerate(lines[:limit], offset):
                clipped = len(line) > MAX_READ_LINE_CHARS
                display = line[:MAX_READ_LINE_CHARS] + (" … [长行已截断]" if clipped else "")
                numbered = f"{index:6d}\t{display}"
                # Reserve room for the continuation hint, including large offsets.
                if output_size + len(numbered) + 1 > output_limit - 512:
                    truncated = True
                    break
                shown.append(numbered)
                output_size += len(numbered) + 1
                clipped_line = clipped_line or clipped
            # A byte limit can cut a line. Re-read that line on the next page.
            partial = (byte_truncated and not data.endswith(b"\n")
                       and bool(lines) and len(shown) == len(lines) and len(lines[-1]) <= MAX_READ_LINE_CHARS)
            next_offset = offset + len(shown) - int(partial)
            content = "\n".join(shown)
            if truncated:
                # 总行数只在非字节截断时可知（lines 即全文）。标注它让模型能判断
                # "再翻一两页就读完" 还是 "该换 search 定位"，少走盲翻页的往返。
                total_hint = f"共 {skipped + len(lines)} 行，" if not byte_truncated else ""
                content += f"\n[truncated] {total_hint}下一页：offset={next_offset}，limit={limit}"
                if next_offset == offset:
                    content += f"（单行超过字节上限，跳过此行可从 offset={offset + 1} 继续读取，或用命令工具定向处理）"
            if clipped_line:
                content += ("；" if truncated else "\n[truncated] ") + "部分长行仅展示前 2000 字符；需要完整长行时使用 search 定位或 run 定向处理，不要重复读取同一范围。"
            if table and (truncated or clipped_line):
                content += '\n这是表格局部预览，不能据此推断全表统计；行数用 count_rows=true，极值和行号用 stat=max/min、column=列名；复杂汇总用严格解析全文件的定向脚本，只输出结果。'
            if archived:
                content += "\n这是已归档的工具结果。需要完整原文时，使用 byte_offset=0 开始按字节连续读取。"
            content = _redact_output(content)
            snapshot = (str(path), text) if offset == 1 and not truncated and not clipped_line else None
            version = f"{stamp[0]}:{stamp[1]}" + (f":{digest}" if digest else "")
            end = offset + len(shown) - 1
            with self._reads_lock:
                # A compaction or conversation switch may have removed the
                # original result while this worker was reading the file.
                if generation == self._read_generation:
                    if key not in self._reads and len(self._reads) >= MAX_READ_CACHE_ENTRIES:
                        oldest = min(self._reads, key=lambda key_: self._reads[key_]["at"])
                        self._reads.pop(oldest)
                    self._reads[key] = {
                        "stamp": stamp, "offset": offset, "end": end,
                        "at": time.monotonic(), "complete": snapshot is not None,
                        "snapshot": snapshot, "digest": digest, "version": version,
                    }
            final_content = content or "（空文件或已到文件末尾）"
            return Result(
                final_content,
                file_snapshot=snapshot,
                truncated=truncated or clipped_line,
                raw_size=stat.st_size if byte_truncated else len(text),
                returned_size=len(final_content),
                archive_path=str(path) if archived else "",
                data_version=version,
            )
        try:
            return await asyncio.to_thread(read)
        except SandboxViolation:
            raise
        except FileNotFoundError:
            return Result('文件不存在，未读取内容：' + str(args['path']), True, 'file_not_found')
        except IsADirectoryError:
            return Result('目标是目录而非文件，请改用 find/search 列出目录或查找内容：' + str(args['path']),
                          True, 'is_a_directory')
        except OSError as exc:
            return Result(f'无法读取文件：{exc}', True, 'read_error')

    @staticmethod
    def _read_outline(path: Path, sandbox: PathSandbox | None = None) -> Result:
        from .symbols import format_file_outline

        if path.suffix.lower() in DOCUMENT_SUFFIXES:
            return Result('outline 仅适用于代码或文本源码文件，文档请用普通 read。', True, 'unsupported_format')
        if sandbox is not None:
            assert_no_reparse_chain(path, sandbox)
        with win_long_path(path).open('rb') as stream:
            if sandbox is not None:
                verify_opened_handle(stream, sandbox, tool='read', check_secret=True)
            raw = stream.read(MAX_EDIT_BYTES + 1)
        if len(raw) > MAX_EDIT_BYTES:
            return Result('文件超过 16 MiB 大纲解析上限，请改用 search 定位。', True, 'size_limit')
        if b'\x00' in raw:
            return Result('不是支持的文本文件（检测到二进制内容）', True, 'binary_file')
        try:
            text = raw.decode('utf-8-sig', errors='strict')
        except UnicodeDecodeError:
            return Result('文件不是合法 UTF-8 文本，无法生成结构大纲。', True, 'decode_error')
        return Result(_redact_output(format_file_outline(path, text)))

    @staticmethod
    def _count_rows(path: Path, operation: str | None = None, column: str | None = None,
                    sandbox: PathSandbox | None = None) -> Result:
        if path.suffix.lower() not in {'.csv', '.tsv'}:
            return Result('表格统计仅支持 CSV/TSV 文件。', True, 'unsupported_format')
        if (operation is not None or column is not None) and (
                operation not in {'max', 'min'} or not isinstance(column, str) or not column.strip()):
            return Result('极值统计须同时指定 stat=max/min 和非空 column 列名。', True, 'invalid_arguments')
        if sandbox is not None:
            assert_no_reparse_chain(path, sandbox)
        with win_long_path(path).open('rb') as stream:
            if sandbox is not None:
                verify_opened_handle(stream, sandbox, tool='read', check_secret=True)
            data = stream.read(MAX_EDIT_BYTES + 1)
        if len(data) > MAX_EDIT_BYTES:
            return Result('文件超过 16 MiB 统计上限，未返回部分计数。', True, 'size_limit')
        if b'\x00' in data:
            return Result('检测到二进制内容，不能统计有效数据记录。', True, 'binary_file')
        try:
            text = data.decode('utf-8-sig', errors='strict')
        except UnicodeDecodeError:
            return Result('文件不是合法 UTF-8 文本，无法可靠统计；请确认源文件编码。', True, 'decode_error')
        if '\ufffd' in text:
            return Result('文件含替换字符，数据可能已损坏；未返回有效记录数。', True, 'decode_error')
        try:
            reader = csv.reader(io.StringIO(text, newline=''),
                                delimiter='\t' if path.suffix.lower() == '.tsv' else ',', strict=True)
            header = next((row for row in reader if row), None)
            if operation and (header is None or column is None or header.count(column) != 1):
                return Result('极值查询的列不存在或表头不唯一：' + str(column), True, 'invalid_column')
            index = header.index(column) if operation and header and column is not None else 0
            count, previous_end, ties = 0, reader.line_num, 0
            best: Decimal | None = None
            best_record = best_start = best_end = 0
            for row in reader:
                start = previous_end + 1
                previous_end = reader.line_num
                if not row:
                    continue
                count += 1
                if not operation:
                    continue
                if index >= len(row) or len(row[index]) > 1000:
                    return Result('数值列缺失或单个数值超过1000字符，未返回部分极值。', True, 'non_numeric_column')
                try:
                    number = Decimal(row[index])
                except InvalidOperation:
                    return Result(f'第 {start} 行的 {column} 不是有效数值，未返回部分极值。', True, 'non_numeric_column')
                if not number.is_finite():
                    return Result(f'第 {start} 行的 {column} 不是有限数值，未返回部分极值。', True, 'non_numeric_column')
                better = best is None or (number > best if operation == 'max' else number < best)
                if better:
                    best, best_record, best_start, best_end, ties = number, count, start, previous_end, 1
                elif number == best:
                    ties += 1
        except csv.Error:
            return Result('CSV/TSV 格式无法完整解析，未返回部分计数。', True, 'csv_parse_error')
        payload = {'path': str(path), 'data_rows': count, 'header_rows': int(header is not None),
                   'complete': True, 'encoding': 'utf-8-sig'}
        if operation:
            if best is None:
                return Result('表格没有数据记录，无法给出数值极值。', True, 'empty_table')
            payload.update(stat=operation, column=column, value=str(best), data_record=best_record,
                           line_number=best_start, line_end=best_end, ties=ties)
        return Result(json.dumps(payload, ensure_ascii=False))

    @staticmethod
    def _read_document(path: Path, offset: int, limit: int) -> Result:
        try:
            document = read_document(path)
        except ValueError as exc:
            return Result(str(exc), True, "document_read_error")
        lines = document.text.splitlines()
        heading = (f"文档文字提取：{path.name}\n"
                   "以下行号是提取文字行号，不是原始页码或单元格地址；不保留完整排版。\n")
        if path.suffix.lower() in {'.xlsx', '.xlsm', '.xls'}:
            heading += "表格保留工作表/行标签，公式仅为原文，未计算或验证结果。\n"
        shown, size = [], len(heading)
        clipped = False
        for index, line in enumerate(lines[offset - 1:offset - 1 + limit], offset):
            clipped = clipped or len(line) > MAX_READ_LINE_CHARS
            display = line[:MAX_READ_LINE_CHARS] + (" … [长行已截断]" if len(line) > MAX_READ_LINE_CHARS else "")
            numbered = f"{index:6d}\t{display}"
            if size + len(numbered) + 1 > MAX_READ_OUTPUT_CHARS - 512:
                break
            shown.append(numbered)
            size += len(numbered) + 1
        content = heading + ('\n'.join(shown) or '（已到提取文字末尾）')
        next_offset = offset + len(shown)
        if next_offset <= len(lines):
            content += f"\n[truncated] 提取文字共 {len(lines)} 行，下一页：offset={next_offset}，limit={limit}"
        if clipped:
            content += "\n[truncated] 部分长行仅展示前2000字符；需要完整内容时使用合适的文档脚本定向处理。"
        if document.truncated:
            content += "\n[truncated] 源文档超过提取上限，仅包含部分内容；分页不能读取被省略的原文，请拆分文档或定向提取。"
        is_truncated = next_offset <= len(lines) or clipped or document.truncated
        redacted = _redact_output(content)
        # Extracted text must never become a binary document's edit/rewind snapshot.
        return Result(
            redacted,
            truncated=is_truncated,
            raw_size=len(document.text),
            returned_size=len(redacted),
        )


class WriteFile(BaseTool):
    name = "write"
    description = (
        "创建或覆盖 UTF-8 文本文件，自动创建父目录。只在用户要求写入时使用；"
        "在同一空间/工作目录新建与现有文件无关的独立成品时，禁止覆盖目录中已有的同名文件（尤其是 index.html），"
        "必须改用按主题命名的独立文件名或独立子目录。"
    )
    parameters = schema(["path", "content"], path="要写入的路径", content="完整文件内容，允许空字符串")
    parameters["properties"]["overwrite"] = {
        "type": "boolean",
        "description": "可选：仅当用户明确要求整体替换已有成品文件时设为 true；若用户未要求替换旧文件，即使设为 true 也会被拒绝。",
    }
    requires_permission = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        import os
        from ..runtime_context import current_caller
        from ..artifacts import find_preexisting_space_deliverable, user_requested_file_replacement
        path = self.path(args["path"])
        caller = current_caller()
        session_id = ""
        conversation = None
        if caller is not None:
            runtime = getattr(getattr(caller[0], "context_manager", None), "runtime", None)
            session_id = str(getattr(runtime, "session_id", "") or "")
            conversation = caller[1]
        allow_overwrite_deliverable = bool(args.get("overwrite"))

        def write(operation: Any, history: Any) -> Result:
            assert_no_reparse_chain(path, self.sandbox)
            hl = check_hardlink_safety(path, self.sandbox, tool="write")
            if hl is not None and hl[0] == "deny":
                raise SandboxViolation(hl[1])
            io_path = win_long_path(path)
            if io_path.is_dir():
                return Result('目标是目录而非文件，不能覆盖写入：' + str(args['path']), True, 'is_a_directory')
            if io_path.exists() and session_id:
                tracked_keys: set[str] = set()
                if history is not None and isinstance(getattr(history, "tracked", None), dict):
                    tracked_keys = {
                        os.path.normcase(str(k).replace("\\", "/").lstrip("/"))
                        for k in history.tracked
                    }
                foreign = find_preexisting_space_deliverable(
                    self.cwd, path, session_id, current_session_tracked=tracked_keys
                )
                if foreign is not None:
                    user_intent = user_requested_file_replacement(conversation, path)
                    allowed = allow_overwrite_deliverable and (user_intent is not False)
                    if not allowed:
                        owner = str(foreign.get("session_id") or "其他会话")
                        suffix = path.suffix or ".html"
                        if user_intent is False:
                            return Result(
                                f"已拒绝覆盖：{path.name} 是{owner}留下的已有文件，且用户本轮并未要求修改或替换该文件。"
                                f"请不要覆盖 {path.name}，改用按当前任务主题命名的独立文件名（如 <topic>{suffix}）"
                                f"或独立子目录（如 <topic>/{path.name}）。",
                                True,
                                "deliverable_conflict",
                            )
                        return Result(
                            f"已阻止直接覆盖：{path.name} 是{owner}在该工作区留下的已有成品文件。"
                            f"如果当前是新的独立任务，请改用按主题命名的独立文件名（如 <topic>{suffix}）或独立子目录（如 <topic>/{path.name}），"
                            "避免同名覆盖导致历史会话文件错乱；仅当用户明确要求替换该现有文件时，才可传 overwrite=true 重写，或改用 edit 原地修改。",
                            True,
                            "deliverable_conflict",
                        )
            data = args["content"].encode("utf-8")
            if len(data) > MAX_EDIT_BYTES:
                return Result("写入内容超过 16 MiB 上限", True, "size_limit")
            original = None
            if io_path.exists():
                with io_path.open("rb") as handle:
                    verify_opened_handle(handle, self.sandbox, tool="write", check_secret=False)
                    original = handle.read(MAX_EDIT_BYTES + 1)
            if original is not None and len(original) > MAX_EDIT_BYTES:
                return Result("目标文件超过 16 MiB 修改上限", True, "size_limit")
            staged = prepare_backup(history, path)
            operation.publish(path, data, original, sandbox=self.sandbox)
            commit_backup(history, staged)
            from ..ui_quality import probe_ui_content
            return Result(f"已写入 {path}（{len(data)} 字节）", ui_probe=probe_ui_content(path, data))
        try:
            return await run_mutation(self.cwd, path, write)
        except SandboxViolation:
            raise
        except FileConflict as exc:
            return Result(str(exc), True, "file_conflict")
        except BackupError as exc:
            return Result(str(exc), True, "backup_error")
        except IsADirectoryError:
            return Result('目标是目录而非文件，不能覆盖写入：' + str(args['path']), True, 'is_a_directory')
        except OSError as exc:
            return Result(f'写入文件失败：{exc}', True, 'write_error')


def _locate_unique_span(
    text: str, raw_old: str, raw_new: str, *, allow_preview: bool = True
) -> tuple[int, int, str] | Result:
    """Locate the single match span (start, end, normalized_new) for an edit hunk."""
    old = raw_old
    new = raw_new
    first = text.find(old)
    if first < 0 and "\r\n" in text and "\r\n" not in old and "\n" in old:
        old = old.replace("\n", "\r\n")
        first = text.find(old)
    # The second match can start inside the first one (e.g. aba in ababa).
    if first < 0 or text.find(old, first + 1) >= 0:
        if first >= 0:
            hits: list[str] = []
            pos = 0
            while len(hits) < 5:
                idx = text.find(old, pos)
                if idx < 0:
                    break
                hits.append(str(text.count("\n", 0, idx) + 1))
                pos = idx + 1
            more = text.find(old, pos) >= 0
            count = f'至少 {len(hits)}' if more else str(len(hits))
            loc = f"（第 {'、'.join(hits)} 行{'等' if more else ''}）"
            return Result(f"匹配到 {count} 处{loc}：原文不唯一，请提供更长上下文", True, "match_count")
        anchor = next((line.strip() for line in old.splitlines() if len(line.strip()) >= 6), "")
        hints = []
        if anchor and allow_preview:
            for lineno, line in enumerate(text.splitlines(), 1):
                if anchor in line:
                    preview = redact(line.strip()[:80])[0]
                    hints.append(f"L{lineno}: {preview}")
                    if len(hints) >= 3:
                        break
        suffix = f"；相近行：{' | '.join(hints)}（请核对缩进与最新内容后重试）" if hints else ""
        return Result(f"匹配到 0 处：未找到原文{suffix}", True, "match_count")
    if "\n" in new:
        # Follow the matched line, then the previous line at EOF. Never rewrite untouched bytes.
        eol = text.find("\n", first)
        if eol < 0:
            eol = text.rfind("\n", 0, first)
        if eol >= 0:
            newline = "\r\n" if eol and text[eol - 1] == "\r" else "\n"
            new = new.replace("\r\n", "\n").replace("\n", newline)
    return first, first + len(old), new


def _apply_edit_spans(text: str, spans: list[tuple[int, int, str]]) -> str:
    """Apply sorted, disjoint spans whose offsets refer to the original text."""
    parts: list[str] = []
    cursor = 0
    for start, end, replacement in spans:
        parts.extend((text[cursor:start], replacement))
        cursor = end
    parts.append(text[cursor:])
    return ''.join(parts)


class EditFile(BaseTool):
    name = "edit"
    description = (
        "将文件中唯一匹配的 old_string 替换为 new_string；修改同一文件多处不相邻位置时，"
        "可用 edits=[{old_string, new_string}, ...] 在单次原子编辑与单个检查点中完成。"
        "必须先用 read 读取文件，保留足够上下文确保只匹配一次。规划模式下不可用。"
    )
    parameters = schema(
        ["path"], path="要编辑的文件路径",
        old_string="要替换的准确原文，不能为空；包含所在函数或配置项的邻近上下文，保证唯一匹配",
        new_string="替换后的文本，允许空字符串",
    )
    parameters["properties"]["edits"] = {
        "type": "array",
        "minItems": 1,
        "maxItems": 30,
        "description": "可选：同一文件内多处不重叠替换的原子列表，每项含 old_string 与 new_string；提供 edits 时可省略顶层 old_string/new_string。",
        "items": {
            "type": "object",
            "required": ["old_string", "new_string"],
            "properties": {
                "old_string": {"type": "string", "minLength": 1},
                "new_string": {"type": "string"},
            },
            "additionalProperties": False,
        },
    }
    requires_permission = True

    @staticmethod
    def _normalize_hunks(args: dict[str, Any]) -> list[tuple[str, str]] | Result:
        raw_edits = args.get("edits")
        if raw_edits is not None:
            if args.get("old_string") is not None or args.get("new_string") is not None:
                return Result("edits 与 old_string/new_string 不能同时使用", True, "invalid_arguments")
            if not isinstance(raw_edits, list) or not 1 <= len(raw_edits) <= 30:
                return Result("edits 必须包含 1–30 条替换项", True, "invalid_arguments")
            hunks: list[tuple[str, str]] = []
            for idx, item in enumerate(raw_edits, 1):
                if (not isinstance(item, dict)
                        or not isinstance(item.get("old_string"), str) or not item["old_string"]
                        or not isinstance(item.get("new_string"), str)):
                    return Result(f"edits 第 {idx} 项必须包含非空字符串 old_string 和字符串 new_string",
                                  True, "invalid_arguments")
                hunks.append((item["old_string"], item["new_string"]))
            return hunks
        old = args.get("old_string")
        new = args.get("new_string")
        if not isinstance(old, str) or not old or not isinstance(new, str):
            return Result("old_string 不能为空，且 new_string 必须为字符串", True, "invalid_arguments")
        return [(old, new)]

    async def _execute(self, args: dict[str, Any]) -> Result:
        import os
        from ..runtime_context import current_caller
        from ..artifacts import find_preexisting_space_deliverable, user_requested_file_replacement
        hunks_or_err = self._normalize_hunks(args)
        if isinstance(hunks_or_err, Result):
            return hunks_or_err
        hunks = hunks_or_err
        path = self.path(args["path"])
        caller = current_caller()
        session_id = ""
        conversation = None
        if caller is not None:
            runtime = getattr(getattr(caller[0], "context_manager", None), "runtime", None)
            session_id = str(getattr(runtime, "session_id", "") or "")
            conversation = caller[1]

        def edit(operation: Any, history: Any) -> Result:
            assert_no_reparse_chain(path, self.sandbox)
            hl = check_hardlink_safety(path, self.sandbox, tool="edit")
            if hl is not None and hl[0] == "deny":
                raise SandboxViolation(hl[1])
            io_path = win_long_path(path)
            if io_path.is_dir():
                return Result('目标是目录而非文件，不能编辑：' + str(args['path']), True, 'is_a_directory')
            if io_path.exists() and session_id:
                tracked_keys: set[str] = set()
                if history is not None and isinstance(getattr(history, "tracked", None), dict):
                    tracked_keys = {
                        os.path.normcase(str(k).replace("\\", "/").lstrip("/"))
                        for k in history.tracked
                    }
                foreign = find_preexisting_space_deliverable(
                    self.cwd, path, session_id, current_session_tracked=tracked_keys
                )
                if foreign is not None and user_requested_file_replacement(conversation, path) is False:
                    owner = str(foreign.get("session_id") or "其他会话")
                    suffix = path.suffix or ".html"
                    return Result(
                        f"已拒绝编辑：{path.name} 是{owner}留下的已有成品文件，且用户本轮并未要求修改或替换该文件。"
                        f"请改用按当前任务主题命名的独立文件名（如 <topic>{suffix}）或独立子目录（如 <topic>/{path.name}）新建文件。",
                        True,
                        "deliverable_conflict",
                    )
            from ..safe_paths import open_verified_read
            with open_verified_read(path, self.sandbox, tool="edit", check_secret=True) as handle:
                raw = handle.read(MAX_EDIT_BYTES + 1)
            if len(raw) > MAX_EDIT_BYTES:
                return Result("文件超过 16 MiB 编辑上限", True, "size_limit")
            if b"\x00" in raw:
                return Result("不能编辑二进制文件", True, "binary_file")
            try:
                text = raw.decode("utf-8")  # 不转换 CRLF 或 BOM，保持原编码与换行风格。
            except UnicodeDecodeError:
                return Result("文件不是合法 UTF-8 文本，无法编辑；请确认源文件编码。", True, "decode_error")
            spans: list[tuple[int, int, str]] = []
            allow_preview = secret_file_name(str(path)) is None and hl is None
            for raw_old, raw_new in hunks:
                located = _locate_unique_span(text, raw_old, raw_new, allow_preview=allow_preview)
                if isinstance(located, Result):
                    return located
                spans.append(located)
            spans.sort(key=lambda item: (item[0], item[1]))
            for prev, curr in zip(spans, spans[1:]):
                if prev[1] > curr[0]:
                    return Result("edits 中存在相互重叠的替换范围，已取消全部编辑", True, "match_count")
            data = _apply_edit_spans(text, spans).encode("utf-8")
            if len(data) > MAX_EDIT_BYTES:
                return Result("编辑结果超过 16 MiB 上限", True, "size_limit")
            staged = prepare_backup(history, path)
            operation.publish(path, data, raw, sandbox=self.sandbox)
            commit_backup(history, staged)
            from ..ui_quality import probe_ui_content
            return Result(f"已编辑 {path}（唯一匹配替换 {len(spans)} 处）",
                          ui_probe=probe_ui_content(path, data),
                          expected_edit_sha256=hashlib.sha256(data).hexdigest())
        try:
            return await run_mutation(self.cwd, path, edit)
        except SandboxViolation:
            raise
        except FileConflict as exc:
            return Result(str(exc), True, "file_conflict")
        except BackupError as exc:
            return Result(str(exc), True, "backup_error")
        except FileNotFoundError:
            return Result('文件不存在，无法编辑：' + str(args['path']), True, 'file_not_found')
        except IsADirectoryError:
            return Result('目标是目录而非文件，不能编辑：' + str(args['path']), True, 'is_a_directory')
        except OSError as exc:
            return Result(f'编辑文件失败：{exc}', True, 'edit_error')
