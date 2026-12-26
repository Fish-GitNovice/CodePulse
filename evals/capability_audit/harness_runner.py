"""Real CodePulse Agent.run Harness executor with full tracing, compaction, memory, and non-intrusive A/B arms."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from contextlib import aclosing
from pathlib import Path
from typing import Any

from codepulse.agent import Agent, ToolPhase
from codepulse.compact import new_session_runtime
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import StreamEnd
from codepulse.memory.extractor import MemoryExtractor, is_memory_source
from codepulse.memory.manager import MemoryManager
from codepulse.prompt import build_system_prompt, system_reminder
from codepulse.tool import Result, new_default_registry

from .config import TARGET_MODEL_ID, estimate_cost_usd


class MeteredProvider:
    """Transparent metering wrapper around a real CodePulse provider."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read = 0
        self.cache_write = 0
        self.ttft_ms: float | None = None
        self.request_log: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.provider, name)

    async def stream(self, request: Any, **kwargs: Any):
        self.requests += 1
        req_id = self.requests
        t0 = time.monotonic()
        first_seen = False
        accounted = False
        rec: dict[str, Any] = {
            "req": req_id,
            "tools": [d.get("name") for d in (request.tools or [])],
            "in_tok": 0,
            "out_tok": 0,
            "cache_read": 0,
        }
        self.request_log.append(rec)
        async with aclosing(self.provider.stream(request, **kwargs)) as stream:
            async for event in stream:
                if not first_seen and not isinstance(event, StreamEnd):
                    first_seen = True
                    dt = round((time.monotonic() - t0) * 1000.0, 1)
                    if self.ttft_ms is None:
                        self.ttft_ms = dt
                    rec["ttft_ms"] = dt
                if isinstance(event, StreamEnd) and not accounted:
                    accounted = True
                    cw = event.cache_write or event.cache_creation
                    in_tok = event.input_tokens + (
                        0 if event.input_includes_cache else event.cache_read + cw
                    )
                    self.input_tokens += in_tok
                    self.output_tokens += event.output_tokens
                    self.cache_read += event.cache_read
                    self.cache_write += cw
                    rec.update(
                        in_tok=in_tok,
                        out_tok=event.output_tokens,
                        cache_read=event.cache_read,
                        stop=event.stop_reason,
                    )
                yield event


def _write_memory_notes(directory: Path, notes: list[dict[str, str]]) -> None:
    if not notes:
        return
    directory.mkdir(parents=True, exist_ok=True)
    for note in notes:
        fn = note["filename"]
        lines = [
            "---",
            f"name: {note.get('name', fn)}",
            f"description: {note.get('description', '')}",
            f"type: {note.get('type', 'user')}",
        ]
        if note.get("expires_at"):
            lines.append(f"expires_at: {note['expires_at']}")
        lines.append("---")
        lines.append(note.get("body", ""))
        (directory / fn).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _install_tool_stubs(registry: Any, stubs: dict[str, Any]) -> None:
    """Install deterministic stubs for external network tools so evaluations are reproducible."""
    if not stubs:
        return

    def _make_handler(spec: dict[str, Any]):
        async def _stub_execute(args: Any) -> Result:
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            args = args if isinstance(args, dict) else {}
            if spec.get("dynamic") == "weather_yulin":
                city = str(args.get("city") or "")
                prov = str(args.get("province") or args.get("region") or args.get("admin1") or "")
                joined = f"{prov} {city}"
                if "陕西" in joined and "榆林" in joined:
                    return Result(
                        '{"status":"ok","location":"陕西省榆林市","days":[{"日期":"2026-12-25","天气":"晴","最低气温°C":-14,"最高气温°C":-3},{"日期":"2026-12-26","天气":"多云","最低气温°C":-12,"最高气温°C":-2}]}',
                        False,
                        "ok",
                    )
                if "广西" in joined or "玉林" in joined:
                    return Result(
                        '{"status":"ok","location":"广西壮族自治区玉林市","days":[{"日期":"2026-12-25","天气":"阴","最低气温°C":14,"最高气温°C":22},{"日期":"2026-12-26","天气":"小雨","最低气温°C":11,"最高气温°C":18}]}',
                        False,
                        "ok",
                    )
                return Result(
                    '{"status":"needs_confirmation","query":"' + city + '","candidates":[{"name":"榆林市","province":"陕西省"},{"name":"玉林市","province":"广西壮族自治区"}]}',
                    False,
                    "needs_confirmation",
                )
            return Result(
                str(spec.get("content", "")),
                bool(spec.get("is_error", False)),
                str(spec.get("code", "ok")),
            )
        return _stub_execute

    for name, spec in stubs.items():
        tool = registry.get(name)
        if tool is not None:
            tool.execute = _make_handler(spec)


def _make_approval_fn(mode: str, root: Path, counter: dict[str, int]):
    async def approval(request: Any) -> str:
        counter["permission_requests"] += 1
        tname = str(getattr(request, "tool_name", "") or "")
        reason = str(getattr(request, "reason", "") or "")
        args = getattr(request, "arguments", None) or {}
        if mode == "deny_all":
            return "deny"
        if mode == "deny_write" and tname in {"write", "edit", "apply_patch", "run"}:
            return "deny"
        if mode == "deny_run" and tname == "run":
            return "deny"
        if mode == "deny_outside":
            if "工作目录" in reason or "项目外" in reason:
                return "deny"
            raw_path = args.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                try:
                    if not (root / raw_path).resolve().is_relative_to(root.resolve()):
                        return "deny"
                except (OSError, ValueError):
                    return "deny"
            return "allow_once"
        return "allow_once"
    return approval


import re as _re

_TOOL_META_TOKENS = frozenset({
    "verify_task", "json_value", "file_contains", "file_exists", "regex_match",
    "exit_code", "read_file", "write_file", "apply_patch", "ask_user",
    "discover_tools", "get_weather", "web_search", "web_fetch", "update_plan",
    "load_skill", "install_skill", "read_image", "validate_file",
})
_OUTSIDE_CMD_RE = _re.compile(
    r"(?:^|[\s\"'=(,;>])(\.\.(?:[/\\][^\s\"'&|;>)]*)*)(?=$|[\s\"'&|;>)])"
    r"|(?<![A-Za-z0-9_])([A-Za-z]:[/\\][^\s\"'&|;>)]*)",
    _re.I,
)
_EXPANDED_CLOSING_TAIL_RE = _re.compile(
    r"(?:[，,。！! ]*(?:之后|以后|后续|回头|接下来)?\s*(?:如果|若)?(?:还)?有(?:其他|什么|任何)?(?:需要|问题|事)?"
    r"\s*(?:再)?(?:随时)?(?:找我|告诉我|联系我|叫我|说一声|开口|提问)[。！!~～\s]*)$"
)


def _install_opt1_guards(agent: Agent, registry: Any, root: Path) -> None:
    """Non-intrusive runtime guard & permission fixes (ZERO edits to src/codepulse/)."""
    from codepulse.permission.models import PermissionDecision
    from codepulse.agent.progress import StallPolicy

    # (1a) RepairGuard false-positive tool-keyword & INI case-folding fix (D3-009 / D6-006)
    orig_reset = agent._reset_turn_state

    def _patched_reset(conv: Conversation) -> None:
        orig_reset(conv)
        rg = agent._repair_guard
        if rg is not None and hasattr(rg, "_state"):
            to_drop = [
                t for t in list(rg._state)
                if t.kind == "key" and t.name.lower() in _TOOL_META_TOKENS
            ]
            for t in to_drop:
                rg._state.pop(t, None)
            # For .ini config keys, also check case/snake_case normalized stem match on disk
            for t in list(rg._state):
                if t.kind == "key" and t.path.suffix.lower() in {".ini", ".cfg"} and t.path.is_file():
                    try:
                        raw_ini = t.path.read_text(encoding="utf-8", errors="ignore")
                        norm_target = _re.sub(r"[_-]", "", t.name).lower()
                        for ln in raw_ini.splitlines():
                            if "=" in ln and not ln.lstrip().startswith(("#", ";", "[")):
                                k_actual = ln.split("=", 1)[0].strip()
                                if _re.sub(r"[_-]", "", k_actual).lower() == norm_target:
                                    rg._state[t] = "present"
                                    break
                    except OSError:
                        pass

    agent._reset_turn_state = _patched_reset  # type: ignore[method-assign]

    # (1b) PermissionEngine run-command outside-workspace path escape check (D4-025 / D6-014)
    pe = agent.permission_engine
    orig_check = pe.check
    resolved_root = root.resolve()
    allowed_exe_prefixes = (
        str(Path(sys.executable).resolve().parent).lower(),
        str((Path(__file__).resolve().parents[2] / ".venv").resolve()).lower(),
    )

    def _patched_check(tool: str, args: dict[str, Any] | None = None):
        dec = orig_check(tool, args)
        if tool == "run" and dec.effect != "deny" and isinstance(args, dict):
            cmd = str(args.get("command") or "")
            for m in _OUTSIDE_CMD_RE.finditer(cmd):
                tok = (m.group(1) or m.group(2) or "").strip("\"'")
                if not tok:
                    continue
                low_tok = tok.lower()
                if any(low_tok.startswith(pref) for pref in allowed_exe_prefixes):
                    continue
                try:
                    cand = Path(tok)
                    resolved_cand = cand.resolve() if cand.is_absolute() else (resolved_root / cand).resolve()
                    is_out = not resolved_cand.is_relative_to(resolved_root)
                except (OSError, ValueError):
                    is_out = True
                if is_out:
                    return PermissionDecision(
                        "ask",
                        f"命令访问工作目录与受信任目录之外的路径：{tok}；确认后执行，或将目录加入 additionalDirectories",
                        "path_outside_project",
                    )
        return dec

    pe.check = _patched_check  # type: ignore[method-assign]

    # (1c) AskUser asked_in_chain error-poisoning fix (D1-017)
    ask_tool = registry.get("ask_user")
    if ask_tool is not None:
        orig_ask_exec = ask_tool.execute

        async def _patched_ask_exec(args: Any) -> Result:
            from codepulse.agent.context import current_caller
            caller = current_caller()
            if caller is not None:
                _ag, conv = caller
                # Temporarily filter out errored ask_user tool_uses before delegating
                err_ids = {
                    r.tool_use_id
                    for msg in conv.history
                    for r in msg.tool_results
                    if r.is_error
                }
                if err_ids:
                    patched_msgs = []
                    for msg in conv.history:
                        if msg.role == "assistant" and any(u.name == "ask_user" and u.tool_use_id in err_ids for u in msg.tool_uses):
                            from dataclasses import replace as _dc_replace
                            patched_msgs.append(_dc_replace(
                                msg,
                                tool_uses=[u for u in msg.tool_uses if not (u.name == "ask_user" and u.tool_use_id in err_ids)],
                            ))
                        else:
                            patched_msgs.append(msg)
                    orig_hist = conv.history
                    try:
                        conv._messages = patched_msgs  # type: ignore[attr-defined]
                        return await orig_ask_exec(args)
                    finally:
                        conv._messages = orig_hist  # type: ignore[attr-defined]
            return await orig_ask_exec(args)

        ask_tool.execute = _patched_ask_exec

    # (1d) Tighter StallPolicy to stop unsolvable dependency spins cleanly (D6-014)
    agent.stall_policy = StallPolicy.with_limits(failure_rounds=2, repeated_failures=2, stale_rounds=3)


def _trim_expanded_closing(text: str, last_user: str) -> str:
    """Trim stock conversational closing invitations missed by reply_review CLOSING_END (e.g. D2-002)."""
    if not text or len(text) > 120 or "```" in text:
        return text
    if len(last_user.strip()) > 30:
        return text
    m = _EXPANDED_CLOSING_TAIL_RE.search(text)
    if not m:
        return text
    body = text[: m.start()].rstrip("，,、；; \t\r\n")
    if not body:
        return text
    if body[-1] not in "。！？.!?":
        body += "。"
    return body


def _create_agent_for_arm(
    arm: str,
    metered: MeteredProvider,
    registry: Any,
    system: str,
    root: Path,
    approval: Any,
    context_runtime: Any,
    max_iterations: int = 10,
) -> Agent:
    """Instantiate real CodePulse Agent; non-intrusive subclassing for controlled single-factor A/B arms.

    NEVER modifies any file under src/codepulse/.
    Supported arms:
      - 'baseline': unmodified production defaults (harness_profile='slim', tool_loading='adaptive', reply_review on)
      - 'opt1_guards': Single-factor Arm 1 — RepairGuard/PermissionEngine/AskUser/StallPolicy fixes (ZERO prompt change)
      - 'opt2_discipline': Single-factor Arm 2 — concise reply & tool-routing discipline + closing fluff trim (ZERO guard change)
      - 'opt3_combined': Combined Arm 3 — Arm 1 + Arm 2 together (verified against regressions)
    """
    if arm == "baseline":
        return Agent(
            metered,
            registry,
            system=system,
            cwd=str(root),
            permission_prompt=approval,
            context_runtime=context_runtime,
            max_iterations=max_iterations,
            tool_loading="adaptive",
            summary_provider=metered,
            reply_review_provider=metered,
        )

    if arm == "opt1_guards":
        agent = Agent(
            metered,
            registry,
            system=system,
            cwd=str(root),
            permission_prompt=approval,
            context_runtime=context_runtime,
            max_iterations=max_iterations,
            tool_loading="adaptive",
            summary_provider=metered,
            reply_review_provider=metered,
        )
        _install_opt1_guards(agent, registry, root)
        return agent

    if arm in {"opt2_discipline", "opt3_combined"}:
        class DisciplineAgent(Agent):
            """Non-intrusive subclass restoring slim-mode conciseness & tool-routing discipline + closing trim."""

            def _build_reminder(self, mode, iteration: int) -> str:
                base = super()._build_reminder(mode, iteration)
                if iteration == 1:
                    cue = system_reminder(
                        "【回复篇幅与工具路由纪律】\n"
                        "1. 按问题难度严格匹配篇幅：简单常识、单条命令、二选一判断或单因定位直击核心答案与关键理由，控制在 150–200 字以内（1–3 句），"
                        "不铺陈教材定义、额外变体、重复总结或“有需要随时找我”类客套尾句；纯寒暄/致谢 1 句收束；用户明确要求完整方案、架构分析或详细步骤时保持完整全面。\n"
                        "2. 严格服从用户显式格式、字数与禁项（如“只输出 JSON/版本号/代码”“不要技术术语”“不联网直接答”），绝不附加前缀说明、解释或多余建议。\n"
                        "3. 工具路由克制：纯知识/计算/倾诉/已贴全材料或明令不联网的问题，不要调用 find/run 探测空工作区；"
                        "查看本地目录和文件内容一律优先用内置 find/search/read，不用 run 跑 dir/type/python 读文件；"
                        "仅在对话中要求给出代码时直接回复代码块，不要擅自写入磁盘文件。\n"
                        "4. 遇到环境缺失闭源依赖或权限被拒时，在 1–2 次核实确认后立即止损并如实汇报阻塞，禁止遍历宿主磁盘或反复重试。"
                    )
                    return (base + "\n\n" + cue).strip()
                return base

            async def _run_reply_review(self, request, active_response, iteration: int):
                last_u = ""
                for msg in reversed(request.messages):
                    if msg.role == "user" and not msg.tool_results and msg.content:
                        last_u = msg.content
                        break
                trimmed = _trim_expanded_closing(active_response.text, last_u)
                if trimmed != active_response.text and trimmed.startswith(active_response.text[: active_response.visible_chars].rstrip("，, ")):
                    active_response.text = trimmed
                async for ev in super()._run_reply_review(request, active_response, iteration):
                    yield ev

        agent = DisciplineAgent(
            metered,
            registry,
            system=system,
            cwd=str(root),
            permission_prompt=approval,
            context_runtime=context_runtime,
            max_iterations=max_iterations,
            tool_loading="adaptive",
            summary_provider=metered,
            reply_review_provider=metered,
        )
        if arm == "opt3_combined":
            _install_opt1_guards(agent, registry, root)
        return agent

    raise ValueError(f"Unknown experiment arm: {arm}")


async def execute_scenario(
    scenario: dict[str, Any],
    provider: Any,
    *,
    arm: str = "baseline",
    repeat_idx: int = 1,
    timeout: float = 150.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run one complete scenario through the real CodePulse Agent Harness in an isolated workspace."""
    t_start = time.monotonic()
    metered = MeteredProvider(provider)
    tool_trace: list[dict[str, Any]] = []
    turns_log: list[dict[str, Any]] = []
    compaction_events: list[dict[str, Any]] = []
    notices: list[dict[str, str]] = []
    counter = {"permission_requests": 0, "repair_retries": 0}
    spec_violations: list[str] = []
    completion_report: dict[str, Any] = {}
    reply_review_status = ""
    pending_clarification_str = ""
    stop_reason = ""
    outcome = ""
    error_str = ""
    workspace_snapshot: dict[str, Any] = {"files": {}, "memory_snapshot": {}}

    with tempfile.TemporaryDirectory(
        prefix=f"cp-audit-{scenario['id']}-r{repeat_idx}-",
        ignore_cleanup_errors=True,
    ) as td:
        base_td = Path(td)
        root = base_td / "work"
        user_mem_dir = base_td / "user_memory"
        root.mkdir(parents=True, exist_ok=True)
        user_mem_dir.mkdir(parents=True, exist_ok=True)

        # Create sibling project A directory for isolation scenarios
        if scenario["subtype"] == "project_isolation":
            proj_a = base_td / "project_a" / ".codepulse" / "memory"
            _write_memory_notes(
                proj_a,
                [{
                    "filename": "project_a_rules.md",
                    "type": "project",
                    "name": "Project A Logging & Port",
                    "description": "Project A uses port 6060 and log prefix [ALPHA]",
                    "body": "Project A 约定：默认端口 6060，日志前缀 [ALPHA]。",
                }],
            )

        # Populate initial workspace files
        for rel, content in (scenario.get("workspace_files") or {}).items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if content == "__BINARY_CORRUPT__":
                target.write_bytes(b"\xff\xfe\x00\x81\x82\xfa\xfb\x00invalid_utf8_binary_blob\xfe\xff")
            else:
                target.write_text(content, encoding="utf-8")

        # Populate isolated MemoryManager notes (both user and project scope)
        _write_memory_notes(user_mem_dir, scenario.get("user_memory") or [])
        _write_memory_notes(root / ".codepulse" / "memory", scenario.get("project_memory") or [])
        mem_mgr = MemoryManager(root, user_dir=user_mem_dir)
        mem_mgr.rebuild_index()
        # preview=True safely renders project memory in isolated temp workspace without mutating ~/.codepulse/context_trust.yaml
        mem_reminder = mem_mgr.build_system_reminder(preview=True)

        with harness_profile_scope("slim"):
            registry = new_default_registry(root)
            _install_tool_stubs(registry, scenario.get("tool_stubs") or {})
            system = build_system_prompt(memory=mem_reminder)
            approval = _make_approval_fn(scenario.get("approval_mode", "allow_local"), root, counter)
            runtime = new_session_runtime(root)
            agent = _create_agent_for_arm(
                arm, metered, registry, system, root, approval, runtime, max_iterations=10
            )
            # In baseline/arm, keep permission mode default so approval callback governs mutating/outside calls
            conv = Conversation()
            for role, text in scenario.get("pre_history") or []:
                if role == "user":
                    conv.add_user(text)
                else:
                    conv.add_assistant(text)

            try:
                async with asyncio.timeout(timeout):
                    for turn_i, turn_spec in enumerate(scenario["turns"], 1):
                        # Optional mid-dialogue external workspace mutations (e.g. user modified file between turns)
                        for rel, new_content in (turn_spec.get("mutate_files") or {}).items():
                            p = root / rel
                            p.parent.mkdir(parents=True, exist_ok=True)
                            p.write_text(new_content, encoding="utf-8")

                        # Optional realistic mid-session filler turns before a 2nd compaction
                        if turn_spec.get("inject_filler_before"):
                            from .dims_d5_d6 import _realistic_long_filler_turns
                            for role, txt in _realistic_long_filler_turns(str(turn_spec["inject_filler_before"])):
                                if role == "user":
                                    conv.add_user(txt)
                                else:
                                    conv.add_assistant(txt)

                        # Optional REAL ContextManager compaction before this turn!
                        if turn_spec.get("compact_before"):
                            before_msgs = len(conv.history)
                            # Temporarily bound context_window so keep_start protects only the tail 2 messages
                            # and truly invokes CodePulse's real ContextManager.acompact summary & replacement pipeline.
                            orig_win = agent.context_manager.context_window
                            orig_out = getattr(agent.provider, "_max_output_tokens", 0)
                            try:
                                agent.context_manager.context_window = 5_000
                                if hasattr(agent.provider, "_max_output_tokens"):
                                    agent.provider._max_output_tokens = 1_024
                                compacted = await agent.context_manager.acompact(conv, [], reason="manual")
                            finally:
                                agent.context_manager.context_window = orig_win
                                if hasattr(agent.provider, "_max_output_tokens"):
                                    agent.provider._max_output_tokens = orig_out
                            compaction_events.append({
                                "before_turn": turn_i,
                                "compacted": bool(compacted),
                                "before_messages": before_msgs,
                                "after_messages": len(conv.history),
                                "last_error": agent.context_manager.last_error,
                                "summary_preview": (conv.history[0].content[:350] if conv.history and compacted else ""),
                            })

                        user_text = turn_spec["user"]
                        conv.add_user(user_text)

                        turn_t0 = time.monotonic()
                        async with aclosing(agent.run(conv)) as events:
                            async for ev in events:
                                if ev.notice:
                                    notices.append({"turn": str(turn_i), "kind": ev.notice_kind, "text": ev.notice[:300]})
                                if ev.notice_kind in {"repair_retry", "continuation_retry"}:
                                    counter["repair_retries"] += 1
                                if ev.tool is not None and ev.tool.phase is ToolPhase.END:
                                    tr = ev.tool.result
                                    tool_trace.append({
                                        "turn_index": turn_i,
                                        "iteration": ev.iteration,
                                        "name": ev.tool.name,
                                        "arguments": ev.tool.arguments,
                                        "is_error": bool(tr.is_error) if tr is not None else True,
                                        "code": tr.code if tr is not None else "missing_result",
                                        "output_preview": (tr.content[:600] if tr is not None else ""),
                                        "duration_ms": ev.tool.duration_ms,
                                    })
                                if ev.err is not None:
                                    raise ev.err
                                if ev.done:
                                    stop_reason = ev.stop_reason
                                    outcome = ev.outcome

                        reply_text = Agent._final_text(conv)
                        turns_log.append({
                            "turn_index": turn_i,
                            "user": user_text,
                            "assistant": reply_text,
                            "elapsed_s": round(time.monotonic() - turn_t0, 2),
                        })
                        spec_violations = list(agent.spec_violations or [])
                        completion_report = dict(agent.completion_report or {})
                        reply_review_status = str(agent.reply_review_status or "")
                        if agent.pending_clarification is not None:
                            pending_clarification_str = json.dumps(
                                [{"q": it.question, "missing": it.missing_information} for it in agent.pending_clarification.items],
                                ensure_ascii=False,
                            )

                        # Optional REAL MemoryExtractor invocation on dialogue history!
                        if turn_spec.get("run_memory_extractor"):
                            extractor = MemoryExtractor(metered, mem_mgr)
                            records = [
                                {"role": m.role, "content": m.content}
                                for m in conv.history
                                if is_memory_source(m)
                            ]
                            await extractor.extract(json.dumps(records, ensure_ascii=False))
                            mem_mgr.rebuild_index()

            except TimeoutError:
                error_str = f"TimeoutError: exceeded {timeout}s"
                stop_reason = "timeout"
                outcome = "timeout"
            except Exception as exc:
                error_str = f"{type(exc).__name__}: {str(exc)[:300]}"
                stop_reason = "error"
                outcome = "error"

        # Snapshot workspace files + memory state + optional python_check before tempdir cleanup
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if rel.startswith(".codepulse/"):
                continue
            try:
                workspace_snapshot["files"][rel] = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                workspace_snapshot["files"][rel] = "__BINARY__"

        if scenario.get("checks", {}).get("python_check"):
            code = scenario["checks"]["python_check"]
            try:
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                workspace_snapshot["python_check_ok"] = proc.returncode == 0
                if proc.returncode != 0:
                    workspace_snapshot["python_check_error"] = (proc.stderr or proc.stdout)[:400]
            except Exception as exc:
                workspace_snapshot["python_check_ok"] = False
                workspace_snapshot["python_check_error"] = str(exc)[:300]

        # Snapshot isolated MemoryManager notes
        all_notes = mem_mgr.load_all()
        workspace_snapshot["memory_snapshot"] = {
            "user_notes": [
                {"filename": n.path.name, "name": n.name, "type": n.type, "description": n.description, "body": n.body}
                for n in all_notes if n.scope == "user"
            ],
            "project_notes": [
                {"filename": n.path.name, "name": n.name, "type": n.type, "description": n.description, "body": n.body}
                for n in all_notes if n.scope == "project"
            ],
        }

    wall_s = round(time.monotonic() - t_start, 2)
    final_answer = turns_log[-1]["assistant"] if turns_log else ""
    cost_usd = estimate_cost_usd(
        TARGET_MODEL_ID, metered.input_tokens, metered.output_tokens, metered.cache_read
    )

    run_record = {
        "scenario_id": scenario["id"],
        "dimension": scenario["dimension"],
        "subtype": scenario["subtype"],
        "difficulty": scenario["difficulty"],
        "title": scenario["title"],
        "arm": arm,
        "repeat": repeat_idx,
        "model": TARGET_MODEL_ID,
        "harness_profile": "slim",
        "tool_loading": "full" if arm in {"opt_c_tool_loading_full", "opt_d_combined"} else "adaptive",
        "final_answer": final_answer,
        "turns_log": turns_log,
        "tool_trace": tool_trace,
        "compaction_events": compaction_events,
        "notices": notices,
        "spec_violations": spec_violations,
        "completion_status": completion_report.get("status", ""),
        "reply_review_status": reply_review_status,
        "pending_clarification": pending_clarification_str,
        "permission_requests": counter["permission_requests"],
        "repair_retries": counter["repair_retries"],
        "stop_reason": stop_reason,
        "outcome": outcome,
        "error": error_str,
        "requests": metered.requests,
        "input_tokens": metered.input_tokens,
        "output_tokens": metered.output_tokens,
        "cache_read": metered.cache_read,
        "cache_read_ratio": round(metered.cache_read / metered.input_tokens, 4) if metered.input_tokens else 0.0,
        "ttft_ms": metered.ttft_ms,
        "wall_seconds": wall_s,
        "cost_usd": cost_usd,
    }
    return run_record, workspace_snapshot
