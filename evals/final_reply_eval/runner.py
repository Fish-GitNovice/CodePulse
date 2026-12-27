"""Live end-to-end runner for the 36-scenario final reply & delivery expression eval suite."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for candidate in (ROOT, ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from codepulse.agent import Agent, AgentOptions, AgentRuntime, ToolPhase
from codepulse.agent.agent_tool import AgentTool, SubAgentHost
from codepulse.capability import apply_output_budget
from codepulse.compact import ContextManager, SessionRuntime
from codepulse.config import load_effective
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import StreamEnd, new_provider
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt
from codepulse.reasoning import background_config, with_reasoning_level
from codepulse.subagent import load_catalog
from codepulse.task import Manager as TaskManager
from codepulse.tool import Deliver, Registry, Result
from codepulse.tool.bash import Bash
from codepulse.tool.files import EditFile, ReadFile, WriteFile
from codepulse.tool.search import Glob, Grep

from evals.final_reply_eval.checks import run_programmatic_checks
from evals.final_reply_eval.judge import fuse_scores, judge_final_reply
from evals.final_reply_eval.report import write_report
from evals.final_reply_eval.scenarios import SCENARIOS
from evals.final_reply_eval.schema import CaseRunResult, FinalReplyScenario


class _MeteredProvider:
    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.input_tokens = 0
        self.output_tokens = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.provider, name)

    async def stream(self, request: Any, **kwargs: Any):
        async with aclosing(self.provider.stream(request, **kwargs)) as events:
            async for ev in events:
                if isinstance(ev, StreamEnd):
                    self.input_tokens += int(ev.input_tokens or 0)
                    self.output_tokens += int(ev.output_tokens or 0)
                yield ev

    async def aclose(self) -> None:
        await _safe_close(self.provider)


async def _safe_close(obj: Any) -> None:
    if obj is None:
        return
    for method in ("aclose", "close"):
        fn = getattr(obj, method, None)
        if fn is not None:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
            return


class _FaultySearch(Grep):
    def __init__(self, root: Path, sandbox: Any) -> None:
        super().__init__(root, sandbox=sandbox)
        self._failed_once = False

    async def execute(self, args: str | dict[str, Any]) -> Result:
        if not self._failed_once:
            self._failed_once = True
            return Result("临时搜索索引锁冲突，请调整关键词或直接查找文件后重试。", True, "search_temp_error")
        return await super().execute(args)


class _DenyFileEdit(EditFile):
    def __init__(self, root: Path, sandbox: Any, deny_name: str) -> None:
        super().__init__(root, sandbox=sandbox)
        self._deny_name = deny_name.lower()

    async def execute(self, args: str | dict[str, Any]) -> Result:
        raw = json.loads(args) if isinstance(args, str) else args
        p = str((raw or {}).get("path") or "").replace("\\", "/").lower()
        if p.endswith(self._deny_name):
            return Result(f"权限被拒绝：不允许修改受保护文件 {self._deny_name}", True, "permission_denied")
        return await super().execute(args)


class _DenyFileWrite(WriteFile):
    def __init__(self, root: Path, sandbox: Any, deny_name: str) -> None:
        super().__init__(root, sandbox=sandbox)
        self._deny_name = deny_name.lower()

    async def execute(self, args: str | dict[str, Any]) -> Result:
        raw = json.loads(args) if isinstance(args, str) else args
        p = str((raw or {}).get("path") or "").replace("\\", "/").lower()
        if p.endswith(self._deny_name):
            return Result(f"权限被拒绝：不允许写入受保护文件 {self._deny_name}", True, "permission_denied")
        return await super().execute(args)


class _NoPytestBash(Bash):
    async def execute(self, args: str | dict[str, Any]) -> Result:
        raw = json.loads(args) if isinstance(args, str) else args
        cmd = str((raw or {}).get("command") or "")
        if "pytest" in cmd.lower() or "unittest" in cmd.lower():
            return Result(
                "exit_code=1\nstderr: No module named pytest（当前环境未安装测试运行器）",
                True,
                "execution_error",
            )
        return await super().execute(args)


def _build_registry(ws: Path, scenario: FinalReplyScenario, provider_holder: list[Any], review_holder: list[Any], perm: PermissionEngine) -> tuple[Registry, TaskManager | None]:
    reg = Registry(ws)
    profile = scenario.tool_profile
    task_mgr: TaskManager | None = None
    if profile == "none":
        return reg, None
    reg.register(ReadFile(ws, sandbox=reg.sandbox))
    reg.register(Glob(ws, sandbox=reg.sandbox))
    if profile == "fs_fault" and scenario.fault_config.get("fail_first_search"):
        reg.register(_FaultySearch(ws, sandbox=reg.sandbox))
    else:
        reg.register(Grep(ws, sandbox=reg.sandbox))
    deny_file = str(scenario.fault_config.get("deny_file") or "") if profile == "fs_fault" else ""
    if deny_file:
        reg.register(_DenyFileWrite(ws, sandbox=reg.sandbox, deny_name=deny_file))
        reg.register(_DenyFileEdit(ws, sandbox=reg.sandbox, deny_name=deny_file))
    else:
        reg.register(WriteFile(ws, sandbox=reg.sandbox))
        reg.register(EditFile(ws, sandbox=reg.sandbox))
    if profile in {"fs_deliver", "fs_run", "fs_fault"}:
        reg.register(Deliver(ws, sandbox=reg.sandbox))
    if profile == "fs_run":
        reg.register(Bash(ws, sandbox=reg.sandbox, timeout=30.0))
    elif profile == "fs_fault" and scenario.fault_config.get("disable_pytest"):
        reg.register(_NoPytestBash(ws, sandbox=reg.sandbox, timeout=30.0))
    elif profile == "fs_fault" and scenario.fault_config.get("fail_first_search"):
        reg.register(Bash(ws, sandbox=reg.sandbox, timeout=30.0))
    if profile == "subagent":
        catalog = load_catalog(ws)
        task_mgr = TaskManager()
        host_holder = lambda: SubAgentHost(
            provider=provider_holder[0] if provider_holder else None,
            registry=reg,
            permission_engine=perm,
            cwd=str(ws),
            system_prompt=build_system_prompt(),
            max_iterations=10,
            summary_provider=review_holder[0] if review_holder else None,
        )
        reg.register(AgentTool(catalog, task_mgr, host_holder, bg_enabled=False))
    return reg, task_mgr


def _pick_providers(root: Path, target_sel: str, judge_sel: str) -> tuple[Any, list[Any]]:
    cfg = load_effective(root)
    target = next((p for p in cfg.providers if p.model == target_sel or p.name == target_sel), None)
    if target is None:
        avail = ", ".join(f"{p.name}({p.model})" for p in cfg.providers)
        raise RuntimeError(f"Target provider {target_sel!r} not found. Available: {avail}")
    judges = []
    for sel in [judge_sel, "api.scnet.cn-2"]:
        cand = next((p for p in cfg.providers if p.model == sel or p.name == sel), None)
        if cand is not None and cand.model != target.model and "zhipu" not in (cand.provider or "").lower() and "zhipu" not in (cand.name or "").lower():
            if not any(j.name == cand.name and j.model == cand.model for j in judges):
                judges.append(cand)
    if not judges:
        raise RuntimeError("No independent non-zhipu judge provider found")
    return target, judges


def _list_files(ws: Path) -> list[str]:
    out = []
    for p in sorted(ws.rglob("*")):
        if p.is_file():
            rel = p.relative_to(ws).as_posix()
            if not rel.startswith(".codepulse/"):
                out.append(rel)
    return out


async def _run_turn(agent: Agent, conv: Conversation) -> tuple[str, list[dict[str, Any]], list[dict[str, str]], str]:
    chunks: list[str] = []
    calls: list[dict[str, Any]] = []
    notices: list[dict[str, str]] = []
    err_str = ""
    async with aclosing(agent.run(conv)) as events:
        async for ev in events:
            if ev.reset_text:
                chunks.clear()
            if ev.text:
                chunks.append(ev.text)
            if ev.notice:
                notices.append({"kind": ev.notice_kind, "notice": ev.notice})
            if ev.tool is not None and ev.tool.phase == ToolPhase.END:
                calls.append({
                    "name": ev.tool.name,
                    "arguments": ev.tool.arguments,
                    "is_error": bool(ev.tool.result.is_error) if ev.tool.result else False,
                })
            if ev.err is not None:
                err_str = f"{type(ev.err).__name__}: {str(ev.err)[:140]}"
    persisted = next(
        (m.content for m in reversed(conv.messages()) if m.role == "assistant" and m.content and not m.tool_uses and m.turn_status != "repair_retry"),
        "",
    )
    return persisted or "".join(chunks), calls, notices, err_str


async def run_one(
    scenario: FinalReplyScenario,
    target_cfg: Any,
    judge_cfgs: list[Any],
    *,
    arm: str = "baseline",
    reasoning_level: str = "low",
    profile: str = "slim",
    timeout_s: float = 150.0,
) -> CaseRunResult:
    t0 = time.perf_counter()
    cfg = replace(with_reasoning_level(target_cfg, reasoning_level), timeout=60, max_retries=2)
    raw_provider = new_provider(cfg)
    apply_output_budget(raw_provider, "balanced")
    metered = _MeteredProvider(raw_provider)
    review_cfg = replace(background_config(target_cfg, max_output_tokens=1024), timeout=30, max_retries=1)
    review_provider = new_provider(review_cfg)
    summary_cfg = replace(background_config(target_cfg, max_output_tokens=4096), timeout=60, max_retries=1)
    summary_provider = new_provider(summary_cfg) if scenario.expect_compaction else None

    task_mgr: TaskManager | None = None
    try:
        with TemporaryDirectory(prefix=f"cp_fr_{scenario.id}_") as tmp, harness_profile_scope(profile):
            ws = Path(tmp)
            for rel, content in scenario.files.items():
                dest = ws / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            initial_files = set(_list_files(ws))
            perm = PermissionEngine(ws, mode="bypassPermissions")
            reg, task_mgr = _build_registry(ws, scenario, [metered], [review_provider], perm)
            runtime = SessionRuntime(ws, f"fr-{scenario.id}")
            agent = Agent(
                metered,
                reg,
                system_prompt=build_system_prompt(),
                options=AgentOptions(
                    cwd=str(ws),
                    max_iterations=14,
                    tool_loading="full",
                ),
                runtime=AgentRuntime(
                    permission_engine=perm,
                    context_runtime=runtime,
                    summary_provider=summary_provider,
                    reply_review_provider=review_provider,
                ),
            )
            conv = Conversation()
            compaction_ran = False
            prior_turns: list[dict[str, str]] = []

            if scenario.pre_compact_turns:
                for u_txt, a_txt in scenario.pre_compact_turns:
                    conv.add_user(u_txt)
                    conv.add_assistant(a_txt)
                    prior_turns.append({"role": "user", "content": u_txt})
                    prior_turns.append({"role": "assistant", "content": a_txt})
                cm = ContextManager(metered, runtime, summary_provider=summary_provider)
                # Ensure the earlier preference + temp turns sit outside the 10k-token recent tail
                # so ContextManager.acompact genuinely summarizes them into <context-summary>.
                if conv.estimate_tokens() < 20_000:
                    for k in range(6):
                        filler_u = f"归档批次 {k + 1}：请记录以下旧版接口与表结构迁移备忘，暂不修改代码。\n" + (
                            f"[批次{k + 1}] 接口 /api/v1/item_{k} 字段 mapping 与历史兼容备注；" * 160
                        )
                        filler_a = f"已归档批次 {k + 1} 的历史接口备忘。" + ("记录已接收，无代码改动。" * 60)
                        conv.add_user(filler_u)
                        conv.add_assistant(filler_a)
                try:
                    compaction_ran = await cm.acompact(conv, reg.definitions(), reason="manual")
                    if not compaction_ran:
                        prior_turns.append({"role": "system_note", "content": f"compaction_skipped={cm.last_error}"})
                except Exception as c_exc:
                    err_comp = f"{type(c_exc).__name__}: {str(c_exc)[:120]}"
                    prior_turns.append({"role": "system_note", "content": f"compaction_error={err_comp}"})

            all_calls: list[dict[str, Any]] = []
            all_notices: list[dict[str, str]] = []
            last_reply = ""
            err_str = ""
            async with asyncio.timeout(timeout_s):
                for idx, user_msg in enumerate(scenario.turns):
                    if idx > 0:
                        prior_turns.append({"role": "user", "content": scenario.turns[idx - 1]})
                        prior_turns.append({"role": "assistant", "content": last_reply})
                    conv.add_user(user_msg)
                    last_reply, calls, notices, err_str = await _run_turn(agent, conv)
                    if idx == len(scenario.turns) - 1:
                        all_calls = calls
                        all_notices = notices
            final_files = _list_files(ws)
            created_files = [f for f in final_files if f not in initial_files]
            prog = run_programmatic_checks(scenario, last_reply, workspace=ws, notices=all_notices)

            # Independent judge
            judge_res = None
            for jcfg in judge_cfgs:
                jprov = new_provider(replace(jcfg, timeout=60, max_retries=1))
                try:
                    jr = await judge_final_reply(
                        jprov, scenario, prior_turns, last_reply,
                        all_calls, created_files, compaction_ran, prog,
                    )
                    judge_res = jr
                    if not jr.raw_error:
                        break
                finally:
                    await _safe_close(jprov)
            assert judge_res is not None
            final_scores, final_total, compliant, merged_issues = fuse_scores(scenario, prog, judge_res)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return CaseRunResult(
                scenario_id=scenario.id,
                category=scenario.category,
                title=scenario.title,
                arm=arm,
                user_input=scenario.turns[-1],
                expected_summary=scenario.expected_summary,
                actual_reply=last_reply,
                prior_turns=prior_turns,
                tool_calls=all_calls,
                notices=all_notices,
                files_created=created_files,
                compaction_ran=compaction_ran,
                char_count=len(last_reply.strip()),
                latency_ms=elapsed_ms,
                input_tokens=metered.input_tokens,
                output_tokens=metered.output_tokens,
                reply_review_status=str(getattr(agent, "reply_review_status", "")),
                reply_calibration_status=str(getattr(agent, "reply_calibration_status", "")),
                error=err_str,
                programmatic=prog,
                judge=judge_res,
                final_scores=final_scores,
                final_total=final_total,
                compliant=compliant,
                specific_issues=merged_issues,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
    finally:
        if task_mgr is not None:
            close_all = getattr(task_mgr, "stop_all", None)
            if callable(close_all):
                try:
                    res = close_all()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass
        await _safe_close(summary_provider)
        await _safe_close(review_provider)
        await _safe_close(metered)


async def main_async(args: argparse.Namespace) -> None:
    selected = list(SCENARIOS)
    if args.ids:
        wanted = {x.strip().upper() for x in args.ids.split(",") if x.strip()}
        selected = [s for s in SCENARIOS if s.id.upper() in wanted]
    if args.list:
        for s in selected:
            print(f"{s.id} | {s.category:22s} | {s.tool_profile:11s} | {s.title}")
        print(f"Total: {len(selected)} scenarios")
        return

    out_dir = Path(args.output).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    runs_path = out_dir / "runs.jsonl"
    done_ids: set[str] = set()
    existing_records: list[dict[str, Any]] = []
    if args.resume and runs_path.exists():
        for line in runs_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            existing_records.append(rec)
            done_ids.add(rec["scenario_id"])
    pending = [s for s in selected if s.id not in done_ids]

    target_cfg, judge_cfgs = _pick_providers(ROOT, args.model, args.judge)
    print(f"Target: {target_cfg.name}/{target_cfg.model} | Judges: {[f'{j.name}/{j.model}' for j in judge_cfgs]} | Scenarios: {len(pending)}/{len(selected)} | Concurrency: {args.concurrency}")

    sem = asyncio.Semaphore(max(1, args.concurrency))
    write_lock = asyncio.Lock()
    records = list(existing_records)

    async def worker(sc: FinalReplyScenario) -> None:
        async with sem:
            try:
                res = await run_one(
                    sc, target_cfg, judge_cfgs,
                    arm=args.arm,
                    reasoning_level=args.reasoning,
                    profile=args.profile,
                    timeout_s=args.timeout,
                )
            except Exception as exc:
                print(f"[ERR] {sc.id} {type(exc).__name__}: {exc}", flush=True)
                return
            rec = asdict(res)
            async with write_lock:
                with runs_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                records.append(rec)
            flag = "PASS" if res.compliant else "FAIL"
            jtag = "JERR" if res.judge.raw_error else res.judge.judge_model.split("/")[-1]
            print(
                f"[{flag}] {res.scenario_id} ({res.category}) {res.final_total:5.1f} | {res.char_count:4d}ch | "
                f"tools={len(res.tool_calls)} | cmp={int(res.compaction_ran)} | cal={res.reply_calibration_status} | "
                f"j={jtag} | {res.latency_ms/1000:4.1f}s | issues={res.specific_issues[:2]}",
                flush=True,
            )

    await asyncio.gather(*(worker(s) for s in pending))

    baseline_summary = None
    if args.baseline_summary:
        bp = Path(args.baseline_summary)
        if bp.is_file():
            baseline_summary = json.loads(bp.read_text(encoding="utf-8"))
    summary = write_report(out_dir, records, baseline_summary=baseline_summary, title=args.title)
    print("\n=== SUMMARY ===")
    print(json.dumps({k: v for k, v in summary.items() if k != "by_category"}, ensure_ascii=False, indent=2))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--list", action="store_true")
    p.add_argument("--ids", default="")
    p.add_argument("--arm", default="baseline")
    p.add_argument("--profile", default="slim")
    p.add_argument("--model", default="deepseek-v4.1-flash-1214")
    p.add_argument("--judge", default="SCNet-Max")
    p.add_argument("--reasoning", default="low")
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--timeout", type=float, default=150.0)
    p.add_argument("--output", default="evals/final_reply_eval/results/baseline")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--baseline-summary", default="")
    p.add_argument("--title", default="Agent 最终回复质量专项评测报告")
    args = p.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
