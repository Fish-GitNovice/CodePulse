"""Shared file glyphs, optically balanced for compact 16–20px UI rows.

Original paths with compact editor-style proportions: quiet tonal fill,
consistent rounded strokes and clearly different open/closed folder fronts.
"""

from pathlib import Path

# 后缀 → 图标种类只在这里判定。文件树、产物卡片以前各写一份后缀表，
# 加一类文件要改两处，于是 .docx / .xlsx 一直落到通用纸页上。
HTML_SUFFIXES = {'.html', '.htm'}
CONFIG_SUFFIXES = {'.properties', '.ini', '.cfg', '.conf', '.env', '.yaml', '.yml', '.toml'}
DOCUMENT_SUFFIXES = {'.doc', '.docx', '.pdf', '.odt', '.rtf', '.pages'}
SHEET_SUFFIXES = {'.xls', '.xlsx', '.xlsm', '.csv', '.ods', '.numbers'}
CODE_SUFFIXES = {'.py', '.pyw', '.js', '.ts', '.tsx', '.jsx', '.json', '.css', '.sql', '.sh',
                 '.ps1', '.rs', '.go', '.c', '.h', '.cpp', '.java', '.vue', '.svelte'}


def file_icon_kind(path):
    """Return the glyph kind for a file path; folders are decided by the caller."""
    from .desktop_workspace_data import IMAGE_SUFFIXES, VIDEO_SUFFIXES
    name = Path(path).name.lower()
    suffix = Path(path).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return 'image_color'
    if suffix in VIDEO_SUFFIXES:
        return 'video_color'
    if suffix in {'.py', '.pyw'}:
        return 'python'
    if suffix in {'.md', '.markdown'}:
        return 'markdown_color'
    if suffix in HTML_SUFFIXES:
        return 'html_color'
    if suffix in DOCUMENT_SUFFIXES:
        return 'document_color'
    if suffix in SHEET_SUFFIXES:
        return 'sheet_color'
    if suffix in CONFIG_SUFFIXES or name == '.env' or name.startswith('.env.'):
        return 'config_color'
    if suffix in CODE_SUFFIXES:
        return 'code_color'
    return 'file_color'


FOLDER_BODY = (
    '<path d="M3.25 8V6.75A1.75 1.75 0 0 1 5 5h4.1a2 2 0 0 1 1.6.8l.9 1.2h7.4'
    'a1.75 1.75 0 0 1 1.75 1.75V18A1.75 1.75 0 0 1 19 19.75H5'
    'A1.75 1.75 0 0 1 3.25 18Z" fill="currentColor" fill-opacity=".06"/>'
    '<path d="M3.5 9.5h17"/>'
)
OPEN_FOLDER_BODY = (
    '<path d="M3.25 16.5V6.75A1.75 1.75 0 0 1 5 5h4.1a2 2 0 0 1 1.6.8l.9 1.2h6.65'
    'A1.75 1.75 0 0 1 20 8.75V10"/>'
    '<path d="M4.6 11h15.5a1.15 1.15 0 0 1 1.1 1.5l-1.85 6'
    'a1.75 1.75 0 0 1-1.67 1.25H5.1a1.75 1.75 0 0 1-1.73-1.52l-.7-5.25'
    'A1.75 1.75 0 0 1 4.6 11Z" fill="currentColor" fill-opacity=".08"/>'
)
PAGE_BODY = (
    '<path d="M13.5 3.25H6.75A1.75 1.75 0 0 0 5 5v14'
    'a1.75 1.75 0 0 0 1.75 1.75h10.5A1.75 1.75 0 0 0 19 19V8.75Z"/>'
    '<path d="M13.5 3.5v3.75A1.5 1.5 0 0 0 15 8.75h3.75"/>'
)


def _outline(body):
    return '<g stroke-width="1.75">' + body + '</g>'


def _tonal_page(color, symbol):
    return (f'<g color="{color}" stroke="currentColor" stroke-width="1.65">'
            '<g fill="currentColor" fill-opacity=".10">' + PAGE_BODY + '</g>'
            + symbol + '</g>')


FILE_ICONS = {
    'markdown_color': '<g stroke="none"><path fill="#14b1bf" d="M6 2h9l5 5v13a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2Z"/><path fill="#9ce1e6" d="M15 2v5h5Z"/></g><path stroke="white" stroke-width="1.8" d="M8 18v-7l4 5 4-5v7"/>',
    'python': '<g stroke="none"><path fill="#3776ab" d="M12 2c-6 0-5.5 2.6-5.5 5.5H12v1H4C0 8.5 1 16 5 16h2v-3c0-2 1.5-3.5 3.5-3.5H16V5c0-2-1.5-3-4-3Z"/><path fill="#ffd343" d="M12 22c6 0 5.5-2.6 5.5-5.5H12v-1h8c4 0 3-7.5-1-7.5h-2v3c0 2-1.5 3.5-3.5 3.5H8V19c0 2 1.5 3 4 3Z"/><circle fill="white" cx="9" cy="5" r="1"/><circle fill="white" cx="15" cy="19" r="1"/></g>',
    'html_color': _tonal_page('#d77b3b',
        '<path d="m9.25 12-2 2.25 2 2.25m5.5-4.5 2 2.25-2 2.25m-2-5-1.5 5.5"/>'),
    'config_color': _tonal_page('#269e96',
        '<path d="M8 12h8M8 17h8"/>'
        '<circle cx="10.5" cy="12" r="1.5" fill="currentColor" stroke="none"/>'
        '<circle cx="13.5" cy="17" r="1.5" fill="currentColor" stroke="none"/>'),
    'code_color': _tonal_page('#7e85df',
        '<path d="m9.5 11.75-2.25 2.5 2.25 2.5m5-5 2.25 2.5-2.25 2.5"/>'),
    # 交付物里最常见的两类：作业/报告（Word 蓝）和表格（Excel 绿）。
    # 之前它们和普通文本共用灰色纸页，产物卡片上看不出是文档还是脚本。
    'document_color': _tonal_page('#2b579a',
        '<path d="M8.5 11.5h7" stroke-width="2.2"/>'
        '<path d="M8.5 15h7M8.5 18.25h4.5"/>'),
    'sheet_color': _tonal_page('#1d7044',
        '<path d="M8 12.5h8M8 15.5h8M8 18.5h8M11.25 12.5v6M14.5 12.5v6"/>'),
    'file_color': _tonal_page('#8895a7', '<path d="M8.5 12h7M8.5 15h7M8.5 18h4"/>'),
    'image_color': (
        '<rect x="2.75" y="3.75" width="18.5" height="16.5" rx="3.25"'
        ' fill="#2ba9e6" stroke="none"/>'
        '<circle cx="8" cy="8.75" r="1.5" fill="white" stroke="none"/>'
        '<path d="m5 16.75 3.75-4 3.25 3 3.25-5 3.75 6"'
        ' stroke="white" stroke-width="1.65"/>'
    ),
    # 视频和图片一样是"看一眼就知道是什么"的产物，必须有自己的颜色：
    # 以前 .mp4 落到 file_color（问号纸页），用户看到的就是一个不明文件。
    'video_color': (
        '<g stroke="none"><path fill="#8b5cf6" d="M6 2h9l5 5v13a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V4'
        'a2 2 0 0 1 2-2Z"/><path fill="#d8ccff" d="M15 2v5h5Z"/></g>'
        '<path fill="white" stroke="white" stroke-width="1.2" stroke-linejoin="round"'
        ' d="M10.9 11.9 15.1 14.4 10.9 16.9Z"/>'
    ),
    'markdown': '<rect stroke="#ad967d" x="2" y="6" width="20" height="13"/><path stroke="#ad967d" stroke-width="2" d="M5 16V9l3 4 3-4v7m5-7v6m-2-2 2 2 2-2"/>',
    'folder': _outline(FOLDER_BODY),
    'folder_closed': _outline(FOLDER_BODY),
    'folder_menu': _outline(FOLDER_BODY),
    'folder_open': _outline(OPEN_FOLDER_BODY),
    'file': _outline(PAGE_BODY + '<path d="M8.5 12h7M8.5 16h5"/>'),
    'code': _outline(PAGE_BODY + '<path d="m9.5 11.75-2 2.25 2 2.25m5-4.5 2 2.25-2 2.25"/>'),
    'image': _outline('<rect x="3.25" y="4.25" width="17.5" height="15.5" rx="2.25"/>'
                      '<circle cx="8" cy="9" r="1.15" fill="currentColor" stroke="none"/>'
                      '<path d="m3.5 16 4.25-4 3.5 3.25 3.5-5 5.75 7.5"/>'),
    'directory': _outline('<path d="M4.25 4.5v12a2 2 0 0 0 2 2H9M4.5 7.5H9"/>'
                          '<rect x="9.5" y="3.75" width="10.25" height="7" rx="1.75"/>'
                          '<rect x="9.5" y="15" width="10.25" height="6.25" rx="1.75"/>'),
    'project': _outline('<rect x="3.5" y="3.5" width="6.5" height="6.5" rx="1.6"/>'
                        '<rect x="14" y="3.5" width="6.5" height="6.5" rx="1.6"/>'
                        '<rect x="3.5" y="14" width="6.5" height="6.5" rx="1.6"/>'
                        '<rect x="14" y="14" width="6.5" height="6.5" rx="1.6"/>'),
}
