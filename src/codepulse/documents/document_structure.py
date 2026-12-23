"""Retain Office equations and chart references that plain paragraph text loses."""
from pathlib import Path
from zipfile import ZipFile
from lxml import etree as ET

_SAFE_XML_PARSER = ET.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


def _tag(node):
    return node.tag.rsplit('}', 1)[-1]


def _math(node, depth=0):
    if depth >= 64:
        return '[公式嵌套过深，需核对原式]'
    name = _tag(node)
    parts = {_tag(child): child for child in node}

    def value(key):
        return _math(parts[key], depth + 1) if key in parts else ''

    if name.endswith('Pr'):
        return ''
    if name == 'f':
        return f'\\frac{{{value("num")}}}{{{value("den")}}}'
    if name == 'sSup':
        return f'{{{value("e")}}}^{{{value("sup")}}}'
    if name == 'sSub':
        return f'{{{value("e")}}}_{{{value("sub")}}}'
    if name == 'sSubSup':
        return f'{{{value("e")}}}_{{{value("sub")}}}^{{{value("sup")}}}'
    if name == 'rad':
        degree = value('deg')
        return f'\\sqrt[{degree}]{{{value("e")}}}' if degree else f'\\sqrt{{{value("e")}}}'
    if name == 'nary':
        props = parts.get('naryPr')
        chars = [child for child in props if _tag(child) == 'chr'] if props is not None else []
        symbol = next(iter(chars[0].attrib.values()), '∑') if chars else '∑'
        command = {'∑': r'\sum', '∏': r'\prod', '∫': r'\int', '∬': r'\iint', '∮': r'\oint'}.get(symbol, symbol)
        sub, sup = value('sub'), value('sup')
        return command + ('_{' + sub + '}' if sub else '') + ('^{' + sup + '}' if sup else '') + '{' + value('e') + '}'
    if name == 'd':
        props = parts.get('dPr')
        delimiters = {_tag(child): next(iter(child.attrib.values()), '') for child in props} if props is not None else {}
        return delimiters.get('begChr', '(') + delimiters.get('sepChr', '|').join(_math(child, depth + 1) for child in node if _tag(child) == 'e') + delimiters.get('endChr', ')')
    if name == 'm':
        rows = [' & '.join(_math(child, depth + 1) for child in row if _tag(child) == 'e') for row in node if _tag(row) == 'mr']
        return r'\begin{matrix}' + r' \\ '.join(rows) + r'\end{matrix}'
    if name in {'limLow', 'limUpp'}:
        return ('\\underset' if name == 'limLow' else '\\overset') + '{' + value('lim') + '}{' + value('e') + '}'
    if name == 'bar':
        return r'\overline{' + value('e') + '}'
    if name == 't':
        return node.text or ''
    content = ''.join(_math(child, depth + 1) for child in node)
    if name not in {'oMath', 'oMathPara', 'r', 'e', 'num', 'den', 'deg', 'sub', 'sup', 'lim', 'box', 'fName', 'func', 'eqArr', 'mr'}:
        return '[复杂公式结构 ' + name + '，需核对原式：' + content + ']'
    return content


def paragraph_text(node):
    def walk(element):
        tag = _tag(element)
        if tag == 'oMath':
            return '$' + _math(element) + '$'
        if tag == 't':
            return element.text or ''
        if tag == 'tab':
            return '\t'
        if tag in {'br', 'cr'}:
            return '\n'
        return ''.join(walk(child) for child in element)
    return walk(node)


def office_figures(path, text, cancelled=None):
    from .document_text import _check_cancel, _check_package
    _check_package(path)
    prefix = 'word/' if Path(path).suffix.lower() == '.docx' else 'xl/'
    with ZipFile(path) as archive:
        names = archive.namelist()
        media = [name for name in names if name.startswith(prefix + 'media/')
                 and Path(name).suffix.lower() in {'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif', '.tif', '.tiff'}]
        if media:
            text.add(f'## 内嵌图片：{len(media)} 张（不是已解读的画面；用 read_document_image 按序号查看）')
            for index, name in enumerate(media[:30], 1):
                _check_cancel(cancelled)
                if not text.add(f'图片 {index}：{Path(name).name}'):
                    return
        charts = [name for name in names if name.startswith(prefix + 'charts/chart') and name.endswith('.xml')]
        for name in charts[:20]:
            _check_cancel(cancelled)
            root = ET.fromstring(archive.read(name), parser=_SAFE_XML_PARSER)
            fields = [node.text for node in root.iter() if _tag(node) in {'t', 'f', 'v'} and node.text]
            types = sorted({_tag(node) for node in root.iter() if _tag(node).endswith('Chart')})
            if not text.add(f'## 图表 {Path(name).name}：{", ".join(types)}\n标题/数据区域/缓存值（不是已重算结果）：' + ' | '.join(fields[:100])):
                return
        if len(media) > 30 or len(charts) > 20:
            text.truncated = True
