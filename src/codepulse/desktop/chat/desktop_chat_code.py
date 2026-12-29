"""代码卡片与流式 Markdown 渲染。

从 ``desktop_chat`` 里独立出来的一层：围栏识别、卡片内边距、语法高亮、复制按钮
落位、行内芯片扫描，以及把流式增量写进正文文档的 Markdown 管线。

判据是"只关心正文文档长什么样"：这段代码只读写 ``ChatMessage.body`` 这一个文档
和它自己的缓存，不碰消息行的布局、页脚、活动面板与滚动区。``ChatMessage`` 通过
``CodeCardMixin`` 混入这些方法，``self`` 的契约保持不变——方法体一行没改。

唯一的反向依赖是复制按钮组件 ``MessageAction``（通用消息 UI，仍留在 desktop_chat）。
它在 ``_copy_action`` 里延迟导入：模块级导入会形成
``desktop_chat`` ↔ ``desktop_chat_code`` 的循环。
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, QRunnable, QThreadPool, QTimer, Qt, QUrl
from PySide6.QtGui import (
    QBrush, QCursor, QFont, QFontMetricsF, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument, QTextFormat,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.chat.desktop_stream import PROSE_BOUNDARY, PROSE_MIN_WIDTH, MarkdownStream, set_prepared_markdown
from codepulse.desktop.workspace.desktop_tables import (
    TABLE_CELL_BLOCK, is_quantity, reflow_tables, strip_leading_empty_header_blocks, style_tables,
)
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, text_brush, text_font
from codepulse.stream_markdown import (
    PlainLabelStream, _fence_closer, _is_nested_fence_closer, _match_fence_opener_indent,
    _match_nested_fence_opener, _strip_fence_indent, fence_blocks,
)


# Fallback status offset while a fence has not yet grown into a card.
CODE_HEADER_HEIGHT = 22
CODE_VERTICAL_PADDING = 12
# 行首就是行内代码芯片时，首行右移出左内边距，使胶囊左边框与上下段落齐平且不被裁切。
INLINE_PILL_EDGE_INSET = 6
PRIORITY_TIER_PROP = QTextFormat.Property.UserProperty + 106
MAJOR_DIVIDER_PROP = QTextFormat.Property.UserProperty + 107
_PROSE_CONTINUATION = QTextFormat.Property.UserProperty + 108
_PROSE_SPLIT = QTextFormat.Property.UserProperty + 109

_PRIORITY_HIGH_RE = re.compile(
    r'^(?:(?:高|紧急|严重)(?:优先级|风险)|Critical(?:\s*/\s*高优先级)?|High\s+Priority|P0(?:\b|[：:\s（(]))',
    re.I,
)
_PRIORITY_MEDIUM_RE = re.compile(
    r'^(?:(?:中|一般|重要)(?:优先级|风险)|Warning(?:\s*/\s*中优先级)?|Medium\s+Priority|P1(?:\b|[：:\s（(]))',
    re.I,
)
_PRIORITY_LOW_RE = re.compile(
    r'^(?:(?:低|轻微|次要)(?:优先级|风险)|Info(?:\s*/\s*低优先级)?|Low\s+Priority|P2(?:\b|[：:\s（(]))',
    re.I,
)


def priority_tier(text: str) -> str | None:
    """识别成熟报告中的严重度/优先级小节标题，返回 'high' / 'medium' / 'low'。"""
    cleaned = text.strip().rstrip('：:').strip()
    if not cleaned or len(cleaned) > 24 or cleaned[-1] in '。！？.!?；;':
        return None
    for tier, pattern in (('high', _PRIORITY_HIGH_RE), ('medium', _PRIORITY_MEDIUM_RE), ('low', _PRIORITY_LOW_RE)):
        if pattern.match(cleaned):
            return tier
    return None

# 代码块语法高亮底色（对应 VS Code Light 风格，参考用户提供的截图）。
# 这里是"浅色档的字面量"，实际取色必须在绘制时过一遍 theme.color()——
# 写成模块级常量会在导入期冻死，主题切换时不会跟着变。
CODE_COLORS = {
    "keyword": "#a626a4",   # 关键字：紫
    "type": "#c18401",      # 类型/类名：橙
    "method": "#4078f2",    # 方法调用：蓝
    "number": "#2e7d32",    # 数字：绿
    "string": "#2e7d32",    # 字符串：绿
    "key": "#d6336c",       # JSON / dict 键：玫红
    "comment": "#9da5b4",   # 注释：灰（斜体）
}

# 常见语言关键字并集（Java/Python/JS/C），聊天里的代码片段够用了。
CODE_KEYWORDS = {
    "public", "private", "protected", "class", "interface", "static", "final", "void",
    "return", "new", "if", "else", "for", "while", "import", "package", "extends",
    "implements", "this", "super", "try", "catch", "throw", "throws", "finally",
    "abstract", "synchronized", "enum", "null", "true", "false", "break", "continue",
    "case", "switch", "default", "do", "instanceof", "assert", "def", "elif", "lambda",
    "pass", "with", "as", "from", "yield", "async", "await", "let", "const", "var",
    "function", "not", "and", "or", "is", "in", "of", "del", "global", "raise", "except",
}

CODE_TOKEN_RE = re.compile(
    r'(?P<comment>//[^\n]*|#[^\n]*|/\*(?:[^*]|\*(?!/))*\*/)'
    r'|(?P<string>"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')'
    r'|(?P<number>\b\d+(?:\.\d+)?\b)'
    r'|(?P<word>[A-Za-z_]\w*)'
)
_KEY_SUFFIX = re.compile(r'\s*:')
_CALL_SUFFIX = re.compile(r'\s*\(')
_DIGIT_SHAPE = bytes.maketrans(b'123456789', b'000000000')


def _isolated_emphasis(text, paragraph, *, between_code=False):
    """A lone CJK connector between code spans should not become a bold island."""
    if not between_code:
        return False
    text = text.strip()
    return bool(text != paragraph.strip() and re.fullmatch(r'[\u3400-\u9fff]', text))


def _is_between_code_fragments(items, index):
    """Return True when the nearest non-whitespace fragments on both sides are code."""
    left_code = False
    for i in range(index - 1, -1, -1):
        txt, is_code = items[i]
        if txt.strip():
            left_code = is_code
            break
    if not left_code:
        return False
    for i in range(index + 1, len(items)):
        txt, is_code = items[i]
        if txt.strip():
            return is_code
    return False


# 模型写"小节标题"最常用的不是 `###`，而是**整行加粗**：`**他的身份和内容方向**`。
# 短小节名按三级标题排，使其具备清晰的段落领起；但带阿拉伯序号的条目
# （`**1. 修复…**`、`**2) …**`）属于列表项而非章节标题，保持正文字号+加粗，
# 避免把一串编号条目全都放大成巨型标题。
BOLD_HEADING_MAX_CHARS = 30
# 以这些收尾的是句子/标签，不是标题。
BOLD_HEADING_TAIL = '。！？.!?；;，,、：:'
_NUMBERED_ITEM_PREFIX = re.compile(r'^(?:\d+(?:\.(?!\d)|[)、．])|[（(]\d+[)）])')
_CSS_QUANTITY_RE = re.compile(
    r'[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:px|dp|sp|pt|rem|em|vw|vh|vmin|vmax|ch|ex|rpx|x|倍)\b',
    re.I,
)


def _split_long_prose(block):
    """Lay out complete thoughts without changing source, copy or structured blocks."""
    layout = block.blockFormat()
    if (block.length() <= PROSE_MIN_WIDTH or layout.boolProperty(_PROSE_SPLIT)
            or layout.headingLevel() or layout.indent() or block.textList()
            or layout.intProperty(QTextFormat.Property.BlockQuoteLevel)
            or layout.hasProperty(QTextFormat.Property.BlockCodeFence)
            or layout.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
        return
    text = block.text()
    if ('\u2028' in text or not PROSE_BOUNDARY.search(text) or QTextCursor(block).currentTable() is not None
            or text.startswith(('{', '[', '    ', '\t'))):
        return

    # Work in approximate full-width characters, independent of viewport.
    # Collect UTF-16 positions once, before inserting any visual breaks.
    width = 0.
    pos = block.position()
    depth = 0
    quoted = False
    cursor = QTextCursor(block)
    candidates = []
    for i, ch in enumerate(text):
        width += .5 if ch.isascii() else 1
        pos += 1 + (ord(ch) > 0xffff)
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch in '“‘（「『《【(':
            depth += 1
        elif not quoted and ch in '”’）」』》】)':
            depth = max(0, depth - 1)
        elif not depth and not quoted and ch in '。！？；' and width >= 32:
            if text[i + 1:i + 2] in ('！', '？', '。'):
                continue
            cursor.setPosition(pos)
            style = cursor.charFormat()
            if style.isAnchor() or style.fontFixedPitch() or style.fontWeight() >= 600:
                continue
            transition = text.startswith(('但', '而', '如果', '例如', '比如', '放在', '这意味', '因此',
                                          '另外', '同时', '相反', '换句话说', '所以', '不过'), i + 1)
            penalty = (45 if ch == '；' else 0) - (18 if transition else 0)
            candidates.append((width, pos, penalty))

    start = 0.
    breaks = []
    index = 0
    while width - start >= PROSE_MIN_WIDTH:
        target = min(78, (width - start) / 2)
        choices = []
        while index < len(candidates):
            end, offset, penalty = candidates[index]
            if width - end < 36 or (end - start > 108 and choices):
                break
            if end - start >= 32:
                choices.append((abs(end - start - target) + penalty, end, offset, index))
            index += 1
        if not choices:
            break
        _, start, offset, chosen = min(choices)
        breaks.append(offset)
        index = chosen + 1
    layout.setProperty(_PROSE_SPLIT, True)
    layout.setProperty(_PROSE_CONTINUATION, 'join')
    for offset in reversed(breaks):
        cursor.setPosition(offset)
        cursor.insertBlock(layout)


def _prose_breaks(document, start, end):
    """Yield only generated separators within the half-open UTF-16 range."""
    block = document.findBlock(start).next()
    while block.isValid() and block.position() <= end:
        kind = block.blockFormat().property(_PROSE_CONTINUATION)
        if kind:
            separator = {'join': '', 'space': ' ', 'wide': '\u3000'}[kind]
            yield block.position() - 1 - start, separator
        block = block.next()


def original_prose_text(browser):
    """Remove visual breaks from whole-message copy and cached text."""
    document = browser.document()
    text = browser.toPlainText()
    breaks = list(_prose_breaks(document, 0, document.characterCount() - 1))
    if not breaks:
        return text
    raw = text.encode('utf-16-le')
    chunks = []
    offset = 0
    for index, separator in breaks:
        pos = index * 2
        if raw[pos:pos + 2] == b'\n\x00':
            chunks.append(raw[offset:pos])
            chunks.append(separator.encode('utf-16-le'))
            offset = pos + 2
    chunks.append(raw[offset:])
    return b''.join(chunks).decode('utf-16-le')


def restore_prose_selection(cursor, mime):
    """Join a private rich fragment, preserving the live selection and real paragraphs."""
    if next(_prose_breaks(cursor.document(), cursor.selectionStart(), cursor.selectionEnd()), None) is None:
        return
    # Materialize Qt's lazy payload before replacing its text and HTML.
    mime.text()
    rich = QTextDocument()
    target = QTextCursor(rich)
    target.insertFragment(cursor.selection())
    # Use the fragment's own positions: lists and tables can add frame markers.
    for index, separator in reversed(list(_prose_breaks(rich, 0, rich.characterCount() - 1))):
        target.setPosition(index)
        target.deleteChar()
        if separator:
            target.insertText(separator)
    mime.setText(rich.toPlainText())
    mime.setHtml(rich.toHtml())


def _separate_bold_lead(block):
    """Use a short, complete bold lead as a visual subheading in long prose.

    Run only on the temporary, parsed answer. Replace one separating space
    with a paragraph break. Qt positions are UTF-16, including for emoji.
    """
    if block.length() < 100 or block.begin().atEnd():
        return
    first = block.begin().fragment()
    if not first.isValid() or not 4 <= first.length() <= 110:
        return
    style = first.charFormat()
    if (style.fontWeight() < 600 or style.isAnchor() or style.fontFixedPitch()
            or not first.text().endswith(('。', '？', '！', '：', '?', '!', ':'))):
        return
    layout = block.blockFormat()
    if (layout.headingLevel() or block.textList() is not None or layout.indent()
            or layout.intProperty(QTextFormat.Property.BlockQuoteLevel)
            or layout.hasProperty(QTextFormat.Property.BlockCodeFence)
            or layout.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
        return
    cursor = QTextCursor(block)
    if cursor.currentTable() is not None:
        return
    tail = block.text()[len(first.text()):]
    ends_cjk_punct = first.text().endswith(('。', '？', '！', '：'))
    ends_colon = first.text().endswith(('：', ':'))
    short = first.length() <= BOLD_HEADING_MAX_CHARS
    if not short and (block.length() < 130 or len(tail) < 45):
        return
    if short and len(tail) < 90:
        return
    if not tail or '\u2028' in tail:
        return
    has_sep_space = tail[0] in (' ', '\u3000')
    if has_sep_space:
        if len(tail) < 2 or tail[1].isspace():
            return
    elif not ends_cjk_punct or tail[0].isspace():
        return
    cursor.setPosition(first.position() + first.length())
    if has_sep_space:
        cursor.deleteChar()
    separator = ('space' if tail[0] == ' ' else 'wide') if has_sep_space else 'join'
    layout.setProperty(_PROSE_CONTINUATION, separator)
    cursor.insertBlock(layout)
    if short and not ends_colon:
        heading = block.blockFormat()
        heading.setHeadingLevel(3)
        QTextCursor(block).setBlockFormat(heading)


def _standalone_bold(block):
    """整段只有一个加粗 run（`**标题**`）且非编号条目 → 当成小节标题。"""
    text = block.text().strip()
    if not 2 <= len(text) <= BOLD_HEADING_MAX_CHARS:
        return False
    if text[-1] in BOLD_HEADING_TAIL:
        return False
    if _NUMBERED_ITEM_PREFIX.match(text):
        return False
    # Keep bold measurements at body size, including labels such as 约 44.7 FPS or 32px.
    result = re.search(r'[¥￥$€£+−-]?\d[\d.,\u202f]*\s*[^\s\d]*$', text)
    if result and (
        is_quantity(result.group()) or _CSS_QUANTITY_RE.fullmatch(result.group().strip())
    ) and (not result.start() or not text[-1].isdigit()):
        return False
    visible = 0
    bold = 0
    iterator = block.begin()
    while not iterator.atEnd():
        fragment = iterator.fragment()
        if fragment.isValid() and fragment.text().strip():
            fmt = fragment.charFormat()
            # Qt/MD4C 与 _normalize_text_fonts 不会给行内代码芯片写粗体字重；
            # 只要同段其余非代码文字全部加粗，含芯片的小节标题同样成立。
            if fmt.fontFixedPitch():
                iterator += 1
                continue
            length = len(fragment.text())
            visible += length
            if fmt.fontWeight() >= 600:
                bold += length
        iterator += 1
    return bool(visible) and bold >= visible


# 正文里能点的东西：网址与**文件**路径。模型交付时常把产物路径直接写成纯文本
# （有时还包在一对反引号里），在聊天里就只是一串灰字——既不像链接，也点不动。
#
# 路径还要再分一档：点开**有详情可看**的才给锚点。末尾一段像文件名（有后缀）
# 的是文档/产物，点进去是预览；目录（`D:\REA`、`D:\nodejs`、
# `C:\Program Files\nodejs`）在正文里只是位置说明，点开只会在浏览器里铺一页
# 目录索引——那就保持普通文字，没有手型、没有悬停、没有跳转。
LINK_URL_RE = re.compile(
    r'https?://[^\s<>"\'`\u3000-\u303f\u3400-\u9fff\uff00-\uffef]+'
    r'|file://[^\s<>"\'`]+'
)
LINK_PATH_RE = re.compile(
    r'(?<![\w])[A-Za-z]:[\\/](?:[^\s\\/:*?"<>|，。、；：！？（）【】「」『』]+[\\/])*'
    r'[^\s\\/:*?"<>|，。、；：！？（）【】「」『』]+'
)
_PATH_TRAILING_CJK_EXT = re.compile(
    r'^((?:.*[\\/])?[^\\/]+?\.[A-Za-z0-9]{1,12})[\u3000-\u303f\u3400-\u9fff\uff00-\uffef].*$'
)
# 行内代码整段就是一条路径时允许空格（`C:\Program Files\x.txt`）：正文靠空格
# 断词，代码芯片里没有这个边界，含空格的路径只能是"整段都是路径"。
LINK_CHIP_PATH_RE = re.compile(r'[A-Za-z]:[\\/][^<>|*?"`\r\n]+')
# 紧跟在地址后面的标点属于句子，不属于链接（成对括号如 Wikipedia 链接除外）。
LINK_TRAILERS = '.,;:!?)]}>\'"。，、；：！？）】」』'
_PAIRED_CLOSERS = {')': '(', ']': '[', '}': '{'}
# 后缀超过这个长度就不像扩展名了（`v1.2024-11-17-release` 那种目录名）。
PATH_SUFFIX_LIMIT = 12
# 项目内的相对路径（`README.md`、`output/report.md`、`报告.md`）：没有盘符也没有
# scheme，形状上只能猜"像不像文件"。够不够格当入口由磁盘回答——见
# `relative_file_href`，落不到项目里的 token 保持普通文字。
#
# 字符表刻意收窄到 `\w` 与连字符（`\w` 已经含中日韩汉字）：正文是连着写的，
# 放开到"非空白"会把前一句的「报告已经生成：」一起吞进 token（全角冒号不是
# ASCII `:`，挡不住）。尾部边界只限制 ASCII 标识符字符，允许「详见README.md文件」。
LINK_RELATIVE_RE = re.compile(
    r'(?<![\w.~/\\:\-])'
    r'(?:[\w\-]+[\\/])*'
    r'[\w\-]+(?:\.[\w\-]+)*\.[A-Za-z0-9]{1,12}'
    r'(?![A-Za-z0-9_])'
)
_LEADING_CJK_RE = re.compile(r'^[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+(?=[A-Za-z0-9_])')
# 同一个 token 的存在性多久重问一次磁盘：流式期间每帧都会扫一遍正文，命中缓存
# 就是一次字典查找；而"文件是这一轮才写出来的"要能在两秒内认出来。
RELATIVE_LINK_TTL = 2.0

# 项目根的 resolve 结果缓存（TTL 与 token 缓存对齐）。Windows 上 resolve 是一
# 整条路径解析链（实测 ~90µs/次），而一次历史恢复会对同一项目根解析几百次
# ——每个候选 token 都要过它。目录在 TTL 内不会被替换掉内容结构，缓存只是
# 省掉重复的 syscall；换项目后旧根自然过期（2026-11-19 性能审计）。
_root_resolves: dict[str, tuple[Path, float]] = {}


def resolved_root(root):
    """`Path(root).resolve()` 的短 TTL 缓存；解析失败返回 None 且不缓存。"""
    key = str(root)
    now = time.monotonic()
    cached = _root_resolves.get(key)
    if cached is not None and now - cached[1] < RELATIVE_LINK_TTL:
        return cached[0]
    try:
        base = Path(root).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if len(_root_resolves) > 8:
        _root_resolves.clear()
    _root_resolves[key] = (base, now)
    return base


def _trim_link_trailers(token: str) -> str:
    """Strip sentence-ending punctuation while preserving balanced (), [], {} in URLs."""
    while token and token[-1] in LINK_TRAILERS:
        last = token[-1]
        opener = _PAIRED_CLOSERS.get(last)
        if opener is not None and token.count(last) <= token.count(opener):
            break
        token = token[:-1]
    return token


def path_is_file(text):
    """路径末段像不像一个文件名：有后缀，且不是 `.codepulse` 这种隐藏目录。

    只看形状不看磁盘：流式渲染每追加一段都要过一遍，逐条 `exists()` 会为了
    一串正文去打盘（映射盘/离线盘还会卡住 UI 线程），而"目录还是文件"在
    正文里的判据本来就只是形状。
    """
    segment = re.split(r'[\\/]', text.rstrip('\\/'))[-1]
    stem, dot, suffix = segment.rpartition('.')
    if not dot or not suffix.isascii() or not suffix.isalnum() or len(suffix) > PATH_SUFFIX_LIMIT:
        return False
    return bool(stem.strip('.'))


def relative_file_href(root, text):
    """项目内的相对路径 → `file://` 绝对地址；落不到项目里就是 `None`。

    差一档的判据和 `path_is_file` 相反：相对路径**没有形状可依**（`README.md`
    与句末的 `v1.0` 长得一样），所以只看磁盘。`root` 来自消息行的
    ``artifact_root``（项目根），`..` 与项目外的落点一律拒绝——正文里的
    `../../etc/passwd` 不该是聊天里能点开的入口。
    """
    if root is None:
        return None
    candidate = text.strip().replace('\\', '/')
    if not candidate or candidate.startswith('/') or '..' in candidate.split('/'):
        return None
    try:
        base = resolved_root(root)
        if base is None:
            return None
        raw = base / candidate
        # 不存在的候选先挡掉再 resolve：is_file 是一次 syscall（实测 ~9µs），
        # 而 resolve 是一整条路径解析链（~95µs）。交付正文里大多数候选并不
        # 存在，顺序换一下让多数 miss 走快路（2026-11-19 性能审计）。
        if not raw.is_file():
            return None
        path = raw.resolve()
        if base != path and base not in path.parents:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return QUrl.fromLocalFile(str(path)).toString()


def link_matches(text, resolve=None):
    """一行正文里"该变成链接"的片段：[(起点, 文本)]，已去掉尾随标点。

    网址先扫、再扫路径：`file:///C:/x` 里的 `C:/x` 也满足盘符路径的形状，
    按起点排序后丢掉被前一段覆盖的命中，避免同一个地址被套两层锚点。
    网址本身就是入口；路径只在末段是文件名时才算入口（见 `path_is_file`）；
    相对路径要 ``resolve`` 确认项目里真有这个文件（见 `relative_file_href`）。
    """
    found = []
    if '://' in text:
        for match in LINK_URL_RE.finditer(text):
            token = _trim_link_trailers(match.group(0))
            if token:
                found.append((match.start(), match.start() + len(token)))
    if ':' in text and ('/' in text or '\\' in text):
        for match in LINK_PATH_RE.finditer(text):
            token = _trim_link_trailers(match.group(0))
            trimmed = _PATH_TRAILING_CJK_EXT.match(token)
            if trimmed:
                token = trimmed.group(1)
            if token and path_is_file(token):
                found.append((match.start(), match.start() + len(token)))
    if resolve is not None and ('.' in text or '/' in text or '\\' in text):
        for match in LINK_RELATIVE_RE.finditer(text):
            start_pos = match.start()
            token = _trim_link_trailers(match.group(0))
            if token and resolve(token):
                found.append((start_pos, start_pos + len(token)))
            elif token:
                lead = _LEADING_CJK_RE.match(token)
                if lead:
                    sub = token[lead.end():]
                    if sub and resolve(sub):
                        found.append((start_pos + lead.end(), start_pos + len(token)))
    found.sort()
    result, end = [], -1
    for start, stop in found:
        if start >= end:
            result.append((start, text[start:stop]))
            end = stop
    return result


def link_href(text, resolve=None):
    """点开时交给工作台/浏览器：网址原样，本地路径转成 `file://`。

    直接把 Windows 盘符路径塞进 anchorHref，QUrl 会把它读成 scheme "c:"，
    地址栏里也就剩不下什么东西了；`browser_url` 认得 `file://` 这一支。
    相对路径在 ``resolve`` 那里已经换成绝对地址（项目根由消息行给出）。
    """
    if re.match(r'^(?:https?|file)://', text, re.I):
        return text
    if not re.match(r'^[A-Za-z]:[\\/]', text) and resolve is not None:
        resolved = resolve(text)
        if resolved:
            return resolved
    return QUrl.fromLocalFile(text.replace('\\', '/')).toString()


def _qt_length(text):
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def _text_link_spans(start, text, resolve):
    # link_matches yields sorted, disjoint Python slices. Advance both
    # cursors once per segment rather than re-encoding every prefix.
    previous = 0
    for offset, token in link_matches(text, resolve):
        start += _qt_length(text[previous:offset])
        length = _qt_length(token)
        yield start, length, link_href(token, resolve)
        start += length
        previous = offset + len(token)


def chip_links(start, text, resolve=None):
    """一整条行内芯片就是一条地址时，给出它的链接范围（否则空）。

    芯片里的目录路径同样不算入口：整段保持代码芯片的普通字形，只不再上
    链接色、不给锚点。相对路径（``` `output/report.md` ```）同样要磁盘点头。
    """
    target = text.strip()
    if not target:
        return []
    openable = LINK_URL_RE.fullmatch(target) or (
        LINK_CHIP_PATH_RE.fullmatch(target) and path_is_file(target))
    if not openable and resolve is not None and LINK_RELATIVE_RE.fullmatch(target):
        openable = bool(resolve(target))
    if not openable:
        return []
    lead = len(text) - len(text.lstrip())
    return [(start + _qt_length(text[:lead]), _qt_length(target), link_href(target, resolve))]


def chat_font(size=BODY_SIZE, mono=False, *, family=None):
    font = text_font(size, mono=mono, family=family, scaled=False)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing,
                          100. if mono else typography.CHAT_LETTER_SPACING)
    return font


_ORIG_CHAT_FONT = chat_font
_NORMALIZED_FORMAT_CACHE: dict[tuple, QTextCharFormat] = {}


def _normalized_char_format(size: int, code: bool, preserve_bold: bool, inline_code: bool, family,
                            body_size: int = 0) -> QTextCharFormat:
    key = (
        id(typography._USER_FONTS_LOADED),
        id(typography._BUNDLED_FONTS_LOADED),
        family,
        size,
        body_size if inline_code else 0,
        code,
        preserve_bold,
        inline_code,
        chat_font is _ORIG_CHAT_FONT,
    )
    cached = _NORMALIZED_FORMAT_CACHE.get(key)
    if cached is not None:
        return cached
    style = QTextCharFormat()
    style.setFontFamilies(typography.font_families(family, mono=code))
    style.setFontFixedPitch(code)
    # 导入器可能给芯片留了相对字号（FontSizeAdjustment / 点字号），
    # 它们会盖掉这里写的像素字号——标题那边已经踩过同一个坑。
    style.clearProperty(QTextFormat.Property.FontSizeAdjustment)
    style.clearProperty(QTextFormat.Property.FontPointSize)
    style.setProperty(QTextFormat.Property.FontPixelSize, size)
    font = chat_font(size, mono=code, family=family)
    if preserve_bold:
        font = typography.emphasis_font(size, family=family, scaled=False)
    style.setFontStyleName(font.styleName())
    style.setFontLetterSpacingType(font.letterSpacingType())
    style.setFontLetterSpacing(font.letterSpacing())
    if inline_code:
        # 行内代码使用 Google Sans Code，字重沿用正文字重，
        # 避免带底框的行内英文比同句普通英文更细。
        style.setFontWeight(typography.font_weight(family, mono=False))
        _, lift_pct = typography.inline_code_baseline_lift(body_size or size, size, family=family)
        style.setBaselineOffset(lift_pct)
    else:
        style.setFontWeight(font.weight())
        style.setBaselineOffset(0.0)
    style.setFontHintingPreference(font.hintingPreference())
    style.setFontStyleStrategy(font.styleStrategy())
    if len(_NORMALIZED_FORMAT_CACHE) > 256:
        _NORMALIZED_FORMAT_CACHE.clear()
    _NORMALIZED_FORMAT_CACHE[key] = style
    return style


def _copy_action(parent):
    """Late-bound MessageAction.

    The copy button is generic message chrome and still lives in
    desktop_chat; importing it at module scope would close the loop
    desktop_chat -> desktop_chat_code -> desktop_chat. This runs once per
    code block, not per frame.
    """
    from codepulse.desktop.chat.desktop_chat import MessageAction

    return MessageAction("copy", parent, ink="muted")


_PROBE_LOCK = threading.Lock()
_ASYNC_RELATIVE_CACHE: dict[tuple[str, str], tuple[str | None, float]] = {}
_INFLIGHT_RELATIVE_PROBES: set[tuple[str, str]] = set()


class _RelativeProbeTask(QRunnable):
    def __init__(self, root, token: str, cancel_event: threading.Event | None = None):
        super().__init__()
        self.setAutoDelete(True)
        self._root = root
        self._token = token
        self._cancel_event = cancel_event

    def run(self):
        key = (str(self._root), self._token)
        try:
            if self._cancel_event is not None and self._cancel_event.is_set():
                return
            href = relative_file_href(self._root, self._token)
            if self._cancel_event is not None and self._cancel_event.is_set():
                return
            now = time.monotonic()
            with _PROBE_LOCK:
                if len(_ASYNC_RELATIVE_CACHE) > 2048:
                    _ASYNC_RELATIVE_CACHE.clear()
                _ASYNC_RELATIVE_CACHE[key] = (href, now)
        finally:
            with _PROBE_LOCK:
                _INFLIGHT_RELATIVE_PROBES.discard(key)


class CodeCardMixin:
    """Mix-in for :class:`~codepulse.desktop.chat.desktop_chat.ChatMessage`.

    依赖宿主提供的属性：``body``（QTextBrowser）、``font_size``、``font_family``、
    ``_md_text`` / ``_sealed_md_sources``（流式源）、``_code_buttons``、
    ``_code_ranges_scan`` / ``_code_ranges_cache``、``_inline_scan``、
    ``_card_cache``、``_pending_code``、``_defer_depth`` / ``_overlays_dirty``、
    ``_md_pending``、``_markdown_stream``、``_code_bottom_inset``。
    """

    def _append_markdown(self, text, *, done=False, live=False, force_live_rich=False):
        """Append to the unfinished tail; never reparse frozen document ranges."""
        if self._markdown_stream is None:
            self._markdown_stream = MarkdownStream(self)
            start_pos = self.body.document().characterCount()-1
            self._markdown_stream.start_pos = start_pos
            self._markdown_stream.end = start_pos
            self._markdown_stream.tail_position = start_pos
        self._md_text += text
        cursor = QTextCursor(self.body.document())
        # Replacing the live tail involves removal, insertion and block
        # formatting. Publish them together so Qt never lays out the temporary
        # empty paragraph and leaves the final text with no paintable lines.
        self._in_md_append = True
        fit_deferred = False
        # beginEditBlock itself can advance the QTextDocument revision.
        document = self.body.document()
        previous_revision = document.revision()
        if self._markdown_stream.code is not None and self._markdown_stream.code_revision != (
                self.body.document(), previous_revision, theme.current()):
            self._markdown_stream.highlighted_until = None
        # In a single large initial fence, setting root padding and finishing
        # the edit can both force a full layout. Measure only the final state.
        batch_layout = (self.role == 'assistant' and len(text) >= 4096 and document.isLayoutEnabled()
                        and (document.isEmpty() or not self._markdown_stream.tail)
                        and ('```' in text or '~~~' in text))
        if batch_layout:
            # Polishing a populated browser later changes its font metrics
            # and schedules a second complete layout on the next event pass.
            self.body.ensurePolished()
            document.setLayoutEnabled(False)
        cursor.beginEditBlock()
        try:
            if self.role == 'assistant':
                labels = self._plain_labels
                if labels is None:
                    labels = self._plain_labels = PlainLabelStream()
                source = labels.render(self._md_text)
                if labels.revision != self._markdown_stream.label_revision:
                    self._markdown_stream.reset_document()
                    self._markdown_stream.label_revision = labels.revision
                    self._code_ranges_scan.clear()
                    self._code_ranges_cache.clear()
                    self._inline_code_prefix_scan = None
                    self._framed_prefix_cache = None
                    self._inline_scan = None
                    self._inline_codes_cache = None
                    self._card_cache = None
            else:
                source = self._md_text
            plain_tail = self._markdown_stream.render(
                source, done=done, live=live, previous_revision=previous_revision,
                force_live_rich=force_live_rich)
            if not plain_tail:
                if len(text) < 4096 or not self._record_native_card():
                    reflow_tables(self.body.document(), self.body.lineWrapColumnOrWidth(), self._body_font())
                self._style_markdown(self._md_start, self._md_end)
                if self._markdown_stream.code is not None or batch_layout:
                    self._pad_code_first_message()
        finally:
            try:
                cursor.endEditBlock()
            finally:
                if batch_layout:
                    document.setLayoutEnabled(True)
                self._in_md_append = False
                if not self._defer_depth and self._body_fit_dirty:
                    fit_deferred = True
        # Only a plain append leaves the entire frozen prefix untouched.
        # External edits, reparses and restyles must miss the viewport cache.
        if (plain_tail and getattr(self.body, '_prefix_revision', None) == previous_revision):
            self.body._prefix_revision = document.revision()
        if fit_deferred:
            self._body_fit_dirty = False
            self._fit_body()
        # Qt advances an end cursor on insertion. Reinstalling it forces a
        # second layout of a long paragraph and also cancels a user's selection.
        visible = self.body.textCursor()
        move_to_end = not plain_tail if visible.hasSelection() else visible.position() != self._md_end
        if move_to_end:
            cursor.setPosition(self._md_end)
            self.body.setTextCursor(cursor)
        if not plain_tail or not self._generating:
            self._refresh_code_overlays()
        # Padding and wrapping can advance the revision after render().
        # Only this exact document state may reuse the coloured prefix.
        if self._markdown_stream.code is not None:
            document = self.body.document()
            self._markdown_stream.code_revision = (document, document.revision(), theme.current())

    _LIST_START_RE = re.compile(r'^([ \t]*)(?:[-*+]|(\d+)[.)])[ \t]+')
    _ATX_HEADING_RE = re.compile(r'^[ \t]{0,3}#{1,6}[ \t]+')
    _BOLD_LINE_RE = re.compile(r'^[ \t]{0,3}(?:\*\*(?:(?!\*\*).)+\*\*|__(?:(?!__).)+__)[ \t]*$')

    @classmethod
    def _with_hard_breaks(cls, text):
        """CommonMark folds a soft break into a space; keep the model's own lines.

        Two trailing spaces are CommonMark's hard-break syntax, which renders as
        a real line break instead of a space. Fenced code (including inside lists
        and blockquotes) keeps its literal text.
        """
        lines = text.split("\n")
        out = []
        fence = None
        continuation = False
        for index, line in enumerate(lines):
            if fence is not None:
                out.append(line)
                if _is_nested_fence_closer(line, fence[0], fence[1]):
                    fence = None
                continue
            opened = _match_nested_fence_opener(line)
            if opened is not None:
                fence = (opened[0], opened[1])
                out.append(line)
                continue
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if continuation:
                line = out.pop() + line.lstrip()
                continuation = False
            if line.strip() and following.strip():
                cur_list = cls._LIST_START_RE.match(line)
                next_list = cls._LIST_START_RE.match(following)
                if (cur_list and not next_list and following.startswith(' ' * cur_list.end())
                        and not following.startswith(' ' * (cur_list.end() + 4))
                        and not following.lstrip().startswith(('>', '#', '|', '---', '***', '___'))
                        and not _match_nested_fence_opener(following)):
                    # Qt promotes a hard break inside a list to another numbered
                    # item. Keep indented continuation lines in the same block.
                    out.append(line.rstrip() + '\u2028')
                    continuation = True
                elif cur_list and next_list and len(next_list.group(1)) > len(cur_list.group(1)):
                    out.append(line.rstrip())
                    if next_list.group(2) is not None and int(next_list.group(2)) != 1:
                        out.append("")
                elif cls._BOLD_LINE_RE.match(line) and next_list:
                    out.append(line.rstrip())
                    out.append("")
                elif cls._ATX_HEADING_RE.match(line):
                    out.append(line)
                else:
                    out.append(line.rstrip() + "  ")
            else:
                out.append(line)
        return "\n".join(out)

    def _markdown_fragment(self, text, *, highlight=True, with_formats=False, at_start=True):
        scratch = QTextDocument()
        scratch.setUndoRedoEnabled(False)
        scratch.setLayoutEnabled(False)
        scratch.setDocumentMargin(0)
        scratch.setDefaultFont(self._body_font())
        scratch.setIndentWidth(max(24, round(self.font_size * 1.8)))
        set_prepared_markdown(scratch, text)
        strip_leading_empty_header_blocks(scratch)
        # When a streamed fragment starts with a rule, Qt inserts a dummy
        # paragraph before it. Keep the rule and its format, not the extra gap.
        first = scratch.firstBlock()
        if not first.text() and first.next().isValid():
            following = first.next().blockFormat()
            if following.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                trim = QTextCursor(first)
                trim.deleteChar()
                trim.setBlockFormat(following)
        # Raw HTML is disabled; additionally strip all link schemes outside http(s)
        # (and strip Markdown image elements to prevent automatic SMB/local fetches).
        from codepulse.public_http import is_safe_markdown_href

        block = scratch.firstBlock()
        unsafe = []
        unsafe_images = []
        while block.isValid():
            if self.role == 'assistant' and block.length() >= 100:
                _separate_bold_lead(block)
                _split_long_prose(block)
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                if fragment.isValid():
                    fmt = fragment.charFormat()
                    href = fmt.anchorHref()
                    if href and not is_safe_markdown_href(href):
                        unsafe.append((fragment.position(), fragment.length()))
                    if fmt.isImageFormat():
                        raw_alt = fmt.stringProperty(QTextFormat.Property.ImageAltText)
                        alt = ''.join(ch if ch.isprintable() else ' ' for ch in str(raw_alt or '')).strip()
                        alt = ' '.join(alt.split())[:80]
                        label = f'[图片：{alt}（正文不支持内联显示，请在产物面板查看）]' if alt else '[图片（正文不支持内联显示，请在产物面板查看）]'
                        unsafe_images.append((fragment.position(), fragment.length(), label))
                it += 1
            block = block.next()
        cursor = QTextCursor(scratch)
        for position, length in unsafe:
            cursor.setPosition(position)
            cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
            fmt = QTextCharFormat()
            fmt.setAnchor(False)
            fmt.setAnchorHref('')
            cursor.mergeCharFormat(fmt)
        for position, length, label in reversed(unsafe_images):
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText(label, QTextCharFormat())
        # Everything per-run happens on this throwaway document: ink colour,
        # explicit font families and syntax colours. Merging formats run by run
        # into the *live* document makes Qt re-shape the text on each merge, and
        # every later merge pays for the dirty layout too (measured: the library
        # session spent ~0.9 s of a 1.3 s page build styling one code block —
        # 905 colour merges at 0.6 ms each; the same merges cost ~4 ms here,
        # because this document is never laid out).
        end = max(0, scratch.characterCount()-1)
        cursor.setPosition(0)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        ink = QTextCharFormat()
        ink.setForeground(text_brush(theme.color(typography.INK)))
        cursor.mergeCharFormat(ink)
        self._normalize_text_fonts(0, end, document=scratch, imported=True)
        code_ranges = self._code_block_ranges(document=scratch)
        self._format_markdown_blocks(scratch, 0, end, at_start=at_start, code_ranges=code_ranges)
        if highlight and code_ranges:
            self._highlight_code_blocks(code_ranges, document=scratch)
        if '`' in text:
            important_code = self._important_code_occurrences(text)
            self._style_inline_code(scratch, important=important_code, code_ranges=code_ranges)
        # 链接最后收口：行内代码芯片会重写前景色，先上链接色就会被压回代码色。
        self._annotate_links(scratch, code_ranges=code_ranges)
        self._apply_inline_code_margins(scratch, 0, end, code_ranges=code_ranges)
        source = QTextCursor(scratch)
        source.select(QTextCursor.SelectionType.Document)
        if with_formats:
            first = scratch.firstBlock()
            return source.selection(), first.blockFormat(), first.charFormat()
        return source.selection()

    def _style_markdown(self, start, end):
        """Use the selected text face without losing Markdown emphasis or code."""
        if end <= start:
            return
        doc = self.body.document()
        expected_indent = typography.list_indent_width(self.font_size)
        if doc.indentWidth() != expected_indent:
            doc.setIndentWidth(expected_indent)
        # Text colour, families and syntax colours already arrived with the
        # fragment, including semantic paragraph/list/heading spacing. Applying
        # one fixed line height here used to squash the larger headings.
        ranges = self._code_block_ranges()
        framed = self._framed_ranges(ranges)
        # Even short fences imported as <pre> must wrap instead of clipping.
        # 是否已关由首块代表：markdown 导入时整段一起带 <pre>，这里的合并也是
        # 整段一次（或上次 _wrap_code_blocks 整段处理过），不会出现段内不一致。
        for begin, finish in ranges:
            if finish <= start:
                continue
            cursor = QTextCursor(self.body.document())
            cursor.setPosition(begin)
            if cursor.block().isValid() and cursor.block().blockFormat().nonBreakableLines():
                cursor.setPosition(finish-1, QTextCursor.MoveMode.KeepAnchor)
                wrapping = QTextBlockFormat()
                wrapping.setNonBreakableLines(False)
                cursor.mergeBlockFormat(wrapping)
        # 缩进/防裁折行只给真围栏块；行内代码独占行不上框也不动布局。
        self._wrap_code_blocks([pair for pair in framed if pair[1] > start] if start > 0 else framed)
        if not getattr(self, "_in_md_append", False):
            self._refresh_code_overlays()

    def _format_markdown_blocks(self, document, start, end, *, at_start=True, code_ranges=None):
        """A shared reading rhythm for paragraphs, headings and native lists.

        Run on the scratch document during streaming, before it is laid out;
        changing font preferences also reapplies these styles to existing text.

        ``at_start`` 表示这一段的起点就是文档开头（整篇渲染/整篇重排）。流式分片
        是**片段**：片段的首块即便是标题，也要照常抬头，否则冻结进正文后它比
        定稿少一档上距，定稿时整段又要往下跳一次。
        """
        document.setIndentWidth(typography.list_indent_width(self.font_size))
        seen_lists = set()
        seen_table = False
        number_gutters = {}
        if code_ranges is None:
            code_ranges = self._code_block_ranges(document=document)
        code_idx = 0
        code_len = len(code_ranges)
        block = document.findBlock(start)
        while block.isValid() and block.position() <= end:
            cursor = QTextCursor(block)
            layout = block.blockFormat()
            # A native Markdown rule occupies an empty block. Keep its identity
            # across font changes, but paint it ourselves in the theme colour.
            pos = block.position()
            while code_idx < code_len and code_ranges[code_idx][1] <= pos:
                code_idx += 1
            code_end = (
                code_ranges[code_idx][1]
                if code_idx < code_len and code_ranges[code_idx][0] <= pos
                else None
            )
            in_code = code_end is not None
            in_table = cursor.currentTable() is not None
            if in_table:
                seen_table = True
            separator = (not block.text() and not in_table
                         and block.textList() is None and not in_code)
            rule = separator and (layout.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
                                  or layout.boolProperty(MAJOR_DIVIDER_PROP))
            layout.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
            layout.clearProperty(PRIORITY_TIER_PROP)
            layout.clearProperty(MAJOR_DIVIDER_PROP)
            if separator:
                layout.setTopMargin(0)
                layout.setBottomMargin(0)
                if rule:
                    layout.setProperty(MAJOR_DIVIDER_PROP, True)
                    # Margins collapse with neighboring paragraphs/headings.
                    layout.setTopMargin(round(self.font_size * 1.35))
                    layout.setBottomMargin(round(self.font_size * 1.35))
                layout.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                cursor.setBlockFormat(layout)
                empty_fmt = cursor.blockCharFormat()
                if empty_fmt.property(QTextFormat.Property.FontPixelSize) != 1:
                    empty_fmt.clearProperty(QTextFormat.Property.FontPointSize)
                    empty_fmt.setProperty(QTextFormat.Property.FontPixelSize, 1)
                    cursor.setBlockCharFormat(empty_fmt)
                block = block.next()
                continue
            level = layout.headingLevel()
            listing = block.textList()
            quote_level = layout.intProperty(QTextFormat.Property.BlockQuoteLevel)
            # `**小节标题**`（整行加粗）按三级标题排：字号本来就是正文号，只加字重
            # 在中文黑体上读不出层级。见 `_standalone_bold`。
            if (not level and listing is None and not in_code and not quote_level
                    and not in_table and _standalone_bold(block)):
                level = 3
            if cursor.currentTable() is None:
                layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
            layout.setTopMargin(0)
            layout.setBottomMargin(round(self.font_size * typography.CHAT_PARAGRAPH_GAP_RATIO))
            # A larger gap at the end of the author's paragraph distinguishes
            # a change of subject from a reading pause within the same thought.
            if (layout.boolProperty(_PROSE_SPLIT)
                    and not block.next().blockFormat().boolProperty(_PROSE_SPLIT)):
                layout.setBottomMargin(round(self.font_size * 1.45))
            layout.setLeftMargin(0)
            layout.setRightMargin(0)
            layout.setTextIndent(0)
            line_height = typography.chat_line_height(self.font_size)
            if in_code:
                line_height = self.font_size+10
            if level:
                size = typography.chat_heading_size(self.font_size, level)
                gap = round(self.font_size * typography.chat_heading_lift_ratio(level))
                layout.setTopMargin(0 if at_start and block.position() == start else gap)
                layout.setBottomMargin(round(self.font_size * typography.CHAT_HEADING_DROP_RATIO))
                line_height = typography.chat_line_height(size)
                tier = priority_tier(block.text())
                if tier:
                    layout.setProperty(PRIORITY_TIER_PROP, tier)
                    layout.setLeftMargin(max(10, round(self.font_size * .68)))
                # Markdown's relative FontSizeAdjustment wins over pixel size.
                # Remove it from each run, preserving links and inline emphasis.
                runs = []
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid():
                        runs.append((fragment.position(), fragment.length(), fragment.charFormat(), fragment.text()))
                    iterator += 1
                run_flags = [(fragment_text, emphasis.fontFixedPitch()) for _, _, emphasis, fragment_text in runs]
                for idx, (position, length, emphasis, fragment_text) in enumerate(runs):
                    emphasis.clearProperty(QTextFormat.Property.FontSizeAdjustment)
                    emphasis.clearProperty(QTextFormat.Property.FontPointSize)
                    emphasis.setProperty(QTextFormat.Property.FontPixelSize, size)
                    emphasis.setBaselineOffset(0.0)
                    between_code = _is_between_code_fragments(run_flags, idx)
                    is_isolated = _isolated_emphasis(fragment_text, block.text(), between_code=between_code)
                    emphasis.setFontStyleName('')
                    emphasis.setFontWeight(400 if is_isolated else 700)
                    if (not is_isolated and not quote_level and getattr(self, "role", None) != "user"
                            and not emphasis.isAnchor() and not emphasis.fontFixedPitch()):
                        fg = emphasis.foreground().color().name().lower()
                        if (not emphasis.hasProperty(QTextFormat.Property.ForegroundBrush)
                                or fg in {typography.LIGHT_INK, typography.DARK_INK,
                                          typography.LIGHT_STRONG_INK, typography.DARK_STRONG_INK}):
                            emphasis.setForeground(text_brush(theme.color(typography.STRONG_INK)))
                    cursor.setPosition(position)
                    cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
                    cursor.setCharFormat(emphasis)
            quote_left = 0
            if quote_level and not in_code:
                quote_left = typography.quote_indent_width(self.font_size) + (quote_level - 1) * 10
                tier_left = layout.leftMargin() if layout.property(PRIORITY_TIER_PROP) else 0
                layout.setLeftMargin(quote_left + tier_left)
                layout.setRightMargin(8)
                prev_block = block.previous()
                if not prev_block.isValid() and document is not self.body.document():
                    prev_block = self.body.document().lastBlock()
                    while prev_block.isValid() and not prev_block.text().strip():
                        prev_block = prev_block.previous()
                prev_quote = (prev_block.isValid()
                              and prev_block.blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel))
                next_quote = (block.next().isValid()
                              and block.next().blockFormat().intProperty(QTextFormat.Property.BlockQuoteLevel))
                if not level:
                    layout.setTopMargin(0 if prev_quote or (at_start and block.position() == start)
                                        else round(self.font_size * .25))
                    layout.setBottomMargin(round(self.font_size * typography.CHAT_QUOTE_GAP_RATIO)
                                            if next_quote
                                            else round(self.font_size * typography.CHAT_PARAGRAPH_GAP_RATIO))
                quote_ink = theme.token_color('ink_soft')
                ink_color = theme.color(typography.INK)
                runs = []
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid():
                        fmt = fragment.charFormat()
                        if (not fmt.isAnchor() and not fmt.fontFixedPitch()
                                and fmt.foreground().color() == ink_color):
                            runs.append((fragment.position(), fragment.length(), fmt))
                    iterator += 1
                for position, length, fmt in runs:
                    fmt.setForeground(text_brush(quote_ink))
                    cursor.setPosition(position)
                    cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
                    cursor.setCharFormat(fmt)
            if listing is not None and not in_code:
                # 列表是长回复里主要的分条手段：遵循格式塔分组（父贴近子、同级拉开、末项退回段间距）。
                if not quote_level and not level:
                    layout.setTopMargin(1)
                    layout.setBottomMargin(typography.list_item_bottom_margin(self.font_size, block))
                marker = block.charFormat()
                identity = listing.objectIndex()
                unordered = listing.format().style() in typography.UNORDERED_LIST_STYLES
                if level:
                    marker_font = (
                        text_font(size, family=self.font_family, scaled=False)
                        if unordered
                        else typography.ordered_marker_font(size, family=self.font_family, bold=True)
                    )
                    if unordered:
                        typography.apply_font_weight(marker_font, 700)
                elif unordered:
                    marker_font = typography.unordered_marker_font(
                        self.font_size, family=self.font_family
                    )
                else:
                    marker_font = typography.ordered_marker_font(
                        self.font_size, family=self.font_family
                    )
                marker.clearProperty(QTextFormat.Property.FontSizeAdjustment)
                marker.clearProperty(QTextFormat.Property.FontPointSize)
                marker.setFont(marker_font)
                marker.setForeground(theme.token_color('ink_soft') if quote_level else theme.color(typography.INK))
                cursor.setBlockCharFormat(marker)
                if identity not in seen_lists:
                    seen_lists.add(identity)
                    number_gutters[identity] = typography.format_list_container(
                        listing, marker_font, document.indentWidth(), unordered=unordered
                    )
                if not unordered:
                    layout.setLeftMargin(quote_left + number_gutters[identity])
            if (not layout.leftMargin() and listing is None and not quote_level
                    and cursor.currentTable() is None):
                first_frag = None
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    if frag.isValid() and frag.text():
                        first_frag = frag
                        break
                    it += 1
                if first_frag is not None and first_frag.charFormat().fontFixedPitch():
                    multiline_code = any(
                        begin <= block.position() < finish
                        and document.findBlock(begin) != document.findBlock(max(begin, finish - 1))
                        for begin, finish in code_ranges
                    )
                    if not multiline_code:
                        layout.setTextIndent(INLINE_PILL_EDGE_INSET)
            layout.setLineHeight(line_height, QTextBlockFormat.LineHeightTypes.MinimumHeight.value)
            cursor.clearSelection()
            cursor.setPosition(block.position())
            # Consecutive paragraphs in a top-level fence have identical
            # spacing. Stop at the actual code range or any change in format.
            if (code_end is not None and not in_table and listing is None and not quote_level and not level
                    and layout.hasProperty(QTextFormat.Property.BlockCodeFence)):
                original = block.blockFormat()
                probe = block.next()
                while (probe.isValid() and probe.position() < code_end and probe.position() <= end
                       and probe.blockFormat() == original):
                    block = probe
                    probe = block.next()
                cursor.setPosition(block.position(), QTextCursor.MoveMode.KeepAnchor)
            cursor.setBlockFormat(layout)
            block = block.next()

        if seen_table:
            wrap_w = (
                self.body.lineWrapColumnOrWidth()
                if (self.body.lineWrapMode() == self.body.LineWrapMode.FixedPixelWidth
                    and self.body.lineWrapColumnOrWidth() > 0)
                else self.body.viewport().width()
            )
            style_tables(document, self._body_font(), width=wrap_w if wrap_w > 0 else None)

    @staticmethod
    def _important_code_occurrences(text: str) -> set[tuple[str, int]]:
        """Return ``(code_text, occurrence_index)`` pairs enclosed in ``**...**`` / ``__...__``."""
        from codepulse.stream_markdown import (
            _MD_LINK_DEST_RE, _URL_SKIP_RE, _blockquote_depth, _code_span_ranges,
            _is_cjk_char, _is_md_punct,
        )

        result: set[tuple[str, int]] = set()
        counts: dict[str, int] = {}

        def _process_paragraph(chunk: str) -> None:
            if '`' not in chunk:
                return
            code_spans = _code_span_ranges(chunk)
            if not code_spans:
                return
            strong_ranges: list[tuple[int, int]] = []
            if '**' in chunk or '__' in chunk:
                n = len(chunk)
                skips = list(code_spans)
                for m in _MD_LINK_DEST_RE.finditer(chunk):
                    skips.append((m.start(1), m.end(1)))
                for m in _URL_SKIP_RE.finditer(chunk):
                    skips.append((m.start(), m.end()))
                skips.sort()
                merged_skips: list[tuple[int, int]] = []
                for s0, e0 in skips:
                    if merged_skips and s0 <= merged_skips[-1][1]:
                        if e0 > merged_skips[-1][1]:
                            merged_skips[-1] = (merged_skips[-1][0], e0)
                    else:
                        merged_skips.append((s0, e0))

                stack: list[tuple[str, int, int]] = []
                pos = 0
                skip_idx = 0
                skip_len = len(merged_skips)
                while pos < n:
                    if skip_idx < skip_len and pos >= merged_skips[skip_idx][0]:
                        pos = max(pos, merged_skips[skip_idx][1])
                        skip_idx += 1
                        continue
                    ch = chunk[pos]
                    if ch == '\\' and pos + 1 < n:
                        pos += 2
                        continue
                    if ch in ('*', '_'):
                        end = pos
                        while end < n and chunk[end] == ch:
                            end += 1
                        run = chunk[pos:end]
                        if (ch == '*' and 1 <= len(run) <= 3) or (ch == '_' and len(run) == 2):
                            before = chunk[pos - 1] if pos > 0 else ''
                            after = chunk[end] if end < n else ''
                            matched_idx = None
                            split_len = 0
                            if ch == '_':
                                right_blocked = (
                                    bool(after) and not after.isspace()
                                    and not _is_md_punct(after) and not _is_cjk_char(after)
                                )
                                if before and not before.isspace() and not right_blocked:
                                    for idx in range(len(stack) - 1, -1, -1):
                                        if stack[idx][0] == '__':
                                            matched_idx = idx
                                            break
                            elif before and not before.isspace():
                                for idx in range(len(stack) - 1, -1, -1):
                                    cand = stack[idx][0]
                                    if cand == run:
                                        matched_idx = idx
                                        break
                                    if (
                                        cand == '***' and len(run) < 3
                                        and (not after or after.isspace() or _is_md_punct(before) or not _is_md_punct(after))
                                    ):
                                        matched_idx = idx
                                        split_len = 3 - len(run)
                                        break
                            if matched_idx is not None:
                                cand, os_, oe = stack[matched_idx]
                                inner = chunk[oe:pos]
                                if inner and not inner[0].isspace() and not inner[-1].isspace():
                                    if len(run) >= 2:
                                        strong_ranges.append((oe, pos))
                                    if split_len:
                                        stack[matched_idx] = (cand[:split_len], os_, os_ + split_len)
                                        del stack[matched_idx + 1:]
                                    else:
                                        del stack[matched_idx:]
                                    pos = end
                                    continue
                            if after and not after.isspace():
                                if ch == '_':
                                    left_blocked = (
                                        bool(before) and not before.isspace()
                                        and not _is_md_punct(before) and not _is_cjk_char(before)
                                    )
                                    if left_blocked:
                                        pos = end
                                        continue
                                stack.append((run, pos, end))
                        pos = end
                        continue
                    pos += 1

            for s, e in code_spans:
                raw = chunk[s:e]
                ticks = len(raw) - len(raw.lstrip('`'))
                inner = raw[ticks:-ticks].strip()
                if not inner:
                    continue
                idx = counts.get(inner, 0)
                counts[inner] = idx + 1
                if any(b0 <= s and e <= b1 for b0, b1 in strong_ranges):
                    result.add((inner, idx))

        para_buf: list[str] = []
        fence: tuple[int, str] | None = None
        for line in text.splitlines(keepends=True):
            raw = line.rstrip('\r\n')
            if fence is not None:
                if fence[0] > 0 and _blockquote_depth(raw) < fence[0]:
                    fence = None
                else:
                    if _is_nested_fence_closer(raw, fence[0], fence[1]):
                        fence = None
                    continue
            opened = _match_nested_fence_opener(raw)
            if opened is not None:
                if para_buf:
                    _process_paragraph(''.join(para_buf))
                    para_buf.clear()
                fence = (opened[0], opened[1])
                continue
            if not raw.strip():
                if para_buf:
                    _process_paragraph(''.join(para_buf))
                    para_buf.clear()
                continue
            para_buf.append(line)
        if para_buf:
            _process_paragraph(''.join(para_buf))
        return result

    def _style_inline_code(self, document, *, important=(), code_ranges=None):
        """Give a few reference points blue emphasis; keep ordinary code neutral."""
        spans = []
        occ_counts: dict[str, int] = {}
        fences = iter(code_ranges) if code_ranges is not None else None
        fence = next(fences, None) if fences is not None else None
        block = document.firstBlock()
        while block.isValid():
            fmt = block.blockFormat()
            is_fenced = (fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                         or fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage))
            if is_fenced:
                if fences is not None:
                    pos = block.position()
                    while fence is not None and fence[1] <= pos:
                        fence = next(fences, None)
                    if fence is not None and fence[0] == pos and fence[1] > pos:
                        end_block = document.findBlock(fence[1] - 1)
                        if end_block.isValid() and (
                            end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeFence)
                            or end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage)
                        ):
                            block = end_block.next()
                            continue
                block = block.next()
                continue
            if True:
                merged_chips = []
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if (fragment.isValid() and fragment.charFormat().fontFixedPitch()
                            and not fragment.charFormat().isAnchor()):
                        pos = fragment.position()
                        length = fragment.length()
                        ftext = fragment.text()
                        fbold = fragment.charFormat().fontWeight() >= 600 and not fmt.headingLevel()
                        if merged_chips and merged_chips[-1][0] + merged_chips[-1][1] == pos:
                            prev_pos, prev_len, prev_text, prev_bold = merged_chips[-1]
                            merged_chips[-1] = (prev_pos, prev_len + length, prev_text + ftext, prev_bold or fbold)
                        else:
                            merged_chips.append((pos, length, ftext, fbold))
                    iterator += 1
                for pos, length, raw_text, is_bold_frag in merged_chips:
                    text = raw_text.strip()
                    occ_idx = occ_counts.get(text, 0)
                    occ_counts[text] = occ_idx + 1
                    weight = 0
                    is_explicit = (
                        (text, occ_idx) in important
                        or text in important
                        or is_bold_frag
                    )
                    if is_explicit:
                        weight = 4
                    elif re.search(r'(?:[/\\]|\.(?:py|java|js|jsx|ts|tsx|vue|html|css|json|ya?ml|toml|xml|md|sql|properties)\b)', text, re.I):
                        weight = 3
                    elif re.search(r'^@[A-Za-z]|\b[A-Za-z_]\w*\([^\n]*\)$', text):
                        weight = 2
                    spans.append((pos, length, text, weight, block.position()))
            block = block.next()
        if not spans:
            return
        # Limit emphasis to a quarter of code spans, one per paragraph and one
        # occurrence per identifier. Explicit emphasis takes priority over paths.
        highlighted, seen, paragraphs = set(), set(), set()
        previous_count, previous_highlights = 0, 0
        # Frozen Markdown is inserted in pieces. Count the already rendered
        # prefix so each new paragraph cannot restart its own blue allowance.
        if document is not self.body.document():
            body_doc = self.body.document()
            scan = getattr(self, "_inline_code_prefix_scan", None)
            if scan is not None and scan[0] is body_doc:
                anchor = body_doc.findBlock(scan[1])
                if anchor.isValid() and anchor.position() == scan[1] and anchor.text() == scan[2]:
                    # `scan` captures totals inclusive of `anchor`; resume strictly after it.
                    previous = anchor.next()
                    previous_count, previous_highlights, seen = scan[3], scan[4], set(scan[5])
                else:
                    previous = body_doc.firstBlock()
            else:
                previous = body_doc.firstBlock()
            tail_block = body_doc.lastBlock()
            checkpoint_saved = False
            while previous.isValid():
                if not checkpoint_saved and previous == tail_block:
                    # `insertFragment` immediately populates `tail_block` after we return,
                    # so anchor on its preceding frozen block instead of the empty tail.
                    frozen_tail = previous.previous()
                    if frozen_tail.isValid():
                        self._inline_code_prefix_scan = (
                            body_doc, frozen_tail.position(), frozen_tail.text(),
                            previous_count, previous_highlights, frozenset(seen),
                        )
                    checkpoint_saved = True
                fmt = previous.blockFormat()
                if not (fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                        or fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
                    prev_chips = []
                    accent_col = theme.token_color('inline_code_accent')
                    iterator = previous.begin()
                    while not iterator.atEnd():
                        fragment = iterator.fragment()
                        if fragment.isValid() and fragment.charFormat().fontFixedPitch() and not fragment.charFormat().isAnchor():
                            pos = fragment.position()
                            length = fragment.length()
                            is_acc = fragment.charFormat().foreground().color() == accent_col
                            if prev_chips and prev_chips[-1][0] + prev_chips[-1][1] == pos:
                                p0, pl, pt, pa = prev_chips[-1]
                                prev_chips[-1] = (p0, pl + length, pt + fragment.text(), pa or is_acc)
                            else:
                                prev_chips.append((pos, length, fragment.text(), is_acc))
                        iterator += 1
                    for _, _, chip_text, is_acc in prev_chips:
                        previous_count += 1
                        if is_acc:
                            previous_highlights += 1
                            seen.add(chip_text.strip())
                previous = previous.next()
        budget = max(1, (previous_count + len(spans)) // 4) - previous_highlights
        # Explicitly bolded inline code already lost its 700 weight during normalization;
        # always preserve its blue accent regardless of heuristic budget/paragraph/dedup caps.
        # Still record it in `seen`/`paragraphs`/`budget` so heuristic highlights stay sparse.
        for position, _, text, weight, paragraph in sorted(spans, key=lambda span: (-span[3], span[0])):
            if weight == 4:
                highlighted.add(position)
                seen.add(text)
                paragraphs.add(paragraph)
                budget -= 1
            elif budget > 0 and weight and text not in seen and paragraph not in paragraphs:
                highlighted.add(position)
                seen.add(text)
                paragraphs.add(paragraph)
                budget -= 1
        accent_style = QTextCharFormat()
        accent_style.setForeground(text_brush(theme.token_color("inline_code_accent")))
        accent_style.setBackground(QBrush(Qt.BrushStyle.NoBrush))
        normal_style = QTextCharFormat()
        normal_style.setForeground(text_brush(theme.token_color("inline_code")))
        normal_style.setBackground(QBrush(Qt.BrushStyle.NoBrush))
        cursor = QTextCursor(document)
        for position, length, _, _, _ in spans:
            cursor.setPosition(position)
            cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(accent_style if position in highlighted else normal_style)

    def _relative_link(self, token):
        """相对路径在这个项目里落在哪：命中过就照抄，否掉的过一会儿重问。

        流式渲染每追加一段都会重扫一遍正文，逐个 token 去打盘不行。缓存按
        ``RELATIVE_LINK_TTL`` 过期：这一轮才写出来的产物，两秒内就能变成链接。
        """
        cache = getattr(self, '_link_cache', None)
        if cache is None:
            cache = self._link_cache = {}
        root = getattr(self, 'artifact_root', None)
        if getattr(self, '_link_cache_root', None) != root:
            # 换项目/换根之后旧的落点全失效（正负都算）。
            cache.clear()
            self._link_cache_root = root
        now = time.monotonic()
        entry = cache.get(token)
        if entry is not None:
            ttl = RELATIVE_LINK_TTL if entry[0] is not None else RELATIVE_LINK_TTL * 4.0
            if now - entry[1] < ttl:
                return entry[0]
        if root is None:
            return None
        probe_key = (str(root), token)
        with _PROBE_LOCK:
            probed = _ASYNC_RELATIVE_CACHE.get(probe_key)
        if probed is not None and now - probed[1] < RELATIVE_LINK_TTL:
            if len(cache) > 512:
                cache.clear()
            cache[token] = probed
            return probed[0]
        if getattr(self, '_generating', False):
            deferred = getattr(self, '_deferred_relative_tokens', None)
            if deferred is None:
                deferred = self._deferred_relative_tokens = set()
            is_new = token not in deferred
            deferred.add(token)
            unannotated = getattr(self, '_unannotated_relative_tokens', None)
            if unannotated is None:
                unannotated = self._unannotated_relative_tokens = set()
            unannotated.add(token)
            with _PROBE_LOCK:
                should_start = probe_key not in _INFLIGHT_RELATIVE_PROBES
                if should_start:
                    _INFLIGHT_RELATIVE_PROBES.add(probe_key)
            if should_start:
                host_window = self.window() if hasattr(self, 'window') else None
                cancel_event = getattr(host_window, '_shutdown_event', None) if host_window is not None else None
                QThreadPool.globalInstance().start(_RelativeProbeTask(root, token, cancel_event))
            self._schedule_live_link_poll(reset_retries=is_new)
            return None
        href = relative_file_href(root, token)
        if len(cache) > 512:
            cache.clear()
        cache[token] = (href, now)
        return href

    def _schedule_live_markdown_flush(self, wait_ms: int) -> None:
        timer = getattr(self, '_live_markdown_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._flush_deferred_live_markdown)
            self._live_markdown_timer = timer
        if not timer.isActive():
            timer.start(max(16, int(wait_ms)))

    def _cancel_live_markdown_timer(self) -> None:
        timer = getattr(self, '_live_markdown_timer', None)
        if timer is not None and timer.isActive():
            timer.stop()

    def _flush_deferred_live_markdown(self) -> None:
        if (not getattr(self, '_generating', False)
                or getattr(self, '_body', None) is None
                or self._markdown_stream is None
                or not getattr(self._markdown_stream, '_live_rich_deferred', False)):
            return
        with self._stream_frame(), self._render_batch():
            self._append_markdown('', done=False, live=True, force_live_rich=True)

    def _schedule_live_link_poll(self, *, reset_retries: bool = False) -> None:
        if reset_retries:
            self._link_poll_retries = 0
        timer = getattr(self, '_link_probe_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(35)
            timer.timeout.connect(self._poll_deferred_links)
            self._link_probe_timer = timer
        if not timer.isActive():
            timer.start()

    def _cancel_live_link_poll(self) -> None:
        timer = getattr(self, '_link_probe_timer', None)
        if timer is not None and timer.isActive():
            timer.stop()

    def _poll_deferred_links(self) -> None:
        if not getattr(self, '_generating', False) or getattr(self, '_body', None) is None:
            return
        deferred = getattr(self, '_deferred_relative_tokens', None)
        if not deferred:
            return
        root = getattr(self, 'artifact_root', None)
        if root is None:
            return
        cache = getattr(self, '_link_cache', None)
        if cache is None:
            cache = self._link_cache = {}
        unannotated = getattr(self, '_unannotated_relative_tokens', None)
        if unannotated is None:
            unannotated = self._unannotated_relative_tokens = set()
        now = time.monotonic()
        still_inflight = False
        need_annotate = False
        for token in list(deferred):
            probe_key = (str(root), token)
            with _PROBE_LOCK:
                probed = _ASYNC_RELATIVE_CACHE.get(probe_key)
                inflight = probe_key in _INFLIGHT_RELATIVE_PROBES
            if probed is not None and now - probed[1] < RELATIVE_LINK_TTL:
                cache[token] = probed
                if probed[0] is not None and token in unannotated:
                    need_annotate = True
                elif probed[0] is None:
                    unannotated.discard(token)
            elif inflight:
                still_inflight = True
        if need_annotate:
            self._annotate_links(self.body.document())
            for token in list(unannotated):
                entry = cache.get(token)
                if entry is not None and now - entry[1] < RELATIVE_LINK_TTL:
                    unannotated.discard(token)
            self._overlay_key = None
            self._refresh_code_overlays()
        if still_inflight:
            retries = getattr(self, '_link_poll_retries', 0) + 1
            self._link_poll_retries = retries
            if retries < 20:
                self._schedule_live_link_poll()

    def _flush_deferred_links(self):
        """Resolve any relative file links deferred during active streaming and re-annotate if valid."""
        self._cancel_live_link_poll()
        deferred = getattr(self, '_deferred_relative_tokens', None)
        unannotated = getattr(self, '_unannotated_relative_tokens', None)
        if not deferred:
            if unannotated:
                unannotated.clear()
            return
        tokens = list(deferred)
        deferred.clear()
        root = getattr(self, 'artifact_root', None)
        cache = getattr(self, '_link_cache', None)
        if cache is None:
            cache = self._link_cache = {}
        found_any = False
        now = time.monotonic()
        for token in tokens:
            entry = cache.get(token)
            if entry is not None and now - entry[1] < RELATIVE_LINK_TTL:
                if entry[0] is not None and (unannotated is None or token in unannotated):
                    found_any = True
                continue
            probe_key = (str(root), token) if root is not None else None
            probed = None
            if probe_key is not None:
                with _PROBE_LOCK:
                    probed = _ASYNC_RELATIVE_CACHE.get(probe_key)
            if probed is not None and now - probed[1] < RELATIVE_LINK_TTL:
                href = probed[0]
            else:
                href = relative_file_href(root, token)
            cache[token] = (href, now)
            if href is not None and (unannotated is None or token in unannotated):
                found_any = True
        if unannotated is not None:
            unannotated.clear()
        if found_any and hasattr(self, 'body'):
            self._annotate_links(self.body.document())

    def _annotate_links(self, document, *, code_ranges=None):
        """正文里的网址与文件路径变成能点的链接，并统一锚点字色。

        Qt 的 Markdown 导入会给 `[文字](地址)` 建锚点，但正文墨色随即把它们的
        前景色一起压掉了——满屏网址和正文一样黑，"能点"这件事全靠猜。模型直接
        写出来的 `http://…` 与交付路径更彻底：连锚点都没有，交付入口只能靠人手
        复制。两件事在这里一并补齐。

        只认**围栏**代码块（BlockCodeFence / BlockCodeLanguage）里的内容：那里
        是给人看的示例。整行都包在反引号里的路径仍是正文的一部分（模型交付时
        习惯这么写），芯片字形保留，只换成链接色。

        可点范围按"点开有没有东西可看"收：网址与**文件**路径给锚点，目录路径
        保持普通文字（`path_is_file`）。一段话里顺手提到几个盘符目录时，全部
        上链接色会把正文压成一片蓝，"哪里能点"反而更难认。

        这里**不写**下划线：常显的下划线会在正文里横出一道道线，交付路径又常
        整行都是链接，一行行连起来比文字还抢眼。悬停那一条由
        :class:`ChatTextBrowser` 自绘（见 `_paint_link_underline`），既不用改
        文档格式（每次 mergeCharFormat 都要重排这一段），也能精确只画指针
        压着的那一条。

        没有盘符、没有 scheme 的相对路径（`README.md`、`output/report.md`、
        `workBuddy链路实测闭环报告.md`）只有在这个项目里才成立，所以判据是
        ``artifact_root`` 下真**有**这个文件：模型交付时常把产物文件名直接写进
        正文，看着和普通词没区别，不上锚点就只能靠手抄。
        """
        resolve = self._relative_link
        spans = []
        fences = iter(code_ranges) if code_ranges is not None else None
        fence = next(fences, None) if fences is not None else None
        block = document.firstBlock()
        while block.isValid():
            style = block.blockFormat()
            fenced = (style.hasProperty(QTextFormat.Property.BlockCodeFence)
                      or style.hasProperty(QTextFormat.Property.BlockCodeLanguage))
            if fenced:
                if fences is not None:
                    pos = block.position()
                    while fence is not None and fence[1] <= pos:
                        fence = next(fences, None)
                    if fence is not None and fence[0] == pos and fence[1] > pos:
                        end_block = document.findBlock(fence[1] - 1)
                        if end_block.isValid() and (
                            end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeFence)
                            or end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage)
                        ):
                            block = end_block.next()
                            continue
                block = block.next()
                continue
            if True:
                chip = None
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid():
                        text, fmt = fragment.text(), fragment.charFormat()
                        start, stop = fragment.position(), fragment.position() + fragment.length()
                        open_chip = fmt.fontFixedPitch() and not fmt.isAnchor() and bool(text.strip())
                        if not open_chip and chip is not None:
                            spans.extend(chip_links(*chip, resolve=resolve))
                            chip = None
                        if fmt.isAnchor():
                            # 已有锚点（`[文字](地址)`、Qt 自己识别的裸网址）：只换色。
                            spans.append((start, stop-start, None))
                        elif open_chip:
                            # 一条行内芯片会被语法/强调切成好几段，先并回整条
                            # 再判断"整段是不是一条地址"。
                            if chip is None:
                                chip = [start, text]
                            else:
                                chip[1] += text
                        elif text:
                            spans.extend(_text_link_spans(start, text, resolve))
                    iterator += 1
                if chip is not None:
                    spans.extend(chip_links(*chip, resolve=resolve))
            block = block.next()
        if not spans:
            return
        color = text_brush(theme.token_color('link'))
        plain_link = QTextCharFormat()
        plain_link.setForeground(color)
        cursor = QTextCursor(document)
        for position, length, href in spans:
            cursor.setPosition(position)
            cursor.setPosition(position+length, QTextCursor.MoveMode.KeepAnchor)
            if href is None:
                cursor.mergeCharFormat(plain_link)
            else:
                link_style = QTextCharFormat()
                link_style.setAnchor(True)
                link_style.setAnchorHref(href)
                link_style.setForeground(color)
                cursor.mergeCharFormat(link_style)

    def _normalize_text_fonts(self, start, end, *, document=None, imported=False):
        """Give every imported run explicit families, including after code.

        A Markdown fragment doesn't carry its document's default font. Runs
        without a family can otherwise inherit the previous insertion format.
        Check code's requested fixed pitch rather than an installed font's
        resolved pitch, which varies with available platform fallbacks.
        """
        if document is None:
            document = self.body.document()
        ranges = []
        block = document.findBlock(start)
        while block.isValid() and block.position() <= end:
            block_style = block.blockFormat()
            # 围栏块整段都是代码，字号跟正文一致（卡片里是纯代码，缩小反而难读）；
            # 只有夹在正文里的行内芯片按 INLINE_CODE_SCALE 缩一档。
            fenced = (block_style.hasProperty(QTextFormat.Property.BlockCodeFence)
                      or block_style.hasProperty(QTextFormat.Property.BlockCodeLanguage))
            if imported and block_style.hasProperty(QTextFormat.Property.BlockCodeFence):
                # Imported fenced text uses one fixed-pitch font. Preserve the
                # paragraph marker's original format between consecutive lines.
                first = max(start, block.position())
                stop = min(end, block.position() + block.length() - 1)
                if first < stop:
                    ranges.append((first, stop, True, 400, True, False, False, False, ''))
                block = block.next()
                continue
            in_quote = bool(block_style.intProperty(QTextFormat.Property.BlockQuoteLevel))
            block_frags = []
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    fmt = fragment.charFormat()
                    families = fmt.fontFamilies() or []
                    code = fmt.fontFixedPitch() or any(
                        family.casefold() in {"consolas", "monospace", "courier", "courier new"}
                        for family in families)
                    block_frags.append((
                        fragment.position(),
                        fragment.length(),
                        fragment.text(),
                        code,
                        fmt.fontWeight(),
                        in_quote,
                        fmt.isAnchor(),
                        fmt.hasProperty(QTextFormat.Property.ForegroundBrush),
                        fmt.foreground().color().name().lower(),
                    ))
                iterator += 1
            frag_flags = [(txt, is_code) for _, _, txt, is_code, *_ in block_frags]
            block_text = block.text()
            for idx, (f_pos, f_len, f_txt, code, weight, frag_quote, is_anchor, has_fg, fg) in enumerate(block_frags):
                if (not code and weight >= 600
                        and _isolated_emphasis(
                            f_txt, block_text, between_code=_is_between_code_fragments(frag_flags, idx)
                        )):
                    weight = 400
                ranges.append((max(start, f_pos), min(end, f_pos + f_len), code, weight, fenced,
                               frag_quote, is_anchor, has_fg, fg))
            block = block.next()
        inline_size = max(1, round(self.font_size * typography.INLINE_CODE_SCALE))
        family = self.font_family
        neutral_inks = {
            typography.LIGHT_INK, typography.DARK_INK,
            typography.LIGHT_STRONG_INK, typography.DARK_STRONG_INK,
        }
        strong_ink = theme.color(typography.STRONG_INK)
        strong_ink_hex = strong_ink.name().lower()
        strong_ranges: list[tuple[int, int]] = []
        merged: list[tuple[int, int, QTextCharFormat]] = []
        for begin, finish, code, weight, fenced, frag_quote, is_anchor, has_fg, fg in ranges:
            if finish <= begin:
                continue
            inline_code = code and not fenced
            size = inline_size if inline_code else self.font_size
            preserve_bold = not code and weight >= 600
            if (preserve_bold and not frag_quote and not is_anchor and getattr(self, "role", None) != "user"
                    and (not has_fg or (fg in neutral_inks and fg != strong_ink_hex))):
                if strong_ranges and strong_ranges[-1][1] == begin:
                    strong_ranges[-1] = (strong_ranges[-1][0], finish)
                else:
                    strong_ranges.append((begin, finish))
            style = _normalized_char_format(size, code, preserve_bold, inline_code, family, body_size=self.font_size)
            if merged and merged[-1][1] == begin and merged[-1][2] is style:
                prev_b, _, prev_s = merged[-1]
                merged[-1] = (prev_b, finish, prev_s)
            else:
                merged.append((begin, finish, style))
        if not merged:
            return
        cursor = QTextCursor(document)
        for begin, finish, style in merged:
            cursor.setPosition(begin)
            cursor.setPosition(finish, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(style)
        if strong_ranges:
            strong_style = QTextCharFormat()
            strong_style.setForeground(text_brush(strong_ink))
            for begin, finish in strong_ranges:
                cursor.setPosition(begin)
                cursor.setPosition(finish, QTextCursor.MoveMode.KeepAnchor)
                cursor.mergeCharFormat(strong_style)

    def _apply_inline_code_margins(self, document, start, end, *, code_ranges=None):
        """Reserve real horizontal layout room around inline code pills next to tight neighbors.

        Without layout advance before tight punctuation/CJK (e.g. ``beta``、``dense``、``gamma``三个),
        Qt places ``、`` or ``三`` within ~1px of the last code glyph, forcing pill clamping to crush
        the right padding while the left side keeps full padding. Applying ``AbsoluteSpacing`` only
        on the boundary glyph adds exact physical breathing room without mutating document text.
        """
        from codepulse.desktop.chat.desktop_chat_widgets import ChatTextBrowser

        if document is None or end <= start:
            return
        block = document.findBlock(start)
        fences = iter(code_ranges) if code_ranges is not None else None
        fence = next(fences, None) if fences is not None else None
        default_font = document.defaultFont()
        cursor = QTextCursor(document)
        spacing_edits: list[tuple[int, float]] = []
        clearance = 1.8
        metrics_cache: dict[str, QFontMetricsF] = {}

        def _clean_metrics(font: QFont) -> QFontMetricsF:
            key = font.key()
            hit = metrics_cache.get(key)
            if hit is None:
                clean = QFont(font)
                clean.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0)
                hit = QFontMetricsF(clean)
                metrics_cache[key] = hit
            return hit

        while block.isValid() and block.position() <= end:
            bfmt = block.blockFormat()
            if (bfmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                    or bfmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)):
                if fences is not None:
                    pos = block.position()
                    while fence is not None and fence[1] <= pos:
                        fence = next(fences, None)
                    if fence is not None and fence[0] == pos and fence[1] > pos:
                        end_block = document.findBlock(fence[1] - 1)
                        if end_block.isValid() and (
                            end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeFence)
                            or end_block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage)
                        ):
                            block = end_block.next()
                            continue
                block = block.next()
                continue
            block_text = block.text()
            if not block_text:
                block = block.next()
                continue
            block_pos = block.position()
            block_len = len(block_text)
            spans: list[tuple[int, int, QFont]] = []
            char_fonts: list[tuple[int, int, QFont]] = []
            iterator = block.begin()
            while not iterator.atEnd():
                frag = iterator.fragment()
                if frag.isValid() and frag.length():
                    fpos = frag.position() - block_pos
                    fend = min(block_len, fpos + frag.length())
                    if fend > fpos:
                        ffmt = frag.charFormat()
                        ffont = ffmt.font().resolve(default_font)
                        char_fonts.append((fpos, fend, ffont))
                        if ffmt.fontFixedPitch():
                            if spans and spans[-1][1] == fpos:
                                spans[-1] = (spans[-1][0], fend, spans[-1][2])
                            else:
                                spans.append((fpos, fend, ffont))
                iterator += 1
            if not spans or (len(spans) == 1 and spans[0][0] == 0 and spans[0][1] == block_len):
                block = block.next()
                continue
            cursor.setPosition(block_pos)
            in_table = cursor.currentTable() is not None
            if not in_table and len(spans) >= typography.INLINE_CODE_DENSE_COUNT:
                # Dense inline code uses ink only, so it needs no pill padding.
                block = block.next()
                continue
            pad_x = (ChatTextBrowser.INLINE_PILL_TABLE_PAD[0] if in_table
                     else ChatTextBrowser.INLINE_PILL_PROSE_PAD[0])
            needed = pad_x + clearance
            code_indices = {idx for b, e, _ in spans for idx in range(b, e)}

            def _font_at(offset: int) -> QFont:
                for s0, s1, f in char_fonts:
                    if s0 <= offset < s1:
                        return f
                return default_font

            for b, e, code_font in spans:
                cm = _clean_metrics(code_font)
                # Right boundary: give real advance after the last glyph of the code span
                # when immediately followed by a non-whitespace neighbor.
                if e < block_len:
                    next_ch = block_text[e]
                    if not next_ch.isspace():
                        last_ch = block_text[e - 1]
                        nm = _clean_metrics(_font_at(e))
                        code_rsb = cm.horizontalAdvance(last_ch) - cm.tightBoundingRect(last_ch).right()
                        next_lsb = nm.tightBoundingRect(next_ch).left()
                        extra_r = needed - (code_rsb + next_lsb)
                        if extra_r > 0.25:
                            spacing_edits.append((block_pos + e - 1, extra_r))
                # Left boundary: give real advance after the immediately preceding
                # non-whitespace, non-code glyph so the pill's left cap stays symmetric.
                if b > 0 and (b - 1) not in code_indices:
                    prev_ch = block_text[b - 1]
                    if not prev_ch.isspace():
                        first_ch = block_text[b]
                        pm = _clean_metrics(_font_at(b - 1))
                        prev_rsb = pm.horizontalAdvance(prev_ch) - pm.tightBoundingRect(prev_ch).right()
                        code_lsb = cm.tightBoundingRect(first_ch).left()
                        extra_l = needed - (prev_rsb + code_lsb)
                        if extra_l > 0.25:
                            spacing_edits.append((block_pos + b - 1, extra_l))
            block = block.next()
        if not spacing_edits:
            return
        # If the same boundary char sits between two spans, keep the larger spacing.
        by_pos: dict[int, float] = {}
        for pos, spacing in spacing_edits:
            if spacing > by_pos.get(pos, 0.0):
                by_pos[pos] = spacing
        for pos, spacing in by_pos.items():
            fmt = QTextCharFormat()
            fmt.setFontLetterSpacingType(QFont.SpacingType.AbsoluteSpacing)
            fmt.setFontLetterSpacing(spacing)
            cursor.setPosition(pos)
            cursor.setPosition(pos + 1, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(fmt)

    def _record_native_card(self):
        """Record the literal range just inserted, without scanning its fragments."""
        stream = self._markdown_stream
        if (not stream.code or self._sealed_md_sources or self.role != 'assistant'
                or not self._md_text.endswith(stream.tail)):
            return False
        begin = stream.tail_position
        if begin:
            prefix = self._md_text[:-len(stream.tail)]
            if (not stream.frozen or stream.start_pos or not prefix.endswith('\n\n')
                    or '`' in prefix or '~~~' in prefix or '    ' in prefix or '\t' in prefix):
                return False
        language, body, _closed = stream.code
        first_line, _, rest = body.partition('\n')
        if not first_line.strip() or not rest.strip():
            return False
        doc = self.body.document()
        first = doc.findBlock(begin).blockFormat()
        if not first.hasProperty(QTextFormat.Property.BlockCodeLanguage):
            return False
        plain = doc.toPlainText()
        if plain != body and (not begin or not plain.endswith('\n' + body)):
            return False
        end = doc.characterCount()
        revision = doc.revision()
        ranges = [(begin, end)]
        self._code_ranges_cache[id(doc)] = (doc, revision, ranges)
        key = (doc, revision, len(self._md_text), (), tuple(ranges))
        self._framed_blocks_cache = (key, [(begin, end, language or 'text')])
        return True

    def _code_block_ranges(self, *, document=None):
        """找出围栏代码块：连续整行都是等宽字体的段落。

        行内 code span 会和正文混在同一行，只有整段等宽的连续行才可能是
        ``` 包起来的块——这正是要加卡片和复制按钮的对象。
        """
        if document is None:
            document = self.body.document()
        # 同一帧里 _style_markdown 与 _refresh_code_overlays（defer 出口）各调
        # 一次；文档没变（revision 相同）就直接复用上一次的全量扫描。
        # 缓存必须按文档分槽：流式期间正文文档与每帧新建的 scratch 文档交替
        # 调用这里，单槽会被互相顶掉，正文就又回到每帧全量扫描。
        key = id(document)
        caches = self._code_ranges_cache
        cache = caches.get(key)
        revision = document.revision()
        if cache is not None and cache[0] is document and cache[1] == revision:
            return cache[2]
        # 流式追加只影响文档末尾：已扫过的块判定不会翻转（后续格式处理只作用于
        # 已判定为代码的块，不会扩大或缩小范围），所以从上次最后一块续扫。
        total = document.characterCount()
        scans = self._code_ranges_scan
        scan = scans.get(key)
        # 只有“纯文本变长”才能续扫。换行重排、主题切字体会改变块结构，
        # 字符数却不变；这类 revision 变化必须全量重扫。
        if (scan is not None and scan[0] is document and scan[1] < total
                and 0 <= scan[2] <= total - 1):
            runs, current, start = list(scan[3]), scan[4], scan[2]
            # 上一次末尾的未闭合 run 已被追加；续扫会重新得出它，先移除旧值。
            if current is not None and runs and runs[-1][0] == current[0]:
                runs.pop()
        else:
            runs, current, start = [], None, 0
        block = document.findBlock(start)
        last_pos = start
        while block.isValid():
            last_pos = block.position()
            text = block.text()
            end = block.position() + block.length()
            if not text.strip():
                blk_fmt = block.blockFormat()
                in_fence_blank = (
                    blk_fmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    or blk_fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
                )
                # 空行在代码块内部很常见：既包括块中/块尾空行，也包括围栏第一行就是空行。
                if current:
                    if not in_fence_blank and not blk_fmt.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                        probe = block.next()
                        while probe.isValid() and not probe.text().strip():
                            probe_fmt = probe.blockFormat()
                            if probe_fmt.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                                probe = probe.next()
                                break
                            probe = probe.next()
                        if (probe.isValid() and probe.text().strip()
                                and not probe.blockFormat().headingLevel()
                                and probe.textList() is None):
                            in_fence_blank = QTextCursor(probe).currentTable() is None
                            it_p = probe.begin()
                            while in_fence_blank and not it_p.atEnd():
                                frag_p = it_p.fragment()
                                if frag_p.isValid() and frag_p.text().strip() and not frag_p.charFormat().fontFixedPitch():
                                    in_fence_blank = False
                                it_p += 1
                    if in_fence_blank:
                        current = (current[0], end)
                    else:
                        runs.append(current)
                        current = None
                elif in_fence_blank and QTextCursor(block).currentTable() is None:
                    # 围栏首行即空行：确认下方紧接同一围栏里的非空代码行后再起段，
                    # 保证与 `_fence_blocks` 的行数对齐，不丢代码卡片与复制按钮。
                    probe = block.next()
                    has_code_body = False
                    while probe.isValid():
                        pfmt = probe.blockFormat()
                        if not (pfmt.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                                or pfmt.hasProperty(QTextFormat.Property.BlockCodeFence)):
                            break
                        if probe.text().strip():
                            has_code_body = True
                            break
                        probe = probe.next()
                    if has_code_body:
                        current = (block.position(), end)
                block = block.next()
                continue
            # 标题、列表项和表格单元格都不是围栏里的代码行，哪怕整行只有一个 code span：
            # `#### \`disconnect(name)\``、`- \`backend/run.py\`` 与 `| \`pytest\` |` 不得被算进代码块。
            layout = block.blockFormat()
            code_line = not layout.headingLevel() and block.textList() is None
            # A native fenced block carries its own marker. Syntax colouring
            # can split a single line into dozens of otherwise identical runs.
            if code_line and not layout.hasProperty(QTextFormat.Property.BlockCodeLanguage):
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if (fragment.isValid() and fragment.text().strip()
                            and not fragment.charFormat().fontFixedPitch()):
                        code_line = False
                        break
                    iterator += 1
            if code_line and (
                layout.boolProperty(TABLE_CELL_BLOCK)
                or QTextCursor(block).currentTable() is not None
            ):
                code_line = False
            if code_line:
                if current and current[1] == block.position():
                    current = (current[0], end)
                else:
                    if current:
                        runs.append(current)
                    current = (block.position(), end)
            elif current:
                runs.append(current)
                current = None
            block = block.next()
        pending = None
        if current:
            runs.append(current)
            # 下次从最后一块重新判定；用该块起点接上当前 run 的右边界。
            pending = (current[0], last_pos)
        # 记录块级续扫点：下次只重扫最后一块，而不是整个未闭合 run。
        if len(scans) > 4:
            scans.clear()
        scans[key] = (document, total, last_pos, runs, pending)
        if len(caches) > 4:
            caches.clear()
        caches[key] = (document, revision, runs)
        return runs

    def _scan_fence_state(self):
        """增量扫描 `_md_text` 的围栏代码块，返回 `(closed_blocks, open_block)`。

        流式期间每帧都会连续问 `include_open=True` 和 `include_open=False`（见
        `_framed_code_blocks`），早前单槽缓存互相踢出导致每帧重扫全文两遍。
        同时 `_md_text` 在流式期只向尾部追加：把最后一个换行符之前的完整行状态
        记下来，下次只扫新增的完整行，把 O(n²) 的全文 `splitlines + fullmatch`
        降成 O(增量)。
        """
        sealed_sources = self._sealed_md_sources
        sealed_key = tuple(len(source) for source in sealed_sources)
        sealed_cache = getattr(self, "_sealed_fence_cache", None)
        if sealed_cache is None or sealed_cache[0] != sealed_key:
            sealed_blocks = []
            for source in sealed_sources:
                sealed_blocks.extend(fence_blocks(source, include_open=False))
            sealed_cache = self._sealed_fence_cache = (sealed_key, sealed_blocks)
        sealed_blocks = sealed_cache[1]

        text = self._md_text
        if not text:
            return sealed_blocks, None
        memo = getattr(self, "_live_fence_memo", None)
        if memo is not None and memo[0] == text:
            return sealed_blocks + memo[1], memo[2]

        scan = getattr(self, "_live_fence_scan", None)
        if scan is not None and text.startswith(scan[0]):
            prev_cut = len(scan[0])
            closed = list(scan[1])
            body = None if scan[2] is None else list(scan[2])
            marker, language, indent = scan[3], scan[4], scan[5]
        else:
            prev_cut = 0
            closed, body, marker, language, indent = [], None, None, '', 0

        last_nl = text.rfind("\n")
        new_cut = last_nl + 1 if last_nl >= 0 else 0
        if new_cut > prev_cut:
            for line in text[prev_cut:new_cut].splitlines():
                if body is None:
                    opened = _match_fence_opener_indent(line)
                    if opened is not None:
                        marker, language, indent = opened
                        body = []
                elif _fence_closer(marker[0], len(marker)).fullmatch(line):
                    closed.append((language, body))
                    body, marker, language, indent = None, None, '', 0
                else:
                    body.append(_strip_fence_indent(line, indent))
            self._live_fence_scan = (
                text[:new_cut],
                tuple(closed),
                None if body is None else tuple(body),
                marker,
                language,
                indent,
            )

        # 未以换行结束的最后一行单独试探，不污染已冻结的 `new_cut` 状态。
        tail_closed = closed
        open_block = None
        if new_cut < len(text):
            tail_line = text[new_cut:]
            if body is None:
                opened = _match_fence_opener_indent(tail_line)
                if opened is not None:
                    open_block = (opened[1], [])
            elif _fence_closer(marker[0], len(marker)).fullmatch(tail_line):
                tail_closed = [*closed, (language, body)]
            else:
                open_block = (language, [*body, _strip_fence_indent(tail_line, indent)])
        elif body is not None:
            open_block = (language, body)

        self._live_fence_memo = (text, tail_closed, open_block)
        return sealed_blocks + tail_closed, open_block

    def _fence_blocks(self, *, include_open=False):
        """从 markdown 源里取出 ``` 围栏的 (语言, 内容行)，按出现顺序返回。"""
        closed, open_block = self._scan_fence_state()
        if include_open and open_block is not None:
            return [*closed, open_block]
        return closed

    def _fence_contents(self, *, include_open=False):
        """从 markdown 源里取出 ``` 围栏的内容行，按出现顺序返回。

        只有闭合的围栏才算：尾部未闭合的（流式进行中）不返回。
        """
        return [lines for _language, lines in self._fence_blocks(include_open=include_open)]

    def _framed_code_blocks(self, ranges=None):
        """围栏块 → (起点, 终点, 语言)，只给多行围栏配卡片。

        单行围栏（`manager.tools_of("server_name")` 这种一句示例）如果也配
        整块卡片和复制图标，一篇讲解下来就是十几个空荡荡的框。它按行内
        代码渲染成一枚芯片即可，复制整条消息本来就够用。
        """
        document = self.body.document()
        if ranges is None:
            ranges = self._code_block_ranges()
        cache_key = (document, document.revision(), len(self._md_text),
                     tuple(len(source) for source in self._sealed_md_sources),
                     tuple(ranges))
        cached = getattr(self, "_framed_blocks_cache", None)
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        blocks = self._fence_blocks(include_open=True)
        closed_count = len(self._fence_blocks(include_open=False))
        sealed_lens = tuple(len(source) for source in self._sealed_md_sources)
        ranges_tuple = tuple(ranges)
        prefix = getattr(self, "_framed_prefix_cache", None)
        framed = []
        used = [False] * len(blocks)
        cursor = 0
        start_index = 0
        if (prefix is not None and prefix[0] is document and prefix[1] == sealed_lens
                and len(ranges_tuple) >= len(prefix[2])
                and ranges_tuple[:len(prefix[2])] == prefix[2]
                and prefix[5] <= closed_count):
            framed = list(prefix[3])
            for idx in prefix[4]:
                if idx < len(used):
                    used[idx] = True
            cursor = prefix[5]
            start_index = len(prefix[2])
        stream = getattr(self, "_markdown_stream", None)
        frozen_end = stream.end if stream is not None else 0
        frozen_len = start_index
        frozen_cursor = cursor
        frozen_used = set(prefix[4]) if start_index else set()
        for index in range(start_index, len(ranges_tuple)):
            begin, finish = ranges_tuple[index]
            lines = []
            block = document.findBlock(begin)
            while block.isValid() and block.position() < finish:
                lines.append(block.text().rstrip())
                block = block.next()
            match = self._match_fence(blocks, used, lines, cursor)
            if match is None and cursor:
                # 代码范围也可能不是围栏（整段行内代码），顺序不同步时退回全查。
                match = self._match_fence(blocks, used, lines, 0)
            if match is None:
                continue
            used[match] = True
            cursor = max(cursor, match + 1)
            framed.append((begin, finish, blocks[match][0] or 'text'))
            if stream is not None and finish <= frozen_end and match < closed_count:
                frozen_len = index + 1
                frozen_cursor = cursor
                frozen_used.add(match)
        if stream is not None and frozen_len:
            self._framed_prefix_cache = (
                document, sealed_lens, ranges_tuple[:frozen_len],
                tuple(framed[:len(frozen_used)]) if len(framed) == len(frozen_used) else tuple(
                    item for item in framed if item[1] <= frozen_end
                ),
                frozenset(frozen_used), frozen_cursor,
            )
        self._framed_blocks_cache = (cache_key, framed)
        return framed

    @staticmethod
    def _match_fence(blocks, used, lines, start):
        """Return the first unused multi-line fence matching ``lines``, or None."""
        for index in range(start, len(blocks)):
            if used[index]:
                continue
            language, content = blocks[index]
            if len([line for line in content if line.strip()]) <= 1:
                continue
            # 行数不等必然不匹配，先挡掉再建比较列表；Qt Markdown 导入器会丢掉
            # 围栏开头的纯空行，首行空时同时允许按去前导空行对齐。
            if len(content) == len(lines) and [line.rstrip() for line in content] == lines:
                return index
            first_non_empty = 0
            while first_non_empty < len(content) and not content[first_non_empty].strip():
                first_non_empty += 1
            if first_non_empty:
                trimmed = content[first_non_empty:]
                if len(trimmed) == len(lines) and [line.rstrip() for line in trimmed] == lines:
                    return index
        return None

    def _framed_ranges(self, ranges=None):
        """Only genuine multi-line fences get a card, from their first line onward.

        Inline code occupying a whole paragraph remains an inline annotation.
        Keeping short and pending fences framed prevents height jumps at EOF.
        """
        return [(begin, finish) for begin, finish, _language in self._framed_code_blocks(ranges)]

    def _pad_stream_card(self, begin, cursor):
        # The newly inserted paragraphs share the unpadded body format.
        # Only the two outside edges need special margins.
        head = QTextCursor(self.body.document().findBlock(begin))
        top = QTextBlockFormat()
        top.setRightMargin(48)
        top.setTopMargin(CODE_VERTICAL_PADDING)
        head.mergeBlockFormat(top)
        bottom = QTextBlockFormat()
        bottom.setBottomMargin(CODE_VERTICAL_PADDING)
        cursor.mergeBlockFormat(bottom)

    def _wrap_code_blocks(self, ranges):
        """代码块留出卡片内边距；圆角底色由 ChatTextBrowser.paintEvent 绘制。

        markdown 导入的代码块带 nonBreakableLines（<pre> 语义），长行不会折、
        直接被右边界裁掉——这里显式关掉，让它按正文宽度折行。

        流式期间每帧都带着全部围栏块走到这里。早年逐行 merge 让文档每行重排
        一次（图书馆会话 652 行 ≈ 344ms），改成整段 merge 后仍有残留：每帧对
        从未变化的块重复 merge，文档每帧都标脏重排，逐帧耗时随正文长度线性
        上涨（基准实测 45KB 回答 1.7ms → 23ms）。现在逐块比对期望格式，只回写
        真正变化的块——冻结区一旦排好就不再动，尾部增长只碰它自己。

        已排好的块连比对也不必重做：块边距只由本函数写入，而流式重写只会丢掉
        文档末尾那一段，围栏块首段与末段的边距足够区分“已处理”与“刚重建”。
        于是每帧只探测两个段落，而不是逐块遍历（140 块的回答实测逐帧全量比对
        仍要 1.7ms）。
        """
        document = self.body.document()
        for begin, finish in ranges:
            if self._range_has_card_padding(document, begin, finish):
                continue
            # Merge the common margins in one edit, without rewriting the
            # language, alignment, list or quote properties of each block.
            first = document.findBlock(begin)
            last = document.findBlock(finish - 1)
            if first.isValid() and last.isValid() and last.blockNumber() - first.blockNumber() >= 64:
                span = QTextCursor(first)
                span.setPosition(last.position(), QTextCursor.MoveMode.KeepAnchor)
                common = QTextBlockFormat()
                common.setLeftMargin(14)
                common.setRightMargin(14)
                common.setTextIndent(0)
                common.setTopMargin(0)
                common.setBottomMargin(0)
                common.setNonBreakableLines(False)
                span.mergeBlockFormat(common)
                self._pad_stream_card(begin, QTextCursor(last))
                code_fmt = None
                probe = first
                while probe.isValid() and probe.position() < finish:
                    if probe.length() == 1 and not probe.charFormat().fontFixedPitch():
                        if code_fmt is None:
                            code_fmt = self._plain_stream_format(code=True)
                        QTextCursor(probe).mergeBlockCharFormat(code_fmt)
                    probe = probe.next()
                continue
            blocks = []
            probe = document.findBlock(begin)
            while probe.isValid() and probe.position() < finish:
                blocks.append(probe)
                probe = probe.next()
            if not blocks:
                continue
            last = len(blocks) - 1
            for index, block in enumerate(blocks):
                # Qt imports empty fenced lines without a font run. Give the
                # empty paragraph the same metrics it had while streaming.
                if not block.text() and not block.charFormat().fontFixedPitch():
                    QTextCursor(block).mergeBlockCharFormat(self._plain_stream_format(code=True))
                layout = block.blockFormat()
                layout.setLeftMargin(14)
                layout.setTextIndent(0)
                # Reserve the copy action beside the first paragraph instead
                # of adding an otherwise empty toolbar above the content.
                layout.setRightMargin(48 if index == 0 else 14)
                layout.setTopMargin(CODE_VERTICAL_PADDING if index == 0 else 0)
                layout.setBottomMargin(CODE_VERTICAL_PADDING if index == last else 0)
                layout.setNonBreakableLines(False)
                current = block.blockFormat()
                if (round(current.leftMargin()) != round(layout.leftMargin())
                        or round(current.textIndent()) != 0
                        or round(current.rightMargin()) != round(layout.rightMargin())
                        or round(current.topMargin()) != round(layout.topMargin())
                        or round(current.bottomMargin()) != round(layout.bottomMargin())
                        or bool(current.nonBreakableLines())):
                    QTextCursor(block).mergeBlockFormat(layout)

    @staticmethod
    def _range_has_card_padding(document, begin, finish) -> bool:
        """这个围栏块是否已排好卡片内边距。

        只探测首段与末段：重写总是从某个位置一直重到文档末尾，围栏块要么整体
        重建、要么只剩尾部几段被重建，两种都会让末段回到 markdown 的默认边距。
        “待输入”的围栏直接插入时也只带 14/14 边距，首段的 48 能把它区分出来。
        """
        first = document.findBlock(begin)
        if not first.isValid():
            return False
        head = first.blockFormat()
        if (round(head.leftMargin()) != 14 or round(head.textIndent()) != 0
                or round(head.rightMargin()) != 48
                or round(head.topMargin()) != CODE_VERTICAL_PADDING
                or head.nonBreakableLines()):
            return False
        if finish <= begin:
            return round(head.bottomMargin()) == CODE_VERTICAL_PADDING
        tail = document.findBlock(finish - 1)
        if not tail.isValid():
            return False
        if first.position() == tail.position():
            return round(head.bottomMargin()) == CODE_VERTICAL_PADDING
        if round(head.bottomMargin()) != 0:
            return False
        # Closed blocks can end with a blank line inside the fence. Once
        # _wrap_code_blocks marks empty blocks fixed-pitch and sets margins,
        # keep skipping the whole block on subsequent streaming frames.
        if not tail.text() and not tail.charFormat().fontFixedPitch():
            return False
        end = tail.blockFormat()
        return (round(end.leftMargin()) == 14 and round(end.rightMargin()) == 14
                and round(end.topMargin()) == 0
                and round(end.bottomMargin()) == CODE_VERTICAL_PADDING
                and round(end.textIndent()) == 0
                and not end.nonBreakableLines())

    @staticmethod
    def _code_lines(document, begin, finish, literal):
        if literal is not None:
            for line in literal.split('\n'):
                yield begin, line
                begin += len(line) + 1
            return
        block = document.findBlock(begin)
        while block.isValid() and block.position() < finish:
            yield block.position(), block.text()
            block = block.next()

    def _highlight_code_blocks(self, ranges, *, document=None, literal=None):
        """轻量语法高亮：关键字/类型/方法/数字/字符串/键/注释，按块逐行上色。"""
        if not ranges:
            return
        if document is None:
            document = self.body.document()
        # 每次绘制都重新取色：主题可能在两次渲染之间被切换过。
        # Fresh literal text uses one known font. Keep the same grayscale
        # ink brush for gaps and preserve mixed rich-text styles elsewhere.
        base = self._plain_stream_format(code=True) if literal is not None else QTextCharFormat()
        formats = {}
        for kind in ("comment", "key", "string", "number", "keyword", "method", "type"):
            fmt = QTextCharFormat(base)
            fmt.setForeground(text_brush(theme.token_color("code_" + kind)))
            formats[kind] = fmt
        cursor = QTextCursor(document)
        keep = QTextCursor.MoveMode.KeepAnchor
        apply_format = cursor.setCharFormat if literal is not None else cursor.mergeCharFormat
        set_position = cursor.setPosition
        finditer = CODE_TOKEN_RE.finditer
        key_match = _KEY_SUFFIX.match
        call_match = _CALL_SUFFIX.match
        keywords = CODE_KEYWORDS
        digit_shape = _DIGIT_SHAPE
        fmt_comment = formats["comment"]
        fmt_key = formats["key"]
        fmt_string = formats["string"]
        fmt_number = formats["number"]
        fmt_keyword = formats["keyword"]
        fmt_method = formats["method"]
        fmt_type = formats["type"]
        if literal is None:
            ink = QTextCharFormat()
            ink.setForeground(text_brush(theme.token_color("code_ink")))
        for begin, finish in ranges:
            if literal is None:
                set_position(begin)
                set_position(finish-1, keep)
                cursor.mergeCharFormat(ink)
            previous_shape = None
            previous_length = 0
            spans = []
            for offset, text in self._code_lines(document, begin, finish, literal):
                # Generated rows often differ only in numeric values. ASCII
                # digit substitutions preserve token boundaries, suffixes and
                # keyword membership. Keep offsets for just the preceding line
                # in this block, never document text or styles across frames.
                shape = None
                text_len = len(text)
                repeated_width = text_len == previous_length
                previous_length = text_len
                if repeated_width and 0 < text_len <= 512 and text.isascii():
                    shape = text.encode('ascii').translate(digit_shape)
                    if shape == previous_shape:
                        for start, end, style in spans:
                            set_position(offset + start)
                            set_position(offset + end, keep)
                            apply_format(style)
                        continue
                previous_shape = shape
                spans.clear()
                for match in finditer(text):
                    kind = match.lastgroup
                    style = None
                    if kind == "comment":
                        style = fmt_comment
                    elif kind == "string":
                        # A quoted token followed by ':' is a JSON / dict key;
                        # keep values green and keys rose, as in the reference.
                        # Check just the suffix delimiter. Copying the entire
                        # remainder for every token is quadratic on long lines.
                        m_end = match.end()
                        if m_end < text_len:
                            nxt = text[m_end]
                            is_key = nxt == ':' or (nxt.isspace() and key_match(text, m_end))
                        else:
                            is_key = False
                        style = fmt_key if is_key else fmt_string
                    elif kind == "number":
                        style = fmt_number
                    else:
                        word = match.group("word")
                        if word in keywords:
                            style = fmt_keyword
                        else:
                            m_end = match.end()
                            if m_end < text_len:
                                nxt = text[m_end]
                                is_call = nxt == '(' or (nxt.isspace() and call_match(text, m_end))
                            else:
                                is_call = False
                            if is_call:
                                style = fmt_method
                            elif word[0].isupper():
                                style = fmt_type
                    if style is None:
                        continue
                    start, end = match.span()
                    if shape is not None:
                        spans.append((start, end, style))
                    set_position(offset + start)
                    set_position(offset + end, keep)
                    apply_format(style)

    def _apply_code_reveal(self, *, focused_button=None, unfocused_button=None):
        """Show a card's copy icon only while that card is hovered or focused."""
        for index, button in enumerate(self._code_buttons):
            if button is unfocused_button:
                focused = False
            elif button is focused_button:
                focused = True
            else:
                focused = button.hasFocus()
            button.set_revealed(index == self._hovered_code or focused)

    def _set_hovered_code(self, index):
        if self._hovered_code == index:
            return
        self._hovered_code = index
        self._apply_code_reveal()

    def _sync_code_hover(self, point):
        hovered = -1
        for index, card in enumerate(self.body._code_cards):
            if card.contains(QPointF(point)):
                hovered = index
                break
        self._set_hovered_code(hovered)

    def _sync_code_hover_from_cursor(self):
        body = getattr(self, "_body", None)
        if body is None:
            return
        self._sync_code_hover(body.viewport().mapFromGlobal(QCursor.pos()))

    def eventFilter(self, obj, event):
        body = getattr(self, "_body", None)
        if body is None:
            return super().eventFilter(obj, event)
        if obj is body.viewport():
            if event.type() == QEvent.Type.MouseMove:
                self._sync_code_hover(event.position().toPoint())
            elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
                self._set_hovered_code(-1)
        elif obj in self._code_buttons and event.type() in (
            QEvent.Type.Enter, QEvent.Type.Leave,
            QEvent.Type.FocusIn, QEvent.Type.FocusOut,
        ):
            self._sync_code_hover_from_cursor()
            self._apply_code_reveal(
                focused_button=obj if event.type() == QEvent.Type.FocusIn else None,
                unfocused_button=obj if event.type() == QEvent.Type.FocusOut else None,
            )
        return super().eventFilter(obj, event)

    def _pad_code_first_message(self):
        """Keep fence padding inside the document at either message edge.

        Qt ignores a first block's top margin at document start, so a code-only
        reply would otherwise paint its card above the viewport. Set the root
        frame's top margin instead; it only shifts vertically, leaving the
        code's left/right padding intact.
        """
        document = self.body.document()
        pad_key = (document.revision(), self._generating, self._code_bottom_inset)
        if getattr(self, "_pad_code_key", None) == pad_key:
            return
        self._pad_code_key = pad_key
        first = document.firstBlock()
        starts_with_code = (
            first.isValid()
            and bool(first.text().strip())
            and not first.blockFormat().headingLevel()
        )
        if starts_with_code:
            iterator = first.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if (fragment.isValid() and fragment.text().strip()
                        and not fragment.charFormat().fontFixedPitch()):
                    starts_with_code = False
                    break
                iterator += 1
        frame = document.rootFrame()
        fmt = frame.frameFormat()
        wanted = CODE_VERTICAL_PADDING if starts_with_code else 0
        # Qt 也会丢掉末段的底边距，没有根内边距时卡片圆角会被浏览器裁掉。
        # 但流式期间正文末尾在“代码/正文”之间反复切换，而根框架格式一变 Qt 就要
        # 重排整个文档：140 个代码块的回答实测每次 23 毫秒，每穿过一次围栏边界就
        # 抖一下。生成中一旦留出内边距就保持住，收尾时再按最终内容精确决定，
        # 整条回答最多两次。
        if self._generating:
            last = document.lastBlock().blockFormat()
            bottom = (
                CODE_VERTICAL_PADDING
                if (self._code_bottom_inset
                    or last.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                    or last.hasProperty(QTextFormat.Property.BlockCodeFence))
                else 0
            )
        else:
            last = document.lastBlock().blockFormat()
            bottom = (CODE_VERTICAL_PADDING if (last.hasProperty(QTextFormat.Property.BlockCodeLanguage)
                                              or last.hasProperty(QTextFormat.Property.BlockCodeFence)) else 0)
        self._code_bottom_inset = bool(bottom)
        if round(fmt.topMargin()) != wanted or round(fmt.bottomMargin()) != bottom:
            fmt.setTopMargin(wanted)
            fmt.setBottomMargin(bottom)
            frame.setFrameFormat(fmt)

    def _refresh_code_overlays(self, *_):
        """维护每个代码块右上角的复制图标与卡片几何。"""
        if self._defer_depth or getattr(self, "_in_md_append", False):
            self._overlays_dirty = True
            return
        self._pad_code_first_message()
        key = (self.body.document().revision(), self.body.viewport().size(), self._md_pending,
               self.font_size, theme.is_dark(),
               tuple(button.copied for button in self._code_buttons))
        if getattr(self, '_overlay_key', None) == key:
            return
        self._overlay_key = key
        if ('`' not in self._md_text and '~~~' not in self._md_text
                and not self._sealed_md_sources and not self._code_buttons):
            self.body._code_cards = ()
            self.body._inline_codes = ()
            return
        blocks = self._framed_code_blocks(self._code_block_ranges())
        ranges = [(begin, finish) for begin, finish, _language in blocks]
        viewport = self.body.viewport()
        pending_position = self._markdown_stream.tail_position if self._markdown_stream else 0
        while len(self._code_buttons) < len(ranges):
            button = _copy_action(viewport)
            button.title = "复制代码"
            button.setToolTip("复制代码")
            button.setAccessibleName("复制代码")
            button.set_revealed(False)
            button.installEventFilter(self)
            button.clicked.connect(lambda _checked=False, b=button: self._copy_code_block(b))
            self._code_buttons.append(button)
        document = self.body.document()
        # 卡片几何只跟排版有关：视口宽度、字号、顶部内边距任一变化，行位置就
        # 不再可信，整份缓存作废。流式只在末尾追加，冻结区的行 y 不会动。
        layout_key = (viewport.width(), self.font_size, self.font_family,
                      round(document.rootFrame().frameFormat().topMargin()))
        cached = self._card_cache
        if cached is None or cached[0] is not document or cached[1] != layout_key:
            cached = self._card_cache = (document, layout_key, {})
        geometry = cached[2]
        cards = []
        pending_card = None
        for index, button in enumerate(self._code_buttons):
            if index >= len(blocks):
                button.hide()
                continue
            begin, finish, _language = blocks[index]
            pending = self._md_pending and begin >= pending_position
            button.setEnabled(not pending)
            # 整块 selectedText() 是每帧的大头：未闭合块（pending）按钮隐藏不可点，
            # 没必要每来一个 token 就拷贝整块文本；等闭合后再按范围缓存提取一次。
            if pending:
                button._code_range = None
            elif getattr(button, "_code_range", None) != (begin, finish):
                reader = QTextCursor(document)
                reader.setPosition(begin)
                reader.setPosition(finish - 1, QTextCursor.MoveMode.KeepAnchor)
                button._code_text = reader.selectedText().replace("\u2029", "\n")
                button._code_range = (begin, finish)
            card = geometry.get((begin, finish))
            if card is None:
                first = document.findBlock(begin)
                if not first.isValid():
                    continue
                # 卡片底边按块尾（折行后的最后一行）算，末块折行时不缺高度。
                top_line = self.body.cursorRect(QTextCursor(first))
                tail = QTextCursor(document)
                tail.setPosition(finish - 1)
                bottom_line = self.body.cursorRect(tail)
                y0 = max(0, top_line.y() - CODE_VERTICAL_PADDING + 1)
                y1 = bottom_line.y() + bottom_line.height() + CODE_VERTICAL_PADDING
                width = max(1, viewport.width()-4)
                card = QRectF(2, y0, width, y1-y0)
                # 已冻结的块不会再重排，几何记下来；只给还在长的尾块每帧重算。
                if finish <= pending_position:
                    geometry[(begin, finish)] = card
            cards.append(card)
            target = (max(4, round(card.right())-button.width()-10), round(card.top())+5)
            # 每次 move 都会派发移动事件、跑一趟事件过滤器：140 块的回答
            # 每帧白走 140 次。只在落位真的变化时动它。
            if (button.x(), button.y()) != target:
                button.move(*target)
            if pending:
                pending_card = card
                button.hide()
            else:
                if not button.isVisible():
                    button.show()
                    # 新露出的按钮要压在卡片之上；已显示的每帧抬升没有意义。
                    button.raise_()
        if self._md_pending:
            pending_label = self._ensure_pending_code()
            if getattr(pending_label, "_sized_scale", None) != typography.ui_scale():
                pending_label.adjustSize()
                pending_label._sized_scale = typography.ui_scale()
            if pending_card is not None:
                pending_x = round(pending_card.right())-pending_label.width()-12
                pending_y = round(pending_card.top())+7
            else:
                anchor = QTextCursor(document)
                anchor.setPosition(pending_position)
                pending_x = max(10, viewport.width() - pending_label.width() - 14)
                pending_y = max(0, self.body.cursorRect(anchor).y() - CODE_VERTICAL_PADDING + 8)
            if (pending_label.x(), pending_label.y()) != (pending_x, pending_y):
                pending_label.move(pending_x, pending_y)
            if not pending_label.isVisible():
                pending_label.show()
                pending_label.raise_()
        elif self._pending_code is not None:
            self._pending_code.hide()
        self.body._code_cards = cards
        self._apply_code_reveal()
        # 行内代码芯片是文档字符区间，只随文档内容（revision / fenced）变；
        # 拖动改宽仅改变 viewport().size() 时直接复用，不再重扫全文段落。
        inline_key = (document, document.revision(), self._md_pending, tuple(ranges))
        cached_inline = getattr(self, "_inline_codes_cache", None)
        if cached_inline is not None and cached_inline[0] == inline_key:
            self.body._inline_codes = cached_inline[1]
            self.body.viewport().update()
            return
        # 冻结区的芯片判定不会变，只重扫活尾所在的块。逐块枚举全文档在 140 个
        # 代码块的回答里每帧要跑上万次 fragment 访问。
        checkpoint = 0
        if pending_position:
            probe = document.findBlock(pending_position)
            if probe.isValid():
                checkpoint = probe.position()
        scan = self._inline_scan
        if scan is not None and scan[0] is document and scan[1] <= checkpoint:
            start, inline = scan[1], list(scan[2])
        else:
            start, inline = 0, []
        # 卡片范围直接作为"不是行内代码"的判据：早前用文本回比围栏源，代码块
        # 多粘一行时判不出来，芯片会叠在卡片上。
        fenced = ranges
        # Fences are ordered, block-aligned, half-open ranges. Jump over the
        # entire card rather than walking every highlighted token inside it.
        fences = iter(fenced)
        fence = next(fences, None)
        block = document.findBlock(start)
        while block.isValid():
            position = block.position()
            while fence is not None and fence[1] <= position:
                fence = next(fences, None)
            if fence is not None and fence[0] <= position:
                block = document.findBlock(fence[1])
                continue
            # 语法高亮按 token 上色，会把一段行内代码切成多个相邻 fragment。
            # 逐个 fragment 画芯片会让 `manager.tools_of("x")` 变成 5 个碎块，
            # 所以同一段里首尾相接的等宽 fragment 要合回一个区间。
            span = None
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                inside = fragment.isValid() and fragment.charFormat().fontFixedPitch()
                if not inside:
                    if span:
                        inline.append(span)
                        span = None
                else:
                    begin, end = fragment.position(), fragment.position()+fragment.length()
                    if span and span[1] == begin:
                        span = (span[0], end)
                    else:
                        if span:
                            inline.append(span)
                        span = (begin, end)
                iterator += 1
            if span:
                inline.append(span)
            block = block.next()
        if checkpoint > start:
            self._inline_scan = (document, checkpoint,
                                 [span for span in inline if span[1] <= checkpoint])
        self._inline_codes_cache = (inline_key, inline)
        self.body._inline_codes = inline
        self.body.viewport().update()

    def _copy_code_block(self, button):
        text = getattr(button, "_code_text", "")
        if not text:
            return
        from codepulse.glass.editors import set_clipboard_text
        set_clipboard_text(text)
        button.confirm_copy()
