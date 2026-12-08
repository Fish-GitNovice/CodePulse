"""Reproducible document delivery check; no remote model, API key or fabricated observations."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path


def create_sample(output):
    from docx import Document
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt
    from openpyxl import Workbook
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.top_margin = section.bottom_margin = Cm(2)
    section.left_margin = section.right_margin = Cm(2.2)
    for name in ['Normal', 'Title', 'Heading 1', 'Heading 2']:
        style = document.styles[name]
        style.font.name = 'Microsoft YaHei'
        style.element.get_or_add_rPr().rFonts.set(qn('w:eastAsia'), 'Microsoft YaHei')
    for border in document.styles.element.xpath('.//w:pBdr'):
        border.getparent().remove(border)
    normal = document.styles['Normal']
    normal.font.size = Pt(10.5)
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.15
    document.add_heading('数学与数据处理练习', 0)
    document.add_paragraph('课程练习 · 解题过程与计算结果')
    document.add_heading('一、二次方程', 1)
    document.add_paragraph('题目：求方程 x² − 5x + 6 = 0 的实数根，并代回检验。')
    document.add_paragraph('因式分解：(x − 2)(x − 3) = 0，因此 x₁ = 2，x₂ = 3。')
    assert all(root * root - 5 * root + 6 == 0 for root in (2, 3))
    document.add_paragraph('验算：2² − 5 × 2 + 6 = 0；3² − 5 × 3 + 6 = 0。两个根均满足原式。')
    document.add_heading('二、加权平均分', 1)
    document.add_paragraph('三次练习分数分别为 80、90、85，权重为 30%、30%、40%。')
    paragraph = document.add_paragraph('加权平均分：')
    paragraph._p.append(parse_xml('''<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">
      <m:f><m:num><m:r><m:t>80×30+90×30+85×40</m:t></m:r></m:num>
      <m:den><m:r><m:t>100</m:t></m:r></m:den></m:f>
      <m:r><m:t>=85</m:t></m:r></m:oMath>'''))
    document.add_paragraph('结论：权重之和为 100%，加权平均分为 85 分。电子表格中保留计算公式，可独立核算。')
    document.add_page_break()
    document.add_heading('三、数据整理练习', 1)
    document.add_paragraph('下表用于练习记录编号、分值与核对说明。跨页时重复表头，行高由内容自动决定。')
    table = document.add_table(rows=1, cols=3)
    table.style = 'Light Shading Accent 1'
    table.autofit = False
    for column, width in zip(table.columns, [1.8, 2, 12.8]):
        column.width = Cm(width)
    for cell, title in zip(table.rows[0].cells, ['编号', '分值', '核对说明']):
        cell.text = title
    repeat = OxmlElement('w:tblHeader')
    table.rows[0]._tr.get_or_add_trPr().append(repeat)
    for number in range(1, 39):
        row = table.add_row()
        for cell, value in zip(row.cells, [str(number), str(60 + number % 31), '已按编号核对分值，保留原始数值，便于复算。']):
            cell.text = value
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.space_after = Pt(5)
                paragraph.paragraph_format.space_before = Pt(5)
    for row in table.rows:
        row.cells[0].width, row.cells[1].width, row.cells[2].width = Cm(1.8), Cm(2), Cm(12.8)
    conclusion = document.add_paragraph('核对结论：共 38 条记录，编号连续，分值均处于 60 至 90 分之间。')
    conclusion.paragraph_format.space_before = Pt(8)
    word = output / 'sample-homework.docx'
    document.save(word)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Scores'
    sheet.append(['Exercise', 'Weight', 'Score', 'Weighted score'])
    for index, (weight, score) in enumerate([(0.3, 80), (0.3, 90), (0.4, 85)], 2):
        sheet.append([f'Exercise {index - 1}', weight, score, f'=B{index}*C{index}'])
        sheet[f'B{index}'].number_format = '0%'
    sheet.append(['Total', '=SUM(B2:B4)', None, '=SUM(D2:D4)'])
    for letter in 'ABCD':
        sheet.column_dimensions[letter].width = 22
    excel = output / 'sample-scores.xlsx'
    workbook.save(excel)
    workbook.close()
    return word, excel


def check_delivery(output):
    from codepulse.documents.document_images import document_image
    from codepulse.documents.document_text import read_document
    from codepulse.documents.document_validation import validate_file
    output = Path(output)
    word, excel = create_sample(output)
    snapshots = {path.name: sha256(path.read_bytes()).hexdigest() for path in (word, excel)}
    word_report, excel_report = validate_file(word), validate_file(excel)
    assert word_report['layout']['status'] == 'rendered', word_report
    assert word_report['layout']['pages'] >= 3, word_report
    assert not word_report['layout']['findings'], word_report['layout']['findings']
    assert r'\frac' in read_document(word).text
    assert '38' in read_document(word).text
    assert excel_report['calculation']['status'] == 'checked', excel_report
    values = {entry['cell'].split('!')[-1]: entry['value'] for entry in excel_report['calculation']['results']}
    assert values == {'D2': 24, 'D3': 27, 'D4': 34, 'B5': 1, 'D5': 85}, values
    pages = []
    for index in range(1, word_report['layout']['pages'] + 1):
        image, _ = document_image(word, index)
        try:
            target = output / f'page-{index}.png'
            image.save(target)
            pages.append(str(target.resolve()))
        finally:
            image.close()
    assert all(sha256(path.read_bytes()).hexdigest() == snapshots[path.name] for path in (word, excel))
    report = {'word': word_report, 'excel': excel_report, 'page_images': pages,
              'originals_unchanged': True, 'numeric_answers_checked': True,
              'scope': '代表性文件交付链路；不是远程模型做题或所有真实作业的质量验收'}
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('.codepulse/qa/homework-delivery'))
    report = check_delivery(parser.parse_args().output)
    print(json.dumps({'status': 'checked', 'pages': report['word']['layout']['pages'],
                      'numeric_answers_checked': report['numeric_answers_checked'], 'scope': report['scope']}))
