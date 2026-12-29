"""Non-interactive headless runner (`codepulse run`) for scripts, CI, and evals."""
from __future__ import annotations

import argparse
import asyncio
import math
import base64
from contextlib import aclosing
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Sequence, cast

from . import __version__, sessions
from .agent import Agent, AgentOptions, AgentRuntime, CoreSessionService, Event, PlanMode
from .agent.budget import TurnLimits
from .agent.runner import make_hook_subagent_runner
from .agent.agent_tool import SubAgentHost
from .config import ConfigError, ProviderConfig, load_effective
from .conversation import Conversation
from .hook import Event as HookEvent, load_with_pending as load_hooks_with_pending
from .llm import ImageBlock, new_provider, summary_provider_for
from .memory.context_trust import prompt_instructions
from .memory.manager import MemoryManager
from .permission import PermissionEngine
from .permission.models import DECISION_UNAVAILABLE
from .permission.settings import PERMISSION_MODES
from .prompt import build_system_prompt, render_skills_catalog
from .runtime_policy import MAX_AGENT_ITERATIONS
from .runtime_services import close_provider, connect_background_mcp, snapshot_mcp
from .session.backends import ProjectBackend
from .session.controller import SessionController
from .session.hooks import HookBinding
from .skills import ActiveSkills, load_catalog_with_pending
from .tool import LoadSkillTool, new_default_registry
from .tool.images import MAX_IMAGE_BYTES, ReadImage, _media_type
from .worktree import Manager as WorktreeManager


@dataclass
class HeadlessOptions:
    prompt: str
    cwd: Path
    model: str = ""
    permission_mode: str = "default"
    max_turns: int = MAX_AGENT_ITERATIONS
    timeout: float | None = None
    output_format: str = "text"
    resume: str = ""
    no_mcp: bool = False
    no_session: bool = False
    allowed_tools: tuple[str, ...] | None = None
    images: tuple[str, ...] = ()
    reasoning: str = ""


@dataclass
class HeadlessResult:
    status: str
    outcome: str
    exit_code: int
    session_id: str
    model: str
    cwd: str
    answer: str
    error: str = ""
    blocked_tools: list[str] = field(default_factory=list)
    spec_violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    completion_report: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: float = 0.0
    cache_read: int = 0
    cache_write: int = 0
    review_usage: dict[str, int] = field(default_factory=dict)
    auxiliary_usage: dict[str, dict[str, int]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "outcome": self.outcome,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "model": self.model,
            "cwd": self.cwd,
            "answer": self.answer,
            "error": self.error,
            "blocked_tools": self.blocked_tools,
            "spec_violations": self.spec_violations,
            "warnings": self.warnings,
            "completion_report": self.completion_report,
            "tool_calls": self.tool_calls,
            "usage": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cache_read": self.cache_read,
                "cache_write": self.cache_write,
                "reply_review": self.review_usage,
                "auxiliary": self.auxiliary_usage,
            },
            "duration_ms": round(self.duration_ms, 2),
        }


def _select_provider(providers: Sequence[ProviderConfig], requested: str) -> ProviderConfig:
    if not providers:
        raise ValueError("尚未配置任何模型提供商（providers 为空）")
    if not requested:
        return providers[0]
    needle = requested.strip()
    for item in providers:
        if item.name == needle or item.model == needle:
            return item
    low = needle.casefold()
    for item in providers:
        if item.name.casefold() == low or item.model.casefold() == low:
            return item
    available = ", ".join(f"{item.name}({item.model})" for item in providers)
    raise ValueError(f"未找到模型 {requested!r}；可用配置：{available}")


def _resolve_prompt(positional: str | None, option_prompt: str | None) -> str:
    raw = option_prompt if option_prompt is not None else positional
    if raw == "-" or (raw is None and not sys.stdin.isatty()):
        raw = sys.stdin.read()
    text = (raw or "").strip()
    if not text:
        raise ValueError("缺少执行提示词：请传入 PROMPT、--prompt/-p，或通过标准输入提供内容")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codepulse run",
        description="以非交互（headless）模式运行一次 CodePulse Agent 任务",
    )
    parser.add_argument("prompt", nargs="?", help="任务提示词（传 '-' 或留空时从 stdin 读取）")
    parser.add_argument("-p", "--prompt", dest="prompt_flag", default=None, help="显式指定任务提示词")
    parser.add_argument("--cwd", "--project", dest="cwd", default=".", help="项目工作目录（默认当前目录）")
    parser.add_argument("-m", "--model", default="", help="指定模型或 provider 名称")
    parser.add_argument(
        "--permission-mode",
        choices=PERMISSION_MODES,
        default="default",
        help="权限模式（默认 default；非交互模式下需要人工确认的操作会自动拒绝）",
    )
    parser.add_argument(
        "--max-turns",
        type=int,
        default=MAX_AGENT_ITERATIONS,
        help=f"最大工具执行轮数（默认 {MAX_AGENT_ITERATIONS}）",
    )
    parser.add_argument("--timeout", type=float, default=None, help="整体运行超时时间（秒）")
    parser.add_argument(
        "--output-format",
        choices=("text", "json", "jsonl"),
        default="text",
        help="输出格式：text / json / jsonl（默认 text）",
    )
    parser.add_argument("--json", action="store_true", help="等价于 --output-format json")
    parser.add_argument("--resume", default="", help="从指定会话 ID 恢复并继续对话")
    parser.add_argument("--no-mcp", action="store_true", help="跳过连接外部 MCP 服务")
    parser.add_argument("--no-session", action="store_true", help="不写入本地会话记录和文件检查点")
    parser.add_argument("--allowed-tools", default="", help="逗号分隔的允许工具白名单")
    parser.add_argument(
        "--image",
        dest="images",
        action="append",
        default=[],
        help="附带本地图片文件（可重复指定，支持 png/jpg/webp/gif，单张不超过 5 MiB）",
    )
    parser.add_argument(
        "--reasoning",
        choices=("low", "high", "max"),
        default="",
        help="可选：覆盖本次运行的思考强度档位（low / high / max）",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="以标准输入/输出 JSONL 守护进程模式运行（Core Agent 无头协议服务）",
    )
    return parser


def parse_args(argv: Sequence[str]) -> HeadlessOptions:
    args = build_parser().parse_args(list(argv))
    if args.max_turns < 1:
        raise ValueError("--max-turns 必须为正整数")
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        raise ValueError("--timeout 必须大于 0")
    if args.resume.strip() and args.no_session:
        raise ValueError("--resume 不能与 --no-session 同时使用")
    output_format = "json" if args.json else args.output_format
    prompt = _resolve_prompt(args.prompt, args.prompt_flag)
    allowed: tuple[str, ...] | None = None
    if args.allowed_tools.strip():
        allowed = tuple(part.strip() for part in args.allowed_tools.split(",") if part.strip())
    if any(not item.strip() for item in args.images):
        raise ValueError("--image 文件路径不能为空")
    return HeadlessOptions(
        prompt=prompt,
        cwd=Path(args.cwd).resolve(),
        model=args.model,
        permission_mode=args.permission_mode,
        max_turns=args.max_turns,
        timeout=args.timeout,
        output_format=output_format,
        resume=args.resume.strip(),
        no_mcp=bool(args.no_mcp),
        no_session=bool(args.no_session),
        allowed_tools=allowed,
        images=tuple(item.strip() for item in args.images),
        reasoning=str(getattr(args, "reasoning", "") or "").strip(),
    )


def _load_image_blocks(image_paths: Sequence[str], cwd: Path) -> list[ImageBlock]:
    blocks: list[ImageBlock] = []
    for raw in image_paths:
        candidate = Path(raw)
        resolved = candidate.resolve() if candidate.is_absolute() else (cwd / candidate).resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"图片文件不存在：{resolved}")
        size = resolved.stat().st_size
        if size <= 0:
            raise ValueError(f"图片文件为空：{resolved}")
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"图片文件过大（{size} bytes > {MAX_IMAGE_BYTES} bytes）：{resolved}")
        data = resolved.read_bytes()
        if not data:
            raise ValueError(f"图片文件为空：{resolved}")
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"图片文件过大（{len(data)} bytes > {MAX_IMAGE_BYTES} bytes）：{resolved}")
        media_type = _media_type(data)
        if not media_type:
            raise ValueError(f"不支持的图片格式（仅支持 png/jpeg/webp/gif）：{resolved}")
        try:
            ReadImage._decode(data)
        except Exception as exc:
            raise ValueError(f"无法解码图片文件 {resolved}：{exc}") from exc
        blocks.append(
            ImageBlock(
                media_type=media_type,
                data=base64.b64encode(data).decode("ascii"),
                name=resolved.name,
            )
        )
    return blocks


def _emit_jsonl(record: dict[str, Any]) -> None:
    print(json.dumps(record, ensure_ascii=False), flush=True)


async def run_headless_async(
    options: HeadlessOptions,
    *,
    provider_factory: Callable[[ProviderConfig], Any] | None = None,
    summary_factory: Callable[[ProviderConfig], Any] | None = None,
) -> HeadlessResult:
    started = time.monotonic()
    cwd = options.cwd
    if not cwd.is_dir():
        raise ConfigError(f"工作目录不存在：{cwd}")
    image_blocks = _load_image_blocks(options.images, cwd)

    cfg = load_effective(cwd)
    provider_cfg = _select_provider(cfg.providers, options.model)
    if options.reasoning:
        from .reasoning import with_reasoning_level
        provider_cfg = with_reasoning_level(provider_cfg, options.reasoning)
    build_provider = provider_factory or new_provider
    provider = build_provider(provider_cfg)
    summary_provider = None
    backend = None
    mcp_manager = None
    controller: SessionController | None = None
    try:
        summary_provider = (summary_factory or summary_provider_for)(provider_cfg)

        hook_engine, _pending_hooks = load_hooks_with_pending(cwd)
        active_skills = ActiveSkills()
        skill_catalog, _pending_skills = load_catalog_with_pending(cwd)

        registry = new_default_registry(cwd)
        registry.register(LoadSkillTool(skill_catalog, active_skills, registry))
        try:
            worktree_mgr: WorktreeManager | None = WorktreeManager(str(cwd))
        except (ValueError, OSError):
            worktree_mgr = None
        backend = ProjectBackend(cwd, worktree_manager=worktree_mgr)
        for tool in backend.agent_tools:
            try:
                registry.register(tool)
            except ValueError:
                pass

        if not options.no_mcp:
            policy = {"mcp_servers": snapshot_mcp(cwd)}
            remaining = None if options.timeout is None else max(0.0, options.timeout - (time.monotonic() - started))
            deadline = asyncio.timeout(remaining)
            try:
                async with deadline:
                    mcp_manager, _mcp_problems = await connect_background_mcp(cwd, policy, registry)
            except TimeoutError:
                if not deadline.expired():
                    raise
                res = HeadlessResult(
                    status="timeout", outcome="timeout", exit_code=124, session_id="",
                    model=provider_cfg.model, cwd=str(cwd), answer="",
                    error=f"连接 MCP 时执行超时（超过 {options.timeout:g} 秒）",
                    duration_ms=(time.monotonic() - started) * 1000.0,
                )
                if options.output_format == "jsonl":
                    _emit_jsonl({"type": "done", **res.to_dict()})
                return res

        perm_mode = cast(Literal["default", "acceptEdits", "plan", "bypassPermissions"], options.permission_mode)
        engine = PermissionEngine(cwd, mode=perm_mode, sandbox=registry.sandbox)
        for tool in backend.agent_tools:
            engine.register_agent_tool(tool.name, bool(getattr(tool, "read_only", False)))
        blocked_tools: list[str] = []

        async def no_interactive_approval(request: Any) -> str:
            tool_name = str(getattr(request, "tool_name", "") or "")
            if tool_name:
                blocked_tools.append(tool_name)
            return DECISION_UNAVAILABLE

        system = build_system_prompt(
            instructions=prompt_instructions(cwd),
            memory=MemoryManager(cwd).build_system_reminder(),
            skills_catalog=render_skills_catalog(skill_catalog.to_prompt_records()),
        )
        if hook_engine is not None and hasattr(hook_engine, "set_subagent_runner"):
            hook_engine.set_subagent_runner(make_hook_subagent_runner(
                cwd=cwd,
                provider=provider,
                registry=registry,
                system_prompt=system,
                permission_engine=engine,
                summary_provider=summary_provider,
            ))

        conversation: Conversation
        session_id = ""
        hook_binding: HookBinding | None = None
        if not options.no_session:
            controller = SessionController(cwd)
            if options.resume:
                meta, loaded_conv = sessions.load_session(str(cwd), options.resume)
                controller.bind(
                    cwd,
                    loaded_conv,
                    meta.session_id,
                    active_skills=active_skills,
                    hook_engine=hook_engine,
                    synced=True,
                )
            else:
                controller.bind(
                    cwd,
                    Conversation(),
                    active_skills=active_skills,
                    hook_engine=hook_engine,
                )
            conversation = controller.conversation
            session_id = controller.runtime.session_id
            if hook_engine is not None:
                hook_binding = HookBinding(hook_engine, controller.runtime)
                await hook_binding.dispatch(
                    HookEvent.SESSION_START,
                    {"session_id": session_id, "cwd": str(cwd), "source": "resume" if options.resume else "startup"},
                )
        else:
            conversation = Conversation()

        def _subagent_provider_factory(requested_model: str) -> Any:
            if not requested_model:
                return None
            switched = provider_cfg.for_subagent_model(requested_model)
            return build_provider(switched) if switched is not None else None

        backend.host = SubAgentHost(
            provider=provider,
            registry=registry,
            permission_engine=engine,
            permission_prompt=no_interactive_approval,
            hook_engine=hook_engine,
            version=__version__,
            cwd=str(cwd),
            system_prompt=system,
            max_iterations=options.max_turns,
            file_history=getattr(controller, "file_history", None) if controller is not None else None,
            provider_factory=_subagent_provider_factory,
            summary_provider=summary_provider,
        )

        denied_tools = ["ask_user"]
        allowed_tools = list(options.allowed_tools) if options.allowed_tools is not None else None
        mode = PlanMode.PLAN if options.permission_mode == "plan" else PlanMode.NORMAL

        env_limits = TurnLimits.from_env()
        wall_limits: TurnLimits | None = env_limits
        if options.timeout is not None:
            remaining_wall = max(0.0, options.timeout - (time.monotonic() - started))
            if remaining_wall >= 5.0:
                eff_wall = (
                    min(env_limits.task_wall_budget_s, remaining_wall)
                    if env_limits.task_wall_budget_s is not None
                    else remaining_wall
                )
                wall_limits = TurnLimits(
                    task_wall_budget_s=eff_wall,
                    max_thinking_tokens_per_request=env_limits.max_thinking_tokens_per_request,
                )
        agent_options = AgentOptions(
            cwd=str(cwd),
            max_iterations=options.max_turns,
            allowed_tools=allowed_tools,
            denied_tools=denied_tools,
            turn_limits=wall_limits,
        )
        agent_runtime = AgentRuntime(
            permission_engine=engine,
            permission_prompt=no_interactive_approval,
            active_skills=active_skills,
            summary_provider=summary_provider,
            hook_engine=hook_engine,
        )
        turn_start_index = len(conversation.history)
        if controller is not None:
            agent = controller.create_agent(
                provider,
                registry,
                system,
                options=agent_options,
                runtime=agent_runtime,
            )
            controller.submit_user(
                options.prompt,
                images=image_blocks or None,
                defer_checkpoint=True,
            )
        else:
            agent = Agent(
                provider,
                registry,
                system,
                options=agent_options,
                runtime=agent_runtime,
            )
            conversation.add_user(options.prompt, images=image_blocks or None)

        prior_usage = tuple(conversation.usage)
        tool_calls: list[dict[str, Any]] = []
        outcome = ""
        stop_reason = ""
        error = ""
        input_tokens = 0
        output_tokens = 0
        cache_read = 0
        cache_write = 0
        review_usage: dict[str, int] = {}
        auxiliary_usage: dict[str, dict[str, int]] = {}
        warnings: list[str] = []
        stream_jsonl = options.output_format == "jsonl"
        timed_out = False

        async def consume_events() -> None:
            nonlocal outcome, stop_reason, error, input_tokens, output_tokens, cache_read, cache_write
            if controller is not None:
                stream: Any = controller.run(agent, mode=mode)
            else:
                service = CoreSessionService(agent, conversation)
                stream = service.run_turn(mode=mode)
            async with aclosing(stream):
                async for event in stream:
                    if not isinstance(event, Event):
                        continue
                    # Some relays omit token telemetry. Count auxiliary calls and
                    # latency even when all counters are unavailable or zero.
                    if event.usage_purpose or event.input_tokens or event.output_tokens or event.cache_read or event.cache_write:
                        input_tokens += event.input_tokens
                        output_tokens += event.output_tokens
                        cache_read += event.cache_read
                        cache_write += event.cache_write
                        if event.usage_purpose:
                            usage = auxiliary_usage.setdefault(event.usage_purpose, {})
                            usage["calls"] = usage.get("calls", 0) + 1
                            usage["elapsed_ms"] = usage.get("elapsed_ms", 0) + round(event.elapsed_ms or 0)
                            for key in ("input_tokens", "output_tokens", "cache_read", "cache_write"):
                                usage[key] = usage.get(key, 0) + getattr(event, key)
                        if event.usage_purpose in {"reply_review", "reply_calibration"}:
                            for key in ("input_tokens", "output_tokens", "cache_read", "cache_write"):
                                review_usage[key] = review_usage.get(key, 0) + getattr(event, key)
                    if event.notice and event.notice_kind == "checkpoint":
                        warnings.append(event.notice)
                        if stream_jsonl:
                            _emit_jsonl({"type": "warning", "message": event.notice})
                        elif options.output_format == "text":
                            print(event.notice, file=sys.stderr)
                    if event.text and stream_jsonl:
                        _emit_jsonl({"type": "text", "text": event.text})
                    if event.tool is not None:
                        t = event.tool
                        if t.phase.name == "START":
                            if stream_jsonl:
                                _emit_jsonl({"type": "tool_start", "id": t.tool_id, "name": t.name, "arguments": t.arguments})
                        elif t.phase.name == "END":
                            is_err = bool(t.result.is_error) if t.result is not None else False
                            code = t.result.code if t.result is not None else "ok"
                            if is_err and code in {"permission_denied", "rule", "tool_filtered", "path_outside_project"}:
                                blocked_tools.append(t.name)
                            rec = {
                                "id": t.tool_id,
                                "name": t.name,
                                "is_error": is_err,
                                "code": code,
                                "duration_ms": t.duration_ms,
                            }
                            tool_calls.append(rec)
                            if stream_jsonl:
                                _emit_jsonl({"type": "tool_end", **rec})
                    if event.err is not None:
                        error = str(event.err)
                        if stream_jsonl:
                            _emit_jsonl({"type": "error", "message": error})
                    if event.outcome:
                        outcome = event.outcome
                    if event.stop_reason:
                        stop_reason = event.stop_reason

        task = asyncio.create_task(consume_events())
        timer = None
        if options.timeout is not None:
            def _on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                task.cancel()

            remaining = max(0.0, options.timeout - (time.monotonic() - started))
            timer = asyncio.get_running_loop().call_later(remaining, _on_timeout)
        try:
            await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if not timed_out:
                raise
        finally:
            if timer is not None:
                timer.cancel()

        if timed_out:
            outcome = "timeout"
            error = f"执行超时（超过 {options.timeout:g} 秒）"
        from .agent.runner_helpers import is_synthetic_text

        answers = [
            m.content for m in conversation.history[turn_start_index:]
            if m.role == "assistant" and m.turn_status != "repair_retry"
            and m.content and not is_synthetic_text(m.content)
        ]
        answer = answers[-1] if answers else ""
        if blocked_tools and answer.strip() == "模型没有返回可显示的文本。":
            answer = ""
        if controller is not None:
            controller.save_stats(usage=(
                prior_usage[0] + input_tokens,
                prior_usage[1] + output_tokens,
                prior_usage[2] + cache_read,
                prior_usage[3] + cache_write,
            ))
            if hook_binding is not None:
                await hook_binding.dispatch(
                    HookEvent.SESSION_END,
                    {"session_id": session_id, "cwd": str(cwd), "reason": "other"},
                )

        effective_outcome = outcome
        if timed_out:
            status, exit_code = "timeout", 124
            effective_outcome = "timeout"
        elif blocked_tools and not answer and not error and stop_reason in {"", "end_turn", "stop", "empty_reply"}:
            status, exit_code = "blocked", 1
            effective_outcome = "blocked"
        elif error or outcome in {
            "error", "failed", "max_iterations", "turn_deadline", "no_progress", "cancelled", "interrupted",
        } or stop_reason in {"max_iterations", "turn_deadline", "no_progress", "cancelled", "unknown_tool_limit", "error"}:
            status, exit_code = ("blocked", 1) if outcome == "blocked" else ("failed", 1)
            if outcome == "blocked" and stop_reason in {"max_iterations", "turn_deadline", "no_progress"}:
                effective_outcome = stop_reason
        elif outcome in {"blocked", "needs_input"} or (blocked_tools and not answer):
            status, exit_code = "blocked", 1
        else:
            from .verification import task_status
            status = task_status(agent.completion_report, blocked=bool(blocked_tools))
            exit_code = 0 if status == "completed" else 1

        res = HeadlessResult(
            status=status,
            outcome=effective_outcome or ("answered" if exit_code == 0 else status),
            exit_code=exit_code,
            session_id=session_id,
            model=provider_cfg.model,
            cwd=str(cwd),
            answer=answer,
            error=error,
            blocked_tools=list(dict.fromkeys(blocked_tools)),
            spec_violations=list(agent.spec_violations),
            warnings=warnings,
            completion_report=agent.completion_report,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read=cache_read,
            cache_write=cache_write,
            review_usage=review_usage,
            auxiliary_usage=auxiliary_usage,
            duration_ms=(time.monotonic() - started) * 1000.0,
        )
        if stream_jsonl:
            _emit_jsonl({"type": "done", **res.to_dict()})
        return res
    finally:
        if backend is not None:
            await backend.close()
        if mcp_manager is not None:
            await mcp_manager.close()
        await close_provider(summary_provider)
        await close_provider(provider)
        if controller is not None:
            controller.close(close_journals=True)


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        parsed_raw = build_parser().parse_args(raw)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if parsed_raw.daemon:
        from .agent.headless_runtime import main as daemon_main

        unsupported: list[str] = []
        if parsed_raw.prompt is not None or parsed_raw.prompt_flag is not None:
            unsupported.append("prompt/-p")
        if parsed_raw.timeout is not None:
            unsupported.append("--timeout")
        if parsed_raw.json or parsed_raw.output_format != "text":
            unsupported.append("--json/--output-format")
        if parsed_raw.resume:
            unsupported.append("--resume")
        if parsed_raw.no_mcp:
            unsupported.append("--no-mcp")
        if parsed_raw.no_session:
            unsupported.append("--no-session")
        if parsed_raw.images:
            unsupported.append("--image")
        if unsupported:
            print(
                f"[codepulse run] --daemon 模式不支持以下参数：{', '.join(unsupported)}",
                file=sys.stderr,
            )
            return 2

        daemon_args = ["--cwd", parsed_raw.cwd, "--permission-mode", parsed_raw.permission_mode]
        if parsed_raw.model:
            daemon_args.extend(["--model", parsed_raw.model])
        if parsed_raw.max_turns != MAX_AGENT_ITERATIONS:
            daemon_args.extend(["--max-turns", str(parsed_raw.max_turns)])
        if parsed_raw.allowed_tools.strip():
            daemon_args.extend(["--allowed-tools", parsed_raw.allowed_tools.strip()])
        return daemon_main(daemon_args)
    try:
        options = parse_args(raw)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    except ValueError as exc:
        print(f"[codepulse run] 参数错误：{exc}", file=sys.stderr)
        return 2
    from . import userdirs
    from .runtime_logging import configure_app_logging

    configure_app_logging("cli.log", userdirs.path("logs"), handler_tag="_codepulse_cli_log")

    try:
        result = asyncio.run(run_headless_async(options))
    except (ConfigError, ValueError, FileNotFoundError) as exc:
        if options.output_format == "json":
            print(json.dumps({"status": "error", "error": str(exc), "exit_code": 2}, ensure_ascii=False))
        else:
            print(f"[codepulse run] 错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130

    if options.output_format == "json":
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    elif options.output_format == "text":
        from .terminal_text import strip_terminal_escapes
        if result.answer:
            print(strip_terminal_escapes(result.answer))
        if result.status in {'partial', 'blocked'}:
            from .verification import completion_notice
            detail = completion_notice(result.completion_report)
            print(f"[codepulse run] {result.status} {strip_terminal_escapes(detail)}".rstrip(), file=sys.stderr)
        if result.error:
            print(f"[codepulse run] {strip_terminal_escapes(result.error)}", file=sys.stderr)
    return result.exit_code


__all__ = [
    "HeadlessOptions",
    "HeadlessResult",
    "build_parser",
    "main",
    "parse_args",
    "run_headless_async",
]
