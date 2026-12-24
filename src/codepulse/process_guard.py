"""Prevent accidental agent commands from terminating their own host.

This is a command preflight, not an OS sandbox for arbitrary repository code.
Process termination must name literal PIDs; broad names and computed/piped
targets cannot establish that the desktop host will survive.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
import re


class ProcessProtectionError(ValueError):
    pass


def _parents() -> dict[int, int]:
    if os.name != 'nt':
        result = {}
        for path in Path('/proc').glob('[0-9]*/stat'):
            try:
                # comm may contain spaces or parentheses.
                result[int(path.parent.name)] = int(path.read_text().rsplit(')', 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
        return result
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('usage', wintypes.DWORD),
                    ('pid', wintypes.DWORD), ('heap', ctypes.c_size_t),
                    ('module', wintypes.DWORD), ('threads', wintypes.DWORD),
                    ('parent', wintypes.DWORD), ('priority', wintypes.LONG),
                    ('flags', wintypes.DWORD), ('name', wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for name in ('Process32FirstW', 'Process32NextW'):
        function = getattr(kernel, name)
        function.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        function.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), 'Cannot inspect process ancestry')
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        result = {}
        if not kernel.Process32FirstW(handle, ctypes.byref(entry)):
            raise OSError(ctypes.get_last_error(), 'Cannot inspect process ancestry')
        while True:
            result[entry.pid] = entry.parent
            if not kernel.Process32NextW(handle, ctypes.byref(entry)):
                break
        return result
    finally:
        kernel.CloseHandle(handle)


def protected_process_ids() -> set[int]:
    """Include launchers: killing an ancestor with /T kills the app as well."""
    try:
        parents = _parents()
    except OSError as exc:
        raise ProcessProtectionError('无法核实进程归属，已阻止终止操作；请改用空闲端口。') from exc
    protected = {0, os.getpid(), os.getppid()}
    current = os.getpid()
    seen = set()
    while current and current not in seen:
        seen.add(current)
        protected.add(current)
        current = parents.get(current, 0)
    return protected


_TERMINATE = re.compile(
    r'(?:^|[;&|{}(\r\n])\s*(?:&\s*)?["\']?(?:(?:[A-Za-z]:|\\\\\?\\[A-Za-z]:|/)[^\r\n;|"\']*?[\\/])?'
    r'(taskkill(?:\.exe)?|stop-process|spps|kill|pkill|killall|tskill(?:\.exe)?)(?![\w-])', re.I)
_DOT_KILL = re.compile(r'\.\s*kill\s*\(', re.I)
_WMIC_TERMINATE = re.compile(
    r'\bwmic(?:\.exe)?\b[^\r\n;&|]*\bprocess\b[^\r\n;&|]*(?:\bdelete\b|\bcall\s+terminate\b)', re.I)
_CIM_TERMINATE = re.compile(
    r'\b(?:invoke-cimmethod|invoke-wmimethod|icim|iwmi)\b[^\r\n;&|]*\bterminate\b', re.I)
_MESSAGE = ('已拦截可能结束 CodePulse 的进程终止命令。禁止按进程名批量结束 Python/pythonw 等进程，'
            '也禁止使用管道、变量或通配符终止进程。请先查询并核实项目服务的 PID、命令行和端口，'
            '再用 taskkill /PID <明确PID> /F 或 Stop-Process -Id <明确PID> -Force 仅结束该服务；'
            '不能结束 CodePulse 自身或其父进程。端口异常时也可以改用空闲端口。')


_ENC_FLAG = r'-(?:en(?:c(?:o(?:d(?:e(?:d(?:c(?:o(?:m(?:m(?:a(?:n(?:d)?)?)?)?)?)?)?)?)?)?)?)?|ec)\b'
_ENC_VALUE_RE = re.compile(rf'''{_ENC_FLAG}(?:\s+|:\s*)["']?([A-Za-z0-9+/=]+)(?=$|[\s"'&|;\r\n)}}])''', re.I)
_NESTED_SHELL_RE = re.compile(
    r'\b(?:powershell|pwsh|cmd|sh|bash)(?:\.exe)?\s+[^\r\n]*?(?:(?:-command\b|-c\b)(?:\s+|:\s*)|/c\b\s*)["\']?',
    re.I,
)


def check_process_command(command: str) -> None:
    if len(command) > 100_000 and any(marker in command for marker in ("|", "$(", "`")):
        raise ProcessProtectionError("嵌套命令超过安全检查上限")
    from .permission.blacklist import _mask_text_sink_variants, _normalize_obfuscation

    normalized_cmd = _normalize_obfuscation(command)
    trigger = rf'taskkill|stop-process|spps|kill|tskill|wmic|invoke-cimmethod|invoke-wmimethod|icim|iwmi|{_ENC_FLAG}'
    if (not re.search(trigger, command, re.I)
            and not re.search(trigger, normalized_cmd.replace('"', "").replace("'", ""), re.I)):
        return
    for masked in _mask_text_sink_variants(command):
        norm = _normalize_obfuscation(masked)
        for candidate in dict.fromkeys((masked, norm, norm.replace('"', "").replace("'", ""))):
            _check_process_command_source(candidate)


def _piped_sink_payloads(source: str) -> list[str]:
    from .permission.blacklist import _TEXT_SINKS, _piped_to_executor, _segment_head, _split_unquoted

    payloads: list[str] = []
    for allow_sq, allow_bs in ((True, True), (True, False), (False, False)):
        parts = _split_unquoted(source, allow_single_quote=allow_sq, allow_backslash_escape=allow_bs)
        for idx, part in enumerate(parts):
            if _segment_head(part) in _TEXT_SINKS and _piped_to_executor(parts, idx):
                for match in re.finditer(r'"((?:\\.|[^"\\])*)"|\'([^\']*)\'', part):
                    inner = match.group(1) if match.group(1) is not None else match.group(2)
                    if inner and inner not in payloads:
                        payloads.append(inner)
                body = re.sub(r'^\s*(?:[;|&]+\s*)?\S+\s*', '', part, count=1)
                if body and body not in payloads:
                    payloads.append(body)
    return payloads


def _check_process_command_source(command: str) -> None:
    from .permission.blacklist import _find_balanced_substitutions, _normalize_obfuscation

    # Inspect nested PowerShell encoded commands and command substitutions too
    # (the normal run wrapper is checked before encoding). Bound nesting/size.
    sources = [command]
    for match in _NESTED_SHELL_RE.finditer(command):
        sources.append(command[match.end():])
    for _ in range(4):
        extra = []
        for source in sources:
            for item in _piped_sink_payloads(source):
                if len(item) > 100_000:
                    raise ProcessProtectionError("嵌套命令超过安全检查上限")
                if item not in sources and item not in extra:
                    extra.append(item)
            for _, _, inner in _find_balanced_substitutions(source):
                if len(inner) > 100_000:
                    raise ProcessProtectionError("嵌套命令超过安全检查上限")
                if inner not in sources and inner not in extra:
                    extra.append(inner)
            for match in _ENC_VALUE_RE.finditer(source):
                try:
                    if len(match[1]) > 266_668:
                        raise ProcessProtectionError("编码命令超过安全检查上限")
                    decoded = base64.b64decode(match[1], validate=True).decode('utf-16-le')
                except ProcessProtectionError:
                    raise
                except (ValueError, UnicodeError) as exc:
                    raise ProcessProtectionError("无法校验编码命令") from exc
                if len(decoded) > 100_000:
                    raise ProcessProtectionError("嵌套命令超过安全检查上限")
                norm_decoded = _normalize_obfuscation(decoded)
                for item in dict.fromkeys((decoded, norm_decoded, norm_decoded.replace('"', "").replace("'", ""))):
                    if item not in sources and item not in extra:
                        extra.append(item)
        if not extra:
            break
        sources.extend(extra)
    protected = None
    for source in sources:
        if _DOT_KILL.search(source) or _WMIC_TERMINATE.search(source) or _CIM_TERMINATE.search(source):
            raise ProcessProtectionError(_MESSAGE)
        for match in _TERMINATE.finditer(source):
            if match[0].lstrip().startswith('|'):
                raise ProcessProtectionError(_MESSAGE)
            name = match[1].lower().removesuffix('.exe')
            # A deliberately small accepted grammar. Complex termination should
            # be split into a read-only lookup followed by a literal PID action.
            tail = re.split(r'[;&|\r\n}]', source[match.end():], maxsplit=1)[0]
            words = re.findall(r'[^\s"\']+', tail)
            pids = []
            if name == 'taskkill':
                index = 0
                while index < len(words):
                    word = words[index].lower()
                    if word in {'/f', '/t'}:
                        index += 1
                    elif word == '/pid' and index + 1 < len(words) and words[index + 1].isdigit():
                        pids.append(int(words[index + 1]))
                        index += 2
                    else:
                        break
                else:
                    if pids:
                        _check_targets(pids, protected := protected or protected_process_ids())
                        continue
            elif name in {'stop-process', 'spps', 'kill'}:
                # "kill" is also a PowerShell alias. Accept the common explicit
                # PID form and POSIX kill <PID>; reject computed targets.
                index = 0
                while index < len(words):
                    word = words[index].lower()
                    if word in {'-force', '-f', '-passthru', '-term', '-9', '-15'}:
                        index += 1
                    elif word == '-id' and index + 1 < len(words) and words[index + 1].isdigit():
                        pids.append(int(words[index + 1]))
                        index += 2
                    elif words[index].isdigit():
                        pids.append(int(words[index]))
                        index += 1
                    else:
                        break
                else:
                    if pids:
                        _check_targets(pids, protected := protected or protected_process_ids())
                        continue
            raise ProcessProtectionError(_MESSAGE)


def _check_targets(pids: list[int], protected: set[int]) -> None:
    if any(pid <= 0 or pid in protected for pid in pids):
        raise ProcessProtectionError(_MESSAGE)
