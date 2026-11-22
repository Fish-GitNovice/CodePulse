"""Shared file glyphs: bespoke Craft/Zed-inspired symbols, badges, and sheets.

Document formats (Word/PDF, Sheets, Text) use bright ivory-tinted paper cards
with crisp color-coded headers, while code languages, media, archives, and tools
use their own tailored silhouettes so every item reads cleanly in both themes.
"""

from pathlib import Path

# ── 后缀与文件名分类表（统一入口） ────────────────────────────────────────────
MARKDOWN_SUFFIXES = {'.md', '.markdown', '.mdx', '.qmd'}
DOCUMENT_SUFFIXES = {'.doc', '.docx', '.pdf', '.odt', '.rtf', '.pages', '.wps', '.epub'}
SHEET_SUFFIXES = {'.xls', '.xlsx', '.xlsm', '.xlsb', '.csv', '.tsv', '.ods', '.numbers'}
PRESENTATION_SUFFIXES = {'.ppt', '.pptx', '.key', '.odp', '.pps', '.ppsx'}
TEXT_SUFFIXES = {'.txt', '.log', '.rst', '.adoc', '.org'}
AUDIO_SUFFIXES = {'.mp3', '.wav', '.flac', '.aac', '.ogg', '.m4a', '.wma', '.opus'}
VECTOR_SUFFIXES = {'.svg', '.ai', '.eps', '.fig', '.sketch', '.psd'}
ARCHIVE_SUFFIXES = {'.zip', '.tar', '.gz', '.tgz', '.bz2', '.xz', '.7z', '.rar', '.whl', '.jar'}
PYTHON_SUFFIXES = {'.py', '.pyw', '.pyi', '.pyx', '.ipynb'}
JAVASCRIPT_SUFFIXES = {'.js', '.mjs', '.cjs'}
TYPESCRIPT_SUFFIXES = {'.ts', '.mts', '.cts'}
REACT_SUFFIXES = {'.jsx', '.tsx'}
VUE_SUFFIXES = {'.vue'}
HTML_SUFFIXES = {'.html', '.htm', '.xhtml', '.svelte', '.astro'}
CSS_SUFFIXES = {'.css', '.scss', '.sass', '.less', '.styl'}
JSON_SUFFIXES = {'.json', '.jsonl', '.json5', '.jsonc', '.ndjson'}
DATABASE_SUFFIXES = {'.sql', '.db', '.sqlite', '.sqlite3', '.duckdb', '.parquet'}
SHELL_SUFFIXES = {'.sh', '.bash', '.zsh', '.fish', '.ps1', '.psm1', '.bat', '.cmd'}
CONFIG_SUFFIXES = {'.properties', '.ini', '.cfg', '.conf', '.env', '.yaml', '.yml',
                   '.toml', '.xml', '.lock'}
CODE_SUFFIXES = {'.rs', '.go', '.c', '.h', '.cpp', '.hpp', '.cc', '.cxx', '.cs',
                 '.java', '.kt', '.kts', '.swift', '.rb', '.php', '.dart', '.lua',
                 '.r', '.scala', '.ex', '.exs', '.erl', '.hs', '.zig', '.nim',
                 '.proto', '.graphql', '.gql', '.wasm'}

_SHELL_FILENAMES = {'makefile', 'justfile', 'cmakelists.txt'}
_CONFIG_FILENAMES = {
    'dockerfile', 'containerfile', '.gitignore', '.gitattributes', '.gitmodules',
    '.editorconfig', '.prettierrc', '.eslintrc', '.dockerignore', '.npmrc', '.yarnrc',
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
    if suffix in DATABASE_SUFFIXES:
        return 'database_color'
    if suffix in SHELL_SUFFIXES:
        return 'shell_color'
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


def _porcelain_sheet(key: str, accent_top: str, accent_bot: str, emblem: str,
                     *, tint_top: str = '#ffffff', tint_bot: str = '#eef3f8',
                     border: str = '#94a3b8') -> str:
    """Luminous ivory paper card with subtle curled corner and colored ink accents."""
    return (
        '<defs>'
        f'<linearGradient id="ps_bg_{key}" x1="5" y1="2.6" x2="19" y2="21.4" gradientUnits="userSpaceOnUse">'
        f'<stop offset="0%" stop-color="{tint_top}"/>'
        f'<stop offset="100%" stop-color="{tint_bot}"/>'
        '</linearGradient>'
        f'<linearGradient id="ps_ac_{key}" x1="7" y1="3" x2="17" y2="21" gradientUnits="userSpaceOnUse">'
        f'<stop offset="0%" stop-color="{accent_top}"/>'
        f'<stop offset="100%" stop-color="{accent_bot}"/>'
        '</linearGradient>'
        f'<linearGradient id="ps_fd_{key}" x1="14.2" y1="2.7" x2="18.8" y2="7.3" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#ffffff"/>'
        '<stop offset="100%" stop-color="#dce4ee"/>'
        '</linearGradient>'
        '</defs>'
        f'<path fill="url(#ps_bg_{key})" stroke="{border}" stroke-opacity="0.55" stroke-width="0.85" '
        'd="M6.8 2.7H14.1L19.1 7.7V18.8A2.4 2.4 0 0 1 16.7 21.2H6.8'
        'A2.4 2.4 0 0 1 4.4 18.8V5.1A2.4 2.4 0 0 1 6.8 2.7Z"/>'
        '<path stroke="none" fill="#0f172a" fill-opacity="0.08" '
        'd="M14.0 3.0V6.3A1.9 1.9 0 0 0 15.9 8.2H18.9V9.1H15.5A2.3 2.3 0 0 1 13.2 6.8V3.0Z"/>'
        f'<path fill="url(#ps_fd_{key})" stroke="{border}" stroke-opacity="0.45" '
        'stroke-width="0.65" stroke-linejoin="round" '
        'd="M14.1 2.7V6.1A1.6 1.6 0 0 0 15.7 7.7H19.1Z"/>'
        + emblem
    )


def _squircle(key: str, top: str, bot: str, emblem: str,
              *, stroke_col: str = '#ffffff', stroke_op: str = '0.22') -> str:
    """Modern rounded squircle badge (without page-fold cliché)."""
    return (
        '<defs>'
        f'<linearGradient id="sq_bg_{key}" x1="4" y1="3.2" x2="20" y2="20.8" gradientUnits="userSpaceOnUse">'
        f'<stop offset="0%" stop-color="{top}"/>'
        f'<stop offset="100%" stop-color="{bot}"/>'
        '</linearGradient>'
        '</defs>'
        f'<rect stroke="{stroke_col}" stroke-opacity="{stroke_op}" stroke-width="0.7" '
        f'fill="url(#sq_bg_{key})" x="3.5" y="3.5" width="17.0" height="17.0" rx="4.4"/>'
        + emblem
    )


_MARKDOWN_BADGE = (
    '<defs>'
    '<linearGradient id="md_g" x1="3.4" y1="5.0" x2="20.6" y2="19.0" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#f0fdff"/>'
    '<stop offset="100%" stop-color="#cffafe"/>'
    '</linearGradient>'
    '<linearGradient id="md_ink" x1="5" y1="7" x2="19" y2="17" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#0891b2"/>'
    '<stop offset="100%" stop-color="#0e7490"/>'
    '</linearGradient>'
    '</defs>'
    '<rect x="3.3" y="4.9" width="17.4" height="14.2" rx="3.4" fill="url(#md_g)" '
    'stroke="#0891b2" stroke-opacity="0.72" stroke-width="1.15"/>'
    '<g stroke="none" fill="url(#md_ink)">'
    '<path d="M5.9 15.5V8.7H7.65L9.7 11.8L11.75 8.7H13.5V15.5H11.95V11.2'
    'L10.1 13.95H9.3L7.45 11.2V15.5Z"/>'
    '<path d="M16.05 8.7V12.7H14.6L16.8 15.65L19.0 12.7H17.55V8.7Z"/>'
    '</g>'
)


FILE_ICONS = {
    'markdown_color': _MARKDOWN_BADGE,
    'markdown': _MARKDOWN_BADGE,
    'document_color': _porcelain_sheet(
        'doc', '#3b82f6', '#1d4ed8',
        '<g stroke="none">'
        '<rect x="6.7" y="5.6" width="5.2" height="2.2" rx="1.1" fill="url(#ps_ac_doc)"/>'
        '<rect x="6.7" y="10.0" width="9.8" height="1.45" rx="0.72" fill="#334155" fill-opacity="0.82"/>'
        '<rect x="6.7" y="12.7" width="9.8" height="1.3" rx="0.65" fill="#64748b" fill-opacity="0.68"/>'
        '<rect x="6.7" y="15.2" width="9.8" height="1.3" rx="0.65" fill="#64748b" fill-opacity="0.68"/>'
        '<rect x="6.7" y="17.7" width="6.2" height="1.3" rx="0.65" fill="#64748b" fill-opacity="0.54"/>'
        '</g>',
        tint_top='#ffffff', tint_bot='#eff6ff', border='#60a5fa',
    ),
    'sheet_color': _porcelain_sheet(
        'xls', '#10b981', '#047857',
        '<g stroke="none">'
        '<rect x="6.5" y="10.0" width="10.4" height="8.5" rx="1.4" fill="#ecfdf5" stroke="#10b981" stroke-width="0.95"/>'
        '<path fill="url(#ps_ac_xls)" d="M6.5 11.3A1.3 1.3 0 0 1 7.8 10.0H15.6A1.3 1.3 0 0 1 16.9 11.3V12.7H6.5Z"/>'
        '<rect x="6.7" y="5.7" width="4.8" height="2.1" rx="1.0" fill="url(#ps_ac_xls)"/>'
        '</g>'
        '<g fill="none" stroke="#10b981" stroke-opacity="0.75" stroke-width="0.9">'
        '<path d="M6.7 15.6H16.7M10.1 12.7V18.4M13.5 12.7V18.4"/>'
        '</g>',
        tint_top='#ffffff', tint_bot='#ecfdf5', border='#34d399',
    ),
    'presentation_color': (
        '<defs>'
        '<linearGradient id="ppt_g" x1="4" y1="4.5" x2="20" y2="16.5" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#ffedd5"/><stop offset="100%" stop-color="#fed7aa"/>'
        '</linearGradient>'
        '<linearGradient id="ppt_bar" x1="8" y1="8" x2="16" y2="15" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#f97316"/><stop offset="100%" stop-color="#c2410c"/>'
        '</linearGradient>'
        '</defs>'
        '<g fill="none" stroke="#ea580c" stroke-width="1.35" stroke-linecap="round">'
        '<path d="M12 16.5V19.6M8.6 19.6L12 17.5L15.4 19.6"/>'
        '</g>'
        '<rect x="3.5" y="4.8" width="17.0" height="11.8" rx="2.4" fill="url(#ppt_g)" '
        'stroke="#ea580c" stroke-opacity="0.78" stroke-width="1.05"/>'
        '<path d="M3.9 7.2H20.1" stroke="#ea580c" stroke-opacity="0.25" stroke-width="0.8"/>'
        '<g stroke="none" fill="url(#ppt_bar)">'
        '<circle cx="8.8" cy="11.8" r="2.35" fill-opacity="0.22"/>'
        '<path d="M8.8 11.8V9.45A2.35 2.35 0 1 1 6.65 12.75Z"/>'
        '<rect x="12.6" y="9.8" width="4.4" height="1.25" rx="0.62"/>'
        '<rect x="12.6" y="12.0" width="3.4" height="1.25" rx="0.62" fill-opacity="0.72"/>'
        '</g>'
    ),
    'text_color': _porcelain_sheet(
        'txt', '#64748b', '#475569',
        '<g stroke="none" fill="#64748b">'
        '<rect x="6.8" y="9.8" width="9.6" height="1.35" rx="0.68" fill-opacity="0.82"/>'
        '<rect x="6.8" y="12.3" width="8.0" height="1.35" rx="0.68" fill-opacity="0.66"/>'
        '<rect x="6.8" y="14.8" width="9.6" height="1.35" rx="0.68" fill-opacity="0.66"/>'
        '<rect x="6.8" y="17.3" width="5.5" height="1.35" rx="0.68" fill-opacity="0.52"/>'
        '</g>',
        tint_top='#ffffff', tint_bot='#f1f5f9', border='#94a3b8',
    ),
    'image_color': (
        '<defs>'
        '<linearGradient id="img_sky" x1="4" y1="4.5" x2="20" y2="17" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#38bdf8"/><stop offset="100%" stop-color="#0284c7"/>'
        '</linearGradient>'
        '</defs>'
        '<rect x="3.4" y="4.2" width="17.2" height="15.6" rx="3.4" fill="#ffffff" '
        'stroke="#94a3b8" stroke-opacity="0.45" stroke-width="0.75"/>'
        '<rect x="5.0" y="5.8" width="14.0" height="12.4" rx="2.0" fill="url(#img_sky)"/>'
        '<circle cx="8.9" cy="9.1" r="1.45" fill="#fef08a" stroke="none"/>'
        '<path stroke="none" fill="#ffffff" fill-opacity="0.58" '
        'd="M5.2 17.8L9.1 12.6L12.4 15.8L14.6 13.7L18.8 17.8Z"/>'
        '<path stroke="none" fill="#ffffff" fill-opacity="0.96" '
        'd="M8.6 17.8L13.1 11.4L16.3 15.1L17.4 13.8L19.0 17.8Z"/>'
    ),
    'video_color': _squircle(
        'vid', '#8b5cf6', '#5b21b6',
        '<circle cx="12.0" cy="14.4" r="4.8" fill="#ffffff" fill-opacity="0.16" stroke="none"/>'
        '<rect x="5.6" y="5.5" width="2.2" height="1.5" rx="0.55" fill="#ffffff" fill-opacity="0.55" stroke="none"/>'
        '<rect x="10.9" y="5.5" width="2.2" height="1.5" rx="0.55" fill="#ffffff" fill-opacity="0.55" stroke="none"/>'
        '<rect x="16.2" y="5.5" width="2.2" height="1.5" rx="0.55" fill="#ffffff" fill-opacity="0.55" stroke="none"/>'
        '<path stroke="none" fill="#ffffff" fill-opacity="0.96" '
        'd="M10.9 11.9C10.9 11.6 11.2 11.44 11.45 11.6L15.35 14.05'
        'C15.58 14.2 15.58 14.6 15.35 14.75L11.45 17.2C11.2 17.36 10.9 17.2 10.9 16.9Z"/>',
    ),
    'audio_color': _squircle(
        'aud', '#fb7185', '#be123c',
        '<g stroke="none" fill="#ffffff" fill-opacity="0.96">'
        '<rect x="6.1" y="10.4" width="1.55" height="3.2" rx="0.78"/>'
        '<rect x="8.65" y="8.2" width="1.55" height="7.6" rx="0.78"/>'
        '<rect x="11.2" y="6.6" width="1.55" height="10.8" rx="0.78"/>'
        '<rect x="13.75" y="8.6" width="1.55" height="6.8" rx="0.78"/>'
        '<rect x="16.3" y="10.5" width="1.55" height="3.0" rx="0.78"/>'
        '</g>',
    ),
    'vector_color': (
        '<defs>'
        '<linearGradient id="vec_g" x1="4" y1="4" x2="20" y2="20" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#f472b6"/><stop offset="100%" stop-color="#c026d3"/>'
        '</linearGradient>'
        '</defs>'
        '<path fill="none" stroke="url(#vec_g)" stroke-width="2.0" stroke-linecap="round" '
        'd="M5.2 17.5C6.2 8.2 17.8 15.8 18.8 6.5"/>'
        '<path fill="none" stroke="#94a3b8" stroke-opacity="0.7" stroke-width="1.15" stroke-linecap="round" '
        'd="M6.4 6.4L17.6 17.6"/>'
        '<circle cx="12.0" cy="12.0" r="2.2" fill="#ffffff" stroke="#db2777" stroke-width="1.5"/>'
        '<rect x="3.9" y="16.2" width="2.8" height="2.8" rx="0.8" fill="#db2777" stroke="#ffffff" stroke-width="0.7"/>'
        '<rect x="17.3" y="5.0" width="2.8" height="2.8" rx="0.8" fill="#db2777" stroke="#ffffff" stroke-width="0.7"/>'
        '<circle cx="6.4" cy="6.4" r="1.55" fill="#f472b6" stroke="#ffffff" stroke-width="0.7"/>'
        '<circle cx="17.6" cy="17.6" r="1.55" fill="#f472b6" stroke="#ffffff" stroke-width="0.7"/>'
    ),
    'python': (
        '<defs>'
        '<linearGradient id="py_b" x1="4" y1="3" x2="15" y2="15" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#5b9df0"/><stop offset="100%" stop-color="#2b5b84"/>'
        '</linearGradient>'
        '<linearGradient id="py_y" x1="9" y1="9" x2="20" y2="21" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#ffe57f"/><stop offset="100%" stop-color="#eab308"/>'
        '</linearGradient>'
        '</defs>'
        '<g stroke="none">'
        '<path fill="url(#py_b)" d="M11.9 3.6C8.6 3.6 7.8 5.0 7.8 6.7V8.7H12.2V9.6H6.1'
        'C4.6 9.6 3.5 10.8 3.5 13.0C3.5 15.2 4.6 16.4 6.1 16.4H7.8V14.2'
        'C7.8 12.4 9.2 11.0 11.1 11.0H15.0C16.3 11.0 17.2 10.1 17.2 8.7V6.3'
        'C17.2 4.7 15.6 3.6 11.9 3.6Z'
        'M9.7 5.25A0.85 0.85 0 1 1 9.7 6.95A0.85 0.85 0 1 1 9.7 5.25Z"/>'
        '<path fill="url(#py_y)" d="M12.1 20.4C15.4 20.4 16.2 19.0 16.2 17.3V15.3H11.8V14.4H17.9'
        'C19.4 14.4 20.5 13.2 20.5 11.0C20.5 8.8 19.4 7.6 17.9 7.6H16.2V9.8'
        'C16.2 11.6 14.8 13.0 12.9 13.0H9.0C7.7 13.0 6.8 13.9 6.8 15.3V17.7'
        'C6.8 19.3 8.4 20.4 12.1 20.4Z'
        'M14.3 18.75A0.85 0.85 0 1 1 14.3 17.05A0.85 0.85 0 1 1 14.3 18.75Z"/>'
        '</g>'
    ),
    'javascript_color': _squircle(
        'js', '#fde047', '#eab308',
        '<g fill="none" stroke="#1c1917" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M11.6 10.8V16.0A1.65 1.65 0 0 1 8.4 16.5"/>'
        '<path d="M17.8 11.5C17.3 10.5 15.0 10.4 14.6 11.7C14.2 13.1 18.2 13.3 17.9 15.3'
        'C17.7 16.8 15.1 17.0 14.1 15.9"/>'
        '</g>',
        stroke_col='#ca8a04', stroke_op='0.35',
    ),
    'typescript_color': _squircle(
        'ts', '#3b82f6', '#1e40af',
        '<g fill="none" stroke="#ffffff" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M6.8 11.1H11.4M9.1 11.1V16.8"/>'
        '<path d="M17.6 11.7C17.1 10.8 14.8 10.7 14.5 11.9C14.2 13.2 17.9 13.4 17.7 15.3'
        'C17.5 16.7 15.0 16.9 14.0 15.9"/>'
        '</g>',
    ),
    'react_color': (
        '<defs>'
        '<linearGradient id="re_g" x1="4" y1="5" x2="20" y2="19" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#38bdf8"/><stop offset="100%" stop-color="#0284c7"/>'
        '</linearGradient>'
        '</defs>'
        '<g fill="none" stroke="url(#re_g)" stroke-width="1.35">'
        '<ellipse cx="12.0" cy="12.0" rx="8.1" ry="3.1"/>'
        '<ellipse cx="12.0" cy="12.0" rx="8.1" ry="3.1" transform="rotate(60 12 12)"/>'
        '<ellipse cx="12.0" cy="12.0" rx="8.1" ry="3.1" transform="rotate(120 12 12)"/>'
        '</g>'
        '<circle cx="12.0" cy="12.0" r="1.75" fill="#0ea5e9" stroke="none"/>'
    ),
    'vue_color': (
        '<path stroke="none" fill="#34d399" d="M3.6 5.0H8.1L12.0 11.8L15.9 5.0H20.4L12.0 19.6Z"/>'
        '<path stroke="none" fill="#475569" d="M7.1 5.0H10.2L12.0 8.2L13.8 5.0H16.9L12.0 13.5Z"/>'
    ),
    'html_color': (
        '<defs>'
        '<linearGradient id="ht_g" x1="4" y1="6" x2="20" y2="18" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#fb923c"/><stop offset="100%" stop-color="#dc2626"/>'
        '</linearGradient>'
        '</defs>'
        '<g fill="none" stroke="url(#ht_g)" stroke-width="2.0" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M8.5 7.4L3.8 12.0L8.5 16.6M15.5 7.4L20.2 12.0L15.5 16.6M13.6 6.0L10.4 18.0"/>'
        '</g>'
    ),
    'css_color': (
        '<defs>'
        '<linearGradient id="cs_g" x1="5" y1="5" x2="19" y2="19" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#818cf8"/><stop offset="100%" stop-color="#4f46e5"/>'
        '</linearGradient>'
        '</defs>'
        '<g fill="none" stroke="url(#cs_g)" stroke-width="2.1" stroke-linecap="round">'
        '<path d="M5.0 9.1H19.6M4.4 14.9H19.0M10.2 5.0L8.2 19.0M15.8 5.0L13.8 19.0"/>'
        '</g>'
    ),
    'json_color': (
        '<defs>'
        '<linearGradient id="js_g" x1="4" y1="4" x2="20" y2="20" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#2dd4bf"/><stop offset="100%" stop-color="#0d9488"/>'
        '</linearGradient>'
        '</defs>'
        '<g fill="none" stroke="url(#js_g)" stroke-width="2.0" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9.2 5.2C7.4 5.2 6.8 6.1 6.8 7.6V9.7C6.8 10.9 5.9 12.0 4.5 12.0'
        'C5.9 12.0 6.8 13.1 6.8 14.3V16.4C6.8 17.9 7.4 18.8 9.2 18.8"/>'
        '<path d="M14.8 5.2C16.6 5.2 17.2 6.1 17.2 7.6V9.7C17.2 10.9 18.1 12.0 19.5 12.0'
        'C18.1 12.0 17.2 13.1 17.2 14.3V16.4C17.2 17.9 16.6 18.8 14.8 18.8"/>'
        '</g>'
        '<circle cx="12.0" cy="9.7" r="1.25" fill="#f59e0b" stroke="none"/>'
        '<circle cx="12.0" cy="14.3" r="1.25" fill="#f59e0b" stroke="none"/>'
    ),
    'config_color': (
        '<defs>'
        '<linearGradient id="cf_g" x1="4" y1="6" x2="20" y2="18" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#34d399"/><stop offset="100%" stop-color="#059669"/>'
        '</linearGradient>'
        '</defs>'
        '<g stroke="none">'
        '<rect x="3.8" y="6.1" width="16.4" height="4.6" rx="2.3" fill="url(#cf_g)" fill-opacity="0.28"/>'
        '<circle cx="15.8" cy="8.4" r="2.6" fill="url(#cf_g)"/>'
        '<rect x="3.8" y="13.3" width="16.4" height="4.6" rx="2.3" fill="url(#cf_g)" fill-opacity="0.28"/>'
        '<circle cx="8.2" cy="15.6" r="2.6" fill="url(#cf_g)"/>'
        '</g>'
    ),
    'database_color': (
        '<defs>'
        '<linearGradient id="db_g" x1="5" y1="4" x2="19" y2="20" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#38bdf8"/><stop offset="100%" stop-color="#0369a1"/>'
        '</linearGradient>'
        '</defs>'
        '<path fill="url(#db_g)" fill-opacity="0.20" stroke="url(#db_g)" stroke-width="1.65" '
        'd="M5.2 7.0V17.0C5.2 18.75 8.25 20.0 12.0 20.0C15.75 20.0 18.8 18.75 18.8 17.0V7.0Z"/>'
        '<ellipse cx="12.0" cy="7.0" rx="6.8" ry="2.7" fill="#38bdf8" fill-opacity="0.35" '
        'stroke="url(#db_g)" stroke-width="1.65"/>'
        '<path fill="none" stroke="url(#db_g)" stroke-width="1.55" '
        'd="M5.2 12.0C5.2 13.7 8.25 14.9 12.0 14.9C15.75 14.9 18.8 13.7 18.8 12.0"/>'
    ),
    'shell_color': _squircle(
        'sh', '#334155', '#0f172a',
        '<g stroke="none">'
        '<circle cx="6.4" cy="6.2" r="0.75" fill="#f87171"/>'
        '<circle cx="8.7" cy="6.2" r="0.75" fill="#fbbf24"/>'
        '<circle cx="11.0" cy="6.2" r="0.75" fill="#4ade80"/>'
        '</g>'
        '<g fill="none" stroke="#34d399" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M6.8 10.6L10.2 13.4L6.8 16.2"/>'
        '<path stroke="#e2e8f0" d="M12.1 16.4H17.2"/>'
        '</g>',
        stroke_col='#94a3b8', stroke_op='0.38',
    ),
    'code_color': (
        '<defs>'
        '<linearGradient id="cd_g" x1="4" y1="6" x2="20" y2="18" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#a78bfa"/><stop offset="100%" stop-color="#6d28d9"/>'
        '</linearGradient>'
        '</defs>'
        '<g fill="none" stroke="url(#cd_g)" stroke-width="2.0" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M9.0 7.2L4.2 12.0L9.0 16.8M15.0 7.2L19.8 12.0L15.0 16.8"/>'
        '</g>'
        '<circle cx="12.0" cy="12.0" r="1.45" fill="#8b5cf6" stroke="none"/>'
    ),
    'archive_color': (
        '<defs>'
        '<linearGradient id="ar_g" x1="4" y1="4.5" x2="20" y2="19.5" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#fde68a"/><stop offset="100%" stop-color="#f59e0b"/>'
        '</linearGradient>'
        '</defs>'
        '<rect x="3.8" y="4.5" width="16.4" height="15.0" rx="3.2" fill="url(#ar_g)" '
        'stroke="#d97706" stroke-opacity="0.72" stroke-width="0.95"/>'
        '<path fill="#ffffff" fill-opacity="0.45" stroke="none" d="M4.2 7.7H19.8V8.9H4.2Z"/>'
        '<g stroke="none" fill="#92400e" fill-opacity="0.82">'
        '<rect x="10.7" y="4.8" width="1.3" height="1.2" rx="0.3"/>'
        '<rect x="12.0" y="6.3" width="1.3" height="1.2" rx="0.3"/>'
        '<rect x="10.7" y="9.2" width="1.3" height="1.2" rx="0.3"/>'
        '<rect x="12.0" y="10.7" width="1.3" height="1.2" rx="0.3"/>'
        '<rect x="10.2" y="12.6" width="3.6" height="4.4" rx="1.1"/>'
        '<rect x="11.35" y="14.5" width="1.3" height="1.5" rx="0.4" fill="#fef3c7"/>'
        '</g>'
    ),
    'file_color': _porcelain_sheet(
        'file', '#94a3b8', '#64748b',
        '<circle cx="12.0" cy="13.5" r="2.1" fill="#94a3b8" fill-opacity="0.30" '
        'stroke="#64748b" stroke-opacity="0.55" stroke-width="1.05"/>',
        tint_top='#ffffff', tint_bot='#eef2f6', border='#94a3b8',
    ),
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
