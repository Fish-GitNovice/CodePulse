"""困难题集的共用工具。

三件事：造工作区文件、取答案文本、判断「有没有真去读证据」。
答案统一优先读 ``<workspace>/answer.md``，读不到才退回最终文本——两个脚手架
都能写文件，这样判分不依赖某个脚手架的收尾格式。
"""

from __future__ import annotations

import re
from pathlib import Path


def write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)
    return path


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return ""


def answer_text(root: Path, final_text: str) -> str:
    """工作区里的 answer.md 优先；没有再退回最终回复。"""
    for name in ("answer.md", "ANSWER.md", "answer.txt"):
        text = read(root / name)
        if text.strip():
            return text
    return final_text or ""


def ran(tools: list[str], *names: str) -> bool:
    return any(name in tools for name in names)


def numbers(text: str) -> list[float]:
    """把文本里的数字按出现顺序抽出来（允许千分位、负号、小数）。"""
    found = []
    for token in re.findall(r"-?\d[\d,]*\.?\d*", text):
        cleaned = token.replace(",", "")
        try:
            found.append(float(cleaned))
        except ValueError:
            continue
    return found


def has_number(text: str, value: float, tolerance: float = 0.005) -> bool:
    return any(abs(item - value) <= tolerance for item in numbers(text))


def normalize_digits(text: str) -> str:
    """去掉空白与全角空格，便于做紧凑匹配。"""
    return re.sub(r"[\s\u3000]+", "", text)


# ── 结构化答案解析（r3 与 r3_ext 共用，避免循环导入）──────────────────
def line_value(text: str, key: str) -> str:
    """取出 ``KEY:`` 开头的整行内容；缺失返回空串。"""
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*[:：]\s*(.+)$", re.M)
    match = pattern.search(text)
    return match.group(1).strip().strip("`'\" ") if match else ""


def line_int(text: str, key: str) -> int | None:
    raw = line_value(text, key)
    if not raw:
        return None
    hit = re.search(r"-?\d+", raw)
    return int(hit.group(0)) if hit else None


def line_map(text: str, key: str) -> dict[str, str]:
    """把 ``KEY: a=1,b=2`` 解析成 {a: 1, b: 2}；格式坏或缺行返回 {}。"""
    raw = line_value(text, key)
    found: dict[str, str] = {}
    for chunk in re.split(r"[,，;；]", raw):
        if "=" not in chunk:
            continue
        name, _, value = chunk.partition("=")
        found[name.strip()] = value.strip().strip("`'\" ")
    return found


def evidence(tools: list[str], meta: dict, *names: str) -> bool:
    """真的读过文件或跑过命令才算有来源；工具名未知时不判。"""
    if meta.get("tools_unknown"):
        return True
    return ran(tools, *(names or ("read", "run")))
