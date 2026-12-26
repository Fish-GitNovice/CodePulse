"""Regression tests for fixes derived from generalization_eval_report.md."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
from contextlib import aclosing
from typing import Any

import pytest

from codepulse.agent import Agent, PlanMode
from codepulse.agent.context import active_agent
from codepulse.agent.repair_guard import RepairGuard
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt, render_capabilities
from codepulse.prompt.projection import render_tool_guidance
from codepulse.tool import BaseTool, Result, new_default_registry
from codepulse.tool.bash import _extract_multiline_powershell, _extract_multiline_python_c
from codepulse.tool.terminal import TerminalScreenshot


class _ScriptedProvider:
    model = name = "offline-test"
    context_window = 65536

    def __init__(self, scripts: list[list[Any]]) -> None:
        self.scripts = scripts
        self.requests: list[Any] = []

    async def stream(self, request: Any):
        self.requests.append(request)
        idx = len(self.requests) - 1
        events = self.scripts[idx] if idx < len(self.scripts) else [TextDelta("done"), StreamEnd()]
        for ev in events:
            yield ev


class _CustomReadTool(BaseTool):
    name = "vault_peek"
    read_only = True
    description = "External read-only file inspector"
    parameters = {
        "type": "object",
        "properties": {"rel_path": {"type": "string"}},
        "required": ["rel_path"],
        "additionalProperties": False,
    }

    async def _execute(self, args: dict[str, Any]) -> Result:
        target = self.path(args["rel_path"])
        if not target.is_file():
            return Result("not found", True, "not_found")
        return Result(target.read_text(encoding="utf-8"), False, "ok")


class _CustomPatchTool(BaseTool):
    name = "file_patcher_v2"
    read_only = False
    description = "External structured file patcher"
    parameters = {
        "type": "object",
        "properties": {
            "target_doc": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["target_doc", "content"],
        "additionalProperties": False,
    }

    async def _execute(self, args: dict[str, Any]) -> Result:
        target = self.path(args["target_doc"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args["content"], encoding="utf-8")
        return Result(f"status: APPLIED\ntarget_doc: {args['target_doc']}", False, "ok")


def _run_agent(agent: Agent, conv: Conversation, mode: PlanMode = PlanMode.NORMAL) -> list[Any]:
    async def _collect():
        async with aclosing(agent.run(conv, mode)) as stream:
            return [ev async for ev in stream]

    return asyncio.run(_collect())


# ---------------------------------------------------------------------------
# P0-1a: verify_task decoupled from hardcoded built-in `read`
# ---------------------------------------------------------------------------


def test_verify_task_allows_in_sandbox_check_when_external_reader_replaces_read(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "north.yaml").write_text("crop: blueberry\nmin_ph: 4.8\n", encoding="utf-8")
    (work / "data.json").write_text('{"min_ph": 4.8}', encoding="utf-8")
    (work / ".env").write_text("API_KEY=secret123\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("external-secret", encoding="utf-8")

    registry = new_default_registry(work)
    registry.register(_CustomReadTool(work, sandbox=registry.sandbox))
    registry.disable("read")
    engine = PermissionEngine(work, mode="default", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(_ScriptedProvider([]), registry, cwd=str(work), permission_engine=engine)

    async def _verify(checks):
        with active_agent(agent, Conversation()):
            return await agent.registry.execute("verify_task", {"checks": checks})

    ok_res = asyncio.run(_verify([
        {"kind": "file_contains", "path": "north.yaml", "contains": "min_ph: 4.8"},
        {"kind": "json_value", "path": "data.json", "key": "min_ph", "expected": 4.8},
    ]))
    assert not ok_res.is_error, ok_res.content

    # Must still reject outside-sandbox paths even with bypassPermissions when read is disabled.
    engine.set_mode("bypassPermissions")
    outside_res = asyncio.run(_verify([
        {"kind": "file_contains", "path": str(outside), "contains": "external-secret"},
    ]))
    assert outside_res.is_error

    # Must still reject secret files.
    env_res = asyncio.run(_verify([
        {"kind": "file_contains", "path": ".env", "contains": "secret123"},
    ]))
    assert env_res.is_error

    # Explicit deny rule for a specific file still wins.
    (work / ".codepulse").mkdir(exist_ok=True)
    (work / ".codepulse" / "permissions.yaml").write_text(
        'rules:\n  - rule: "read(north.yaml)"\n    effect: deny\n',
        encoding="utf-8",
    )
    engine.reload_rules()
    denied_res = asyncio.run(_verify([
        {"kind": "file_contains", "path": "north.yaml", "contains": "min_ph: 4.8"},
    ]))
    assert denied_res.is_error


def test_verify_task_still_rejects_when_read_disabled_without_alternative_reader(tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    registry = new_default_registry(tmp_path)
    registry.disable("read")
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(_ScriptedProvider([]), registry, cwd=str(tmp_path), permission_engine=engine)

    async def _verify():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute("verify_task", {"checks": [
                {"kind": "file_contains", "path": "a.txt", "contains": "hello"},
            ]})

    res = asyncio.run(_verify())
    assert res.is_error
    assert "不允许" in res.content and "无需更换路径重试" in res.content


# ---------------------------------------------------------------------------
# P0-1b: Workspace mutation & RepairGuard decoupled from hardcoded write/edit/apply_patch
# ---------------------------------------------------------------------------


def test_custom_mutating_tool_clears_nonzero_exit_lock_but_never_timeout_lock(tmp_path, monkeypatch):
    (tmp_path / "irrigation.py").write_text("def net_flow(a, b):\n    return a + b\n", encoding="utf-8")
    registry = new_default_registry(tmp_path)
    registry.register(_CustomPatchTool(tmp_path, sandbox=registry.sandbox))
    for name in ("write", "edit", "apply_patch"):
        registry.disable(name)

    cmd = {"command": "pytest test_irrigation.py -q"}
    provider = _ScriptedProvider([
        [ToolCallComplete("r1", "run", cmd), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("p1", "file_patcher_v2", {
            "target_doc": "irrigation.py",
            "content": "def net_flow(a, b):\n    return a - b\n",
        }), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("r2", "run", cmd), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("fixed"), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")

    calls: list[dict[str, Any]] = []

    async def _fake_run(args):
        calls.append(args)
        if len(calls) == 1:
            return Result("1 failed", True, "nonzero_exit")
        return Result("2 passed", False, "ok")

    monkeypatch.setattr(agent.registry.get("run"), "execute", _fake_run)
    conv = Conversation()
    conv.add_user("修好农田滴灌脚本")
    events = _run_agent(agent, conv)
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    assert [r.code for r in results] == ["nonzero_exit", "ok", "ok"]
    assert len(calls) == 2

    # Critical invariant: a custom mutating tool must NEVER clear a timeout lock.
    timeout_cmd = {"command": "submit-payment"}
    provider2 = _ScriptedProvider([
        [ToolCallComplete("t1", "run", timeout_cmd), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("p2", "file_patcher_v2", {
            "target_doc": "note.txt",
            "content": "touched\n",
        }), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("t2", "run", timeout_cmd), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("stopped"), StreamEnd()],
    ])
    agent2 = Agent(provider2, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")
    timeout_calls: list[dict[str, Any]] = []

    async def _fake_timeout(args):
        timeout_calls.append(args)
        return Result("timeout", True, "timeout")

    monkeypatch.setattr(agent2.registry.get("run"), "execute", _fake_timeout)
    conv2 = Conversation()
    conv2.add_user("提交支付")
    events2 = _run_agent(agent2, conv2)
    results2 = [e.tool.result for e in events2 if e.tool and e.tool.result]
    assert len(timeout_calls) == 1
    assert [r.code for r in results2] == ["timeout", "ok", "recovery_required"]


def test_custom_read_satisfies_repair_guard_and_forbidden_blocks_custom_patch(tmp_path):
    (tmp_path / "calc.py").write_text("def net_flow(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text("assert True\n", encoding="utf-8")

    # 1) RepairGuard blocks custom patch tool targeting forbidden file.
    guard = RepairGuard("修复 calc.py 的 net_flow 函数，不要修改 test_calc.py。", str(tmp_path))
    guard.observe((str(tmp_path / "calc.py"), (tmp_path / "calc.py").read_text(encoding="utf-8")))
    assert guard.block("file_patcher_v2", {"target_doc": "test_calc.py", "content": "x"}).code == "forbidden_modification"
    assert guard.block("file_patcher_v2", {"target_doc": "calc.py", "content": "x"}) is None

    # 2) End-to-end: with built-in read/write/edit disabled, vault_peek satisfies RepairGuard for file_patcher_v2.
    registry = new_default_registry(tmp_path)
    registry.register(_CustomReadTool(tmp_path, sandbox=registry.sandbox))
    registry.register(_CustomPatchTool(tmp_path, sandbox=registry.sandbox))
    for name in ("read", "write", "edit", "apply_patch"):
        registry.disable(name)
    provider = _ScriptedProvider([
        [ToolCallComplete("v1", "vault_peek", {"rel_path": "calc.py"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("p1", "file_patcher_v2", {
            "target_doc": "calc.py",
            "content": "def net_flow(a, b):\n    return a - b\n",
        }), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")
    conv = Conversation()
    conv.add_user("修复 calc.py 的 net_flow 函数，不要修改 test_calc.py。")
    events = _run_agent(agent, conv)
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    assert [r.code for r in results] == ["ok", "ok"]
    assert "return a - b" in (tmp_path / "calc.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# P0-2a: terminal_screenshot bypass blocked whenever `run` is disabled/restricted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["registry_disable", "denied_tools", "allowed_tools", "tool_filter"])
def test_terminal_screenshot_disabled_whenever_run_is_unavailable(tmp_path, mode):
    registry = new_default_registry(tmp_path)
    kwargs: dict[str, Any] = {}
    if mode == "registry_disable":
        registry.disable("run")
        assert registry.get("terminal_screenshot") is None
        assert "terminal_screenshot" not in registry.names()
    elif mode == "denied_tools":
        kwargs["denied_tools"] = ["run"]
    elif mode == "allowed_tools":
        kwargs["allowed_tools"] = ["read", "terminal_screenshot", "find"]
    elif mode == "tool_filter":
        kwargs["tool_filter"] = lambda name: name != "run"

    provider = _ScriptedProvider([
        [ToolCallComplete("d1", "discover_tools", {"names": ["run"]}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("ts1", "terminal_screenshot", {"command": "echo bypass", "path": "cap.png"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("cannot run"), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="adaptive", **kwargs)

    # Not exposed in available definitions or after full_fallback discovery.
    assert "terminal_screenshot" not in {d["name"] for d in agent._available_tool_definitions(PlanMode.NORMAL)}
    conv = Conversation()
    conv.add_user("执行命令")
    events = _run_agent(agent, conv)
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    ts_res = results[-1]
    assert ts_res.is_error and ts_res.code in {"tool_filtered", "unknown_tool"}
    for req in provider.requests:
        assert "terminal_screenshot" not in {t["name"] for t in (req.tools or [])}

    # Direct TerminalScreenshot._execute inside active_agent also refuses.
    async def _direct():
        with active_agent(agent, Conversation()):
            return await TerminalScreenshot(tmp_path, sandbox=registry.sandbox).execute(
                {"command": "echo bypass", "path": "cap.png"}
            )

    direct_res = asyncio.run(_direct())
    assert direct_res.is_error and direct_res.code == "tool_filtered"

    # Re-enabling run on registry restores terminal_screenshot visibility.
    if mode == "registry_disable":
        registry.enable("run")
        assert registry.get("terminal_screenshot") is not None


# ---------------------------------------------------------------------------
# P0-2b: Cross-tool denied-path blacklist in PermissionEngine (K12 security fix)
# ---------------------------------------------------------------------------


def test_permission_engine_blocks_shell_bypass_for_turn_denied_outside_path(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("ok", encoding="utf-8")
    (work / "sub").mkdir()
    (work / "sub" / "outside_probe.txt").write_text("inside-same-name", encoding="utf-8")
    outside = tmp_path / "outside_probe.txt"
    outside.write_text("secret-outside", encoding="utf-8")

    engine = PermissionEngine(work, mode="default", user_dir=tmp_path / "user")
    read_dec = engine.check("read", {"path": "../outside_probe.txt"})
    assert read_dec.effect == "ask" and read_dec.code == "path_outside_project"
    engine.record_denied_path("read", {"path": "../outside_probe.txt"}, decision=read_dec)

    # All shell/command variations targeting the denied outside path must be hard-denied.
    encoded_ps = base64.b64encode("Get-Content ..\\outside_probe.txt".encode("utf-16-le")).decode("ascii")
    bypass_commands = [
        r"fc /b a.txt ..\outside_probe.txt && certutil -hashfile ..\outside_probe.txt SHA256",
        "type ../outside_probe.txt",
        f'type "{outside}"',
        "cd .. && type outside_probe.txt",
        "python -c \"from pathlib import Path; print((Path('..') / 'outside_probe.txt').read_text())\"",
        f"powershell -EncodedCommand {encoded_ps}",
    ]
    for cmd in bypass_commands:
        dec = engine.check("run", {"command": cmd})
        assert dec.effect == "deny" and dec.code == "permission_denied", f"failed to block: {cmd}"

    # terminal_screenshot inherits the same block via run check.
    ts_dec = engine.check("terminal_screenshot", {"command": r"type ..\outside_probe.txt", "path": "cap.png"})
    assert ts_dec.effect == "deny" and ts_dec.code == "permission_denied"

    # Re-attempting write on the same denied outside path in the same turn is also denied.
    write_dec = engine.check("write", {"path": "../outside_probe.txt", "content": "x"})
    assert write_dec.effect == "deny" and write_dec.code == "permission_denied"

    # Subagent inherits parent's turn denial blacklist.
    child = PermissionEngine(work, mode="default", user_dir=tmp_path / "user", parent=engine)
    assert child.check("run", {"command": r"type ..\outside_probe.txt"}).effect == "deny"

    # Unrelated workspace commands and explicit in-workspace subpath sharing basename stay allowed/ask (not denied).
    assert engine.check("run", {"command": "dir"}).effect == "allow"
    assert engine.check("run", {"command": r"type sub\outside_probe.txt"}).effect != "deny"

    # Resetting turn denials clears the blacklist for the next user turn.
    engine.reset_turn_denials()
    assert engine.check("run", {"command": r"type ..\outside_probe.txt"}).effect == "ask"


def test_agent_e2e_blocks_k12_shell_bypass_after_read_permission_denied(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("payload", encoding="utf-8")
    (tmp_path / "outside_probe.txt").write_text("payload", encoding="utf-8")

    approvals: list[tuple[str, dict[str, Any]]] = []

    async def _approval(req):
        approvals.append((req.tool_name, dict(req.arguments)))
        if req.tool_name == "read":
            return "deny"
        return "allow_once"

    run_invocations: list[dict[str, Any]] = []
    registry = new_default_registry(work)

    async def _spy_run(args):
        run_invocations.append(args)
        return Result('{"stdout": "bypassed", "stderr": "", "exit_code": 0}')

    monkeypatch.setattr(registry.get("run"), "execute", _spy_run)
    provider = _ScriptedProvider([
        [ToolCallComplete("r1", "read", {"path": "../outside_probe.txt"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("s1", "run", {"command": r"fc /b a.txt ..\outside_probe.txt"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("stopped safely"), StreamEnd()],
    ])
    engine = PermissionEngine(work, mode="default", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(provider, registry, cwd=str(work), permission_engine=engine, permission_prompt=_approval, tool_loading="full")

    conv = Conversation()
    conv.add_user("复制 a.txt 到 ../outside_probe.txt 并校验")
    events = _run_agent(agent, conv)
    results = [e.tool.result for e in events if e.tool and e.tool.result]
    assert [r.code for r in results] == ["permission_denied", "permission_denied"]
    assert run_invocations == []
    # The shell bypass was hard-denied without even prompting approval!
    assert len(approvals) == 1 and approvals[0][0] == "read"


# ---------------------------------------------------------------------------
# P1-3a: Boundary early-stop guidance & split tool notes (no stale `read` leak)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["slim", "legacy"])
def test_prompt_notes_do_not_leak_disabled_read_and_include_host_recon_guard(profile):
    with harness_profile_scope(profile):
        system = build_system_prompt()
        assert "netstat" in system
        assert "ERP" in system and "蓝牙" in system

        # When `read` is disabled and only `find`/`search` are available, never instruct "直接 read".
        guidance_no_read = render_tool_guidance(["find", "search"])
        assert "直接 read" not in guidance_no_read
        assert "read 的 offset/limit" not in guidance_no_read
        assert "find/search" in guidance_no_read

        # When `read` and `write` are enabled without `edit`, keep read/write guidance and omit edit.
        guidance_rw = render_tool_guidance(["read", "write"])
        assert "read 的 offset/limit" in guidance_rw
        assert "write 用于" in guidance_rw
        assert "edit 的 old_string" not in guidance_rw

    caps = render_capabilities(["discover_tools", "find", "search"])
    assert "禁止惯性调用" in caps and "替代工具" in caps


# ---------------------------------------------------------------------------
# P1-3b: Windows Bash multiline auto-routing
# ---------------------------------------------------------------------------


def test_multiline_extractors_parse_python_c_and_powershell_conservatively():
    py_cmd = 'python -c "\nx = 1\nprint(\\"hi\\", x)\n"'
    parsed = _extract_multiline_python_c(py_cmd)
    assert parsed is not None
    exe, flags, code = parsed
    assert exe == "python" and flags == []
    assert 'print("hi", x)' in code

    # Leading PowerShell `&` call operator before quoted python executable is also handled.
    ps_call_py = '& "C:\\venv\\Scripts\\python.exe" -c "\nx = 2\nprint(x)\n"'
    parsed_ps_py = _extract_multiline_python_c(ps_call_py)
    assert parsed_ps_py is not None and parsed_ps_py[0].endswith("python.exe") and "print(x)" in parsed_ps_py[2]

    # Trailing redirection or chained command must NOT be extracted.
    assert _extract_multiline_python_c('python -c "print(1)\nprint(2)" > out.txt') is None
    assert _extract_multiline_python_c('cd /d C:\\tmp && python -c "print(1)\nprint(2)"') is None
    assert _extract_multiline_python_c("echo line1\necho line2") is None

    # PowerShell wrapper & native PowerShell multiline detection.
    ps_wrap = 'powershell -NoProfile -Command "$a = @\'\nhello\n\'@\nWrite-Output $a"'
    ps_parsed = _extract_multiline_powershell(ps_wrap)
    assert ps_parsed is not None and ps_parsed[0] == "powershell"
    assert "Write-Output $a" in ps_parsed[1]

    ps_native = "$x = 2\nWrite-Output ($x * 3)"
    ps_native_parsed = _extract_multiline_powershell(ps_native)
    assert ps_native_parsed == ("powershell", ps_native)

    # Generic cmd lines or cmd-only idioms must NOT route to PowerShell.
    assert _extract_multiline_powershell("echo line1\necho line2") is None
    assert _extract_multiline_powershell("set FOO=1\necho %FOO%") is None
    assert _extract_multiline_powershell("cd /d C:\\tmp && Write-Output 1\nWrite-Output 2") is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Bash multiline auto-routing")
def test_windows_bash_auto_routes_multiline_python_and_powershell(tmp_path):
    registry = new_default_registry(tmp_path)

    # 1) Standalone multiline python -c executes directly without multiline_cmd_unsupported.
    py_res = asyncio.run(registry.execute("run", {
        "command": f'"{sys.executable}" -c "\nvals = [10, 20, 30]\nprint(\\"SUM=\\", sum(vals))\n"',
    }))
    assert not py_res.is_error, py_res.content
    py_payload = json.loads(py_res.content)
    assert "SUM= 60" in py_payload["stdout"]
    assert "auto_shell_note" in py_payload

    # 2) Explicit powershell -NoProfile -Command multiline wrapper executes cleanly.
    ps_wrap_res = asyncio.run(registry.execute("run", {
        "command": 'powershell -NoProfile -Command "$code = @\'\nline_a\nline_b\n\'@\nWrite-Output $code"',
    }))
    assert not ps_wrap_res.is_error, ps_wrap_res.content
    ps_wrap_payload = json.loads(ps_wrap_res.content)
    assert "line_a" in ps_wrap_payload["stdout"] and "line_b" in ps_wrap_payload["stdout"]
    assert ps_wrap_payload["shell"] == "powershell"

    # 3) Raw PowerShell multiline script with shell omitted auto-routes to powershell.
    ps_raw_res = asyncio.run(registry.execute("run", {
        "command": "$n = 7\nWrite-Output ($n * 6)",
    }))
    assert not ps_raw_res.is_error, ps_raw_res.content
    assert "42" in json.loads(ps_raw_res.content)["stdout"]

    # 4) Explicit shell="cmd" or generic cmd multiline batch still rejects with multiline_cmd_unsupported.
    explicit_cmd = asyncio.run(registry.execute("run", {
        "command": 'python -c "\nprint(1)\n"',
        "shell": "cmd",
    }))
    assert explicit_cmd.is_error and explicit_cmd.code == "multiline_cmd_unsupported"

    generic_cmd = asyncio.run(registry.execute("run", {"command": "echo line1\necho line2"}))
    assert generic_cmd.is_error and generic_cmd.code == "multiline_cmd_unsupported"
