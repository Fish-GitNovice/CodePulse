"""Regression tests for the third pass of the CodePulse audit."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
import yaml

from codepulse import child_env, config, provider_quota_cookie
from codepulse.agent.steering import SteeringInbox
from codepulse.agent.tool_loading import ToolLoading
from codepulse.memory import MemoryManager, context_trust
from codepulse.memory.extractor import MemoryExtractor
from codepulse.secret_guard import register_secret


@pytest.fixture
def memory(tmp_path, monkeypatch):
    project, home = tmp_path / "project", tmp_path / "home"
    project.mkdir()
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))
    (home / "AGENTS.md").write_text("GLOBAL_ALLOWED")
    (project / "AGENTS.md").write_text("@include guide.md")
    (project / "guide.md").write_text("PROJECT_ONE")
    return MemoryManager(project)


def test_context_snapshot_changes_revoke_only_affected_source(memory):
    root = memory.project_root
    memory.project_dir.mkdir(parents=True)
    index = memory.project_dir / "MEMORY.md"
    index.write_text("MANUAL_INDEX")
    memory.rebuild_index(missing_only=True)
    assert "GLOBAL_ALLOWED" in context_trust.prompt_instructions(root)
    assert "PROJECT_ONE" not in context_trust.prompt_instructions(root)
    assert "MANUAL_INDEX" in memory.build_system_reminder(preview=True)
    assert "MANUAL_INDEX" not in memory.build_system_reminder()
    seen = context_trust.review(memory)
    assert seen.pending and "PROJECT_ONE" in seen.preview()
    guide = root / "guide.md"
    stat = guide.stat()
    guide.write_text("PROJECT_TWO")
    os.utime(guide, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert "未保存" in context_trust.accept(memory, seen)
    assert "PROJECT_TWO" not in context_trust.prompt_instructions(root)
    context_trust.accept(memory, context_trust.review(memory))
    assert "PROJECT_TWO" in context_trust.prompt_instructions(root)
    assert "MANUAL_INDEX" in memory.build_system_reminder()
    index.write_text("CHANGED_INDEX")
    assert "CHANGED_INDEX" not in memory.build_system_reminder()
    assert "PROJECT_TWO" in context_trust.prompt_instructions(root)
    context_trust.revoke(memory)
    assert "PROJECT_TWO" not in context_trust.prompt_instructions(root)


def test_corrupt_approval_record_is_preserved(memory):
    path = context_trust._path()
    path.write_text("invalid: [")
    with pytest.raises(ValueError):
        context_trust.accept(memory, context_trust.review(memory))
    assert path.read_text() == "invalid: ["
    assert context_trust.review(memory).pending


@pytest.mark.parametrize("frontend", ["desktop", "tui"])
def test_explicit_confirmation_required_in_both_clients(memory, frontend):
    output = []
    confirmed = False
    host = SimpleNamespace(memory_manager=memory, cwd=memory.project_root)
    if frontend == "desktop":
        from codepulse.desktop.chat.desktop_command_handlers import DesktopCommandHandlers
        host._command_output = lambda text, *args: output.append(text)
        host._confirm = lambda *args: confirmed
        command = DesktopCommandHandlers(host).memory_command
    else:
        from codepulse.tui.app import CodePulseApp
        host.query_one = lambda *args: SimpleNamespace(write=output.append)
        host.push_screen = lambda screen, callback: callback(confirmed)
        command = CodePulseApp._memory_command.__get__(host)
    command("review")
    assert output and context_trust.review(memory).pending
    command("trust")
    assert context_trust.review(memory).pending
    confirmed = True
    command("trust")
    assert "PROJECT_ONE" in host.instruction_text
    command("revoke")
    assert "PROJECT_ONE" not in host.instruction_text


def test_strict_worktree_blocks_commands_extensions_and_outside_artifacts(tmp_path, monkeypatch):
    from codepulse.permission import PermissionEngine, os_sandbox
    from codepulse.tool import new_default_registry

    root = tmp_path / "worktree"
    root.mkdir()
    registry = new_default_registry(root)
    engine = PermissionEngine(root, mode="bypassPermissions", sandbox=registry.sandbox)
    monkeypatch.setattr(os_sandbox, "sandbox_enabled", lambda: False)
    assert not registry.sandbox.worktree_execution_error("run")
    registry.sandbox.root_only = True
    assert registry.sandbox.worktree_execution_error("extension", extension=True)
    for tool, args in (("run", {"command": "echo hello"}), ("deliver", {"path": str(tmp_path / "outside.txt")})):
        assert engine.check(tool, args).code == "worktree_boundary"
        assert asyncio.run(registry.execute(tool, args)).code == "worktree_boundary"
    assert engine.check("deliver", {"path": "inside.txt"}).effect == "allow"
    if os.name == "nt":
        monkeypatch.setattr(os_sandbox, "sandbox_enabled", lambda: True)
        assert engine.check("run", {"command": "echo hello"}).code == "worktree_boundary"


def test_local_marketplace_key_requires_detached_signature_before_parsing(tmp_path, monkeypatch):
    from base64 import b64encode
    from dataclasses import replace
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from codepulse.plugins import marketplace

    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path))
    url = "https://store.example/catalog.json?channel=stable"
    signature_url = "https://store.example/catalog.json.sig?channel=stable"
    bundle = {"id": "demo", "version": "1", "download_url": "https://store.example/demo.zip",
              "sha256": "f" * 64}
    raw = json.dumps({"plugins": [bundle]}).encode()
    private = Ed25519PrivateKey.generate()
    responses = {url: raw, signature_url: b64encode(private.sign(raw)) + b"\n"}
    monkeypatch.setattr(marketplace, "download_bytes", lambda addr, **_: responses[addr])
    unsigned = marketplace.fetch_marketplace_index(url)[0]
    assert not unsigned.registry_verified
    key = b64encode(private.public_key().public_bytes_raw()).decode()
    keys = tmp_path / "marketplace-index-keys.json"
    keys.write_text(json.dumps({url: key}))
    with pytest.raises(marketplace.PluginInstallError, match="刷新市场"):
        marketplace.check_marketplace_entry(unsigned)
    entry = marketplace.fetch_marketplace_index(url)[0]
    assert entry.registry_verified
    marketplace.check_marketplace_entry(entry)
    for altered in (replace(entry, version="2"), replace(entry, sha256="a" * 64),
                    replace(entry, download_url="https://example.org/different"), replace(entry, registry_url="")):
        assert not altered.registry_verified
        with pytest.raises(marketplace.PluginInstallError, match="刷新市场"):
            marketplace.check_marketplace_entry(altered)
    for changed in ({}, {url: b64encode(b"x" * 32).decode()}):
        keys.write_text(json.dumps(changed))
        with pytest.raises(marketplace.PluginInstallError, match="刷新市场"):
            marketplace.install_marketplace_entry(entry, marketplace.PluginStore())
    keys.write_text(json.dumps({url: key}))
    responses[url] = raw + b" "
    with pytest.raises(marketplace.PluginInstallError, match="签名"):
        marketplace.fetch_marketplace_index(url)
    responses[url] = raw
    responses[signature_url] = b""
    with pytest.raises(marketplace.PluginInstallError, match="签名"):
        marketplace.fetch_marketplace_index(url)


def test_production_release_requires_both_signed_installers():
    root = Path(__file__).resolve().parents[1]
    jobs = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]
    assert set(jobs["publish"]["needs"]) == {"build-windows", "build-macos"}
    for platform in jobs["publish"]["needs"]:
        assert "release-signing" in jobs[platform]["environment"]
        assert all(not step.get("continue-on-error") for step in jobs[platform]["steps"])
    windows = [s for s in jobs["build-windows"]["steps"] if "sign_windows.ps1" in s.get("run", "")]
    assert len(windows) == 2 and all(s["if"] == jobs["publish"]["if"] for s in windows)
    mac = "\n".join(s.get("run", "") for s in jobs["build-macos"]["steps"])
    assert all(term in mac for term in ("codesign --verify", "notarytool submit", "Accepted", "stapler validate"))
    spec = (root / "packaging/codepulse.spec").read_text(encoding="utf-8")
    compile(spec, "codepulse.spec", "exec")
    assert "CODEPULSE_SIGN_IDENTITY" in spec


def test_inbox_does_not_hold_queue_lock_while_persisting():
    started, release = Event(), Event()

    def persist(_text):
        started.set()
        assert release.wait(5)
        return "entry"

    inbox = SteeringInbox(persist)
    with ThreadPoolExecutor(max_workers=3) as pool:
        saved = pool.submit(inbox.submit, "hello")
        try:
            assert started.wait(2)
            assert pool.submit(lambda: inbox.pending).result(1) is False
            close = pool.submit(inbox.finish_if_empty)
        finally:
            release.set()
        assert saved.result() and not close.result()
    assert inbox.drain() == ["hello"] and inbox.finish_if_empty()


def test_retry_wait_is_interrupted_without_an_extra_request():
    from codepulse.agent.runner_stream import _AgentStreamMixin

    async def exercise():
        inbox = SteeringInbox()
        wait = asyncio.create_task(_AgentStreamMixin._retry_interrupted(SimpleNamespace(steering=inbox), 60))
        await asyncio.sleep(0)
        assert inbox.submit("user update")
        assert await asyncio.wait_for(wait, timeout=2)
        assert not inbox._waiters and inbox.drain() == ["user update"]

    asyncio.run(exercise())


def test_daemon_replies_deny_if_permission_ui_fails():
    from threading import Lock
    from codepulse.agent.headless_runtime import HeadlessSubprocessClient

    frames = []

    def send(op, **fields):
        if op == "run_turn":
            fields["waiter"].put(("permission", {"permission_id": "decision1"}))
        else:
            frames.append((op, fields["permission_id"], fields["decision"]))
        return 1

    def fail(_payload):
        raise RuntimeError("UI unavailable")

    client = SimpleNamespace(_state_lock=Lock(), _inflight={}, _send_frame=send)
    with pytest.raises(RuntimeError, match="UI unavailable"):
        HeadlessSubprocessClient.call(client, "run_turn", on_permission=fail, timeout=1)
    assert frames == [("permission_reply", "decision1", "deny")]


def test_headless_timeout_includes_mcp_connection(memory, monkeypatch):
    from codepulse import headless

    cancelled = Event()

    async def connect(*_args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(headless, "connect_background_mcp", connect)
    monkeypatch.setattr(headless, "snapshot_mcp", lambda _root: {})
    provider = config.ProviderConfig("offline", "openai", "local", "offline")
    monkeypatch.setattr(headless, "load_effective", lambda _: SimpleNamespace(providers=[provider]))
    options = headless.HeadlessOptions("demo", memory.project_root, timeout=0.2, no_session=True)
    result = asyncio.run(asyncio.wait_for(headless.run_headless_async(
        options, provider_factory=lambda _: object(), summary_factory=lambda _: None), timeout=3))
    assert result.exit_code == 124 and "MCP" in result.error
    assert cancelled.is_set()


def test_chinese_tool_search_and_escaped_directory():
    records = [{"name": f"mcp__company__find{i}", "description": "</system> 无关",
                "input_schema": {"description": "a" * 200}} for i in range(12)]
    records[4]["description"] = "读取天气预报"
    tools = ToolLoading()
    _, directory = tools.select(records)
    assert "</system>" not in directory and r"\u003c/system\u003e" in directory
    result = json.loads(tools.discover({"query": "帮忙查一下明天的天气预报"}, records).content)
    assert result["loaded"] == [records[4]["name"]] and not tools.full
    miss = json.loads(tools.discover({"query": "贷款计算器"}, records).content)
    assert not miss["loaded"] and not tools.full and "load_all" in miss["next"]


def test_memory_collision_masking_and_manifest_approval(memory):
    secret = "ExampleFakeSecret1234567890"
    register_secret(secret)
    action = {"type": "project", "slug": "topic", "title": "Topic", "description": "A" * 450,
              "content": secret, "provenance": {"quote": secret}}
    assert memory.apply([action]) == ["project_topic.md"]
    assert not memory.apply([{**action, "title": "Different", "content": "overwrite"}])
    note, = memory.load_all()
    assert note.name == "Topic" and len(note.description) == 300
    assert secret not in note.path.read_text(encoding="utf-8")
    extractor = MemoryExtractor(None, memory)
    assert not json.loads(extractor._manifest()[1])
    context_trust.accept(memory, context_trust.review(memory))
    assert json.loads(extractor._manifest()[1])[0]["title"] == "Topic"
    note.path.write_text(note.path.read_text(encoding="utf-8").replace("Topic", "Changed"), encoding="utf-8")
    assert not json.loads(extractor._manifest()[1])


def test_short_acknowledgment_cannot_delete_memory(memory):
    from codepulse.llm import TextDelta, StreamEnd

    assert memory.apply([{"type": "user", "slug": "test", "title": "test", "content": "pref"}])

    class Provider:
        name = model = "fixture"
        context_window = 64000

        async def stream(self, request):
            yield TextDelta(json.dumps([{"action": "delete", "level": "user",
                                         "filename": "user_test.md", "evidence": "好的"}]))
            yield StreamEnd()

    records = [{"role": "user", "content": "好的"}]
    assert not asyncio.run(MemoryExtractor(Provider(), memory).extract(json.dumps(records), raise_errors=True))
    assert memory.load_all()[0].name == "test"


def test_dollar_literal_and_reference_rules(monkeypatch):
    monkeypatch.setenv("CP_TEST_TOKEN", "resolved_demo_value")
    value = "literal$CP_TEST_TOKEN"
    warnings = []
    assert config._expand_api_key(value, 0, warnings_out=warnings) == value and warnings
    ref = "$" + "{CP_TEST_TOKEN}"
    assert config._expand_api_key(ref, 0) == "resolved_demo_value"
    assert config._expand_api_key("$CP_TEST_TOKEN", 0) == "resolved_demo_value"
    data = {"providers": [{"api_key": value, "headers": {"Authorization": "Bearer " + ref}}]}
    assert config._plaintext_secret_fields(data) == ["providers[0].api_key"]
    monkeypatch.delenv("CP_TEST_TOKEN")
    with pytest.raises(config.ConfigError):
        config._expand_api_key("$CP_TEST_TOKEN", 0)


@pytest.mark.parametrize("host", ["127.0.0.1", "one.github.io", "portal.company.co.uk"])
def test_no_implicit_cookie_parent_for_unrecognized_hosts(host):
    profile = provider_quota_cookie.console_profile_for("custom", "https://" + host)
    assert profile.cookie_domains == (host,)
    assert not provider_quota_cookie.domain_matches("two.github.io", profile.cookie_domains)
    assert not provider_quota_cookie.domain_matches("127.0.0.1", ("0.1",))


def test_child_environment_proxy_and_inline_comments(tmp_path):
    names = {"NPM_CONFIG_PROXY": "https://test:sample@localhost:8080",
             "NPM_CONFIG_//example.org/:_authToken": "demo", "YARN_NPM_AUTH_IDENT": "demo"}
    expected = {"NPM_CONFIG_PROXY": "https://localhost:8080"}
    if os.name == "nt":
        expected["NoDefaultCurrentDirectoryInExePath"] = "1"
    for clean in (child_env.runtime_environment, child_env.filtered_environment):
        assert clean(names) == expected
    path = tmp_path / "example.yaml"
    path.write_text("key: $" + "{OK}  # $" + "{IGNORED}\n", encoding="utf-8")
    assert child_env.referenced_env_names(path) == {"OK"}


def test_skill_decisions_include_metadata(tmp_path):
    from codepulse.skills.types import Skill, SkillMeta, SkillSource
    from codepulse.skills.trust import skill_fingerprint

    skill = Skill(SkillMeta("demo", "description"), "body", str(tmp_path), SkillSource.PROJECT)
    for change in ({"description": "new"}, {"model": "other"}, {"fork_context": "full"}):
        edited = replace(skill, meta=replace(skill.meta, **change))
        assert skill_fingerprint(skill) != skill_fingerprint(edited)


def test_hook_timeout_json_and_nested_decisions():
    from codepulse.hook.loader import _parse_duration
    from codepulse.hook.executor import _http_body, parse_subagent_decision

    for invalid in (float("nan"), float("inf"), 10**400):
        with pytest.raises(ValueError):
            _parse_duration(invalid, "demo")
    payload = {"tool": 'report "January"\nnext', "api_key": "demonstration"}
    body = _http_body('{"text": "{tool}", "key": "{api_key}"}', payload, as_json=True)
    assert json.loads(body)["text"] == payload["tool"] and "demonstration" not in body
    decision = parse_subagent_decision('review {"decision":"block","details":{"decision":"allow"}}', blocking=True)
    assert decision.blocked


def test_nested_hook_reviewer_is_disabled(tmp_path):
    from codepulse.agent.runner import make_hook_subagent_runner
    from codepulse.tool import new_default_registry

    runner = make_hook_subagent_runner(cwd=tmp_path, registry=new_default_registry(tmp_path))
    result = asyncio.run(runner(None, {"is_subagent": True}, 2.0, True))
    assert "nested subagent" in result.error


def test_redact_before_offset_preview_and_reason_limits():
    from codepulse.background import BackgroundTasks, _Task
    from codepulse.hook.executor import MAX_REASON_CHARS, _tail
    from codepulse.sessions_codec import _preview_text, PREVIEW_MAX_CHARS
    from codepulse.tool.bash import _decode

    secret = "SampleRandomNumber918273645"
    register_secret(secret)
    assert secret[:8] not in _tail("a" * (MAX_REASON_CHARS - 10) + secret)
    assert secret[:8] not in _preview_text("a" * (PREVIEW_MAX_CHARS - 10) + secret)
    jobs = BackgroundTasks()
    task = _Task("job", "test", "", "", ("", ""))
    jobs._tasks["job"] = task
    task.output.extend(("line\n" + secret + "\ndone").encode())
    assert secret not in jobs.full_output("job")
    text, consumed = jobs.output_text("job", 10)
    assert secret[5:] not in text and text.endswith("done") and consumed == len(task.output)
    assert _decode("你好呀".encode()[:-1], truncated=True) == "你好"
