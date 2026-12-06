"""Bounded OOXML inspection; explicit constraints, no slideshow execution."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import posixpath
from lxml import etree as ET
from zipfile import BadZipFile, ZipFile

_SAFE_XML_PARSER = ET.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)

from .document_text import DOCUMENT_SIZE_LIMIT, _check_cancel, _check_package

NS = {'p': 'http://schemas.openxmlformats.org/presentationml/2006/main',
      'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
      'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
REL = '{http://schemas.openxmlformats.org/package/2006/relationships}Relationship'


def inspect_presentation(path, cancelled=None):
    path = Path(path)
    if path.suffix.lower() != '.pptx' or not path.is_file() or not 0 < path.stat().st_size <= DOCUMENT_SIZE_LIMIT:
        raise ValueError('需要非空且不超过 32 MB 的 PPTX 文件')
    _check_package(path)
    try:
        with ZipFile(path) as book:
            def xml(name):
                _check_cancel(cancelled)
                return ET.fromstring(book.read(name), parser=_SAFE_XML_PARSER)

            def relationships(part):
                name = str(PurePosixPath(part).parent / '_rels' / (PurePosixPath(part).name + '.rels'))
                if name not in book.namelist():
                    return {}
                result = {}
                for rel in xml(name).findall(REL):
                    if rel.get('TargetMode') == 'External':
                        continue
                    target = rel.get('Target', '')
                    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(part), target))
                    if target.startswith('/'):
                        resolved = target.lstrip('/')
                    if resolved.startswith('../'):
                        raise ValueError('无效的包内关系路径')
                    result[rel.get('Id')] = (resolved, rel.get('Type', '').rsplit('/', 1)[-1])
                return result

            def text(element):
                return ''.join(element.itertext()) if element is not None else ''

            rels = relationships('ppt/presentation.xml')
            slides = []
            presentation = xml('ppt/presentation.xml')
            if presentation.tag != '{%s}presentation' % NS['p']:
                raise ValueError('无效的演示文稿主结构')
            for ref in presentation.findall('p:sldIdLst/p:sldId', NS):
                part, kind = rels[ref.get('{%s}id' % NS['r'])]
                if kind != 'slide':
                    raise ValueError('页面关系类型无效')
                slide = xml(part)
                if slide.tag != '{%s}sld' % NS['p']:
                    raise ValueError('无效的页面结构')
                title, sizes, body = '', [], 0
                title_found = False
                for shape in slide.findall('.//p:sp', NS):
                    ph = shape.find('p:nvSpPr/p:nvPr/p:ph', NS)
                    is_title = ph is not None and ph.get('type') in {'title', 'ctrTitle'}
                    paragraphs = shape.findall('p:txBody/a:p', NS)
                    if is_title:
                        title_found = True
                        title += ''.join(text(t) for t in shape.findall('.//a:t', NS))
                        for run in shape.findall('.//a:r', NS):
                            if text(run.find('a:t', NS)).strip():
                                props = run.find('a:rPr', NS)
                                sizes.append(float(props.get('sz')) / 100 if props is not None and props.get('sz') else None)
                    else:
                        body += sum(bool(''.join(text(t) for t in p.findall('.//a:t', NS)).strip()) for p in paragraphs)
                tables = [{'rows': len(t.findall('a:tr', NS)), 'columns': len(t.findall('a:tblGrid/a:gridCol', NS))}
                          for t in slide.findall('.//a:tbl', NS)]
                links = relationships(part)
                charts = 0
                for node in slide.iter('{http://schemas.openxmlformats.org/drawingml/2006/chart}chart'):
                    chart_part, chart_kind = links[node.get('{%s}id' % NS['r'])]
                    if chart_kind != 'chart':
                        raise ValueError('图表关系类型无效')
                    if xml(chart_part).find('{http://schemas.openxmlformats.org/drawingml/2006/chart}chart') is None:
                        raise ValueError('图表对象内容无效')
                    charts += 1
                notes = ''
                for target, rel_kind in links.values():
                    if rel_kind == 'notesSlide':
                        for shape in xml(target).findall('.//p:sp', NS):
                            ph = shape.find('p:nvSpPr/p:nvPr/p:ph', NS)
                            if ph is not None and ph.get('type') == 'body':
                                notes += ''.join(text(t) for t in shape.findall('.//a:t', NS))
                slides.append({'slide': len(slides) + 1, 'title': title, 'title_placeholder': title_found,
                               'title_sizes_pt': sizes, 'body_paragraphs': body, 'tables': tables,
                               'charts': charts, 'notes_chars': len(notes.strip())})
            if not slides:
                raise ValueError('演示文稿没有页面')
            return {'slide_count': len(slides), 'slides': slides}
    except (BadZipFile, ET.ParseError, KeyError, TypeError) as exc:
        raise ValueError(f'PPTX 结构无法解析：{type(exc).__name__}') from exc


def check_presentation(path, rules, slide=None, cancelled=None):
    if not rules:
        raise ValueError('需要声明具体的演示文稿验收规则')
    report = inspect_presentation(path, cancelled)
    if slide is not None and not 1 <= slide <= report['slide_count']:
        raise ValueError('指定页码不存在')
    failures = []
    if 'slide_count' in rules and report['slide_count'] != rules['slide_count']:
        failures.append(f"页数 {report['slide_count']}，要求 {rules['slide_count']}")
    selected = report['slides'] if slide is None else [report['slides'][slide - 1]]
    for item in selected:
        problems = []
        if 'title_contains' in rules and rules['title_contains'] not in item['title']:
            problems.append('标题占位符缺少指定文字')
        if rules.get('title_placeholder') and not item['title_placeholder']:
            problems.append('缺少标题占位符')
        if 'min_title_pt' in rules:
            sizes = item['title_sizes_pt']
            if not sizes or any(size is None or size < rules['min_title_pt'] for size in sizes):
                problems.append('标题字号未显式设置或小于下限')
        if 'max_body_paragraphs' in rules and item['body_paragraphs'] > rules['max_body_paragraphs']:
            problems.append(f"正文要点 {item['body_paragraphs']} 条，超过 {rules['max_body_paragraphs']}")
        if item['notes_chars'] < rules.get('min_notes_chars', 0):
            problems.append('讲者备注字数不足')
        if rules.get('require_chart') and not item['charts']:
            problems.append('缺少真实图表对象')
        if rules.get('require_table') and not item['tables']:
            problems.append('缺少真实表格对象')
        if 'min_table_rows' in rules or 'min_table_columns' in rules:
            if not any(t['rows'] >= rules.get('min_table_rows', 0)
                       and t['columns'] >= rules.get('min_table_columns', 0) for t in item['tables']):
                problems.append('表格行列数不足')
        failures.extend(f"第 {item['slide']} 页：{problem}" for problem in problems)
    return not failures, {'path': str(Path(path).resolve()), **report, 'failures': failures,
                          'not_checked': ['未声明的要求、内容事实、图表数值和视觉排版']}
