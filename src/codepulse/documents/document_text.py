"""Bounded document text for model attachments; never run on the UI thread."""
from __future__ import annotations

import hashlib
import os
from collections import OrderedDict
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from zipfile import ZipFile
from time import monotonic


DOCUMENT_SUFFIXES = {'.pdf', '.docx', '.doc', '.xlsx', '.xlsm', '.xls'}
DOCUMENT_SIZE_LIMIT = 32_000_000
TEXT_LIMIT = 96_000
TOTAL_TEXT_LIMIT = 192_000
MAX_ROWS = 5000
MAX_COLUMNS = 128
MAX_CELLS = 50_000
MAX_PAGES = 500
MAX_OCR_PAGES = 20
OCR_SECONDS = 60

# 按文件指纹缓存提取结果：read 工具对文档是分页返回的，而每次翻页都会把
# 探针子进程、全文提取、OCR 整条管线重跑一遍——文本型 PDF 每页白付 1–7 s，
# 扫描版更是拿 OCR 预算重复烧（2026-11-19 性能审计 P-1）。指纹含
# 内容摘要，保留时间戳的等长替换也能失效；只缓存成功结果（提取失败常与资源预算有关，
# 让调用方每次重新面对）。4 份 × 192 KB 的上限对内存可忽略。
_DOCUMENT_CACHE: OrderedDict[tuple[str, bytes], DocumentText] = OrderedDict()
_DOCUMENT_CACHE_LOCK = Lock()
_DOCUMENT_CACHE_LIMIT = 4


@dataclass(frozen=True)
class DocumentText:
    text: str
    truncated: bool = False


class _Text:
    def __init__(self):
        self.parts = []
        self.remaining = TEXT_LIMIT - 120  # Reserve room for the truncation notice.
        self.truncated = False

    def add(self, value):
        value = str(value).strip()
        if not value:
            return True
        raw = (value[:self.remaining + 1] + '\n').encode('utf-8')
        if len(raw) > self.remaining:
            self.parts.append(raw[:self.remaining].decode('utf-8', errors='ignore'))
            self.remaining = 0
            self.truncated = True
            return False
        self.parts.append(raw.decode('utf-8'))
        self.remaining -= len(raw)
        return True

    def result(self):
        text = ''.join(self.parts).strip()
        if not text:
            raise ValueError('文档中没有可读取的文字')
        if self.truncated:
            text += '\n\n[附件内容较长，已截取部分文字或表格；未读取其余内容。]'
        return DocumentText(text, self.truncated)


def _check_cancel(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise CancelledError()


MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_UNCOMPRESSED_BYTES = 64_000_000


def _check_package(path):
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES:
            raise ValueError('文档包含过多压缩条目，请拆分后添加')
        if sum(info.file_size for info in entries) > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ValueError('文档解压后超过 64 MB，请拆分后添加')
        total = 0
        for info in entries:
            with archive.open(info, 'r') as member:
                while chunk := member.read(65536):
                    total += len(chunk)
                    if total > MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise ValueError('文档解压后超过 64 MB，请拆分后添加')


def _pdf(path, text, cancelled):
    from pypdf import PdfReader
    from .document_images import recognize_image, render_pdf_page
    from .pdf_probe import probe_pdf

    # 结构解析与文本提取先在受硬超时保护的子进程里跑完，避免主进程被畸形内容流卡死。
    try:
        info = probe_pdf(path, extract_text=True, max_pages=MAX_PAGES, text_limit=TEXT_LIMIT)
    except TypeError:
        info = probe_pdf(path)
    if info['pages'] > MAX_PAGES:
        text.truncated = True

    ocr_pages = 0
    deadline = monotonic() + OCR_SECONDS
    extracted = info.get('extracted')
    if isinstance(extracted, list):
        page_entries = extracted
    else:
        page_entries = None
        with path.open('rb') as stream:
            reader = PdfReader(stream)
            if reader.is_encrypted and not reader.decrypt(''):
                raise ValueError('PDF 已加密，请解密后再添加')
            page_entries = []
            for index, page in enumerate(reader.pages, 1):
                _check_cancel(cancelled)
                if index > MAX_PAGES:
                    text.truncated = True
                    break
                content = page.extract_text() or ''
                resources = page.get('/Resources', {})
                resources = resources.get_object() if hasattr(resources, 'get_object') else resources
                objects = resources.get('/XObject', {}) if isinstance(resources, dict) else {}
                objects = objects.get_object() if hasattr(objects, 'get_object') else objects
                if isinstance(objects, dict):
                    has_image = any(
                        isinstance(target := (obj.get_object() if hasattr(obj, 'get_object') else obj), dict)
                        and target.get('/Subtype') == '/Image'
                        for obj in objects.values()
                    )
                else:
                    has_image = False
                page_entries.append({'text': content, 'has_image': has_image})

    budget_noted = False
    for index, entry in enumerate(page_entries, 1):
        _check_cancel(cancelled)
        if index > MAX_PAGES:
            text.truncated = True
            break
        content = entry.get('text') or ''
        has_image = bool(entry.get('has_image'))
        if not content.strip() or (len(content.strip()) < 80 and has_image):
            if ocr_pages >= MAX_OCR_PAGES or monotonic() >= deadline:
                if not budget_noted:
                    budget_noted = True
                    text.truncated = True
                    if not text.add(f'[OCR 已达识别预算，第 {index} 页及后续扫描页未做 OCR；原生文字页仍会继续读取，可用 read_document_image 按页查看。]'):
                        break
                if content.strip() and not text.add(f'## 第 {index} 页\n{content}'):
                    break
                continue
            ocr_pages += 1
            page_image = render_pdf_page(path, index, cancelled)
            try:
                recognized = recognize_image(page_image, cancelled)
            finally:
                page_image.close()
            if recognized:
                content = content + '\n[本页由本地 OCR 补充识别，公式、手写和图表需核对原页]\n' + recognized
            elif not content.strip():
                if not text.add(f'[第 {index} 页未识别到文字，可能为空白页或图像；未解读画面。]'):
                    break
        if content.strip() and not text.add(f'## 第 {index} 页\n{content}'):
            break
    if not text.parts or all(part.startswith(('[第 ', '[OCR ')) for part in text.parts):
        raise ValueError('PDF 经 OCR 后仍未识别到文字；请用 read_document_image 查看原页或添加清晰图片')


def _word(path, text, cancelled):
    from docx import Document
    from docx.table import Table

    _check_package(path)
    document = Document(str(path))
    from .document_structure import paragraph_text, office_figures
    from docx.text.paragraph import Paragraph

    cells_left = MAX_CELLS

    def table_rows(table, depth):
        nonlocal cells_left
        if depth > 16:
            raise ValueError('Word 嵌套表格超过 16 层，请拆分文档后添加')
        seen = set()
        for row in table.rows:
            _check_cancel(cancelled)
            before = row.grid_cols_before
            if not 0 <= before <= MAX_COLUMNS or any(
                not 1 <= cell.grid_span <= MAX_COLUMNS for cell in row._tr.tc_lst
            ):
                raise ValueError(f'Word 表格列偏移或合并跨度超出范围（上限 {MAX_COLUMNS}）')
            values = [''] * before
            for cell in row.cells:
                cells_left -= 1
                if cells_left < 0:
                    raise ValueError('Word 表格单元格过多，请拆分文档后添加')
                if cell._tc in seen:
                    values.append('')
                    continue
                seen.add(cell._tc)
                parts = []
                for child in cell.iter_inner_content():
                    _check_cancel(cancelled)
                    if isinstance(child, Table):
                        parts.extend(table_rows(child, depth + 1))
                    elif isinstance(child, Paragraph):
                        parts.append(paragraph_text(child._p))
                values.append('\n'.join(parts))
            yield '\t'.join(values)

    for block in document.iter_inner_content():
        _check_cancel(cancelled)
        if isinstance(block, Table):
            for value in table_rows(block, 1):
                if not text.add(value):
                    return
        elif not text.add(paragraph_text(block._p)):
            return
    if document.element.xpath('.//m:oMath'):
        text.add('[Word 公式按结构提取，复杂公式结构会标记需核对；提取结果不是完整排版。]')
    office_figures(path, text, cancelled)


def _excel(path, text, cancelled):
    from openpyxl import load_workbook

    _check_package(path)
    workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    cache = None
    formula_details = []
    visited = 0
    try:
        for sheet in workbook.worksheets:
            _check_cancel(cancelled)
            heading = False
            sheet.reset_dimensions()
            for index, cells in enumerate(sheet.iter_rows(), 1):
                _check_cancel(cancelled)
                if index > MAX_ROWS:
                    text.truncated = True
                    break
                if len(cells) > MAX_COLUMNS:
                    text.truncated = True
                    cells = cells[:MAX_COLUMNS]
                values = [cell.value for cell in cells]
                visited += len(values)
                if visited > MAX_CELLS:
                    text.truncated = True
                    return
                if not any(value is not None for value in values):
                    continue
                if not heading:
                    if not text.add(f'## 工作表：{sheet.title}'):
                        return
                    heading = True
                line = '\t'.join('' if value is None else str(value) for value in values).rstrip('\t')
                if not text.add(f'第 {index} 行\t{line}'):
                    return
                for cell in cells:
                    if cell.data_type == 'f' and len(formula_details) < 100:
                        # Cache sheets are streamed separately below to avoid one XML scan per formula.
                        formula_details.append((sheet.title, cell.coordinate, str(cell.value)))
    finally:
        workbook.close()
    try:
        if formula_details:
            cache = load_workbook(path, read_only=True, data_only=True, keep_links=False)
            needed = {(sheet, coordinate) for sheet, coordinate, _ in formula_details}
            cached = {}
            for sheet in cache.worksheets:
                if not any(name == sheet.title for name, _ in needed):
                    continue
                sheet.reset_dimensions()
                for index, row in enumerate(sheet.iter_rows(max_col=MAX_COLUMNS), 1):
                    if index > MAX_ROWS or not needed:
                        break
                    _check_cancel(cancelled)
                    for cell in row:
                        if (sheet.title, getattr(cell, 'coordinate', None)) in needed:
                            cached[sheet.title, cell.coordinate] = cell.value
                            needed.discard((sheet.title, cell.coordinate))
            text.add('## 公式与缓存值（最多列出 100 项；缓存不代表已重算或已验证）')
            for sheet, coordinate, formula in formula_details:
                value = cached.get((sheet, coordinate))
                status = '缺少缓存，尚未重算' if value is None else f'已有缓存：{value}，可能过时'
                if not text.add(f'{sheet}!{coordinate}\t{formula}\t{status}'):
                    break
    finally:
        if cache is not None:
            cache.close()
    from .document_structure import office_figures
    office_figures(path, text, cancelled)


def _legacy_excel(path, text, cancelled):
    import xlrd

    workbook = xlrd.open_workbook(str(path), on_demand=True)
    visited = 0
    try:
        for name in workbook.sheet_names():
            _check_cancel(cancelled)
            sheet = workbook.sheet_by_name(name)
            heading = False
            for row in range(min(sheet.nrows, MAX_ROWS)):
                _check_cancel(cancelled)
                values = sheet.row_values(row, end_colx=min(sheet.ncols, MAX_COLUMNS))
                visited += len(values)
                if visited > MAX_CELLS:
                    text.truncated = True
                    return
                if not any(value != '' for value in values):
                    continue
                if not heading:
                    if not text.add(f'## 工作表：{name}'):
                        return
                    heading = True
                if not text.add(f'第 {row + 1} 行\t' + '\t'.join(map(str, values)).rstrip('\t')):
                    return
            if sheet.nrows > MAX_ROWS or sheet.ncols > MAX_COLUMNS:
                text.truncated = True
            workbook.unload_sheet(name)
    finally:
        workbook.release_resources()


def _document_digest(path, cancelled):
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        while chunk := handle.read(256 * 1024):
            _check_cancel(cancelled)
            size += len(chunk)
            if size > DOCUMENT_SIZE_LIMIT:
                raise ValueError('文档超过 32 MB，请拆分后添加')
            digest.update(chunk)
    return digest.digest()


def read_document(path, cancelled=None):
    path = Path(path)
    _check_cancel(cancelled)
    if not path.is_file():
        raise ValueError('文件不存在或不是普通文件')
    stat = path.stat()
    if stat.st_size > DOCUMENT_SIZE_LIMIT:
        raise ValueError('文档超过 32 MB，请拆分后添加')
    cache_key = (os.path.normcase(str(path.resolve())), _document_digest(path, cancelled))
    with _DOCUMENT_CACHE_LOCK:
        cached = _DOCUMENT_CACHE.get(cache_key)
        if cached is not None:
            _DOCUMENT_CACHE.move_to_end(cache_key)
            return cached
    suffix = path.suffix.lower()
    if suffix == '.doc':
        raise ValueError('旧版 .doc 文件请先另存为 .docx 后添加')
    parser = {'.pdf': _pdf, '.docx': _word, '.xlsx': _excel, '.xlsm': _excel, '.xls': _legacy_excel}.get(suffix)
    if parser is None:
        raise ValueError('不支持的文档格式')
    text = _Text()
    try:
        parser(path, text, cancelled)
    except (ValueError, CancelledError):
        raise
    except Exception as exc:
        raise ValueError('无法读取文档，请确认文件未损坏、未加密且格式正确') from exc
    _check_cancel(cancelled)
    document = text.result()
    if _document_digest(path, cancelled) != cache_key[1]:
        raise ValueError('读取期间文档发生变化，请重新添加')
    with _DOCUMENT_CACHE_LOCK:
        _DOCUMENT_CACHE[cache_key] = document
        _DOCUMENT_CACHE.move_to_end(cache_key)
        while len(_DOCUMENT_CACHE) > _DOCUMENT_CACHE_LIMIT:
            _DOCUMENT_CACHE.popitem(last=False)
    return document
