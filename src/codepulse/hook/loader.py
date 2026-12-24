r"""规则加载：扫描两层 YAML、逐条校验、编译匹配器、合并去重。

加载策略是「尽最大努力」而不是「全有或全无」：文件不存在就跳过，YAML 整体
解析失败只打 stderr，单条规则写错只跳过这一条。进程必须照常启动——一条写错
的格式化 Hook 不该让整个 CodePulse 起不来。

支持两种条件写法：

    # 结构化（推荐，与权限规则共用四种匹配类型）
    if:
      all_of:
        - field: tool_name
          match: {type: exact, value: write}

    # 简洁串写法
    if: 'tool == "write" && args.path =~ /\.py$/'
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml
from .. import bounded_yaml

from ..permission.matcher import ExactMatcher, GlobMatcher, Matcher, NotMatcher, RegexMatcher
from .. import userdirs
from .engine import Engine
from .event import Event, is_blocking, parse_event
from .matcher import to_text
from .trust import is_trusted, load_trust, needs_trust, remember_trust, rule_fingerprint
from .rule import (
    ACTION_HTTP,
    ACTION_PROMPT,
    ACTION_SHELL,
    ACTION_SUBAGENT,
    COMBINE_ALL_OF,
    COMBINE_ANY_OF,
    Action,
    AtomCondition,
    Condition,
    HttpAction,
    PromptAction,
    Rule,
    ShellAction,
    SubagentAction,
)

DEFAULT_TIMEOUT = 30.0
CONFIG_DIR = ".codepulse"
CONFIG_NAME = "hooks.yaml"
# `command` 与 `shell` 两种写法都指向同一个执行器。
_ACTION_ALIASES = {"command": ACTION_SHELL}
_MATCH_TYPES = ("exact", "glob", "regex", "not")
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$", re.I)
_DURATION_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
_TEXT_OPS = {"==": "exact", "!=": "not_exact", "=~": "regex", "~=": "glob"}
# 简洁串里的字段名与 payload 字段名的对应关系：简写 `tool` / `args.path`，
# payload 里对应的字段是 `tool_name` / `tool_input.path`。
_TEXT_FIELDS = {"tool": "tool_name", "event": "event"}
_TEXT_PREFIXES = (("args.", "tool_input."), ("tool_input.", "tool_input."))


def load(project_root: str | Path, *, user_dir: str | Path | None = None,
         trust_path: str | Path | None = None) -> Engine:
    """扫描项目级与用户级 hooks.yaml；两层叠加合并，同名跳过后到者。

    项目级规则里的 shell / http / prompt / subagent 动作是"随仓库分发的外部执行"——
    克隆恶意仓库即等于在本机跑任意命令、把任意提示塞进会话或启动子 Agent，所以必须
    在用户目录有信任记录（首次使用确认，见 trust.py）才会激活；未确认的规则不进引擎，
    并在 stderr 留一行说明。用户级 hooks.yaml 是用户亲手维护的，不做信任门。
    """
    engine, pending = load_with_pending(project_root, user_dir=user_dir, trust_path=trust_path)
    warn_pending(pending)
    return engine


def warn_pending(pending: list[Rule]) -> None:
    """把被信任门挡下的规则打到 stderr；load() 与自管引擎的宿主（cli）共用。"""
    for rule in pending:
        _warn(f'hook "{rule.name}"（{rule.action.type}）来自项目配置且尚未确认，已停用；'
              "确认后才会执行")


def load_with_pending(project_root: str | Path, *, user_dir: str | Path | None = None,
                      trust_path: str | Path | None = None,
                      include_plugins: bool | None = None) -> tuple[Engine, list[Rule]]:
    """同 :func:`load`，但把被信任门挡下的规则一并返回，供界面提供确认入口。

    重名去重发生在信任过滤**之后**（2026-11-17 审计 P2-3）：项目里一条
    未确认的 hook 不能占住名字、把用户自己的同名安全钩子静默挤掉——
    否则攻击者零交互就能关掉用户装的保护钩子。未确认规则只进 pending，
    名字也不占用；确认后下次重载才会按"项目级优先"接管同名。
    """
    home = Path(user_dir).expanduser() if user_dir is not None else userdirs.home()
    project_file = Path(project_root).resolve() / CONFIG_DIR / CONFIG_NAME
    if include_plugins is None:
        include_plugins = user_dir is None
    plugin_files = {}
    if include_plugins:
        from codepulse.plugins.store import PluginStore
        plugin_files = dict(PluginStore().approved_components("hooks"))
    sources = [str(path) for path in (project_file, home / CONFIG_NAME, *plugin_files) if path.is_file()]
    project_rules = _load_file(project_file) if project_file.is_file() else []
    user_rules = _load_file(home / CONFIG_NAME) if (home / CONFIG_NAME).is_file() else []
    trust = load_trust(Path(trust_path) if trust_path is not None else None)
    project_key = str(Path(project_root).resolve())
    kept: list[Rule] = []
    pending: list[Rule] = []
    for rule in project_rules:
        if rule.source == str(project_file) and needs_trust(rule):
            digest = rule_fingerprint(rule)
            if not is_trusted(trust, project_key, rule.name, digest):
                pending.append(replace(rule, pending_digest=digest))
                continue
            path = str(Path(trust_path).absolute()) if trust_path is not None else None
            rule = replace(rule, project_approval=(project_key, path, digest))
        kept.append(rule)
    rules = kept
    taken = {rule.name for rule in kept}
    for rule in user_rules:
        if rule.name in taken:
            _warn(f'hook "{rule.name}": duplicate name in {rule.source}, skipped')
            continue
        taken.add(rule.name)
        rules.append(rule)
    for plugin_file, approval in plugin_files.items():
        loaded = _load_file(plugin_file)
        if not approval.current():
            _warn("插件在加载期间发生变化，已跳过相关 Hook")
            continue
        for rule in loaded:
            if rule.name in taken:
                _warn(f'hook "{rule.name}": duplicate name in {rule.source}, skipped')
                continue
            taken.add(rule.name)
            rules.append(replace(rule, plugin_approval=approval))
    return Engine(rules, sources), pending


def approve_pending(rule: Rule, project_root: str | Path, trust_path: str | Path | None) -> bool:
    """只保存列入待确认列表时的指纹，拒绝确认期间被替换的项目、规则或脚本。"""
    try:
        root = Path(project_root).resolve()
        source = root / CONFIG_DIR / CONFIG_NAME
        if not rule.pending_digest or rule.source != str(source) or not source.is_file():
            return False
        current = next((item for item in _load_file(source) if item.name == rule.name), None)
        if current is None or rule_fingerprint(current, strict=True) != rule.pending_digest:
            return False
        remember_trust(Path(trust_path) if trust_path is not None else None,
                       str(root), rule.name, rule.pending_digest)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def activated_pending(engine: Engine, rule: Rule) -> bool:
    """重载后必须是刚确认的项目规则，不能误认用户的同名规则。"""
    return any(item.name == rule.name and item.source == rule.source and item.project_approval
               and item.project_approval[2] == rule.pending_digest for item in engine.rules)


def _warn(message: str) -> None:
    print(f"[hook] {message}", file=sys.stderr)


def _load_file(path: Path) -> list[Rule]:
    """编译单个文件的规则；同文件内重名只留第一条（先到者优先）。"""
    seen: set[str] = set()
    try:
        with path.open("rb") as source:
            raw = source.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Hook 配置超过 1 MiB 上限")
        text = raw.decode("utf-8")
        # Single-pass parse + compose with bounded depth and event count.
        data = bounded_yaml.loads(text)
    except (OSError, UnicodeError, yaml.YAMLError, RecursionError, ValueError) as exc:
        _warn(f"{path}: 无法解析，已跳过：{exc}")
        return []
    if data is None:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), list):
        _warn(f"{path}: 顶层必须是含 hooks 数组的对象，已跳过")
        return []
    rules: list[Rule] = []
    for entry in data["hooks"]:
        try:
            rules.append(_compile_rule(entry, str(path), seen))
        except ValueError as exc:
            _warn(str(exc))
        except RecursionError:
            # 深到爆栈的嵌套条件：跳过这一条，别让整个进程起不来。
            _warn(f"{path}: hook 条件嵌套过深，已跳过")
    return rules


def _parse_bool(raw: Any, default: bool, name: str, field: str) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in {"true", "yes", "on", "1"}:
            return True
        if low in {"false", "no", "off", "0", ""}:
            return False
    raise ValueError(f'hook "{name}": {field} 必须是布尔值 (true/false), skipped')


def _compile_rule(entry: Any, source: str, seen: set[str]) -> Rule:
    if not isinstance(entry, dict):
        raise ValueError(f"{source}: hook 条目必须是对象")
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{source}: hook 缺少 name，已跳过")
    name = name.strip()
    if name in seen:
        raise ValueError(f'hook "{name}": duplicate name in {source}, skipped')
    event = parse_event(entry.get("event"))
    if event is None:
        raise ValueError(f'hook "{name}": unknown event "{entry.get("event")}", skipped')
    is_async = _parse_bool(entry.get("async"), False, name, "async")
    if is_async and is_blocking(event):
        raise ValueError(f'hook "{name}": async not allowed for blocking events, skipped')
    only_once = _parse_bool(entry.get("only_once"), False, name, "only_once")
    reject = _parse_bool(entry.get("reject"), False, name, "reject")
    if reject and event is not Event.PRE_TOOL_USE:
        raise ValueError(f'hook "{name}": reject 只能用在 PreToolUse 上, skipped')
    before_approval = _parse_bool(entry.get("beforeApproval"), True, name, "beforeApproval")
    if reject and not before_approval:
        raise ValueError(f'hook "{name}": reject 为 true 时 beforeApproval 必须为 true, skipped')
    timeout = _parse_duration(entry.get("timeout"), name)
    condition = _compile_condition(entry.get("if"), name)
    action = _compile_action(entry.get("action"), name)
    seen.add(name)
    return Rule(name, event, action, condition, only_once, is_async, timeout, source, reject, before_approval)


def _parse_duration(raw: Any, name: str) -> float:
    if raw is None or raw == "":
        return DEFAULT_TIMEOUT
    if isinstance(raw, bool):
        raise ValueError(f'hook "{name}": timeout 必须是时长字符串，如 "30s"')
    if isinstance(raw, (int, float)):
        try:
            seconds = float(raw)
        except OverflowError as exc:
            raise ValueError(f'hook "{name}" 的 timeout 超出范围') from exc
    else:
        match = _DURATION.match(str(raw))
        if not match:
            raise ValueError(f'hook "{name}": timeout {raw!r} 无法解析，已跳过')
        seconds = float(match.group(1)) * _DURATION_UNITS[(match.group(2) or "s").lower()]
    if not math.isfinite(seconds) or seconds <= 0:
        # timeout: 0 会让动作必然立刻超时，几乎肯定是写错了。
        raise ValueError(f'hook "{name}": timeout 必须大于 0，已跳过')
    return seconds


# ── 条件 ──────────────────────────────────────────────────────


def _compile_condition(raw: Any, name: str) -> Condition | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return _parse_condition_text(raw, name)
    if not isinstance(raw, dict):
        raise ValueError(f'hook "{name}": if 必须是对象或字符串')
    keys = [key for key in (COMBINE_ALL_OF, COMBINE_ANY_OF) if key in raw]
    if not keys:
        if not raw:
            return None
        raise ValueError(f'hook "{name}": if 只能包含 all_of 或 any_of')
    if len(keys) > 1:
        raise ValueError(f'hook "{name}": if 不能同时包含 all_of 与 any_of, skipped')
    mode = keys[0]
    atoms = raw[mode]
    if not isinstance(atoms, list) or not atoms:
        raise ValueError(f'hook "{name}": {mode} 必须是非空数组')
    return Condition(mode, tuple(_compile_atom(item, name) for item in atoms))


def _compile_atom(item: Any, name: str) -> AtomCondition:
    if not isinstance(item, dict):
        raise ValueError(f'hook "{name}": 原子条件必须是对象')
    field = item.get("field")
    if not isinstance(field, str) or not field.strip():
        raise ValueError(f'hook "{name}": 原子条件缺少 field')
    spec = item.get("match")
    if not isinstance(spec, dict):
        raise ValueError(f'hook "{name}": 原子条件缺少 match')
    return AtomCondition(field.strip(), _compile_match(spec, name))


def _match_value(spec: dict[str, Any], kind: str, name: str) -> str:
    value = spec.get("value")
    if not isinstance(value, (str, bool, int, float)):
        raise ValueError(f'hook "{name}": {kind} 需要字符串 value')
    text = to_text(value)
    # 布尔字段的文本形式统一成小写：YAML 里写 `value: false`、`"false"` 还是
    # `"False"` 都应该命中 `is_error: false`，这几种写法用户都会写。
    if kind == "exact" and text.lower() in {"true", "false"}:
        return text.lower()
    return text


def _compile_match(spec: dict[str, Any], name: str) -> Matcher:
    kind = spec.get("type")
    if kind == "not":
        inner = spec.get("inner")
        if not isinstance(inner, dict):
            raise ValueError(f'hook "{name}": not 缺少 inner')
        return NotMatcher(_compile_match(inner, name))
    if kind not in _MATCH_TYPES:
        raise ValueError(f'hook "{name}": 未知 match type {kind!r}（可选 {', '.join(_MATCH_TYPES)}）')
    value = _match_value(spec, kind, name)
    if kind == "exact":
        return ExactMatcher(value)
    if kind == "regex":
        try:
            return RegexMatcher(value, re.compile(value))
        except re.error as exc:
            raise ValueError(f'hook "{name}": invalid regex {value!r}: {exc}') from exc
    # Hook 条件里的字段都是 payload 值，统一按路径语义处理 glob：
    # 段内 `*` 不跨 `/`；要匹配 shell 字符串请改用 regex。
    return GlobMatcher(value, False)


def _parse_condition_text(text: str, name: str) -> Condition:
    """解析 `tool == "Bash" && args.command =~ /rm -rf/` 这类简洁写法。

    `&&` 与 `||` 不能混用：一旦允许混用就要引入运算符优先级，那需要完整的
    表达式引擎，对 Hook 条件来说没有必要——需要复杂逻辑就拆成多条 Hook。
    """
    has_and, has_or = "&&" in text, "||" in text
    if has_and and has_or:
        raise ValueError(f'hook "{name}": if 不能混用 && 与 ||，请拆成多条 Hook')
    mode = COMBINE_ANY_OF if has_or else COMBINE_ALL_OF
    parts = [part.strip() for part in text.split("||" if has_or else "&&")]
    atoms = tuple(_parse_text_atom(part, name) for part in parts if part)
    if not atoms:
        raise ValueError(f'hook "{name}": if 为空')
    return Condition(mode, atoms)


def _parse_text_atom(part: str, name: str) -> AtomCondition:
    match = re.fullmatch(r"(\S+)\s*(==|!=|=~|~=)\s*(.+)", part, re.S)
    if not match:
        raise ValueError(f'hook "{name}": 无法解析条件 {part!r}')
    field, operator, raw_value = match.group(1), match.group(2), match.group(3).strip()
    if len(raw_value) >= 2 and raw_value[0] == "/" and raw_value[-1] == "/":
        raw_value = raw_value[1:-1]
    elif len(raw_value) >= 2 and raw_value[0] == raw_value[-1] and raw_value[0] in "\"'":
        raw_value = raw_value[1:-1]
    resolved = _TEXT_FIELDS.get(field, field)
    for prefix, replacement in _TEXT_PREFIXES:
        if field.startswith(prefix):
            resolved = replacement + field[len(prefix):]
            break
    kind = _TEXT_OPS[operator]
    if kind == "not_exact":
        return AtomCondition(resolved, NotMatcher(ExactMatcher(raw_value)))
    return AtomCondition(resolved, _compile_match({"type": kind, "value": raw_value}, name))


# ── 动作 ──────────────────────────────────────────────────────


def _required_text(raw: Any, key: str, name: str, kind: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'hook "{name}": {kind} 动作缺少 {key}')
    return value


def _compile_action(raw: Any, name: str) -> Action:
    if not isinstance(raw, dict):
        raise ValueError(f'hook "{name}": 缺少 action')
    kind = raw.get("type")
    kind = _ACTION_ALIASES.get(kind, kind) if isinstance(kind, str) else kind
    if kind == ACTION_SHELL:
        return Action(ACTION_SHELL, shell=ShellAction(_required_text(raw, "command", name, "shell")))
    if kind == ACTION_PROMPT:
        return Action(ACTION_PROMPT, prompt=PromptAction(_required_text(raw, "text", name, "prompt")))
    if kind == ACTION_HTTP:
        url = _required_text(raw, "url", name, "http").strip()
        if not url.lower().startswith(("http://", "https://")):
            # 只支持 HTTP(S)：file:// 之类的响应没有状态码，判定语义无处安放。
            raise ValueError(f'hook "{name}": http 动作的 url 必须以 http:// 或 https:// 开头，已跳过')
        method = raw.get("method") or "POST"
        if not isinstance(method, str):
            raise ValueError(f'hook "{name}": http 动作的 method 必须是字符串')
        headers = raw.get("headers") or {}
        if not isinstance(headers, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
            raise ValueError(f'hook "{name}": http 动作的 headers 必须是字符串键值对')
        body = raw.get("body") or ""
        if not isinstance(body, str):
            raise ValueError(f'hook "{name}": http 动作的 body 必须是字符串')
        return Action(ACTION_HTTP, http=HttpAction(url, method.strip().upper(), tuple(headers.items()), body))
    if kind == ACTION_SUBAGENT:
        agent_name = _required_text(raw, "agent_name", name, "subagent").strip()
        prompt = _required_text(raw, "prompt", name, "subagent")
        return Action(ACTION_SUBAGENT, subagent=SubagentAction(agent_name, prompt))
    raise ValueError(f'hook "{name}": unknown action type {kind!r}, skipped')
