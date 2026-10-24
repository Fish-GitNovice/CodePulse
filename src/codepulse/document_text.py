"""Bounded document text for model attachments; never run on the UI thread."""
from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile


DOCUMENT_SUFFIXES = {'.pdf', '.docx', '.doc', '.xlsx', '.xlsm', '.xls'}
DOCUMENT_SIZE_LIMIT = 32_000_000
TEXT_LIMIT = 96_000
TOTAL_TEXT_LIMIT = 192_000
MAX_ROWS = 5000
MAX_COLUMNS = 128
MAX_CELLS = 50_000
MAX_PAGES = 500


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


def _check_package(path):
    with ZipFile(path) as archive:
        if sum(info.file_size for info in archive.infolist()) > 64_000_000:
            raise ValueError('文档解压后超过 64 MB，请拆分后添加')


def _pdf(path, text, cancelled):
    from pypdf import PdfReader

    with path.open('rb') as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted and not reader.decrypt(''):
            raise ValueError('PDF 已加密，请解密后再添加')
        for index, page in enumerate(reader.pages, 1):
            _check_cancel(cancelled)
            if index > MAX_PAGES:
                text.truncated = True
                break
            content = page.extract_text() or ''
            if content.strip() and not text.add(f'## 第 {index} 页\n{content}'):
                break
    if not text.parts:
        raise ValueError('PDF 中没有可读取的文字；扫描件请先进行 OCR，或以图片添加')


def _word(path, text, cancelled):
    from docx import Document
    from docx.table import Table

    _check_package(path)
    document = Document(str(path))
    for block in document.iter_inner_content():
        _check_cancel(cancelled)
        if isinstance(block, Table):
            for row in block.rows:
                _check_cancel(cancelled)
                values = [''] * row.grid_cols_before + [cell.text for cell in row.cells]
                if not text.add('\t'.join(values)):
                    return
        elif not text.add(block.text):
            return


def _excel(path, text, cancelled):
    from openpyxl import load_workbook

    _check_package(path)
    workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    visited = 0
    try:
        for sheet in workbook.worksheets:
            _check_cancel(cancelled)
            heading = False
            rows = min(sheet.max_row or MAX_ROWS, MAX_ROWS)
            columns = min(sheet.max_column or MAX_COLUMNS, MAX_COLUMNS)
            for index, values in enumerate(sheet.iter_rows(max_row=rows, max_col=columns, values_only=True), 1):
                _check_cancel(cancelled)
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
            if (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > MAX_COLUMNS:
                text.truncated = True
    finally:
        workbook.close()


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


def read_document(path, cancelled=None):
    path = Path(path)
    _check_cancel(cancelled)
    if not path.is_file():
        raise ValueError('文件不存在或不是普通文件')
    if path.stat().st_size > DOCUMENT_SIZE_LIMIT:
        raise ValueError('文档超过 32 MB，请拆分后添加')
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
    return text.result()
