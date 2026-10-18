"""Conservative Markdown boundaries; unfinished tails are never parsed."""
from __future__ import annotations

import codecs
import re

FENCE_START = re.compile(r'^```', re.MULTILINE)  # JS equivalent: /^```/gm
FENCE = re.compile(r'^(`{3,})([^\n]*)$')


def splitStable(source: str):
    """Split at the final unmatched line-start fence; inline ``` is inert."""
    fences = list(FENCE_START.finditer(source))
    cut = fences[-1].start() if len(fences) % 2 else len(source)
    return source[:cut], source[cut:]


def fence_regions(source: str, *, include_open=False):
    regions, body, marker = [], None, None
    for line in source.splitlines():
        match = FENCE.fullmatch(line)
        if body is None:
            if match:
                body, marker = [], match.group(1)
        elif re.fullmatch(r' {0,3}'+re.escape(marker[0])+r'{'+str(len(marker))+r',}[ \t]*', line):
            regions.append(body)
            body = marker = None
        else:
            body.append(line)
    if include_open and body is not None:
        regions.append(body)
    return regions


class UTF8Stream:
    def __init__(self):
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')

    def feed(self, chunk: bytes) -> str:
        return self._decoder.decode(chunk, final=False)

    def finish(self) -> str:
        return self._decoder.decode(b'', final=True)


def fence_tail(source: str):
    """Return (language, body, closed) for a tail beginning with a fence."""
    first, sep, rest = source.partition('\n')
    match = FENCE.fullmatch(first)
    if not match:
        return None
    marker, language = match.groups()
    closer = re.compile(r'^ {0,3}'+re.escape(marker[0])+r'{'+str(len(marker))+r',}[ \t]*$')
    lines = rest.splitlines(keepends=True) if sep else []
    body = []
    for line in lines:
        if closer.fullmatch(line.rstrip('\r\n')):
            return language.strip(), ''.join(body).removesuffix('\n'), True
        body.append(line)
    return language.strip(), ''.join(body).removesuffix('\n'), False


def stable_cut(source: str, *, done=False) -> int:
    """Freeze completed paragraphs/fences, retaining the ambiguous last block.

    A list or table is kept together until the next non-list paragraph; inline
    backticks never open a fence. A closing fence without a newline stays in
    the tail until EOF so a split closing delimiter is handled consistently.
    """
    if done:
        return len(source)
    offset = cut = 0
    opened = None
    list_group = False
    blank_after_list = False
    for line in source.splitlines(keepends=True):
        raw = line.rstrip('\r\n')
        complete = line.endswith('\n')
        match = FENCE.fullmatch(raw)
        if opened:
            if re.fullmatch(r' {0,3}'+re.escape(opened[0])+r'{'+str(len(opened))+r',}[ \t]*', raw):
                if complete:
                    cut = offset+len(line)
                    opened = None
            offset += len(line)
            continue
        if match and complete:
            cut = offset
            opened = match.group(1)
            list_group = blank_after_list = False
        elif not raw.strip() and complete:
            if list_group:
                blank_after_list = True
            else:
                cut = offset+len(line)
        elif raw.strip():
            item = bool(re.match(r'^\s*(?:[-+*]|\d+[.)])\s', raw))
            if list_group and blank_after_list and not item and not raw.startswith((' ', '\t')):
                cut = offset
                list_group = False
            list_group = list_group or item or '|' in raw
            blank_after_list = False
        offset += len(line)
    return cut
