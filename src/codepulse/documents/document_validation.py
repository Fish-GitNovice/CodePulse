"""Read-only checks of deliverable structure and bounded spreadsheet calculations."""
from __future__ import annotations

import csv
import io
from collections import OrderedDict
from copy import deepcopy
import hashlib
from concurrent.futures import CancelledError
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import subprocess
import threading
from time import monotonic
from zipfile import ZipFile

from codepulse.child_env import filtered_environment
from codepulse.worker_launch import worker_argv
from .document_text import DOCUMENT_SIZE_LIMIT, MAX_COLUMNS, MAX_ROWS, _check_package

CALC_CELLS = 5000
CALC_FORMULAS = 200


def _calculate(cells, targets):
    try:
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
        result = subprocess.run(worker_argv('codepulse.formula_worker'),
                                input=json.dumps({'cells': cells, 'targets': targets}, ensure_ascii=True),
                                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20,
                                env=filtered_environment(internal_worker=True), **options)
        if result.returncode:
            return {'status': 'unverified', 'reason': '公式核算引擎无法完成，未验证计算结果'}
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return {'status': 'unverified', 'reason': '公式核算超过 20 秒，已终止；原文件未修改'}
    except (ValueError, OSError, UnicodeError):
        return {'status': 'unverified', 'reason': '公式核算引擎不可用，未验证计算结果'}


def _spreadsheet(path, report):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.utils.datetime import to_excel
    book = load_workbook(path, read_only=True, keep_links=False, data_only=False)
    cache = None
    cells, targets, errors, visited = {}, [], [], 0
    report['sheets'] = []
    try:
        for sheet in book:
            # The optional worksheet dimension is a hint. Streaming writers may
            # omit it, and other producers sometimes leave a stale A1:A1.
            sheet.reset_dimensions()
            extent = {'name': sheet.title, 'rows': 0, 'columns': 0}
            report['sheets'].append(extent)
            for row_index, row in enumerate(sheet.iter_rows(), 1):
                extent['rows'] = row_index
                extent['columns'] = max(extent['columns'], len(row))
                if row_index > MAX_ROWS:
                    report['calculation'] = {'status': 'unverified', 'reason': '数据范围超过预算'}
                    report['warnings'].append('仅检查了部分单元格，未核算整个表格')
                    return
                for column_index, cell in enumerate(row, 1):
                    if column_index > MAX_COLUMNS:
                        report['calculation'] = {'status': 'unverified', 'reason': '数据范围超过预算'}
                        report['warnings'].append('仅检查了部分单元格，未核算整个表格')
                        return
                    visited += 1
                    if visited > CALC_CELLS:
                        report['warnings'].append('表格超过 5000 单元格的自动核算范围；请按任务用脚本处理所需范围')
                        report['calculation'] = {'status': 'unverified', 'reason': '超过核算预算'}
                        return
                    value = cell.value
                    if isinstance(value, (date, datetime, time, timedelta)):
                        value = to_excel(value, book.epoch)
                    coordinate = f'{get_column_letter(column_index)}{row_index}'
                    key = "'[BOOK.XLSX]" + sheet.title.replace("'", "''").upper() + "'!" + coordinate
                    if cell.data_type == 'f':
                        targets.append(key)
                    elif isinstance(value, str) and value.startswith('='):
                        report['calculation'] = {'status': 'unverified', 'reason': '含等号开头的纯文本，不能将其当作公式核算'}
                        report['warnings'].append('文件包含等号开头的文本值，需要定向核算以保留文字语义')
                        return
                    if cell.data_type == 'e':
                        errors.append(f'{sheet.title}!{coordinate}：{value}')
                    if cell.data_type == 'f' and not isinstance(value, str):
                        cells[key] = None
                    else:
                        cells[key] = value if value is None or isinstance(value, (str, int, float, bool)) else str(value)
        if len(targets) > CALC_FORMULAS:
            report['calculation'] = {'status': 'unverified', 'reason': '超过 200 个公式的自动核算预算'}
        elif targets:
            report['calculation'] = _calculate(cells, targets)
            cache = load_workbook(path, read_only=True, keep_links=False, data_only=True)
            cached = {}
            needed = set(targets)
            try:
                for sheet in cache:
                    if not needed:
                        break
                    sheet.reset_dimensions()
                    for index, row in enumerate(sheet.iter_rows(max_col=MAX_COLUMNS), 1):
                        if index > MAX_ROWS or not needed:
                            break
                        for cell in row:
                            if not hasattr(cell, 'coordinate'):
                                continue
                            key = "'[BOOK.XLSX]" + sheet.title.replace("'", "''").upper() + "'!" + cell.coordinate
                            if key in needed:
                                cached[key] = cell.value
                                needed.discard(key)
            finally:
                cache.close()
            for entry in report['calculation'].get('results', []):
                old = cached.get(entry['cell'])
                entry['cached'] = old if old is None or isinstance(old, (str, int, float, bool)) else str(old)
                if old is None:
                    entry['cache_status'] = 'missing'
                elif entry['status'] == 'calculated':
                    import math
                    value = entry['value']
                    same = math.isclose(old, value, rel_tol=1e-9, abs_tol=1e-9) if type(old) in (int, float) and type(value) in (int, float) else old == value
                    entry['cache_status'] = 'matches' if same else 'differs'
                else:
                    entry['cache_status'] = 'unverified'
            entries = report['calculation'].get('results', [])
            if any(entry['status'] == 'error' for entry in entries):
                report['status'] = 'issues_found'
                report['warnings'].append('独立核算发现公式错误，请检查 calculation.results 中的单元格')
            if any(entry.get('cache_status') == 'differs' for entry in entries):
                report['status'] = 'issues_found'
                report['warnings'].append('现有 Excel 缓存与独立核算结果不一致；请重算并检查后交付')
            if report['calculation']['status'] != 'checked':
                report['warnings'].append('部分或全部公式未完成核算：' + report['calculation'].get('reason', '存在无法解析或计算的公式'))
            report['warnings'].append('公式独立核算不写回 Excel 缓存；不支持的函数、外部引用和复杂公式必须另外核验')
        else:
            report['calculation'] = {'status': 'not_needed', 'reason': '没有公式'}
    finally:
        report['cell_errors'] = errors[:30]
        report['formula_count'] = len(targets)
        if errors:
            report['status'] = 'issues_found'
            report['warnings'].append('发现 Excel 错误值，请修复后交付')
        book.close()
        if cache is not None:
            cache.close()


_VALIDATION_VERSION = 3
_VALIDATION_CACHE = OrderedDict()
_CACHE_LOCK = threading.RLock()
_VALIDATION_LOCKS = [threading.RLock() for _ in range(32)]


def _fingerprint(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(part)
    return digest.digest()


def validate_file(path, cancelled=None):
    """Reuse verified identical bytes briefly; authorization stays with callers.

    Hash on every access, even when size/mtime match. A bounded process-local
    cache never upgrades an unsupported, partial, or transiently failed check.
    """
    from .document_images import _acquire, _cancel
    path = Path(path).resolve()
    _cancel(cancelled)
    try:
        eligible = path.is_file() and 0 < path.stat().st_size <= DOCUMENT_SIZE_LIMIT
    except OSError:
        eligible = False
    if not eligible:
        return _validate_file(path, cancelled)
    lock = _VALIDATION_LOCKS[hash(str(path)) % len(_VALIDATION_LOCKS)]
    _acquire(lock, cancelled)
    try:
        digest = _fingerprint(path)
        engine = None
        if path.suffix.lower() == '.docx':
            try:
                from .document_layout import renderer_executable
                executable = renderer_executable()
                stamp = executable.stat()
                engine = str(executable), stamp.st_size, stamp.st_mtime_ns
            except (OSError, ValueError):
                pass  # Unavailable rendering is validated normally, never cached as complete.
        key = (str(path), digest, _VALIDATION_VERSION, os.environ.get('CODEPULSE_SOFFICE'),
               engine, CALC_CELLS, CALC_FORMULAS)
        with _CACHE_LOCK:
            entry = _VALIDATION_CACHE.get(key)
            if entry is not None and monotonic() - entry[0] < 300:
                _cancel(cancelled)
                _VALIDATION_CACHE.move_to_end(key)
                return deepcopy(entry[1])
        report = _validate_file(path, cancelled)
        _cancel(cancelled)
        if not path.is_file() or digest != _fingerprint(path):
            report['status'] = 'invalid'
            report['warnings'].append('校验期间文件内容发生变化，必须重新校验')
            return report
        report['content_sha256'] = digest.hex()
        complete = (report['status'] == 'structure_valid'
                    and report.get('layout', {}).get('status', 'rendered') == 'rendered'
                    and report.get('calculation', {}).get('status') in (None, 'not_needed', 'checked'))
        if complete:
            with _CACHE_LOCK:
                _VALIDATION_CACHE[key] = monotonic(), deepcopy(report)
                _VALIDATION_CACHE.move_to_end(key)
                while len(_VALIDATION_CACHE) > 32:
                    _VALIDATION_CACHE.popitem(last=False)
        return report
    except OSError:
        # File replacement/removal can race the hash or the validation pass.
        # Let the existing validator return its structured error report.
        return _validate_file(path, cancelled)
    finally:
        lock.release()


def _validate_file(path, cancelled=None):
    path = Path(path)
    report = {'path': str(path), 'status': 'structure_valid', 'checks': [], 'warnings': [],
              'not_checked': ['题目答案正确性、来源真实性、完整排版与视觉布局']}
    try:
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError('文件不存在或为空')
        report['size'] = path.stat().st_size
        if report['size'] > DOCUMENT_SIZE_LIMIT:
            raise ValueError('自动校验上限为 32 MB，请拆分后检查')
        suffix = path.suffix.lower()
        if suffix in {'.docx', '.xlsx', '.xlsm', '.pptx'}:
            _check_package(path)
            with ZipFile(path) as archive:
                if archive.testzip():
                    raise ValueError('Office 压缩包校验失败')
            report['checks'].append('Office 真实压缩包及 CRC 校验')
        if suffix == '.pptx':
            from .presentation_validation import inspect_presentation
            report.update(inspect_presentation(path, cancelled))
            report['checks'].append('PowerPoint 页面、标题、备注、表格与图表结构重新解析；规格须另用 presentation checks 核验')
        elif suffix == '.docx':
            from docx import Document
            document = Document(path)
            report.update(paragraphs=len(document.paragraphs), tables=len(document.tables),
                          equations=len(document.element.xpath('.//m:oMath')))
            report['checks'].append('Word 正文、表格与公式结构重新打开')
            from .document_layout import inspect_layout
            report['layout'] = inspect_layout(path, cancelled)
            if report['layout']['status'] == 'rendered':
                report['checks'].append('Word 全部页面实际渲染及基础排版风险检查')
            elif report['layout']['status'] == 'partial':
                report['checks'].append('Word 部分页面实际渲染及基础排版风险检查')
            report['warnings'].extend(report['layout']['warnings'])
            if report['layout']['findings']:
                report['warnings'].append('发现需要视觉核对的排版风险，见 layout.findings；不能作为排版已通过交付')
        elif suffix in {'.xlsx', '.xlsm'}:
            _spreadsheet(path, report)
            report['checks'].append('Excel 工作表与单元格重新读取')
        elif suffix == '.pdf':
            from .pdf_probe import probe_pdf
            from .document_images import render_pdf_page
            # 结构探测在子进程里做（硬超时），加密与页数都由它给出；这里不再
            # 二次构造 PdfReader——那等于把刚刚被隔离出去的解析风险又请回来。
            info = probe_pdf(path)
            count = info['pages']
            if not count:
                raise ValueError('PDF 没有页面')
            report['pages'] = count
            for index in sorted({1, count}):
                render_pdf_page(path, index, cancelled).close()
            report['checks'].append('PDF 页面结构及首页/末页实际渲染')
            report['warnings'].append('页面渲染成功不代表文字无缺失、图片无裁切或整份排版正确')
        elif suffix in {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}:
            from .document_images import load_image
            image = load_image(path)
            try:
                report['decoded_size'] = list(image.size)
            finally:
                image.close()
            report['checks'].append('图片像素实际解码')
        elif suffix in {
            '.json', '.jsonl', '.ndjson', '.csv', '.tsv',
            '.txt', '.log', '.md', '.rst', '.tex',
            '.yaml', '.yml', '.toml', '.xml', '.ini', '.cfg', '.conf',
            '.py', '.pyi', '.html', '.htm', '.css', '.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx',
            '.java', '.kt', '.go', '.rs', '.c', '.h', '.cpp', '.hpp', '.cs', '.rb', '.php', '.swift',
            '.sql', '.sh', '.bash', '.ps1', '.bat', '.cmd',
        }:
            try:
                raw = path.read_text(encoding='utf-8-sig')
            except UnicodeDecodeError:
                raw = path.read_text(encoding='gb18030')
            if not raw.strip():
                raise ValueError('文本内容为空或仅包含空白')
            if '\0' in raw:
                raise ValueError('不是有效文本文件')
            if suffix == '.json':
                json.loads(raw)
            elif suffix in {'.jsonl', '.ndjson'}:
                line_count = 0
                for line_no, line in enumerate(raw.split('\n'), 1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        json.loads(stripped)
                    except ValueError as exc:
                        raise ValueError(f'第 {line_no} 行不是合法 JSON：{exc}') from exc
                    line_count += 1
                report['rows'] = line_count
            elif suffix in {'.yaml', '.yml'}:
                from codepulse import bounded_yaml
                bounded_yaml.loads(raw)
            elif suffix == '.toml':
                import tomllib
                tomllib.loads(raw)
            elif suffix in {'.csv', '.tsv'}:
                rows = csv.reader(io.StringIO(raw, newline=''), delimiter='\t' if suffix == '.tsv' else ',', strict=True)
                report['rows'] = sum(1 for _ in rows)
            elif suffix == '.py':
                compile(raw, str(path), 'exec')
                report['checks'].append('Python 语法编译（未执行代码）')
            report['checks'].append('文本编码与对应格式解析')
        else:
            report['status'] = 'unsupported'
            report['warnings'].append('此格式没有专用验证器，不能据文件存在判定有效')
    except CancelledError:
        raise
    except Exception as exc:
        report['status'] = 'invalid'
        report['warnings'].append(f'无法通过文件校验：{type(exc).__name__}：{exc}')
    return report
