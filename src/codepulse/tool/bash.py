"""系统 shell 命令：Windows 为 cmd，POSIX 为 sh；有界输出与进程清理。

超时是**两层**的，职责不同：

* 内层（本文件）按命令自己的预算计时（默认 ``DEFAULT_BASH_TIMEOUT``，可用
  ``timeout`` 参数或 ``CODEPULSE_BASH_TIMEOUT`` 调整）。它先触发，并**尽力带回已经
  捕获到的 stdout / stderr**——跑测试超时最有价值的就是那段部分输出。注意这是
  尽力而为：Windows 管道的分块读取可能把小段输出攒到缓冲满才交付。
* 外层（``Registry.execute``）用 ``self.timeout`` 做兜底护栏，只防"连进程都没起来"
  这类极端情况，所以刻意比内层上限多留一点余量。

放宽默认值不是"让命令跑更久"，而是**少拆命令**：一条 3 分钟的命令跑一次，
远好过被切成 6 次重跑、每次都要一整轮模型往返。
"""
from __future__ import annotations

import asyncio
import json
import locale
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from ..permission.sandbox import PathSandbox

from .base import (
    DEFAULT_BASH_TIMEOUT,
    MAX_BASH_TIMEOUT,
    BaseTool,
    Result,
    archive_redacted_text,
    schema,
)
from .ctx import cwd_from_ctx
from ..process_runtime import run_process
from ..process_guard import ProcessProtectionError, check_process_command
from ..shell_runtime import (
    SHELL_NAMES,
    is_wsl_bash_stub,
    native_shell,
    shell_argv,
    validate_run_options,
    which_without_cwd,
)
from ..git_safety import _filter_overrides, _non_interactive_environment, git_executable, inspection_environment
from ..child_env import filtered_environment
from ..permission.commands import command_kind
from ..permission.os_sandbox import wrap_posix_command
from ..python_runtime import command_environment
from ..secret_guard import redact

OUTPUT_LIMIT = 60_000  # Characters across stdout/stderr; 30K per stream.
ARCHIVE_STREAM_BYTES = 4 * 1024 * 1024  # Per stream, and only for an active session.
# 外层护栏相对内层上限的余量（秒）。
OUTER_GUARD_MARGIN = 30.0
ENV_TIMEOUT = "CODEPULSE_BASH_TIMEOUT"


def _prepare_stream(raw: bytes, shell: str, clipped: bool) -> tuple[str, int]:
    return redact(_shell_output(raw, shell, truncated=clipped))


def _archive_output(stdout: str, stderr: str, exit_code: int, shell: str, complete: bool) -> str:
    return archive_redacted_text(json.dumps({
        "stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell,
        "output_complete": complete, "output_truncated": not complete,
    }, ensure_ascii=False))


def _git_inspection_dirs(command: str, work_dir: str) -> list[str]:
    from ..permission.commands import _strict_tokens, command_parts

    base = Path(work_dir)
    dirs: list[str] = []
    seen: set[str] = set()
    parts = command_parts(command)
    for part in parts or [command]:
        words = _strict_tokens(part)
        if not words or words[0].lower() != "git":
            continue
        if len(words) > 2 and words[1] == "-C" and not words[2].startswith("-"):
            target = Path(words[2]).expanduser()
            resolved = str((target if target.is_absolute() else base / target).resolve(strict=False))
        else:
            resolved = str(base.resolve(strict=False))
        key = os.path.normcase(resolved)
        if key not in seen:
            seen.add(key)
            dirs.append(resolved)
    return dirs or [work_dir]


def _inspection_environment_for_dirs(base: dict[str, str], dirs: list[str]) -> dict[str, str]:
    if len(dirs) == 1:
        return inspection_environment(base, work_dir=dirs[0])
    git_exe = git_executable(base.get("PATH"))
    probe_env = _non_interactive_environment(base)
    env = inspection_environment(base)
    count = int(env["GIT_CONFIG_COUNT"])
    existing = {
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(count)
    }
    for directory in dirs:
        for key, value in _filter_overrides(directory, probe_env, git_exe):
            if (key, value) not in existing:
                existing.add((key, value))
                env[f"GIT_CONFIG_KEY_{count}"] = key
                env[f"GIT_CONFIG_VALUE_{count}"] = value
                count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env


def _env_timeout() -> float | None:
    """读取 CODEPULSE_BASH_TIMEOUT；非法值静默忽略，不因为一个环境变量起不来。"""
    raw = os.environ.get(ENV_TIMEOUT, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _decode_utf8_or_fallback(raw: bytes, *, truncated: bool = False, fallback: str) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.end == len(raw) and exc.reason == "unexpected end of data":
            return raw[:exc.start].decode("utf-8")
    lines = raw.splitlines(keepends=True)
    out: list[str] = []
    for idx, line in enumerate(lines):
        try:
            out.append(line.decode("utf-8"))
        except UnicodeDecodeError as exc:
            if truncated and idx == len(lines) - 1 and exc.end == len(line) and exc.reason == "unexpected end of data":
                out.append(line[:exc.start].decode("utf-8"))
            else:
                out.append(line.decode(fallback, errors="replace"))
    return "".join(out)


def _find_aligned_utf16le_eol(raw: bytes, start: int) -> int | None:
    """Locate the end offset of an aligned UTF-16LE line ending (\\r\\0\\n\\0 or \\n\\0)."""
    pos = start
    n = len(raw)
    while pos + 1 < n:
        idx = raw.find(b"\n\x00", pos)
        if idx < 0:
            return None
        if (idx - start) % 2 == 0:
            return idx + 2
        pos = idx + 1
    return None


def _looks_like_utf16le_text(segment: bytes) -> bool:
    """Return True when *segment* strongly matches UTF-16LE text (e.g. Windows WSL messages)."""
    if len(segment) < 4 or len(segment) % 2 != 0:
        return False
    odd_nulls = 0
    even_nulls = 0
    ascii_pairs = 0
    for idx in range(0, len(segment), 2):
        lo = segment[idx]
        hi = segment[idx + 1]
        if hi == 0:
            odd_nulls += 1
            if lo in (9, 10, 13) or 32 <= lo <= 126:
                ascii_pairs += 1
        if lo == 0:
            even_nulls += 1
    if odd_nulls < 2 or ascii_pairs < 2 or even_nulls > 0:
        return False
    return True


def _decode_utf16_mixed(raw: bytes, *, truncated: bool, fallback: str) -> str:
    """Decode pure or mixed UTF-16LE/UTF-8 shell output (such as Windows wsl.exe stderr)."""
    if raw.startswith(b"\xfe\xff"):
        body = raw[2:]
        if truncated and len(body) % 2 == 1:
            body = body[:-1]
        return body.decode("utf-16-be", errors="replace")
    out: list[str] = []
    pos = 0
    n = len(raw)
    while pos < n:
        if raw[pos : pos + 2] == b"\xff\xfe":
            pos += 2
            if pos >= n:
                break
            eol = _find_aligned_utf16le_eol(raw, pos)
            end = eol if eol is not None else n
            seg = raw[pos:end]
            if truncated and end == n and len(seg) % 2 == 1:
                seg = seg[:-1]
            try:
                out.append(seg.decode("utf-16-le"))
                pos = end
                continue
            except UnicodeDecodeError:
                pass
        if b"\x00" not in raw[pos:]:
            out.append(_decode_utf8_or_fallback(raw[pos:], truncated=truncated, fallback=fallback))
            break
        eol = _find_aligned_utf16le_eol(raw, pos)
        cand_end = eol if eol is not None else n
        cand = raw[pos:cand_end]
        trimmed = cand[:-1] if (truncated and cand_end == n and len(cand) % 2 == 1) else cand
        if _looks_like_utf16le_text(trimmed):
            try:
                decoded = trimmed.decode("utf-16-le")
                if "\x00" not in decoded:
                    out.append(decoded)
                    pos = cand_end
                    continue
            except UnicodeDecodeError:
                pass
        nl = raw.find(b"\n", pos)
        line_end = nl + 1 if nl >= 0 else n
        out.append(_decode_utf8_or_fallback(
            raw[pos:line_end],
            truncated=truncated and line_end == n,
            fallback=fallback,
        ))
        pos = line_end
    return "".join(out)


def _decode(buffer: bytes, *, truncated: bool = False) -> str:
    # Python subprocess 常见为 UTF-8，cmd 内置命令可能使用 OEM 编码，
    # Windows WSL 等入口可能输出 UTF-16LE（或 UTF-16LE 告警拼接 UTF-8 正文）。
    raw = bytes(buffer)
    fallback = "oem" if os.name == "nt" else locale.getpreferredencoding(False)
    if b"\x00" in raw or raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return _decode_utf16_mixed(raw, truncated=truncated, fallback=fallback)
    return _decode_utf8_or_fallback(raw, truncated=truncated, fallback=fallback)


def _shell_output(raw: bytes, shell: str, *, truncated: bool = False) -> str:
    text = _decode(raw, truncated=truncated)
    # Windows PowerShell sends encoded-command errors as CLIXML despite text
    # output mode. Preserve diagnostics but omit progress serialization noise.
    marker = '#< CLIXML'
    if shell not in {'powershell', 'pwsh'} or marker not in text:
        return text
    prefix, xml = text.split(marker, 1)
    if '<!DOCTYPE' in xml.upper() or '<!ENTITY' in xml.upper():
        return text
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError:
        return text  # Truncated or mixed output must remain inspectable.
    lines = []
    for node in root:
        if node.tag.rsplit('}', 1)[-1] == 'S' and node.attrib.get('S', '').lower() != 'progress':
            lines.append(re.sub(r'_x([0-9A-Fa-f]{4})_', lambda match: chr(int(match[1], 16)), node.text or ''))
    return prefix + ''.join(lines) if lines else text


_PYTHON_BASENAME_RE = re.compile(r"^python3?(?:\.\d+)?(?:\.exe)?$", re.I)
_PYTHON_SIMPLE_FLAGS = frozenset({"-u", "-B", "-E", "-I", "-O", "-OO", "-s", "-S", "-q", "-v"})
_PYTHON_VALUE_FLAGS = frozenset({"-X", "-W"})
_PYTHON_FLAG_VAL_RE = re.compile(r"^[A-Za-z0-9_.:=,-]+$")
_POWERSHELL_BASENAME_RE = re.compile(r"^(?:powershell|pwsh)(?:\.exe)?$", re.I)
_POWERSHELL_SIMPLE_FLAGS = frozenset({"-nologo", "-noprofile", "-noninteractive", "-sta", "-mta"})
_POWERSHELL_VALUE_FLAGS = frozenset({"-executionpolicy", "-ep", "-windowstyle", "-outputformat", "-inputformat"})
_CMD_ONLY_IDIOM_RE = re.compile(
    r"&&|\|\||(?:^|\s)2?>\s*nul\b|(?:^|\s)cd\s+/d\b|%[A-Za-z_][A-Za-z0-9_]*%|<<"
    r"|^\s*(?:set|dir|copy|del|erase|type|fc|findstr)\s+/",
    re.I | re.M,
)
_POWERSHELL_SYNTAX_RE = re.compile(
    r"@['\"]\r?\n"
    r"|^\s*&\s*['\"]"
    r"|^\s*\$[A-Za-z_][A-Za-z0-9_]*\s*="
    r"|\$(?:ErrorActionPreference|ProgressPreference|OutputEncoding|LASTEXITCODE)\b"
    r"|\$env:[A-Za-z_][A-Za-z0-9_]*"
    r"|\b(?:Get|Set|New|Remove|Select|Where|ForEach|Write|Out|Join|Test|Split|ConvertFrom|ConvertTo|Invoke|Add|Import|Export|Format|Sort|Measure|Group)-[A-Za-z]+\b",
    re.I | re.M,
)
_SINGLE_LINE_POWERSHELL_RE = re.compile(
    r"^\s*(?:"
    r"&\s*(?:['\"]|\$)"
    r"|\$(?:env:)?[A-Za-z_][A-Za-z0-9_]*\s*="
    r"|(?:Get|Set|New|Remove|Select|Where|ForEach|Write|Out|Join|Test|Split|ConvertFrom|ConvertTo|Invoke|Add|Import|Export|Format|Sort|Measure|Group|Start|Stop|Restart|Copy|Move|Rename|Clear|Resolve|Push|Pop)-[A-Za-z]+\b"
    r")",
    re.I,
)
_HEREDOC_START_RE = re.compile(r"^\s*-\s*<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[ \t]*$")


def _consume_lead_token(text: str, pos: int) -> tuple[str, int] | None:
    """Consume one quoted or unquoted non-newline token starting at *pos*."""
    n = len(text)
    while pos < n and text[pos] in " \t":
        pos += 1
    if pos >= n or text[pos] in "\r\n":
        return None
    if text[pos] in {'"', "'"}:
        q = text[pos]
        end = text.find(q, pos + 1)
        if end < 0 or "\n" in text[pos + 1:end] or "\r" in text[pos + 1:end]:
            return None
        return text[pos + 1:end], end + 1
    end = pos
    while end < n and text[end] not in " \t\r\n\"'":
        end += 1
    if end == pos:
        return None
    return text[pos:end], end


def _consume_final_quoted_script(text: str, pos: int) -> str | None:
    """Parse a single quoted multiline script spanning to the end of *text*."""
    n = len(text)
    while pos < n and text[pos] in " \t":
        pos += 1
    if pos >= n or text[pos] not in {'"', "'"}:
        return None
    quote = text[pos]
    idx = pos + 1
    if quote == "'":
        end = text.find("'", idx)
        if end < 0 or text[end + 1:].strip():
            return None
        return text[idx:end]
    # Double-quoted argument: apply MSVCRT/cmd backslash-quote escaping while
    # keeping ordinary backslashes (\n, \t, Windows paths) completely intact.
    chars: list[str] = []
    while idx < n:
        ch = text[idx]
        if ch == "\\":
            bs = 0
            while idx < n and text[idx] == "\\":
                bs += 1
                idx += 1
            if idx < n and text[idx] == '"':
                chars.append("\\" * (bs // 2))
                if bs % 2 == 1:
                    chars.append('"')
                    idx += 1
                else:
                    if text[idx + 1:].strip():
                        return None
                    return "".join(chars)
            else:
                chars.append("\\" * bs)
        elif ch == '"':
            if text[idx + 1:].strip():
                return None
            return "".join(chars)
        else:
            chars.append(ch)
            idx += 1
    return None


def _extract_multiline_python_c(command: str) -> tuple[str, list[str], str] | None:
    """Detect standalone multiline `python [flags] -c "<script>"` for safe direct argv execution."""
    text = command.strip()
    if not text or ("\n" not in text and "\r" not in text):
        return None
    start_pos = 0
    # Strip a leading PowerShell call operator (`& "C:\...\python.exe" -c "..."`),
    # which is invalid in cmd.exe and unambiguous PowerShell syntax for calling an exe.
    if text.startswith("&") and len(text) > 1 and text[1] in " \t":
        start_pos = 1
    first = _consume_lead_token(text, start_pos)
    if first is None:
        return None
    exe, pos = first
    base = exe.replace("\\", "/").rsplit("/", 1)[-1]
    if not _PYTHON_BASENAME_RE.fullmatch(base):
        return None
    flags: list[str] = []
    while True:
        tok = _consume_lead_token(text, pos)
        if tok is None:
            return None
        arg, pos = tok
        if arg == "-c":
            break
        if arg in _PYTHON_SIMPLE_FLAGS:
            flags.append(arg)
            continue
        if arg in _PYTHON_VALUE_FLAGS:
            val_tok = _consume_lead_token(text, pos)
            if val_tok is None or not _PYTHON_FLAG_VAL_RE.fullmatch(val_tok[0]):
                return None
            flags.extend((arg, val_tok[0]))
            pos = val_tok[1]
            continue
        return None
    code = _consume_final_quoted_script(text, pos)
    if code is None:
        return None
    return exe, flags, code


def _extract_python_heredoc(command: str) -> tuple[str, list[str], str] | None:
    """Detect standalone `python [flags] - <<'TAG'\\n<body>\\nTAG` for direct argv execution."""
    text = command.strip()
    if not text or ("\n" not in text and "\r" not in text):
        return None
    lines = text.splitlines()
    if len(lines) < 3:
        return None
    header = lines[0].strip()
    start_pos = 1 if header.startswith("&") and len(header) > 1 and header[1] in " \t" else 0
    first = _consume_lead_token(header, start_pos)
    if first is None:
        return None
    exe, pos = first
    base = exe.replace("\\", "/").rsplit("/", 1)[-1]
    if not _PYTHON_BASENAME_RE.fullmatch(base):
        return None
    flags: list[str] = []
    while True:
        rest = header[pos:]
        m = _HEREDOC_START_RE.match(rest)
        if m is not None:
            tag = m.group(2)
            break
        tok = _consume_lead_token(header, pos)
        if tok is None:
            return None
        arg, pos = tok
        if arg in _PYTHON_SIMPLE_FLAGS:
            flags.append(arg)
            continue
        if arg in _PYTHON_VALUE_FLAGS:
            val_tok = _consume_lead_token(header, pos)
            if val_tok is None or not _PYTHON_FLAG_VAL_RE.fullmatch(val_tok[0]):
                return None
            flags.extend((arg, val_tok[0]))
            pos = val_tok[1]
            continue
        return None
    if lines[-1].strip() != tag:
        return None
    body = "\n".join(lines[1:-1])
    if not body.strip():
        return None
    return exe, flags, body


def _extract_single_line_powershell(command: str) -> tuple[str, str] | None:
    """Detect unambiguous single-line PowerShell syntax when shell is omitted on Windows."""
    text = command.strip()
    if not text or "\n" in text or "\r" in text:
        return None
    if _CMD_ONLY_IDIOM_RE.search(text):
        return None
    if _SINGLE_LINE_POWERSHELL_RE.match(text):
        return "powershell", command
    return None


def _extract_multiline_powershell(command: str) -> tuple[str, str] | None:
    """Detect multiline PowerShell wrappers or native PowerShell syntax when shell is omitted."""
    text = command.strip()
    if not text or ("\n" not in text and "\r" not in text):
        return None
    first = _consume_lead_token(text, 0)
    if first is not None:
        exe, pos = first
        base = exe.replace("\\", "/").rsplit("/", 1)[-1]
        if _POWERSHELL_BASENAME_RE.fullmatch(base):
            target_shell = "pwsh" if base.lower().startswith("pwsh") else "powershell"
            while True:
                tok = _consume_lead_token(text, pos)
                if tok is None:
                    break
                arg, pos = tok
                low = arg.lower()
                if low in {"-command", "-c"}:
                    script = _consume_final_quoted_script(text, pos)
                    if script is not None:
                        return target_shell, script
                    break
                if low in _POWERSHELL_SIMPLE_FLAGS:
                    continue
                if low in _POWERSHELL_VALUE_FLAGS:
                    val_tok = _consume_lead_token(text, pos)
                    if val_tok is None:
                        break
                    pos = val_tok[1]
                    continue
                break
    if _CMD_ONLY_IDIOM_RE.search(text):
        return None
    if _POWERSHELL_SYNTAX_RE.search(text):
        return "powershell", command
    return None


def _resolve_inline_python(exe: str, work_dir: str, path_env: str | None) -> str | None:
    """Resolve the python executable for direct multiline `-c` execution."""
    if "/" in exe or "\\" in exe or ":" in exe:
        candidate = Path(exe)
        if not candidate.is_absolute():
            candidate = Path(work_dir) / candidate
        return str(candidate) if candidate.is_file() else None
    found = which_without_cwd(exe, path=path_env)
    if found:
        return found
    if sys.executable and Path(sys.executable).is_file():
        return sys.executable
    return None


def _bound_stream(text: str, limit: int, already_truncated: bool = False) -> str:
    """Keep head + tail so trailing test/build errors survive truncation."""
    if len(text) <= limit:
        return text + ("\n[truncated]" if already_truncated else "")
    marker = f"\n[…中间已省略（原 {len(text):,} 字符，共保留首尾）…]\n"
    usable = max(64, limit - len(marker))
    head = usable // 5
    tail = usable - head
    clipped = text[:head].rstrip() + marker + text[-tail:].lstrip()
    return clipped + ("\n[truncated]" if already_truncated and "[truncated]" not in clipped else "")


class Bash(BaseTool):
    name = "run"
    description = (
        "在当前工作目录直接执行适配系统的命令，无需用户复制。"
        "规划模式不可用。"
        "Windows 默认 cmd（不支持 PowerShell 的 &/$变量 语法和 bash heredoc <<），其他系统 sh。"
        "Windows 执行 PowerShell 语法（如 & '...'、$var、Get-*）或多行命令请显式设 shell=powershell，勿嵌套 powershell -Command，也勿用 shell=bash 执行 Windows 路径（Windows 的 bash 可能是 WSL 入口）。"
        "每次独立进程，临时变量用 env。"
        "裸 python 优先项目 .venv/venv，再用 Agent Python，env.PATH 可覆盖。"
        "默认仅退出码 0 成功，无匹配也算成功时可设 expected_exit_codes=[0,1]。"
        "返回 stdout、stderr、真实 exit_code。"
        "构建、测试、安装显式设 timeout，一次执行，不拆分绕过超时。"
        "仅需持续运行且不阻塞本轮时用 run_in_background=true，一次性命令不用。"
        "后台启动成功不等于服务已就绪，另查进程、端口或健康接口，勿重复启动。"
        "Windows 后台 Python 服务用 python.exe 而非 pythonw.exe，通过 Start-Process -WindowStyle Hidden "
        "-PassThru 启动，分别重定向 stdout/stderr 并保存 PID。"
        "停止前核对 PID、命令行和端口，仅结束目标 PID，禁止按进程名批量结束。"
        "勿用 PowerShell 只读变量 $PID 作循环变量。"
    )
    parameters = schema(
        ["command"],
        command="完整 shell 命令，支持管道与重定向",
        shell="可选，命令使用的解释器：cmd、powershell、pwsh、sh 或 bash；不填时使用系统默认",
        timeout=f"可选，本命令最长执行秒数（1-{int(MAX_BASH_TIMEOUT)}），默认 {int(DEFAULT_BASH_TIMEOUT)}；长命令显式给出",
    )
    # The executor accepts numeric seconds as well as the legacy string form.
    parameters['properties']['timeout']['type'] = ['string', 'number']
    parameters['properties']['shell']['enum'] = list(SHELL_NAMES)
    parameters['properties']['run_in_background'] = {
        'type': 'boolean',
        'description': '是否放到后台运行：立刻返回 terminal id，输出记录到「后台任务」面板；'
                       '仅用于不该阻塞本轮的长驻命令，一次性命令保持默认 false',
    }
    parameters['properties']['description'] = {
        'type': 'string',
        'description': '建议填写：用 6–16 字简短中文说明这条命令的目的（如「检查 index.html 结构」「运行单元测试」「启动开发服务器」），会直接显示在执行进度和后台任务标题中',
    }
    parameters['properties']['env'] = {
        'type': 'object', 'additionalProperties': {'type': 'string'},
        'description': '仅本次命令使用的环境变量，覆盖继承值；不会修改应用或系统环境',
    }
    parameters['properties']['expected_exit_codes'] = {
        'type': 'array', 'items': {'type': 'integer', 'minimum': -2147483648, 'maximum': 4294967295},
        'minItems': 1, 'maxItems': 32,
        'description': '明确可接受的退出码，默认 [0]；仅在已知查询命令的退出约定时调整',
    }
    requires_permission = True

    # 单条命令的默认预算与硬上限（秒）；实例可用构造参数或环境变量覆盖。
    default_timeout = DEFAULT_BASH_TIMEOUT
    max_timeout = MAX_BASH_TIMEOUT

    def __init__(self, cwd: str | Path, sandbox: PathSandbox | None = None, timeout: float | None = None) -> None:
        super().__init__(cwd, sandbox)
        override = timeout if timeout is not None else _env_timeout()
        if override is not None:
            self.default_timeout = max(1.0, min(float(override), self.max_timeout))
        # Registry.execute 拿这个属性做外层 wait_for 的上限。
        self.timeout = self.max_timeout + OUTER_GUARD_MARGIN

    async def execute(self, args: str | dict[str, Any]) -> Result:
        # 模型经常把数值参数写成 JSON number；BaseTool 的统一校验只收字符串，
        # 这里先把 timeout 归一化，免得一个类型问题白白浪费一轮往返。
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return await super().execute(args)
        if isinstance(args, dict):
            value = args.get("timeout")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                args = {**args, "timeout": str(value)}
        return await super().execute(args)

    def _limit(self, raw: Any) -> float:
        """本次调用的时间预算：参数优先，其次实例默认；越界收敛到上限。"""
        if raw is None or str(raw).strip() == "":
            return self.default_timeout
        try:
            value = float(str(raw).strip())
        except ValueError:
            raise ValueError("timeout 必须是秒数") from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError("timeout 必须为正的有限秒数")
        return min(value, self.max_timeout)

    async def _execute(self, args: dict[str, Any]) -> Result:
        validate_run_options(args)
        limit = self._limit(args.get("timeout"))
        # ctx cwd（Worktree 副本）优先：命令在哪个目录里跑是显式声明的，不依赖进程 cwd。
        work_dir = cwd_from_ctx() or str(self.cwd)
        if self.sandbox is not None and self.sandbox.root_only:
            boundary = self.sandbox.worktree_execution_error("run")
            if boundary or not self.sandbox.contains(work_dir):
                return Result(boundary or "当前工作目录超出隔离工作树", True, "worktree_boundary")
        explicit_shell = args.get("shell")
        shell = explicit_shell or native_shell()
        from ..runtime_context import current_caller
        caller = current_caller()
        caller_engine = getattr(caller[0], "permission_engine", None) if caller else None

        def _routed_shell_allowed(target_shell: str) -> bool:
            if caller_engine is None:
                return True
            return bool(caller_engine.check("run", {**args, "shell": target_shell}).effect != "deny")

        py_inline: tuple[str, list[str], str] | None = None
        py_inline_reason = ""
        ps_auto_script: str | None = None
        auto_shell_note = ""
        is_multiline = "\n" in args["command"].strip() or "\r" in args["command"]
        if os.name == "nt" and shell == "cmd":
            if is_multiline:
                if explicit_shell is None:
                    py_inline = _extract_multiline_python_c(args["command"])
                    if py_inline is not None:
                        py_inline_reason = "multiline_python_c"
                    else:
                        py_inline = _extract_python_heredoc(args["command"])
                        if py_inline is not None:
                            py_inline_reason = "python_heredoc"
                    if py_inline is None:
                        ps_auto = _extract_multiline_powershell(args["command"])
                        if ps_auto is not None and _routed_shell_allowed(ps_auto[0]):
                            shell, ps_auto_script = ps_auto
                            auto_shell_note = (
                                f'检测到多行 PowerShell 语法，已自动改用 shell="{shell}" 执行；'
                                f'后续多行命令请直接显式传 shell="{shell}"。'
                            )
                if py_inline is None and ps_auto_script is None:
                    return Result(
                        json.dumps(
                            {
                                "error": "Windows 默认 cmd 不支持多行命令或 bash heredoc（<<），换行后内容会被截断丢弃；"
                                         "请改用单行命令（可用 && 连接依赖步骤），或指定 shell=\"powershell\"（多行文本用 @'...'@）后再执行；"
                                         "若需执行多行 Python 代码，也可直接用单条 python -c \"...\" 或先 write 临时脚本再用 python 执行。",
                                "shell": shell,
                                "cwd": work_dir,
                            },
                            ensure_ascii=False,
                        ),
                        True,
                        "multiline_cmd_unsupported",
                    )
            elif explicit_shell is None:
                ps_single = _extract_single_line_powershell(args["command"])
                if ps_single is not None and _routed_shell_allowed(ps_single[0]):
                    shell, ps_auto_script = ps_single
                    auto_shell_note = (
                        f'检测到 PowerShell 语法（当前默认 shell 为 cmd），已自动改用 shell="{shell}" 执行；'
                        f'后续 PowerShell 命令请显式传 shell="{shell}"。'
                    )
        argv: list[str] = []
        used_wsl_stub = False
        if py_inline is None:
            try:
                shell, argv = shell_argv(ps_auto_script if ps_auto_script is not None else args["command"], shell)
            except FileNotFoundError as exc:
                return Result(json.dumps({"error": str(exc), "shell": shell, "cwd": work_dir}, ensure_ascii=False), True, "shell_unavailable")
            used_wsl_stub = os.name == "nt" and shell in {"bash", "sh"} and bool(argv) and is_wsl_bash_stub(argv[0])
            if used_wsl_stub:
                heredoc = _extract_python_heredoc(args["command"])
                if heredoc is not None:
                    py_exe = heredoc[0]
                    if ":" in py_exe or "\\" in py_exe or py_exe.lower().endswith(".exe"):
                        py_inline = heredoc
                        py_inline_reason = "wsl_windows_python_heredoc"
                        used_wsl_stub = False
        # 凭据不外传：子进程拿到的是剔除密钥后的环境。显式 env 参数仍然
        # 可以把它加回来——那条路会显示在确认框里，且已经过了用户批准。
        child_env = filtered_environment()
        eval_sandbox = (
            self.sandbox if self.sandbox is not None and Path(work_dir).resolve(strict=False) == self.sandbox.root
            else PathSandbox(work_dir, extra_roots=tuple(self.sandbox.extra_roots) if self.sandbox is not None else ())
        )
        cmd_kind = None if args.get('env') else command_kind(args['command'], eval_sandbox)
        is_read_only = cmd_kind == 'read_only'
        is_project_task = cmd_kind == 'project_task'
        if is_read_only:
            try:
                if "git" in args["command"].casefold():
                    git_dirs = _git_inspection_dirs(args["command"], work_dir)
                    child_env = await asyncio.to_thread(_inspection_environment_for_dirs, child_env, git_dirs)
                else:
                    child_env = await asyncio.to_thread(inspection_environment, child_env)
            except OSError as exc:
                return Result(str(exc), True, "git_filter_error")
        # Pipes on Chinese Windows otherwise make Python use GBK. A diagnostic
        # print containing an emoji must not abort the check it is reporting.
        # Scope this to the child; explicit per-command settings still win.
        if os.name == 'nt':
            python_keys = {'PYTHONUTF8', 'PYTHONIOENCODING', 'WSL_UTF8'}
            child_env = {key: value for key, value in child_env.items() if key.upper() not in python_keys}
            child_env['WSL_UTF8'] = '1'
        child_env.update({'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'})
        # Never prepend untrusted workspace .venv/venv directories to PATH on
        # auto-allowed read_only commands (e.g. git status / ls / python --version)
        # or untrusted project_task commands.
        task_user_dir = getattr(getattr(caller_engine, "rules", None), "user_dir", None)
        allow_repo_venv = not is_read_only
        if is_project_task:
            from ..permission.task_trust import is_tasks_trusted
            allow_repo_venv = is_tasks_trusted(work_dir, task_user_dir)
        if allow_repo_venv:
            child_env = command_environment(work_dir, child_env)
        if args.get('env'):
            if os.name == 'nt':
                overridden = {key.upper() for key in args['env']}
                child_env = {key: value for key, value in child_env.items() if key.upper() not in overridden}
            child_env.update(args['env'])
        direct_argv: list[str] | None = None
        if py_inline is not None:
            py_exe, py_flags, py_code = py_inline
            resolved_py = _resolve_inline_python(py_exe, work_dir, child_env.get("PATH"))
            if resolved_py is None:
                return Result(
                    json.dumps(
                        {"error": f"找不到 Python 解释器：{py_exe}", "shell": shell, "cwd": work_dir},
                        ensure_ascii=False,
                    ),
                    True,
                    "shell_unavailable",
                )
            direct_argv = [resolved_py, *py_flags, "-c", py_code]
            if py_inline_reason == "wsl_windows_python_heredoc":
                auto_shell_note = (
                    '检测到 Windows 的 bash 指向 WSL 入口且目标为 Windows Python 路径，已直接以本机 Python 执行 heredoc 脚本；'
                    '后续请使用默认 cmd 或 shell="powershell"（或 write 临时脚本）。'
                )
            elif py_inline_reason == "python_heredoc":
                auto_shell_note = (
                    '检测到 Windows 默认 cmd 中的 Python heredoc（<<）脚本，已直接以 Python 参数执行；'
                    '后续多行脚本建议显式指定 shell="powershell" 或写入临时脚本文件。'
                )
            else:
                auto_shell_note = (
                    '检测到 Windows 默认 cmd 中的多行 python -c 脚本，已直接以 Python 参数执行；'
                    '后续多行脚本建议显式指定 shell="powershell" 或写入临时脚本文件。'
                )
        if os.name != 'nt':
            try:
                argv = wrap_posix_command(argv, sandbox=self.sandbox, cwd=work_dir, read_only=is_read_only)
            except PermissionError as exc:
                return Result(str(exc), True, "sandbox_unavailable")
        use_cmd_shell = shell == 'cmd' and direct_argv is None
        effective_argv = direct_argv if direct_argv is not None else argv
        runtime = getattr(getattr(caller[0], "context_manager", None), "runtime", None) if caller else None
        can_archive = bool(getattr(runtime, "session_id", "")) and not getattr(runtime, "preview_only", False)
        guarded_deliverables: dict[Path, tuple[int, int, str, bytes]] = {}
        if not is_read_only:
            from ..artifacts import snapshot_protected_deliverables
            if caller is not None:
                agent, conversation = caller
                session_id = str(getattr(runtime, 'session_id', '') or '')
                if session_id:
                    fh = getattr(agent, 'file_history', None)
                    tracked_keys: set[str] = set()
                    if fh is not None and isinstance(getattr(fh, 'tracked', None), dict):
                        tracked_keys = {
                            os.path.normcase(str(k).replace('\\', '/').lstrip('/'))
                            for k in fh.tracked
                        }
                    guarded_deliverables = await asyncio.to_thread(
                        snapshot_protected_deliverables,
                        work_dir, session_id, conversation, current_session_tracked=tracked_keys,
                    )
        backups = {}
        if guarded_deliverables:
            from ..artifacts import protect_command_inputs
            try:
                backups = await asyncio.to_thread(
                    protect_command_inputs, Path(work_dir), session_id, args["command"], guarded_deliverables,
                )
            except (OSError, ValueError) as exc:
                return Result(f"未启动命令，无法保证现有成品安全：{exc}", True, "deliverable_conflict")
        if args.get('run_in_background') is True:
            return self._start_background(args, shell, effective_argv, work_dir, child_env, use_cmd_shell=use_cmd_shell)
        try:
            captured = await run_process(
                command=args['command'] if use_cmd_shell else None,
                argv=effective_argv if not use_cmd_shell else None,
                executable=effective_argv[0] if use_cmd_shell else None,
                cwd=work_dir, env=child_env, timeout=limit,
                output_limit=ARCHIVE_STREAM_BYTES if can_archive else (OUTPUT_LIMIT // 2) * 4,
            )
        except ProcessProtectionError as exc:
            return Result(str(exc), True, 'process_protected')
        except OSError as exc:
            return Result(json.dumps({"error": f"无法启动命令进程：{exc}", "shell": shell, "cwd": work_dir}, ensure_ascii=False), True, "shell_start_error")
        conflicts = {}
        if backups:
            from ..artifacts import changed_command_inputs
            conflicts = await asyncio.to_thread(changed_command_inputs, guarded_deliverables, backups)
        exit_code = captured.exit_code if captured.exit_code is not None else -1
        # 总输出上限分配给两个流，字段仍是完整的 JSON 结构。
        # Decode and mask before either writing an archive or clipping a preview.
        async def prepare(data: bytes, clipped: bool) -> tuple[str, int]:
            if len(data) > OUTPUT_LIMIT // 2:
                return await asyncio.to_thread(_prepare_stream, data, shell, clipped)
            return _prepare_stream(data, shell, clipped)

        out_text, out_hits = await prepare(captured.stdout, captured.stdout_truncated)
        err_text, err_hits = await prepare(captured.stderr, captured.stderr_truncated)
        stdout = _bound_stream(out_text, OUTPUT_LIMIT // 2, captured.stdout_truncated)
        stderr = _bound_stream(err_text, OUTPUT_LIMIT // 2, captured.stderr_truncated)
        metadata: dict[str, Any] = {'output_complete': captured.output_complete,
                    'output_truncated': captured.stdout_truncated or captured.stderr_truncated
                    or len(out_text) > OUTPUT_LIMIT // 2 or len(err_text) > OUTPUT_LIMIT // 2}
        if out_hits or err_hits:
            metadata['secrets_redacted'] = out_hits + err_hits
        if auto_shell_note:
            metadata['auto_shell_note'] = auto_shell_note
        if not captured.output_complete:
            metadata['output_note'] = '命令进程已结束或已停止等待，输出管道未完整关闭。后台任务请重定向日志并单独验证就绪状态；不要仅因此重跑启动命令。'
        was_truncated = bool(metadata['output_truncated'])
        raw_total = len(out_text) + len(err_text)
        archive = ""
        if was_truncated and can_archive:
            complete = captured.output_complete and not (captured.stdout_truncated or captured.stderr_truncated)
            path = await asyncio.to_thread(_archive_output, out_text, err_text, exit_code, shell, complete)
            if path and complete:
                archive = metadata["archive_path"] = path
                metadata["how_to_read"] = "完整输出已归档；如需查看被省略部分，请用 read(path=archive_path, offset=..., limit=...) 分段读取。"
            elif path:
                metadata["partial_archive_path"] = path
                metadata["how_to_read"] = "部分输出已归档（命令输出未完整捕获）；如需查看可用 read(path=partial_archive_path, offset=..., limit=...)。"
            metadata["archive_complete"] = bool(archive)
        if conflicts:
            names = '、'.join(Path(p).name for p in conflicts)
            payload = {
                "stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                **metadata,
                "original_backups": conflicts,
                "error": (
                    f"执行期间已有成品发生变化：{names}。变更来源未确认，已保留现场和原始备份。"
                    "请比较两版内容，确认归属后再处理，不要直接覆盖。"
                ),
            }
            encoded = json.dumps(payload, ensure_ascii=False)
            return Result(encoded, True, 'deliverable_conflict', truncated=was_truncated, raw_size=raw_total,
                          returned_size=len(encoded), archive_path=archive)
        if captured.timed_out:
            payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                       **metadata, "timed_out": True, "timeout_seconds": limit,
                       'cleanup_complete': captured.cleanup_complete}
            cleanup = '已终止' if captured.cleanup_complete else '清理尚未确认完成，请核对进程状态'
            payload['error'] = f"命令超过 {limit:g} 秒未结束，{cleanup}；需要更长时间请用 timeout 参数申请（上限 {int(self.max_timeout)} 秒）。"
            encoded = json.dumps(payload, ensure_ascii=False)
            return Result(encoded, True, 'timeout', truncated=was_truncated, raw_size=raw_total,
                          returned_size=len(encoded), archive_path=archive)
        accepted = exit_code in args.get('expected_exit_codes', [0])
        from .diagnostics import parse_command_diagnostics
        diag = parse_command_diagnostics(out_text, err_text, exit_code)
        payload = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code, "shell": shell, "cwd": work_dir,
                   **metadata, 'exit_code_accepted': accepted}
        if not accepted and os.name == "nt":
            if used_wsl_stub:
                payload["shell_hint"] = (
                    '当前 Windows 上的 bash 指向 WSL 入口，无法直接执行 Windows 路径（如 C:\\...\\.exe）或未配置分发；'
                    '请改用默认 cmd 或显式指定 shell="powershell"。'
                )
            elif shell == "cmd" and ("此时不应有 &" in err_text or "& was unexpected at this time" in err_text.lower()):
                payload["shell_hint"] = (
                    'cmd.exe 不支持 PowerShell 的 & 调用运算符；'
                    '若需执行 PowerShell 语法请设 shell="powershell"，或在 cmd 中去掉开头 & 直接用双引号包裹可执行路径。'
                )
        if diag is not None:
            payload["diagnostics"] = diag
        encoded = json.dumps(payload, ensure_ascii=False)
        return Result(encoded, not accepted, "ok" if accepted else "nonzero_exit", truncated=was_truncated,
                      raw_size=raw_total, returned_size=len(encoded), archive_path=archive)

    def _start_background(self, args: dict[str, Any], shell: str, argv: list[str],
                          work_dir: str, child_env: dict[str, str], *, use_cmd_shell: bool | None = None) -> Result:
        """把命令交给后台注册表，立刻返回 terminal id。

        后台任务不在本轮读取退出码，所以这里**不做超时**：它就是用来跑那些
        "等到超时也没意义"的长驻命令。真正的生命周期归 UI 的「后台任务」面板
        （取消 / 查看输出），或者在 App 退出时按会话统一终止。
        """
        from ..background import background_hub

        try:
            check_process_command(args['command'])
        except ProcessProtectionError as exc:
            return Result(str(exc), True, 'process_protected')
        description = str(args.get('description') or '').strip()[:120]
        cmd_mode = (shell == 'cmd') if use_cmd_shell is None else use_cmd_shell
        try:
            view = background_hub().start(
                args['command'], cwd=work_dir,
                argv=None if cmd_mode else argv,
                executable=argv[0] if cmd_mode else None,
                env=child_env, description=description,
            )
        except OSError as exc:
            return Result(json.dumps({"error": f"无法启动后台命令：{exc}", "shell": shell, "cwd": work_dir},
                                     ensure_ascii=False), True, "shell_start_error")
        payload = {
            "background": True, "terminal_id": view.terminal_id, "shell": shell, "cwd": work_dir,
            "command": args['command'], "description": description,
            "message": (f"命令已在后台启动（terminal_id: {view.terminal_id}），输出会持续记录到「后台任务」面板。"
                        "后台启动成功不代表服务已就绪：可调用 read_process(terminal_id=..., offset=..., wait_seconds=...) "
                        "增量查看输出与退出状态，或调用 kill_process(terminal_id=...) 终止该后台任务，不要重复启动同一条命令。"),
        }
        return Result(json.dumps(payload, ensure_ascii=False), False, "background_started")
