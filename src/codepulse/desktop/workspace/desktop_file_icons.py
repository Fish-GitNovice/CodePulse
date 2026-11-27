"""Shared file glyphs: creative, minimalist flat/duotone silhouettes by format.

Each file family uses its own clean, recognizable silhouette (no gradients, no
heavy shadows, and no cookie-cutter box around every language) so long file
lists scan effortlessly in both light and dark themes.
"""

from pathlib import Path

# ── 后缀与文件名分类表（统一入口） ────────────────────────────────────────────
MARKDOWN_SUFFIXES = {'.md', '.markdown', '.mdx', '.qmd'}
PDF_SUFFIXES = {'.pdf'}
DOCUMENT_SUFFIXES = {'.doc', '.docx', '.odt', '.rtf', '.pages', '.wps', '.epub'}
SHEET_SUFFIXES = {'.xls', '.xlsx', '.xlsm', '.xlsb', '.csv', '.tsv', '.ods', '.numbers'}
PRESENTATION_SUFFIXES = {'.ppt', '.pptx', '.key', '.odp', '.pps', '.ppsx'}
TEXT_SUFFIXES = {'.txt', '.log', '.rst', '.adoc', '.org'}
AUDIO_SUFFIXES = {'.mp3', '.wav', '.flac', '.aac', '.ogg', '.m4a', '.wma', '.opus'}
VECTOR_SUFFIXES = {'.svg', '.ai', '.eps', '.fig', '.sketch', '.psd'}
ARCHIVE_SUFFIXES = {
    '.zip', '.tar', '.gz', '.tgz', '.bz2', '.xz', '.7z', '.rar', '.whl',
    '.jar', '.war', '.apk', '.dmg', '.iso',
}
PYTHON_SUFFIXES = {'.py', '.pyw', '.pyi', '.pyx', '.ipynb'}
JAVA_SUFFIXES = {'.java', '.kt', '.kts'}
JAVASCRIPT_SUFFIXES = {'.js', '.mjs', '.cjs'}
TYPESCRIPT_SUFFIXES = {'.ts', '.mts', '.cts'}
REACT_SUFFIXES = {'.jsx', '.tsx'}
VUE_SUFFIXES = {'.vue'}
HTML_SUFFIXES = {'.html', '.htm', '.xhtml', '.svelte', '.astro', '.jsp'}
CSS_SUFFIXES = {'.css', '.scss', '.sass', '.less', '.styl'}
JSON_SUFFIXES = {'.json', '.jsonl', '.json5', '.jsonc', '.ndjson'}
XML_SUFFIXES = {'.xml', '.xsd', '.xsl', '.xslt', '.plist', '.xaml', '.csproj', '.pom'}
DATABASE_SUFFIXES = {'.sql', '.db', '.sqlite', '.sqlite3', '.duckdb', '.parquet'}
SHELL_SUFFIXES = {'.sh', '.bash', '.zsh', '.fish', '.ps1', '.psm1', '.bat', '.cmd'}
CONFIG_SUFFIXES = {
    '.properties', '.ini', '.cfg', '.conf', '.env', '.yaml', '.yml',
    '.toml', '.lock', '.gradle',
}
CODE_SUFFIXES = {
    '.rs', '.go', '.c', '.h', '.cpp', '.hpp', '.cc', '.cxx', '.cs',
    '.swift', '.rb', '.php', '.dart', '.lua', '.r', '.scala', '.ex',
    '.exs', '.erl', '.hs', '.zig', '.nim', '.proto', '.graphql', '.gql',
    '.wasm', '.groovy',
}

_SHELL_FILENAMES = {'makefile', 'justfile', 'cmakelists.txt', 'gradlew', 'mvnw'}
_CONFIG_FILENAMES = {
    'dockerfile', 'containerfile', '.gitignore', '.gitattributes', '.gitmodules',
    '.editorconfig', '.prettierrc', '.eslintrc', '.dockerignore', '.npmrc',
    '.yarnrc', '.envrc',
}
_TEXT_FILENAMES = {'license', 'copying', 'notice', 'authors', 'contributors'}


def file_icon_kind(path):
    """Return the glyph kind for a file path; folders are decided by the caller."""
    from codepulse.desktop.workspace.desktop_workspace_data import IMAGE_SUFFIXES, VIDEO_SUFFIXES
    p = Path(path)
    name = p.name.lower()
    suffix = p.suffix.lower()

    if name == '.env' or name.startswith('.env.') or name in _CONFIG_FILENAMES:
        return 'config_color'
    if name in _SHELL_FILENAMES:
        return 'shell_color'
    if name in _TEXT_FILENAMES:
        return 'text_color'
    if name.endswith('.d.ts'):
        return 'typescript_color'

    if suffix in IMAGE_SUFFIXES:
        return 'image_color'
    if suffix in VIDEO_SUFFIXES:
        return 'video_color'
    if suffix in AUDIO_SUFFIXES:
        return 'audio_color'
    if suffix in VECTOR_SUFFIXES:
        return 'vector_color'
    if suffix in ARCHIVE_SUFFIXES:
        return 'archive_color'
    if suffix in PYTHON_SUFFIXES:
        return 'python'
    if suffix in JAVA_SUFFIXES:
        return 'java_color'
    if suffix in MARKDOWN_SUFFIXES:
        return 'markdown_color'
    if suffix in VUE_SUFFIXES:
        return 'vue_color'
    if suffix in HTML_SUFFIXES:
        return 'html_color'
    if suffix in CSS_SUFFIXES:
        return 'css_color'
    if suffix in REACT_SUFFIXES:
        return 'react_color'
    if suffix in TYPESCRIPT_SUFFIXES:
        return 'typescript_color'
    if suffix in JAVASCRIPT_SUFFIXES:
        return 'javascript_color'
    if suffix in JSON_SUFFIXES:
        return 'json_color'
    if suffix in XML_SUFFIXES:
        return 'xml_color'
    if suffix in DATABASE_SUFFIXES:
        return 'database_color'
    if suffix in SHELL_SUFFIXES:
        return 'shell_color'
    if suffix in PDF_SUFFIXES:
        return 'pdf_color'
    if suffix in DOCUMENT_SUFFIXES:
        return 'document_color'
    if suffix in SHEET_SUFFIXES:
        return 'sheet_color'
    if suffix in PRESENTATION_SUFFIXES:
        return 'presentation_color'
    if suffix in TEXT_SUFFIXES:
        return 'text_color'
    if suffix in CONFIG_SUFFIXES:
        return 'config_color'
    if suffix in CODE_SUFFIXES:
        return 'code_color'
    return 'file_color'


# ── 单色线性文件夹与工作台线框图标 ───────────────────────────────────────────
FOLDER_BODY = (
    '<path d="M3.25 7.5A2.25 2.25 0 0 1 5.5 5.25h3.35a1.8 1.8 0 0 1 1.44.72l.82 1.08'
    'h7.39a2.25 2.25 0 0 1 2.25 2.25V17.5a2.25 2.25 0 0 1-2.25 2.25h-13'
    'A2.25 2.25 0 0 1 3.25 17.5Z" fill="currentColor" fill-opacity=".08"/>'
    '<path d="M3.5 9.6h17"/>'
)
OPEN_FOLDER_BODY = (
    '<path d="M3.25 16.5V7.5A2.25 2.25 0 0 1 5.5 5.25h3.35a1.8 1.8 0 0 1 1.44.72l.82 1.08'
    'h6.39a2.1 2.1 0 0 1 2.1 2.1v1.1"/>'
    '<path d="M4.65 10.9h15.35a1.2 1.2 0 0 1 1.15 1.54l-1.75 5.8'
    'a2.0 2.0 0 0 1-1.9 1.41H5.2a1.9 1.9 0 0 1-1.88-1.64l-.65-5.05'
    'a1.85 1.85 0 0 1 1.98-2.06Z" fill="currentColor" fill-opacity=".10"/>'
)
PAGE_BODY = (
    '<path d="M13.8 3.25H7.25A2.0 2.0 0 0 0 5.25 5.25v13.5'
    'a2.0 2.0 0 0 0 2.0 2.0h9.5A2.0 2.0 0 0 0 18.75 18.75V8.2Z"/>'
    '<path d="M13.75 3.4v3.4A1.5 1.5 0 0 0 15.25 8.3h3.4"/>'
)


def _outline(body):
    return '<g stroke-width="1.65">' + body + '</g>'


def _doc_sheet(accent: str, mark: str = '', *, fill_opacity: str = '0.10') -> str:
    """Clean folded-page silhouette reserved for document/text/generic formats."""
    return (
        f'<g fill="none" stroke="{accent}" stroke-width="1.5" '
        'stroke-linecap="round" stroke-linejoin="round">'
        f'<path fill="{accent}" fill-opacity="{fill_opacity}" '
        'd="M14.0 3.2H7.2A2.0 2.0 0 0 0 5.2 5.2V18.8'
        'A2.0 2.0 0 0 0 7.2 20.8H16.8A2.0 2.0 0 0 0 18.8 18.8V8.0Z"/>'
        '<path d="M14.0 3.3V6.6A1.4 1.4 0 0 0 15.4 8.0H18.7"/>'
        + mark +
        '</g>'
    )


# ── 标志性极简图形（扁平 / 双色，无渐变、无杂边） ────────────────────────────
_PYTHON_ICON = (
    '<g stroke="none">'
    '<path fill="#3b82f6" d="M11.9 3.8C8.8 3.8 8.0 5.1 8.0 6.8V8.7H12.2V9.5H6.3'
    'C4.8 9.5 3.8 10.7 3.8 12.8C3.8 14.9 4.8 16.1 6.3 16.1H8.0V14.0'
    'C8.0 12.2 9.4 10.9 11.2 10.9H14.9C16.1 10.9 17.0 10.0 17.0 8.7V6.4'
    'C17.0 4.9 15.5 3.8 11.9 3.8Z'
    'M9.8 5.4A0.85 0.85 0 1 1 9.8 7.1A0.85 0.85 0 1 1 9.8 5.4Z"/>'
    '<path fill="#eab308" d="M12.1 20.2C15.2 20.2 16.0 18.9 16.0 17.2V15.3H11.8V14.5H17.7'
    'C19.2 14.5 20.2 13.3 20.2 11.2C20.2 9.1 19.2 7.9 17.7 7.9H16.0V10.0'
    'C16.0 11.8 14.6 13.1 12.8 13.1H9.1C7.9 13.1 7.0 14.0 7.0 15.3V17.6'
    'C7.0 19.1 8.5 20.2 12.1 20.2Z'
    'M14.2 18.6A0.85 0.85 0 1 1 14.2 16.9A0.85 0.85 0 1 1 14.2 18.6Z"/>'
    '</g>'
)

_MARKDOWN_ICON = (
    '<rect x="3.4" y="5.6" width="17.2" height="12.8" rx="3.0" '
    'fill="#0ea5e9" fill-opacity="0.12" stroke="#0284c7" stroke-width="1.5"/>'
    '<g stroke="none" fill="#0284c7">'
    '<path d="M6.2 15.2V8.9H7.8L9.65 11.75L11.5 8.9H13.1V15.2H11.7V11.2'
    'L10.0 13.8H9.3L7.6 11.2V15.2Z"/>'
    '<path d="M15.65 8.9V12.5H14.3L16.35 15.35L18.4 12.5H17.05V8.9Z"/>'
    '</g>'
)


FILE_ICONS = {
    'python': _PYTHON_ICON,
    'change_python': _PYTHON_ICON,
    'markdown_color': _MARKDOWN_ICON,
    'markdown': _MARKDOWN_ICON,
    'change_markdown': _MARKDOWN_ICON,

    # Java / Kotlin：极简热咖啡杯（标志性轮廓，无多余底托与外框）
    'java_color': (
        '<g fill="none" stroke="#e11d48" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">'
        '<path stroke="#f97316" d="M10.2 4.4C11.1 5.4 9.5 6.4 10.4 7.5"/>'
        '<path stroke="#f97316" d="M13.5 4.2C14.4 5.2 12.8 6.2 13.7 7.4"/>'
        '<path fill="#e11d48" fill-opacity="0.12" '
        'd="M5.6 10.0H15.6V14.2A4.4 4.4 0 0 1 11.2 18.6H10.0A4.4 4.4 0 0 1 5.6 14.2Z"/>'
        '<path d="M15.6 10.9H17.4A2.0 2.0 0 0 1 17.4 14.9H15.6"/>'
        '</g>'
    ),

    # JavaScript：经典右下角 JS 琥珀方章
    'javascript_color': (
        '<rect x="3.8" y="3.8" width="16.4" height="16.4" rx="3.8" fill="#facc15" stroke="none"/>'
        '<g fill="none" stroke="#1c1917" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M11.6 11.0V16.0A1.65 1.65 0 0 1 8.4 16.5"/>'
        '<path d="M17.8 11.7C17.3 10.7 15.0 10.6 14.6 11.9C14.2 13.2 18.1 13.5 17.8 15.4'
        'C17.6 16.9 15.1 17.0 14.1 16.0"/>'
        '</g>'
    ),

    # TypeScript：经典右下角 TS 钴蓝方章
    'typescript_color': (
        '<rect x="3.8" y="3.8" width="16.4" height="16.4" rx="3.8" fill="#2563eb" stroke="none"/>'
        '<g fill="none" stroke="#ffffff" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M7.0 11.2H11.6M9.3 11.2V16.9"/>'
        '<path d="M17.7 11.8C17.2 10.8 14.9 10.8 14.6 12.0C14.3 13.3 18.0 13.5 17.8 15.4'
        'C17.6 16.8 15.1 17.0 14.1 16.0"/>'
        '</g>'
    ),

    # React：极简三轨原子
    'react_color': (
        '<g fill="none" stroke="#0ea5e9" stroke-width="1.4">'
        '<ellipse cx="12.0" cy="12.0" rx="8.0" ry="3.1"/>'
        '<ellipse cx="12.0" cy="12.0" rx="8.0" ry="3.1" transform="rotate(60 12 12)"/>'
        '<ellipse cx="12.0" cy="12.0" rx="8.0" ry="3.1" transform="rotate(120 12 12)"/>'
        '</g>'
        '<circle cx="12.0" cy="12.0" r="1.7" fill="#0ea5e9" stroke="none"/>'
    ),

    # Vue：经典双层 V
    'vue_color': (
        '<path stroke="none" fill="#10b981" d="M3.8 5.2H8.2L12.0 11.8L15.8 5.2H20.2L12.0 19.4Z"/>'
        '<path stroke="none" fill="#334155" d="M7.2 5.2H10.2L12.0 8.3L13.8 5.2H16.8L12.0 13.5Z"/>'
    ),

    # HTML：标志性 HTML5 盾牌 + 居中尖括号
    'html_color': (
        '<path fill="#f97316" stroke="none" '
        'd="M4.8 4.0H19.2L17.9 17.9L12.0 20.1L6.1 17.9Z"/>'
        '<g fill="none" stroke="#ffffff" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M10.1 9.0L7.5 11.7L10.1 14.4M13.9 9.0L16.5 11.7L13.9 14.4"/>'
        '</g>'
    ),

    # CSS：轻盈双色井号 #
    'css_color': (
        '<g fill="none" stroke-width="2.1" stroke-linecap="round">'
        '<path stroke="#818cf8" d="M5.2 9.2H19.4M4.6 14.8H18.8"/>'
        '<path stroke="#4f46e5" d="M10.2 5.0L8.2 19.0M15.8 5.0L13.8 19.0"/>'
        '</g>'
    ),

    # JSON：利落青绿花括号 { } + 琥珀冒号
    'json_color': (
        '<g fill="none" stroke="#0d9488" stroke-width="1.95" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9.3 5.2C7.6 5.2 7.0 6.1 7.0 7.6V9.7C7.0 10.9 6.1 12.0 4.7 12.0'
        'C6.1 12.0 7.0 13.1 7.0 14.3V16.4C7.0 17.9 7.6 18.8 9.3 18.8"/>'
        '<path d="M14.7 5.2C16.4 5.2 17.0 6.1 17.0 7.6V9.7C17.0 10.9 17.9 12.0 19.3 12.0'
        'C17.9 12.0 17.0 13.1 17.0 14.3V16.4C17.0 17.9 16.4 18.8 14.7 18.8"/>'
        '</g>'
        '<circle cx="12.0" cy="9.8" r="1.15" fill="#f59e0b" stroke="none"/>'
        '<circle cx="12.0" cy="14.2" r="1.15" fill="#f59e0b" stroke="none"/>'
    ),

    # XML：极简琥珀色标签胶囊 < / >
    'xml_color': (
        '<rect x="3.5" y="6.0" width="17.0" height="12.0" rx="3.2" '
        'fill="#f59e0b" fill-opacity="0.14" stroke="#d97706" stroke-width="1.5"/>'
        '<g fill="none" stroke="#d97706" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9.4 9.6L6.8 12.0L9.4 14.4M14.6 9.6L17.2 12.0L14.6 14.4M13.0 8.9L11.0 15.1"/>'
        '</g>'
    ),

    # Config（yaml / properties / env / Dockerfile）：极简扁平六齿齿轮
    'config_color': (
        '<g fill="none" stroke="#0d9488" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12.0" cy="12.0" r="4.3" fill="#0d9488" fill-opacity="0.14"/>'
        '<circle cx="12.0" cy="12.0" r="1.6" fill="#0d9488" stroke="none"/>'
        '<path d="M12.0 4.6V6.7M12.0 17.3V19.4M5.6 8.3L7.4 9.35M16.6 14.65L18.4 15.7'
        'M18.4 8.3L16.6 9.35M7.4 14.65L5.6 15.7"/>'
        '</g>'
    ),

    # Database / SQL：极简双色圆柱数据库
    'database_color': (
        '<g stroke="#0284c7" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
        '<path fill="#0284c7" fill-opacity="0.12" '
        'd="M5.4 7.2V16.8C5.4 18.4 8.35 19.6 12.0 19.6C15.65 19.6 18.6 18.4 18.6 16.8V7.2Z"/>'
        '<ellipse cx="12.0" cy="7.2" rx="6.6" ry="2.5" fill="#0284c7" fill-opacity="0.22"/>'
        '<path fill="none" d="M5.4 12.0C5.4 13.6 8.35 14.7 12.0 14.7C15.65 14.7 18.6 13.6 18.6 12.0"/>'
        '</g>'
    ),

    # Shell / Makefile：极简深灰终端小窗 >_
    'shell_color': (
        '<rect x="3.6" y="4.6" width="16.8" height="14.8" rx="3.4" fill="#334155" stroke="none"/>'
        '<g fill="none" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path stroke="#34d399" d="M7.2 9.2L10.6 12.0L7.2 14.8"/>'
        '<path stroke="#e2e8f0" d="M12.2 15.0H16.8"/>'
        '</g>'
    ),

    # 通用源代码（Rust / Go / C / C++ / C# / Swift / PHP 等）：极简紫色圆角代码徽标
    'code_color': (
        '<rect x="3.8" y="3.8" width="16.4" height="16.4" rx="4.2" '
        'fill="#8b5cf6" fill-opacity="0.13" stroke="#7c3aed" stroke-width="1.5"/>'
        '<g fill="none" stroke="#7c3aed" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9.6 9.2L6.8 12.0L9.6 14.8M14.4 9.2L17.2 12.0L14.4 14.8M13.1 8.4L10.9 15.6"/>'
        '</g>'
    ),

    # PDF：标志性红色 PDF 文档页
    'pdf_color': _doc_sheet(
        '#dc2626',
        '<rect x="6.4" y="11.6" width="11.2" height="5.8" rx="1.4" fill="#dc2626" stroke="none"/>'
        '<g stroke="#ffffff" stroke-width="1.15">'
        '<path d="M7.8 16.0V13.0H9.0A0.9 0.9 0 0 1 9.0 14.8H7.8"/>'
        '<path d="M11.1 13.0V16.0H12.0A1.5 1.5 0 0 0 12.0 13.0Z"/>'
        '<path d="M16.1 13.0H14.5V16.0M14.5 14.5H15.8"/>'
        '</g>',
        fill_opacity='0.08',
    ),

    # Word / 文档：标志性蓝色文档页
    'document_color': _doc_sheet(
        '#2563eb',
        '<rect x="7.8" y="6.2" width="4.4" height="2.0" rx="0.9" fill="#2563eb" stroke="none"/>'
        '<path d="M8.0 11.4H16.0M8.0 14.3H16.0M8.0 17.2H13.0"/>',
    ),

    # Excel / CSV：标志性绿色表格页
    'sheet_color': _doc_sheet(
        '#059669',
        '<rect x="7.8" y="10.8" width="8.4" height="7.0" rx="1.1" fill="#10b981" fill-opacity="0.14"/>'
        '<path d="M7.8 13.4H16.2M7.8 15.7H16.2M12.0 10.8V17.8"/>',
    ),

    # PPT：横向 16:10 橙色幻灯片
    'presentation_color': (
        '<rect x="3.5" y="5.0" width="17.0" height="11.8" rx="2.6" '
        'fill="#f97316" fill-opacity="0.13" stroke="#ea580c" stroke-width="1.5"/>'
        '<path fill="none" stroke="#ea580c" stroke-width="1.5" stroke-linecap="round" '
        'd="M9.0 19.3L12.0 17.0L15.0 19.3"/>'
        '<circle cx="8.9" cy="10.9" r="2.5" fill="#f97316" fill-opacity="0.25" stroke="none"/>'
        '<path fill="#ea580c" stroke="none" d="M8.9 10.9V8.4A2.5 2.5 0 1 1 6.7 12.1Z"/>'
        '<g stroke="#ea580c" stroke-width="1.5" stroke-linecap="round">'
        '<path d="M13.2 9.6H17.3M13.2 12.2H16.2"/>'
        '</g>'
    ),

    # 纯文本 / 日志：简洁灰色线条纸页
    'text_color': _doc_sheet(
        '#64748b',
        '<path d="M8.2 11.6H15.8M8.2 14.4H15.8M8.2 17.2H12.6"/>',
        fill_opacity='0.07',
    ),

    # 图片：横向风景画框
    'image_color': (
        '<rect x="3.5" y="4.6" width="17.0" height="14.8" rx="3.0" '
        'fill="#0ea5e9" fill-opacity="0.12" stroke="#0284c7" stroke-width="1.5"/>'
        '<circle cx="8.6" cy="9.0" r="1.45" fill="#f59e0b" stroke="none"/>'
        '<path fill="#0284c7" fill-opacity="0.32" stroke="none" '
        'd="M4.4 18.6L9.2 12.6L12.5 15.7L15.0 13.0L19.6 18.6Z"/>'
        '<path fill="none" stroke="#0284c7" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" '
        'd="M4.6 18.2L9.2 12.6L12.5 15.7L15.0 13.0L19.4 18.2"/>'
    ),

    # 矢量 / 设计稿：极简品红钢笔尖
    'vector_color': (
        '<g fill="none" stroke="#c026d3" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round">'
        '<path fill="#d946ef" fill-opacity="0.14" '
        'd="M12.0 4.0L18.4 11.6L15.2 18.6H8.8L5.6 11.6Z"/>'
        '<path d="M12.0 4.0V10.6"/>'
        '<circle cx="12.0" cy="12.4" r="1.8" fill="#c026d3" fill-opacity="0.25"/>'
        '<path d="M7.6 18.6H16.4"/>'
        '</g>'
    ),

    # 视频：创意极简紫色场记板 + 播放三角
    'video_color': (
        '<rect x="3.6" y="4.8" width="16.8" height="15.0" rx="3.0" '
        'fill="#8b5cf6" fill-opacity="0.13" stroke="#7c3aed" stroke-width="1.5"/>'
        '<path fill="none" stroke="#7c3aed" stroke-width="1.4" '
        'd="M3.8 9.2H20.2M8.2 4.9L6.4 9.1M13.2 4.9L11.4 9.1M18.0 4.9L16.2 9.1"/>'
        '<path stroke="none" fill="#7c3aed" '
        'd="M10.9 11.9L15.1 14.4L10.9 16.9Z"/>'
    ),

    # 音频：极简玫红双音符
    'audio_color': (
        '<g fill="none" stroke="#e11d48" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9.6 16.4V6.8L18.0 5.2V14.8"/>'
        '<path d="M9.6 10.2L18.0 8.6"/>'
        '</g>'
        '<g stroke="none" fill="#e11d48">'
        '<ellipse cx="7.4" cy="16.8" rx="2.6" ry="2.1"/>'
        '<ellipse cx="15.8" cy="15.2" rx="2.6" ry="2.1"/>'
        '</g>'
    ),

    # 压缩包：极简琥珀拉链包裹盒
    'archive_color': (
        '<rect x="4.2" y="4.2" width="15.6" height="15.6" rx="3.2" '
        'fill="#f59e0b" fill-opacity="0.14" stroke="#d97706" stroke-width="1.5"/>'
        '<g stroke="none" fill="#d97706">'
        '<rect x="10.8" y="4.9" width="1.25" height="1.25" rx="0.3"/>'
        '<rect x="12.0" y="6.6" width="1.25" height="1.25" rx="0.3"/>'
        '<rect x="10.8" y="8.3" width="1.25" height="1.25" rx="0.3"/>'
        '<rect x="12.0" y="10.0" width="1.25" height="1.25" rx="0.3"/>'
        '<rect x="10.1" y="12.2" width="3.8" height="4.8" rx="1.1"/>'
        '<rect x="11.3" y="14.2" width="1.4" height="1.6" rx="0.4" fill="#fffbeb"/>'
        '</g>'
    ),

    # 通用未知文件：简洁空白折角页
    'file_color': _doc_sheet('#6b7280', fill_opacity='0.08'),

    'folder': _outline(FOLDER_BODY),
    'folder_closed': _outline(FOLDER_BODY),
    'folder_menu': _outline(FOLDER_BODY),
    'folder_open': _outline(OPEN_FOLDER_BODY),
    'file': _outline(PAGE_BODY + '<path d="M8.5 12.2h7M8.5 15.8h4.8"/>'),
    'code': _outline(PAGE_BODY + '<path d="m9.6 12-2 2.2 2 2.2m4.8-4.4 2 2.2-2 2.2"/>'),
    'image': _outline(
        '<rect x="3.25" y="4.25" width="17.5" height="15.5" rx="2.5"/>'
        '<circle cx="8.2" cy="9.1" r="1.2" fill="currentColor" stroke="none"/>'
        '<path d="m3.6 16.1 4.1-3.9 3.4 3.1 3.5-4.8 5.6 7.2"/>'
    ),
    'directory': _outline(
        '<path d="M4.25 4.5v12a2 2 0 0 0 2 2H9M4.5 7.5H9"/>'
        '<rect x="9.5" y="3.75" width="10.25" height="7" rx="1.9"/>'
        '<rect x="9.5" y="14.75" width="10.25" height="6.5" rx="1.9"/>'
    ),
    'project': _outline(
        '<rect x="3.5" y="3.5" width="6.5" height="6.5" rx="1.8"/>'
        '<rect x="14" y="3.5" width="6.5" height="6.5" rx="1.8"/>'
        '<rect x="3.5" y="14" width="6.5" height="6.5" rx="1.8"/>'
        '<rect x="14" y="14" width="6.5" height="6.5" rx="1.8"/>'
    ),
}
