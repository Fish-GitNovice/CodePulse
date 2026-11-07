"""Shared file glyphs: solid folded pages with distinct colors and symbols.

File cards and compact explorer rows use the same optically balanced artwork.
Navigation and folder controls retain their lighter outline treatment.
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
    from codepulse.desktop.workspace.desktop_workspace_data import IMAGE_SUFFIXES, VIDEO_SUFFIXES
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


def _filled_page(color, fold, symbol):
    """One silhouette and fold for every file, independent of the UI palette."""
    return (f'<g stroke="none"><path fill="{color}" d="M6 2h9l5 5v13'
            'a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2Z"/>'
            f'<path fill="{fold}" d="M15 2v5h5Z"/></g>'
            '<g fill="none" stroke="white" stroke-width="1.65"'
            ' stroke-linecap="round" stroke-linejoin="round">' + symbol + '</g>')


FILE_ICONS = {
    'markdown_color': _filled_page('#14b1bf', '#9ce1e6',
        '<path stroke-width="1.8" d="M8 18v-7l4 5 4-5v7"/>'),
    'python': _filled_page('#3776ab', '#ffd343',
        '<path stroke-width="1.4" d="M7 18v-7h2.5a2 2 0 0 1 0 4H7'
        'M13.5 12v2.5a1.75 1.75 0 0 0 3.5 0V12m0 0v5a2 2 0 0 1-2 2"/>'),
    'html_color': _filled_page('#d77b3b', '#f2bd96',
        '<path d="M9 11.5 6.75 14.5 9 17.5M15 11.5 17.25 14.5 15 17.5M13 10.5 11 18.5"/>'),
    'config_color': _filled_page('#268d82', '#a4ddd4',
        '<path d="M8 12h8M8 17h8"/>'
        '<circle cx="10.5" cy="12" r="1.5" fill="#268d82"/>'
        '<circle cx="13.5" cy="17" r="1.5" fill="#268d82"/>'),
    'code_color': _filled_page('#7767ce', '#cfc5f2',
        '<path d="M9.5 11.5 7 14.5 9.5 17.5M14.5 11.5 17 14.5 14.5 17.5"/>'),
    'document_color': _filled_page('#3976c8', '#a9cbf5',
        '<path d="M8 11.5h8" stroke-width="2"/>'
        '<path d="M8 15h8M8 18.25h5"/>'),
    'sheet_color': _filled_page('#25835b', '#a1d5bb',
        '<g stroke-width="1.2"><rect x="7.5" y="10.5" width="9" height="8" rx=".5"/>'
        '<path d="M7.5 13.2h9M7.5 15.8h9M10.5 10.5v8M13.5 10.5v8"/></g>'),
    'file_color': _filled_page('#7b8798', '#c9d0db',
        '<path d="M8 12h8M8 15h8M8 18h5"/>'),
    'image_color': _filled_page('#279ac2', '#abe1ed',
        '<circle cx="9" cy="11" r="1.2" fill="white" stroke="none"/>'
        '<path d="M7.2 18 10.3 14.2 12.7 16.1 15.2 12.8 17 18Z"'
        ' fill="white" stroke="none"/>'),
    'video_color': _filled_page('#8b5cf6', '#d8ccff',
        '<path fill="white" stroke="white" stroke-width="1.2" stroke-linejoin="round"'
        ' d="M10.9 11.9 15.1 14.4 10.9 16.9Z"/>'),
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
