"""Pure-core tests for structural symbol extraction and VerifyTask acceptance checks."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from codepulse.agent.context import active_agent
from codepulse.conversation import Conversation
from codepulse.llm import ToolUseBlock
from codepulse.tool.symbols import (
    CodeSymbol,
    extract_symbols,
    format_file_outline,
    symbol_definition_lines,
)
from codepulse.tool.verification import VerifyTask
from test_backend_chain import agent_for


def test_extract_symbols_python_ast_and_syntax_fallback(tmp_path):
    py_src = '''
class Base:
    pass

class Worker(Base):
    async def run(
        self,
        alpha: int,
        beta: str,
        *args: object,
        very_long_keyword_only_argument_one: int = 1,
        very_long_keyword_only_argument_two: int = 2,
        **kwargs: str,
    ) -> tuple[int, str, dict[str, list[tuple[int, str]]]]:
        def inner(x):
            return x
        return (1, "ok", {})

def helper(a, *, b=2):
    return a + b
'''
    syms = extract_symbols(Path("sample.py"), py_src)
    by_name = {s.name: s for s in syms}
    assert by_name["Base"].kind == "class" and by_name["Base"].signature == "class Base"
    assert by_name["Worker"].signature == "class Worker(Base)"
    assert by_name["Worker.run"].kind == "method"
    assert "..." in by_name["Worker.run"].signature
    assert "->" in by_name["Worker.run"].signature
    assert by_name["Worker.run.inner"].kind == "method"
    assert by_name["helper"].kind == "function"
    assert by_name["helper"].signature == "def helper(a, *, b)"

    broken_py = "class Broken(\n    broken\ndef fallback_fn(x):\n    pass\n"
    fallback = extract_symbols(Path("broken.py"), broken_py)
    assert [(s.kind, s.name) for s in fallback] == [("class", "Broken"), ("def", "fallback_fn")]


def test_extract_symbols_ts_js_go_rust_jvm_and_cpp():
    ts_src = """
export interface Config {
  port: number;
}
export type Handler<T> = (v: T) => void;
export const fastArrow = (x: number) => {
  /* block } comment with ignored brace */
  const pattern = /foo[bar/]+\\//g;
  const tpl = `template } ${x}`;
  const str = "escaped \\" } string";
  const ch = '}';
  return x;
};
export class Service {
  public async fetchData(
    // comment in signature
    url: string,
  ): Promise<void> {
    if (url) {
      return;
    }
  }
}
export async function* streamItems(
  limit: number,
) {
  return limit;
}
"""
    ts_syms = extract_symbols(Path("app.ts"), ts_src)
    assert any(s.kind == "interface" and s.name == "Config" for s in ts_syms)
    assert any(s.kind == "type" and s.name == "Handler" for s in ts_syms)
    assert any(s.kind == "function" and s.name == "fastArrow" and s.end_line > s.start_line for s in ts_syms)
    assert any(s.kind == "method" and s.name == "Service.fetchData" for s in ts_syms)
    assert not any("if" in s.name for s in ts_syms)
    assert any(s.kind == "function" and s.name == "streamItems" for s in ts_syms)

    go_src = "type Server struct {\n  port int\n}\nfunc (s *Server) Start(addr string) {\n}\n"
    assert [(s.kind, s.name) for s in extract_symbols(Path("srv.go"), go_src)] == [
        ("struct", "Server"),
        ("function", "Start"),
    ]

    rs_src = "pub(crate) struct Cache<'a> {\n  raw: &'a str,\n}\nimpl<'a> Cache for Store {\n}\npub async fn warm() {\n}\n"
    rs_names = [s.name for s in extract_symbols(Path("lib.rs"), rs_src)]
    assert "Cache" in rs_names and "warm" in rs_names

    kt_src = "public data class User(val id: Int) {\n  public fun displayName(): String {\n    return \"\"\n  }\n}\n"
    assert [(s.kind, s.name) for s in extract_symbols(Path("User.kt"), kt_src)] == [
        ("class", "User"),
        ("function", "User.displayName"),
    ]

    cpp_src = "typedef struct Node {\n  int val;\n};\nint Widget::render(\n  int width,\n  int height\n) const noexcept {\n  if (width) { return 1; }\n  return 0;\n}\n"
    cpp_syms = extract_symbols(Path("widget.cpp"), cpp_src)
    assert any(s.kind == "struct" and s.name == "Node" for s in cpp_syms)
    assert any(s.kind == "function" and s.name == "Widget::render" for s in cpp_syms)


def test_symbol_definition_lines_and_format_file_outline():
    unknown_src = "# header\npublic async function boot() {}\nstruct Item {}\nplain line\n"
    assert symbol_definition_lines(Path("notes.unknown"), unknown_src) == {2, 3}
    empty_outline = format_file_outline(Path("notes.unknown"), "just plain text\nsecond line\n")
    assert "未识别到类/函数/接口" in empty_outline

    many = "\n".join(f"def fn_{i}():\n    return {i}" for i in range(6))
    outline = format_file_outline(Path("many.py"), many, max_entries=3)
    assert "6 个符号" in outline
    assert "仅展示前 3/6 个符号" in outline
    assert isinstance(extract_symbols(Path("many.py"), many)[0], CodeSymbol)


def test_verify_task_covers_file_json_tool_result_browser_ui_and_truncation(tmp_path):
    tool = VerifyTask(tmp_path)

    good_json = tmp_path / "data.json"
    good_json.write_text('{"nested": [{"secret": "sk-abcdefghijklmnopqrstuvwxyz123456"}]}', encoding="utf-8")
    bad_json = tmp_path / "nan.json"
    bad_json.write_text('{"score": NaN}', encoding="utf-8")
    notes = tmp_path / "notes.txt"
    notes.write_text("alpha beta gamma\n" + ("long-" * 1800), encoding="utf-8")

    # Standalone without active caller
    ok_res = asyncio.run(tool.execute({
        "checks": [
            {"kind": "file_contains", "path": "notes.txt", "contains": "alpha beta"},
            {"kind": "json_value", "path": "data.json", "key": "nested.0.secret", "expected": "sk-abcdefghijklmnopqrstuvwxyz123456"},
        ]
    }))
    payload = json.loads(ok_res.content)
    assert payload["status"] == "passed"
    assert "[redacted]" in payload["checks"][1]["evidence"]["actual"]

    # Negative validation branches inside VerifyTask
    err_res = asyncio.run(tool.execute({
        "checks": [
            {"kind": "file_contains", "path": "notes.txt", "contains": ""},
            {"kind": "json_value", "path": "nan.json", "key": "score", "expected": 1},
            {"kind": "json_value", "path": "data.json", "key": "nested.0"},
            {"kind": "browser", "contains": "ok"},
            {"kind": "tool_result", "tool_id": "t1", "contains": "ok"},
            {"kind": "ui", "tool_id": "t2"},
        ]
    }))
    err_payload = json.loads(err_res.content)
    assert err_res.is_error and err_res.code == "verification_failed"
    assert all(not c["passed"] for c in err_payload["checks"])

    # Inside active agent conversation: tool_result, browser_snapshot, file, and >8000 truncation
    class _FakeBrowserSnapshot:
        name = "browser_snapshot"
        read_only = True
        requires_permission = False
        parameters = {"type": "object", "properties": {}, "additionalProperties": True}

        async def execute(self, _args):
            from codepulse.tool.base import Result
            return Result(json.dumps({
                "page_id": "p1",
                "url": "https://example.test/app",
                "title": "Demo",
                "snapshot": "Welcome " + ("detail " * 1500),
                "truncated": False,
                "snapshot_id": "s1",
                "offset": 0,
                "next_offset": None,
            }))

    agent = agent_for(tmp_path)
    agent.permission_engine.set_mode("acceptEdits")
    agent.registry._tools["browser_snapshot"] = _FakeBrowserSnapshot()
    conv = Conversation()
    conv.add_assistant("", tool_uses=[
        ToolUseBlock("run-1", "run", {"command": "echo ok"}),
        ToolUseBlock("write-1", "write", {"path": "notes.txt", "content": "x"}),
    ])
    conv.add_tool_result("run-1", json.dumps({"exit_code": 0, "stdout": "build passed\n", "stderr": ""}))
    conv.add_tool_result("write-1", "ok")

    big_value = "v" * 9000
    (tmp_path / "big.json").write_text(json.dumps({"big": big_value}), encoding="utf-8")

    async def run_with_agent():
        with active_agent(agent, conv):
            return await agent.registry.execute("verify_task", {
                "checks": [
                    {"kind": "file", "path": "notes.txt"},
                    {"kind": "tool_result", "tool_id": "run-1", "contains": "build passed"},
                    {"kind": "browser", "url": "https://example.test/app", "contains": "Welcome", "page_id": "p1"},
                    {"kind": "json_value", "path": "big.json", "key": "big", "expected": big_value},
                    {"kind": "ui", "tool_id": "write-1"},  # non-run source rejected
                    {"kind": "browser", "page_id": "p1"},  # missing contains & url rejected
                ]
            })

    res_agent = asyncio.run(run_with_agent())
    agent_data = json.loads(res_agent.content)
    assert agent_data["checks"][0]["passed"] is True
    assert agent_data["checks"][1]["evidence"]["scope"] == "command_output"
    assert agent_data["checks"][2]["passed"] is True
    assert agent_data["checks"][3]["passed"] is True
    assert agent_data["checks"][3]["evidence"]["details_truncated"] is True
    assert agent_data["checks"][4]["passed"] is False
    assert agent_data["checks"][5]["passed"] is False
