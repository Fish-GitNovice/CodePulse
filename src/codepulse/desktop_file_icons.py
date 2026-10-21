"""Shared file glyphs, optically balanced for compact 16–20px UI rows.

Original paths with compact editor-style proportions: quiet tonal fill,
consistent rounded strokes and clearly different open/closed folder fronts.
"""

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


FILE_ICONS = {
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
