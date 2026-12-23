"""Conservative command recognition; unrecognised syntax still asks for approval.

Project tasks execute repository code. They are allowed only in acceptEdits,
whose UI explicitly describes that trust, never treated as read-only commands.
This is a permission policy, not an operating-system sandbox.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

from .sandbox import PathSandbox

_READ_ONLY = re.compile(r"^(?:pwd|Get-Location|git\s+status(?:\s+(?:--short|--branch|--porcelain(?:=v[12])?|-sb|-s|-b))*|git\s+log(?:\s+(?:--oneline|--stat|--no-decorate|--decorate|--all|-[0-9]+))*|git\s+diff(?:\s+(?:--stat|--name-only|--name-status|--cached|--staged|--check|--no-ext-diff|--no-textconv))*|git\s+show(?:\s+(?:--stat|--name-only|--name-status|--oneline|-s|--no-ext-diff|--no-textconv))*|git\s+branch(?:\s+(?:--list|--all|-a|-r))*|git\s+ls-files(?:\s+(?:--cached|--others|--exclude-standard|--modified|--deleted))*|git\s+rev-parse\s+(?:--show-toplevel|--is-inside-work-tree|--git-dir)|ls(?:\s+-(?:l|a|h|la|al|lah))*|dir(?:\s+/(?:b|a|s))*|(?:python[3]?|node|npm|pnpm|yarn|git|uv|java|javac)\s+--version)$", re.I)
_TASK_NAMES = {"build", "test", "lint", "typecheck", "type-check", "check"}


def command_parts(command: str) -> list[str]:
    # Reject expansions, escapes, redirects, pipelines, comments, background
    # execution and multiline scripts even inside quotes. False negatives ask.
    # Only && is recognised, and every segment is checked independently.
    if re.search(r"[\r\n\x00|;<>`$%(){}!^#]", command):
        return []
    parts = command.split("&&")
    if any(not part.strip() or "&" in part for part in parts):
        return []
    return [part.strip() for part in parts]


def _tokens(command: str) -> list[str]:
    try:
        # POSIX mode would consume backslashes in Windows paths.
        return [word[1:-1] if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'" else word
                for word in shlex.split(command, posix=False)]
    except ValueError:
        return []


def _strict_tokens(command: str) -> list[str]:
    """Conservative tokenizer for auto-approved commands.

    Windows ``cmd.exe`` and MSVCRT treat ASCII single quotes as literal
    characters rather than argument delimiters, so ``shlex.split`` would group
    ``'dir -c core.fsmonitor=evil'`` into one token while ``cmd.exe`` splits it
    into separate arguments. Reject single quotes and any whitespace-bearing
    token so ambiguous quoting always falls back to explicit confirmation.
    """
    if "'" in command:
        return []
    words = _tokens(command)
    if not words:
        return []
    if any(any(ch.isspace() for ch in word) for word in words):
        return []
    return words


def _read_only(command: str, sandbox: PathSandbox) -> bool:
    words = _strict_tokens(command)
    if not words:
        return False
    if words[0].lower() == "git" and len(words) > 2 and words[1] == "-C":
        target = words[2]
        if target.startswith("-") or not sandbox.contains(target):
            return False
        words = ["git", *words[3:]]
    words = [word.lower() for word in words]
    plain = " ".join(words)
    if not _READ_ONLY.fullmatch(plain):
        return False
    if len(words) > 1 and words[:2] in (["git", "diff"], ["git", "show"]):
        return {"--no-ext-diff", "--no-textconv"} <= set(words[2:])
    # Do not permit quoted operators to become code after token normalization.
    return True


def _project_task(command: str, sandbox: PathSandbox) -> bool:
    words = _strict_tokens(command)
    if not words:
        return False
    executable = words.pop(0).replace("\\", "/")
    name = executable.rsplit("/", 1)[-1].lower().removesuffix(".exe").removesuffix(".cmd")
    # Only known project-local wrappers/interpreters, not an arbitrary path
    # ending in the name of a trusted program.
    if "/" in executable:
        if not sandbox.contains(executable):
            return False
        try:
            relative = Path(sandbox.resolve(executable)).relative_to(sandbox.root).as_posix()
        except ValueError:
            return False
        if relative not in {".venv/Scripts/python.exe", ".venv/bin/python", ".venv/bin/python3"}:
            return False
    if name in {"python", "python3"}:
        if words[:2] != ["-m", "pytest"]:
            return False
        words = words[2:]
        name = "pytest"
    if name == "pytest":
        expect_expr = False
        for word in words:
            if expect_expr:
                if not re.fullmatch(r"[A-Za-z0-9_.\-:,\[\]]+", word):
                    return False
                expect_expr = False
                continue
            if word in {"-q", "-v", "-vv", "-x", "-s", "--disable-warnings", "--collect-only", "--co", "--lf", "--last-failed", "--ff", "--failed-first", "--no-header"}:
                continue
            if word in {"-k", "-m"}:
                expect_expr = True
                continue
            if re.fullmatch(r"--(?:maxfail=[1-9][0-9]*|tb=(?:short|long|line|native|no))", word):
                continue
            if word.startswith("-") or not sandbox.contains(word.split("::", 1)[0]):
                return False
        return not expect_expr
    if name in {"npm", "pnpm", "yarn"}:
        if words[:1] == ["run"]:
            words = words[1:]
        if not words or words[0] not in _TASK_NAMES:
            return False
        return all(word in {"--", "--run", "--runInBand", "--watch=false", "--no-watch"} for word in words[1:])
    if name == "ruff":
        if not words or words[0] != "check":
            return False
        expect_rule = False
        for word in words[1:]:
            if expect_rule:
                if not re.fullmatch(r"[A-Za-z0-9_,]+", word):
                    return False
                expect_rule = False
                continue
            if word in {"--select", "--ignore"}:
                expect_rule = True
                continue
            if word == "--no-fix" or re.fullmatch(r"--(?:select|ignore)=[A-Za-z0-9_,]+", word) or re.fullmatch(r"--output-format=(?:concise|full|json|github|grouped|text)", word):
                continue
            if word.startswith("-") or not sandbox.contains(word):
                return False
        return not expect_rule
    return False


def command_kind(command: str, sandbox: PathSandbox) -> str | None:
    parts = command_parts(command)
    if not parts:
        return None
    kinds = []
    for part in parts:
        if _read_only(part, sandbox):
            kinds.append("read_only")
        elif _project_task(part, sandbox):
            kinds.append("project_task")
        else:
            return None
    return "project_task" if "project_task" in kinds else "read_only"
