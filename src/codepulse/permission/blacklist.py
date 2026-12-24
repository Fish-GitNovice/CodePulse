"""Hard-deny shell command patterns.

These checks run before mode and user rules.  A permissive mode or an allow
rule can never turn one of these commands into an executable request.
"""
from __future__ import annotations

import base64
import re


_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsort\b[^\n;&|]*\s--compress-program(?:[=\s]|$)", re.I), "拒绝 sort 调用外部压缩程序"),
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s(?:/+(?:\*|\.\.)?|~(?:/\*)?|\$HOME(?:/\*)?|\$\{HOME\}(?:/\*)?)(?:\s|$|[;&|])", re.I), "拒绝递归删除根目录或用户主目录"),
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s(?:/home/[^\s/]+|/Users/[^\s/]+)(?:/\*)?(?:\s|$|[;&|])", re.I), "拒绝递归删除用户主目录"),
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s[a-z]:[/\\](?:\*)?(?:\s|$|[;&|])", re.I), "拒绝递归删除 Windows 根目录"),
    (re.compile(r"\bmkfs(?:\.[\w.-]+)?\s+", re.I), "拒绝格式化磁盘"),
    (re.compile(r"\bdd\b[^;&|\n]*\bof\s*=\s*/dev/(?:sd|nvme|vd|xvd|mmcblk|disk)", re.I), "拒绝向块设备写入数据"),
    (re.compile(r"\bchmod\b(?=[^;&|\n]*(?:-[\w]*R|--recursive))[^;&|\n]*\s0?777\s+(?:--\s+)?/(?:\s|$)", re.I), "拒绝将根目录权限改为 777"),
    (re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.I), "拒绝 fork bomb"),
    (re.compile(r"\b(?:curl|wget)\b[^\n|]*\|&?\s*(?:&\s*)?(?:sudo\s+|env\s+)?(?:[\w./\\-]+/)?(?:sh|bash|zsh|fish|cmd|pwsh|powershell|node|ruby|perl|php|mshta|cscript|wscript|python[0-9.]*(?!\s+-m\s+json\.tool\b))(?:\.exe)?\b", re.I), "拒绝下载后直接执行脚本"),
    (re.compile(r"(?:>|>>|1>|2>)\s*/dev/(?:sd|nvme|vd|xvd|mmcblk|disk)", re.I), "拒绝重定向到块设备"),
    (re.compile(r"\bgit(?:\.exe)?\s+(?:(?:-[Cc]\s+\S+|--[\w-]+(?:=\S+)?|-[Cc]\S+)\s+)*push\b[^;&|\n]*\s(?:-[\w]*f[\w]*|--force(?:=\S*)?|\+\S+)(?:\s|$)", re.I), "拒绝强制推送 Git 分支"),
    (re.compile(r"\bgit(?:\.exe)?\s+(?:(?:-[Cc]\s+\S+|--[\w-]+(?:=\S+)?|-[Cc]\S+)\s+)*reset\b[^;&|\n]*--hard\b", re.I), "拒绝丢弃工作区修改"),
    (re.compile(r"\b(?:rd|rmdir|del|erase)\b[^\n;&|]*(?:[a-z]:[/\\](?:\*|\*\.\*)?|%USERPROFILE%[/\\]?)(?:\s|$|[;&|])", re.I), "拒绝删除 Windows 根目录或主目录"),
    (re.compile(r"\bgit(?:\.exe)?\s+(?:(?:-[Cc]\s+\S+|--[\w-]+(?:=\S+)?|-[Cc]\S+)\s+)*clean\b[^;&|\n]*\s(?:-[\w]*f[\w]*|--force)(?:\s|$)", re.I), "拒绝强制删除未跟踪文件"),
    (re.compile(r"\b(?:Remove-Item|ri)\b(?=[^\n;&|]*-(?:r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?|fo(?:r(?:c(?:e)?)?)?)\b)[^\n;&|]*\s(?:[A-Za-z]:[/\\](?:\*|\*\.\*)?|\$env:(?:USERPROFILE|HOME)[/\\]?|~(?:/[^\s]*)?|\$HOME(?:/[^\s]*)?|\$\{HOME\}(?:/[^\s]*)?)(?:\s|$|[;&|])", re.I), "拒绝 PowerShell 删除根目录或主目录"),
    (re.compile(r"\b(?:Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b[^\n|]*\|&?\s*(?:&\s*)?(?:Invoke-Expression|iex)\b", re.I), "拒绝下载后直接执行 PowerShell 脚本"),
    (re.compile(r"\b(?:Invoke-Expression|iex)\b\s+(?:&\s*)?(?:Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b", re.I), "拒绝下载后直接执行 PowerShell 脚本"),
    # --- 补充覆盖：系统目录递归删除 / 当前目录删除 / 解码执行变形 ---
    # 递归删除 Unix 系统目录（/etc、/usr 等）：原有规则只护根目录与家目录。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s/+(?:etc|usr|bin|sbin|lib|lib64|opt|boot|sys|proc|dev|srv|run|system|library|var|root)(?:/|\s|$|[;&|])", re.I), "拒绝递归删除系统目录"),
    # 递归删除 ~ 下任意子路径，与 /home/<user> 路径的保护对齐。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s~(?:/[^\s]*)?(?:\s|$|[;&|])", re.I), "拒绝递归删除用户主目录"),
    # 递归删除当前/上级目录（rm -rf . 、 rm -rf .. 、 rm -rf ./），但放行 ./build 这类子路径。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s\.{1,2}(?:/+(?:\s|$|[;&|])|\s|$|[;&|])", re.I), "拒绝递归删除当前目录或上级目录"),
    # 递归删除 Windows 系统目录（C:\Windows、C:\Program Files、C:\ProgramData）或 C:\Users 及用户主目录根；
    # 放行 C:\Users\<user>\<project>\... 深层工作区子目录（仍受权限审批与沙箱约束）。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s[a-z]:[/\\](?:(?:windows|program files(?: \(x86\))?|programdata)(?:[/\\][^\s;&|]*)?|users(?:[/\\](?:[^/\\\s;&|]+(?:[/\\](?:\*)?)?)?)?)(?:\s|$|[;&|])", re.I), "拒绝递归删除 Windows 系统目录"),
    (re.compile(r"\b(?:rd|rmdir|del|erase)\b[^\n;&|]*[a-z]:[/\\](?:(?:windows|program files(?: \(x86\))?|programdata)(?:[/\\][^\s;&|]*)?|users(?:[/\\](?:[^/\\\s;&|]+(?:[/\\](?:\*)?)?)?)?)(?:\s|$|[;&|])", re.I), "拒绝删除 Windows 系统目录"),
    (re.compile(r"\b(?:Remove-Item|ri)\b(?=[^\n;&|]*-(?:r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?|fo(?:r(?:c(?:e)?)?)?)\b)[^\n;&|]*\s[A-Za-z]:[/\\](?:(?:windows|program files(?: \(x86\))?|programdata)(?:[/\\][^\s;&|]*)?|users(?:[/\\](?:[^/\\\s;&|]+(?:[/\\](?:\*)?)?)?)?)(?:\s|$|[;&|])", re.I), "拒绝 PowerShell 删除 Windows 系统目录"),
    # base64 解码结果直接管道给 shell/解释器。
    (re.compile(r"\bbase64\b[^\n|]*(?:-[a-z]*d|-[a-z]*-decode|--decode)[^\n|]*\|&?\s*(?:&\s*)?(?:sudo\s+|env\s+)?(?:sh|bash|zsh|fish|cmd|pwsh|powershell|node|ruby|perl|php|mshta|cscript|wscript|python[0-9.]*)(?:\.exe)?\b", re.I), "拒绝解码后直接执行脚本"),
    # curl/wget 之后用 && 或 ; 接 shell/解释器执行（无管道的下载执行变形）；
    # 放行常见的 python -m pytest/unittest/mypy/ruff/json.tool 测试与格式化命令。
    (re.compile(r"\b(?:curl|wget)\b[^\n;&|]*(?:&&|;)\s*(?:&\s*)?(?:sudo\s+|env\s+)?(?:[\w./\\-]+/)?(?:sh|bash|zsh|fish|cmd|pwsh|powershell|node|ruby|perl|php|mshta|cscript|wscript|python[0-9.]*(?!\s+-m\s+(?:pytest|unittest|mypy|ruff|json\.tool)\b))(?:\.exe)?\b", re.I), "拒绝下载后执行脚本"),
    (re.compile(r"\bchmod\b(?=[^;&|\n]*(?:-[\w]*R|--recursive))[^;&|\n]*\s0?777\s+(?:--\s+)?/+(?:etc|usr|bin|sbin|var|lib|opt|boot|sys|proc|dev)(?:/|\s|$)", re.I), "拒绝将系统目录权限改为 777"),
)


# 只把引号内容当纯文本、绝不执行它的命令：这些程序段里的引号实参不参与危险串
# 判定。否则 `echo "rm -rf /"` 这类"在写文档/传字符串"的命令会被硬拒，而硬拒
# 按设计不可绕过，用户没有任何出路。列表刻意只收真正不执行参数的程序：awk / sed /
# find / xargs / sh 等都能借参数触发执行，不属于这一类。
_TEXT_SINKS = frozenset({
    "echo", "printf", "cat", "ls", "dir", "grep", "rg", "head", "tail", "wc",
    "stat", "file", "du", "sort", "uniq", "more", "less",
    "write", "write-output", "write-host", "select-string",
})

# 只是"包装器"、真正执行的是它后面那个程序的前缀词。
_WRAPPERS = frozenset({"sudo", "doas", "env", "nohup", "time", "nice", "setsid", "command", "exec", "xargs", "call"})
_EXECUTION_CONTEXTS = _WRAPPERS | {'start', 'start-process', 'saps', 'wsl', 'wsl.exe', 'busybox', 'iex', 'invoke-expression', 'if', 'for'}

_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _has_substitution(quoted: str, *, allow_backslash_escape: bool = True) -> bool:
    """Return True if a double-quoted span contains $( or unescaped backtick substitution."""
    if not quoted.startswith('"'):
        return False
    index = 1
    end = len(quoted) - 1
    while index < end:
        ch = quoted[index]
        if allow_backslash_escape and ch == "\\" and index + 1 < end:
            index += 2
            continue
        if ch == "`":
            return True
        if ch == "$" and index + 1 < end and quoted[index + 1] == "(":
            return True
        index += 1
    return False


def _find_balanced_substitutions(text: str) -> list[tuple[int, int, str]]:
    """Find top-level ``$(...)`` (with arbitrary nesting) and `` `...` `` spans."""
    spans: list[tuple[int, int, str]] = []
    index = 0
    length = len(text)
    while index < length:
        if text[index] == "`":
            end = index + 1
            while end < length:
                if text[end] == "\\" and end + 1 < length:
                    end += 2
                    continue
                if text[end] == "`":
                    spans.append((index, end + 1, text[index + 1:end]))
                    index = end + 1
                    break
                end += 1
            else:
                index += 1
            continue
        if text[index] == "$" and index + 1 < length and text[index + 1] == "(":
            depth = 1
            end = index + 2
            quote = ""
            while end < length and depth > 0:
                ch = text[end]
                if quote:
                    if ch == "\\" and quote == '"' and end + 1 < length:
                        end += 2
                        continue
                    if ch == quote:
                        quote = ""
                else:
                    if ch in "\"'":
                        quote = ch
                    elif ch == "(":
                        depth += 1
                    elif ch == ")":
                        depth -= 1
                        if depth == 0:
                            spans.append((index, end + 1, text[index + 2:end]))
                            index = end + 1
                            break
                end += 1
            else:
                index += 2
            continue
        index += 1
    return spans


def _split_unquoted(
    command: str,
    *,
    allow_single_quote: bool = True,
    allow_backslash_escape: bool = True,
) -> list[str]:
    """按未处于引号内的分隔符切段，分隔符保留给后一段。"""
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote:
            current.append(char)
            if allow_backslash_escape and char == "\\" and quote == '"' and index + 1 < length:
                current.append(command[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == '"' or (allow_single_quote and char == "'"):
            quote = char
            current.append(char)
        elif command[index:index + 2] == "|&":
            parts.append("".join(current))
            current = ["|&"]
            index += 2
            continue
        elif char in ";&|\n":
            parts.append("".join(current))
            current = [char]
        else:
            current.append(char)
        index += 1
    parts.append("".join(current))
    return parts


_WRAPPER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-c", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group", "--chdir", "--prompt"}),
    "doas": frozenset({"-u", "-C"}),
    "env": frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "xargs": frozenset({"-a", "-d", "-E", "-I", "-L", "-l", "-n", "-P", "-s", "--arg-file", "--delimiter", "--eof", "--max-lines", "--max-args", "--max-procs", "--max-chars"}),
}


def _segment_head(segment: str) -> str:
    """取该段的程序名（去目录、去包装器前缀与选项、跳过 VAR= 赋值）。"""
    tokens: list[str] = re.findall(r'''"[^"]*"|'[^']*'|[^\s]+''', segment.lstrip(";&|\n \t"))
    wrapper = ""
    skip_next = False
    for raw in tokens:
        token = raw.strip('"\'')
        if skip_next:
            skip_next = False
            continue
        if _ASSIGNMENT.match(token):
            continue
        lower = token.lower()
        if not wrapper and lower in _WRAPPERS:
            wrapper = lower
            continue
        if wrapper:
            if token == "--":
                wrapper = ""
                continue
            if token.startswith("-"):
                if "=" not in token and token in _WRAPPER_VALUE_FLAGS.get(wrapper, ()):
                    skip_next = True
                continue
            if lower in _WRAPPERS:
                wrapper = lower
                continue
            wrapper = ""
        return token.replace('\\', '/').rsplit('/', 1)[-1].lower()
    return ""


def _mask_git_commit_messages(part: str, *, allow_single_quote: bool, allow_backslash_escape: bool) -> str:
    """Mask literal quoted message args after `git commit -m/--message` (no command substitution)."""
    head = _segment_head(part)
    if head not in {"git", "git.exe"}:
        return part
    if not re.match(r"^\s*[;&|\n]*\s*(?:[\w./\\-]+/)?git(?:\.exe)?\s+(?:(?:-[Cc]\s+\S+|--[\w-]+(?:=\S+)?|-[Cc]\S+)\s+)*commit\b", part, re.I):
        return part
    def _replace_msg(match: re.Match[str]) -> str:
        prefix, quoted = match.group(1), match.group(2)
        if quoted.startswith('"'):
            if _has_substitution(quoted, allow_backslash_escape=allow_backslash_escape):
                return match.group(0)
            return f'{prefix}""'
        if allow_single_quote or not re.search(r"[;&|\n<>]", quoted):
            return f'{prefix}""'
        return match.group(0)
    return re.sub(
        r"""((?:^|\s)(?:-m\s*|--message(?:=|\s+)))("(?:\\.|[^"\\])*"|'[^']*')""",
        _replace_msg,
        part,
    )


def _mask_segment(part: str, *, allow_single_quote: bool, allow_backslash_escape: bool) -> str:
    head = _segment_head(part)
    if head not in _TEXT_SINKS:
        return _mask_git_commit_messages(part, allow_single_quote=allow_single_quote,
                                         allow_backslash_escape=allow_backslash_escape)
    # `rg --pre <cmd>` and `sort --compress-program <cmd>` invoke external executables;
    # strip quotes before checking so quoted flags cannot bypass the guard or hard-deny.
    unquoted_part = part.replace('"', '').replace("'", '')
    if head == "rg" and re.search(r"(?:^|\s)--pre(?:=|\s|$)", unquoted_part):
        return part
    if head == "sort" and re.search(r"(?:^|\s)--compress-program(?:=|\s|$)", unquoted_part, re.I):
        return unquoted_part
    out: list[str] = []
    index = 0
    length = len(part)
    while index < length:
        ch = part[index]
        if ch == '"':
            end = index + 1
            closed = False
            while end < length:
                if allow_backslash_escape and part[end] == "\\" and end + 1 < length:
                    end += 2
                    continue
                if part[end] == '"':
                    closed = True
                    end += 1
                    break
                end += 1
            if closed:
                span = part[index:end]
                out.append(span if _has_substitution(span, allow_backslash_escape=allow_backslash_escape) else '""')
                index = end
                continue
            out.append(ch)
            index += 1
            continue
        if ch == "'":
            end = index + 1
            while end < length and part[end] != "'":
                end += 1
            if end < length:
                span = part[index:end + 1]
                # On cmd.exe (allow_single_quote=False), single quotes are not delimiters;
                # only mask literal single-quoted strings that contain no shell operators.
                if allow_single_quote or not re.search(r"[;&|\n<>]", span):
                    out.append('""')
                else:
                    out.append(span)
                index = end + 1
                continue
        out.append(ch)
        index += 1
    return "".join(out)


_PIPE_EXEC_HEADS = frozenset({
    "sh", "bash", "dash", "ash", "zsh", "ksh", "fish",
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "iex", "invoke-expression", "eval", "source", ".", "xargs",
    "python", "python3", "py", "node", "ruby", "perl", "php",
    "mshta", "mshta.exe", "cscript", "cscript.exe", "wscript", "wscript.exe",
    "awk", "gawk", "mawk", "sed", "wsl", "wsl.exe",
})
_VERSIONED_PYTHON_HEAD = re.compile(r"^python\d+(?:\.\d+)*(?:\.exe)?$")


def _is_pipe_exec_head(word: str) -> bool:
    return word in _PIPE_EXEC_HEADS or bool(_VERSIONED_PYTHON_HEAD.fullmatch(word))


def _piped_to_executor(parts: list[str], index: int) -> bool:
    for j in range(index + 1, len(parts)):
        seg = parts[j]
        if seg.startswith("|"):
            if seg == "|" or not seg[1:].strip():
                continue
        elif (
            seg.startswith("&")
            and not seg.startswith("&&")
            and j > index + 1
            and parts[j - 1].startswith("|")
            and not parts[j - 1][1:].strip()
        ):
            # PowerShell `| & "iex"` is split into `| ` and `& "iex"` by _split_unquoted.
            pass
        else:
            break
        cleaned_seg = seg.lstrip(";&|\n \t").lstrip("&").lstrip()
        if _is_pipe_exec_head(_segment_head(cleaned_seg)):
            return True
        # 即使包装器使用了未列举的带参选项，只要下游段包含 xargs 或常见解释器词也保守不抹除。
        for raw in re.findall(r'''"[^"]*"|'[^']*'|[^\s]+''', cleaned_seg):
            word = raw.strip('"\'').replace('\\', '/').rsplit('/', 1)[-1].lower()
            if _is_pipe_exec_head(word):
                return True
    return False


def _mask_text_sink_arguments(
    command: str,
    *,
    allow_single_quote: bool = True,
    allow_backslash_escape: bool = True,
) -> str:
    """把"纯文本命令"段里的引号实参整体抹掉，其余段（及管道注入解释器的段）原样保留。"""
    parts = _split_unquoted(
        command,
        allow_single_quote=allow_single_quote,
        allow_backslash_escape=allow_backslash_escape,
    )
    out: list[str] = []
    for idx, part in enumerate(parts):
        if _piped_to_executor(parts, idx):
            out.append(part)
        else:
            out.append(_mask_segment(part, allow_single_quote=allow_single_quote,
                                     allow_backslash_escape=allow_backslash_escape))
    return "".join(out)


def _mask_text_sink_variants(command: str) -> tuple[str, ...]:
    """Return deduplicated text-sink-masked variants across POSIX/PowerShell and cmd.exe rules."""
    posix_masked = _mask_text_sink_arguments(command, allow_single_quote=True, allow_backslash_escape=True)
    cmd_masked = _mask_text_sink_arguments(command, allow_single_quote=False, allow_backslash_escape=False)
    return (posix_masked,) if posix_masked == cmd_masked else (posix_masked, cmd_masked)


def _reveal_substitutions(command: str) -> str:
    """剥开命令替换（含嵌套括号），替换体是独立执行的一段命令，两侧补空格保持词边界。"""
    for _ in range(8):
        spans = _find_balanced_substitutions(command)
        if not spans:
            break
        parts: list[str] = []
        cursor = 0
        for start, end, inner in spans:
            parts.append(command[cursor:start])
            parts.append(f" {inner} ")
            cursor = end
        parts.append(command[cursor:])
        command = "".join(parts)
    return command


def _disk_invocation(command: str, depth: int = 0) -> bool:
    """Recognize executable positions, not Format-Table/-Format or dotnet format."""
    if depth > 8:
        return False
    for _, _, inner in _find_balanced_substitutions(command):
        if _disk_invocation(inner, depth + 1):
            return True
    for allow_sq, allow_bs in ((True, True), (False, False)):
        for part in _split_unquoted(command, allow_single_quote=allow_sq, allow_backslash_escape=allow_bs):
            head = _segment_head(part)
            if head in {'format', 'format.com', 'diskpart', 'diskpart.exe'}:
                return True
            first = part.lstrip(';&|\n \t').split(maxsplit=1)
            if first and first[0].lower() in _EXECUTION_CONTEXTS and re.search(
                    r'(?<![\w.-])(?:format(?:\.com)?|diskpart(?:\.exe)?)(?=\s|$)', part, re.I):
                return True
            if head in {'cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe', 'sh', 'bash'}:
                source = re.search(r'(?:^|\s)(?:/[ck]|-(?:c|command))\s+(.+)', part, re.I | re.S)
                if source and _disk_invocation(source[1].strip().strip('"\''), depth + 1):
                    return True
    return False


_DASHES = str.maketrans({"\u2013": "-", "\u2014": "-", "\u2015": "-"})


_GIT_VALUE_OPTS = frozenset({
    "-c", "--git-dir", "--work-tree", "--exec-path", "--namespace",
    "--super-prefix", "--config-env", "--list-cmds",
})
_GIT_BOOL_OPTS = frozenset({
    "-p", "--paginate", "--no-pager", "--bare", "--no-replace-objects",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
    "--icase-pathspecs", "--no-optional-locks", "--no-lazy-fetch",
})


def _git_dangerous_reason(text: str) -> str | None:
    """Token-level Git subcommand check that skips global options with separate args."""
    for allow_sq, allow_bs in ((True, True), (False, False)):
        for part in _split_unquoted(text, allow_single_quote=allow_sq, allow_backslash_escape=allow_bs):
            cleaned = part.lstrip(";&|\n \t").lstrip("&").strip()
            raw_tokens = re.findall(r'''"(?:\\.|[^"\\])*"|'[^']*'|[^\s]+''', cleaned)
            if not raw_tokens:
                continue
            tokens = [tok.strip('"\'') for tok in raw_tokens]
            # Skip leading VAR= assignments and wrappers.
            idx = 0
            wrapper = ""
            skip_next = False
            while idx < len(tokens):
                tok = tokens[idx]
                if skip_next:
                    skip_next = False
                    idx += 1
                    continue
                if _ASSIGNMENT.match(tok):
                    idx += 1
                    continue
                low = tok.lower()
                if not wrapper and low in _WRAPPERS:
                    wrapper = low
                    idx += 1
                    continue
                if wrapper:
                    if tok == "--":
                        wrapper = ""
                        idx += 1
                        continue
                    if tok.startswith("-"):
                        if "=" not in tok and tok in _WRAPPER_VALUE_FLAGS.get(wrapper, ()):
                            skip_next = True
                        idx += 1
                        continue
                    if low in _WRAPPERS:
                        wrapper = low
                        idx += 1
                        continue
                    wrapper = ""
                break
            if idx >= len(tokens):
                continue
            head = tokens[idx].replace("\\", "/").rsplit("/", 1)[-1].lower()
            if head not in {"git", "git.exe"}:
                continue
            idx += 1
            while idx < len(tokens):
                tok = tokens[idx]
                low = tok.lower()
                if tok == "--":
                    idx += 1
                    break
                if low in _GIT_VALUE_OPTS:
                    idx += 2
                    continue
                if low.startswith(("-c", "--git-dir=", "--work-tree=", "--exec-path=",
                                   "--namespace=", "--super-prefix=", "--config-env=")):
                    idx += 1
                    continue
                if low in _GIT_BOOL_OPTS:
                    idx += 1
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            if idx >= len(tokens):
                continue
            subcmd = tokens[idx].lower()
            rest = tokens[idx + 1:]
            if subcmd == "push":
                after_dd = False
                for arg in rest:
                    if not after_dd and arg == "--":
                        after_dd = True
                        continue
                    low_arg = arg.lower()
                    if not after_dd and (low_arg == "--force" or low_arg.startswith("--force=")):
                        return "拒绝强制推送 Git 分支"
                    if not after_dd and re.fullmatch(r"-[A-Za-z]*f[A-Za-z]*", arg):
                        return "拒绝强制推送 Git 分支"
                    if arg.startswith("+") and len(arg) > 1:
                        return "拒绝强制推送 Git 分支"
            elif subcmd == "reset":
                for arg in rest:
                    if arg == "--":
                        break
                    if arg.lower() == "--hard":
                        return "拒绝丢弃工作区修改"
            elif subcmd == "clean":
                for arg in rest:
                    if arg == "--":
                        break
                    low_arg = arg.lower()
                    if low_arg == "--force" or re.fullmatch(r"-[A-Za-z]*f[A-Za-z]*", arg):
                        return "拒绝强制删除未跟踪文件"
    return None


def _normalize_obfuscation(text: str) -> str:
    folded = re.sub(r"[\x60^]\r?\n", "", text.translate(_DASHES))
    return re.sub(r"[\x60^\\](?=[A-Za-z0-9\-+/=\"'])", "", folded)


def dangerous_command_reason(command: str) -> str | None:
    return _inspect_command(command, 0)


def _inspect_command(command: str, depth: int) -> str | None:
    from ..process_guard import _ENC_VALUE_RE

    if depth > 4:
        return "嵌套命令超过安全检查层数"
    for masked in _mask_text_sink_variants(command):
        normalized = _normalize_obfuscation(masked)
        if normalized != masked:
            reason = _inspect_command(normalized, depth + 1)
            if reason:
                return reason
        candidate = masked.replace("\"", "").replace("'", "")
        enc_sources = (masked,) if candidate == masked else (masked, candidate)
        for enc_src in enc_sources:
            for match in _ENC_VALUE_RE.finditer(enc_src):
                if len(match[1]) > 266_668:
                    return "编码命令超过安全检查上限"
                try:
                    inner = base64.b64decode(match[1], validate=True).decode("utf-16-le")
                except (ValueError, UnicodeError):
                    return "无法校验编码命令"
                if len(inner) > 100_000:
                    return "编码命令超过安全检查上限"
                reason = _inspect_command(inner, depth + 1)
                if reason:
                    return reason
        if _disk_invocation(masked) or _disk_invocation(candidate):
            return '拒绝破坏性磁盘操作'
        revealed = _reveal_substitutions(candidate)
        revealed_masked = _reveal_substitutions(masked)
        for text in (revealed_masked, revealed, re.sub(r'[()]', ' ', revealed)):
            git_reason = _git_dangerous_reason(text)
            if git_reason:
                return git_reason
        for text in (revealed, re.sub(r'[()]', ' ', revealed)):
            for pattern, reason in _PATTERNS:
                if pattern.search(text):
                    return reason
    return None
