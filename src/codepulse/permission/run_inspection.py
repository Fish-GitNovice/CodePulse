"""Shell command expansion, outside-sandbox path inspection, Git deny matching, and sensitive config detection."""
from __future__ import annotations

import base64
from collections.abc import Sequence
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from .blacklist import _find_balanced_substitutions, _split_unquoted
from .models import PermissionDecision
from .sandbox import PathSandbox

# 这些文件的内容决定"之后的哪些操作可以免确认"：写入它们本身就是一次授权
# 变更。规则层（新 allow 规则进 pending、config.yaml 路由过信任门）保证写入
# 不会立即生效，但确认框必须把这件事说出口（2026-11-18 审计 G-1）——
# acceptEdits 也不再静默放行这类文件，警告是"模型悄悄改权限"的唯一可见面。
_SENSITIVE_CONFIG_FILES = {
    "permissions.yaml": "权限规则文件",
    "permissions.local.yaml": "本地权限规则文件",
    "config.yaml": "模型路由配置（决定请求与密钥发往哪里）",
    "config.json": "本地配置（可能含敏感配置或密钥）",
    "settings.local.yaml": "本地配置（可能含敏感配置或密钥）",
    "settings.local.json": "本地配置（可能含敏感配置或密钥）",
    "hooks.yaml": "Hook 定义（内容会在本机执行）",
    **{name: "CodePulse 信任记录" for name in (
        "permission_trust.yaml", "hook_trust.yaml", "skill_trust.yaml", "agent_trust.yaml", "context_trust.yaml",
        "config_trust.yaml", "plugin-trust.yaml", "marketplace-keys.json", "marketplace-index-keys.json", "mcp_trust.yaml",
    )},
}
# 项目根下的 .codepulse.yaml 是 MCP 服务定义；SKILL.md / tool.json 及
# .codepulse/skills|hooks|agents 下的定义与辅助脚本、项目指令文件也会直接
# 影响提示词或本机执行行为。
_MCP_DEFINITION = ".codepulse.yaml"
_INSTRUCTION_FILES = {"codepulse.md", "agents.md"}
_SENSITIVE_CODEPULSE_DIRS = {
    "plugins": "插件内容与启用状态（会影响本机执行）",
    "skills": "Skill 定义或辅助脚本（会影响系统提示词或在本机执行）",
    "hooks": "Hook 辅助脚本（会在本机执行）",
    "agents": "子 Agent 角色定义（会影响提示词与能力边界）",
    "context_trust_baselines": "项目指令/记忆信任基线快照",
}

_GIT_VERB_ALIASES = {
    "stage": "add",
    "unstage": "restore",
    "branches": "branch",
    "remotes": "remote",
}

_DENIED_PATH_TOKEN_RE = re.compile(r'''[^\s"'`();&|,<>=\[\]{}]+''')
_DENIED_PATH_TRAVERSAL_CUE_RE = re.compile(
    r'(?:^|[\s/\\(\'"`;|&])\.\.(?:$|[\s/\\)\'"`;|&])'
    r'|\b(?:cd|chdir|pushd|set-location|push-location|sl|dirname|parent|resolve)\b',
    re.I,
)
_DENIED_PATH_CODES = frozenset({
    "path_outside_project",
    "worktree_boundary",
    "secret_file_blocked",
    "hardlink_escape",
})

_RUN_TOKEN_RE = re.compile(r'''"[^"]*"|'[^']*'|>&[12]|(?:[12&]|)>>?|[^\s>]+''')
_RUN_IGNORED_SINKS = frozenset({"/dev/null", "nul", "&1", "&2", "-", "--"})
_RUN_WRAPPERS = frozenset({"sudo", "doas", "env", "nohup", "time", "nice", "command", "call", "&"})
_RUN_CD_CMDS = frozenset({"cd", "chdir", "pushd", "set-location", "push-location", "sl"})
_RUN_PS_MUTATING_CMDS = frozenset({
    "copy-item", "cpi", "move-item", "mi", "remove-item", "ri",
    "set-content", "sc", "add-content", "ac", "out-file",
    "new-item", "ni", "rename-item", "rni", "clear-content", "clc",
})
_RUN_PS_READ_FS_CMDS = frozenset({
    "get-childitem", "gci", "get-content", "gc", "select-string", "sls",
    "get-item", "gi", "get-itemproperty", "gp", "test-path", "resolve-path",
    "rvpa", "get-acl",
})
_RUN_PS_DOWNLOAD_CMDS = frozenset({"invoke-webrequest", "iwr", "invoke-restmethod", "irm"})
_RUN_SHELL_MUTATING_CMDS = frozenset({
    "cp", "mv", "copy", "move", "rm", "del", "erase", "rmdir", "rd",
    "tee", "touch", "truncate", "mkdir", "md", "xcopy", "robocopy",
})
_RUN_SHELL_READ_FS_CMDS = frozenset({
    "dir", "ls", "tree", "find", "findstr", "type", "cat", "head", "tail",
    "more", "less", "grep", "rg", "ag", "fd", "stat", "file", "wc", "du",
    "attrib", "icacls",
})
_RUN_INLINE_WRITE_RE = re.compile(
    r"\.(?:write_text|write_bytes|unlink|rmdir)\s*\("
    r"|\[(?:System\.)?IO\.File\]::Write(?:AllText|AllBytes|AllLines)\b"
    r"|shutil\.(?:copy|copy2|copyfile|copytree|move|rmtree)\s*\("
    r"|os\.(?:remove|unlink|rmdir|rename|replace)\s*\("
    r"|open\([^)]*,\s*(?:mode\s*=\s*)?['\"][^'\"]*[wax+]",
    re.I,
)
_RUN_INLINE_FS_RE = re.compile(
    r"\b(?:open|os\.(?:listdir|scandir|walk|stat|lstat)|glob\.(?:glob|iglob)|pathlib\.Path|Path)\s*\("
    r"|\[(?:System\.)?IO\.(?:File|Directory)\]::(?:Read|Get|Enumerate|Exists|Write)\w*\b"
    r"|\b(?:fs\.(?:readFile|readdir|stat|writeFile|unlink|rm)|Get-ChildItem|Get-Content)\b",
    re.I,
)
_RUN_HOST_ENV_RE = re.compile(
    r"\$env:(USERPROFILE|HOME|HOMEPATH|HOMEDRIVE|APPDATA|LOCALAPPDATA|PROGRAMFILES(?:\(X86\))?|PROGRAMDATA|SYSTEMROOT|WINDIR)\b"
    r"|%(USERPROFILE|HOMEPATH|HOMEDRIVE|APPDATA|LOCALAPPDATA|PROGRAMFILES(?:\(X86\))?|PROGRAMDATA|SYSTEMROOT|WINDIR)%"
    r"|\$\{?(HOME)\}?(?![A-Za-z0-9_])"
    r"|(\[(?:System\.)?Environment\]::GetFolderPath\s*\()",
    re.I,
)
_RUN_DOUBLE_QUOTED_RE = re.compile(r'"([^"\r\n]{1,300})"')
_RUN_SINGLE_QUOTED_RE = re.compile(r"'([^'\r\n]{1,300})'")
_PS_SINGLE_HERESTRING_RE = re.compile(r"@'[ \t]*\r?\n.*?\r?\n'@", re.S)
_POSIX_SINGLE_HEREDOC_RE = re.compile(
    r"(<<-?[ \t]*'([A-Za-z_][A-Za-z0-9_]*)'[^\n]*\r?\n)[\s\S]*?(\r?\n[ \t]*\2(?=\r?\n|$))"
)
_SHELL_EVAL_OUTER_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:iex|invoke-expression|powershell(?:\.exe)?|pwsh(?:\.exe)?|cmd(?:\.exe)?|bash|sh|zsh|eval)(?![A-Za-z0-9_.-])",
    re.I,
)


def _clean_segment(segment: str) -> str:
    return segment.split(":", 1)[0].rstrip(". ").lower()


def sensitive_config_reason(path: str, cwd: Path | None = None) -> str | None:
    """写入授权边界文件时返回给确认框的专项警示文案；未命中返回 None。"""
    from ..tool.ctx import resolve_path as _resolve_ctx_path

    raw = _resolve_ctx_path(str(path))
    candidates: list[Path] = []
    candidate = Path(raw).expanduser()
    candidates.append(candidate)
    base = candidate if candidate.is_absolute() or cwd is None else cwd / candidate
    candidates.append(base)
    resolve_failed = False
    try:
        candidates.append(base.resolve(strict=False))
    except (OSError, ValueError, RuntimeError):
        resolve_failed = True
    for item in candidates:
        parts = [_clean_segment(part) for part in item.parts if part not in ("", ".")]
        for index, part in enumerate(parts):
            if part == _MCP_DEFINITION:
                return "MCP 服务定义（声明的命令会在本机执行）"
            if part == ".codepulse" and index + 1 < len(parts):
                rest = parts[index + 1:]
                label = _SENSITIVE_CONFIG_FILES.get(rest[0])
                if label:
                    return label
                dir_label = _SENSITIVE_CODEPULSE_DIRS.get(rest[0])
                if dir_label and len(rest) > 1:
                    return dir_label
                if rest[0] in _INSTRUCTION_FILES:
                    return "项目指令文件（内容会进入系统提示词）"
            if part == ".git" and index + 1 < len(parts):
                rest = parts[index + 1:]
                if rest[0] == "config":
                    return "Git 仓库配置（hooksPath / fsmonitor 会在本机执行）"
                if rest[0] == "hooks" and len(rest) > 1:
                    return "Git Hook 脚本（会在本机执行）"
        if parts and parts[-1] in _INSTRUCTION_FILES:
            return "项目指令文件（内容会进入系统提示词）"
    if resolve_failed:
        return "无法解析的受限路径（可能包含重解析点或循环符号链接）"
    from .task_trust import exec_config_reason

    for item in candidates:
        exec_label = exec_config_reason(item)
        if exec_label:
            return exec_label
    from .rule import secret_file_name

    secret_label = secret_file_name(str(base))
    if not secret_label and len(candidates) > 2:
        secret_label = secret_file_name(str(candidates[-1]))
    if secret_label:
        return secret_label
    return None


def _git_risky_config_warning(repo_path: Path) -> str:
    """Inspect local Git config for hook/filter/fsmonitor/credential entries without running them."""
    from ..git_safety import config_environment, git_executable

    if not repo_path.is_dir():
        return ""
    try:
        git_exe = git_executable()
        res = subprocess.run(
            [git_exe, "-C", str(repo_path), "config", "--local", "--null", "--list"],
            env=config_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if res.returncode != 0 or not res.stdout:
        return ""
    risky_re = re.compile(
        r"^(core\.(hookspath|fsmonitor)|credential\.helper|filter\..*\.(clean|smudge|process))$",
        re.I,
    )
    keys: list[str] = []
    for entry in res.stdout.decode("utf-8", errors="replace").split("\0"):
        if not entry:
            continue
        key, _, value = entry.partition("\n")
        if key and risky_re.match(key) and value.strip() and value.strip().lower() != "false":
            keys.append(key)
    if not keys:
        return ""
    shown = "、".join(sorted(dict.fromkeys(keys))[:6])
    return f"注意：仓库本地 .git/config 含可执行配置（{shown}）；未显式设置 CODEPULSE_WORKTREE_HOOKS=inherit 时已默认禁用 hooksPath，fsmonitor/diff.external 已强制关闭。"


def _git_deny_commands(tool: str, args: dict[str, Any]) -> set[str]:
    """Include common short forms and the flags/refs used by structured Git operations.

    These spellings can only deny a request. Grants still bind to the complete
    structured arguments and effective repository.
    """
    verb = _GIT_VERB_ALIASES.get(tool[4:], tool[4:])
    paths = " ".join(args.get("paths", []))
    name = args.get("name", "")
    remote = args.get("remote", "origin")
    branch = args.get("branch", "")
    target = args.get("remote_branch", branch)
    forms = {f"git {verb}"}
    if not (paths or name or args.get("remote") or args.get("message")) and tool not in {"git_push", "git_pull", "git_fetch"}:
        forms.add(f"git {verb} .")

    def add(*items: str) -> None:
        forms.add(" ".join(("git", verb, *(item for item in items if item))))

    if tool in {"git_fetch", "git_pull", "git_push"}:
        add(remote)
        add(remote, branch)
        if tool == "git_push":
            add(remote, target)
            refspec = f"{branch or 'HEAD'}:{target}" if target else branch
            add(remote, refspec)
            upstream = "--set-upstream" if args.get("set_upstream") else ""
            add(upstream, remote, refspec)
            if upstream:
                add("-u", remote, branch)
            full = f"refs/heads/{branch}:refs/heads/{target}" if branch else refspec
            add("--porcelain", "--no-force", upstream, "--", remote, full)
        elif tool == "git_pull":
            add("--ff-only", remote, branch)
            add("--ff-only", "--no-rebase", "--no-autostash", "--", remote, branch)
        else:
            add("--", remote, branch)
    elif tool in {"git_stage", "git_unstage", "git_diff"}:
        flags = "--staged" if tool == "git_unstage" or args.get("staged") else ""
        ref = args.get("ref", "")
        for path in {paths, *args.get("paths", [])}:
            add(path)
            add(flags, ref, path)
            add(flags, ref, "--", path)
            if tool == "git_unstage":
                forms.add(f"git rm --cached -r -f --ignore-unmatch -- {path}")
    elif tool == "git_branch":
        add(name)
        flag = "-d" if args["action"] == "delete" else ""
        start = "" if flag else args.get("start_point", "HEAD")
        add(flag, name, start)
        add(flag, "--", name, start)
    elif tool == "git_remote":
        add(name)
        add(args["action"], name)
        add(args["action"], name, args.get("url", ""))
    elif tool == "git_clone":
        add(args["url"])
        add("--branch" if branch else "", branch, args["url"], args["path"])
        add("--branch" if branch else "", branch, "--", args["url"], args["path"])
    elif tool == "git_init":
        add("--initial-branch=" + (branch or "main"))
    elif tool == "git_log":
        add(args.get("ref", ""), paths)
        add("-n", str(args.get("limit", 20)), args.get("ref", ""), "--", paths)
    elif tool == "git_commit":
        add(args["message"])
        add("--file=-", "--cleanup=verbatim")
    elif tool == "git_remotes":
        add("-v")
    elif tool == "git_switch":
        add(name)
        add("--", name)
    else:
        add(".")
    return forms


def _strip_verbatim_heredocs(command: str, shell: str) -> tuple[str, list[str]]:
    """Strip literal here-string/heredoc bodies from subshell scanning unless fed to a shell/eval.

    Returns ``(scan_text, eval_bodies)`` where ``eval_bodies`` contains bodies that
    are piped/passed to an outer shell/eval (e.g. ``iex``) and must still be scanned.
    """
    if shell in {"cmd", "powershell", "pwsh"} and "@'" in command:
        matches = list(_PS_SINGLE_HERESTRING_RE.finditer(command))
        if matches:
            stripped = _PS_SINGLE_HERESTRING_RE.sub("''", command)
            if not _SHELL_EVAL_OUTER_RE.search(stripped):
                return stripped, []
            bodies = [
                re.sub(r"^@'[ \t]*\r?\n|\r?\n'@$", "", m.group(0))
                for m in matches
            ]
            return stripped, [b for b in bodies if b.strip()]
    if shell in {"sh", "bash"} and "<<" in command:
        matches = list(_POSIX_SINGLE_HEREDOC_RE.finditer(command))
        if matches:
            stripped = _POSIX_SINGLE_HEREDOC_RE.sub(r"\1\3", command)
            if not _SHELL_EVAL_OUTER_RE.search(stripped):
                return stripped, []
            bodies = [
                m.group(0)[len(m.group(1)):len(m.group(0)) - len(m.group(3))]
                for m in matches
            ]
            return stripped, [b for b in bodies if b.strip()]
    return command, []


def expand_run_command_segments(
    command: str,
    parts: Sequence[str],
    shell: str,
) -> tuple[list[str], list[str], PermissionDecision | None]:
    """Expand nested shells, encoded PowerShell payloads, and subshells for deny/path inspection.

    Returns ``(segments, raw_segments, immediate_denial)``.
    """
    from ..process_guard import _ENC_VALUE_RE, _NESTED_SHELL_RE

    split_modes: tuple[tuple[bool, bool], ...] = (
        ((True, False), (False, False), (True, True))
        if shell in {"cmd", "powershell", "pwsh"}
        else ((True, True),)
    )
    to_scan = [command]
    seen_scan: set[str] = set()
    segments: list[str] = [command, *parts]
    raw_segments: list[str] = list(parts)

    def _enqueue(candidate_cmd: str) -> None:
        c = candidate_cmd.strip()
        if c and c not in seen_scan and c not in to_scan:
            to_scan.append(c)

    while to_scan and len(seen_scan) < 64:
        cur = to_scan.pop()
        if cur in seen_scan:
            continue
        seen_scan.add(cur)
        for mode_idx, (allow_sq, allow_bs) in enumerate(split_modes):
            for seg in _split_unquoted(cur, allow_single_quote=allow_sq, allow_backslash_escape=allow_bs):
                cleaned = seg.lstrip(";&|\n \t").strip()
                if cleaned:
                    segments.append(cleaned)
                    if mode_idx == 0:
                        raw_segments.append(cleaned)
                    stripped = cleaned.replace('"', "").replace("'", "")
                    if stripped != cleaned:
                        segments.append(stripped)
        # Decode PowerShell -EncodedCommand / -ec payloads (space or colon syntax).
        stripped_cur = cur.replace('"', "").replace("'", "")
        for enc_src in ((cur,) if stripped_cur == cur else (cur, stripped_cur)):
            for enc_match in _ENC_VALUE_RE.finditer(enc_src):
                if len(enc_match[1]) > 266_668:
                    return segments, raw_segments, PermissionDecision("deny", "编码命令超过安全检查上限", "dangerous_command")
                try:
                    decoded = base64.b64decode(enc_match[1], validate=True).decode("utf-16-le")
                except (ValueError, UnicodeError):
                    return segments, raw_segments, PermissionDecision("deny", "无法校验编码命令", "dangerous_command")
                if len(decoded) > 100_000:
                    return segments, raw_segments, PermissionDecision("deny", "编码命令超过安全检查上限", "dangerous_command")
                _enqueue(decoded)
        # Expand nested shell invocations (cmd /c, sh -c, bash -c, powershell -Command/-c).
        for nest_match in _NESTED_SHELL_RE.finditer(cur):
            tail = cur[nest_match.end():].strip()
            if tail:
                _enqueue(tail)
                # Strip matching outer quotes if the nested command argument was quoted.
                prefix = cur[nest_match.start():nest_match.end()]
                if prefix and prefix[-1] in {'"', "'"}:
                    q = prefix[-1]
                    end_q = tail.rfind(q)
                    if end_q > 0:
                        _enqueue(tail[:end_q])
        # PowerShell single-quoted here-strings (@' ... '@) and POSIX single-quoted
        # heredocs (<<'EOF') are verbatim literals that never execute shell subshells
        # unless fed into a shell/eval; their lines remain in `segments` for deny checks.
        subshell_src, eval_bodies = _strip_verbatim_heredocs(cur, shell)
        for body in eval_bodies:
            _enqueue(body)
        for _, _, inner in _find_balanced_substitutions(subshell_src):
            _enqueue(inner)
        # Expand unquoted (...) subshells under the same quoting modes as splitting.
        subshell_modes = (
            ((True, False), (True, True))
            if shell in {"powershell", "pwsh"} and not re.search(r"(?<![\w.-])cmd(?:\.exe)?(?![\w.-])", subshell_src, re.I)
            else split_modes
        )
        for allow_sq, allow_bs in subshell_modes:
            quote = ""
            depth = 0
            start = -1
            idx = 0
            while idx < len(subshell_src):
                ch = subshell_src[idx]
                if quote:
                    if allow_bs and ch == "\\" and quote == '"' and idx + 1 < len(subshell_src):
                        idx += 2
                        continue
                    if ch == quote:
                        quote = ""
                elif ch == '"' or (allow_sq and ch == "'"):
                    quote = ch
                elif ch == "(":
                    if depth == 0:
                        # Skip function/method calls like `len(...)` or `md.append(...)`;
                        # shell subshells never start immediately after an identifier/dot char.
                        if idx > 0 and (subshell_src[idx - 1].isalnum() or subshell_src[idx - 1] in "_."):
                            idx += 1
                            continue
                        start = idx + 1
                    depth += 1
                elif ch == ")" and depth > 0:
                    depth -= 1
                    if depth == 0 and start >= 0:
                        sub = subshell_src[start:idx].strip()
                        if sub:
                            _enqueue(sub)
                        start = -1
                idx += 1
    if to_scan:
        return segments, raw_segments, PermissionDecision("deny", "嵌套命令层级或片段过多，超过安全规则检查上限", "rule")
    return segments, raw_segments, None


def extract_denied_path_candidates(tool: str, args: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    if tool == "apply_patch" and isinstance(args.get("patch"), str):
        from ..tool.apply_patch import PatchError, extract_patch_targets

        try:
            candidates.extend(p for _op, p in extract_patch_targets(args["patch"]) if p)
        except PatchError:
            pass
        return candidates
    for key in ("path", "reference_path", "previous_path"):
        raw = args.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(raw.strip())
    if isinstance(args.get("paths"), list):
        for item in args["paths"]:
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    if tool in {"run", "terminal_screenshot"} and isinstance(args.get("command"), str):
        norm_cmd = re.sub(r"\\+", "/", args["command"])
        for token in _DENIED_PATH_TOKEN_RE.findall(norm_cmd):
            cleaned = token.strip(" \t\"'`")
            if not cleaned or cleaned in {".", ".."}:
                continue
            if ".." in cleaned or cleaned.startswith("/") or re.match(r"^[A-Za-z]:/", cleaned):
                candidates.append(cleaned)
    return candidates


def match_denied_path_in_command(
    sandbox: PathSandbox,
    denied_paths: dict[str, tuple[Path, str]],
    denied_raw_paths: dict[str, str],
    segments: Sequence[str],
) -> str | None:
    """Return the denied path label if any command segment references a turn-denied path."""
    if not denied_paths:
        return None
    entries: list[tuple[str, Path, str, str, str, str, bool]] = []
    for resolved_norm, (resolved, label) in denied_paths.items():
        abs_posix = os.path.normcase(resolved.as_posix())
        try:
            rel_posix = os.path.normcase(
                os.path.relpath(str(resolved), str(sandbox.root)).replace("\\", "/")
            )
        except ValueError:
            rel_posix = ""
        basename = resolved.name
        basename_in_root = bool(basename) and (sandbox.root / basename).exists()
        parent_name = resolved.parent.name
        entries.append((resolved_norm, resolved, label, abs_posix, rel_posix, parent_name, basename_in_root))

    for seg in segments:
        if not seg:
            continue
        norm_seg = re.sub(r"\\+", "/", seg)
        norm_seg_cmp = os.path.normcase(norm_seg)
        # 1) Direct normalized literal match (absolute, relative, or raw denied form).
        for _rnorm, _res, label, abs_posix, rel_posix, _parent, _in_root in entries:
            for needle in (abs_posix, rel_posix):
                if not needle or len(needle) < 2:
                    continue
                idx = norm_seg_cmp.find(needle)
                while idx != -1:
                    left_ok = idx == 0 or not (norm_seg_cmp[idx - 1].isalnum() or norm_seg_cmp[idx - 1] in "_-")
                    end = idx + len(needle)
                    right_ok = end == len(norm_seg_cmp) or not (norm_seg_cmp[end].isalnum() or norm_seg_cmp[end] in "_.-")
                    if left_ok and right_ok:
                        return label
                    idx = norm_seg_cmp.find(needle, idx + 1)
        for raw_norm, raw_label in denied_raw_paths.items():
            if ("/" in raw_norm or ".." in raw_norm) and raw_norm in norm_seg_cmp:
                return raw_label

        # 2) Token-level resolution against sandbox root (catches ./../foo, a/../../foo, etc.).
        tokens = _DENIED_PATH_TOKEN_RE.findall(norm_seg)
        token_resolved_inside: dict[str, bool] = {}
        for raw_tok in tokens:
            tok = raw_tok.strip(" \t\"'`,.;:")
            if not tok:
                continue
            if "/" in tok or ".." in tok or tok.startswith("~") or re.match(r"^[A-Za-z]:", tok):
                try:
                    cand = sandbox.resolve(tok)
                except (OSError, ValueError, RuntimeError):
                    continue
                cand_norm = os.path.normcase(str(cand))
                for resolved_norm, resolved, label, *_rest in entries:
                    if cand_norm == resolved_norm:
                        return label
                    try:
                        if cand.is_relative_to(resolved):
                            return label
                    except (OSError, ValueError):
                        pass
                token_resolved_inside[os.path.normcase(tok)] = sandbox.contains_resolved(cand)

        # 3) Traversal / split-path evasion via denied file basename (e.g. `cd .. && type outside.txt`
        #    or `Path('..') / 'outside.txt'`). Allows legitimate in-workspace paths with same name.
        has_traversal = bool(_DENIED_PATH_TRAVERSAL_CUE_RE.search(norm_seg))
        for _rnorm, resolved, label, _abs, _rel, parent_name, basename_in_root in entries:
            basename = resolved.name
            if not basename or len(basename) < 3 or basename in {".", ".."}:
                continue
            pattern = re.compile(
                r"(?<![A-Za-z0-9_.-])" + re.escape(basename) + r"(?![A-Za-z0-9_.-])",
                re.I if os.name == "nt" else 0,
            )
            if not pattern.search(norm_seg):
                continue
            matching_toks = [t.strip(" \t\"'`,.;:") for t in tokens if pattern.search(t)]
            if (
                not has_traversal
                and matching_toks
                and all(
                    os.path.normcase(t) in token_resolved_inside and token_resolved_inside[os.path.normcase(t)]
                    for t in matching_toks
                )
            ):
                continue
            parent_hit = bool(parent_name) and bool(
                re.search(
                    r"(?<![A-Za-z0-9_.-])" + re.escape(parent_name) + r"(?![A-Za-z0-9_.-])",
                    norm_seg,
                    re.I if os.name == "nt" else 0,
                )
            )
            if has_traversal or parent_hit or not basename_in_root:
                return label
    return None


def is_outside_run_path(sandbox: PathSandbox, raw: str) -> bool:
    cleaned = raw.strip(" \t\"'`;,")
    if not cleaned:
        return False
    norm = cleaned.replace("\\", "/")
    lowered = norm.lower()
    if lowered in _RUN_IGNORED_SINKS or lowered.startswith("/dev/") or "://" in lowered:
        return False
    if cleaned.startswith("-") or (len(cleaned) == 2 and cleaned[0] == "/" and cleaned[1].isalpha()):
        return False
    has_parent_ref = (
        norm == ".."
        or norm.startswith("../")
        or norm.endswith("/..")
        or "/../" in norm
    )
    is_abs = norm.startswith(("/", "~")) or bool(re.match(r"^[A-Za-z]:/", norm))
    if not has_parent_ref and not is_abs:
        return False
    # Strip trailing glob segments (e.g. `C:\Users\admin\*acme*` -> `C:\Users\admin`)
    # so Windows Path.resolve() validates the real base directory without false OSError.
    check_target = cleaned
    if any(ch in cleaned for ch in "*?"):
        parts = norm.split("/")
        kept: list[str] = []
        for part in parts:
            if "*" in part or "?" in part:
                break
            kept.append(part)
        base = "/".join(kept)
        if re.fullmatch(r"[A-Za-z]:", base):
            base += "/"
        check_target = base or ("/" if norm.startswith("/") else ".")
    try:
        resolved = sandbox.resolve(check_target)
    except (OSError, ValueError, RuntimeError):
        return True
    return not sandbox.contains_resolved(resolved)


def outside_host_env_target(sandbox: PathSandbox, seg: str) -> str | None:
    match = _RUN_HOST_ENV_RE.search(seg)
    if match is None:
        return None
    var_name = next((g for g in match.groups() if g), "")
    if not var_name:
        return None
    if var_name.startswith("["):
        try:
            home_resolved = Path.home().resolve()
            if not sandbox.contains_resolved(home_resolved):
                return match.group(0).rstrip("(")
        except (OSError, RuntimeError):
            return match.group(0).rstrip("(")
        return None
    upper = var_name.upper()
    target_str = os.environ.get(upper, "")
    if not target_str and upper in {"USERPROFILE", "HOME"}:
        try:
            target_str = str(Path.home())
        except (OSError, RuntimeError):
            target_str = ""
    if target_str:
        try:
            resolved = Path(target_str).resolve()
            if sandbox.contains_resolved(resolved):
                return None
        except (OSError, ValueError, RuntimeError):
            pass
    return match.group(0)


def outside_run_target(sandbox: PathSandbox, segments: Sequence[str]) -> str | None:
    """Detect shell/PowerShell write, read, copy, delete, redirect, env-dir, or cd targets outside the sandbox."""
    for seg in segments:
        if not seg or not seg.strip():
            continue
        env_hit = outside_host_env_target(sandbox, seg)
        if env_hit is not None:
            return env_hit
        tokens = _RUN_TOKEN_RE.findall(seg)
        if not tokens:
            continue
        candidates: list[str] = []
        # 1) Unquoted redirections (e.g. `> ../out.txt`, `echo hi>../out.txt`, `1>>../out.txt`).
        for idx, tok in enumerate(tokens):
            if tok in {">", ">>", "1>", "1>>", "2>", "2>>", "&>", "&>>"} and idx + 1 < len(tokens):
                candidates.append(tokens[idx + 1])
            elif re.match(r"^(?:[12&]|)>>?[^>&\s]", tok):
                target = re.sub(r"^(?:[12&]|)>>?", "", tok)
                if target:
                    candidates.append(target)

        # 2) Skip leading wrappers/assignments to identify the command head.
        pos = 0
        while pos < len(tokens):
            raw_head = tokens[pos].strip("\"'")
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", raw_head):
                pos += 1
                continue
            head_name = Path(raw_head.replace("\\", "/")).name.lower().removesuffix(".exe")
            if head_name in _RUN_WRAPPERS:
                pos += 1
                continue
            break
        if pos < len(tokens):
            head_raw = tokens[pos].strip("\"'")
            head = Path(head_raw.replace("\\", "/")).name.lower().removesuffix(".exe")
            rest = tokens[pos + 1:]

            def _extract_flag_values(flag_names: set[str], *, include_positional: bool) -> None:
                i = 0
                while i < len(rest):
                    t = rest[i]
                    tl = t.lower()
                    matched_flag = False
                    for fn in flag_names:
                        if tl == fn:
                            if i + 1 < len(rest):
                                candidates.append(rest[i + 1])
                            i += 2
                            matched_flag = True
                            break
                        if tl.startswith((fn + ":", fn + "=")):
                            candidates.append(t.split(":" if tl.startswith(fn + ":") else "=", 1)[1])
                            i += 1
                            matched_flag = True
                            break
                    if matched_flag:
                        continue
                    if include_positional and not t.startswith("-") and not (len(t) == 2 and t[0] == "/"):
                        candidates.append(t)
                    i += 1

            if head in _RUN_CD_CMDS:
                _extract_flag_values({"-path", "-literalpath"}, include_positional=True)
            elif head in _RUN_PS_MUTATING_CMDS:
                _extract_flag_values(
                    {"-destination", "-path", "-literalpath", "-filepath", "-outfile"},
                    include_positional=True,
                )
            elif head in _RUN_PS_READ_FS_CMDS:
                _extract_flag_values({"-path", "-literalpath"}, include_positional=True)
            elif head in _RUN_PS_DOWNLOAD_CMDS:
                _extract_flag_values({"-outfile"}, include_positional=False)
            elif head in _RUN_SHELL_MUTATING_CMDS:
                _extract_flag_values({"-t", "--target-directory"}, include_positional=True)
            elif head in _RUN_SHELL_READ_FS_CMDS:
                _extract_flag_values({"-f", "--file"}, include_positional=True)
            elif head == "sed" and any(t == "-i" or t.startswith("-i") for t in rest):
                _extract_flag_values(set(), include_positional=True)
            elif head in {"curl", "wget"}:
                _extract_flag_values({"-o", "--output", "--output-document"}, include_positional=False)
                for t in rest:
                    if t.startswith("-o") and len(t) > 2 and not t.startswith("--"):
                        candidates.append(t[2:])

            # 3) Inline script write/read/walk targeting an outside path (excluding leading interpreter path).
            if _RUN_INLINE_WRITE_RE.search(seg) or _RUN_INLINE_FS_RE.search(seg):
                scan_text = seg if (_RUN_INLINE_WRITE_RE.search(tokens[0]) or _RUN_INLINE_FS_RE.search(tokens[0])) else seg[len(tokens[0]):]
                for pat in (_RUN_DOUBLE_QUOTED_RE, _RUN_SINGLE_QUOTED_RE):
                    for m in pat.finditer(scan_text):
                        lit = m.group(1)
                        if lit:
                            candidates.append(lit)

        for cand in candidates:
            if is_outside_run_path(sandbox, cand):
                return cand.strip(" \t\"'`;,")
    return None
