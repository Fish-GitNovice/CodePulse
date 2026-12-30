"""Resolve and annotate clickable file and URL spans in chat text."""
from __future__ import annotations

import re
import time
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QTextCharFormat, QTextCursor, QTextFormat

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import text_brush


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


def annotate_links(message_row, document, *, code_ranges=None):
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
    resolve = message_row._relative_link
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
