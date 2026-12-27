"""Regression tests for fixes from docs/agent-harness-user-simulation-report.md."""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from codepulse.agent import Agent
from codepulse.agent.reply_calibration import _accept_calibrated, audit_reply_ux
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.prompt.capabilities import render_capabilities
from codepulse.prompt.modules import fixed_modules, render_tool_notes
from codepulse.prompt.reminder import extract_turn_ux_spec, reply_strategy_reminder
from codepulse.shell_runtime import is_wsl_bash_stub, which_shell
from codepulse.tool import new_default_registry
from codepulse.tool.bash import (
    _decode,
    _extract_python_heredoc,
    _extract_single_line_powershell,
)
from codepulse.tool.deliver import Deliver
from codepulse.tool.verification import VerifyTask
from codepulse.verification import CompletionTracker


# ---------------------------------------------------------------------------
# P1: Windows `run` shell routing, WSL stub handling, and UTF-16LE decoding
# ---------------------------------------------------------------------------


def test_p1_decode_handles_wsl_utf16le_and_mixed_utf8_streams():
    wsl_warn = "wsl: 检测到 localhost 代理配置，但未镜像到 WSL。NAT 模式下的 WSL 不支持 localhost 代理。\r\n"
    bash_err = "/bin/bash: line 1: C:\\Users\\admin\\python.exe: command not found\n"
    mixed = wsl_warn.encode("utf-16-le") + bash_err.encode("utf-8")

    decoded = _decode(mixed)
    assert "\x00" not in decoded
    assert "检测到 localhost 代理配置" in decoded
    assert "/bin/bash: line 1:" in decoded

    pure_no_bom = "wsl: Windows Subsystem for Linux has no installed distributions.\r\n".encode("utf-16-le")
    assert _decode(pure_no_bom) == "wsl: Windows Subsystem for Linux has no installed distributions.\r\n"

    # Truncated UTF-16LE with odd byte length decodes without crash or NULs.
    truncated_utf16 = pure_no_bom[:-3]
    decoded_trunc = _decode(truncated_utf16, truncated=True)
    assert "\x00" not in decoded_trunc and decoded_trunc.startswith("wsl: Windows Subsystem")

    # BOM-prefixed UTF-16LE and UTF-16BE decode cleanly without BOM residue.
    assert _decode(b"\xff\xfe" + "你好 UTF16LE\r\n".encode("utf-16-le")) == "你好 UTF16LE\r\n"
    assert _decode(b"\xfe\xff" + "你好 UTF16BE\r\n".encode("utf-16-be")) == "你好 UTF16BE\r\n"


def test_p1_single_line_powershell_and_python_heredoc_extractors():
    # Single-line PowerShell detection (LH02_r2 T5 regression)
    ps_call = "& 'C:\\Users\\admin\\Desktop\\CodePulse\\.venv\\Scripts\\python.exe' -m pytest --version"
    assert _extract_single_line_powershell(ps_call) == ("powershell", ps_call)
    assert _extract_single_line_powershell("$env:FOO = 'bar'; Write-Output $env:FOO")[0] == "powershell"
    assert _extract_single_line_powershell("Write-Output 'hello'")[0] == "powershell"

    # Ordinary cmd commands or cmd-only idioms must NOT route to PowerShell.
    assert _extract_single_line_powershell('python -m pytest -v') is None
    assert _extract_single_line_powershell("echo Get-ChildItem") is None
    assert _extract_single_line_powershell("set FOO=1 && echo %FOO%") is None
    assert _extract_single_line_powershell("& 'python.exe' -V && echo done") is None

    # Standalone Python heredoc detection (UC03_r3 T4 regression)
    heredoc = (
        '"C:\\Users\\admin\\.venv\\Scripts\\python.exe" - <<\'PY\'\n'
        "a = 1000\n"
        "print('ok', a)\n"
        "PY"
    )
    parsed = _extract_python_heredoc(heredoc)
    assert parsed is not None
    exe, flags, body = parsed
    assert exe.endswith("python.exe") and flags == []
    assert "print('ok', a)" in body

    # Unclosed or non-python heredoc must NOT extract.
    assert _extract_python_heredoc("cat <<'EOF'\nhello\nEOF") is None
    assert _extract_python_heredoc("python - <<'PY'\nprint(1)\nWRONG_TAG") is None


@pytest.mark.skipif(os.name != "nt", reason="Windows WSL stub detection and shell routing")
def test_p1_wsl_stub_detection_and_native_bash_preference(tmp_path, monkeypatch):
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    assert is_wsl_bash_stub(os.path.join(sys_root, "System32", "bash.exe")) is True
    assert is_wsl_bash_stub(r"C:\Users\demo\AppData\Local\Microsoft\WindowsApps\bash.exe") is True
    assert is_wsl_bash_stub(r"C:\Program Files\Git\bin\bash.exe") is False

    # Prefer native Git Bash over WSL stub even when System32 appears earlier in PATH.
    wsl_dir = tmp_path / "Windows" / "System32"
    git_dir = tmp_path / "Git" / "bin"
    wsl_dir.mkdir(parents=True)
    git_dir.mkdir(parents=True)
    fake_wsl = wsl_dir / "bash.exe"
    fake_git = git_dir / "bash.exe"
    fake_wsl.write_bytes(b"")
    fake_git.write_bytes(b"")

    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    combined_path = f"{wsl_dir}{os.pathsep}{git_dir}"
    resolved = which_shell("bash", path=combined_path)
    assert resolved is not None and os.path.normcase(resolved) == os.path.normcase(str(fake_git))
    assert which_shell("bash", path=str(wsl_dir), exclude_wsl_stub=True) is None
    resolved_wsl = which_shell("bash", path=str(wsl_dir), exclude_wsl_stub=False)
    assert resolved_wsl is not None and os.path.normcase(resolved_wsl) == os.path.normcase(str(fake_wsl))


@pytest.mark.skipif(os.name != "nt", reason="Windows run tool auto-routing")
def test_p1_windows_run_auto_routes_single_line_ps_and_python_heredoc(tmp_path):
    reg = new_default_registry(tmp_path)
    py_single = sys.executable.replace("'", "''")

    # 1. Single-line `& '...\python.exe'` without shell auto-routes to PowerShell and succeeds.
    res_ps = asyncio.run(reg.execute("run", {
        "command": f"& '{py_single}' -c \"print('PS_SINGLE_OK')\"",
    }))
    assert not res_ps.is_error, res_ps.content
    payload_ps = json.loads(res_ps.content)
    assert "PS_SINGLE_OK" in payload_ps["stdout"]
    assert payload_ps["shell"] == "powershell"
    assert "auto_shell_note" in payload_ps

    # 2. Explicit shell="cmd" does NOT override shell, and attaches actionable shell_hint on `&` error.
    res_cmd = asyncio.run(reg.execute("run", {
        "command": f"& '{py_single}' -V",
        "shell": "cmd",
    }))
    assert res_cmd.is_error and res_cmd.code == "nonzero_exit"
    payload_cmd = json.loads(res_cmd.content)
    assert "shell_hint" in payload_cmd and "powershell" in payload_cmd["shell_hint"]

    # 3. Standalone Python heredoc without shell executes directly via Windows Python.
    res_hd = asyncio.run(reg.execute("run", {
        "command": f'"{sys.executable}" - <<\'PY\'\nprint("HEREDOC_OK", 6 * 7)\nPY',
    }))
    assert not res_hd.is_error, res_hd.content
    payload_hd = json.loads(res_hd.content)
    assert "HEREDOC_OK 42" in payload_hd["stdout"]
    assert "auto_shell_note" in payload_hd

    # 4. Explicit shell="bash" hitting WSL stub with a Windows python heredoc runs directly via Windows Python (UC03_r3 T4).
    from codepulse.shell_runtime import which_shell as _ws
    if _ws("bash") and is_wsl_bash_stub(_ws("bash")):
        res_wsl_hd = asyncio.run(reg.execute("run", {
            "command": f'"{sys.executable}" - <<\'PY\'\nprint("WSL_HEREDOC_DIRECT_OK", 1000 == 1000)\nPY',
            "shell": "bash",
        }))
        assert not res_wsl_hd.is_error, res_wsl_hd.content
        payload_wsl_hd = json.loads(res_wsl_hd.content)
        assert "WSL_HEREDOC_DIRECT_OK True" in payload_wsl_hd["stdout"]
        assert "WSL" in payload_wsl_hd.get("auto_shell_note", "")

    # 5. Explicit deny rule for [powershell] blocks single-line auto-routing into powershell.
    from types import SimpleNamespace
    import yaml
    from codepulse.agent.context import active_agent

    perm_dir = tmp_path / ".codepulse"
    perm_dir.mkdir(exist_ok=True)
    (perm_dir / "permissions.yaml").write_text(
        yaml.safe_dump({"rules": [{"rule": "run([powershell] *)", "effect": "deny"}]}),
        encoding="utf-8",
    )
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / ".user", mode="bypassPermissions", sandbox=reg.sandbox)
    actor = SimpleNamespace(permission_engine=engine, context_manager=None, cwd=tmp_path, is_subagent=False)
    with active_agent(actor, Conversation()):
        res_denied_route = asyncio.run(reg.execute("run", {
            "command": f"& '{py_single}' -V",
        }))
    assert res_denied_route.is_error
    assert json.loads(res_denied_route.content)["shell"] == "cmd"


# ---------------------------------------------------------------------------
# P2: `verify_task` tool_result scope + non-file delivery guidance
# ---------------------------------------------------------------------------


def test_p2_verify_task_tool_result_crlf_and_json_wrapper_hint(tmp_path):
    from types import SimpleNamespace
    from codepulse.agent.context import active_agent

    reg = new_default_registry(tmp_path)
    conv = Conversation([Message("user", "跑脚本验证输出")])
    run_payload = json.dumps({
        "stdout": "line1\r\n75.0\r\n",
        "stderr": "",
        "exit_code": 0,
        "shell": "cmd",
        "output_complete": True,
    })
    conv.add_tool_result("call_run_1", run_payload, is_error=False)
    actor = SimpleNamespace(
        registry=reg,
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / ".user", mode="bypassPermissions", sandbox=reg.sandbox),
        _tool_allowed=lambda _name: True,
        tool_filter=None,
    )

    with active_agent(actor, conv):
        # 1. Outer JSON wrapper fails (preserving security boundary) AND returns clear hint.
        bad = asyncio.run(reg.execute("verify_task", {
            "checks": [{"kind": "tool_result", "tool_id": "call_run_1", "contains": '"stdout": "75.0'}],
        }))
        assert bad.is_error and bad.code == "verification_failed"
        bad_report = json.loads(bad.content)
        ev = bad_report["checks"][0]["evidence"]
        assert ev["scope"] == "command_output"
        assert "hint" in ev and "stdout/stderr" in ev["hint"]

        # 2. Unwrapped multiline output with LF matches Windows CRLF stdout cleanly.
        good = asyncio.run(reg.execute("verify_task", {
            "checks": [{"kind": "tool_result", "tool_id": "call_run_1", "contains": "line1\n75.0"}],
        }))
        assert not good.is_error, good.content

    # Schema descriptions and completion reminder explicitly document unwrapped stdout/stderr scope.
    assert "解包后的 stdout/stderr" in VerifyTask.description
    assert "stdout/stderr" in VerifyTask.parameters["properties"]["checks"]["items"]["properties"]["contains"]["description"]

    tracker = CompletionTracker(tmp_path)
    call = ToolCallComplete("call_run_2", "run", {"command": "python test.py"})
    from codepulse.tool.base import Result
    tracker.observe(call, Result(run_payload, False, "ok"), read_only=False)
    assert "解包后的输出文本" in tracker.reminder()


def test_p2_prompt_and_deliver_discourage_unsolicited_file_creation():
    by_name = {m.name: m.content for m in fixed_modules()}
    assert "清单" in by_name["actions"] and "不擅自落盘建文件" in by_name["actions"]
    assert "交付文件时用 deliver 登记主入口" in by_name["output"] or "仅在用户要求交付文件成品时" in by_name["output"]
    assert "日常" in render_tool_notes(["deliver"]) and "deliver" in render_tool_notes(["deliver"])
    assert "日常问答" in render_capabilities(["deliver"])
    assert "纯聊天可清晰交付" in Deliver.description


# ---------------------------------------------------------------------------
# P3: Conciseness/brevity recognition, calibration, status reporting, and eval check
# ---------------------------------------------------------------------------


def test_p3_turn_ux_spec_and_audit_cover_simulation_bloat_cases():
    # 1. CF05 T4: "简要讲核心机制"
    cf05 = [
        Message("user", "我们做个日均 5 万任务的异步邮件和报表导出系统，队列用什么好？"),
        Message("assistant", "用 PostgreSQL 队列。"),
        Message("user", "那万一将来某天任务失败需要指数退避重试和死信查看，PG 方案具体怎么避免两个 worker 抢同一条任务？简要讲核心机制。"),
    ]
    sp_cf05 = extract_turn_ux_spec(cf05)
    assert sp_cf05 is not None and sp_cf05.brief_requested is True
    assert "简明直答" in reply_strategy_reminder(cf05)
    assert any(v.code == "brief_request_bloat" for v in audit_reply_ux(cf05, "机制说明。" * 200))
    assert audit_reply_ux(cf05, "核心用 SELECT ... FOR UPDATE SKIP LOCKED 抢占未锁定任务，失败按重试次数递增 scheduled_at，超上限转死信状态。") == []

    # 2. LH02 T1: "简短告诉我..."
    lh02_t1 = [Message("user", "先看一下 todo.py，简短告诉我它现在支持什么功能、有什么明显隐患。")]
    sp_lh02_t1 = extract_turn_ux_spec(lh02_t1)
    assert sp_lh02_t1 is not None and sp_lh02_t1.brief_requested is True
    assert any(v.code == "brief_request_bloat" for v in audit_reply_ux(lh02_t1, "详细隐患说明。" * 80))

    # 3. LH02 T4: "一句答" + task switch + semicolon run-on caught, while non-semicolon enumeration passes
    lh02_t4 = [
        Message("user", "再加个 delete_task(task_id) 函数。顺便注意：删完以后再 add_task 不能跟现有 id 冲突。"),
        Message("assistant", "已修改。"),
        Message("user", "插入问个无关问题：Python 里 dict 和 defaultdict 最大的区别是啥？一句答。"),
    ]
    sp_lh02_t4 = extract_turn_ux_spec(lh02_t4)
    assert sp_lh02_t4 is not None and sp_lh02_t4.is_task_switch is True and sp_lh02_t4.explicit_max_sentences == 1
    assert "【长期偏好】" not in reply_strategy_reminder(lh02_t4)
    runon = "普通 `dict` 在 `d['key']` 不存在时会抛出 `KeyError`；`defaultdict` 在 `d['key']` 不存在时会自动先放一个默认工厂生成的值进去，再把它返回，因此写入时也能直接使用 `d['key'] += 1` 这类写法。"
    assert any(v.code == "explicit_max_sentences" for v in audit_reply_ux(lh02_t4, runon))
    crisp = "`dict` 访问不存在的键会抛 `KeyError`，而 `defaultdict` 会用工厂函数自动生成默认值并插入该键。"
    assert audit_reply_ux(lh02_t4, crisp) == []

    # Non-semicolon single-sentence enumeration (MD01 T4) must NOT false-positive.
    md01_t4 = [Message("user", "刚才 rate_limit.py 的单测覆盖了哪几个场景？用一句话列出来就行。")]
    enum_sent = "刚才的单测覆盖了四个场景：`cost` 参数语义（默认 1、`cost<=0` 抛 `ValueError` 且不扣减、`cost>capacity` 返回 `False` 且不扣减）、并发 `cost=1` 多线程安全、并发 `cost=3` 多线程安全，以及令牌速率回填。"
    assert audit_reply_ux(md01_t4, enum_sent) == []

    # 4. LH04 T1 ("回我四个字") + T3/T4 (no leak into verbatim translation) + T9 ("12 字以内")
    lh04_t1 = [Message("user", "先说好：接下来整个对话我都只要纯文本，严禁出现任何 Markdown 符号。明白就回我四个字。")]
    sp_lh04_t1 = extract_turn_ux_spec(lh04_t1)
    assert sp_lh04_t1 is not None and sp_lh04_t1.exact_char_count == 4
    v_lh04 = audit_reply_ux(lh04_t1, "明白，纯文本。")
    assert any(v.code == "exact_char_count" for v in v_lh04)
    assert audit_reply_ux(lh04_t1, "收到明白") == []
    assert _accept_calibrated(sp_lh04_t1, "明白，纯文本。", "收到明白", v_lh04, []) is True

    lh04_t4 = [
        *lh04_t1,
        Message("assistant", "收到明白"),
        Message("user", "太长了，压到 50 字内。"),
        Message("assistant", "停机通知。"),
        Message("user", "好。再帮我把下面这句翻译成英文：'请在周五下班前提交本月能耗报表。' 直接给译文。"),
    ]
    sp_lh04_t4 = extract_turn_ux_spec(lh04_t4)
    assert sp_lh04_t4 is not None and sp_lh04_t4.explicit_max_chars is None
    assert "【长期偏好】" in reply_strategy_reminder(lh04_t4)

    sp_12 = extract_turn_ux_spec([Message("user", "写个座右铭放办公桌，12 字以内，要沉稳。")])
    assert sp_12 is not None and sp_12.explicit_max_chars == 12

    # 5. RH04 T1 & T2 colloquial quick questions
    rh04_t1 = [Message("user", "大佬救命 我跑 py 脚本炸了：KeyError: 'user_id' 啥意思啊")]
    sp_rh04_t1 = extract_turn_ux_spec(rh04_t1)
    assert sp_rh04_t1 is not None and sp_rh04_t1.colloquial_quick_q is True
    assert any(v.code == "colloquial_quick_q_bloat" for v in audit_reply_ux(rh04_t1, "很长的教材解释。" * 80))
    assert audit_reply_ux(rh04_t1, "意思是字典里没有 'user_id' 这个键，但代码直接用 data['user_id'] 去取了。先打印 data 确认键名，或改用 data.get('user_id')。") == []

    rh04_t2 = [
        *rh04_t1,
        Message("assistant", "意思是字典里没有 'user_id' 这个键。"),
        Message("user", "代码就这行：print(data['user_id'])，有时候 data 里确实没这字段"),
    ]
    sp_rh04_t2 = extract_turn_ux_spec(rh04_t2)
    assert sp_rh04_t2 is not None and sp_rh04_t2.colloquial_quick_q is True
    assert any(v.code == "colloquial_quick_q_bloat" for v in audit_reply_ux(rh04_t2, "很长的方案枚举。" * 80))

    # 6. Permanent preference false positives eliminated
    for non_pref in (
        "写个小脚本 word_count.py 做这件事，默认把结果写到 out.csv。",
        "在 allow() 里加个 cost 参数（默认 1，校验 cost <= 0 抛 ValueError）。",
        "如果我以后想加自动 OCR 识别发票，需要预留什么字段？",
    ):
        rem = reply_strategy_reminder([Message("user", non_pref), Message("assistant", "好"), Message("user", "继续")])
        assert "【长期偏好】" not in rem, non_pref


def test_p3_agent_preserves_calibration_status_and_reminds_after_tool_round(tmp_path):
    (tmp_path / "todo.py").write_text("def load_tasks():\n    return []\n", encoding="utf-8")

    class _ScriptProvider:
        name = "mock"
        model = "mock"
        context_window = 128000
        _max_output_tokens = 1024

        def __init__(self, scripts):
            self.scripts = list(scripts)
            self.requests = []

        async def stream(self, request):
            idx = len(self.requests)
            self.requests.append(request)
            for ev in self.scripts[idx]:
                yield ev

    # 1. Calibration status is preserved on agent.reply_review_status (not overwritten to not_needed).
    main = _ScriptProvider([[TextDelta("明白，纯文本。"), StreamEnd(stop_reason="stop")]])
    reviewer = _ScriptProvider([[TextDelta("收到明白"), StreamEnd(stop_reason="stop")]])
    conv = Conversation([Message("user", "先说好：接下来整个对话我都只要纯文本。明白就回我四个字。")])
    agent = Agent(main, new_default_registry(tmp_path), reply_review_provider=reviewer)

    async def _run(a, c):
        return [ev async for ev in a.run(c)]

    asyncio.run(_run(agent, conv))
    assert conv.history[-1].content == "收到明白"
    assert agent.reply_calibration_status == "calibrated"
    assert agent.reply_review_status == "calibrated"

    # 2. On tool-using turns, iteration 2 still receives reply_strategy_reminder before writing final answer.
    main_tool = _ScriptProvider([
        [ToolCallComplete("c1", "read", {"path": "todo.py"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("目前支持 load_tasks() 返回空列表；隐患是未持久化任务。"), StreamEnd(stop_reason="stop")],
    ])
    conv2 = Conversation([Message("user", "先看一下 todo.py，简短告诉我它现在支持什么功能、有什么明显隐患。")])
    agent2 = Agent(main_tool, new_default_registry(tmp_path))
    asyncio.run(_run(agent2, conv2))
    assert len(main_tool.requests) == 2
    assert "简明直答" in main_tool.requests[0].reminder
    assert "简明直答" in main_tool.requests[1].reminder


def test_eval_checks_handles_optional_cjk_whitespace():
    from evals.user_simulation.checks import check_turn_output
    from evals.user_simulation.schema import TurnSpec

    turn = TurnSpec(user="修改通知", must_contain_all=("3 号车间", "9"))
    res = check_turn_output(turn, "设备停机检修通知：3号车间后天上午9点至11点停机检修。")
    assert res["all_ok"] is True

    ascii_turn = TurnSpec(user="check code", must_contain_all=("def foo",))
    assert check_turn_output(ascii_turn, "deffoo()")["all_ok"] is False
