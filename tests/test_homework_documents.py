"""Actual scanned pages, equations, charts and generated-file verification."""
import asyncio
from concurrent.futures import CancelledError
from io import BytesIO
import json
from pathlib import Path
from threading import Event
from zipfile import ZipFile

import pytest
from PIL import Image, ImageDraw, ImageFont

from codepulse.documents import document_images, document_text
from codepulse.documents.document_text import read_document
from codepulse.documents.document_validation import validate_file
from codepulse.permission.engine import PermissionEngine
from codepulse.tool import new_default_registry


def scan(path, footer=False):
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    image = Image.new('RGB', (1000, 300), 'white')
    font_path = Path('C:/Windows/Fonts/arial.ttf')
    font = ImageFont.truetype(str(font_path), 48) if font_path.exists() else ImageFont.load_default(size=48)
    ImageDraw.Draw(image).text((40, 80), 'HOMEWORK ANSWER 42', font=font, fill='black')
    writer = canvas.Canvas(str(path), pagesize=(500, 240))
    writer.drawImage(ImageReader(image), 0, 50, width=500, height=150)
    if footer:
        writer.drawString(20, 20, 'page 1')
    writer.save()
    return path


def test_real_offline_ocr_reads_scan_and_keeps_source(tmp_path):
    path = scan(tmp_path / 'scan.pdf')
    original = path.read_bytes()
    result = read_document(path)
    assert 'HOMEWORK' in result.text.upper() and '42' in result.text
    assert 'OCR' in result.text and not result.truncated
    assert path.read_bytes() == original
    report = validate_file(path)
    assert report['status'] == 'structure_valid' and report['pages'] == 1


def test_scan_with_footer_uses_ocr_and_preserves_text_layer(tmp_path, monkeypatch):
    path = scan(tmp_path / 'mixed.pdf', footer=True)
    monkeypatch.setattr(document_images, 'recognize_image', lambda image, cancelled=None: '题目：计算 6 * 7')
    result = read_document(path)
    assert 'page 1' in result.text and '计算 6 * 7' in result.text


def test_ocr_budget_and_cancellation_are_explicit(tmp_path, monkeypatch):
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_blank_page(width=100, height=100)
    path = tmp_path / 'two.pdf'
    writer.write(path)
    monkeypatch.setattr(document_text, 'MAX_OCR_PAGES', 1)
    monkeypatch.setattr(document_images, 'recognize_image', lambda image, cancelled=None: '第一题')
    result = read_document(path)
    assert result.truncated and '预算' in result.text and '第 2 页' in result.text
    cancelled = Event()
    cancelled.set()
    with pytest.raises(CancelledError):
        read_document(path, cancelled)


def test_word_equations_and_embedded_images_survive_extraction(tmp_path):
    from docx import Document
    from docx.oxml import parse_xml
    from docx.shared import Inches
    document = Document()
    paragraph = document.add_paragraph('求值：')
    paragraph._p.append(parse_xml('''<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">
        <m:f><m:num><m:r><m:t>1</m:t></m:r></m:num><m:den><m:r><m:t>2</m:t></m:r></m:den></m:f>
        <m:sSup><m:e><m:r><m:t>x</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup>
        </m:oMath>'''))
    image = tmp_path / 'diagram.png'
    Image.new('RGB', (80, 60), 'blue').save(image)
    document.add_picture(str(image), width=Inches(1))
    path = tmp_path / 'question.docx'
    document.save(path)
    extracted = read_document(path).text
    assert r'\frac{1}{2}' in extracted and r'{x}^{2}' in extracted
    assert '内嵌图片：1 张' in extracted
    original = path.read_bytes()
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('read_document_image', {'path': path.name, 'mode': 'embedded'}))
    assert not result.is_error and result.image is not None
    assert '不是文档页码' in result.content
    assert path.read_bytes() == original
    assert validate_file(path)['equations'] == 1


def workbook(path, formula='=A2*B2'):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    book = Workbook()
    sheet = book.active
    sheet.title = 'Sales'
    sheet.append(['Quantity', 'Price', 'Total'])
    sheet.append([3, 20, formula])
    sheet.append([1, 10, '=SUM(A2:B3)'])
    other = book.create_sheet('Budget')
    other['A1'] = "='Sales'!C2+5"
    chart = BarChart()
    chart.title = 'Revenue'
    chart.add_data(Reference(sheet, min_col=3, min_row=1, max_row=3), titles_from_data=True)
    sheet.add_chart(chart, 'E2')
    book.save(path)
    book.close()
    return path


def test_spreadsheet_formulas_cache_and_chart_are_read_and_verified(tmp_path):
    path = workbook(tmp_path / 'data.xlsx')
    original = path.read_bytes()
    text = read_document(path).text
    assert '=A2*B2' in text and '缺少缓存' in text
    assert 'Revenue' in text and "'Sales'!$C$2:$C$3" in text
    report = validate_file(path)
    assert report['status'] == 'structure_valid'
    assert report['formula_count'] == 3
    assert report['calculation']['status'] == 'checked'
    values = {entry['cell']: entry for entry in report['calculation']['results']}
    assert values["'[BOOK.XLSX]SALES'!C2"]['value'] == 60
    assert values["'[BOOK.XLSX]SALES'!C3"]['value'] == 34
    assert values["'[BOOK.XLSX]BUDGET'!A1"]['value'] == 65
    assert all(entry['cache_status'] == 'missing' for entry in values.values())
    assert path.read_bytes() == original


def test_wrong_formula_cache_is_detected(tmp_path):
    path = workbook(tmp_path / 'stale.xlsx')
    buffer = BytesIO()
    with ZipFile(path) as source, ZipFile(buffer, 'w') as target:
        for name in source.namelist():
            data = source.read(name)
            if name == 'xl/worksheets/sheet1.xml':
                data = data.replace(b'<f>A2*B2</f><v></v>', b'<f>A2*B2</f><v>1</v>')
            target.writestr(name, data)
    path.write_bytes(buffer.getvalue())
    result = validate_file(path)
    entry = next(item for item in result['calculation']['results'] if item['cell'].endswith('!C2'))
    assert entry['cached'] == 1 and entry['value'] == 60 and entry['cache_status'] == 'differs'


@pytest.mark.parametrize('formula', ['=WEBSERVICE("https://example.com")', '=[other.xlsx]Sheet1!A1', '=SUM(A:A)'])
def test_unsupported_formula_is_unverified_not_silently_passed(tmp_path, formula):
    result = validate_file(workbook(tmp_path / 'unsupported.xlsx', formula))
    assert result['calculation']['status'] == 'unverified'


def test_division_by_zero_is_reported_as_formula_error(tmp_path):
    result = validate_file(workbook(tmp_path / 'error.xlsx', '=1/0'))
    assert result['calculation']['status'] == 'partial'
    assert any(item['status'] == 'error' and '#DIV/0!' in item['value'] for item in result['calculation']['results'])


@pytest.mark.parametrize('suffix', ['.docx', '.xlsx', '.pdf', '.png', '.json'])
def test_fake_or_broken_files_do_not_pass_validation(tmp_path, suffix):
    path = tmp_path / ('fake' + suffix)
    path.write_text('not the promised format', encoding='utf-8')
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('validate_file', {'path': path.name}))
    assert result.is_error and json.loads(result.content)['status'] == 'invalid'


@pytest.mark.parametrize('tool', ['read_document_image', 'validate_file'])
def test_new_document_tools_keep_path_permissions(tmp_path, tool):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    assert engine.check(tool, {'path': 'inside.pdf'}).effect == 'allow'
    assert engine.check(tool, {'path': str(tmp_path.parent / 'outside.pdf')}).effect == 'ask'
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute(tool, {'path': str(tmp_path.parent / 'outside.pdf')}))
    assert result.is_error and result.code == 'path_outside_project'


def test_document_image_is_real_pdf_page_and_rejects_invalid_index(tmp_path):
    path = scan(tmp_path / 'page.pdf')
    registry = new_default_registry(tmp_path)
    result = asyncio.run(registry.execute('read_document_image', {'path': path.name, 'index': 1}))
    assert not result.is_error and result.image is not None
    bad = asyncio.run(registry.execute('read_document_image', {'path': path.name, 'index': 0}))
    assert bad.is_error


@pytest.mark.parametrize('vision', [True, False])
@pytest.mark.parametrize('tool_loading', ['full', 'adaptive'])
def test_actual_agent_exposes_document_images_only_to_vision_models(tmp_path, vision, tool_loading):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from test_general_agent import Provider, collect
    path = scan(tmp_path / 'question.pdf')
    frames = [
        [ToolCallComplete('page', 'read_document_image', {'path': path.name}), StreamEnd(stop_reason='tool_calls')],
        [ToolCallComplete('check', 'validate_file', {'path': path.name}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('已核对。'), StreamEnd()],
    ]
    offset = int(tool_loading == 'adaptive')
    if offset:
        frames.insert(0, [ToolCallComplete('discover-pages', 'discover_tools',
                      {'names': ['read_document_image', 'validate_file']}), StreamEnd(stop_reason='tool_calls')])
    provider = Provider(frames)
    provider.capabilities = frozenset({'tool_use', 'vision'} if vision else {'tool_use'})
    conversation = Conversation()
    conversation.add_user('核对这份题目')
    events = collect(Agent(provider, new_default_registry(tmp_path), tool_loading=tool_loading), conversation)
    assert events[-1].done and not any(event.err for event in events)
    names = {item['name'] for item in provider.requests[offset].tools}
    assert ('read_document_image' in names) is vision
    result = provider.requests[1 + offset].messages[-1].tool_results[0]
    if vision:
        assert not result.is_error and result.image is not None
    else:
        assert result.is_error and 'vision_unavailable' in result.content
    checked = provider.requests[2 + offset].messages[-1].tool_results[0]
    assert not checked.is_error and json.loads(checked.content)['pages'] == 1


def test_ocr_cache_avoids_repeated_inference_and_changes_with_image(monkeypatch):
    class Output:
        txts = ['recognized']
    calls = []
    class Engine:
        def __call__(self, image):
            calls.append(image.size)
            return Output()
    monkeypatch.setattr(document_images, '_engine', Engine())
    # Use an OrderedDict because hits update recency.
    from collections import OrderedDict
    monkeypatch.setattr(document_images, '_ocr_cache', OrderedDict())
    first = Image.new('RGB', (100, 40), 'black')
    assert document_images.recognize_image(first) == 'recognized'
    assert document_images.recognize_image(first.copy()) == 'recognized'
    assert len(calls) == 1
    first.putpixel((0, 0), (255, 255, 255))
    document_images.recognize_image(first)
    assert len(calls) == 2


def test_formula_worker_timeout_does_not_pass_or_modify_source(monkeypatch):
    import subprocess
    from codepulse.documents import document_validation
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 20)
    monkeypatch.setattr(document_validation.subprocess, 'run', timeout)
    result = document_validation._calculate({}, [])
    assert result['status'] == 'unverified' and '已终止' in result['reason']


def test_formula_ranges_keep_blank_cells_and_report_cycle_unresolved():
    from codepulse.formula_worker import calculate
    result = calculate({'cells': {'A1': 3, 'A2': None, 'A3': 5, 'A4': '=SUM(A1:A3)'}, 'targets': ['A4']})
    assert result['results'][0]['value'] == 8
    cycle = calculate({'cells': {'A1': '=A2', 'A2': '=A1'}, 'targets': ['A1', 'A2']})
    assert cycle['status'] == 'partial'


def test_excel_dates_and_quoted_sheet_names_are_calculated(tmp_path):
    from datetime import datetime
    from openpyxl import Workbook
    path = tmp_path / 'date.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = '课程 数据'
    sheet['A1'] = datetime(2024, 3, 15)
    sheet['B1'] = '=YEAR(A1)'
    book.create_sheet('结果')['A1'] = "='课程 数据'!B1+1"
    book.save(path)
    book.close()
    report = validate_file(path)
    assert report['calculation']['status'] == 'checked'
    assert [item['value'] for item in report['calculation']['results']] == [2024, 2025]
