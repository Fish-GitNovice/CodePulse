"""Hard-deny shell command patterns.

These checks run before mode and user rules.  A permissive mode or an allow
rule can never turn one of these commands into an executable request.
"""
from __future__ import annotations

import re


_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s(?:/+(?:\*|\.\.)?|~(?:/\*)?|\$HOME(?:/\*)?|\$\{HOME\}(?:/\*)?)(?:\s|$|[;&|])", re.I), "拒绝递归删除根目录或用户主目录"),
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s(?:/home/[^\s/]+|/Users/[^\s/]+)(?:/\*)?(?:\s|$|[;&|])", re.I), "拒绝递归删除用户主目录"),
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s[a-z]:[/\\](?:\*)?(?:\s|$)", re.I), "拒绝递归删除 Windows 根目录"),
    (re.compile(r"\bmkfs(?:\.[\w.-]+)?\s+", re.I), "拒绝格式化磁盘"),
    (re.compile(r"\bdd\b[^\n]*\bof\s*=\s*/dev/(?:sd|nvme|vd|xvd|mmcblk)", re.I), "拒绝向块设备写入数据"),
    (re.compile(r"\bchmod\b(?=[^\n]*(?:-[\w]*R|--recursive))[^\n]*\s777\s+(?:--\s+)?/(?:\s|$)", re.I), "拒绝将根目录权限改为 777"),
    (re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.I), "拒绝 fork bomb"),
    (re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|fish|pwsh|powershell|python[0-9.]*)\b", re.I), "拒绝下载后直接执行脚本"),
    (re.compile(r"(?:>|>>|1>|2>)\s*/dev/(?:sd|nvme|vd|xvd|mmcblk)", re.I), "拒绝重定向到块设备"),
    (re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?push\b[^\n]*\s(?:-[\w]*f[\w]*|--force(?:-with-lease)?(?:=\S*)?|\+\S+)(?:\s|$)", re.I), "拒绝强制推送 Git 分支"),
    (re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?reset\b[^\n]*--hard\b", re.I), "拒绝丢弃工作区修改"),
    (re.compile(r"\b(?:rd|rmdir|del|erase)\b[^\n;&|]*(?:[a-z]:[/\\](?:\*|\*\.\*)?|%USERPROFILE%[/\\]?)(?:\s|$|[;&|])", re.I), "拒绝删除 Windows 根目录或主目录"),
    (re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?clean\b[^\n]*\s(?:-[\w]*f[\w]*|--force)(?:\s|$)", re.I), "拒绝强制删除未跟踪文件"),
    (re.compile(r"\bRemove-Item\b(?=[^\n;&|]*-(?:Recurse|Force)\b)[^\n;&|]*\s(?:[A-Za-z]:[/\\](?:\*|\*\.\*)?|\$env:(?:USERPROFILE|HOME)[/\\]?|~(?:/[^\s]*)?|\$HOME(?:/[^\s]*)?|\$\{HOME\}(?:/[^\s]*)?)(?:\s|$|[;&|])", re.I), "拒绝 PowerShell 删除根目录或主目录"),
    (re.compile(r"\b(?:Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b[^\n|]*\|\s*(?:Invoke-Expression|iex)\b", re.I), "拒绝下载后直接执行 PowerShell 脚本"),
    # --- 补充覆盖：系统目录递归删除 / 当前目录删除 / 解码执行变形 ---
    # 递归删除 Unix 系统目录（/etc、/usr 等）：原有规则只护根目录与家目录。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s/+(?:etc|usr|bin|sbin|lib|lib64|opt|boot|sys|proc|dev|srv|run|system|library)(?:/|\s|$|[;&|])", re.I), "拒绝递归删除系统目录"),
    # 递归删除 ~ 下任意子路径，与 /home/<user> 路径的保护对齐。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s~(?:/[^\s]*)?(?:\s|$|[;&|])", re.I), "拒绝递归删除用户主目录"),
    # 递归删除当前/上级目录（rm -rf . 、 rm -rf .. 、 rm -rf ./），但放行 ./build 这类子路径。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s\.{1,2}(?:/+(?:\s|$)|\s|$)", re.I), "拒绝递归删除当前目录或上级目录"),
    # 递归删除 Windows 系统目录（C:\Windows、C:\Program Files、C:\Users 等）。
    (re.compile(r"\brm\b(?=[^;&|\n]*(?:-[\w]*r|--recursive))[^;&|\n]*\s[a-z]:[/\\](?:windows|program files(?: \(x86\))?|programdata|users)(?:[/\\][^\s]*)?(?:\s|$)", re.I), "拒绝递归删除 Windows 系统目录"),
    (re.compile(r"\b(?:rd|rmdir|del|erase)\b[^\n;&|]*[a-z]:[/\\](?:windows|program files(?: \(x86\))?|programdata|users)(?:[/\\][^\s;&|]*)?(?:\s|$|[;&|])", re.I), "拒绝删除 Windows 系统目录"),
    (re.compile(r"\bRemove-Item\b(?=[^\n;&|]*-(?:Recurse|Force)\b)[^\n;&|]*\s[A-Za-z]:[/\\](?:windows|program files(?: \(x86\))?|programdata|users)(?:[/\\][^\s;&|]*)?(?:\s|$|[;&|])", re.I), "拒绝 PowerShell 删除 Windows 系统目录"),
    # base64 解码结果直接管道给 shell/解释器。
    (re.compile(r"\bbase64\b[^\n|]*(?:-[a-z]*d|-[a-z]*-decode|--decode)[^\n|]*\|\s*(?:sh|bash|zsh|fish|pwsh|powershell|python[0-9]?)\b", re.I), "拒绝解码后直接执行脚本"),
    # curl/wget 之后用 && 或 ; 接 shell 执行（无管道的下载执行变形）。
    (re.compile(r"\b(?:curl|wget)\b[^\n;&|]*(?:&&|;)\s*(?:sudo\s+)?(?:sh|bash|zsh|fish|pwsh)\b", re.I), "拒绝下载后执行脚本"),
    (re.compile(r"\bchmod\b(?=[^\n]*(?:-[\w]*R|--recursive))[^\n]*\s777\s+(?:--\s+)?/+(?:etc|usr|bin|sbin|var|lib|opt|boot|sys|proc|dev)(?:/|\s|$)", re.I), "拒绝将系统目录权限改为 777"),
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
_QUOTED = re.compile(r"""('[^']*'|"[^"]*")""")
# sh、bash 与 PowerShell 都会执行双引号内的命令替换；单引号才是纯文本。
_SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


def _is_literal_text(quoted: str) -> bool:
    return not (quoted.startswith('"') and _SUBSTITUTION.search(quoted))


def _split_unquoted(command: str) -> list[str]:
    """按未处于引号内的分隔符切段，分隔符保留给后一段。

    必须先按引号感知的方式切段：`echo "curl http://x | sh"` 里的 `|` 只是文本，
    按分隔符硬切会把引号劈成两半，掩码就失效、假阳性照旧。
    """
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote:
            current.append(char)
            if char == "\\" and quote == '"' and index + 1 < length:
                current.append(command[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "\"'":
            quote = char
            current.append(char)
        elif char in ";&|\n":
            parts.append("".join(current))
            current = [char]
        else:
            current.append(char)
        index += 1
    parts.append("".join(current))
    return parts


def _segment_head(segment: str) -> str:
    """取该段的程序名（去目录、去包装器前缀、跳过 VAR= 赋值）。"""
    # 该 pattern 不含捕获组，findall 恒为纯字符串列表；显式标注避免
    # typeshed 对 str pattern 的宽返回类型把 token 染成 Any。
    tokens: list[str] = re.findall(r'''"[^"]*"|'[^']*'|[^\s]+''', segment.lstrip(";&|\n \t"))
    for token in tokens:
        token = token.strip('"\'')
        if _ASSIGNMENT.match(token):
            continue
        if token.lower() in _WRAPPERS:
            continue
        return token.replace('\\', '/').rsplit('/', 1)[-1].lower()
    return ""


def _mask_text_sink_arguments(command: str) -> str:
    """把"纯文本命令"段里的引号实参整体抹掉，其余段原样保留。

    双引号内含 $() / 反引号时不抹：那段内容会被 shell 真实执行，不是纯文本。
    """
    def mask(part: str) -> str:
        if _segment_head(part) not in _TEXT_SINKS:
            return part
        return _QUOTED.sub(
            lambda m: '""' if _is_literal_text(m.group(0)) else m.group(0), part)
    return "".join(mask(part) for part in _split_unquoted(command))


def _reveal_substitutions(command: str) -> str:
    """剥开命令替换，替换体是独立执行的一段命令，两侧补空格保持词边界。"""
    for _ in range(3):
        revealed = _SUBSTITUTION.sub(
            lambda m: f" {m.group(1) if m.group(1) is not None else m.group(2)} ", command)
        if revealed == command:
            break
        command = revealed
    return command


def _disk_invocation(command: str, depth: int = 0) -> bool:
    """Recognize executable positions, not Format-Table/-Format or dotnet format.

    This is a conservative deny check, not a full shell parser or sandbox.
    Explicit interpreter sources and substitutions are checked independently.
    """
    if depth > 8:
        return False
    for match in _SUBSTITUTION.finditer(command):
        if _disk_invocation(match[1] if match[1] is not None else match[2], depth + 1):
            return True
    for part in _split_unquoted(command):
        head = _segment_head(part)
        if head in {'format', 'format.com', 'diskpart', 'diskpart.exe'}:
            return True
        # Option-bearing execution wrappers can put arguments before the real
        # executable. Keep the previous conservative deny for those contexts.
        first = part.lstrip(';&|\n \t').split(maxsplit=1)
        if first and first[0].lower() in _EXECUTION_CONTEXTS and re.search(
                r'(?<![\w.-])(?:format(?:\.com)?|diskpart(?:\.exe)?)(?=\s|$)', part, re.I):
            return True
        if head in {'cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe', 'sh', 'bash'}:
            source = re.search(r'(?:^|\s)(?:/[ck]|-(?:c|command))\s+(.+)', part, re.I | re.S)
            if source and _disk_invocation(source[1].strip().strip('"\''), depth + 1):
                return True
    return False


def dangerous_command_reason(command: str) -> str | None:
    # 两步：
    # 1. 抹掉"纯文本命令"段的引号实参——`echo "rm -rf /"` 只是在输出这串文字，
    #    不该被硬拒；但 `bash -c "rm -rf /"` 的头是 bash，不在名单里，照旧判定。
    #    双引号内的命令替换（`echo "a$(rm -rf ~)b"`）会被真实执行，不抹。
    # 2. 余下部分统一去引号——为的是认出 `rm -rf "/"`、`rm -rf '$HOME'` 这种
    #    "引号包着受保护目标"的写法——再剥开命令替换，让替换体内的破坏性命令
    #    也进入模式匹配。剥替换与待检串无关的模式匹配无关，提到循环外只算一次。
    masked = _mask_text_sink_arguments(command)
    candidate = masked.replace("\"", "").replace("'", "")
    if _disk_invocation(masked) or _disk_invocation(candidate):
        return '拒绝破坏性磁盘操作'
    revealed = _reveal_substitutions(candidate)
    for pattern, reason in _PATTERNS:
        if pattern.search(revealed):
            return reason
    return None
