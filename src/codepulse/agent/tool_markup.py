"""Detect and strip leaked tool markup without changing code examples."""
from __future__ import annotations

import re
from collections.abc import Collection

from .reply_review import requested_literal

_FENCED_CODE_RE = re.compile(r"(```|~~~).*?\1", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_DSML_BAR = r"[|｜│¦]"
_DSML_OPEN_RE = re.compile(
    rf"<\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*(calls|function_calls|invoke|parameter)\b([^>]*)>",
    re.IGNORECASE,
)
_DSML_CLOSE_RE = re.compile(
    rf"</\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*(calls|function_calls|invoke|parameter)\s*>",
    re.IGNORECASE,
)
_DSML_CLOSED_BLOCK_RE = re.compile(
    rf"<\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*(calls|function_calls|invoke|parameter)\b[^>]*>"
    rf"[\s\S]*?"
    rf"</\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*\1\s*>",
    re.IGNORECASE,
)
_DSML_NAME_ATTR_RE = re.compile(r"""\bname\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.IGNORECASE)


def detect_leaked_tool_markup(
    text: str,
    *,
    tool_names: Collection[str] = (),
) -> str | None:
    """Detect raw DeepSeek DSML tool-call markup leaked into assistant text.

    Inspects only content outside Markdown code fences/inline code so prose or
    examples discussing DSML are not misclassified as failed tool calls.
    """
    if not text or "dsml" not in text.lower():
        return None
    cleaned = _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", text))
    if "dsml" not in cleaned.lower():
        return None
    opens = list(_DSML_OPEN_RE.finditer(cleaned))
    if not opens:
        return None
    closes = list(_DSML_CLOSE_RE.finditer(cleaned))
    open_tags = {match.group(1).lower() for match in opens}
    close_tags = {match.group(1).lower() for match in closes}
    offered = {name for name in tool_names if name}
    if open_tags & close_tags & {"calls", "function_calls"}:
        return "dsml"
    for match in opens:
        if match.group(1).lower() != "invoke":
            continue
        name_match = _DSML_NAME_ATTR_RE.search(match.group(2))
        if name_match is None:
            continue
        invoked = (name_match.group(1) or name_match.group(2) or "").strip()
        if (
            invoked in offered
            or (open_tags & {"calls", "function_calls", "parameter"})
            or "invoke" in close_tags
        ):
            return "dsml"
    return None


def strip_leaked_tool_markup(text: str, *, user_text: str = '') -> str:
    """Strip raw leaked DSML tool-call markup outside Markdown code fences and inline code.

    Intended as a last-resort sanitizer on final / no-tool wrap-up turns where
    retrying with structured tool calls is impossible. Preserves legitimate
    prose and fenced/inline code examples discussing DSML.
    """
    if not text or requested_literal(text, user_text) or detect_leaked_tool_markup(text) is None:
        return text
    protected: list[tuple[int, int]] = []
    for pat in (_FENCED_CODE_RE, _INLINE_CODE_RE):
        for match in pat.finditer(text):
            protected.append((match.start(), match.end()))
    protected.sort()

    def _pos_in_protected(pos: int) -> bool:
        for lo, hi in protected:
            if hi <= pos:
                continue
            if lo > pos:
                break
            return True
        return False

    cuts: list[tuple[int, int]] = []
    for match in _DSML_CLOSED_BLOCK_RE.finditer(text):
        # Check only whether the opening DSML tag itself is inside a code fence/inline code;
        # interior parameter payloads (e.g. Python docstrings or Markdown) often contain backticks.
        if not _pos_in_protected(match.start()):
            cuts.append((match.start(), match.end()))

    def _in_cuts(pos: int) -> bool:
        return any(lo <= pos < hi for lo, hi in cuts)

    # Keep prose after a broken wrapper. Unclosed parameter payloads remain private.
    for match in _DSML_OPEN_RE.finditer(text):
        if _in_cuts(match.start()) or _pos_in_protected(match.start()):
            continue
        if match[1].lower() == 'parameter':
            cuts.append((match.start(), len(text)))
            break
        cuts.append(match.span())

    if not cuts:
        return text
    cuts.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in cuts:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    parts: list[str] = []
    cursor = 0
    for lo, hi in merged:
        parts.append(text[cursor:lo])
        cursor = hi
    parts.append(text[cursor:])
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()
    return cleaned
