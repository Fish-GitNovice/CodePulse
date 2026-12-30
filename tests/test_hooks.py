"""Hook 生命周期钩子与自动化。

覆盖四层：权限匹配器扩展、Hook 包（加载/执行/分派）、Agent Loop 接入、TUI 接入。
所有测试都在临时目录里跑，shell 动作用当前解释器执行脚本文件，不依赖 POSIX shell
语法，因此 Windows 与 Linux 上行为一致。
"""
import asyncio
import html
import json
import shutil
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from codepulse.agent import Agent, ToolPhase
from codepulse.command import HookSummary
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.hook import (
    Action,
    AtomCondition,
    Condition,
    DispatchResult,
    Engine,
    Event,
    ExecutionResult,
    HttpAction,
    PromptAction,
    Rule,
    ShellAction,
    SubagentAction,
    eval_condition,
    get_by_path,
    is_blocking,
    load,
    load_with_pending,
    parse_event,
)
from codepulse.hook.trust import remember_trust, rule_fingerprint
from codepulse.hook.executor import Executor, marshal_payload, render_template
from codepulse.hook.matcher import lookup_path
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.llm.errors import NetworkError
from codepulse.permission import PermissionEngine
from codepulse.permission.matcher import (
    ExactMatcher,
    GlobMatcher,
    NotMatcher,
    RegexMatcher,
    compile_matcher,
    matcher_any,
)
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp

from tui_wait import settle


# ── 脚手架 ────────────────────────────────────────────────────


def script(tmp_path: Path, body: str, name: str = "hook_action.py") -> str:
    """把一段 Python 写成文件，返回可直接被 shell 执行的命令行。"""
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return f'"{sys.executable}" "{path}"'


EXIT_TWO = 'import sys\nprint("blocked by policy", file=sys.stderr)\nsys.exit(2)\n'
EXIT_ZERO = "import sys\nsys.exit(0)\n"
EXIT_THREE = "import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n"


def write_hooks(root: Path, text: str, name: str = "hooks.yaml") -> Path:
    directory = root / ".codepulse"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def write_rules(root: Path, rules: list[dict]) -> None:
    import yaml

    directory = root / ".codepulse"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "permissions.yaml").write_text(yaml.safe_dump({"rules": rules}, allow_unicode=True), encoding="utf-8")


def trusted_load(root, *, user_dir=None) -> Engine:
    """加载 hooks 并把被信任门挡下的项目级规则全部预信任。

    信任库写在 root/.codepulse 下（不污染真实 ~/.codepulse），loader 其余
    行为不变。绝大多数 loader / 引擎测试只关心解析与执行，不关心信任门
    本身——信任门行为由 test_hook_trust.py 专测。
    """
    trust_path = Path(root) / ".codepulse" / "hook_trust_test.yaml"
    trust_path.parent.mkdir(parents=True, exist_ok=True)
    engine, pending = load_with_pending(root, user_dir=user_dir, trust_path=trust_path)
    project_key = str(Path(root).resolve())
    for rule in pending:
        remember_trust(trust_path, project_key, rule.name, rule_fingerprint(rule))
    return load_with_pending(root, user_dir=user_dir, trust_path=trust_path)[0]


def shell_rule(name: str, event: Event, command: str, **kwargs) -> Rule:
    return Rule(name, event, Action("shell", shell=ShellAction(command)), **kwargs)


class RecordingExecutor:
    """记录每次动作执行，替代真实进程/网络，用于断言事件接线。"""

    def __init__(self, results: dict[str, ExecutionResult] | None = None) -> None:
        self.calls: list[tuple[str, dict, bool]] = []
        self.results = results or {}

    async def run(self, rule: Rule, payload: dict, *, blocking: bool) -> ExecutionResult:
        self.calls.append((rule.name, payload, blocking))
        return self.results.get(rule.name, ExecutionResult())

    def events(self) -> list[str]:
        return [name for name, _, _ in self.calls]


class FakeProvider:
    """按 `stream(request)` 形态实现：reminder 只挂在 Request 上，这样才能断言注入。"""

    name = model = "fake"
    context_window = 100_000

    def __init__(self, scripts: list[list]) -> None:
        self.scripts = scripts
        self.requests = []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(request)
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event


def run_agent(tmp_path, scripts, engine: Engine | None = None, conversation: Conversation | None = None):
    conv = conversation or Conversation()
    if not conv.history:
        conv.add_user("task")
    provider = FakeProvider(scripts)

    async def collect():
        async def approve(request):
            return "allow_once"

        agent = Agent(provider, new_default_registry(tmp_path), "system", permission_prompt=approve, cwd=str(tmp_path), hook_engine=engine)
        return [event async for event in agent.run(conv)], agent

    events, agent = asyncio.run(collect())
    return conv, provider, events, agent


def tool_result_of(provider, index: int = 0):
    return provider.requests[1].messages[2].tool_results[index]


# ── 权限匹配器扩展 ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("pattern", "matching", "rejected"),
    [
        ("=git status", ["git status"], ["git status -s", "git status ", "git"]),
        ("~^npm (install|test)$", ["npm install", "npm test"], ["npm run dev", "npm install --save"]),
        ("git *", ["git status", "git commit -m x"], ["npm install"]),
        ("!=foo", ["bar", "foobar"], ["foo"]),
        ("!~^rm", ["ls -lh"], ["rm -rf .", "rm", "rmdir x"]),
        ("!git *", ["npm install", "gitx"], ["git status"]),
    ],
)
def test_compile_matcher_four_types(pattern, matching, rejected):
    matcher = compile_matcher(pattern, is_command=True)
    for value in matching:
        assert matcher.match(value), f"{pattern} 应命中 {value}"
    for value in rejected:
        assert not matcher.match(value), f"{pattern} 不应命中 {value}"


def test_compile_matcher_type_and_error_reporting():
    assert isinstance(compile_matcher("=x"), ExactMatcher)
    assert isinstance(compile_matcher("~x"), RegexMatcher)
    assert isinstance(compile_matcher("x*"), GlobMatcher)
    assert isinstance(compile_matcher("!x"), NotMatcher)
    assert str(compile_matcher("!~^rm")) == "!~^rm"
    with pytest.raises(ValueError, match="empty matcher pattern"):
        compile_matcher("")
    with pytest.raises(ValueError, match="invalid regex"):
        compile_matcher("~[invalid")


def test_matcher_any_negation_covers_every_candidate():
    # 反向规则对整个候选集合取反：同一个文件不会因为「相对路径不匹配」而自我命中。
    not_glob = compile_matcher("!**/*.py", is_command=False)
    assert not matcher_any(not_glob, ["/work/src/a.py", "src/a.py"])
    assert matcher_any(not_glob, ["/work/src/a.txt", "src/a.txt"])


def test_permission_rules_support_prefix_syntax(tmp_path):
    def engine_for(name: str, rule: str):
        root = tmp_path / name
        write_rules(root, [{"rule": rule, "effect": "deny" if "npm" not in rule else "allow"}])
        engine = PermissionEngine(root, user_dir=tmp_path / "no-user")
        # 项目级 allow 规则默认不生效；本测试只验证匹配语法，显式确认这份配置。
        project = next(item for item in engine.rules.policies if item.scope == "project")
        engine.rules.trust_config("project", project.fingerprint)
        return engine

    # 精确：整串相等，`git status -s` 不命中。
    exact = engine_for("exact", "Bash(=git status)")
    assert exact.check("run", {"command": "git status"}).effect == "deny"
    assert exact.check("run", {"command": "git status -s"}).effect != "deny"

    # 正则：`npm install` 命中，`npm run dev` 不命中。
    regex = engine_for("regex", "Bash(~^npm (install|test)$)")
    assert regex.check("run", {"command": "npm install"}).effect == "allow"
    assert regex.check("run", {"command": "npm run dev"}).effect != "allow"

    # 反向：`ls -lh` 不以 rm 起头 → 命中（拒绝）；安全的 rm 命令不命中。
    negated = engine_for("negated", "Bash(!~^rm)")
    assert negated.check("run", {"command": "ls -lh"}).effect == "deny"
    assert negated.check("run", {"command": "rm notes.txt"}).effect != "deny"
    assert negated.check("run", {"command": "rm -rf ."}).code == "dangerous_command"


def test_bad_permission_rule_reports_and_skips_only_itself(tmp_path, capsys):
    write_rules(tmp_path, [
        {"rule": "Bash(~[invalid)", "effect": "deny"},
        {"rule": "Bash(git *)", "effect": "deny"},
    ])
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "no-user")
    # An unreviewed project regex is not compiled, even for diagnostics.
    project = next(item for item in engine.rules.policies if item.scope == "project")
    assert project.pending and engine.check("run", {"command": "echo ok"}).effect == "deny"
    engine.rules.trust_config("project", project.fingerprint)
    err = capsys.readouterr().err
    assert "parse failed" in err and "Bash(~[invalid)" in err
    # 非法规则被跳过，同一份文件里的其它规则照常生效。
    assert engine.check("run", {"command": "git log"}).effect == "deny"
    assert engine.check("run", {"command": "echo ok"}).effect != "deny"


def test_legacy_glob_and_persisted_exact_rules_still_work(tmp_path):
    write_rules(tmp_path, [
        {"rule": "Write(**/*.py)", "effect": "deny"},
        {"rule": "ReadFile(src/app.py)", "effect": "allow", "match": "exact"},
        {"rule": "find", "effect": "allow"},
    ])
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "no-user")
    assert engine.check("write", {"path": "src/deep/a.py", "content": "x"}).effect == "deny"
    assert engine.check("read", {"path": "src/app.py"}).effect == "allow"
    assert engine.check("read", {"path": "src/other.py"}).effect == "allow"  # 只读工具默认放行
    assert engine.check("find", {"pattern": "**/*"}).effect == "allow"


# ── 事件与条件 ────────────────────────────────────────────────


def test_event_names_accept_both_cases_and_only_two_are_blocking():
    assert parse_event("PreToolUse") is Event.PRE_TOOL_USE
    assert parse_event("pre_tool_use") is Event.PRE_TOOL_USE
    assert parse_event("post-tool-use") is Event.POST_TOOL_USE
    assert parse_event("UnknownEvent") is None
    assert parse_event(None) is None
    assert {event.value for event in Event} == {
        "SessionStart", "SessionEnd", "SessionResume", "UserPromptSubmit", "Stop", "PreUserMessage",
        "PreToolUse", "PostToolUse", "PreCompact", "PostCompact", "Notification",
    }
    assert [event for event in Event if is_blocking(event)] == [Event.USER_PROMPT_SUBMIT, Event.PRE_TOOL_USE]


def test_payload_field_lookup_and_condition_combining():
    payload = {"event": "PreToolUse", "tool_name": "write", "tool_input": {"path": "src/a.py", "flags": ["x"]}, "is_error": False}
    assert get_by_path(payload, "tool_name") == "write"
    assert get_by_path(payload, "tool_input.path") == "src/a.py"
    assert get_by_path(payload, "tool_input.flags.0") == "x"
    assert get_by_path(payload, "is_error") == "false"
    assert get_by_path(payload, "tool_input.missing") == ""
    assert get_by_path(payload, "tool_name.deeper") == ""
    assert lookup_path(payload, "is_error") == (True, "false")
    assert lookup_path(payload, "nope") == (False, "")

    exact = Condition("all_of", (AtomCondition("tool_name", ExactMatcher("write")), AtomCondition("is_error", ExactMatcher("false"))))
    assert eval_condition(exact, payload)
    assert eval_condition(None, payload)
    any_of = Condition("any_of", (AtomCondition("tool_name", ExactMatcher("run")), AtomCondition("tool_input.path", GlobMatcher("**/*.py"))))
    assert eval_condition(any_of, payload)
    assert not eval_condition(Condition("all_of", (AtomCondition("tool_name", ExactMatcher("run")),)), payload)


def test_marshal_payload_and_template_rendering():
    payload = {"tool_name": "write", "tool_input": {"path": "a.py"}}
    assert marshal_payload(payload) == '{"tool_input": {"path": "a.py"}, "tool_name": "write"}'
    assert render_template("changed {tool_input.path}", payload) == "changed a.py"
    # JSON 字面量里的花括号不会被当成插值。
    assert render_template('{"text": "hi"}', payload) == '{"text": "hi"}'
    with pytest.raises(ValueError, match="unknown template field"):
        render_template("{missing}", payload)


# ── 加载器 ────────────────────────────────────────────────────


def test_loader_merges_project_and_user_layers(tmp_path, capsys):
    project = tmp_path / "work"
    user = tmp_path / "user" / ".codepulse"
    write_hooks(project, "hooks:\n  - name: project-hook\n    event: SessionStart\n    action: {type: prompt, text: 项目级}\n")
    user.mkdir(parents=True)
    (user / "hooks.yaml").write_text("hooks:\n  - name: user-hook\n    event: Stop\n    action: {type: shell, command: echo hi}\n", encoding="utf-8")
    engine = trusted_load(project, user_dir=user)
    assert [rule.name for rule in engine.rules] == ["project-hook", "user-hook"]
    assert len(engine.sources) == 2 and engine.sources[0].endswith("hooks.yaml")
    assert engine.rules[0].source.startswith(str(project))
    assert engine.rules[1].source.startswith(str(tmp_path / "user"))
    assert capsys.readouterr().err == ""


def test_loader_skips_duplicate_name_in_later_layer(tmp_path, capsys):
    project = tmp_path / "work"
    user = tmp_path / "user" / ".codepulse"
    body = "hooks:\n  - name: same\n    event: SessionStart\n    action: {type: prompt, text: x}\n"
    write_hooks(project, body)
    user.mkdir(parents=True)
    (user / "hooks.yaml").write_text(body, encoding="utf-8")
    engine = trusted_load(project, user_dir=user)
    assert [rule.name for rule in engine.rules] == ["same"]
    assert engine.rules[0].source.startswith(str(project))
    assert "duplicate name" in capsys.readouterr().err


def test_loader_reports_every_bad_rule_and_keeps_the_rest(tmp_path, capsys):
    write_hooks(tmp_path, """
hooks:
  - event: SessionStart
    action: {type: shell, command: echo x}
  - name: bad-event
    event: UnknownEvent
    action: {type: shell, command: echo x}
  - name: bad-async
    event: PreToolUse
    async: true
    action: {type: shell, command: echo x}
  - name: bad-both
    event: Stop
    if:
      all_of: [{field: event, match: {type: exact, value: Stop}}]
      any_of: [{field: event, match: {type: exact, value: Stop}}]
    action: {type: shell, command: echo x}
  - name: bad-action
    event: Stop
    action: {type: teleport, url: x}
  - name: bad-command
    event: Stop
    action: {type: shell}
  - name: bad-url
    event: Stop
    action: {type: http}
  - name: bad-regex
    event: Stop
    if:
      all_of: [{field: event, match: {type: regex, value: "[invalid"}}]
    action: {type: shell, command: echo x}
  - name: bad-not
    event: Stop
    if:
      all_of: [{field: event, match: {type: not}}]
    action: {type: shell, command: echo x}
  - name: bad-timeout
    event: Stop
    timeout: soon
    action: {type: shell, command: echo x}
  - name: bad-reject
    event: PostToolUse
    reject: true
    action: {type: shell, command: echo x}
  - name: good
    event: Stop
    action: {type: shell, command: echo ok}
""")
    engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
    assert [rule.name for rule in engine.rules] == ["good"]
    err = capsys.readouterr().err
    for fragment in (
        "hook 缺少 name",
        'unknown event "UnknownEvent"',
        "async not allowed for blocking events",
        "不能同时包含 all_of 与 any_of",
        "unknown action type",
        "shell 动作缺少 command",
        "http 动作缺少 url",
        "invalid regex",
        "not 缺少 inner",
        "timeout 'soon' 无法解析",
        "reject 只能用在 PreToolUse",
    ):
        assert fragment in err, fragment


def test_loader_handles_missing_and_malformed_files(tmp_path, capsys):
    assert load(tmp_path, user_dir=tmp_path / "no-user").rules == []
    write_hooks(tmp_path, "- just\n- a\n- list\n")
    assert load(tmp_path, user_dir=tmp_path / "no-user").rules == []
    assert "顶层必须是含 hooks 数组的对象" in capsys.readouterr().err
    write_hooks(tmp_path, "hooks: [{name: x\n")
    assert load(tmp_path, user_dir=tmp_path / "no-user").rules == []
    assert "无法解析" in capsys.readouterr().err


def test_loader_parses_action_variants_conditions_and_timeouts(tmp_path):
    write_hooks(tmp_path, """
hooks:
  - name: text-form
    event: PostToolUse
    if: 'tool == "write" && args.path =~ /\\.py$/'
    action: {type: command, command: 'echo x'}
    timeout: 5s
  - name: http-form
    event: Stop
    action:
      type: http
      url: http://127.0.0.1:9/notify
      method: put
      headers: {X-Token: abc}
      body: '{"event": "{event}"}'
  - name: negated
    event: Stop
    if:
      any_of:
        - field: is_error
          match: {type: not, inner: {type: exact, value: "false"}}
    action: {type: prompt, text: 检查失败}
""")
    engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
    text_form, http_form, negated = engine.rules
    assert text_form.timeout == 5.0
    assert [(atom.field, str(atom.matcher)) for atom in text_form.condition.atoms] == [("tool_name", "=write"), ("tool_input.path", "~\\.py$")]
    assert text_form.condition.mode == "all_of"
    assert http_form.action.http.method == "PUT" and http_form.action.http.header_map() == {"X-Token": "abc"}
    assert http_form.timeout == 30.0
    assert negated.condition.mode == "any_of" and str(negated.condition.atoms[0].matcher) == '!=false'


def test_loader_loads_subagent_action_into_pending_and_rejects_missing_fields(tmp_path, capsys):
    """subagent 动作已接入运行时：项目级须先过信任门，且缺少必填字段时跳过。"""
    write_hooks(tmp_path, """
hooks:
  - name: security-review
    event: PreToolUse
    reject: true
    action: {type: subagent, agent_name: reviewer, prompt: 检查越权}
  - name: missing-agent
    event: PostToolUse
    action: {type: subagent, prompt: 检查}
  - name: still-loads
    event: Stop
    action: {type: prompt, text: ok}
""")
    engine, pending = load_with_pending(tmp_path, user_dir=tmp_path / "no-user",
                                        trust_path=tmp_path / "hook_trust.yaml")
    assert engine.rules == []
    assert [rule.name for rule in pending] == ["security-review", "still-loads"]
    err = capsys.readouterr().err
    assert "agent_name" in err and "missing-agent" in err


def test_loader_rejects_mixed_logical_operators_in_text_condition(tmp_path, capsys):
    write_hooks(tmp_path, """
hooks:
  - name: mixed
    event: Stop
    if: 'tool == "Bash" && args.command =~ /x/ || event == "Stop"'
    action: {type: shell, command: echo x}
""")
    assert load(tmp_path, user_dir=tmp_path / "no-user").rules == []
    assert "不能混用 && 与 ||" in capsys.readouterr().err


def test_loader_rejects_nonpositive_timeout_and_non_http_url(tmp_path, capsys):
    write_hooks(tmp_path, """
hooks:
  - name: zero-timeout
    event: Stop
    timeout: 0s
    action: {type: shell, command: echo x}
  - name: negative-timeout
    event: Stop
    timeout: -5
    action: {type: shell, command: echo x}
  - name: file-url
    event: Stop
    action: {type: http, url: 'file:///etc/passwd'}
  - name: good
    event: Stop
    action: {type: shell, command: echo ok}
""")
    engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
    assert [rule.name for rule in engine.rules] == ["good"]
    err = capsys.readouterr().err
    # trusted_load 为了预信任会跑两遍加载，逐条告警随之翻倍（2 条 × 2 次）。
    assert "timeout 必须大于 0" in err and err.count("timeout 必须大于 0") == 4
    assert "url 必须以 http:// 或 https:// 开头" in err


def test_loader_survives_pathologically_nested_conditions(tmp_path, capsys, monkeypatch):
    """嵌套条件爆栈时只跳过这一条，绝不能让进程起不来。"""
    import codepulse.hook.loader as loader_module

    original = loader_module._compile_match

    def boom(spec, name):
        if isinstance(spec, dict) and spec.get("type") == "not":
            raise RecursionError("maximum recursion depth exceeded")
        return original(spec, name)

    monkeypatch.setattr(loader_module, "_compile_match", boom)
    write_hooks(tmp_path, """
hooks:
  - name: deep
    event: Stop
    if:
      all_of:
        - field: event
          match: {type: not, inner: {type: exact, value: x}}
    action: {type: shell, command: echo x}
  - name: good
    event: Stop
    action: {type: shell, command: echo ok}
""")
    engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
    assert [rule.name for rule in engine.rules] == ["good"]
    assert "条件嵌套过深" in capsys.readouterr().err


def test_loader_survives_unparseable_document(tmp_path, capsys):
    """深到 YAML 解析器自己爆栈的文档：整份跳过并报错，进程照常启动。"""
    depth = 2000
    nested = "{type: not, inner: " * depth + "{type: exact, value: x}" + "}" * depth
    write_hooks(tmp_path, f"hooks:\n  - name: deep\n    event: Stop\n    if:\n      all_of:\n        - field: event\n          match: {nested}\n    action: {{type: shell, command: echo x}}\n")
    engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
    assert engine.rules == []
    assert "无法解析" in capsys.readouterr().err


def test_loader_rejects_oversized_configuration_before_parsing(tmp_path, capsys):
    write_hooks(tmp_path, "hooks: []\n#" + "x" * (1024 * 1024))
    engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
    assert engine.rules == []
    assert "1 MiB" in capsys.readouterr().err


def test_exact_match_normalizes_boolean_literals(tmp_path):
    """`value: false` / `"false"` / `"False"` 三种写法都该命中 is_error=false。"""
    for spelling in ("false", '"false"', '"False"'):
        write_hooks(tmp_path, f"""
hooks:
  - name: check
    event: PostToolUse
    if:
      all_of:
        - field: is_error
          match: {{type: exact, value: {spelling}}}
    action: {{type: shell, command: echo x}}
""")
        engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
        assert [rule.name for rule in engine.rules] == ["check"], spelling
        payload = {"is_error": False}
        assert eval_condition(engine.rules[0].condition, payload), spelling
        assert not eval_condition(engine.rules[0].condition, {"is_error": True}), spelling


def test_engine_only_once_is_atomic_under_concurrent_dispatch():
    async def check():
        slow = RecordingExecutor()
        engine = Engine([shell_rule("once", Event.PRE_TOOL_USE, "x", only_once=True)], executor=slow)
        # 同一轮里并发执行多个只读工具时，两个 dispatch 会交错。
        await asyncio.gather(engine.dispatch(Event.PRE_TOOL_USE, {}), engine.dispatch(Event.PRE_TOOL_USE, {}))
        assert slow.events() == ["once"]

    asyncio.run(check())


def test_engine_cancel_pending_stops_async_actions():
    async def check():
        class Blocking:
            def __init__(self) -> None:
                self.cancelled = False

            async def run(self, rule, payload, *, blocking):
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    self.cancelled = True
                    raise
                return ExecutionResult()

        executor = Blocking()
        engine = Engine([Rule("bg", Event.STOP, Action("shell", shell=ShellAction("x")), is_async=True)], executor=executor)
        await engine.dispatch(Event.STOP, {})
        await asyncio.sleep(0.02)  # 让后台任务真正跑起来
        engine.cancel_pending()
        await engine.wait_for_pending()
        assert executor.cancelled

    asyncio.run(check())


def test_shipped_example_config_loads_without_warnings(tmp_path, capsys):
    """仓库里的 hooks.yaml.example 必须始终能干净加载——它就是用户的起点。"""
    example = Path(__file__).resolve().parents[1] / ".codepulse" / "hooks.yaml.example"
    root = tmp_path / "work"
    (root / ".codepulse").mkdir(parents=True)
    shutil.copy(example, root / ".codepulse" / "hooks.yaml")
    engine = trusted_load(root, user_dir=tmp_path / "no-user")
    assert capsys.readouterr().err == ""
    assert [rule.name for rule in engine.rules] == [
        "block-json-write", "block-vendor", "ruff-after-write", "project-context",
        "warn-delete", "notify-stop",
    ]


# ── 执行器 ────────────────────────────────────────────────────


def test_shell_action_exit_codes(tmp_path):
    payload = {"event": "PreToolUse", "tool_name": "write"}
    executor = Executor()

    async def run(command, blocking):
        rule = shell_rule("h", Event.PRE_TOOL_USE, command)
        return await executor.run(rule, payload, blocking=blocking)

    blocked = asyncio.run(run(script(tmp_path, EXIT_TWO, "two.py"), True))
    assert blocked.blocked and blocked.reason == "blocked by policy" and not blocked.error
    passed = asyncio.run(run(script(tmp_path, EXIT_ZERO, "zero.py"), True))
    assert not passed.blocked and not passed.error
    failed = asyncio.run(run(script(tmp_path, EXIT_THREE, "three.py"), True))
    assert not failed.blocked and "exit 3" in failed.error and "boom" in failed.error
    # 非拦截事件下 exit 2 只是普通失败：post_tool_use 说「拒绝」没有意义。
    ignored = asyncio.run(run(script(tmp_path, EXIT_TWO, "two.py"), False))
    assert not ignored.blocked and "exit 2" in ignored.error


def test_shell_action_receives_sorted_json_on_stdin(tmp_path):
    capture = tmp_path / "captured.json"
    body = f'import pathlib, sys\npathlib.Path(r"{capture}").write_text(sys.stdin.read(), encoding="utf-8")\n'
    executor = Executor()
    payload = {"tool_name": "run", "event": "PreToolUse", "tool_input": {"command": "ls"}}
    asyncio.run(executor.run(shell_rule("h", Event.PRE_TOOL_USE, script(tmp_path, body, "cap.py")), payload, blocking=True))
    assert json.loads(capture.read_text(encoding="utf-8")) == payload
    assert capture.read_text(encoding="utf-8") == '{"event": "PreToolUse", "tool_input": {"command": "ls"}, "tool_name": "run"}'


def test_shell_action_timeout_and_reject_marker(tmp_path):
    executor = Executor()
    slow = Rule("slow", Event.POST_TOOL_USE, Action("shell", shell=ShellAction(script(tmp_path, "import time\ntime.sleep(5)\n", "slow.py"))), timeout=0.3)
    outcome = asyncio.run(executor.run(slow, {}, blocking=False))
    assert not outcome.blocked and "timed out" in outcome.error

    # reject: true：动作输出即拒绝原因。
    reject = Rule("reject", Event.PRE_TOOL_USE, Action("shell", shell=ShellAction(script(tmp_path, 'import sys\nprint("nope", file=sys.stderr)\n', "reject.py"))), reject=True)
    outcome = asyncio.run(executor.run(reject, {}, blocking=True))
    assert outcome.blocked and outcome.reason == "nope"
    # prompt 动作永不表达拦截。
    prompt = Rule("p", Event.PRE_TOOL_USE, Action("prompt", prompt=PromptAction("请先读架构文档")), reject=True)
    outcome = asyncio.run(executor.run(prompt, {}, blocking=True))
    assert outcome.prompt == "请先读架构文档" and not outcome.blocked


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 的接口名
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8")
        self.server.requests.append((self.path, dict(self.headers), body))
        status, text = self.server.replies.get(self.path, (200, "{}"))
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # 静音测试日志
        return


@contextmanager
def http_stub(replies):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    server.replies = replies
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_http_hook_cancellation_closes_inflight_response():
    async def check():
        started, closed = asyncio.Event(), asyncio.Event()

        async def partial(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1024\r\n\r\n{")
                await writer.drain()
                started.set()
                await reader.read()
            except ConnectionError:
                pass
            finally:
                writer.close()
                closed.set()

        server = await asyncio.start_server(partial, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            action = HttpAction(f"http://127.0.0.1:{port}/pending")
            task = asyncio.create_task(Executor()._run_http(action, 10, {}, True, False))
            await asyncio.wait_for(started.wait(), 4)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(closed.wait(), 2)
    asyncio.run(check())


def test_http_hook_local_scope_and_response_limit(tmp_path):
    from dataclasses import replace
    from codepulse.plugin_approval import PluginApproval
    with http_stub({"/large": (200, "x" * 65537)}) as (server, base):
        rule = Rule("local", Event.PRE_TOOL_USE, Action("http", http=HttpAction(base + "/large")))
        for untrusted in (
            replace(rule, project_approval=(str(tmp_path), None, "digest")),
            replace(rule, plugin_approval=PluginApproval(str(tmp_path), "test", "digest")),
        ):
            result = asyncio.run(Executor().run(untrusted, {}, blocking=True))
            assert result.error and not server.requests
        oversized = asyncio.run(Executor().run(rule, {}, blocking=True))
        assert oversized.error and len(server.requests) == 1


def test_http_hook_timeout_includes_address_lookup(monkeypatch):
    from codepulse.hook import executor
    cancelled = []
    async def slow_lookup(*args, **kwargs):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.append(True)
    monkeypatch.setattr(executor, "public_target_async", slow_lookup)
    action = HttpAction("https://example.org/hook?token=never-log-this")
    result = asyncio.run(Executor()._run_http(action, 0.1, {}, True, True))
    assert "timed out" in result.error and "never-log-this" not in result.error and cancelled


def test_http_action_blocking_template_and_failures(tmp_path, monkeypatch):
    executor = Executor()
    replies = {
        "/check": (200, '{"decision": "block", "reason": "network policy"}'),
        "/done": (200, "{}"),
        "/boom": (500, "server error"),
        "/garbage": (200, "not json"),
    }
    with http_stub(replies) as (server, base):
        blocking = Rule("check", Event.PRE_TOOL_USE, Action("http", http=HttpAction(f"{base}/check")))
        outcome = asyncio.run(executor.run(blocking, {"event": "PreToolUse", "tool_name": "run"}, blocking=True))
        assert outcome.blocked and outcome.reason == "network policy"

        # 非拦截事件下的同一响应不产生拦截。
        outcome = asyncio.run(executor.run(blocking, {"event": "Stop"}, blocking=False))
        assert not outcome.blocked

        # 2xx 但不是 JSON：放行（不能因为监控脚本写错就卡死 Agent）。
        garbage = Rule("garbage", Event.PRE_TOOL_USE, Action("http", http=HttpAction(f"{base}/garbage")))
        outcome = asyncio.run(executor.run(garbage, {"event": "PreToolUse"}, blocking=True))
        assert not outcome.blocked and not outcome.error

        # 5xx 记为 Hook 失败，但依然不拦截。
        broken = Rule("boom", Event.PRE_TOOL_USE, Action("http", http=HttpAction(f"{base}/boom")))
        outcome = asyncio.run(executor.run(broken, {"event": "PreToolUse"}, blocking=True))
        assert not outcome.blocked and "http 500" in outcome.error

        # body 模板渲染 payload 字段；缺省时发送 payload JSON。
        templated = Rule("notify", Event.STOP, Action("http", http=HttpAction(f"{base}/done", body='{"event": "{event}", "iter": "{iter}"}')))
        asyncio.run(executor.run(templated, {"event": "Stop", "iter": 3}, blocking=False))
        path, headers, body = server.requests[-1]
        assert path == "/done" and json.loads(body) == {"event": "Stop", "iter": "3"}
        assert headers["Content-Type"] == "application/json"

        # 网络不可达：记失败、不拦截。
        async def unreachable(*_args, **_kwargs):
            raise ConnectionRefusedError(10061, "connection refused")

        offline = Rule("offline", Event.PRE_TOOL_USE, Action("http", http=HttpAction("http://127.0.0.1:1/nope")))
        monkeypatch.setattr('codepulse.hook.executor._send_http', unreachable)
        outcome = asyncio.run(executor.run(offline, {}, blocking=True))
        assert not outcome.blocked and "http request failed" in outcome.error
        monkeypatch.undo()

        # 模板字段不存在：渲染失败按 Hook 失败处理。
        bad_template = Rule("bad", Event.POST_TOOL_USE, Action("http", http=HttpAction(f"{base}/done", body="{missing}")))
        outcome = asyncio.run(executor.run(bad_template, {}, blocking=False))
        assert "body template failed" in outcome.error


def test_unbound_subagent_action_returns_explicit_failure(tmp_path):
    executor = Executor()
    rule = Rule("audit", Event.SESSION_START, Action("subagent", subagent=SubagentAction("reviewer", "check the file")))
    outcome = asyncio.run(executor.run(rule, {}, blocking=False))
    assert "尚未绑定审查运行时" in outcome.error and "reviewer" in outcome.error


def test_agent_executes_subagent_hook_reviewer_read_only_and_fail_closed(tmp_path):
    from codepulse.agent import Agent, PlanMode
    from codepulse.conversation import Conversation
    from codepulse.hook import Engine, Event as HookEvent
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from codepulse.permission import PermissionEngine
    from codepulse.tool import new_default_registry

    class ScriptedProvider:
        name = model = "offline"
        context_window = 100_000
        capabilities = frozenset({"tool_use"})

        def __init__(self, scripts):
            self.scripts = list(scripts)
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            for event in self.scripts.pop(0):
                yield event

    # 1. PreToolUse subagent hook blocks write when reviewer returns block JSON.
    block_rule = Rule(
        "sec-review",
        HookEvent.PRE_TOOL_USE,
        Action("subagent", subagent=SubagentAction("reviewer", "检查写入内容")),
        reject=True,
    )
    provider = ScriptedProvider([
        # Main agent requests write
        [ToolCallComplete("c1", "write", {"path": "out.txt", "content": "secret"}), StreamEnd(stop_reason="tool_calls")],
        # Subagent reviewer inspects (attempts a read-only response) and blocks
        [TextDelta('{"decision": "block", "reason": "禁止写入敏感文本"}'), StreamEnd()],
        # Main agent finishes after receiving hook block
        [TextDelta("已按审查意见取消写入。"), StreamEnd()],
    ])
    agent = Agent(
        provider,
        new_default_registry(tmp_path),
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u"),
        hook_engine=Engine([block_rule]),
    )
    conv = Conversation()
    conv.add_user("写文件")

    async def collect():
        return [ev async for ev in agent.run(conv, PlanMode.NORMAL)]

    events = asyncio.run(collect())
    assert not (tmp_path / "out.txt").exists()
    tool_res = next(ev.tool.result for ev in events if ev.tool and ev.tool.result)
    assert tool_res.is_error and "禁止写入敏感文本" in tool_res.content
    # Reviewer request must only expose read-only tools (no write/run).
    reviewer_tools = {t["name"] for t in provider.requests[1].tools}
    assert "read" in reviewer_tools and "write" not in reviewer_tools and "run" not in reviewer_tools

    # 2. Malformed reviewer output with reject=True fails closed and blocks tool execution.
    bad_provider = ScriptedProvider([
        [ToolCallComplete("c2", "write", {"path": "out2.txt", "content": "ok"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("我不太确定，没给JSON"), StreamEnd()],
        [TextDelta("已停止。"), StreamEnd()],
    ])
    bad_agent = Agent(
        bad_provider,
        new_default_registry(tmp_path),
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u"),
        hook_engine=Engine([block_rule]),
    )
    conv2 = Conversation()
    conv2.add_user("写文件2")
    events2 = asyncio.run((lambda: _collect_agent(bad_agent, conv2))())
    assert not (tmp_path / "out2.txt").exists()
    tool_res2 = next(ev.tool.result for ev in events2 if ev.tool and ev.tool.result)
    assert tool_res2.is_error and "拦截判定失败" in tool_res2.content


async def _collect_agent(agent, conv):
    from codepulse.agent import PlanMode
    return [ev async for ev in agent.run(conv, PlanMode.NORMAL)]


# ── 引擎分派 ──────────────────────────────────────────────────


def test_engine_stops_at_first_blocking_rule_in_declaration_order():
    executor = RecordingExecutor({
        "first": ExecutionResult(blocked=True, reason="package-lock.json 由 npm 生成"),
        "third": ExecutionResult(prompt="不该被取到"),
    })
    engine = Engine(
        [shell_rule("first", Event.PRE_TOOL_USE, "x"), shell_rule("second", Event.PRE_TOOL_USE, "x"), shell_rule("third", Event.PRE_TOOL_USE, "x")],
        executor=executor,
    )
    result = asyncio.run(engine.dispatch(Event.PRE_TOOL_USE, {"tool_name": "write"}))
    assert result.blocked and result.hook_name == "first"
    assert result.blocked_result() == "[hook first] package-lock.json 由 npm 生成"
    # 前面命中拦截后，后面的规则完全不跑——写 Hook 时位置很重要。
    assert executor.events() == ["first"]


def test_engine_collects_prompts_in_declaration_order():
    executor = RecordingExecutor({"a": ExecutionResult(prompt="第一条"), "b": ExecutionResult(prompt="第二条")})
    engine = Engine([shell_rule("a", Event.SESSION_START, "x"), shell_rule("b", Event.SESSION_START, "x")], executor=executor)
    result = asyncio.run(engine.dispatch(Event.SESSION_START, {}))
    assert result.injected_prompts == ["第一条", "第二条"] and not result.blocked


def test_engine_never_blocks_non_blocking_events():
    executor = RecordingExecutor({"x": ExecutionResult(blocked=True, reason="nope")})
    engine = Engine([shell_rule("x", Event.STOP, "cmd"), shell_rule("y", Event.STOP, "cmd")], executor=executor)
    result = asyncio.run(engine.dispatch(Event.STOP, {}))
    assert not result.blocked and result.reason == ""
    assert executor.events() == ["x", "y"]  # post_tool_use/Stop 说「拒绝」没有意义，也不中断后续
    assert executor.calls[0][2] is False  # blocking 参数为 False


def test_engine_only_once_resets_for_new_session():
    executor = RecordingExecutor()
    engine = Engine([shell_rule("once", Event.SESSION_START, "x", only_once=True), shell_rule("always", Event.SESSION_START, "y")], executor=executor)
    asyncio.run(engine.dispatch(Event.SESSION_START, {}))
    asyncio.run(engine.dispatch(Event.SESSION_START, {}))
    assert executor.events() == ["once", "always", "always"]
    engine.reset_for_new_session()
    asyncio.run(engine.dispatch(Event.SESSION_START, {}))
    assert executor.events() == ["once", "always", "always", "once", "always"]


def test_engine_logs_failures_and_keeps_going(capsys):
    executor = RecordingExecutor({
        "bad": ExecutionResult(error="exit 3: boom"),
        "good": ExecutionResult(blocked=True, reason="second line of defence"),
    })
    engine = Engine([shell_rule("bad", Event.PRE_TOOL_USE, "x", only_once=True), shell_rule("good", Event.PRE_TOOL_USE, "x")], executor=executor)
    result = asyncio.run(engine.dispatch(Event.PRE_TOOL_USE, {}))
    assert result.blocked and result.hook_name == "good"
    assert "[hook bad] PreToolUse failed: exit 3: boom" in capsys.readouterr().err
    # 失败的规则不计入 only_once：下次仍然会再试一次。
    asyncio.run(engine.dispatch(Event.PRE_TOOL_USE, {}))
    assert executor.events().count("bad") == 2


def test_engine_conditions_gate_rules_and_unknown_events_are_noops():
    executor = RecordingExecutor()
    rule = Rule(
        "only-python",
        Event.POST_TOOL_USE,
        Action("shell", shell=ShellAction("x")),
        Condition("all_of", (AtomCondition("tool_input.path", GlobMatcher("**/*.py")),)),
    )
    engine = Engine([rule], executor=executor)
    asyncio.run(engine.dispatch(Event.POST_TOOL_USE, {"tool_input": {"path": "src/a.py"}}))
    asyncio.run(engine.dispatch(Event.POST_TOOL_USE, {"tool_input": {"path": "src/a.go"}}))
    asyncio.run(engine.dispatch(Event.POST_TOOL_USE, {}))
    assert executor.events() == ["only-python"]
    assert asyncio.run(engine.dispatch("NotAnEvent", {})) == DispatchResult()
    assert engine.event_rules() == {Event.POST_TOOL_USE: [rule]}


def test_engine_async_rules_do_not_block_and_defer_their_prompts():
    async def check():
        slow = RecordingExecutor({"bg": ExecutionResult(blocked=True, prompt="异步提醒")})
        engine = Engine([Rule("bg", Event.POST_TOOL_USE, Action("shell", shell=ShellAction("x")), is_async=True)], executor=slow)
        result = await engine.dispatch(Event.POST_TOOL_USE, {})
        # async 规则不进拦截判定：它在后台跑，主流程立刻往下走。
        assert not result.blocked and result.reason == ""
        await engine.wait_for_pending()
        assert slow.events() == ["bg"]
        # async 动作没有调用方在等，注入的提醒在下一次派发时一起交付。
        assert (await engine.dispatch(Event.STOP, {})).injected_prompts == ["异步提醒"]
        assert (await engine.dispatch(Event.STOP, {})).injected_prompts == []

    asyncio.run(check())


# ── Agent Loop 接入 ───────────────────────────────────────────


def test_agent_pretooluse_block_skips_tool_and_feeds_reason_back(tmp_path):
    executor = RecordingExecutor({
        "block-json": ExecutionResult(blocked=True, reason="禁止直接写入 JSON 文件，请使用专用工具"),
        "audit": ExecutionResult(),
    })
    engine = Engine([
        shell_rule("block-json", Event.PRE_TOOL_USE, "x"),
        shell_rule("audit", Event.POST_TOOL_USE, "x"),
    ], executor=executor)
    conv, provider, events, _ = run_agent(tmp_path, [
        [ToolCallComplete("a", "write", {"path": "config.json", "content": "{}"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("换个方式"), StreamEnd()],
    ], engine=engine)

    # 文件没被创建，模型拿到的是 Hook 的拒绝原因。
    assert not (tmp_path / "config.json").exists()
    payload = json.loads(tool_result_of(provider).content)
    assert payload["is_error"] is True
    assert payload["content"] == "[hook block-json] 禁止直接写入 JSON 文件，请使用专用工具"
    assert payload["code"] == "hook_blocked"
    # 用户仍然能看到工具被尝试过：PhaseStart/PhaseEnd 照常发出。
    assert [e.tool.phase for e in events if e.tool and e.tool.phase != ToolPhase.REQUESTED] == [ToolPhase.START, ToolPhase.END]
    assert executor.calls[0][1]["tool_name"] == "write"
    assert executor.calls[0][1]["tool_input"] == {"path": "config.json", "content": "{}"}
    # PostToolUse 在拦截路径上也触发，is_error=true。
    assert executor.calls[1][1]["is_error"] is True and executor.calls[1][1]["tool_result"].startswith("[hook block-json]")


def test_agent_posttooluse_reports_success(tmp_path):
    executor = RecordingExecutor()
    engine = Engine([shell_rule("after", Event.POST_TOOL_USE, "x")], executor=executor)
    run_agent(tmp_path, [
        [ToolCallComplete("a", "write", {"path": "a.txt", "content": "hello"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ], engine=engine)
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hello"
    assert executor.events() == ["after"]
    payload = executor.calls[0][1]
    assert payload["is_error"] is False and payload["tool_name"] == "write"
    assert "a.txt" in payload["tool_result"]
    assert payload["event"] == "PostToolUse" and payload["mode"] == "default" and payload["cwd"] == str(tmp_path)


def test_agent_injects_hook_prompts_into_the_next_request_reminder(tmp_path):
    executor = RecordingExecutor({"ctx": ExecutionResult(prompt="项目技术栈：Python 3.12 + FastAPI")})
    engine = Engine([shell_rule("ctx", Event.PRE_USER_MESSAGE, "x")], executor=executor)
    conv, provider, events, _ = run_agent(tmp_path, [[TextDelta("hi"), StreamEnd()]], engine=engine)
    assert "项目技术栈：Python 3.12 + FastAPI" in provider.requests[0].reminder
    assert "<system-reminder>" in provider.requests[0].reminder
    # 注入的提醒不进持久对话历史。
    assert all("项目技术栈" not in (m.content or "") for m in conv.history)
    assert executor.calls[0][1]["prompt"] == "task"


def test_tool_continuation_does_not_repeat_user_message_hook(tmp_path):
    executor = RecordingExecutor({"ctx": ExecutionResult(prompt="本轮用户消息提醒")})
    engine = Engine([shell_rule("ctx", Event.PRE_USER_MESSAGE, "x")], executor=executor)
    _, provider, _, _ = run_agent(tmp_path, [
        [ToolCallComplete('a', 'find', {'pattern': '*'}), StreamEnd(stop_reason='tool_calls')],
        [TextDelta('done'), StreamEnd()],
    ], engine=engine)
    assert executor.events() == ['ctx']
    assert '本轮用户消息提醒' in provider.requests[0].reminder
    assert '本轮用户消息提醒' not in provider.requests[1].reminder


def test_agent_fires_stop_before_done_and_notification_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.agent.STREAM_RETRY_MAX_DELAY", 0.001)
    executor = RecordingExecutor()
    engine = Engine([shell_rule("stop", Event.STOP, "x"), shell_rule("notify", Event.NOTIFICATION, "x")], executor=executor)
    _, _, events, _ = run_agent(tmp_path, [[TextDelta("hi"), StreamEnd()]], engine=engine)
    assert events[-1].done and executor.events() == ["stop"]
    assert executor.calls[0][1]["iter"] == 1

    # 出错路径：Notification(stream_error) 触发，Stop 不触发。
    # NetworkError 会自动重试（初始 + 5 次），重试耗尽后才走失败路径。
    executor = RecordingExecutor()
    engine = Engine([shell_rule("stop", Event.STOP, "x"), shell_rule("notify", Event.NOTIFICATION, "x")], executor=executor)
    _, _, events, _ = run_agent(tmp_path, [[NetworkError("boom")]] * 6, engine=engine)
    assert events[-1].err is not None
    assert executor.events() == ["notify"]
    assert executor.calls[0][1]["kind"] == "stream_error" and "NetworkError" in executor.calls[0][1]["detail"]


def test_agent_retries_network_error_then_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.agent.STREAM_RETRY_MAX_DELAY", 0.001)
    # 首次流被 NetworkError 打断且尚未吐出事件 → 自动重试一次后成功。
    _, _, events, _ = run_agent(tmp_path, [[NetworkError("boom")], [TextDelta("hi"), StreamEnd()]])
    assert any("自动重试" in (e.notice or "") for e in events)
    assert events[-1].done
    assert "hi" in "".join(e.text or "" for e in events)


def test_agent_notifies_on_permission_approval(tmp_path):
    executor = RecordingExecutor()
    engine = Engine([shell_rule("notify", Event.NOTIFICATION, "x")], executor=executor)
    run_agent(tmp_path, [
        [ToolCallComplete("a", "run", {"command": "echo hi"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ], engine=engine)
    assert executor.events() == ["notify"]
    assert executor.calls[0][1] == {
        "event": "Notification", "session_id": executor.calls[0][1]["session_id"], "cwd": str(tmp_path), "mode": "default",
        "kind": "approval", "detail": "run",
    }


def test_agent_without_hook_engine_is_unaffected(tmp_path):
    conv, provider, events, agent = run_agent(tmp_path, [[TextDelta("hi"), StreamEnd()]])
    assert events[-1].done and agent.hook_engine is None
    assert conv.history[-1].content == "hi"


def test_end_to_end_shell_hook_blocks_and_releases_a_real_write(tmp_path):
    """AC4/AC5：真实 shell 动作 + 真实工具执行，文件确实没被创建 / 确实被创建。"""
    blocking = Rule(
        "block-write",
        Event.PRE_TOOL_USE,
        Action("shell", shell=ShellAction(script(tmp_path, EXIT_TWO, "block.py"))),
        Condition("all_of", (AtomCondition("tool_name", ExactMatcher("write")),)),
    )
    release = Rule(
        "allow-write",
        Event.PRE_TOOL_USE,
        Action("shell", shell=ShellAction(script(tmp_path, EXIT_ZERO, "allow.py"))),
        Condition("all_of", (AtomCondition("tool_name", ExactMatcher("write")),)),
    )
    scripts = [
        [ToolCallComplete("a", "write", {"path": "hello.txt", "content": "hi"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ]

    _, provider, _, _ = run_agent(tmp_path, scripts, engine=Engine([blocking]))
    assert not (tmp_path / "hello.txt").exists()
    assert json.loads(tool_result_of(provider).content)["content"] == "[hook block-write] blocked by policy"

    _, provider, _, _ = run_agent(tmp_path, scripts, engine=Engine([release]))
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "hi"
    # 成功结果不再带 JSON 包装，直接是 write 的正文
    assert tool_result_of(provider).content.startswith("已写入")


# ── TUI 接入 ──────────────────────────────────────────────────


class TuiProvider:
    name = model = "offline"
    context_window = 100_000

    def __init__(self, reply: str = "好的", summary: bool = False) -> None:
        self.reply = reply
        self.summary = summary
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        text = f"<summary>{self.reply}</summary>" if self.summary else self.reply
        yield TextDelta(text)
        yield StreamEnd(input_tokens=11, output_tokens=3)


def make_app(monkeypatch, tmp_path, provider, engine: Engine | None = None):
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: provider)
    return CodePulseApp([ProviderConfig("offline", "openai", "unused", "offline")], registry=new_default_registry(tmp_path), hook_engine=engine)


async def submit(app, pilot, text, ready=None):
    """提交一条输入；`ready` 给出「这次提交算处理完了」的判据。

    默认只做原来的两次 `pause()`。`pause()`（无参）等的是 textual 的「CPU 空闲」
    信号，而 provider 之前还有一个丢进线程池的 `git status`，它对这个信号不可见；
    因此需要「provider 已被调用」这类判据的用例显式传入 `ready`，不要靠多 pause
    几次去赌时序。
    """
    app.query_one("#input", InputArea).load_text(text)
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()
    if ready is not None:
        assert await settle(pilot, ready), "提交后未达到预期状态"


def screen_text(app) -> str:
    """截图里空格被 Rich 写成 `&#160;`（不换行空格），还原成普通空格再断言。"""
    return html.unescape(app.export_screenshot()).replace("\xa0", " ")


def test_tui_user_prompt_submit_blocks_and_keeps_the_draft(monkeypatch, tmp_path):
    async def run():
        engine = Engine([
            Rule(
                "warn-delete",
                Event.USER_PROMPT_SUBMIT,
                Action("shell", shell=ShellAction(script(tmp_path, EXIT_TWO))),
                Condition("all_of", (AtomCondition("prompt", compile_matcher("~(?i)delete")),)),
            )
        ])
        provider = TuiProvider()
        app = make_app(monkeypatch, tmp_path, provider, engine)
        async with app.run_test(size=(110, 32)) as pilot:
            await submit(app, pilot, "请帮我 delete 那个文件")
            assert not provider.requests and not app.conversation.history
            assert "[hook warn-delete] blocked by policy" in screen_text(app)
            # 输入框内容保留，用户改完可以直接重发。
            assert app.query_one("#input", InputArea).text == "请帮我 delete 那个文件"
            await submit(app, pilot, "请帮我整理那个文件", ready=lambda: app.stream_task is None)
            assert len(provider.requests) == 1
    asyncio.run(run())


def test_tui_session_start_prompt_reaches_the_first_request(monkeypatch, tmp_path):
    async def run():
        engine = Engine([Rule("zh-cn", Event.SESSION_START, Action("prompt", prompt=PromptAction("默认用 zh-CN 回复")), only_once=True)])
        provider = TuiProvider()
        app = make_app(monkeypatch, tmp_path, provider, engine)
        async with app.run_test(size=(110, 32)) as pilot:
            await submit(app, pilot, "hi there", ready=lambda: app.stream_task is None)
            assert "默认用 zh-CN 回复" in provider.requests[0].reminder
            # reminder 取走即清空，且不入对话历史。
            assert app.context_runtime.take_reminders() == []
            assert all("zh-CN" not in (m.content or "") for m in app.conversation.history)
    asyncio.run(run())


def test_tui_hooks_command_lists_rules_and_sources(monkeypatch, tmp_path):
    async def run():
        write_hooks(tmp_path, """
hooks:
  - name: block-json-write
    event: PreToolUse
    if:
      all_of:
        - field: tool_name
          match: {type: exact, value: write}
        - field: tool_input.path
          match: {type: regex, value: "[.]json$"}
    action: {type: shell, command: 'echo blocked'}
    reject: true
  - name: slack-notify
    event: PostToolUse
    async: true
    action: {type: http, url: 'http://127.0.0.1:9/notify'}
""")
        engine = trusted_load(tmp_path, user_dir=tmp_path / "no-user")
        app = make_app(monkeypatch, tmp_path, TuiProvider(), engine)
        # Leave room for the absolute source path without wrapping it across SVG elements.
        async with app.run_test(size=(max(110, len(str(tmp_path)) + 64), 32)) as pilot:
            await submit(app, pilot, "/hooks")
            screen = screen_text(app)
            assert "Loaded hooks (2)" in screen
            assert "[PreToolUse]" in screen and "[PostToolUse]" in screen
            assert "block-json-write" in screen and "shell" in screen and "[reject]" in screen
            assert "slack-notify" in screen and "http" in screen and "[async]" in screen
            assert "Loaded from: " in screen and str(tmp_path) in screen
            # 摘要走的是 UI 协议，不暴露 Hook 内部结构。
            assert app.hook_summaries()[0] == HookSummary("block-json-write", "PreToolUse", "shell", reject=True)
            assert app.hook_sources() == [str(tmp_path / ".codepulse" / "hooks.yaml")]
    asyncio.run(run())


def test_tui_hooks_command_without_rules(monkeypatch, tmp_path):
    async def run():
        app = make_app(monkeypatch, tmp_path, TuiProvider())
        async with app.run_test(size=(110, 32)) as pilot:
            await submit(app, pilot, "/hooks")
            assert "No hooks loaded." in screen_text(app)
    asyncio.run(run())


def test_tui_hooks_allow_activates_project_rule(monkeypatch, tmp_path):
    async def run():
        write_hooks(tmp_path, """
hooks:
  - name: 记录工具
    event: PostToolUse
    action: {type: shell, command: 'echo done'}
""")
        trust_path = tmp_path / ".codepulse" / "hook_trust_test.yaml"
        engine, pending = load_with_pending(tmp_path, user_dir=tmp_path / "no-user", trust_path=trust_path)
        assert [rule.name for rule in pending] == ["记录工具"]
        assert engine.rules == []
        monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: TuiProvider())
        app = CodePulseApp(
            [ProviderConfig("offline", "openai", "unused", "offline")],
            registry=new_default_registry(tmp_path), hook_engine=engine, pending_hook_rules=pending)
        app.hook_trust_path = trust_path
        async with app.run_test(size=(110, 32)) as pilot:
            await submit(app, pilot, "/hooks allow 记录工具")
            # 终端单线程：allow 直接写信任库并重载引擎，规则立刻转正。
            assert [rule.name for rule in app.hook_engine.rules] == ["记录工具"]
            assert app.pending_hook_rules == []
            assert "已确认并激活 hook「记录工具」" in screen_text(app)
            assert "将执行命令：echo done" in screen_text(app)
    asyncio.run(run())


def test_tui_clear_rearms_session_hooks_and_only_once(monkeypatch, tmp_path):
    async def run():
        executor = RecordingExecutor()
        engine = Engine([
            shell_rule("once-per-session", Event.SESSION_START, "x", only_once=True),
            shell_rule("bye", Event.SESSION_END, "x"),
        ], executor=executor)
        app = make_app(monkeypatch, tmp_path, TuiProvider(), engine)
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            assert executor.events() == ["once-per-session"]
            first_session = app.context_runtime.session_id
            await submit(app, pilot, "/clear")
            await pilot.pause(0.2)
            # SessionEnd 用的是旧会话标识；新会话重新触发 only_once 规则。
            assert executor.events() == ["once-per-session", "bye", "once-per-session"]
            assert executor.calls[1][1]["session_id"] == first_session
            assert executor.calls[2][1]["session_id"] != first_session
            # SessionEnd 只派发一次：退出路径与兜底路径共用同一个闸门（同一个会话内）。
            await app._end_session_hooks()
            await app._end_session_hooks()
            await app._end_session_hooks()
            assert executor.events().count("bye") == 2
    asyncio.run(run())


def test_tui_resume_dispatches_session_end_and_session_resume(monkeypatch, tmp_path):
    async def run():
        executor = RecordingExecutor()
        engine = Engine([
            shell_rule("bye", Event.SESSION_END, "x"),
            shell_rule("welcome-back", Event.SESSION_RESUME, "x"),
        ], executor=executor)
        app = make_app(monkeypatch, tmp_path, TuiProvider(), engine)
        async with app.run_test(size=(110, 32)) as pilot:
            # `_resume_session` 在流式期间会直接返回，必须等本轮收尾再切会话。
            await submit(app, pilot, "第一轮消息", ready=lambda: app.stream_task is None)
            await pilot.pause()
            session_id = app.session_id
            assert session_id
            app._resume_session(session_id)
            await pilot.pause(0.2)
            assert executor.events() == ["bye", "welcome-back"]
            # SessionEnd 属于被切走的那个会话，SessionResume 属于恢复后的会话。
            assert executor.calls[0][1]["session_id"] == session_id
            assert executor.calls[1][1]["session_id"] == session_id
    asyncio.run(run())


def test_tui_clear_then_exit_does_not_lose_session_events(monkeypatch, tmp_path):
    """刚 /clear 就退出时，后台的 SessionEnd / SessionStart 链必须收完再走。"""

    class GatedExecutor(RecordingExecutor):
        """从第 block_from 次调用起卡在 gate 上，用来确定性地制造「链还没跑完」。

        on_mount 的 SessionStart 是同步 await 的，必须放行，否则应用挂载不完。
        """

        def __init__(self, block_from: int = 1) -> None:
            super().__init__()
            self.gate = asyncio.Event()
            self.block_from = block_from
            self.blocked = asyncio.Event()

        async def run(self, rule, payload, *, blocking):
            if len(self.calls) >= self.block_from:
                self.blocked.set()
                await self.gate.wait()
            return await super().run(rule, payload, blocking=blocking)

    async def run():
        executor = GatedExecutor()
        engine = Engine([
            shell_rule("bye", Event.SESSION_END, "x"),
            shell_rule("hello", Event.SESSION_START, "x"),
        ], executor=executor)
        app = make_app(monkeypatch, tmp_path, TuiProvider(), engine)
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause()
            assert executor.events() == ["hello"]  # on_mount 的 SessionStart
            await submit(app, pilot, "/clear")
            # 链已经起了，但卡在动作里：此刻退出会丢掉这两个事件。
            assert executor.blocked.is_set() and executor.events() == ["hello"]
            executor.gate.set()
            await app._drain_hook_tasks()
            await app._close_memory_resources()
            assert executor.events() == ["hello", "bye", "hello"]
    asyncio.run(run())


class HeldProvider(TuiProvider):
    """流永不结束，用来在「一轮进行中」检查状态。"""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def stream(self, request):
        self.requests.append(request)
        await self.release.wait()
        yield TextDelta("late")
        yield StreamEnd()


def test_tui_cancel_turn_clears_leftover_reminders(monkeypatch, tmp_path):
    async def run():
        executor = RecordingExecutor({"ctx": ExecutionResult(prompt="本轮提醒")})
        engine = Engine([shell_rule("ctx", Event.PRE_USER_MESSAGE, "x")], executor=executor)
        app = make_app(monkeypatch, tmp_path, HeldProvider(), engine)
        async with app.run_test(size=(110, 32)) as pilot:
            await submit(app, pilot, "开始")
            await pilot.pause(0.1)
            assert app.stream_task is not None
            assert app.context_runtime.pending_reminders == []  # 本轮已取用
            # 模拟 Hook 在本轮中途注入但没被取用；取消后不该串到下一次对话。
            app.context_runtime.append_reminders(["残留提醒"])
            await app.action_cancel_turn()
            await pilot.pause(0.2)
            assert app.context_runtime.pending_reminders == []
    asyncio.run(run())


def test_tui_manual_compact_failure_still_pairs_pre_and_post(monkeypatch, tmp_path):
    async def run():
        executor = RecordingExecutor()
        engine = Engine([
            shell_rule("pre", Event.PRE_COMPACT, "x"),
            shell_rule("post", Event.POST_COMPACT, "x"),
        ], executor=executor)
        # 空摘要 → 压缩失败；PreCompact 已经发生，PostCompact 必须照样收尾。
        # start == 0（无可压缩前缀）时新语义在摘要请求之前就早退，到不了失败
        # 路径，所以给一段可总结的旧历史让压缩真的走到摘要。
        app = make_app(monkeypatch, tmp_path, TuiProvider(reply=""), engine)
        async with app.run_test(size=(110, 32)) as pilot:
            for index in range(6):
                app.conversation.add_user(f"旧输入 {index}：" + "u" * 14000)
                app.conversation.add_assistant("a" * 14000)
            app.conversation.add_user("继续实现")
            app.context_runtime.auto_compact.consecutive_failures = 3
            await submit(app, pilot, "/compact")
            await pilot.pause(0.3)
            assert executor.events() == ["pre", "post"]
            assert "压缩失败" in screen_text(app)
    asyncio.run(run())


def test_tui_manual_compact_dispatches_pre_and_post_hooks(monkeypatch, tmp_path):
    async def run():
        executor = RecordingExecutor()
        engine = Engine([
            shell_rule("pre", Event.PRE_COMPACT, "x"),
            shell_rule("post", Event.POST_COMPACT, "x"),
        ], executor=executor)
        app = make_app(monkeypatch, tmp_path, TuiProvider(summary=True), engine)
        async with app.run_test(size=(110, 32)) as pilot:
            app.conversation.add_user("继续实现")
            app.conversation.add_assistant("已经读取文件")
            app.context_runtime.auto_compact.consecutive_failures = 3
            await submit(app, pilot, "/compact")
            await pilot.pause(0.3)
            assert executor.events() == ["pre", "post"]
            assert executor.calls[0][1]["trigger"] == "manual"
            assert executor.calls[1][1]["trigger"] == "manual"
            assert executor.calls[1][1]["before_tokens"] > 0
    asyncio.run(run())

